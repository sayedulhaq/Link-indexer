"""
Link Indexer — a no-signup tool where anyone pastes URLs and the tool
publishes them on public discovery pages, an RSS feed, and a sitemap
so search engine crawlers can find and follow them.

No accounts, no keys, no stored personal data. 30 links per visitor per day.
"""

import re
import sqlite3
import threading
from datetime import date, datetime, timezone
from urllib.parse import urlparse

from flask import (Flask, Response, jsonify, render_template,
                   request, url_for)

app = Flask(__name__)

DAILY_LIMIT = 30
MAX_URL_LENGTH = 500
RECENT_PAGE_SIZE = 200
DB_PATH = "links.db"
_lock = threading.Lock()

URL_PATTERN = re.compile(r"^https?://[^\s]+$")

# Basic abuse filter: obvious spam niches that would poison the whole tool.
BLOCKED_WORDS = (
    "porn", "xxx", "sex", "casino", "viagra", "cialis",
    "escort", "betting", "adult",
)


# ------------------------------------------------------------ database

def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL UNIQUE,
                host TEXT NOT NULL,
                submitted_at TEXT NOT NULL,
                day TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS usage (
                visitor TEXT NOT NULL,
                day TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (visitor, day)
            )
        """)


init_db()


# ------------------------------------------------------------ helpers

def visitor_id() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def today() -> str:
    return date.today().isoformat()


def get_remaining(visitor: str) -> int:
    with get_db() as conn:
        row = conn.execute(
            "SELECT count FROM usage WHERE visitor = ? AND day = ?",
            (visitor, today())).fetchone()
    used = row["count"] if row else 0
    return max(0, DAILY_LIMIT - used)


def add_usage(visitor: str, amount: int) -> None:
    with get_db() as conn:
        conn.execute("""
            INSERT INTO usage (visitor, day, count) VALUES (?, ?, ?)
            ON CONFLICT (visitor, day) DO UPDATE SET count = count + ?
        """, (visitor, today(), amount, amount))


def looks_spammy(url: str) -> bool:
    low = url.lower()
    return any(word in low for word in BLOCKED_WORDS)


def clean_urls(raw: str):
    """Returns (valid, invalid, blocked) lists."""
    valid, invalid, blocked = [], [], []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if not URL_PATTERN.match(line) or len(line) > MAX_URL_LENGTH:
            invalid.append(line)
        elif looks_spammy(line):
            blocked.append(line)
        else:
            valid.append(line)
    return list(dict.fromkeys(valid)), invalid, blocked


# ------------------------------------------------------------ pages

@app.route("/")
def index():
    with get_db() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM links").fetchone()["n"]
    return render_template("index.html", daily_limit=DAILY_LIMIT, total=total)


@app.route("/recent")
def recent():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT url, host, submitted_at FROM links "
            "ORDER BY id DESC LIMIT ?", (RECENT_PAGE_SIZE,)).fetchall()
    return render_template("recent.html", links=rows,
                           title="Recently submitted links",
                           description="The latest links submitted for "
                                       "search engine discovery.")


@app.route("/day/<day>")
def day_page(day):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
        return "Not found", 404
    with get_db() as conn:
        rows = conn.execute(
            "SELECT url, host, submitted_at FROM links "
            "WHERE day = ? ORDER BY id DESC", (day,)).fetchall()
    if not rows:
        return "No links for this day.", 404
    return render_template("recent.html", links=rows,
                           title=f"Links submitted on {day}",
                           description=f"All links submitted for discovery "
                                       f"on {day}.")


@app.route("/feed.xml")
def feed():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT url, host, submitted_at FROM links "
            "ORDER BY id DESC LIMIT 100").fetchall()
    items = []
    for r in rows:
        items.append(f"""  <item>
    <title>New link on {escape_xml(r['host'])}</title>
    <link>{escape_xml(r['url'])}</link>
    <guid>{escape_xml(r['url'])}</guid>
    <pubDate>{rfc822(r['submitted_at'])}</pubDate>
  </item>""")
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
<channel>
  <title>Link Indexer — new submissions</title>
  <link>{request.url_root}recent</link>
  <description>Freshly submitted links for search engine discovery.</description>
{chr(10).join(items)}
</channel>
</rss>"""
    return Response(xml, mimetype="application/rss+xml")


@app.route("/sitemap.xml")
def sitemap():
    with get_db() as conn:
        days = conn.execute(
            "SELECT DISTINCT day FROM links ORDER BY day DESC LIMIT 365"
        ).fetchall()
    urls = [url_for("recent", _external=True)]
    urls += [url_for("day_page", day=d["day"], _external=True) for d in days]
    entries = "\n".join(
        f"  <url><loc>{escape_xml(u)}</loc></url>" for u in urls)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{entries}
</urlset>"""
    return Response(xml, mimetype="application/xml")


@app.route("/robots.txt")
def robots():
    return Response(
        f"User-agent: *\nAllow: /\nSitemap: {request.url_root}sitemap.xml\n",
        mimetype="text/plain")


# ------------------------------------------------------------ api

@app.route("/api/quota")
def api_quota():
    return jsonify({"remaining": get_remaining(visitor_id()),
                    "limit": DAILY_LIMIT})


@app.route("/api/submit", methods=["POST"])
def api_submit():
    visitor = visitor_id()
    remaining = get_remaining(visitor)
    if remaining <= 0:
        return jsonify({"error": "You've used all 30 submissions for "
                                 "today. Come back tomorrow."}), 429

    raw = request.form.get("urls", "")
    urls, invalid, blocked = clean_urls(raw)

    if invalid:
        return jsonify({"error": "These lines aren't valid URLs (must start "
                                 "with http:// or https://): "
                                 + ", ".join(invalid[:3])}), 400
    if blocked:
        return jsonify({"error": "Some links look like restricted content "
                                 "and can't be accepted here."}), 400
    if not urls:
        return jsonify({"error": "Paste at least one link."}), 400
    if len(urls) > remaining:
        return jsonify({"error": f"You have {remaining} submissions left "
                                 f"today but pasted {len(urls)} links."}), 400

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    added = duplicates = 0
    with _lock, get_db() as conn:
        for url in urls:
            host = urlparse(url).netloc
            try:
                conn.execute(
                    "INSERT INTO links (url, host, submitted_at, day) "
                    "VALUES (?, ?, ?, ?)", (url, host, now, today()))
                added += 1
            except sqlite3.IntegrityError:
                duplicates += 1  # already in the system — still discoverable

    add_usage(visitor, len(urls))
    return jsonify({
        "added": added,
        "duplicates": duplicates,
        "remaining": get_remaining(visitor),
        "recent_url": url_for("recent", _external=True),
    })


# ------------------------------------------------------------ utils

def escape_xml(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;").replace('"', "&quot;"))


def rfc822(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso)
        return dt.strftime("%a, %d %b %Y %H:%M:%S +0000")
    except ValueError:
        return iso


if __name__ == "__main__":
    app.run(debug=True, port=5000)
