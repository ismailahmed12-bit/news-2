#!/usr/bin/env python3
"""
World Headlines - pulls world and London news from several outlets' RSS feeds, merges them,
groups stories that several outlets are covering, and writes one HTML page.

No installs needed: uses only Python's standard library (Python 3.9+).

    python3 headlines.py                 # writes index.html next to this file
    python3 headlines.py --out site/index.html --hours 36

Add or remove outlets by editing SOURCES below.
"""

import argparse
import concurrent.futures as cf
import html
import json
import math
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# 1. SOURCES - edit freely. (name, feed URL, region label)
#    SOURCES feed the World tab, LONDON_SOURCES feed the London tab.
# ---------------------------------------------------------------------------
SOURCES = [
    ("BBC News",        "https://feeds.bbci.co.uk/news/world/rss.xml",            "UK"),
    ("The Guardian",    "https://www.theguardian.com/world/rss",                  "UK"),
    ("Sky News",        "https://feeds.skynews.com/feeds/rss/world.xml",          "UK"),
    ("The Independent", "https://www.independent.co.uk/news/world/rss",           "UK"),
    ("Al Jazeera",      "https://www.aljazeera.com/xml/rss/all.xml",              "Middle East"),
    ("New York Times",  "https://rss.nytimes.com/services/xml/rss/nyt/World.xml", "US"),
    ("NPR",             "https://feeds.npr.org/1004/rss.xml",                     "US"),
    ("CBC",             "https://www.cbc.ca/webfeed/rss/rss-world",               "Canada"),
    ("DW",              "https://rss.dw.com/xml/rss-en-world",                    "Europe"),
    ("France 24",       "https://www.france24.com/en/rss",                        "Europe"),
    ("SCMP",            "https://www.scmp.com/rss/91/feed",                       "Asia"),
]

# London tab
LONDON_SOURCES = [
    ("BBC London",       "https://feeds.bbci.co.uk/news/england/london/rss.xml", "London"),
    ("Evening Standard", "https://www.standard.co.uk/news/london/rss",          "London"),
    ("MyLondon",         "https://www.mylondon.news/?service=rss",              "London"),
    ("Guardian London",  "https://www.theguardian.com/uk/london/rss",           "London"),
    ("Newham Recorder",  "https://www.newhamrecorder.co.uk/news/rss/",          "London"),
]

PER_SOURCE_LIMIT = 30          # newest N stories kept from each outlet
TIMEOUT_SECONDS = 15
USER_AGENT = "Mozilla/5.0 (WorldHeadlines personal RSS reader)"


# ---------------------------------------------------------------------------
# 2. FETCH + PARSE (handles RSS 2.0, Atom and RDF/RSS 1.0)
# ---------------------------------------------------------------------------
def _local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(el, *names):
    for child in el:
        if _local(child.tag) in names:
            if _local(child.tag) == "link" and not (child.text or "").strip():
                href = child.get("href")          # Atom style <link href="..."/>
                if href and child.get("rel", "alternate") == "alternate":
                    return href.strip()
                continue
            if (child.text or "").strip():
                return child.text.strip()
    return ""


def _parse_date(text):
    if not text:
        return None
    text = text.strip()
    try:
        dt = parsedate_to_datetime(text)                 # RSS: "Mon, 07 Dec 2026 10:29:01 +0000"
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))   # Atom / RDF ISO dates
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _clean(text, limit=None):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",.;:") + "…"
    return text


def parse_feed(xml_bytes, source, region):
    root = ET.fromstring(xml_bytes)
    items = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        title = _clean(_child_text(el, "title"))
        link = _child_text(el, "link", "guid", "id")
        if not title or not link.startswith(("http://", "https://")):
            continue
        items.append({
            "source": source,
            "region": region,
            "title": title,
            "link": link,
            "summary": _clean(_child_text(el, "description", "summary", "content"), 220),
            "published": _parse_date(_child_text(el, "pubdate", "published", "updated", "date")),
        })
    return items


def fetch_source(source, url, region):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/rss+xml, application/xml, */*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
        data = resp.read()
    items = parse_feed(data, source, region)
    items.sort(key=lambda i: i["published"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return items[:PER_SOURCE_LIMIT]


def fetch_all(sources):
    results, status = [], []
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fetch_source, *s): s for s in sources}
        for fut in cf.as_completed(futures):
            name = futures[fut][0]
            try:
                items = fut.result()
                results.extend(items)
                status.append((name, True, f"{len(items)} stories"))
            except Exception as exc:                       # one bad feed never stops the rest
                status.append((name, False, type(exc).__name__))
                print(f"  ! {name}: {exc}", file=sys.stderr)
    status.sort()
    return results, status


# ---------------------------------------------------------------------------
# 3. MERGE: drop duplicates, then group stories several outlets are covering
# ---------------------------------------------------------------------------
STOPWORDS = set("""
a an the and or but of in on at to for from by with as is are was were be been being has have had
it its this that these those he she they we you i his her their our not no yes will would can could
may might should over after before amid into about up down out off than then there here more most
new news says said say live latest update updates what why how who when where which video watch
analysis opinion explainer know here's heres just now year years day days week first last one two
world global warns warn warning calls call claims report reports set plans plan back since ahead time
""".split())


def _tokens(title, names_only=False):
    words = re.findall(r"[A-Za-z][A-Za-z'’\-]+", title)
    out = set()
    for raw in words:
        w = re.sub(r"['’]s$", "", raw.lower()).replace("’", "").replace("'", "")
        if len(w) < 3 or w in STOPWORDS:
            continue
        if names_only and not raw[0].isupper():
            continue
        out.add(w[:6])          # crude stem: Israel/Israeli, Ukraine/Ukrainian, Russia/Russian match
    return out


def dedupe(items):
    seen, out = set(), []
    for it in items:
        key = it["link"].split("?")[0]
        tkey = re.sub(r"\W+", "", it["title"].lower())
        if key in seen or tkey in seen:
            continue
        seen.update([key, tkey])
        out.append(it)
    return out


def cluster(items, threshold=0.34, window_hours=36):
    """Group headlines about the same story. Words that are rare across today's
    headlines (names, places) count for more than common ones."""
    toks = [_tokens(i["title"]) for i in items]
    names = [_tokens(i["title"], names_only=True) for i in items]   # capitalised words: people, places, firms
    df = {}
    for t in toks:
        for w in t:
            df[w] = df.get(w, 0) + 1
    n = max(len(items), 1)
    idf = {w: math.log((n + 1) / c) + 0.5 for w, c in df.items()}

    def sim(a, b):
        shared = a & b
        if len(shared) < 2:
            return 0.0
        wa, wb = sum(idf[w] for w in a), sum(idf[w] for w in b)
        return sum(idf[w] for w in shared) / max(min(wa, wb), 1e-9)

    parent = list(range(len(items)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    window = timedelta(hours=window_hours)
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            pi, pj = items[i]["published"], items[j]["published"]
            if pi and pj and abs(pi - pj) > window:
                continue
            if not (names[i] & names[j]):      # must share at least one name
                continue
            if sim(toks[i], toks[j]) >= threshold:
                parent[find(i)] = find(j)

    groups = {}
    for idx in range(len(items)):
        groups.setdefault(find(idx), []).append(items[idx])
    return list(groups.values())


def top_stories(groups, limit=12):
    big = []
    for g in groups:
        outlets = {i["source"] for i in g}
        if len(outlets) < 2:
            continue
        g.sort(key=lambda i: i["published"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        # one article per outlet, newest first
        per_outlet, seen = [], set()
        for i in g:
            if i["source"] not in seen:
                seen.add(i["source"])
                per_outlet.append(i)
        # headline = the article whose wording best matches the others
        toks = [_tokens(i["title"]) for i in g]
        def score(k):
            others = set().union(*(t for m, t in enumerate(toks) if m != k))
            return len(toks[k] & others)
        lead = g[max(range(len(g)), key=lambda k: (score(k), -k))]
        big.append({"headline": lead["title"], "articles": per_outlet,
                    "latest": per_outlet[0]["published"]})
    big.sort(key=lambda s: (len(s["articles"]), s["latest"] or datetime.min.replace(tzinfo=timezone.utc)),
             reverse=True)
    return big[:limit]


# ---------------------------------------------------------------------------
# 4. RENDER a single self-contained HTML page (works offline, phone-friendly)
# ---------------------------------------------------------------------------
def _e(text):
    return html.escape(text or "", quote=True)


def _iso(dt):
    return dt.isoformat() if dt else ""


def _abs_time(dt):
    return dt.strftime("%d %b %H:%M UTC") if dt else ""


def render_section(sid, items, big):
    sources = sorted({i["source"] for i in items})

    top_html = []
    for n, story in enumerate(big, 1):
        arts = "".join(
            f'<li><a href="{_e(a["link"])}" rel="noopener"><b>{_e(a["source"])}</b>'
            f'<span>{_e(a["title"])}</span></a>'
            f'<time datetime="{_iso(a["published"])}">{_abs_time(a["published"])}</time></li>'
            for a in story["articles"])
        top_html.append(
            f'<article class="big"><div class="num">{n}</div><div>'
            f'<h3>{_e(story["headline"])}</h3>'
            f'<p class="count">{len(story["articles"])} outlets covering this</p>'
            f'<ul>{arts}</ul></div></article>')
    if not top_html:
        top_html.append('<p class="empty">No story is being covered by two or more outlets right now.</p>')

    rows = []
    for i in items:
        rows.append(
            f'<li class="row" data-src="{_e(i["source"])}" '
            f'data-q="{_e((i["title"] + " " + i["summary"]).lower())}">'
            f'<div class="meta"><span class="src">{_e(i["source"])}</span>'
            f'<time datetime="{_iso(i["published"])}">{_abs_time(i["published"])}</time></div>'
            f'<a href="{_e(i["link"])}" rel="noopener">{_e(i["title"])}</a>'
            + (f'<p>{_e(i["summary"])}</p>' if i["summary"] else "") + '</li>')
    if not rows:
        rows.append('<li class="empty">No headlines could be fetched for this tab.</li>')

    chips = '<button class="chip on" data-f="">All</button>' + "".join(
        f'<button class="chip" data-f="{_e(s)}">{_e(s)}</button>' for s in sources)

    return f"""<section class="tab" id="{sid}">
<h2>Big stories</h2>
<p class="hint">Stories that two or more outlets are covering, most-covered first.</p>
{"".join(top_html)}
<h2>All headlines</h2>
<div class="tools">
<div class="chips">{chips}</div>
<input class="q" type="search" placeholder="Search headlines" aria-label="Search headlines">
</div>
<ul class="list">{"".join(rows)}</ul>
<p class="empty none" hidden>Nothing matches.</p>
</section>"""


def render(sections, status, generated):
    ok = [s for s in status if s[1]]
    n_items = sum(len(items) for _, _, items, _ in sections)
    tabs = "".join(f'<a class="tabbtn" href="#{sid}" data-t="{sid}">{_e(label)}</a>'
                   for sid, label, _, _ in sections)
    body = "".join(render_section(sid, items, big) for sid, _, items, big in sections)
    status_html = " · ".join(
        f'<span class="{"ok" if good else "bad"}">{_e(name)}{"" if good else " (unavailable)"}</span>'
        for name, good, _ in status)
    return PAGE.format(
        generated_iso=_iso(generated), generated=_abs_time(generated),
        n_sources=len(ok), n_total=len(status), n_items=n_items,
        tabs=tabs, body=body, status=status_html)


PAGE = """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>World Headlines</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,400..800&display=swap" rel="stylesheet">
<style>
:root{{color-scheme:light dark;--bg:light-dark(#fff,#0e0e0e);--ink:light-dark(#111,#f2f2f2);
--mute:light-dark(#666,#9a9a9a);--line:light-dark(#e3e3e3,#2a2a2a);--red:#e4002b;--chip:light-dark(#f2f2f2,#1d1d1d)}}
*{{box-sizing:border-box;min-width:0}}
body{{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 Archivo,system-ui,sans-serif;overflow-x:clip}}
a{{color:inherit}}
.wrap{{max-width:1100px;margin:0 auto;padding:0 max(4vw,16px)}}
header{{border-top:10px solid var(--red);padding:28px 0 18px}}
h1{{font-size:clamp(34px,7vw,56px);font-stretch:112%;font-weight:800;line-height:1;margin:0;letter-spacing:-.02em}}
.sub{{color:var(--mute);margin:10px 0 0;font-size:15px}}
h2{{font-size:22px;font-weight:800;font-stretch:112%;margin:34px 0 6px;padding-top:12px;border-top:3px solid var(--ink)}}
.hint{{color:var(--mute);font-size:14px;margin:0 0 8px}}
.big{{display:grid;grid-template-columns:56px minmax(0,1fr);gap:8px;padding:18px 0;border-bottom:1px solid var(--line)}}
.num{{font-size:44px;font-weight:800;font-stretch:125%;color:var(--red);line-height:.9}}
.big h3{{margin:0;font-size:20px;line-height:1.2;text-wrap:balance}}
.count{{margin:4px 0 8px;color:var(--mute);font-size:14px}}
.big ul{{list-style:none;margin:0;padding:0;display:grid;gap:6px}}
.big li{{display:flex;gap:10px;justify-content:space-between;align-items:baseline;font-size:15px}}
.big li a{{text-decoration:none;display:flex;gap:8px;flex-wrap:wrap}}
.big li a:hover span{{text-decoration:underline}}
.big li b{{white-space:nowrap}}
.big li span{{color:var(--mute)}}
time{{color:var(--mute);font-size:13px;white-space:nowrap}}
.tools{{position:sticky;top:0;background:var(--bg);padding:10px 0;z-index:2;border-bottom:1px solid var(--line)}}
.chips{{display:flex;gap:6px;overflow-x:auto;padding-bottom:6px}}
.chip{{flex:none;font:inherit;font-size:14px;border:0;border-radius:999px;padding:0 14px;min-height:40px;background:var(--chip);color:var(--ink);cursor:pointer}}
.chip.on{{background:var(--ink);color:var(--bg)}}
input{{width:100%;font:inherit;font-size:16px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);margin-top:4px}}
.list{{list-style:none;margin:0;padding:0}}
.row{{padding:14px 0;border-bottom:1px solid var(--line)}}
.row a{{font-weight:700;font-size:17px;line-height:1.3;text-decoration:none}}
.row a:hover{{text-decoration:underline}}
.row p{{margin:4px 0 0;color:var(--mute);font-size:15px}}
.meta{{display:flex;gap:10px;align-items:baseline;margin-bottom:2px}}
.src{{font-size:13px;font-weight:700;color:var(--red)}}
.empty{{color:var(--mute)}}
.tabs{{display:flex;gap:0;margin-top:18px;border-bottom:3px solid var(--ink)}}
.tabbtn{{flex:1;text-align:center;text-decoration:none;font-weight:800;font-stretch:112%;font-size:18px;padding:12px 0;min-height:44px;color:var(--mute)}}
.tabbtn.on{{background:var(--ink);color:var(--bg)}}
.tab[hidden]{{display:none}}
.tab h2:first-child{{border-top:0;margin-top:14px}}
footer{{color:var(--mute);font-size:13px;padding:30px 0 50px}}
footer .bad{{color:var(--red)}}
@media(max-width:600px){{.big{{grid-template-columns:40px minmax(0,1fr)}}.num{{font-size:32px}}.big li{{flex-direction:column;gap:0}}}}
</style></head><body>
<div class="wrap">
<header>
<h1>World Headlines</h1>
<p class="sub">{n_items} stories from {n_sources} of {n_total} outlets · updated <time id="gen" datetime="{generated_iso}">{generated}</time></p>
</header>

<nav class="tabs">{tabs}</nav>
{body}

<footer>Sources: {status}<br>Headlines and summaries belong to each outlet; every link opens the original article.</footer>
</div>
<script>
{{
const fmt=d=>{{const m=Math.round((Date.now()-d)/60000);if(m<1)return'just now';if(m<60)return m+'m ago';
const h=Math.round(m/60);if(h<24)return h+'h ago';return d.toLocaleDateString(undefined,{{day:'numeric',month:'short'}})}};
for(const t of document.querySelectorAll('time[datetime]')){{const v=t.getAttribute('datetime');if(!v)continue;
const d=new Date(v);if(!isNaN(d)){{t.textContent=fmt(d);t.title=d.toLocaleString()}}}}
for(const sec of document.querySelectorAll('.tab')){{
const rows=[...sec.querySelectorAll('.row')],q=sec.querySelector('.q'),none=sec.querySelector('.none');let src='';
const apply=()=>{{const s=q.value.trim().toLowerCase();let n=0;
for(const r of rows){{const show=(!src||r.dataset.src===src)&&(!s||r.dataset.q.includes(s));r.hidden=!show;if(show)n++}}
none.hidden=n>0||!rows.length}};
sec.querySelector('.chips').addEventListener('click',e=>{{const b=e.target.closest('.chip');if(!b)return;
for(const c of sec.querySelectorAll('.chip'))c.classList.toggle('on',c===b);src=b.dataset.f;apply()}});
q.addEventListener('input',apply);
}}
const tabs=[...document.querySelectorAll('.tab')];
const show=id=>{{if(!tabs.some(t=>t.id===id))id=tabs[0].id;
for(const t of tabs)t.hidden=t.id!==id;
for(const b of document.querySelectorAll('.tabbtn'))b.classList.toggle('on',b.dataset.t===id);
try{{localStorage.setItem('tab',id)}}catch(e){{}}}};
let start=location.hash.slice(1);if(!start){{try{{start=localStorage.getItem('tab')||''}}catch(e){{}}}}
show(start);
window.addEventListener('hashchange',()=>{{show(location.hash.slice(1));scrollTo(0,0)}});
}}
</script>
</body></html>
"""


# ---------------------------------------------------------------------------
# 5. MAIN
# ---------------------------------------------------------------------------
def prepare(items, hours, now):
    cutoff = now - timedelta(hours=hours)
    items = [dict(i, published=i["published"] or now) for i in items]
    items = [i for i in items if i["published"] >= cutoff]
    items = dedupe(sorted(items, key=lambda i: i["published"], reverse=True))
    return items, top_stories(cluster(items))


def build(world_items, london_items, status, hours, now=None):
    now = now or datetime.now(timezone.utc)
    w, wbig = prepare(world_items, hours, now)
    l, lbig = prepare(london_items, hours, now)
    sections = [("world", "World", w, wbig), ("london", "London", l, lbig)]
    return render(sections, status, now), w + l, wbig + lbig


def main():
    ap = argparse.ArgumentParser(description="Build a merged world-headlines page from RSS feeds.")
    ap.add_argument("--out", default=str(Path(__file__).with_name("index.html")), help="output HTML path")
    ap.add_argument("--hours", type=int, default=36, help="only keep stories from the last N hours")
    ap.add_argument("--json", help="also save the merged headlines as JSON here")
    args = ap.parse_args()

    print(f"Fetching {len(SOURCES) + len(LONDON_SOURCES)} feeds…")
    world, status_w = fetch_all(SOURCES)
    london, status_l = fetch_all(LONDON_SOURCES)
    status = sorted(status_w + status_l)
    page, kept, big = build(world, london, status, args.hours)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    if args.json:
        Path(args.json).write_text(json.dumps(
            [dict(i, published=_iso(i["published"])) for i in kept], indent=1), encoding="utf-8")

    good = sum(1 for s in status if s[1])
    print(f"{good}/{len(status)} feeds OK · {len(kept)} headlines · {len(big)} big stories → {out}")
    if good == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
