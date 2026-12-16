"""Renders an HTML page to a PNG for Screen Hub. Runs in its own container next to the hub.

POST /render {"html": "...", "width": 1280, "height": 720, "scale": 1.5} -> image/png of the whole page,
`scale` times larger than the layout size (1.5 gives 1920x1080 from a 1280x720 page). The picture is
taller than height * scale when the page does not fit, which is how the hub knows to shrink the text.

Locked down on purpose, because the hub it serves has no login:
  * listens on 127.0.0.1 only; containers in a pod share localhost, nothing else can reach it
  * JavaScript is off, and every request the page makes is refused except data: pictures
  * one render at a time, with a size and time limit
"""
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

from playwright.sync_api import sync_playwright

MAX_HTML = 8 * 1024 * 1024
MAX_SIDE = 4000
CHANNEL = os.environ.get("RENDER_CHROME_CHANNEL") or None  # e.g. "chrome" on a PC; the container uses its own Chromium
ARGS = ["--no-sandbox"] if os.environ.get("RENDER_NO_SANDBOX") else []


def only_data(route):
    if route.request.url.startswith("data:"):
        route.continue_()
    else:
        route.abort()


class Handler(BaseHTTPRequestHandler):
    browser = None

    def reply(self, code, data, content_type="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200, {"ok": True}) if self.path == "/health" else self.reply(404, {"error": "not found"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if self.path != "/render" or not 0 < length <= MAX_HTML:
                return self.reply(400, {"error": "POST /render with a JSON body of up to 8 MB"})
            body = json.loads(self.rfile.read(length))
            width = max(200, min(int(body.get("width", 1280)), MAX_SIDE))
            height = max(200, min(int(body.get("height", 720)), MAX_SIDE))
            scale = max(1.0, min(float(body.get("scale", 1)), 3.0))
            context = self.browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=scale,
                                               java_script_enabled=False, accept_downloads=False)
            try:
                context.route("**/*", only_data)
                page = context.new_page()
                page.set_content(str(body.get("html", "")), wait_until="load", timeout=20000)
                png = page.screenshot(full_page=True, timeout=20000)
            finally:
                context.close()
            self.reply(200, png, "image/png")
        except Exception as error:  # report it instead of dropping the connection
            self.log_error("render failed: %r", error)
            self.reply(500, {"error": str(error)[:300]})


if __name__ == "__main__":
    with sync_playwright() as p:
        Handler.browser = p.chromium.launch(channel=CHANNEL, args=ARGS)
        # HTTPServer, not Threading: Playwright's sync API belongs to one thread, so renders queue up
        HTTPServer(("127.0.0.1", int(os.environ.get("RENDER_PORT", "8081"))), Handler).serve_forever()
