"""Local reading prompts, not fact checks, sentiment or model inference.

Only title text and source kind are inspected. A keyword match can occur inside
a denial or quotation; it must never be interpreted as confirmation or polarity.
"""
from __future__ import annotations

import re
import unicodedata


RULES = (
    ("hearsay", "傳聞相關用語", ("傳聞", "傳出", "據傳", "網傳", "市場傳"),
     "追到最初出處、具名說法與公司回應；否認或引用也可能含有這些字，不能只看命中就判定有傳聞成真。"),
    ("outlook", "預期／計畫相關用語", ("預估", "預期", "展望", "目標價", "上看", "可望", "有望", "計畫", "預計"),
     "核對是誰的預期、涵蓋期間與假設；計畫、分析師估計與已實現成果要分開，並找未達預期的反面條件。"),
    ("response", "回應／釐清相關用語", ("否認", "澄清", "不實", "回應"),
     "核對被回應的原始說法、完整措辭與日期；否認一部分不等於全部已釐清，回應也不是獨立查證。"),
    ("results", "營運數據相關用語", ("營收", "財報", "獲利", "EPS", "毛利率", "淨利"),
     "到官方財報或營收核對期間、單位、合併範圍與是否累計；區分年增／月增、一次性項目與可持續獲利。"),
)
NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?\s*(?:%|％|億元|萬元|億美元|萬美元)|EPS\s*[:：]?\s*[+-]?\d+(?:\.\d+)?", re.I)


def reading_guide(item):
    """Return explanatory prompts without changing input or fetching anything."""
    title = unicodedata.normalize("NFKC", str(item.get("title") or ""))[:300]
    upper = title.upper()
    cues = []
    for code, label, terms, question in RULES:
        matches = [term for term in terms if term.upper() in upper]
        if matches:
            cues.append({"code": code, "label": label, "matched_text": matches, "question": question})
    numbers = list(dict.fromkeys(match.group(0) for match in NUMBER.finditer(title)))[:4]
    if numbers:
        cues.append({"code": "numbers", "label": "數字／單位相關用語", "matched_text": numbers,
                     "question": "核對數字所屬公司、期間、幣別、基期與原始表格；標題中的百分比或金額不等於股價報酬。"})
    kind = item.get("kind")
    source_basis = {
        "official": "公司在官方管道的陳述；官方收錄不等於主管機關或第三方保證內容正確。",
        "news": "媒體標題；尚未讀取全文，無法確認引述脈絡、原始證據或報導是否更正。",
        "social": "社群標題；可能是轉貼、提問、反諷或個人看法，尚未讀取內文與推文。",
    }.get(kind, "來源類型未提供，須先核對原始出處。")
    return {"method": "headline-reading-v1", "scope": "title_text_only",
            "source_basis": source_basis, "cues": cues,
            "sentiment": {"status": "not_assessed", "reason": "沒有全文與留言樣本，不判定多空、情緒強度或市場共識。"},
            "fact_status": "not_verified",
            "next_steps": ["先開原文確認日期、主體與完整上下文。",
                           "找公告／財報或原始統計對照，記錄不一致與反面證據。",
                           "若仍只有轉貼或無法核對，保持待確認，不把它當買賣訊號。"],
            "note": "本機字面提示，非 AI 判讀；命中可包含否定、引述或反諷，未命中也不代表可信。"}
