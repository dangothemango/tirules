<?php
// Jol-Nar Rules Bot (/askjolnar): streams live progress and answers from the AWS Lambda backend
// (tools/jolnar/lambda_server.py, stack tirules-jolnar-bot).
//   - Main site (tirules2.com): official sources only (never homebrew).
//   - Homebrew site (homebrew.tirules2.com): official sources + Discordant Stars homebrew.
//   - Lite site (lite.tirules2.com): no JavaScript, links back to the full site's /askjolnar.
// Not indexed (prefix.php emits noindex, follow). Not in sitemap.xml.
include "prefix.php";

$ask_api_base = getenv('JOLNAR_API_BASE') ?: 'https://cercklsrns7tmuib6af37mcmvq0dlfau.lambda-url.us-east-1.on.aws';
$ask_scope = !empty($is_homebrew) ? 'homebrew' : 'official';
$ask_turnstile_site_key = getenv('TURNSTILE_SITE_KEY');
if ($ask_turnstile_site_key === false) {
    $ask_turnstile_site_key = '0x4AAAAAAG9FP_czwwYbwlvY';
}
?>
<header><h1>Jol&ndash;Nar Rules Bot</h1><p class="header-sub"><a href="/discord">I&rsquo;m a Discord bot!</a></p></header>
<article class="ask-page">
<?php if (!empty($is_lite)) { ?>
<p>Jol&ndash;Nar Rules Bot requires JavaScript to stream live progress and is only available on the full site. You can <a href="<?php echo htmlspecialchars(lite_url(false, '/askjolnar')); ?>">open Jol&ndash;Nar Rules Bot on the full site</a>, or <a href="/search">search the rules</a> here.</p>
<?php } else { ?>
<p class="ask-warn"><b>Warning:</b> This is AI, so rulings may be incorrect. Use your best judgement and include as much detail in your request for the best results. You do not need to add card or ability text. The bot will look it up.</p>
<p class="ask-note">This costs me money. Please be respectful with how many queries you use, and if you like it please consider <a href="https://buymeacoffee.com/dangorman" target="_blank" rel="noopener">buying me a coffee</a>.</p>
<p class="ask-meta"><?php echo !empty($is_homebrew)
    ? 'Includes official primary sources [1]&ndash;[15], card text, and unofficial <i>Discordant Stars</i> homebrew notes/cards; site notes are linked for reference only.'
    : 'Primary sources [1]&ndash;[15] and card text are used as proof; <code>tirules2.com</code> notes are linked for reference only.'; ?> <span id="ask-budget"></span></p>

<form id="ask-form" class="ask-form">
<label for="ask-q">Ask a Twilight Imperium 4th Edition rules question:</label>
<textarea id="ask-q" maxlength="1200" autofocus placeholder="e.g., If a player with Integrated Economy gains control of a space station, can they produce units?"></textarea>
<div class="report-trap" aria-hidden="true"><label>Website <input type="text" id="ask-website" name="website" tabindex="-1" autocomplete="off"/></label></div>
<div class="ask-controls">
<button id="ask-btn" type="submit">Ask Jol&ndash;Nar</button>
<?php if ($ask_turnstile_site_key !== '') { ?>
<div id="ask-turnstile" class="ask-turnstile"></div>
<span id="ask-turnstile-status" class="ask-meta"></span>
<?php } ?>
</div>
</form>

<noscript><p>Jol&ndash;Nar Rules Bot requires JavaScript to stream live progress. You can still <a href="/search">search the rules</a> without JavaScript.</p></noscript>

<section id="ask-progress" class="ask-panel" hidden>
<b>Progress</b>
<ul id="ask-steps" class="ask-steps"></ul>
</section>

<section id="ask-result" class="ask-panel" hidden>
<div id="ask-badges"></div>
<div id="ask-homebrew-hint" class="ask-homebrew-hint" hidden></div>
<div id="ask-answer" class="ask-answer"></div>
<div id="ask-feedback" class="ask-feedback" hidden>
<span class="ask-meta">Was this answer helpful?</span>
<button type="button" class="ask-fb-btn" data-rating="up" aria-label="Thumbs up" aria-pressed="false">&#128077; Helpful</button>
<button type="button" class="ask-fb-btn" data-rating="down" aria-label="Thumbs down" aria-pressed="false">&#128078; Incorrect / unhelpful</button>
<span id="ask-feedback-status" class="ask-meta"></span>
</div>
<div id="ask-links"></div>
<div id="ask-web"></div>

<details id="ask-counterargs-panel" hidden>
<summary id="ask-counterargs-summary">Counterargument considered</summary>
<div id="ask-counterargs-body"></div>
</details>

<details id="ask-cards-panel">
<summary id="ask-cards-summary">Retrieved Cards, Abilities &amp; Units (full text)</summary>
<div id="ask-cards-body"></div>
</details>

<details id="ask-sources-panel">
<summary id="ask-sources-summary">Retrieved Primary Sources (full text)</summary>
<div id="ask-sources-body"></div>
</details>
</section>

<script>
(function () {
  var API_BASE = <?php echo json_encode(rtrim($ask_api_base, '/')); ?>;
  var SCOPE = <?php echo json_encode($ask_scope); ?>;
  var TURNSTILE_SITE_KEY = <?php echo json_encode($ask_turnstile_site_key); ?>;
  var form = document.getElementById('ask-form');
  var btn = document.getElementById('ask-btn');
  var qEl = document.getElementById('ask-q');
  var siteEl = document.getElementById('ask-website');
  var budgetEl = document.getElementById('ask-budget');
  var tsContainer = document.getElementById('ask-turnstile');
  var tsStatusEl = document.getElementById('ask-turnstile-status');
  var progPanel = document.getElementById('ask-progress');
  var stepsEl = document.getElementById('ask-steps');
  var resPanel = document.getElementById('ask-result');
  var badgesEl = document.getElementById('ask-badges');
  var hbHintEl = document.getElementById('ask-homebrew-hint');
  var answerEl = document.getElementById('ask-answer');
  var fbWrap = document.getElementById('ask-feedback');
  var fbStatus = document.getElementById('ask-feedback-status');
  var fbBtns = fbWrap ? fbWrap.querySelectorAll('.ask-fb-btn') : [];
  var currentLogId = '';
  var currentVote = '';
  var linksEl = document.getElementById('ask-links');
  var webEl = document.getElementById('ask-web');
  var counterargsPanel = document.getElementById('ask-counterargs-panel');
  var counterargsSummary = document.getElementById('ask-counterargs-summary');
  var counterargsBody = document.getElementById('ask-counterargs-body');
  var cardsSummary = document.getElementById('ask-cards-summary');
  var cardsBody = document.getElementById('ask-cards-body');
  var sourcesSummary = document.getElementById('ask-sources-summary');
  var sourcesBody = document.getElementById('ask-sources-body');

  function refreshBudget() {
    fetch(API_BASE + '/api/status').then(function (r) { return r.json(); }).then(function (s) {
      if (!s.has_api_key) {
        budgetEl.textContent = 'AI backend is currently offline.';
      } else if (typeof s.spent_usd === 'number' && typeof s.budget_usd === 'number') {
        budgetEl.textContent = 'Model: ' + (s.model || 'gemini-helium') + ' \u00b7 Monthly budget: $' + s.spent_usd.toFixed(2) + ' / $' + s.budget_usd.toFixed(2) + ' used.';
      }
    }).catch(function () {});
  }
  refreshBudget();

  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  // Model-supplied URLs: only http(s) web links, and only https tirules2.com links for site notes.
  function isWebUrl(u) { return /^https?:\/\/[^\s]+$/i.test(String(u || '')); }
  function isSiteUrl(u) { return /^https:\/\/(www\.|homebrew\.)?tirules2\.com(\/[^\s]*)?$/i.test(String(u || '')); }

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
      return '<blockquote class="ask-quote">' + inner + '</blockquote>';
    }

    function parseList(ordered) {
      var tag = ordered ? 'ol' : 'ul';
      var cls = ordered ? 'ask-ol' : 'ask-ul';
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
        out.push('<pre class="ask-code"><code>' + esc(codeLines.join('\n')) + '</code></pre>');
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
    li.innerHTML = '<span class="ask-step-time">' + esc((ev.elapsed_s || 0).toFixed(2)) + 's</span>' +
      '<span class="ask-step-stage">' + esc(ev.stage || '') + '</span> ' + esc(ev.message || '');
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

  var tsWidgetId = null;
  var tsToken = '';
  var tsPendingSubmit = false;
  var tsPendingQ = '';
  var tsScriptFailed = false;
  var tsError = '';
  var tsWaitTimer = null;

  function setTsStatus(msg) {
    if (tsStatusEl) tsStatusEl.textContent = msg || '';
  }

  function clearTsTimer() {
    if (tsWaitTimer) {
      clearTimeout(tsWaitTimer);
      tsWaitTimer = null;
    }
  }

  function showError(msg) {
    resPanel.hidden = false;
    answerEl.innerHTML = '<p class="report-error"><b>Error:</b> ' + esc(msg) + '</p>';
  }

  function resetTurnstile() {
    tsToken = '';
    tsError = '';
    if (TURNSTILE_SITE_KEY && window.turnstile && tsWidgetId !== null) {
      try { window.turnstile.reset(tsWidgetId); } catch (e) {}
    }
  }

  function getTsTheme() {
    var t = document.documentElement.dataset.theme;
    return (t === 'dark' || t === 'light') ? t : 'auto';
  }

  function initTurnstile() {
    if (!TURNSTILE_SITE_KEY || !tsContainer || !window.turnstile || tsWidgetId !== null) return;
    tsWidgetId = window.turnstile.render(tsContainer, {
      sitekey: TURNSTILE_SITE_KEY,
      appearance: 'interaction-only',
      theme: getTsTheme(),
      callback: function (token) {
        tsToken = token || '';
        tsError = '';
        setTsStatus('');
        if (tsPendingSubmit) {
          var pq = tsPendingQ;
          tsPendingSubmit = false;
          tsPendingQ = '';
          clearTsTimer();
          submitQuestion(pq, tsToken);
          tsToken = '';
        }
      },
      'expired-callback': function () {
        tsToken = '';
        resetTurnstile();
      },
      'error-callback': function () {
        tsToken = '';
        tsError = 'Human verification failed to complete. Please try again.';
        setTsStatus('');
        if (tsPendingSubmit) {
          tsPendingSubmit = false;
          tsPendingQ = '';
          clearTsTimer();
          btn.disabled = false;
          showError(tsError);
        }
      }
    });
  }

  window.onTurnstileLoad = initTurnstile;
  window.__tsLoadError = function () {
    tsScriptFailed = true;
    tsError = 'Cloudflare Turnstile failed to load (it may be blocked by a browser extension). Please allow challenges.cloudflare.com and reload.';
    if (tsPendingSubmit) {
      tsPendingSubmit = false;
      tsPendingQ = '';
      clearTsTimer();
      btn.disabled = false;
      setTsStatus('');
      showError(tsError);
    }
  };
  if (TURNSTILE_SITE_KEY && window.turnstile) {
    initTurnstile();
  }

  function resetFeedback() {
    currentLogId = '';
    currentVote = '';
    if (!fbWrap) return;
    fbWrap.hidden = true;
    if (fbStatus) fbStatus.textContent = '';
    for (var k = 0; k < fbBtns.length; k++) {
      fbBtns[k].classList.remove('ask-fb-active');
      fbBtns[k].setAttribute('aria-pressed', 'false');
      fbBtns[k].disabled = false;
    }
  }

  for (var fk = 0; fk < fbBtns.length; fk++) {
    fbBtns[fk].addEventListener('click', function () {
      var rating = this.getAttribute('data-rating');
      if (!currentLogId || !rating || rating === currentVote) return;
      for (var m = 0; m < fbBtns.length; m++) fbBtns[m].disabled = true;
      if (fbStatus) fbStatus.textContent = 'Saving\u2026';
      fetch(API_BASE + '/api/feedback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ log_id: currentLogId, rating: rating })
      }).then(function (resp) {
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        currentVote = rating;
        for (var m = 0; m < fbBtns.length; m++) {
          var active = fbBtns[m].getAttribute('data-rating') === rating;
          fbBtns[m].classList.toggle('ask-fb-active', active);
          fbBtns[m].setAttribute('aria-pressed', active ? 'true' : 'false');
          fbBtns[m].disabled = false;
        }
        if (fbStatus) {
          fbStatus.textContent = rating === 'up'
            ? 'Thanks for the feedback!'
            : 'Thanks \u2014 logged! You can also report details with the bug button in the top left.';
        }
      }).catch(function () {
        for (var m = 0; m < fbBtns.length; m++) fbBtns[m].disabled = false;
        if (fbStatus) fbStatus.textContent = 'Could not save feedback.';
      });
    });
  }

  function submitQuestion(q, token) {
    if (window.history && window.history.replaceState && window.location.search.indexOf('id=') !== -1) {
      window.history.replaceState({}, '', window.location.pathname);
    }
    btn.disabled = true;
    setTsStatus('');
    resetFeedback();
    stepsEl.innerHTML = '';
    badgesEl.innerHTML = '';
    if (hbHintEl) {
      hbHintEl.hidden = true;
      hbHintEl.innerHTML = '';
    }
    answerEl.innerHTML = '';
    linksEl.innerHTML = '';
    webEl.innerHTML = '';
    if (counterargsPanel) {
      counterargsPanel.hidden = true;
      counterargsPanel.open = false;
      counterargsBody.innerHTML = '';
    }
    cardsBody.innerHTML = '';
    sourcesBody.innerHTML = '';
    progPanel.hidden = false;
    resPanel.hidden = true;

    fetch(API_BASE + '/api/ask', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        question: q,
        scope: SCOPE,
        thinking_level: 'medium',
        website: siteEl ? (siteEl.value || '') : '',
        turnstile_token: token || ''
      })
    }).then(function (resp) {
      if (!resp.ok) {
        return resp.text().then(function (txt) {
          var msg = 'HTTP ' + resp.status;
          try {
            var parsed = JSON.parse(txt);
            if (parsed && parsed.error) msg = parsed.error;
          } catch (e) {}
          throw new Error(msg);
        });
      }
      if (!resp.body) throw new Error('HTTP ' + resp.status);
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
              showError(data.error);
            } else if (evType === 'result') {
              showResult(data);
            }
          });
          return pump();
        });
      }
      return pump();
    }).catch(function (err) {
      showError(err.message);
    }).finally(function () {
      btn.disabled = false;
      resetTurnstile();
    });
  }

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var q = qEl.value.trim();
    if (!q || btn.disabled) return;
    if (!TURNSTILE_SITE_KEY) {
      submitQuestion(q, '');
      return;
    }
    if (tsScriptFailed) {
      showError(tsError || 'Cloudflare Turnstile failed to load. Please allow challenges.cloudflare.com and reload.');
      return;
    }
    if (tsToken) {
      var tok = tsToken;
      tsToken = '';
      submitQuestion(q, tok);
      return;
    }
    tsPendingSubmit = true;
    tsPendingQ = q;
    btn.disabled = true;
    setTsStatus('Completing verification\u2026');
    if (tsError) {
      resetTurnstile();
    } else if (window.turnstile && tsWidgetId === null) {
      initTurnstile();
    }
    clearTsTimer();
    tsWaitTimer = setTimeout(function () {
      if (tsPendingSubmit) {
        tsPendingSubmit = false;
        tsPendingQ = '';
        btn.disabled = false;
        setTsStatus('');
        showError('Verification timed out. Please complete the check and try again.');
      }
    }, 20000);
  });

  function showResult(r) {
    resPanel.hidden = false;
    badgesEl.innerHTML =
      '<span class="ask-badge">Scope: ' + esc(r.scope || SCOPE) + '</span>' +
      '<span class="ask-badge">' + (r.confidence === 'other' ? '' : 'Confidence: ') + esc(r.confidence_text || r.confidence) + '</span>' +
      (r.confidence_parts || []).map(function (p) {
        return '<span class="ask-badge">Part ' + esc(p.part) + ': ' + esc(p.score) + '/5 \u00b7 ' + esc(p.label) + '</span>';
      }).join('') +
      '<span class="ask-badge">Web search: ' + (r.used_web_search ? 'yes' : 'no') + '</span>' +
      '<span class="ask-badge">' + esc(r.elapsed_s) + 's</span>' +
      (r.cached ? '<span class="ask-badge">cached</span>' : '');
    refreshBudget();

    if (hbHintEl) {
      if (r.homebrew_hint && SCOPE === 'official') {
        var hbQ = String(r.question || (qEl ? qEl.value : '') || '').trim();
        var hbUrl = 'https://homebrew.tirules2.com/askjolnar' + (hbQ ? '?q=' + encodeURIComponent(hbQ) : '');
        hbHintEl.innerHTML = '<b>Are you asking a homebrew question?</b> This site only checks official rules. <a href="' + esc(hbUrl) + '">Ask on homebrew.tirules2.com</a> (includes unofficial <i>Discordant Stars</i> rules).';
        hbHintEl.hidden = false;
      } else {
        hbHintEl.hidden = true;
        hbHintEl.innerHTML = '';
      }
    }

    answerEl.innerHTML = renderMd(r.answer_markdown || '(empty answer)');
    resetFeedback();
    if (fbWrap && r.log_id) {
      currentLogId = r.log_id;
      fbWrap.hidden = false;
    }

    var ret = r.retrieved || { primary: [], cards: [], notes: [] };
    cardsSummary.textContent = 'Retrieved Cards, Abilities & Units — full text (' + ret.cards.length + ')';
    if (ret.cards.length) {
      cardsBody.innerHTML = ret.cards.map(function (x) {
        var cls = 'ask-card' + (x.removed ? ' ask-sup' : '');
        var scopeBadge = '<span class="ask-badge">' + esc(x.scope) + '</span>';
        var supBadge = x.removed ? '<span class="ask-badge">superseded</span>' : '';
        return '<div class="' + cls + '">' +
          '<div class="ask-card-head"><b>' + esc(x.title) + '</b> ' + scopeBadge + supBadge +
          ' <span class="ask-meta">' + esc(x.section) + '</span></div>' +
          '<pre class="ask-card-text">' + esc(x.content) + '</pre></div>';
      }).join('');
    } else {
      cardsBody.innerHTML = '<p class="ask-meta">No direct card or unit matches.</p>';
    }

    sourcesSummary.textContent = 'Retrieved Primary Sources — full text (' + ret.primary.length + ')';
    if (ret.primary.length) {
      sourcesBody.innerHTML = ret.primary.map(function (x) {
        var link = isWebUrl(x.url) ? ' &middot; <a href="' + esc(x.url) + '" target="_blank" rel="noopener">source</a>' : '';
        return '<div class="ask-card">' +
          '<div class="ask-card-head"><span class="ask-badge">Source ' + esc(x.source_id) + '</span> ' +
          '<b>' + esc(x.title) + '</b> <span class="ask-meta">' + esc(x.source_name) + ' &mdash; ' + esc(x.section) + link + '</span></div>' +
          '<pre class="ask-card-text">' + esc(x.content) + '</pre></div>';
      }).join('');
    } else {
      sourcesBody.innerHTML = '<p class="ask-meta">No direct primary source matches.</p>';
    }

    var siteLinks = (r.tirules_links || []).filter(function (l) { return l && isSiteUrl(l.url); });
    var webLinks = (r.web_sources || []).filter(function (s) { return s && isWebUrl(s.url); });
    if (siteLinks.length) {
      linksEl.innerHTML = '<h3>Relevant tirules2.com Notes <small>(reference only, not proof)</small></h3><ul class="ask-links">' +
        siteLinks.map(function (l) {
          var cit = l.citations ? ' <sup>' + esc(l.citations) + '</sup>' : '';
          return '<li><a href="' + esc(l.url) + '" target="_blank" rel="noopener">' + esc(l.title || l.url) + '</a>' + cit +
            (l.note ? ' &mdash; ' + esc(l.note) : '') + '</li>';
        }).join('') + '</ul>';
    }
    if (webLinks.length) {
      webEl.innerHTML = '<h3>Web Sources Checked</h3><ul class="ask-links">' +
        webLinks.map(function (s) {
          return '<li><a href="' + esc(s.url) + '" target="_blank" rel="noopener">' + esc(s.title) + '</a></li>';
        }).join('') + '</ul>';
    }

    if (counterargsPanel) {
      var cargs = Array.isArray(r.counterarguments) ? r.counterarguments : [];
      if (cargs.length) {
        counterargsPanel.open = false;
        counterargsSummary.textContent = cargs.length === 1
          ? 'Counterargument considered'
          : 'Counterarguments considered (' + cargs.length + ')';
        counterargsBody.innerHTML = '<ul class="ask-ul">' + cargs.map(function (c) {
          var lead = c.part ? '<b>Part ' + esc(c.part) + ':</b> ' : '';
          return '<li>' + lead + renderInline(c.reading || '') +
            '<br/><b>Ruled out by:</b> ' + renderInline(c.ruled_out_by || '') + '</li>';
        }).join('') + '</ul>';
        counterargsPanel.hidden = false;
      } else {
        counterargsPanel.hidden = true;
        counterargsPanel.open = false;
        counterargsBody.innerHTML = '';
      }
    }
  }

  function loadSharedAnswer() {
    if (!window.URLSearchParams) return;
    var params = new URLSearchParams(window.location.search);
    var shareId = (params.get('id') || '').trim();
    if (!shareId || !/^[A-Za-z0-9_-]{16,32}$/.test(shareId)) {
      var prefillQ = (params.get('q') || '').trim();
      if (prefillQ && qEl) qEl.value = prefillQ.slice(0, 1200);
      return;
    }
    resPanel.hidden = false;
    badgesEl.innerHTML = '';
    if (hbHintEl) {
      hbHintEl.hidden = true;
      hbHintEl.innerHTML = '';
    }
    linksEl.innerHTML = '';
    webEl.innerHTML = '';
    if (counterargsPanel) {
      counterargsPanel.hidden = true;
      counterargsPanel.open = false;
      counterargsBody.innerHTML = '';
    }
    cardsBody.innerHTML = '';
    sourcesBody.innerHTML = '';
    resetFeedback();
    answerEl.innerHTML = '<p class="ask-meta">Loading saved answer\u2026</p>';
    fetch(API_BASE + '/api/answer?id=' + encodeURIComponent(shareId)).then(function (resp) {
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      return resp.json();
    }).then(function (data) {
      if (data && data.question && qEl) qEl.value = data.question;
      showResult(data);
    }).catch(function () {
      showError('Saved answer could not be found or is no longer available.');
    });
  }
  loadSharedAnswer();
})();
</script>
<?php if ($ask_turnstile_site_key !== '') { ?>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?onload=onTurnstileLoad&amp;render=explicit" async defer onerror="window.__tsLoadError &amp;&amp; window.__tsLoadError()"></script>
<?php } ?>
<?php } ?>
</article>
<?php include "suffix.php"; ?>
