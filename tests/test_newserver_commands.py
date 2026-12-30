"""Commands: which server gets them, how often, and what a doubtful outcome does."""

import asyncio
import base64

import pytest
from fake_mg import (
    ASTOR,
    CHARGE,
    COMET,
    CONTROL,
    DONE,
    LIST,
    LOGIN,
    PENDING,
    PHONE,
    STATUS,
    TOKEN,
    FakeMg,
    Http,
    make_client,
    no_connection,
    recorded,
)

from mg_ismart_india_client import (
    MgIndiaApiError,
    MgIndiaCommandIndeterminate,
    MgIndiaCommandRefused,
    MgIndiaPinRequired,
    MgIndiaServerError,
    MgIndiaVehicleUnreachable,
)

run = asyncio.run


@pytest.fixture
def mg(monkeypatch):
    return FakeMg(monkeypatch)


def result(status, **more):
    return {"rvcReqSts": base64.b64encode(bytes([status])).decode(), **more}


# Every way a command can end without a clear answer. The first group may or may not
# have reached MG, in the second MG had accepted the command.
UNCLEAR = {
    "timeout": [TimeoutError()],
    "http 502": [Http(502)],
    "unreadable": [Http(200, "<html>")],
    "no cursor": [{}],
    "unknown code": [(5, "Odd")],
    "late timeout": [PENDING, TimeoutError(), TimeoutError()],
    "late http 500": [PENDING, Http(500), no_connection()],
    "late code 4": [PENDING, (4, "x")],
    "late code 6": [PENDING, (6, "x")],
    "late sign-out": [PENDING, (401, "x")],
    "never done": [PENDING] + [result(1)] * 20,
}
# Failures before MG accepted it, with the number of times it was offered.
NOT_ACCEPTED = {
    "code 6": ([(6, "Service unavailable")], 1),
    "http 404": ([Http(404)] * 2, 2),
    "no connection": ([no_connection(), no_connection()], 2),
}


def test_command_needs_no_pin_and_is_sent_once(mg):
    mg.new[CONTROL] = [PENDING, PENDING, DONE]
    run(make_client(mg, ASTOR, pin=False).control_door_lock(False))
    polls = [call for call in mg.calls if call[0] == CONTROL]
    assert [event_id for _, event_id, _ in polls] == ["0", "ev3", "ev4"]
    body = polls[0][2]
    assert body["rvcReqType"] == "2" and len(body["vin"]) == 64
    sent = [(p["paramId"], base64.b64decode(p["paramValue"])) for p in body["rvcParams"]]
    assert sent == [(4, b"\0"), (5, b"\0"), (6, b"\0"), (7, b"\3"), (255, b"\0")]
    assert mg.commands_sent == 1 and mg.count(STATUS) == 0 and mg.old_calls == []


@pytest.mark.parametrize(
    "command, kind, params",
    [
        (lambda c: c.control_door_lock(True), "1", None),
        (lambda c: c.control_climate(True), "6", [(19, 3), (20, 3), (255, 0)]),
        (lambda c: c.control_climate(False), "6", [(19, 0), (20, 0), (255, 0)]),
        (lambda c: c.find_my_car(), "0", [(1, 1), (2, 1), (3, 1), (255, 0)]),
        (lambda c: c.release_tailgate(), "2", [(4, 0), (5, 0), (6, 0), (7, 2), (255, 0)]),
        (lambda c: c.control_windows(True, (9,)), "3", [(8, 0), (9, 1), (10, 0), (11, 0), (12, 0), (13, 3)]),
        (lambda c: c.control_sunroof(True), "3", [(8, 1), (9, 0), (10, 0), (11, 0), (12, 0), (13, 3)]),
        (lambda c: c.control_heated_seats(1, 2), "5", [(17, 1), (18, 2), (255, 0)]),
        (lambda c: c.control_ventilated_seat("driver", 3), "22", [(27, 3), (255, 0)]),
        (lambda c: c.control_ventilated_seat("driver", 0), "22", [(27, 0), (255, 0)]),
        (lambda c: c.control_ventilated_seat("passenger", 1), "22", [(28, 1), (255, 0)]),
    ],
)
def test_same_types_and_parameters_as_the_old_server(mg, command, kind, params):
    mg.new[CONTROL] = [{"rvcReqSts": 2}]
    run(command(make_client(mg, ASTOR, pin=False)))
    ((_, _, body),) = [call for call in mg.calls if call[0] == CONTROL]
    sent = body["rvcParams"] and [
        (p["paramId"], base64.b64decode(p["paramValue"])[0]) for p in body["rvcParams"]
    ]
    assert (body["rvcReqType"], sent) == (kind, params)


def test_window_command_without_a_window_is_not_sent(mg):
    client = make_client(mg, ASTOR, pin=False)
    with pytest.raises(MgIndiaApiError, match="No windows"):
        run(client.control_windows(True, ()))
    assert mg.commands_sent == 0 and mg.old_calls == []


@pytest.mark.parametrize("first", [[], [PENDING]])
def test_refusal_carries_the_reason_and_is_final(mg, first):
    mg.new[CONTROL] = [*first, (8, f"Vehicle not locked {PHONE} {TOKEN}")]
    with pytest.raises(MgIndiaCommandRefused) as err:
        run(make_client(mg, ASTOR).control_door_lock(True))
    assert isinstance(err.value, MgIndiaServerError)
    assert (err.value.code, str(err.value)) == (8, "Door lock was refused")
    assert err.value.reason == "Vehicle not locked [redacted] [redacted]"
    assert mg.commands_sent == 1 and mg.count(STATUS) == 0 and mg.old_calls == []


def test_failure_status_is_a_refusal(mg):
    mg.new[CONTROL] = [PENDING, result(3, failureType=7)]
    with pytest.raises(MgIndiaCommandRefused) as err:
        run(make_client(mg, ASTOR).release_tailgate())
    assert (err.value.code, err.value.failure_type, err.value.reason) == (3, 7, None)
    assert mg.commands_sent == 1 and mg.old_calls == []


def test_car_not_reached_is_not_sent_again(mg):
    mg.new[CONTROL] = [(4, "try later")]
    with pytest.raises(MgIndiaVehicleUnreachable):
        run(make_client(mg, ASTOR).control_door_lock(True))
    assert mg.commands_sent == 1 and mg.count(STATUS) == 0 and mg.old_calls == []


def test_signed_out_before_accepting_is_repeated_once(mg):
    mg.new[CONTROL] = [(401, "x"), DONE]
    client = make_client(mg, ASTOR)
    run(client.find_my_car())
    assert mg.commands_sent == 2 and mg.count(LOGIN) == 2
    mg.new[CONTROL] = [(401, "x"), (401, "x")]
    with pytest.raises(MgIndiaApiError, match="remains invalid"):
        run(client.find_my_car())
    assert mg.commands_sent == 4 and mg.old_calls == []


@pytest.mark.parametrize("why", UNCLEAR)
def test_unclear_outcome_with_the_target_reached_is_success(mg, why):
    mg.new[CONTROL] = list(UNCLEAR[why])
    mg.new[STATUS] = [mg.fresh("astor_live_status", lockStatus=0)]
    run(make_client(mg, ASTOR).control_door_lock(False))
    mg.new[CONTROL] = list(UNCLEAR[why])
    mg.new[STATUS] = [mg.fresh("astor_live_status", remoteClimateStatus=2)]
    run(make_client(mg, ASTOR).control_climate(True))
    assert mg.commands_sent == 2 and mg.count(STATUS) == 2 and mg.old_calls == []


@pytest.mark.parametrize("why", UNCLEAR)
def test_unclear_outcome_never_goes_to_the_old_server(mg, why):
    # The status shows the old state, but the command can still arrive.
    client = make_client(mg, ASTOR)
    for sent, (command, state) in enumerate(
        [
            (client.control_door_lock(False), {"lockStatus": 1}),
            (client.control_climate(True), {"remoteClimateStatus": 0}),
            (client.control_climate(False), {"remoteClimateStatus": 2}),
        ],
        start=1,
    ):
        mg.new[CONTROL] = list(UNCLEAR[why])
        mg.new[STATUS] = [mg.fresh("astor_live_status", **state)]
        with pytest.raises(MgIndiaCommandIndeterminate):
            run(command)
        assert (mg.commands_sent, mg.old_commands) == (sent, [])
        assert mg.count(STATUS) == sent
    assert mg.old_calls == []


@pytest.mark.parametrize(
    "reading",
    [
        lambda mg: [recorded("astor_live_status", lockStatus=1)],  # older than the command
        lambda mg: [recorded("astor_live_status", lockStatus=0)],
        lambda mg: [mg.fresh("astor_live_status", lockStatus=-128)],
        lambda mg: [(4, "x"), (4, "x")],
        lambda mg: [(8, "busy")],
    ],
)
def test_unclear_outcome_without_proof_is_never_resent(mg, reading):
    mg.new[CONTROL] = [TimeoutError()]
    mg.new[STATUS] = reading(mg)
    with pytest.raises(MgIndiaCommandIndeterminate):
        run(make_client(mg, ASTOR).control_door_lock(False))
    assert mg.commands_sent == 1 and mg.old_calls == []


@pytest.mark.parametrize("why", UNCLEAR)
def test_other_commands_stay_unclear(mg, why):
    mg.new[CONTROL] = list(UNCLEAR[why])
    with pytest.raises(MgIndiaCommandIndeterminate) as err:
        run(make_client(mg, ASTOR).release_tailgate())
    if why == "unknown code":
        assert err.value.__cause__.reason == "Odd"
    assert mg.commands_sent == 1 and mg.count(STATUS) == 0 and mg.old_calls == []


@pytest.mark.parametrize("why", NOT_ACCEPTED)
def test_not_accepted_goes_to_the_old_server_with_the_pin(mg, why):
    replies, offered = NOT_ACCEPTED[why]
    mg.new[CONTROL] = list(replies)
    client = make_client(mg, ASTOR)
    run(client.find_my_car())
    assert mg.commands_sent == offered
    assert mg.old_calls == ["login", "pin", "command 0"]
    run(client.find_my_car())  # and stays there for a while
    assert mg.commands_sent == offered and mg.old_calls[3:] == ["pin", "command 0"]


@pytest.mark.parametrize("why", NOT_ACCEPTED)
def test_old_server_without_a_pin_sends_nothing(mg, why):
    mg.new[CONTROL] = list(NOT_ACCEPTED[why][0])
    client = make_client(mg, ASTOR, pin=False)
    for _ in range(2):
        for command in (client.control_door_lock(True), client.control_climate(False)):
            with pytest.raises(MgIndiaPinRequired):
                run(command)
    assert mg.old_calls == [] and mg.count(STATUS) == 0


def test_second_try_of_an_unsent_command_can_get_lost_too(mg):
    mg.new[CONTROL] = [no_connection(), TimeoutError()]
    with pytest.raises(MgIndiaCommandIndeterminate):
        run(make_client(mg, ASTOR).find_my_car())
    assert mg.old_calls == []


def test_login_lost_during_a_command_goes_to_the_old_server(mg):
    mg.new[CONTROL] = [(401, "x")]
    mg.new[LOGIN][1:] = [Http(503), Http(503)]
    run(make_client(mg, ASTOR).find_my_car())
    assert mg.commands_sent == 1 and mg.old_calls == ["login", "pin", "command 0"]


@pytest.mark.parametrize(
    "replies, error",
    [
        ([(8, "No")], MgIndiaCommandRefused),
        ([(4, "x")], MgIndiaVehicleUnreachable),
        ([TimeoutError()], MgIndiaCommandIndeterminate),
    ],
)
def test_climate_off_checks_the_status_before_failing(mg, replies, error):
    client = make_client(mg, ASTOR)
    mg.new[CONTROL] = list(replies)
    mg.new[STATUS] = [mg.fresh("astor_live_status", remoteClimateStatus=0)]
    run(client.control_climate(False))
    mg.new[CONTROL] = list(replies)
    mg.new[STATUS] = [(4, "x"), (4, "x")]
    with pytest.raises(error):
        run(client.control_climate(False))
    if error is not MgIndiaCommandIndeterminate:
        mg.new[CONTROL] = list(replies)
        mg.new[STATUS] = [mg.fresh("astor_live_status", remoteClimateStatus=2)]
        with pytest.raises(error):
            run(client.control_climate(False))
    assert mg.old_calls == []


def test_climate_off_checks_the_status_on_the_old_server_too(mg):
    mg.new[LIST] = [(6, "x")]
    mg.old_results = [b"\x03", b"\x03"]
    client = make_client(mg, ASTOR)
    run(client.control_climate(False))
    assert mg.old_calls == ["login", "pin", "command 6", "status"]
    mg.old_state = {"remoteClimateStatus": 2}
    with pytest.raises(MgIndiaServerError) as err:
        run(client.control_climate(False))
    assert err.value.code == 3 and len(mg.old_commands) == 2


# --- the Comet's AC --------------------------------------------------------------


def test_comet_plugged_in_sends_nothing(mg):
    mg.new[CHARGE] = [recorded("comet_charging_status", chargingGunState=1)]
    client = make_client(mg)
    with pytest.raises(MgIndiaCommandRefused) as err:
        run(client.control_climate(True))
    assert str(err.value) == err.value.reason == "The Comet can't run its AC while it's plugged in."
    assert mg.commands_sent == 0 and mg.old_calls == []

    mg.now += 60
    mg.new[LIST], mg.old_charge = [(6, "x")], {"chargingGunState": True}
    client = make_client(mg)
    run(client.vehicles())
    with pytest.raises(MgIndiaCommandRefused, match="plugged in"):
        run(client.control_climate(True))
    assert mg.old_commands == []


@pytest.mark.parametrize("charge", [[recorded("comet_charging_status")], [(4, "x"), (4, "x")]])
def test_comet_ac_on_is_checked_afterwards(mg, charge):
    client = make_client(mg)
    mg.new[CHARGE], mg.new[CONTROL] = list(charge), [DONE]
    mg.new[STATUS] = [mg.fresh("comet_live_status", remoteClimateStatus=2)]
    run(client.control_climate(True))
    mg.new[CHARGE], mg.new[CONTROL] = list(charge), [DONE]
    mg.new[STATUS] = [mg.fresh("comet_live_status")] * 2
    started = mg.now
    with pytest.raises(MgIndiaCommandRefused) as err:
        run(client.control_climate(True))
    assert str(err.value) == "MG accepted the command but the AC didn't start."
    assert mg.new[STATUS] == [] and 10 <= mg.now - started <= 20
    # no fresh status, nothing to complain about
    for replies in ([recorded("comet_live_status")], [(4, "x"), (4, "x")]):
        mg.new[CHARGE], mg.new[CONTROL], mg.new[STATUS] = list(charge), [DONE], replies
        run(client.control_climate(True))
    assert mg.commands_sent == 4 and mg.old_calls == []


def test_comet_ac_that_shows_up_late_has_started(mg):
    client = make_client(mg)
    off = mg.fresh("comet_live_status")
    for second in (
        [mg.fresh("comet_live_status", remoteClimateStatus=2)],
        [(4, "x"), (4, "x")],  # no second reading, so nothing is proven
    ):
        mg.new[CHARGE], mg.new[CONTROL] = [recorded("comet_charging_status")], [DONE]
        mg.new[STATUS] = [off, *second]
        run(client.control_climate(True))
        assert mg.new[STATUS] == []
    assert mg.commands_sent == 2 and mg.old_calls == []


def test_comet_ac_proven_by_the_first_check_is_not_read_twice(mg):
    mg.new[CHARGE], mg.new[CONTROL] = [recorded("comet_charging_status")], [TimeoutError()]
    mg.new[STATUS] = [mg.fresh("comet_live_status", remoteClimateStatus=3)]
    run(make_client(mg).control_climate(True))
    assert mg.count(STATUS) == 1


def test_other_cars_and_comet_ac_off_are_not_checked(mg):
    mg.new[CONTROL] = [DONE, DONE]
    run(make_client(mg, ASTOR).control_climate(True))
    run(make_client(mg, COMET).control_climate(False))
    assert mg.commands_sent == 2 and mg.count(CHARGE) == mg.count(STATUS) == 0


# --- another car bound during a command --------------------------------------------


COMMANDS = {
    "lock": lambda c: c.control_door_lock(True),
    "ac on": lambda c: c.control_climate(True),
    "ac off": lambda c: c.control_climate(False),
    "find": lambda c: c.find_my_car(),
}


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("path", [LOGIN, LIST])
@pytest.mark.parametrize("up", [True, False])
def test_vin_changed_before_sending_sends_nothing(mg, command, path, up):
    client = make_client(mg, ASTOR)
    good = mg.new[path][0]

    def switch():
        client.vin = COMET
        return good if up else (6, "x")

    mg.new[path] = [switch, *mg.new[path]]
    mg.new[CONTROL] = [DONE]
    with pytest.raises(MgIndiaApiError, match="VIN changed"):
        run(COMMANDS[command](client))
    assert mg.commands_sent == 0 and mg.old_calls == []
    assert mg.count(STATUS) == mg.count(CHARGE) == 0


@pytest.mark.parametrize(
    "first", [no_connection, lambda: Http(404), lambda: (401, "x"), lambda: (6, "x")]
)
def test_vin_changed_before_a_repeat_sends_nothing_more(mg, first):
    client = make_client(mg, ASTOR)

    def switch():
        client.vin = COMET
        return first()

    mg.new[CONTROL] = [switch, DONE]
    with pytest.raises(MgIndiaApiError, match="VIN changed"):
        run(client.control_door_lock(True))
    assert mg.commands_sent == 1 and mg.old_calls == []
    # The car bound now has nothing to do with it and stays on the newer server.
    mg.new[STATUS] = [mg.fresh("comet_live_status")]
    assert run(client.status()).fuel_level == 100


def test_vin_changed_during_the_plug_check_sends_nothing(mg):
    client = make_client(mg)

    def switch():
        client.vin = ASTOR
        return recorded("comet_charging_status")

    mg.new[CHARGE], mg.new[CONTROL] = [switch], [DONE]
    with pytest.raises(MgIndiaApiError, match="VIN changed"):
        run(client.control_climate(True))
    assert mg.commands_sent == 0 and mg.old_calls == []


def test_the_previous_car_is_not_mistaken_for_the_bound_one(mg):
    client = make_client(mg)
    run(client.vehicles())
    assert client.vehicle.vin == COMET
    client.vin = ASTOR
    mg.new[CONTROL] = [DONE]
    run(client.control_climate(True))  # no plug check and no status: not a Comet
    assert mg.commands_sent == 1 and mg.count(CHARGE) == mg.count(STATUS) == 0


# --- windows and sunroof are read back ---------------------------------------------

WINDOWS = ("driverWindow", "passengerWindow", "rearLeftWindow", "rearRightWindow")
ALL = (9, 10, 11, 12)


def windows(mg, value, **more):
    return mg.fresh("astor_live_status", **{**dict.fromkeys(WINDOWS, value), **more})


def lost(mg):
    """MG accepts the command and then answers the result poll with an error."""
    mg.new[CONTROL] = [PENDING, (6, "x")]


@pytest.mark.parametrize("opened", [True, False])
@pytest.mark.parametrize(
    "command, moved",
    [
        (lambda c, o: c.control_windows(o, ALL), lambda mg, v: windows(mg, v)),
        (lambda c, o: c.control_sunroof(o), lambda mg, v: mg.fresh("astor_live_status", sunroofStatus=v)),
    ],
)
def test_proven_by_a_later_look(mg, opened, command, moved):
    lost(mg)
    mg.new[STATUS] = [moved(mg, int(not opened)), moved(mg, int(opened))]
    run(command(make_client(mg, ASTOR), opened))
    assert mg.commands_sent == 1 and mg.count(STATUS) == 2 and mg.old_calls == []


@pytest.mark.parametrize(
    "command, seen",
    [
        (lambda c: c.control_windows(True, ALL), {"rearRightWindow": 0}),
        (lambda c: c.control_windows(True, ALL), {"rearRightWindow": -128}),
        (lambda c: c.control_windows(False, ALL), {**dict.fromkeys(WINDOWS, 0), "rearLeftWindow": -128}),
        # An open driver window of a locked, closed car is read as closed.
        (lambda c: c.control_windows(False, ALL), {**dict.fromkeys(WINDOWS, 0), "driverWindow": 1, "lockStatus": 1}),
        (lambda c: c.control_sunroof(True), {"sunroofStatus": 0}),
    ],
)
def test_unproven_stays_unknown(mg, command, seen):
    lost(mg)
    shut = dict.fromkeys(("driverDoor", "passengerDoor", "rearLeftDoor", "rearRightDoor", "bootStatus", "bonnetStatus"), 0)
    mg.new[STATUS] = [windows(mg, 1, **{**shut, **seen})] * 20
    client = make_client(mg, ASTOR)
    with pytest.raises(MgIndiaCommandIndeterminate, match="completion is unknown"):
        run(command(client))
    assert mg.commands_sent == 1 and 1 < mg.count(STATUS) <= 12 and mg.old_calls == []


def test_only_the_commanded_windows_count(mg):
    lost(mg)
    mg.new[STATUS] = [windows(mg, 0, driverWindow=1, lockStatus=0)]
    run(make_client(mg, ASTOR).control_windows(True, (9,)))


def test_the_lock_still_looks_once(mg):
    lost(mg)
    mg.new[STATUS] = [mg.fresh("astor_live_status", lockStatus=0)]
    with pytest.raises(MgIndiaCommandIndeterminate):
        run(make_client(mg, ASTOR).control_door_lock(True))
    assert mg.count(STATUS) == 1


@pytest.mark.parametrize("replies", [[PENDING, (5, f"Odd {TOKEN}")], [(5, "Odd")]])
def test_unknown_completion_names_mg_code(mg, replies):
    mg.new[CONTROL] = replies
    with pytest.raises(MgIndiaCommandIndeterminate) as err:
        run(make_client(mg, ASTOR).release_tailgate())
    assert str(err.value) == "Tailgate completion is unknown (MG code 5)"


@pytest.mark.parametrize("seat, level", [("rear", 1), ("driver", 4), ("driver", -1), ("driver", None)])
def test_wrong_seat_ventilation_is_not_sent(mg, seat, level):
    with pytest.raises(MgIndiaApiError, match="Seat"):
        run(make_client(mg, ASTOR, pin=False).control_ventilated_seat(seat, level))
    assert mg.commands_sent == 0 and mg.old_calls == []


def test_seat_ventilation_refusal_says_what_to_do(mg):
    reason = "Please confirm that the vehicle has been turned off and locked"
    mg.new[CONTROL] = [(8, reason)]
    with pytest.raises(MgIndiaCommandRefused) as err:
        run(make_client(mg, ASTOR, pin=False).control_ventilated_seat("driver", 3))
    assert (err.value.code, err.value.reason) == (8, reason)
    assert mg.commands_sent == 1 and mg.old_calls == []


def seats(mg, driver, passenger, power=2):
    levels = {"frontLeftSeatVentLevel": driver, "frontRightSeatVentLevel": passenger}
    levels = {key: value for key, value in levels.items() if value is not None}
    return mg.fresh("astor_live_status", powerMode=power, **levels)


@pytest.mark.parametrize(
    "seat, level, looks",
    [
        ("driver", 3, [(3, 0)]),
        ("driver", 2, [(3, 1), (2, 1)]),
        ("passenger", 1, [(0, 0), (0, 1)]),
        ("driver", 0, [(0, 3)]),
        ("passenger", 0, [(None, None, 0)]),  # the car switched itself off with the last seat
    ],
)
def test_seat_ventilation_proven_after_code_4(mg, seat, level, looks):
    mg.new[CONTROL] = [PENDING, (4, "x")]
    mg.new[STATUS] = [seats(mg, *look) for look in looks]
    run(make_client(mg, ASTOR).control_ventilated_seat(seat, level))
    assert mg.commands_sent == 1 and mg.count(STATUS) == len(looks) and mg.old_calls == []


@pytest.mark.parametrize("level, look", [(3, (0, 3)), (3, (None, None, 0)), (0, (2, 0)), (0, (None, None, 2))])
def test_seat_ventilation_unproven_stays_unknown(mg, level, look):
    mg.new[CONTROL] = [PENDING, (4, "x")]
    mg.new[STATUS] = [seats(mg, *look)] * 20
    with pytest.raises(MgIndiaCommandIndeterminate, match="MG code 4"):
        run(make_client(mg, ASTOR).control_ventilated_seat("driver", level))
    assert mg.commands_sent == 1 and mg.count(STATUS) > 1


@pytest.mark.parametrize("command", [("control_ventilated_seat", "driver", 1), ("control_door_lock", True)])
@pytest.mark.parametrize("ahead, proven", [(0, True), (2, True), (600, False)])
def test_a_clock_slightly_ahead_still_proves_the_command(mg, command, ahead, proven):
    """The Tomahawk's readings arrive a second or two before the time they carry."""
    client = make_client(mg, ASTOR)

    def look():
        reading = seats(mg, 1, 0)()
        reading["basicVehicleStatus"]["lockStatus"] = 1
        return {**reading, "statusTime": int(mg.now) + ahead}

    mg.new[CONTROL], mg.new[STATUS] = [PENDING, (4, "x")], [look] * 20
    if proven:
        run(getattr(client, command[0])(*command[1:]))
        assert mg.count(STATUS) == 1
    else:
        with pytest.raises(MgIndiaCommandIndeterminate):
            run(getattr(client, command[0])(*command[1:]))
    assert mg.commands_sent == 1
