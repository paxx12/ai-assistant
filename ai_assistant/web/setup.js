// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12
//
// The setup views of the Ask AI panel: connecting a model provider, and the
// instructions for an agent on a computer (MCP). Keys are sent to the daemon and never shown again:
// the daemon only says whether one is set.
(function () {
  'use strict';

  var FACTS = {
    openrouter: 'Free models on OpenRouter allow 20 requests per minute and 50 per day, or 1000 per day after you have bought at least 10 credits. One question can use several requests: every tool call the assistant makes is another one.',
    gemini: 'On the free tier Google may use your content, camera images included, to improve its products, and people may review it. Google’s terms restrict apps offered to users in the EEA, the UK and Switzerland to paid services.',
    groq: 'Groq’s free tier has daily token limits, and most of its models cannot read camera images.',
    custom: 'Any server with an OpenAI-compatible /chat/completions API, for example Ollama on a computer in your network (http://192.168.x.x:11434/v1). The key is optional. A key you enter is only sent to this URL.'
  };

  function el(tag, cls, html) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (html != null) e.innerHTML = html;
    return e;
  }

  function init(root, ctx) {
    var api = ctx.api, esc = ctx.esc;
    var state = null, showOthers = false, signin = null, models = null, message = '', busy = false;

    function load() {
      return api('GET', '/setup').then(function (s) { state = s; render(); return s; })
        .catch(function (e) { message = e.message; render(); });
    }

    function act(name, body) {
      busy = true; message = ''; render();
      return api('POST', '/setup/' + name, body || {}).then(function (r) {
        busy = false;
        if (r && r.providers) state = r;
        return r;
      }).catch(function (e) { busy = false; message = e.message; render(); throw e; });
    }

    function done() { render(); if (ctx.onChange) ctx.onChange(state); }

    function provider(id) { return (state.providers || []).filter(function (p) { return p.id === id; })[0] || {}; }

    function keyCard(id, title) {
      var p = provider(id);
      var card = el('details', 'card');
      card.innerHTML = '<summary>' + esc(title) + (p.key_set ? ' <span class="muted">(key set)</span>' : '') + '</summary>' +
        '<p class="muted">' + esc(FACTS[id]) + '</p>' +
        (id === 'custom' ? '<label>Base URL<input type="url" data-f="url" placeholder="http://192.168.1.20:11434/v1" autocomplete="off" value="' + esc(state.custom_url || '') + '"></label>' : '') +
        '<label>API key' + (id === 'custom' ? ' (optional)' : '') + '<input type="password" data-f="key" autocomplete="off" placeholder="' + (p.key_set ? 'set; enter a new one to replace it' : 'paste the key') + '"></label>' +
        '<div class="row"><button type="button" class="primary" data-a="save">Use ' + esc(title) + '</button></div>';
      card.querySelector('[data-a=save]').addEventListener('click', function () {
        var url = card.querySelector('[data-f=url]'), key = card.querySelector('[data-f=key]').value.trim();
        act('provider', { provider: id, custom_url: url ? url.value.trim() : undefined }).then(function () {
          return key ? act('key', { provider: id, key: key }) : null;
        }).then(function () { models = null; done(); }).catch(function () {});
      });
      return card;
    }

    function openrouterCard() {
      var card = el('div', 'card main');
      card.innerHTML = '<button type="button" class="primary big" data-a="start"' + (busy ? ' disabled' : '') + '>Connect OpenRouter</button>' +
        '<p class="muted">' + esc(FACTS.openrouter) + '</p>';
      card.querySelector('[data-a=start]').addEventListener('click', function () {
        var tab = window.open('about:blank', '_blank');  // opened on the click, filled when the URL arrives
        act('openrouter/start').then(function (r) {
          signin = { url: r.url };
          if (tab) { tab.opener = null; tab.location = r.url; }
          render();
        }).catch(function () { if (tab) tab.close(); });
      });
      if (signin) {
        var box = el('div', 'signin', '<p>OpenRouter opened in a new tab. Sign in, allow the access and copy the code it shows. ' +
          '<a href="' + esc(signin.url) + '" target="_blank" rel="noopener">Open it again</a></p>' +
          '<label>Code<input type="text" data-f="code" autocomplete="off" spellcheck="false" placeholder="paste the code"></label>' +
          '<div class="row"><button type="button" class="primary" data-a="finish">Finish</button></div>');
        box.querySelector('[data-a=finish]').addEventListener('click', function () {
          act('openrouter/exchange', { code: box.querySelector('[data-f=code]').value }).then(function () {
            signin = null; models = null; done();
          }).catch(function () { signin = null; render(); });
        });
        card.appendChild(box);
      }
      return card;
    }

    function modelCard() {
      var card = el('div', 'card');
      var p = provider(state.provider);
      card.innerHTML = '<h3>Model</h3><label>Model name<input type="text" data-f="model" list="models" autocomplete="off" spellcheck="false" value="' + esc(state.model || '') + '"></label>' +
        '<datalist id="models"></datalist>' +
        '<label>Camera images<select data-f="images"><option value="auto">Automatic</option><option value="yes">The model understands images</option><option value="no">The model does not understand images</option></select></label>' +
        '<div class="row"><button type="button" data-a="list">Show available models</button><button type="button" class="primary" data-a="save">Save model</button></div>' +
        '<div class="muted models-note"></div>';
      var sel = card.querySelector('[data-f=images]');
      sel.value = state.images === true ? 'yes' : state.images === false ? 'no' : 'auto';
      var list = card.querySelector('#models'), note = card.querySelector('.models-note');
      function fill() {
        list.innerHTML = '';
        (models || []).forEach(function (m) {
          var o = document.createElement('option');
          o.value = m.id;
          o.textContent = [m.free ? 'free' : '', m.tools ? 'tools' : (m.tools === false ? 'no tools' : ''), m.images ? 'images' : ''].filter(Boolean).join(', ');
          list.appendChild(o);
        });
        if (models) note.textContent = models.length + ' models; free ones that support tools come first. You can also type any model name.';
      }
      fill();
      card.querySelector('[data-a=list]').addEventListener('click', function () {
        note.textContent = 'Loading…';
        api('GET', '/setup/models').then(function (r) { models = r.models; fill(); }).catch(function (e) { note.textContent = e.message; });
      });
      card.querySelector('[data-a=save]').addEventListener('click', function () {
        var v = sel.value;
        act('model', { model: card.querySelector('[data-f=model]').value }).then(function () {
          return act('images', { images: v === 'auto' ? null : v === 'yes' });
        }).then(function () { done(); }).catch(function () {});
      });
      return card;
    }

    function render() {
      root.innerHTML = '';
      if (!state) { root.appendChild(el('p', 'muted', esc(message || 'Loading…'))); return; }
      var connected = state.configured;
      root.appendChild(el('h2', null, connected ? 'AI provider' : 'Connect an AI provider'));
      if (!connected) {
        root.appendChild(el('p', 'muted', 'The assistant needs a model provider. Your messages, the text of the page you are on and any camera image you ask about are sent to it.'));
      } else {
        var cur = provider(state.provider);
        var c = el('div', 'card', '<div><strong>' + esc(cur.label || state.provider) + '</strong> is connected' +
          (cur.base_url ? ' <span class="muted">(' + esc(cur.base_url) + ')</span>' : '') + '.</div>' +
          '<div class="row"><button type="button" data-a="disc">Disconnect</button><button type="button" data-a="other">Use another provider</button></div>');
        c.querySelector('[data-a=disc]').addEventListener('click', function () {
          act('disconnect', {}).then(function () { models = null; showOthers = false; done(); }).catch(function () {});
        });
        c.querySelector('[data-a=other]').addEventListener('click', function () { showOthers = !showOthers; render(); });
        root.appendChild(c);
        root.appendChild(modelCard());
      }
      if (!connected || showOthers) {
        root.appendChild(openrouterCard());
        root.appendChild(el('h3', null, 'Other providers'));
        root.appendChild(keyCard('gemini', 'Google Gemini'));
        root.appendChild(keyCard('groq', 'Groq'));
        root.appendChild(keyCard('custom', 'Your own server'));
      }
      if (message) root.appendChild(el('div', 'err', esc(message)));
    }

    return { load: load };
  }

  // Copy text with the clipboard API where the page allows it (the printer UI is plain
  // http, where it is usually missing); otherwise select the text in `source` and use
  // execCommand. `say` shows the result.
  function copyText(text, source, say) {
    function done(ok) { say(ok ? 'Copied.' : 'Select and copy (Ctrl+C).'); }
    function fallback() {
      var el = source;
      var temp = null;
      if (!el) {
        temp = document.createElement('textarea');
        temp.value = text;
        temp.style.cssText = 'position:fixed;left:-9999px;top:0';
        document.body.appendChild(temp);
        el = temp;
      }
      el.focus();
      el.select();
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      if (temp) document.body.removeChild(temp);
      return ok;
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(fallback()); });
    } else {
      done(fallback());
    }
  }

  // ---- the MCP clients: an agent on your computer -------------------------------------------------

  var CHROME = 'Claude in Chrome cannot use the printer’s tools. It can operate this web page, without the assistant’s limits and confirmations.';

  // The access token, shared by every client: Moonraker's API key, only after Show.
  function tokenState(ctx) {
    var st = { value: '', fields: [], onChange: [] };
    st.set = function (v) {
      st.value = v;
      st.fields.forEach(function (f) { f.type = v ? 'text' : 'password'; f.value = v; });
      st.onChange.forEach(function (fn) { fn(v); });
    };
    st.load = function (say) {
      return ctx.api('POST', '/mcp-token', {}).then(function (d) {
        if (!d.token) { say('Moonraker has no API key to show: no token is needed, or it is not readable here.'); return; }
        st.set(d.token);
      }, function (e) { say(e.message); });
    };
    return st;
  }

  function tokenBox(st, ctx, why) {
    var box = el('div', 'token', '<h3>Access token</h3><p class="muted">' + why + ' It is Moonraker’s API key; it is not in the prompt or the extension.</p>' +
      '<div class="row"><input type="password" readonly spellcheck="false" aria-label="Access token" placeholder="hidden">' +
      '<button type="button" data-a="show">Show</button><button type="button" data-a="copy" disabled>Copy</button></div>' +
      '<p class="muted" role="status"></p>');
    var field = box.querySelector('input'), show = box.querySelector('[data-a=show]'),
      copy = box.querySelector('[data-a=copy]'), note = box.querySelector('[role=status]');
    st.fields.push(field);
    st.onChange.push(function (v) { show.textContent = v ? 'Hide' : 'Show'; copy.disabled = !v; });
    show.addEventListener('click', function () {
      note.textContent = '';
      if (st.value) st.set(''); else st.load(function (t) { note.textContent = t; });
    });
    copy.addEventListener('click', function () { copyText(st.value, field, function (t) { note.textContent = t; }); });
    return box;
  }

  // The prompt, fetched once and shown in a box with a Copy button for every client.
  function promptState(ctx) {
    var st = { text: '', boxes: [], loading: false };
    st.load = function () {
      if (st.text || st.loading) return;
      st.loading = true;
      st.boxes.forEach(function (b) { b.note.textContent = 'Loading...'; });
      ctx.api('GET', '/mcp-prompt?origin=' + encodeURIComponent(location.origin)).then(function (d) {
        st.text = d.prompt;
        st.boxes.forEach(function (b) { b.area.value = d.prompt; b.copy.disabled = false; b.note.textContent = ''; });
      }, function (e) {
        st.loading = false;
        st.boxes.forEach(function (b) { b.note.textContent = e.message; });
      });
    };
    return st;
  }

  function promptBox(st, intro, heading) {
    var box = el('div', 'prompt', '<h3>' + (heading || 'Prompt') + '</h3><p class="muted">' + intro + '</p>' +
      '<textarea class="mcp-prompt" rows="6" readonly spellcheck="false" aria-label="Prompt for your agent"></textarea>' +
      '<div class="row"><button type="button" class="primary" disabled>Copy</button><span class="muted" role="status"></span></div>');
    var b = { area: box.querySelector('textarea'), copy: box.querySelector('button'), note: box.querySelector('[role=status]') };
    st.boxes.push(b);
    b.copy.addEventListener('click', function () { copyText(b.area.value, b.area, function (t) { b.note.textContent = t; }); });
    b.area.addEventListener('focus', function () { b.area.select(); });
    return box;
  }

  function copyButton(label, text, note, after) {
    var b = el('button', null, label);
    b.type = 'button';
    b.addEventListener('click', function () {
      copyText(typeof text === 'function' ? text() : text, null, function (m) { note.textContent = after && m === 'Copied.' ? after : m; });
    });
    return b;
  }

  function clientTabs(panels, ctx) {
    var url = location.origin + '/assistant/api/mcp';
    var token = tokenState(ctx), prompt = promptState(ctx);
    var addr = '<p class="muted">MCP address: <code>' + ctx.esc(url) + '</code></p>';
    var foot = '<p class="muted foot">' + CHROME + '</p>';

    // Claude Desktop
    var d = panels.desktop;
    d.appendChild(el('p', null, 'Runs on your computer, so it can reach the printer on your network. Claude Desktop’s custom connectors are called from Anthropic’s cloud and cannot.'));
    d.appendChild(el('div', null, addr));
    var dn = el('p', 'muted'); dn.setAttribute('role', 'status');
    var dl = el('div', 'row');
    var dbtn = el('button', 'primary', 'Download extension'); dbtn.type = 'button';
    dbtn.addEventListener('click', function () {
      dn.textContent = 'Preparing the extension...';
      ctx.download('/printer.mcpb?origin=' + encodeURIComponent(location.origin), 'printer.mcpb').then(
        function () { dn.textContent = 'Downloaded. Open the file to install it in Claude Desktop.'; },
        function (e) { dn.textContent = e.message; });
    });
    dl.appendChild(dbtn); d.appendChild(dl); d.appendChild(dn);
    d.appendChild(el('p', 'muted', 'Open the file (or Settings &gt; Extensions), check the printer URL, and paste the access token below if Require Login is on. Needs Node.js 18 or newer, which Claude Desktop includes.'));
    d.appendChild(tokenBox(token, ctx, 'Only needed for the install dialog when &ldquo;Require Login&rdquo; is on in Moonraker.'));
    d.appendChild(promptBox(prompt, 'Claude Desktop offers it as the &ldquo;Printer assistant&rdquo; prompt in the attachment menu. Or paste it into a Claude project’s instructions.'));
    d.appendChild(el('div', null, foot));

    // Claude Code
    var c = panels.code;
    c.appendChild(el('div', null, addr));
    var cn = el('p', 'muted'); cn.setAttribute('role', 'status');
    var cr = el('div', 'row');
    cr.appendChild(copyButton('Copy command', function () {
      return 'claude mcp add --transport http printer ' + url + ' --header "X-Api-Key: ' + (token.value || '<key>') + '"';
    }, cn));
    c.appendChild(cr); c.appendChild(cn);
    c.appendChild(el('p', 'muted', 'Leave the header out when no login is needed. Claude Code reads the server’s instructions by itself and lists the prompt as the slash command <code>/mcp__printer__printer_assistant</code>.'));
    c.appendChild(tokenBox(token, ctx, 'Only needed when &ldquo;Require Login&rdquo; is on in Moonraker; Show puts it into the copied command.'));
    c.appendChild(promptBox(prompt, 'The same text, if you want to paste it.'));
    c.appendChild(el('div', null, foot));

    // Codex
    var x = panels.codex;
    x.appendChild(el('div', null, addr));
    var xn = el('p', 'muted'); xn.setAttribute('role', 'status');
    var xr = el('div', 'row');
    xr.appendChild(copyButton('Copy config', '[mcp_servers.printer]\nurl = "' + url + '"\nenv_http_headers = { "X-Api-Key" = "PRINTER_MCP_TOKEN" }\n', xn,
      'Copied. Add it to ~/.codex/config.toml and set the environment variable PRINTER_MCP_TOKEN to the access token if Require Login is on.'));
    var hv = copyButton('Copy config with the token', function () {
      return '[mcp_servers.printer]\nurl = "' + url + '"\nhttp_headers = { "X-Api-Key" = "' + token.value + '" }\n';
    }, xn);
    hv.hidden = true;
    token.onChange.push(function (v) { hv.hidden = !v; });
    xr.appendChild(hv); x.appendChild(xr); x.appendChild(xn);
    x.appendChild(el('p', 'muted', 'The Codex app, CLI and IDE extension share <code>~/.codex/config.toml</code>. In the app you can use Settings &gt; MCP servers &gt; Add server instead:'));
    x.appendChild(el('ul', 'facts', '<li>Name: <code>printer</code></li><li>Type: Streamable HTTP</li><li>URL: <code>' + ctx.esc(url) + '</code></li><li>Header: <code>X-Api-Key</code> with the token</li>'));
    x.appendChild(el('p', 'muted', 'Plain http to a printer on your network is not tested with Codex.'));
    x.appendChild(tokenBox(token, ctx, 'Only needed when &ldquo;Require Login&rdquo; is on in Moonraker. Set it as <code>PRINTER_MCP_TOKEN</code>.'));
    x.appendChild(promptBox(prompt, 'Codex has no per-server instructions: paste this as the first message, or into a project’s <code>AGENTS.md</code>.'));
    x.appendChild(el('div', null, foot));

    // opencode (opencode.ai/docs/mcp-servers, /docs/config, /docs/rules)
    var o = panels.opencode;
    o.appendChild(el('div', null, addr));
    var on = el('p', 'muted'); on.setAttribute('role', 'status');
    var json = function (tokenText) {
      return '{\n  "$schema": "https://opencode.ai/config.json",\n  "mcp": {\n    "servers": {\n      "printer": {\n        "type": "remote",\n' +
        '        "url": "' + url + '",\n        "oauth": false,\n        "headers": { "X-Api-Key": "' + tokenText + '" }\n      }\n    }\n  }\n}\n';
    };
    var orow = el('div', 'row');
    orow.appendChild(copyButton('Copy opencode.json', json('{env:PRINTER_MCP_TOKEN}'), on,
      'Copied. Put it in opencode.json and set the environment variable PRINTER_MCP_TOKEN to the access token if Require Login is on.'));
    var ohv = copyButton('Copy with the token', function () { return json(token.value); }, on);
    ohv.hidden = true;
    token.onChange.push(function (v) { ohv.hidden = !v; });
    orow.appendChild(ohv); o.appendChild(orow); o.appendChild(on);
    o.appendChild(el('p', 'muted', 'Save it as <code>~/.config/opencode/opencode.json</code> (every project) or <code>opencode.json</code> in a project. The token comes from the environment variable <code>PRINTER_MCP_TOKEN</code> (<code>{env:NAME}</code> substitution); <code>oauth: false</code> is needed because the access is a header. These are the layouts of the current docs, with the server under <code>mcp.servers</code>; older versions of opencode put it directly under <code>mcp</code>.'));
    o.appendChild(tokenBox(token, ctx, 'Only needed when &ldquo;Require Login&rdquo; is on in Moonraker. Set it as <code>PRINTER_MCP_TOKEN</code>; Show allows the copy with the token written into the file.'));
    o.appendChild(el('h3', null, 'Prompt'));
    o.appendChild(el('p', 'muted', 'opencode adds the instructions an MCP server sends to its system prompt, so the printer rules and the index of documents arrive by themselves once the server is connected. To load the prompt from the printer as well, its <code>instructions</code> setting accepts an https or http URL; opencode fetches it when its config loads (five seconds), which sends a request to the printer, and skips it if it cannot be fetched.'));
    var orow2 = el('div', 'row');
    orow2.appendChild(copyButton('Copy instructions line', '"instructions": ["' + url.replace('/api/mcp', '/api/mcp-prompt.md') + '"]', on));
    o.appendChild(orow2);
    o.appendChild(promptBox(prompt, 'Or paste it into <code>~/.config/opencode/AGENTS.md</code>, or the <code>AGENTS.md</code> of a project.', 'Prompt for AGENTS.md'));
    o.appendChild(el('p', 'muted note', '<strong>Not settled by opencode’s docs:</strong> whether a plain <code>http://</code> address works for a remote server, and whether the <code>X-Api-Key</code> header is accepted by this printer’s login (they show header keys and <code>Authorization</code> bearer values). The instructions URL is fetched without headers as far as the docs say, so with &ldquo;Require Login&rdquo; it is probably skipped. None of this is tested here.'));
    o.appendChild(el('p', 'muted', 'opencode’s own models (the free-tier chat models of the OpenCode Console require opencode, see opencode.ai/docs/zen) work only from opencode, so this is a way to use them with the printer.'));
    o.appendChild(el('div', null, foot));

    return { show: prompt.load };
  }

  window.AskSetup = { init: init, clientTabs: clientTabs };
})();
