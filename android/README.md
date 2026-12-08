# ccdroid: Android automation

This folder is the Android side of ChromaCatch. It is separate from the iPhone side in `services/`.
It drives BlueStacks Air instances and rooted Android phones the same way, over adb, the SilphMod Bridge API (our private fork `nyc-design/SilphMod-Bridge`) and one location spoofer. Only setup differs between device kinds.

Automations are recipes: YAML files in `recipes/` that list steps built from toolbox actions and detections.
The web dashboard adds devices, runs their setup checks, launches recipes with parameters, and shows progress and finds. Finds are also pushed to ntfy.

```bash
cd android
uv sync
uv run ccdroid serve          # dashboard on http://0.0.0.0:8790
uv run pytest
```

## Server and dashboard (`src/ccdroid/server/`)

`create_app(platform, settings)` serves the REST API under `/api`, the event WebSocket `/api/events`, and the NiceGUI dashboard at `/`, all from one process. History lives in `data_dir/ccdroid.sqlite` (`ccdroid.store`), and finds are pushed to ntfy (`ccdroid.alerts.ntfy`).

```bash
uv run python -m ccdroid.server --fake   # dashboard on :8790 with an in-memory, animated FakePlatform
```

- NiceGUI's `ui.run_with` mounts a process-wide app, so it can run only once per process. Tests use `create_app(..., dashboard=False)` or wrap app creation in `nicegui.testing.general.nicegui_reset_globals()`.
- The bus uses `asyncio.Queue`, so publish on the app's loop. With a `TestClient`, call `client.portal.call(...)`.
