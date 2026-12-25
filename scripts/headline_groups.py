"""Conservative headline folding, not semantic event matching or fact checking.

Only a recognized article URL (tracking parameters removed), or an identical
long normalized title within 48 hours, may fold. Replies keep their own source,
time and wording. Distinct numbers/negations are never normalized away.
"""
import hashlib
import re
import unicodedata
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

METHOD = "exact-headline-or-article-v1"
PREFIX = re.compile(r"^(?:(?:re|fw|fwd)\s*[:：]\s*|\[(?:新聞|情報|討論|請益|標的|公告)\]\s*)", re.IGNORECASE)


def title_key(title):
    text = unicodedata.normalize("NFKC", str(title or "")).strip()
    for _ in range(12):
        stripped = PREFIX.sub("", text, count=1).strip()
        if stripped == text:
            break
        text = stripped
    return re.sub(r"\s+", "", text).casefold()


def article_key(value):
    try:
        u = urlsplit(value or "")
        if u.scheme != "https" or u.username or u.password or u.port not in {None, 443}:
            return None
        patterns = {"www.cna.com.tw": r"/news/[a-z]+/\d{12,}\.aspx",
                    "ec.ltn.com.tw": r"/article/(?:breakingnews|paper)/\d+",
                    "news.ltn.com.tw": r"/news/[a-z]+/(?:breakingnews|paper)/\d+",
                    "www.ptt.cc": r"/bbs/Stock/M\.[A-Za-z0-9.]+\.html"}
        if u.hostname not in patterns or not re.fullmatch(patterns[u.hostname], u.path):
            return None
        query = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}]
        return urlunsplit(("https", u.hostname, u.path, urlencode(query), ""))
    except (ValueError, TypeError):
        return None


def item_key(item):
    return str(item.get("source", "")) + ":" + str(item["id"])


def _time(value):
    try:
        stamp = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def group_headlines(items):
    """Return references into the supplied item list; never discard originals."""
    ordered = sorted(items, key=lambda i: (_time(i.get("published_at")) if _time(i.get("published_at")) is not None else float("-inf"), item_key(i)), reverse=True)
    groups = []
    for item in ordered:
        title, link, stamp = title_key(item.get("title")), article_key(item.get("url")), _time(item.get("published_at"))
        match, method = None, "single"
        # Official links point at a whole dataset; never fold distinct filings.
        if item.get("kind") != "official":
            for group in groups:
                if group["official"]:
                    continue
                if link and link in group["links"]:
                    match, method = group, "same_article_url"
                    break
                if len(title) >= 12 and title == group["title"] and stamp is not None and group["anchor"] is not None and abs(stamp - group["anchor"]) <= 48 * 3600:
                    match, method = group, "same_normalized_title_48h"
                    break
        if match is None:
            match = {"members": [], "title": title, "links": set(), "anchor": stamp,
                     "official": item.get("kind") == "official", "methods": set()}
            groups.append(match)
        match["members"].append(item)
        if link:
            match["links"].add(link)
        if method != "single":
            match["methods"].add(method)
    result = []
    for group in groups:
        members = group["members"]
        keys = [item_key(m) for m in members]
        result.append({"group_id": hashlib.sha256("|".join(sorted(keys)).encode()).hexdigest(),
                       "member_keys": keys, "methods": sorted(group["methods"]) or ["single"],
                       "latest_at": members[0].get("published_at"),
                       "source_count": len({m.get("source") for m in members}),
                       "title_count": len(members), "kinds": sorted({m["kind"] for m in members}),
                       "note": "僅依相同文章連結或48小時內相同長標題收合，未查核內文是否同一事件；來源平台數不等於獨立證據數。"})
    return {"method": METHOD, "groups": result, "input_count": len(items), "group_count": len(result),
            "folded_count": len(items) - len(result),
            "note": "這是標題去重整理，不是AI事件識別、情緒評分或真偽查核；不同數字、否定詞及官方公告不以相似度合併。"}
