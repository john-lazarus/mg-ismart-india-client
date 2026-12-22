"""Synthetic TAP charging payloads; no real location or account data."""
import unittest

from mg_ismart_india_client.tap import _decode_charge_app, codec21


def make_app(length, *, charging=False, time_level=0x3FF, omit=()):
    # Optional fields set the encoded length. The position
    # is deliberately a synthetic no-fix point, not a captured GPS record.
    cs = {
        "realtimePower": 400,
        "powerLevelPrc": 752,
        "chargingState": charging,
        "chargingGunState": charging,
        "fuelRange": 2880,
        "chargingType": 1,
        "chargingTimeLevelPrc": time_level,
        "startTime": 0,
        "endTime": 0,
        "chargingCurrent": 20000,
        "chargingVoltage": 1598,
        "workingCurrent": 20000,
        "workingVoltage": 160,
        "mileageSinceLastCharge": 100,
        "powerUsageSinceLastCharge": 25,
        "mileageOfDay": 100,
        "powerUsageOfDay": 25,
        "chargingDuration": 0,
        "lastChargeEndingPower": 500,
        "totalBatteryCapacity": 500,
        "mileage": 123450,
    }
    if length == 63:
        for key in ("mileageOfDay", "powerUsageOfDay", "lastChargeEndingPower"):
            del cs[key]
    for key in omit:
        del cs[key]

    frame = {
        "statusTime": 100,
        "gpsPosition": {
            "wayPoint": {
                "position": {"latitude": 0, "longitude": 0, "altitude": 0},
                "heading": 0,
                "speed": 0,
                "hdop": 0,
                "satellites": 0,
            },
            "timestamp4Short": {"seconds": 0},
            "gpsStatus": "noGpsSignal",
        },
        "vehicleChargingStatus": cs,
    }
    app = codec21().encode("OTARVMVehicleChargingStatusResp", frame)
    if len(app) != length:
        raise AssertionError(f"Expected {length} bytes, got {len(app)}")
    return app


class ChargeFrameTests(unittest.TestCase):
    def test_69_byte_frame_and_idle_countdown(self):
        app = make_app(69)
        charge = _decode_charge_app(app)
        self.assertIsNotNone(charge)
        self.assertAlmostEqual(charge.soc, 75.2)
        self.assertAlmostEqual(charge.range_km, 288.0)
        self.assertFalse(charge.is_charging)
        self.assertFalse(charge.is_plugged_in)
        self.assertIsNone(charge.charge_time_remaining_min)

    def test_65_and_67_byte_frames_decode(self):
        for size, omit in (
            (67, ("mileageOfDay",)),
            (65, ("mileageOfDay", "powerUsageOfDay")),
        ):
            with self.subTest(size=size):
                charge = _decode_charge_app(make_app(size, omit=omit))
                self.assertIsNotNone(charge)
                self.assertAlmostEqual(charge.soc, 75.2)

    def test_63_byte_frame_still_decodes(self):
        charge = _decode_charge_app(make_app(63, charging=True, time_level=45))
        self.assertIsNotNone(charge)
        self.assertAlmostEqual(charge.soc, 75.2)
        self.assertEqual(charge.charge_time_remaining_min, 45)

    def test_existing_sentinel_and_active_countdown(self):
        for size in (63, 69):
            with self.subTest(size=size):
                idle = _decode_charge_app(make_app(size, time_level=0xFFFF))
                active = _decode_charge_app(
                    make_app(size, charging=True, time_level=0x3FF)
                )
                self.assertIsNotNone(idle)
                self.assertIsNotNone(active)
                self.assertIsNone(idle.charge_time_remaining_min)
                self.assertTrue(active.is_charging)
                self.assertEqual(active.charge_time_remaining_min, 1023)

    def test_reject_trailing_data_and_other_lengths(self):
        # A valid 63-byte payload plus trailing bytes may still be decodable
        # by ASN.1, but cannot re-encode exactly as a valid 69-byte payload.
        app = make_app(63) + bytes(6)
        self.assertEqual(len(app), 69)
        self.assertIsNone(_decode_charge_app(app))
        valid = make_app(69)
        self.assertIsNone(_decode_charge_app(valid[:-1]))
        self.assertIsNone(_decode_charge_app(valid + b"\x00"))
        self.assertIsNone(_decode_charge_app(bytes(195)))
        self.assertIsNone(_decode_charge_app(None))


if __name__ == "__main__":
    unittest.main()
