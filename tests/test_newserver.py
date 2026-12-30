"""Which server a call uses, and what the newer one's replies turn into."""

import asyncio
import hashlib
from dataclasses import asdict, replace
from unittest.mock import AsyncMock

import pytest
from fake_mg import (
    ASTOR,
    CHARGE,
    COMET,
    LIST,
    LOGIN,
    PASSWORD,
    PENDING,
    PHONE,
    REPLIES,
    SAVED,
    STATUS,
    TOKEN,
    FakeMg,
    Http,
    make_client,
    no_connection,
    recorded,
)

from mg_ismart_india_client import (
    Capabilities,
    ChargingStatusUnavailable,
    GpsStatus,
    MgIndiaApiError,
    MgIndiaLoginRejected,
    MgIndiaMfaRequired,
    MgIndiaServerError,
    MgIndiaVehicleUnreachable,
    Vehicle,
)
from mg_ismart_india_client.client import discover_capabilities, tyre_psi_per_unit
from mg_ismart_india_client.crypto import encrypt_gateway_body, gateway_signature
from mg_ismart_india_client.models import with_real_energy
from mg_ismart_india_client.newserver import old_charge

run = asyncio.run
OLD_LEVEL = 42  # fuelLevelPrc in every status of the fake older server


@pytest.fixture
def mg(monkeypatch):
    return FakeMg(monkeypatch)


# --- requests ------------------------------------------------------------------


def test_signing_and_encryption_match_a_working_client():
    # Fixed results of saic_ismart_client_ng for the same input.
    stamp = "1798202199000"
    signed = "/vehicle/status?vin=ab&vehStatusReqType=2459771tokapp"
    assert gateway_signature(signed, stamp) == (
        "23868b1243b88d21cdca873c30c7624f05eec63b896547fa157a0b37da4010b4"
    )
    form = "application/x-www-form-urlencoded"
    body = encrypt_gateway_body("a=1&b=%2A", "/oauth/token459771app", stamp, form)
    assert body == "fdb4177bd6d7bc5e6ea10643b5b45810"
    assert gateway_signature("/oauth/token459771app", stamp, form, body) == (
        "f6ab5477e845bc94fa739cbf62ded719aa7a9280e1d5d7bd87832b8e856dc7e7"
    )


def test_login_request(mg):
    client = make_client(mg)
    client.password = "0123456789ABCDEF-longer-than-the-app-allows"
    run(client.login())
    ((path, event_id, form),) = mg.calls
    assert (path, event_id) == (LOGIN, None)
    assert form.pop("deviceId") == "simulator" + "*" * 45 + "1798202300###com.saicmotor.europecar"
    assert form == {
        "grant_type": "password",
        "username": PHONE,
        "password": hashlib.sha1(b"0123456789ABCDEF").hexdigest(),
        "scope": "all",
        "deviceType": "0",
        "language": "EN",
        "loginType": "1",
        "countryCode": "91",
    }
    assert mg.old_calls == []


def test_live_reading_polls_with_the_event_id(mg):
    mg.new[STATUS] = [PENDING, PENDING, recorded("comet_live_status")]
    client = make_client(mg)
    assert run(client.status()).fuel_level == 100
    polls = [call for call in mg.calls if call[0] == STATUS]
    assert [event_id for _, event_id, _ in polls] == ["0", "ev3", "ev4"]
    assert polls[0][2] == {
        "vin": hashlib.sha256(COMET.encode()).hexdigest(),
        "vehStatusReqType": "2",
    }
    assert mg.now == 1798202300 + 5 + 2 * 3  # five requests, two waits
    assert mg.old_calls == []


# --- readings ------------------------------------------------------------------


def test_comet_status_and_charging(mg):
    mg.new[STATUS] = [recorded("comet_live_status")]
    mg.new[CHARGE] = [PENDING, recorded("comet_charging_status")]
    client = make_client(mg)
    status = run(client.status(include_charge=True))
    assert client.last_status is status
    values = asdict(status)
    raw, gps, charge = values.pop("raw"), values.pop("gps"), values.pop("charge")
    assert values == {
        "status_time": 1798202199,
        "locked": True,
        "driver_door_open": False,
        "passenger_door_open": False,
        "rear_left_door_open": False,
        "rear_right_door_open": False,
        "boot_open": False,
        "bonnet_open": False,
        "driver_window_open": False,  # the known false alarm of a closed, locked car
        "passenger_window_open": False,
        "rear_left_window_open": False,
        "rear_right_window_open": False,
        "sunroof_open": False,
        "climate_running": False,
        "interior_temperature": 0,
        "exterior_temperature": 19,
        "fuel_level": 100,
        "range_km": 200.0,
        "odometer_km": 5043.9,
        "aux_battery_voltage": 12.3,
        "front_left_tyre_psi": None,
        "front_right_tyre_psi": None,
        "rear_left_tyre_psi": None,
        "rear_right_tyre_psi": None,
        "tyre_monitor_status": 0,
        "can_bus_active": True,
        "last_can_activity": None,
        "handbrake": True,
        "power_mode_raw": 0,
        "engine_status_raw": 0,
        "side_lights_on": False,
        "dipped_beam_on": False,
        "main_beam_on": False,
        "front_left_seat_heat_level": None,
        "front_right_seat_heat_level": None,
        "front_left_seat_vent_level": None,
        "front_right_seat_vent_level": None,
        "current_journey_id": 1,
        "current_journey_distance_raw": 0,
        "vehicle_alerts": (),
        "is_saved": False,
        "server": "new",
    }
    basic = raw["basicVehicleStatus"]
    assert basic["lockStatus"] is True and basic["driverDoor"] is False
    assert basic["currentJourneyID"] == 1 and "currentJourneyId" not in basic
    assert -128 not in basic.values() and "fuelRangeElec" not in basic
    assert (gps["latitude"], gps["longitude"], gps["altitude_m"]) == (12.345678, 77.123456, 225)
    assert (gps["gps_status"], gps["satellites"], gps["hdop"]) == (GpsStatus.FIX_3D, 12, 30)
    assert (gps["speed_kmh"], gps["position_time"]) == (0.0, 1798200555)
    charge.pop("_raw")
    assert charge == {
        "is_charging": False,
        "is_plugged_in": False,
        "charging_type": 0,
        "charging_electricity_phase": None,
        "soc": 100.0,
        "range_km": 200.0,  # the status range, not the 85 km of the charging reply
        "charging_voltage": 0.0,
        "charging_current": 0.0,  # sent as 400 A, with 0 V
        "battery_energy_kwh": 17.3,
        "working_voltage": 122.5,
        "working_current": 0.0,
        "charge_time_elapsed_s": 11462,
        "start_time": 1798187948,
        "end_time": 1798199410,
        "charge_time_remaining_min": None,  # 2047
        "charging_pile_id": None,
        "charging_pile_supplier": None,
        "odometer_km": pytest.approx(5043.9),
        "distance_since_last_charge_km": 0.0,
        "power_usage_since_last_charge_kwh": 0.0,
        "mileage_of_day_raw": 105,
        "power_usage_of_day_raw": 12,
        "static_energy_consumption_raw": None,
        "total_battery_capacity_kwh": None,
        "last_charge_ending_power_kwh": 17.3,
        "fota_lowest_voltage_raw": None,
        "status_time": 1798202203,
        "extended_data_1": None,
        "extended_data_2": None,
        "extended_data_3": None,
        "extended_data_4": None,
    }
    assert mg.old_calls == []


def test_astor_status(mg):
    mg.new[STATUS] = [PENDING, recorded("astor_live_status")]
    status = run(make_client(mg, ASTOR).status())
    assert (status.status_time, status.locked, status.driver_window_open) == (1798202218, True, False)
    assert (status.fuel_level, status.range_km, status.odometer_km) == (25, 153.0, 31289.0)
    assert (status.interior_temperature, status.exterior_temperature) == (19, 18)
    assert (status.aux_battery_voltage, status.handbrake, status.charge) == (12.5, False, None)
    # 59/60/57/58 steps of 0.04 bar
    assert (status.front_left_tyre_psi, status.front_right_tyre_psi) == (34.2, 34.8)
    assert (status.rear_left_tyre_psi, status.rear_right_tyre_psi) == (33.1, 33.6)
    assert status.raw["basicVehicleStatus"]["frontRrightTyrePressure"] == 60
    assert (status.gps.heading_deg, status.gps.gps_status) == (294, GpsStatus.FIX_2D)


def test_no_value_never_reaches_a_field(mg):
    reply = recorded("comet_live_status")
    keep = {"fuelRange", "mileage"}
    reply["basicVehicleStatus"].update(
        dict.fromkeys(reply["basicVehicleStatus"].keys() - keep, -128)
    )
    reply["gpsPosition"] = {
        "gpsStatus": -128, "timeStamp": -128,
        "wayPoint": {"hdop": -128, "heading": -128, "satellites": -128, "speed": -128,
                     "position": {"altitude": -128, "latitude": -128, "longitude": -128}},
    }  # fmt: skip
    charge = recorded("comet_charging_status")
    charge["chargingStatus"].update(
        dict.fromkeys(charge["chargingStatus"].keys() - {"chargingState", "chargingGunState", "mileage"}, -128)
    )
    mg.new[STATUS], mg.new[CHARGE] = [reply], [charge]
    status = run(make_client(mg).status(include_charge=True))
    seen = {k: v for k, v in asdict(status).items() if k not in ("raw", "gps", "charge")}
    assert {k for k, v in seen.items() if v is not None} == {
        "status_time", "range_km", "odometer_km", "vehicle_alerts", "is_saved", "server",
    }  # fmt: skip
    assert "-128" not in repr(status)
    assert not any(v for k, v in asdict(status.gps).items() if k != "raw")
    assert status.charge.soc is None and status.charge.charging_current == 0.0


def test_countdown_only_while_charging(mg):
    client = make_client(mg)
    for level in (1023, 2047, 8191, 65535):
        mg.new[CHARGE] = [recorded("comet_charging_status", chargingTimeLevelPrc=level)]
        assert run(client.charge_status()).charge_time_remaining_min is None
    mg.new[CHARGE] = [recorded("comet_charging_status", chargingState=1, chargingTimeLevelPrc=95)]
    charge = run(client.charge_status())
    assert (charge.is_charging, charge.charge_time_remaining_min) == (True, 95)


def test_failed_charging_read_keeps_the_status(mg):
    client = make_client(mg)
    for failure in ([(4, "x")] * 2, [(8, "busy")], [(6, "x")], [Http(500)] * 2, [{"statusTime": 1798202300, "chargingStatus": {"mileage": 1}}]):
        mg.new[STATUS], mg.new[CHARGE] = [recorded("comet_live_status")], list(failure)
        status = run(client.status(include_charge=True))
        assert (status.fuel_level, status.charge) == (100, None)
    assert mg.old_calls == []


def test_charge_status_without_an_answer_raises_as_before(mg):
    mg.new[CHARGE] = [PENDING] * 9
    with pytest.raises(ChargingStatusUnavailable, match="not available after polling"):
        run(make_client(mg).charge_status())
    assert mg.count(CHARGE) == 4  # inside the 15 s budget
    assert mg.old_calls == []


@pytest.mark.parametrize(
    "changes",
    [
        {"fuelRange": 0, "mileage": 0},
        {"fuelRange": -128, "mileage": 0},
        {"interiorTemperature": -40},
        {"exteriorTemperature": -40},
        {"statusTime": 1798202300 - 25 * 3600},
        {"statusTime": 1798202300 + 600},
    ],
)
def test_filler_is_asked_again_once(mg, changes):
    filler = recorded("comet_live_status")
    if "statusTime" in changes:
        filler.update(changes)
    else:
        filler["basicVehicleStatus"].update(changes)
    client = make_client(mg)
    mg.new[STATUS] = [filler, recorded("comet_live_status")]
    assert run(client.status()).range_km == 200.0
    mg.new[STATUS] = [filler, filler]
    with pytest.raises(MgIndiaVehicleUnreachable):
        run(client.status())
    assert mg.count(STATUS) == 4 and mg.old_calls == []


# --- which server --------------------------------------------------------------

DOWN = {
    "code 6": lambda: [(6, "Service unavailable")],
    "no connection": lambda: [no_connection(), no_connection()],
    "http 503": lambda: [Http(503), Http(503)],
    "http 404": lambda: [Http(404, "<html>")] * 2,
    "unreadable": lambda: [Http(200, "<html>"), Http(200, "{}")],
    "no first answer": lambda: [TimeoutError(), TimeoutError()],
    "mixed": lambda: [Http(502), no_connection()],
}


@pytest.mark.parametrize("path", [LOGIN, LIST, STATUS])
@pytest.mark.parametrize("reason", DOWN)
def test_an_outage_switches_to_the_old_server_for_five_minutes(mg, path, reason):
    mg.new[STATUS] = []
    failures = DOWN[reason]()
    mg.new[path] = [*failures, *mg.new[path]]
    client = make_client(mg)
    assert run(client.status()).fuel_level == OLD_LEVEL
    assert mg.count(path) == len(failures)
    asked = len(mg.calls)
    mg.now += 280
    assert run(client.status()).fuel_level == OLD_LEVEL
    assert len(mg.calls) == asked
    mg.now += 20
    mg.new[STATUS] = [mg.fresh("comet_live_status")]
    assert run(client.status()).fuel_level == 100


@pytest.mark.parametrize(
    "path, reply",
    [
        (LOGIN, (1000036, "The account is not registered.")),
        (LOGIN, (500, "Something new")),
        (LIST, (1000036, "The account is not registered.")),
        (LIST, {"vinList": REPLIES["vehicle_list"]["vinList"][1:]}),
    ],
)
def test_an_account_or_car_it_does_not_have_switches_for_an_hour(mg, path, reply):
    mg.new[path] = [reply, *mg.new[path]]
    client = make_client(mg)
    assert run(client.status()).fuel_level == OLD_LEVEL
    asked = len(mg.calls)
    mg.now += 3500
    assert run(client.status()).fuel_level == OLD_LEVEL
    assert len(mg.calls) == asked
    mg.now += 200
    mg.new[STATUS] = [mg.fresh("comet_live_status")]
    assert run(client.status()).fuel_level == 100


def test_unregistered_account_and_missing_car_use_the_old_server(mg):
    mg.new[LOGIN] = [(1000036, "The account is not registered.")]
    assert run(make_client(mg).status()).fuel_level == OLD_LEVEL
    assert len(mg.calls) == 1 and mg.old_calls == ["login", "status"]

    mg.new[LOGIN], mg.new[LIST] = [{"access_token": TOKEN}], [{"vinList": REPLIES["vehicle_list"]["vinList"][1:]}]
    client = make_client(mg)
    assert run(client.status()).fuel_level == OLD_LEVEL
    assert mg.count(STATUS) == 0
    # Only that car moves; the other one stays on the newer server.
    mg.new[STATUS], mg.new[LIST] = [recorded("astor_live_status")], []
    client.vin = ASTOR
    assert run(client.status()).fuel_level == 25


def test_one_failure_is_not_a_switch(mg):
    mg.new[STATUS] = [Http(503), PENDING, no_connection(), recorded("comet_live_status")]
    assert run(make_client(mg).status()).fuel_level == 100
    assert mg.old_calls == []


def test_sleeping_car_never_switches(mg):
    client = make_client(mg)
    mg.new[STATUS] = [(4, "try later"), recorded("comet_live_status")]
    started = mg.now
    assert run(client.status()).fuel_level == 100
    assert mg.now - started == 4  # login, list and two asks: the retry did not wait
    mg.new[STATUS] = [PENDING, (4, "x"), PENDING, (4, "x")]
    with pytest.raises(MgIndiaVehicleUnreachable, match="was not ready after polling"):
        run(client.status())
    # Accepted by MG, then only late or missing answers until the time is up.
    for reply in (lambda: PENDING, TimeoutError):
        mg.new[STATUS] = [PENDING, *[reply] * 40]
        started = mg.now
        with pytest.raises(MgIndiaVehicleUnreachable):
            run(client.status())
        assert 40 <= mg.now - started <= 55
    client.status_timeout = 9
    mg.new[STATUS] = [PENDING] * 9
    started = mg.now
    with pytest.raises(MgIndiaVehicleUnreachable):
        run(client.status())
    assert mg.now - started <= 10
    assert mg.old_calls == []


def test_other_codes_surface_without_a_switch(mg):
    client = make_client(mg)
    mg.new[STATUS] = [(8, f"Too many for {PHONE} {COMET} {TOKEN}"), (5, None)]
    with pytest.raises(MgIndiaServerError) as err:
        run(client.status())
    assert (err.value.code, str(err.value)) == (8, "Gateway error code 8")
    assert err.value.reason == "Too many for [redacted] [redacted] [redacted]"
    with pytest.raises(MgIndiaServerError, match="code 5"):
        run(client.status())
    assert mg.old_calls == []


# --- login ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "message, kind",
    [
        ("Incorrect password. You may have another 2 attempts of the day", MgIndiaLoginRejected),
        ("The account is locked", MgIndiaLoginRejected),
        ("Too many attempts", MgIndiaLoginRejected),
        ("Please enter the SMS code", MgIndiaMfaRequired),
        ("Multi-factor authentication required", MgIndiaMfaRequired),
    ],
)
def test_definite_login_refusal_is_latched_and_never_tried_on_the_old_server(mg, message, kind):
    mg.new[LOGIN] = [(500, message)]
    client = make_client(mg)
    calls = (client.login, client.status, client.vehicles, client.verify_pin, lambda: client.control_door_lock(True))
    for call in calls:
        with pytest.raises(MgIndiaLoginRejected) as err:
            run(call())
        assert type(err.value) is kind and message in str(err.value)
        assert PHONE not in str(err.value) and PASSWORD not in str(err.value)
    assert mg.count(LOGIN) == 1 and mg.old_calls == []
    mg.new[LOGIN] = [{"access_token": TOKEN}]
    client.reset_login_rejection()
    run(client.login())
    assert mg.count(LOGIN) == 2 and mg.old_calls == []


def test_unknown_login_refusal_lets_the_old_server_decide(mg):
    mg.new[LOGIN] = [(500, "Something new")]
    client = make_client(mg)
    assert run(client.status()).fuel_level == OLD_LEVEL
    assert mg.count(LOGIN) == 1 and mg.old_calls == ["login", "status"]

    mg.new[LOGIN], mg.old_calls = [(500, "Something new")], []
    mg.old_login_error = b"Incorrect password"
    client = make_client(mg)
    for wait in (0, 0, 4000):  # still refused after the hour, so neither is asked again
        mg.now += wait
        with pytest.raises(MgIndiaLoginRejected, match="Incorrect password"):
            run(client.status())
    assert mg.count(LOGIN) == 2 and mg.old_calls == ["login"]


@pytest.mark.parametrize("signed_out", [Http(401), Http(403, '{"code": 9}'), (401, "x"), (403, "x"), (15016, "x")])
def test_signed_out_logs_in_and_repeats_once(mg, signed_out):
    client = make_client(mg)
    mg.new[STATUS] = [signed_out, PENDING, recorded("comet_live_status")]
    assert run(client.status()).fuel_level == 100
    assert (mg.count(LOGIN), mg.count(STATUS)) == (2, 3)
    mg.new[STATUS] = [signed_out, signed_out]
    with pytest.raises(MgIndiaApiError, match="remains invalid"):
        run(client.status())
    assert (mg.count(LOGIN), mg.count(STATUS)) == (3, 5)
    # Taken over again and again while polling: still one login per reading.
    mg.new[STATUS] = [PENDING, signed_out, PENDING, signed_out]
    with pytest.raises(MgIndiaApiError, match="remains invalid"):
        run(client.status())
    assert mg.count(LOGIN) == 4 and mg.old_calls == []
    assert [c[1] for c in mg.calls if c[0] == STATUS][-2:] == ["0", f"ev{len(mg.calls) - 1}"]


def test_outage_does_not_turn_into_a_password_problem(mg):
    # An account that only exists on the newer server, which then goes down.
    client = make_client(mg)
    run(client.login())
    mg.old_login_error = b"The account is not registered"
    mg.new[LIST] = [Http(503)] * 2
    for _ in range(2):
        with pytest.raises(MgIndiaApiError, match="does not accept this account") as err:
            run(client.status())
        assert not isinstance(err.value, MgIndiaLoginRejected) and err.value.__cause__ is None
    assert mg.old_calls == ["login"]
    mg.now += 3700
    mg.new[LIST], mg.new[STATUS] = [REPLIES["vehicle_list"]], [mg.fresh("comet_live_status")]
    assert run(client.status()).fuel_level == 100


def test_restart_during_an_outage_is_not_a_password_problem(mg):
    mg.old_login_error = b"The account is not registered"
    mg.new[LOGIN] = [Http(503)] * 2
    client = make_client(mg)
    for call in (client.status, client.status, client.login, client.verify_pin):
        with pytest.raises(MgIndiaApiError, match="does not accept this account") as err:
            run(call())
        assert not isinstance(err.value, MgIndiaLoginRejected)
    assert mg.count(LOGIN) == 2 and mg.old_calls == ["login"]
    mg.now += 300  # still down: asked again, but the old server is not
    mg.new[LOGIN] = [no_connection(), no_connection()]
    with pytest.raises(MgIndiaApiError) as err:
        run(client.status())
    assert not isinstance(err.value, MgIndiaLoginRejected)
    assert mg.count(LOGIN) == 4 and mg.old_calls == ["login"]
    mg.now += 300
    mg.new[LOGIN], mg.new[STATUS] = [{"access_token": TOKEN}], [mg.fresh("comet_live_status")]
    assert run(client.status()).fuel_level == 100


def test_old_refusal_is_final_only_while_the_new_server_refuses_too(mg):
    mg.old_login_error = b"Incorrect password"
    unregistered = (1000036, "The account is not registered.")
    mg.new[LOGIN] = [unregistered]
    client = make_client(mg)
    for _ in range(2):
        with pytest.raises(MgIndiaLoginRejected, match="Incorrect password"):
            run(client.status())
    assert mg.count(LOGIN) == 1 and mg.old_calls == ["login"]
    # The next time it is asked it is down, so it says nothing about the account.
    mg.now += 3700
    mg.new[LOGIN] = [Http(503)] * 2
    with pytest.raises(MgIndiaApiError) as err:
        run(client.status())
    assert not isinstance(err.value, MgIndiaLoginRejected)
    # Credentials entered again are tried right away, on the newer server first.
    client.password = "another-Pass"
    client.reset_login_rejection()
    mg.new[LOGIN] = [unregistered]
    with pytest.raises(MgIndiaLoginRejected, match="Incorrect password"):
        run(client.status())
    assert mg.count(LOGIN) == 4 and mg.old_calls == ["login", "login"]


@pytest.mark.parametrize(
    "password, message, shown, kind",
    [
        ("password", "Incorrect password", "Incorrect [redacted]", MgIndiaLoginRejected),
        ("locked", "Account locked", "Account [redacted]", MgIndiaLoginRejected),
        ("SMS", "Enter the SMS code", "Enter the [redacted] code", MgIndiaMfaRequired),
    ],
)
def test_refusal_is_recognised_although_it_contains_the_password(mg, password, message, shown, kind):
    mg.new[LOGIN] = [(500, message)]
    client = make_client(mg)
    client.password = password
    with pytest.raises(MgIndiaLoginRejected) as err:
        run(client.login())
    assert type(err.value) is kind and shown in str(err.value) and message not in str(err.value)
    assert mg.count(LOGIN) == 1 and mg.old_calls == []


@pytest.mark.parametrize("status", [400, 401, 403, 429])
def test_unreadable_4xx_login_is_posted_once(mg, status):
    mg.new[LOGIN] = [Http(status, "<html>")]
    client = make_client(mg)
    assert run(client.status()).fuel_level == OLD_LEVEL
    assert mg.count(LOGIN) == 1 and mg.old_calls == ["login", "status"]


# --- vehicles, capabilities, saved status ----------------------------------------


def test_setup_merges_both_lists(mg):
    only_old = {"vin": "MZ7TEST0000000003", "modelName": "HECTOR", "series": "Hector"}
    mg.old_cars.append(only_old)
    client = make_client(mg, vin=None)
    cars = run(client.vehicles())
    assert [(car.vin, car.model) for car in cars] == [
        (COMET, "Comet EV"),
        (ASTOR, "ASTOR"),
        ("MZ7TEST0000000003", "HECTOR"),
    ]
    assert (client.vin, client.vehicle) == (COMET, cars[0])


def test_setup_survives_either_server_failing(mg):
    mg.old_down = True
    assert len(run(make_client(mg, vin=None).vehicles())) == 2
    mg.old_down, mg.old_login_error = False, b"The account is not registered"
    client = make_client(mg, vin=None)
    assert len(run(client.vehicles())) == 2
    mg.new[STATUS] = [recorded("comet_live_status")]
    assert run(client.status()).fuel_level == 100  # the old refusal does not matter here

    mg.old_login_error, mg.new[LOGIN] = None, [(1000036, "The account is not registered.")]
    client, asked = make_client(mg, vin=None), mg.count(LOGIN)
    assert [car.model for car in run(client.vehicles())][0] == "COMET EV EXCLUSIVE FC"
    assert run(client.status()).fuel_level == OLD_LEVEL
    assert mg.count(LOGIN) == asked + 1  # the car chosen now stays on the old server
    mg.new[LOGIN], mg.old_down = [Http(503)] * 2, True
    with pytest.raises(OSError):
        run(make_client(mg, vin=None).vehicles())


def test_vehicles_with_a_car_set(mg):
    client = make_client(mg, ASTOR)
    assert len(run(client.vehicles())) == 2
    assert client.vehicle.model == "ASTOR" and mg.old_calls == []
    client = make_client(mg, "MZ7TEST0000000003")
    with pytest.raises(MgIndiaApiError, match="absent from the account"):
        run(client.vehicles())
    mg.old_cars.append({"vin": "MZ7TEST0000000003", "modelName": "HECTOR"})
    assert len(run(client.vehicles())) == 3 and client.vehicle.model == "HECTOR"


def test_short_names_keep_tyre_scale_and_ev_detection(mg):
    comet, astor = run(make_client(mg).vehicles())
    assert (comet.is_electric, astor.is_electric) == (True, False)
    assert (tyre_psi_per_unit(comet), tyre_psi_per_unit(astor)) == (0.2, 0.58015)

    def car(model, series):
        return Vehicle("v", series, "MG", model, series=series)

    assert car("Essence Pro", "EQ100").is_electric and car("Windsor EV", "EQ100").is_electric
    assert car("Excite Pro", "New ZS").is_electric and car("ZS EV", "New ZS").is_electric
    assert tyre_psi_per_unit(car("ZS EV", "New ZS")) == 0.58015
    assert tyre_psi_per_unit(car("GLOSTER", "Gloster")) == 0.3989


def test_capabilities_make_no_page_calls_on_the_new_server(mg):
    client = make_client(mg)
    before = run(client.refresh_capabilities())
    assert not any(asdict(before).values())
    assert {call[0] for call in mg.calls} == {LOGIN, LIST} and mg.old_calls == []
    mg.new[LIST] = [(6, "x")]
    client = make_client(mg)
    assert run(client.refresh_capabilities()) == before
    assert mg.old_calls.count("/vehicle/feature/list") == 1 and len(mg.old_calls) == 5


@pytest.mark.parametrize("engine", ["0", "1", None])
@pytest.mark.parametrize("names", [{}, {"model": "HECTOR"}, {"series": "Hector"}])
def test_tomahawk_controls_come_from_its_list_entry(mg, engine, names):
    car = tomahawk(engine, **names)
    next(i for i in car["vehicleModelConfiguration"] if i["itemCode"] == "HeatedSeat")["itemValue"] = "1"
    mg.new[LIST] = [{"vinList": [car]}]
    assert asdict(run(make_client(mg).refresh_capabilities())) == {
        "climate": True, "door_lock": True, "find_my_car": True, "tailgate": True,
        "sunroof": True, "heated_seats": False, "ventilated_seats": False,
        "window_param_ids": (9, 10, 11, 12),
    }  # fmt: skip
    assert {call[0] for call in mg.calls} == {LOGIN, LIST} and mg.old_calls == []


@pytest.mark.parametrize("vin", [COMET, ASTOR])
def test_other_cars_gain_no_controls_from_their_list_entry(mg, vin):
    flags = {
        item["itemCode"]: item["itemValue"]
        for car in REPLIES["vehicle_list"]["vinList"] if car["vin"] == vin
        for item in car["vehicleModelConfiguration"]
    }  # fmt: skip
    assert (flags["S61"], flags["WINDOW"], flags["BOOT"]) == (("1", "1000", "0") if vin == COMET else ("1", "0000", "1"))
    assert not any(asdict(run(make_client(mg, vin).refresh_capabilities())).values())


def test_snapshot(mg):
    mg.new[STATUS] = [recorded("comet_live_status")]
    snapshot = run(make_client(mg).snapshot())
    assert (snapshot.vehicle.model, snapshot.battery_soc) == ("Comet EV", 100)


def test_saved_status(mg):
    mg.new[SAVED] = [recorded("comet_saved_status"), recorded("astor_saved_status")]
    comet = run(make_client(mg).saved_status())
    assert (comet.is_saved, comet.status_time, comet.locked) == (True, None, True)
    assert (comet.fuel_level, comet.range_km, comet.odometer_km) == (100, 200.0, 5043.9)
    assert (comet.driver_door_open, comet.gps.latitude) == (None, 12.345678)
    client = make_client(mg, ASTOR)
    astor = run(client.saved_status())
    assert (astor.is_saved, astor.status_time, astor.odometer_km) == (True, None, 31289.0)
    assert (astor.fuel_level, astor.range_km, astor.front_left_tyre_psi) == (None, None, 34.2)
    assert not {"fuelLevelPrc", "fuelRange"} & astor.raw["basicVehicleStatus"].keys()
    assert "statusTime" not in astor.raw and client.last_status is None
    assert [call[1] for call in mg.calls if call[0] == SAVED] == [None, None]


def test_saved_status_is_new_server_only(mg):
    client = make_client(mg)
    mg.new[SAVED] = [{}, (6, "x")]
    with pytest.raises(MgIndiaApiError, match="no saved status"):
        run(client.saved_status())
    for _ in range(2):  # the second time without asking
        with pytest.raises(MgIndiaApiError, match="needs MG's newer server"):
            run(client.saved_status())
    assert mg.count(SAVED) == 2 and mg.old_calls == []


# --- charging values -------------------------------------------------------------


@pytest.mark.parametrize("voltage", [0, -128, None])
def test_current_without_a_voltage_is_zero(mg, voltage):
    mg.new[CHARGE] = [recorded("comet_charging_status", chargingVoltage=voltage, chargingCurrent=12000)]
    charge = run(make_client(mg).charge_status())
    assert (charge.charging_current, charge.charging_voltage) == (0.0, 0.0)


def test_current_with_a_voltage_is_kept(mg):
    mg.new[CHARGE] = [recorded("comet_charging_status", chargingVoltage=480, chargingCurrent=19800)]
    assert run(make_client(mg).charge_status()).charging_current == pytest.approx(10.0)


@pytest.mark.parametrize("plugged_in, sent", [(1, 2000), (1, 850), (0, 850)])
def test_charging_range_is_the_range_of_the_status(mg, plugged_in, sent):
    charging = recorded("comet_charging_status", chargingGunState=plugged_in, fuelRangeElec=sent)
    client = make_client(mg)
    mg.new[STATUS], mg.new[CHARGE] = [recorded("comet_live_status")], [charging]
    status = run(client.status(include_charge=True))
    assert status.range_km == status.charge.range_km == 200.0
    # A status without a range leaves the charging reply's own.
    client = make_client(mg)
    mg.new[STATUS] = [recorded("comet_live_status", fuelRange=-128)]
    mg.new[CHARGE] = [charging]
    status = run(client.status(include_charge=True))
    assert (status.range_km, status.charge.range_km) == (None, sent / 10)


# --- battery energy --------------------------------------------------------------


def charge_reply(soc, energy, total=None, ending=None):
    return recorded(
        "comet_charging_status",
        powerLevelPrc=round(soc * 10),
        realtimePower=energy,
        lastChargeEndingPower=energy if ending is None else ending,
        **({} if total is None else {"totalBatteryCapacity": total}),
    )


def listed(model, series, year="2024"):
    return {
        "vin": COMET, "modelName": model, "series": series, "modelYear": year,
        "vehicleModelConfiguration": [{"itemCode": "EV", "itemValue": "1"}],
    }  # fmt: skip


def tomahawk(engine="0", model="TOMAHAWK", series="F520SR MY26"):
    """The all-electric Hector Tomahawk as an owner's vehicle list has it."""
    flags = {
        "EV": "0", "BType": "0", "ENGINE": engine, "ENERGY": "1", "BATTERY": "1", "S35": "1",
        "S61": "1", "T11": "1", "BOOT": "1", "WINDOW": "1111", "DOOR": "1111", "J17": "1",
        "HeatedSeat": "0",
    }  # fmt: skip
    return {
        "vin": COMET, "brandName": "MG", "modelName": model, "series": series, "modelYear": 2026,
        "vehicleModelConfiguration": [
            {"itemCode": code, "itemValue": value} for code, value in flags.items() if value is not None
        ],
    }  # fmt: skip


def test_tomahawk_ev_is_electric_and_reads_charging(mg):
    mg.new[LIST] = [{"vinList": [tomahawk()]}]
    mg.new[STATUS] = [recorded("comet_live_status", fuelRange=4900)]
    mg.new[CHARGE] = [
        recorded(
            "comet_charging_status",
            chargingState=1, chargingGunState=1, powerLevelPrc=1000,
            realtimePower=691, totalBatteryCapacity=720,
        )  # fmt: skip
    ]
    client = make_client(mg)
    (car,) = run(client.vehicles())
    assert car.is_electric
    status = run(client.status(include_charge=True))
    charge = status.charge
    assert charge.is_charging
    assert (charge.soc, charge.battery_energy_kwh) == (100.0, pytest.approx(69.1))
    assert status.range_km == charge.range_km == 490.0


@pytest.mark.parametrize(
    "car",
    [tomahawk(engine="1"), tomahawk(engine=None), tomahawk(model="HECTOR", series="Hector")],
)
def test_other_hectors_are_not_electric(mg, car):
    mg.new[LIST] = [{"vinList": [car]}]
    (vehicle,) = run(make_client(mg).vehicles())
    assert vehicle.is_electric is False
    assert replace(vehicle, name="Tomahawk").is_electric is False


@pytest.mark.parametrize("server", ["new", "old"])
@pytest.mark.parametrize(
    # lastChargeEndingPower is 20.0 kWh and the energy used 0.6 kWh as the car counts.
    "car, soc, energy, total, expected, capacity, last",
    [
        (listed("Comet EV", "E230"), 94.0, 193, None, 16.20825, None, 16.79612),
        (listed("Comet EV", "E230"), 97.0, 199, None, 16.71214, None, 16.79612),
        (listed("Comet EV", "E230"), 100.0, 206, 206, 17.3, 17.3, 16.79612),
        (listed("Comet EV", "E230"), 100.0, 200, None, 16.79612, None, 16.79612),
        (listed("ZS EV", "New ZS"), 78.2, 563, 720, 39.33181, 50.3, 13.97222),
        (listed("ZS EV", "New ZS"), 75.2, 541, 720, 37.79486, 50.3, 13.97222),
        (listed("Excite Pro", "New ZS"), 86.6, 623, 720, 43.52347, 50.3, 13.97222),
        (listed("ZS EV", "ZS EV", "2021"), 75.2, 541, 720, 33.43681, 44.5, 12.36111),
        # a car that does measure keeps its own values
        (listed("ZS EV", "New ZS", "2025"), 75.2, 400, 503, 40.0, 50.3, 20.0),
        (tomahawk(), 100.0, 691, 720, 69.1, 72.0, 20.0),
        (listed("Windsor EV", "EQ100"), 100.0, 373, None, 37.3, None, 20.0),
    ],
)
def test_battery_energy(mg, server, car, soc, energy, total, expected, capacity, last):
    client = make_client(mg)
    if server == "new":
        mg.new[LIST] = [{"vinList": [car]}]
        reply = charge_reply(soc, energy, total, ending=200)
        reply["chargingStatus"]["powerUsageSinceLastCharge"] = 6
        mg.new[CHARGE] = [reply]
    else:
        mg.new[LIST], mg.old_cars = [(6, "x")], [car]
        mg.old_charge = {
            "powerLevelPrc": round(soc * 10), "realtimePower": energy, "lastChargeEndingPower": 200,
            "powerUsageSinceLastCharge": 6,
            **({} if total is None else {"totalBatteryCapacity": total}),
        }  # fmt: skip
    run(client.vehicles())
    charge = run(client.charge_status())
    assert charge.battery_energy_kwh == pytest.approx(expected)
    assert charge.last_charge_ending_power_kwh == pytest.approx(last)
    assert charge.power_usage_since_last_charge_kwh == pytest.approx(0.6 * last / 20)
    assert charge.total_battery_capacity_kwh == (None if capacity is None else pytest.approx(capacity))
    assert mg.old_calls == ([] if server == "new" else ["login", "/vehicle/userVinList", "charge"])


@pytest.mark.parametrize(
    "state, start, end, duration, expected",
    [
        (1, 1798187948, 1798186951, 10508, 10508),  # charging: end of the one before
        (1, 1798187948, 1798199410, 14255, 14255),
        (0, 1798187948, 1798199410, 11924, 11462),  # ended, plugged in
        (0, 1798187948, 1798199410, 14255, 11462),  # unplugged
        (0, 1798187948, 1798199410, 19975, 11462),
        (0, 1798187948, 1798199410, 0, 0),
        (0, 1798187948, 1798199410, None, None),
        (0, None, 1798199410, 14255, 14255),
        (0, 1798187948, None, 14255, 14255),
        (0, 0, 1798199410, 1798200000, 1798200000),
        (0, 1798187948, 0, 14255, 14255),
        (0, 1798187948, 1798186951, 14255, 14255),
    ],
)
def test_charge_duration_stops_when_the_charge_ends(state, start, end, duration, expected):
    reply = REPLIES["comet_charging_status"]
    fields = {
        **reply["chargingStatus"],
        "chargingState": state,
        "startTime": start,
        "endTime": end,
        "chargingDuration": duration,
    }
    fields = {key: value for key, value in fields.items() if value is not None}
    charge = old_charge({**reply, "chargingStatus": fields})
    assert charge.charge_time_elapsed_s == expected


def test_comet_energy_is_scaled_whatever_the_percentage(mg):
    client = make_client(mg)
    for soc, energy in ((100.0, 206), (100.0, 200), (50.0, 103), (50.0, 87), (0.0, 200)):
        mg.new[CHARGE] = [charge_reply(soc, energy, ending=206)]
        charge = run(client.charge_status())
        assert charge.battery_energy_kwh == pytest.approx(energy * 1.73 / 20.6)
        assert charge.last_charge_ending_power_kwh == pytest.approx(17.3)


@pytest.mark.parametrize("car, fixed, pack", [(listed("Comet EV", "E230"), 206, 17.3), (listed("ZS EV", "New ZS"), 720, 50.3)])
def test_cut_off_energy_is_scaled_at_every_battery_level(mg, car, fixed, pack):
    client = make_client(mg)
    mg.new[LIST] = [{"vinList": [car]}]
    for tenths in range(1, 1001):
        mg.new[LOGIN] = [{"access_token": TOKEN}]
        mg.new[CHARGE] = [charge_reply(tenths / 10, fixed * tenths // 1000)]
        # The car cuts its own number to 0.1 kWh.
        assert run(client.charge_status()).battery_energy_kwh == pytest.approx(pack * tenths / 1000, abs=0.1)


def test_battery_energy_edges(mg):
    mg.new[CHARGE] = [charge_reply(100.0, 206)]
    charge = run(make_client(mg).charge_status())
    comet = Vehicle("v", "E230", series="E230")
    bare = replace(charge, soc=None, battery_energy_kwh=20.6, last_charge_ending_power_kwh=None, power_usage_since_last_charge_kwh=None)
    scaled = with_real_energy(bare, comet)
    assert scaled.battery_energy_kwh == pytest.approx(17.3)
    assert scaled.last_charge_ending_power_kwh is scaled.power_usage_since_last_charge_kwh is None
    zs = Vehicle("v", "ZS EV", model="ZS EV", series="New ZS")
    for soc in (None, 0.0):  # nothing to compare the energy with
        reading = replace(charge, soc=soc)
        assert with_real_energy(reading, zs) is reading
    assert with_real_energy(charge, None) is charge
    astor = Vehicle("v", "New ZS", model="ASTOR", series="New ZS")
    assert with_real_energy(replace(charge, battery_energy_kwh=72.0), astor).battery_energy_kwh == 72.0


@pytest.mark.parametrize("flag, tailgate", [("0", False), ("1", True), (None, True)])
def test_tailgate_follows_ctrlboot(mg, flag, tailgate):
    car = tomahawk()
    if flag is not None:
        car["vehicleModelConfiguration"].append({"itemCode": "CTRLBOOT", "itemValue": flag})
    mg.new[LIST] = [{"vinList": [car]}]
    assert run(make_client(mg).refresh_capabilities()).tailgate is tailgate
    # The older server's configuration blocks.
    flags = {"S61": "1", "BOOT": "1", **({} if flag is None else {"CTRLBOOT": flag})}
    assert discover_capabilities([{"configuration": flags}]).tailgate is tailgate


def test_no_seat_ventilation_on_the_older_server(mg):
    client = make_client(mg, ASTOR, server="old")
    flags = {"S61": "1", "SEATVENT": "1", "HeatedSeat": "1"}
    client.gateway_get = AsyncMock(return_value={"configuration": flags})
    assert run(client.refresh_capabilities()) == Capabilities(
        door_lock=True, find_my_car=True, heated_seats=True
    )


@pytest.mark.parametrize("flag, ventilated", [("1", True), ("0", False), (None, False)])
def test_seat_ventilation_follows_seatvent(mg, flag, ventilated):
    car = tomahawk()
    if flag is not None:
        car["vehicleModelConfiguration"].append({"itemCode": "SEATVENT", "itemValue": flag})
    mg.new[LIST] = [{"vinList": [car]}]
    assert run(make_client(mg).refresh_capabilities()).ventilated_seats is ventilated
