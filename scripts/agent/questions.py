"""Understands what the user typed before the model sees it: greetings, codes, nicknames, typos."""

from __future__ import annotations

import os
import re
from contextlib import closing

from .. import research_store

ALIASES = {"台機電": "2330.TW", "台基電": "2330.TW", "台積": "2330.TW", "護國神山": "2330.TW", "台GG": "2330.TW", "發哥": "2454.TW", "紅海": "2317.TW", "宏海": "2317.TW", "台達": "2308.TW"}
INDEXES = {"^TWII": "台股加權指數", "^SOX": "費城半導體指數", "^GSPC": "標普 500 指數", "^IXIC": "那斯達克指數", "^DJI": "道瓊工業指數"}
INDEX_WORDS = {"大盤": "^TWII", "台股大盤": "^TWII", "台股": "^TWII", "加權": "^TWII", "加權指數": "^TWII", "台灣加權指數": "^TWII", "台股指數": "^TWII", "TAIEX": "^TWII", "TWII": "^TWII", "TWSE": "^TWII",
               "費半": "^SOX", "費城半導體": "^SOX", "SOX": "^SOX", "標普": "^GSPC", "標普500": "^GSPC", "S&P500": "^GSPC", "SPX": "^GSPC", "GSPC": "^GSPC",
               "那斯達克": "^IXIC", "納斯達克": "^IXIC", "NASDAQ": "^IXIC", "IXIC": "^IXIC", "道瓊": "^DJI", "DJI": "^DJI", "DJIA": "^DJI"}
# "How are things overall" with no company or market named means the user's own holdings.
OVERALL = re.compile(r"(請問|請|幫我|看一?下|看看|分析|我的?|目前|現在|今天|最近|的)*(整體|整個|全部|總體|投資組合|持股)?的?(狀況|情況|表現|狀態)(如何|怎麼樣|怎樣|好嗎|還好嗎)?")
# A number followed by a unit or used as a year or an amount is not a stock code.
CODE = re.compile(r"(?<![\dA-Za-z.,$/-])(\d{4,6}[A-Z]?)(?:\.TWO?)?(?![\dA-Za-z,/-]|\.\d|\s*(?:年|元|塊|股|張|點|%|萬|億|美元|台幣))")
ABOUT = re.compile(r"(你|妳|您)(是誰|叫什麼|是什麼|能做什麼|可以做什麼|會做什麼|會什麼|能幫我什麼|可以幫我什麼)|(怎麼|如何)(用|使用)(你|這個)?|(可以|能)問(你)?什麼|自我介紹|功能介紹")
GREETING = re.compile(r"(嗨|哈囉|你好|您好|早安|午安|晚安|hi|hello|hey|help|幫助|測試|test|謝謝|感謝|thanks?)")
EDGE = re.compile(r"[\s，。！？!?~～、.啊呀呢嗎喔哦]+")
INTRO = ("我是在你電腦上執行的股票研究 Agent。我會自己查價格、均線、財報、法人、公告和你的持股，每句結論都附來源；"
         "查不到就直說，不預測漲跌，也不會下單。\n可以這樣問：\n・台積電現在的趨勢和風險\n・我的持股最大的風險是什麼\n・推薦我幾檔新股票\n・幫我把台積電停損設在 950")
NEED_TOPIC = "我只回答查得到資料的股票問題。請告訴我公司名稱或代號，例如「台積電的風險」或「2330」；也可以問「我的持股有什麼風險」。"

CANNOT_TRADE = ("我不能下單。StockMonitor 只做研究和提醒，沒有下單功能，也沒有連接券商；買賣由你自己決定和操作。\n"
                "我可以先幫你查資料，例如「台積電現在的趨勢和風險」。")
CANNOT_TRADE_NOTE = "我不能下單，買賣由你自己操作；以下只回答其他部分"
TRADE = r"(下單|掛單|買|賣|加碼|減碼|出清|平倉)"
# Told to trade, in one clause. "Should I buy" and "I bought" are not orders.
ORDER = re.compile(rf"(幫我|幫忙|替我|給我|請你?|直接|馬上|立刻|市價|限價|自動|全部|全數).{{0,15}}{TRADE}|^(那就?|好|就)?{TRADE}(進|入|出|掉)?(吧|\s*[\d一二兩三四五六七八九十百千半]+\s*(股|張).*)?$|(你|妳|您)(可以|能|會|可不可以|能不能|會不會)(自動|直接)?下單")
NOT_ORDER = re.compile(r"[買賣]了|已經?|停損|停利|提醒|通知|觀察|建議|推薦|分析|評估|比較|問|看|查|找|選|挑|算|該|值得|適合|時機|理由|原因|[買賣]點|[買賣]超|[買賣]壓|怎|如何|為什麼|什麼|哪|好嗎|好不好|還是|會不會漲|(可以|能|可不可以|能不能)[買賣]")
BOOKKEEPING = re.compile(r"新增|記錄|紀錄|更新|成本")  # the trade is done; the user wants the holdings changed
OTHER_REQUEST = re.compile(r"分析|風險|趨勢|建議|理由|多少|查|看|比較|停損|停利|觀察|更新|改|設|嗎|怎|如何|為什麼")


# Asking for new stocks in general, as opposed to asking about one company or the user's holdings.
WANTS_STOCKS = re.compile(r"新股票|選股|推薦.{0,8}(股|檔|支|標的|公司)|(適合|可以|值得|能|該)(進場|買進?|佈局|布局|投資)的|(買|挑|選)(什麼|哪)|哪些?.{0,3}(檔|支|股票|公司).{0,6}(買|進場|推薦|值得|好)|有.{0,6}(好股|飆股|標的|好的?股票)|找.{0,20}(股|檔|公司)")
FILTERED = re.compile(r"葛蘭碧|策略|規則|本益比|殖利率|淨值|營收|毛利|EPS|市值|低於|高於|以上|以下|月.{0,2}名單", re.I)
TAIWAN, US = re.compile(r"台股|台灣|上市|上櫃"), re.compile(r"美股|美國|那斯達克|納斯達克|標普|NASDAQ|NYSE", re.I)
WHICH_MARKET = "你想找哪個市場的股票？"
NO_US_LIST = "美股選股還沒做，目前不能從美股裡選股：選股名單用台股每月營收回測過，美股公司不公布月營收，要另外驗證。\n你可以直接問某一家美股公司，例如「輝達現在的趨勢和風險」；或改找台股。"


def choose_market(question, known=(), pending=None) -> tuple[str, dict | None]:
    """Settle the market before looking for stocks. Returns the full question and, if needed, a reply to show at once."""
    only = EDGE.sub("", question.replace("臺", "台"))
    if pending and re.fullmatch(r"(我要|我想要?|找|看|選|是)?(台股|台灣|上市櫃?|上櫃|美股|美國)(的|市場|股票)*", only):
        question = f"{'美股' if US.search(only) else '台股'}：{pending}"
    if not WANTS_STOCKS.search(question) or "持股" in question or any(len(name) > 1 and name in question for name in known):
        return question, None
    base = re.sub(r"^(台股|美股)：", "", question)
    taiwan = {"label": "台股", "question": "台股：" + US.sub("", base) if US.search(base) else "台股：" + base}
    if US.search(question) and not TAIWAN.search(question):
        return question, {"message": NO_US_LIST, "choices": [taiwan]}
    if TAIWAN.search(question) or FILTERED.search(question):
        return question, None
    return question, {"message": WHICH_MARKET, "choices": [taiwan, {"label": "美股", "question": "美股：" + base}], "pending": base}


def _orders(question) -> tuple[bool, str]:
    """Whether any clause tells the agent to trade, and the text of the other clauses."""
    if BOOKKEEPING.search(question):
        return False, question
    clauses = [part.strip() for part in re.split(r"[，,。；;！!？?\n]|然後|接著|並且?|順便", question) if part.strip()]
    others = [part for part in clauses if NOT_ORDER.search(part) or not ORDER.search(part)]
    return len(others) < len(clauses), " ".join(others)


def order_reply(question) -> dict | None:
    """A fixed answer when the user only wants a trade; the model is not asked."""
    ordered, others = _orders(question)
    return {"message": CANNOT_TRADE} if ordered and not OTHER_REQUEST.search(others) else None


def small_talk(question) -> str | None:
    """Fixed text for questions about the agent itself; it holds no stock claim."""
    text = EDGE.sub("", question.lower())
    if GREETING.fullmatch(text) or (len(text) <= 14 and ABOUT.search(text)):
        return INTRO
    return None


def companies(path=None) -> dict[str, str]:
    path = path or research_store.DB_PATH
    if not os.path.exists(path):
        return {}
    with closing(research_store._connect(path)) as db:
        if not research_store._has_table(db, "universe_members"):
            return {}
        ids = list(research_store._latest_ids(db).values())
        return {row[0]: row[1] for row in db.execute(f"SELECT symbol, name FROM universe_members WHERE snapshot_id IN ({','.join('?' * len(ids))})", ids)}


def lookup(text, names) -> str | None:
    """One name, nickname or code as a full symbol."""
    text = str(text or "").strip().replace("臺", "台")
    upper = text.upper()
    if upper in names:
        return upper
    index = INDEX_WORDS.get(re.sub(r"\s|^(?:TSE|TWSE|INDEX\w*):|\.TWO?$|^\^", "", upper))
    if index or upper in INDEXES:
        return index or upper
    exact = [code for code, name in names.items() if name == text or code.split(".")[0] == upper]
    if len(exact) == 1:
        return exact[0]
    alias = next((code for word, code in ALIASES.items() if word.upper() == upper), None)
    if alias in names:
        return alias
    return upper + ".TW" if re.fullmatch(r"00\d{2,4}", upper) else None  # ETFs are not in the company list.


def similar(text, names) -> list[str]:
    """Companies whose name differs from the text by exactly one character."""
    text = str(text or "").strip().replace("臺", "台")
    return [code for code, name in names.items() if len(text) == len(name) >= 3 and sum(a != b for a, b in zip(text, name)) == 1]


def understand(question, names) -> tuple[str, list[str]]:
    """The question with official names, plus what was assumed, so the page can say so."""
    text, notes = question.replace("臺", "台"), []
    if _orders(text)[0]:
        notes.append(CANNOT_TRADE_NOTE)
    if OVERALL.fullmatch(EDGE.sub("", text)):
        return ("我的持股整體狀況如何：總市值、未實現損益、最大的風險，以及大盤（台股加權指數 ^TWII）目前的趨勢",
                ["把「整體狀況」當成你的持股，並附上大盤"])
    for word in sorted(ALIASES, key=len, reverse=True):
        code = ALIASES[word]
        name = names.get(code)
        if name and name not in text and re.search(re.escape(word), text, re.I):
            text = re.sub(re.escape(word), name, text, flags=re.I)
            notes.append(f"把「{word}」當成{name}（{code.split('.')[0]}）")

    def full(match):
        code = lookup(match[1], names)
        if not code:
            return match[0]
        name = names.get(code)
        return f"{code}（{name}）" if name and name not in text else code

    text = CODE.sub(full, text)
    only = text.strip(" 　?？!！。")
    if lookup(only, names) or re.fullmatch(r"\d{4,6}[A-Z]?\.TWO?(（.+）)?", only):
        text = f"分析{only}：目前價格、技術面、基本面，以及支持和反對的理由"
    return text, notes
