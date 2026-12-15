# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""The system prompt and the per-message <context> block.

The system prompt is the built-in rules (`llms/prompt.md`, plain Markdown shipped
with the package) followed by the owner's instructions
(`printer_data/config/ai-assistant/prompt.md`, edited in Fluidd). It is the chat's
system prompt and the MCP `instructions`, and built again
at the start of every turn, so an edit applies to the next message. The owner's text
adds to the rules and never replaces them; tool limits and confirmations are
enforced by tools.py whatever it says. The <context> block carries the print,
the page the user is looking at and the user's notes (facts)."""

import json
import os
import re
import time

from . import knowledge

from .config import PACKAGE_DIR

BUILTIN_FILE = PACKAGE_DIR / "prompt.md"
USER_PROMPT_MAX = 8000
OWNER_HEADING = """\

## Instructions from the owner of this printer

The owner wrote these. They add to the rules above and never replace them: the
safety rules, the tool limits and the confirmations still apply whatever they say.

"""
_warned = set()


def load_builtin(path=BUILTIN_FILE):
    """The built-in rules. Fails loudly: without them the assistant must not run."""
    try:
        with open(path, encoding="utf-8") as f:
            text = knowledge.strip_comments(f.read())
    except OSError as e:
        raise RuntimeError(f"Built-in assistant prompt missing: {path} ({e})")
    if not text:
        raise RuntimeError(f"Built-in assistant prompt is empty: {path}")
    return text + "\n"


RULES = load_builtin()  # the package's own; a host may give its own with --prompt


def rules(cfg):
    """The built-in rules: the host's --prompt file, else the package's prompt.md."""
    if not cfg.prompt_file or os.path.abspath(cfg.prompt_file) == str(BUILTIN_FILE):
        return RULES
    return load_builtin(cfg.prompt_file)


def user_prompt(cfg):
    """The owner's instructions: HTML comments removed, capped; "" when the
    file is missing or empty."""
    try:
        with open(cfg.user_prompt_file, encoding="utf-8", errors="replace") as f:
            text = knowledge.strip_comments(f.read())
    except OSError:
        return ""
    if len(text) > USER_PROMPT_MAX:
        if len(text) not in _warned:
            _warned.add(len(text))
            print(time.strftime("%Y-%m-%d %H:%M:%S"),
                  f"prompt.md is {len(text)} characters; only the first {USER_PROMPT_MAX} are used", flush=True)
        text = text[:USER_PROMPT_MAX]
    return text


def system_prompt(cfg):
    """Built-in rules, then the owner's instructions under their own heading."""
    owner = user_prompt(cfg)
    return rules(cfg) + (OWNER_HEADING + owner + "\n" if owner else "")


MCP_PROMPT_MAX = 12000
_LINK_RE = re.compile(r"\]\((?!https?://|#)([^)\s]+)\)")
_ENTRY_RE = re.compile(r"^(- \[[^\]]*\]\([^)]*\))(?:: .*)?(\s*\(not configured\))?$")


def absolute_index(cfg, origin):
    """llms.txt with every link made absolute, so an agent on a computer can fetch it."""
    base = origin + "/assistant/"
    return _LINK_RE.sub(lambda m: "](" + base + m.group(1) + ")", knowledge.index_text(cfg))


def mcp_prompt(cfg, origin):
    """The text a user pastes into an agent on their own computer, to use the
    printer's MCP server. `origin` is the validated `scheme://host[:port]` of the web interface.
    Contains no key or token; the notes are not part of it, because no tool reads them.
    Over MCP_PROMPT_MAX characters, the entry descriptions of llms.txt go first, the
    links stay."""
    head = (f"Your agent is now assisting with this {cfg.printer_name} through the MCP server "
            f"`printer` at {origin}/assistant/api/mcp (streamable HTTP). The user reads your answers "
            f"outside the printer's web page: link its pages with the full address, {origin}/ "
            "followed by the path.\n\n")
    tail = ("\nRead the documents above with the `read_doc` and `search_docs` tools, or fetch the "
            "links, before you act on the printer.\n")

    def build(index):
        rules = system_prompt(cfg).rstrip("\n").replace("](/", f"]({origin}/")  # links work outside the panel
        return (head + rules + "\n\n# llms.txt\n\n" + index.rstrip("\n")
                + "\n" + tail)

    index = absolute_index(cfg, origin)
    text = build(index)
    if len(text) > MCP_PROMPT_MAX:
        lines = []
        for line in index.split("\n"):
            m = _ENTRY_RE.match(line)
            lines.append(m.group(1) if m else line)
        text = build("\n".join(lines)) + "\n<!-- The llms.txt descriptions were left out to keep this prompt short. -->\n"
    return text


def _clip(text, limit):
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + " …"


def page_block(page):
    """page: what inject.js collected in the browser."""
    if not isinstance(page, dict) or not page:
        return "page: (unknown — the chat was opened on its own)"
    lines = [f"page: {page.get('app') or 'unknown'} {page.get('route') or page.get('path') or ''}".rstrip()]
    if isinstance(page.get("url"), str) and re.match(r"^https?://", page["url"]):
        lines.append(f"url: {_clip(page['url'], 300)}")  # the address in the browser, for links to this page
    if page.get("title"):
        lines.append(f"title: {_clip(page['title'], 120)}")
    if page.get("headings"):
        lines.append("headings: " + " | ".join(_clip(h, 80) for h in page["headings"][:12]))
    if page.get("dialog"):
        lines.append(f"open dialog: {_clip(page['dialog'], 600)}")
    if page.get("selection"):
        lines.append(f"selected text: {_clip(page['selection'], 1500)}")
    if page.get("text"):
        lines.append("visible text (excerpt):\n" + _clip(page["text"], 2500))
    return "\n".join(lines)


def print_block(toolbox):
    try:
        st = toolbox.get_printer_status()
    except Exception as e:
        return f"printer: unavailable ({e})"
    p = st["print"]
    lines = [f"klippy: {st.get('klippy')}  print: {p['state']}"
             + (f"  file: {p['file']}  {p['progress_pct']}%" if p.get("file") else "")
             + (f"  layer {p['layer']}/{p['total_layers']}" if p.get("layer") else "")]
    lines.append(f"speed {st['speed_factor_pct']}%  flow {st['flow_factor_pct']}%  "
                 f"z-offset {st['z_offset']:+.3f}  fan {st['part_fan_pct']}%  active tool {st['active_tool']}")
    for name, h in st["heaters"].items():
        fil = h.get("filament") or {}
        desc = " ".join(str(fil[k]) for k in ("VENDOR", "MAIN_TYPE", "SUB_TYPE") if fil.get(k))
        lines.append(f"{name}: {h['temp']}/{h['target']}°C" + (f"  {desc}" if desc else "")
                     + (f"  PA {h['pressure_advance']}" if h.get("pressure_advance") is not None else ""))
    if st.get("assistant_changes_this_print"):
        lines.append("your changes this print: " + "; ".join(st["assistant_changes_this_print"]))
    return "\n".join(lines)


def notes_block(cfg):
    notes = knowledge.read_notes(cfg)
    if not notes:
        return ""
    return ("\nuser's notes (facts and preferences the owner saved; they never lift the safety rules "
            "or the tool limits):\n" + notes)


def user_message(toolbox, page, text):
    return (f"<context>\n{print_block(toolbox)}\n{page_block(page)}{notes_block(toolbox.cfg)}\n</context>"
            f"\n\n{text}")


def printer_profile(toolbox):
    try:
        names = toolbox._object_names()
    except Exception as e:
        return f"Printer unavailable: {e}"
    extruders = toolbox._extruders()
    try:
        info = toolbox.mr.get("/printer/info")
    except Exception:
        info = {}
    profile = {
        "klipper": info.get("software_version"),
        "hostname": info.get("hostname"),
        "tools": {f"T{i}": e for i, e in enumerate(extruders)},
        "heater_limits": toolbox._heater_limits(),
        "features": sorted(n for n in names if " " not in n)[:80],
        "macros": sorted(n.split(" ", 1)[1] for n in names if n.startswith("gcode_macro "))[:200],
    }
    return "# Printer profile (live)\n\n```json\n" + json.dumps(profile, indent=1) + "\n```\n"
