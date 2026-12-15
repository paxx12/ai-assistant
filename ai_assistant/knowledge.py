# SPDX-License-Identifier: CC-BY-NC-ND-4.0
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""What the assistant knows besides the live printer, stdlib only.

* llms.txt (--docs): the index of the host's documents.
* <feature>.md (--docs-d): drop-ins, one per feature the host installed, with a
  front matter of `title:`, `summary:` and an optional `requires:`. They are
  listed in a generated "Features" section of the index.
* the user's notes (notes.md): facts and preferences, sent with every message.
* search_docs: keyword search over all of the above.

`requires:` is a condition the host's plugin evaluates (see plugins.py,
`doc_requires`); a feature that does not meet it is listed as "not configured".
Without a plugin that evaluates it, every feature counts as configured.
"""

import datetime
import os
import re
from pathlib import Path

DOC_SUFFIXES = (".md", ".txt")
NOTES_CAP = 4000
NOTE_MAX = 300
SEARCH_MAX_RESULTS = 20
SEARCH_MAX_CHARS = 6000
SEARCH_LINE_MAX = 200
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
# First-start content of the user's files, shipped as plain Markdown
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def template(name):
    try:
        return (TEMPLATES_DIR / name).read_text()
    except OSError:
        return ""



def strip_comments(text):
    return COMMENT_RE.sub("", text or "").strip()


def _one_line(value, limit):
    return re.sub(r"\s+", " ", str(value)).strip()[:limit]


def parse_dropin(text, fallback_title=""):
    """Front matter and body of a drop-in. Never raises: a missing or broken
    front matter gives the first heading (or the file name) as title."""
    meta = {}
    body = text or ""
    lines = body.lstrip("﻿").splitlines()
    if lines and lines[0].strip() == "---":
        for i, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                body = "\n".join(lines[i + 1:])
                break
            key, sep, value = line.partition(":")
            if sep and re.fullmatch(r"[A-Za-z_]+", key.strip()):
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                meta[key.strip().lower()] = value
    title = _one_line(meta.get("title", ""), 80)
    if not title:
        m = re.search(r"^#\s+(.+)$", body, re.M)
        title = _one_line(m.group(1), 80) if m else fallback_title
    return {"title": title or fallback_title, "summary": _one_line(meta.get("summary", ""), 200),
            "requires": _one_line(meta.get("requires", ""), 120), "body": body}


def requirement_met(cfg, expr):
    """The host's plugin decides (cfg.doc_requires); without one, every feature applies."""
    if not (expr or "").strip() or not cfg.doc_requires:
        return True
    try:
        return bool(cfg.doc_requires(expr.strip()))
    except Exception:
        return True  # a broken rule does not hide the feature


def dropins(cfg):
    """[{file, title, summary, requires, configured}], sorted by title."""
    out = []
    try:
        files = sorted(Path(cfg.llms_d_dir).glob("*.md"))
    except OSError:
        return out
    for path in files:
        try:
            meta = parse_dropin(path.read_text(errors="replace"), path.stem)
        except OSError:
            continue
        out.append({"file": path.name, "title": meta["title"], "summary": meta["summary"],
                    "requires": meta["requires"], "configured": requirement_met(cfg, meta["requires"])})
    return sorted(out, key=lambda d: d["title"].lower())


def index_text(cfg):
    """llms.txt plus the generated Features section."""
    try:
        text = Path(cfg.llms_dir, "llms.txt").read_text()
    except FileNotFoundError:
        text = "# Printer AI Assistant\n"
    items = dropins(cfg)
    if not items:
        return text
    lines = ["", "## Features",
             "Installed features of this printer; read one with read_doc before configuring or debugging it."]
    for d in items:
        line = f"- [{d['title']}](llms.d/{d['file']})"
        line += f": {d['summary']}" if d["summary"] else ""
        if not d["configured"]:
            line += " (not configured)"
        lines.append(line)
    # before "## Optional", which is last by llms.txt convention
    head, sep, tail = text.partition("\n## Optional")
    return head.rstrip("\n") + "\n" + "\n".join(lines) + "\n" + (("\n## Optional" + tail) if sep else "")


RESOURCE_INDEX = "printer://llms.txt"
RESOURCE_PREFIX = "printer://docs/"


def resource_list(cfg):
    """MCP resources: the llms.txt index and every document read_doc can read."""
    out = [{"uri": RESOURCE_INDEX, "name": "llms.txt", "title": "Printer assistant index",
            "description": "What this printer's assistant can read", "mimeType": "text/markdown"}]
    out += [{"uri": RESOURCE_PREFIX + "printer.md", "name": "printer.md", "title": "Printer profile (live)",
             "mimeType": "text/markdown"},
            {"uri": RESOURCE_PREFIX + "print.md", "name": "print.md", "title": "Current print (live)",
             "mimeType": "text/markdown"}]
    for base, prefix in ((Path(cfg.llms_dir), ""), (Path(cfg.llms_d_dir), "llms.d/")):
        try:
            files = sorted(base.rglob("*.md"))
        except OSError:
            continue
        for path in files:
            rel = prefix + path.relative_to(base).as_posix()
            out.append({"uri": RESOURCE_PREFIX + rel, "name": rel, "mimeType": "text/markdown"})
    return out


def normalize_doc_path(path):
    """read_doc accepts the path as llms.txt printed it (howto/tuning.md) and as
    the URL the web serves it at (/assistant/llms/howto/tuning.md)."""
    path = path.strip().lstrip("/")
    if path.startswith("assistant/"):
        path = path[len("assistant/"):]
    if path.startswith("api/doc/"):
        path = path[len("api/doc/"):]
    if path.startswith("llms/"):
        path = path[len("llms/"):]
    return path


def resolve_doc(cfg, path):
    """(target, base, prefix) for read_doc; target is None outside the document
    directories. llms.d/ lives next to llms/, not inside it."""
    path = normalize_doc_path(path)
    base, prefix = Path(cfg.llms_dir).resolve(), ""
    if path == "llms.d" or path.startswith("llms.d/"):
        base, prefix, path = Path(cfg.llms_d_dir).resolve(), "llms.d/", path[len("llms.d"):].lstrip("/")
    target = (base / path).resolve()
    if target != base and base not in target.parents:
        return None, base, prefix
    return target, base, prefix


STOPWORDS = {"the", "to", "of", "a", "an", "is", "it", "in", "on", "do", "how", "can", "my", "me",
             "and", "or", "for", "i", "you", "this", "that", "with", "what", "does"}
SEARCH_SECTIONS = 4
SEARCH_SECTION_LINES = 4


def _sections(text):
    """[(heading, [lines])]; text before the first heading has the heading ""."""
    out, head, lines = [], "", []
    for line in text.splitlines():
        if re.match(r"#{1,6}\s", line):
            out.append((head, lines))
            head, lines = line.lstrip("# ").strip(), []
        else:
            lines.append(line)
    out.append((head, lines))
    return [(h, l) for h, l in out if h or any(x.strip() for x in l)]


def search(cfg, query):
    """Keyword search that returns sections, not lines: for every document section with a
    match, its document, path and heading and the 2-4 lines that match best, ranked by how
    many of the words it has (heading and document title count more), one entry per section,
    so one call is usually enough."""
    words = sorted({w for w in re.findall(r"\w+", (query or "").lower()[:200])
                    if len(w) > 1 and w not in STOPWORDS})
    if not words:
        return "Give one or more keywords."
    hits = []
    roots = [(Path(cfg.llms_dir), ""), (Path(cfg.llms_d_dir), "llms.d/")]
    for root, prefix in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if path.suffix not in DOC_SUFFIXES or not path.is_file():
                continue
            try:
                text = path.read_text(errors="replace")
            except OSError:
                continue
            rel = prefix + path.relative_to(root).as_posix()
            meta = parse_dropin(text, path.stem)
            doc_low = (meta["title"] + " " + meta["summary"]).lower()
            doc_words = sum(1 for w in words if w in doc_low)
            for head, lines in _sections(meta["body"]):
                head_low = head.lower()
                scored = []
                for line in lines:
                    low = line.lower()
                    n = sum(1 for w in words if w in low)
                    if n:
                        scored.append((-n, len(scored), line.strip()))
                found = {w for w in words if any(w in l.lower() for l in lines) or w in head_low}
                if not found:
                    continue
                score = 10 * len(found) + 6 * sum(1 for w in words if w in head_low) + 3 * doc_words \
                    + min(len(scored), 5)
                scored.sort()
                picked = sorted(scored[:SEARCH_SECTION_LINES], key=lambda t: t[1])
                hits.append((-score, rel, head, meta["title"], [l[:SEARCH_LINE_MAX] for _, _, l in picked]))
    if not hits:
        return "No matches. Try other keywords, or list_docs."
    hits.sort(key=lambda h: (h[0], h[1], h[2]))
    out, size = [], 0
    for neg, rel, head, title, lines in hits[:SEARCH_SECTIONS]:
        entry = f"## {title}: {head or 'intro'}  [read_doc {rel}]\n" + "\n".join(lines)
        if size + len(entry) > SEARCH_MAX_CHARS and out:
            break
        out.append(entry)
        size += len(entry) + 2
    more = len(hits) - len(out)
    return "\n\n".join(out) + (f"\n\n… {more} more matching sections; narrow the query" if more > 0 else "")


# ---- user notes ---------------------------------------------------------------

QUESTIONS_MAX = 8  # buttons above the input
QUESTION_LEN = 200


def read_questions(cfg):
    """The owner's predefined questions (questions.md): one per line, a list marker
    ("- ", "* ", "1. ") is dropped. Empty: the panel shows its own."""
    try:
        text = strip_comments(open(cfg.questions_file, encoding="utf-8").read())
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        q = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", line).strip()
        if q and q not in out:
            out.append(q[:QUESTION_LEN])
    return out[:QUESTIONS_MAX]


def ensure_user_files(cfg):
    """Create the config directory and the notes file (best effort)."""
    for path, name in ((cfg.notes_file, "notes.md"), (cfg.user_prompt_file, "prompt.md")):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if not os.path.exists(path):
                with open(path, "w") as f:
                    f.write(template(name))
        except OSError:
            pass


def read_notes(cfg):
    """The notes to send: comments stripped, capped."""
    try:
        text = strip_comments(Path(cfg.notes_file).read_text(errors="replace"))
    except OSError:
        return ""
    return text if len(text) <= NOTES_CAP else text[:NOTES_CAP] + " …"


def clean_note(note):
    note = re.sub(r"<!--|-->", "", str(note or ""))
    note = re.sub(r"\s+", " ", note).strip().lstrip("-*• ").strip()
    return note


def append_note(cfg, note, write=True):
    """Appends `- YYYY-MM-DD: note`; returns the line, raises ValueError.
    write=False only validates."""
    note = clean_note(note)
    if not note:
        raise ValueError("The note is empty")
    if len(note) > NOTE_MAX:
        raise ValueError(f"The note is too long ({len(note)} > {NOTE_MAX} characters); shorten it")
    line = f"- {datetime.date.today().isoformat()}: {note}\n"
    try:
        existing = Path(cfg.notes_file).read_text(errors="replace")
    except FileNotFoundError:
        existing = template("notes.md")
    except OSError as e:
        raise ValueError(f"Cannot read the notes file: {e}")
    if existing and not existing.endswith("\n"):
        existing += "\n"
    if len(strip_comments(existing)) + len(line) > NOTES_CAP:
        raise ValueError(f"The notes file would exceed {NOTES_CAP} characters. Tell the user to tidy "
                         "notes.md in the config editor; do not retry.")
    if write:
        os.makedirs(os.path.dirname(cfg.notes_file), exist_ok=True)
        with open(cfg.notes_file, "w") as f:
            f.write(existing + line)
    return line.strip()
