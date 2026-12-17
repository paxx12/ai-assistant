# SPDX-License-Identifier: CC-BY-NC-ND-4.0
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""Plugins: what a printer or firmware adds to the generic tools.

A plugin is a Python file given with `--plugin FILE`, or one of the `*.py` files in
the `--plugins-d DIR` folder, where each feature of a firmware can drop its own:
they load in name order, and one that fails is left out. Their tools are offered
to the chat and over MCP alike. It defines `register(ctx)`,
called once at start with a `Context`:

    def register(ctx):
        ctx.add_motion_commands("T0", "T1")
        ctx.add_endpoint("GET", r"/my-api/.+", "my settings")
        ctx.add_tool("load_filament", "confirm", "Load filament on a tool.",
                     {"tool": {"type": "integer"}}, ["tool"], handler)

A handler gets the tool's arguments as keyword arguments and returns text or JSON
data; it raises `ctx.ToolError` to refuse with a message the model reads. Confirm and
persistent tools call `ctx.confirm(...)` before they act: it returns only after the
user clicked Confirm, and raises ToolError when they declined.
"""

import importlib.util
import os
import sys

from .tools import Tool, ToolError

TIERS = ("read", "print", "confirm", "persistent")


class Context:
    ToolError = ToolError

    def __init__(self, toolbox, path):
        self._tb = toolbox
        self.cfg = toolbox.cfg
        self.mr = toolbox.mr
        self.path = path

    # ---- tools ---------------------------------------------------------------

    def add_tool(self, name, tier, description, properties=None, required=(), handler=None):
        if tier not in TIERS:
            raise ValueError(f"tier must be one of {TIERS}")
        if name in self._tb.tools:
            raise ValueError(f"a tool named {name} exists")
        self._tb.tools[name] = Tool(name, tier, description, properties, required, handler)

    # ---- helpers for handlers ------------------------------------------------

    def confirm(self, summary, details=None):
        """Show a Confirm card and wait; raises ToolError when the user declines."""
        return self._tb._confirm(summary, details or {})

    def gcode(self, script, timeout=60):
        """Send G-code that the user already confirmed (risky commands still warn)."""
        return self._tb._gcode(script, confirmed=True, timeout=timeout)

    def act(self, fn):
        """Run a confirmed action; its outcome is shown on the card."""
        return self._tb._act(fn)

    def status(self):
        """Klipper's state: print_stats, toolhead, heaters, ..."""
        return self._tb.status()

    # ---- what api_request and run_gcode allow --------------------------------

    def add_endpoint(self, methods, pattern, label):
        """Allow api_request on (methods "GET|POST", path regex) under a known prefix."""
        self._tb.endpoints.append((methods, pattern, label))
        prefix = "/" + pattern.lstrip("/").split("/", 1)[0] + "/"
        if not prefix.startswith(tuple(self._tb.api_prefixes)):
            self._tb.api_prefixes.append(prefix)

    def deny_path(self, prefix):
        """Never reachable with api_request, whatever the method."""
        self._tb.api_deny.append(prefix)

    def check_request(self, fn):
        """fn(method, path, body) before a POST or DELETE: raise ToolError to refuse."""
        self._tb.request_checks.append(fn)

    def add_motion_commands(self, *words):
        """Commands that move the toolhead: run_gcode warns when one runs during a print."""
        self._tb.motion.update(w.upper() for w in words)

    def check_camera(self, fn):
        """fn(camera) before a snapshot: raise ToolError, e.g. when that camera is off."""
        self._tb.camera_checks.append(fn)

    def query_objects(self, **objects):
        """Klipper objects the status reads too: name=[fields] (None: all fields)."""
        self._tb.status_objects.update(objects)

    def filament(self, fn):
        """fn(status, index) -> dict: the filament of tool `index`, from the objects
        asked for with query_objects. get_printer_status shows it; `summary` (short
        text) goes into every message's context; `hotend_range` [min, max] makes the
        temperature tool ask before a target outside it."""
        self._tb.filament_info = fn

    def doc_requires(self, fn):
        """fn(requirement) -> bool: whether a drop-in with `requires: <requirement>`
        applies on this printer. Without it, every drop-in applies."""
        self.cfg.doc_requires = fn


def load(toolbox, paths):
    """Load each plugin; one that fails is left out (with what it registered) and
    logged, so a broken feature leaves the others working. Returns the names loaded."""
    loaded = []
    toolbox.plugin_report = []  # what each plugin added, or why it was left out (the status shows it)
    for path in paths or ():
        name = os.path.basename(path).rsplit(".", 1)[0]
        before = _snapshot(toolbox)
        try:
            spec = importlib.util.spec_from_file_location("ai_assistant_plugin_" + name, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.register(Context(toolbox, path))
        except Exception as e:  # noqa: BLE001 - a plugin may fail in any way
            _restore(toolbox, before)
            print(f"plugin {path} left out: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            toolbox.plugin_report.append({"name": name, "error": f"{type(e).__name__}: {e}"})
            continue
        loaded.append(name)
        toolbox.plugin_report.append({"name": name, **_added(toolbox, before)})
    return loaded


def _added(tb, before):
    """What a plugin registered: its tools, and the rest in a few words."""
    other = []
    motion = sorted(tb.motion - before["motion"])
    if motion:
        other.append("motion commands: " + ", ".join(motion))
    other += ["API: " + label for _, _, label in tb.endpoints[len(before["endpoints"]):]]
    if len(tb.api_deny) > len(before["api_deny"]):
        other.append("blocked API paths: " + ", ".join(tb.api_deny[len(before["api_deny"]):]))
    if len(tb.request_checks) > len(before["request_checks"]):
        other.append("checks API requests")
    if len(tb.camera_checks) > len(before["camera_checks"]):
        other.append("checks cameras")
    if tb.filament_info is not before["filament_info"]:
        other.append("filament per tool")
    if tb.cfg.doc_requires is not before["doc_requires"]:
        other.append("which documents apply")
    return {"tools": [n for n in tb.tools if n not in before["tools"]], "other": other}


# what a plugin can change, to undo a failed one
_LISTS = ("api_prefixes", "api_deny", "endpoints", "request_checks", "camera_checks")


def _snapshot(tb):
    return {"tools": dict(tb.tools), "motion": set(tb.motion), "status_objects": dict(tb.status_objects),
            "filament_info": tb.filament_info, "doc_requires": tb.cfg.doc_requires,
            **{k: list(getattr(tb, k)) for k in _LISTS}}


def _restore(tb, s):
    tb.tools.clear()
    tb.tools.update(s["tools"])
    tb.motion.clear()
    tb.motion.update(s["motion"])
    tb.status_objects.clear()
    tb.status_objects.update(s["status_objects"])
    tb.filament_info = s["filament_info"]
    tb.cfg.doc_requires = s["doc_requires"]
    for k in _LISTS:
        getattr(tb, k)[:] = s[k]
