from __future__ import annotations

import asyncio

import pytest

from mg_ismart_india_client import MgIndiaClient

pytestmark = pytest.mark.usefixtures("old_server")


class _Response:
    status = 200
    headers = {}

    async def text(self):
        return "ok"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Session:
    def __init__(self, client=None):
        self.client = client
        self.posts = 0

    def post(self, *args, **kwargs):
        self.posts += 1
        if self.client is not None:
            assert self.client.token == "token"
            assert self.client.uid == "uid"
            assert self.client.vin == "VIN12345678901234"
        return _Response()


def test_verify_pin_logs_in_before_pin_request(monkeypatch):
    async def run():
        client = MgIndiaClient(
            _Session(),
            "9876543210",
            "secret",
            vin="VIN12345678901234",
            pin_hash="A" * 32,
        )
        client.session.client = client
        calls = []

        async def login():
            calls.append("login")
            client.uid = "uid"
            client.token = "token"

        monkeypatch.setattr(client, "login", login)
        monkeypatch.setattr(
            "mg_ismart_india_client.client.decode_pin_response",
            lambda _text: {"result": 0},
        )

        await client.verify_pin()

        assert calls == ["login"]
        assert client.session.posts == 1

    asyncio.run(run())


def test_control_polls_with_returned_event_id(monkeypatch):
    async def run():
        client = MgIndiaClient(
            _Session(),
            "9876543210",
            "secret",
            vin="VIN12345678901234",
            pin_hash="A" * 32,
        )
        client.uid = "uid"
        client.token = "token"
        event_ids = []
        responses = [
            ({"result": 4, "eventID": 123}, None),
            ({"result": 0}, {"rvcReqSts": b"\x02"}),
        ]

        async def verify_pin():
            return None

        def encode(_uid, _token, _vin, event_id, _typ, _params):
            event_ids.append(event_id)
            return "body"

        def decode(_text):
            return responses.pop(0)

        monkeypatch.setattr(client, "verify_pin", verify_pin)
        monkeypatch.setattr(
            "mg_ismart_india_client.client.encode_control_request",
            encode,
        )
        monkeypatch.setattr(
            "mg_ismart_india_client.client.decode_control_response",
            decode,
        )

        await client._control("Climate", 6, [(1, b"\x01")])

        assert event_ids == [0, 123]

    asyncio.run(run())


def test_control_methods_use_mg_india_parameter_shapes(monkeypatch):
    async def run():
        client = MgIndiaClient(
            _Session(),
            "9876543210",
            "secret",
            vin="VIN12345678901234",
            pin_hash="A" * 32,
        )
        calls = []

        async def fake_control(name, typ, params):
            calls.append((name, typ, params))

        monkeypatch.setattr(client, "_control", fake_control)

        await client.control_door_lock(False)
        await client.control_climate(True)
        await client.find_my_car()
        await client.release_tailgate()
        await client.control_windows(True, (9, 10, 11, 12))
        await client.control_sunroof(False)
        await client.control_heated_seats(2, 1)

        assert calls[0] == (
            "Door lock",
            2,
            [(4, b"\x00"), (5, b"\x00"), (6, b"\x00"), (7, b"\x03"), (255, b"\x00")],
        )
        assert calls[1] == (
            "Climate",
            6,
            [(19, b"\x03"), (20, b"\x03"), (255, b"\x00")],
        )
        assert calls[2] == (
            "Find my car",
            0,
            [(1, b"\x01"), (2, b"\x01"), (3, b"\x01"), (255, b"\x00")],
        )
        assert calls[3] == (
            "Tailgate",
            2,
            [(4, b"\x00"), (5, b"\x00"), (6, b"\x00"), (7, b"\x02"), (255, b"\x00")],
        )
        assert calls[4] == (
            "Windows",
            3,
            [
                (8, b"\x00"),
                (9, b"\x01"),
                (10, b"\x01"),
                (11, b"\x01"),
                (12, b"\x01"),
                (13, b"\x03"),
            ],
        )
        assert calls[5] == (
            "Sunroof",
            3,
            [
                (8, b"\x01"),
                (9, b"\x00"),
                (10, b"\x00"),
                (11, b"\x00"),
                (12, b"\x00"),
                (13, b"\x00"),
            ],
        )
        assert calls[6] == (
            "Heated seats",
            5,
            [(17, b"\x02"), (18, b"\x01"), (255, b"\x00")],
        )

    asyncio.run(run())


def test_for_vehicle_serializes_cars_and_keeps_per_vin_state():
    from mg_ismart_india_client import Capabilities, Vehicle

    async def run():
        client = MgIndiaClient(object(), "9876543210", "secret")
        events = []

        async def use(vin, pin):
            async with client.for_vehicle(vin, pin) as bound:
                events.append(("in", vin))
                await asyncio.sleep(0)
                assert (bound.vin, bound.pin_hash, bound.vehicle) == (vin, pin, None)
                bound.vehicle = Vehicle(vin, vin)
                bound.capabilities = Capabilities(climate=vin == "VIN_A")
                events.append(("out", vin))

        await asyncio.gather(use("VIN_A", "A" * 32), use("VIN_B", None))
        # the lock keeps one car's block from interleaving with the other's
        assert events == [("in", "VIN_A"), ("out", "VIN_A"), ("in", "VIN_B"), ("out", "VIN_B")]

        try:
            async with client.for_vehicle("VIN_A") as bound:
                assert bound.vehicle.vin == "VIN_A"
                assert bound.capabilities.climate is True
                bound.vehicle = Vehicle("VIN_A", "renamed")
                raise RuntimeError("boom")
        except RuntimeError:
            pass

        async with client.for_vehicle("VIN_A") as bound:
            assert bound.vehicle.name == "renamed"
        async with client.for_vehicle("VIN_B") as bound:
            assert (bound.vehicle.vin, bound.capabilities.climate) == ("VIN_B", False)

    asyncio.run(run())


def _client():
    return MgIndiaClient(
        _Session(), "9876543210", "secret", vin="VIN12345678901234", pin_hash="A" * 32
    )


def test_heated_seats_keep_the_other_seat(monkeypatch):
    from mg_ismart_india_client import MgIndiaApiError, Status

    async def run():
        client = _client()
        sent = []

        async def fake_control(name, typ, params):
            sent.append(params)

        monkeypatch.setattr(client, "_control", fake_control)
        try:
            await client.control_heated_seats(driver=1)
            raise AssertionError("expected MgIndiaApiError")
        except MgIndiaApiError:
            pass
        assert sent == []

        client.last_status = Status(front_left_seat_heat_level=2, front_right_seat_heat_level=1)
        await client.control_heated_seats(passenger=3)
        assert sent == [[(17, b"\x02"), (18, b"\x03"), (255, b"\x00")]]

    asyncio.run(run())


def test_door_lock_verifies_on_indeterminate_outcome(monkeypatch):
    from types import SimpleNamespace

    from mg_ismart_india_client import MgIndiaCommandIndeterminate, Status

    async def run():
        client = _client()

        async def control(*args):
            raise MgIndiaCommandIndeterminate("Door lock completion is unknown")

        async def status():
            return Status(status_time=1000, locked=True)

        monkeypatch.setattr(client, "_control", control)
        monkeypatch.setattr(client, "status", status)

        def clock():
            ticks = iter([999.5, 1001.0])  # verification start, then "now"
            monkeypatch.setattr(
                "mg_ismart_india_client.client.time", SimpleNamespace(time=lambda: next(ticks))
            )

        clock()
        await client.control_door_lock(True)  # fresh status shows locked: success
        clock()
        try:
            await client.control_door_lock(False)  # fresh status shows locked: not proven
            raise AssertionError("expected MgIndiaCommandIndeterminate")
        except MgIndiaCommandIndeterminate:
            pass

    asyncio.run(run())


def test_estimated_completion_time():
    from dataclasses import fields

    from mg_ismart_india_client import ChargeStatus

    def make(charging):
        kw = {f.name: None for f in fields(ChargeStatus) if f.init and f.name != "_raw"}
        kw.update(
            is_charging=charging, status_time=1_800_000_030, charge_time_remaining_min=90
        )
        return ChargeStatus(**kw)

    assert make(True).estimated_completion_time == 1_800_005_400
    assert make(False).estimated_completion_time is None
