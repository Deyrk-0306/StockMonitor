"""Evidence book and the gate every model answer must pass.

The model never decides whether a claim is sourced. The server issues evidence
IDs, and drops any claim whose IDs are missing or whose numbers do not occur in
the cited evidence.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone

TAIPEI = timezone(timedelta(hours=8))
# Days after which a source type is shown as old.
FRESH_DAYS = {"price": 5, "technical": 5, "institutional": 7, "announcement": 7, "news": 3, "fundamental": 150,
              "cashflow": 150, "valuation": 7, "dividend": 120, "portfolio": 5, "screener": 150, "company": 400}
UNITS = {"兆": 1e12, "億": 1e8, "萬": 1e4, "千": 1e3, "張": 1e3}
NUMBER = re.compile(r"(?<![A-Za-z0-9.])[-+]?\d[\d,]*(?:\.\d+)?(?![\d])")
DATE = re.compile(r"(?<!\d)(\d{4})[-/年.](\d{1,2})(?:[-/月.](\d{1,2}))?日?")
UP = re.compile(r"上漲|漲幅|漲了|年增|月增|成長|買超|獲利|損益")
DOWN = re.compile(r"下跌|跌幅|跌了|年減|月減|衰退|賣超|虧損")
UNSOURCED = "目前沒有足夠來源可以回答這個問題，所以不提供建議。"
FORBIDDEN = re.compile(r"保證(獲利|賺|報酬)|穩賺|必漲|必跌|一定會?(漲|跌|賺)|all[- ]?in|歐印|梭哈|全部賣出|全數賣出|全部出清|清倉|重壓|融資買", re.I)
OUTSIDE = {"news", "announcement"}
# Something happened: only a text source can back that, never a price or a ratio.
# A price move or an average describes the past; it never shows where the price goes next.
FORECAST = re.compile(r"有[^，。；]{0,6}(上漲|上升|上行|成長|反彈|回升|回漲|下跌|下行|下探|獲利)的?空間|(可望|有望|預期|預計|即將|勢必|將會?|會)(再|持續|繼續|進一步|逐步|止跌)*(上漲|上升|上攻|走高|走升|反彈|回升|下跌|走低|走弱|下探)|可能(會|面臨|出現|將)*(再|持續|繼續|進一步)")
NOT_FORECAST = re.compile(r"不代表|不保證|不能|無法|不一定|未必|不預測|不表示")
EVENT = re.compile(r"宣布|宣佈|公布|公佈|收購|併購|合併案|訴訟|裁員|擴產|簽約|下市|減資|增資|接獲|傳出|報導|訂單|已實現")
BENCHMARK = re.compile(r"(?:市場|同業|產業|行業|業界|大盤|歷史|台股|美股|同類|\d+\s*年)(?:的)?(?:平均|均值|水準|水平)|(?:部分|多數|其他|一般)同業|同業(?=[，。；、]|$)")
METRICS = {"本益比": r"(^|_)pe(_|$)|本益比", "股價淨值比": r"(^|_)pb(_|$)|淨值比", "殖利率": r"yield|殖利率", "毛利率": r"gross|毛利率", "營業利益率": r"operating|營業利益率|營益率",
           "淨利率": r"net_margin|淨利率", "負債比": r"debt|liabilit|負債", "RSI": r"rsi"}
METRIC_VALUE = re.compile("(" + "|".join(METRICS) + r")(?:(?<=RSI)\s*\(?14\)?)?[^\d，,。；;、.]{0,8}?([-+]?\d+(?:\.\d+)?)(?!\d|\s*(?:日|天|年|月))", re.I)
# One day of institutional data cannot show a streak.
STREAK = re.compile(r"(持續|連續|連日|不斷|一直)[^，。；]{0,8}(買超|賣超|買進|賣出|加碼|減碼)|(買超|賣超)[^，。；\d]{0,3}(持續|連續|連日|不斷)")
DIGITS = {**{d: i for i, d in enumerate("零一二三四五六七八九")}, "〇": 0, "兩": 2}
CHINESE = re.compile(r"(百分之)?([零〇一二兩三四五六七八九十百千萬億]+)(?=\s*(元|塊|成|倍|點|%|個百分點|張|億|萬|美元|台幣))|百分之([零〇一二兩三四五六七八九十百]+)")
GLUED = re.compile(r"((?:TWD|NTD|NT|USD|US|EPS|PER|PBR|PE|PB|ROE|ROA))(?=[-+]?\d)|([A-Za-z])(?=\d[\d,.]*\s*(?:元|%|倍|億|萬|美元))", re.I)


def _chinese_number(text) -> int:
    total = section = digit = 0
    for char in text:
        if char in DIGITS:
            digit = DIGITS[char]
        elif char in "十百千":
            section, digit = section + (digit or 1) * {"十": 10, "百": 100, "千": 1000}[char], 0
        else:
            total, section, digit = (total + section + digit or 1) * {"萬": 10**4, "億": 10**8}[char], 0, 0
    return total + section + digit


def _arabic(match) -> str:
    value = _chinese_number(match[2] or match[4])
    return f"{value}%" if match[1] or match[4] else str(value)


def normalize(text) -> str:
    """One spelling for numbers, so 兩千元, EPS60 and １５００ cannot slip past the check."""
    text = unicodedata.normalize("NFKC", str(text)).replace("−", "-").replace("‑", "-").replace("–", "-")
    text = re.sub(r"(\d+)成(?!長|為|立|本|交|功)", lambda m: f"{int(m[1]) * 10}%", CHINESE.sub(_arabic, text))
    return GLUED.sub(lambda m: m[0] + " ", text)


class EvidenceBook:
    def __init__(self, today: date | None = None):
        self.items: dict[str, dict] = {}
        self.names: dict[str, str] = {}  # companies seen in this run
        self.asked: set[str] = set()     # companies the user named
        self.today = today or datetime.now(TAIPEI).date()

    def add(self, kind, source, url, as_of, fetched_at, data) -> str:
        key = f"E{len(self.items) + 1}"
        self.items[key] = {"id": key, "kind": kind, "source": source, "url": url if str(url or "").startswith("https://") else None,
                           "as_of": str(as_of)[:10] if as_of else None, "fetched_at": fetched_at, "data": data,
                           "stale": self._stale(kind, as_of)}
        return key

    def public(self, used) -> list[dict]:
        """Sources as shown to the user, in the order they were read."""
        return [{k: v for k, v in item.items() if k != "data"} | {"preview": json.dumps(item["data"], ensure_ascii=False)[:1500]}
                for key, item in self.items.items() if key in used]

    def _stale(self, kind, as_of) -> bool:
        try:
            return (self.today - date.fromisoformat(str(as_of)[:10])).days > FRESH_DAYS.get(kind, 7)
        except ValueError:
            return True


def _flatten(value, numbers, texts):
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        numbers.append(float(value))
    elif isinstance(value, dict):
        for item in value.values():
            _flatten(item, numbers, texts)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _flatten(item, numbers, texts)
    else:
        text = normalize(value)
        texts.append(text)
        text = DATE.sub(" ", text)  # The 24 in 2026-12-24 must not back a claim of 24%.
        for raw, end in ((m.group(), m.end()) for m in NUMBER.finditer(text)):
            base = float(raw.replace(",", ""))
            numbers.append(base)
            if text[end:].lstrip()[:1] in UNITS:
                numbers.append(base * UNITS[text[end:].lstrip()[0]])


def _supported(value, decimals, scale, numbers, sign=0) -> bool:
    # Display rounding only: 67% for 67.03 passes, a round "5%" borrowed from 5.12 does not.
    rounding = 0.5 * 10 ** -decimals * scale * 1.0001
    matches = [number for number in numbers if abs(abs(value * scale) - abs(number)) <= min(rounding, abs(number) * 0.01 + 1e-9)]
    return bool(matches) and (not sign or any(number * sign >= 0 for number in matches))


def _direction(before, raw, tail) -> int:
    """Catch a right number with the wrong direction, such as 漲 5% for -5%."""
    if raw.startswith("-"):
        return -1
    words = UP.findall(before[-8:]), DOWN.findall(before[-8:])
    if not re.match(r"\s*(%|張|股|萬|億)", tail) or bool(words[0]) == bool(words[1]):
        return 0
    return 1 if words[0] else -1


def unsupported_numbers(text, evidence) -> list[str]:
    """Numbers in text that no cited evidence contains, allowing display rounding."""
    text = normalize(text)
    numbers, texts = [], []
    for item in evidence:
        _flatten([item["data"], item["as_of"], item["source"]], numbers, texts)
    joined, missing = " ".join(texts), []
    # 50 日均線 names an indicator the evidence holds as ma50; 50 is not a figure.
    periods = {n for item in evidence for key in item["data"] for n in re.findall(r"(?:ma|rsi|return_)(\d+)", str(key))}
    dates = {(int(y), int(m), int(d) if d else None) for y, m, d in DATE.findall(joined)}
    months = {(y, m) for y, m, _ in dates}

    def check_date(match):
        y, m, d = int(match[1]), int(match[2]), int(match[3]) if match[3] else None
        if (d and (y, m, d) not in dates) or (not d and (y, m) not in months):
            missing.append(match[0])
        return " "

    rest = re.sub(r"\[?E\d+\]?", " ", DATE.sub(check_date, text))
    for match in NUMBER.finditer(rest):
        raw, tail = match.group().replace(",", ""), rest[match.end():].lstrip()
        value, decimals = float(raw), len(raw.partition(".")[2])
        if len(raw) > 30:  # No real figure is this long, and int() of an overflow raises.
            missing.append(match.group())
            continue
        if re.match(r"(日|週|周|個月|月|季|年)", tail) and value == int(value):
            if tail[0] == "日" and re.match(r"日(?:的)?(?:累計|平均)?(?:報酬|漲幅|跌幅)", tail) and not any(str(key).startswith(f"return_{int(value)}d") for item in evidence for key in item["data"]) and str(int(value)) in periods:
                missing.append(match.group())
                continue
            if value <= 12 or (tail[0] == "日" and str(int(value)) in periods) or re.search(rf"(?<!\d){int(value)}(?!\d)", joined) or any(value == n for n in numbers):
                continue
        # Bare list counters are harmless; anything with a unit or a move is a claim.
        moving = re.search(r"漲|跌|升|降|目標|上看|下看", rest[max(0, match.start() - 8):match.start()]) or re.match(r"個百分點", tail)
        if not moving and value == int(value) and abs(value) <= 10 and re.match(r"(項|個(?!月)|點(?!\d)|家|檔|則|條|、|\)|\.(?!\d))", tail):
            continue
        # Lot counts may be stored as lots or as shares.
        scales = (1, 1e3) if tail[:1] == "張" else (UNITS.get(tail[:1], 1),)
        sign = _direction(rest[:match.start()], raw, tail)
        if not any(_supported(value, decimals, scale, numbers, sign) for scale in scales):
            missing.append(match.group())
    return missing


def named(text, names) -> set[str]:
    text = normalize(text)
    return {code for code, name in names.items() if (name and normalize(name) in text)
            or re.search(rf"(?<![A-Za-z0-9]){re.escape(code.split('.')[0])}(?![A-Za-z0-9])", text)}


def _wrong_company(text, cited, book) -> str | None:
    """A real number from another company is still a wrong answer."""
    names, about = named(text, book.names), set()
    for item in cited:
        code = item["data"].get("symbol")
        about |= ({code} if code else set()) | named(json.dumps(item["data"], ensure_ascii=False), book.names)
    label = lambda codes: "、".join(book.names.get(code) or code for code in sorted(codes))
    if names - about:
        return f"引用的資料不是{label(names - about)}的"
    if not names and book.asked and all(item["data"].get("symbol") for item in cited) and not about & book.asked:
        return f"引用的是{label(about)}的資料，不是使用者問的公司"
    return None


COMPARE = re.compile(r"(高於|大於|超過|站上|優於)|(低於|小於|跌破|不及)")
UNCERTAIN = re.compile(r"若|如果|一旦|假如|未|沒有|是否|能否|等待|直到|曾|再次|重新|停損|停利")
AVERAGE = re.compile(r"(\d+)\s*(?:日|天)(?=[^\d]{0,6}(?:均|線|平均)|\s*[、與和及])")


def _values(text) -> list[tuple[float, bool]]:
    """Figures as (value, is percent), without periods such as 20 日."""
    return [(float(m[1]), m[2] == "%") for m in re.finditer(r"(?<![\d.A-Za-z])([-+]?\d+(?:\.\d+)?)(?![\d.]*\d)\s*(%?)(?!\s*(?:日|天|週|周|月|個月|季|年))", text)]


def _wrong_comparison(text, cited) -> str | None:
    """Two real numbers joined by the wrong word: 141.83 低於 137.58."""
    text = re.sub(r"（[^）]*）|\([^)]*\)|\d{4,6}[A-Z]?\.TWO?", "", re.sub(r"(?<=\d),(?=\d{3})", "", normalize(text)))
    clauses, previous = re.split(r"[，,。；;！!\n]", text), ""
    for clause in clauses:
        marks = [] if UNCERTAIN.search(clause) else list(COMPARE.finditer(clause))
        for place, mark in enumerate(marks):
            before = clause[marks[place - 1].end() if place else 0:mark.start()]
            after = re.split(r"且|而|並|但|RSI|報酬|代表|顯示|表示", clause[mark.end():marks[place + 1].start() if place + 1 < len(marks) else None])[0]
            above, left, right = bool(mark[1]), _values(before if before.strip(" 且並也仍均皆都") else previous), _values(after)
            if left and any(percent == left[-1][1] and value != left[-1][0] and (left[-1][0] > value) != above for value, percent in right):
                return "大小比反了：" + clause.strip()
            # The price or a shorter average against the averages the tool returned.
            periods = AVERAGE.findall(after) if re.search(r"均|線", after) else []
            own = AVERAGE.findall(before)
            if not periods or re.search(r"RSI|本益比|量|成本|報酬", before):
                continue
            for item in cited:
                data = item["data"]
                base = data.get("ma" + own[-1]) if own else data.get("close")
                if isinstance(base, (int, float)) and any(isinstance(data.get("ma" + n), (int, float)) and data["ma" + n] != base and (base > data["ma" + n]) != above for n in periods):
                    return "大小比反了：" + clause.strip()
        previous = clause
    return None


def _wrong_average(text, cited) -> str | None:
    """A 200-day line called short term, or a trigger that has already happened."""
    clauses = [c for c in re.split(r"[。；;！!\n]", normalize(text)) if c]
    for clause in clauses:
        periods = {int(n) for n in AVERAGE.findall(clause)}
        if periods and (min(periods) >= 100 and "短期" in clause and "長期" not in clause or max(periods) <= 20 and "長期" in clause and "短期" not in clause):
            return "均線長短說反了：200 日是長期，20 日是短期"
        for part in re.finditer(r"(?:若|如果|一旦|假如|當)([^，,]*)", clause):
            below, above = "跌破" in part[1], re.search(r"站上|突破|站回", part[1])
            for item in cited if below or above else ():
                close = item["data"].get("close")
                lines = [item["data"].get("ma" + n) for n in AVERAGE.findall(part[1])]
                if isinstance(close, (int, float)) and any(isinstance(line, (int, float)) and (close < line if below else close > line) for line in lines):
                    return "這個條件已經發生，不能當成之後的觀察點"
    return None


def _wrong_metric(text, cited) -> str | None:
    """A real number under the wrong name: 股價淨值比 58.6% when 58.6 is the gross margin."""
    found = []
    def walk(value, key=""):
        if isinstance(value, dict):
            for name, item in value.items():
                walk(item, str(name))
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item, key)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            found.append((key, float(value)))
    for item in cited:
        walk(item["data"])
    for match in METRIC_VALUE.finditer(normalize(text)):
        label, raw = match[1].upper() if match[1].isascii() else match[1], match[2]
        decimals = len(raw.partition(".")[2])
        owners = {name for name, keys in METRICS.items() for key, value in found if re.search(keys, key, re.I) and round(abs(value), decimals) == abs(float(raw))}
        if owners and label not in owners:
            return f"{raw} 是{'、'.join(sorted(owners))}，不是{label}"
    return None


def _rows_for(text, item, book) -> dict:
    """In a table, only the rows of the companies in the sentence count."""
    names = named(text, book.names)
    data = {key: [row for row in value if row.get("symbol") in names] or value
            if names and key in {"holdings", "items"} and all(isinstance(row, dict) and row.get("symbol") for row in value) else value
            for key, value in item["data"].items()}
    return {**item, "data": data}


def gate(answer, book: EvidenceBook) -> dict:
    """Keep only sourced claims. Returns display-safe claims and removal reasons."""
    kept, removed = [], []
    claims = answer.get("claims") if isinstance(answer, dict) else None
    for claim in claims if isinstance(claims, list) else []:
        text = re.sub(r"https?://\S+|\s*\[?E\d+\]?(?:[,、]\s*)?", "", str(claim.get("text") or "")).strip()[:600] if isinstance(claim, dict) else ""
        ids = claim.get("evidence") if isinstance(claim, dict) else None
        ids = list(dict.fromkeys(str(i) for i in ids)) if isinstance(ids, list) else []
        if not text:
            continue
        cited = [book.items[i] for i in ids if i in book.items]
        reason = None
        if not ids or not cited:
            reason = "沒有附來源"
        elif len(cited) != len(ids):
            reason = "引用了不存在的來源"
        elif re.search(r"[a-z]+\d*_[a-z]", text):
            reason = "寫了內部欄位名稱，請改用中文說法"
        elif FORBIDDEN.search(text):
            reason = "含有保證報酬或極端操作的說法"
        elif FORECAST.search(text) and not NOT_FORECAST.search(text) and not OUTSIDE & {item["kind"] for item in cited}:
            reason = "預測了未來漲跌，資料只能說明目前狀況"
        elif any(word not in json.dumps([item["data"] for item in cited], ensure_ascii=False) for word in BENCHMARK.findall(text)):
            reason = "和平均值比較，但沒有查到平均值"
        elif re.search(r"今日|今天", text) and all(item["stale"] for item in cited):
            reason = "把舊資料說成今天，請寫出資料日期"
        elif claim.get("kind") in {"advice", "risk"} and re.search(r"法人|外資|投信|自營商", text) and not re.search(r"\d{1,2}\s*月|\d{4}[-/]\d{1,2}", text) and any(item["kind"] == "institutional" for item in cited) and all(item["stale"] for item in cited if item["kind"] == "institutional"):
            reason = "法人資料已經過期，請寫出資料日期"
        elif STREAK.search(text) and not any(re.search(r"連續", json.dumps(item["data"], ensure_ascii=False)) for item in cited):
            reason = "說成連續買賣超，但只查到單日資料"
        elif not OUTSIDE & {item["kind"] for item in cited} and any(word not in json.dumps([item["data"] for item in cited], ensure_ascii=False) for word in EVENT.findall(text)):
            reason = "提到事件，但引用的不是新聞或公告"
        else:
            missing = unsupported_numbers(text, [_rows_for(text, item, book) for item in cited])
            reason = _wrong_company(text, cited, book) or _wrong_comparison(text, cited) or _wrong_average(text, cited) or _wrong_metric(text, cited)
            if missing and not reason:
                reason = "數字不在引用的來源內：" + "、".join(missing[:4])
        if reason:
            removed.append({"text": text, "reason": reason})
        else:
            kind = claim.get("kind") if claim.get("kind") in {"fact", "advice", "risk"} else "fact"
            kept.append({"kind": kind, "text": text, "evidence": ids, "stale": all(item["stale"] for item in cited)})
    used = {i for claim in kept for i in claim["evidence"]}
    return {"claims": kept, "removed": removed,
            "sources": book.public(used),
            "message": None if kept else UNSOURCED}
