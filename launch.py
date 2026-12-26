"""
Run with: python launch.py

Wires the backend API routes and the NiceGUI frontend page onto one
FastAPI/NiceGUI app. Starts as a normal local web server by default —
switch native=True below once you want the pywebview desktop-window
experience instead of a browser tab.
"""

from pathlib import Path

from nicegui import app as nicegui_app
from nicegui import ui

from backend import storage
from backend.api import router as api_router
from backend.mcp_server import mount_mcp
from backend.queue import render_queue
from frontend.app import PORT, build_page

nicegui_app.include_router(api_router, prefix='/api')

# MCP endpoint for AI clients (OpenClaw, Claude Desktop, ...): streamable HTTP
# at http://127.0.0.1:<port>/mcp, sharing this process's in-memory plan so its
# edits show up in the open browser like the REST API's do.
mount_mcp(nicegui_app)

# Serves frontend/static/* at /static/* — without this, timeline.js and
# timeline.css 404 silently and the canvas never gets drawn into.
STATIC_DIR = Path(__file__).parent / 'frontend' / 'static'
nicegui_app.add_static_files('/static', str(STATIC_DIR))

build_page()

# Reopen the last project (if config.json names one that still exists) before
# the server starts serving, so a restart resumes where the user left off
# instead of starting with no folder open.
storage.restore_last_project()

# Start the render-queue worker so segments pushed by the UI or API are picked
# up and rendered in order. (enqueue also auto-starts it; this just makes the
# background worker exist from boot.)
render_queue.start()

if __name__ in {'__main__', '__mp_main__'}:
    ui.run(
        title='Keyframe App',
        host='127.0.0.1',
        port=PORT,
        native=False,  # flip to True for a native window (needs pywebview)
        reload=False,
        dark=True
    )
