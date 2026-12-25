"""The ``server`` setting: which server gets a request, and which one never does."""

import asyncio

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
    MgIndiaApiError,
    MgIndiaCommandIndeterminate,
    MgIndiaCommandRefused,
    MgIndiaLoginRejected,
    MgIndiaMfaRequired,
    MgIndiaPinRequired,
    MgIndiaVehicleUnreachable,
)

run = asyncio.run
OLD_LEVEL = 42  # fuelLevelPrc in every status of the fake older server
UNREGISTERED = (1000036, "The account is not registered.")
UNKNOWN = (500, "Something new")
WRONG_PASSWORD = (500, "Incorrect password")
UNAVAILABLE = "^MG's newer server is not available$"
NO_ACCOUNT = "^This account is not on MG's newer server$"
OLD_LIST = "/vehicle/userVinList"


@pytest.fixture
def mg(monkeypatch):
    return FakeMg(monkeypatch)


CALLS = {
    "login": lambda c: c.login(),
    "vehicles": lambda c: c.vehicles(),
    "status": lambda c: c.status(include_charge=True),
    "saved": lambda c: c.saved_status(),
    "lock": lambda c: c.control_door_lock(True),
    "ac on": lambda c: c.control_climate(True),
    "ac off": lambda c: c.control_climate(False),
}
# What each call asks a server that works, for a car that is not a Comet.
ON_NEW = {
    "login": [LOGIN],
    "vehicles": [LOGIN, LIST],
    "status": [LOGIN, LIST, STATUS, CHARGE],
    "saved": [LOGIN, LIST, SAVED],
    "lock": [LOGIN, LIST, CONTROL],
    "ac on": [LOGIN, LIST, CONTROL],
    "ac off": [LOGIN, LIST, CONTROL],
}
ON_OLD = {
    "login": ["login"],
    "vehicles": ["login", OLD_LIST],
    "status": ["login", "status", "charge"],
    "saved": [],
    "lock": ["login", "pin", "command 1"],
    "ac on": ["login", "pin", "command 6"],
    "ac off": ["login", "pin", "command 6"],
}
# The same with server="old", which reads the list where the car's model matters.
ONLY_OLD = {
    **ON_OLD,
    "status": ["login", OLD_LIST, "status", "charge"],
    "ac on": ["login", OLD_LIST, "pin", "command 6"],
}
# path, the replies of one attempt, and with "new": the error, its text and whether the
# next call asks again.
TROUBLE = {
    "down": (LOGIN, [no_connection(), Http(503)], MgIndiaApiError, UNAVAILABLE, True),
    "code 6": (LOGIN, [(6, "x")], MgIndiaApiError, UNAVAILABLE, True),
    "not registered": (LOGIN, [UNREGISTERED], MgIndiaApiError, NO_ACCOUNT, False),
    "car missing": (
        LIST, [{"vinList": REPLIES["vehicle_list"]["vinList"][:1]}], MgIndiaApiError, UNAVAILABLE, True,
    ),
    "wrong password": (LOGIN, [WRONG_PASSWORD], MgIndiaLoginRejected, "Incorrect password", False),
    "unknown refusal": (LOGIN, [UNKNOWN], MgIndiaLoginRejected, "Something new", False),
}  # fmt: skip


def script_good(mg):
    mg.new[STATUS] = [mg.fresh("astor_live_status")]
    mg.new[CHARGE] = [recorded("comet_charging_status")]
    mg.new[SAVED] = [recorded("astor_saved_status")]
    mg.new[CONTROL] = [DONE]


def paths(mg):
    return [call[0] for call in mg.calls]


# --- every call in every mode ------------------------------------------------------


@pytest.mark.parametrize("server", ["auto", "new"])
@pytest.mark.parametrize("call", CALLS)
def test_a_working_newer_server_gets_everything(mg, server, call):
    script_good(mg)
    run(CALLS[call](make_client(mg, ASTOR, pin=False, server=server)))
    assert paths(mg) == ON_NEW[call] and mg.old_calls == []


@pytest.mark.parametrize("trouble", TROUBLE)
@pytest.mark.parametrize("call", CALLS)
def test_auto_goes_to_the_older_server(mg, call, trouble):
    path, replies, kind, _, _ = TROUBLE[trouble]
    script_good(mg)
    mg.new[path] = [*replies, *mg.new[path]]
    client = make_client(mg, ASTOR)
    if call == "login" and path == LIST:
        run(client.login())
        assert paths(mg) == [LOGIN] and mg.old_calls == []
        return
    asked = ([LOGIN] if path == LIST else []) + [path] * len(replies)
    if trouble == "wrong password":
        with pytest.raises(MgIndiaLoginRejected):
            run(CALLS[call](client))
        assert paths(mg) == asked and mg.old_calls == []
    elif call == "saved":
        with pytest.raises(MgIndiaApiError, match="needs MG's newer server"):
            run(client.saved_status())
        assert paths(mg) == asked and mg.old_calls == []
    else:
        run(CALLS[call](client))
        assert paths(mg) == asked and mg.old_calls == ON_OLD[call]


@pytest.mark.parametrize("trouble", TROUBLE)
@pytest.mark.parametrize("call", CALLS)
def test_new_never_asks_the_older_server(mg, call, trouble):
    path, replies, kind, text, asks_again = TROUBLE[trouble]
    script_good(mg)
    good = mg.new[path]
    mg.new[path] = [*replies, *replies, *good]
    client = make_client(mg, ASTOR, server="new")
    if call == "login" and path == LIST:
        run(client.login())
        assert paths(mg) == [LOGIN] and mg.old_calls == []
        return
    for attempt in (1, 2):
        with pytest.raises(MgIndiaApiError, match=text) as err:
            run(CALLS[call](client))
        assert type(err.value) is kind
        assert mg.count(path) == len(replies) * (attempt if asks_again else 1)
    assert set(paths(mg)) <= {LOGIN, path} and mg.count(LOGIN) <= max(1, mg.count(path))
    if asks_again:  # back at once, without a pause
        script_good(mg)
        run(CALLS[call](client))
    assert mg.old_calls == []


@pytest.mark.parametrize("call", CALLS)
def test_old_never_asks_the_newer_server(mg, call):
    mg.new = {}
    client = make_client(mg, ASTOR, server="old")
    if call == "saved":
        with pytest.raises(MgIndiaApiError, match="needs MG's newer server"):
            run(client.saved_status())
    else:
        run(CALLS[call](client))
    assert mg.old_calls == ONLY_OLD[call]
    # Down or refusing, it is still the only one.
    for trouble in ("down", "refused"):
        mg.old_down, mg.old_login_error = trouble == "down", trouble == "refused" and b"Incorrect password"
        client = make_client(mg, ASTOR, server="old")
        with pytest.raises((MgIndiaApiError, OSError)) as err:
            run(CALLS[call](client))
        assert isinstance(err.value, MgIndiaLoginRejected) == (trouble == "refused" and call != "saved")
    assert mg.calls == []


# --- "new" ---------------------------------------------------------------------------


def test_new_status_server_and_failures_after_the_login(mg):
    client = make_client(mg, ASTOR, server="new")
    script_good(mg)
    assert run(client.status()).server == "new"
    assert run(client.saved_status()).server == "new"
    for replies, text in (
        ([(6, "x")], UNAVAILABLE),
        ([Http(503)] * 2, UNAVAILABLE),
        ([UNREGISTERED], NO_ACCOUNT),
    ):
        for path, call in ((STATUS, client.status), (CHARGE, client.charge_status), (SAVED, client.saved_status)):
            mg.new[path] = list(replies)
            with pytest.raises(MgIndiaApiError, match=text) as err:
                run(call())
            assert type(err.value) is MgIndiaApiError
    mg.new[STATUS] = [(4, "x"), (4, "x")]
    with pytest.raises(MgIndiaVehicleUnreachable):
        run(client.status())
    # The status is good without the charging reading, as with "auto".
    mg.new[STATUS], mg.new[CHARGE] = [mg.fresh("astor_live_status")], [(6, "x")]
    assert run(client.status(include_charge=True)).charge is None
    assert mg.count(LOGIN) == 1 and mg.old_calls == []


@pytest.mark.parametrize("pin", [True, False])
@pytest.mark.parametrize("call", ["lock", "ac on", "ac off"])
@pytest.mark.parametrize("replies", [[(6, "x")], [Http(404)] * 2, [no_connection()] * 2, [UNREGISTERED]])
def test_new_command_that_was_not_accepted(mg, call, pin, replies):
    mg.new[CONTROL] = list(replies)
    # Already in the wanted state, which proves nothing about this command.
    mg.new[STATUS] = [mg.fresh("astor_live_status", lockStatus=1, remoteClimateStatus=0)]
    with pytest.raises(MgIndiaApiError, match="MG's newer server") as err:
        run(CALLS[call](make_client(mg, ASTOR, pin=pin, server="new")))
    assert type(err.value) is MgIndiaApiError
    assert mg.commands_sent == len(replies) and mg.count(STATUS) == 0 and mg.old_calls == []


@pytest.mark.parametrize("replies", [[TimeoutError()], [PENDING, (6, "x")]])
def test_new_command_with_an_unclear_outcome(mg, replies):
    client = make_client(mg, ASTOR, server="new")
    mg.new[CONTROL], mg.new[STATUS] = list(replies), [mg.fresh("astor_live_status", lockStatus=1)]
    run(client.control_door_lock(True))
    mg.new[CONTROL], mg.new[STATUS] = list(replies), [(6, "x")]
    with pytest.raises(MgIndiaCommandIndeterminate):
        run(client.control_door_lock(True))
    assert mg.commands_sent == 2 and mg.count(STATUS) == 2 and mg.old_calls == []


@pytest.mark.parametrize("pin", [True, False])
def test_new_has_no_calls_of_the_older_server(mg, pin):
    client = make_client(mg, pin=pin, server="new")
    for call in (client.verify_pin, lambda: client.gateway_get("/vehicle/userVinList")):
        with pytest.raises(MgIndiaApiError, match="needs MG's older server") as err:
            run(call())
        assert type(err.value) is MgIndiaApiError
    assert mg.calls == [] and mg.old_calls == []


def test_new_without_a_car_set(mg):
    client = make_client(mg, None, server="new")
    assert len(run(client.vehicles())) == 2 and client.vin == COMET
    mg.new[LIST] = [{"vinList": []}] * 4
    client = make_client(mg, None, server="new")
    assert run(client.vehicles()) == []
    for call in (client.status, client.find_my_car):
        with pytest.raises(MgIndiaApiError, match=UNAVAILABLE):
            run(call())
    assert mg.old_calls == []


def test_new_snapshot_makes_no_page_calls(mg):
    script_good(mg)
    assert run(make_client(mg, ASTOR, server="new").snapshot()).status.server == "new"
    assert paths(mg) == [LOGIN, LIST, STATUS] and mg.old_calls == []


def test_new_asks_for_a_missing_account_once_an_hour(mg):
    mg.new[LOGIN] = [UNREGISTERED] * 2
    client = make_client(mg, server="new")
    for wait, logins in ((0, 1), (1800, 1), (1700, 1), (200, 2), (3500, 2)):
        mg.now += wait
        for call in (client.status, client.login):
            with pytest.raises(MgIndiaApiError, match=NO_ACCOUNT):
                run(call())
        assert mg.count(LOGIN) == logins
    client.reset_login_rejection()
    mg.new[LOGIN] = [{"access_token": TOKEN}]
    run(client.login())
    assert mg.old_calls == []


# --- "old" ---------------------------------------------------------------------------


def test_old_status_server_and_pin(mg):
    mg.new = {}
    client = make_client(mg, ASTOR, pin=False, server="old")
    status = run(client.status())
    assert (status.server, status.fuel_level) == ("old", OLD_LEVEL)
    with pytest.raises(MgIndiaPinRequired):
        run(client.control_door_lock(True))
    assert mg.old_calls == ["login", "status"]
    assert len(run(make_client(mg, None, server="old").vehicles())) == 2


def test_old_keeps_the_comet_rules_and_the_battery_energy(mg):
    mg.new = {}
    mg.old_charge = {"chargingGunState": True}
    for vin in (COMET, None):  # without a VIN the first car, also the Comet
        client = make_client(mg, vin, server="old")
        with pytest.raises(MgIndiaCommandRefused, match="plugged in"):
            run(client.control_climate(True))
        assert mg.old_commands == []
    charge = run(make_client(mg, server="old").charge_status())
    assert charge.battery_energy_kwh == pytest.approx(17.3)  # sent as 20.6
    mg.old_charge, mg.old_calls = {}, []
    client = make_client(mg, server="old")
    with pytest.raises(MgIndiaCommandRefused, match="didn't start"):
        run(client.control_climate(True))
    assert mg.old_calls == ["login", OLD_LIST, "charge", "pin", "command 6", "status", "status"]


def test_old_works_when_the_list_does_not(mg):
    mg.new, mg.old_cars, mg.old_charge = {}, [], {}
    client = make_client(mg, server="old")
    assert run(client.status(include_charge=True)).charge.battery_energy_kwh == pytest.approx(20.6)
    run(client.control_climate(True))
    assert mg.old_commands == ["command 6"]


# --- login refusals do not cross over --------------------------------------------------


def refused(client, text, call=None):
    with pytest.raises(MgIndiaLoginRejected, match=text) as err:
        run((call or client.status)())
    return err.value


@pytest.mark.parametrize("first, second", [("new", "auto"), ("auto", "new")])
@pytest.mark.parametrize("message", ["Incorrect password", "Account locked", "Too many attempts", "Enter the SMS code"])
def test_recognised_refusal_is_final_for_new_and_auto_only(mg, first, second, message):
    mg.new[LOGIN] = [(500, message)]
    client = make_client(mg, server=first)
    for server in (first, second, first):
        client.server = server
        assert isinstance(refused(client, message), MgIndiaMfaRequired) == ("SMS" in message)
    assert mg.count(LOGIN) == 1 and mg.old_calls == []
    client.server = "old"
    assert run(client.status()).fuel_level == OLD_LEVEL
    run(client.login())
    assert mg.count(LOGIN) == 1 and mg.old_calls == ["login", "status", "login"]


def test_unknown_refusal_in_new_lets_the_older_server_decide_in_auto(mg):
    mg.new[LOGIN] = [UNKNOWN]
    client = make_client(mg, server="new")
    refused(client, "Something new")
    client.server = "auto"
    for wait in (0, 4000, 4000):  # never posted to the newer server again
        mg.now += wait
        assert run(client.status()).server == "old"
        run(client.login())
    assert mg.count(LOGIN) == 1 and mg.old_calls.count("login") == 4
    client.server = "new"
    refused(client, "Something new")
    client.server = "old"
    assert run(client.status()).server == "old"
    assert mg.count(LOGIN) == 1
    # Other credentials, or the same ones confirmed by the user, are tried again.
    mg.new[LOGIN], client.server = [UNKNOWN, {"access_token": TOKEN}], "new"
    client.password = "another-Pass"
    refused(client, "Something new")
    client.reset_login_rejection()
    run(client.login())
    assert mg.count(LOGIN) == 3


def test_unknown_refusal_in_new_and_a_refusal_by_the_older_server(mg):
    mg.new[LOGIN], mg.old_login_error = [UNKNOWN], b"Incorrect password"
    client = make_client(mg, server="new")
    refused(client, "Something new")
    client.server = "auto"
    for _ in range(3):
        refused(client, "Incorrect password")
        mg.now += 4000
    client.server = "new"  # each keeps its own verdict, and nobody is asked again
    refused(client, "Something new")
    assert mg.count(LOGIN) == 1 and mg.old_calls == ["login"]


@pytest.mark.parametrize("newer", [UNREGISTERED, UNKNOWN])
def test_refusal_by_the_older_server_in_auto_does_not_block_new(mg, newer):
    mg.new[LOGIN], mg.old_login_error = [newer], b"Incorrect password"
    client = make_client(mg)
    for _ in range(2):
        refused(client, "Incorrect password")
    assert mg.count(LOGIN) == 1 and mg.old_calls == ["login"]
    client.server = "old"
    refused(client, "Incorrect password")
    mg.new[LOGIN], mg.new[STATUS] = [{"access_token": TOKEN}], [mg.fresh("comet_live_status")]
    client.server = "new"
    assert run(client.status()).server == "new"
    assert mg.count(LOGIN) == 2 and mg.old_calls == ["login"]
    # The newer server took the credentials, so the old verdict is no longer final.
    mg.now += 4000
    mg.new[LOGIN], mg.new[STATUS] = [{"access_token": TOKEN}], [(401, "x"), mg.fresh("comet_live_status")]
    client.server = "auto"
    assert run(client.status()).server == "new"
    assert mg.old_calls == ["login"]


def test_refusal_by_the_older_server_in_old_does_not_block_new_or_auto(mg):
    mg.old_login_error = b"Incorrect password"
    client = make_client(mg, server="old")
    for call in (client.status, client.status, client.login, client.verify_pin):
        refused(client, "Incorrect password", call)
    assert mg.calls == [] and mg.old_calls == ["login"]
    for server in ("new", "auto"):
        client.server, mg.new[STATUS] = server, [mg.fresh("comet_live_status")]
        assert run(client.status()).server == "new"
    assert mg.old_calls == ["login"]


# --- changing the setting ----------------------------------------------------------------


def test_a_pause_of_auto_counts_only_for_auto(mg):
    client = make_client(mg)
    mg.new[LIST] = [Http(503)] * 2 + [REPLIES["vehicle_list"]]
    assert run(client.status()).server == "old"
    client.server, mg.new[STATUS] = "new", [mg.fresh("comet_live_status")]
    assert run(client.status()).server == "new"
    client.server = "auto"
    assert run(client.status()).server == "old"  # its five minutes are not over
    mg.now += 300
    mg.new[STATUS] = [mg.fresh("comet_live_status")]
    assert run(client.status()).server == "new"


@pytest.mark.parametrize("path, reply", [(LOGIN, (6, "x")), (LOGIN, UNREGISTERED), (LIST, (6, "x")), (STATUS, (6, "x"))])
def test_new_and_old_leave_no_pause_for_auto(mg, path, reply):
    client = make_client(mg, server="new")
    mg.new[STATUS] = []
    mg.new[path] = [reply, *mg.new[path]]
    with pytest.raises(MgIndiaApiError):
        run(client.status())
    client.server = "old"
    assert run(client.status()).server == "old"
    client.server, mg.new[STATUS] = "auto", [mg.fresh("comet_live_status")]
    assert run(client.status()).server == "new"


def test_two_cars_with_different_servers(mg):
    client = make_client(mg, None)

    async def read(vin, server):
        async with client.for_vehicle(vin, server=server) as car:
            return (await car.status()).server

    async def both():
        mg.new[STATUS] = [mg.fresh("comet_live_status")]
        assert await read(COMET, "new") == "new"
        assert mg.old_calls == []
        asked = len(mg.calls)
        assert await read(ASTOR, "old") == "old"
        assert len(mg.calls) == asked and mg.old_calls == ["login", "status"]
        mg.new[STATUS] = [(6, "x")]
        with pytest.raises(MgIndiaApiError, match=UNAVAILABLE):
            await read(COMET, "new")
        assert mg.old_calls == ["login", "status"]
        mg.new[STATUS] = [mg.fresh("astor_live_status"), mg.fresh("comet_live_status")]
        assert await read(ASTOR, None) == "new"
        # Waiting for the lock, a block starts from the client's own setting.
        assert await asyncio.gather(read(ASTOR, "old"), read(COMET, None)) == ["old", "new"]

    run(both())
    assert client.server == "auto"


def test_for_vehicle_restores_the_setting(mg):
    client = make_client(mg, server="old")

    async def block(server):
        async with client.for_vehicle(ASTOR, server=server) as car:
            assert car.server == (server or "old")
            raise KeyError

    for server in ("new", "auto", None):
        with pytest.raises(KeyError):
            run(block(server))
        assert client.server == "old"

    client.vin = COMET
    with pytest.raises(ValueError, match="server must be"):
        run(block("newer"))
    assert (client.server, client.vin) == ("old", COMET)  # nothing was bound
    with pytest.raises(KeyError):
        run(block("new"))  # and the lock is free


@pytest.mark.parametrize("value", ["", "New", "both", None, True, []])
def test_any_other_value_is_an_error(mg, value):
    with pytest.raises(ValueError, match="server must be"):
        make_client(mg, server=value)
    client = make_client(mg)
    assert client.server == "auto"
    with pytest.raises(ValueError, match="server must be"):
        client.server = value
    assert client.server == "auto"
