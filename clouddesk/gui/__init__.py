"""The desktop app: the web page in gui/web shown in a native window (pywebview), or your browser."""

from __future__ import annotations

import datetime as dt
import secrets
import threading
import time
import webbrowser

from .backend import Backend
from .server import make_server


def _keep_open_warning(win, b: Backend) -> bool:
    """Closing the window doesn't stop billing: warn while a VM runs."""
    if b.st:
        dl = b.st.get("deadline")
        when = dt.datetime.fromisoformat(dl).astimezone().strftime("%H:%M") if dl else "its deadline"
        if not win.create_confirmation_dialog(
            "VM still running",
            f"Your VM keeps running and billing after you close this window, until it auto-deletes at {when} "
            "(or you reopen cloud-desk and tear it down).\n\nClose anyway?",
        ):
            return False
    if b.tunnel:
        b.tunnel.close()
    return True


def main() -> None:
    token = secrets.token_urlsafe(24)
    b = Backend()
    srv = make_server(b, token)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/?t={token}"
    try:
        import webview
    except ImportError:
        print(f"pywebview not installed; opening in your browser: {url}")
        webbrowser.open(url)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return
    win = webview.create_window(
        "cloud-desk", url, width=1240, height=820, min_size=(980, 640), background_color="#0b0f17"
    )
    win.events.closing += lambda: _keep_open_warning(win, b)
    webview.start()
