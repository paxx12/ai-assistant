# SPDX-License-Identifier: CC-BY-NC-ND-4.0
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""The MCP tools. This module is the security boundary: the prompt asks the
agent to stay within the current print, these checks make sure it does.

Tiers:
  read        no side effects
  print       runtime changes to the running print; journaled and reverted
              when the print ends
  confirm     needs a click on Confirm in the Ask AI panel
  persistent  outlives the print; needs a click on Confirm, shows old -> new
"""

import base64
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import knowledge
from .moonraker import MoonrakerError

ACTIVE_STATES = ("printing", "paused")
EXTRUDER_RE = re.compile(r"^extruder\d*$")

# Hard limits, whatever the model asks for.
SPEED_FACTOR = (10, 300)
FLOW_FACTOR = (50, 150)
PRESSURE_ADVANCE = (0.0, 1.0)
Z_ADJUST_STEP = 0.1
Z_ADJUST_TOTAL = 0.5
HOTEND_FALLBACK = (170, 300)
BED_MAX_FALLBACK = 110

# G-code: run_gcode takes any command or macro, always behind a confirmation card.
# Some commands are risky: risky_gcode() finds them, every G-code the tools send goes
# through it, and they are never sent without a click on Confirm, whatever the tier.
RUN_GCODE_ALWAYS_CONFIRM = True
GCODE_MAX_LINES = 50
RESTART_COMMANDS = {"FIRMWARE_RESTART", "RESTART"}
# Commands that move the toolhead. A plugin adds the printer's own (tool changes,
# filament sequences, macros that wrap moves).
MOTION_COMMANDS = {
    "G0", "G1", "G2", "G3", "G28", "G29", "G30", "QUAD_GANTRY_LEVEL", "Z_TILT_ADJUST",
    "BED_MESH_CALIBRATE", "MANUAL_STEPPER", "SET_KINEMATIC_POSITION", "FORCE_MOVE",
}


def gcode_commands(script):
    """The command word of every line, upper-case, comments removed."""
    out = []
    for line in str(script).splitlines():
        line = line.split(";", 1)[0].strip()
        if line:
            out.append(line.split()[0].upper())
    return out


def risky_gcode(script, printing, motion=MOTION_COMMANDS):
    """Warnings for the risky commands in a script, one per kind; empty when it has none.
    Not a block: a script with warnings still needs the user's Confirm, and so does every
    other script that reaches Moonraker with a risky command."""
    words = set(gcode_commands(script))
    out = []
    if words & RESTART_COMMANDS:
        out.append("Restarts the firmware: the running print stops." if printing
                   else "Restarts Klipper or the firmware.")
    if "SAVE_CONFIG" in words:
        out.append("Writes printer.cfg and restarts Klipper" + (": the running print stops." if printing else "."))
    if "M112" in words:
        out.append("Emergency stop: the printer halts until a firmware restart.")
    if words & {"SET_KINEMATIC_POSITION", "FORCE_MOVE"}:
        out.append("Moves or redefines positions without limits: the toolhead can crash.")
    if printing and words & set(motion) - {"SET_KINEMATIC_POSITION", "FORCE_MOVE"}:
        out.append("Moves the toolhead during a print: the print can be ruined.")
    return out


CONFIG_EXTENSIONS = (".cfg", ".conf", ".txt", ".json", ".md")
# The user's own files for the assistant (config/ai-assistant/): no api_request write
# may touch them; `remember` appends to notes.md, nothing writes prompt.md.
USER_FILES_DIR = "ai-assistant"

# api_request: the local nginx (Fluidd/Mainsail's own server), so the agent
# sees the same URLs the web UI uses. GET is free; anything else needs a
# click on Confirm. These prefixes are reachable at all:
API_PREFIXES = ("/printer/", "/server/", "/machine/")
# ...and these never, whatever the method: users, API keys and tokens, power
# and updates, firmware upgrade and recovery, raw database access.
API_DENY = (
    "/access/", "/machine/reboot", "/machine/shutdown", "/machine/services/",
    "/machine/update/", "/machine/sudo/", "/machine/peripherals/", "/server/restart",
    "/server/database/", "/server/files/upload", "/server/files/zip", "/server/webcams/post",
    "/server/webcams/delete", "/server/notifiers",
)
API_MAX_RESPONSE = 30000

# The endpoints api_request knows: (methods, path regex, what it is). Anything else is
# refused before a card is shown, so a request that cannot succeed never asks the user.
API_ENDPOINTS = (
    ("GET", r"/printer/(info|objects/list|objects/query|query_endstops/status|gcode/help)", "Klipper state and objects"),
    ("POST", r"/printer/gcode/script", 'run G-code: {"script": "..."} (same card as run_gcode)'),
    ("POST", r"/printer/print/(start|pause|resume|cancel)", "print control"),
    ("POST", r"/printer/(emergency_stop|restart|firmware_restart)", "stop or restart"),
    ("GET", r"/server/(info|config|temperature_store|gcode_store)", "Moonraker state"),
    ("GET", r"/server/files/(list|metadata|directory|roots|thumbnails)", "file listing and metadata"),
    ("GET", r"/server/files/(config|gcodes)/.+", "read a file"),
    ("POST", r"/server/files/(move|copy|directory)", "move, copy or create in files"),
    ("DELETE", r"/server/files/(config|gcodes)/.+", "delete a file"),
    ("DELETE", r"/server/files/directory", "delete a directory"),
    ("GET", r"/server/history/(list|totals|job)", "print history"),
    ("DELETE", r"/server/history/job", "delete a history entry"),
    ("GET", r"/server/(webcams/list|webcams/item|announcements/list|sensors/.+|job_queue/status|power/devices)", "lists and status"),
    ("POST", r"/server/job_queue/(job|start|pause|jump)", "job queue"),
    ("DELETE", r"/server/job_queue/job", "job queue"),
    ("GET", r"/server/spoolman/(status|spool_id)", "Spoolman"),
    ("POST", r"/server/spoolman/(proxy|spool_id)", "Spoolman"),
    ("GET", r"/machine/(system_info|proc_stats)", "system information"),
)
API_HINTS = (
    ("/machine/code", "G-code goes to POST /printer/gcode/script {\"script\": ...}; use run_gcode"),
    ("/printer/gcode", "G-code goes to POST /printer/gcode/script {\"script\": ...}; use run_gcode"),
    ("/printer/print", "print control is POST /printer/print/(start|pause|resume|cancel)"),
)


def check_endpoint(method, bare, endpoints=API_ENDPOINTS):
    """Raise ToolError when (method, path) is not a known endpoint."""
    for methods, pattern, _ in endpoints:
        if method in methods.split("|") and re.fullmatch(pattern, bare):
            return
    def show(p):  # (a|b) -> {a,b}
        return re.sub(r"\((.*?)\)", lambda m: "{" + m.group(1).replace("|", ",") + "}", p).replace(".+", "<...>")
    prefix = "/".join(bare.split("/")[:3])
    near = [f"{m} {show(p)}" for m, p, _ in endpoints if p.startswith(prefix)] or \
           [f"{m} {show(p)}" for m, p, _ in endpoints if p.startswith("/".join(bare.split("/")[:2]))]
    hint = next((h for k, h in API_HINTS if bare.startswith(k)), "")
    msg = f"{method} {bare} is not a known endpoint on this printer."
    if hint:
        msg += " " + hint + "."
    if near:
        msg += " Similar: " + "; ".join(near[:6]) + "."
    msg += " Dedicated tools exist for most actions (run_gcode, set_*, the tools list)."
    raise ToolError(msg)


class ToolError(Exception):
    pass


def decode_path(path):
    """Fully percent-decode a URL path the model gave us and refuse anything
    that could mean something else to nginx, Moonraker or the filesystem than
    it does to the checks: nginx decodes and normalises paths before routing,
    so the allow and deny lists must be matched against the decoded form.
    Returns the decoded path; legitimate encoded names (%20) decode fine."""
    if any(ord(c) <= 32 or ord(c) == 127 for c in path) or "#" in path:
        raise ToolError("Path contains whitespace, control characters or '#'")
    decoded = path
    for _ in range(5):
        step = urllib.parse.unquote(decoded)
        if step == decoded:
            break
        decoded = step
    else:
        raise ToolError("Path is encoded too many times")
    if any(ord(c) < 32 or ord(c) == 127 for c in decoded) or "\\" in decoded or "//" in decoded:
        raise ToolError("Path contains control characters, backslashes or '//'")
    if any(seg in (".", "..") for seg in decoded.split("/")):
        raise ToolError("Path must not contain '.' or '..' segments")
    return decoded


def encode_path(decoded):
    """The canonical form sent on: encoded exactly once."""
    return urllib.parse.quote(decoded, safe="/:@!$&'()*+,;=-._~")


class Tool:
    def __init__(self, name, tier, description, properties=None, required=(), handler=None):
        self.name = name
        self.tier = tier
        self.description = description
        self.properties = properties or {}
        self.required = list(required)
        self.handler = handler

    def definition(self):
        tier_note = {
            "read": "",
            "print": " [Current print only; reverted automatically when the print ends.]",
            "confirm": " [The user must click Confirm in the printer UI; the call waits for it.]",
            "persistent": " [Lasting change. Only when the user asked for one. The user must click Confirm.]",
        }[self.tier]
        return {
            "name": self.name,
            "description": self.description + tier_note,
            "inputSchema": {
                "type": "object",
                "properties": self.properties,
                "required": self.required,
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": self.tier == "read",
                "destructiveHint": self.tier in ("confirm", "persistent"),
            },
        }


def _num(schema_desc, minimum=None, maximum=None):
    d = {"type": "number", "description": schema_desc}
    if minimum is not None:
        d["minimum"] = minimum
    if maximum is not None:
        d["maximum"] = maximum
    return d


def _str(desc, enum=None):
    d = {"type": "string", "description": desc}
    if enum:
        d["enum"] = list(enum)
    return d


class Journal:
    """Original values of everything a `print` tool changed, so they can be
    restored when the print ends. Stored on disk to survive restarts."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {"print": None, "original": {}, "changes": []}
        try:
            with open(path) as f:
                self.data = json.load(f)
        except (FileNotFoundError, ValueError):
            pass

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)

    def record(self, print_id, key, original, change):
        with self.lock:
            if self.data.get("print") != print_id:
                self.data = {"print": print_id, "original": {}, "changes": []}
            self.data["original"].setdefault(key, original)
            self.data["changes"].append({"time": time.time(), "change": change})
            self._save()

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))

    def clear(self):
        with self.lock:
            self.data = {"print": None, "original": {}, "changes": []}
            self._save()

    def revert_script(self):
        lines = []
        for key, value in self.snapshot()["original"].items():
            if key == "speed_factor":
                lines.append(f"M220 S{round(value * 100)}")
            elif key == "extrude_factor":
                lines.append(f"M221 S{round(value * 100)}")
            elif key.startswith("pressure_advance:"):
                lines.append(f"SET_PRESSURE_ADVANCE EXTRUDER={key.split(':', 1)[1]} ADVANCE={value:.4f}")
            elif key == "z_offset":
                lines.append(f"SET_GCODE_OFFSET Z={value:.3f} MOVE=0")
        return "\n".join(lines)


class Toolbox:
    def __init__(self, cfg, moonraker, journal, confirmer, asker=None, reporter=None):
        """confirmer(summary, details) -> bool and asker(question, options) -> str|None
        block until the user answers in the panel. reporter(ok, text) shows the outcome of
        the confirmed action on its card."""
        self.cfg = cfg
        self.mr = moonraker
        self.journal = journal
        self.confirmer = confirmer
        self.asker = asker
        self.reporter = reporter
        self._objects = None
        self._objects_time = 0
        self._limits = None
        # what plugins extend (see plugins.py)
        self.api_prefixes = list(API_PREFIXES)
        self.api_deny = list(API_DENY)
        self.endpoints = list(API_ENDPOINTS)
        self.motion = set(MOTION_COMMANDS)
        self.request_checks = []  # fn(method, path, body): raise ToolError to refuse
        self.camera_checks = []  # fn(camera): raise ToolError before a snapshot
        self.status_objects = {}  # Klipper object -> fields (None: all), queried with the status
        self.filament_info = None  # fn(status, index) -> the filament of a tool
        self.tools = {t.name: t for t in self._build()}
        from . import plugins
        self.plugin_report = []
        self.plugins_loaded = plugins.load(self, cfg.plugin_files)

    # ---- MCP surface -------------------------------------------------------

    def definitions(self):
        return [t.definition() for t in self.tools.values()]

    def call(self, name, args):
        tool = self.tools.get(name)
        if not tool:
            return _error(f"Unknown tool: {name}")
        args = args or {}
        missing = [r for r in tool.required if r not in args]
        if missing:
            return _error(f"Missing arguments: {', '.join(missing)}")
        try:
            result = tool.handler(**args)
        except ToolError as e:
            return _error(str(e))
        except MoonrakerError as e:
            return _error(f"Moonraker: {e}")
        except TypeError as e:
            return _error(f"Bad arguments: {e}")
        if isinstance(result, dict) and result.get("_mcp_content"):
            return {"content": result["_mcp_content"], "isError": False}
        if not isinstance(result, str):
            result = json.dumps(result, indent=1, default=str)
        return {"content": [{"type": "text", "text": result}], "isError": False}

    # ---- helpers -------------------------------------------------------------

    def _object_names(self):
        if self._objects is None or time.time() - self._objects_time > 60:
            self._objects = self.mr.objects()
            self._objects_time = time.time()
        return self._objects

    def _extruders(self):
        return sorted(o for o in self._object_names() if EXTRUDER_RE.match(o))

    def _heaters(self):
        names = self._object_names()
        return self._extruders() + [o for o in names if o == "heater_bed" or o.startswith("heater_generic ")]

    def _heater_limits(self):
        if self._limits is None:
            limits = {}
            try:
                settings = self.mr.query({"configfile": ["settings"]}).get("configfile", {}).get("settings", {})
            except MoonrakerError:
                settings = {}
            for heater in self._heaters():
                s = settings.get(heater, {})
                limits[heater] = (s.get("min_temp", 0), s.get("max_temp", BED_MAX_FALLBACK if heater == "heater_bed" else HOTEND_FALLBACK[1]))
            self._limits = limits
        return self._limits

    def status(self):
        names = set(self._object_names())
        wanted = {
            "print_stats": None, "virtual_sdcard": ["progress", "file_position", "is_active"],
            "gcode_move": ["speed_factor", "extrude_factor", "homing_origin", "speed"],
            "toolhead": ["extruder", "homed_axes", "position", "max_velocity", "max_accel"],
            "fan": None, "idle_timeout": ["state"], "pause_resume": ["is_paused"],
            "webhooks": None, "display_status": ["progress", "message"],
            "exclude_object": None,
        }
        for h in self._heaters():
            wanted[h] = ["temperature", "target", "power"] + (
                ["pressure_advance", "smooth_time", "can_extrude"] if EXTRUDER_RE.match(h) else [])
        wanted.update(self.status_objects)  # what plugins asked for (see plugins.py)
        return self.mr.query({k: v for k, v in wanted.items() if k in names})

    def _print_id(self, st):
        ps = st.get("print_stats", {})
        if ps.get("state") not in ACTIVE_STATES:
            raise ToolError(
                f"No print is running (state: {ps.get('state')}). This tool only changes a running print.")
        return ps.get("filename") or "unknown"

    def _confirm(self, summary, details=None):
        if not self.confirmer(summary, details or {}):
            raise ToolError("The user declined (or did not answer in time). Do not retry unless they ask.")

    def _report(self, ok, text):
        if self.reporter:
            try:
                self.reporter(ok, text)
            except Exception:
                pass

    def _gcode(self, script, confirmed=False, timeout=60):
        """The one place that sends G-code. A script with a risky command is never sent
        without a click on Confirm: `confirmed` only says that the caller has just shown
        the card for exactly this script, and a risky script without it asks here."""
        printing = (self.status().get("print_stats", {}).get("state") in ACTIVE_STATES)
        risks = risky_gcode(script, printing, self.motion)
        if risks and not confirmed:
            self._confirm("Run risky G-code?", {"gcode": script, "warning": " ".join(risks)})
        self.mr.gcode(script, timeout=timeout)
        return script

    def _act(self, fn):
        """Run a confirmed action and show what came out on the card."""
        try:
            result = fn()
        except (ToolError, MoonrakerError) as e:
            self._report(False, str(e))
            raise
        self._report(True, "Done" + (": " + result if isinstance(result, str) and len(result) < 160 else ""))
        return result

    def _filament(self, st, extruder):
        """The filament of one tool, as the host's plugin describes it (see plugins.py,
        `filament`): shown in the status; `summary` goes into the per-message context,
        `hotend_range` [min, max] bounds the temperature tool. Without one: nothing."""
        if not self.filament_info:
            return {}
        idx = 0 if extruder == "extruder" else int(extruder[len("extruder"):] or 0)
        try:
            fil = self.filament_info(st, idx)
        except Exception:
            return {}
        return fil if isinstance(fil, dict) else {}

    # ---- tool handlers: read --------------------------------------------------

    def get_printer_status(self):
        st = self.status()
        ps = st.get("print_stats", {})
        sd = st.get("virtual_sdcard", {})
        gm = st.get("gcode_move", {})
        out = {
            "klippy": st.get("webhooks", {}).get("state"),
            "print": {
                "state": ps.get("state"),
                "file": ps.get("filename"),
                "progress_pct": round(sd.get("progress", 0) * 100, 1),
                "print_duration_s": round(ps.get("print_duration", 0)),
                "layer": (ps.get("info") or {}).get("current_layer"),
                "total_layers": (ps.get("info") or {}).get("total_layer"),
                "filament_used_mm": round(ps.get("filament_used", 0)),
                "message": ps.get("message") or None,
            },
            "speed_factor_pct": round(gm.get("speed_factor", 1) * 100),
            "flow_factor_pct": round(gm.get("extrude_factor", 1) * 100),
            "z_offset": (gm.get("homing_origin") or [0, 0, 0])[2],
            "active_tool": st.get("toolhead", {}).get("extruder"),
            "homed_axes": st.get("toolhead", {}).get("homed_axes"),
            "part_fan_pct": round(st.get("fan", {}).get("speed", 0) * 100),
            "heaters": {},
        }
        for h in self._heaters():
            hs = st.get(h, {})
            entry = {"temp": round(hs.get("temperature", 0), 1), "target": hs.get("target")}
            if EXTRUDER_RE.match(h):
                entry["pressure_advance"] = hs.get("pressure_advance")
                fil = self._filament(st, h)
                if fil:
                    entry["filament"] = fil
            out["heaters"][h] = entry
        eo = st.get("exclude_object") or {}
        if eo.get("objects"):
            out["objects"] = {
                "all": [o.get("name") for o in eo.get("objects", [])],
                "excluded": eo.get("excluded_objects", []),
                "current": eo.get("current_object"),
            }
        changes = self.journal.snapshot()
        if changes.get("print") == ps.get("filename") and changes.get("changes"):
            out["assistant_changes_this_print"] = [c["change"] for c in changes["changes"]]
        return out

    def get_print_job(self):
        ps = self.mr.query({"print_stats": ["filename", "state"]}).get("print_stats", {})
        filename = ps.get("filename")
        if not filename:
            return {"state": ps.get("state"), "file": None}
        meta = self.mr.get("/server/files/metadata", filename=filename)
        drop = {"thumbnails", "job_id", "print_start_time", "uuid"}
        return {"state": ps.get("state"), "file": filename,
                "metadata": {k: v for k, v in (meta or {}).items() if k not in drop}}

    def list_gcode_files(self, limit=20):
        files = self.mr.get("/server/files/list", root="gcodes") or []
        files.sort(key=lambda f: f.get("modified", 0), reverse=True)
        return [{"path": f.get("path"), "modified": f.get("modified"), "size": f.get("size")}
                for f in files[:max(1, min(int(limit), 100))]]

    def get_camera_snapshot(self, camera=""):
        camera = camera or next(iter(self.cfg.cameras), "")
        url = self.cfg.cameras.get(camera)
        if not url:
            raise ToolError(f"No camera named {camera!r}. Cameras: {', '.join(self.cfg.cameras) or 'none'}.")
        for check in self.camera_checks:  # a plugin knows when a camera is off
            check(camera)
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                data = resp.read()
        except Exception as e:
            raise ToolError(f"Camera snapshot failed ({e}). The {camera} camera may not be connected or "
                            "still starting.")
        data = _shrink_jpeg(data, 960)
        return {"_mcp_content": [
            {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": "image/jpeg"},
            {"type": "text", "text": f"{camera} camera snapshot taken at {time.strftime('%H:%M:%S')}"},
        ]}

    def read_log(self, log="klippy", lines=60, contains=""):
        name = {"klippy": "klippy.log", "moonraker": "moonraker.log"}.get(log)
        if not name:
            raise ToolError("log must be klippy or moonraker")
        lines = max(1, min(int(lines), 300))
        path = os.path.join(self.cfg.logs_dir, name)
        try:
            tail = _tail(path, 4000 if contains else lines)
        except FileNotFoundError:
            raise ToolError(f"{name} not found")
        if contains:
            tail = [l for l in tail if contains.lower() in l.lower()]
        return "\n".join(tail[-lines:]) or "(no matching lines)"

    def read_config_file(self, path, offset=1, limit=200):
        path = decode_path("/" + str(path).lstrip("/"))[1:]
        if not path or not path.endswith(CONFIG_EXTENSIONS) or "?" in path:
            raise ToolError("Only .cfg/.conf/.txt/.json files under the config root")
        try:
            raw = self.mr.request("GET", "/server/files/config/" + encode_path(path), raw=True)
        except MoonrakerError as e:
            raise ToolError(f"Cannot read {path}: {e}")
        text = raw.decode(errors="replace").splitlines()
        offset = max(1, int(offset))
        limit = max(1, min(int(limit), 400))
        chunk = text[offset - 1:offset - 1 + limit]
        more = offset - 1 + limit < len(text)
        return (f"# {path} lines {offset}-{offset + len(chunk) - 1} of {len(text)}"
                + (f" (more: offset={offset + limit})" if more else "") + "\n" + "\n".join(chunk))

    def list_config_files(self):
        files = self.mr.get("/server/files/list", root="config") or []
        return sorted(f.get("path") for f in files if f.get("path", "").endswith(CONFIG_EXTENSIONS))

    def list_docs(self):
        return knowledge.index_text(self.cfg)

    def read_doc(self, path):
        from . import prompt
        path = knowledge.normalize_doc_path(path)
        if path == "printer.md":
            return prompt.printer_profile(self)
        if path == "print.md":
            return json.dumps(self.get_printer_status(), indent=1)
        target, base, prefix = knowledge.resolve_doc(self.cfg, path)
        if target is None or not (target.is_dir() or target.suffix in (".md", ".txt")):
            raise ToolError("Only documents listed in llms.txt can be read")
        if target.is_dir():
            return "\n".join(sorted(prefix + p.relative_to(base).as_posix() for p in target.rglob("*.md")))
        try:
            text = target.read_text()
        except FileNotFoundError:
            raise ToolError(f"{path} not found; call list_docs")
        return text[:40000]

    def search_docs(self, query):
        return knowledge.search(self.cfg, query)

    def ask_user(self, question, options=None):
        if not self.asker:
            raise ToolError("No chat panel to ask in; end your reply with the question instead.")
        options = [str(o)[:80] for o in (options or [])][:6]
        answer = self.asker(str(question)[:1000], options)
        if answer is None:
            raise ToolError("The user did not answer (or stopped the turn). Do not act on a guess: "
                            "end your reply with the question.")
        return f"The user answered: {answer}"

    # ---- tool handlers: print-scoped -------------------------------------------

    def set_speed_factor(self, percent):
        percent = float(percent)
        if not SPEED_FACTOR[0] <= percent <= SPEED_FACTOR[1]:
            raise ToolError(f"percent must be {SPEED_FACTOR[0]}-{SPEED_FACTOR[1]}")
        st = self.status()
        pid = self._print_id(st)
        old = st["gcode_move"]["speed_factor"]
        self._gcode(f"M220 S{round(percent)}")
        self.journal.record(pid, "speed_factor", old, f"speed {round(old * 100)}% -> {round(percent)}%")
        return f"Speed factor {round(old * 100)}% -> {round(percent)}%"

    def set_flow_factor(self, percent):
        percent = float(percent)
        if not FLOW_FACTOR[0] <= percent <= FLOW_FACTOR[1]:
            raise ToolError(f"percent must be {FLOW_FACTOR[0]}-{FLOW_FACTOR[1]}")
        st = self.status()
        pid = self._print_id(st)
        old = st["gcode_move"]["extrude_factor"]
        self._gcode(f"M221 S{round(percent)}")
        self.journal.record(pid, "extrude_factor", old, f"flow {round(old * 100)}% -> {round(percent)}%")
        return f"Flow factor {round(old * 100)}% -> {round(percent)}%"

    def set_pressure_advance(self, extruder, advance):
        advance = float(advance)
        if extruder not in self._extruders():
            raise ToolError(f"extruder must be one of {self._extruders()}")
        if not PRESSURE_ADVANCE[0] <= advance <= PRESSURE_ADVANCE[1]:
            raise ToolError(f"advance must be {PRESSURE_ADVANCE[0]}-{PRESSURE_ADVANCE[1]}")
        st = self.status()
        pid = self._print_id(st)
        old = st.get(extruder, {}).get("pressure_advance", 0)
        self._gcode(f"SET_PRESSURE_ADVANCE EXTRUDER={extruder} ADVANCE={advance:.4f}")
        self.journal.record(pid, f"pressure_advance:{extruder}", old,
                            f"{extruder} pressure advance {old:.4f} -> {advance:.4f}")
        return f"{extruder} pressure advance {old:.4f} -> {advance:.4f}"

    def adjust_z_offset(self, delta_mm):
        delta = float(delta_mm)
        if abs(delta) > Z_ADJUST_STEP + 1e-9:
            raise ToolError(f"Adjust at most ±{Z_ADJUST_STEP} mm per call, then look at the result")
        st = self.status()
        pid = self._print_id(st)
        current = (st["gcode_move"].get("homing_origin") or [0, 0, 0])[2]
        original = self.journal.snapshot()["original"].get("z_offset", current) \
            if self.journal.snapshot().get("print") == pid else current
        if abs(current + delta - original) > Z_ADJUST_TOTAL + 1e-9:
            raise ToolError(f"Total adjustment this print is capped at ±{Z_ADJUST_TOTAL} mm")
        self._gcode(f"SET_GCODE_OFFSET Z_ADJUST={delta:+.3f} MOVE=1")
        self.journal.record(pid, "z_offset", current, f"z offset {current:+.3f} -> {current + delta:+.3f} mm")
        return f"Z offset {current:+.3f} -> {current + delta:+.3f} mm (babystep, reverted after the print)"

    def set_part_fan(self, percent):
        percent = float(percent)
        if not 0 <= percent <= 100:
            raise ToolError("percent must be 0-100")
        st = self.status()
        pid = self._print_id(st)
        self._gcode(f"M106 S{round(percent * 255 / 100)}")
        self.journal.record(pid, "fan", None, f"part fan -> {round(percent)}%")
        return f"Part fan -> {round(percent)}% (the slicer's next fan command overrides this)"

    def set_temperature(self, heater, target):
        target = float(target)
        if heater not in self._heaters():
            raise ToolError(f"heater must be one of {self._heaters()}")
        st = self.status()
        pid = self._print_id(st)
        lo, hi = self._heater_limits().get(heater, (0, HOTEND_FALLBACK[1]))
        if target != 0 and not (lo <= target <= hi):
            raise ToolError(f"{heater} target must be 0 or {lo}-{hi}")
        old = st.get(heater, {}).get("target")
        if EXTRUDER_RE.match(heater) and target:
            fil = self._filament(st, heater)
            fmin, fmax = (list(fil.get("hotend_range") or []) + [None, None])[:2]
            if fmin and fmax and not (fmin <= target <= fmax):
                self._confirm(
                    f"Set {heater} to {target:.0f}°C, outside the loaded filament's range {fmin}-{fmax}°C?",
                    {"heater": heater, "from": old, "to": target})
        if target == 0:
            self._confirm(f"Turn {heater} OFF during the print?", {"heater": heater, "from": old})
        self._gcode(f"SET_HEATER_TEMPERATURE HEATER={heater} TARGET={target:.0f}")
        self.journal.record(pid, f"temp:{heater}", old, f"{heater} target {old} -> {target:.0f}°C")
        return f"{heater} target {old} -> {target:.0f}°C"

    def pause_print(self):
        st = self.status()
        if st.get("print_stats", {}).get("state") != "printing":
            raise ToolError("Not printing")
        self._gcode("PAUSE")
        return "Paused. Resuming needs the user's confirmation."

    # ---- tool handlers: confirm --------------------------------------------------

    def resume_print(self):
        st = self.status()
        if st.get("print_stats", {}).get("state") != "paused":
            raise ToolError("Not paused")
        self._confirm("Resume the print?")
        self._gcode("RESUME")
        return "Resumed"

    def cancel_print(self, reason):
        st = self.status()
        self._print_id(st)
        self._confirm(f"CANCEL the print {st['print_stats'].get('filename')}? Reason: {reason}")
        self.mr.post("/printer/print/cancel")
        return "Cancel requested"

    def exclude_object(self, name):
        st = self.status()
        self._print_id(st)
        eo = st.get("exclude_object") or {}
        names = [o.get("name") for o in eo.get("objects", [])]
        if name not in names:
            raise ToolError(f"Unknown object. Objects: {names}")
        if name in eo.get("excluded_objects", []):
            return f"{name} is already excluded"
        self._confirm(f"Stop printing object {name}? This cannot be undone for this print.")
        self._gcode(f'EXCLUDE_OBJECT NAME="{name}"')
        return f"Excluded {name}"

    def start_print(self, filename):
        st = self.status()
        if st.get("print_stats", {}).get("state") in ACTIVE_STATES:
            raise ToolError("A print is already running")
        self._confirm(f"Start printing {filename}?")
        self.mr.post("/printer/print/start", {"filename": filename})
        return f"Started {filename}"

    def run_gcode(self, script, reason):
        printing = self.status().get("print_stats", {}).get("state") in ACTIVE_STATES
        lines = [l.rstrip() for l in str(script).splitlines()]
        lines = [l for l in lines if l.split(";", 1)[0].strip()]
        if not lines or len(lines) > GCODE_MAX_LINES:
            raise ToolError(f"Give 1-{GCODE_MAX_LINES} G-code lines")
        text = "\n".join(lines)
        risks = risky_gcode(text, printing, self.motion)
        details = {"gcode": text}
        if risks:
            details["warning"] = " ".join(risks)
        if RUN_GCODE_ALWAYS_CONFIRM or risks:
            self._confirm(f"Run G-code: {reason}", details)
        self._act(lambda: self._gcode(text, confirmed=True, timeout=600))
        return "Sent:\n" + text

    def api_request(self, method, path, body=None, reason="", delay_ms=0):
        # delay_ms: data that a host resolves in the background (e.g. spool data after a
        # tag scan) is read after a short wait
        try:
            delay = max(0, min(int(delay_ms or 0), 2000))
        except (TypeError, ValueError):
            raise ToolError("delay_ms must be a number of milliseconds, 0 to 2000")
        if delay:
            time.sleep(delay / 1000)
        method = method.upper()
        if method not in ("GET", "POST", "DELETE"):
            raise ToolError("method must be GET, POST or DELETE")
        if not isinstance(path, str) or not path.startswith("/"):
            raise ToolError("path must be an absolute URL path on this printer, e.g. /printer/info")
        raw_bare, sep, query = path.partition("?")
        if any(ord(c) <= 32 or ord(c) == 127 for c in query):
            raise ToolError("Query contains whitespace or control characters")
        bare = decode_path(raw_bare)
        low = bare.lower()
        slashed = low.rstrip("/") + "/"
        if not bare.startswith(tuple(self.api_prefixes)):
            raise ToolError(f"Allowed path prefixes: {', '.join(self.api_prefixes)}")
        if any(low.startswith(d) or slashed.startswith(d) for d in self.api_deny):
            raise ToolError(f"{bare} is not available to the assistant")
        bare = bare.rstrip("/") or "/"
        check_endpoint(method, bare, self.endpoints)
        # What is sent is the canonical, once-encoded form of what was checked.
        path = encode_path(bare) + (sep + query if sep else "")
        if method == "POST" and _spoolman_read(bare, body):
            return self._http(method, path, body)  # a GET through Moonraker's proxy: reads, no card
        if method != "GET":
            if bare == "/printer/gcode/script":
                script = (body or {}).get("script", "") if isinstance(body, dict) else ""
                return self.run_gcode(script, reason or "G-code via API")
            if bare in ("/printer/restart", "/printer/firmware_restart") and \
                    self.status().get("print_stats", {}).get("state") in ACTIVE_STATES:
                raise ToolError("Not while printing")
            for check in self.request_checks:
                check(method, bare, body)
            if _touches_user_files(bare, query, body):
                raise ToolError("The assistant's own instructions and notes (config/ai-assistant/) cannot be "
                                "changed with api_request; use remember for notes")
            if not reason:
                raise ToolError("Give a reason; it is shown to the user")
            self._confirm(f"{method} {path}: {reason}", {"method": method, "path": path, "body": body})
            return self._act(lambda: self._http(method, path, body))
        return self._http(method, path, body)

    def _http(self, method, path, body):
        data = None
        headers = {}
        if body is not None and method != "GET":
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        key = self.mr._api_key or self.mr._read_api_key()
        if key:
            headers["X-Api-Key"] = key
        req = urllib.request.Request(self.cfg.web_url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120 if method != "GET" else 20) as resp:
                ctype = resp.headers.get("Content-Type", "")
                length = resp.headers.get("Content-Length")
                payload = resp.read(API_MAX_RESPONSE * 4 + 1)
                status = resp.status
        except urllib.error.HTTPError as e:
            ctype, payload, status = e.headers.get("Content-Type", ""), e.read(4000), e.code
            length = None
        except Exception as e:
            raise ToolError(f"Request failed: {e}")
        if ctype.startswith("image/"):
            return {"_mcp_content": [
                {"type": "image", "data": base64.b64encode(_shrink_jpeg(payload, 960)).decode(),
                 "mimeType": "image/jpeg"}]}
        text = payload.decode(errors="replace")
        if status >= 400:
            raise ToolError(f"HTTP {status} from {method} {path}: {text[:300]}")
        if len(text) > API_MAX_RESPONSE:
            text = text[:API_MAX_RESPONSE] + "\n… (truncated; narrow the query, e.g. objects/query?print_stats)"
        # the size of the whole response, also when only part of it is read
        size = int(length) if length and length.isdigit() else len(payload)
        more = "more than " if not (length and length.isdigit()) and len(payload) > API_MAX_RESPONSE * 4 else ""
        head = f"HTTP {status}, {more}{size:,} bytes"
        # the body goes back for every method: a POST such as /server/spoolman/proxy answers with data
        return f"{head}\n{text}" if text.strip() else head

    # ---- tool handlers: persistent -----------------------------------------------

    def remember(self, note):
        try:
            line = knowledge.append_note(self.cfg, note, write=False)  # validate first
            self._confirm(f"Add to your assistant notes: \"{knowledge.clean_note(note)}\"",
                          {"file": "ai-assistant/notes.md", "adds": line})
            return "Saved in notes.md: " + knowledge.append_note(self.cfg, note)
        except (ValueError, OSError) as e:
            raise ToolError(str(e))

    def emergency_stop(self, reason):
        self._confirm(f"EMERGENCY STOP (Klipper will need a firmware restart)? Reason: {reason}")
        # Confirmed once; each way is tried at once, without asking again. Some Moonraker
        # builds refuse /printer/emergency_stop over HTTP, so the socket goes first.
        failed = []
        for how, send in (("Moonraker socket", lambda: self.mr.rpc("printer.emergency_stop", timeout=3)),
                          ("HTTP", lambda: self.mr.post("/printer/emergency_stop", timeout=3)),
                          ("M112", lambda: self.mr.post("/printer/gcode/script", {"script": "M112"}, timeout=3))):
            try:
                send()
                return f"Emergency stop sent ({how})" + (f"; before that: {'; '.join(failed)}" if failed else "")
            except MoonrakerError as e:
                if "shutdown" in str(e).lower():  # Klipper stopped before it answered
                    return f"Emergency stop sent ({how}): {e}"
                failed.append(f"{how}: {e}")
        raise ToolError("Emergency stop failed: " + "; ".join(failed) + ". Use the printer's power switch.")

    # ---- registry ------------------------------------------------------------------

    def _build(self):
        ext = _str("Extruder object name: extruder, extruder1, ...")
        cams = list(self.cfg.cameras)
        camera = [Tool("get_camera_snapshot", "read", "A JPEG from the printer camera. Look before you judge a defect.",
                       {"camera": _str(f"{cams[0]} (default)" + (", " + ", ".join(cams[1:]) if cams[1:] else ""), cams)},
                       handler=self.get_camera_snapshot)] if cams else []
        return camera + [
            Tool("get_printer_status", "read",
                 "Live state: print progress/layer, temperatures, active tool, speed/flow factors, "
                 "z offset, fan, loaded filament per tool, printable objects, and changes the assistant "
                 "already made this print.", handler=self.get_printer_status),
            Tool("get_print_job", "read", "Slicer metadata of the current/last file (layer height, "
                 "filament per tool, estimated time, ...).", handler=self.get_print_job),
            Tool("list_gcode_files", "read", "Most recent G-code files.",
                 {"limit": {"type": "integer", "minimum": 1, "maximum": 100}}, handler=self.list_gcode_files),
            Tool("read_log", "read", "Tail of klippy.log or moonraker.log, optionally filtered.",
                 {"log": _str("klippy or moonraker", ["klippy", "moonraker"]),
                  "lines": {"type": "integer", "minimum": 1, "maximum": 300},
                  "contains": _str("Case-insensitive substring filter")}, handler=self.read_log),
            Tool("list_config_files", "read", "Klipper/Moonraker config files.", handler=self.list_config_files),
            Tool("read_config_file", "read", "Read a config file (paged).",
                 {"path": _str("Path under the config root, e.g. printer.cfg"),
                  "offset": {"type": "integer", "minimum": 1}, "limit": {"type": "integer", "minimum": 1}},
                 ["path"], handler=self.read_config_file),
            Tool("ask_user", "read",
                 "Ask the user a question in the chat and wait for the answer (up to 10 minutes). "
                 "Use it when you need a fact or a decision you cannot get from the tools, e.g. "
                 "which object failed, what they see, which option they prefer. Give options when "
                 "there are clear choices; the user can also type a free answer.",
                 {"question": _str("One short question"),
                  "options": {"type": "array", "items": {"type": "string"}, "maxItems": 6,
                              "description": "Suggested answers (optional)"}},
                 ["question"], handler=self.ask_user),
            Tool("list_docs", "read", "llms.txt: the index of documents you can read with read_doc, "
                 "including the installed features (llms.d/). Read it before answering how-to questions.",
                 handler=self.list_docs),
            Tool("search_docs", "read", "Keyword search (case-insensitive) in all documents; returns "
                 "path:line: text, best matches first. Then read_doc the document.",
                 {"query": _str("Keywords, e.g. 'spoolman card uid'")}, ["query"], handler=self.search_docs),
            Tool("read_doc", "read", "Read a document listed in llms.txt.",
                 {"path": _str("Relative path from llms.txt, e.g. howto/tuning.md")}, ["path"],
                 handler=self.read_doc),
            Tool("set_speed_factor", "print", "Speed override (M220).",
                 {"percent": _num("Percent", *SPEED_FACTOR)}, ["percent"], handler=self.set_speed_factor),
            Tool("set_flow_factor", "print", "Extrusion multiplier override (M221).",
                 {"percent": _num("Percent", *FLOW_FACTOR)}, ["percent"], handler=self.set_flow_factor),
            Tool("set_pressure_advance", "print", "Pressure advance of one extruder.",
                 {"extruder": ext, "advance": _num("Seconds", *PRESSURE_ADVANCE)}, ["extruder", "advance"],
                 handler=self.set_pressure_advance),
            Tool("adjust_z_offset", "print",
                 f"Babystep Z (positive = nozzle further from bed). Max ±{Z_ADJUST_STEP} mm per call, "
                 f"±{Z_ADJUST_TOTAL} mm per print.",
                 {"delta_mm": _num("Millimetres", -Z_ADJUST_STEP, Z_ADJUST_STEP)}, ["delta_mm"],
                 handler=self.adjust_z_offset),
            Tool("set_part_fan", "print", "Part cooling fan.", {"percent": _num("Percent", 0, 100)},
                 ["percent"], handler=self.set_part_fan),
            Tool("set_temperature", "print",
                 "Heater target. Outside the loaded filament's range, or 0 (off), it asks the user first.",
                 {"heater": _str("extruder, extruder1..3 or heater_bed"), "target": _num("°C", 0)},
                 ["heater", "target"], handler=self.set_temperature),
            Tool("pause_print", "print", "Pause the running print (safe; use when something looks wrong).",
                 handler=self.pause_print),
            Tool("resume_print", "confirm", "Resume a paused print.", handler=self.resume_print),
            Tool("cancel_print", "confirm", "Cancel the running print.", {"reason": _str("Why")}, ["reason"],
                 handler=self.cancel_print),
            Tool("exclude_object", "confirm", "Stop printing one object (e.g. a failed part).",
                 {"name": _str("Object name from get_printer_status")}, ["name"], handler=self.exclude_object),
            Tool("start_print", "confirm", "Start printing a G-code file.",
                 {"filename": _str("Path from list_gcode_files")}, ["filename"], handler=self.start_print),
            Tool("run_gcode", "confirm",
                 "Run any G-code or macro. Every call shows the exact script to the user and waits for "
                 "Confirm; risky commands (restart, motion during a print) add a warning. Not journaled "
                 "and not reverted at the print's end, so use the dedicated tools (set_*, pause_print, "
                 "and the others) for what they cover.",
                 {"script": _str("G-code lines"), "reason": _str("Shown to the user")}, ["script", "reason"],
                 handler=self.run_gcode),
            Tool("emergency_stop", "confirm", "M112 emergency stop. Only for real danger.",
                 {"reason": _str("Why")}, ["reason"], handler=self.emergency_stop),
            Tool("api_request", "confirm",
                 "HTTP request to this printer's web server, the same URLs the web UI uses: Moonraker "
                 "(/printer/..., /server/... incl. /server/spoolman/proxy) and what the documents list. "
                 "GET and Spoolman reads through the proxy run immediately; "
                 "other POST/DELETE wait for the user to confirm. The response body is returned. Prefer the dedicated tools for print adjustments (no confirmation needed).",
                 {"method": _str("GET, POST or DELETE", ["GET", "POST", "DELETE"]),
                  "path": _str("URL path with query, e.g. /printer/objects/query?print_stats"),
                  "body": {"type": "object", "description": "JSON body for POST"},
                  "reason": _str("Why; shown to the user for POST/DELETE"),
                  "delay_ms": {"type": "integer", "minimum": 0, "maximum": 2000,
                               "description": "Wait this long first, for data that updates in the background, "
                                              "e.g. 1000 to read spool data after SET_SPOOL_ID or a tag scan"}},
                 ["method", "path"], handler=self.api_request),
            Tool("remember", "persistent",
                 "Save one short fact or preference about this printer or its owner in the user's notes "
                 f"(max {knowledge.NOTE_MAX} characters), sent with every future message. Only when the "
                 "user asks to remember something. The user confirms the exact text.",
                 {"note": _str("One short sentence")}, ["note"], handler=self.remember),
        ]


def _spoolman_read(bare, body):
    """POST /server/spoolman/proxy that only reads Spoolman: request_method GET."""
    return bare == "/server/spoolman/proxy" and isinstance(body, dict) \
        and str(body.get("request_method", "")).upper() == "GET"


def _touches_user_files(bare, query, body):
    """Does a write mention config/ai-assistant/ (a path, a query value such as
    path=, or a move/copy body)? Decoded and case-folded like the deny list."""
    text = " ".join([bare, urllib.parse.unquote(query)]
                    + ([urllib.parse.unquote(json.dumps(body, default=str))] if body is not None else []))
    return USER_FILES_DIR in text.lower().replace("\\", "/")


def _error(message):
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _run(cmd):
    try:
        return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise ToolError(f"{os.path.basename(cmd[0])} failed: {e}")


def _tail(path, lines):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        block = min(size, max(8192, lines * 200))
        f.seek(size - block)
        data = f.read().decode(errors="replace").splitlines()
    return data[-lines:]


def _shrink_jpeg(data, width):
    try:
        from io import BytesIO
        from PIL import Image
    except ImportError:
        return data
    try:
        img = Image.open(BytesIO(data))
        if img.width <= width:
            return data
        img = img.convert("RGB")
        img.thumbnail((width, width * img.height // img.width))
        out = BytesIO()
        img.save(out, "JPEG", quality=80)
        return out.getvalue()
    except Exception:
        return data
