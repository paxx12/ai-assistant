# SPDX-License-Identifier: CC-BY-NC-ND-4.0
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""Model providers: presets, the chosen provider and model, API keys and the
OpenRouter sign-in. Independent of the agent that uses them: any runner
asks `ProviderStore.connection()` for (base URL, key, model) and passes it on
through the environment or a private config file, never on a command line.

Keys live in `provider.json` in the state directory (0600, the daemon's user),
which is not under `printer_data/config` and so is not served by Moonraker. It is
a private file of its own, not shared with anything else, so that the key never reaches
agent CLIs as environment. A key is bound to the provider it was entered for;
the key of a custom server is bound to that server's URL and dropped when the
URL changes. The API only says whether a key is set.
"""

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import ssl
import threading
import time
import urllib.parse

PRESETS = {
    "openrouter": {"label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1",
                   # The free models router, documented at
                   # https://openrouter.ai/docs/guides/routing/routers/free-models-router
                   "default_model": "openrouter/free", "key_required": True},
    "gemini": {"label": "Google Gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
               "default_model": "gemini-3.8-flash", "key_required": True},
    "groq": {"label": "Groq", "base_url": "https://api.groq.com/openai/v1",
             "default_model": "qwen/qwen3.8-27b", "key_required": True},
    "custom": {"label": "Your own server (OpenAI-compatible)", "base_url": None,
               "default_model": "", "key_required": False},
}

OPENROUTER_AUTH_URL = "https://openrouter.ai/auth"
OPENROUTER_KEYS_URL = "https://openrouter.ai/api/v1/auth/keys"
# How requests name this app. OpenRouter shows `X-Title` and `HTTP-Referer` as the
# app in its activity log; the User-Agent goes to every provider.
APP = {"name": "Ask AI", "url": "https://github.com/paxx12/ai-assistant", "agent": "ai-assistant"}


def identify(version, printer_name=""):
    name = " ".join(str(printer_name or "").split())
    APP["name"] = "Ask AI" + (f": {name}" if name else "")
    APP["agent"] = f"ai-assistant/{version}" + (f" ({name})" if name else "")


KEY_LABEL = "Ask AI"  # + ": <printer name> (<address>)" on the OpenRouter key
KEY_LABEL_MAX = 80
PKCE_LIFETIME = 600
KEY_RE = re.compile(r"^[\x21-\x7e]{8,512}$")
CODE_RE = re.compile(r"^[A-Za-z0-9._~-]{6,512}$")
MODEL_RE = re.compile(r"^[\x21-\x7e]{1,200}$")


class ProviderError(Exception):
    """A message that is safe to show in the panel (never contains a key)."""


def redact(text, *secrets_):
    text = str(text)
    for s in secrets_:
        if s and len(s) >= 6:
            text = text.replace(s, "[redacted]")
    return re.sub(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", r"\1[redacted]", text)


def valid_base_url(url):
    """http or https only, a host, no credentials, query or fragment."""
    url = (url or "").strip()
    try:
        p = urllib.parse.urlsplit(url)
        p.port
    except ValueError:
        raise ProviderError("The URL is not valid.")
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password \
            or p.query or p.fragment or len(url) > 300 or any(ord(c) <= 32 for c in url):
        raise ProviderError("Use an http:// or https:// URL without credentials, e.g. https://host/v1")
    return url.rstrip("/")


class ProviderStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {"provider": None, "models": {}, "custom_url": "", "keys": {},
                     "custom_key_url": "", "images": {}}
        try:
            with open(path) as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, ValueError):
            pass

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    # ---- reading ------------------------------------------------------------

    def _key(self, provider):
        key = (self.data["keys"] or {}).get(provider) or ""
        if provider == "custom" and self.data.get("custom_key_url") != self.data.get("custom_url"):
            return ""
        return key

    def base_url(self, provider):
        if provider == "custom":
            return self.data.get("custom_url") or ""
        return (PRESETS.get(provider) or {}).get("base_url") or ""

    def model(self, provider):
        return (self.data["models"] or {}).get(provider) or (PRESETS.get(provider) or {}).get("default_model") or ""

    def connection(self):
        """(provider, base_url, key, model) of the chosen provider, or None when
        it is not usable yet. The key is returned only here, to the runner."""
        with self.lock:
            p = self.data.get("provider")
            if p not in PRESETS:
                return None
            base, key, model = self.base_url(p), self._key(p), self.model(p)
            if not base or not model or (PRESETS[p]["key_required"] and not key):
                return None
            return {"provider": p, "base_url": base, "key": key, "model": model}

    def public(self):
        """What the API may show: no keys."""
        with self.lock:
            p = self.data.get("provider")
            return {
                "provider": p if p in PRESETS else None,
                "configured": self.connection() is not None,
                "model": self.model(p) if p in PRESETS else "",
                "custom_url": self.data.get("custom_url") or "",
                "images": (self.data["images"] or {}).get(p) if p in PRESETS else None,
                "providers": [{"id": k, "label": v["label"], "base_url": self.base_url(k) or None,
                               "default_model": v["default_model"], "key_required": v["key_required"],
                               "key_set": bool(self._key(k))} for k, v in PRESETS.items()],
            }

    # ---- changing -----------------------------------------------------------

    def set_provider(self, provider, custom_url=None):
        if provider not in PRESETS:
            raise ProviderError("Unknown provider.")
        with self.lock:
            if provider == "custom" and custom_url is not None:
                url = valid_base_url(custom_url)
                if url != self.data.get("custom_url"):
                    self.data["keys"].pop("custom", None)  # a key never follows a changed URL
                    self.data["custom_key_url"] = ""
                    self.data["models"].pop("custom", None)
                self.data["custom_url"] = url
            self.data["provider"] = provider
            self._save()

    def set_key(self, provider, key):
        if provider not in PRESETS:
            raise ProviderError("Unknown provider.")
        key = (key or "").strip()
        if not KEY_RE.match(key):
            raise ProviderError("That does not look like an API key.")
        with self.lock:
            if provider == "custom" and not self.data.get("custom_url"):
                raise ProviderError("Enter the server URL first.")
            self.data["keys"][provider] = key
            if provider == "custom":
                self.data["custom_key_url"] = self.data["custom_url"]
            self._save()

    def set_model(self, model):
        model = (model or "").strip()
        if not MODEL_RE.match(model):
            raise ProviderError("Enter a model name.")
        with self.lock:
            p = self.data.get("provider")
            if p not in PRESETS:
                raise ProviderError("Choose a provider first.")
            self.data["models"][p] = model
            self._save()

    def set_images(self, value):
        with self.lock:
            p = self.data.get("provider")
            if p in PRESETS:
                if value is None:
                    self.data["images"].pop(p, None)
                else:
                    self.data["images"][p] = bool(value)
                self._save()

    def disconnect(self, provider=None):
        with self.lock:
            provider = provider or self.data.get("provider")
            self.data["keys"].pop(provider, None)
            if provider == "custom":
                self.data["custom_key_url"] = ""
            if self.data.get("provider") == provider:
                self.data["provider"] = None
            self._save()


# ---- HTTP ------------------------------------------------------------------------------

def http_json(method, url, headers=None, body=None, timeout=20, key=None):
    """One request, TLS verified, no redirects (a redirect could carry the
    Authorization header to another host). Returns (status, headers, text)."""
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ProviderError("The provider URL must start with http:// or https://")
    try:
        if p.scheme == "https":
            conn = http.client.HTTPSConnection(p.hostname, p.port, timeout=timeout,
                                               context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(p.hostname, p.port, timeout=timeout)
        data = json.dumps(body).encode() if body is not None else None
        hdrs = {"Accept": "application/json", "User-Agent": APP["agent"]}
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        conn.request(method, (p.path or "/") + (("?" + p.query) if p.query else ""), data, hdrs)
        resp = conn.getresponse()
        text = resp.read(2_000_000).decode("utf-8", "replace")
        status, rh = resp.status, {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
    except ssl.SSLError as e:
        raise ProviderError(f"TLS error talking to {p.hostname}: {redact(e, key)}")
    except (OSError, http.client.HTTPException) as e:
        raise ProviderError(f"Cannot reach {p.hostname}: {redact(e, key)}")
    if 300 <= status < 400:
        raise ProviderError(f"{p.hostname} answered with a redirect (HTTP {status}); redirects are not followed.")
    return status, rh, text


def stream_chat(conn, body, timeout=120, stop=None):
    """POST {base_url}/chat/completions with stream: true and yield each parsed
    `data:` chunk. Same rules as http_json: TLS verified, no redirects, the key
    never in an error. `stop()` returning True ends the stream early."""
    url = conn["base_url"].rstrip("/") + "/chat/completions"
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ProviderError("The provider URL must start with http:// or https://")
    key = conn.get("key")
    hdrs = {"Accept": "text/event-stream", "Content-Type": "application/json", "User-Agent": APP["agent"]}
    if key:
        hdrs["Authorization"] = "Bearer " + key
    if conn.get("provider") == "openrouter":
        hdrs["X-Title"] = APP["name"]
        hdrs["HTTP-Referer"] = APP["url"]
    try:
        if p.scheme == "https":
            c = http.client.HTTPSConnection(p.hostname, p.port, timeout=timeout, context=ssl.create_default_context())
        else:
            c = http.client.HTTPConnection(p.hostname, p.port, timeout=timeout)
        c.request("POST", p.path + (("?" + p.query) if p.query else ""), json.dumps(body).encode(), hdrs)
        resp = c.getresponse()
    except ssl.SSLError as e:
        raise ProviderError(f"TLS error talking to {p.hostname}: {redact(e, key)}")
    except (OSError, http.client.HTTPException) as e:
        raise ProviderError(f"Cannot reach {p.hostname}: {redact(e, key)}")
    try:
        if 300 <= resp.status < 400:
            raise ProviderError(f"{p.hostname} answered with a redirect (HTTP {resp.status}); redirects are not followed.")
        if resp.status != 200:
            text = resp.read(200_000).decode("utf-8", "replace")
            if resp.status == 429:
                raise ProviderError(redact(rate_limit_message(p.hostname, text, dict(resp.getheaders())), key))
            raise ProviderError(f"{p.hostname}: HTTP {resp.status} {redact(_error_message(text) or text[:300], key)}")
        while True:
            if stop and stop():
                return
            try:
                line = resp.readline(1_000_000)
            except (OSError, http.client.HTTPException) as e:
                raise ProviderError(f"Lost the connection to {p.hostname}: {redact(e, key)}")
            if not line:
                return
            line = line.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if isinstance(chunk, dict) and chunk.get("error"):
                e = chunk["error"]
                raise ProviderError(redact(str(e.get("message") if isinstance(e, dict) else e)[:300], key))
            yield chunk
    finally:
        c.close()


OPENROUTER_CREDITS_URL = "https://openrouter.ai/settings/credits"


def _wait_text(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    hours, minutes = divmod((seconds + 59) // 60, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def rate_limit_message(host, text, headers=None, now=None):
    """HTTP 429 in words: which limit, when it resets, what to do now. OpenRouter puts
    the limit and its reset (ms since the epoch) into the error's metadata."""
    now = time.time() if now is None else now
    message = _error_message(text)
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    try:
        meta = (json.loads(text).get("error") or {}).get("metadata") or {}
        hdrs.update({k.lower(): v for k, v in (meta.get("headers") or {}).items()})
    except (ValueError, AttributeError):
        pass
    wait = None
    try:
        reset = float(hdrs.get("x-ratelimit-reset", ""))
        wait = (reset / 1000 if reset > 1e11 else reset) - now
    except ValueError:
        try:
            wait = float(hdrs.get("retry-after", ""))
        except ValueError:
            pass
    when = f" They come back in {_wait_text(wait)}." if wait is not None and wait > 0 else ""
    if "free-models-per-day" in message:
        limit = str(hdrs.get("x-ratelimit-limit") or "").strip()
        return (f"OpenRouter's free models allow {limit + ' ' if limit.isdigit() else ''}requests a day, and today's "
                f"are used up.{when} To go on now, [add credits]({OPENROUTER_CREDITS_URL}) (10 credits unlock 1000 "
                "free requests a day) or choose a model that is not free.")
    if "openrouter" in host and ("free-models-per-min" in message or "per-min" in message):
        return f"OpenRouter's free models allow a few requests a minute, and they are used up.{when or ' Try again in a minute.'}"
    return (f"{host} is rate limiting the requests (HTTP 429)" + (f": {message}" if message else "") + "."
            + (when.replace("They come back", "Try again") if when else " Try again later."))


def _error_message(text):
    try:
        e = json.loads(text).get("error")
        if isinstance(e, dict):
            return str(e.get("message") or "")[:300]
        if isinstance(e, str):
            return e[:300]
    except (ValueError, AttributeError):
        pass
    return ""


# ---- models -----------------------------------------------------------------------------

def list_models(store):
    """[{id, name, free, tools, images, context}] of the chosen provider, free models
    that support tools first where the provider's metadata says so."""
    c = store.connection()
    if not c:
        with store.lock:
            p = store.data.get("provider")
            base, key = store.base_url(p), store._key(p)
        if p not in PRESETS or not base or (PRESETS[p]["key_required"] and not key):
            raise ProviderError("Connect a provider first.")
        c = {"provider": p, "base_url": base, "key": key}
    headers = {"Authorization": "Bearer " + c["key"]} if c["key"] else {}
    status, _, text = http_json("GET", c["base_url"] + "/models", headers, key=c["key"])
    if status in (401, 403):
        raise ProviderError("The provider rejected the API key. Connect again.")
    if status != 200:
        raise ProviderError(f"The provider's model list failed (HTTP {status}). {_error_message(text)}".strip())
    try:
        items = json.loads(text).get("data") or []
    except (ValueError, AttributeError):
        raise ProviderError("The provider's model list is not valid JSON.")
    out = []
    for m in items:
        if not isinstance(m, dict) or not isinstance(m.get("id"), str):
            continue
        mid = m["id"][len("models/"):] if m["id"].startswith("models/") else m["id"]
        pricing = m.get("pricing") or {}
        params = m.get("supported_parameters")
        arch = m.get("architecture") or {}
        out.append({
            "id": mid, "name": m.get("name") or m.get("display_name") or mid,
            "free": mid.endswith(":free") or mid == "openrouter/free"
                    or (pricing.get("prompt") == "0" and pricing.get("completion") == "0"),
            "tools": ("tools" in params) if isinstance(params, list) else None,
            "images": ("image" in (arch.get("input_modalities") or [])) if arch else None,
            "context": m.get("context_length") or m.get("context_window"),
        })
    out.sort(key=lambda m: (not (m["free"] and m["tools"]), not m["free"], m["tools"] is False, m["id"]))
    return out[:500]


# ---- OpenRouter sign-in (headless PKCE) ---------------------------------------------------

class OpenRouterSignIn:
    """https://openrouter.ai/docs/guides/overview/auth/oauth, headless flow: no
    callback_url, the user pastes the code OpenRouter displays. The verifier stays
    in memory, is used once, and expires after 10 minutes."""

    def __init__(self, store, printer_name="", clock=time.time):
        self.store = store
        self.printer_name = printer_name
        self.clock = clock
        self.lock = threading.Lock()
        self.pending = None

    @staticmethod
    def challenge(verifier):
        return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()

    def label(self, host=""):
        """How the key is named on openrouter.ai/keys: which printer, at which address."""
        host = re.sub(r"[^A-Za-z0-9.:\[\]-]", "", host or "")[:40]
        name = " ".join(str(self.printer_name or "").split())
        text = KEY_LABEL + (f": {name}" if name else "") + (f" ({host})" if host else "")
        return text[:KEY_LABEL_MAX]

    def start(self, host=""):
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
        with self.lock:
            self.pending = {"verifier": verifier, "expires": self.clock() + PKCE_LIFETIME}
        query = urllib.parse.urlencode({"code_challenge": self.challenge(verifier),
                                        "code_challenge_method": "S256", "key_label": self.label(host)},
                                       quote_via=urllib.parse.quote)
        return {"url": OPENROUTER_AUTH_URL + "?" + query, "expires_in": PKCE_LIFETIME}

    def exchange(self, code):
        code = (code or "").strip()
        if not CODE_RE.match(code):
            raise ProviderError("That does not look like the code OpenRouter shows.")
        with self.lock:
            pending, self.pending = self.pending, None  # single use, whatever the outcome
        if not pending:
            raise ProviderError("Start the sign-in again: there is no sign-in in progress.")
        if self.clock() > pending["expires"]:
            raise ProviderError("The sign-in took longer than 10 minutes. Start it again.")
        status, _, text = http_json("POST", OPENROUTER_KEYS_URL, body={
            "code": code, "code_verifier": pending["verifier"], "code_challenge_method": "S256"})
        if status != 200:
            raise ProviderError(f"OpenRouter did not accept the code (HTTP {status}). "
                                "Start the sign-in again and paste the new code.")
        try:
            key = json.loads(text).get("key")
        except (ValueError, AttributeError):
            key = None
        if not isinstance(key, str) or not KEY_RE.match(key):
            raise ProviderError("OpenRouter's answer had no key.")
        self.store.set_provider("openrouter")
        self.store.set_key("openrouter", key)
        return True
