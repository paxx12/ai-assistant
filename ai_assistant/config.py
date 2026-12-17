# SPDX-License-Identifier: CC-BY-NC-ND-4.0
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""Settings, all from the command line (see `ai-assistant --help`), so the same
package runs on a printer, in tests and on a PC. The host that starts the daemon
decides every value; the daemon reads no configuration file of its own."""

import argparse
import os
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent


@dataclass
class Config:
    listen_host: str = "127.0.0.1"
    listen_port: int = 9092
    moonraker_url: str = "http://127.0.0.1:7125"
    # Moonraker's database, for its API key when "Require Login" is on (read-only)
    moonraker_db: str = ""
    # JSON-RPC over Moonraker's unix socket, for what Moonraker refuses over HTTP
    moonraker_socket: str = ""
    # The web server in front of Moonraker (nginx): api_request goes through it, so
    # the model sees the same URLs as the web interface.
    web_url: str = "http://127.0.0.1"
    # camera name -> snapshot URL
    cameras: dict = field(default_factory=dict)
    logs_dir: str = ""
    # chats, images, the provider and its keys (private to the daemon)
    state_dir: str = ""
    # the owner's files: prompt.md (instructions) and notes.md (remember)
    user_dir: str = ""
    # documents: llms.txt and what it links; llms_d_dir holds feature drop-ins
    llms_dir: str = ""
    llms_d_dir: str = ""
    # the built-in rules: the package's prompt.md unless the host gives its own
    prompt_file: str = str(PACKAGE_DIR / "prompt.md")
    printer_name: str = "3D printer"  # short, e.g. "Voron 2.4": "this <name>" in prompts
    # where the host's own settings for the assistant are (the panel links there)
    settings_url: str = ""
    settings_label: str = ""
    plugins: list = field(default_factory=list)
    # a folder of plugins (drop-ins, *.py), loaded after `plugins` in name order
    plugins_d_dir: str = ""
    # set by a plugin: fn(requirement) -> bool for drop-ins with `requires:`
    doc_requires: object = None
    # The chat's model API, an OpenAI-compatible one. Without llm_url, the provider
    # connected in the panel answers.
    llm_url: str = ""
    llm_key: str = ""
    llm_model: str = ""
    turn_timeout: int = 600
    # chats kept on the printer, shared by every browser; at the limit the panel asks
    # which one to replace
    max_chats: int = 50
    confirm_timeout: int = 180
    ask_timeout: int = 600

    @property
    def plugin_files(self):
        """The plugins to load: those given one by one, then the folder's in name order."""
        files = list(self.plugins)
        if self.plugins_d_dir:
            d = Path(self.plugins_d_dir)
            files += sorted(str(p) for p in d.glob("*.py") if p.is_file()) if d.is_dir() else []
        return files

    @property
    def tool_timeout(self):
        """How long a single tool call may block (confirmation or question)."""
        return max(self.confirm_timeout, self.ask_timeout) + 30

    @property
    def provider_file(self):
        return os.path.join(self.state_dir, "provider.json")

    @property
    def notes_file(self):
        return os.path.join(self.user_dir, "notes.md")

    @property
    def questions_file(self):
        return os.path.join(self.user_dir, "questions.md")

    @property
    def user_prompt_file(self):
        return os.path.join(self.user_dir, "prompt.md")

    @property
    def journal_file(self):
        return os.path.join(self.state_dir, "journal.json")

    @property
    def sessions_dir(self):
        return os.path.join(self.state_dir, "sessions")


def _camera(value):
    name, sep, url = value.partition("=")
    if not sep or not name or not url.startswith(("http://", "https://")):
        raise argparse.ArgumentTypeError("--camera takes NAME=http://...")
    return name, url


def parser():
    p = argparse.ArgumentParser(prog="ai-assistant",
                                description="Ask AI for a Klipper printer: chat panel daemon and MCP server.")
    d = Config()
    p.add_argument("--listen", default=f"{d.listen_host}:{d.listen_port}", metavar="HOST:PORT")
    p.add_argument("--moonraker", default=d.moonraker_url, metavar="URL")
    p.add_argument("--moonraker-socket", default="", metavar="PATH", help="Moonraker's unix socket")
    p.add_argument("--moonraker-db", default="", metavar="PATH", help="Moonraker's database, for its API key")
    p.add_argument("--web", default=d.web_url, metavar="URL", help="the web server in front of Moonraker")
    p.add_argument("--camera", action="append", type=_camera, default=[], metavar="NAME=URL",
                   help="a camera's snapshot URL; repeat for more cameras")
    p.add_argument("--state-dir", required=True, metavar="DIR", help="chats, images and keys")
    p.add_argument("--user-dir", required=True, metavar="DIR", help="the owner's prompt.md and notes.md")
    p.add_argument("--logs-dir", default="", metavar="DIR", help="klippy.log and moonraker.log")
    p.add_argument("--docs", default="", metavar="DIR", help="llms.txt and the documents it links")
    p.add_argument("--docs-d", default="", metavar="DIR", help="feature documents (drop-ins)")
    p.add_argument("--prompt", default=d.prompt_file, metavar="FILE", help="the built-in rules")
    p.add_argument("--printer-name", default=d.printer_name, metavar="NAME",
                   help="short, e.g. 'Voron 2.4'; prompts say 'this NAME', the OpenRouter key is labelled with it")
    p.add_argument("--settings-url", default="", metavar="URL",
                   help="the host's page that turns the assistant on and sets its model API")
    p.add_argument("--settings-label", default="", metavar="TEXT", help="that page's name, for the link")
    p.add_argument("--plugin", action="append", default=[], metavar="FILE",
                   help="a Python file with register(ctx); repeat for more")
    p.add_argument("--plugins-d", default="", metavar="DIR",
                   help="a folder of plugins (*.py, drop-ins), loaded in name order")
    p.add_argument("--llm-url", default="", metavar="URL", help="an OpenAI-compatible API")
    p.add_argument("--llm-key", default=os.environ.get("AI_ASSISTANT_LLM_KEY", ""), metavar="KEY",
                   help="its key (or AI_ASSISTANT_LLM_KEY)")
    p.add_argument("--llm-model", default="", metavar="MODEL")
    p.add_argument("--turn-timeout", type=int, default=d.turn_timeout, metavar="SECONDS")
    p.add_argument("--max-chats", type=int, default=d.max_chats, metavar="N", help="chats kept (at least 1)")
    return p


def from_args(argv=None):
    a = parser().parse_args(argv)
    host, _, port = a.listen.rpartition(":")
    url = a.llm_url.strip().rstrip("/")
    if url and not a.llm_model:
        parser().error("--llm-url needs --llm-model")
    return Config(listen_host=host or "127.0.0.1", listen_port=int(port), moonraker_url=a.moonraker,
                  moonraker_socket=a.moonraker_socket, moonraker_db=a.moonraker_db, web_url=a.web.rstrip("/"),
                  cameras=dict(a.camera), state_dir=a.state_dir, user_dir=a.user_dir, logs_dir=a.logs_dir,
                  llms_dir=a.docs, llms_d_dir=a.docs_d, prompt_file=a.prompt, printer_name=a.printer_name,
                  settings_url=a.settings_url, settings_label=a.settings_label,
                  plugins=a.plugin, plugins_d_dir=a.plugins_d, llm_url=url, llm_key=a.llm_key, llm_model=a.llm_model if url else "",
                  turn_timeout=a.turn_timeout, max_chats=max(1, a.max_chats))
