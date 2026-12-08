"""HTTP API, live event stream and NiceGUI dashboard on one FastAPI app.

Import from ccdroid.server.app; this package stays import-light so the core's CLI
can depend on it without loading NiceGUI until the dashboard is mounted.
"""
