"""Daily dev trend radar.

Pulls two signals:
  1. Brand-new GitHub repos (created in the last 7 days) already gaining stars
  2. Recent "Show HN" launches with traction

Picks the top 5, writes a "gap to build" note for each, and writes a
Markdown issue body. The GitHub Action turns that body into an Issue.

Env vars:
  GITHUB_TOKEN        optional locally, set automatically in Actions
  GITHUB_REPOSITORY   set automatically in Actions; used to skip items
                      already reported in earlier radar issues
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
from datetime import datetime, timedelta, timezone

import requests

TOP_N = 5
GH_PICKS = 3            # how many of the 5 come from GitHub (rest from HN)
LOOKBACK_DAYS = 7
HN_LOOKBACK_HOURS = 48
HN_MIN_POINTS = 20
TIMEOUT = 20

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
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
        if re.search(r"awesome|interview|roadmap|leetcode", name, re.I):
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


def pick(gh, hn, seen):
    gh = [i for i in gh if i["url"] not in seen]
    hn = [i for i in hn if i["url"] not in seen and i.get("hn_url") not in seen]
    chosen = gh[:GH_PICKS] + hn[:TOP_N - GH_PICKS]
    # Fill from whichever source has leftovers if one came up short
    leftovers = gh[GH_PICKS:] + hn[TOP_N - GH_PICKS:]
    leftovers.sort(key=lambda x: x["source"] == "GitHub", reverse=True)
    chosen += leftovers[:TOP_N - len(chosen)]
    return chosen[:TOP_N]


# ---------------------------------------------------------------- gap notes

GENERIC_GAP = ("Check the issues and comments for unmet asks; candidate gaps: an "
               "India-specific version (UPI, regional languages, INR pricing), a "
               "missing integration, or a port to another stack.")

GAP_PROMPT = """You are helping a solo developer spot buildable gaps in new dev tools.

Tool: {title}
Source: {source} ({meta})
Link: {url}
Description: {desc}

In 1-2 sentences, name ONE concrete, small thing the developer could ship within
48 hours on top of or next to this tool. Prefer: an India-specific version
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

def render(items, errors):
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %Y")
    lines = [f"## Dev Trend Radar - {today}", ""]
    if not items:
        lines.append("_No new items today._")
    for n, it in enumerate(items, 1):
        lines.append(f"### {n}. [{it['title']}]({it['url']})")
        src = it["source"]
        if it.get("hn_url") and it["hn_url"] != it["url"]:
            src = f"[{src}]({it['hn_url']})"
        lines.append(f"**{src}** - {it['meta']}")
        if it["desc"]:
            lines.append(f"> {it['desc']}")
        lines.append("")
        lines.append(f"**Gap to build:** {it['gap']}")
        lines.append("")
    if errors:
        lines.append("---")
        lines.append("Source errors: " + "; ".join(errors))
    lines.append("")
    lines.append(f"_{notes_status(len(items))}_")
    lines.append("")
    lines.append("_Goal: pick one gap, ship something small within 48 hours._")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", help="write issue body to this file (default: stdout)")
    args = ap.parse_args()

    errors, gh, hn = [], [], []
    try:
        gh = fetch_github()
    except requests.RequestException as e:
        errors.append(f"GitHub: {e}")
    try:
        hn = fetch_show_hn()
    except requests.RequestException as e:
        errors.append(f"HN: {e}")
    if not gh and not hn:
        print("error: both sources failed: " + "; ".join(errors), file=sys.stderr)
        sys.exit(1)

    items = pick(gh, hn, already_reported())
    for it in items:
        it["gap"] = gap_for(it)

    body = render(items, errors)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(body)
        print(f"wrote {len(items)} items to {args.out}")
    else:
        sys.stdout.write(body)


if __name__ == "__main__":
    main()
