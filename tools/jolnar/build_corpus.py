#!/usr/bin/env python3
"""Build the unified SQLite FTS5 corpus for Jol-Nar Rules Bot.

Ingests:
  1. 9 official rulebook/codex PDFs from scratch/pdf/ (kind=primary_source, is_proof=1)
  2. 6 live community/designer sources from origin/source-snapshots (kind=primary_source, is_proof=1)
  3. Normalized card & component text from scratch/jolnar/cards_normalized.json
     (official: kind=card_text, is_proof=1; DS homebrew: kind=card_text, scope=homebrew, is_proof=0)
  4. tirules2.com official page notes from R_*.php, F_*.php, C_*.php
     (kind=site_note, scope=official, is_proof=0 — reference only, never proof)
  5. homebrew/F_*.php notes (kind=homebrew_note, scope=homebrew, is_proof=0)

Usage:
    scratch/jolnar/.venv/bin/python tools/jolnar/build_corpus.py [--snapshots DIR] [--reextract-pdf]
"""
import argparse
import datetime
import glob
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_DIR = os.path.join(ROOT, "scratch", "jolnar")
PDF_DIR = os.path.join(ROOT, "scratch", "pdf")
PDF_CACHE_DIR = os.path.join(OUT_DIR, "pdf_text")
CARDS_FILE = os.path.join(OUT_DIR, "cards_normalized.json")
DB_PATH = os.path.join(OUT_DIR, "corpus.sqlite")

# (source_id, filename, source_name, authority_rank, source_url)
OFFICIAL_PDFS = [
    ("1", "ti10_pok_living_rules_reference_20_web.pdf", "Living Rules Reference v2.0", 3,
     "https://images-cdn.fantasyflightgames.com/filer_public/51/55/51552c7f-c05c-445b-84bf-4b073456d008/ti10_pok_living_rules_reference_20_web.pdf"),
    ("3", "ti-k0289_learn_to_play_2020_web.pdf", "Learn to Play", 4,
     "https://cdn.svc.asmodee.net/production-fantasyflightgames/uploads/2026/08/ti-k0289_learn_to_play_2020_web.pdf"),
    ("7", "te_rulebook_web.pdf", "Thunder's Edge Rulebook", 1,
     "https://cdn.svc.asmodee.net/production-fantasyflightgames/uploads/2026/08/te_rulebook_web.pdf"),
    ("8", "ti10_rulebook_web-good.pdf", "Prophecy of Kings Rulebook", 4,
     "https://cdn.svc.asmodee.net/production-fantasyflightgames/uploads/2026/08/ti10_rulebook_web-good.pdf"),
    ("10", "ti_codex_1_rules_compressed.pdf", "Twilight Codex Vol. I", 2,
     "https://cdn.svc.asmodee.net/production-fantasyflightgames/uploads/2026/08/ti_codex_1_rules_compressed.pdf"),
    ("11", "ti_codex_4_rules.pdf", "Twilight Codex Vol. IV: Liberation", 2,
     "https://cdn.svc.asmodee.net/production-fantasyflightgames/uploads/2026/08/ti_codex_4_rules.pdf"),
    ("12", "ti_codex_volume_3_vigil_v2_1-compressed.pdf", "Twilight Codex Vol. III: Vigil", 2,
     "https://cdn.svc.asmodee.net/production-fantasyflightgames/uploads/2026/08/ti_codex_volume_3_vigil_v2_1-compressed.pdf"),
    ("14", "ti_codex_ii_rules_web.pdf", "Twilight Codex Vol. II: Affinity", 2,
     "https://cdn.svc.asmodee.net/production-fantasyflightgames/uploads/2026/08/ti_codex_ii_rules_web.pdf"),
    ("15", "codex_45_technology_card_updates.pdf", "Codex 4.5 Technology Card Updates", 1,
     "https://cdn.svc.asmodee.net/production-fantasyflightgames/uploads/2026/08/codex_45_technology_card_updates.pdf"),
]

# (source_id, snapshot_file, source_name, authority_rank, source_url)
LIVE_SOURCES = [
    ("2", "2_answers.txt", "RulesPal TI4 FAQ", 6, "https://www.rulespal.com/twilight-imperium-4/faq"),
    ("4", "4.txt", "The Unofficially Official FAQ and Errata (PoK v3.1.1)", 6,
     "https://docs.google.com/document/d/1_93kw7KkzvAXoQAxRioxo7iAt-Ar6BMIxdNf4Lv25rI/edit"),
    ("5", "5.txt", "Compiled Designer Rulings (2018-2019)", 5,
     "https://docs.google.com/document/d/1Bgl9OpP-162sifCcratI9RtbOSTNXtFGnKEU_-89rZI/edit"),
    ("6", "6.txt", "Rules-as-Written & Community Consensus Rulings", 6,
     "https://docs.google.com/document/d/1Un6F7oDY-b5oUx2RIbGH7644HJvb9jF1wtM399FuFts/edit"),
    ("9", "9.txt", "Designer Q&A", 5,
     "https://docs.google.com/document/d/11_D2URJTHozgqnOUv8AKHmh4E5DFFaC-AALy3YhBqsc/edit"),
    ("13", "13.txt", "Thunder's Edge revised strategy cards (TI Wiki)", 6,
     "https://twilight-imperium.fandom.com/wiki/Thunder%27s_Edge"),
]


def clean_ws(text: str) -> str:
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = re.sub(r"\u2003|\u2002|\u2009|\u200b", " ", text)
    # Fix line-break hyphens inside PDFs
    text = re.sub(r"([A-Za-z])-\n([a-z])", r"\1\2", text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    out, blank = [], False
    for ln in lines:
        if ln or not blank:
            out.append(ln)
        blank = not ln
    return "\n".join(out).strip()


def extract_pdf_pages(pdf_path: str, cache_name: str, reextract: bool) -> list[tuple[int, str]]:
    """Column-aware PDF extraction using PyMuPDF, cached as JSON in pdf_text/."""
    os.makedirs(PDF_CACHE_DIR, exist_ok=True)
    cache_path = os.path.join(PDF_CACHE_DIR, cache_name + ".json")
    if os.path.exists(cache_path) and not reextract:
        return json.load(open(cache_path, encoding="utf-8"))

    import pymupdf

    doc = pymupdf.open(pdf_path)
    pages = []
    for pno in range(len(doc)):
        page = doc[pno]
        w, h = page.rect.width, page.rect.height
        mid = w / 2.0
        blocks = page.get_text("blocks")
        text_blocks = []
        for b in blocks:
            x0, y0, x1, y1, txt, _bno, btype = b
            if btype != 0:
                continue
            txt = clean_ws(txt)
            if not txt:
                continue
            # Skip tiny page numbers at very bottom
            if y0 > h - 38 and len(txt) <= 4 and txt.isdigit():
                continue
            text_blocks.append((x0, y0, x1, y1, txt))

        # Separate spanning blocks (headers/banners) from left/right column blocks
        full_blocks, left_blocks, right_blocks = [], [], []
        for blk in text_blocks:
            x0, y0, x1, y1, txt = blk
            cx = (x0 + x1) / 2.0
            bw = x1 - x0
            if bw > w * 0.56 and x0 < mid - 40 and x1 > mid + 40:
                full_blocks.append(blk)
            elif cx < mid:
                left_blocks.append(blk)
            else:
                right_blocks.append(blk)

        left_blocks.sort(key=lambda b: (round(b[1], 0), round(b[0], 0)))
        right_blocks.sort(key=lambda b: (round(b[1], 0), round(b[0], 0)))
        full_blocks.sort(key=lambda b: (round(b[1], 0), round(b[0], 0)))

        # Place top spanning headers first, then left column, then right column, then bottom spanning
        top_full = [b for b in full_blocks if b[1] < 140]
        mid_full = [b for b in full_blocks if 140 <= b[1] <= h - 140]
        bot_full = [b for b in full_blocks if b[1] > h - 140]
        ordered = top_full + left_blocks + right_blocks + mid_full + bot_full

        page_text = "\n\n".join(b[4] for b in ordered)
        pages.append([pno + 1, page_text])

    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(pages, f, ensure_ascii=False)
    return pages


LRR_TOPIC_COUNT = 101


def chunk_lrr(pages: list[tuple[int, str]], base_url: str) -> list[dict]:
    """Chunk LRR v2.0 by numbered top-level topics (e.g., '63 PDS', '1 ABILITIES')."""
    # Combine pages 4..44 with page markers; keep pages 1-3 (cover/contents/errata) as their own chunks
    chunks = []
    for pno, text in pages[:3]:
        if text.strip():
            chunks.append({
                "title": f"LRR v2.0 (p. {pno})",
                "section": f"Page {pno}" + (" — Errata" if pno == 3 else ""),
                "url": f"{base_url}#page={pno}",
                "content": text.strip(),
            })

    # Topic header regex: e.g. "63 PDS" or "1 ABILITIES" on its own line (number 1..101 followed by uppercase title).
    # The PDF text sometimes puts the number and title on separate lines ("1\nABILITIES").
    topic_re = re.compile(r"(?m)^(\d{1,3})(?:[ \t]+|[ \t]*\n[ \t]*)([A-Z][A-Z0-9\s\-’'&/()]{2,48})$")
    stream = []
    for pno, text in pages[3:]:
        stream.append(f"\n[[PAGE:{pno}]]\n{text}")
    full = "\n".join(stream)

    # Filter matches so we only split on actual top-level topic headings (strictly increasing or plausible 1..105)
    matches = []
    last_num = 0
    for m in topic_re.finditer(full):
        num = int(m.group(1))
        name = m.group(2).strip()
        # Reject page artifacts or sub-item numbers like "102" or repeating "1"
        if num == last_num + 1 or (1 <= num <= 105 and num > last_num and num - last_num <= 5):
            # Ignore lines that look like lowercase prose accidentally matched (already upper)
            if name in ("CONTENTS", "CREDITS"):
                continue
            matches.append((m.start(), num, name))
            last_num = num

    found = [num for _, num, _ in matches]
    if found != list(range(1, LRR_TOPIC_COUNT + 1)):
        missing = sorted(set(range(1, LRR_TOPIC_COUNT + 1)) - set(found))
        raise SystemExit(f"LRR topic detection failed: missing {missing}, found {len(found)} topics")

    def find_page(pos: int) -> int:
        pm = list(re.finditer(r"\[\[PAGE:(\d+)\]\]", full[:pos]))
        return int(pm[-1].group(1)) if pm else 4

    # Text before topic 1 (setup and glossary introduction) keeps per-page chunks instead of being dropped.
    preamble = full[:matches[0][0]]
    for pm in re.finditer(r"\[\[PAGE:(\d+)\]\]\n(.*?)(?=\[\[PAGE:|\Z)", preamble, re.S):
        pno, text = int(pm.group(1)), pm.group(2).strip()
        for part_idx, part in enumerate(split_long_text(text, max_chars=2600, overlap=250)):
            chunks.append({
                "title": f"LRR v2.0 (p. {pno})" + (f" [{part_idx + 1}]" if part_idx > 0 else ""),
                "section": f"Page {pno}",
                "url": f"{base_url}#page={pno}",
                "content": part,
            })

    for idx, (start, num, name) in enumerate(matches):
        end = matches[idx + 1][0] if idx + 1 < len(matches) else len(full)
        pno = find_page(start)
        body = re.sub(r"\[\[PAGE:(\d+)\]\]", r"[p. \1]", full[start:end]).strip()
        title = f"{num} {name.title()}"
        # Split overly long LRR sections cleanly at sub-rule boundaries (~2600 chars)
        for part_idx, part in enumerate(split_long_text(body, max_chars=2600, overlap=250)):
            sec = f"LRR {num} (p. {pno})" + (f" part {part_idx + 1}" if part_idx > 0 else "")
            chunks.append({
                "title": title,
                "section": sec,
                "url": f"{base_url}#page={pno}",
                "content": part,
            })
    return chunks


def split_long_text(text: str, max_chars: int = 2400, overlap: int = 200) -> list[str]:
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks, cur, cur_len = [], [], 0
    for p in paras:
        if len(p) > max_chars:
            if cur:
                chunks.append("\n\n".join(cur))
                cur, cur_len = [], 0
            # Hard split on line/sentence boundary
            lines = p.split("\n")
            buf = ""
            for ln in lines:
                if len(buf) + len(ln) + 1 > max_chars and buf:
                    chunks.append(buf.strip())
                    buf = ln
                else:
                    buf = (buf + "\n" + ln) if buf else ln
            if buf.strip():
                chunks.append(buf.strip())
            continue
        if cur_len + len(p) + 2 > max_chars and cur:
            joined = "\n\n".join(cur)
            chunks.append(joined)
            # Keep last short paragraph for continuity if it fits overlap
            if overlap and len(cur[-1]) <= overlap:
                cur = [cur[-1], p]
                cur_len = len(cur[0]) + len(p) + 2
            else:
                cur = [p]
                cur_len = len(p)
        else:
            cur.append(p)
            cur_len += len(p) + 2
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


def chunk_pages(pages: list[tuple[int, str]], label: str, base_url: str) -> list[dict]:
    chunks = []
    for pno, text in pages:
        text = text.strip()
        if not text:
            continue
        # Detect a sensible first-line heading if uppercase
        first_line = text.split("\n", 1)[0].strip()
        sec = f"{label} p. {pno}"
        if 3 <= len(first_line) <= 60 and first_line.isupper():
            sec = f"{first_line.title()} (p. {pno})"
        for part_idx, part in enumerate(split_long_text(text, max_chars=2400, overlap=200)):
            chunks.append({
                "title": f"{label} (p. {pno})" + (f" [{part_idx + 1}]" if part_idx else ""),
                "section": sec,
                "url": f"{base_url}#page={pno}",
                "content": part,
            })
    return chunks


def load_snapshot(filename: str, snapshots_dir: str | None) -> str:
    if snapshots_dir:
        path = os.path.join(snapshots_dir, filename)
        with open(path, encoding="utf-8") as f:
            return f.read()
    return subprocess.check_output(
        ["git", "show", f"origin/source-snapshots:{filename}"],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
    )


def chunk_rulespal(text: str) -> list[dict]:
    chunks = []
    parts = re.split(r"(?m)^###\s+([a-z0-9-]+)\s*$", text)
    # parts[0] is preamble, then pairs (qid, body)
    for i in range(1, len(parts) - 1, 2):
        qid = parts[i].strip()
        body = parts[i + 1].strip()
        if not body:
            continue
        lines = [ln.strip() for ln in body.split("\n") if ln.strip()]
        q_title = lines[0][:140] if lines else qid
        # Strip trailing navigation noise if present
        chunks.append({
            "title": q_title,
            "section": f"RulesPal FAQ: {qid}",
            "url": f"https://www.rulespal.com/twilight-imperium-4/faq/{qid}",
            "content": body,
        })
    return chunks


def chunk_text_doc(text: str, label: str, url: str) -> list[dict]:
    """Chunk Google Docs / plain text rulings while tracking likely section headings."""
    chunks = []
    lines = text.replace("\r\n", "\n").split("\n")
    blocks, cur_heading, cur_lines = [], label, []

    def is_heading(ln: str) -> bool:
        s = ln.strip()
        if not s or len(s) > 75 or s.endswith((".", "?", ",", ";")):
            return False
        if re.match(r"^(?:Q:|A:|Rule:|Ruling:|•|\*|-|\d+\.)", s):
            return False
        # All caps, or numbered section, or short title line surrounded by blanks
        if s.isupper() and any(c.isalpha() for c in s):
            return True
        if re.match(r"^[A-Z][A-Za-z0-9'’\-&/ ()]+$", s) and len(s.split()) <= 7:
            return True
        return False

    for i, ln in enumerate(lines):
        prev_blank = (i == 0) or (lines[i - 1].strip() == "")
        next_blank = (i + 1 >= len(lines)) or (lines[i + 1].strip() == "")
        if prev_blank and next_blank and is_heading(ln) and len("\n".join(cur_lines).strip()) > 80:
            blocks.append((cur_heading, "\n".join(cur_lines).strip()))
            cur_heading = ln.strip()
            cur_lines = []
        else:
            if prev_blank and is_heading(ln) and cur_heading == label and not any(x.strip() for x in cur_lines):
                cur_heading = ln.strip()
            cur_lines.append(ln)
    if cur_lines:
        body = "\n".join(cur_lines).strip()
        if body:
            blocks.append((cur_heading, body))

    # Merge tiny consecutive blocks, split large ones
    merged = []
    buf_h, buf_t = None, ""
    for h, t in blocks:
        if buf_t and len(buf_t) + len(t) < 1600:
            buf_t += f"\n\n[{h}]\n{t}"
        else:
            if buf_t:
                merged.append((buf_h, buf_t))
            buf_h, buf_t = h, t
    if buf_t:
        merged.append((buf_h, buf_t))

    for h, t in merged:
        for idx, part in enumerate(split_long_text(t, max_chars=2300, overlap=200)):
            chunks.append({
                "title": h[:120],
                "section": f"{label}" + (f" — {h[:80]}" if h != label else "") + (f" (part {idx+1})" if idx else ""),
                "url": url,
                "content": part,
            })
    return chunks


def strip_wikitext(raw: str) -> str:
    s = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    s = re.sub(r"<ref[^>]*>.*?</ref>", "", s, flags=re.S | re.I)
    s = re.sub(r"<ref[^/>]*/>", "", s, flags=re.I)
    s = re.sub(r"\[\[(?:File|Image|Category):[^\]]+\]\]", "", s, flags=re.I)
    s = re.sub(r"\[\[[^|\]]+\|([^\]]+)\]\]", r"\1", s)
    s = re.sub(r"\[\[([^\]]+)\]\]", r"\1", s)
    s = re.sub(r"'''?", "", s)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</?[a-zA-Z][^>]*>", " ", s)
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    return clean_ws(s)


def chunk_wikitext(raw: str, label: str, url: str) -> list[dict]:
    chunks = []
    # Split on == Heading ==
    parts = re.split(r"(?m)^(==+[^=\n]+==+)\s*$", raw)
    cur_h = label
    if parts[0].strip():
        txt = strip_wikitext(parts[0])
        for p in split_long_text(txt, max_chars=2300):
            chunks.append({"title": label, "section": label, "url": url, "content": p})
    for i in range(1, len(parts) - 1, 2):
        cur_h = parts[i].strip("= ").strip()
        txt = strip_wikitext(parts[i + 1])
        if not txt:
            continue
        for idx, p in enumerate(split_long_text(txt, max_chars=2300)):
            chunks.append({
                "title": cur_h,
                "section": f"{label} — {cur_h}" + (f" ({idx+1})" if idx else ""),
                "url": url,
                "content": p,
            })
    return chunks


# --- tirules2.com PHP page parser (mirrors search.php fragment URLs) ---

def html_plain(fragment: str, strip_sup: bool = True) -> str:
    if strip_sup:
        fragment = re.sub(r"<sup>[^<]*</sup>", "", fragment, flags=re.S)
    fragment = re.sub(r'<span aria-hidden="true">.*?</span>', "", fragment, flags=re.S)
    fragment = re.sub(r"/\s*<br\s*/?>", "/ ", fragment, flags=re.I)
    fragment = re.sub(r"<br\s*/?>", " / ", fragment, flags=re.I)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    text = html.unescape(fragment)
    return re.sub(r"\s+", " ", text).strip()


def search_fragment(text: str) -> str:
    def enc(s: str) -> str:
        return urllib.parse.quote(s, safe="").replace("-", "%2D")
    words = text.split(" ")
    if len(words) <= 10:
        return "#:~:text=" + enc(text)
    return "#:~:text=" + enc(" ".join(words[:5])) + "," + enc(" ".join(words[-5:]))


def parse_tirules_page(filepath: str, is_homebrew: bool) -> list[dict]:
    src = open(filepath, encoding="utf-8").read()
    src = re.sub(r"<\?php.*?\?>|<style\b.*?</style>|<!--.*?-->", "", src, flags=re.S)
    m_h1 = re.search(r"<h1>(.*?)</h1>", src, flags=re.S)
    if m_h1:
        title = html_plain(re.sub(r"<sub>.*?</sub>", "", m_h1.group(1), flags=re.S))
    else:
        title = os.path.basename(filepath).removesuffix(".php")
    m_art = re.search(r"<article\b[^>]*>(.*)</article>", src, flags=re.S)
    article = m_art.group(1) if m_art else ""
    article = re.sub(r"<h2>Related Topics</h2>.*?(?=<h2|$)", "", article, flags=re.S)

    slug = "/" + os.path.basename(filepath).removesuffix(".php")
    base_url = ("https://homebrew.tirules2.com" if is_homebrew else "https://tirules2.com") + slug

    items = []
    section = ""
    section_removed = False
    in_note_depth = 0
    ol_stack = []

    tokens = re.split(r"(<h2\b[^>]*>.*?</h2>|</?(?:li|ol|ul|p)\b[^>]*>)", article, flags=re.S)
    open_tag = ""
    for i, tok in enumerate(tokens):
        if i % 2 == 1:
            if tok.startswith("<h2"):
                section = html_plain(tok)
                section_removed = 'class="removed"' in tok
                open_tag = ""
            elif tok.startswith("<ol"):
                is_note = ('class="note"' in tok) or bool(ol_stack and ol_stack[-1])
                ol_stack.append(is_note)
                in_note_depth = sum(ol_stack)
                open_tag = tok
            elif tok.startswith("</ol"):
                if ol_stack:
                    ol_stack.pop()
                in_note_depth = sum(ol_stack)
                open_tag = tok
            else:
                open_tag = tok
            continue

        raw_part = tok
        if not open_tag or open_tag.startswith("</"):
            continue
        # Only index note items from <ol class="note"> (Rules Reference text already comes from PDFs,
        # except TE pages which have no LRR section; still index <ol class="note"> plus TE rules items)
        is_note_item = in_note_depth > 0 and open_tag.startswith("<li")
        is_te_rule = (not is_homebrew) and slug.startswith("/R_") and in_note_depth == 0 and open_tag.startswith("<li")
        if not (is_note_item or is_te_rule):
            continue

        sup_matches = re.findall(r"<sup>([^<]*)</sup>", raw_part)
        citations = ",".join(s.strip() for s in sup_matches if s.strip())
        text = html_plain(raw_part, strip_sup=True)
        if not text:
            continue
        removed = int(section_removed or 'class="removed"' in open_tag or 'class="removed"' in raw_part)
        frag_url = base_url + search_fragment(text)
        items.append({
            "title": title,
            "section": section or ("Notes" if is_note_item else "Rules"),
            "url": frag_url,
            "citations": citations,
            "removed": removed,
            "content": text,
        })
    return items


# --- Proofs behind the site's notes (tools/pudding/*.txt) ---

def _match_text(s: str) -> str:
    """Letters and digits only, so quotes match despite typography, line breaks and hyphenation."""
    return re.sub(r"[^a-z0-9]+", "", s.lower())


_BGG_LINK_RE = re.compile(r"\[([^\]]+)\]\(bgg:(\d+)/(\d+)\)")


def add_note_proofs(conn: sqlite3.Connection) -> tuple[int, int, int]:
    """Index every sourced site note with its proofs, and link each proof to the source passage it quotes.

    Notes state general principles in players' words, so they lead to rulings a word search misses. The
    proofs are what the bot may cite; the note is only the way in.
    Returns (notes, proofs, proofs linked to a passage).
    """
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import build_pudding

    passages: dict[str, list[tuple[int, str]]] = {}
    for cid, sid, content in conn.execute("SELECT id, source_id, content FROM chunks WHERE kind = 'primary_source'"):
        passages.setdefault(sid, []).append((cid, _match_text(content)))

    conn.execute("DROP TABLE IF EXISTS note_proofs")
    conn.execute("DROP TABLE IF EXISTS note_proofs_fts")
    conn.execute("CREATE TABLE note_proofs (id INTEGER PRIMARY KEY, title TEXT NOT NULL, note TEXT NOT NULL, proofs TEXT NOT NULL)")
    conn.execute("CREATE VIRTUAL TABLE note_proofs_fts USING fts5(title, note, proof, tokenize='porter unicode61')")
    notes = total = linked = 0
    for path in sorted(glob.glob(os.path.join(ROOT, "tools", "pudding", "*.txt"))):
        title, records = build_pudding.build(os.path.basename(path).removesuffix(".txt"), write=False)
        title = html_plain(title)
        for markup, raw in records:
            proofs = []
            for kind, sid, text in raw:
                if kind == "N" or not sid:
                    continue
                if sid == "2":
                    # Source 2 proofs quote BGG forum posts directly (not RulesPal chunks in corpus.sqlite)
                    text = _BGG_LINK_RE.sub(
                        r"[\1](https://boardgamegeek.com/thread/\2/article/\3#\3)",
                        text,
                    )
                    chunk_id = None
                else:
                    # The longest quoted stretches (split at omissions) identify the passage
                    quotes = [q for m in re.findall(r'"([^"]+)"|\u201c([^\u201d]+)\u201d', text) for q in re.split(r"\u2026|\.\.\.", m[0] or m[1])]
                    keys = sorted((k for k in map(_match_text, quotes) if len(k) >= 20), key=len, reverse=True)
                    chunk_id = next((cid for k in keys for cid, body in passages.get(sid, []) if k in body), None)
                proofs.append({"kind": kind, "source_id": sid, "text": text, "chunk_id": chunk_id})
                total += 1
                linked += chunk_id is not None
            if not proofs:
                continue
            notes += 1
            note = html_plain(markup)
            conn.execute("INSERT INTO note_proofs VALUES (?, ?, ?, ?)", (notes, title, note, json.dumps(proofs, ensure_ascii=False)))
            conn.execute("INSERT INTO note_proofs_fts(rowid, title, note, proof) VALUES (?, ?, ?, ?)",
                         (notes, title, note, " ".join(p["text"] for p in proofs)))
    return notes, total, linked


def _card_key(name: str) -> str:
    """Card name without version marks, punctuation or case, to match site headings with card records."""
    name = re.sub(r"\s*(?:[Ω()]+|\bomega|\bTE)\s*$", "", name)
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def current_card_versions(paths: list[str]) -> dict[str, str]:
    """{card key: "Name ΩΩ"} for each card the site marks as revised. The most omegas is the newest version."""
    current: dict[str, str] = {}
    for path in paths:
        with open(path, encoding="utf-8") as f:
            headings = re.findall(r"<h2\b[^>]*>(.*?)</h2>", f.read(), re.S)
        for heading in map(html_plain, headings):
            mark = re.search(r"Ω+(?:\(Ω\))?", heading)
            if not mark or "replaced by" in heading:
                continue
            name = re.split(r"\s+—\s+|\s*Ω", heading)[0].strip()
            old = current.get(_card_key(name), "")
            if mark.group().count("Ω") > old.count("Ω"):
                current[_card_key(name)] = f"{name} {mark.group()}"
    return current


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshots", default=None, help="Directory with live source snapshot .txt files (default: git origin/source-snapshots)")
    ap.add_argument("--reextract-pdf", action="store_true", help="Ignore cached PDF text and re-extract")
    args = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    tmp_db = DB_PATH + ".tmp"
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    conn = sqlite3.connect(tmp_db)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("""
        CREATE TABLE chunks (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL,
            scope TEXT NOT NULL,
            is_proof INTEGER NOT NULL,
            source_id TEXT NOT NULL,
            source_name TEXT NOT NULL,
            authority_rank INTEGER NOT NULL,
            title TEXT NOT NULL,
            section TEXT NOT NULL,
            url TEXT NOT NULL,
            citations TEXT NOT NULL DEFAULT '',
            removed INTEGER NOT NULL DEFAULT 0,
            chunk_index INTEGER NOT NULL,
            content TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE VIRTUAL TABLE chunks_fts USING fts5(
            title, section, content,
            content='chunks',
            content_rowid='id',
            tokenize='porter unicode61'
        )
    """)
    conn.execute("CREATE INDEX idx_chunks_kind_scope ON chunks(kind, scope)")
    conn.execute("CREATE INDEX idx_chunks_source_idx ON chunks(source_id, title, chunk_index)")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")

    rows = []

    def add_chunks(kind, scope, is_proof, source_id, source_name, authority_rank, items):
        for idx, it in enumerate(items):
            content = (it.get("content") or "").strip()
            if not content:
                continue
            rows.append((
                kind, scope, int(is_proof), source_id, source_name, int(authority_rank),
                (it.get("title") or "").strip(),
                (it.get("section") or "").strip(),
                (it.get("url") or "").strip(),
                (it.get("citations") or "").strip(),
                int(it.get("removed") or 0),
                idx,
                content,
            ))

    # 1. Official PDFs
    print("Extracting / loading 9 official PDFs...")
    for sid, fn, name, rank, url in OFFICIAL_PDFS:
        pdf_path = os.path.join(PDF_DIR, fn)
        if not os.path.exists(pdf_path):
            print(f"  WARN missing PDF: {pdf_path}", file=sys.stderr)
            continue
        pages = extract_pdf_pages(pdf_path, sid + "_" + fn.removesuffix(".pdf"), args.reextract_pdf)
        if sid == "1":
            items = chunk_lrr(pages, url)
        else:
            items = chunk_pages(pages, name, url)
        add_chunks("primary_source", "official", 1, sid, name, rank, items)
        print(f"  [{sid}] {name}: {len(pages)} pages -> {len(items)} chunks")

    # 2. Live sources from origin/source-snapshots
    print("\nLoading 6 live sources...")
    for sid, fn, name, rank, url in LIVE_SOURCES:
        raw = load_snapshot(fn, args.snapshots)
        if sid == "2":
            items = chunk_rulespal(raw)
        elif sid == "13":
            items = chunk_wikitext(raw, name, url)
        else:
            items = chunk_text_doc(raw, name, url)
        add_chunks("primary_source", "official", 1, sid, name, rank, items)
        print(f"  [{sid}] {name}: {len(raw):,} chars -> {len(items)} chunks")

    # 3. Normalized cards
    print("\nLoading normalized card & component text...")
    if os.path.exists(CARDS_FILE):
        cards = json.load(open(CARDS_FILE, encoding="utf-8"))

        def card_section(c: dict) -> str:
            parts = [c["category"], c["source_era"]]
            if c.get("faction_name") and c.get("faction"):
                parts.append(f"{c['faction_name']} ({c['faction']})")
            elif c.get("faction"):
                parts.append(c["faction"])
            return " | ".join(parts)

        versions = current_card_versions(sorted(
            glob.glob(os.path.join(ROOT, "F_*.php")) + glob.glob(os.path.join(ROOT, "C_*.php"))))

        def card_content(c: dict) -> str:
            version = versions.get(_card_key(c["name"]))
            if not version or c.get("superseded_by"):
                return c["text"]
            labelled.add(version)
            return (f"{c['text']}\nCurrent version: {version}. This wording replaces every earlier printing, "
                    "including any in a Codex.")

        labelled: set[str] = set()
        off_cards = [{
            "title": c["name"],
            "section": card_section(c),
            "url": "",
            "citations": c["source_key"],
            "removed": 1 if c.get("superseded_by") else 0,
            "content": card_content(c),
        } for c in cards if c["scope"] == "official"]
        hb_cards = [{
            "title": c["name"],
            "section": card_section(c),
            "url": "",
            "citations": "ds",
            "removed": 0,
            "content": c["text"],
        } for c in cards if c["scope"] == "homebrew"]
        add_chunks("card_text", "official", 1, "card", "Official Card & Component Text (AsyncTI4)", 2, off_cards)
        add_chunks("card_text", "homebrew", 0, "homebrew_card", "Discordant Stars Card Text (Homebrew)", 8, hb_cards)
        print(f"  official cards: {len(off_cards)}, homebrew cards: {len(hb_cards)}")
        print(f"  {len(labelled)} of {len(versions)} revised cards labelled with their current version")
        for version in sorted(set(versions.values()) - labelled):
            print(f"  WARN no card record for {version}", file=sys.stderr)
    else:
        print(f"  WARN missing {CARDS_FILE}", file=sys.stderr)

    # 4. tirules2.com official page notes (reference only, is_proof=0)
    print("\nParsing tirules2.com official pages...")
    site_files = sorted(
        glob.glob(os.path.join(ROOT, "R_*.php"))
        + glob.glob(os.path.join(ROOT, "F_*.php"))
        + glob.glob(os.path.join(ROOT, "C_*.php"))
    )
    site_items = []
    for fp in site_files:
        site_items.extend(parse_tirules_page(fp, is_homebrew=False))
    add_chunks("site_note", "official", 0, "site", "tirules2.com notes (reference only)", 7, site_items)
    print(f"  {len(site_files)} pages -> {len(site_items)} notes/items (is_proof=0)")

    # 5. Homebrew pages (isolated scope=homebrew, is_proof=0)
    print("\nParsing homebrew/F_*.php pages...")
    hb_files = sorted(glob.glob(os.path.join(ROOT, "homebrew", "F_*.php")))
    hb_items = []
    for fp in hb_files:
        hb_items.extend(parse_tirules_page(fp, is_homebrew=True))
    add_chunks("homebrew_note", "homebrew", 0, "homebrew", "homebrew.tirules2.com notes (unofficial)", 8, hb_items)
    print(f"  {len(hb_files)} pages -> {len(hb_items)} notes (scope=homebrew, is_proof=0)")

    # Bulk insert + build FTS5 index
    conn.executemany("""
        INSERT INTO chunks (
            kind, scope, is_proof, source_id, source_name, authority_rank,
            title, section, url, citations, removed, chunk_index, content
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, rows)
    conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
    print("\nIndexing the proofs behind the site's notes...")
    print("  {} notes, {} proofs, {} linked to their source passage".format(*add_note_proofs(conn)))

    git_sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
    total_chars = sum(len(r[12]) for r in rows)
    meta = {
        "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "git_sha": git_sha,
        "total_chunks": str(len(rows)),
        "total_chars": str(total_chars),
    }
    conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta.items())
    conn.commit()
    conn.execute("VACUUM")
    conn.close()

    os.replace(tmp_db, DB_PATH)
    size_mb = os.path.getsize(DB_PATH) / (1024 * 1024)
    print(f"\nBuilt {DB_PATH}: {len(rows):,} chunks, {total_chars:,} chars, {size_mb:.2f} MB")


if __name__ == "__main__":
    main()
