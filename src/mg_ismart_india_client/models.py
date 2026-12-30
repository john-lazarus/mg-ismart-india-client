from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import IntEnum
from typing import Any


class GpsStatus(IntEnum):
    """Quality of the vehicle's last GPS fix (ASN.1 ``GPSStatus``)."""

    NO_SIGNAL = 0
    TIME_FIX = 1
    FIX_2D = 2
    FIX_3D = 3


@dataclass(slots=True)
class GpsPosition:
    """A decoded ``RvsPosition``, in ordinary units.

    Latitude and longitude are degrees (the protocol carries micro-degrees) and
    altitude is metres. Speed is
    km/h from the protocol's tenths.
    ``hdop`` is left in raw protocol units because the scale the
    vehicle uses is not confirmed either.
    """

    latitude: float | None = None
    longitude: float | None = None
    altitude_m: int | None = None
    heading_deg: int | None = None
    speed_kmh: float | None = None
    hdop: int | None = None
    satellites: int | None = None
    gps_status: GpsStatus | None = None
    position_time: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def has_fix(self) -> bool:
        """True when the vehicle reported a usable 2D or 3D fix."""
        return (
            self.gps_status in (GpsStatus.FIX_2D, GpsStatus.FIX_3D)
            and self.latitude is not None
            and self.longitude is not None
        )


@dataclass(slots=True)
class Vehicle:
    vin: str
    name: str
    brand: str | None = None
    model: str | None = None
    """Human-readable model name, e.g. "Windsor"."""
    model_year: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    color_name: str | None = None
    """Exterior colour as reported by the API, e.g. "Clay Beige"."""
    series: str | None = None
    """Raw API model/series code (e.g. "EQ100"), needed for per-model asset lookups (images, CDN paths). Distinct from :attr:`model`."""

    @property
    def is_electric(self) -> bool:
        """True if the vehicle is an EV, from its config flags, its name or an exact MG trim."""
        ev = _vehicle_config(self, "EV")
        btype = _vehicle_config(self, "BType")
        if any(str(v).strip() == "1" for v in (ev, btype) if v is not None):
            return True
        text = " ".join(str(v or "") for v in (self.name, self.model, self.brand, ev, btype))
        if re.search(r"\bev\b|electric|comet|windsor", text, re.I):
            return True
        # MG's list marks the all-electric Tomahawk EV 0; ENGINE 0 tells it from the hybrid.
        if is_tomahawk(self) and str(_vehicle_config(self, "ENGINE")).strip() == "0":
            return True
        if any(str(v).strip() == "0" for v in (ev, btype) if v is not None):
            return False
        # Exact trims only: MG sells bare "Essence" on both the ZS EV and the Windsor.
        model, series = _norm(self.model), _norm(self.series)
        if model in ("essence pro", "exclusive pro"):  # Windsor Pro
            return series in ("", model, "windsor", "eq100")
        return model in ("excite pro", "exclusive plus") and series in ("zs", "new zs", "zs ev")


def is_comet(vehicle: Vehicle | None) -> bool:
    """True for the MG Comet, by its series code or its name."""
    return vehicle is not None and (
        _norm(vehicle.series) == "e230"
        or bool(re.search(r"\bcomet\b", f"{vehicle.model} {vehicle.series}", re.I))
    )


def is_tomahawk(vehicle: Vehicle) -> bool:
    """True for the Hector Tomahawk, by its series code or its name."""
    return _norm(vehicle.series).startswith("f520sr") or bool(
        re.search(r"\btomahawk\b", f"{vehicle.model} {vehicle.series}", re.I)
    )


def _fixed_battery(vehicle: Vehicle) -> tuple[float, float] | None:
    """(kWh the car always calculates with, real pack kWh) for models that do not
    measure their battery energy, else ``None``."""
    if is_comet(vehicle):
        return 20.6, 17.3
    if vehicle.is_electric and re.search(
        r"\bzs\b", f"{vehicle.model} {vehicle.series}", re.I
    ):
        year = str(vehicle.model_year or "")
        return 72.0, 44.5 if year.isdigit() and int(year) <= 2021 else 50.3
    return None


def with_real_energy(charge: ChargeStatus, vehicle: Vehicle | None) -> ChargeStatus:
    """Scale the battery energy of a Comet or ZS EV to its real pack size.

    Both count with a pack that is too big. The Comet always does. A ZS EV may also
    measure, so it is scaled only when its energy fits the too big pack better.
    """
    battery = _fixed_battery(vehicle) if vehicle is not None else None
    if battery is None:
        return charge
    fixed, pack = battery
    if not is_comet(vehicle):
        share = (charge.soc or 0) / 100
        energy = charge.battery_energy_kwh or 0
        if abs(energy - fixed * share) >= abs(energy - pack * share):
            return charge
    total = charge.total_battery_capacity_kwh
    ending = charge.last_charge_ending_power_kwh
    used = charge.power_usage_since_last_charge_kwh
    return replace(
        charge,
        battery_energy_kwh=(
            None if charge.battery_energy_kwh is None else charge.battery_energy_kwh * pack / fixed
        ),
        last_charge_ending_power_kwh=None if ending is None else ending * pack / fixed,
        power_usage_since_last_charge_kwh=None if used is None else used * pack / fixed,
        total_battery_capacity_kwh=(
            pack if total is not None and abs(total - fixed) <= fixed * 0.02 else total
        ),
    )


def _vehicle_config(vehicle: Vehicle, code: str, default: Any = None) -> Any:
    raw = getattr(vehicle, "raw", None)
    if isinstance(raw, dict):
        for block_name in ("configuration", "config", "modelConfig"):
            block = raw.get(block_name)
            if isinstance(block, dict) and code in block:
                return block[code]
        items = raw.get("vehicleModelConfiguration")
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and item.get("itemCode") == code:
                return item.get("itemValue", default)
    return default


def _norm(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


@dataclass(slots=True)
class Capabilities:
    climate: bool = False
    door_lock: bool = False
    find_my_car: bool = False
    tailgate: bool = False
    sunroof: bool = False
    heated_seats: bool = False
    window_param_ids: tuple[int, ...] = ()
    ventilated_seats: bool = False


@dataclass(slots=True)
class Status:
    """Vehicle state from a status poll, in the same shape from either MG server.

    Primarily the full status (which also carries :attr:`gps`), plus :attr:`charge` when the caller asked
    :meth:`~mg_ismart_india_client.client.MgIndiaClient.status` to also fetch the
    charging frame (see :attr:`charge`).
    """

    status_time: int | None = None
    locked: bool | None = None
    driver_door_open: bool | None = None
    passenger_door_open: bool | None = None
    rear_left_door_open: bool | None = None
    rear_right_door_open: bool | None = None
    boot_open: bool | None = None
    bonnet_open: bool | None = None
    driver_window_open: bool | None = None
    passenger_window_open: bool | None = None
    rear_left_window_open: bool | None = None
    rear_right_window_open: bool | None = None
    sunroof_open: bool | None = None
    climate_running: bool | None = None
    interior_temperature: float | None = None
    exterior_temperature: float | None = None
    fuel_level: int | None = None
    range_km: int | None = None
    odometer_km: int | None = None
    aux_battery_voltage: float | None = None
    front_left_tyre_psi: float | None = None
    front_right_tyre_psi: float | None = None
    rear_left_tyre_psi: float | None = None
    rear_right_tyre_psi: float | None = None
    tyre_monitor_status: int | None = None
    can_bus_active: bool | None = None
    last_can_activity: int | None = None
    handbrake: bool | None = None
    """The handbrake as MG sends it. Not reliable: on parked cars the value flips on
    and off, on both servers."""
    raw: dict[str, Any] = field(default_factory=dict)
    gps: GpsPosition | None = None
    charge: ChargeStatus | None = None
    """EV charging status, or ``None``.

    The charging frame answers a different TAP request than the 195-byte
    full status, so it is fetched only when
    :meth:`~mg_ismart_india_client.client.MgIndiaClient.status` is asked to
    (``include_charge=True``), which polls that charge request after the status
    one in the same call and attaches the frame here. It stays ``None`` otherwise.

    ``None`` is a routine outcome, not an error: ``include_charge`` left off, a
    non-EV, an idle/unplugged vehicle, a secondary account whose charging is
    disabled server-side, or a poll budget that expired before a charging frame
    arrived.

    Carries its own :attr:`ChargeStatus.status_time`, which the vehicle produces
    independently of :attr:`status_time` here; the two may differ.
    """

    power_mode_raw: int | None = None
    engine_status_raw: int | None = None
    side_lights_on: bool | None = None
    dipped_beam_on: bool | None = None
    main_beam_on: bool | None = None
    front_left_seat_heat_level: int | None = None
    front_right_seat_heat_level: int | None = None
    # Journey id changes when the car starts a new journey; distance is the car's raw value, unit not confirmed.
    current_journey_id: int | None = None
    current_journey_distance_raw: int | None = None
    # Raw (id, value) pairs from extendedVehicleStatus.vehicleAlerts; meanings unconfirmed.
    # Only the older server sends them.
    vehicle_alerts: tuple[tuple[int, int], ...] = ()
    is_saved: bool = False
    """True when MG's server answered from its last saved reading
    (:meth:`~mg_ismart_india_client.client.MgIndiaClient.saved_status`), not the car."""
    server: str | None = None
    """The MG server that gave this reading, ``"new"`` or ``"old"``."""
    # 0 (off) to 3. Left is the driver's seat on the right-hand drive Tomahawk, which
    # leaves both out while it is switched off.
    front_left_seat_vent_level: int | None = None
    front_right_seat_vent_level: int | None = None

    @property
    def is_moving(self) -> bool:
        """True when the GPS has a usable fix and reports a speed above 0 km/h.

        False when power mode and engine status are both reported 0: the car is
        off and any GPS speed is stale. Missing flags keep the GPS answer.
        """
        if self.power_mode_raw == 0 and self.engine_status_raw == 0:
            return False
        gps = self.gps
        return bool(
            gps is not None
            and gps.has_fix
            and isinstance(gps.speed_kmh, (int, float))
            and gps.speed_kmh > 0
        )


@dataclass(slots=True)
class Snapshot:
    vehicle: Vehicle
    capabilities: Capabilities
    status: Status
    user_info: dict[str, Any] = field(default_factory=dict)

    @property
    def battery_soc(self) -> float | None:
        """Battery state of charge, percent; ``None`` for a non-EV.

        Uses the charge frame's SOC when one is attached and carries it, else
        the status ``fuel_level``: for India EVs that field holds the battery
        SOC, and shared accounts get no charge frame. A 0 there means not
        reported, so it gives ``None``; a charge frame SOC of 0 is kept.
        """
        if not self.vehicle.is_electric:
            return None
        charge = self.status.charge
        if charge is not None and charge.soc is not None:
            return charge.soc
        return self.status.fuel_level or None


@dataclass(frozen=True, slots=True)
class ChargeStatus:
    """Decoded EV charging status (the app-id 511 charging frame).

    Produced by :func:`~mg_ismart_india_client.tap.decode_charge_status` and
    returned by :meth:`~mg_ismart_india_client.client.MgIndiaClient.charge_status`.

    Every field the frame carries is exposed here. Those whose scale is confirmed
    (against captured frames spanning roughly 4-18 A charge current and 45-100%
    SOC) are given in real units and named for that unit; those still unconfirmed
    keep the vehicle's own integer and carry a ``_raw`` suffix, so no attribute ever
    implies a precision the decoder cannot back up. Attributes typed ``| None`` are
    the ones the protocol marks OPTIONAL and the vehicle may omit.
    """

    is_charging: bool
    """True while the pack is actively charging."""
    is_plugged_in: bool
    """True whenever the charge gun is connected (whether charging or not)."""
    charging_type: int
    """Charge-type code from the frame; observed 2 while charging, 5/6 when idle or
    complete. Full code table unconfirmed."""
    charging_electricity_phase: int | None
    """Supply phase code; code meanings unconfirmed."""

    soc: float | None
    """State of charge, percent (0-100); ``None`` if the frame omits it."""
    range_km: float
    """Estimated electric range, kilometres."""

    charging_voltage: float
    """Charging (pack) voltage, volts."""
    charging_current: float
    """Charging current, amperes; positive while charging, ~0 A when idle, so gate
    on :attr:`is_charging`."""
    battery_energy_kwh: float | None
    """Energy currently in the pack, kilowatt-hours. ``None`` when an electric car
    sent 0 above 5 % and there is no last good value.

    A measured BMS figure, not SOC arithmetic, so ``battery_energy_kwh / (soc / 100)``
    recovers the vehicle's usable pack size — useful because the frame reports
    no capacity of its own (see :attr:`total_battery_capacity_kwh`).

    The Comet and most ZS EVs count with a pack that is too big. For them the client
    scales it to the real pack size (Comet 17.3 kWh; ZS EV 50.3 kWh, or 44.5 up to
    model year 2021)."""
    working_voltage: float | None
    """Pack voltage, volts. From the older server it has a coarser (2.5 V)
    resolution than :attr:`charging_voltage` and mirrors it in every captured frame."""
    working_current: float | None
    """Working current, amperes; identical to :attr:`charging_current` in every
    captured frame (same encoding)."""

    charge_time_elapsed_s: int | None
    """Elapsed time in the current charge session, seconds; ``None`` if absent.

    From the newer server it is no longer than the session once that has ended."""
    start_time: int | None
    """Charge-session start, Unix epoch seconds; ``None`` when not charging."""
    end_time: int | None
    """The frame's ``endTime``, Unix epoch seconds; ``None`` when not charging.

    **Not a usable estimate.** It is a fixed offset from :attr:`start_time`
    that does not move as the charge progresses. Use
    :attr:`charge_time_remaining_min` instead.

    From the newer server, once a charge has ended, it is the time it ended."""
    charge_time_remaining_min: int | None
    """Estimated minutes until the charge completes; ``None`` when the car is not
    charging or sends no countdown."""

    charging_pile_id: str | None
    """Identifier of the charge point, when the vehicle reports one."""
    charging_pile_supplier: str | None
    """Operator of the charge point, when the vehicle reports one."""

    odometer_km: float
    """Total distance travelled, kilometres."""
    distance_since_last_charge_km: float | None
    """Distance driven since the last charge, kilometres (raw x 0.1); resets to 0
    at full."""
    power_usage_since_last_charge_kwh: float | None
    """Energy drawn out of the pack since the last charge completed,
    kilowatt-hours; resets to 0 when a charge completes. Scaled like
    :attr:`battery_energy_kwh`."""
    mileage_of_day_raw: int | None
    """Distance travelled today, in **raw protocol units** (scale unconfirmed)."""
    power_usage_of_day_raw: int | None
    """Energy used today, in **raw protocol units** (scale unconfirmed)."""
    static_energy_consumption_raw: int | None
    """Static energy consumption, in **raw protocol units** (scale unconfirmed)."""

    total_battery_capacity_kwh: float | None
    """Total pack capacity, kilowatt-hours (raw x 0.1); absent in captured frames,
    but the scale matches the global SAIC schema for this field."""
    last_charge_ending_power_kwh: float | None
    """The frame's ``lastChargeEndingPower``, kilowatt-hours.

    **Despite the name, not the energy the last charge ended at**: it tracks
    live pack energy and mirrors :attr:`battery_energy_kwh`. A caller wanting
    the real ending energy adds :attr:`power_usage_since_last_charge_kwh` to
    the pack energy.

    For the Comet and the ZS EV the client scales it to the real pack size, like
    :attr:`battery_energy_kwh`."""
    fota_lowest_voltage_raw: int | None
    """Lowest cell voltage reported for FOTA, in **raw units** (unconfirmed)."""

    status_time: int
    """Time this frame was produced, Unix epoch seconds."""
    extended_data_1: int | None = None
    """Opaque vendor extension field; contents undocumented."""
    extended_data_2: int | None = None
    """Opaque vendor extension field; contents undocumented."""
    extended_data_3: str | None = None
    """Opaque vendor extension field; contents undocumented."""
    extended_data_4: str | None = None
    """Opaque vendor extension field; contents undocumented."""
    _raw: dict[str, Any] = field(default_factory=dict)
    """Full decoded ``RvsChargingStatus``, in raw protocol units.

    Private: kept for debugging and protocol work only. Every field it holds is
    exposed as a documented attribute above, so consumers should use those instead
    — the shape and contents of this dict are not part of the public API and may
    change with the protocol schema at any time.
    """

    @property
    def estimated_completion_time(self) -> int | None:
        """Unix epoch seconds when the charge in progress should finish, floored to
        the whole minute; ``None`` if not charging or the time remaining is unknown.

        Counted from when the frame was produced (:attr:`status_time`), not from
        now, so it does not creep between polls; like the MG app's completion time.
        """
        if not self.is_charging or self.charge_time_remaining_min is None:
            return None
        return (self.status_time + self.charge_time_remaining_min * 60) // 60 * 60

    @property
    def charging_power_kw(self) -> float:
        """Charging power, kilowatts: ``charging_voltage * charging_current / 1000``.

        Positive while charging (the current is positive then), ~0 when idle.
        """
        return self.charging_voltage * self.charging_current / 1000
