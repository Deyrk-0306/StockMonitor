"""Private, local-only cash/transaction journal. Never a broker or market client."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from fractions import Fraction
from math import gcd
from pathlib import Path

DB_PATH = Path(os.environ.get("STOCKMONITOR_LEDGER_DB") or
               str(Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share") / "StockMonitor" / "private-ledger.sqlite3"))
FORMAT = "stockmonitor-ledger-v3"
PRIOR_FORMAT = "stockmonitor-ledger-v2"
LEGACY_FORMAT = "stockmonitor-ledger-v1"
MAX_RECORDS = 300
OPENING_KINDS = {"opening_cash", "opening_position"}
KINDS = {"deposit", "withdraw", "buy", "sell", "dividend", "fee", "split", "fx"} | OPENING_KINDS
FIELDS = {"date", "kind", "currency", "symbol", "quantity", "price", "amount", "fees", "taxes", "note"}
SPLIT_FIELDS = {"split_new", "split_old"}
FX_FIELDS = {"to_currency", "to_amount"}
RECORD_FIELDS = FIELDS | {"id", "created_at", "voided"}
BALANCE_FIELDS = ("cash", "opening_cash", "opening_cost_basis", "deposits", "withdrawals", "dividends", "standalone_fees", "trade_fees_taxes", "realized_trading_pnl", "fx_in", "fx_out")


def _extra_fields(kind):
    return SPLIT_FIELDS if kind == "split" else FX_FIELDS if kind == "fx" else set()


class Conflict(ValueError):
    pass


class StorageCorruption(OSError):
    """Stored data failed validation; never reinterpret it as an empty account."""


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _number(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)) or len(str(value)) > 40:
        raise ValueError("數字格式無效")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0 or number > Decimal("1000000000000") or number.as_tuple().exponent < -6:
            raise ValueError("數字須介於0與1兆，最多6位小數")
        if positive and number <= 0:
            raise ValueError("金額、股數與價格須大於0")
        return format(number, "f")
    except InvalidOperation as exc:
        raise ValueError("數字格式無效") from exc


def normalize_entry(raw):
    if not isinstance(raw, dict):
        raise ValueError("不支援的帳本欄位")
    kind, currency = raw.get("kind"), raw.get("currency")
    if not isinstance(kind, str) or not isinstance(currency, str) or kind not in KINDS or currency not in {"TWD", "USD"}:
        raise ValueError("請選擇有效類型與TWD／USD幣別")
    if set(raw) - (FIELDS | _extra_fields(kind)):
        raise ValueError("不支援的帳本欄位")
    stamp = raw.get("date")
    try:
        day = date.fromisoformat(stamp)
    except (ValueError, TypeError):
        raise ValueError("日期須為YYYY-MM-DD") from None
    if day.isoformat() != stamp or day > datetime.now(timezone(timedelta(hours=8))).date():
        raise ValueError("只記錄已發生日期，不接受未來日期")
    symbol, note = raw.get("symbol", ""), raw.get("note", "")
    if not isinstance(symbol, str) or not isinstance(note, str) or len(note) > 80:
        raise ValueError("代號或備註格式無效（備註最多80字）")
    symbol = symbol.strip().upper()
    if kind in {"buy", "sell", "dividend", "opening_position", "split"}:
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9.=_^-]{0,31}", symbol):
            raise ValueError("請提供有效公開股票代號")
        if symbol.endswith((".TW", ".TWO")) and currency != "TWD":
            raise ValueError("本版台股記帳幣別須為TWD")
    elif symbol:
        raise ValueError("現金異動不填股票代號")
    result = {"date": stamp, "kind": kind, "currency": currency, "symbol": symbol, "note": note.strip()}
    if kind == "fx":
        to_currency = raw.get("to_currency")
        if not isinstance(to_currency, str) or to_currency not in {"TWD", "USD"} or to_currency == currency:
            raise ValueError("換入幣別須為不同的TWD／USD")
        if not result["note"]:
            raise ValueError("換匯請在備註填實際帳戶扣款／入帳核對依據")
        result.update(to_currency=to_currency, to_amount=_number(raw.get("to_amount"), positive=True))
    if kind == "split":
        if not result["note"]:
            raise ValueError("拆併股請在備註記錄核對依據；不會自動驗證公告")
        ratio = [_number(raw.get(key), positive=True) for key in ["split_new", "split_old"]]
        if any(Decimal(v) != Decimal(v).to_integral_value() or Decimal(v) > 1000000 for v in ratio):
            raise ValueError("新股：舊股比例須為1至1000000的整數")
        new, old = map(int, map(Decimal, ratio))
        if new == old:
            raise ValueError("1：1不改變股數，無需記錄拆併股")
        divisor = gcd(new, old)
        result.update(split_new=str(new//divisor), split_old=str(old//divisor))
    trade = kind in {"buy", "sell"}
    if kind in OPENING_KINDS and "amount" not in raw:
        raise ValueError("期初現金／持股總成本須明確填寫；未知成本不可當0")
    for key in ["quantity", "price", "amount", "fees", "taxes"]:
        allowed = set() if kind == "split" else {"quantity", "price", "fees", "taxes"} if trade else ({"quantity", "amount"} if kind == "opening_position" else {"amount"})
        applicable = key in allowed
        positive = applicable and (key in {"quantity", "price"} or key == "amount" and kind not in OPENING_KINDS)
        value = _number(raw.get(key, "0"), positive=positive)
        if not applicable and Decimal(value) != 0:
            raise ValueError("此類型不接受" + key)
        result[key] = value
    return result


def _record(raw):
    if not isinstance(raw, dict) or set(raw) != (RECORD_FIELDS | _extra_fields(raw.get("kind"))) or not isinstance(raw["id"], str) or not re.fullmatch(r"[a-f0-9]{32}", raw["id"]):
        raise ValueError("備份紀錄識別碼／欄位無效")
    if type(raw["voided"]) is not bool or not isinstance(raw["created_at"], str) or len(raw["created_at"]) > 40:
        raise ValueError("備份紀錄狀態無效")
    try:
        created = datetime.fromisoformat(raw["created_at"])
        if created.tzinfo is None:
            raise ValueError()
    except ValueError:
        raise ValueError("備份取得時間須含時區") from None
    fields = FIELDS | _extra_fields(raw["kind"])
    return {**normalize_entry({k: raw[k] for k in fields}), "id": raw["id"], "created_at": raw["created_at"], "voided": raw["voided"]}


def _format(number):
    rounded = number.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return "0" if rounded == 0 else format(rounded, "f").rstrip("0").rstrip(".")


def summarize(records):
    """Replay exact recorded cash flows. No shorts, borrowing or market estimates."""
    with localcontext() as ctx:
        ctx.prec = 50
        balances, positions = {}, {}
        active = [r for r in records if not r["voided"]]
        openings = [r for r in active if r["kind"] in OPENING_KINDS]
        opening_dates = {r["date"] for r in openings}
        if len(opening_dates) > 1:
            raise ValueError("期初現金與持股須使用同一起算日的日初快照")
        opening_date = next(iter(opening_dates), None)
        if opening_date and any(r["date"] < opening_date for r in active):
            raise ValueError("帳本已有起算日前的流水；不能混用期初快照與更早交易")
        opening_keys = [(r["kind"], r["currency"], r["symbol"]) for r in openings]
        if len(set(opening_keys)) != len(opening_keys):
            raise ValueError("同幣別現金／同幣別同股期初持股只能有一筆有效紀錄，請先核對或作廢舊紀錄")
        splits = [r for r in active if r["kind"] == "split"]
        split_keys = [(r["date"], r["currency"], r["symbol"]) for r in splits]
        if len(set(split_keys)) != len(split_keys):
            raise ValueError("同股票同幣別同日只能有一筆有效拆併股，避免重複調整")
        for split in splits:
            if any(r["kind"] == "opening_position" and (r["date"], r["currency"], r["symbol"]) == (split["date"], split["currency"], split["symbol"]) for r in openings):
                raise ValueError("同股票起算日不再套拆併股：請用前一日拆前部位，或直接輸入拆後期初快照")
        def priority(row):
            return 0 if row["kind"] in OPENING_KINDS else 1 if row["kind"] == "split" else 2
        ordered = sorted(enumerate(records), key=lambda pair: (pair[1]["date"], priority(pair[1]), pair[0]))
        for _, row in ordered:
            if row["voided"]:
                continue
            cur, kind, symbol = row["currency"], row["kind"], row["symbol"]
            cash = balances.setdefault(cur, {k: Decimal(0) for k in BALANCE_FIELDS})
            amount, quantity, price, fees, taxes = (Decimal(row[k]) for k in ["amount", "quantity", "price", "fees", "taxes"])
            if kind == "opening_cash":
                cash["opening_cash"] += amount
                cash["cash"] += amount
            elif kind == "fx":
                destination = balances.setdefault(row["to_currency"], {k: Decimal(0) for k in BALANCE_FIELDS})
                received = Decimal(row["to_amount"])
                cash["cash"] -= amount
                cash["fx_out"] += amount
                destination["cash"] += received
                destination["fx_in"] += received
            elif kind == "opening_position":
                positions[(cur, symbol)] = {"quantity": quantity, "cost_basis": amount, "realized_trading_pnl": Decimal(0)}
                cash["opening_cost_basis"] += amount
            elif kind == "split":
                pos = positions.get((cur, symbol))
                if pos is None or pos["quantity"] <= 0:
                    raise ValueError(row["date"] + " " + symbol + " 拆併股前沒有持股；當天新買入不自動參與日初調整")
                micro = Fraction(pos["quantity"]) * Fraction(int(row["split_new"]), int(row["split_old"])) * 1000000
                if micro.denominator != 1:
                    raise ValueError("拆併股後有超過6位的小數股；本版不捨入、不補造現金替代，請先核對券商紀錄")
                adjusted = Decimal(micro.numerator) / 1000000
                if adjusted > Decimal("1000000000000000"):
                    raise ValueError("拆併股後股數超過本版範圍，未調整")
                pos["quantity"] = adjusted
            elif kind in {"deposit", "withdraw", "dividend", "fee"}:
                field = {"deposit": "deposits", "withdraw": "withdrawals", "dividend": "dividends", "fee": "standalone_fees"}[kind]
                cash[field] += amount
                cash["cash"] += amount if kind in {"deposit", "dividend"} else -amount
            else:
                pos = positions.setdefault((cur, symbol), {"quantity": Decimal(0), "cost_basis": Decimal(0), "realized_trading_pnl": Decimal(0)})
                gross = quantity * price
                if kind == "buy":
                    pos["quantity"] += quantity
                    pos["cost_basis"] += gross + fees + taxes
                    cash["cash"] -= gross + fees + taxes
                else:
                    if quantity > pos["quantity"]:
                        raise ValueError(row["date"] + " " + symbol + " 賣出超過帳本可用股數；請先補完整買入紀錄")
                    cost = pos["cost_basis"] if quantity == pos["quantity"] else pos["cost_basis"] * quantity / pos["quantity"]
                    pnl = gross - fees - taxes - cost
                    pos["cost_basis"] -= cost
                    pos["quantity"] -= quantity
                    pos["realized_trading_pnl"] += pnl
                    cash["realized_trading_pnl"] += pnl
                    cash["cash"] += gross - fees - taxes
                cash["trade_fees_taxes"] += fees + taxes
            if cash["cash"] < 0:
                raise ValueError(row["date"] + " " + cur + " 現金不足；請先補入金／完整歷史紀錄（不支援融資）")
        return {"balances": {cur: {k: _format(v) for k, v in values.items()} for cur, values in sorted(balances.items())},
                "positions": [{"currency": cur, "symbol": sym, **{k: _format(v) for k, v in p.items()},
                               "average_cost": _format(p["cost_basis"] / p["quantity"]) if p["quantity"] else None}
                              for (cur, sym), p in sorted(positions.items())],
                "active_count": sum(not r["voided"] for r in records), "record_count": len(records),
                "history_scope": {"mode": "from_opening_snapshot" if opening_date else "recorded_entries_only", "opening_date": opening_date,
                                  "opening_cash_currencies": sorted({r["currency"] for r in openings if r["kind"] == "opening_cash"}),
                                  "opening_position_counts": {cur: sum(r["kind"] == "opening_position" and r["currency"] == cur for r in openings) for cur in balances},
                                  "first_record_date": min((r["date"] for r in active), default=None),
                                  "note": "從起算日日初快照開始，不含更早交易／入出金／已實現損益；成本不是起算日市值，後續賣出損益仍含起算前成本差異，不是區間績效。" if opening_date else "僅已輸入流水，未驗證歷史完整，不代表自開戶以來績效。"},
                "corporate_action_note": "拆併股為人工核對輸入，按新股：舊股調整日初既有股數；總成本、現金與已實現損益不變。小數股須確認券商確實保留；不處理現金替代、股票股利或減資。不是官方自動查核。" if splits else None,
                "fx_note": "僅記已發生的實際換出扣款與換入淨額（費用已包含），不是換匯下單，不取市場匯率、不算外匯損益、不作外部入出金。不同幣別不可直接相加。" if any(r["kind"] == "fx" for r in active) else None,
                "note": "僅已輸入流水，非券商對帳、報稅金額或投組報酬。期初持股總成本不扣現金、不算入金或交易損益；零成本須為已知0，未知不可填0。移動平均成本含買入費稅；已實現交易損益已扣交易費稅，配息與獨立費用另列，勿重複扣除。不估市值；同日期初快照、拆併股優先，其餘按輸入順序。最多300筆／備份220KB。"}


def _validated_rows(db):
    records = []
    try:
        for key, body in db.execute("SELECT id,body FROM ledger_entries ORDER BY seq"):
            raw = json.loads(body)
            normalized = _record(raw)
            if raw != normalized or raw["id"] != key:
                raise ValueError("noncanonical or mismatched record")
            records.append(raw)
        if len(records) > MAX_RECORDS or len({r["id"] for r in records}) != len(records):
            raise ValueError("invalid stored record count or identity")
        summarize(records)
    except (ValueError, TypeError, KeyError, InvalidOperation) as exc:
        raise StorageCorruption("本機帳本內容不完整或無法重播；未清空或覆寫原檔") from exc
    return records


def _read(path):
    target = Path(path or DB_PATH).resolve()
    if not target.is_file():
        return []
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        return _validated_rows(db)


def _profile(records):
    return {"version": FORMAT, "revision": _hash(records), "records": records, **summarize(records)}


def profile(*, path=None):
    return _profile(_read(path))


def export_backup(*, path=None):
    return {"format": FORMAT, "exported_at": datetime.now(timezone.utc).isoformat(), "records": _read(path)}


def _plan(action, payload, records):
    next_records = [dict(r) for r in records]
    if action == "append":
        normalized = normalize_entry(payload)
        # Preview ID doesn't depend on a newly generated record ID/time.
        next_records.append({**normalized, "id": "0" * 32, "created_at": "preview", "voided": False})
        changed = 1
    elif action in {"void", "unvoid"}:
        if not isinstance(payload, dict) or set(payload) != {"id"}:
            raise ValueError("請提供紀錄識別碼")
        target = next((r for r in next_records if r["id"] == payload["id"]), None)
        if target is None:
            raise ValueError("找不到紀錄")
        desired = action == "void"
        if target["voided"] == desired:
            raise ValueError("紀錄已是此狀態")
        target["voided"] = desired
        normalized, changed = {"id": target["id"]}, 1
    elif action == "restore":
        if not isinstance(payload, dict) or set(payload) != {"format", "exported_at", "records"} or not isinstance(payload.get("format"), str) or payload.get("format") not in {FORMAT, PRIOR_FORMAT, LEGACY_FORMAT} or not isinstance(payload.get("exported_at"), str):
            raise ValueError("不支援的帳本備份格式（不是持股JSON）")
        if not isinstance(payload.get("records"), list) or len(payload["records"]) > MAX_RECORDS:
            raise ValueError("備份筆數無效，最多300筆")
        incoming = [_record(r) for r in payload["records"]]
        if payload["format"] == LEGACY_FORMAT and any(r["kind"] in OPENING_KINDS for r in incoming):
            raise ValueError("v1備份不支援期初紀錄；請使用正確v2備份")
        if payload["format"] != FORMAT and any(r["kind"] == "split" for r in incoming):
            raise ValueError("v1／v2備份不支援拆併股紀錄；請使用正確v3備份")
        if payload["format"] != FORMAT and any(r["kind"] == "fx" for r in incoming):
            raise ValueError("v1／v2備份不支援換匯紀錄；請使用正確v3備份")
        if len({r["id"] for r in incoming}) != len(incoming):
            raise ValueError("備份內有重複識別碼")
        # Validate backup standalone before merging; corrupted inputs stay rejected.
        summarize(incoming)
        lookup = {r["id"]: r for r in records}
        for row in incoming:
            if row["id"] in lookup and row != lookup[row["id"]]:
                raise Conflict("同識別碼的紀錄內容／作廢狀態不同；未覆蓋本機帳本")
            if row["id"] not in lookup:
                next_records.append(row)
        normalized, changed = {"format": FORMAT, "exported_at": payload["exported_at"], "records": incoming}, len(next_records) - len(records)
    else:
        raise ValueError("不支援的帳本操作")
    if len(next_records) > MAX_RECORDS:
        raise ValueError("本版帳本上限300筆（含作廢紀錄）")
    backup_size = len(json.dumps({"format": FORMAT, "exported_at": "0"*40, "records": next_records}, ensure_ascii=False, indent=2).encode())
    if backup_size > 220*1024 - 128:
        raise ValueError("帳本備份容量將超過220KB，未變更紀錄；請先另存並規劃分帳")
    return normalized, next_records, changed


def preview(action, payload, *, path=None):
    records = _read(path)
    normalized, next_records, changed = _plan(action, payload, records)
    revision = _hash(records)
    original = {r["id"]: r for r in records}
    changes = [r for r in next_records if r["id"] not in original or r != original[r["id"]]]
    def signature(row):
        return tuple(row[k] if k in {"date", "kind", "currency", "symbol"} else Decimal(row[k])
                     for k in sorted(FIELDS - {"note"})) + (Decimal(row.get("split_new", "0")), Decimal(row.get("split_old", "0")), row.get("to_currency", ""), Decimal(row.get("to_amount", "0")))
    seen = {signature(r) for r in records if not r["voided"]}
    duplicates = 0
    for row in changes:
        if row["voided"]:
            continue
        key = signature(row)
        if key in seen:
            duplicates += 1
        seen.add(key)
    return {"action": action, "payload": normalized, "revision": revision,
            "preview_id": _hash({"action": action, "payload": normalized, "revision": revision}),
            "changed_count": changed, "possible_duplicate_count": duplicates, "changes": changes, "before": summarize(records), "after": summarize(next_records),
            "notice": "只預覽，尚未儲存。確認後才寫入本機私有帳本；不改目前持股清單、不送AI或券商。備份還原只合併，不覆蓋或刪除既有紀錄。"}


def commit(request, *, path=None):
    if not isinstance(request, dict) or set(request) != {"action", "payload", "revision", "preview_id", "consent"} or request["consent"] is not True:
        raise ValueError("需先預覽並明確確認；不接受額外欄位")
    target = Path(path or DB_PATH).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target, timeout=5)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS ledger_entries(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, body TEXT NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        try:
            records = _validated_rows(db)
            revision = _hash(records)
            if request["revision"] != revision:
                raise Conflict("帳本已被另一操作更新，請重新讀取與預覽")
            normalized, next_records, _ = _plan(request["action"], request["payload"], records)
            expected = _hash({"action": request["action"], "payload": normalized, "revision": revision})
            if request["preview_id"] != expected:
                raise Conflict("預覽內容已變更，請重新預覽")
            summarize(next_records)  # Reject retroactive cash/position violations atomically.
            if request["action"] == "append":
                next_records[-1].update(id=uuid.uuid4().hex, created_at=datetime.now(timezone.utc).isoformat())
            old_ids = {r["id"] for r in records}
            for row in next_records:
                if row["id"] not in old_ids:
                    db.execute("INSERT INTO ledger_entries(id,body) VALUES(?,?)", (row["id"], _json(row)))
                elif request["action"] in {"void", "unvoid"} and row["id"] == normalized["id"]:
                    db.execute("UPDATE ledger_entries SET body=? WHERE id=?", (_json(row), row["id"]))
            db.commit()
            return _profile(next_records)
        except Exception:
            db.rollback()
            raise
