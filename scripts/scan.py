"""Daily dev trend radar.

Sources (each one is optional; a failing source is listed at the bottom):
  1. GitHub new repos   created in the last 7 days, ranked by stars per day
  2. GitHub Trending    today's trending page, ranked by stars today
  3. Show HN            launches from the last 48 hours with 20+ points
  4. Vendor updates     OpenAI and Google blog feeds, plus releases of the
                        Anthropic SDK, Claude Code, MCP spec, OpenAI SDK and
                        Gemini CLI (last 7 days, not yet reported)
  5. Hugging Face       trending models (what people are downloading and testing)
  6. arXiv              today's cs.AI + cs.SE listing, filtered for dev topics
  7. r/LocalLLaMA       top posts of the day (needs REDDIT_CLIENT_ID and
                        REDDIT_CLIENT_SECRET; Reddit blocks anonymous access)

Picks the top 10, writes a "gap to build" note for each, and writes a
Markdown issue body. The GitHub Action turns that body into an Issue.

Env vars:
  GITHUB_TOKEN        optional locally, set automatically in Actions
  GITHUB_REPOSITORY   set automatically in Actions; used to skip items
                      already reported in earlier radar issues
  REDDIT_CLIENT_ID    optional; with REDDIT_CLIENT_SECRET enables r/LocalLLaMA
  ANTHROPIC_API_KEY   optional; AI gap notes via Claude
  OPENAI_API_KEY      optional; AI gap notes via OpenAI (used if no Anthropic key)
                      with neither key, gap notes use a generic line

Usage:
  python scripts/scan.py --out issue.md
  python scripts/scan.py            # prints to stdout
"""

import argparse
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from html import unescape
from datetime import datetime, timedelta, timezone

import requests

TOP_N = 10
# How many of the 10 each source gets. A source that comes up short (or fails)
# leaves its slots to the others, in this order.
QUOTAS = {"GitHub": 1, "GitHub Trending": 2, "Show HN": 2, "Vendor": 2,
          "Hugging Face": 1, "r/LocalLLaMA": 1, "arXiv": 1}
LOOKBACK_DAYS = 7
NEWS_LOOKBACK_HOURS = 7 * 24   # vendor news; earlier Issues stop repeats
HN_LOOKBACK_HOURS = 48
HN_MIN_POINTS = 20
TIMEOUT = 20

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
REDDIT_ID = os.environ.get("REDDIT_CLIENT_ID", "")
REDDIT_SECRET = os.environ.get("REDDIT_CLIENT_SECRET", "")
UA = {"User-Agent": "dev-trend-radar/1.0"}
# Repo names to leave out: curated lists and interview prep
SKIP_REPOS = re.compile(r"awesome|interview|roadmap|leetcode", re.I)
# Adult-content repos stay out of the top 10 and get their own section
ADULT_REPOS = re.compile(r"hentai|porn|nsfw|xxx|r18|onlyfans", re.I)
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = "claude-opus-5-5"
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_MODEL = "gpt-6-luna"     # OpenAI's lowest-cost model


def gh_headers():
    h = {"Accept": "application/vnd.github+json", "User-Agent": "dev-trend-radar"}
    if GITHUB_TOKEN:
        h["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return h


# ---------------------------------------------------------------- sources

def fetch_github():
    since = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    r = requests.get(
        "https://api.github.com/search/repositories",
        params={
            "q": f"created:>{since} stars:>20 fork:false archived:false",
            "sort": "stars",
            "order": "desc",
            "per_page": 30,
        },
        headers=gh_headers(),
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    items = []
    for repo in r.json().get("items", []):
        name = repo["full_name"]
        # Skip curated lists and obvious non-tools
        if SKIP_REPOS.search(name):
            continue
        created = datetime.fromisoformat(repo["created_at"].replace("Z", "+00:00"))
        age_days = max((datetime.now(timezone.utc) - created).total_seconds() / 86400, 0.5)
        stars = repo["stargazers_count"]
        items.append({
            "source": "GitHub",
            "title": name,
            "url": repo["html_url"],
            "desc": (repo.get("description") or "").strip(),
            "meta": f"{stars} stars in {age_days:.1f} days"
                    + (f", {repo['language']}" if repo.get("language") else ""),
            "score": stars / age_days,   # stars per day
            "adult": bool(ADULT_REPOS.search(name)),
        })
    items.sort(key=lambda x: x["score"], reverse=True)
    return items


def fetch_show_hn():
    since = int(time.time()) - HN_LOOKBACK_HOURS * 3600
    r = requests.get(
        "https://hn.algolia.com/api/v1/search",
        params={
            "tags": "show_hn",
            "numericFilters": f"created_at_i>{since},points>{HN_MIN_POINTS}",
            "hitsPerPage": 30,
        },
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    items = []
    for hit in r.json().get("hits", []):
        hn_url = f"https://news.ycombinator.com/item?id={hit['objectID']}"
        title = re.sub(r"^Show HN:\s*", "", hit.get("title") or "").strip()
        items.append({
            "source": "Show HN",
            "title": title,
            "url": hit.get("url") or hn_url,
            "hn_url": hn_url,
            "desc": "",
            "meta": f"{hit.get('points', 0)} points, {hit.get('num_comments', 0)} comments",
            "score": hit.get("points", 0),
        })
    items.sort(key=lambda x: x["score"], reverse=True)
    return items


def fetch_github_trending():
    r = requests.get("https://github.com/trending", params={"since": "daily"},
                     headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    items = []
    for block in r.text.split('<article class="Box-row')[1:]:
        name = re.search(r'<h2[^>]*>\s*<a[^>]*href="/([^"]+)"', block)
        today = re.search(r"([\d,]+) stars today", block)
        if not (name and today) or SKIP_REPOS.search(name.group(1)):
            continue
        desc = re.search(r'<p class="[^"]*">\s*(.*?)\s*</p>', block, re.S)
        lang = re.search(r'itemprop="programmingLanguage">([^<]+)<', block)
        stars = int(today.group(1).replace(",", ""))
        items.append({
            "source": "GitHub Trending",
            "title": name.group(1),
            "url": f"https://github.com/{name.group(1)}",
            "desc": unescape(re.sub(r"<[^>]+>", "", desc.group(1))).strip() if desc else "",
            "meta": f"{stars} stars today" + (f", {lang.group(1).strip()}" if lang else ""),
            "score": stars,
            "adult": bool(ADULT_REPOS.search(name.group(1))),
        })
    if not items:
        raise ValueError("trending page layout changed, no repos parsed")
    items.sort(key=lambda x: x["score"], reverse=True)
    return items


# Day-0 vendor updates: blog feeds plus GitHub release feeds (Anthropic has no
# blog RSS feed, so its SDK, Claude Code and MCP spec releases stand in).
VENDOR_FEEDS = [
    ("OpenAI news", "https://openai.com/news/rss.xml"),
    ("Google AI blog", "https://blog.google/technology/ai/rss/"),
    ("Google Developers blog", "https://developers.googleblog.com/feeds/posts/default"),
    ("Anthropic Python SDK", "https://github.com/anthropics/anthropic-sdk-python/releases.atom"),
    ("Claude Code", "https://github.com/anthropics/claude-code/releases.atom"),
    ("MCP spec", "https://github.com/modelcontextprotocol/modelcontextprotocol/releases.atom"),
    ("OpenAI Python SDK", "https://github.com/openai/openai-python/releases.atom"),
    ("Gemini CLI", "https://github.com/google-gemini/gemini-cli/releases.atom"),
]
ATOM = "{http://www.w3.org/2005/Atom}"
# Blog posts must look like developer news (models, APIs, SDKs, agents, tools)
DEV_NEWS = re.compile(r"\b(introducing|launch|API|SDK|model|agent|agents|Codex|coding|"
                      r"developer|developers|MCP|protocol|open[- ]source|Gemini|GPT|"
                      r"Claude|CLI|release|tool|tools)\b", re.I)
PRERELEASE = re.compile(r"nightly|preview|alpha|beta|\brc\b|-rc", re.I)


def parse_feed(xml_text):
    """Yield (title, link, published datetime or None, summary) from RSS or Atom."""
    root = ET.fromstring(xml_text)
    for it in root.iter("item"):                       # RSS 2.0
        when = it.findtext("pubDate")
        try:
            when = parsedate_to_datetime(when) if when else None
        except (TypeError, ValueError):
            when = None
        yield (it.findtext("title") or "", it.findtext("link") or "", when,
               it.findtext("description") or "")
    for e in root.iter(ATOM + "entry"):                # Atom
        link = e.find(ATOM + "link")
        when = e.findtext(ATOM + "updated") or e.findtext(ATOM + "published")
        try:
            when = datetime.fromisoformat(when.replace("Z", "+00:00")) if when else None
        except ValueError:
            when = None
        yield (e.findtext(ATOM + "title") or "", link.get("href") if link is not None else "",
               when, "")


def clean(text, limit=200):
    text = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()
    return text[:limit].rsplit(" ", 1)[0] + "..." if len(text) > limit else text


def fetch_vendor():
    cutoff = datetime.now(timezone.utc) - timedelta(hours=NEWS_LOOKBACK_HOURS)
    items, failed = [], []
    for name, url in VENDOR_FEEDS:
        try:
            r = requests.get(url, headers=UA, timeout=TIMEOUT)
            r.raise_for_status()
            entries = list(parse_feed(r.content))
        except (requests.RequestException, ET.ParseError) as e:
            failed.append(f"{name} ({e.__class__.__name__})")
            continue
        for pos, (title, link, when, summary) in enumerate(entries):
            if not link:
                continue
            if when is None:
                if pos:                         # undated feed: take its newest post only
                    break
            elif when < cutoff:
                continue
            if PRERELEASE.search(title):        # nightlies and previews are noise
                continue
            if "github.com" not in url and not DEV_NEWS.search(title):
                continue
            items.append({
                "source": "Vendor",
                "title": f"{name}: {clean(title, 120)}",
                "url": link,
                "desc": clean(summary),
                "meta": when.strftime("%d %b %H:%M UTC") if when else "latest post",
                # blog posts first (bigger news than point releases), newest first
                "score": (0 if "github.com" in url else 1, when.timestamp() if when else 0),
            })
            if "github.com" in url:
                break                           # newest release per repo is enough
    if failed:
        print("warn: vendor feeds failed: " + ", ".join(failed), file=sys.stderr)
    if len(failed) == len(VENDOR_FEEDS):
        raise ValueError("all vendor feeds failed")
    items.sort(key=lambda x: x["score"], reverse=True)
    # Best item from each feed first, so one vendor can't take every slot
    firsts, rest, feeds = [], [], set()
    for it in items:
        feed = it["title"].split(":", 1)[0]
        (rest if feed in feeds else firsts).append(it)
        feeds.add(feed)
    return firsts + rest


ARXIV_TOPICS = re.compile(r"\b(agent|agentic|code|coding|software|program|LLM|tool|"
                          r"repository|developer|benchmark|retrieval|MCP)", re.I)


def fetch_arxiv():
    r = requests.get("https://rss.arxiv.org/rss/cs.AI+cs.SE", headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    items = []
    for title, link, _, summary in parse_feed(r.content):
        # skip cross-listings and replacements; keep new papers only
        if "Announce Type: new" not in summary:
            continue
        hits = len(ARXIV_TOPICS.findall(title)) * 3 + len(ARXIV_TOPICS.findall(summary))
        if not hits:
            continue
        abstract = summary.split("Abstract:", 1)[-1]
        items.append({
            "source": "arXiv",
            "title": clean(title, 150),
            "url": link,
            "desc": clean(abstract),
            "meta": "new paper, cs.AI / cs.SE",
            "score": hits,
        })
    items.sort(key=lambda x: x["score"], reverse=True)
    return items


def fetch_huggingface():
    r = requests.get("https://huggingface.co/api/models",
                     params={"sort": "trendingScore", "limit": 30},
                     headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    items = []
    for m in r.json():
        tags = m.get("tags") or []
        # quantized repacks (GGUF etc.) repeat a base model that is already listed
        if any(t.startswith("base_model:quantized:") for t in tags):
            continue
        name = m.get("id", "")
        kind = m.get("pipeline_tag") or m.get("library_name") or "model"
        items.append({
            "source": "Hugging Face",
            "title": name,
            "url": f"https://huggingface.co/{name}",
            "desc": "",
            "meta": f"{kind}, {m.get('likes', 0)} likes, {m.get('downloads', 0)} downloads",
            "score": m.get("trendingScore", 0),
            "adult": "not-for-all-audiences" in tags or bool(ADULT_REPOS.search(name)),
        })
    items.sort(key=lambda x: x["score"], reverse=True)
    return items


def fetch_reddit():
    if not (REDDIT_ID and REDDIT_SECRET):
        raise ValueError("skipped, no REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET secrets")
    tok = requests.post("https://www.reddit.com/api/v1/access_token",
                        auth=(REDDIT_ID, REDDIT_SECRET),
                        data={"grant_type": "client_credentials"},
                        headers=UA, timeout=TIMEOUT)
    tok.raise_for_status()
    r = requests.get("https://oauth.reddit.com/r/LocalLLaMA/top",
                     params={"t": "day", "limit": 25},
                     headers={**UA, "Authorization": f"Bearer {tok.json()['access_token']}"},
                     timeout=TIMEOUT)
    r.raise_for_status()
    items = []
    for child in r.json().get("data", {}).get("children", []):
        d = child.get("data", {})
        if d.get("stickied"):
            continue
        items.append({
            "source": "r/LocalLLaMA",
            "title": d.get("title", ""),
            "url": "https://www.reddit.com" + d.get("permalink", ""),
            "desc": clean(d.get("selftext", "")),
            "meta": f"{d.get('score', 0)} upvotes, {d.get('num_comments', 0)} comments",
            "score": d.get("score", 0),
        })
    return items


SOURCES = [
    ("GitHub", fetch_github),
    ("GitHub Trending", fetch_github_trending),
    ("Show HN", fetch_show_hn),
    ("Vendor", fetch_vendor),
    ("Hugging Face", fetch_huggingface),
    ("r/LocalLLaMA", fetch_reddit),
    ("arXiv", fetch_arxiv),
]


def already_reported():
    """URLs that appeared in earlier radar issues (avoid daily repeats)."""
    if not (REPO and GITHUB_TOKEN):
        return set()
    try:
        r = requests.get(
            f"https://api.github.com/repos/{REPO}/issues",
            params={"labels": "trend-radar", "state": "all", "per_page": 14},
            headers=gh_headers(),
            timeout=TIMEOUT,
        )
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"warn: could not read past issues: {e}", file=sys.stderr)
        return set()
    seen = set()
    for issue in r.json():
        seen.update(re.findall(r"\((https?://[^)\s]+)\)", issue.get("body") or ""))
    return seen


def pick(by_source, seen):
    taken = set(seen)
    fresh = {}
    for name, items in by_source.items():
        fresh[name] = []
        for it in items:
            if it.get("adult"):
                continue
            keys = {it["url"], it.get("hn_url")} - {None}
            if keys & taken:
                continue
            taken |= keys            # also drops a repo seen in two sources
            fresh[name].append(it)
    chosen = []
    for name, quota in QUOTAS.items():
        chosen += fresh.get(name, [])[:quota]
    # Slots a short source left open go to the others' next-best items
    for name, quota in QUOTAS.items():
        for it in fresh.get(name, [])[quota:]:
            if len(chosen) >= TOP_N:
                break
            chosen.append(it)
    return chosen[:TOP_N]


# ---------------------------------------------------------------- gap notes

GENERIC_GAP = ("Check the issues and comments for unmet asks; candidate gaps: an "
               "India-specific version (UPI, regional languages, INR pricing), a "
               "missing integration, or a port to another stack.")

GAP_PROMPT = """You are helping a solo developer spot buildable gaps in new dev tools, launches, papers and posts.

Item: {title}
Source: {source} ({meta})
Link: {url}
Description: {desc}

In 1-2 sentences, name ONE concrete, small thing the developer could ship within
48 hours on top of or next to this item. Prefer: an India-specific version
(UPI, regional languages, INR pricing, Indian data sources), a missing
integration, or a port to another language/stack. Be specific, no preamble,
no hedging. Output only the suggestion."""


def claude_gap(item):
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2026-10-21",
            "anthropic-beta": "server-side-fallback-2026-07-01",
            "content-type": "application/json",
        },
        json={
            "model": CLAUDE_MODEL,
            "max_tokens": 4000,
            "output_config": {"effort": "low"},
            "fallbacks": "default",
            "messages": [{"role": "user", "content": GAP_PROMPT.format(**item)}],
        },
        timeout=120,
    )
    r.raise_for_status()
    data = r.json()
    if data.get("stop_reason") == "refusal":
        return None
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    return text.strip() or None


def openai_gap(item):
    r = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {OPENAI_API_KEY}",
                 "Content-Type": "application/json"},
        json={
            "model": OPENAI_MODEL,
            "max_completion_tokens": 4000,   # covers reasoning + visible output
            "reasoning_effort": "low",
            "messages": [{"role": "user", "content": GAP_PROMPT.format(**item)}],
        },
        timeout=120,
    )
    r.raise_for_status()
    choices = r.json().get("choices") or [{}]
    return ((choices[0].get("message") or {}).get("content") or "").strip() or None


# Which AI writes the notes: Anthropic if that key is set, else OpenAI, else none.
if ANTHROPIC_API_KEY:
    PROVIDER = ("Claude", CLAUDE_MODEL, claude_gap)
elif OPENAI_API_KEY:
    PROVIDER = ("OpenAI", OPENAI_MODEL, openai_gap)
else:
    PROVIDER = None

# AI notes are used only while the key works. A missing key, or a key the API
# rejects (invalid, revoked, no credit), switches to the generic line for the
# rest of the run; the Issue footer says which mode was used.
ai = {"enabled": PROVIDER is not None, "used": 0,
      "reason": "" if PROVIDER else "no ANTHROPIC_API_KEY or OPENAI_API_KEY secret set"}


def key_rejected(resp):
    if resp.status_code in (400, 401, 403):     # bad key, no credit, or no access
        return True
    # OpenAI reports an exhausted balance as 429 "insufficient_quota"
    return resp.status_code == 429 and "insufficient_quota" in resp.text


def gap_for(item):
    if ai["enabled"]:
        name, _, call = PROVIDER
        try:
            note = call(item)
            if note:
                ai["used"] += 1
                return note
        except requests.HTTPError as e:
            code = e.response.status_code
            print(f"warn: {name} call failed for {item['title']}: HTTP {code}", file=sys.stderr)
            if key_rejected(e.response):
                ai["enabled"] = False
                ai["reason"] = f"{name} API key rejected, HTTP {code}"
        except requests.RequestException as e:
            print(f"warn: {name} call failed for {item['title']}: {e}", file=sys.stderr)
    return GENERIC_GAP


def notes_status(total):
    if ai["used"] == total and total:
        return f"Gap notes: AI-written ({PROVIDER[1]})."
    if ai["used"]:
        return f"Gap notes: AI-written for {ai['used']} of {total}; generic for the rest."
    return f"Gap notes: generic ({ai['reason'] or 'AI call failed'})."


# ---------------------------------------------------------------- output

def adult_section(by_source, seen, top):
    """Adult-content repos, kept apart from the top 10 and without gap notes."""
    taken = set(seen) | {it["url"] for it in top}
    out = []
    for items in by_source.values():
        for it in items:
            if it.get("adult") and it["url"] not in taken:
                taken.add(it["url"])
                out.append(it)
    return out


SECTIONS = [
    ("GitHub: new and trending repos", ("GitHub", "GitHub Trending"),
     "Open-source projects developers are starring right now."),
    ("Hacker News: Show HN launches", ("Show HN",),
     "Things people built and shared with other developers."),
    ("AI vendor updates", ("Vendor",),
     "New releases and posts from Anthropic, OpenAI and Google."),
    ("Hugging Face: trending models", ("Hugging Face",),
     "Open AI models people are downloading and trying this week."),
    ("Reddit: r/LocalLLaMA", ("r/LocalLLaMA",),
     "What people running AI models themselves are talking about."),
    ("Research: arXiv", ("arXiv",),
     "New AI and software engineering papers."),
]


def short(text, limit=220):
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(".,;:") + "..."


def render(items, errors, adult=()):
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %Y")
    lines = [f"# Dev Trend Radar - {today}", ""]
    if not items:
        lines += ["_No new items today._", ""]

    groups = []
    for heading, sources, blurb in SECTIONS:
        group = [it for it in items if it["source"] in sources]
        if group:
            groups.append((heading, blurb, group))
    ordered = [it for _, _, g in groups for it in g]

    if ordered:
        lines.append(f"**Today's {len(ordered)} picks at a glance**")
        lines.append("")
        lines.append("| # | Pick | Source |")
        lines.append("|---|---|---|")
        for n, it in enumerate(ordered, 1):
            title = it["title"].replace("|", "/")
            lines.append(f"| {n} | [{short(title, 70)}]({it['url']}) | {it['source']} |")
        lines.append("")

    n = 0
    for heading, blurb, group in groups:
        lines += ["---", "", f"## {heading}", f"_{blurb}_", ""]
        for it in group:
            n += 1
            lines.append(f"### {n}. [{it['title']}]({it['url']})")
            meta = it["meta"]
            if it.get("hn_url") and it["hn_url"] != it["url"]:
                meta += f" ([discussion]({it['hn_url']}))"
            lines.append(f"<sub>{meta}</sub>")
            lines.append("")
            if it["desc"]:
                lines.append(short(it["desc"]))
                lines.append("")
            lines.append(f"> **Gap to build:** {it['gap']}")
            lines.append("")

    if adult:
        lines += ["---", "", "## Also trending: adult content",
                  "_Not part of the picks above. Listed only so nothing is hidden._", ""]
        for it in adult:
            lines.append(f"- [{it['title']}]({it['url']}) <sub>{it['source']}, {it['meta']}</sub>")
        lines.append("")

    lines += ["---", ""]
    if errors:
        lines.append("**Sources not included today**")
        lines += [f"- {e}" for e in errors]
        lines.append("")
    lines.append(f"<sub>{notes_status(len(items))} "
                 "Goal: pick one gap, ship something small within 48 hours.</sub>")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", help="write issue body to this file (default: stdout)")
    args = ap.parse_args()

    errors, by_source = [], {}
    for name, fetch in SOURCES:
        try:
            by_source[name] = fetch()
        except (requests.RequestException, ValueError, ET.ParseError) as e:
            errors.append(f"{name}: {e}")
            by_source[name] = []
    if not any(by_source.values()):
        print("error: every source failed: " + "; ".join(errors), file=sys.stderr)
        sys.exit(1)

    seen = already_reported()
    items = pick(by_source, seen)
    adult = adult_section(by_source, seen, items)
    for it in items:
        it["gap"] = gap_for(it)

    body = render(items, errors, adult)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(body)
        print(f"wrote {len(items)} items to {args.out}")
    else:
        sys.stdout.write(body)


if __name__ == "__main__":
    main()
