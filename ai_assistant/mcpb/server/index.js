// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12
//
// stdio to streamable HTTP bridge for the printer's MCP endpoint, the server of the
// Claude Desktop extension (.mcpb). One JSON-RPC message per line on stdin goes to
// PRINTER_URL; the reply goes to stdout. Every method passes through unchanged (tools,
// prompts, resources). No packages: Node 18 or newer (global fetch).
//
//   PRINTER_URL    e.g. http://printer.local/assistant/api/mcp
//   PRINTER_TOKEN  Moonraker API key, only when "Require Login" is on (optional)

'use strict';

const readline = require('readline');

const URL_ = process.env.PRINTER_URL || '';
const TOKEN = (process.env.PRINTER_TOKEN || '').trim();
// A confirmation or question can wait for the user at the printer.
const TIMEOUT_MS = 10 * 60 * 1000;

function send(message) {
  process.stdout.write(JSON.stringify(message) + '\n');
}

function fail(message, text, code) {
  if (message && typeof message === 'object' && message.id !== undefined && message.id !== null) {
    send({ jsonrpc: '2.0', id: message.id, error: { code: code || -32603, message: text } });
  } else {
    process.stderr.write(text + '\n');
  }
}

// A streamable HTTP server may answer with one JSON body or an event stream.
function parseBody(contentType, text) {
  if (!text.trim()) return [];
  if (contentType.indexOf('text/event-stream') !== -1) {
    const out = [];
    text.split(/\r?\n\r?\n/).forEach(function (event) {
      const data = event.split(/\r?\n/).filter(function (l) { return l.indexOf('data:') === 0; })
        .map(function (l) { return l.slice(5).replace(/^ /, ''); }).join('\n');
      if (data) out.push(JSON.parse(data));
    });
    return out;
  }
  const parsed = JSON.parse(text);
  return Array.isArray(parsed) ? parsed : [parsed];
}

async function forward(message) {
  const headers = { 'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream' };
  if (TOKEN) headers['X-Api-Key'] = TOKEN;
  let res;
  try {
    res = await fetch(URL_, {
      method: 'POST', headers: headers, body: JSON.stringify(message), signal: AbortSignal.timeout(TIMEOUT_MS)
    });
  } catch (e) {
    const why = e && e.cause && e.cause.code ? e.cause.code : (e && e.name === 'TimeoutError' ? 'timeout' : String(e && e.message || e));
    return fail(message, 'The printer is not reachable at ' + URL_ + ' (' + why + '). Check that it is on, ' +
      'that this computer is on the same network, and the printer URL in the extension settings.');
  }
  if (res.status === 401 || res.status === 403) {
    return fail(message, 'The printer refused the access token (HTTP ' + res.status + '). With "Require Login" on, ' +
      'paste the Moonraker API key in the extension settings.', -32001);
  }
  const text = await res.text();
  if (!res.ok) {
    return fail(message, 'The printer answered HTTP ' + res.status + ': ' + text.replace(/\s+/g, ' ').slice(0, 200));
  }
  let replies;
  try {
    replies = parseBody(res.headers.get('content-type') || '', text);
  } catch (e) {
    return fail(message, 'The printer sent a reply that is not JSON-RPC: ' + text.replace(/\s+/g, ' ').slice(0, 200));
  }
  replies.forEach(send);
}

if (!/^https?:\/\//.test(URL_)) {
  process.stderr.write('PRINTER_URL is not set or not an http(s) address.\n');
  process.exit(2);
}

// Requests are handled one after the other, in order.
let chain = Promise.resolve();
const rl = readline.createInterface({ input: process.stdin, terminal: false });
rl.on('line', function (line) {
  line = line.trim();
  if (!line) return;
  let message;
  try { message = JSON.parse(line); } catch (e) { return; }
  chain = chain.then(function () { return forward(message); }).catch(function (e) { fail(message, String(e)); });
});
rl.on('close', function () { chain.then(function () { process.exit(0); }); });
