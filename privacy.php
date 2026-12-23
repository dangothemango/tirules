<?php
// Privacy Policy (/privacy) for tirules2.com and the Jol-Nar Discord Bot.
// Pure server-rendered PHP, zero JavaScript.
include "prefix.php";
?>
<header><h1>Privacy Policy</h1></header>
<article class="discord-page">
<p class="ask-meta">Last updated: December 23, 2026.</p>

<p>This Privacy Policy explains what information <b>tirules2.com</b> (including <code>homebrew.tirules2.com</code> and <code>lite.tirules2.com</code>), the Jol&ndash;Nar Rules Bot web interface (<a href="/askjolnar">/askjolnar</a>), and the Jol&ndash;Nar Discord Bot (<a href="/discord">/discord</a>) collect, how it is used, and how long it is kept.</p>

<h2>1. Overview</h2>
<p>There are no ads, analytics scripts, or third-party tracking cookies on <code>tirules2.com</code>. We collect only the minimum data needed to run the rules site, operate the AI assistant within its budget, prevent abuse, and respond to bug reports.</p>

<h2>2. Discord Bot (<code>/tirules</code> and <code>/card</code>)</h2>
<p>The bot uses Discord slash commands only (<code>applications.commands</code> scope). It cannot read server messages, monitor channels, or access message history.</p>
<ul>
<li><b>What is stored for <code>/tirules</code>:</b> Valid rules questions, generated answers, confidence levels, linked source summaries, cost metadata, and aggregate helpful/incorrect vote counts are stored privately in AWS DynamoDB to monitor costs and improve accuracy.</li>
<li><b>Shared answer links:</b> Each <code>/tirules</code> answer creates a shareable record (<code>tirules2.com/askjolnar?id=&hellip;</code>) containing the question, full answer, and retrieved rule/card excerpts so anyone with the link can view it.</li>
<li><b>Rate limits &amp; vote deduplication:</b> To enforce per-user and per-server rate limits and prevent duplicate voting, the bot stores one-way SHA-256 hashes of Discord user and server IDs (never the raw IDs). Rate-limit counters automatically expire after 2 days.</li>
<li><b>What is NOT stored:</b> Discord usernames, display names, avatars, email addresses, server names, channel names, and raw Discord user or server IDs are never saved in the database or query logs.</li>
<li><b><code>/card</code> lookups:</b> Card lookups run directly against the local component database without calling the AI API and are not logged to the query history.</li>
</ul>

<h2>3. Website (<code>tirules2.com</code>, <code>/askjolnar</code>, and <code>/report</code>)</h2>
<ul>
<li><b>Regular rules browsing:</b> The site stores your light/dark theme preference in browser <code>localStorage</code> and your Full/Lite site choice in a functional cookie. No personal data is required or collected to read the rules.</li>
<li><b>Web AI queries (<code>/askjolnar</code>):</b> Questions, answers, and feedback votes are logged privately without IP addresses. Per-IP rate-limit counters use SHA-256 hashes and expire after 2 days. Repeated questions are cached for 7 days (shared between the web interface and Discord). Cloudflare Turnstile is used on <code>/askjolnar</code> for spam protection.</li>
<li><b>Problem reports (<code>/report</code>):</b> Submitting the report form creates a public GitHub issue in <code>dangothemango/tirules</code>. If you optionally provide an email address to hear when the report is answered or closed, it is encrypted with libsodium before being embedded as a hidden comment &mdash; it is never stored in plain text &mdash; and is used only to send those notification emails via AWS SES.</li>
</ul>

<h2>4. Third-Party Services</h2>
<p>Only the following services process data as part of running the site and bot:</p>
<ul>
<li><b>Google Gemini API (and Google Search grounding):</b> Processes questions submitted to <code>/tirules</code> and <code>/askjolnar</code> to generate answers, and performs web searches when local primary sources are inconclusive.</li>
<li><b>Amazon Web Services (AWS):</b> Hosts the site, Lambda functions, S3 corpus storage, DynamoDB state table, CloudFront CDN, CloudWatch operational logs, and SES report notifications.</li>
<li><b>Cloudflare Turnstile:</b> Verifies human requests on the web <code>/askjolnar</code> form only (not used on Discord or regular rules pages).</li>
<li><b>Discord:</b> Delivers slash-command interactions and displays bot responses.</li>
<li><b>GitHub:</b> Stores public bug reports submitted via <code>/report</code>.</li>
</ul>

<h2>5. Retention &amp; Deletion Requests</h2>
<ul>
<li><b>Rate-limit counters:</b> Automatically deleted after 2 days.</li>
<li><b>AI answer cache:</b> Automatically deleted after 7 days.</li>
<li><b>Operational logs:</b> CloudWatch logs are retained for 14 days (Lambda functions) or 30 days (web server).</li>
<li><b>Query logs &amp; shared answer links:</b> Retained until manually cleaned up or removed on request.</li>
</ul>
<p>Please do not include personal, private, or sensitive information in questions sent to <code>/tirules</code> or <code>/askjolnar</code>. To request deletion of a query log, a shared answer link (include its <code>?id=&hellip;</code> value), or a notification email attached to a problem report, please submit a request through <a href="/report">tirules2.com/report</a>.</p>

<h2>6. Children&rsquo;s Privacy</h2>
<p>The Discord bot is not directed at children below Discord&rsquo;s minimum age requirement (13, or older where required by local law). If you believe personal information from a child has been submitted, please report it via <a href="/report">/report</a> so it can be removed.</p>

<h2>7. Changes to This Policy</h2>
<p>This policy may be updated as features evolve. Any changes will be posted on this page with an updated &ldquo;Last updated&rdquo; date.</p>

<p><a href="/discord">Jol&ndash;Nar Discord Bot</a> &middot; <a href="/terms">Terms of Service</a> &middot; <a href="/askjolnar">Use Jol&ndash;Nar on the web</a> &middot; <a href="/">Back to Twilight Imperium Rules</a></p>
</article>
<?php include "suffix.php"; ?>
