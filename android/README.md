# ccdroid: Android automation

This folder is the Android side of ChromaCatch. It is separate from the iPhone side in `services/`.
It drives BlueStacks Air instances and rooted Android phones the same way, over adb, the SilphMod Bridge API (our private fork `nyc-design/SilphMod-Bridge`) and one location spoofer. Only setup differs between device kinds.

Automations are recipes: YAML files in `recipes/` that list steps built from toolbox actions and detections.
The web dashboard adds devices, runs their setup checks, launches recipes with parameters, and shows progress and finds. Finds are also pushed to ntfy.

The `ccdroid` command does the same without the dashboard. Device setup and runs work headless after `uv sync`, for example:

```bash
uv run ccdroid devices add bs1 127.0.0.1:5555 --kind bluestacks_air   # saves it and runs the setup checks
uv run ccdroid devices fix bs1 bridge_app                               # applies one check's fix (any check marked FIX)
uv run ccdroid routes ring park 40.7829,-73.9654 --radius 150           # a looping route saved as routes/park.gpx
uv run ccdroid run patrol -d bs1 -p route=park -p targets='shiny Latias'  # type `r` to resume after a find, `s` to stop
uv run ccdroid serve --fake   # the dashboard with simulated devices, no adb needed
```

Run `uv run ccdroid --help` for the other commands, such as `bridge cmd`, `bridge events` and `routes osrm`. Settings come from `ccdroid.toml` or `$CCDROID_CONFIG`, and the spoofer uses Android test location providers through `adb shell`, so it never needs `su`.

```bash
cd android
uv sync
uv run ccdroid serve          # dashboard on http://0.0.0.0:8790
uv run pytest
```

## Configuration

Settings come from `ccdroid.toml`, or the file named by `$CCDROID_CONFIG`. Data such as devices, routes and history lives in `~/.ccdroid`. This is the file used on the Mac:

```toml
adb_path = "/opt/homebrew/bin/adb"
public_url = "http://<mac>.<tailnet>.ts.net:8790"   # ntfy links and the Resume button point here
location_providers = ["gps"]                        # only gps has been verified on BlueStacks Air
[ntfy]
topic = "<topic>"                                   # Resume via ntfy listens on "<topic>-ctl"
```

## Device pitfalls

- The `safe_settings` setup check must pass before a run. SilphMod's "Fix error 12" and "Hide trainer name" hooks crash the game on BlueStacks. Its `enh.skipScenes` option makes every Enhancer start fail with `native_initialization_rejected`. The check's Fix button turns all three off.
- The Wild Scanner only reports Pokémon that pass its trait filters. Set the recipe parameter `report_all` to make the bridge send a `scan` event for every checked Pokémon, so rules such as `iv60 *` or `any Galarian Zapdos` can match.
- The bridge does not know despawn times on game 0.439.0 yet, so `despawn_at` is usually empty.
- The SilphMod fork and its Bridge API are documented in the private repo `nyc-design/SilphMod-Bridge` (`docs/bridge-api.md`).

## Server and dashboard (`src/ccdroid/server/`)

`create_app(platform, settings)` serves the REST API under `/api`, the event WebSocket `/api/events`, and the NiceGUI dashboard at `/`, all from one process. History lives in `data_dir/ccdroid.sqlite` (`ccdroid.store`), and finds are pushed to ntfy (`ccdroid.alerts.ntfy`).

```bash
uv run python -m ccdroid.server --fake   # dashboard on :8790 with an in-memory, animated FakePlatform
```

- NiceGUI's `ui.run_with` mounts a process-wide app, so it can run only once per process. Tests use `create_app(..., dashboard=False)` or wrap app creation in `nicegui.testing.general.nicegui_reset_globals()`.
- The bus uses `asyncio.Queue`, so publish on the app's loop. With a `TestClient`, call `client.portal.call(...)`.
