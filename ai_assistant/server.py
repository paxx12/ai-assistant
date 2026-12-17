# SPDX-License-Identifier: CC-BY-NC-ND-4.0
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""The daemon: chat API + event stream for the Ask AI panel, the MCP endpoint
the agent's tools go through, confirmations, and the print-end revert.

Listens on 127.0.0.1 by default; the host's web server publishes /assistant/api/
behind the web interface's login (for example nginx auth_request against Moonraker).

  GET  /api/status                 model API, sign-in, busy, memory
  GET  /api/events?since=N         server-sent events (chat deltas, tools, confirmations)
  GET  /api/session/<id>           stored conversation
  GET  /api/image/<name>            a tool's image (camera snapshot) shown in the chat
  POST /api/chat                   {session, message, page, interrupt?} -> starts or queues a turn
  POST /api/unqueue, /api/promote  {id} -> drop a queued message / run it now (interrupts)
  POST /api/queue/send             {session} -> stop the answer, send the chat's queued messages as one
  POST /api/answer                 {id, text} -> reply to the agent's ask_user question
  POST /api/cancel                 stops the running turn (queued messages continue)
  POST /api/confirm                {id, approve}
  GET  /api/chats                  the stored chats (at most --max-chats), last accessed first: id, title,
                                   updated, accessed, busy, queued
  POST /api/chat/delete, /api/reset  {id}|{session} -> delete a chat that is idle (409 while it answers or has queued messages)
  POST /api/chat/clear              {id}|{session} -> clear an idle chat but keep its slot
  GET  /api/user-files             {prompt, notes, questions}: the owner's files ({text, max})
  POST /api/user-files             {prompt?, notes?, questions?} -> save them (the model's tools cannot)
  POST /api/wipe                   delete chats, images, notes and the provider (Ask AI stays on)
  POST /api/chat/rename             {id, title} -> name a chat ("" for its first message)
  POST /api/chat/compact            {id}|{session} -> replace an idle chat's model history with a summary
  POST /api/web/claim              {turn} -> {driver}: take over a turn (a reloaded tab); 409 while
                                   another tab drives it
  POST /api/web/next               {turn, driver} -> {action: llm|tool (id)|wait|end}
  POST /api/web/release            {turn, driver}: the tab is closing; another may claim at once
  POST /api/web/result             {turn, driver, id, text, error} -> what a page tool (page_read, page_click) gave
  POST /api/web/llm                {turn, driver} -> one model call of an answer: the text streams on
                                   the events, the answer is {tool_calls, done}
  POST /api/web/tool               {turn, driver, id} -> run one tool call the model asked for
  POST /api/web/end                {turn, driver, error?} -> save the answer and end the turn
  POST /api/mcp                    MCP (streamable HTTP, JSON responses) for agents on a PC
  GET  /api/setup, /api/setup/models   provider, model and whether a key is set (never the key)
  POST /api/setup/{provider,key,model,images,disconnect,openrouter/start,openrouter/exchange}
  GET  /api/mcp-prompt?origin=URL  {prompt}: text for an agent on a PC; /api/mcp-prompt.md is the same as Markdown
  GET  /api/printer.mcpb?origin=URL  the Claude Desktop extension (no token inside)
  POST /api/mcp-token              {token}: Moonraker's API key, shown on request in the client tabs
  GET  /api/doc/printer.md, /api/doc/print.md   the live documents of llms.txt

Every POST except /mcp must be application/json and, when the browser sends an
Origin, from the page's own host: a page on another site cannot drive the printer.
"""

import base64
import itertools
import json
import os
import queue
import re
import secrets
import shutil
import signal
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__, config, knowledge, mcpb, prompt, providers, results
from .moonraker import Moonraker, MoonrakerError
from .tools import ACTIVE_STATES, Journal, ToolError, Toolbox

SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
HOST_RE = re.compile(r"^(?:[a-z0-9]([a-z0-9.-]*[a-z0-9])?|\[[0-9a-f:]+\])(:[0-9]{1,5})?$")
MCP_PROTOCOL = "2025-06-18"
PROMPT_NAME = "printer_assistant"
MAX_MESSAGE = 8000
# The printer keeps at most this many conversations, shared by every browser.
# Messages are still answered one at a time. MCP clients on a PC are not chats.
# The chat: the panel runs the agent loop step by step, so an answer stops when its
# tab goes away. A turn with no step for this long is ended, so it does not block others.
WEB_IDLE = 90
# The tab that drives a turn holds it while it sends steps. A reloaded or another tab may
# take over (claim) once the driver released it or sent nothing for this long.
WEB_LEASE = 15
WEB_MAX_STEPS = 25
WEB_HISTORY = 40  # model messages kept between turns
# Tools the browser runs on the page around the panel (the chat only: an agent on a
# computer has no page). The daemon asks for the confirmation, the panel acts.
BROWSER_TOOLS = (
    {"name": "page_read", "tier": "read",
     "description": "The page the user has open in the web interface (Fluidd, Mainsail, Firmware Config, ...): "
                    "its title, open dialogs and a numbered list of the buttons, links, tabs and fields on it, "
                    "with their state. Use the numbers with page_click. Only in the chat.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "page_click", "tier": "confirm",
     "description": "Click a button, link, tab or field of the page the user has open, by its number from "
                    "page_read. The user confirms each click unless they allowed clicks for this chat. Returns "
                    "the page after the click (numbers change: use the new ones). Prefer the printer tools; use "
                    "the page when the user asks to work the web interface or no tool fits.",
     "inputSchema": {"type": "object", "properties": {
         "ref": {"type": "integer", "description": "The element's number from page_read"},
         "label": {"type": "string", "description": "Its label from page_read, shown to the user"},
         "reason": {"type": "string", "description": "Why; shown to the user"}},
         "required": ["ref", "label", "reason"], "additionalProperties": False}},
)
BROWSER_NAMES = {t["name"] for t in BROWSER_TOOLS}
TITLE_MAX = 60  # characters of a chat's name
IMAGES_KEEP = 40  # camera snapshots kept for the chats
IMAGE_RE = re.compile(r"^[0-9a-f]{16}\.(jpg|png)$")
RESTARTED = "Stopped: the assistant restarted (a service restart or an update)."
INSTANCE = secrets.token_hex(6)  # changes when the assistant restarts; the panel watches it
COMPACT_MIN = 4  # model messages a chat needs before Compact is offered
COMPACT_PROMPT = (
    "You summarise a conversation between a user and an assistant that works on their 3D printer "
    "(Klipper, Moonraker). The summary replaces the conversation as the assistant's memory. "
    "Keep: what the user wants, decisions and settings they chose, facts found with tools (ids, values, "
    "file names, paths), changes made to the printer, and open questions. Drop greetings and repeated "
    "tool output. Plain text with short bullet points, at most 400 words.")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def mem_available_mb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


class ChatLimit(Exception):
    def __init__(self, chats):
        super().__init__("chat limit")
        self.chats = chats


class TurnGone(Exception):
    pass


class DriverLost(Exception):
    pass


class ChatBusy(Exception):
    pass


class EventBus:
    def __init__(self):
        self.lock = threading.Lock()
        self.seq = itertools.count(1)
        self.history = deque(maxlen=400)
        self.subscribers = set()
        self.last = 0

    def publish(self, event):
        with self.lock:
            event = dict(event, seq=next(self.seq), time=time.time())
            self.last = event["seq"]
            self.history.append(event)
            for q in list(self.subscribers):
                q.put(event)
        return event

    def subscribe(self, since=0):
        q = queue.Queue()
        with self.lock:
            backlog = [e for e in self.history if e["seq"] > since]
            self.subscribers.add(q)
        return q, backlog

    def unsubscribe(self, q):
        with self.lock:
            self.subscribers.discard(q)


class Assistant:
    def __init__(self, cfg):
        self.cfg = cfg
        self.bus = EventBus()
        self.mr = Moonraker(cfg.moonraker_url, cfg.moonraker_db, socket_path=cfg.moonraker_socket)
        self.journal = Journal(cfg.journal_file)
        self.providers = providers.ProviderStore(cfg.provider_file)
        providers.identify(__version__, cfg.printer_name)
        self.signin = providers.OpenRouterSignIn(self.providers, self.cfg.printer_name)
        self._last = threading.local()
        self.toolbox = Toolbox(cfg, self.mr, self.journal, self.confirm, self.ask, self.report)
        self.confirmations = {}
        self.allowed = {}  # session -> kinds of action the user allowed for that chat
        self.questions = {}
        self.queue = deque()  # messages sent while a turn runs: {"id", "session", "message", "page", "time"}
        self.turn_lock = threading.Lock()
        self.chat_lock = threading.Lock()  # held while a chat is admitted or deleted
        self.starting = None  # session of a queued message being started
        self.turn = None  # the answer running now; see _start_web_turn
        for d in (cfg.state_dir, cfg.sessions_dir):
            os.makedirs(d, exist_ok=True)
        os.chmod(cfg.state_dir, 0o700)
        knowledge.ensure_user_files(cfg)

    # ---- confirmations ------------------------------------------------------

    def confirm(self, summary, details):
        session = self.turn["session"] if self.turn else None
        kind = (details or {}).get("allow")
        if kind and kind in self.allowed.get(session, ()):
            return True  # the user allowed this kind for the chat (Allow in this chat)
        cid = secrets.token_hex(8)
        ev = threading.Event()
        public = {"type": "confirm", "id": cid, "session": session, "summary": summary,
                  "details": details, "expires": time.time() + self.cfg.confirm_timeout}
        entry = {"event": ev, "approved": False, "public": public}
        card = self._card({"type": "confirm", "id": cid, "summary": summary, "details": details, "approved": None})
        self.confirmations[cid] = entry
        self._last.cid = cid  # report() shows the outcome on this card (same thread)
        self._last.session = session
        self.bus.publish(public)
        ev.wait(self.cfg.confirm_timeout)
        self.confirmations.pop(cid, None)
        if card is not None:
            card["approved"] = entry["approved"]
        self.bus.publish({"type": "confirm_done", "id": cid, "session": session,
                          "approved": entry["approved"]})
        return entry["approved"]

    def report(self, ok, text):
        """The outcome of the action the user just confirmed, shown on its card."""
        cid = getattr(self._last, "cid", None)
        if cid:
            card = next((c for c in (self.turn or {}).get("cards", []) if c.get("id") == cid), None)
            if card is not None:
                card["ok"], card["result"] = bool(ok), str(text)[:400]
            self.bus.publish({"type": "confirm_result", "id": cid, "session": getattr(self._last, "session", None),
                              "ok": bool(ok), "text": str(text)[:400]})

    def ask(self, question, options):
        """ask_user: show a question in the panel, wait for the reply."""
        qid = secrets.token_hex(8)
        ev = threading.Event()
        session = self.turn["session"] if self.turn else None
        public = {"type": "question", "id": qid, "session": session, "question": question,
                  "options": options or [], "expires": time.time() + self.cfg.ask_timeout}
        entry = {"event": ev, "answer": None, "public": public}
        card = self._card({"type": "question", "id": qid, "question": question, "answer": None})
        self.questions[qid] = entry
        self.bus.publish(public)
        ev.wait(self.cfg.ask_timeout)
        self.questions.pop(qid, None)
        if card is not None:
            card["answer"] = entry["answer"]
        self.bus.publish({"type": "question_done", "id": qid, "session": session, "answer": entry["answer"]})
        return entry["answer"]

    def _card(self, card):
        """Kept with the answer, at the point of its text where it was asked, so a saved
        chat shows it there (`at`: characters of the answer before it)."""
        turn = self.turn
        if not turn or not isinstance(turn.get("reply"), dict):
            return None
        card["at"] = len(turn["reply"]["text"])
        turn.setdefault("cards", []).append(card)
        return card

    def reply(self, qid, text):
        entry = self.questions.get(qid)
        if not entry:
            return False
        entry["answer"] = text
        entry["event"].set()
        return True

    def answer(self, cid, approve, allow=False):
        """allow: also approve this kind of action (the card's `allow`) for the rest of
        the chat, until it is cleared or deleted or the assistant restarts."""
        entry = self.confirmations.get(cid)
        if not entry:
            return False
        kind = (entry["public"].get("details") or {}).get("allow")
        if approve and allow and kind and entry["public"].get("session"):
            self.allowed.setdefault(entry["public"]["session"], set()).add(kind)
        entry["approved"] = bool(approve)
        entry["event"].set()
        return True

    # ---- sessions -----------------------------------------------------------

    def _session_path(self, sid):
        return os.path.join(self.cfg.sessions_dir, sid + ".json")

    def load_session(self, sid):
        try:
            with open(self._session_path(sid)) as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return {"id": sid, "messages": []}

    def save_session(self, data):
        data["messages"] = data["messages"][-60:]
        tmp = self._session_path(data["id"]) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self._session_path(data["id"]))

    # ---- chats: at most cfg.max_chats --------------------------------------------------

    def _chat_ids(self):
        """Every chat that exists or is about to: stored, answering, being started or
        queued. A queued first message counts before its chat is saved."""
        ids = set()
        try:
            for name in os.listdir(self.cfg.sessions_dir):
                if name.endswith(".json") and SESSION_RE.match(name[:-5]):
                    ids.add(name[:-5])
        except OSError:
            pass
        with self.turn_lock:
            if self.turn:
                ids.add(self.turn["session"])
            if self.starting:
                ids.add(self.starting)
            ids.update(q["session"] for q in self.queue)
        return ids

    # When a chat was last opened or written to: a marker file beside it, so opening a
    # chat does not rewrite it.
    def touch_chat(self, sid):
        if not os.path.exists(self._session_path(sid)):
            return
        try:
            with open(os.path.join(self.cfg.sessions_dir, sid + ".seen"), "a"):
                pass
            os.utime(os.path.join(self.cfg.sessions_dir, sid + ".seen"))
        except OSError:
            pass

    def chat_accessed(self, sid, updated):
        try:
            return max(updated, os.stat(os.path.join(self.cfg.sessions_dir, sid + ".seen")).st_mtime)
        except OSError:
            return updated

    def list_chats(self):
        with self.turn_lock:
            busy = self.turn["session"] if self.turn else None
            queued = {}
            for q in self.queue:
                queued[q["session"]] = queued.get(q["session"], 0) + 1
            first_queued = {q["session"]: q for q in reversed(self.queue)}
        out = []
        for sid in self._chat_ids():
            data, updated = None, 0
            try:
                updated = os.stat(self._session_path(sid)).st_mtime
                data = self.load_session(sid)
            except OSError:
                pass
            first = next((m.get("text") for m in (data or {}).get("messages", []) if m.get("role") == "user"), None)
            if first is None and sid in first_queued:
                first, updated = first_queued[sid]["message"], first_queued[sid]["time"]
            out.append({"id": sid, "title": self.chat_title(sid) or " ".join((first or "").split())[:60],
                        "named": bool(self.chat_title(sid)), "updated": updated,
                        "accessed": self.chat_accessed(sid, updated),
                        "busy": sid == busy or sid == self.starting, "queued": queued.get(sid, 0),
                        "compact": len((data or {}).get("llm") or []) >= COMPACT_MIN})
        return sorted(out, key=lambda c: -c["accessed"])

    def submit_chat(self, sid, message, page, interrupt=False):
        """submit(), but a message for a new chat is refused when cfg.max_chats exist.
        Admission and enqueue happen under one lock, so two first messages at the
        same time cannot make a third chat."""
        with self.chat_lock:
            ids = self._chat_ids()
            if sid not in ids and len(ids) >= self.cfg.max_chats:
                raise ChatLimit(self.list_chats())
            result = self.submit(sid, message, page, interrupt)
        self.touch_chat(sid)  # written to: first in the list
        return result

    def delete_chat(self, sid):
        """Remove a chat that is not answering and has no queued messages. Returns False
        if there was nothing to delete."""
        with self.chat_lock:
            with self.turn_lock:
                if (self.turn and self.turn["session"] == sid) or self.starting == sid \
                        or any(q["session"] == sid for q in self.queue):
                    raise ChatBusy()
            exists = os.path.exists(self._session_path(sid))
            for suffix in (".json", ".json.tmp", ".title", ".seen"):
                try:
                    os.remove(os.path.join(self.cfg.sessions_dir, sid + suffix))
                except FileNotFoundError:
                    pass
            for entry in list(self.confirmations.values()) + list(self.questions.values()):
                if entry["public"].get("session") == sid:
                    entry["event"].set()
            self.allowed.pop(sid, None)
            self.bus.publish({"type": "chat_deleted", "id": sid})
            return exists

    reset_session = delete_chat

    # A name the user gave a chat, kept beside it (a turn rewrites the chat's file, so the
    # name is not in it). Without one, a chat is named after its first message.
    def chat_title(self, sid):
        try:
            with open(os.path.join(self.cfg.sessions_dir, sid + ".title")) as f:
                return " ".join(f.read().split())[:TITLE_MAX]
        except OSError:
            return ""

    def rename_chat(self, sid, title):
        """Name a chat; an empty title goes back to its first message. False: no such chat."""
        title = " ".join(str(title or "").split())[:TITLE_MAX]
        if sid not in self._chat_ids():
            return False
        path = os.path.join(self.cfg.sessions_dir, sid + ".title")
        if title:
            os.makedirs(self.cfg.sessions_dir, exist_ok=True)
            with open(path + ".tmp", "w") as f:
                f.write(title + "\n")
            os.replace(path + ".tmp", path)
        else:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        self.bus.publish({"type": "chat_renamed", "id": sid, "title": title})
        return True

    def clear_chat(self, sid):
        """Forget an idle conversation but retain its chat slot and id."""
        with self.chat_lock:
            with self.turn_lock:
                if (self.turn and self.turn["session"] == sid) or self.starting == sid \
                        or any(q["session"] == sid for q in self.queue):
                    raise ChatBusy()
            if not os.path.exists(self._session_path(sid)):
                return False
            self.save_session({"id": sid, "messages": []})
            self.allowed.pop(sid, None)
            self.bus.publish({"type": "chat_cleared", "id": sid})
            return True

    def compact_chat(self, sid):
        """Ask the model for a summary of the conversation and keep only that as
        its history. The messages shown in the panel stay."""
        with self.turn_lock:
            if (self.turn and self.turn["session"] == sid) or self.starting == sid \
                    or any(q["session"] == sid for q in self.queue):
                raise ChatBusy()
        session = self.load_session(sid)
        llm = session.get("llm") or []
        if len(llm) < COMPACT_MIN:
            raise ValueError("Nothing to compact: Compact works on a chat with a few answers.")
        conn = self.llm_connection()
        if not conn:
            raise providers.ProviderError("The chat has no model API.")
        body = {"model": conn["model"], "stream": True,
                "messages": [{"role": "system", "content": COMPACT_PROMPT},
                             {"role": "user", "content": _transcript(llm)}]}
        summary = ""
        for chunk in providers.stream_chat(conn, body):
            for choice in chunk.get("choices") or []:
                part = (choice.get("delta") or {}).get("content")
                if isinstance(part, str):
                    summary += part
        summary = summary.strip()
        if not summary:
            raise providers.ProviderError("The model returned no summary.")
        with self.chat_lock:
            with self.turn_lock:
                if (self.turn and self.turn["session"] == sid) or self.starting == sid:
                    raise ChatBusy()
            session = self.load_session(sid)
            session["llm"] = [{"role": "user", "content": "Summary of our conversation so far:\n\n" + summary},
                              {"role": "assistant", "content": "Noted. I will continue from this summary."}]
            text = f"Compacted {len(llm)} model messages into a summary of {len(summary):,} characters."
            session["messages"].append({"role": "notice", "text": text, "time": time.time()})
            self.save_session(session)
        self.bus.publish({"type": "chat_compacted", "id": sid, "text": text})
        return {"text": text, "summary": summary}

    # ---- turns ----------------------------------------------------------------

    def llm_connection(self):
        """The chat's model API: --llm-url, --llm-key and --llm-model, or without them the
        provider chosen in the panel. The key never leaves the daemon."""
        if self.cfg.llm_url:
            try:
                base = providers.valid_base_url(self.cfg.llm_url)
            except providers.ProviderError:
                return None
            if not self.cfg.llm_model:
                return None
            return {"provider": "openrouter" if "openrouter.ai" in base else "config", "base_url": base,
                    "key": self.cfg.llm_key, "model": self.cfg.llm_model}
        return self.providers.connection()

    def llm_public(self):
        c = self.llm_connection()
        source = "host" if self.cfg.llm_url else "panel"  # host: given on the command line
        if not c:
            return {"source": source, "configured": False,
                    "error": "The model API URL given to the assistant is not valid." if self.cfg.llm_url else None}
        return {"source": source, "configured": True, "host": urlparse(c["base_url"]).netloc, "model": c["model"]}

    def status(self):
        self._expire_web_turn()
        try:
            ps = self.mr.query({"print_stats": ["state", "filename"]}).get("print_stats", {})
        except MoonrakerError as e:
            ps = {"error": str(e)}
        return {
            "version": __version__,
            "instance": INSTANCE,
            "llm": self.llm_public(),
            "printer": self.cfg.printer_name,
            "questions": knowledge.read_questions(self.cfg),
            "settings": {"url": self.cfg.settings_url, "label": self.cfg.settings_label or "the printer's settings"}
                        if self.cfg.settings_url else None,
            "provider": self.providers.public(),
            "plugins": self.toolbox.plugin_report,
            "busy": self.turn["session"] if self.turn else None,
            # text and tools so far, for a tab reloaded during the answer
            "web_turn": {"id": self.turn["id"], "session": self.turn["session"],
                         "text": self.turn["reply"]["text"], "tools": self.turn["reply"]["tools"],
                         "thinking": self.turn["reply"].get("thinking", "")}
                        if self.turn else None,
            "mem_available_mb": mem_available_mb(),
            "print": ps,
            "pending_confirmations": [c["public"] for c in list(self.confirmations.values())],
            "pending_questions": [q["public"] for q in list(self.questions.values())],
            "queue": self.queue_snapshot(),
            "seq": self.bus.last,
        }

    def queue_snapshot(self):
        return [{k: q.get(k) for k in ("id", "session", "message", "time")} for q in list(self.queue)]

    def _publish_queue(self):
        self.bus.publish({"type": "queue", "items": self.queue_snapshot()})

    def submit(self, sid, message, page, interrupt=False):
        """Start now, or queue behind the running turn. interrupt: stop the
        running turn and go first."""
        self._expire_web_turn()
        with self.turn_lock:
            if self.turn:
                item = {"id": secrets.token_hex(6), "session": sid, "message": message,
                        "page": page, "time": time.time()}
                if interrupt:
                    self.queue.appendleft(item)
                else:
                    self.queue.append(item)
                position = list(self.queue).index(item) + 1
            else:
                item = None
        if item is None:
            turn_id = self.start_turn(sid, message, page)
            turn = self.turn
            driver = turn.get("driver") if turn and turn["id"] == turn_id else None
            return {"turn": turn_id, "driver": driver}
        self._publish_queue()
        if interrupt:
            self.cancel(interrupted=True)
        return {"queued": item["id"], "position": position}

    def unqueue(self, qid, promote=False):
        with self.turn_lock:
            item = next((q for q in self.queue if q["id"] == qid), None)
            if not item:
                return False
            self.queue.remove(item)
            if promote:
                self.queue.appendleft(item)
        self._publish_queue()
        if promote:
            self.cancel(interrupted=True)
        return True

    def _start_next(self):
        while True:
            with self.turn_lock:
                if self.turn or not self.queue:
                    return
                # Every message queued for that chat goes in one message, in the order typed.
                item = self.queue.popleft()
                rest = [q for q in self.queue if q["session"] == item["session"]]
                for q in rest:
                    self.queue.remove(q)
                if rest:
                    item = dict(item, message="\n\n".join([item["message"]] + [q["message"] for q in rest]),
                                page=rest[-1]["page"])
                self.starting = item["session"]  # still counts as a chat until its turn exists
            self._publish_queue()
            try:
                # a turn from the queue has no tab yet: the tab showing the chat claims it
                self.start_turn(item["session"], item["message"], item["page"], tab=False)
                return
            except (ValueError, RuntimeError) as e:
                self.bus.publish({"type": "turn_error", "session": item["session"],
                                  "message": item["message"], "error": str(e)})
            finally:
                self.starting = None

    def send_queue(self, sid):
        """Send all now: stop the current answer; the queued messages of `sid` then go
        as one message."""
        if not any(q["session"] == sid for q in self.queue):
            return False
        with self.turn_lock:  # that chat's first
            mine = [q for q in self.queue if q["session"] == sid]
            for q in mine:
                self.queue.remove(q)
            self.queue.extendleft(reversed(mine))
        self._publish_queue()
        if not self.cancel(interrupted=True):
            self._start_next()
        return True

    def start_turn(self, sid, message, page, tab=True):
        """Start an answer; the browser drives it (see web_next)."""
        if not self.llm_connection():
            raise ValueError("The chat has no model API: connect a provider with the gear button.")
        return self._start_web_turn(sid, message, page, tab)

    def wipe(self):
        """Delete all Ask AI data on the printer: chats, images, notes, the provider and
        its keys. The running answer stops and queued messages go. Kept: the owner's
        instructions (prompt.md) and the model API given on the command line."""
        self.cancel(reason="Stopped: all Ask AI data was deleted.")
        with self.turn_lock:
            self.queue.clear()
        deadline = time.time() + 3
        while self.turn and time.time() < deadline:
            time.sleep(0.05)
        with self.chat_lock:
            for d in (self.cfg.sessions_dir, os.path.join(self.cfg.state_dir, "images")):
                shutil.rmtree(d, ignore_errors=True)
            for f in (self.cfg.provider_file, self.cfg.notes_file):
                try:
                    os.remove(f)
                except FileNotFoundError:
                    pass
            os.makedirs(self.cfg.sessions_dir, exist_ok=True)
            self.allowed.clear()
            self.providers = providers.ProviderStore(self.cfg.provider_file)
            self.signin = providers.OpenRouterSignIn(self.providers, self.cfg.printer_name)
            knowledge.ensure_user_files(self.cfg)
        self._publish_queue()
        self.bus.publish({"type": "wiped"})

    # ---- the owner's files: edited in the panel's settings -------------------------
    # The model's tools never write them (remember only appends to notes.md); the
    # person logged in to the web interface may.
    USER_FILES = {"prompt": ("user_prompt_file", prompt.USER_PROMPT_MAX), "notes": ("notes_file", knowledge.NOTES_CAP),
                  "questions": ("questions_file", knowledge.QUESTIONS_MAX * (knowledge.QUESTION_LEN + 1))}

    def user_files(self):
        knowledge.ensure_user_files(self.cfg)
        out = {}
        for name, (attr, limit) in self.USER_FILES.items():
            try:
                text = open(getattr(self.cfg, attr), encoding="utf-8").read()
            except OSError:
                text = ""
            out[name] = {"text": text, "max": limit}
        return out

    def save_user_files(self, body):
        """Raises ValueError with a message safe to show."""
        for name, (attr, limit) in self.USER_FILES.items():
            if name not in body:
                continue
            text = body[name]
            if not isinstance(text, str):
                raise ValueError(f"{name} must be text")
            if len(knowledge.strip_comments(text)) > limit:
                raise ValueError(f"{dict(prompt='Instructions', notes='Notes').get(name, 'Questions')} are longer than {limit} "
                                 "characters; only that much is sent.")
            path = getattr(self.cfg, attr)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                f.write(text if text.endswith("\n") or not text else text + "\n")
            os.replace(path + ".tmp", path)
        return self.user_files()

    def save_image(self, mime, data):
        """A tool's image (a camera snapshot) as a file the panel shows; the newest
        IMAGES_KEEP stay. Returns its name for /api/image/<name>, or None."""
        ext = {"image/jpeg": "jpg", "image/png": "png"}.get(mime)
        if not ext:
            return None
        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            return None
        folder = os.path.join(self.cfg.state_dir, "images")
        name = f"{secrets.token_hex(8)}.{ext}"
        try:
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, name), "wb") as f:
                f.write(raw)
            files = sorted((os.path.join(folder, n) for n in os.listdir(folder)), key=os.path.getmtime)
            for old in files[:-IMAGES_KEEP]:
                os.remove(old)
        except OSError as e:
            log(f"saving an image failed: {e}")
            return None
        return name

    def shutdown(self):
        """A service restart or an update: the answer running now ends, saved with a
        reason the panel shows next to Retry."""
        if self.cancel(reason=RESTARTED):
            deadline = time.time() + 3
            while self.turn and time.time() < deadline:  # the answer is saved
                time.sleep(0.05)

    def cancel(self, interrupted=False, reason=None):
        turn = self.turn
        if not turn:
            return False
        turn["cancelled"] = reason or ("Interrupted." if interrupted else "Stopped.")
        self.web_end(turn["id"], turn["cancelled"])
        for entry in list(self.confirmations.values()) + list(self.questions.values()):
            entry["event"].set()
        return True

    # ---- the chat: the panel drives the loop, one authorized request per step -----

    def _start_web_turn(self, sid, message, page, tab=True):
        text = prompt.user_message(self.toolbox, page, message)
        with self.turn_lock:
            if self.turn:
                raise RuntimeError("busy")
            turn_id = secrets.token_hex(6)
            session = self.load_session(sid)
            history = session.get("llm")
            user = {"role": "user", "text": message, "time": time.time(),
                    "page": {k: page.get(k) for k in ("app", "route", "title")} if isinstance(page, dict) else None}
            session["messages"].append(user)
            self.turn = {"id": turn_id, "session": sid, "cancelled": False,
                         "started": time.time(), "seen": time.time(), "active": 0, "steps": 0,
                         "data": session, "llm": list(history or []) + [{"role": "user", "content": text}],
                         "images": [], "pending": {}, "tools": [], "driver": secrets.token_hex(12) if tab else None,
                         "reply": {"role": "assistant", "text": "", "tools": [], "time": time.time()}}
        try:
            self.save_session(session)
        except OSError:
            pass
        self.bus.publish({"type": "turn_start", "page": user["page"], "message": message,
                          "session": sid, "turn": turn_id})
        return turn_id

    def web_driver(self, turn_id, driver):
        """The step comes from the tab that drives this turn."""
        turn = self._web_turn(turn_id)
        if not driver or not secrets.compare_digest(str(driver), turn.get("driver") or ""):
            raise DriverLost()
        return turn

    def web_claim(self, turn_id):
        """A reloaded tab (or another one) takes over a turn whose driver released it or
        went quiet. Returns the new driver token, or None while the driver is active."""
        turn = self._web_turn_peek(turn_id)
        with self.turn_lock:
            if turn.get("driver") and (turn["active"] or time.time() - turn["seen"] < WEB_LEASE):
                return None
            turn["driver"] = secrets.token_hex(12)
            turn["seen"] = time.time()
            return turn["driver"]

    def web_release(self, turn_id):
        """The driving tab is closing or reloading: another tab may claim at once. The
        turn waits for WEB_IDLE, then ends."""
        turn = self._web_turn_peek(turn_id)
        turn["driver"] = None
        turn["seen"] = time.time()
        return True

    def web_next(self, turn_id):
        """What the driving tab does next: the state is here, so a tab that took over
        continues where the last one stopped."""
        turn = self._web_turn(turn_id)
        if turn["active"]:
            return {"action": "wait"}  # a model call or a tool still running, from this or an old tab
        if turn.get("browser"):  # handed to the page, not back yet (e.g. the tab reloaded)
            return dict(turn["browser"], action="browser")
        if turn["pending"]:
            return {"action": "tool", "id": next(iter(turn["pending"]))}
        last = turn["llm"][-1] if turn["llm"] else {}
        if last.get("role") == "assistant" and not last.get("tool_calls"):
            return {"action": "end"}
        return {"action": "llm"}

    def _web_turn_peek(self, turn_id):
        turn = self.turn
        if not turn or turn["id"] != turn_id:
            raise TurnGone()
        return turn

    def _web_turn(self, turn_id):
        turn = self.turn
        if not turn or turn["id"] != turn_id:
            raise TurnGone()
        if time.time() - turn["started"] > self.cfg.turn_timeout:
            self.web_end(turn_id, "Stopped: the answer took too long.")
            raise TurnGone()
        turn["seen"] = time.time()
        return turn

    def _expire_web_turn(self):
        turn = self.turn
        if turn and not turn["active"] and time.time() - turn["seen"] > WEB_IDLE:
            self.web_end(turn["id"], "Stopped: the browser tab that ran this answer was closed.")

    def _publish_turn(self, turn, ev):
        if self.turn is turn:
            self.bus.publish(dict(ev, session=turn["session"], turn=turn["id"]))

    def web_llm(self, turn_id):
        """One model call. Text goes out on the event stream as it arrives; returns the
        tool calls the panel should run next, or done."""
        turn = self._web_turn(turn_id)
        turn["steps"] += 1
        if turn["steps"] > WEB_MAX_STEPS:
            self.web_end(turn_id, f"Stopped after {WEB_MAX_STEPS} steps.")
            raise TurnGone()
        conn = self.llm_connection()
        if not conn:
            raise providers.ProviderError("The chat has no model API: connect a provider in the panel.")
        if turn["images"]:  # after the tool results they belong to
            turn["llm"].append({"role": "user", "content": [{"type": "text", "text": "Images from the tools above:"}]
                                + turn["images"]})
            turn["images"] = []
        body = {"model": conn["model"], "stream": True, "stream_options": {"include_usage": True},
                **({"reasoning": {"exclude": False}} if "openrouter.ai" in conn["base_url"] else {}),
                "messages": [{"role": "system", "content": prompt.system_prompt(self.cfg)}] + _recent(turn["llm"]),
                "tools": [{"type": "function", "function": {"name": d["name"], "description": d.get("description", ""),
                                                            "parameters": d.get("inputSchema") or {"type": "object"}}}
                          for d in list(self.toolbox.definitions()) + list(BROWSER_TOOLS)]}
        while True:
            text, calls, usage, thought, started = "", {}, None, False, False
            turn["active"] += 1
            try:
                try:
                    for chunk in providers.stream_chat(conn, body, stop=lambda: self.turn is not turn):
                        started = True
                        if isinstance(chunk.get("usage"), dict):
                            u = chunk["usage"]
                            usage = {"input_tokens": u.get("prompt_tokens"), "output_tokens": u.get("completion_tokens"),
                                     "total_tokens": u.get("total_tokens")}
                            usage = {k: v for k, v in usage.items() if isinstance(v, int)}
                        for choice in chunk.get("choices") or []:
                            delta = choice.get("delta") or {}
                            # the model's thinking: OpenRouter sends `reasoning`, others `reasoning_content`
                            think = delta.get("reasoning") or delta.get("reasoning_content")
                            if isinstance(think, str) and think:
                                if not thought and turn["reply"].get("thinking"):
                                    think = "\n\n" + think  # a later model call of the same answer
                                thought = True
                                turn["reply"]["thinking"] = turn["reply"].get("thinking", "") + think
                                self._publish_turn(turn, {"type": "thinking", "text": think})
                            if isinstance(delta.get("content"), str) and delta["content"]:
                                text += delta["content"]
                                self._publish_turn(turn, {"type": "text", "text": delta["content"]})
                            for tc in delta.get("tool_calls") or []:
                                entry = calls.setdefault(tc.get("index", len(calls)), {"id": "", "name": "", "arguments": ""})
                                fn = tc.get("function") or {}
                                entry["id"] = tc.get("id") or entry["id"]
                                entry["name"] += fn.get("name") or ""
                                entry["arguments"] += fn.get("arguments") or ""
                except providers.ProviderError as e:
                    # an API that takes no images refuses the whole request: send it again without them
                    if started or not _has_images(turn["llm"]):
                        raise
                    log(f"turn {turn_id}: the model API refused the request with images, sending it without: {e}")
                    turn["no_images"] = True
                    turn["llm"] = _images_refused(turn["llm"])
                    body["messages"] = body["messages"][:1] + _recent(turn["llm"])
                    continue
            finally:
                turn["active"] -= 1
                turn["seen"] = time.time()
            break
        if self.turn is not turn:
            raise TurnGone()
        calls = [dict(c, id=c["id"] or f"call_{turn['steps']}_{i}") for i, c in enumerate(calls.values())]
        msg = {"role": "assistant", "content": text or None}
        if calls:
            msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}} for c in calls]
        turn["llm"].append(msg)
        turn["reply"]["text"] += text
        turn["pending"] = {c["id"]: c for c in calls}
        if usage:
            turn["reply"]["usage"] = usage
            self._publish_turn(turn, dict(usage, type="usage"))
        return {"tool_calls": [{"id": c["id"], "name": c["name"]} for c in calls], "done": not calls}

    def _web_images(self, turn):
        """Send camera images to the model? Unless the panel says the model cannot read
        them, or the API refused them earlier in this answer. An API that does not take
        them refuses the request, and web_llm sends it again without them."""
        if turn.get("no_images"):
            return False
        return self.cfg.llm_url != "" or self.providers.public().get("images") is not False

    def web_tool(self, turn_id, call_id):
        """Run a tool call from the model's last answer. Confirm-tier tools wait for the
        card."""
        turn = self._web_turn(turn_id)
        call = turn["pending"].pop(call_id, None)
        if not call:
            raise ValueError("No such tool call in this answer.")
        shown = results.input_text(call["arguments"])
        self._publish_turn(turn, {"type": "tool", "id": call_id, "name": call["name"], "phase": "start", "input": shown})
        if call["name"] in BROWSER_NAMES:
            return self._browser_tool(turn, call_id, call, shown)
        try:
            args = json.loads(call["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError
        except ValueError:
            result = {"content": [{"type": "text", "text": "The arguments were not a JSON object."}], "isError": True}
        else:
            turn["active"] += 1
            try:
                result = self.toolbox.call(call["name"], args)
            finally:
                turn["active"] -= 1
                turn["seen"] = time.time()
        return self._finish_tool(turn, call_id, call["name"], shown, result)

    def _finish_tool(self, turn, call_id, name, shown, result):
        error = bool(result.get("isError"))
        parts = []
        for c in result.get("content") or []:
            if c.get("type") == "text":
                parts.append(c["text"])
            elif c.get("type") == "image":
                if self._web_images(turn):
                    turn["images"].append({"type": "image_url", "image_url": {
                        "url": f"data:{c.get('mimeType', 'image/jpeg')};base64,{c.get('data', '')}"}})
                    parts.append("(image attached below)")
                else:
                    parts.append("(image not sent: this model does not read images; marked in the panel's settings "
                                 "or refused by the model API earlier in this answer)")
        turn["llm"].append({"role": "tool", "tool_call_id": call_id, "content": "\n".join(parts) or "(no output)"})
        output = results.result_text(result)
        images = [i for i in (self.save_image(m, d) for m, d in results.result_images(result)) if i]
        entry = {"name": name, "error": error, "input": shown, "output": output}
        if images:
            entry["images"] = images
        turn["reply"]["tools"].append(entry)
        self._publish_turn(turn, {"type": "tool", "id": call_id, "name": name, "phase": "end", "error": error,
                                  "output": output, "images": images})
        return {"error": error}

    def _browser_tool(self, turn, call_id, call, shown):
        """A page tool: confirm a click here, then hand the call to the driving tab."""
        try:
            args = json.loads(call["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError
        except ValueError:
            return self._finish_tool(turn, call_id, call["name"], shown, {
                "content": [{"type": "text", "text": "The arguments were not a JSON object."}], "isError": True})
        if call["name"] == "page_click":
            label = " ".join(str(args.get("label") or "").split())[:80] or f"element {args.get('ref')}"
            turn["active"] += 1
            try:
                ok = self.confirm(f"Click \u201c{label}\u201d on this page?",
                                  {"element": args.get("ref"), "reason": str(args.get("reason") or "")[:300],
                                   "allow": "page"})
            finally:
                turn["active"] -= 1
                turn["seen"] = time.time()
            if not ok:
                return self._finish_tool(turn, call_id, call["name"], shown, {"content": [{"type": "text", "text":
                    "The user declined (or did not answer in time). Do not retry unless they ask."}], "isError": True})
        turn["browser"] = {"id": call_id, "name": call["name"], "arguments": args, "input": shown}
        return dict(turn["browser"], action="browser")

    def web_result(self, turn_id, call_id, text, error=False):
        """What the tab got from a page tool."""
        turn = self._web_turn(turn_id)
        pending = turn.get("browser")
        if not pending or pending["id"] != call_id:
            raise ValueError("No such page action in this answer.")
        turn["browser"] = None
        text = results.clip(str(text or "(no output)"), 12000)
        return self._finish_tool(turn, call_id, pending["name"], pending["input"],
                                 {"content": [{"type": "text", "text": text}], "isError": bool(error)})

    def web_end(self, turn_id, error=None):
        with self.turn_lock:
            turn = self.turn
            if not turn or turn["id"] != turn_id:
                return False
            self.turn = None
        for entry in list(self.confirmations.values()) + list(self.questions.values()):
            if entry["public"].get("session") == turn["session"]:
                entry["event"].set()
        reply, session = turn["reply"], turn["data"]
        _finish_text(reply, turn.get("cards"))
        if error:
            reply["error"] = str(error)[:500]
        session["messages"].append(reply)
        session["llm"] = _recent(_without_images(turn["llm"]), complete=True)
        try:
            self.save_session(session)
        except OSError as e:
            log(f"saving session failed: {e}")
        self.bus.publish({"type": "turn_end", "error": reply.get("error"), "session": turn["session"], "turn": turn_id})
        self._start_next()
        return True

    # ---- provider setup ---------------------------------------------------------------

    def setup_state(self):
        return self.providers.public()

    def setup_action(self, name, body, host=""):
        """Raises providers.ProviderError with a message safe to show."""
        p = self.providers
        if name == "provider":
            p.set_provider(str(body.get("provider", "")), body.get("custom_url"))
        elif name == "key":
            p.set_key(str(body.get("provider", "")), str(body.get("key", "")))
        elif name == "model":
            p.set_model(str(body.get("model", "")))
        elif name == "images":
            v = body.get("images")
            p.set_images(None if v is None else bool(v))
        elif name == "disconnect":
            p.disconnect(body.get("provider"))
        elif name == "openrouter/start":
            return self.signin.start(host)
        elif name == "openrouter/exchange":
            self.signin.exchange(str(body.get("code", "")))
        else:
            return None
        return self.setup_state()

    # ---- print end: revert the assistant's runtime changes ------------------------

    def watch_print_end(self):
        while True:
            time.sleep(5)
            data = self.journal.snapshot()
            if not data.get("print"):
                continue
            try:
                ps = self.mr.query({"print_stats": ["state", "filename"]}).get("print_stats", {})
            except MoonrakerError:
                continue
            if ps.get("state") in ACTIVE_STATES and ps.get("filename") == data["print"]:
                continue
            script = self.journal.revert_script()
            try:
                if script:
                    self.mr.gcode(script)
                log(f"print {data['print']} ended; reverted: {script!r}")
                self.bus.publish({"type": "reverted", "print": data["print"], "gcode": script,
                                  "changes": [c["change"] for c in data.get("changes", [])]})
                self.journal.clear()
            except MoonrakerError as e:
                log(f"revert failed, retrying: {e}")

    # ---- MCP ------------------------------------------------------------------------

    def mcp(self, message, origin=None):
        """`origin` is set for a client on a computer (/api/mcp): its instructions then
        carry llms.txt with absolute links, and it gets the prompt and the documents
        as MCP prompts and resources. The agent on the printer (/mcp) gets neither."""
        if isinstance(message, list):
            out = [r for r in (self.mcp(m, origin) for m in message) if r is not None]
            return out or None
        mid = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        if mid is None:
            return None  # notification
        try:
            if method == "initialize":
                caps = {"tools": {"listChanged": False}}
                if origin:
                    caps["prompts"] = {"listChanged": False}
                    caps["resources"] = {"listChanged": False, "subscribe": False}
                result = {
                    "protocolVersion": params.get("protocolVersion") or MCP_PROTOCOL,
                    "capabilities": caps,
                    "serverInfo": {"name": "ai-assistant", "version": __version__},
                    "instructions": prompt.mcp_prompt(self.cfg, origin) if origin else prompt.system_prompt(self.cfg),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.toolbox.definitions()}
            elif method == "tools/call":
                name = params.get("name")
                result = self.toolbox.call(name, params.get("arguments"))
                if self.turn:
                    self.bus.publish({"type": "tool_result", "session": self.turn["session"],
                                      "turn": self.turn["id"], "name": name, "error": result.get("isError"),
                                      "summary": _summary(result)})
            elif origin and method == "prompts/list":
                result = {"prompts": [{"name": PROMPT_NAME, "title": "Printer assistant",
                                       "description": "The printer rules, the owner's instructions and the index of "
                                                      "documents (llms.txt), to start an agent on this " + self.cfg.printer_name + "."}]}
            elif origin and method == "prompts/get":
                if params.get("name") != PROMPT_NAME:
                    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Unknown prompt"}}
                result = {"description": "Printer assistant",
                          "messages": [{"role": "user", "content": {"type": "text",
                                                                   "text": prompt.mcp_prompt(self.cfg, origin)}}]}
            elif origin and method == "resources/list":
                result = {"resources": knowledge.resource_list(self.cfg)}
            elif origin and method == "resources/read":
                uri = str(params.get("uri", ""))
                result = {"contents": [{"uri": uri, "mimeType": "text/markdown",
                                        "text": self.read_resource(uri, origin)}]}
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method {method}"}}
        except ResourceError as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32002, "message": str(e)}}
        except Exception as e:
            log(f"mcp {method} failed: {e}")
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def read_resource(self, uri, origin):
        if uri == knowledge.RESOURCE_INDEX:
            return prompt.absolute_index(self.cfg, origin)
        if not uri.startswith(knowledge.RESOURCE_PREFIX):
            raise ResourceError("Unknown resource")
        try:
            return self.toolbox.read_doc(uri[len(knowledge.RESOURCE_PREFIX):])
        except ToolError as e:
            raise ResourceError(str(e))


class ResourceError(Exception):
    pass


def _finish_text(reply, cards):
    """Strip the answer and keep its cards at the same places in the stripped text."""
    text = reply["text"]
    lead = len(text) - len(text.lstrip())
    reply["text"] = text.strip()
    if cards:
        reply["cards"] = [dict({k: v for k, v in c.items() if k != "id"},
                               at=max(0, min(c["at"] - lead, len(reply["text"])))) for c in cards]


def _recent(llm, complete=False):
    """The last WEB_HISTORY model messages, starting at a user message, so no tool
    result loses the call it answers. complete: also drop tool calls left without results
    at the end (a stopped turn), which providers refuse."""
    msgs = list(llm)
    if complete:
        while msgs and msgs[-1].get("role") == "assistant" and msgs[-1].get("tool_calls"):
            msgs.pop()
        if msgs and msgs[-1].get("role") == "tool":
            asked = next((m for m in reversed(msgs) if m.get("tool_calls")), {})
            answered = {m.get("tool_call_id") for m in msgs if m.get("role") == "tool"}
            if any(c["id"] not in answered for c in asked.get("tool_calls", [])):
                while msgs and msgs[-1].get("role") in ("tool", "assistant"):
                    msgs.pop()
    if len(msgs) > WEB_HISTORY:
        start = len(msgs) - WEB_HISTORY
        while start < len(msgs) and not (msgs[start].get("role") == "user" and isinstance(msgs[start].get("content"), str)):
            start += 1
        msgs = msgs[start:]
    return msgs


def _transcript(llm, limit=2000):
    """The model history as plain text, for the summary request."""
    out = []
    for m in llm:
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(c.get("text", "") for c in content if c.get("type") == "text")
        content = (content or "").strip()
        if len(content) > limit:
            content = content[:limit] + " …"
        role = m.get("role")
        if role == "tool":
            out.append(f"[tool result] {content}")
            continue
        if content:
            out.append(f"[{role}] {content}")
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            out.append(f"[{role} calls {fn.get('name')}] {(fn.get('arguments') or '')[:limit]}")
    return "\n\n".join(out)


def _has_images(llm):
    return any(isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"])
               for m in llm)


def _images_refused(llm):
    """The images of this answer replaced by a note, after the API refused them."""
    note = "(The images could not be sent: the model API refused them. Say so; do not guess what they show.)"
    return [dict(m, content=note) if isinstance(m.get("content"), list)
            and any(p.get("type") == "image_url" for p in m["content"]) else m for m in llm]


def _without_images(llm):
    """What is saved between turns: images are dropped, they are large and dated."""
    out = []
    for m in llm:
        if isinstance(m.get("content"), list):
            if not any(p.get("type") == "text" and p.get("text") != "Images from the tools above:" for p in m["content"]):
                continue
            m = dict(m, content=" ".join(p.get("text", "") for p in m["content"] if p.get("type") == "text"))
        out.append(m)
    return out


def _summary(result):
    for c in result.get("content", []):
        if c.get("type") == "text":
            return c["text"][:300]
        if c.get("type") == "image":
            return "(image)"
    return ""


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ai-assistant"

        def log_message(self, fmt, *args):
            pass

        def _json(self, code, payload):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > 1_000_000:
                raise ValueError("body too large")
            return json.loads(self.rfile.read(length) or b"{}") if length else {}

        def _origin_ok(self):
            """Cross-site pages must not drive the assistant: JSON only (a form or
            text/plain post cannot send it without a CORS preflight, which we do not
            answer), and a browser's Origin must be this page's host."""
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._json(415, {"error": "Content-Type must be application/json"})
                return False
            origin = self.headers.get("Origin")
            if (origin is not None and (origin == "null"
                                        or urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower())) \
                    or self.headers.get("Sec-Fetch-Site") == "cross-site":
                self._json(403, {"error": "cross-origin request refused"})
                return False
            return True

        def _page_origin(self, query):
            """scheme://host[:port] of the page the user is on: `origin` from the panel, only
            when its host is the Host this request came in on; without it, http and that Host."""
            host = (self.headers.get("Host") or "").lower()
            if not HOST_RE.match(host):
                return None
            given = (parse_qs(query).get("origin") or [""])[0].lower()
            if not given:
                return "http://" + host
            m = re.match(r"^(https?)://([^/?#]+)$", given)
            return given if m and m.group(2) == host else None

        def _mcp_prompt(self, query, markdown):
            origin = self._page_origin(query)
            if not origin:
                return self._json(400, {"error": "origin must be the address of this web interface"})
            text = prompt.mcp_prompt(app.cfg, origin)
            if not markdown:
                return self._json(200, {"prompt": text, "url": origin + "/assistant/api/mcp"})
            body = text.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _setup(self, name, body=None):
            try:
                if name == "models":
                    return self._json(200, {"models": providers.list_models(app.providers)})
                if name == "":
                    return self._json(200, app.setup_state())
                # the address the panel was opened at labels the OpenRouter key, e.g. printer.local
                host = self.headers.get("Host") or ""
                host = host if host.endswith("]") else host.rsplit(":", 1)[0]
                result = app.setup_action(name, body or {}, host)
            except providers.ProviderError as e:
                return self._json(400, {"error": str(e)})
            self._json(404 if result is None else 200, result if result is not None else {"error": "not found"})

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/api/user-files":
                return self._json(200, app.user_files())
            if url.path == "/api/chats":
                return self._json(200, {"max": app.cfg.max_chats, "chats": app.list_chats()})
            if url.path == "/api/printer.mcpb":
                origin = self._page_origin(url.query)
                if not origin:
                    return self._json(400, {"error": "origin must be the address of this web interface"})
                body = mcpb.build(origin)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", 'attachment; filename="printer.mcpb"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if url.path in ("/api/mcp-prompt", "/api/mcp-prompt.md"):
                return self._mcp_prompt(url.query, url.path.endswith(".md"))
            if url.path in ("/api/setup", "/api/setup/models"):
                return self._setup(url.path[len("/api/setup"):].lstrip("/"))
            m = re.match(r"^/api/doc/(printer|print)\.md$", url.path)
            if m:
                try:
                    text = app.toolbox.read_doc(m.group(1) + ".md")
                except Exception as e:
                    return self._json(502, {"error": str(e)})
                body = text.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if url.path in ("/llms.txt", "/api/llms.txt"):
                body = knowledge.index_text(app.cfg).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if url.path == "/api/status":
                return self._json(200, app.status())
            if url.path == "/api/events":
                return self._events(int(parse_qs(url.query).get("since", ["0"])[0] or 0))
            m = re.match(r"^/api/session/([^/]+)$", url.path)
            if m and SESSION_RE.match(m.group(1)):
                app.touch_chat(m.group(1))  # opened: first in the list
                return self._json(200, app.load_session(m.group(1)))
            m = re.match(r"^/api/image/([^/]+)$", url.path)
            if m and IMAGE_RE.match(m.group(1)):
                try:
                    with open(os.path.join(app.cfg.state_dir, "images", m.group(1)), "rb") as f:
                        data = f.read()
                except OSError:
                    return self._json(404, {"error": "This image is no longer kept."})
                self.send_response(200)
                self.send_header("Content-Type", "image/png" if m.group(1).endswith(".png") else "image/jpeg")
                self.send_header("Cache-Control", "private, max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self._json(404, {"error": "not found"})

        def do_POST(self):
            url = urlparse(self.path)
            if not self._origin_ok():
                return
            try:
                body = self._body()
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            if url.path == "/api/mcp":
                return self._mcp(body, self._page_origin(""))
            if url.path == "/api/mcp-token":
                # Moonraker's API key, for the user's own agent when "Require Login" is on.
                # Only on request, behind the login and the cross-site checks above; never
                # in the prompt, the extension or the tools.
                return self._json(200, {"token": app.mr._read_api_key() or ""})
            if url.path.startswith("/api/setup/"):
                return self._setup(url.path[len("/api/setup/"):], body)
            if url.path == "/api/chat":
                sid = str(body.get("session", ""))
                message = str(body.get("message", "")).strip()
                if not SESSION_RE.match(sid) or not message or len(message) > MAX_MESSAGE:
                    return self._json(400, {"error": "session and message (max 8000 chars) required"})
                try:
                    result = app.submit_chat(sid, message, body.get("page") or {}, bool(body.get("interrupt")))
                except ChatLimit as e:
                    return self._json(409, {"error": f"The printer keeps at most {app.cfg.max_chats} chats. "
                                                     "Switch to one of them or replace one.",
                                            "max": app.cfg.max_chats, "chats": e.chats})
                except RuntimeError:
                    return self._json(409, {"error": "The assistant is busy with another message."})
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                return self._json(202, result)
            if url.path.startswith("/api/web/"):
                return self._web(url.path[len("/api/web/"):], body)
            if url.path == "/api/queue/send":
                sid = str(body.get("session", ""))
                if not SESSION_RE.match(sid):
                    return self._json(400, {"error": "session required"})
                return self._json(200, {"ok": app.send_queue(sid)})
            if url.path in ("/api/unqueue", "/api/promote"):
                ok = app.unqueue(str(body.get("id", "")), promote=url.path == "/api/promote")
                return self._json(200 if ok else 404, {"ok": ok})
            if url.path == "/api/answer":
                ok = app.reply(str(body.get("id", "")), str(body.get("text", ""))[:2000])
                return self._json(200 if ok else 404, {"ok": ok})
            if url.path == "/api/cancel":
                return self._json(200, {"cancelled": app.cancel()})
            if url.path == "/api/confirm":
                ok = app.answer(str(body.get("id", "")), bool(body.get("approve")), bool(body.get("allow")))
                return self._json(200 if ok else 404, {"ok": ok})
            if url.path == "/api/user-files":
                try:
                    return self._json(200, app.save_user_files(body))
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
            if url.path == "/api/wipe":
                app.wipe()
                return self._json(200, {"ok": True})
            if url.path == "/api/chat/rename":
                sid = str(body.get("id") or body.get("session") or "")
                if not SESSION_RE.match(sid):
                    return self._json(400, {"error": "chat id required"})
                if not app.rename_chat(sid, body.get("title")):
                    return self._json(404, {"error": "No such chat."})
                return self._json(200, {"ok": True})
            if url.path == "/api/chat/compact":
                sid = str(body.get("id") or body.get("session") or "")
                if not SESSION_RE.match(sid):
                    return self._json(400, {"error": "chat id required"})
                try:
                    return self._json(200, app.compact_chat(sid))
                except ChatBusy:
                    return self._json(409, {"error": "That chat is answering or has queued messages. Wait for it to finish."})
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                except providers.ProviderError as e:
                    return self._json(502, {"error": str(e)})
            if url.path in ("/api/reset", "/api/chat/delete", "/api/chat/clear"):
                sid = str(body.get("id") or body.get("session") or "")
                if not SESSION_RE.match(sid):
                    return self._json(400, {"error": "chat id required"})
                try:
                    if url.path == "/api/chat/clear":
                        app.clear_chat(sid)
                    else:
                        app.delete_chat(sid)
                except ChatBusy:
                    return self._json(409, {"error": "That chat is answering or has queued messages. Stop it first."})
                return self._json(200, {"ok": True})
            self._json(404, {"error": "not found"})

        def _web(self, step, body):
            turn_id = str(body.get("turn", ""))
            try:
                if step == "claim":
                    driver = app.web_claim(turn_id)
                    if not driver:
                        return self._json(409, {"error": "Another tab is running this answer.", "driving": True})
                    return self._json(200, {"driver": driver})
                if step not in ("next", "llm", "tool", "result", "end", "release"):
                    return self._json(404, {"error": "not found"})
                app.web_driver(turn_id, body.get("driver"))
                if step == "release":
                    return self._json(200, {"ok": app.web_release(turn_id)})
                if step == "next":
                    return self._json(200, app.web_next(turn_id))
                if step == "llm":
                    return self._json(200, app.web_llm(turn_id))
                if step == "tool":
                    return self._json(200, app.web_tool(turn_id, str(body.get("id", ""))))
                if step == "result":
                    return self._json(200, app.web_result(turn_id, str(body.get("id", "")), body.get("text"),
                                                          bool(body.get("error"))))
                if step == "end":
                    return self._json(200, {"ok": app.web_end(turn_id, body.get("error"))})
            except TurnGone:
                return self._json(409, {"error": "This answer was stopped.", "ended": True})
            except DriverLost:
                return self._json(409, {"error": "Another tab runs this answer now.", "driver_lost": True})
            except providers.ProviderError as e:
                app.web_end(turn_id, str(e))
                return self._json(502, {"error": str(e), "ended": True})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            self._json(404, {"error": "not found"})

        def _mcp(self, body, origin=None):
            response = app.mcp(body, origin)
            if response is None:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._json(200, response)

        def _events(self, since):
            q, backlog = app.bus.subscribe(since)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                for ev in backlog:
                    self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                self.wfile.flush()
                while True:
                    try:
                        ev = q.get(timeout=15)
                        self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                app.bus.unsubscribe(q)

    return Handler


def main(argv=None):
    cfg = config.from_args(argv)
    app = Assistant(cfg)
    threading.Thread(target=app.watch_print_end, daemon=True).start()
    server = ThreadingHTTPServer((cfg.listen_host, cfg.listen_port), make_handler(app))
    server.daemon_threads = True
    log(f"ai-assistant {__version__} on {cfg.listen_host}:{cfg.listen_port}, "
        f"model API: {'command line' if cfg.llm_url else 'panel'}, plugins: {', '.join(app.toolbox.plugins_loaded) or 'none'}")
    signal.signal(signal.SIGTERM, lambda *a: (app.shutdown(), sys.exit(0)))
    server.serve_forever()


if __name__ == "__main__":
    main()
