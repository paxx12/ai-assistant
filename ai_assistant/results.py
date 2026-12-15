# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""Tool results as the panel shows them: text, images, and the call's input."""

import json


TOOL_TEXT_MAX = 4000  # of a tool's input and output kept for the panel


def _content(result):
    """MCP content of a tool result, inside a `{"status", "value"}` wrapper or not."""
    if isinstance(result, dict) and "status" in result and ("value" in result or "error" in result):
        result = result.get("value") if result.get("value") is not None else result.get("error")
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        result = result["content"]
    return result


def result_images(result):
    """[(mime type, base64 data)] of the images in a tool result, for the panel."""
    content = _content(result)
    return [(c.get("mimeType") or "image/jpeg", c["data"]) for c in content if isinstance(c, dict)
            and c.get("type") == "image" and isinstance(c.get("data"), str)] if isinstance(content, list) else []


def result_text(result):
    """The text of a tool result, as the panel shows it: MCP content, a
    `{"status", "value"}` wrapper, or a plain error."""
    result = _content(result)
    if isinstance(result, list):
        parts = []
        for c in result:
            if isinstance(c, dict) and c.get("type") == "image":
                parts.append("(image)")
            elif isinstance(c, dict) and isinstance(c.get("text"), str):
                parts.append(c["text"])
            elif isinstance(c, dict) and isinstance((c.get("resource") or {}).get("text"), str):
                parts.append(c["resource"]["text"])
        text = "\n".join(parts)
    elif isinstance(result, str):
        text = result
    else:
        text = json.dumps(result, ensure_ascii=False) if result is not None else ""
    return clip(text)


def clip(text, limit=TOOL_TEXT_MAX):
    text = text or ""
    return text if len(text) <= limit else text[:limit] + f"\n… ({len(text) - limit:,} more characters)"


def input_text(value):
    """A tool call's arguments as indented JSON."""
    if isinstance(value, str):
        try:
            value = json.loads(value or "{}")
        except ValueError:
            return clip(value)
    return clip(json.dumps(value, ensure_ascii=False, indent=1)) if value not in (None, {}) else ""
