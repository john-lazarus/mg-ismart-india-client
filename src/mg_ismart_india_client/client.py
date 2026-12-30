from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import replace
from functools import wraps
from typing import Any
from urllib.parse import urlencode

from aiohttp import ClientError, ClientSession

from . import newserver
from .bitcodec import (
    PackedBitReader,
    PackedBitWriter,
    read_fixed_7bit,
    set_fixed_7bit,
    set_msb_bits,
)
from .crypto import (
    MgIndiaApiError,
    decrypt_gateway_body,
    gateway_signature,
    make_device_id,
    normalize_phone,
    tap_signature,
)
from .models import (
    Capabilities,
    ChargeStatus,
    GpsPosition,
    GpsStatus,
    Snapshot,
    Status,
    Vehicle,
    _vehicle_config,
    is_comet,
    is_tomahawk,
    with_real_energy,
)
from .newserver import UseOldServer
from .tap import (
    codec11,
    decode_control_response,
    decode_pin_response,
    decode_status_and_charge,
    encode_charge_status_request,
    encode_control_request,
    encode_pin_request,
    encode_status_request,
)

TAP_LOGIN_URL = "https://iov-tap.mgindia.co.in/TAP.Web/ota.mp"
TAP_STATUS_URL = "https://iov-tap.mgindia.co.in/TAP.Web/ota.mpv21"
GATEWAY_BASE = "https://iov-gateway.mgindia.co.in/api.app/v1"
USER_AGENT = "CER_IKE_01/2.3.0 (iPad; iOS 26.3; Scale/2.00)"
CONTROL_ATTEMPTS = 15
CONTROL_DELAY = 2.0
LOGIN_ATTEMPTS = 3
LOGIN_DELAY = 1.5
# 45 s is a starting value pending a measured wake time for parked petrol cars.
STATUS_ATTEMPTS = 30
# The charging frame keeps the old 15 s budget: an unplugged EV or a shared account
# often never sends one, and the longer wait is only needed to wake a sleeping car.
CHARGE_ATTEMPTS = 10
STATUS_DELAY = 1.5
# TAP dispatcher `result` codes on the status endpoint. 0 is success; 4 and 6 mean
# the vehicle has not answered yet, so all three simply continue the poll. 2 means
# the session is no longer valid and the caller must log in again.
STATUS_RESULT_PENDING = (0, 4, 6)
STATUS_RESULT_SESSION_INVALID = 2
# 2: login invalid; 7: token expired; 15016: signed in on another device.
GATEWAY_SESSION_INVALID_CODES = (2, 7, 15016)
# The charge request answers result 5 when the server will not serve the charging
# frame to this account -- observed live on a secondary (shared) account, whose
# charging telemetry is gated server-side, while the owner account gets result 0
# and the frame. Treated as "charging unavailable", not a protocol fault: the
# charge poll returns None (so charge_status() raises ChargingStatusUnavailable and
# status(include_charge=True) simply leaves Status.charge None) rather than
# aborting the whole call.
CHARGE_RESULT_UNAVAILABLE = (5,)
SERVERS = ("auto", "new", "old")
# The newer server is asked again this often until the car's answer is there.
NEW_POLL_DELAY = 3.0
# How long a car stays on the older server before the newer one is tried again: when
# the newer one does not have the account or the car, and when it was only down.
OLD_SERVER_SECONDS = 60 * 60
OUTAGE_SECONDS = 5 * 60
# Windows and the sunroof take a while to move, so an unclear command on them is
# checked again for about this long.
MOVE_CHECK_SECONDS = 30.0
MOVE_CHECK_DELAY = 5.0
SEAT_VENT_FIELDS = {
    "driver": "front_left_seat_vent_level",
    "passenger": "front_right_seat_vent_level",
}
# The status field of each window a command can name.
WINDOW_FIELDS = {
    9: "driver_window_open",
    10: "passenger_window_open",
    11: "rear_left_window_open",
    12: "rear_right_window_open",
}
# The Comet's AC can take a moment to show up in the status.
COMET_CHECK_DELAY = 10.0
# A car's clock can run a little ahead of ours (the Tomahawk's by about a second).
CLOCK_AHEAD_SECONDS = 10.0
# How long the last good reading of a parked car may stand in for a wrong one.
GOOD_READING_SECONDS = 24 * 3600
# And how long the last range may, after the car was driven or while it is on.
RECENT_RANGE_SECONDS = 3600
# The raw current in a placeholder charging reply, which also has no voltage.
PLACEHOLDER_CURRENT = 12000
VIN_CHANGED = "VIN changed before the command was sent"
COMET_PLUGGED_IN = "The Comet can't run its AC while it's plugged in."
COMET_NOT_STARTED = "MG accepted the command but the AC didn't start."
TYRE_PSI_PER_UNIT = 0.2
# Per-model tyre pressure scales (psi per raw integer unit). The default 0.2 was
# derived in #3 from a vehicle where raw 169 -> 33.8 psi, 177 -> 35.4 psi.
# On the MG Gloster (issue #11 / #12), fresh readings with inferred raw bytes
# [84, 87, 88, 90] matched MG iSMART app readings [33.5, 34.7, 35.1, 35.9] psi
# to 0.0 psi at 2.75 kPa/unit (0.0275 bar/unit ~= 0.3989 psi/unit).
# Tokens match whole words in model + series.
TYRE_PSI_PER_UNIT_BY_MODEL: tuple[tuple[str, float], ...] = (
    ("gloster", 0.3989),
    # ZS EV and Astor count in SAIC's 0.04 bar steps (Astor raw 56 = 32.5 psi).
    ("zs", 0.58015),
)


def tyre_psi_per_unit(vehicle: Vehicle | None) -> float:
    """Return the tyre pressure scale (psi/unit) for a vehicle model."""
    if vehicle is None:
        return TYRE_PSI_PER_UNIT
    haystack = " ".join(
        part for part in (vehicle.model, vehicle.series) if part
    ).lower()
    for token, scale in TYRE_PSI_PER_UNIT_BY_MODEL:
        if re.search(rf"\b{token}\b", haystack):
            return scale
    return TYRE_PSI_PER_UNIT
LOGIN_DISPATCHER_TEMPLATE_HEX = (
    "11005600882c60c183060c183060c183060c183060c183060c183060c183060c183060c183"
    "060c183060c183060c183060c1ab06200000000020200468acf134468acf1342468acf134"
    "2468acf1342000000000100a0"
)


def _as_list(data: Any) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("list", "vehicleList", "vehicles", "vinList", "result"):
            if isinstance(data.get(key), list):
                return data[key]
        nested = data.get("data")
        if isinstance(nested, (dict, list)):
            return _as_list(nested)
    return []


def _bool(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    return None


def _int(v: Any, minv: int | None = None, maxv: int | None = None) -> int | None:
    try:
        i = int(v)
    except Exception:
        return None
    if minv is not None and i < minv:
        return None
    if maxv is not None and i > maxv:
        return None
    return i


def _tenths(v: Any) -> float | None:
    i = _int(v)
    return None if i is None else i / 10


def _tyre_psi(v: Any, psi_per_unit: float = TYRE_PSI_PER_UNIT) -> float | None:
    # Default scale (0.2 psi/unit) derived from captured frames checked against
    # the MG India app's own readout: raw 169 -> 33.8 psi, 177 -> 35.4 psi.
    # Some models (e.g. MG Gloster, issue #11) use a different scale.
    i = _int(v, 1, 255)
    return None if i is None else round(i * psi_per_unit, 1)


# asn1tools decodes an ENUMERATED to its identifier, so gpsStatus arrives as
# one of these strings rather than the underlying number.
_GPS_STATUS_NAMES = {
    "noGpsSignal": GpsStatus.NO_SIGNAL,
    "timeFix": GpsStatus.TIME_FIX,
    "fix2D": GpsStatus.FIX_2D,
    "fix3D": GpsStatus.FIX_3D,
}


def _gps_status(v: Any) -> GpsStatus | None:
    if isinstance(v, str):
        return _GPS_STATUS_NAMES.get(v)
    i = _int(v, 0, 3)
    return None if i is None else GpsStatus(i)


def _micro_degrees(v: Any, limit: int) -> float | None:
    i = _int(v, -limit, limit)
    return None if i is None else i / 1e6


def parse_gps_position(raw: Any) -> GpsPosition | None:
    """Decode an ``RvsPosition`` payload into ordinary units.

    Returns None when the response carried no position block at all. A block
    that is present but holds no fix is still returned, so callers can tell
    "the vehicle says it cannot see the sky" apart from "the vehicle said
    nothing", and can read ``gps_status``/``has_fix`` to decide what to do.
    """
    if not isinstance(raw, dict):
        return None
    way_point = raw.get("wayPoint")
    way_point = way_point if isinstance(way_point, dict) else {}
    position = way_point.get("position")
    position = position if isinstance(position, dict) else {}
    timestamp = raw.get("timestamp4Short")
    seconds = timestamp.get("seconds") if isinstance(timestamp, dict) else timestamp
    return GpsPosition(
        latitude=_micro_degrees(position.get("latitude"), 90_000_000),
        longitude=_micro_degrees(position.get("longitude"), 180_000_000),
        altitude_m=_int(position.get("altitude"), -100, 8900),
        heading_deg=_int(way_point.get("heading"), 0, 359),
        speed_kmh=_tenths(_int(way_point.get("speed"), 0, 4500)),
        hdop=_int(way_point.get("hdop"), 0, 1000),
        satellites=_int(way_point.get("satellites"), 0, 16),
        gps_status=_gps_status(raw.get("gpsStatus")),
        position_time=_int(seconds),
        raw=raw,
    )


def parse_vehicle(raw: dict[str, Any]) -> Vehicle:
    vin = raw.get("vin") or raw.get("VIN") or raw.get("vinNo") or raw.get("vehicleVin")
    if not vin:
        raise MgIndiaApiError("Vehicle response did not include a VIN")
    name = (
        raw.get("series")
        or raw.get("modelName")
        or raw.get("brandName")
        or str(vin)[-6:]
    )
    return Vehicle(
        vin=str(vin),
        name=str(name),
        brand=raw.get("brandName"),
        model=raw.get("modelName") or raw.get("series"),
        model_year=str(raw.get("modelYear") or "") or None,
        raw=raw,
        color_name=raw.get("colorName"),
        series=raw.get("series"),
    )


def _vehicle_alerts(ext: Any) -> tuple[tuple[int, int], ...]:
    """Raw (id, value) alert pairs in car order; malformed entries are dropped, never fatal."""
    alerts = ext.get("vehicleAlerts") if isinstance(ext, dict) else None
    if not isinstance(alerts, (list, tuple)) or len(alerts) > 64:
        return ()
    return tuple(
        (a["id"], a["value"])
        for a in alerts
        if isinstance(a, dict)
        and all(type(a.get(k)) is int and 0 <= a[k] <= 255 for k in ("id", "value"))
    )


def parse_status(
    raw: dict[str, Any], *, tyre_psi_per_unit: float = TYRE_PSI_PER_UNIT
) -> Status:
    basic = raw.get("basicVehicleStatus", raw)
    locked = _bool(basic.get("lockStatus"))
    driver_door = _bool(basic.get("driverDoor"))
    passenger_door = _bool(basic.get("passengerDoor"))
    rear_left_door = _bool(basic.get("rearLeftDoor"))
    rear_right_door = _bool(basic.get("rearRightDoor"))
    boot = _bool(basic.get("bootStatus"))
    bonnet = _bool(basic.get("bonnetStatus"))
    driver_window = _bool(basic.get("driverWindow"))
    passenger_window = _bool(basic.get("passengerWindow"))
    rear_left_window = _bool(basic.get("rearLeftWindow"))
    rear_right_window = _bool(basic.get("rearRightWindow"))
    # MG India can report a stale driver-window-open bit while the
    # vehicle is otherwise fully closed and locked. Do not raise a false
    # open-window alarm for that known-bad combination.
    if (
        driver_window is True
        and locked is True
        and not any(
            (
                driver_door,
                passenger_door,
                rear_left_door,
                rear_right_door,
                boot,
                bonnet,
                passenger_window,
                rear_left_window,
                rear_right_window,
            )
        )
    ):
        driver_window = False
    return Status(
        status_time=_int(raw.get("statusTime")),
        locked=locked,
        driver_door_open=driver_door,
        passenger_door_open=passenger_door,
        rear_left_door_open=rear_left_door,
        rear_right_door_open=rear_right_door,
        boot_open=boot,
        bonnet_open=bonnet,
        driver_window_open=driver_window,
        passenger_window_open=passenger_window,
        rear_left_window_open=rear_left_window,
        rear_right_window_open=rear_right_window,
        sunroof_open=_bool(basic.get("sunroofStatus")),
        climate_running=(basic.get("remoteClimateStatus") in (2, 3))
        if basic.get("remoteClimateStatus") is not None
        else None,
        interior_temperature=_int(basic.get("interiorTemperature"), -60, 90),
        exterior_temperature=_int(basic.get("exteriorTemperature"), -60, 90),
        fuel_level=_int(basic.get("fuelLevelPrc"), 0, 100),
        range_km=_tenths(basic.get("fuelRange")),
        odometer_km=_tenths(basic.get("mileage")),
        aux_battery_voltage=_tenths(basic.get("batteryVoltage")),
        front_left_tyre_psi=_tyre_psi(
            basic.get("frontLeftTyrePressure"), tyre_psi_per_unit
        ),
        # "frontRrightTyrePressure" is how the field is spelled in the ASN.1
        # schema the server encodes with; keep the sane spelling as a fallback
        # in case it is ever corrected.
        front_right_tyre_psi=_tyre_psi(
            basic.get("frontRrightTyrePressure")
            if basic.get("frontRrightTyrePressure") is not None
            else basic.get("frontRightTyrePressure"),
            tyre_psi_per_unit,
        ),
        rear_left_tyre_psi=_tyre_psi(
            basic.get("rearLeftTyrePressure"), tyre_psi_per_unit
        ),
        rear_right_tyre_psi=_tyre_psi(
            basic.get("rearRightTyrePressure"), tyre_psi_per_unit
        ),
        tyre_monitor_status=_int(basic.get("wheelTyreMonitorStatus"), 0, 255),
        can_bus_active=_bool(basic.get("canBusActive")),
        last_can_activity=_int(basic.get("timeOfLastCANBUSActivity")),
        handbrake=_bool(basic.get("handBrake")),
        gps=parse_gps_position(raw.get("gpsPosition")),
        raw=raw,
        power_mode_raw=_int(basic.get("powerMode"), 0, 255),
        engine_status_raw=_int(basic.get("engineStatus"), 0, 255),
        current_journey_id=_int(basic.get("currentJourneyID"), 0, 2147483647),
        current_journey_distance_raw=_int(basic.get("currentJourneyDistance"), 0, 65535),
        side_lights_on=_bool(basic.get("sideLightStatus")),
        dipped_beam_on=_bool(basic.get("dippedBeamStatus")),
        main_beam_on=_bool(basic.get("mainBeamStatus")),
        front_left_seat_heat_level=_int(basic.get("frontLeftSeatHeatLevel"), 0, 255),
        front_right_seat_heat_level=_int(basic.get("frontRightSeatHeatLevel"), 0, 255),
        front_left_seat_vent_level=_int(basic.get("frontLeftSeatVentLevel"), 0, 255),
        front_right_seat_vent_level=_int(basic.get("frontRightSeatVentLevel"), 0, 255),
        vehicle_alerts=_vehicle_alerts(raw.get("extendedVehicleStatus")),
    )


def discover_capabilities(payloads: list[dict[str, Any]]) -> Capabilities:
    cfg: dict[str, Any] = {}
    feature_ids: set[int] = set()
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        for block in (
            payload.get("configuration"),
            payload.get("config"),
            payload.get("modelConfig"),
        ):
            if isinstance(block, dict):
                cfg.update(block)
        for item in _as_list(payload):
            if not isinstance(item, dict):
                continue
            try:
                feature_ids.add(int(item.get("featureId") or item.get("id")))
            except Exception:
                pass

    def enabled(value: Any) -> bool:
        return str(value or "").upper() in {"1", "Y", "YES", "TRUE", "ON", "SUPPORTED"}

    remote = enabled(cfg.get("S61")) or bool(feature_ids)
    mask = str(cfg.get("WINDOW") or "")
    windows = tuple(
        pid
        for flag, pid in zip(mask, (9, 10, 11, 12), strict=False)
        if flag.upper() in {"1", "Y", "T"}
    )
    return Capabilities(
        climate=enabled(cfg.get("T11")) or 2 in feature_ids,
        door_lock=remote,
        find_my_car=remote,
        # A car can list BOOT and still have no tailgate control.
        tailgate=remote
        and enabled(cfg.get("BOOT"))
        and (cfg.get("CTRLBOOT") is None or enabled(cfg["CTRLBOOT"])),
        sunroof=remote and enabled(cfg.get("S35")),
        heated_seats=remote and enabled(cfg.get("HeatedSeat")),
        ventilated_seats=remote and enabled(cfg.get("SEATVENT")),
        window_param_ids=windows if remote else (),
    )


class ChargingStatusUnavailable(MgIndiaApiError):
    """No charging frame was observed within the poll budget."""


class MgIndiaVehicleUnreachable(MgIndiaApiError):
    """The car did not answer within the poll budget (asleep, or no signal)."""


class MgIndiaCommandIndeterminate(MgIndiaApiError):
    """A command was sent, but its completion is unknown; do not replay it."""


def _command_byte(value: Any) -> int | None:
    """A one-byte command field, which MG sends as a number, digits or base64."""
    if type(value) is int:
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(value) if value.isdigit() else int.from_bytes(base64.b64decode(value))
    except ValueError:
        return None


class MgIndiaLoginRejected(MgIndiaApiError):
    """Definitive server verdict on a login (bad password, unregistered number,
    daily attempt limit). Terminal - retrying only wastes daily attempts."""


class MgIndiaMfaRequired(MgIndiaLoginRejected):
    """The account has multi-factor login on, which needs an SMS code this
    client cannot supply. Terminal until the user turns it off in the app."""


class MgIndiaServerError(MgIndiaApiError):
    """A definitive non-success answer from the MG server.

    ``code`` is the gateway ``code`` or TAP ``result`` (or command status byte),
    ``reason`` a short sanitized server message or ``None``, and ``failure_type``
    the numeric command ``failureType`` when the car sent one. ``str()`` keeps
    the message the client has always raised.
    """

    def __init__(
        self,
        message: str,
        *,
        code: int | str | None = None,
        reason: str | None = None,
        failure_type: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason
        self.failure_type = failure_type


class MgIndiaCommandRefused(MgIndiaServerError):
    """The car or MG refused a command. ``reason`` holds MG's own words, if any."""


class MgIndiaPinRequired(MgIndiaApiError):
    """The command has to go through the older server, which needs the control PIN."""


def _safe_reason(
    value: Any, limit: int = 160, secrets: tuple[Any, ...] = ()
) -> str | None:
    """Vendor text made safe to show: printable, VINs, emails, long digit runs and ``secrets`` redacted, bounded."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace")
    if not isinstance(value, str):
        return None
    # Longest first, so a trimmed password cannot leave the tail of the full one.
    for secret in sorted((s for s in secrets if isinstance(s, str) and s), key=len, reverse=True):
        value = value.replace(secret, "[redacted]")
    text = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    text = re.sub(r"\b[A-HJ-NPR-Z0-9]{17}\b|\S+@\S+|\d{6,}", "[redacted]", text)
    return text[:limit] or None


# The MG iSMART India app caps the login password at 16 characters (its input
# field has maxLength=16), so only the first 16 chars ever authenticate. A user
# may type or store a longer password (e.g. one from a password manager), but
# the app silently trims it; sending the full value makes the server reject it
# as "incorrect password". Trim here to match the app.
PASSWORD_MAX_LEN = 16


def encode_login_app(password: str, device_id: str) -> bytes:
    writer = PackedBitWriter()
    writer.write(1, 1)
    writer.write_string(password[:PASSWORD_MAX_LEN], 6, 30)
    writer.write_string(device_id, 1, 200)
    return writer.bytes()


_MFA_TEXT = re.compile(r"multi[\s-]?factor|\bmfa\b|\bsms\b|\botp\b|verification code", re.I)
_REFUSED_TEXT = re.compile(
    r"password|credential|locked|lockout|frozen|attempt|too (many|frequent)", re.I
)


def _login_refusal(message: str, detail: str) -> MgIndiaLoginRejected:
    """The error for MG's ``message``. Only ``detail`` is shown."""
    if _MFA_TEXT.search(message):
        return MgIndiaMfaRequired(
            "MG India login needs an SMS code because multi-factor login is on "
            "for this account. Turn it off in the MG iSMART app's security "
            f"settings, then try again. ({detail})"
        )
    return MgIndiaLoginRejected(f"MG India login rejected: {detail}")


def login_error_from_response(payload: bytes) -> MgIndiaApiError | None:
    """Return the server's rejection as an error, or None if not a failure.

    A failed login comes back as a V11 dispatcher (protocol id 0x11) carrying a
    non-zero ``result`` and a human-readable ``errorMessage`` such as
    "Incorrect password. You may have another 2 attempts of the day". Decoding
    it lets the caller surface that reason instead of blindly parsing a success
    layout and crashing on the (absent) token payload.
    """
    if len(payload) < 4:
        return None
    dispatcher_end = payload[2] + (payload[3] << 8)
    if not 4 < dispatcher_end <= len(payload):
        return None
    try:
        dispatcher = codec11().decode("MPDispatcherBodyV11", payload[4:dispatcher_end])
    except Exception:
        return None
    result = dispatcher.get("result")
    if not result:  # 0 or absent -> not an error, let the success path run
        return None
    message = dispatcher.get("errorMessage")
    if isinstance(message, (bytes, bytearray)):
        message = message.decode("utf-8", "replace").strip()
    detail = message or f"result {result}"
    return _login_refusal(detail, detail)


def decode_login_response(raw: str) -> tuple[str, str]:
    if len(raw) < 5 or raw[4] != "1":
        raise MgIndiaApiError("Unexpected TAP login response framing")
    try:
        payload = bytes.fromhex(raw[5:])
    except ValueError as err:
        raise MgIndiaApiError("Invalid TAP login response encoding") from err
    if len(payload) < 4:
        raise MgIndiaApiError("TAP login response is too short")
    dispatcher_len = payload[2] + (payload[3] << 8)
    if not 4 <= dispatcher_len <= len(payload):
        raise MgIndiaApiError("Invalid TAP login dispatcher length")
    # Surface a server-side rejection (bad password, unauthorized account,
    # daily attempt limit) with its real message before attempting to parse a
    # success layout that isn't there.
    error = login_error_from_response(payload)
    if error is not None:
        raise error
    dispatcher = payload[:dispatcher_len]
    app = payload[dispatcher_len:]
    if len(dispatcher) < 50 or len(app) * 8 < 6 + 40 * 7 + 40 * 7:
        raise MgIndiaApiError(
            "Login rejected by MG India server (check phone/password, or the "
            "account may not be authorized for this app)"
        )
    uid = read_fixed_7bit(dispatcher, 300, 14).rjust(50, "0")
    reader = PackedBitReader(app)
    reader.read(6)
    token = reader.read_string(40, 40)
    refresh = reader.read_string(40, 40)
    if token != refresh:
        raise MgIndiaApiError("Login token and refresh token differ")
    return uid, token


# Set while a call has to stay on the older server.
_OLD_SERVER_ONLY: ContextVar[bool] = ContextVar("old_server_only", default=False)
_READ_ERRORS = (MgIndiaApiError, ClientError, TimeoutError, ValueError)


def _on_old_server(method):
    """Keep everything this method calls on the older server too."""

    @wraps(method)
    async def run(self, *args, **kwargs):
        if self.server == "new":
            raise MgIndiaApiError("This call needs MG's older server")
        token = _OLD_SERVER_ONLY.set(True)
        try:
            return await method(self, *args, **kwargs)
        finally:
            _OLD_SERVER_ONLY.reset(token)

    return run


class MgIndiaClient:
    """Client for one MG India account (one or more cars).

    MG India runs two servers. Calls go to the newer one first. A car it does not
    have is moved to the older one for an hour, and for 5 minutes when the newer one
    is down. :meth:`gateway_get` and :meth:`verify_pin` exist on the older server
    only.

    That is ``server="auto"``. With ``"new"`` or ``"old"`` only that server is ever
    contacted. :attr:`server` can be changed between calls, not during one.

    For several cars, run each car's calls inside ``async with
    client.for_vehicle(vin, pin_hash):``, which serializes them on the client.
    Calls made outside it must be serialized by the caller, as before.
    """

    def __init__(
        self,
        session: ClientSession,
        phone: str,
        password: str,
        vin: str | None = None,
        pin_hash: str | None = None,
        *,
        status_timeout: float | None = None,
        server: str = "auto",
    ) -> None:
        self.session = session
        self.phone = normalize_phone(phone)
        self.password = password
        self.vin = vin
        self.pin_hash = pin_hash
        self.device_id = make_device_id(self.phone)
        self.uid: str | None = None
        self.token: str | None = None
        self.vehicle: Vehicle | None = None
        self.capabilities = Capabilities()
        self.last_status: Status | None = None
        self.status_timeout = status_timeout
        self.server = server
        self._event = 1
        self._lock = asyncio.Lock()
        self._per_vin: dict[
            str, tuple[Vehicle | None, Capabilities, Status | None]
        ] = {}
        # VIN -> field -> (value, battery percentage with it, odometer, time) of the
        # last good reading of an electric car.
        self._good: dict[str, dict[str, tuple[Any, float | None, float, float]]] = {}
        # VIN -> time of the Comet reading whose new plug is not believed yet.
        self._new_plug: dict[str, int] = {}
        # (phone, password, error type, error args) of the last definitive login
        # refusal. "new" and "old" are what that server said for good. "auto" is the
        # older server's verdict after the newer one gave an unknown reason, and
        # "only_new" an unknown reason given while only the newer one may be used.
        self._login_rejected: dict[str, tuple[str, str, type, tuple]] = {}
        # Set while the newer server's last answer to a login was a refusal that
        # leaves the decision to the older one: (phone, None) for an account it does
        # not have, (phone, password) for a reason this client does not recognise.
        self._new_refused: tuple[str, str | None] | None = None
        # (phone, monotonic time until which ``server="new"`` does not log in again)
        # after the newer server said it does not have the account.
        self._not_registered: tuple[str, float] | None = None
        self._new_token: str | None = None
        self._new_logins = 0
        self._new_cars: dict[str, Vehicle] = {}
        # VIN -> monotonic time until which it stays on the older server. The None
        # entry is set before any car is known and counts for all of them.
        self._old_until: dict[str | None, float] = {}

    @property
    def server(self) -> str:
        """Which server to use: ``"auto"``, ``"new"`` or ``"old"``."""
        return self._server

    @server.setter
    def server(self, value: str) -> None:
        if value not in SERVERS:
            raise ValueError(f"server must be one of {SERVERS}")
        self._server = value

    @asynccontextmanager
    async def for_vehicle(
        self, vin: str, pin_hash: str | None = None, *, server: str | None = None
    ) -> AsyncIterator[MgIndiaClient]:
        """Hold the client for one car: binds ``vin``/``pin_hash`` and that car's
        cached ``vehicle``/``capabilities``, saving them back on exit. ``server``
        replaces the client's own setting inside the block."""
        async with self._lock:
            own_server = self.server
            if server is not None:
                self.server = server
            self.vin, self.pin_hash = vin, pin_hash
            self.vehicle, self.capabilities, self.last_status = self._per_vin.get(
                vin, (None, Capabilities(), None)
            )
            try:
                yield self
            finally:
                self._per_vin[vin] = (self.vehicle, self.capabilities, self.last_status)
                self.server = own_server

    @property
    def has_pin(self) -> bool:
        return bool(self.pin_hash)

    def reset_login_rejection(self) -> None:
        """Let login() try the same credentials again, on the newer server first.

        Call only after the user re-entered and confirmed them (for example a
        reauthentication form), never on a timer or retry loop.
        """
        self._login_rejected.clear()
        self._new_refused = None
        self._not_registered = None
        self._old_until.clear()

    def _reason(self, value: Any) -> str | None:
        """Server text for an error, also hiding this client's own credentials and session."""
        password = self.password or ""
        return _safe_reason(
            value,
            secrets=(
                password,
                password[:PASSWORD_MAX_LEN],
                self.token,
                self._new_token,
                self.uid,
                self.phone,
                self.device_id,
                self.pin_hash,
                self.vin,
            ),
        )

    def _next_event(self) -> int:
        self._event = (self._event + 1) & 0x7FFFFFFF
        return self._event

    def _build_login_body(self) -> str:
        dispatcher = bytearray.fromhex(LOGIN_DISPATCHER_TEMPLATE_HEX)
        app = encode_login_app(self.password, self.device_id)
        set_fixed_7bit(dispatcher, 48, self.phone.rjust(50, "0"))
        set_msb_bits(dispatcher, 419, 32, int(time.time()))
        dispatcher[-7:-3] = (len(app) * 2).to_bytes(4, "big")
        dispatcher[-3] = 1
        dispatcher[-2:] = (160).to_bytes(2, "big")
        payload = bytes(dispatcher) + app
        raw_without_length = "1" + payload.hex().upper()
        return f"{len(raw_without_length) + 4:04X}{raw_without_length}"

    # --- newer server: routing, login and requests ------------------------------

    def _new_paused(self) -> bool:
        """True while calls go to the older server without asking the newer one."""
        if self.server != "auto":
            return self.server == "old"
        until = max(self._old_until.get(self.vin, 0), self._old_until.get(None, 0))
        return time.monotonic() < until

    def _use_old_server(self, err: UseOldServer | None = None) -> None:
        """Move the bound car to the older server, or raise if that is not allowed.

        Without ``err`` the newer server works but does not have the car.
        """
        outage = err is not None and err.outage
        if self.server == "new":
            raise MgIndiaApiError(
                "MG's newer server is not available"
                if err is None or outage
                else "This account is not on MG's newer server"
            ) from err
        self._old_until[self.vin] = time.monotonic() + (
            OUTAGE_SECONDS if outage else OLD_SERVER_SECONDS
        )

    async def _on_new_server(self) -> bool:
        """True when the newer server serves the bound car."""
        if _OLD_SERVER_ONLY.get():
            return False
        if not self.vin:
            await self.vehicles()
        if not self.vin and self.server == "new":
            self._use_old_server()  # raises
        if not self.vin or self._new_paused():
            return False
        if self.vin not in self._new_cars:
            try:
                await self._new_list()
            except UseOldServer as err:
                self._use_old_server(err)
                return False
            if self.vin not in self._new_cars:
                self._use_old_server()
                return False
        return True

    def _refused(self, key: str) -> bool:
        latched = self._login_rejected.get(key)
        return bool(latched) and latched[:2] == (self.phone, self.password)

    def _raise_if_refused(self, *keys: str) -> None:
        for key in keys:
            if self._refused(key):
                # The server already refused these credentials; each POST costs a daily attempt.
                _, _, kind, args = self._login_rejected[key]
                raise kind(*args)

    async def _new_login(self) -> None:
        only_new = self.server == "new"
        self._raise_if_refused("new", "only_new" if only_new else "auto")
        if self._refused("only_new"):
            self._new_refused = (self.phone, self.password)
            raise UseOldServer("MG's newer server refused the login", outage=False)
        if only_new and self._not_registered:
            phone, until = self._not_registered
            if phone == self.phone and time.monotonic() < until:
                raise UseOldServer("The account is not on MG's newer server", outage=False)
        self._new_refused = None
        # Trimmed like on the older server, so a longer stored password keeps working.
        form = newserver.login_form(self.phone, self.password[:PASSWORD_MAX_LEN])
        try:
            reply = await self._new_send("POST", newserver.LOGIN_PATH, form=form)
        except UseOldServer as err:
            err.maybe_sent = False  # a login is not a command
            raise
        credentials = (self.phone, self.password)
        token = reply.data.get("access_token") if isinstance(reply.data, dict) else None
        if reply.code == 0 and token:
            self._new_token = str(token)
            self._new_logins += 1
            self._not_registered = None
            if self._refused("auto"):
                del self._login_rejected["auto"]  # the newer server takes them now
            return
        if reply.code in (0, newserver.CODE_UNAVAILABLE):
            raise UseOldServer("MG's newer server is not available")
        if reply.code == newserver.CODE_NOT_REGISTERED:
            self._new_refused = (self.phone, None)
            if only_new:
                self._not_registered = (self.phone, time.monotonic() + OLD_SERVER_SECONDS)
            raise UseOldServer("The account is not on MG's newer server", outage=False)
        # Matched as MG wrote it: hiding the password can hide the reason too.
        message = reply.message if isinstance(reply.message, str) else ""
        if _MFA_TEXT.search(message) or _REFUSED_TEXT.search(message):
            error = _login_refusal(message, self._reason(message) or "")
            self._login_rejected["new"] = (*credentials, type(error), error.args)
            self._login_rejected.pop("auto", None)
            raise error
        self._new_refused = credentials
        if only_new:
            detail = self._reason(message) or f"code {reply.code}"
            error = _login_refusal(message, detail)
            self._login_rejected["only_new"] = (*credentials, type(error), error.args)
            raise error
        raise UseOldServer("MG's newer server refused the login", outage=False)

    async def _new_send(
        self,
        method: str,
        path: str,
        *,
        event_id: str | None = None,
        **request: Any,
    ) -> newserver.Reply:
        """Send a request, and once more if the server itself failed."""
        request["event_id"] = event_id
        command = path == newserver.CONTROL_PATH and event_id == "0"
        repeated = False
        while True:
            if command and request["body"]["vin"] != newserver.hash_vin(self.vin or ""):
                raise MgIndiaApiError(VIN_CHANGED)
            try:
                return await newserver.call(self.session, method, path, **request)
            except UseOldServer as err:
                # A command that may have arrived is never sent again, and a login
                # that got an answer may have cost one of the day's attempts.
                if (
                    repeated
                    or (command and err.maybe_sent)
                    or (path == newserver.LOGIN_PATH and err.client_error)
                ):
                    raise
            repeated = True
            await asyncio.sleep(STATUS_DELAY)

    async def _new_call(
        self,
        method: str,
        path: str,
        *,
        event_id: str | None = None,
        may_login: bool = True,
        **request: Any,
    ) -> newserver.Reply:
        """A signed-in request; signs in again once when the session has ended."""
        if not self._new_token:
            await self._new_login()
        for repeated in (False, True):
            reply = await self._new_send(
                method, path, token=self._new_token, event_id=event_id, **request
            )
            if not reply.signed_out:
                return reply
            if repeated or not may_login:
                break
            await self._new_login()
            event_id = event_id and "0"  # an event id belongs to its session
        raise MgIndiaApiError("Gateway session remains invalid after login")

    def _raise_for_code(self, reply: newserver.Reply, unreachable: str) -> None:
        if reply.code == newserver.CODE_CAR_NOT_REACHED:
            raise MgIndiaVehicleUnreachable(unreachable)
        if reply.code in (newserver.CODE_UNAVAILABLE, newserver.CODE_NOT_REGISTERED):
            raise UseOldServer(
                "MG's newer server is not available",
                outage=reply.code == newserver.CODE_UNAVAILABLE,
            )
        if reply.code != 0:
            raise self._gateway_error(reply.code, reply.message)

    async def _new_list(self) -> list[Vehicle]:
        reply = await self._new_call("GET", "/vehicle/list")
        self._raise_for_code(reply, "Vehicle list was not ready")
        cars = [parse_vehicle(x) for x in _as_list(reply.data) if isinstance(x, dict)]
        self._new_cars = {car.vin: car for car in cars}
        return cars

    async def _new_read(
        self, path: str, params: dict[str, str], deadline: float, unreachable: str
    ) -> Any:
        """Ask the car, then repeat with the event id until its answer is there."""
        event_id, retried = "0", False
        if not self._new_token:
            await self._new_login()
        logins = self._new_logins
        while True:
            try:
                reply = await self._new_call(
                    "GET",
                    path,
                    params=params,
                    event_id=event_id,
                    may_login=self._new_logins == logins,  # once per reading
                )
            except UseOldServer as err:
                # MG accepted the call, so a late answer means a slow car.
                if not err.timed_out or event_id == "0":
                    raise
            else:
                if reply.code == newserver.CODE_CAR_NOT_REACHED and not retried:
                    event_id, retried = "0", True
                    continue
                self._raise_for_code(reply, unreachable)
                if reply.data is not None:
                    return reply.data
                event_id = reply.event_id or event_id
            if time.monotonic() + NEW_POLL_DELAY > deadline:
                raise MgIndiaVehicleUnreachable(unreachable)
            await asyncio.sleep(NEW_POLL_DELAY)

    async def _new_reading(
        self, car: Vehicle, path: str, budget: float, unreachable: str, **params: str
    ) -> dict[str, Any]:
        """A live reading without placeholders; a filler reply is asked again once."""
        deadline = time.monotonic() + budget
        params = {"vin": newserver.hash_vin(car.vin), **params}
        for _ in range(2):
            data = newserver.clean(
                await self._new_read(path, params, deadline, unreachable)
            )
            if not newserver.is_filler(data, time.time()):
                return data
        raise MgIndiaVehicleUnreachable(unreachable)

    async def _new_status(self, include_charge: bool) -> Status:
        car = self._new_cars[self.vin]
        data = await self._new_reading(
            car,
            "/vehicle/status",
            STATUS_ATTEMPTS * STATUS_DELAY
            if self.status_timeout is None
            else self.status_timeout,
            "Vehicle status was not ready after polling",
            vehStatusReqType="2",
        )
        status = parse_status(
            newserver.old_status(data), tyre_psi_per_unit=tyre_psi_per_unit(car)
        )
        if include_charge:
            try:
                charge = await self._new_charge(car)
            except MgIndiaApiError:
                pass  # the status is good without the optional charging read
            else:
                if status.range_km is not None:
                    # A Comet's charging reply gives another range once unplugged.
                    charge = replace(charge, range_km=status.range_km)
                status = replace(status, charge=charge)
        if self.vin != car.vin:
            raise MgIndiaApiError("VIN changed during polling")
        status.server = "new"
        return self._keep_good(status, car)

    async def _new_charge(self, car: Vehicle) -> ChargeStatus:
        unavailable = "Charging status was not available after polling"
        try:
            data = await self._new_reading(
                car,
                "/vehicle/charging/status",
                CHARGE_ATTEMPTS * STATUS_DELAY,
                unavailable,
            )
            return newserver.old_charge(data)
        except (MgIndiaVehicleUnreachable, KeyError, TypeError) as err:
            raise ChargingStatusUnavailable(unavailable) from err

    async def _new_control(
        self, name: str, typ: int, params: list[tuple[int, bytes]], vin: str | None
    ) -> None:
        """Send one command and wait for its result. MG accepts it at most once.

        :raises UseOldServer: the server failed before it could accept the command.
        :raises MgIndiaCommandIndeterminate: no clear answer after sending it.
        """
        body = {
            "rvcParams": [
                {"paramId": i, "paramValue": base64.b64encode(value).decode()}
                for i, value in params
            ]
            or None,
            "rvcReqType": str(typ),
            "vin": newserver.hash_vin(vin or ""),
        }
        unclear = f"{name} completion is unknown"
        deadline = time.monotonic() + CONTROL_ATTEMPTS * CONTROL_DELAY
        event_id = "0"
        while True:
            accepted = event_id != "0"
            try:
                reply = await self._new_call(
                    "POST",
                    newserver.CONTROL_PATH,
                    body=body,
                    event_id=event_id,
                    may_login=not accepted,  # starting over would send it again
                )
            except UseOldServer as err:
                if accepted or err.maybe_sent:
                    raise MgIndiaCommandIndeterminate(unclear) from err
                raise
            except MgIndiaApiError as err:
                if accepted:
                    raise MgIndiaCommandIndeterminate(unclear) from err
                raise
            if reply.code == newserver.CODE_REFUSED:
                raise MgIndiaCommandRefused(
                    f"{name} was refused",
                    code=reply.code,
                    reason=self._reason(reply.message),
                )
            try:
                self._raise_for_code(reply, f"{name} could not reach the vehicle")
            except MgIndiaApiError as err:
                # Only these two say for sure that nothing was started.
                if not accepted and isinstance(
                    err, (MgIndiaVehicleUnreachable, UseOldServer)
                ):
                    raise
                raise MgIndiaCommandIndeterminate(
                    f"{unclear} (MG code {reply.code})"
                ) from err
            result = reply.data if isinstance(reply.data, dict) else {}
            status = _command_byte(result.get("rvcReqSts"))
            if status == 2:
                return
            if status not in (None, 1):
                failure = result.get("failureType")
                raise MgIndiaCommandRefused(
                    f"{name} failed: status {status}",
                    code=status,
                    reason=self._reason(reply.message)
                    if reply.message != "success"
                    else None,
                    failure_type=failure if type(failure) is int and 0 <= failure <= 255 else None,
                )
            event_id = reply.event_id or event_id
            if event_id == "0":
                raise MgIndiaCommandIndeterminate(f"{name} completion unknown: no polling cursor")
            if time.monotonic() + NEW_POLL_DELAY > deadline:
                raise MgIndiaCommandIndeterminate(f"{name} did not complete")
            await asyncio.sleep(NEW_POLL_DELAY)

    # --- login -------------------------------------------------------------------

    async def login(self) -> None:
        """Sign in to the newer server, or to the older one when that is in use."""
        if not _OLD_SERVER_ONLY.get() and not self._new_paused():
            try:
                return await self._new_login()
            except UseOldServer as err:
                self._use_old_server(err)
        if self.server == "auto":
            # What the newer server refused for good is not tried here either.
            self._raise_if_refused("new", "auto")
        credentials = (self.phone, self.password)
        try:
            self._raise_if_refused("old")
            await self._old_login()
        except MgIndiaLoginRejected as err:
            verdict = (*credentials, type(err), err.args)
            self._login_rejected["old"] = verdict
            if self.server == "old":
                raise
            if self._new_refused not in (credentials, (self.phone, None)):
                # The newer server did not refuse them, so they may well be right.
                raise MgIndiaApiError(
                    "MG's newer server is not available and the older one does not "
                    "accept this account"
                ) from None
            if self._new_refused == credentials:
                self._login_rejected["auto"] = verdict
                self._login_rejected.pop("new", None)
            raise

    async def _old_login(self) -> None:
        last_error: Exception | None = None
        for attempt in range(LOGIN_ATTEMPTS):
            body = self._build_login_body()
            headers = {
                "User-Agent": USER_AGENT,
                "Content-Type": "text/plain",
                "Accept": "*/*",
                "Accept-Language": "en-US;q=1",
                "APP-SIGNATURE": tap_signature(body),
                "SIGNATURE": "1",
            }
            async with self.session.post(
                TAP_LOGIN_URL, data=body, headers=headers, timeout=30
            ) as response:
                text = await response.text()
                if response.status >= 400:
                    last_error = MgIndiaApiError(
                        f"Login failed: HTTP {response.status}"
                    )
                else:
                    try:
                        self.uid, self.token = decode_login_response(text)
                        return
                    except MgIndiaLoginRejected:
                        # Server gave a definitive verdict (bad password,
                        # unregistered, daily-limit). Each POST counts against
                        # the daily attempt quota - do NOT retry, surface it now.
                        raise
                    except (MgIndiaApiError, ValueError) as err:
                        last_error = err
            if attempt < LOGIN_ATTEMPTS - 1:
                await asyncio.sleep(LOGIN_DELAY)
        raise MgIndiaApiError(
            "Login failed after retrying transient TAP response"
        ) from last_error

    # --- older server ------------------------------------------------------------

    def _gateway_error(self, code: Any, message: Any) -> MgIndiaServerError:
        # Only a bounded machine code reaches str(); server text stays in the opt-in reason.
        if not (
            (type(code) is int and abs(code) < 2**31)
            or (isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", code))
        ):
            code = None
        return MgIndiaServerError(
            f"Gateway error code {code}", code=code, reason=self._reason(message)
        )

    @_on_old_server
    async def gateway_get(
        self, path: str, params: dict[str, Any] | None = None, *, _session_retry: bool = True
    ) -> dict[str, Any]:
        if not self.token or not self.uid:
            await self.login()
        clean_path = "/" + path.lstrip("/")
        query = urlencode(params or {})
        signing_path = clean_path + (f"?{query}" if query else "")
        timestamp = str(int(time.time() * 1000))
        content_type = "application/json"
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": content_type,
            "APP-CONTENT-ENCRYPTED": "1",
            "APP-LANGUAGE-TYPE": "en-us",
            "APP-LOGIN-TOKEN": self.token or "",
            "APP-USER-ID": self.uid or "",
            "APP-SEND-DATE": timestamp,
            "APP-VERIFICATION-STRING": gateway_signature(
                signing_path, timestamp, content_type
            ),
            "ORIGINAL-CONTENT-TYPE": content_type,
        }
        async with self.session.get(
            GATEWAY_BASE + clean_path, params=params, headers=headers, timeout=30
        ) as response:
            text = await response.text()
            if response.status >= 400:
                raise MgIndiaApiError(
                    f"Gateway {clean_path} failed: HTTP {response.status}"
                )
            headers_out = response.headers
        parsed = json.loads(decrypt_gateway_body(text, headers_out))
        if parsed.get("code") in GATEWAY_SESSION_INVALID_CODES:
            if not _session_retry:
                raise MgIndiaApiError("Gateway session remains invalid after login")
            await self.login()
            return await self.gateway_get(path, params, _session_retry=False)
        code = parsed.get("code")
        if code not in (0, None):
            raise self._gateway_error(code, parsed.get("message"))
        return parsed

    async def _list_vehicles(self) -> list[Vehicle]:
        new: list[Vehicle] | None = None
        if not _OLD_SERVER_ONLY.get() and not self._new_paused():
            try:
                new = await self._new_list()
            except UseOldServer as err:
                self._use_old_server(err)
            else:
                if self.vin in self._new_cars:
                    return new
                if self.vin:
                    self._use_old_server()
                    new = None
                elif self.server == "new":
                    return new
        try:
            data = await self.gateway_get("/vehicle/userVinList")
            old = [parse_vehicle(x) for x in _as_list(data) if isinstance(x, dict)]
        except Exception:
            if new is None:
                raise
            old = []  # the newer server answered, that is enough
        new = new or []
        known = {vehicle.vin for vehicle in new}
        return new + [vehicle for vehicle in old if vehicle.vin not in known]

    async def vehicles(self) -> list[Vehicle]:
        """The cars of the account.

        With a VIN set: the list of the server that has that car. Without one: the
        cars of both servers, and the first one gets selected.
        """
        operation_vin = self.vin
        vehicles = await self._list_vehicles()
        if self.vin != operation_vin:
            raise MgIndiaApiError("VIN changed during vehicle discovery")
        if operation_vin:
            self.vehicle = next((v for v in vehicles if v.vin == operation_vin), None)
            if self.vehicle is None:
                raise MgIndiaApiError("Configured vehicle is absent from the account")
        elif vehicles:
            self.vehicle = vehicles[0]
            self.vin = self.vehicle.vin
        return vehicles

    async def refresh_capabilities(self) -> Capabilities:
        if await self._on_new_server():
            # It has none of the pages below. The flags in its vehicle list are
            # confirmed for the Tomahawk only.
            car = self._new_cars[self.vin]
            codes = ("S61", "S35", "BOOT", "CTRLBOOT", "WINDOW", "T11", "SEATVENT")
            flags = {code: _vehicle_config(car, code) for code in codes}
            self.capabilities = discover_capabilities(
                [{"configuration": flags}] if is_tomahawk(car) else []
            )
            return self.capabilities
        if not self.vin:
            await self.vehicles()
        operation_vin = self.vin
        payloads = []
        for path in (
            "/vehicle/feature/list",
            "/vehicle/service/subscription",
            "/navi/vehicle/co2info",
            "/navi/vehicle/co2info/supplementInfo",
        ):
            try:
                payloads.append(await self.gateway_get(path, {"vin": operation_vin}))
            except MgIndiaLoginRejected:
                raise
            except Exception:
                pass
        if self.vin != operation_vin:
            raise MgIndiaApiError("VIN changed during capability discovery")
        # The command has only been tried on the Tomahawk, on the newer server.
        self.capabilities = replace(discover_capabilities(payloads), ventilated_seats=False)
        return self.capabilities

    async def _post_tap_frame(self, body: str, error_label: str) -> str:
        """POST a pre-built TAP frame to the status endpoint, returning the body."""
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": "text/plain",
            "Accept": "*/*",
            "Accept-Language": "en-US;q=1",
            "SIGNATURE": "1",
            "APP-SIGNATURE": tap_signature(body),
        }
        async with self.session.post(
            TAP_STATUS_URL, data=body, headers=headers, timeout=30
        ) as response:
            text = await response.text()
            if response.status >= 400:
                raise MgIndiaApiError(f"{error_label} failed: HTTP {response.status}")
        return text

    async def _post_status_frame(self, event_id: int, error_label: str) -> str:
        """POST the messageID=1 status request (the 195-byte full-status frame)."""
        body = encode_status_request(
            self.uid or "0" * 50,
            self.token or "0" * 40,
            self.vin or "",
            event_id,
        )
        return await self._post_tap_frame(body, error_label)

    async def _post_charge_frame(self, event_id: int, error_label: str) -> str:
        """POST the messageID=8 charge request (the charging frame).

        A distinct request from the status one: the status request never elicits
        the charging frame (verified from captured traffic and live), so charging
        is polled with this separate request.
        """
        body = encode_charge_status_request(
            self.uid or "0" * 50,
            self.token or "0" * 40,
            self.vin or "",
            event_id,
        )
        return await self._post_tap_frame(body, error_label)

    async def _poll_request(
        self,
        post: Callable[[int, str], Awaitable[str]],
        want: Callable[[dict[str, Any] | None, ChargeStatus | None], Any],
        label: str,
        *,
        unavailable_results: tuple[int, ...] = (),
        tolerate_framing_errors: bool = False,
        operation_vin: str | None = None,
        charge: bool = False,
    ) -> Any:
        """Poll one TAP request type to completion.

        ``post(event_id, label)`` sends the request; ``want(status, charge)`` picks
        the frame this poll is after from the decoded response, returning ``None``
        until it arrives. Advances the event cursor from each response and honours
        the poll budget, re-logging in once on an invalid session. A dispatcher
        result in ``unavailable_results`` means the server will not serve this frame
        to the account (e.g. charging that is gated to the owner) and returns
        ``None`` rather than raising. ``tolerate_framing_errors`` retries malformed
        responses within the poll budget; it is only enabled for the charge request,
        where this transient response has been observed.

        :returns: the wanted frame, or ``None`` if the budget expired without it or
            the server declined to serve it.
        :raises MgIndiaApiError: on any other non-pending dispatcher result, or a
            session that stays invalid across a re-login.
        :raises ValueError: on malformed responses unless framing-error tolerance is
            enabled for this request. ``charge`` selects the fixed charging budget
        (``CHARGE_ATTEMPTS``) instead of the status one.
        """
        attempts = (
            CHARGE_ATTEMPTS
            if charge
            else STATUS_ATTEMPTS
            if self.status_timeout is None
            else max(1, math.ceil(self.status_timeout / STATUS_DELAY))
        )
        for login_attempt in range(2):
            event_id = 0
            for attempt in range(attempts):
                if self.vin != operation_vin:
                    raise MgIndiaApiError("VIN changed during polling")
                text = await post(event_id, label)
                try:
                    dispatcher, status_payload, charge = decode_status_and_charge(
                        text
                    )
                except ValueError:
                    if not tolerate_framing_errors:
                        raise
                    # An occasional malformed/empty framing (seen on a cold charge
                    # poll) is a transient blip, not a fault: keep polling within
                    # the budget rather than aborting the whole call.
                    if attempt < attempts - 1:
                        await asyncio.sleep(STATUS_DELAY)
                    continue
                if dispatcher.get("vin") not in (None, operation_vin):
                    raise MgIndiaApiError("TAP response vehicle does not match request")
                result = dispatcher.get("result", 0)
                if result == STATUS_RESULT_SESSION_INVALID:
                    if login_attempt == 0:
                        await self.login()
                        break
                    raise MgIndiaApiError(f"TAP {label.lower()} session is invalid")
                if result in unavailable_results:
                    return None
                if result not in STATUS_RESULT_PENDING:
                    raise MgIndiaServerError(
                        f"{label} failed: result {result}",
                        code=result,
                        reason=self._reason(dispatcher.get("errorMessage")),
                    )
                frame = want(status_payload, charge)
                if frame is not None:
                    return frame
                event_id = dispatcher.get("eventID", event_id)
                if attempt < attempts - 1:
                    await asyncio.sleep(STATUS_DELAY)
            else:
                # Budget spent on a healthy session without the frame.
                return None
        return None

    @_on_old_server
    async def _poll_status_and_charge(
        self, *, need_status: bool, need_charge: bool, label: str
    ) -> tuple[Status | None, ChargeStatus | None]:
        """Poll for the status and/or charging frame, collecting what was asked.

        The 195-byte full-status frame and the charging frame answer
        different TAP requests (the messageID=1 status request vs. the messageID=8
        charge request), and the vehicle serves a single outstanding request per
        session -- so the two cannot be interleaved: a charge request sent mid-poll
        cancels the status job, and vice versa (matching how the app polls one to
        completion before the other). Each wanted frame is therefore polled to
        completion in turn -- the status request first, then the charge request --
        each on its own event cursor and poll budget. Either element of the
        returned pair is ``None`` when that frame did not arrive; the callers turn a
        missing *required* frame into their own error, so this stays the single
        place the poll orchestration lives.

        :raises MgIndiaApiError: on a non-pending dispatcher result or a session
            that stays invalid across a re-login -- protocol/session faults, never
            reported as "no data".
            A server result refusing the charge read after a decoded status
            leaves the charge ``None`` instead.
        """
        operation_vin = self.vin
        if not self.token:
            await self.login()
        if operation_vin is None:
            await self.vehicles()
            operation_vin = self.vin
        if need_charge:
            await self._find_car()
        status_obj: Status | None = None
        charge_obj: ChargeStatus | None = None
        if need_status:
            payload = await self._poll_request(
                self._post_status_frame,
                lambda status, _charge: status,
                label,
                operation_vin=operation_vin,
            )
            if payload is None:
                # A current status frame is required before charging is polled.
                return None, None
            status_obj = parse_status(
                payload, tyre_psi_per_unit=tyre_psi_per_unit(self._car())
            )
            status_obj.server = "old"
        if need_charge:
            try:
                charge_obj = await self._poll_request(
                    self._post_charge_frame,
                    lambda _status, charge: charge,
                    label,
                    unavailable_results=CHARGE_RESULT_UNAVAILABLE,
                    tolerate_framing_errors=True,
                    operation_vin=operation_vin,
                    charge=True,
                )
            except MgIndiaServerError:
                # Status is already decoded; a server refusal of the optional charge read must not discard it.
                if status_obj is None:
                    raise
        if self.vin != operation_vin:
            raise MgIndiaApiError("VIN changed during polling")
        return status_obj, charge_obj

    def _car(self) -> Vehicle | None:
        """The bound car, as far as a vehicle list has shown it."""
        if self.vehicle and self.vehicle.vin == self.vin:
            return self.vehicle
        return self._new_cars.get(self.vin or "")

    async def _find_car(self) -> None:
        """With ``server="old"``, read the list if the bound car's model is unknown.

        The battery energy and the Comet's AC need it, and no other call reads it.
        """
        if self.server == "old" and self._car() is None:
            with suppress(*_READ_ERRORS):
                await self.vehicles()

    def _same_car(self, vin: str | None) -> None:
        if self.vin != vin:
            raise MgIndiaApiError(VIN_CHANGED)

    async def status(self, *, include_charge: bool = False) -> Status:
        """Full vehicle status, optionally with the EV charging frame attached.

        The full status and the charging frame answer different requests, so
        ``include_charge`` decides whether the charge request is issued at all:

        - ``False`` (the default): poll only the status request and return the
          moment the status frame arrives -- the cheap path an ICE vehicle or a
          status-only refresh wants. :attr:`~..models.Status.charge` is always
          ``None`` here (the charge request is never sent).
        - ``True``: after the status frame, also poll the charge request in the
          same call and attach the charging frame when it arrives -- the path an
          EV caller that needs both each refresh (e.g. Home Assistant) wants,
          without a second, separate call.

        :attr:`~..models.Status.charge` is ``None`` when no charging frame
        arrived -- a routine outcome (``include_charge`` off, a non-EV, an
        idle/unplugged vehicle, or a secondary account whose charging the older
        server disables), not an error. Use :meth:`charge_status` when a missing
        charging frame should raise instead.

        A parked electric car now and then sends a battery level of 0, a range that
        is far too low, or a plug that is not there. The last good value of that car
        then stays, for up to 24 hours. ``raw`` keeps what the car sent.

        Right after a drive, or while the car is on, a range far below the last one
        is replaced by that one, lowered with the battery level, for up to an hour.

        A battery energy of 0 above 5 % is replaced by the last good one of the
        parked car, together with the energy used since the last charge. Without
        one, both are None.

        A Comet sends its GPS speed in whole km/h; ``gps.speed_kmh`` allows for that.

        :param include_charge: also poll for and attach the charging frame.
        :returns: the vehicle status, with :attr:`~..models.Status.charge` set
            when a charging frame was seen.
        :raises MgIndiaVehicleUnreachable: if the car does not answer in time.
        :raises MgIndiaApiError: on session and protocol failures.
        """
        if await self._on_new_server():
            try:
                self.last_status = await self._new_status(include_charge)
                return self.last_status
            except UseOldServer as err:
                self._use_old_server(err)
        status_obj, charge_obj = await self._poll_status_and_charge(
            need_status=True, need_charge=include_charge, label="Status"
        )
        if status_obj is None:
            raise MgIndiaVehicleUnreachable("Vehicle status was not ready after polling")
        if charge_obj is not None:
            status_obj = replace(status_obj, charge=charge_obj)
        self.last_status = self._keep_good(status_obj, self._car())
        return self.last_status

    def _keep_good(self, status: Status, car: Vehicle | None) -> Status:
        """``status`` with its wrong values replaced and its battery energy corrected.

        A parked electric car now and then sends placeholders for the battery level,
        the range and the plug. The last good value then stays, for up to a day.
        """
        gps = status.gps
        if gps and gps.speed_kmh is not None and is_comet(car):
            # The Comet sends whole km/h, not tenths. Taken from ``raw``, so never twice.
            speed = float(gps.raw["wayPoint"]["speed"])
            status = replace(status, gps=replace(gps, speed_kmh=speed))
        charge = status.charge
        if car is not None and car.is_electric:
            good = self._good.setdefault(car.vin, {})
            now = time.time()
            idle = not (
                status.power_mode_raw
                or status.engine_status_raw
                or (charge is not None and charge.is_charging)
            )

            def last(*names: str) -> tuple[Any, float | None]:
                """The newest of these that still counts, and the percentage with it."""
                for name in sorted(
                    names, key=lambda n: good[n][3] if n in good else 0, reverse=True
                ):
                    if idle and name in good:
                        value, percent, odometer, measured = good[name]
                        if (
                            odometer == status.odometer_km
                            and now - measured <= GOOD_READING_SECONDS
                        ):
                            return value, percent
                return None, None

            sent: dict[str, Any] = {
                "fuel_level": status.fuel_level,
                "range": status.range_km,
            }
            placeholder = False
            if charge is not None:
                sent["soc"] = charge.soc
                sent["charge_range"] = charge.range_km
                sent["plugged_in"] = charge.is_plugged_in
                placeholder = (
                    not charge.charging_voltage
                    and charge._raw.get("chargingCurrent") == PLACEHOLDER_CURRENT
                )
            kept: dict[str, Any] = {}

            # The newer server can send a level of 0 and the right one in a spare field.
            if charge is not None and charge.soc == 0:
                spare = status.raw.get("basicVehicleStatus", status.raw).get("extendedData1")
                fuel = status.fuel_level
                if (
                    type(spare) is int
                    and 1 <= spare <= 100
                    and fuel is not None
                    and abs(spare - fuel) <= 3
                ):
                    sent["soc"] = float(spare)

            last_level = last("soc", "fuel_level")[0]
            level = max(
                (v for v in (sent.get("soc"), status.fuel_level) if v is not None),
                default=None,
            )
            if not level and (last_level is None or last_level > 5):
                level = None  # a 0 that cannot be true
            for name, twin in (("soc", "fuel_level"), ("fuel_level", "soc")):
                value = sent.get(twin) or last(name, twin)[0]
                if name in sent and not sent[name] and value is not None and value > 5:
                    kept[name] = value
            if placeholder and sent["soc"] == 0 and last_level is None:
                kept["soc"] = None

            for name, twin in (("range", "charge_range"), ("charge_range", "range")):
                value, then = last(name, twin)
                if value is None:
                    # Driven on or not idle: the last range, lowered with the level.
                    recent = [good[n] for n in (name, twin) if n in good]
                    if name in sent and recent and not (charge and charge.is_charging):
                        value, then, _, measured = max(recent, key=lambda g: g[3])
                        if (
                            now - measured <= RECENT_RANGE_SECONDS
                            and then
                            and level
                            and level > 5
                            and round(level - then, 1) <= 0
                            and (not sent[name] or sent[name] < 0.7 * value * level / then)
                        ):
                            kept[name] = round(value * level / then)
                    continue
                # A lower percentage lowers the range that can still be believed.
                scale = min(1, level / then) if level and then else 1
                if (
                    name in sent
                    and value is not None
                    and level != 0
                    and (not sent[name] or sent[name] < 0.7 * value * scale)
                    and (
                        level is None
                        or (then is not None and round(abs(level - then), 1) <= 3)
                    )
                ):
                    kept[name] = value

            if placeholder and sent["plugged_in"]:
                kept["plugged_in"] = last("plugged_in")[0] is not False
            elif charge is not None and is_comet(car):
                # A parked Comet now and then reports a plug that is not there, once.
                first = self._new_plug.get(car.vin)
                if not sent["plugged_in"] or last("plugged_in")[0] is not False:
                    self._new_plug.pop(car.vin, None)
                elif first is not None and (status.status_time or 0) > first:
                    del self._new_plug[car.vin]
                else:
                    kept["plugged_in"] = False
                    if status.status_time is not None:
                        self._new_plug[car.vin] = first or status.status_time

            # An energy of 0 cannot be true above 5 %. With it, the energy used
            # since the last charge is all of that charge, so the two go together.
            # Held as sent, before they are scaled to the real pack.
            if charge is not None:
                energy = (charge.battery_energy_kwh, charge.power_usage_since_last_charge_kwh)
                now_level = {**sent, **kept}
                if energy[0]:
                    sent["energy"] = energy
                    previous, then = last("energy")
                    # A parked car cannot gain energy, but a Comet now and then says so.
                    if (
                        is_comet(car)
                        and previous
                        and level is not None
                        and then is not None
                        and level <= then
                        and energy[0] - previous[0] > max(0.3, 0.02 * previous[0])
                    ):
                        kept["energy"] = previous
                elif max(now_level["soc"] or 0, now_level["fuel_level"] or 0) > 5:
                    kept["energy"] = last("energy")[0] or (None, None)

            if status.odometer_km is not None and status.status_time is not None:
                measured = min(status.status_time, now)
                then = last_level if level is None else level
                for name, value in sent.items():
                    if name not in kept and (value or name == "plugged_in"):
                        good[name] = (value, then, status.odometer_km, measured)

            if "fuel_level" in kept:  # may come from the charging reply's tenths
                kept["fuel_level"] = round(kept["fuel_level"])
            sent.update(kept)
            status = replace(
                status, fuel_level=sent["fuel_level"], range_km=sent["range"]
            )
            if charge is not None:
                if "energy" in sent:
                    energy = sent["energy"]
                charge = replace(
                    charge,
                    battery_energy_kwh=energy[0],
                    power_usage_since_last_charge_kwh=energy[1],
                    soc=sent["soc"],
                    range_km=sent["charge_range"],
                    is_plugged_in=sent["plugged_in"],
                )
        if charge is not None:
            # After the level, which a ZS EV needs for it.
            status = replace(status, charge=with_real_energy(charge, car))
        return status

    async def saved_status(self) -> Status:
        """The last reading MG's newer server saved, without waking the car.

        ``is_saved`` is True and ``status_time`` is None, because the time MG gives
        for it is not reliable. It has fewer fields than :meth:`status`, and no fuel
        level or range for a car that is not electric (MG saves wrong ones).
        Placeholders are replaced by the last good value, as in :meth:`status`.

        :raises MgIndiaApiError: if the newer server does not serve this car or has
            no saved reading. The older server has none.
        """
        if not await self._on_new_server():
            raise MgIndiaApiError("The saved status needs MG's newer server")
        car = self._new_cars[self.vin]
        try:
            reply = await self._new_call(
                "GET",
                "/vehicle/status/cache",
                params={"vin": newserver.hash_vin(car.vin), "vehStatusReqType": "2"},
            )
            self._raise_for_code(reply, "Saved status is not available")
        except UseOldServer as err:
            self._use_old_server(err)
            raise MgIndiaApiError("The saved status needs MG's newer server") from err
        data = newserver.clean(reply.data)
        if newserver.is_filler(data, None):
            raise MgIndiaApiError("MG has no saved status for this car")
        data.pop("statusTime", None)
        raw = newserver.old_status(data)
        if not car.is_electric:
            for key in ("fuelLevelPrc", "fuelRange"):
                raw["basicVehicleStatus"].pop(key, None)
        status = parse_status(raw, tyre_psi_per_unit=tyre_psi_per_unit(car))
        return self._keep_good(replace(status, is_saved=True, server="new"), car)

    async def charge_status(self) -> ChargeStatus:
        """EV charging status.

        On the older server this polls the dedicated charge request (messageID=8; see
        :func:`~mg_ismart_india_client.tap.encode_charge_status_request`) and
        returns the first charging frame it sees. When both the status and the
        charging frame are wanted (e.g. a Home Assistant refresh), prefer
        ``status(include_charge=True)``, which gathers both in one call (status
        first, then charge) rather than a separate status call.

        "Plugged in but not charging" is a real frame the vehicle sends, so it
        comes back as an ordinary :class:`~mg_ismart_india_client.models.ChargeStatus`
        with :attr:`~mg_ismart_india_client.models.ChargeStatus.is_charging` False.
        A poll budget that expires without any charging frame therefore means the
        data was not available -- not that the vehicle is idle -- so this raises
        rather than returning a ``None`` a caller could mistake for a known state.
        ``None`` survives only inside the tolerant decoder
        (:func:`~mg_ismart_india_client.tap.decode_charge_status`), where it means
        "this frame is not a charging frame". See that function for the decoded
        fields.

        :returns: the first charging frame the poll observes.
        :raises ChargingStatusUnavailable: if the poll budget expires without a
            charging frame.
        :raises MgIndiaApiError: on session and protocol failures -- none is
            reported as "not charging".
        """
        if await self._on_new_server():
            try:
                car = self._new_cars[self.vin]
                return with_real_energy(await self._new_charge(car), car)
            except UseOldServer as err:
                self._use_old_server(err)
        _, charge_obj = await self._poll_status_and_charge(
            need_status=False, need_charge=True, label="Charge status"
        )
        if charge_obj is None:
            raise ChargingStatusUnavailable(
                "Charging status was not available after polling"
            )
        return with_real_energy(charge_obj, self._car())

    async def snapshot(self) -> Snapshot:
        if not self.vehicle or self.vehicle.vin != self.vin:
            await self.vehicles()
        vehicle = self.vehicle
        if vehicle is None:
            raise MgIndiaApiError("No vehicle is available for a snapshot")
        caps = await self.refresh_capabilities()
        status = await self.status()
        if self.vin != vehicle.vin:
            raise MgIndiaApiError("VIN changed during snapshot")
        return Snapshot(
            vehicle,
            caps,
            status,
        )

    @_on_old_server
    async def verify_pin(self) -> None:
        """Check the control PIN. Only the older server asks for it."""
        if not self.pin_hash:
            raise MgIndiaPinRequired("Control PIN is not configured")
        operation_vin = self.vin
        for login_attempt in range(2):
            if not self.token or not self.uid:
                await self.login()
            if operation_vin is None:
                await self.vehicles()
                operation_vin = self.vin
            uid, token = self.uid, self.token
            body = encode_pin_request(
                uid or "0" * 50,
                token or "0" * 40,
                operation_vin or "",
                self._next_event(),
                self.pin_hash,
            )
            async with self.session.post(
                TAP_LOGIN_URL,
                data=body,
                headers={
                    "User-Agent": USER_AGENT,
                    "Content-Type": "text/plain",
                    "Accept": "*/*",
                    "Accept-Language": "en-US;q=1",
                    "APP-SIGNATURE": tap_signature(body),
                    "SIGNATURE": "1",
                },
                timeout=30,
            ) as response:
                text = await response.text()
                if response.status >= 400:
                    raise MgIndiaApiError(
                        f"PIN verification failed: HTTP {response.status}"
                    )
            try:
                dispatcher = decode_pin_response(text)
            except ValueError as err:
                raise MgIndiaApiError("PIN response could not be decoded") from err
            if dispatcher.get("vin") not in (None, operation_vin):
                raise MgIndiaApiError("PIN response vehicle does not match request")
            result = dispatcher.get("result", 0)
            if result == 0:
                if (self.uid, self.token) != (uid, token):
                    raise MgIndiaApiError("Session changed during PIN verification")
                return
            if result == 2 and login_attempt == 0:
                await self.login()
                continue
            raise MgIndiaServerError(
                f"PIN verification failed: result {result}",
                code=result,
                reason=self._reason(dispatcher.get("errorMessage")),
            )
        raise MgIndiaApiError("PIN verification failed after token refresh")

    @_on_old_server
    async def _control(
        self, name: str, typ: int, params: list[tuple[int, bytes]]
    ) -> None:
        """Send one command through the older server, which needs the PIN."""
        operation_vin = self.vin
        await self.verify_pin()
        if operation_vin is None:
            operation_vin = self.vin
        if self.vin != operation_vin:
            raise MgIndiaApiError("VIN changed during PIN verification")
        uid, token = self.uid, self.token
        event_id = 0
        for attempt in range(CONTROL_ATTEMPTS):
            body = encode_control_request(
                uid or "0" * 50,
                token or "0" * 40,
                operation_vin or "",
                event_id,
                typ,
                params,
            )
            try:
                text = await self._post_tap_frame(body, name)
            except (TimeoutError, MgIndiaApiError, ClientError) as err:
                raise MgIndiaCommandIndeterminate(f"{name} completion is unknown") from err
            try:
                dispatcher, control = decode_control_response(text)
            except (MgIndiaApiError, ValueError) as err:
                raise MgIndiaCommandIndeterminate(
                    f"{name} response could not be decoded"
                ) from err
            result = dispatcher.get("result", 0)
            if result not in STATUS_RESULT_PENDING:
                # Session recovery is verified for reads/PIN, not for commands.
                raise MgIndiaCommandIndeterminate(
                    f"{name} completion unknown: result {result}"
                )
            if dispatcher.get("vin") not in (None, operation_vin):
                raise MgIndiaCommandIndeterminate("Control response vehicle does not match request")
            if control and control.get("rvcReqType") not in (None, bytes([typ])):
                raise MgIndiaCommandIndeterminate("Control response type does not match request")
            if control:
                status = control.get("rvcReqSts")
                if status == b"\x02":
                    return
                if status not in (None, b"\x01"):
                    failure = control.get("failureType")
                    raise MgIndiaServerError(
                        f"{name} failed: status {status!r}",
                        code=status[0] if isinstance(status, (bytes, bytearray)) and len(status) == 1 else None,
                        reason=self._reason(dispatcher.get("errorMessage")),
                        failure_type=failure if type(failure) is int and 0 <= failure <= 255 else None,
                    )
            event_id = dispatcher.get("eventID", event_id)
            if not event_id:
                raise MgIndiaCommandIndeterminate(f"{name} completion unknown: no polling cursor")
            if attempt < CONTROL_ATTEMPTS - 1:
                await asyncio.sleep(CONTROL_DELAY)
        raise MgIndiaCommandIndeterminate(f"{name} did not complete")

    async def _reached(
        self,
        target: tuple[str | tuple[str, ...], bool | int],
        vin: str | None,
        since: float | None = None,
    ) -> bool | None:
        """Whether a fresh status of ``vin`` shows the wanted state, or None if it
        proves nothing.

        ``target`` is a :class:`Status` field, or several, and the value wanted of
        each. A reading counts as a success when it is newer than ``since`` (default: this check), and as a
        failure only when it is newer than this check.
        """
        if self.vin != vin:
            return None
        started = time.time()
        try:
            status = await self.status()
        except _READ_ERRORS:
            return None
        names = (target[0],) if isinstance(target[0], str) else target[0]
        measured = status.status_time
        states = [getattr(status, name) for name in names]
        # A car that is off leaves the seat ventilation out: it is off as well.
        if names[0] in SEAT_VENT_FIELDS.values() and status.power_mode_raw == 0:
            states = [state or 0 for state in states]
        if self.vin != vin or measured is None or None in states:
            return None
        if measured > time.time() + CLOCK_AHEAD_SECONDS:
            return None
        # parse_status reads some open driver windows as closed. That is no proof.
        if (
            "driver_window_open" in names
            and status.driver_window_open is False
            and status.raw.get("basicVehicleStatus", status.raw).get("driverWindow")
        ):
            return None
        if all(state == target[1] for state in states):
            return True if measured > (since or started) else None
        return False if measured > started else None

    async def _command(
        self,
        name: str,
        typ: int,
        params: list[tuple[int, bytes]],
        target: tuple[str | tuple[str, ...], bool | int] | None = None,
        *,
        check_seconds: float = 0,
        check_any_error: bool = False,
        vin: str | None = None,
    ) -> bool:
        """Run a command on the newer server, or on the older one if that must be.

        It goes on to the older server only when the newer one surely did not accept
        it; a command that may have reached MG is never sent again. After an unclear
        outcome (or any error, with ``check_any_error``) a fresh status with the
        ``target`` state counts as success; it is looked for again for up to
        ``check_seconds``. Nothing is sent if the bound car is no
        longer ``vin`` (default: the car bound now).

        :returns: True if a status already proved the target state.
        """
        vin = vin or self.vin
        if not vin:
            await self.vehicles()
            vin = self.vin
        on_new_server = await self._on_new_server()
        sent_at = time.time() if on_new_server else None
        try:
            if on_new_server:
                try:
                    await self._new_control(name, typ, params, vin)
                    return False
                except UseOldServer as err:
                    self._same_car(vin)
                    if self.server == "new":
                        target = None  # surely not accepted, so there is nothing to check
                    self._use_old_server(err)
                    sent_at = None
            self._same_car(vin)
            await self._control(name, typ, params)
            return False
        except MgIndiaPinRequired:
            raise  # nothing was sent
        except _READ_ERRORS as err:
            if target and (
                check_any_error or isinstance(err, MgIndiaCommandIndeterminate)
            ):
                deadline = check_seconds and time.monotonic() + check_seconds
                while True:
                    if await self._reached(target, vin, sent_at):
                        return True
                    if not deadline or time.monotonic() + MOVE_CHECK_DELAY > deadline:
                        break
                    await asyncio.sleep(MOVE_CHECK_DELAY)
            raise err from err.__cause__

    async def control_climate(self, on: bool) -> None:
        params = (
            [(19, b"\x03"), (20, b"\x03"), (255, b"\x00")]
            if on
            else [(19, b"\x00"), (20, b"\x00"), (255, b"\x00")]
        )
        target = ("climate_running", bool(on))
        vin, comet = self.vin, False
        if on:
            await self._on_new_server()  # also finds out which car this is
            await self._find_car()
            vin = vin or self.vin
            self._same_car(vin)
            comet = is_comet(self._car())
        if comet:
            try:
                plugged_in = (await self.charge_status()).is_plugged_in
            except _READ_ERRORS:
                plugged_in = False  # unknown, so let the car decide
            if plugged_in:
                raise MgIndiaCommandRefused(COMET_PLUGGED_IN, reason=COMET_PLUGGED_IN)
        proven = await self._command(
            "Climate", 6, params, target, check_any_error=not on, vin=vin
        )
        if comet and not proven and await self._reached(target, vin) is False:
            await asyncio.sleep(COMET_CHECK_DELAY)  # the first reading can be too early
            if await self._reached(target, vin) is False:
                raise MgIndiaCommandRefused(COMET_NOT_STARTED, reason=COMET_NOT_STARTED)

    async def control_door_lock(self, lock: bool) -> None:
        params = (
            []
            if lock
            else [
                (4, b"\x00"),
                (5, b"\x00"),
                (6, b"\x00"),
                (7, b"\x03"),
                (255, b"\x00"),
            ]
        )
        await self._command(
            "Door lock", 1 if lock else 2, params, ("locked", bool(lock))
        )

    async def find_my_car(self) -> None:
        await self._command(
            "Find my car",
            0,
            [(1, b"\x01"), (2, b"\x01"), (3, b"\x01"), (255, b"\x00")],
        )

    async def release_tailgate(self) -> None:
        await self._command(
            "Tailgate",
            2,
            [(4, b"\x00"), (5, b"\x00"), (6, b"\x00"), (7, b"\x02"), (255, b"\x00")],
        )

    async def control_windows(self, open_windows: bool, ids: tuple[int, ...]) -> None:
        if not ids:
            raise MgIndiaApiError("No windows to control on this car")
        selected = set(ids)
        params = [
            (param_id, b"\x01" if param_id in selected else b"\x00")
            for param_id in (8, 9, 10, 11, 12)
        ]
        params.append((13, b"\x03" if open_windows else b"\x00"))
        fields = tuple(WINDOW_FIELDS[i] for i in sorted(selected) if i in WINDOW_FIELDS)
        await self._command(
            "Windows",
            3,
            params,
            # A window that cannot be read back leaves nothing to prove.
            (fields, bool(open_windows)) if len(fields) == len(selected) else None,
            check_seconds=MOVE_CHECK_SECONDS,
        )

    async def control_sunroof(self, open_sunroof: bool) -> None:
        await self._command(
            "Sunroof",
            3,
            [
                (8, b"\x01"),
                (9, b"\x00"),
                (10, b"\x00"),
                (11, b"\x00"),
                (12, b"\x00"),
                (13, b"\x03" if open_sunroof else b"\x00"),
            ],
            ("sunroof_open", bool(open_sunroof)),
            check_seconds=MOVE_CHECK_SECONDS,
        )

    async def control_heated_seats(
        self, driver: int | None = None, passenger: int | None = None
    ) -> None:
        """Set seat heat levels (0..3). A seat left as None keeps the level in the
        last status this client read. Param 17 is sent from ``front_left`` and 18
        from ``front_right``; which physical seat 17 heats is not confirmed on a car.
        """
        if driver is None and passenger is None:
            raise MgIndiaApiError("Give a driver or passenger heated-seat level")
        last = self.last_status
        if driver is None:
            driver = last.front_left_seat_heat_level if last else None
            if driver not in range(4):
                raise MgIndiaApiError("Driver seat heat level is unknown; read status() first")
        if passenger is None:
            passenger = last.front_right_seat_heat_level if last else None
            if passenger not in range(4):
                raise MgIndiaApiError("Passenger seat heat level is unknown; read status() first")
        if driver not in range(4) or passenger not in range(4):
            raise MgIndiaApiError("Heated-seat levels must be between 0 and 3")
        await self._command(
            "Heated seats",
            5,
            [(17, bytes([driver])), (18, bytes([passenger])), (255, b"\x00")],
        )

    async def control_ventilated_seat(self, seat: str, level: int) -> None:
        """Set the ventilation of one front seat: 0 is off, 1 to 3 are the speeds.

        ``seat`` is ``"driver"`` or ``"passenger"``; the other seat keeps its level.
        Confirmed on a Hector Tomahawk EV, where MG refuses it unless the car is
        switched off and locked.
        """
        if seat not in SEAT_VENT_FIELDS:
            raise MgIndiaApiError("Seat must be driver or passenger")
        if level not in range(4):
            raise MgIndiaApiError("Seat ventilation level must be between 0 and 3")
        await self._command(
            "Seat ventilation",
            22,
            [(27 if seat == "driver" else 28, bytes([level])), (255, b"\x00")],
            (SEAT_VENT_FIELDS[seat], level),
            check_seconds=MOVE_CHECK_SECONDS,
        )
