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
