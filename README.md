# ai-assistant

"Ask AI" for Klipper printers: a chat panel for the printer's web interface and
an MCP server, both using the same set of printer tools. It needs Python 3.11 or
newer and nothing outside the standard library.

- **Chat:** the browser runs the conversation. Each step goes through the
  daemon, which calls an OpenAI-compatible model API and runs the tools.
- **MCP:** an agent on a computer (Claude Code, Codex, Claude Desktop,
  opencode) uses the same tools at `/assistant/api/mcp`.
- **Limits:** tools change the current print only, unless the user confirms a
  lasting change. Risky G-code and every lasting change wait for Confirm in the
  panel.

## Layout

| Path | What |
| --- | --- |
| `ai_assistant/` | the daemon (`python3 -m ai_assistant`) |
| `ai_assistant/web/` | the panel: `index.html`, `chat.js`, `chat.css`, `setup.js` |
| `ai_assistant/prompt.md` | the built-in rules, unless the host gives `--prompt` |
| `ai_assistant/templates/` | first-start `prompt.md` and `notes.md` for the owner |
| `ai_assistant/mcpb/` | the Claude Desktop extension the panel offers |
| `tests/` | `make test` |
| `dev/` | `make dev`: the panel without a printer |

## Install

```sh
make install DESTDIR=/path/to/rootfs PREFIX=/usr/local
```

This installs the package in `PREFIX/share/ai-assistant` and the
`ai-assistant` command in `PREFIX/bin`.

## Command line

The host decides every setting; the daemon reads no file of its own.

```sh
ai-assistant --state-dir /var/lib/ai-assistant --user-dir ~/printer_data/config/ai-assistant \
  --moonraker http://127.0.0.1:7125 --web http://127.0.0.1 \
  --camera internal=http://127.0.0.1/webcam/snapshot.jpg \
  --docs /usr/share/my-printer/llms --plugins-d /usr/share/my-printer/plugins.d \
  --llm-url https://openrouter.ai/api/v1 --llm-key sk-... --llm-model openrouter/free
```

| Option | Default | What |
| --- | --- | --- |
| `--listen HOST:PORT` | `127.0.0.1:9092` | where the daemon listens |
| `--moonraker URL` | `http://127.0.0.1:7125` | Moonraker |
| `--moonraker-socket PATH` | none | Moonraker's unix socket, for calls it refuses over HTTP (emergency stop) |
| `--moonraker-db PATH` | none | Moonraker's database, read for its API key when "Require Login" is on |
| `--web URL` | `http://127.0.0.1` | the web server in front of Moonraker; `api_request` goes through it |
| `--camera NAME=URL` | none | a snapshot URL; repeat for more cameras. No camera: no snapshot tool |
| `--state-dir DIR` | required | chats, images, the provider and its keys |
| `--user-dir DIR` | required | the owner's `prompt.md` (instructions) and `notes.md` |
| `--logs-dir DIR` | none | `klippy.log` and `moonraker.log`, for `read_log` |
| `--docs DIR` | none | `llms.txt` and the documents it links |
| `--docs-d DIR` | none | feature documents (drop-ins), listed under Features in `llms.txt` |
| `--prompt FILE` | `ai_assistant/prompt.md` | the built-in rules |
| `--printer-name NAME` | `3D printer` | a short name, such as `Voron 2.4`: prompts say "this NAME", and the OpenRouter key is labelled `Ask AI: NAME (address)` |
| `--settings-url URL`, `--settings-label TEXT` | none | the host's page for these settings; the panel links it |
| `--max-chats N` | `50` | chats kept, shared by every browser; at the limit the panel asks which one to replace |
| `--plugin FILE` | none | a host plugin; repeat for more |
| `--plugins-d DIR` | none | a folder of plugins (`*.py`), loaded after `--plugin` in name order; one that fails is left out and logged |
| `--llm-url URL`, `--llm-key KEY`, `--llm-model MODEL` | none | the model API. Without it, the user connects a provider in the panel. `AI_ASSISTANT_LLM_KEY` also sets the key |

A key given with `--llm-key` is visible to every local user in the process
list; use `AI_ASSISTANT_LLM_KEY` where that matters.

## Host integration

The host's web server publishes the daemon and the panel, behind the web
interface's login, under `/assistant/`:

| Path | Served from |
| --- | --- |
| `/assistant/` | `SHAREDIR/ai_assistant/web/` (static) |
| `/assistant/api/` | the daemon, `/api/` (behind the login; streaming, no buffering) |
| `/assistant/llms.txt` | the daemon, `/llms.txt` (the index with the Features section) |
| `/assistant/llms/` | `--docs` (static) |
| `/assistant/llms.d/` | `--docs-d` (static) |

The panel can run on its own at `/assistant/`. To embed it in another page,
the host injects a script that opens `/assistant/?embed=1` in an iframe and
defines `window.__askAI` in that page. The panel calls:

| Function | What |
| --- | --- |
| `context()` | the page the user is on: `{app, path, route, url, title, headings, dialog, selection, text}` |
| `close()` | close the panel |
| `state()` | `{width, narrow, pinned}`; `pin(on)` pins it beside the page |
| `busy(on)` | an answer runs: the page asks before it is left |

## Plugins

A plugin adds what one printer or firmware has beyond plain Klipper: its
tools, its API endpoints, the commands that move the toolhead, a check that a
camera is on, the rule for drop-ins with `requires:`, and the filament of each
tool (`query_objects` and `filament`: the status shows it, its `summary` goes
into every message, its `hotend_range` bounds the temperature tool). See
[`ai_assistant/plugins.py`](ai_assistant/plugins.py).

A firmware with several features can give each its own plugin in the
`--plugins-d` folder, next to its documents in `--docs-d`. A plugin's tools
are offered to the chat and to agents over MCP alike.

```python
def register(ctx):
    ctx.add_motion_commands("T0", "T1")
    ctx.add_endpoint("GET", r"/my-api/settings", "the printer's settings")

    def load_filament(tool):
        ctx.confirm(f"Load filament on T{tool}?")
        ctx.act(lambda: ctx.gcode(f"LOAD_FILAMENT T={tool}", timeout=600))
        return "loaded"

    ctx.add_tool("load_filament", "confirm", "Load filament on a tool.",
                 {"tool": {"type": "integer"}}, ["tool"], load_filament)
```

Tiers: `read` (no card), `print` (current print only, reverted at its end),
`confirm` and `persistent` (the user confirms).

## Development

```sh
make test
make dev        # http://127.0.0.1:8099/assistant/
python3 dev/dev_server.py --fake-provider --api --inject /path/to/inject.js
```

## License

Copyright (c) 2026 @paxx12. Licensed under
[CC BY-NC-ND 4.0](https://creativecommons.org/licenses/by-nc-nd/4.0/), see
[LICENSE](LICENSE): you may share exact copies, with credit and not for money;
you may not share changed versions.

The author also asks, beyond the license, that this code and its design are not
used to build or train other assistants, by people or by AI agents. See
[AGENTS.md](AGENTS.md).
