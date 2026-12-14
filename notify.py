"""Post new articles from game news sites to a Discord channel via webhook.

Env:
  DISCORD_WEBHOOK_URL  Default Discord webhook URL
  DISCORD_WEBHOOK_*    Per-site webhook URLs (see "webhook_env" in FEEDS); unset ones use the default
  DRY_RUN=1            Print instead of posting, and do not update seen.json
"""

import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

import feedparser
import requests

# Add or remove sites here. color = embed side bar color (hex int).
# type: "rss" (RSS/Atom feed) or "news_sitemap" (Google News sitemap, for sites without RSS).
# webhook_env: env var holding this site's webhook (= its channel). If it is unset,
#              the site posts to DISCORD_WEBHOOK_URL.
FEEDS = [
    {"name": "4Gamer.net", "url": "https://www.4gamer.net/rss/index.xml", "color": 0xE60012,
     "webhook_env": "DISCORD_WEBHOOK_4GAMER"},
    {"name": "AUTOMATON", "url": "https://automaton-media.com/feed/", "color": 0x1E88E5,
     "webhook_env": "DISCORD_WEBHOOK_AUTOMATON"},
    {"name": "ゲームメーカーズ", "url": "https://gamemakers.jp/feed/", "color": 0x43A047,
     "webhook_env": "DISCORD_WEBHOOK_GAMEMAKERS"},
    {"name": "電ファミニコゲーマー", "url": "https://news.denfaminicogamer.jp/feed", "color": 0xFB8C00,
     "webhook_env": "DISCORD_WEBHOOK_DENFAMI"},
    # Famitsu has no RSS feed; its news sitemap lists recent articles with titles.
    {"name": "ファミ通.com", "url": "https://www.famitsu.com/newsSitemap.xml", "color": 0x8E24AA,
     "type": "news_sitemap", "webhook_env": "DISCORD_WEBHOOK_FAMITSU"},
    {"name": "GAME Watch", "url": "https://game.watch.impress.co.jp/data/rss/1.0/gmw/feed.rdf", "color": 0x00897B,
     "webhook_env": "DISCORD_WEBHOOK_GAMEWATCH"},
    {"name": "Game*Spark", "url": "https://www.gamespark.jp/rss20/index.rdf", "color": 0xF4511E,
     "webhook_env": "DISCORD_WEBHOOK_GAMESPARK"},
    {"name": "gamebiz", "url": "https://gamebiz.jp/feed.rss", "color": 0x3949AB,
     "webhook_env": "DISCORD_WEBHOOK_GAMEBIZ"},
    {"name": "IGN Japan", "url": "https://jp.ign.com/feed.xml", "color": 0xBF1313,
     "webhook_env": "DISCORD_WEBHOOK_IGNJAPAN"},
    {"name": "インサイド", "url": "https://www.inside-games.jp/rss20/index.rdf", "color": 0xFDD835,
     "webhook_env": "DISCORD_WEBHOOK_INSIDE"},
    # Dengeki Online has no RSS feed; same news sitemap format as Famitsu.
    {"name": "電撃オンライン", "url": "https://dengekionline.com/newsSitemap.xml", "color": 0x1565C0,
     "type": "news_sitemap", "webhook_env": "DISCORD_WEBHOOK_DENGEKI"},
    {"name": "CGWORLD", "url": "https://cgworld.jp/atom.xml", "color": 0x546E7A,
     "webhook_env": "DISCORD_WEBHOOK_CGWORLD"},
    {"name": "Game Developer", "url": "https://www.gamedeveloper.com/rss.xml", "color": 0x212121,
     "webhook_env": "DISCORD_WEBHOOK_GAMEDEVELOPER"},
    {"name": "Gamer", "url": "https://www.gamer.ne.jp/feed/news.rdf", "color": 0x0097A7,
     "webhook_env": "DISCORD_WEBHOOK_GAMER"},
]

STATE_FILE = Path(__file__).with_name("seen.json")
MAX_SEEN_PER_FEED = 500  # keep state file small
USER_AGENT = "Mozilla/5.0 (compatible; game-news-discord-notifier)"

DRY_RUN = os.environ.get("DRY_RUN") == "1"
DEFAULT_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")


def webhook_for(feed: dict) -> str:
    return os.environ.get(feed.get("webhook_env", ""), "") or DEFAULT_WEBHOOK_URL

SITEMAP_NS = {
    "sm": "http://www.sitemaps.org/schemas/sitemap/0.9",
    "news": "http://www.google.com/schemas/sitemap-news/0.9",
}


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def clean_text(text: str, limit: int = 200) -> str:
    text = re.sub(r"<[^>]+>", "", text or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def parse_rss(content: bytes) -> list:
    articles = []
    for e in feedparser.parse(content).entries:
        t = e.get("published_parsed") or e.get("updated_parsed")
        articles.append({
            "id": e.get("id") or e.get("link") or e.get("title", ""),
            "title": e.get("title", ""),
            "link": e.get("link"),
            "summary": clean_text(e.get("summary", "")),
            "published": datetime(*t[:6], tzinfo=timezone.utc) if t else None,
        })
    return articles


def parse_news_sitemap(content: bytes) -> list:
    articles = []
    for url in ET.fromstring(content).findall("sm:url", SITEMAP_NS):
        link = url.findtext("sm:loc", "", SITEMAP_NS).strip()
        title = url.findtext("news:news/news:title", "", SITEMAP_NS).strip()
        date = url.findtext("news:news/news:publication_date", "", SITEMAP_NS).strip()
        published = None
        if len(date) > 10:  # date-only values carry no time, so leave the timestamp off
            try:
                published = datetime.fromisoformat(date)
            except ValueError:
                pass
        articles.append({"id": link, "title": title, "link": link, "summary": "", "published": published})
    return articles


PARSERS = {"rss": parse_rss, "news_sitemap": parse_news_sitemap}


class _OgImageParser(HTMLParser):
    """Finds <meta property="og:image" content="..."> (falls back to twitter:image)."""

    def __init__(self):
        super().__init__()
        self.og = None
        self.twitter = None

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        key = (a.get("property") or a.get("name") or "").lower()
        content = a.get("content", "").strip()
        if not content:
            return
        if key in ("og:image", "og:image:url", "og:image:secure_url") and not self.og:
            self.og = content
        elif key in ("twitter:image", "twitter:image:src") and not self.twitter:
            self.twitter = content


def fetch_thumbnail(article_url: str) -> str | None:
    """Return the article's og:image URL, or None. Failures only mean "no thumbnail"."""
    if not article_url:
        return None
    try:
        r = requests.get(article_url, headers={"User-Agent": USER_AGENT}, timeout=15, stream=True)
        r.raise_for_status()
        raw = r.raw.read(512 * 1024, decode_content=True)  # og tags live in <head>; skip the rest
        r.close()
        parser = _OgImageParser()
        parser.feed(raw.decode(r.encoding or "utf-8", errors="replace"))
        url = parser.og or parser.twitter
        if not url:
            return None
        url = urljoin(article_url, html.unescape(url))
        return url if url.startswith(("http://", "https://")) else None
    except Exception as e:
        print(f"  thumbnail failed for {article_url}: {e}", file=sys.stderr)
        return None


def build_embed(feed: dict, article: dict) -> dict:
    embed = {
        "title": (article["title"] or "(no title)")[:256],
        "url": article["link"],
        "color": feed["color"],
        "footer": {"text": feed["name"]},
    }
    if article["summary"]:
        embed["description"] = article["summary"]
    if article["published"]:
        embed["timestamp"] = article["published"].isoformat()
    if article.get("thumbnail"):
        embed["thumbnail"] = {"url": article["thumbnail"]}  # small image at the top right
    return embed


def post(webhook_url: str, embeds: list) -> None:
    payload = {"username": "ゲームニュース", "embeds": embeds}
    for _ in range(5):
        r = requests.post(webhook_url, json=payload, timeout=30)
        if r.status_code == 429:  # rate limited
            time.sleep(float(r.json().get("retry_after", 1)) + 0.5)
            continue
        r.raise_for_status()
        time.sleep(1)  # be gentle with the webhook
        return
    raise RuntimeError("Discord rate limit retries exhausted")


def main() -> int:
    state = load_state()
    had_error = False

    for feed in FEEDS:
        webhook_url = webhook_for(feed)
        if not DRY_RUN and not webhook_url:
            print(f"[{feed['name']}] no webhook: set {feed.get('webhook_env')} or DISCORD_WEBHOOK_URL",
                  file=sys.stderr)
            had_error = True
            continue

        try:
            resp = requests.get(feed["url"], headers={"User-Agent": USER_AGENT}, timeout=30)
            resp.raise_for_status()
            articles = PARSERS[feed.get("type", "rss")](resp.content)
        except Exception as e:  # one broken site should not stop the others
            print(f"[{feed['name']}] fetch failed: {e}", file=sys.stderr)
            had_error = True
            continue

        seen = state.get(feed["url"])
        if seen is None:
            # First run for this site: remember current articles without posting (avoid a flood).
            state[feed["url"]] = [a["id"] for a in articles][:MAX_SEEN_PER_FEED]
            print(f"[{feed['name']}] initialized with {len(articles)} entries (nothing posted)")
            continue

        seen_set = set(seen)
        new_articles = [a for a in articles if a["id"] not in seen_set]
        new_articles.reverse()  # lists are newest-first; post oldest-first
        print(f"[{feed['name']}] {len(new_articles)} new")

        posted = []  # only articles actually sent are marked seen; the rest retry next run
        try:
            # One message per article, so each article can get its own reactions.
            for a in new_articles:
                a["thumbnail"] = fetch_thumbnail(a["link"])
                embed = build_embed(feed, a)
                if DRY_RUN:
                    print(f"  DRY_RUN: {embed['title']} {embed['url']}")
                    print(f"    thumbnail: {a['thumbnail']}")
                else:
                    post(webhook_url, [embed])
                posted.append(a)
        except Exception as e:
            print(f"[{feed['name']}] post failed: {e}", file=sys.stderr)
            had_error = True

        state[feed["url"]] = ([a["id"] for a in reversed(posted)] + seen)[:MAX_SEEN_PER_FEED]
        if not DRY_RUN:
            save_state(state)  # save per site, so a timeout mid-run does not cause reposts

    if not DRY_RUN:
        save_state(state)
    return 1 if had_error else 0


if __name__ == "__main__":
    sys.exit(main())
