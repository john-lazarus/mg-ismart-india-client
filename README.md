<h1 align="center">MG iSMART India Client</h1>

<p align="center">Read and control MG cars in India from Python.</p>

<p align="center">
  <a href="https://pypi.org/project/mg-ismart-india-client/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/mg-ismart-india-client?label=PyPI&logo=pypi&logoColor=white&color=2563eb"></a>
  <a href="https://pypistats.org/packages/mg-ismart-india-client"><img alt="Downloads per month" src="https://img.shields.io/pypi/dm/mg-ismart-india-client?label=downloads&color=2563eb"></a>
  <a href="https://pepy.tech/projects/mg-ismart-india-client"><img alt="Total downloads" src="https://img.shields.io/pepy/dt/mg-ismart-india-client?label=total&color=2563eb"></a>
  <a href="https://github.com/john-lazarus/mg-ismart-india-client/actions/workflows/tests.yml"><img alt="Tests" src="https://img.shields.io/github/actions/workflow/status/john-lazarus/mg-ismart-india-client/tests.yml?branch=main&label=tests&logo=github"></a>
  <a href="https://pypi.org/project/mg-ismart-india-client/"><img alt="Python versions" src="https://img.shields.io/pypi/pyversions/mg-ismart-india-client?logo=python&logoColor=white&color=2563eb"></a>
  <a href="https://github.com/john-lazarus/mg-ismart-india-client/blob/main/LICENSE"><img alt="MIT license" src="https://img.shields.io/pypi/l/mg-ismart-india-client?color=2563eb"></a>
</p>

<p align="center">
  <a href="https://buymeacoffee.com/trusmith"><img alt="Buy Me a Coffee" src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" height="41"></a>
</p>

Using Home Assistant? You don't need this page. Install [MG iSMART India](https://github.com/john-lazarus/mg-ismart-india-ha), which is built on this client.

## What it can do

- **Read the car:** doors, windows, lock, fuel or battery, range, odometer, tyre pressures, temperatures, lights and location.
- **Read a charge:** power, voltage, energy, time remaining and distance since the last charge.
- **Control it, where the car allows it:** lock, AC, windows, sunroof, tailgate, heated seats and Find My Car.

Owners use it with the Comet, Astor, ZS EV, Windsor, Gloster and Hector Tomahawk. Not every feature has been tried on every car.

## Install

```bash
pip install mg-ismart-india-client
```

## Quick start

```python
import asyncio

import aiohttp
from mg_ismart_india_client import MgIndiaClient


async def main():
    async with aiohttp.ClientSession() as session:
        client = MgIndiaClient(session, phone="9876543210", password="your-password")
        await client.login()
        car = (await client.vehicles())[0]
        status = await client.status(include_charge=car.is_electric)
        print(car.name, status.odometer_km, status.range_km, status.locked)


asyncio.run(main())
```

`status.charge` holds the charging data, or None when the car sent none. Ask for it only on electric cars: on any other car the call waits for data that never comes.

## Before you log in

- **Use a second MG account.** MG India allows one login per account on each of its two servers, so the client signs your phone app out. Share the car with a second account in the MG app and use that one here.
- **Switch off the SMS code** in the MG app's security settings. It isn't supported yet, and `login()` raises `MgIndiaMfaRequired`.
- **Wrong passwords count.** MG limits failed logins per day, so the client doesn't send a refused login again. Call `reset_login_rejection()` once the password is corrected.

## Commands

```python
await client.control_door_lock(True)
await client.control_heated_seats(passenger=3)  # the other seat stays as last read
```

- `MgIndiaCommandRefused`: the car or MG said no. `reason` has MG's own words.
- `MgIndiaCommandIndeterminate`: the command was sent, but its result is unknown. Check the car before sending it again.
- `MgIndiaPinRequired`: the older server had to be used and needs the car's 4-digit PIN. Pass `pin_hash=hash_control_pin("1234")` to the client to avoid this. The PIN itself is not stored.

## Several cars on one account

Use one client per account, and run each car's calls inside `for_vehicle()`:

```python
async with client.for_vehicle("FIRSTVIN", hash_control_pin("1234")) as car:
    first = await car.status()

async with client.for_vehicle("SECONDVIN") as car:
    second = await car.status()
```

Don't mix this with calls made directly on the client: `for_vehicle()` leaves the last car selected.

## When the car is asleep

- `status()` waits up to 45 seconds for the car. Change that with `status_timeout=90` when you create the client. Charging data has its own 15 seconds.
- If the car doesn't answer, `status()` raises `MgIndiaVehicleUnreachable`.
- `saved_status()` returns the last reading MG saved, without waking the car. It has fewer fields and no time, and works only on the newer server.
- `Status.is_moving` is True only with a GPS fix and a speed above 0, and never when the car reports power and engine off.

## MG's two servers

MG India seems to be midway through moving to a newer server. The client tries that one first and falls back to the older one: for 5 minutes when the newer one is down, for an hour when it doesn't have the account or the car. A command that may have reached MG is never sent to the other server.

`server="new"` or `server="old"` uses only that one, for the whole client or for one car in `for_vehicle()`.

If the newer server is down and the older one refuses the login, you get a plain `MgIndiaApiError`, not `MgIndiaLoginRejected`. The account may exist only on the newer server, so the password can still be right.

## Development

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
pytest -q
ruff check src tests
```

## Release notes

See [Releases](https://github.com/john-lazarus/mg-ismart-india-client/releases). Breaking changes come only in a new major version.

## License

MIT License. Copyright (c) 2026 John Lazarus.

This project is not affiliated with MG, SAIC, or JSW MG Motor India.
