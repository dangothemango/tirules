#!/usr/bin/env python3
"""Local interactive SSE web UI & full card/component viewer for Jol-Nar Rules Bot.

Pure Python stdlib (ThreadingHTTPServer) serving:
  - GET /         Jol-Nar Rules Bot UI styled with tirules2.com's style.css & fonts/
                  (shows full verbatim text of retrieved cards, abilities, units, and sources)
  - GET /cards    Browsable catalog displaying ALL stored card, ability, flagship, unit,
                  leader, breakthrough, plot, ocean, trap, and planet text in corpus.sqlite
  - GET /api/cards?scope=official|homebrew|all  JSON list of all stored card_text records
  - GET /api/status  Server/API-key/DB status JSON
  - POST /api/ask Streams Server-Sent Events (SSE) progress steps + final answer JSON
  - GET /style.css, /fonts/*, /favicon.png (read-only from repo root)

Usage:
    python3 tools/jolnar/local_server.py [--port 8085]
"""
import argparse
import datetime
import http.server
import json
import mimetypes
import os
import re
import secrets
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot
import retrieval

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,32}$")
_SHARED_ANSWERS: dict[str, dict] = {}

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>Jol-Nar Rules Bot (Local Test)</title>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<link rel="icon" href="/favicon.png"/>
<link rel="stylesheet" type="text/css" href="/style.css"/>
<style>
  .jn-nav { margin: 0.4em 0 1em; font-size: 0.95em; }
  .jn-notice-warn {
    border-left: 3px solid #d97706; background: rgba(217,119,6,0.1);
    padding: 0.55em 0.85em; border-radius: 0 4px 4px 0; margin: 0.6em 0;
  }
  .jn-notice-note {
    border-left: 3px solid #6b8afd; background: rgba(107,138,253,0.08);
    padding: 0.55em 0.85em; border-radius: 0 4px 4px 0; margin: 0.6em 0;
  }
  .jn-box { margin: 1em 0; }
  .jn-textarea {
    width: 100%; box-sizing: border-box; min-height: 4.5em; padding: 0.65em;
    font: inherit; background: var(--bg, #fff); color: inherit;
    border: 1px solid #888; border-radius: 4px; resize: vertical;
  }
  .jn-controls {
    display: flex; flex-wrap: wrap; gap: 0.9em; align-items: center; margin-top: 0.6em;
  }
  .jn-controls select {
    padding: 0.25em 0.5em; font: inherit; background: var(--bg, #fff); color: inherit;
    border: 1px solid #888; border-radius: 4px;
  }
  .jn-btn {
    padding: 0.5em 1.1em; font: inherit; font-weight: bold; cursor: pointer;
    border: 1px solid #555; border-radius: 4px; background: #222; color: #fff;
  }
  .jn-btn:disabled { opacity: 0.55; cursor: wait; }
  .jn-panel {
    margin-top: 1.2em; padding: 0.8em 1em; border: 1px solid #7774; border-radius: 6px;
    background: rgba(127,127,127,0.06);
  }
  .jn-steps { list-style: none; padding-left: 0; margin: 0.4em 0 0; font-size: 0.95em; }
  .jn-steps li { padding: 0.2em 0; }
  .jn-step-time { opacity: 0.65; font-variant-numeric: tabular-nums; margin-right: 0.5em; }
  .jn-step-stage { font-weight: bold; text-transform: uppercase; font-size: 0.8em; margin-right: 0.4em; }
  .jn-badge {
    display: inline-block; padding: 0.15em 0.55em; border-radius: 4px; font-size: 0.85em;
    border: 1px solid #8886; margin-right: 0.4em;
  }
  .jn-answer { margin-top: 0.7em; }
  .jn-answer p, .jn-answer li { line-height: 1.5; }
  .jn-answer h2, .jn-answer h3, .jn-answer h4 { margin: 1.1em 0 0.45em; line-height: 1.25; }
  .jn-answer ol.jn-ol, .jn-answer ul.jn-ul { margin: 0.5em 0 0.8em; padding-left: 1.6em; }
  .jn-answer ol.jn-ol li, .jn-answer ul.jn-ul li { padding-bottom: 0.45em; break-inside: auto; }
  .jn-answer ol.jn-ol ul.jn-ul, .jn-answer ul.jn-ul ul.jn-ul { margin: 0.35em 0 0.2em; }
  .jn-answer blockquote.jn-quote {
    margin: 0.5em 0 0.6em 0; padding: 0.45em 0.85em;
    border-left: 3px solid #6b8afd; background: rgba(127,127,127,0.08);
    border-radius: 0 4px 4px 0;
  }
  .jn-answer blockquote.jn-quote p { padding: 0.15em 0; }
  .jn-answer code {
    padding: 0.1em 0.3em; border-radius: 3px; background: rgba(127,127,127,0.14);
    font-size: 0.92em;
  }
  .jn-answer pre.jn-code {
    padding: 0.65em 0.85em; border-radius: 4px; background: rgba(127,127,127,0.12);
    white-space: pre-wrap; word-break: break-word; overflow-x: auto;
  }
  .jn-answer pre.jn-code code { padding: 0; background: none; }
  .jn-answer hr { border: 0; border-top: 1px solid #8885; margin: 1em 0; }
  .jn-answer pre { white-space: pre-wrap; word-break: break-word; }
  .jn-warn { color: #b45309; }
  .jn-meta { font-size: 0.88em; opacity: 0.85; }
  details { margin-top: 0.9em; }
  details summary { cursor: pointer; font-weight: bold; }
  .jn-links li { margin: 0.25em 0; }
  .jn-card {
    border: 1px solid #8884; border-radius: 5px; padding: 0.65em 0.85em; margin: 0.6em 0;
    background: rgba(127,127,127,0.04);
  }
  .jn-card-head { display: flex; flex-wrap: wrap; gap: 0.45em; align-items: baseline; margin-bottom: 0.35em; }
  .jn-card-text { white-space: pre-wrap; margin: 0; font-family: inherit; font-size: 0.95em; line-height: 1.45; }
  .jn-sup { opacity: 0.65; }
</style>
</head>
<body>
<header><h1>Jol&ndash;Nar Rules Bot</h1></header>
<article>
<p class="jn-nav"><b>Local test harness</b> &middot; <a href="/cards">Browse all stored cards, abilities, flagships &amp; units &rarr;</a></p>
<p class="jn-notice-warn"><b>Warning:</b> This is AI, so rulings may be incorrect. Use your best judgement and include as much detail in your request for the best results. You do not need to add card or ability text. The bot will look it up.</p>
<p class="jn-notice-note">This costs me money. Please be respectful with how many queries you use, and if you like it please consider <a href="https://buymeacoffee.com/dangorman" target="_blank" rel="noopener">buying me a coffee</a>.</p>
<p class="jn-meta">Zero site files modified. Primary sources [1]&ndash;[15] and card text are used as proof; <code>tirules2.com</code> notes are linked for reference only. <span id="key-status"></span></p>

<form id="ask-form" class="jn-box">
  <label for="q"><b>Ask a Twilight Imperium 4th Edition rules question:</b></label>
  <textarea id="q" class="jn-textarea" maxlength="1200" placeholder="e.g., If a player with Integrated Economy gains control of a space station, can they produce units?"></textarea>
  <div class="jn-controls">
    <button id="ask-btn" class="jn-btn" type="submit">Ask Jol-Nar</button>
    <label><input type="checkbox" id="homebrew"/> Include Discordant Stars (homebrew)</label>
    <label><input type="checkbox" id="dry-run"/> Dry run (retrieval only, no API key needed)</label>
    <label>Thinking:
      <select id="thinking">
        <option value="low">low</option>
        <option value="medium" selected>medium</option>
        <option value="high">high</option>
      </select>
    </label>
  </div>
</form>

<section id="progress-panel" class="jn-panel" hidden>
  <b>Progress</b>
  <ul id="steps" class="jn-steps"></ul>
</section>

<section id="result-panel" class="jn-panel" hidden>
  <div id="badges"></div>
  <div id="answer" class="jn-answer"></div>
  <div id="links"></div>
  <div id="web-sources"></div>

  <details id="retrieved-cards-panel" open>
    <summary id="retrieved-cards-summary">Retrieved Cards, Abilities &amp; Units (full text)</summary>
    <div id="retrieved-cards-body"></div>
  </details>

  <details id="retrieved-sources-panel">
    <summary id="retrieved-sources-summary">Retrieved Primary Sources (full text)</summary>
    <div id="retrieved-sources-body"></div>
  </details>

  <details id="inspector">
    <summary>Token / Cost / Retrieval Inspector</summary>
    <pre id="inspector-body" class="jn-meta" style="white-space:pre-wrap;"></pre>
  </details>
</section>
</article>
<footer>
<p>Jol-Nar Rules Bot &mdash; Local prototype for <a href="https://tirules2.com/">tirules2.com</a>. <a href="/cards">All stored component text</a></p>
</footer>
<script>
(function () {
  var form = document.getElementById('ask-form');
  var btn = document.getElementById('ask-btn');
  var qEl = document.getElementById('q');
  var hbEl = document.getElementById('homebrew');
  var dryEl = document.getElementById('dry-run');
  var thEl = document.getElementById('thinking');
  var progPanel = document.getElementById('progress-panel');
  var stepsEl = document.getElementById('steps');
  var resPanel = document.getElementById('result-panel');
  var badgesEl = document.getElementById('badges');
  var answerEl = document.getElementById('answer');
  var linksEl = document.getElementById('links');
  var webEl = document.getElementById('web-sources');
  var cardsSummary = document.getElementById('retrieved-cards-summary');
  var cardsBody = document.getElementById('retrieved-cards-body');
  var sourcesSummary = document.getElementById('retrieved-sources-summary');
  var sourcesBody = document.getElementById('retrieved-sources-body');
  var inspBody = document.getElementById('inspector-body');
  var keyStatus = document.getElementById('key-status');

  fetch('/api/status').then(function (r) { return r.json(); }).then(function (s) {
    if (s.has_api_key) {
      keyStatus.textContent = 'Model: ' + s.model + ' (API key detected).';
    } else {
      keyStatus.innerHTML = '<span class="jn-warn">GEMINI_API_KEY not set — check "Dry run" to preview retrieval.</span>';
      dryEl.checked = true;
    }
  }).catch(function () {});

  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function renderInline(text) {
    var codes = [];
    var s = String(text).replace(/`([^`]+)`/g, function (_, code) {
      var idx = codes.length;
      codes.push('<code>' + esc(code) + '</code>');
      return '\u0000CODE' + idx + '\u0000';
    });
    s = esc(s);
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>');
    s = s.replace(/(^|[^*\w])\*([^*\n]+)\*(?!\*)/g, '$1<i>$2</i>');
    s = s.replace(/(^|[^\w])_([^_\n]+)_(?![\w])/g, '$1<i>$2</i>');
    s = s.replace(/\u0000CODE(\d+)\u0000/g, function (_, i) { return codes[Number(i)]; });
    return s;
  }

  function renderMd(md) {
    var lines = String(md || '').replace(/\r\n?/g, '\n').split('\n');
    var out = [];
    var i = 0;

    function isBlockStart(ln) {
      return /^```/.test(ln) ||
        /^#{1,4}\s+/.test(ln) ||
        /^(?:---+|\*\*\*+)\s*$/.test(ln) ||
        /^\s*>\s?/.test(ln) ||
        /^\s*\d+\.\s+/.test(ln) ||
        /^\s*[-*+]\s+/.test(ln);
    }

    function parseQuote() {
      var qLines = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ''));
        i++;
      }
      var inner = qLines.join('\n').split(/\n{2,}/).map(function (p) {
        return '<p>' + p.split('\n').map(renderInline).join('<br/>') + '</p>';
      }).join('');
      return '<blockquote class="jn-quote">' + inner + '</blockquote>';
    }

    function parseList(ordered) {
      var tag = ordered ? 'ol' : 'ul';
      var cls = ordered ? 'jn-ol' : 'jn-ul';
      var re = ordered ? /^(\s*)\d+\.\s+(.*)$/ : /^(\s*)[-*+]\s+(.*)$/;
      var baseIndent = (lines[i].match(re)[1] || '').length;
      var first = ordered ? parseInt(lines[i].trim(), 10) : 1;
      var items = [];

      while (i < lines.length) {
        var m = lines[i].match(re);
        if (!m || m[1].length !== baseIndent) break;
        var itemParts = [renderInline(m[2])];
        var subHtml = [];
        i++;

        while (i < lines.length) {
          var ln = lines[i];
          if (/^\s*$/.test(ln)) {
            // Look ahead: blank line ends the list unless next non-blank is indented or another item
            var j = i + 1;
            while (j < lines.length && /^\s*$/.test(lines[j])) j++;
            if (j < lines.length) {
              var nextLn = lines[j];
              if (/^\s*>\s?/.test(nextLn) || nextLn.match(/^(\s*)/)[1].length > baseIndent) {
                i = j;
                continue;
              }
              if (re.test(nextLn) && (nextLn.match(re)[1] || '').length === baseIndent) {
                i = j;
                break;
              }
            }
            break;
          }
          var nextSame = ln.match(re);
          if (nextSame && nextSame[1].length === baseIndent) break;
          var marker = ln.match(/^(\s*)(?:[-*+]|\d+\.)\s+/);
          if (marker && marker[1].length <= baseIndent) break;
          if (/^\s*>\s?/.test(ln)) {
            subHtml.push(parseQuote());
            continue;
          }
          var sub = ln.match(/^(\s+)([-*+]|\d+\.)\s+/);
          if (sub && sub[1].length > baseIndent) {
            subHtml.push(parseList(/\d/.test(sub[2])));
            continue;
          }
          if (/^#{1,4}\s+/.test(ln) || /^```/.test(ln) || /^(?:---+|\*\*\*+)\s*$/.test(ln)) break;
          // Continuation text inside the same list item
          var trimmed = ln.trim();
          if (subHtml.length) {
            subHtml.push('<p>' + renderInline(trimmed) + '</p>');
          } else {
            itemParts.push(renderInline(trimmed));
          }
          i++;
        }

        items.push('<li>' + itemParts.join('<br/>') + subHtml.join('') + '</li>');
      }
      return '<' + tag + ' class="' + cls + '"' + (first > 1 ? ' start="' + first + '"' : '') + '>' + items.join('') + '</' + tag + '>';
    }

    while (i < lines.length) {
      var ln = lines[i];
      if (/^\s*$/.test(ln)) { i++; continue; }

      if (/^```/.test(ln)) {
        var codeLines = [];
        i++;
        while (i < lines.length && !/^```/.test(lines[i])) {
          codeLines.push(lines[i]);
          i++;
        }
        if (i < lines.length) i++;
        out.push('<pre class="jn-code"><code>' + esc(codeLines.join('\n')) + '</code></pre>');
        continue;
      }

      var hm = ln.match(/^(#{1,4})\s+(.*)$/);
      if (hm) {
        var lvl = hm[1].length <= 2 ? 'h2' : (hm[1].length === 3 ? 'h3' : 'h4');
        out.push('<' + lvl + '>' + renderInline(hm[2]) + '</' + lvl + '>');
        i++;
        continue;
      }

      if (/^(?:---+|\*\*\*+)\s*$/.test(ln)) {
        out.push('<hr/>');
        i++;
        continue;
      }

      if (/^\s*>\s?/.test(ln)) {
        out.push(parseQuote());
        continue;
      }

      if (/^\s*\d+\.\s+/.test(ln)) {
        out.push(parseList(true));
        continue;
      }

      if (/^\s*[-*+]\s+/.test(ln)) {
        out.push(parseList(false));
        continue;
      }

      var pLines = [];
      while (i < lines.length && !/^\s*$/.test(lines[i]) && !isBlockStart(lines[i])) {
        pLines.push(renderInline(lines[i].trim()));
        i++;
      }
      out.push('<p>' + pLines.join('<br/>') + '</p>');
    }

    return out.join('\n');
  }

  function addStep(ev) {
    var li = document.createElement('li');
    li.innerHTML = '<span class="jn-step-time">' + esc((ev.elapsed_s || 0).toFixed(2)) + 's</span>' +
      '<span class="jn-step-stage">' + esc(ev.stage || '') + '</span> ' + esc(ev.message || '');
    stepsEl.appendChild(li);
  }

  qEl.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      if (!btn.disabled) {
        if (form.requestSubmit) form.requestSubmit();
        else form.dispatchEvent(new Event('submit', { cancelable: true }));
      }
    }
  });

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var q = qEl.value.trim();
    if (!q) return;
    btn.disabled = true;
    stepsEl.innerHTML = '';
    badgesEl.innerHTML = '';
    answerEl.innerHTML = '';
    linksEl.innerHTML = '';
    webEl.innerHTML = '';
    cardsBody.innerHTML = '';
    sourcesBody.innerHTML = '';
    inspBody.textContent = '';
    progPanel.hidden = false;
    resPanel.hidden = true;

    fetch('/api/ask', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        question: q,
        scope: hbEl.checked ? 'homebrew' : 'official',
        dry_run: dryEl.checked,
        thinking_level: thEl.value
      })
    }).then(function (resp) {
      if (!resp.ok || !resp.body) throw new Error('HTTP ' + resp.status);
      var reader = resp.body.getReader();
      var dec = new TextDecoder();
      var buf = '';
      function pump() {
        return reader.read().then(function (chunk) {
          if (chunk.done) return;
          buf += dec.decode(chunk.value, { stream: true });
          var parts = buf.split('\n\n');
          buf = parts.pop();
          parts.forEach(function (frame) {
            var evType = 'message', dataLine = '';
            frame.split('\n').forEach(function (ln) {
              if (ln.indexOf('event:') === 0) evType = ln.slice(6).trim();
              else if (ln.indexOf('data:') === 0) dataLine += ln.slice(5).trim();
            });
            if (!dataLine) return;
            var data = JSON.parse(dataLine);
            if (evType === 'progress') {
              addStep(data);
            } else if (evType === 'error') {
              resPanel.hidden = false;
              answerEl.innerHTML = '<p class="jn-warn"><b>Error:</b> ' + esc(data.error) + '</p>';
            } else if (evType === 'result') {
              showResult(data);
            }
          });
          return pump();
        });
      }
      return pump();
    }).catch(function (err) {
      resPanel.hidden = false;
      answerEl.innerHTML = '<p class="jn-warn"><b>Error:</b> ' + esc(err.message) + '</p>';
    }).finally(function () {
      btn.disabled = false;
    });
  });

  function showResult(r) {
    resPanel.hidden = false;
    badgesEl.innerHTML =
      '<span class="jn-badge">Scope: ' + esc(r.scope) + '</span>' +
      '<span class="jn-badge">' + (r.confidence === 'other' ? '' : 'Confidence: ') + esc(r.confidence_text || r.confidence) + '</span>' +
      (r.confidence_parts || []).map(function (p) {
        return '<span class="jn-badge">Part ' + esc(p.part) + ': ' + esc(p.score) + '/5 \u00b7 ' + esc(p.label) + '</span>';
      }).join('') +
      '<span class="jn-badge">Web search: ' + (r.used_web_search ? 'YES' : 'no') + '</span>' +
      '<span class="jn-badge">' + esc(r.elapsed_s) + 's</span>';

    var ret = r.retrieved || { primary: [], cards: [], notes: [] };
    if (r.dry_run) {
      answerEl.innerHTML =
        '<h3>Dry Run Retrieval Preview</h3>' +
        '<p>Retrieved <b>' + ret.primary.length + '</b> primary source chunks, <b>' +
        ret.cards.length + '</b> cards/abilities/units, and <b>' + ret.notes.length +
        '</b> site/homebrew notes. Full verbatim text is displayed below.</p>';
    } else {
      answerEl.innerHTML = renderMd(r.answer_markdown || '(empty answer)');
    }

    cardsSummary.textContent = 'Retrieved Cards, Abilities & Units — full text (' + ret.cards.length + ')';
    if (ret.cards.length) {
      cardsBody.innerHTML = ret.cards.map(function (x) {
        var cls = 'jn-card' + (x.removed ? ' jn-sup' : '');
        var scopeBadge = '<span class="jn-badge">' + esc(x.scope) + '</span>';
        var supBadge = x.removed ? '<span class="jn-badge">superseded</span>' : '';
        return '<div class="' + cls + '">' +
          '<div class="jn-card-head"><b>' + esc(x.title) + '</b> ' + scopeBadge + supBadge +
          ' <span class="jn-meta">' + esc(x.section) + '</span></div>' +
          '<pre class="jn-card-text">' + esc(x.content) + '</pre></div>';
      }).join('');
    } else {
      cardsBody.innerHTML = '<p class="jn-meta">No direct card/unit matches.</p>';
    }

    sourcesSummary.textContent = 'Retrieved Primary Sources — full text (' + ret.primary.length + ')';
    if (ret.primary.length) {
      sourcesBody.innerHTML = ret.primary.map(function (x) {
        var link = x.url ? ' &middot; <a href="' + esc(x.url) + '" target="_blank" rel="noopener">source</a>' : '';
        return '<div class="jn-card">' +
          '<div class="jn-card-head"><span class="jn-badge">Source ' + esc(x.source_id) + '</span> ' +
          '<b>' + esc(x.title) + '</b> <span class="jn-meta">' + esc(x.source_name) + ' &mdash; ' + esc(x.section) + link + '</span></div>' +
          '<pre class="jn-card-text">' + esc(x.content) + '</pre></div>';
      }).join('');
    } else {
      sourcesBody.innerHTML = '<p class="jn-meta">No direct primary source matches.</p>';
    }

    if (r.tirules_links && r.tirules_links.length) {
      linksEl.innerHTML = '<h3>Relevant tirules2.com Notes <small>(reference only, not proof)</small></h3><ul class="jn-links">' +
        r.tirules_links.map(function (l) {
          var cit = l.citations ? ' <sup>' + esc(l.citations) + '</sup>' : '';
          return '<li><a href="' + esc(l.url) + '" target="_blank" rel="noopener">' + esc(l.title || l.url) + '</a>' + cit +
            (l.note ? ' &mdash; ' + esc(l.note) : '') + '</li>';
        }).join('') + '</ul>';
    }
    if (r.web_sources && r.web_sources.length) {
      webEl.innerHTML = '<h3>Web Sources Checked</h3><ul class="jn-links">' +
        r.web_sources.map(function (s) {
          return '<li><a href="' + esc(s.url) + '" target="_blank" rel="noopener">' + esc(s.title) + '</a></li>';
        }).join('') + '</ul>';
    }

    var u = r.usage || {}, c = r.cost || {};
    inspBody.textContent = JSON.stringify({
      model: r.model,
      usage: u,
      cost_usd: c,
      uncertainty_reason: r.uncertainty_reason,
      web_queries: r.web_queries,
      tool_calls: ret.tool_calls || [],
      retrieved_counts: {
        primary: ret.primary.length,
        cards: ret.cards.length,
        notes: ret.notes.length
      }
    }, null, 2);
  }
})();
</script>
</body>
</html>
"""

CARDS_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>All Stored TI4 Cards, Abilities &amp; Units — Jol-Nar Rules Bot</title>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<link rel="icon" href="/favicon.png"/>
<link rel="stylesheet" type="text/css" href="/style.css"/>
<style>
  .jn-nav { margin: 0.4em 0 1em; font-size: 0.95em; }
  .jn-notice-warn {
    border-left: 3px solid #d97706; background: rgba(217,119,6,0.1);
    padding: 0.55em 0.85em; border-radius: 0 4px 4px 0; margin: 0.6em 0;
  }
  .jn-notice-note {
    border-left: 3px solid #6b8afd; background: rgba(107,138,253,0.08);
    padding: 0.55em 0.85em; border-radius: 0 4px 4px 0; margin: 0.6em 0;
  }
  .jn-filters {
    display: flex; flex-wrap: wrap; gap: 0.7em; align-items: center;
    padding: 0.75em 0.9em; border: 1px solid #7774; border-radius: 6px;
    background: rgba(127,127,127,0.06); margin: 0.9em 0;
  }
  .jn-filters input[type="search"], .jn-filters select {
    padding: 0.38em 0.5em; font: inherit; background: var(--bg, #fff); color: inherit;
    border: 1px solid #888; border-radius: 4px;
  }
  .jn-filters input[type="search"] { min-width: 14em; flex: 1 1 14em; }
  .jn-card {
    border: 1px solid #8884; border-radius: 5px; padding: 0.65em 0.85em; margin: 0.55em 0;
    background: rgba(127,127,127,0.04);
  }
  .jn-card-head { display: flex; flex-wrap: wrap; gap: 0.4em; align-items: baseline; margin-bottom: 0.3em; }
  .jn-card-text { white-space: pre-wrap; margin: 0; font-family: inherit; font-size: 0.95em; line-height: 1.45; }
  .jn-badge {
    display: inline-block; padding: 0.1em 0.48em; border-radius: 4px; font-size: 0.82em;
    border: 1px solid #8886;
  }
  .jn-sup { opacity: 0.62; }
  .jn-meta { font-size: 0.88em; opacity: 0.85; }
  .jn-btn {
    padding: 0.45em 1em; font: inherit; cursor: pointer;
    border: 1px solid #555; border-radius: 4px; background: #222; color: #fff;
  }
</style>
</head>
<body>
<header><h1>Stored TI4 Cards, Abilities &amp; Units</h1></header>
<article>
<p class="jn-nav"><a href="/">&larr; Back to Jol&ndash;Nar Rules Bot</a> &middot; Displays the full verbatim text of every component stored in <code>corpus.sqlite</code>.</p>

<div class="jn-filters">
  <label>Scope:
    <select id="f-scope">
      <option value="official" selected>Official only</option>
      <option value="all">Official + Discordant Stars (homebrew)</option>
      <option value="homebrew">Discordant Stars (homebrew) only</option>
    </select>
  </label>
  <label>Category:
    <select id="f-cat"><option value="">All categories</option></select>
  </label>
  <label>Faction:
    <select id="f-fac"><option value="">All factions</option></select>
  </label>
  <input type="search" id="f-q" placeholder="Filter by name, ability, unit, or text..."/>
  <label><input type="checkbox" id="f-sup" checked/> Show superseded</label>
</div>

<p id="status" class="jn-meta">Loading stored components…</p>
<div id="list"></div>
<p id="more-wrap" hidden><button id="more-btn" class="jn-btn" type="button">Show all remaining</button></p>
</article>
<footer>
<p>Source data: AsyncTI4/TI4_map_generator_bot (official expansions &amp; Discordant Stars). Local viewer for Jol-Nar Rules Bot.</p>
</footer>
<script>
(function () {
  var CAT_LABELS = {
    abilities: 'Faction Abilities',
    action_cards: 'Action Cards',
    agendas: 'Agendas',
    attachments: 'Attachments',
    breakthroughs: 'Breakthroughs',
    explores: 'Exploration Cards',
    factions: 'Faction Sheets',
    galactic_events: 'Galactic Events',
    genericcards: 'Plot / Trap Cards',
    leaders: 'Leaders (Agents / Commanders / Heroes)',
    ocean_cards: 'Ocean Cards (Deepwrought)',
    planets: 'Planets & Space Stations',
    promissory_notes: 'Promissory Notes',
    public_objectives: 'Public Objectives',
    relics: 'Relics',
    rules: 'Thunder\'s Edge Rule Cards',
    secret_objectives: 'Secret Objectives',
    strategy_cards: 'Strategy Cards',
    technologies: 'Technologies',
    units: 'Units (Flagships / Mechs / Ships / Structures)'
  };

  var fScope = document.getElementById('f-scope');
  var fCat = document.getElementById('f-cat');
  var fFac = document.getElementById('f-fac');
  var fQ = document.getElementById('f-q');
  var fSup = document.getElementById('f-sup');
  var statusEl = document.getElementById('status');
  var listEl = document.getElementById('list');
  var moreWrap = document.getElementById('more-wrap');
  var moreBtn = document.getElementById('more-btn');

  var allItems = [];
  var lastFiltered = [];
  var INITIAL_LIMIT = 300;
  var showAll = false;

  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function load() {
    statusEl.textContent = 'Loading stored components…';
    listEl.innerHTML = '';
    moreWrap.hidden = true;
    fetch('/api/cards?scope=' + encodeURIComponent(fScope.value))
      .then(function (r) { return r.json(); })
      .then(function (data) {
        allItems = data.cards || [];
        populateSelects();
        showAll = false;
        render();
      })
      .catch(function (err) {
        statusEl.textContent = 'Error loading cards: ' + err.message;
      });
  }

  function populateSelects() {
    var prevCat = fCat.value, prevFac = fFac.value;
    var cats = {}, facs = {};
    allItems.forEach(function (c) {
      if (c.category) cats[c.category] = (cats[c.category] || 0) + 1;
      var fk = c.faction || '(generic / non-faction)';
      facs[fk] = (facs[fk] || 0) + 1;
    });
    fCat.innerHTML = '<option value="">All categories (' + allItems.length + ')</option>' +
      Object.keys(cats).sort().map(function (k) {
        var lbl = CAT_LABELS[k] || k;
        return '<option value="' + esc(k) + '">' + esc(lbl) + ' (' + cats[k] + ')</option>';
      }).join('');
    fFac.innerHTML = '<option value="">All factions</option>' +
      Object.keys(facs).sort().map(function (k) {
        return '<option value="' + esc(k) + '">' + esc(k) + ' (' + facs[k] + ')</option>';
      }).join('');
    if (cats[prevCat]) fCat.value = prevCat;
    if (facs[prevFac]) fFac.value = prevFac;
  }

  function render() {
    var cat = fCat.value;
    var fac = fFac.value;
    var q = fQ.value.trim().toLowerCase();
    var incSup = fSup.checked;

    var filtered = allItems.filter(function (c) {
      if (!incSup && c.superseded) return false;
      if (cat && c.category !== cat) return false;
      var fk = c.faction || '(generic / non-faction)';
      if (fac && fk !== fac) return false;
      if (q) {
        var hay = (c.name + '\n' + c.category + '\n' + c.faction + '\n' + c.era + '\n' + c.text).toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
    });
    lastFiltered = filtered;

    var slice = showAll ? filtered : filtered.slice(0, INITIAL_LIMIT);
    statusEl.textContent = 'Showing ' + slice.length + ' of ' + filtered.length + ' matching records (' + allItems.length + ' total in scope).';

    listEl.innerHTML = slice.map(function (c) {
      var cls = 'jn-card' + (c.superseded ? ' jn-sup' : '');
      var catLbl = CAT_LABELS[c.category] || c.category;
      var meta = [catLbl, c.era, c.faction].filter(Boolean).join(' · ');
      var badges = '<span class="jn-badge">' + esc(c.scope) + '</span>' +
        (c.superseded ? ' <span class="jn-badge">superseded</span>' : '');
      return '<div class="' + cls + '">' +
        '<div class="jn-card-head"><b>' + esc(c.name) + '</b> ' + badges +
        ' <span class="jn-meta">' + esc(meta) + '</span></div>' +
        '<pre class="jn-card-text">' + esc(c.text) + '</pre></div>';
    }).join('');

    if (!showAll && filtered.length > INITIAL_LIMIT) {
      moreWrap.hidden = false;
      moreBtn.textContent = 'Show all ' + filtered.length + ' matching records';
    } else {
      moreWrap.hidden = true;
    }
  }

  fScope.addEventListener('change', load);
  fCat.addEventListener('change', function () { showAll = false; render(); });
  fFac.addEventListener('change', function () { showAll = false; render(); });
  fSup.addEventListener('change', function () { showAll = false; render(); });
  var qTimer;
  fQ.addEventListener('input', function () {
    clearTimeout(qTimer);
    qTimer = setTimeout(function () { showAll = false; render(); }, 120);
  });
  moreBtn.addEventListener('click', function () { showAll = true; render(); });

  load();
})();
</script>
</body>
</html>
"""


class JolNarHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[jolnar] " + (fmt % args) + "\n")

    def _cors_origin(self) -> str:
        origin = (self.headers.get("Origin") or "").strip()
        if re.match(r"^http://(?:localhost|homebrew\.localhost|127\.0\.0\.1)(?::\d+)?$", origin):
            return origin
        return ""

    def _send_cors_headers(self):
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _send_bytes(self, status: int, content_type: str, data: bytes):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._send_cors_headers()
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_sse(self, event: str, payload: dict):
        msg = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        self.wfile.write(msg)
        self.wfile.flush()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/ask":
            self._send_bytes(200, "text/html; charset=utf-8", INDEX_HTML.encode("utf-8"))
            return
        if path == "/cards":
            self._send_bytes(200, "text/html; charset=utf-8", CARDS_HTML.encode("utf-8"))
            return
        if path == "/api/answer":
            share_id = (qs.get("id") or [""])[0].strip()
            if not _SHARE_ID_RE.match(share_id):
                self._send_bytes(400, "application/json; charset=utf-8", b'{"error":"Invalid answer id"}')
                return
            saved = _SHARED_ANSWERS.get(share_id)
            if saved is None:
                self._send_bytes(404, "application/json; charset=utf-8", b'{"error":"Saved answer not found"}')
                return
            data = json.dumps(saved, ensure_ascii=False).encode("utf-8")
            self._send_bytes(200, "application/json; charset=utf-8", data)
            return
        if path == "/api/cards":
            scope = (qs.get("scope") or ["official"])[0]
            if scope not in ("official", "homebrew", "all"):
                scope = "official"
            conn = retrieval.open_db(retrieval.DEFAULT_DB)
            try:
                cards = retrieval.list_all_cards(conn, scope=scope)
            finally:
                conn.close()
            data = json.dumps({"scope": scope, "count": len(cards), "cards": cards}, ensure_ascii=False).encode("utf-8")
            self._send_bytes(200, "application/json; charset=utf-8", data)
            return
        if path == "/api/status":
            data = json.dumps({
                "model": bot.DEFAULT_MODEL,
                "has_api_key": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
                "db_exists": os.path.exists(retrieval.DEFAULT_DB),
            }).encode("utf-8")
            self._send_bytes(200, "application/json; charset=utf-8", data)
            return
        # Serve read-only static assets from repo root (style.css, favicon.png, fonts/*)
        if path in ("/style.css", "/favicon.png") or path.startswith("/fonts/"):
            rel = path.lstrip("/")
            full = os.path.realpath(os.path.join(ROOT, rel))
            if full.startswith(os.path.realpath(ROOT) + os.sep) and os.path.isfile(full):
                ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
                if full.endswith(".woff2"):
                    ctype = "font/woff2"
                with open(full, "rb") as f:
                    self._send_bytes(200, ctype, f.read())
                return
        self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/feedback":
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > 1024:
                self._send_bytes(400, "application/json; charset=utf-8", b'{"error":"Invalid request body length"}')
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                self._send_bytes(400, "application/json; charset=utf-8", b'{"error":"Invalid JSON"}')
                return
            log_id = str(body.get("log_id") or "").strip()
            rating = str(body.get("rating") or "").strip().lower()
            if not re.match(r"^log#\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z#[0-9a-f]{6,16}$", log_id) or rating not in ("up", "down"):
                self._send_bytes(400, "application/json; charset=utf-8", b'{"error":"Invalid feedback request"}')
                return
            sys.stderr.write(f"[jolnar-feedback] {json.dumps({'log_id': log_id, 'rating': rating})}\n")
            data = json.dumps({"ok": True, "rating": rating}).encode("utf-8")
            self._send_bytes(200, "application/json; charset=utf-8", data)
            return
        if path != "/api/ask":
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 8192:
            self._send_bytes(400, "application/json; charset=utf-8", b'{"error":"Invalid request body length"}')
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send_bytes(400, "application/json; charset=utf-8", b'{"error":"Invalid JSON"}')
            return

        question = str(body.get("question") or "").strip()[:1200]
        if not question:
            self._send_bytes(400, "application/json; charset=utf-8", b'{"error":"Question is required"}')
            return
        scope = "homebrew" if body.get("scope") == "homebrew" else "official"
        dry_run = bool(body.get("dry_run"))
        thinking = str(body.get("thinking_level") or "medium")
        if thinking not in ("minimal", "low", "medium", "high"):
            thinking = "medium"

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self._send_cors_headers()
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        try:
            res = bot.ask(
                question,
                scope=scope,
                dry_run=dry_run,
                thinking_level=thinking,
                on_progress=lambda ev: self._send_sse("progress", ev),
            )
            if not dry_run:
                ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                res["log_id"] = f"log#{ts}#{os.urandom(8).hex()}"
                share_id = secrets.token_urlsafe(16)
                saved = dict(res)
                saved["share_id"] = share_id
                saved["source"] = "web"
                saved["created_at"] = ts
                _SHARED_ANSWERS[share_id] = saved
                res["share_id"] = share_id
            self._send_sse("result", res)
        except Exception as e:
            self._send_sse("error", {"error": str(e)})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8085)
    args = ap.parse_args()
    srv = http.server.ThreadingHTTPServer((args.host, args.port), JolNarHandler)
    print(f"Jol-Nar Rules Bot listening on http://{args.host}:{args.port}/ (Ctrl+C to stop)")
    print(f"All stored cards viewer: http://{args.host}:{args.port}/cards")
    print(f"GEMINI_API_KEY set: {bool(os.environ.get('GEMINI_API_KEY', '').strip())} | model: {bot.DEFAULT_MODEL}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
