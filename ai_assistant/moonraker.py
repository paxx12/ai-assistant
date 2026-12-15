# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""A small synchronous Moonraker HTTP client (stdlib only)."""

import json
import socket
import sqlite3
import urllib.error
import urllib.parse
import urllib.request


class MoonrakerError(Exception):
    pass


class Moonraker:
    def __init__(self, url, db_path=None, timeout=10, socket_path=None):
        self.url = url.rstrip("/")
        self.db_path = db_path
        self.socket_path = socket_path
        self.timeout = timeout
        self._api_key = None

    def _read_api_key(self):
        """localhost is a trusted client, unless "Require Login" is on
        (force_logins). Then use Moonraker's own API key, read from its
        database the way Moonraker stores it ('s' + utf-8 string inside the
        user record)."""
        if not self.db_path:
            return None
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2)
            try:
                row = conn.execute(
                    "SELECT value FROM namespace_store WHERE namespace=? AND key=?",
                    ("authorized_users", "_API_KEY_USER_"),
                ).fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
        if not row:
            return None
        raw = bytes(row[0])
        if raw[:1] == b"{":
            record = json.loads(raw)
            return record.get("api_key") or record.get("password")
        return None

    def request(self, method, path, params=None, body=None, timeout=None, raw=False):
        url = self.url + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        for attempt in range(2):
            if self._api_key:
                headers["X-Api-Key"] = self._api_key
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                    payload = resp.read()
                    if raw:
                        return payload
                    return json.loads(payload).get("result")
            except urllib.error.HTTPError as e:
                if e.code in (401, 403) and attempt == 0 and not self._api_key:
                    self._api_key = self._read_api_key()
                    if self._api_key:
                        continue
                try:
                    message = json.loads(e.read()).get("error", {}).get("message")
                except Exception:
                    message = None
                raise MoonrakerError(message or f"HTTP {e.code} for {path}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                raise MoonrakerError(f"Moonraker is not reachable: {e}") from None
        raise MoonrakerError("unauthorized")

    def rpc(self, method, params=None, timeout=5):
        """One JSON-RPC call over Moonraker's unix socket (messages end with 0x03).
        Moonraker counts these clients as websockets, so it allows calls it refuses
        over HTTP, such as printer.emergency_stop on this printer."""
        if not self.socket_path:
            raise MoonrakerError("no Moonraker socket configured")
        req = {"jsonrpc": "2.0", "method": method, "id": 1}
        if params:
            req["params"] = params
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(self.socket_path)
                s.sendall(json.dumps(req).encode() + b"\x03")
                buf = b""
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        raise MoonrakerError("Moonraker closed the socket")
                    buf += chunk
                    while b"\x03" in buf:
                        msg, buf = buf.split(b"\x03", 1)
                        reply = json.loads(msg)
                        if reply.get("id") != 1:
                            continue  # a notification
                        if "error" in reply:
                            raise MoonrakerError(reply["error"].get("message") or "error")
                        return reply.get("result")
        except (OSError, ValueError) as e:
            raise MoonrakerError(str(e)) from None

    def get(self, path, **params):
        return self.request("GET", path, params=params or None)

    def post(self, path, body=None, timeout=None):
        return self.request("POST", path, body=body or {}, timeout=timeout)

    def objects(self):
        return self.get("/printer/objects/list").get("objects", [])

    def query(self, objects):
        """objects: {name: [fields] or None}"""
        params = {}
        for name, fields in objects.items():
            params[name] = ",".join(fields) if fields else ""
        result = self.request("GET", "/printer/objects/query", params=params)
        return result.get("status", {})

    def gcode(self, script, timeout=60):
        return self.post("/printer/gcode/script", {"script": script}, timeout=timeout)
