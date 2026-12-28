import random

import pytest

from mg_ismart_india_client import MgIndiaLoginRejected, MgIndiaMfaRequired
from mg_ismart_india_client.bitcodec import PackedBitWriter
from mg_ismart_india_client.client import (
    decode_login_response,
    discover_capabilities,
    encode_login_app,
    parse_status,
    parse_vehicle,
    tyre_psi_per_unit,
)
from mg_ismart_india_client.crypto import (
    MgIndiaApiError,
    gateway_signature,
    hash_control_pin,
    normalize_phone,
    tap_signature,
)
from mg_ismart_india_client.models import (
    Capabilities,
    ChargeStatus,
    Snapshot,
    Status,
    Vehicle,
)
from mg_ismart_india_client.tap import (
    codec11,
    encode_control_request,
    encode_pin_request,
    encode_status_request,
)

pytestmark = pytest.mark.usefixtures("old_server")


def _v11_login_frame(fields: dict) -> str:
    """Build a TAP login response the way decode_login_response reads it:
    a V11 dispatcher body prefixed with the 4-byte framing header."""
    body = codec11().encode("MPDispatcherBodyV11", fields)
    payload = bytes((17, 0, len(body) + 4, 0)) + body
    return "00001" + payload.hex().upper()


def test_phone_and_pin():
    assert normalize_phone("+91 98765 43210") == "9876543210"
    assert len(hash_control_pin("1234")) == 32


def test_signatures_exist():
    assert len(tap_signature("0123456789ABCDEF")) == 64
    assert len(gateway_signature("/vehicle/userVinList", "1700000000000")) == 64


def test_vehicle_parser_color_and_series():
    v = parse_vehicle(
        {
            "vin": "LSJA00000TEST0001",
            "brandName": "MG",
            "modelName": "Comet",
            "series": "EC32",
            "colorName": "Nova Blue",
            "modelYear": "2025",
        }
    )
    assert v.model == "Comet"
    assert v.series == "EC32"
    assert v.color_name == "Nova Blue"


def test_vehicle_legacy_positional_arguments():
    raw = {"vin": "LSJA00000TEST0001"}
    vehicle = Vehicle("vin", "name", "brand", "model", "2025", raw)
    assert (vehicle.raw, vehicle.color_name, vehicle.series) == (raw, None, None)


def test_status_parser():
    s = parse_status(
        {
            "statusTime": 1,
            "basicVehicleStatus": {
                "lockStatus": True,
                "driverDoor": False,
                "fuelLevelPrc": 50,
                "fuelRange": 123,
                "mileage": 456,
                "batteryVoltage": 140,
                "currentJourneyID": 123456,
                "currentJourneyDistance": 78,
            },
        }
    )
    assert s.locked is True and s.fuel_level == 50 and s.aux_battery_voltage == 14
    assert s.current_journey_id == 123456 and s.current_journey_distance_raw == 78


def test_tyre_pressure_parser():
    # Raw values from a captured frame; the app showed 33.8 / 35.4 psi for
    # the 169 / 177 readings at the same time.
    s = parse_status(
        {
            "statusTime": 1,
            "basicVehicleStatus": {
                "frontRrightTyrePressure": 179,
                "frontLeftTyrePressure": 169,
                "rearRightTyrePressure": 177,
                "rearLeftTyrePressure": 169,
                "wheelTyreMonitorStatus": 0,
            },
        }
    )
    assert s.front_left_tyre_psi == 33.8
    assert s.front_right_tyre_psi == 35.8
    assert s.rear_left_tyre_psi == 33.8
    assert s.rear_right_tyre_psi == 35.4
    assert s.tyre_monitor_status == 0


def test_tyre_pressure_accepts_corrected_front_right_spelling():
    s = parse_status({"basicVehicleStatus": {"frontRightTyrePressure": 175}})
    assert s.front_right_tyre_psi == 35.0


def test_tyre_pressure_absent_or_zero_is_none():
    s = parse_status({"basicVehicleStatus": {"frontLeftTyrePressure": 0}})
    assert s.front_left_tyre_psi is None
    assert s.front_right_tyre_psi is None
    assert s.tyre_monitor_status is None


def test_tyre_pressure_scale_lookup_by_model():
    from mg_ismart_india_client.models import Vehicle

    assert tyre_psi_per_unit(None) == 0.2
    assert (
        tyre_psi_per_unit(
            Vehicle(vin="VIN1", name="Windsor", model="WINDSOR EV", series="Windsor")
        )
        == 0.2
    )
    assert (
        tyre_psi_per_unit(
            Vehicle(
                vin="VIN4",
                name="ZS EV",
                model="ZS EV EXCLUSIVE PRO",
                series="ZS EV",
            )
        )
        == 0.58015
    )
    assert (
        tyre_psi_per_unit(
            Vehicle(
                vin="VIN5",
                name="Astor",
                model="ZS ASTOR VTi-TECH CVT SAVVY RED",
                series="New ZS",
            )
        )
        == 0.58015
    )
    assert (
        tyre_psi_per_unit(
            Vehicle(
                vin="VIN2",
                name="MG Gloster",
                model="GLOSTER Diesel 2.0 Twin Turbo 4x4 6 seater 8 AT Savvy BSVI",
                series=None,
            )
        )
        == 0.3989
    )
    assert (
        tyre_psi_per_unit(
            Vehicle(vin="VIN3", name="MG", model=None, series="GLOSTER")
        )
        == 0.3989
    )


def test_tyre_pressure_parser_accepts_scale_override():
    # MG Gloster (issue #11 / #12): inferred raw bytes from 2026-12-20 08:47 IST
    # vs MG iSMART app readings FL 34.7, FR 33.5, RL 35.1, RR 35.9 psi.
    s = parse_status(
        {
            "statusTime": 1,
            "basicVehicleStatus": {
                "frontLeftTyrePressure": 87,
                "frontRrightTyrePressure": 84,
                "rearLeftTyrePressure": 88,
                "rearRightTyrePressure": 90,
                "wheelTyreMonitorStatus": 0,
            },
        },
        tyre_psi_per_unit=0.3989,
    )
    assert s.front_left_tyre_psi == 34.7
    assert s.front_right_tyre_psi == 33.5
    assert s.rear_left_tyre_psi == 35.1
    assert s.rear_right_tyre_psi == 35.9
    assert s.tyre_monitor_status == 0


def test_tyre_pressure_parser_zs_bar_steps():
    # Petrol Astor: raw 56/57 at 0.04 bar (0.58015 psi) per step.
    s = parse_status(
        {
            "statusTime": 1,
            "basicVehicleStatus": {
                "frontLeftTyrePressure": 56,
                "frontRrightTyrePressure": 57,
                "rearLeftTyrePressure": 56,
                "rearRightTyrePressure": 57,
                "wheelTyreMonitorStatus": 0,
            },
        },
        tyre_psi_per_unit=0.58015,
    )
    assert s.front_left_tyre_psi == 32.5
    assert s.front_right_tyre_psi == 33.1
    assert s.rear_left_tyre_psi == 32.5
    assert s.rear_right_tyre_psi == 33.1


def test_decode_login_response_surfaces_server_error_message():
    # A real rejection is a V11 dispatcher with a non-zero result and a
    # human-readable errorMessage. decode_login_response used to crash on it;
    # it must now raise MgIndiaApiError carrying the server's message.
    raw = _v11_login_frame(
        {
            "applicationID": "501",
            "eventCreationTime": 1,
            "messageID": 1,
            "iccID": "12345678901234567890",
            "applicationDataLength": 0,
            "applicationDataProtocolVersion": 513,
            "result": 15030,
            "errorMessage": b"Incorrect password. You may have another 2 attempts",
        }
    )
    with pytest.raises(MgIndiaApiError, match="Incorrect password"):
        decode_login_response(raw)


def test_login_multi_factor_error_is_mfa_required():
    for message in (b"Multi Factor authentication required", b"multifactor required"):
        raw = _v11_login_frame(
            {
                "applicationID": "501",
                "eventCreationTime": 1,
                "messageID": 1,
                "iccID": "12345678901234567890",
                "applicationDataLength": 0,
                "applicationDataProtocolVersion": 513,
                "result": 15030,
                "errorMessage": message,
            }
        )
        with pytest.raises(MgIndiaMfaRequired, match="SMS code") as err:
            decode_login_response(raw)
    assert isinstance(err.value, MgIndiaLoginRejected)


def test_vehicle_is_electric():
    ev_flag = Vehicle("v", "Car", "MG", "Hector", raw={"config": {"EV": "1"}})
    comet = Vehicle("v", "My Comet", "MG", None)
    astor = Vehicle("v", "Astor", "MG", "ZS", raw={"config": {"EV": "0", "BType": "0"}})
    zs_ev = Vehicle("v", "ZS-EV", "MG", None)
    everyday = Vehicle("v", "My Everyday car", "MG", None)
    odd_config = Vehicle("v", "Astor", "MG", None, raw={"vehicleModelConfiguration": 5})
    assert ev_flag.is_electric and comet.is_electric and zs_ev.is_electric
    assert not astor.is_electric and not everyday.is_electric
    assert not odd_config.is_electric


# Shapes from a real India vehicle list; petrol Astor reports series "New ZS" with EV "0", so "zs" must not mean electric.
def test_is_electric_from_real_vehicle_list():
    astor = {
        "vin": "TESTVINASTOR0001",
        "brandName": "MG",
        "modelName": "ZS ASTOR VTi-TECH CVT SAVVY RED",
        "series": "New ZS",
        "modelYear": "2021",
        "vehicleModelConfiguration": [
            {"itemCode": "EV", "itemValue": "0"},
            {"itemCode": "ENGINE", "itemValue": "1"},
        ],
    }
    comet = {
        "vin": "TESTVINCOMET0001",
        "brandName": "MG",
        "modelName": "COMET EV EXCLUSIVE FC",
        "series": "E230",
        "modelYear": "2024",
        "vehicleModelConfiguration": [
            {"itemCode": "EV", "itemValue": "1"},
            {"itemCode": "ENGINE", "itemValue": "1"},
        ],
    }
    assert parse_vehicle(astor).is_electric is False
    assert parse_vehicle(comet).is_electric is True


def test_snapshot_battery_soc():
    ev = Vehicle("v", "Comet", "MG", "Comet")
    petrol = Vehicle("v", "Astor", "MG", "ZS")
    charge = object.__new__(ChargeStatus)
    object.__setattr__(charge, "soc", 71.0)

    def snap(vehicle, **status):
        return Snapshot(vehicle, Capabilities(), Status(**status))

    assert snap(ev, charge=charge, fuel_level=50).battery_soc == 71.0
    assert snap(ev, fuel_level=50).battery_soc == 50
    assert snap(petrol, fuel_level=50).battery_soc is None


def test_decode_login_response_raises_clean_error_on_short_dispatcher():
    # A malformed/short response that is not a V11 error dispatcher must still
    # raise a clean MgIndiaApiError instead of crashing with IndexError.
    rng = random.Random(1234)
    payload = bytearray(rng.randbytes(20))
    payload[2], payload[3] = 6, 0  # dispatcher_len = 6, too short to hold a uid
    raw = "00001" + bytes(payload).hex().upper()

    with pytest.raises(MgIndiaApiError):
        decode_login_response(raw)


def test_decode_login_response_round_trip_on_success_shape():
    dispatcher = bytearray(50)
    dispatcher[2], dispatcher[3] = 50, 0  # dispatcher_len = 50, little-endian

    writer = PackedBitWriter()
    writer.write(0, 6)
    writer.write_string("T" * 40, 40, 40)
    writer.write_string("T" * 40, 40, 40)

    payload = bytes(dispatcher) + writer.bytes()
    raw = "00001" + payload.hex().upper()

    uid, token = decode_login_response(raw)
    assert token == "T" * 40
    assert len(uid) == 50


def test_encode_login_app_trims_password_to_app_cap():
    # The MG iSMART India app input field caps the password at 16 chars, so a
    # longer password must encode identically to its first 16 characters.
    long_password = "0123456789ABCDEF" + "extra-that-app-would-never-see"
    assert len(long_password) > 16

    device_id = "device-1"
    assert encode_login_app(long_password, device_id) == encode_login_app(
        long_password[:16], device_id
    )


def test_capabilities_and_encoders():
    c = discover_capabilities(
        [
            {
                "configuration": {
                    "S61": "1",
                    "T11": "1",
                    "WINDOW": "1111",
                    "BOOT": "1",
                    "S35": "1",
                    "HeatedSeat": "1",
                }
            }
        ]
    )
    assert c.climate and c.door_lock and c.window_param_ids == (9, 10, 11, 12)
    assert encode_status_request("1" * 50, "2" * 40, "3" * 17, 7)
    assert encode_control_request("1" * 50, "2" * 40, "3" * 17, 8, 6, [(1, b"\x01")])
    assert encode_pin_request("1" * 50, "2" * 40, "3" * 17, 9, "A" * 32)


def test_is_electric_exact_trim_fallback_and_status_soc():
    def car(model, series=None, **flags):
        return Vehicle("v", "My Car", "MG", model, raw={"config": flags}, series=series)

    assert car(" essence  PRO ").is_electric
    assert car("Exclusive Pro", "exclusive pro").is_electric
    assert car("Essence Pro", "EQ100").is_electric
    assert car("Exclusive Pro", " windsor ").is_electric
    assert car("Excite Pro", "New ZS").is_electric
    assert car("exclusive  plus", "ZS EV").is_electric
    assert car("ZS EV").is_electric
    for model, series in [
        ("Essence", None),
        ("Exclusive", "ZS"),
        ("Excite", "ZS"),
        ("Executive", "ZS"),
        ("New ZS", "New ZS"),
        ("ZS ASTOR VTi-TECH CVT SAVVY RED", "New ZS"),
        ("Excite Pro", None),
        ("Excite Pro", "Hector"),
        ("Essence Pro", "ZS"),
        ("Essence Pro", "E230"),
        ("Essence Pro Plus", None),
    ]:
        assert not car(model, series).is_electric, (model, series)
    assert not car("Essence Pro", EV="0").is_electric
    assert not car("Excite Pro", "ZS", BType=" 0 ").is_electric
    assert not Vehicle("v", "Essence Pro", "MG", None).is_electric  # nickname ignored

    ev = Vehicle("v", "Comet", "MG", "Comet")
    zero = object.__new__(ChargeStatus)
    object.__setattr__(zero, "soc", 0.0)

    def snap(**status):
        return Snapshot(ev, Capabilities(), Status(**status))

    assert snap(fuel_level=64).battery_soc == 64
    assert snap(fuel_level=0).battery_soc is None
    assert snap().battery_soc is None
    assert snap(charge=zero, fuel_level=64).battery_soc == 0.0


def _login_session(posts, status=200):
    class Response:
        async def text(self):
            return "x"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    Response.status = status

    class Session:
        def post(self, *args, **kwargs):
            posts.append(1)
            return Response()

    return Session()


def test_login_rejection_is_latched_until_credentials_change(monkeypatch):
    import asyncio

    from mg_ismart_india_client import MgIndiaClient
    from mg_ismart_india_client import client as client_mod

    posts = []
    verdicts = iter(
        [
            MgIndiaMfaRequired("mfa on"),
            ("U" * 50, "T" * 40),
            MgIndiaLoginRejected("limit"),
            ("U" * 50, "T" * 40),
        ]
    )

    def decode(_text):
        verdict = next(verdicts)
        if isinstance(verdict, Exception):
            raise verdict
        return verdict

    monkeypatch.setattr(client_mod, "decode_login_response", decode)

    async def run():
        c = MgIndiaClient(_login_session(posts), "9876543210", "secret")
        c._new_refused = (c.phone, None)  # the newer server does not have the account
        with pytest.raises(MgIndiaMfaRequired):
            await c.login()
        with pytest.raises(MgIndiaMfaRequired, match="mfa on") as err:
            await c.login()
        assert "secret" not in str(err.value)
        assert len(posts) == 1  # the repeat never reached the server
        c.password = "changed"
        await c.login()
        assert len(posts) == 2 and c.token == "T" * 40
        with pytest.raises(MgIndiaLoginRejected):
            await c.login()
        with pytest.raises(MgIndiaLoginRejected):
            await c.login()
        assert len(posts) == 3
        c.reset_login_rejection()  # user re-entered the same password
        await c.login()
        assert len(posts) == 4

    asyncio.run(run())


def test_transient_login_failure_is_not_latched(monkeypatch):
    import asyncio

    from mg_ismart_india_client import MgIndiaApiError, MgIndiaClient
    from mg_ismart_india_client import client as client_mod

    posts = []
    monkeypatch.setattr(client_mod, "LOGIN_DELAY", 0)
    c = MgIndiaClient(_login_session(posts, status=503), "9876543210", "secret")
    for _ in range(2):
        with pytest.raises(MgIndiaApiError, match="after retrying"):
            asyncio.run(c.login())
    assert len(posts) == 2 * client_mod.LOGIN_ATTEMPTS


def test_is_moving_trusts_engine_off_over_stale_gps():
    from mg_ismart_india_client import GpsPosition, GpsStatus, Status

    gps = GpsPosition(12.9, 77.5, speed_kmh=40.0, gps_status=GpsStatus.FIX_3D)
    assert Status(gps=gps, power_mode_raw=0, engine_status_raw=0).is_moving is False
    assert Status(gps=gps).is_moving is True
    assert Status(gps=gps, power_mode_raw=0).is_moving is True
    assert Status(gps=gps, engine_status_raw=0).is_moving is True
    assert Status(gps=gps, power_mode_raw=2, engine_status_raw=1).is_moving is True


def test_status_vehicle_alerts_are_validated_raw_pairs():
    from mg_ismart_india_client import parse_status

    def alerts(value):
        raw = {"basicVehicleStatus": {}, "extendedVehicleStatus": {"vehicleAlerts": value}}
        return parse_status(raw).vehicle_alerts

    assert alerts([{"id": 3, "value": 1}, {"id": 3, "value": 1}, {"id": 255, "value": 0}]) == (
        (3, 1),
        (3, 1),
        (255, 0),
    )
    assert alerts(
        [
            {"id": 256, "value": 1},
            {"id": "3", "value": 1},
            {"id": True, "value": 1},
            {"id": 4},
            "junk",
            {"id": 5, "value": 2},
        ]
    ) == ((5, 2),)
    assert alerts([{"id": 1, "value": 1}] * 65) == ()
    assert alerts(None) == ()
    assert parse_status({"basicVehicleStatus": {}}).vehicle_alerts == ()
    assert parse_status({"basicVehicleStatus": {}, "extendedVehicleStatus": "junk"}).vehicle_alerts == ()


def test_server_errors_keep_code_and_a_safe_reason(monkeypatch):
    import asyncio
    import json

    from mg_ismart_india_client import (
        MgIndiaApiError,
        MgIndiaClient,
        MgIndiaServerError,
    )
    from mg_ismart_india_client import client as client_mod

    message = "Vehicle LSJW1234567890123 busy for 9876543210\x00 " + "x" * 400

    class Response:
        status, headers = 200, {}

        async def text(self):
            return json.dumps({"code": 1234, "message": message})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class Session:
        def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(client_mod, "decrypt_gateway_body", lambda text, headers: text)
    c = MgIndiaClient(Session(), "9876543210", "secret")
    c.uid, c.token = "U" * 50, "T" * 40
    with pytest.raises(MgIndiaServerError) as err:
        asyncio.run(c.gateway_get("/synthetic"))
    e = err.value
    assert isinstance(e, MgIndiaApiError) and e.code == 1234
    assert str(e) == "Gateway error code 1234"
    assert e.reason.startswith("Vehicle [redacted] busy for [redacted] x")
    assert len(e.reason) <= 160
    assert "LSJW" not in e.reason and "9876543210" not in e.reason and "\x00" not in e.reason


def test_server_reason_hides_client_credentials_and_odd_codes(monkeypatch):
    import asyncio
    import json

    from mg_ismart_india_client import MgIndiaClient, MgIndiaServerError
    from mg_ismart_india_client import client as client_mod

    replies = []

    class Response:
        status, headers = 200, {}

        async def text(self):
            return json.dumps(replies.pop(0))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class Session:
        def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(client_mod, "decrypt_gateway_body", lambda text, headers: text)
    password = "Fake-Pass-Word-1234"
    c = MgIndiaClient(Session(), "9876543210", password)
    c.uid, c.token = "fakeuid-abc", "fake-token-xyz"
    replies[:] = [
        {
            "code": "E_BUSY",
            "message": f"bad {password} tok fake-token-xyz uid fakeuid-abc {password[:16]}",
        },
        {"code": 1234, "message": "Service busy, try later"},
        {"code": "not a code!", "message": None},
    ]
    with pytest.raises(MgIndiaServerError) as err:
        asyncio.run(c.gateway_get("/synthetic"))
    e = err.value
    assert (e.code, str(e)) == ("E_BUSY", "Gateway error code E_BUSY")
    assert e.reason == "bad [redacted] tok [redacted] uid [redacted] [redacted]"
    for secret in (password, password[:16], "fake-token-xyz", "fakeuid-abc"):
        assert secret not in e.reason and secret not in str(e)
    with pytest.raises(MgIndiaServerError) as err:
        asyncio.run(c.gateway_get("/synthetic"))
    assert (err.value.code, err.value.reason, str(err.value)) == (
        1234,
        "Service busy, try later",
        "Gateway error code 1234",
    )
    with pytest.raises(MgIndiaServerError) as err:
        asyncio.run(c.gateway_get("/synthetic"))
    assert (err.value.code, err.value.reason, str(err.value)) == (
        None,
        None,
        "Gateway error code None",
    )


def test_command_rejection_keeps_failure_type(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from mg_ismart_india_client import MgIndiaClient, MgIndiaServerError
    from mg_ismart_india_client import client as client_mod

    c = MgIndiaClient(object(), "9876543210", "secret", vin="LSJW1234567890123")
    c.uid, c.token = "U" * 50, "T" * 40
    c.verify_pin = AsyncMock()
    c._post_tap_frame = AsyncMock(return_value="x")
    monkeypatch.setattr(client_mod, "encode_control_request", lambda *args: "body")
    monkeypatch.setattr(
        client_mod,
        "decode_control_response",
        lambda text: (
            {"result": 0, "eventID": 5},
            {"rvcReqType": bytes([5]), "rvcReqSts": b"\x03", "failureType": 7},
        ),
    )
    with pytest.raises(MgIndiaServerError) as err:
        asyncio.run(c._control("Test", 5, []))
    assert (err.value.code, err.value.failure_type, err.value.reason) == (3, 7, None)
    assert str(err.value) == "Test failed: status b'\\x03'"
    assert c._post_tap_frame.await_count == 1  # no retry


def test_seat_ventilation_levels_and_capability():
    status = parse_status(
        {"basicVehicleStatus": {"frontLeftSeatVentLevel": 3, "frontRightSeatVentLevel": 0}}
    )
    assert (status.front_left_seat_vent_level, status.front_right_seat_vent_level) == (3, 0)
    off = parse_status({"basicVehicleStatus": {"powerMode": 0}})
    assert (off.front_left_seat_vent_level, off.front_right_seat_vent_level) == (None, None)

    def ventilated(**flags):
        return discover_capabilities([{"configuration": {"S61": "1", **flags}}]).ventilated_seats

    assert ventilated(SEATVENT="1") and not ventilated(SEATVENT="0")
    assert not ventilated() and not ventilated(HeatedSeat="1")
