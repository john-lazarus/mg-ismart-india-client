"""Both MG India servers, scripted. No network.

Requests and replies are the real thing on both sides: signed and encrypted JSON
for the newer server, TAP frames and encrypted JSON for the older one.
"""

import asyncio
import copy
import json
from binascii import unhexlify
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl

from aiohttp import ClientConnectorError
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from mg_ismart_india_client import MgIndiaClient, hash_control_pin, newserver
from mg_ismart_india_client import client as client_mod
from mg_ismart_india_client.bitcodec import PackedBitWriter
from mg_ismart_india_client.crypto import gateway_signature, md5_hex
from mg_ismart_india_client.tap import _decode_v21, _frame_v21, codec11, codec21

REPLIES = json.loads((Path(__file__).parent / "newserver_replies.json").read_text())
COMET, ASTOR = "MZ7TEST0000000001", "MZ7TEST0000000002"
PHONE, PASSWORD, TOKEN = "9876543210", "secret-Pass", "synthetic-bearer"
START = 1798202300  # shortly after the recorded replies

LOGIN, LIST = "/oauth/token", "/vehicle/list"
STATUS, CHARGE = "/vehicle/status", "/vehicle/charging/status"
SAVED, CONTROL = "/vehicle/status/cache", "/vehicle/control"

PENDING = object()
DONE = {"rvcReqSts": "Ag==", "rvcReqType": "Bg=="}


def no_connection():
    key = SimpleNamespace(host="mg.invalid", port=443, ssl=True)
    return ClientConnectorError(key, OSError(111, "refused"))


class Http:
    def __init__(self, status, text=""):
        self.status, self.text = status, text


def recorded(name, **changes):
    """A recorded reply, with ``changes`` merged into its main block."""
    data = copy.deepcopy(REPLIES[name])
    for key in ("basicVehicleStatus", "chargingStatus"):
        if key in data:
            data[key].update(changes)
    return data


class _Response:
    def __init__(self, status=200, text="", headers=None):
        self.status, self._text, self.headers = status, text, headers or {}

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _aes(key, iv):
    return AES.new(unhexlify(key), AES.MODE_CBC, unhexlify(iv))


def _encrypted(payload, event_id=None):
    headers = {"APP-SEND-DATE": "1798202300000", "ORIGINAL-CONTENT-TYPE": "application/json"}
    if event_id:
        headers["event-id"] = event_id
    cipher = _aes(md5_hex("17982023000001application/json"), md5_hex("1798202300000"))
    return _Response(200, cipher.encrypt(pad(json.dumps(payload).encode(), 16)).hex(), headers)


class FakeMg:
    """Stands in for the aiohttp session. ``new[path]`` holds the scripted replies."""

    def __init__(self, monkeypatch):
        self.now = float(START)
        self.new = {
            LOGIN: [{"access_token": TOKEN, "expires_in": 1}] * 9,
            LIST: [REPLIES["vehicle_list"]] * 9,
        }
        self.calls = []  # (path, event id, body or form) on the newer server
        self.old_calls = []  # "login", "pin", "status", "charge", "command <type>", path
        self.old_down = False
        self.old_login_error = None
        self.old_cars = [
            {"vin": COMET, "modelName": "COMET EV EXCLUSIVE FC", "series": "E230"},
            {"vin": ASTOR, "modelName": "ZS ASTOR VTi-TECH CVT SAVVY RED", "series": "New ZS"},
        ]
        self.old_state = {}
        self.old_charge = None
        self.old_results = [b"\x02"] * 9
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now)
        monkeypatch.setattr(client_mod, "time", clock)
        monkeypatch.setattr(newserver, "time", clock)

        async def sleep(seconds):
            self.now += seconds

        monkeypatch.setattr(asyncio, "sleep", sleep)

    # --- what was asked ---

    def count(self, path):
        return sum(call[0] == path for call in self.calls)

    @property
    def commands_sent(self):
        """Commands given to the newer server; repeats with an event id only poll."""
        return sum(call[:2] == (CONTROL, "0") for call in self.calls)

    @property
    def old_commands(self):
        return [call for call in self.old_calls if call.startswith("command")]

    # --- newer server ---

    def request(self, method, url, *, data, headers, timeout, allow_redirects):
        assert url.startswith(newserver.BASE_URL) and allow_redirects is False
        self.now += 1
        target = url.removeprefix(newserver.BASE_URL)
        path, _, query = target.partition("?")
        kind, stamp = headers["ORIGINAL-CONTENT-TYPE"], headers["APP-SEND-DATE"]
        signed = f"{target}459771{headers.get('blade-auth', '')}app"
        assert headers["APP-VERIFICATION-STRING"] == gateway_signature(signed, stamp, kind, data or "")
        assert (path == LOGIN) == ("Authorization" in headers) == ("blade-auth" not in headers)
        assert method == ("POST" if path in (LOGIN, CONTROL) else "GET")
        body = dict(parse_qsl(query))
        if data:
            cipher = _aes(md5_hex(md5_hex(signed) + stamp + "1" + kind), md5_hex(stamp))
            text = unpad(cipher.decrypt(unhexlify(data)), 16).decode()
            body = dict(parse_qsl(text)) if path == LOGIN else json.loads(text)
        self.calls.append((path, headers.get("event-id"), body))
        script = self.new.get(path)
        assert script, f"no reply left for {path}"
        reply = script.pop(0)
        if callable(reply):
            reply = reply()
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, Http):
            return _Response(reply.status, reply.text)
        if reply is PENDING:
            return _encrypted({"code": 0, "message": "success"}, event_id=f"ev{len(self.calls)}")
        if isinstance(reply, tuple):
            return _encrypted({"code": reply[0], "message": reply[1]})
        return _encrypted({"code": 0, "message": "success", "data": reply})

    def fresh(self, name, **changes):
        """A scripted reading that is as new as the request for it."""
        return lambda: {**recorded(name, **changes), "statusTime": int(self.now)}

    # --- older server ---

    def get(self, url, *, params, headers, timeout):
        path = url.removeprefix(client_mod.GATEWAY_BASE)
        self.old_calls.append(path)
        if self.old_down:
            raise no_connection()
        return _encrypted({"code": 0, "data": {"list": self.old_cars}})

    def post(self, url, *, data, headers, timeout):
        self.now += 1
        if url == client_mod.TAP_LOGIN_URL:
            return _Response(text=self._old_login_or_pin(data))
        request, app = _decode_v21(data)
        if request["applicationID"] == "510":
            return _Response(text=self._old_command(request, app))
        charge = request["messageID"] == 8
        self.old_calls.append("charge" if charge else "status")
        if self.old_down:
            raise no_connection()
        if charge and self.old_charge is None:
            return _Response(text=self._frame("511", b"", request["vin"], result=5))
        shape = {"statusTime": int(self.now), "gpsPosition": _GPS}
        if charge:
            shape["vehicleChargingStatus"] = {**_OLD_CHARGE, **self.old_charge}
            app = codec21().encode("OTARVMVehicleChargingStatusResp", shape)
        else:
            shape["basicVehicleStatus"] = {**_OLD_BASIC, **self.old_state}
            app = codec21().encode("OTARVMVehicleStatusResp513", shape)
        return _Response(text=self._frame("511", app, request["vin"]))

    def _old_login_or_pin(self, data):
        fields = {
            "eventCreationTime": 1,
            "messageID": 1,
            "iccID": "12345678901234567890",
            "applicationDataLength": 0,
            "applicationDataProtocolVersion": 513,
        }
        try:
            client_mod.decode_pin_response(data)
            self.old_calls.append("pin")
            body = codec11().encode("MPDispatcherBodyV11", {**fields, "applicationID": "313", "result": 0})
            return "00001" + (bytes((17, 0, len(body) + 4, 0)) + body).hex()
        except ValueError:
            self.old_calls.append("login")
        if self.old_down:
            raise no_connection()
        if self.old_login_error:
            fields.update(applicationID="501", result=15030, errorMessage=self.old_login_error)
            body = codec11().encode("MPDispatcherBodyV11", fields)
            return "00001" + (bytes((17, 0, len(body) + 4, 0)) + body).hex()
        writer = PackedBitWriter()
        writer.write(0, 6)
        writer.write_string("T" * 40, 40, 40)
        writer.write_string("T" * 40, 40, 40)
        dispatcher = bytearray.fromhex(client_mod.LOGIN_DISPATCHER_TEMPLATE_HEX)
        dispatcher[2:4] = bytes((len(dispatcher), 0))
        return "00001" + (bytes(dispatcher) + writer.bytes()).hex()

    def _old_command(self, request, app):
        kind = codec21().decode("OTARVCReq", app)["rvcReqType"]
        self.old_calls.append(f"command {kind[0]}")
        result = {
            "rvcReqType": kind,
            "rvcReqSts": self.old_results.pop(0),
            "gpsPosition": _GPS,
            "basicVehicleStatus": _OLD_BASIC,
        }
        return self._frame("510", codec21().encode("OTARVCStatus513", result), request["vin"])

    @staticmethod
    def _frame(app_id, app, vin, result=0):
        fields = {
            "applicationID": app_id,
            "vin": vin,
            "messageID": 1,
            "eventCreationTime": 1,
            "applicationDataLength": len(app),
            "result": result,
        }
        return _frame_v21(codec21().encode("MPDispatcherBody", fields), app)


_GPS = {
    "wayPoint": {
        "position": {"latitude": 0, "longitude": 0, "altitude": 0},
        "heading": 0, "speed": 0, "hdop": 0, "satellites": 0,
    },
    "timestamp4Short": {"seconds": 0},
    "gpsStatus": "noGpsSignal",
}  # fmt: skip
_OLD_BASIC = {
    **dict.fromkeys(
        ("driverDoor", "passengerDoor", "rearLeftDoor", "rearRightDoor", "bootStatus",
         "bonnetStatus", "lockStatus", "sideLightStatus", "dippedBeamStatus",
         "mainBeamStatus", "canBusActive", "handBrake"), False),
    **dict.fromkeys(
        ("engineStatus", "powerMode", "lastKeySeen", "currentJourneyDistance",
         "currentJourneyID", "interiorTemperature", "exteriorTemperature",
         "remoteClimateStatus", "timeOfLastCANBUSActivity", "clstrDspdFuelLvlSgmt",
         "batteryVoltage"), 0),
    "fuelLevelPrc": 42,  # tells a reading of the older server from the recorded ones
    "fuelRange": 1000,
    "mileage": 5000,
}  # fmt: skip
_OLD_CHARGE = {
    "realtimePower": 206, "powerLevelPrc": 1000, "chargingState": False,
    "chargingGunState": False, "fuelRange": 2000, "chargingType": 0,
    "chargingTimeLevelPrc": 65535, "startTime": 0, "endTime": 0,
    "chargingCurrent": 20000, "chargingVoltage": 0, "workingCurrent": 20000,
    "workingVoltage": 0, "mileageSinceLastCharge": 0, "powerUsageSinceLastCharge": 0,
    "lastChargeEndingPower": 206, "chargingDuration": 0, "mileage": 50439,
}  # fmt: skip


def make_client(fake, vin=COMET, *, pin=True, **kwargs):
    return MgIndiaClient(
        fake, PHONE, PASSWORD, vin=vin, pin_hash=hash_control_pin("1234") if pin else None, **kwargs
    )
