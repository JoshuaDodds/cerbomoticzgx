# CerbomoticzGx

Home energy management for Victron Energy systems. CerbomoticzGx connects a Cerbo GX to
dynamic electricity prices, solar forecasts, an electric vehicle and household appliances,
then decides when to store, use, buy or sell energy.

The name is a nod to both Victron Energy and the Domoticz project.

> [!WARNING]
> This software controls real power equipment. It was built for one specific installation, so
> review the configuration and limits for your own site before enabling any control module.

## Who is this project for?

Do you have one or more of the following in your home?

- [x] Solar panels (the more the better)
- [x] Victron Energy equipment (Cerbo GX compatible inverters/chargers, MPPT charge controllers, etc.)
- [x] A home energy storage system with CAN bus or serial control that works well with your Victron system
- [x] A Tesla vehicle (optional)
- [x] A Victron EV Charging Station (optional)
- [x] A Tibber energy contract with a Pulse device (optional)
- [x] An ABB B21/B23/B24 kilowatt-hour meter (optional)
- [x] Daikin air conditioning or heat pump units connected to ONECTA (optional)
- [x] Home Connect enabled smart appliances (optional, currently requires running
  [hcpy](https://github.com/hcpy2-0/hcpy) as an additional service)
- [x] A Domoticz based home automation system (optional)

If so, you might find this project interesting. Read on to see what it offers. Many of its
features can be viewed and controlled through the built-in Flask dashboard in
[`frontend/`](frontend/README.md).

## Features

- **Battery optimization:** plans charging and discharging from 15-minute prices, solar and
  load forecasts, with separate summer and winter strategies.
- **EV charging:** charges a Tesla from solar surplus, at the cheapest hours before a
  deadline, or at full rate on demand, with optional per-phase load balancing.
- **Dynamic pricing:** tracks Tibber prices, consumption and costs, and limits feed-in when
  prices are negative.
- **Solar forecasting:** uses Victron VRM forecasts, corrected against live production.
- **Appliance scheduling:** starts Home Connect appliances when energy is cheapest.
- **HVAC monitoring:** tracks Daikin ONECTA units, with optional manual control.
- **Web dashboard:** shows live power flow, schedules, trends and settings, and includes an
  optional read-only AI advisor.
- **Domoticz integration:** reports metrics for monitoring and history.

Modules can be enabled or disabled individually.

## Requirements

- Python 3.11
- A Victron system with a Cerbo GX (or other Venus OS device) and MQTT enabled
- A home battery supported by Victron

Some optional modules need extra setup:

- **Solar forecasts:** a Victron VRM account
- **Tesla charging:** Tesla Fleet API access
- **ABB meter:** the included [Venus OS module](external/README.md)

## Installation

```bash
git clone https://github.com/JoshuaDodds/cerbomoticzgx.git
cd cerbomoticzgx
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
cp .secrets-example .secrets
```

## Configuration

1. Add your device addresses, account credentials and API tokens to `.secrets`.
2. Choose modules and set your site's limits in `.env`. Each setting is described inline.
3. Check that the MQTT topics and device IDs in `lib/constants.py` match your installation.

See the [configuration reference](docs/CONFIGURATION.md) for more detail.

## Usage

Start the service:

```bash
python3 main.py
```

The dashboard runs with the service at `http://localhost:8080` by default. See the
[dashboard documentation](frontend/README.md) for running it separately. It has no login, so
keep it on a trusted network.

To preview the battery plan without sending anything to the Victron system:

```bash
python3 scripts/ai_ess_dryrun.py
```

### Docker

Fork the repository and adapt `entrypoint.sh` and the way secrets are supplied to your
environment. `bin/build.sh` is a template for building an ARM64 image from
`cerbomoticzGx.Dockerfile`.

## Documentation

- [Feature details](docs/FEATURES.md)
- [Configuration reference](docs/CONFIGURATION.md)
- [Dashboard](frontend/README.md)
- [Change notes](docs/CHANGELOG.md)

## Development

```bash
pip install pytest
DEV=1 APP_ENV_PATH=.env.example APP_SECRETS_PATH=/dev/null python -m pytest -q
```

Contributions are welcome. Please open an issue or pull request.

## Acknowledgements

- [Tibber.py](https://github.com/BeatsuDev/tibber.py)
- [Tibberios](https://github.com/Lef-F/tibberios)
- [venus-nextgen](https://github.com/JoshuaDodds/venus-nextgen)

## License

Copyright 2022–2026 Joshua Dodds. See [LICENSE](LICENSE) for terms.
