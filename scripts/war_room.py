"""Local, title-only public feed desk. No accounts, article scraping or trades.

Only refresh() makes external requests, to fixed public feeds without portfolio
queries. profile() matches requested public symbols/names locally. Counts are
feed observations, never community-wide popularity, credibility or signals.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

try:
    from . import announcement_store, research_store, headline_groups, headline_reading
except ImportError:
    import announcement_store, research_store, headline_groups, headline_reading

SOURCES = {
    "cna": {"name": "中央通訊社", "kind": "news", "url": "https://feeds.feedburner.com/rsscna/finance", "hosts": {"www.cna.com.tw"}, "terms": "https://www.cna.com.tw/about/rss.aspx"},
    "ltn": {"name": "自由財經", "kind": "news", "url": "https://news.ltn.com.tw/rss/business.xml", "hosts": {"ec.ltn.com.tw", "news.ltn.com.tw"}, "terms": "https://service.ltn.com.tw/RSS"},
    "ptt": {"name": "PTT Stock", "kind": "social", "url": "https://www.ptt.cc/atom/Stock.xml", "hosts": {"www.ptt.cc"}, "terms": "https://www.ptt.cc/bbs/Stock/index.html"},
}
MAX_BYTES = 2 * 1024 * 1024
_refresh_lock = threading.Lock()


def _schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS war_feed_snapshots (
          source TEXT NOT NULL, checksum TEXT NOT NULL, fetched_at TEXT NOT NULL,
          last_seen_at TEXT NOT NULL, raw_xml BLOB NOT NULL, items_json TEXT NOT NULL,
          PRIMARY KEY(source, checksum));
        CREATE TABLE IF NOT EXISTS war_feed_attempts (
          source TEXT PRIMARY KEY, attempted_at TEXT NOT NULL, status TEXT NOT NULL);
    """)


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        try:
            stamp = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(timezone.utc).isoformat()


def safe_link(source, value):
    try:
        url = urllib.parse.urlsplit(value)
        if url.scheme != "https" or url.hostname not in SOURCES[source]["hosts"] or url.username or url.password or url.port not in {None, 443}:
            return None
        if source == "ptt" and not re.fullmatch(r"/bbs/Stock/[A-Za-z0-9.]+\.html", url.path):
            return None
        return urllib.parse.urlunsplit(("https", url.netloc, url.path, url.query, ""))
    except (ValueError, TypeError):
        return None


def parse_feed(source, raw):
    if source not in SOURCES or not isinstance(raw, bytes) or not raw or len(raw) > MAX_BYTES:
        raise ValueError("invalid feed")
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("XML declarations not allowed")
    root = ET.fromstring(raw)
    atom = "{http://www.w3.org/2005/Atom}"
    if root.tag == atom + "feed":
        entries, prefix = root.findall(atom + "entry"), atom
    elif root.tag == "rss":
        entries, prefix = root.findall("./channel/item"), ""
    else:
        raise ValueError("unsupported feed format")
    items, seen = [], set()
    for entry in entries[:200]:
        title = " ".join((entry.findtext(prefix + "title") or "").split())[:300]
        if not title or "\ufffd" in title:
            continue
        if prefix:
            links = entry.findall(prefix + "link")
            link = next((e.get("href") for e in links if e.get("rel", "alternate") == "alternate"), None)
            date = entry.findtext(prefix + "published") or entry.findtext(prefix + "updated")
        else:
            link, date = entry.findtext("link"), entry.findtext("pubDate")
        url = safe_link(source, link)
        if not url or url in seen:
            continue
        seen.add(url)
        items.append({"id": hashlib.sha256(url.encode()).hexdigest(), "title": title,
                      "url": url, "published_at": _stamp(date), "source": source,
                      "kind": SOURCES[source]["kind"], "provider": SOURCES[source]["name"]})
    if not items:
        raise ValueError("empty or unreadable feed")
    return items


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Fail closed; never follow a feed to an arbitrary host.


def _download(url):
    request = urllib.request.Request(url, headers={"User-Agent": "StockMonitor-local-feed-reader/1.0", "Accept": "application/rss+xml, application/atom+xml, application/xml"})
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=12) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("feed too large")
    return raw


def refresh(*, sources=None, path=None, fetch=None):
    selected = list(SOURCES) if sources is None else sources
    if not isinstance(selected, list) or not selected or len(selected) > 3 or any(not isinstance(s, str) or s not in SOURCES for s in selected):
        raise ValueError("sources must be cna, ltn or ptt")
    if not _refresh_lock.acquire(blocking=False):
        return {"status": "busy", "sources": {}}
    try:
        def update(source):
            observed = datetime.now(timezone.utc).isoformat()
            try:
                raw = (fetch or _download)(SOURCES[source]["url"])
                items = parse_feed(source, raw)
                checksum = hashlib.sha256(raw).hexdigest()
                with closing(research_store._connect(path or research_store.DB_PATH)) as db:
                    _schema(db)
                    with db:
                        db.execute("INSERT INTO war_feed_snapshots VALUES(?,?,?,?,?,?) ON CONFLICT(source,checksum) DO UPDATE SET last_seen_at=excluded.last_seen_at", (source, checksum, observed, observed, raw, json.dumps(items, ensure_ascii=False)))
                        db.execute("INSERT OR REPLACE INTO war_feed_attempts VALUES(?,?,?)", (source, observed, "success"))
                return source, {"status": "success", "count": len(items), "attempted_at": observed}
            except Exception as exc:
                status = "access_denied" if isinstance(exc, urllib.error.HTTPError) and exc.code in {401, 403, 429} else "failed"
                with closing(research_store._connect(path or research_store.DB_PATH)) as db:
                    _schema(db)
                    with db:
                        db.execute("INSERT OR REPLACE INTO war_feed_attempts VALUES(?,?,?)", (source, observed, status))
                return source, {"status": status, "attempted_at": observed}
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = dict(pool.map(update, dict.fromkeys(selected)))
        return {"status": "success" if all(s["status"] == "success" for s in results.values()) else "partial_or_failed", "sources": results}
    finally:
        _refresh_lock.release()


def _symbols(value):
    if not isinstance(value, list) or len(value) > 40 or any(not isinstance(s, str) or not re.fullmatch(r"[0-9A-Z]{4,8}\.(TW|TWO)", s) for s in value):
        raise ValueError("at most 40 Taiwan symbols required")
    return list(dict.fromkeys(value))


def profile(symbols=None, *, path=None, now=None):
    symbols = _symbols([] if symbols is None else symbols)
    observed = now or datetime.now(timezone.utc)
    items, sources, aliases = [], [], {}
    for symbol in symbols:
        # Match only the authoritative local company name; never send this query externally.
        try:
            rows = research_store.list_universe(query=symbol, limit=100, path=path).get("items", [])
            row = next((r for r in rows if r["symbol"] == symbol), {})
            name = row.get("name", "")
        except (OSError, ValueError, sqlite3.Error):
            name = ""
        aliases[symbol] = {"code": symbol.split(".")[0], "name": name if len(name) >= 2 else ""}
    database = Path(path or research_store.DB_PATH).resolve()
    if database.is_file():
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
                db.row_factory = sqlite3.Row
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for source, config in SOURCES.items():
                    row = db.execute("SELECT * FROM war_feed_snapshots WHERE source=? ORDER BY last_seen_at DESC LIMIT 1", (source,)).fetchone() if "war_feed_snapshots" in tables else None
                    attempt = db.execute("SELECT * FROM war_feed_attempts WHERE source=?", (source,)).fetchone() if "war_feed_attempts" in tables else None
                    state = "missing" if row is None else ("cached_after_failure" if attempt and attempt["status"] != "success" else "available")
                    sources.append({"id": source, "provider": config["name"], "kind": config["kind"], "url": config["url"], "terms": config["terms"], "status": state, "fetched_at": row["fetched_at"] if row else None, "last_checked_at": row["last_seen_at"] if row else None, "last_attempt": dict(attempt) if attempt else None})
                    if row:
                        for item in json.loads(row["items_json"]):
                            item.update(fetched_at=row["fetched_at"], source_status=state)
                            items.append(item)
        except (sqlite3.Error, ValueError, OSError):
            sources = [{"id": key, "provider": config["name"], "status": "unavailable"} for key, config in SOURCES.items()]
            items = []
    if not sources:
        sources = [{"id": key, "provider": config["name"], "url": config["url"], "terms": config["terms"], "status": "missing"} for key, config in SOURCES.items()]
    for symbol in symbols:
        official = announcement_store.profile(symbol, path=path, limit=10)
        source = official["source"]
        if not any(s["id"] == source["market"] for s in sources):
            sources.append({"id": source["market"], "provider": "官方重大訊息 · " + source["market"], "status": official["status"], "fetched_at": source.get("fetched_at"), "url": source["dataset_url"]})
        for entry in official["items"]:
            items.append({"id": entry["row_id"], "title": entry["title"], "url": source["dataset_url"], "published_at": _stamp(entry["statement_at"]), "source": source["market"], "kind": "official", "provider": "官方重大訊息", "related_symbols": [symbol], "fetched_at": source.get("fetched_at"), "source_status": official["status"], "excerpt": entry["excerpt"]})
    unique = {}
    for item in items:
        related = item.get("related_symbols", [])
        for symbol, alias in aliases.items():
            if re.search(r"(?<![0-9A-Za-z])" + re.escape(alias["code"]) + r"(?![0-9A-Za-z])", item["title"]) or alias["name"] and alias["name"] in item["title"]:
                related.append(symbol)
        item["related_symbols"] = sorted(set(related))
        item["verification"] = {"official": "公司公告陳述，非獨立查核", "news": "媒體報導，請核對原文及公告", "social": "社群發言，未經查證；不含推文"}[item["kind"]]
        item["topic"] = next((label for label, words in [("財報營收", ("營收", "財報", "獲利", "EPS")), ("公司展望", ("法說", "展望", "產能", "訂單")), ("政策與市場", ("關稅", "央行", "利率", "台股"))] if any(w in item["title"] for w in words)), "其他事件")
        item["check_next"] = "先確認原文日期與主體，再核對公司公告／財報；轉貼與標題不等於新增證據。"
        item["reading_guide"] = headline_reading.reading_guide(item)
        unique.setdefault((item["source"], item["id"]), item)
    ordered = sorted(unique.values(), key=lambda i: i["published_at"] or "", reverse=True)
    cutoff = observed - timedelta(hours=24)
    recent = [i for i in ordered if i["published_at"] and cutoff <= datetime.fromisoformat(i["published_at"]) <= observed]
    return {"version": "war-room-v2", "generated_at": observed.isoformat(), "symbols": symbols, "items": ordered[:300], "sources": sources,
            "headline_groups": headline_groups.group_headlines(ordered[:300]), "total_items": len(ordered), "truncated": len(ordered) > 300,
            "counts": {kind: sum(i["kind"] == kind for i in recent) for kind in ["official", "news", "social"]},
            "mentions": [{"symbol": s, "name": aliases[s]["name"], "count_24h": sum(s in i["related_symbols"] for i in recent)} for s in symbols],
            "coverage": "recent_feed_snapshots_and_latest_official_daily_only", "note": "24小時數量只計本機可讀來源的標題，不是全市場熱度；缺少歷史基期，不推算情緒走勢。關聯由代號／本機公司全名比對，可能漏判或誤判。RSS僅保留標題、日期與連結，不抓新聞全文或PTT推文；無即時警報、非買賣建議。"}
