# SPDX-License-Identifier: CC-BY-NC-ND-4.0
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12
#
# A local stand-in for a model provider, for tests and the dev server (no
# network, no key): /models, OpenRouter's /auth/keys code exchange and a
# streaming /chat/completions that answers like a model would. Records every
# request, including its Authorization header, in `requests`.
#
# What the last user message says decides the answer:
#   ERR401 / ERR402 / ERR404 / ERR429   that HTTP error (429 with Retry-After: 7)
#   FREEDAY      OpenRouter's 429 for the daily free-model limit (50, reset in 2 h)
#   SLOW         waits 30 s before answering (to test Stop)
#   CAMERA       calls the camera tool, then describes what it saw
#   NOIMAGES     (with CAMERA) refuses a request with an image, like an API without vision
#   CANCEL       calls cancel_print (which needs a confirmation)
#   SHELL        asks for a shell tool that was never offered
#   PAGE         calls page_read, then page_click on element 1, then says what it did
#   anything else  reads the printer status once, then answers

import hashlib
import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODELS = [
    {"id": "vendor/paid-model", "name": "Paid", "context_length": 128000,
     "pricing": {"prompt": "0.000001", "completion": "0.000002"},
     "supported_parameters": ["tools"], "architecture": {"input_modalities": ["text"]}},
    {"id": "vendor/free-notools:free", "name": "Free, no tools", "context_length": 32000,
     "pricing": {"prompt": "0", "completion": "0"},
     "supported_parameters": ["temperature"], "architecture": {"input_modalities": ["text"]}},
    {"id": "vendor/free-tools:free", "name": "Free with tools", "context_length": 64000,
     "pricing": {"prompt": "0", "completion": "0"},
     "supported_parameters": ["tools", "temperature"], "architecture": {"input_modalities": ["text", "image"]}},
    {"id": "openrouter/free", "name": "Free models router", "context_length": 200000,
     "pricing": {"prompt": "0", "completion": "0"},
     "supported_parameters": ["tools"], "architecture": {"input_modalities": ["text", "image"]}},
]


class FakeProvider:
    def __init__(self, key="sk-or-fake-key-1234567890"):
        self.key = key
        self.requests = []
        self.chats = []  # {messages, tools, image} of each chat request
        self.codes = {}  # code -> code_challenge it was issued for
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.requests.append(("GET", self.path, self.headers.get("Authorization"), None))
                if self.path.split("?")[0] == "/v1/models":
                    return self._send(200, {"data": MODELS})
                if self.path == "/redirect/models":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/v1/models")
                    self.end_headers()
                    return
                self._send(404, {"error": {"message": "not found"}})

            def _chat(self, body):
                msgs = body.get("messages") or []
                last = msgs[-1] if msgs else {}
                text = json.dumps(last)
                names = [t["function"]["name"] for t in body.get("tools") or []]
                if "FREEDAY" in text:
                    payload = json.dumps({"error": {
                        "message": "Rate limit exceeded: free-models-per-day. Add 10 credits to unlock 1000 free "
                                   "model requests per day", "code": 429,
                        "metadata": {"headers": {"X-RateLimit-Limit": "50", "X-RateLimit-Remaining": "0",
                                                 "X-RateLimit-Reset": str(int((time.time() + 7200) * 1000))}}}}).encode()
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                for code in (401, 402, 404, 429):
                    if f"ERR{code}" in text:
                        payload = json.dumps({"error": {"message": f"fake error {code}", "code": code}}).encode()
                        self.send_response(code)
                        self.send_header("Retry-After", "7")
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                if "SLOW" in text and last.get("role") == "user":
                    time.sleep(30)
                pick = lambda frag: next((n for n in names if frag in n), None)
                has_image = "image_url" in json.dumps(msgs)
                if has_image and "NOIMAGES" in json.dumps(msgs):  # a model API that takes no images
                    payload = json.dumps({"error": {"message": "No endpoints found that support image input"}}).encode()
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                call = None
                users = [m for m in msgs if m.get("role") == "user"]
                asked = json.dumps(users[-1].get("content")) if users else ""
                before = next((m["tool_calls"][0]["function"]["name"] for m in reversed(msgs)
                               if m.get("role") == "assistant" and m.get("tool_calls")), None)
                if "PAGE" in asked and pick("page_read"):
                    if last.get("role") == "user":
                        call = "page_read"
                    elif last.get("role") == "tool" and before == "page_read":
                        call = "page_click"
                elif last.get("role") == "user" and "image_url" not in text:
                    if "SHELL" in text:
                        call = "developer__shell"
                    elif "CANCEL" in text and pick("cancel_print"):
                        call = pick("cancel_print")
                    elif "CAMERA" in text and pick("camera"):
                        call = pick("camera")
                    elif pick("get_printer_status"):
                        call = pick("get_printer_status")
                if call:
                    args = '{"reason": "test"}' if call.endswith("cancel_print") else "{}"
                    if call == "page_click":
                        args = json.dumps({"ref": 1, "label": "first element", "reason": "test"})
                    delta = [{"role": "assistant", "tool_calls": [{"index": 0, "id": f"call_{len(msgs)}", "type": "function",
                              "function": {"name": call, "arguments": ""}}]},
                             {"tool_calls": [{"index": 0, "function": {"arguments": args}}]}]
                    finish = "tool_calls"
                else:
                    answer = "I can see the image." if has_image else \
                        "Clicked it." if before == "page_click" and "PAGE" in asked else "Layer 12 of 200."
                    delta = [{"role": "assistant", "content": w} for w in (answer[:6], answer[6:])]
                    finish = "stop"
                if "THINK" in json.dumps(msgs):  # a reasoning model: its thinking comes first
                    delta = [{"role": "assistant", "reasoning_content": t, "reasoning": t}
                             for t in ("The user asks about ", "the print.")] + delta
                outer.chats.append({"messages": msgs, "tools": names, "image": has_image})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for d in delta + [{}]:
                    chunk = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": body.get("model"),
                             "choices": [{"index": 0, "delta": d, "finish_reason": finish if d == {} else None}]}
                    self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                self.wfile.write(b"data: [DONE]\n\n")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                outer.requests.append(("POST", self.path, self.headers.get("Authorization"), body))
                outer.last_headers = dict(self.headers)
                if self.path.endswith("/chat/completions"):
                    return self._chat(body)
                if self.path == "/v1/auth/keys":
                    challenge = outer.codes.pop(body.get("code"), None)
                    digest = base64.urlsafe_b64encode(
                        hashlib.sha256(str(body.get("code_verifier")).encode()).digest()).rstrip(b"=").decode()
                    if challenge is None or digest != challenge or body.get("code_challenge_method") != "S256":
                        return self._send(403, {"error": {"message": "Invalid code or code_verifier"}})
                    return self._send(200, {"key": outer.key})
                self._send(404, {"error": {"message": "not found"}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def issue_code(self, challenge, code="CODE-abc123"):
        """What OpenRouter shows the user after they allow the access."""
        self.codes[code] = challenge
        return code

    def close(self):
        self.server.shutdown()
        self.server.server_close()
