#!/usr/bin/env python3
# SPDX-License-Identifier: CC-BY-NC-ND-4.0
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12
#
# Try the Ask AI panel without a printer: the real daemon behind a small web server
# (as the host's nginx would publish it), a fake Moonraker, and a fake model API.
#
#   python3 dev/dev_server.py [--host 0.0.0.0] [--port 8099] [--fake-provider [--connected | --api]]
#                             [--moonraker URL] [--inject FILE] [--docs DIR] [--plugin FILE] [--plugins-d DIR]
#
# http://127.0.0.1:8099/assistant/ is the panel on its own page. With --inject FILE (a
# host's injector, e.g. the firmware's inject.js) http://127.0.0.1:8099/ is a fake
# Fluidd page with the Ask AI button. --fake-provider points the OpenRouter sign-in at a
# local fake (use the code DEMO-CODE); --connected connects it in the panel, --api gives
# it on the command line instead. The panel's settings open with /assistant/#provider

import argparse
import shutil
import sys
import tempfile
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path[:0] = [str(HERE), str(REPO), str(REPO / "tests")]
from test_assistant import DOCS, FakePrinter, fake_moonraker  # noqa: E402
from fake_provider import FakeProvider  # noqa: E402
from ai_assistant import config, providers, server  # noqa: E402


FAKE_FLUIDD = """<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>fluidd</title><meta name="apple-mobile-web-app-title" content="fluidd">
<style>body{margin:0;font:14px system-ui;background:#121212;color:#ddd}
nav{position:fixed;left:0;top:0;bottom:0;width:180px;background:#1d1d1d;padding:12px}
nav a{display:block;color:#aaa;padding:6px 0;text-decoration:none}nav a.active{color:#fff}
main{margin-left:200px;padding:16px}.card{background:#1e1e1e;border-radius:6px;padding:12px;margin-bottom:12px}
main button{font:inherit;color:#ddd;background:#2a2a2a;border:1px solid #444;border-radius:4px;padding:4px 10px}</style>
</head><body><nav><a href="#/">Dashboard</a><a href="#/console">Console</a><a href="#/tune" class="active" aria-current="page">Tune</a><a href="#/jobs">Jobs</a></nav>
<main class="v-main"><h2>Tune</h2>
<div class="card"><h3>Speed &amp; Flow</h3>Speed factor 100 % &middot; Flow factor 100 %</div>
<div class="card"><h3>Pressure Advance</h3>T0 0.040 &middot; T1 0.050</div>
<div class="card"><h3>Benchy.gcode</h3>Printing &middot; layer 12 / 200 &middot; 6 %
<p><button type="button" onclick="this.textContent='Resume'">Pause</button> <button type="button">Cancel</button></p></div></main>
<script>document.title='U1 - Tune'; DEMO_INIT</script>
<script src="/assistant/inject.js" defer></script></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1", help="e.g. 0.0.0.0 to open it from other machines")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--moonraker", default="", help="a real printer, e.g. http://printer.local:7125 (default: fake)")
    ap.add_argument("--fake-provider", action="store_true", help="local fake model provider")
    ap.add_argument("--connected", action="store_true", help="connect the fake provider in the panel")
    ap.add_argument("--api", action="store_true", help="give the fake provider on the command line")
    ap.add_argument("--inject", default="", help="the host's inject.js, for the fake Fluidd page")
    ap.add_argument("--docs", default=str(DOCS), help="llms.txt and its documents")
    ap.add_argument("--docs-d", default="", help="feature drop-ins")
    ap.add_argument("--plugin", action="append", default=[], help="a host plugin")
    ap.add_argument("--plugins-d", default="", help="a folder of host plugins")
    ap.add_argument("--demo-session", default="", help="open the panel on this session id")
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="ask-ai-dev-"))
    if args.moonraker:
        url = args.moonraker if "://" in args.moonraker else f"http://{args.moonraker}:7125"
        host = url.split("://", 1)[1].split("/")[0].split(":")[0]
        web_url = f"http://{host}"  # the printer's nginx: api_request, camera
    else:
        printer = FakePrinter()
        mr = fake_moonraker(printer)
        url = web_url = f"http://127.0.0.1:{mr.server_port}"
    if (args.connected or args.api) and not args.fake_provider:
        ap.error("--connected and --api need --fake-provider")
    if args.fake_provider:
        fake = FakeProvider()
        providers.OPENROUTER_KEYS_URL = fake.url + "/auth/keys"
        providers.PRESETS["openrouter"]["base_url"] = fake.url

        # the demo has no OpenRouter page: issue the code DEMO-CODE for the challenge
        _start = providers.OpenRouterSignIn.start

        def start(self, host=""):
            r = _start(self, host)
            challenge = providers.OpenRouterSignIn.challenge(self.pending["verifier"])
            fake.codes["DEMO-CODE"] = challenge
            r["url"] = f"http://127.0.0.1:{args.port}/assistant/"  # no OpenRouter page here
            return r
        providers.OpenRouterSignIn.start = start
        print("Fake provider: use the code DEMO-CODE", flush=True)
    cfg = config.Config(moonraker_url=url, web_url=web_url, cameras={"internal": web_url + "/webcam/snapshot.jpg"},
                        state_dir=str(tmp / "state"), user_dir=str(tmp / "user"), logs_dir=str(tmp),
                        llms_dir=args.docs, llms_d_dir=args.docs_d, plugins=args.plugin, plugins_d_dir=args.plugins_d, listen_port=args.port + 1,
                        settings_url="/assistant/#provider", settings_label="Ask AI settings")
    if args.api:
        cfg.llm_url, cfg.llm_key, cfg.llm_model = fake.url, "sk-dev-fake", "fake-model"
    app = server.Assistant(cfg)
    if args.connected:
        app.providers.set_provider("custom", fake.url)
        app.providers.set_model("fake-model")
    threading.Thread(target=app.watch_print_end, daemon=True).start()
    daemon = ThreadingHTTPServer(("127.0.0.1", cfg.listen_port), server.make_handler(app))
    threading.Thread(target=daemon.serve_forever, daemon=True).start()

    web = REPO / "ai_assistant/web"
    demo_init = ""
    if args.demo_session:
        demo_init = (f"localStorage.setItem('ask-ai-session','{args.demo_session}');"
                     "sessionStorage.setItem('ask-ai-open','1');")

    class Front(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _proxy(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            target = f"http://127.0.0.1:{cfg.listen_port}/api/" + self.path[len("/assistant/api/"):]
            headers = {k: v for k, v in (("Content-Type", self.headers.get("Content-Type")),
                                         ("Origin", self.headers.get("Origin")),
                                         ("Host", self.headers.get("Host"))) if v}
            req = urllib.request.Request(target, data=body, method=self.command, headers=headers)
            try:
                resp = urllib.request.urlopen(req, timeout=3600)
            except urllib.error.HTTPError as e:
                resp = e
            self.send_response(resp.status if hasattr(resp, "status") else resp.code)
            for k in ("Content-Type", "Content-Length", "Cache-Control"):
                if resp.headers.get(k):
                    self.send_header(k, resp.headers[k])
            self.end_headers()
            while True:
                chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()

        def _proxy_to(self, daemon_path):
            with urllib.request.urlopen(f"http://127.0.0.1:{cfg.listen_port}{daemon_path}", timeout=10) as r:
                data = r.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path.startswith("/assistant/api/"):
                return self._proxy()
            self.send_error(404)

        def do_GET(self):
            if self.path.startswith("/assistant/api/"):
                return self._proxy()
            path = self.path.split("?")[0]
            if path == "/assistant/llms.txt":  # as nginx: the daemon's assembled index
                return self._proxy_to("/llms.txt")
            for prefix, root in (("/assistant/llms.d/", Path(cfg.llms_d_dir)),
                                 ("/assistant/llms/", Path(cfg.llms_dir))):
                if path.startswith(prefix):
                    f = (root / path[len(prefix):]).resolve()
                    if not f.is_file() or root.resolve() not in f.parents:
                        return self.send_error(404)
                    data = f.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    return self.wfile.write(data)
            if self.path.startswith("/assistant/"):
                name = self.path.split("?")[0][len("/assistant/"):] or "index.html"
                f = Path(args.inject) if name == "inject.js" and args.inject else web / name
                if not f.is_file():
                    return self.send_error(404)
                ctype = {"js": "application/javascript", "css": "text/css"}.get(f.suffix[1:], "text/html")
                data = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return self.wfile.write(data)
            if not args.inject:  # no injector: the panel on its own page
                self.send_response(302)
                self.send_header("Location", "/assistant/")
                self.end_headers()
                return
            data = FAKE_FLUIDD.replace("DEMO_INIT", demo_init).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    front = ThreadingHTTPServer((args.host, args.port), Front)
    print(f"Ask AI dev server: http://{args.host}:{args.port}/  (printer: {url}, state: {tmp})", flush=True)
    try:
        front.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
