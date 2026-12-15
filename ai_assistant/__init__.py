# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""ai-assistant: an "Ask AI" chat for Klipper printers.

The browser runs the chat: each step goes through this daemon, which calls the
model API and runs the printer tools. The same tools are an MCP server for an
agent on a computer. They reach the printer through Moonraker and enforce what
the model may change.
"""

__version__ = "0.1.0"
