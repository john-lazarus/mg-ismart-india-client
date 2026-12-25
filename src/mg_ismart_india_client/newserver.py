"""MG India's newer server: one signed request at a time, and its replies in the
shapes the older server's frames decode to. Which server to use is decided in
``client.py``.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlencode

from aiohttp import ClientConnectorError, ClientError, ClientSession, ClientTimeout

from .crypto import (
    MgIndiaApiError,
    decrypt_gateway_body,
    encrypt_gateway_body,
    gateway_signature,
)
from .models import ChargeStatus
from .tap import charge_from_fields

BASE_URL = "https://gateway.mgindia.co.in/api.app/v1"
REGION = "in"
TENANT_ID = "459771"
USER_AGENT = "Europe/2.1.0 (iPad; iOS 18.5; Scale/2.00)"
# The app's own client id and secret, the same for every user.
LOGIN_AUTHORIZATION = "Basic c3dvcmQ6c3dvcmRfc2VjcmV0"
LOGIN_PATH = "/oauth/token"
CONTROL_PATH = "/vehicle/control"
REQUEST_TIMEOUT = 15

CODE_CAR_NOT_REACHED = 4
CODE_UNAVAILABLE = 6
CODE_REFUSED = 8
CODE_NOT_REGISTERED = 1000036
SIGNED_OUT_CODES = (401, 403, 15016)

NO_VALUE = -128
# Yes/no fields the older server sends as booleans and this one as 0/1.
_FLAGS = (
    "driverDoor", "passengerDoor", "rearLeftDoor", "rearRightDoor", "bootStatus",
    "bonnetStatus", "lockStatus", "driverWindow", "passengerWindow", "rearLeftWindow",
    "rearRightWindow", "sunroofStatus", "sideLightStatus", "dippedBeamStatus",
    "mainBeamStatus", "canBusActive", "handBrake",
)  # fmt: skip
_RENAMED = {
    "frontRightTyrePressure": "frontRrightTyrePressure",
    "currentJourneyId": "currentJourneyID",
}
# What the older server sends for mandatory charging fields without a value
# (a raw current of 20000 is 0 A).
_CHARGE_DEFAULTS = {
    "realtimePower": 0,
    "fuelRange": 0,
    "chargingType": 0,
    "chargingVoltage": 0,
    "chargingCurrent": 20000,
    "mileage": 0,
}
_WORKING_VOLTAGE_FACTOR = 0.25


class UseOldServer(MgIndiaApiError):
    """The newer server cannot serve this call. Internal: callers never see it.

    ``maybe_sent`` is False only when the request surely was not processed,
    ``timed_out`` is True when no answer came in time, and ``client_error`` when it
    was an HTTP 4xx that could not be read. ``outage`` is False when the server
    works but does not serve this account.
    """

    def __init__(
        self,
        message: str,
        *,
        maybe_sent: bool = False,
        timed_out: bool = False,
        client_error: bool = False,
        outage: bool = True,
    ) -> None:
        super().__init__(message)
        self.maybe_sent = maybe_sent
        self.timed_out = timed_out
        self.client_error = client_error
        self.outage = outage


@dataclass(frozen=True, slots=True)
class Reply:
    code: int
    message: Any = None
    data: Any = None
    event_id: str | None = None
    signed_out: bool = False


async def call(
    session: ClientSession,
    method: str,
    path: str,
    token: str | None = None,
    *,
    params: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    form: dict[str, str] | None = None,
    event_id: str | None = None,
) -> Reply:
    """Send one request. Raises :class:`UseOldServer` when the server itself fails."""
    if params:
        path = f"{path}?{urlencode(params)}"
    content_type = "application/x-www-form-urlencoded" if form else "application/json"
    content = urlencode(form) if form else json.dumps(body) if body else ""
    timestamp = str(int(time.time() * 1000))
    signed = f"{path}{TENANT_ID}{token or ''}app"
    if content:
        content = encrypt_gateway_body(content, signed, timestamp, content_type)
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": f"{content_type};charset=utf-8",
        "Accept": "application/json",
        "REGION": REGION,
        "tenant-id": TENANT_ID,
        "User-Type": "app",
        "APP-SEND-DATE": timestamp,
        "APP-CONTENT-ENCRYPTED": "1",
        "APP-LANGUAGE-TYPE": "en",
        "APP-VERIFICATION-STRING": gateway_signature(
            signed, timestamp, content_type, content
        ),
        "ORIGINAL-CONTENT-TYPE": content_type,
    }
    if token:
        headers["blade-auth"] = token
    if form:
        headers["Authorization"] = LOGIN_AUTHORIZATION
    if event_id:
        headers["event-id"] = event_id
    try:
        async with session.request(
            method,
            BASE_URL + path,
            data=content or None,
            headers=headers,
            timeout=ClientTimeout(total=REQUEST_TIMEOUT),
            allow_redirects=False,
        ) as response:
            status, reply_headers = response.status, response.headers
            text = (await response.text()).strip()
    except ClientConnectorError as err:
        raise UseOldServer("No connection to MG's newer server") from err
    except (ClientError, TimeoutError, UnicodeDecodeError) as err:
        raise UseOldServer(
            "No answer from MG's newer server",
            maybe_sent=True,
            timed_out=isinstance(err, TimeoutError),
        ) from err
    if status == 404 or status >= 500:
        raise UseOldServer(
            f"MG's newer server answered HTTP {status}", maybe_sent=status != 404
        )
    signed_out = status in (401, 403) and not form  # a login has no session to lose
    unreadable = UseOldServer(
        "The answer of MG's newer server could not be read",
        maybe_sent=True,
        client_error=status >= 400,
    )
    try:
        payload = json.loads(
            text if text.startswith("{") else decrypt_gateway_body(text, reply_headers)
        )
    except ValueError as err:
        if signed_out:
            return Reply(status, signed_out=True)
        raise unreadable from err
    code = payload.get("code") if isinstance(payload, dict) else None
    if type(code) is not int:
        if signed_out:
            return Reply(status, signed_out=True)
        raise unreadable
    reply = Reply(
        code,
        payload.get("message"),
        payload.get("data"),
        reply_headers.get("event-id"),
        signed_out or code in SIGNED_OUT_CODES,
    )
    if (
        code == 0
        and reply.data is None
        and not reply.event_id
        and event_id in (None, "0")
    ):
        raise unreadable  # neither an answer nor a way to ask for it
    return reply


def login_form(phone: str, password: str) -> dict[str, str]:
    return {
        "grant_type": "password",
        "username": phone,
        "password": hashlib.sha1(password.encode()).hexdigest(),  # noqa: S324 - MG protocol
        "scope": "all",
        "deviceId": f"simulator{'*' * 45}{int(time.time())}###com.saicmotor.europecar",
        "deviceType": "0",
        "language": "EN",
        "loginType": "1",
        "countryCode": "91",
    }


def hash_vin(vin: str) -> str:
    return hashlib.sha256(vin.encode()).hexdigest()


def clean(value: Any) -> dict[str, Any]:
    """The reply's ``data`` without the fields that hold no value."""
    if not isinstance(value, dict):
        return {}
    return {
        key: clean(item) if isinstance(item, dict) else item
        for key, item in value.items()
        if item is not None and item != NO_VALUE
    }


def _block(data: dict[str, Any], name: str) -> dict[str, Any]:
    block = data.get(name)
    return block if isinstance(block, dict) else {}


def is_filler(data: dict[str, Any], now: float | None) -> bool:
    """True for a reply that carries placeholders instead of a reading.

    ``now`` is None for a saved reading, whose time is not reliable.
    """
    fields = _block(data, "basicVehicleStatus") or _block(data, "chargingStatus")
    if not any(fields.get(k) for k in ("fuelRange", "fuelRangeElec", "mileage")):
        return True
    if -40 in (fields.get("interiorTemperature"), fields.get("exteriorTemperature")):
        return True
    measured = data.get("statusTime")
    return now is not None and not (
        type(measured) is int and now - 24 * 3600 <= measured <= now + 5 * 60
    )


def old_status(data: dict[str, Any]) -> dict[str, Any]:
    """A cleaned status reply in the shape of the older server's status frame."""
    basic = {
        _RENAMED.get(key, key): value
        for key, value in _block(data, "basicVehicleStatus").items()
        if key not in _FLAGS or value in (0, 1)
    }
    basic.update({key: bool(basic[key]) for key in _FLAGS if key in basic})
    result = {**data, "basicVehicleStatus": basic}
    if gps := _block(data, "gpsPosition"):
        result["gpsPosition"] = {
            **{key: value for key, value in gps.items() if key != "timeStamp"},
            "timestamp4Short": {"seconds": gps.get("timeStamp")},
        }
    return result


def old_charge(data: dict[str, Any]) -> ChargeStatus:
    """The charging status of a cleaned charging reply.

    :raises KeyError: if the reply does not say whether the car is charging.
    """
    fields = dict(_block(data, "chargingStatus"))
    if "fuelRangeElec" in fields:
        fields["fuelRange"] = fields.pop("fuelRangeElec")
    for key in ("chargingState", "chargingGunState"):
        fields[key] = bool(fields[key])
    # This server keeps counting the duration after the charge has ended. While
    # charging, ``endTime`` is still that of the charge before.
    start, end = fields.get("startTime"), fields.get("endTime")
    duration = fields.get("chargingDuration")
    if not fields["chargingState"] and duration is not None and start and end:
        if end > start:
            fields["chargingDuration"] = min(duration, end - start)
    charge = charge_from_fields(
        {**_CHARGE_DEFAULTS, **fields}, data["statusTime"], _WORKING_VOLTAGE_FACTOR
    )
    # Without a voltage the current is made up. ``_raw`` keeps it as sent.
    return charge if charge.charging_voltage else replace(charge, charging_current=0.0)
