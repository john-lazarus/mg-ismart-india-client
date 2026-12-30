# MG iSMART India Client

Python client for the MG iSMART India TAP/gateway API.

This package contains the protocol/client layer used by the MG iSMART India Home Assistant work. It is intentionally separate from Home Assistant so it can be tested and released independently.

## Stability

The package follows semantic versioning from 1.0.0: breaking changes come only in a new major version.

## Install

```bash
pip install mg-ismart-india-client
```

## Basic use

```python
import aiohttp
from mg_ismart_india_client import MgIndiaClient, hash_control_pin

async with aiohttp.ClientSession() as session:
    client = MgIndiaClient(
        session,
        phone="9876543210",
        password="your-password",
        vin="YOURVINHERE",
        pin_hash=hash_control_pin("1234"),  # optional, see below
    )

    await client.login()
    vehicles = await client.vehicles()
    status = await client.status()

    # On an EV, ask the same poll for the charging frame too: it lands on
    # status.charge (None when none arrived -- routine, not an error), and
    # saves the second round trip a separate charge_status() would cost.
    #
    # Only set this where a charging frame is expected. The loop waits for one,
    # so a vehicle that never sends it spends the full poll budget on every call.
    status = await client.status(include_charge=True)
    print(status.charge)
```

`control_heated_seats(passenger=3)` changes one seat and keeps the other at the level in the last status this client read.

Calls go to MG India's newer server first. If that server is down, the car moves to the older one for 5 minutes. If it doesn't have the account or the car, the car moves for an hour. Then the newer one is tried again. A command that may have reached MG is never sent to the other server.

Pass `server="new"` or `server="old"` to `MgIndiaClient` to use only that server, or to `for_vehicle()` for one car. The default is `"auto"`, as described above.

Commands need the PIN hash only when the older server has to be used. Without one, that command raises `MgIndiaPinRequired` and nothing is sent. The raw 4-digit control PIN is not stored by the client.

When the car or MG refuses a command, `MgIndiaCommandRefused` carries MG's own words in `reason`. `MgIndiaCommandIndeterminate` means the command was sent but its result is unknown, so check the car before sending it again.

## Several cars on one account

MG India allows one session per account, so use one client per account. Run each car's calls inside `for_vehicle()`. It takes a lock on the client, binds that car's VIN, PIN hash and cached vehicle and capabilities, and saves them back when the block ends:

```python
client = MgIndiaClient(session, phone="9876543210", password="your-password")

async with client.for_vehicle("FIRSTVIN", hash_control_pin("1234")) as car:
    first = await car.status()

async with client.for_vehicle("SECONDVIN") as car:
    second = await car.status()
```

Calls made outside `for_vehicle()` work as before for a single car set in the constructor. Do not mix the two styles: `for_vehicle()` leaves the last car it used bound to the client.

## Waiting for a sleeping car

`status()` polls until the car answers, for up to 45 s for the status request. A parked car can take longer to wake than one that is awake. Pass `status_timeout` (seconds) to change the status wait:

```python
client = MgIndiaClient(session, phone="9876543210", password="your-password", status_timeout=90)
```

It still returns as soon as the car answers. The charging frame (`status(include_charge=True)`, `charge_status()`) keeps its own 15 s wait, which `status_timeout` does not change.

If the car does not answer within the wait, or MG says twice that it can't reach the car, `status()` raises `MgIndiaVehicleUnreachable`, a subclass of `MgIndiaApiError`, so existing `except MgIndiaApiError` code keeps working.

`saved_status()` then gives the last reading MG saved, without waking the car. It has `is_saved` set, no `status_time`, fewer fields than `status()`, and no fuel level or range for a car that is not electric. It needs the newer server.

## Is the car moving?

`Status.is_moving` is True only when the GPS has a usable fix and reports a speed above 0 km/h, and False otherwise (no GPS block, no fix, or no speed). It is also False when the car reports power and engine off, and for a saved status, which has no speed.

## Account notes

- Multi-factor login (the SMS code) isn't supported yet. If it's switched on for the account, `login()` raises `MgIndiaMfaRequired`. Switching it off in the MG app's security settings lets the client log in.
- MG India allows one login session per account on each of its two servers. Logging in with the client signs out an MG app that uses the same account on the same server. Use a secondary account for the client: share the car with it in the MG app and keep your main account on the phone.
- A refused login is not tried on the other server when MG gives a clear reason (wrong password, locked account, too many attempts, SMS code), because failed logins count against a daily limit.
- When the newer server is down and the older one refuses the login, the client raises a plain `MgIndiaApiError`, not `MgIndiaLoginRejected`. The account may exist only on the newer server, so the password can still be right.

## Development

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
pytest -q
ruff check src tests
```

## Release notes

### 1.7.0b1 (beta)

- New `control_ventilated_seat()`, the levels of both front seats in `Status`, and `Capabilities.ventilated_seats`. Only for the Hector Tomahawk for now. MG refuses it unless the car is switched off and locked. Thanks to @dhiru1602.
- A command also counts as done when the car's clock is up to 10 seconds ahead. The Tomahawk's is about a second ahead, so commands that had worked could end as unknown.
- The Comet's plug and battery energy no longer change for a single wrong reading while it is parked.

### 1.6.2

- The Hector Tomahawk EV now counts as electric, so it gets battery and charging data. MG's vehicle list doesn't mark it as an EV. Its windows and sunroof are reported as available.
- A window or sunroof command that ends without a clear answer is checked against the car, and counts as done when the car shows it. An unknown completion now names MG's code when there is one.
- Wrong battery levels and ranges from a parked car are replaced by the last good reading. A wrong range right after a drive is replaced too, lowered with the battery level, for up to an hour.
- A battery energy of 0 above 5 % is replaced by the last good value. Without one, `battery_energy_kwh` and `power_usage_since_last_charge_kwh` are None.
- The Comet's speed was ten times too low.
- Battery energy on the Comet stays on its real pack size after the car has used some.
- No more 136 hours of charge time remaining just after a charge starts.
- The tailgate is not reported as available on a car that lists no control for it.

### 1.6.1

- The charging duration from the newer server stops when the charge ends. The Comet kept counting after that.

### 1.6.0

- New `server` setting. `"auto"` (the default) uses MG India's newer server first and falls back to the older one. `"new"` and `"old"` use only that one. It can be set per car in `for_vehicle()`.
- `Status.server` says which server a reading came from.

### 1.5.0

- Uses MG India's newer server first and falls back to the old one. MG seems to be midway through moving, so things may change.
- Adds the Hector Tomahawk EV.
- Charging data now works on secondary accounts.
- Battery Energy is corrected on the ZS EV and Comet.
- AC won't start on a Comet while it's plugged in, and now says so.
- The PIN is only needed when the older server has to be used.
- The last saved reading is available when the car doesn't answer.
- Shows MG's own reason when a command is refused.
- Thanks to @townsmcp, whose work on MG's global servers helped with this one.

### 1.4.1

- ZS EV battery and charging readings now work on cars that send a longer charging message.
- No fake countdown when the car isn't charging. Thanks to Aman Joshi (@amanzoshee).

### 1.4.0

- Recognise the Windsor Pro (Essence Pro, Exclusive Pro) and the ZS EV Excite Pro and Exclusive Plus trims as electric.
- A battery percentage the car has not reported no longer shows as 0%.
- `Status.is_moving` ignores a stale GPS speed when the car reports power and engine off.
- `status()` keeps the vehicle reading when only the optional charging read is refused.
- A refused login is not sent again with the same credentials. Call `reset_login_rejection()` after the user enters them again.
- Server failures raise `MgIndiaServerError` with the MG code and a short safe reason. `Status.vehicle_alerts` lists the raw alert id and value pairs, with no meanings attached.

### 1.3.2

- ZS EV and Astor tyre pressures now read in SAIC's 0.04 bar steps (they showed about a third of the real value). Gloster scale refined to 2.75 kPa per step from a fresher reading. Thanks to @ashish1607.

### 1.3.1

- MG Gloster tyre pressures now read at the right scale (they showed about half). Thanks to @ashish1607.

### 1.3.0

- Sign in again when the gateway answers code 15016 (account signed in on another device). Add `Status.current_journey_id` and `Status.current_journey_distance_raw`.

### 1.2.0

- `control_heated_seats()` takes optional `driver` and `passenger`; a seat left out keeps the level from the last status read.
- `control_door_lock()` checks the status after any unknown outcome, not only "did not complete".
- Add `ChargeStatus.estimated_completion_time`.

### 1.1.0

- Add `MgIndiaVehicleUnreachable` (a subclass of `MgIndiaApiError`), raised by `status()` when the car does not answer within the status wait. The message is unchanged.

### 1.0.0

- First stable API. Add `MgIndiaClient.for_vehicle()` for several cars on one account, the `status_timeout` constructor keyword (wait for the status request raised from 15 s to 45 s by default; the charging frame wait stays at 15 s), and `Status.is_moving`.

### 0.3.2

- Re-login when the gateway reports the session was taken over by another login (code 2).

### 0.3.0

- Add `Vehicle.is_electric`.
- Add `Snapshot.battery_soc`, using the charge frame's SOC or falling back to the status fuel level for EVs.
- Add `ChargeStatus.charging_power_kw`.
- Add `MgIndiaMfaRequired`, a subclass of `MgIndiaLoginRejected`, raised when the account has multi-factor login turned on.

### 0.2.1

- Reject malformed responses, mismatched vehicle identities and invalid charge values.
- Avoid resending commands when their completion is uncertain.
- Improve session recovery and verify lock outcomes against fresh vehicle status.

## License

MIT License. Copyright (c) 2026 John Lazarus.
