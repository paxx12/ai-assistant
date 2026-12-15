# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""The Claude Desktop extension (.mcpb, https://github.com/anthropics/mcpb): a zip of
`manifest.json` and a small Node bridge from stdio to the printer's MCP endpoint.
Built on request so the printer URL field is prefilled with the address the user is on.
It never contains the access token: Claude Desktop asks for it and keeps it itself."""

import io
import json
import zipfile

from .config import PACKAGE_DIR

MCPB_DIR = PACKAGE_DIR / "mcpb"
_STAMP = (2026, 1, 1, 0, 0, 0)


def build(origin):
    manifest = json.loads((MCPB_DIR / "manifest.json").read_text())
    manifest["user_config"]["printer_url"]["default"] = origin + "/assistant/api/mcp"
    files = [("manifest.json", json.dumps(manifest, indent=2) + "\n"),
             ("server/index.js", (MCPB_DIR / "server" / "index.js").read_text())]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files:
            info = zipfile.ZipInfo(name, _STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, text)
    return buf.getvalue()
