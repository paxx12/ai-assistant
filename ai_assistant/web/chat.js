// SPDX-License-Identifier: CC-BY-NC-ND-4.0
// SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12
//
// The Ask AI panel. Talks to /assistant/api/ (the printer-ai-assistant
// daemon behind Moonraker's login) and, when embedded by inject.js, reads the
// host page's context from window.parent.__askAI.
(function () {
  'use strict';
  var API = '/assistant/api';
  var embedded = window.parent !== window;
  var $ = function (id) { return document.getElementById(id); };
  var log = $('log'), input = $('input'), form = $('form'), sendBtn = $('send'), stopBtn = $('stop');

  var sessionId = localStorage.getItem('ask-ai-session') || newSession();
  var lastSeq = 0, busy = false, current = null, status = {}, question = null;
  var instance = null, lastUserText = '';  // the assistant's run (changes when it restarts); for Retry
  var nowBtn = $('now');
  var usage = null, models = null, modelsLoading = null;
  var view = 'chat', settingsReady = false, settingsOpen = location.hash === '#provider', setup = null;

  function newSession() {
    var id = 'web-' + Array.from(crypto.getRandomValues(new Uint8Array(12)))
      .map(function (b) { return b.toString(16).padStart(2, '0'); }).join('');
    return id;  // remembered when its first message is sent, so an empty chat is never stored
  }

  function remember() { localStorage.setItem('ask-ai-session', sessionId); }

  // The web interface's login token (Fluidd and Mainsail keep it in localStorage), if any.
  function authHeaders() {
    var key = 'user-token-' + location.host.replace(/[^a-zA-Z0-9]/g, '_');
    var token = localStorage.getItem(key);
    if (!token) {
      for (var i = 0; i < localStorage.length; i++) {
        var k = localStorage.key(i);
        if (k && k.indexOf('user-token-') === 0 && localStorage.getItem(k)) { token = localStorage.getItem(k); break; }
      }
    }
    return token ? { Authorization: 'Bearer ' + token } : {};
  }

  function api(method, path, body) {
    var headers = authHeaders();
    // The daemon refuses anything but JSON (a cross-site form post cannot send it).
    if (method !== 'GET') headers['Content-Type'] = 'application/json';
    return fetch(API + path, { method: method, headers: headers, body: method !== 'GET' ? JSON.stringify(body || {}) : undefined })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (data) {
          if (!r.ok) { var err = new Error(data.error || (r.status === 401 ? 'Please log in to the web interface first.' : 'HTTP ' + r.status)); err.data = data; throw err; }
          return data;
        });
      });
  }


  // A file from the daemon, saved with the browser's own authentication.
  function download(path, name) {
    return fetch(API + path, { headers: authHeaders() }).then(function (r) {
      if (!r.ok) throw new Error(r.status === 401 ? 'Please log in to the web interface first.' : 'HTTP ' + r.status);
      return r.blob();
    }).then(function (blob) {
      var a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = name;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
    });
  }

  // Match the host page: dark or light.
  function matchTheme() {
    try {
      var doc = window.parent.document;
      var els = [doc.querySelector('.v-application'), doc.querySelector('.v-main, main'), doc.body, doc.documentElement];
      for (var i = 0; i < els.length; i++) {
        if (!els[i]) continue;
        var rgb = (getComputedStyle(els[i]).backgroundColor.match(/\d+(\.\d+)?/g) || []).map(Number);
        if (rgb.length < 3 || (rgb.length >= 4 && rgb[3] === 0)) continue;  // transparent: look further out
        var lum = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
        document.documentElement.dataset.theme = lum < 128 ? 'dark' : 'light';
        return;
      }
    } catch (e) {}
  }

  function pageContext() {
    try { return window.parent.__askAI ? window.parent.__askAI.context() : null; } catch (e) { return null; }
  }

  // ---- rendering ------------------------------------------------------------------

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  // Links: [text](url) and bare http(s) addresses. A page of this printer (a path such
  // as /config/) opens in this window, where the panel stays; other sites in a
  // new tab. Code spans are left as they are.
  function link(href, text) {
    var local = href.charAt(0) === '/' && href.charAt(1) !== '/';
    return '<a href="' + href + '"' + (local ? ' target="_top"' : ' target="_blank" rel="noopener noreferrer"') + '>' + text + '</a>';
  }

  function inline(s) {
    return s.split(/(`[^`]+`)/).map(function (part, i) {
      if (i % 2) return '<code>' + part.slice(1, -1) + '</code>';
      var links = [];
      part = part.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+|\/[^\s)]*)\)/g, function (m, text, href) {
        links.push(link(href, text));
        return '\u0000' + (links.length - 1) + '\u0000';
      }).replace(/(^|[\s(])(https?:\/\/[^\s<)]+[^\s<).,;:!?'"])/g, function (m, pre, href) {
        links.push(link(href, href));
        return pre + '\u0000' + (links.length - 1) + '\u0000';
      });
      return part
        .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
        .replace(/(^|[\s(])\*([^*\s][^*]*)\*/g, '$1<em>$2</em>')
        .replace(/\u0000(\d+)\u0000/g, function (m, n) { return links[+n]; });
    }).join('');
  }

  function markdown(src) {
    var out = [], parts = String(src).split(/```[^\n]*\n?/);
    parts.forEach(function (part, i) {
      if (i % 2) { out.push('<pre><code>' + esc(part.replace(/\n$/, '')) + '</code></pre>'); return; }
      var list = null, table = null;
      // Models often put blank lines between table rows: join them.
      var lines = esc(part).split(/\n/).filter(function (line, k, all) {
        if (line.trim()) return true;
        var prev = all[k - 1], next = all.slice(k + 1).find(function (l) { return l.trim(); });
        return !(prev && /^\s*\|/.test(prev) && next && /^\s*\|/.test(next));
      });
      function cells(line) {
        return line.trim().replace(/^\|/, '').replace(/\|$/, '').split(/(?<!\\)\|/).map(function (c) { return c.trim(); });
      }
      function flushTable() {
        if (!table) return;
        var rows = table, head = null;
        if (rows.length > 1 && /^\s*\|?\s*:?-{2,}/.test(rows[1])) { head = cells(rows[0]); rows = rows.slice(2); }
        var html = '<div class="table"><table>';
        if (head) html += '<thead><tr>' + head.map(function (c) { return '<th>' + inline(c) + '</th>'; }).join('') + '</tr></thead>';
        html += '<tbody>' + rows.map(function (r) {
          return '<tr>' + cells(r).map(function (c) { return '<td>' + inline(c) + '</td>'; }).join('') + '</tr>';
        }).join('') + '</tbody></table></div>';
        out.push(html);
        table = null;
      }
      lines.forEach(function (line) {
        if (/^\s*\|.*\|\s*$/.test(line)) {
          if (list) { out.push('</' + list.type + '>'); list = null; }
          (table = table || []).push(line);
          return;
        }
        flushTable();
        var m = line.match(/^\s*([-*]|\d+[.)])\s+(.*)$/);
        if (m) {
          var type = /\d/.test(m[1]) ? 'ol' : 'ul';
          if (!list || list.type !== type) { if (list) out.push('</' + list.type + '>'); list = { type: type }; out.push('<' + type + '>'); }
          out.push('<li>' + inline(m[2]) + '</li>');
          return;
        }
        if (list) { out.push('</' + list.type + '>'); list = null; }
        var h = line.match(/^#{1,4}\s+(.*)$/);
        if (h) out.push('<p><strong>' + inline(h[1]) + '</strong></p>');
        else if (line.trim()) out.push('<p>' + inline(line) + '</p>');
      });
      flushTable();
      if (list) out.push('</' + list.type + '>');
    });
    return out.join('');
  }

  function scroll() { log.scrollTop = log.scrollHeight; }

  function addUser(text) {
    lastUserText = text;
    log.querySelectorAll('.retry').forEach(function (b) { b.remove(); });
    var el = document.createElement('div');
    el.className = 'msg user';
    el.textContent = text;
    log.appendChild(el);
    scroll();
  }

  function addAssistant() {
    var el = document.createElement('div');
    el.className = 'msg assistant';
    el.innerHTML = '<div class="tools"></div><div class="tooldetail" hidden></div><div class="shots"></div><details class="thinking" hidden><summary>Thinking</summary><div class="th"></div></details>' +
      '<div class="body"><span class="muted dots">Thinking</span></div>';
    var det = el.querySelector('details');
    det.open = thinkingOpen();
    // Opening or closing one is remembered for the next answers.
    det.addEventListener('toggle', function () { try { localStorage.setItem('ask-ai-thinking', det.open ? '1' : '0'); } catch (e) {} });
    log.appendChild(el);
    scroll();
    return { el: el, text: '', tools: {}, frame: 0, body: el.querySelector('.body'), start: 0, thinking: '' };
  }

  function thinkingOpen() { try { return localStorage.getItem('ask-ai-thinking') === '1'; } catch (e) { return false; } }

  // The model's thinking, when it sends it: collapsed under "Thinking" unless opened.
  function addThinking(turn, text) {
    if (!text) return;
    turn.thinking += text;
    var det = turn.el.querySelector('details.thinking');
    det.hidden = false;
    det.querySelector('.th').textContent = turn.thinking;
    if (det.open) scroll();
  }

  // An answer is text, then a card (a confirmation or a question) where the model asked,
  // then more text: each part after a card goes into its own body, after the card.
  function renderSegment(turn) {
    var seg = turn.text.slice(turn.start);
    turn.body.innerHTML = seg ? markdown(seg) : (turn.start ? '' : '<span class="muted dots">Working</span>');
  }

  function renderBody(turn) {
    if (turn.frame) return;
    turn.frame = requestAnimationFrame(function () {
      turn.frame = 0;
      renderSegment(turn);
      scroll();
    });
  }

  function placeInTurn(turn, el) {
    if (turn.frame) { cancelAnimationFrame(turn.frame); turn.frame = 0; }
    renderSegment(turn);
    if (!turn.text.slice(turn.start)) turn.body.innerHTML = '';  // no text before the card
    turn.el.appendChild(el);
    var body = document.createElement('div');
    body.className = 'body';
    turn.el.appendChild(body);
    turn.body = body;
    turn.start = turn.text.length;
    scroll();
  }

  // A card of this chat goes into the answer being written, else at the end of the log.
  function placeCard(ev, el) {
    if (current && ev.session === sessionId) placeInTurn(current, el);
    else log.appendChild(el);
    scroll();
  }

  // A chip per tool call. Click it for what the model sent (input) and what came back
  // (output); one is open at a time, below the chips.
  function toolChip(turn, ev) {
    var key = ev.id || ev.name;
    var chip = turn.tools[key];
    if (!chip) {
      chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'tool run';
      chip.textContent = (ev.name || 'tool').replace(/_/g, ' ');
      chip.setAttribute('aria-expanded', 'false');
      chip.title = 'Show the input and output';
      chip._tool = { name: ev.name || 'tool', input: '', output: '' };
      chip.addEventListener('click', function () { toggleTool(turn, chip); });
      turn.el.querySelector('.tools').appendChild(chip);
      turn.tools[key] = chip;
    }
    if (ev.name && chip._tool.name === 'tool') chip._tool.name = ev.name;
    if (ev.input) chip._tool.input = ev.input;
    if (ev.output) chip._tool.output = ev.output;
    if (ev.images && ev.images.length && !chip._tool.images) {
      chip._tool.images = ev.images;
      ev.images.forEach(function (name) { addShot(turn, name, chip._tool.name); });
    }
    if (ev.phase === 'end') { chip.className = 'tool ' + (ev.error ? 'bad' : 'ok'); chip._tool.error = !!ev.error; chip._tool.done = true; }
    if (turn.openChip === chip) showTool(turn, chip);
    if (turn === current) scroll();  // a new row of chips must not hide the end of the answer
    return chip;
  }

  // Images from tools (camera snapshots): thumbnails in the answer, full size on click.
  // Loaded with the login headers, which an <img src> would not send.
  var shotCache = {};
  function imageUrl(name) {
    if (!shotCache[name]) {
      shotCache[name] = fetch(API + '/image/' + encodeURIComponent(name), { headers: authHeaders() }).then(function (r) {
        if (!r.ok) throw new Error(r.status === 404 ? 'This image is no longer kept.' : 'HTTP ' + r.status);
        return r.blob();
      }).then(function (b) { return URL.createObjectURL(b); });
      shotCache[name].catch(function () { delete shotCache[name]; });
    }
    return shotCache[name];
  }

  function addShot(turn, name, label) {
    var box = turn.el.querySelector('.shots');
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'shot';
    b.title = (label || 'image').replace(/_/g, ' ') + ': click to enlarge';
    b.setAttribute('aria-label', b.title);
    box.appendChild(b);
    imageUrl(name).then(function (url) {
      var img = document.createElement('img');
      img.alt = (label || 'image').replace(/_/g, ' ');
      img.src = url;
      img.addEventListener('load', function () { if (turn === current) scroll(); });
      b.appendChild(img);
      b.addEventListener('click', function () { showImage(url, img.alt); });
    }).catch(function (e) { b.classList.add('gone'); b.textContent = e.message; b.disabled = true; });
  }

  function showImage(url, alt) {
    var box = $('lightbox');
    box.innerHTML = '';
    var img = document.createElement('img');
    img.src = url;
    img.alt = alt;
    var close = document.createElement('button');
    close.type = 'button';
    close.className = 'x';
    close.textContent = '\u2715';
    close.setAttribute('aria-label', 'Close the image');
    box.appendChild(img);
    box.appendChild(close);
    box.hidden = false;
    close.focus();
    function done() { box.hidden = true; box.innerHTML = ''; document.removeEventListener('keydown', key, true); }
    function key(e) { if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); done(); } }
    box.onclick = done;
    document.addEventListener('keydown', key, true);
  }

  function toggleTool(turn, chip) {
    var open = turn.openChip === chip;
    if (turn.openChip) turn.openChip.setAttribute('aria-expanded', 'false');
    turn.openChip = open ? null : chip;
    if (open) { turn.el.querySelector('.tooldetail').hidden = true; return; }
    chip.setAttribute('aria-expanded', 'true');
    showTool(turn, chip);
  }

  function showTool(turn, chip) {
    var box = turn.el.querySelector('.tooldetail'), t = chip._tool;
    box.innerHTML = '';
    var head = document.createElement('div');
    head.className = 'th';
    head.textContent = t.name + (t.done ? (t.error ? ' \u2014 failed' : '') : ' \u2014 running');
    box.appendChild(head);
    [['Input', t.input || '(no arguments)'], ['Output', t.done ? (t.output || '(no output)') : '…']].forEach(function (p) {
      var h = document.createElement('div');
      h.className = 'lbl';
      h.textContent = p[0];
      var pre = document.createElement('pre');
      pre.textContent = p[1];
      box.appendChild(h);
      box.appendChild(pre);
    });
    box.hidden = false;
  }

  function finishTurn(turn, error) {
    if (!turn) return;
    if (!turn.text && !error && !turn.start) turn.body.innerHTML = '<span class="muted">(no answer)</span>';
    else if (!turn.text && error) turn.body.innerHTML = '';  // the error below says it
    else renderBody(turn);
    turn.el.querySelectorAll('.tool.run').forEach(function (c) { c.className = 'tool ok'; });
    if (error) {
      turn.el.classList.add('error');
      var e = document.createElement('div');
      e.className = 'err';
      e.innerHTML = inline(esc(error));  // links in the error can be clicked
      turn.el.appendChild(e);
      if (/free models allow/.test(error) && !$('model').disabled) {  // a model that is not free goes on now
        var m = document.createElement('button');
        m.type = 'button';
        m.className = 'retry';
        m.textContent = 'Choose a model';
        m.addEventListener('click', modelPicker);
        turn.el.appendChild(m);
      }
      if (!/^Interrupted/.test(error) && lastUserText) addRetry(turn.el, lastUserText);
    }
  }

  // Send the message of a failed or stopped answer again.
  function addRetry(el, text) {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'retry';
    b.textContent = 'Retry';
    b.title = 'Send this message again: ' + text.slice(0, 120);
    b.addEventListener('click', function () {
      if (busy) { notice('Wait for the current answer, or stop it, then Retry.'); return; }
      input.value = text;
      send(false);
    });
    el.appendChild(b);
  }

  function renderHistory(messages) {
    log.innerHTML = '';
    current = null;
    question = null;
    (messages || []).forEach(function (m) {
      if (m.role === 'user') { addUser(m.text); return; }
      if (m.role === 'notice') { notice(m.text); return; }
      var t = addAssistant();
      (m.tools || []).forEach(function (tool, i) {
        toolChip(t, { id: 'h' + i, name: tool.name, phase: 'end', error: tool.error, input: tool.input, output: tool.output,
                      images: tool.images });
      });
      addThinking(t, m.thinking);
      (m.cards || []).forEach(function (c) {  // at: where in the text it was asked
        t.text = (m.text || '').slice(0, c.at || 0);
        placeInTurn(t, savedCard(c));
      });
      t.text = m.text || '';
      renderSegment(t);
      finishTurn(t, m.error);
    });
    var last = (messages || [])[(messages || []).length - 1];
    var retries = log.querySelectorAll('.retry');
    retries.forEach(function (b, i) { if (i < retries.length - 1 || !last || last.role !== 'assistant') b.remove(); });
    // the assistant stopped before it answered (a crash or a restart while it started)
    if (last && last.role === 'user' && !busy && Date.now() / 1000 - (last.time || 0) > 15) {
      finishTurn(addAssistant(), 'No answer: the assistant stopped before it answered.');
    }
    showSuggestions(!messages || !messages.length);
    usage = null;
    (messages || []).forEach(function (m) { if (m.usage) usage = m.usage; });
    renderChatbar();
  }

  function buildConfirm(ev) {
    var el = document.createElement('div');
    el.className = 'confirm';
    var d = ev.details || {}, details = '';
    var allow = d.allow;  // the action may be allowed for the rest of the chat
    if (allow) { var r = {}; Object.keys(d).forEach(function (k) { if (k !== 'allow') r[k] = d[k]; }); d = r; }
    if (d.warning) details += '<div class="warn">' + esc(d.warning) + '</div>';
    if (typeof d.gcode === 'string') {
      details += '<pre class="gcode">' + esc(d.gcode) + '</pre>';
      var rest = {}; Object.keys(d).forEach(function (k) { if (k !== 'gcode' && k !== 'warning') rest[k] = d[k]; });
      d = rest;
    }
    if (Object.keys(d).length) details += '<pre>' + esc(JSON.stringify(d, null, 1)) + '</pre>';
    el.innerHTML = '<div class="q">' + esc(ev.summary) + '</div>' + details +
      '<div class="row"><button class="primary" data-a="1">Confirm</button>' +
      (allow ? '<button data-a="2" title="Do not ask again for this in this chat (until it is cleared or the assistant restarts)">Allow in this chat</button>' : '') +
      '<button data-a="0">Decline</button>' +
      '<span class="muted left"></span></div>';
    return el;
  }

  function confirmCard(ev) {
    if (document.getElementById('confirm-' + ev.id)) return;
    var el = buildConfirm(ev);
    el.id = 'confirm-' + ev.id;
    el.querySelectorAll('button').forEach(function (b) {
      b.addEventListener('click', function () {
        el.querySelectorAll('button').forEach(function (x) { x.disabled = true; });
        api('POST', '/confirm', { id: ev.id, approve: b.dataset.a !== '0', allow: b.dataset.a === '2' }).catch(function (e) {
          el.querySelector('.left').textContent = e.message;
        });
      });
    });
    var left = el.querySelector('.left');
    var timer = setInterval(function () {
      var s = Math.round((ev.expires || 0) - Date.now() / 1000);
      if (s <= 0 || el.classList.contains('done')) { clearInterval(timer); return; }
      left.textContent = s + ' s';
    }, 1000);
    if (ev.session) { placeCard(ev, el); flagChat(); }
    else $('alerts').appendChild(el);  // an agent on a computer: shown on every tab
  }

  // A card from a saved answer: what was asked and how it ended.
  function savedCard(c) {
    if (c.type === 'question') {
      var q = document.createElement('div');
      q.className = 'question done';
      q.innerHTML = '<div class="q"></div><div class="ans"></div>';
      q.querySelector('.q').textContent = c.question || '';
      q.querySelector('.ans').textContent = c.answer == null ? 'No answer.' : '\u21b3 ' + c.answer;
      return q;
    }
    var el = buildConfirm(c);
    el.classList.add('done');
    el.querySelectorAll('button').forEach(function (b) { b.remove(); });
    var left = el.querySelector('.left');
    left.textContent = c.result || (c.approved ? 'Confirmed' : c.approved === false ? 'Declined' : 'No answer');
    left.classList.toggle('bad', c.ok === false);
    return el;
  }

  function notice(text) {
    var el = document.createElement('div');
    el.className = 'notice';
    el.textContent = text;
    log.appendChild(el);
    scroll();
  }

  // ---- events -------------------------------------------------------------------------

  function handle(ev) {
    if (ev.seq) lastSeq = Math.max(lastSeq, ev.seq);
    if (ev.type === 'confirm') { if (!ev.session || ev.session === sessionId) confirmCard(ev); return; }
    if (ev.type === 'confirm_done') {
      var card = document.getElementById('confirm-' + ev.id);
      if (card) {
        card.classList.add('done');
        card.querySelectorAll('button').forEach(function (x) { x.disabled = true; });
        card.querySelector('.left').textContent = ev.approved ? 'Confirmed' : 'Declined';
      }
      return;
    }
    if (ev.type === 'confirm_result') {
      var rc = document.getElementById('confirm-' + ev.id);
      if (rc) {
        var l = rc.querySelector('.left');
        l.textContent = ev.text || (ev.ok ? 'Done' : 'Failed');
        l.classList.toggle('bad', !ev.ok);
        l.title = ev.text || '';
      }
      return;
    }
    if (ev.type === 'reverted') {
      if (ev.changes && ev.changes.length) notice('Print ended. Reverted the assistant’s changes: ' + ev.changes.join('; '));
      return;
    }
    if (ev.type === 'queue') { renderQueue(ev.items); return; }
    if (ev.type === 'chat_deleted') {
      refreshChats();
      if (ev.id === sessionId) {  // deleted from another browser: its log is gone
        sessionId = newSession();
        localStorage.removeItem('ask-ai-session');
        renderHistory([]);
        setBusy(false);
        notice('This chat was replaced from another browser.');
      }
      return;
    }
    if (ev.type === 'chat_renamed') { refreshChats(); return; }
    if (ev.type === 'wiped') { forgetLocal(); location.reload(); return; }  // every open panel starts over
    if (ev.type === 'chat_compacted') {
      refreshChats();
      if (ev.id === sessionId) { notice(ev.text); usage = null; renderChatbar(); }
      return;
    }
    if (ev.type === 'chat_cleared') {
      refreshChats();
      if (ev.id === sessionId && !busy) { current = null; question = null; renderHistory([]); }
      return;
    }
    if (ev.type === 'question') { if (!ev.session || ev.session === sessionId) questionCard(ev); return; }
    if (ev.type === 'question_done') { questionDone(ev); return; }
    if (ev.type === 'turn_start' || ev.type === 'turn_end') refreshChats();
    if (ev.session !== sessionId) return;
    if (ev.type === 'turn_start') {
      setBusy(true);
      // an answer started from the queue has no tab yet: this one takes it
      if (!driving) {
        api('POST', '/web/claim', { turn: ev.turn }).then(function (r) { if (!driving) driveWeb(ev.turn, r.driver); })
          .catch(function () { elsewhere = true; renderState(); });  // the sending tab or another one drives it
      }
      if (current && (current.turn === ev.turn || (current.pending && !current.turn))) {
        current.turn = ev.turn;
        current.pending = false;
      } else {
        // a queued message (or one sent from another tab) starts now
        if (current) finishTurn(current);
        addUser(ev.message || '');
        current = addAssistant();
        current.turn = ev.turn;
      }
    } else if (ev.type === 'turn_error') {
      addUser(ev.message || '');
      var t = addAssistant();
      finishTurn(t, ev.error);
    } else if (ev.type === 'text') {
      if (!current) current = addAssistant();
      current.text += ev.text;
      renderBody(current);
    } else if (ev.type === 'thinking') {
      if (!current) current = addAssistant();
      addThinking(current, ev.text);
    } else if (ev.type === 'tool') {
      if (!current) current = addAssistant();
      toolChip(current, ev);
    } else if (ev.type === 'tool_result') {
      if (!current) return;
      var chips = current.el.querySelectorAll('.tool.run');
      for (var i = 0; i < chips.length; i++) {
        if (chips[i].textContent === (ev.name || '').replace(/_/g, ' ')) { chips[i].className = 'tool ' + (ev.error ? 'bad' : 'ok'); break; }
      }
    } else if (ev.type === 'usage') {
      usage = ev;
      renderChatbar();
    } else if (ev.type === 'turn_end') {
      finishTurn(current, ev.error);
      current = null;
      setBusy(false);
    }
  }

  // The event stream drops when the assistant restarts. On the way back: a new run
  // (`instance`) counts its events from 0 again, and the answer that ran was ended; show
  // the chat as saved, with Retry.
  var listened = false;
  function listen() {
    if (!listened) { listened = true; return openEvents(); }
    return api('GET', '/status').then(function (s) {
      if (instance && s.instance && s.instance !== instance) {
        instance = s.instance;
        lastSeq = s.seq || 0;
        driving = null;
        current = null;
        setBusy(false);
        return loadSession().then(function () { notice('The assistant restarted (a service restart or an update).'); });
      }
    }).catch(function () {}).then(openEvents);
  }

  function openEvents() {
    var ctrl = new AbortController();
    fetch(API + '/events?since=' + lastSeq, { headers: authHeaders(), signal: ctrl.signal }).then(function (r) {
      if (!r.ok || !r.body) throw new Error('events ' + r.status);
      var reader = r.body.getReader(), dec = new TextDecoder(), buf = '';
      function pump() {
        return reader.read().then(function (res) {
          if (res.done) throw new Error('closed');
          buf += dec.decode(res.value, { stream: true });
          var idx;
          while ((idx = buf.indexOf('\n\n')) >= 0) {
            var chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
            chunk.split('\n').forEach(function (line) {
              if (line.indexOf('data: ') === 0) { try { handle(JSON.parse(line.slice(6))); } catch (e) {} }
            });
          }
          return pump();
        });
      }
      return pump();
    }).catch(function () {
      setTimeout(listen, 3000);
    });
  }

  // ---- chats: the printer keeps at most two --------------------------------------------

  var chats = [], maxChats = 50;

  function refreshChats() {
    return api('GET', '/chats').then(function (r) { chats = r.chats || []; maxChats = r.max || 50; renderChats(); return r; })
      .catch(function () {});
  }

  // The chat switcher, folded into the chat bar: the current chat's title, a menu with the others.
  function renderChats() {
    var cur = chats.find(function (c) { return c.id === sessionId; });
    var pick = $('chatpick');
    pick.textContent = '';
    var t = document.createElement('span');
    t.className = 't';
    t.textContent = cur ? (cur.title || 'Chat') : 'New chat';
    pick.appendChild(t);
    if (chats.some(function (c) { return c.busy && c.id !== sessionId; })) {
      var d = document.createElement('span'); d.className = 'dot'; d.title = 'Another chat is answering'; pick.appendChild(d);
    }
    pick.title = (cur ? cur.title || 'Chat' : 'New chat') + '. Switch chat or start a new one.';
    renderChatbar();
    renderSide();
  }

  // Opened on its own (http://printer/assistant/): a sidebar with the chats, settings
  // and the printer's pages. CSS shows it on a wide window only.
  function ago(t) {
    var s = Math.max(0, Date.now() / 1000 - (t || 0));
    if (!t) return '';
    if (s < 60) return 'just now';
    if (s < 3600) return Math.round(s / 60) + ' min ago';
    if (s < 86400) return Math.round(s / 3600) + ' h ago';
    return new Date(t * 1000).toLocaleDateString();
  }
  // The full page: the model and the context meter sit in the sidebar while it shows
  // (900 px and wider), the chat can fill the window, and the sidebar can be resized.
  function initSide() {
    var html = document.documentElement, wide = window.matchMedia('(min-width: 900px)');
    function place() {
      var box = wide.matches ? $('side-model') : $('chatbar');
      var before = wide.matches ? null : $('chatmore').parentNode;
      box.insertBefore($('model'), before);
      box.insertBefore($('ctx'), before);
    }
    if (wide.addEventListener) wide.addEventListener('change', place); else wide.addListener(place);
    place();
    function setFull(on) {
      html.classList.toggle('full', on);
      $('side-full').setAttribute('aria-pressed', on ? 'true' : 'false');
      $('side-full').classList.toggle('on', on);
      localStorage.setItem('ask-ai-full', on ? '1' : '0');
    }
    setFull(localStorage.getItem('ask-ai-full') === '1');
    $('side-full').addEventListener('click', function () { setFull(!html.classList.contains('full')); });
    var MIN = 200, MAX = 480;
    function setW(w, save) {
      w = Math.max(MIN, Math.min(MAX, Math.round(w)));
      html.style.setProperty('--side-w', w + 'px');
      $('side-sizer').setAttribute('aria-valuenow', String(w));
      if (save) localStorage.setItem('ask-ai-side-w', String(w));
      return w;
    }
    setW(parseInt(localStorage.getItem('ask-ai-side-w'), 10) || 260);
    var sizer = $('side-sizer');
    sizer.setAttribute('aria-valuemin', String(MIN));
    sizer.setAttribute('aria-valuemax', String(MAX));
    sizer.addEventListener('pointerdown', function (e) {
      sizer.setPointerCapture(e.pointerId);
      html.classList.add('resizing');
      function move(ev) { setW(ev.clientX, false); }
      function up(ev) {
        setW(ev.clientX, true);
        html.classList.remove('resizing');
        sizer.removeEventListener('pointermove', move);
        sizer.removeEventListener('pointerup', up);
      }
      sizer.addEventListener('pointermove', move);
      sizer.addEventListener('pointerup', up);
      e.preventDefault();
    });
    sizer.addEventListener('keydown', function (e) {
      var w = $('side').getBoundingClientRect().width, step = e.shiftKey ? 60 : 20;
      if (e.key === 'ArrowLeft') { setW(w - step, true); e.preventDefault(); }
      if (e.key === 'ArrowRight') { setW(w + step, true); e.preventDefault(); }
    });
  }

  function renderSide() {
    if (embedded) return;
    var box = $('side-chats');
    box.innerHTML = '';
    var list = chats.slice();
    if (!list.some(function (c) { return c.id === sessionId; })) list.unshift({ id: sessionId, title: 'New chat', fresh: true });
    list.forEach(function (c) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'side-chat' + (c.id === sessionId && view !== 'settings' ? ' on' : '');
      var t = document.createElement('span'); t.className = 't'; t.textContent = c.title || 'Chat';
      var m = document.createElement('span'); m.className = 'm';
      m.textContent = c.fresh ? 'Not sent yet' : c.busy ? 'Answering' : c.queued ? c.queued + ' queued' : ago(c.accessed || c.updated);
      b.title = c.title || 'Chat';
      b.append(t, m);
      if (c.busy) { var d = document.createElement('span'); d.className = 'dot'; b.appendChild(d); }
      b.addEventListener('click', function () {
        if (view === 'settings') $('settings-close').click();
        if (!c.fresh) openChat(c.id);
      });
      box.appendChild(b);
    });
    $('side-limit').textContent = 'Up to ' + maxChats + ' chats are kept on the printer.';
    $('side-settings').classList.toggle('on', view === 'settings');
    $('side-settings').hidden = $('gear').hidden;
    var host = $('side-host'), st = status && status.settings;
    host.hidden = !st;
    if (st) { host.href = st.url; host.textContent = st.label; }
  }

  function chatMenuItems() {
    var out = chats.map(function (c) {
      return { label: c.title || 'Chat', checked: c.id === sessionId, busy: c.busy, run: function () { openChat(c.id); } };
    });
    out.push({ label: 'New chat', sep: chats.length > 0, run: newChat });
    return out;
  }

  function moreMenuItems() {
    var cur = chats.find(function (c) { return c.id === sessionId; });
    var out = [];
    if (!cur) return out;
    out.push({ label: 'Rename', title: 'Give this chat a name', run: renameChat });
    var why = busy ? ' (not while this chat answers: Stop it first, or wait)' : '';
    out.push({ label: 'Compact', title: 'Replace what the model remembers of this chat with a short summary; the messages stay here' + why,
               disabled: busy || !cur.compact, run: compactChat });
    out.push({ label: 'Clear', title: 'Clear the messages of this chat' + why, disabled: busy, run: clearChat });
    out.push({ label: 'Delete chat', title: 'Delete this chat and free its slot' + why, disabled: busy, run: deleteChat });
    return out;
  }

  // A small dropdown menu whose items are built when it opens.
  function dropMenu(btn, menu, build) {
    var items = [];
    function close(focus) {
      menu.hidden = true;
      btn.setAttribute('aria-expanded', 'false');
      if (focus) btn.focus();
    }
    function open(last) {
      menu.innerHTML = '';
      items = [];
      build().forEach(function (it) {
        if (it.note) { var n = document.createElement('div'); n.className = 'note'; n.textContent = it.note; menu.appendChild(n); return; }
        if (it.sep) { var hr = document.createElement('div'); hr.className = 'sep'; hr.setAttribute('role', 'separator'); menu.appendChild(hr); }
        var b = document.createElement('button');
        b.type = 'button';
        b.setAttribute('role', it.checked !== undefined ? 'menuitemradio' : 'menuitem');
        if (it.checked !== undefined) b.setAttribute('aria-checked', it.checked ? 'true' : 'false');
        b.tabIndex = -1;
        b.disabled = !!it.disabled;
        if (it.title) b.title = it.title;
        var l = document.createElement('span'); l.className = 't'; l.textContent = it.label; b.appendChild(l);
        if (it.busy) { var d = document.createElement('span'); d.className = 'dot'; d.title = 'Answering'; b.appendChild(d); }
        b.addEventListener('click', function () { close(false); it.run(); });
        menu.appendChild(b);
        if (!it.disabled) items.push(b);
      });
      if (!menu.children.length) return;
      menu.hidden = false;
      btn.setAttribute('aria-expanded', 'true');
      if (items.length) items[last ? items.length - 1 : 0].focus();
      else { menu.tabIndex = -1; menu.focus(); }
    }
    btn.addEventListener('click', function (e) { e.stopPropagation(); if (menu.hidden) open(false); else close(false); });
    btn.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown') { e.preventDefault(); open(false); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); open(true); }
    });
    menu.addEventListener('keydown', function (e) {
      var i = items.indexOf(document.activeElement);
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(true); return; }
      if (!items.length) return;
      if (e.key === 'ArrowDown') { e.preventDefault(); items[(i + 1) % items.length].focus(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); items[(i + items.length - 1) % items.length].focus(); }
      else if (e.key === 'Home') { e.preventDefault(); items[0].focus(); }
      else if (e.key === 'End') { e.preventDefault(); items[items.length - 1].focus(); }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(true); }
      else if (e.key === 'Tab') close(false);
    });
    document.addEventListener('click', function (e) { if (!menu.hidden && !menu.contains(e.target)) close(false); });
  }

  // ---- model, context meter and clear --------------------------------------------------------

  function shortCount(n) {
    if (n >= 1000000) return (n / 1000000).toFixed(n >= 10000000 ? 0 : 1).replace(/\.0$/, '') + 'M';
    if (n >= 1000) return (n / 1000).toFixed(n >= 100000 ? 0 : 1).replace(/\.0$/, '') + 'k';
    return String(n);
  }

  function loadModels() {
    if (models) return Promise.resolve(models);
    if (!modelsLoading) {
      modelsLoading = api('GET', '/setup/models').then(function (r) { models = r.models || []; return models; })
        .catch(function (e) { modelsLoading = null; throw e; });
    }
    return modelsLoading;
  }

  function modelInfo(id) {
    return (models || []).find(function (m) { return m.id === id; }) || null;
  }

  function renderChatbar() {
    var prov = (status && status.provider) || {};
    var llm = (status && status.llm) || {};
    var fromCfg = llm.source === 'host';
    var show = chatVisible() && (fromCfg ? !!llm.configured : panelProvider(status) && !!prov.configured);
    var here = (chats || []).some(function (c) { return c.id === sessionId; });
    $('chatbar').hidden = !show && !(chatVisible() && (chats.length || !embedded));
    $('runner').hidden = show;
    $('chatpick').parentNode.hidden = !chats.length && embedded;  // the full page always shows the title
    $('chatmore').parentNode.hidden = !here;
    $('model').hidden = !show;
    if (!show) { $('ctx').hidden = true; return; }
    var mb = $('model'), info = null;
    if (fromCfg) {  // given by the host: the panel's model list is another provider's
      mb.textContent = llm.model;
      mb.title = llm.model + ' at ' + llm.host + '. Set in ' + settingsName() + '.';
      mb.disabled = true;
    } else {
      var label = ((prov.providers || []).find(function (p) { return p.id === prov.provider; }) || {}).label || prov.provider;
      mb.disabled = false;
      mb.textContent = prov.model || 'default model';
      mb.title = (label ? label + ': ' : '') + (prov.model || 'default model') + '. Click to choose another model.';
      info = modelInfo(prov.model);
      if (!models && !modelsLoading) loadModels().then(renderChatbar).catch(function () {});
    }
    var ctx = $('ctx');
    var used = usage && (usage.total_tokens || ((usage.input_tokens || 0) + (usage.output_tokens || 0)));
    ctx.hidden = !used;
    if (used) {
      var limit = info && info.context;
      ctx.querySelector('.n').textContent = limit ? shortCount(used) + ' / ' + shortCount(limit) : shortCount(used) + ' tokens';
      ctx.querySelector('.bar').hidden = !limit;
      var share = limit ? Math.min(1, used / limit) : 0;
      ctx.querySelector('i').style.width = Math.round(share * 100) + '%';
      ctx.className = 'ctx' + (share >= 0.8 ? ' full' : share >= 0.6 ? ' warn' : '');
      ctx.title = 'Context of the last answer: ' + used.toLocaleString() + ' tokens' +
        (limit ? ' of ' + limit.toLocaleString() + ' (' + Math.round(share * 100) + '%).' : '. The model’s context size is not known.') +
        ' The chat keeps the last 40 model messages; Compact in the \u22ef menu shortens it.';
    }
  }

  function clearChat() {
    if (busy) return;
    if (!window.confirm('Clear the messages of this chat? The assistant forgets the conversation.')) return;
    api('POST', '/chat/clear', { id: sessionId }).then(function () {
      current = null; question = null;
      renderHistory([]);
      return refreshChats();
    }).catch(function (e) { notice(e.message); });
  }

  function renameChat() {
    var cur = chats.find(function (c) { return c.id === sessionId; });
    if (!cur) return;
    var name = window.prompt('Name this chat (empty: named after its first message)', cur.named ? cur.title : '');
    if (name === null) return;
    api('POST', '/chat/rename', { id: sessionId, title: name }).then(refreshChats).catch(function (e) { notice(e.message); });
  }

  function deleteChat() {
    if (busy) return;
    if (!window.confirm('Delete this chat? Its messages are removed and the assistant forgets it.')) return;
    api('POST', '/chat/delete', { id: sessionId }).then(function () {
      sessionId = newSession();
      localStorage.removeItem('ask-ai-session');
      renderHistory([]);
      return refreshChats();
    }).catch(function (e) { notice(e.message); });
  }

  function compactChat() {
    if (busy) return;
    var mb = $('chatmore');
    mb.disabled = true;
    var wait = document.createElement('div');
    wait.className = 'notice';
    wait.innerHTML = 'Compacting: the model writes a summary<span class="dots"></span>';
    log.appendChild(wait);
    scroll();
    api('POST', '/chat/compact', { id: sessionId })
      .catch(function (e) { notice('Compact failed: ' + e.message); })
      .then(function () { wait.remove(); renderChatbar(); });
  }

  function modelPicker() {
    var box = $('picker');
    var prov = (status && status.provider) || {};
    var chosen = prov.model || '';
    box.innerHTML = '';
    var card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = '<div class="q">Model</div>' +
      '<input type="search" placeholder="Search or type a model name" autocomplete="off" spellcheck="false" aria-label="Search models">' +
      '<div class="list" role="listbox" aria-label="Models"><div class="muted" style="padding:8px">Loading models…</div></div>' +
      '<div class="muted note"></div><div class="err" role="status"></div>' +
      '<div class="row"><button type="button" data-a="cancel">Cancel</button><button type="button" class="primary" data-a="use">Use model</button></div>';
    box.appendChild(card);
    box.hidden = false;
    var q = card.querySelector('input'), list = card.querySelector('.list'), err = card.querySelector('.err'), note = card.querySelector('.note');
    q.value = chosen;
    function draw() {
      var term = q.value.trim().toLowerCase();
      var all = models || [];
      var hits = all.filter(function (m) { return !term || m.id === chosen && term === chosen.toLowerCase() || (m.id + ' ' + m.name).toLowerCase().indexOf(term) >= 0; });
      if (term === chosen.toLowerCase()) hits = all;
      list.innerHTML = '';
      hits.slice(0, 150).forEach(function (m) {
        var b = document.createElement('button');
        b.type = 'button';
        b.className = 'opt' + (m.id === chosen ? ' sel' : '');
        b.setAttribute('role', 'option');
        b.setAttribute('aria-selected', m.id === chosen ? 'true' : 'false');
        var tags = [m.free ? 'free' : '', m.tools ? 'tools' : (m.tools === false ? 'no tools' : ''), m.images ? 'images' : '',
                    m.context ? shortCount(m.context) + ' context' : ''].filter(Boolean).join(' · ');
        b.innerHTML = '<span class="id"></span><span class="b"></span>';
        b.querySelector('.id').textContent = m.id;
        b.querySelector('.id').title = m.name || m.id;
        b.querySelector('.b').textContent = tags;
        b.addEventListener('click', function () { chosen = m.id; q.value = m.id; draw(); });
        b.addEventListener('dblclick', function () { chosen = m.id; use(); });
        list.appendChild(b);
      });
      if (!hits.length) list.innerHTML = '<div class="muted" style="padding:8px">No match. “Use model” takes the name as typed.</div>';
      note.textContent = models ? (hits.length > 150 ? 'Showing 150 of ' + hits.length + '. ' : '') +
        'Free models that support tools come first. The change applies from the next message.' : '';
    }
    function close() { box.hidden = true; box.innerHTML = ''; $('model').focus(); }
    function use() {
      var v = q.value.trim() || chosen;
      if (!v) { err.textContent = 'Choose or type a model.'; return; }
      card.querySelectorAll('button').forEach(function (x) { x.disabled = true; });
      api('POST', '/setup/model', { model: v }).then(function () { close(); return refreshStatus(); })
        .catch(function (e) { err.textContent = e.message; card.querySelectorAll('button').forEach(function (x) { x.disabled = false; }); });
    }
    q.addEventListener('input', function () { chosen = ''; draw(); });
    q.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); use(); } });
    card.querySelector('[data-a=cancel]').addEventListener('click', close);
    card.querySelector('[data-a=use]').addEventListener('click', use);
    box.onkeydown = function (e) { if (e.key === 'Escape') { e.stopPropagation(); close(); } };
    box.onclick = function (e) { if (e.target === box) close(); };
    loadModels().then(draw).catch(function (e) { list.innerHTML = ''; err.textContent = e.message + ' You can still type a model name.'; });
    q.focus();
    q.select();
  }

  function openChat(id) {
    if (id === sessionId) return;
    sessionId = id;
    remember();
    current = null;
    question = null;
    log.innerHTML = '';
    renderChats();
    loadSession().then(refreshChats);  // opened: first in the list
  }

  function newChat() {
    var here = chats.some(function (c) { return c.id === sessionId; });
    if (!here && !log.children.length) { input.focus(); return; }  // already an empty new chat
    if (chats.length >= maxChats) { replaceDialog(); return; }
    sessionId = newSession();
    current = null;
    question = null;
    localStorage.removeItem('ask-ai-session');
    renderHistory([]);
    setBusy(false);
    renderChats();
    input.focus();
  }

  // Two chats exist: ask which one to replace. Nothing is deleted without this click.
  function replaceDialog() {
    var box = $('replace');
    box.innerHTML = '';
    var card = document.createElement('div');
    card.className = 'card';
    var h = document.createElement('div');
    h.className = 'q';
    h.textContent = 'The printer keeps ' + maxChats + ' chats. Replace which one?';
    card.appendChild(h);
    var err = document.createElement('div');
    err.className = 'err';
    chats.forEach(function (c) {
      var row = document.createElement('div');
      row.className = 'item';
      var t = document.createElement('span');
      t.className = 't';
      t.textContent = c.title || 'Chat';
      t.title = c.title || '';
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = 'Replace';
      var blocked = c.busy || c.queued;
      b.disabled = !!blocked;
      if (blocked) b.title = 'It is answering or has queued messages: stop it first';
      b.addEventListener('click', function () {
        b.disabled = true;
        api('POST', '/chat/delete', { id: c.id }).then(function () {
          box.hidden = true;
          if (c.id === sessionId) {
            sessionId = newSession();
            localStorage.removeItem('ask-ai-session');
            current = null; question = null;
            renderHistory([]);
          }
          return refreshChats();
        }).catch(function (e) { err.textContent = e.message; b.disabled = false; });
      });
      row.appendChild(t);
      row.appendChild(b);
      card.appendChild(row);
    });
    card.appendChild(err);
    var cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.textContent = 'Cancel';
    cancel.addEventListener('click', function () { box.hidden = true; });
    var row = document.createElement('div');
    row.className = 'row';
    row.appendChild(cancel);
    card.appendChild(row);
    box.appendChild(card);
    box.hidden = false;
  }

  // ---- UI -------------------------------------------------------------------------------

  // Where the answer runs: this browser sends the message or drives the answer, or
  // another browser drives it (this one takes over if that one closes). Leaving the page asks first unless another browser runs it.
  var sending = false, elsewhere = false;
  function renderState() {
    var cur = chats.find(function (c) { return c.id === sessionId; });
    var text = !busy ? '' : sending ? 'Sending' : driving ? 'Answering in this browser' :
      elsewhere ? 'Another browser runs this answer' : 'Working';
    $('state').innerHTML = text ? '<span class="dots">' + text + '</span>' : '';
    $('state').title = elsewhere && !driving ? 'This browser takes over if that one closes' : '';
    if (embedded && window.parent.__askAI && window.parent.__askAI.busy) {
      window.parent.__askAI.busy(busy && (sending || !!driving || !elsewhere));  // asks before a reload
    }
  }

  function setBusy(b) {
    busy = b;
    if (!b) { sending = false; elsewhere = false; }
    if (status) renderChatbar();
    stopBtn.hidden = !b;
    nowBtn.hidden = !b || !!question;
    sendBtn.textContent = question ? 'Answer' : (b ? 'Queue' : 'Send');
    sendBtn.title = b && !question ? 'Send after the current answer' : '';
    renderState();
    input.placeholder = question ? 'Type your answer\u2026' :
      (b ? 'Add a message: queued messages are sent together when the answer ends\u2026' : (embedded ? 'Ask about this page or the current print\u2026' : 'Ask about the printer or the current print\u2026'));
  }

  function renderQueue(items) {
    var box = $('queue');
    var mine = (items || []).filter(function (q) { return q.session === sessionId; });
    box.hidden = !mine.length;
    box.innerHTML = '';
    if (mine.length) {
      var head = document.createElement('div');
      head.className = 'head';
      head.innerHTML = '<span class="muted">' + (mine.length === 1 ? '1 message waits' : mine.length + ' messages wait') +
        ', sent together when the answer ends</span><button type="button" title="Stop the current answer and send the queued messages now, as one message">Send all now</button>';
      var all = head.querySelector('button');
      all.addEventListener('click', function () {
        all.disabled = true;
        api('POST', '/queue/send', { session: sessionId }).catch(function (e) { all.disabled = false; notice(e.message); });
      });
      box.appendChild(head);
    }
    mine.forEach(function (q) {
      var row = document.createElement('div');
      row.className = 'item';
      row.innerHTML = '<span class="t"></span>' +
        '<button type="button" data-a="unqueue" title="Remove from the queue" aria-label="Remove from the queue">&#x2715;</button>';
      row.querySelector('.t').textContent = q.message;
      row.querySelector('.t').title = q.message;
      row.querySelectorAll('button').forEach(function (b) {
        b.addEventListener('click', function () { b.disabled = true; api('POST', '/' + b.dataset.a, { id: q.id }).catch(function () {}); });
      });
      box.appendChild(row);
    });
  }

  function questionCard(ev) {
    if (document.getElementById('question-' + ev.id)) return;
    question = ev;
    var el = document.createElement('div');
    el.className = 'question';
    el.id = 'question-' + ev.id;
    el.innerHTML = '<div class="q"></div><div class="opts"></div><div class="hint">Pick an option or type your answer below.</div>';
    el.querySelector('.q').textContent = ev.question;
    (ev.options || []).forEach(function (o) {
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = o;
      b.addEventListener('click', function () { answer(o); });
      el.querySelector('.opts').appendChild(b);
    });
    placeCard(ev, el);
    setBusy(busy);
    if (view === 'chat') input.focus(); else flagChat();
  }

  function questionDone(ev) {
    var el = document.getElementById('question-' + ev.id);
    if (el) {
      el.classList.add('done');
      el.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
      el.querySelector('.hint').remove();
      var a = document.createElement('div');
      a.className = 'ans';
      a.textContent = ev.answer == null ? 'No answer.' : '\u21b3 ' + ev.answer;
      el.appendChild(a);
    }
    if (question && question.id === ev.id) { question = null; setBusy(busy); }
  }

  function answer(text) {
    if (!question) return;
    var q = question;
    api('POST', '/answer', { id: q.id, text: text }).catch(function (e) { notice(e.message); });
  }

  function showSuggestions(show) {
    var box = $('suggest');
    box.innerHTML = '';
    if (!show || busy || log.children.length) return;
    var ctx = pageContext() || {};
    var printing = status.print && /printing|paused/.test(status.print.state || '');
    var list = (status.questions || []).slice();  // the owner's, from Settings > Instructions
    if (!list.length) {
      if (ctx.app && ctx.app !== 'fluidd' && ctx.app !== 'mainsail') list.push('What is this page for?');
      if (printing) list.push('How is my print going?', 'Check the print on the camera');
      else list.push('Why did my last print fail?', 'Is the printer ready to print?', 'What can you help me with?');
    }
    list.forEach(function (q) {
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = q;
      b.addEventListener('click', function () { input.value = q; send(false); });
      box.appendChild(b);
    });
  }

  function updatePage() {
    var ctx = pageContext();
    var el = $('page');
    if (!ctx || !chatVisible()) { el.hidden = true; return; }
    el.hidden = false;
    el.textContent = 'Looking at: ' + ctx.app + ' ' + ctx.route + (ctx.dialog ? ' (dialog open)' : '') +
      (ctx.selection ? ' + selected text' : '');
  }

  // Two views: the chat, and the settings. The settings show the model API (connected
  // here, or given by the host), how to use the printer from an agent on a computer
  // (MCP), and Delete all data. They open by themselves while the chat cannot answer yet.
  function chatVisible() { return view === 'chat'; }

  function setView(v) {
    view = v;
    var forced = v === 'settings' && !settingsOpen;
    $('settings').hidden = $('settingsbar').hidden = v !== 'settings';
    $('settings-close').hidden = forced;
    if (v === 'chat') $('settings-close').querySelector('.flag').hidden = true;
    $('gear').classList.toggle('on', v === 'settings');
    $('gear').setAttribute('aria-pressed', v === 'settings' ? 'true' : 'false');
    $('gear').hidden = !status;
    renderSide();
    log.hidden = form.hidden = v !== 'chat';
    $('new').hidden = !chatVisible();
    renderChats();
    updatePage();
  }

  // Can the chat answer? Otherwise the settings show what is missing.
  function usable(s) {
    return !(s.llm && s.llm.source === 'panel' && !s.llm.configured);
  }

  // The settings open only when asked for; without a model API the chat says so instead.
  function decideView() {
    return settingsOpen ? 'settings' : 'chat';
  }

  function openSettings(tab) {
    if (tab) showSet(tab);
    settingsOpen = true;
    applyView(status);
  }

  // The settings' own tabs: Chat (the model), Instructions, Computer (MCP), Data.
  var SET_TABS = ['chat', 'instructions', 'mcp', 'data'];
  function showSet(t) {
    if (SET_TABS.indexOf(t) < 0) t = 'chat';
    try { localStorage.setItem('ask-ai-settings-tab', t); } catch (e) { /* private mode */ }
    document.querySelectorAll('#settings-tabs [role=tab]').forEach(function (b) {
      var on = b.dataset.set === t;
      b.setAttribute('aria-selected', on ? 'true' : 'false');
      b.tabIndex = on ? 0 : -1;
    });
    SET_TABS.forEach(function (id) { $('set-' + id).hidden = id !== t; });
    if (t === 'instructions') loadUserFiles();
    if (t === 'mcp' && clients) clients.show();
  }

  // Instructions and notes: the owner's files on the printer, edited here.
  var userFiles = null;
  function countLine(id, max) {
    var n = $(id).value.replace(/<!--[\s\S]*?-->/g, '').trim().length;
    $(id + '-count').textContent = n.toLocaleString() + ' of ' + max.toLocaleString() + ' characters are sent';
    $(id + '-count').classList.toggle('bad', n > max);
  }
  function loadUserFiles() {
    if ($('user-save').dataset.dirty === '1') return;  // keep what is being typed
    api('GET', '/user-files').then(function (f) {
      userFiles = f;
      $('user-prompt').value = f.prompt.text;
      $('user-notes').value = f.notes.text;
      $('user-questions').value = f.questions.text;
      countLine('user-prompt', f.prompt.max);
      countLine('user-notes', f.notes.max);
      countLine('user-questions', f.questions.max);
    }).catch(function (e) { $('user-status').textContent = e.message; });
  }
  ['user-prompt', 'user-notes', 'user-questions'].forEach(function (id) {
    $(id).addEventListener('input', function () {
      $('user-save').dataset.dirty = '1';
      $('user-status').textContent = 'Not saved';
      if (userFiles) countLine(id, userFiles[id.slice(5)].max);
    });
  });
  $('user-save').addEventListener('click', function () {
    $('user-save').disabled = true;
    api('POST', '/user-files', { prompt: $('user-prompt').value, notes: $('user-notes').value,
                                 questions: $('user-questions').value }).then(function () {
      $('user-save').dataset.dirty = '';
      $('user-status').textContent = 'Saved. The next message uses them.';
      refreshStatus().then(function () { showSuggestions(true); });  // the question buttons
    }).catch(function (e) { $('user-status').textContent = e.message; })
      .then(function () { $('user-save').disabled = false; });
  });

  // In the chat: a card that says the chat needs a model provider, with the way to it.
  function renderNeed(s) {
    var box = $('need-provider');
    var need = !!s && !usable(s) && view === 'chat';
    box.hidden = !need;
    if (!need) return;
    box.innerHTML = '<strong>Connect a model provider to chat.</strong>' +
      '<p class="muted">OpenRouter has free models; you sign in once and the printer keeps the key. ' +
      'Google Gemini, Groq or your own OpenAI-compatible server work too.</p>' +
      '<div class="row"><button type="button" class="primary">Connect a provider</button></div>';
    box.querySelector('button').addEventListener('click', function () { openSettings('chat'); });
  }

  // The model API is connected in this panel unless the host gives one.
  function panelProvider(s) {
    return !!(s && s.llm && s.llm.source === 'panel');
  }

  var clients = null, mcpTab = null;

  // The host's page for the assistant's settings (--settings-url), as a link.
  function settingsName() { return (status && status.settings && status.settings.label) || "the printer's settings"; }
  function settingsLink() {
    var st = status && status.settings;
    return st ? '<a href="' + esc(st.url) + '" target="_top">' + esc(st.label) + '</a>' : esc(settingsName());
  }

  function renderSettings(s) {
    var note = $('engine-note'), html = '';
    if (s.llm && s.llm.source !== 'panel') {
      html = s.llm.configured
        ? 'The chat uses <code>' + esc(s.llm.model) + '</code> at <code>' + esc(s.llm.host) + '</code>, set in ' + settingsLink() + '.'
        : esc(s.llm.error || 'The chat has no model API.') + ' Set it in ' + settingsLink() + '.';
    } else html = 'The chat uses the provider below.' + (s.settings ? ' To use another model API, set it in ' + settingsLink() + '.' : '');
    note.innerHTML = html;
    note.hidden = !html;
    var showConnect = panelProvider(s);
    $('connect').hidden = !showConnect;
    if (showConnect && !setup) {
      setup = window.AskSetup.init($('connect'), { api: api, esc: esc,
        onRemoved: function () { settingsOpen = false; setup = null; refreshStatus(); }, onChange: function (p) {
          if (p && p.configured) settingsOpen = false;
          refreshStatus();
        } });
      setup.load();
    } else if (showConnect && view !== 'settings') setup.load();
    if (!clients) {
      clients = window.AskSetup.clientTabs({ desktop: $('panel-desktop'), code: $('panel-code'), codex: $('panel-codex'),
        opencode: $('panel-opencode'), top: $('mcp-top'), shared: $('mcp-shared') }, { api: api, download: download, esc: esc });
      var saved = null;
      try { saved = localStorage.getItem('ask-ai-mcp'); } catch (e) { /* private mode */ }
      showMcp(['desktop', 'code', 'codex', 'opencode'].indexOf(saved) >= 0 ? saved : 'desktop');
    }
    if (view !== 'settings') clients.show();
    renderPlugins(s.plugins || []);
  }

  // Settings > Computer (MCP): the printer's plugins and what each adds, for the chat and MCP alike
  var pluginsShown = '';
  function renderPlugins(list) {
    var key = JSON.stringify(list);
    if (key === pluginsShown) return;
    pluginsShown = key;
    var box = $('mcp-plugins');
    box.hidden = !list.length;
    box.innerHTML = '<h3>Plugins</h3><p class="muted">What this printer adds to the tools, here and over MCP.</p><ul>' +
      list.map(function (p) {
        if (p.error) return '<li class="bad"><b>' + esc(p.name) + '</b>: left out (' + esc(p.error) + ')</li>';
        var parts = (p.tools || []).map(function (t) { return '<code>' + esc(t) + '</code>'; });
        var other = (p.other || []).map(esc).join('; ');
        return '<li><b>' + esc(p.name) + '</b>' + (parts.length ? ': ' + parts.join(', ') : '') +
          (other ? '<div class="muted">' + other + '</div>' : '') + '</li>';
      }).join('') + '</ul>';
  }

  function showMcp(t) {
    mcpTab = t;
    try { localStorage.setItem('ask-ai-mcp', t); } catch (e) { /* private mode */ }
    document.querySelectorAll('#mcp-tabs [role=tab]').forEach(function (b) {
      var on = b.dataset.mcp === t;
      b.setAttribute('aria-selected', on ? 'true' : 'false');
      b.tabIndex = on ? 0 : -1;
    });
    ['desktop', 'code', 'codex', 'opencode'].forEach(function (id) { $('panel-' + id).hidden = id !== t; });
  }

  function applyView(s) {
    var v = decideView(s);
    if (v === 'settings') renderSettings(s);
    setView(v);
    renderNeed(s);
  }

  // Something in the chat waits for the user while the settings are open.
  function flagChat() {
    if (view !== 'chat') $('settings-close').querySelector('.flag').hidden = false;
  }

  function initSettings() {
    var st = Array.prototype.slice.call(document.querySelectorAll('#settings-tabs [role=tab]'));
    st.forEach(function (b, i) {
      b.addEventListener('click', function () { showSet(b.dataset.set); });
      b.addEventListener('keydown', function (e) {
        var n = e.key === 'ArrowRight' ? (i + 1) % st.length : e.key === 'ArrowLeft' ? (i + st.length - 1) % st.length : null;
        if (n === null) return;
        e.preventDefault();
        showSet(st[n].dataset.set);
        st[n].focus();
      });
    });
    var saved = null;
    try { saved = localStorage.getItem('ask-ai-settings-tab'); } catch (e) { /* private mode */ }
    showSet(saved || 'chat');
    var mt = Array.prototype.slice.call(document.querySelectorAll('#mcp-tabs [role=tab]'));
    mt.forEach(function (b, i) {
      b.addEventListener('click', function () { showMcp(b.dataset.mcp); });
      b.addEventListener('keydown', function (e) {
        var n = null;
        if (e.key === 'ArrowRight') n = (i + 1) % mt.length;
        else if (e.key === 'ArrowLeft') n = (i + mt.length - 1) % mt.length;
        if (n === null) return;
        e.preventDefault();
        showMcp(mt[n].dataset.mcp);
        mt[n].focus();
      });
    });
  }

  function showSetup(s) {
    var box = $('setup');
    var msg = '';
    if (s.llm && s.llm.error) msg = esc(s.llm.error) + ' Set it again in ' + settingsLink() + '.';
    box.hidden = !msg;
    box.innerHTML = msg;
  }

  // The line in the header: the model (the chat bar replaces it in a chat).
  function showRunner(s) {
    $('runner').textContent = s.llm && s.llm.configured ? s.llm.model : '';
  }

  function refreshStatus() {
    return api('GET', '/status').then(function (s) {
      status = s;
      if (!instance) instance = s.instance || null;
      if (!settingsReady) { initSettings(); settingsReady = true; }
      showRunner(s);
      showSetup(s);
      renderChatbar();
      applyView(s);
      if (s.busy === sessionId) setBusy(true);
      return s;
    }).catch(function (e) {
      $('setup').hidden = false;
      $('setup').textContent = e.message;
    });
  }

  // ---- the chat: this tab runs the agent loop ---------------------------------------------
  // Each step is one request behind the web interface's login: the daemon calls the model
  // (the text arrives on the event stream), then runs each tool call it asked for.
  // The printer holds the turn's state and says what comes next, so a reloaded tab (or
  // another one) can take over: it claims the turn and carries on from that step.
  // ---- the page around the panel: page_read and page_click --------------------------
  // The panel is on the same site as the page it is in, so it can read and click that
  // page itself. Elements are numbered on each read; a click takes a number.
  var pageRefs = [];
  function hostDoc() {
    if (!embedded) throw new Error('No page: the panel is open on its own page, not beside the web interface.');
    return window.parent.document;
  }
  function visible(el) {
    var r = el.getBoundingClientRect(), cs = el.ownerDocument.defaultView.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
  }
  function labelOf(el) {
    var t = el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder') || el.title ||
      (el.type !== 'password' ? el.value : '') || el.name || '';
    if (!t && el.id) { var l = el.ownerDocument.querySelector('label[for="' + el.id + '"]'); if (l) t = l.innerText; }
    return String(t).replace(/\s+/g, ' ').trim().slice(0, 80);
  }
  function pageRead() {
    var d = hostDoc(), w = d.defaultView;
    var sel = 'a[href], button, input, select, textarea, summary, [role=button], [role=tab], [role=menuitem], ' +
      '[role=checkbox], [role=switch], [role=radio], [role=option], [role=link], [contenteditable=true]';
    pageRefs = [];
    var lines = [], dialogs = [];
    Array.prototype.forEach.call(d.querySelectorAll('.v-dialog--active, [role=dialog], dialog[open], .modal.show'), function (dl) {
      if (visible(dl) && !dl.closest('#ask-ai-root')) dialogs.push(labelOf(dl).slice(0, 200));
    });
    Array.prototype.forEach.call(d.querySelectorAll(sel), function (el) {
      if (pageRefs.length >= 150 || el.closest('#ask-ai-root') || !visible(el)) return;
      var role = el.getAttribute('role') || el.tagName.toLowerCase() + (el.type && el.tagName === 'INPUT' ? ':' + el.type : '');
      var state = [];
      if (el.disabled || el.getAttribute('aria-disabled') === 'true') state.push('disabled');
      if (el.checked || el.getAttribute('aria-checked') === 'true') state.push('checked');
      if (el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-pressed') === 'true') state.push('selected');
      if ((el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT') && el.type !== 'password' && el.value)
        state.push('value "' + String(el.value).slice(0, 40) + '"');
      var r = el.getBoundingClientRect();
      if (r.bottom < 0 || r.top > w.innerHeight) state.push('off-screen');
      pageRefs.push(el);
      lines.push('[' + pageRefs.length + '] ' + role + ' "' + labelOf(el) + '"' + (state.length ? ' (' + state.join(', ') + ')' : ''));
    });
    return 'page: ' + d.title + ' ' + w.location.pathname + w.location.hash + '\n' +
      (dialogs.length ? 'open dialog: ' + dialogs.join(' | ') + '\n' : '') +
      (lines.length ? lines.join('\n') : '(no buttons, links or fields)') +
      (pageRefs.length >= 150 ? '\n(the first 150 elements)' : '');
  }
  function pageClick(args) {
    var el = pageRefs[(parseInt(args.ref, 10) || 0) - 1];
    if (!el || !el.isConnected) return Promise.reject(new Error('That element is gone: the page changed. Call page_read for new numbers.'));
    var label = labelOf(el);
    el.scrollIntoView({ block: 'center' });
    if (el.focus) el.focus();
    el.click();
    return new Promise(function (r) { setTimeout(r, 900); }).then(function () {
      return 'Clicked [' + args.ref + '] "' + label + '". The page now:\n' + pageRead();
    });
  }
  // A page tool the printer handed to this tab: run it here, send what it gave.
  function pageAction(call, body) {
    var run;
    try {
      run = call.name === 'page_read' ? Promise.resolve(pageRead()) : pageClick(call.arguments || {});
    } catch (e) {
      run = Promise.reject(e);
    }
    return run.then(function (text) {
      return api('POST', '/web/result', body({ id: call.id, text: text }));
    }, function (e) {
      return api('POST', '/web/result', body({ id: call.id, text: e.message, error: true }));
    });
  }

  var driving = null;  // {turn, driver}

  function driveWeb(turnId, driver) {
    var me = driving = { turn: turnId, driver: driver };
    elsewhere = false;
    renderState();
    function body(extra) { return Object.assign({ turn: turnId, driver: driver }, extra || {}); }
    function loop() {
      if (driving !== me) return null;
      return api('POST', '/web/next', body()).then(function (n) {
        if (n.action === 'llm') return api('POST', '/web/llm', body()).then(loop);
        if (n.action === 'tool') return api('POST', '/web/tool', body({ id: n.id })).then(function (r) {
          return r && r.action === 'browser' ? pageAction(r, body) : null;
        }).then(loop);
        if (n.action === 'browser') return pageAction(n, body).then(loop);
        if (n.action === 'wait') return new Promise(function (r) { setTimeout(r, 1000); }).then(loop);
        return api('POST', '/web/end', body());
      });
    }
    return Promise.resolve().then(loop).catch(function (e) {
      if (e.data && (e.data.ended || e.data.driver_lost)) return;  // stopped, or another tab took over
      return api('POST', '/web/end', body({ error: e.message })).catch(function () {});
    }).then(function () { if (driving === me) { driving = null; renderState(); } });
  }

  // An answer of this chat that no tab drives (this tab was reloaded): take it over.
  function resumeWeb(s) {
    var t = s && s.web_turn;
    if (!t || t.session !== sessionId || driving) return;
    api('POST', '/web/claim', { turn: t.id }).then(function (r) {
      if (!driving) driveWeb(t.id, r.driver);
    }).catch(function () { elsewhere = true; renderState(); });  // another tab drives it; retried below while it answers
  }

  setInterval(function () {
    if (busy && !driving) api('GET', '/status').then(resumeWeb).catch(function () {});
  }, 5000);

  // Reloading or closing the tab hands the answer over instead of stopping it.
  window.addEventListener('pagehide', function () {
    if (!driving) return;
    var headers = authHeaders();
    headers['Content-Type'] = 'application/json';
    try {
      fetch(API + '/web/release', { method: 'POST', keepalive: true, headers: headers,
        body: JSON.stringify({ turn: driving.turn, driver: driving.driver }) });
    } catch (e) {}
  });


  function send(interrupt) {
    var text = input.value.trim();
    if (!text) return;
    input.value = '';
    if (question) { answer(text); return; }
    var page = pageContext();
    showSuggestions(false);
    remember();
    if (busy) {
      // Queued (or, with interrupt, first in the queue and the current answer stops).
      api('POST', '/chat', { session: sessionId, message: text, page: page, interrupt: !!interrupt })
        .then(function (r) { if (r.queued) refreshQueue(); refreshChats(); })
        .catch(function (e) { notice(e.message); input.value = text; if (e.data && e.data.chats) { chats = e.data.chats; renderChats(); replaceDialog(); } });
      return;
    }
    addUser(text);
    setBusy(true);
    var turn = current = addAssistant();
    turn.pending = true;
    sending = true;
    renderState();
    api('POST', '/chat', { session: sessionId, message: text, page: page }).then(function (r) {
      sending = false;
      renderState();
      if (r.turn && !turn.turn) turn.turn = r.turn;
      if (r.turn && r.driver) driveWeb(r.turn, r.driver);
      if (r.queued) {  // another tab started a turn first
        turn.el.remove();
        log.lastChild && log.lastChild.classList.contains('user') && log.lastChild.remove();
        if (current === turn) current = null;
        refreshQueue();
      }
      refreshChats();
    }).catch(function (e) {
      sending = false;
      renderState();
      if (e.data && e.data.chats) {  // two chats exist: nothing was created, keep what was typed
        turn.el.remove();
        log.lastChild && log.lastChild.classList.contains('user') && log.lastChild.remove();
        input.value = text;
        chats = e.data.chats;
        renderChats();
        replaceDialog();
      } else {
        finishTurn(turn, e.message);
      }
      if (current === turn) current = null;
      setBusy(false);
    });
  }

  function refreshQueue() {
    api('GET', '/status').then(function (s) { renderQueue(s.queue); }).catch(function () {});
  }

  form.addEventListener('submit', function (e) { e.preventDefault(); send(false); });
  input.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(e.ctrlKey || e.metaKey); }
    if (e.key === 'Escape' && embedded) window.parent.__askAI.close();
  });
  stopBtn.addEventListener('click', function () { api('POST', '/cancel', {}); });
  nowBtn.addEventListener('click', function () {
    if (input.value.trim()) send(true);
    else api('POST', '/cancel', {});
  });
  $('new').addEventListener('click', newChat);
  // Delete all data: the printer's (chats, images, notes, provider) and this browser's chat.
  function forgetLocal() {
    ['ask-ai-session', 'ask-ai-mcp'].forEach(function (k) {
      try { localStorage.removeItem(k); } catch (e) { /* private mode */ }
    });
  }
  $('wipe').addEventListener('click', function () {
    if (!window.confirm('Delete all Ask AI data?\n\nThe chats, camera images, remembered notes and the provider sign-in and keys are deleted from the printer. A running answer stops. This cannot be undone.')) return;
    $('wipe').disabled = true;
    $('wipe-err').textContent = '';
    api('POST', '/wipe', {}).then(function () { forgetLocal(); location.reload(); })
      .catch(function (e) { $('wipe').disabled = false; $('wipe-err').textContent = e.message; });
  });
  $('side-new').addEventListener('click', function () { if (view === 'settings') $('settings-close').click(); newChat(); });
  $('side-settings').addEventListener('click', function () { $('gear').click(); });
  if (!embedded) { document.documentElement.classList.add('app'); $('side').hidden = false; initSide(); }
  else $('full').hidden = false;  // the same chat on its own page (the chat is remembered in localStorage)
  $('gear').addEventListener('click', function () {
    settingsOpen = view !== 'settings';
    applyView(status);
    if (view === 'settings') $('settings').scrollTop = 0;
  });
  $('settings-close').addEventListener('click', function () { settingsOpen = false; applyView(status); input.focus(); });
  $('model').addEventListener('click', modelPicker);
  dropMenu($('chatpick'), $('chat-menu'), chatMenuItems);
  dropMenu($('chatmore'), $('chatmore-menu'), moreMenuItems);
  if (embedded) $('close').addEventListener('click', function () { window.parent.__askAI.close(); });
  else $('close').hidden = true;

  // The host page owns the panel's size (inject.js). The button shows the real state, which
  // follows this window's own resize; it is hidden when the panel already fills the screen.
  function syncExpand() {
    var api_ = embedded && window.parent.__askAI;
    var st = api_ && api_.state ? api_.state() : null;
    var pin = $('pin');
    pin.hidden = !st || st.narrow;
    if (!st) return;
    pin.title = st.pinned ? 'Unpin: the panel lies over the page again' : 'Pin: the page makes room for the panel';
    pin.setAttribute('aria-label', st.pinned ? 'Unpin panel' : 'Pin panel');
    pin.setAttribute('aria-pressed', st.pinned ? 'true' : 'false');
    pin.classList.toggle('on', !!st.pinned);
    document.documentElement.classList.toggle('wide', st.width >= 700);
  }
  $('pin').addEventListener('click', function () {
    var a = window.parent.__askAI;
    if (a.pin) a.pin(!a.state().pinned);
    syncExpand();
  });
  window.addEventListener('resize', syncExpand);
  syncExpand();
  window.addEventListener('message', function (e) {
    if (e.origin === location.origin && e.data && e.data.askAI === 'focus') { updatePage(); input.focus(); }
  });
  window.addEventListener('focus', updatePage);
  setInterval(updatePage, 2000);

  if (embedded) matchTheme();
  updatePage();
  // Load the log of the current chat, and what it is waiting for (confirmations, questions, queue).
  function loadSession() {
    return refreshStatus().then(function (s) {
      return api('GET', '/session/' + sessionId).then(function (data) {
        setBusy(!!(s && s.busy === sessionId));
        renderHistory(data.messages);
        if (s && s.busy === sessionId && !current) {
          current = addAssistant();
          var wt = s.web_turn;
          if (wt && wt.session === sessionId) {  // reloaded during an answer: what it said so far
            (wt.tools || []).forEach(function (tool, i) {
              toolChip(current, { id: 'r' + i, name: tool.name, phase: 'end', error: tool.error, input: tool.input,
                                  output: tool.output, images: tool.images });
            });
            addThinking(current, wt.thinking);
            current.text = wt.text || '';
            if (current.text) renderBody(current);
          }
        }
        ((s && s.pending_confirmations) || []).forEach(confirmCard);
        ((s && s.pending_questions) || []).forEach(function (q) { if (!q.session || q.session === sessionId) questionCard(q); });
        renderQueue(s && s.queue);
        resumeWeb(s);
        return s;
      });
    });
  }

  // A browser that remembers no chat opens the most recent one; with two chats and a
  // remembered id that no longer exists it does the same, instead of creating a third.
  refreshChats().then(function () {
    var known = chats.some(function (c) { return c.id === sessionId; });
    if (!known && chats.length && (!localStorage.getItem('ask-ai-session') || chats.length >= maxChats)) {
      sessionId = chats[0].id;
      remember();
    }
    renderChats();
    if (location.hash === '#replace' && chats.length) replaceDialog();  // for screenshots, like #provider
    return refreshStatus();
  }).then(function (s) {
    if (location.hash === '#model' && s && s.provider && s.provider.configured) modelPicker();  // for screenshots
    lastSeq = (s && s.seq) || 0;
    return loadSession();
  }).catch(function () {}).then(listen);
})();
