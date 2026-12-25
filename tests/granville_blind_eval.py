"""Blind exam: can the local model read Granville's rules from masked charts, and does correcting it help?

    python tests/granville_blind_eval.py --build    draw the fixed question set from real history (seeded)
    python tests/granville_blind_eval.py            run the exam (about 5 minutes, not part of the unit tests)

Company, market and dates are hidden and prices are rescaled. The model sits a fresh paper, then a
practice paper where every mistake is corrected, then the fresh paper again. It is never told the
fresh answers, so an improvement there is learning and not memory.
"""
import json
import os
import random
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from scripts.agent import granville, llm

CASES = os.path.join(ROOT, "tests", "granville_blind_cases.json")
RESULT = os.path.join(ROOT, "docs", "granville-blind.json")
PERIOD, HORIZON, SHOWN, PER_RULE, NONE = 60, 20, 12, 3, 4
SCHEMA = {"type": "object", "required": ["reason", "rule", "beats"], "properties": {"reason": {"type": "string"}, "rule": {"type": "integer", "minimum": 0, "maximum": 8}, "beats": {"type": "boolean"}}}
RULES = """你在看一檔遮住名稱與日期的台股。用葛蘭碧八大法則判斷最後一天出現哪一條。
1 買1：均線先前下降，近期走平或上升，收盤由下往上穿過均線
2 買2：均線持續上升，股價近幾天曾由上跌到均線下方，最後一天重新站回均線上方
3 買3：均線上升，股價一直在均線上方，前一天下跌到很靠近均線（1% 以內），最後一天沒跌破就回升
4 買4：股價在均線下方，負乖離 10% 以上
5 賣5：均線先前上升，近期走平或下降，收盤由上往下跌破均線
6 賣6：均線持續下降，股價近幾天曾由下漲到均線上方，最後一天重新跌回均線下方
7 賣7：均線下降，股價一直在均線下方，前一天上漲到很靠近均線（1% 以內），最後一天沒突破就回落
8 賣8：股價在均線上方，正乖離 10% 以上
0 都不是
均線 5 天內變化在 ±0.2% 以內算走平。
另外猜：之後 20 個交易日，這檔會不會贏過同一批台股的平均（beats）。
reason 用一句繁體中文說明，再回答 rule 與 beats。只輸出 JSON。"""


def build():
    import numpy as np
    from scripts import granville_backtest as backtest
    from scripts.web.market import MarketRoutes
    pick = random.Random(20261225)
    days, symbols, close = backtest.load([row["symbol"] for row in granville.pool()], MarketRoutes._fetch_yahoo_json)
    with np.errstate(all="ignore"):
        ahead = backtest.forward(close, HORIZON)
        market = np.nanmean(ahead, axis=1)
    need = {rule: (PER_RULE if rule else NONE) * 2 for rule in range(9)}
    found, used = {rule: [] for rule in need}, set()
    places = [(i, j) for i in range(int(len(days) * backtest.SPLIT), len(days) - HORIZON - 1) for j in range(len(symbols))]
    pick.shuffle(places)
    for i, j in places:
        window = close[i - PERIOD - 20:i + 1, j]
        if symbols[j] in used or not np.isfinite(window).all() or not np.isfinite(ahead[i, j]):
            continue
        result = granville.signals(window.tolist(), PERIOD)
        if len(result["rules"]) > 1:
            continue
        rule = (result["rules"] or [0])[0]
        if len(found[rule]) == need[rule]:
            continue
        scale = pick.uniform(40, 400) / window[-1]
        rows = [[round(float(window[-1 - back] * scale), 2), round(float(window[len(window) - back - PERIOD:len(window) - back].mean() * scale), 2)] for back in range(SHOWN - 1, -1, -1)]
        found[rule].append({"symbol": symbols[j], "date": days[i], "rows": rows, "rule": rule, "beats": bool(ahead[i, j] > market[i]), "excess_pct": round(float(ahead[i, j] - market[i]), 2)})
        used.add(symbols[j])
        if all(len(found[key]) == need[key] for key in need):
            break
    papers = {"practice": [], "fresh": []}
    for rows in found.values():
        papers["practice"] += rows[:len(rows) // 2]
        papers["fresh"] += rows[len(rows) // 2:]
    for paper in papers.values():
        pick.shuffle(paper)
    with open(CASES, "w", encoding="utf-8") as handle:
        json.dump(papers, handle, ensure_ascii=False, indent=1)
    print({name: len(rows) for name, rows in papers.items()})


def question(case):
    lines = [f"第{i + 1}天 收盤 {close:.2f} 均線 {ma:.2f} 乖離 {(close / ma - 1) * 100:+.2f}%" for i, (close, ma) in enumerate(case["rows"])]
    return f"{PERIOD} 日均線，由舊到新，最後一行是最後一天：\n" + "\n".join(lines)


def correction(case):
    name = granville.RULES[case["rule"] - 1] if case["rule"] else "都不是"
    return f"答案：rule {case['rule']}（{name}），之後{'贏過' if case['beats'] else '輸給'}平均。"


def ask(case, lessons=()):
    messages = [{"role": "system", "content": RULES}]
    if lessons:
        messages[0]["content"] += "\n\n以下是你之前答錯的題目與正確答案，先想清楚錯在哪裡：\n\n" + "\n\n".join(question(row) + "\n你答 rule " + str(guess["rule"]) + "\n" + correction(row) for row, guess in lessons)
    messages.append({"role": "user", "content": question(case)})
    for _ in range(2):
        try:
            answer = json.loads(llm.chat(llm.DEFAULT_MODEL, messages, schema=SCHEMA).get("content") or "")
            return {"rule": int(answer["rule"]), "beats": bool(answer["beats"]), "reason": str(answer["reason"])[:200]}
        except (ValueError, KeyError, TypeError):
            continue
    return {"rule": -1, "beats": None, "reason": "沒有有效回答"}


def side(rule):
    return "none" if rule == 0 else "buy" if 1 <= rule <= 4 else "sell" if rule > 4 else "invalid"


def score(cases, answers):
    return {"questions": len(cases), "rule_correct": sum(a["rule"] == c["rule"] for c, a in zip(cases, answers)), "side_correct": sum(side(a["rule"]) == side(c["rule"]) for c, a in zip(cases, answers)),
            "outcome_correct": sum(a["beats"] == c["beats"] for c, a in zip(cases, answers))}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    with open(CASES, encoding="utf-8") as handle:
        papers = json.load(handle)
    fresh, practice, started, lessons = papers["fresh"], papers["practice"], time.monotonic(), []

    def sit(name, cases, teach=False, use=False):
        answers = []
        for case in cases:
            answers.append(ask(case, lessons if use else ()))
            wrong = answers[-1]["rule"] != case["rule"]
            print(name, "WRONG" if wrong else "ok   ", f"truth={case['rule']} said={answers[-1]['rule']}", answers[-1]["reason"], flush=True)
            if teach and wrong:
                lessons.append((case, answers[-1]))
        print("==", name, score(cases, answers), f"{time.monotonic() - started:.0f}s", flush=True)
        return answers
    before = sit("before", fresh)
    during = sit("practice", practice, teach=True, use=True)
    after = sit("after", fresh, use=True)
    textbook = [{"rule": c["rule"], "beats": side(c["rule"]) == "buy"} for c in fresh]
    report = {"model": llm.DEFAULT_MODEL, "period": PERIOD, "horizon": HORIZON, "before": score(fresh, before), "practice": score(practice, during), "corrections": len(lessons), "after": score(fresh, after),
              "baselines": {"follow_the_rule_outcome_correct": score(fresh, textbook)["outcome_correct"], "always_the_common_answer": max(sum(c["beats"] for c in fresh), sum(not c["beats"] for c in fresh))},
              "answers": [{"truth": c["rule"], "before": b["rule"], "after": a["rule"]} for c, b, a in zip(fresh, before, after)]}
    with open(RESULT, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=1)
    print({key: value for key, value in report.items() if key != "answers"})


if __name__ == "__main__":
    build() if "--build" in sys.argv else main()
