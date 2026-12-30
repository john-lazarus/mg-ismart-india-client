"""What ``status()`` does with the wrong values a parked electric car sends."""

import asyncio

import fake_mg
import pytest
from fake_mg import (
    ASTOR,
    CHARGE,
    COMET,
    LIST,
    SAVED,
    STATUS,
    FakeMg,
    make_client,
    recorded,
)

run = asyncio.run
DAY = 24 * 3600
GOOD_CHARGE = {
    "chargingVoltage": 488, "chargingCurrent": 20000, "chargingState": 0,
    "chargingGunState": 0, "powerLevelPrc": 1000, "fuelRangeElec": 2000,
}  # fmt: skip
GOOD_STATUS = {"fuelLevelPrc": 100, "fuelRange": 2000, "mileage": 50439}
PLACEHOLDER = {"chargingVoltage": 0, "chargingCurrent": 12000, "fuelRangeElec": 850}
EMPTY = {**PLACEHOLDER, "powerLevelPrc": 0}  # a placeholder without a battery level
LOW = {"fuelRange": 850}


@pytest.fixture
def mg(monkeypatch):
    return FakeMg(monkeypatch)


@pytest.fixture(params=["new", "old"])
def server(request):
    return request.param


def script(mg, server, basic, charge):
    """Make the car answer with a good reading and these changes."""
    basic, charge = {**GOOD_STATUS, **basic}, {**GOOD_CHARGE, **charge}
    if server == "new":
        mg.new[STATUS] = [mg.fresh("comet_live_status", **basic)]
        mg.new[CHARGE] = [mg.fresh("comet_charging_status", **charge)]
    else:
        charge["fuelRange"] = charge.pop("fuelRangeElec")
        for key in ("chargingState", "chargingGunState"):
            charge[key] = bool(charge[key])
        mg.old_state, mg.old_charge = basic, charge


def reader(mg, server, vin=COMET):
    client = make_client(mg, vin, server=server)

    def read(basic=None, charge=None, include_charge=True):
        script(mg, client.server, basic or {}, charge or {})
        status = run(client.status(include_charge=include_charge))
        assert client.last_status is status and status.server == client.server
        return status

    read.client = client
    return read


def level(status):
    return status.fuel_level, status.charge.soc


def ranges(status):
    return status.range_km, status.charge.range_km


# --- battery level -------------------------------------------------------------------


# 255 and 2000 are out of range, so there is no percentage at all.
@pytest.mark.parametrize("fuel, soc", [(0, 0), (255, 2000), (0, 2000), (255, 0)])
def test_battery_level_is_held(mg, server, fuel, soc):
    read = reader(mg, server)
    assert level(read({"fuelLevelPrc": 78}, {"powerLevelPrc": 782})) == (78, pytest.approx(78.2))
    status = read({"fuelLevelPrc": fuel}, {"powerLevelPrc": soc})
    assert level(status) == (78, pytest.approx(78.2))
    # What the car sent is still there.
    assert status.raw["basicVehicleStatus"]["fuelLevelPrc"] == fuel
    assert status.charge._raw["powerLevelPrc"] == soc


def test_only_the_wrong_one_is_held(mg, server):
    read = reader(mg, server)
    read({"fuelLevelPrc": 80}, {"powerLevelPrc": 800})
    assert level(read({"fuelLevelPrc": 79}, {"powerLevelPrc": 0})) == (79, 79)
    assert level(read({"fuelLevelPrc": 0}, {"powerLevelPrc": 790})) == (79, 79.0)


def test_each_level_stands_in_for_the_other(mg, server):
    read = reader(mg, server)
    run(read.client.vehicles())  # a status alone does not look up the model on the older server
    assert read({"fuelLevelPrc": 64}, include_charge=False).charge is None
    assert level(read({"fuelLevelPrc": 0}, EMPTY)) == (64, 64.0)
    read = reader(mg, server)
    read({"fuelLevelPrc": 0}, {"powerLevelPrc": 786})
    assert read({"fuelLevelPrc": 0}, include_charge=False).fuel_level == 79


def test_the_fresher_level_wins(mg, server):
    read = reader(mg, server)
    run(read.client.vehicles())
    read({"fuelLevelPrc": 20}, {"powerLevelPrc": 200})
    assert level(read({"fuelLevelPrc": 80}, {"powerLevelPrc": 0})) == (80, 80)
    read({"fuelLevelPrc": 20}, {"powerLevelPrc": 200})
    mg.now += 600
    read({"fuelLevelPrc": 80}, include_charge=False)
    assert level(read({"fuelLevelPrc": 0}, EMPTY)) == (80, 80)


NOT_IDLE = [
    ({"mileage": 50440}, {}),
    ({"powerMode": 2}, {}),
    ({"engineStatus": 1}, {}),
    ({}, {"chargingState": 1, "chargingGunState": 1}),
]


@pytest.mark.parametrize("basic, charge", NOT_IDLE)
def test_nothing_is_held_when_driven_on_or_charging(mg, server, basic, charge):
    read = reader(mg, server)
    read()
    status = read({"fuelLevelPrc": 0, **LOW, **basic}, {"powerLevelPrc": 0, "fuelRangeElec": 850, **charge})
    assert level(status) == (0, 0.0) and ranges(status) == (85.0, 85.0)
    assert ranges(read({**LOW, **basic}, {"fuelRangeElec": 850, **charge})) == (85.0, 85.0)
    assert status.charge.is_plugged_in == bool(charge)


@pytest.mark.parametrize("last, held", [(6, True), (5, False), (2, False)])
def test_a_nearly_empty_battery_may_be_empty(mg, server, last, held):
    read = reader(mg, server)
    read({"fuelLevelPrc": last}, {"powerLevelPrc": last * 10})
    assert level(read({"fuelLevelPrc": 0}, EMPTY)) == ((last, last) if held else (0, 0))


@pytest.mark.parametrize("wait, held", [(DAY - 60, True), (DAY + 60, False)])
def test_good_values_last_a_day(mg, server, wait, held):
    read = reader(mg, server)
    read()
    mg.now += wait / 2
    # Held in between, which does not make it last longer.
    assert level(read({"fuelLevelPrc": 0, **LOW}, EMPTY)) == (100, 100.0)
    mg.now += wait / 2
    status = read({"fuelLevelPrc": 0, **LOW}, {**EMPTY, "chargingCurrent": 20000, "chargingGunState": 1})
    assert level(status) == ((100, 100.0) if held else (0, 0.0))
    assert ranges(status) == ((200.0, 200.0) if held else (85.0, 85.0))


def test_three_wrong_replies_and_then_a_good_one(mg, server):
    read = reader(mg, server)
    read({"fuelLevelPrc": 90, "fuelRange": 1800}, {"powerLevelPrc": 903, "fuelRangeElec": 1800})
    for _ in range(3):
        status = read({"fuelLevelPrc": 0, **LOW}, EMPTY)
        assert level(status) == (90, pytest.approx(90.3)) and ranges(status) == (180.0, 180.0)
        mg.now += 600
    status = read({"fuelLevelPrc": 88, "fuelRange": 1760}, {"powerLevelPrc": 880, "fuelRangeElec": 1760})
    assert level(status) == (88, 88.0) and ranges(status) == (176.0, 176.0)
    status = read({"fuelLevelPrc": 0, **LOW}, EMPTY)
    assert level(status) == (88, 88.0) and ranges(status) == (176.0, 176.0)


def test_first_reading_is_a_placeholder(mg, server):
    status = reader(mg, server)({"fuelLevelPrc": 0, **LOW}, {**EMPTY, "chargingGunState": 1})
    assert level(status) == (0, None) and ranges(status) == (85.0, 85.0)
    assert status.charge.is_plugged_in is True
    # A 0 is only taken for a placeholder with both of its marks.
    for charge in ({"chargingVoltage": 488}, {"chargingCurrent": 20000}):
        assert level(reader(mg, server)({"fuelLevelPrc": 0}, {**EMPTY, **charge})) == (0, 0.0)
    assert level(reader(mg, server)({}, PLACEHOLDER)) == (100, 100.0)


# --- range ---------------------------------------------------------------------------


@pytest.mark.parametrize("good, wrong", [(2000, 850), (540, 220), (480, 200), (2000, 0), (2000, 1390)])
def test_range_is_held(mg, server, good, wrong):
    read = reader(mg, server)
    read({"fuelRange": good}, {"fuelRangeElec": good})
    status = read({"fuelRange": wrong}, {**PLACEHOLDER, "fuelRangeElec": wrong})
    assert ranges(status) == (good / 10, good / 10) and level(status) == (100, 100.0)


def test_missing_range_is_held(mg):
    read = reader(mg, "new")
    read()
    assert ranges(read({"fuelRange": -128}, {"fuelRangeElec": -128})) == (200.0, 200.0)
    assert ranges(read({"fuelRange": -128}, PLACEHOLDER)) == (200.0, 200.0)


def test_right_status_next_to_a_placeholder_charging_reply(mg, server):
    read = reader(mg, server)
    read()
    assert ranges(read({}, PLACEHOLDER)) == (200.0, 200.0)


def test_range_of_70_percent_is_believed(mg, server):
    read = reader(mg, server)
    read()
    assert ranges(read({"fuelRange": 1400}, {"fuelRangeElec": 1400})) == (140.0, 140.0)


@pytest.mark.parametrize("now, held", [(970, True), (969, False), (500, False), (0, True)])
def test_range_follows_a_real_drop_of_the_percentage(mg, server, now, held):
    read = reader(mg, server)
    read()
    status = read({"fuelLevelPrc": now // 10, **LOW}, {"powerLevelPrc": now, "fuelRangeElec": 850})
    assert ranges(status) == ((200.0, 200.0) if held else (85.0, 85.0))


def test_range_is_not_held_through_a_slow_drop(mg, server):
    read = reader(mg, server)
    read()
    for now, kept in ((980, 200.0), (960, 85.0)):
        status = read({"fuelLevelPrc": now // 10, **LOW}, {"powerLevelPrc": now, "fuelRangeElec": 850})
        assert ranges(status) == (kept, kept)


@pytest.mark.parametrize("before, after", [((5, 110), (3, 69)), ((3, 69), (0, 0))])
def test_range_drop_of_a_nearly_empty_battery_is_shown(mg, server, before, after):
    read = reader(mg, server)
    for percent, distance in (before, after):
        status = read(
            {"fuelLevelPrc": percent, "fuelRange": distance},
            {"powerLevelPrc": percent * 10, "fuelRangeElec": distance},
        )
    assert ranges(status) == (after[1] / 10, after[1] / 10)


# --- plug ----------------------------------------------------------------------------


def test_plug_of_a_placeholder_reply_is_not_believed(mg, server):
    read = reader(mg, server)
    plugged = {**PLACEHOLDER, "chargingGunState": 1}
    assert read().charge.is_plugged_in is False
    for _ in range(3):
        assert read({}, plugged).charge.is_plugged_in is False
    # A reply without the two marks is believed (by a Comet the second time),
    # and so is one that says unplugged.
    assert read({}, {"chargingGunState": 1}).charge.is_plugged_in is False
    assert read({}, {"chargingGunState": 1}).charge.is_plugged_in is True
    assert read({}, plugged).charge.is_plugged_in is True
    assert read({}, PLACEHOLDER).charge.is_plugged_in is False
    assert read({}, plugged).charge.is_plugged_in is False
    assert read({"mileage": 50440}, plugged).charge.is_plugged_in is True


PLUG = {"chargingGunState": 1}
PLUG_CHARGING = {"chargingGunState": 1, "chargingState": 1}


def plugs(read, *charges):
    return [read({}, charge).charge.is_plugged_in for charge in charges]


def zs_ev(mg):
    car = {"vin": COMET, "modelName": "ZS EV", "series": "New ZS", "modelYear": "2024"}
    mg.new[LIST], mg.old_cars = [{"vinList": [car]}], [car]


@pytest.mark.parametrize(
    "sent, shown",
    [
        ([{}, PLUG, {}], [False, False, False]),
        ([{}, PLUG, {}, PLUG], [False, False, False, False]),
        ([{}, PLUG, PLUG, PLUG], [False, False, True, True]),
        ([{}, PLUG_CHARGING], [False, True]),
        ([{}, PLUG, PLUG_CHARGING], [False, False, True]),
        ([PLUG], [True]),  # no last good state
    ],
)
def test_a_new_plug_of_a_parked_comet(mg, server, sent, shown):
    assert plugs(reader(mg, server), *sent) == shown


def test_the_same_reading_does_not_confirm_a_plug(mg, server):
    read = reader(mg, server)
    read()
    now = mg.now
    for _ in range(2):
        mg.now = now
        status = read({}, PLUG)
        assert status.charge.is_plugged_in is False
    assert read({}, PLUG).charge.is_plugged_in is True


def test_a_saved_reading_neither_confirms_nor_clears_a_plug(mg):
    read = reader(mg, "new")
    assert plugs(read, {}, PLUG) == [False, False]
    saved(mg, read.client)
    assert plugs(read, PLUG) == [True]


def test_another_car_is_believed_at_once(mg, server):
    zs_ev(mg)
    assert plugs(reader(mg, server), {}, PLUG) == [False, True]


def test_comet_ac_check_uses_the_reply_as_sent(mg, server):
    read = reader(mg, server)
    read()
    script(mg, server, {}, {**EMPTY, "chargingGunState": 1})
    charge = run(read.client.charge_status())
    assert (charge.is_plugged_in, charge.soc) == (True, 0.0)
    # And it is not remembered either.
    assert read({}, {**PLACEHOLDER, "chargingGunState": 1}).charge.is_plugged_in is False


# --- saved readings ------------------------------------------------------------------


def saved(mg, client, **basic):
    mg.new[SAVED] = [recorded("comet_saved_status", **basic)]
    status = run(client.saved_status())
    assert (status.is_saved, status.status_time) == (True, None)
    return status


@pytest.mark.parametrize("mileage, distance", [(50439, 200.0), (50440, 85.0)])
def test_saved_range_is_held_at_the_same_odometer(mg, mileage, distance):
    read = reader(mg, "new")
    read()
    mg.now += 3660  # too old to stand in for a car that was driven
    assert saved(mg, read.client, mileage=mileage, **LOW).range_km == distance


def test_saved_battery_level_is_held(mg):
    read = reader(mg, "new")
    read()
    assert saved(mg, read.client, fuelLevelPrc=0).fuel_level == 100


def test_a_saved_reading_is_never_the_last_good_one(mg):
    read = reader(mg, "new")
    run(read.client.vehicles())
    # Without the charging reply, whose values would cover for a replaced one.
    read(include_charge=False)
    saved(mg, read.client, fuelLevelPrc=60, fuelRange=1300)
    status = read({"fuelLevelPrc": 0, **LOW}, include_charge=False)
    assert (status.fuel_level, status.range_km) == (100, 200.0)
    read = reader(mg, "new")
    saved(mg, read.client)
    status = read({"fuelLevelPrc": 0, **LOW}, EMPTY)
    assert level(status) == (0, None) and ranges(status) == (85.0, 85.0)


def test_saved_values_without_an_earlier_reading_stay_as_sent(mg):
    status = saved(mg, reader(mg, "new").client, fuelLevelPrc=0, **LOW)
    assert (status.fuel_level, status.range_km) == (0, 85.0)


# --- cars and servers ------------------------------------------------------------------


def test_everything_else_stays_as_sent(mg, server):
    read = reader(mg, server)
    read()
    status = read({"fuelLevelPrc": 0, "lockStatus": server == "new", "batteryVoltage": 119}, {**EMPTY, "realtimePower": 200})
    assert (status.locked, status.aux_battery_voltage) == (server == "new", 11.9)
    assert status.charge.battery_energy_kwh == pytest.approx(16.79612)
    assert status.status_time == int(status.status_time) > 0


def test_a_petrol_car_is_left_alone(mg, server):
    read = reader(mg, server, ASTOR)
    read()
    status = read({"fuelLevelPrc": 0, **LOW}, {**EMPTY, "chargingGunState": 1})
    assert level(status) == (0, 0.0) and ranges(status) == (85.0, 85.0)
    assert status.charge.is_plugged_in is True


def test_a_good_reading_counts_on_the_other_server(mg):
    for first, second in (("new", "old"), ("old", "new")):
        read = reader(mg, first)
        read()
        read.client.server = second
        status = read({"fuelLevelPrc": 0, **LOW}, EMPTY)
        assert level(status) == (100, 100.0) and ranges(status) == (200.0, 200.0)


def test_two_cars_on_one_client(mg, server):
    other = "MZ7TEST0000000003"
    cars = [
        {"vin": vin, "brandName": "MG", "modelName": "Windsor EV", "series": "EQ100"}
        for vin in (COMET, other)
    ]
    mg.new[LIST], mg.old_cars = [{"vinList": cars}] * 9, cars
    client = make_client(mg, None, server=server)

    async def read(vin, basic, charge):
        async with client.for_vehicle(vin) as car:
            script(mg, server, basic, charge)
            return await car.status(include_charge=True)

    async def both():
        wrong = {"fuelLevelPrc": 0, **LOW}
        await read(COMET, {}, {})
        # The same odometer, but another car.
        status = await read(other, wrong, EMPTY)
        assert level(status) == (0, None) and ranges(status) == (85.0, 85.0)
        await read(other, {"fuelLevelPrc": 60, "fuelRange": 1300}, {"powerLevelPrc": 600, "fuelRangeElec": 1300})
        client.reset_login_rejection()
        for vin, percent, distance in ((COMET, 100, 200.0), (other, 60, 130.0)) * 2:
            status = await read(vin, wrong, EMPTY)
            assert level(status) == (percent, percent) and ranges(status) == (distance, distance)

    run(both())


def test_energy_of_a_zs_ev_uses_the_held_percentage(mg, server):
    car = {"vin": COMET, "modelName": "ZS EV", "series": "New ZS", "modelYear": "2024"}
    mg.new[LIST], mg.old_cars = [{"vinList": [car]}], [car]
    read = reader(mg, server)
    # A 0 takes the percentage of the same reply, not the older tenths.
    for soc, percent in ((782, 78.2), (0, 78)):
        status = read({"fuelLevelPrc": 78}, {"powerLevelPrc": soc, "realtimePower": 563})
        assert status.charge.soc == pytest.approx(percent)
        assert status.charge.battery_energy_kwh == pytest.approx(39.33, abs=0.01)


@pytest.mark.parametrize(
    "fuel, soc, spare, expected",
    [
        (85, 0, 86, (85, 86.0)),
        (20, 0, 85, (20, 20.0)),  # too far from the other level
        (0, 0, 0, (0, 0.0)),
        (85, None, 86, (85, 85.0)),  # no level is not a level of 0
        (85, 855, 86, (85, 85.5)),  # a real level stays
    ],
)
def test_level_0_takes_the_spare_level(mg, server, fuel, soc, spare, expected):
    if soc is None:  # not sent; the older server: out of range
        soc = -128 if server == "new" else 2000
    basic = {"fuelLevelPrc": fuel, "extendedData1": spare}
    assert level(reader(mg, server)(basic, {"powerLevelPrc": soc})) == expected


def test_level_0_of_a_parked_car_with_a_spare_level(mg):
    charge = {
        "powerLevelPrc": 0, "realtimePower": 591, "chargingState": 0, "chargingGunState": 0,
        "chargingVoltage": 1704, "chargingCurrent": 20000, "chargingType": 81,
        "fuelRangeElec": 4210, "mileage": 2504, "mileageOfDay": 598,
        "chargingTimeLevelPrc": 8191,
    }  # fmt: skip
    status = reader(mg, "new")({"fuelLevelPrc": 85, "extendedData1": 86}, charge)
    assert level(status) == (85, 86.0)


def test_a_spare_level_in_the_charging_reply_is_not_used(mg):
    # The recorded status reply has its own spare level, so set one too far away.
    basic = {"fuelLevelPrc": 85, "extendedData1": 0}
    status = reader(mg, "new")(basic, {"powerLevelPrc": 0, "extendedData1": 86})
    assert level(status) == (85, 85.0)


# --- speed ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "series, speed", [("E230", 67.0), ("F520SR MY26", 6.7)], ids=["comet", "tomahawk"]
)
def test_the_comet_sends_whole_kmh(mg, server, monkeypatch, series, speed):
    car = {"vin": COMET, "brandName": "MG", "modelName": "EV", "series": series}
    mg.new[LIST], mg.old_cars = [{"vinList": [car]}], [car]
    monkeypatch.setitem(fake_mg._GPS["wayPoint"], "speed", 67)
    monkeypatch.setitem(fake_mg._GPS, "gpsStatus", "fix3D")
    way = fake_mg.REPLIES["comet_live_status"]["gpsPosition"]["wayPoint"]
    monkeypatch.setitem(way, "speed", 67)
    status = reader(mg, server)({"powerMode": 2})
    assert (status.gps.speed_kmh, status.is_moving) == (speed, True)
    assert status.gps.raw["wayPoint"]["speed"] == 67


def test_speed_of_a_saved_comet_reading(mg):
    client = reader(mg, "new").client
    reply = recorded("comet_saved_status")
    reply["gpsPosition"]["wayPoint"]["speed"] = 67
    mg.new[SAVED] = [reply]
    assert run(client.saved_status()).gps.speed_kmh == 67.0


# --- range right after a drive -------------------------------------------------------


def driven(mg, server, wait=1800, range_km=56.0, **charge):
    """A good reading at 69 %, then this one, 2.6 km and ``wait`` seconds later."""
    read = reader(mg, server)

    def at(percent, distance, mileage, **charge):
        return read(
            {"fuelLevelPrc": percent, "fuelRange": int(distance * 10), "mileage": mileage},
            {"powerLevelPrc": percent * 10, "fuelRangeElec": int(distance * 10), **charge},
        )

    assert ranges(at(69, 138.0, 51015)) == (138.0, 138.0)
    mg.now += wait
    return at, at(67, range_km, 51041, **charge)


@pytest.mark.parametrize("sent", [56.0, 0.0])
def test_wrong_range_right_after_a_drive(mg, server, sent):
    at, status = driven(mg, server, range_km=sent)
    assert ranges(status) == (134, 134)
    assert status.raw["basicVehicleStatus"]["fuelRange"] == sent * 10
    # The replaced value is not a good one: the age is that of the last sent one.
    mg.now += 1860
    assert ranges(at(67, 56.0, 51041)) == (56.0, 56.0)


def test_missing_range_after_a_drive(mg):
    read = reader(mg, "new")
    read({"fuelLevelPrc": 69, "fuelRange": 1380}, {"powerLevelPrc": 690, "fuelRangeElec": 1380})
    status = read(
        {"fuelLevelPrc": 67, "fuelRange": -128, "mileage": 51041},
        {"powerLevelPrc": 670, "fuelRangeElec": -128},
    )
    assert ranges(status) == (134, 134)


def test_lower_range_shows_after_an_hour(mg, server):
    assert ranges(driven(mg, server, wait=3660)[1]) == (56.0, 56.0)


def test_range_of_70_percent_after_a_drive_is_believed(mg, server):
    assert ranges(driven(mg, server, range_km=94.0)[1]) == (94.0, 94.0)


def test_range_after_a_drive_while_charging_is_as_sent(mg, server):
    status = driven(mg, server, chargingState=1, chargingGunState=1)[1]
    assert ranges(status) == (56.0, 56.0)


@pytest.mark.parametrize(
    "fuel, soc",
    [(80, 800), (255, 2000), (5, 50)],
    ids=["charged in between", "no level", "nearly empty"],
)
def test_range_after_a_drive_needs_a_level_that_fits(mg, server, fuel, soc):
    read = reader(mg, server)
    read({"fuelLevelPrc": 69, "fuelRange": 1380}, {"powerLevelPrc": 690, "fuelRangeElec": 1380})
    status = read(
        {"fuelLevelPrc": fuel, "fuelRange": 50, "mileage": 51041},
        {"powerLevelPrc": soc, "fuelRangeElec": 50},
    )
    assert ranges(status) == (5.0, 5.0)


# --- battery energy ------------------------------------------------------------------

# A parked Comet at 39 %: 6.30 kWh in it and 10.92 used, as scaled to the real pack.
ENERGY = {"powerLevelPrc": 390, "realtimePower": 75, "powerUsageSinceLastCharge": 130}
NO_ENERGY = {"powerLevelPrc": 390, "realtimePower": 0, "powerUsageSinceLastCharge": 206}


def energy(status):
    return status.charge.battery_energy_kwh, status.charge.power_usage_since_last_charge_kwh


def test_energy_of_0_is_held(mg, server):
    read = reader(mg, server)
    good = pytest.approx((6.30, 10.92), abs=0.005)
    assert energy(read({"fuelLevelPrc": 39}, ENERGY)) == good
    for _ in range(2):
        status = read({"fuelLevelPrc": 39}, NO_ENERGY)
        assert energy(status) == good
    assert status.charge._raw["realtimePower"] == 0


@pytest.mark.parametrize("basic, wait", [({"mileage": 50440}, 0), ({"powerMode": 2}, 0), ({}, DAY + 60)])
def test_energy_of_0_without_a_last_good_value(mg, server, basic, wait):
    read = reader(mg, server)
    read({"fuelLevelPrc": 39}, ENERGY)
    mg.now += wait
    assert energy(read({"fuelLevelPrc": 39, **basic}, NO_ENERGY)) == (None, None)


def test_energy_of_0_in_a_first_reading(mg, server):
    assert energy(reader(mg, server)({"fuelLevelPrc": 39}, NO_ENERGY)) == (None, None)


@pytest.mark.parametrize("percent", [0, 5])
def test_energy_of_0_of_a_nearly_empty_battery_is_shown(mg, server, percent):
    basic, charge = {"fuelLevelPrc": percent}, {**NO_ENERGY, "powerLevelPrc": percent * 10}
    assert energy(reader(mg, server)(basic, charge)) == (0, pytest.approx(17.3))


def at(read, percent, raw, **basic):
    """A reading with ``raw`` tenths of a kWh, as the Comet counts them, in its battery."""
    charge = {"powerLevelPrc": percent * 10, "realtimePower": raw, "powerUsageSinceLastCharge": 206 - raw}
    return energy(read({"fuelLevelPrc": percent, **basic}, charge))


def real(raw):
    return pytest.approx((raw / 10 * 17.3 / 20.6, (206 - raw) / 10 * 17.3 / 20.6))


@pytest.mark.parametrize("good, jump", [(200, 206), (182, 193), (172, 184)])
def test_energy_jump_of_a_parked_comet_is_not_believed(mg, server, good, jump):
    read = reader(mg, server)
    assert at(read, 80, good) == real(good)
    # It is not remembered as good either, so it does not confirm itself.
    for _ in range(2):
        assert at(read, 80, jump) == real(good)
    assert at(read, 80, good) == real(good)


@pytest.mark.parametrize(
    "good, percent, raw, basic",
    [
        (201, 80, 204, {}),  # 0.3 kWh but under 2 %
        (175, 80, 176, {}),
        (172, 81, 184, {}),  # a higher level
        (172, 80, 184, {"mileage": 50440}),  # driven
    ],
)
def test_energy_that_may_be_right_passes(mg, server, good, percent, raw, basic):
    read = reader(mg, server)
    at(read, 80, good)
    assert at(read, percent, raw, **basic) == real(raw)


def test_energy_jump_of_another_car_passes(mg, server):
    zs_ev(mg)
    read = reader(mg, server)
    # A ZS EV with 50.3 kWh, which is scaled from 72 when its energy fits that better.
    at(read, 30, 200)
    assert at(read, 30, 206)[0] == pytest.approx(20.6 * 50.3 / 72)
