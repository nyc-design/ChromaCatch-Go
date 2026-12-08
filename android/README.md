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
