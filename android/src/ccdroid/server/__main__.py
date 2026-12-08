"""`python -m ccdroid.server --fake`: serve the API and dashboard on an in-memory platform.

The real platform is served by `ccdroid serve` (the core's CLI), which calls
ccdroid.server.app.serve with ccdroid.platform's implementation.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from ccdroid.config import load_settings
from ccdroid.server.app import serve
from ccdroid.server.fake import FakePlatform


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ccdroid.server", description=__doc__)
    parser.add_argument("--fake", action="store_true", help="use the in-memory FakePlatform")
    parser.add_argument(
        "--no-simulate",
        action="store_true",
        help="with --fake: do not animate runs, sightings and finds",
    )
    parser.add_argument("--config", type=Path, help="settings TOML (default: ./ccdroid.toml)")
    parser.add_argument("--host", help="override settings.host")
    parser.add_argument("--port", type=int, help="override settings.port")
    parser.add_argument("--data-dir", type=Path, help="override settings.data_dir")
    arguments = parser.parse_args(argv)

    if not arguments.fake:
        print(
            "Only --fake is served from here; use `ccdroid serve` for real devices.",
            file=sys.stderr,
        )
        return 2
    settings = load_settings(arguments.config)
    if arguments.host:
        settings.host = arguments.host
    if arguments.port:
        settings.port = arguments.port
    if arguments.data_dir:
        settings.data_dir = arguments.data_dir.expanduser()
    logging.basicConfig(level=logging.INFO)
    serve(FakePlatform(simulate=not arguments.no_simulate), settings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
