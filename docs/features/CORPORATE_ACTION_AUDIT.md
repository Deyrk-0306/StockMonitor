# 公司行動核對：0050 分割個案

查證日期：2026-10-23。這是小範圍人工查證登錄，不是全市場事件服務、還原價格引擎或回測認證。無網路爬取、持股改寫或價格修正。

## 官方證據與日期語義

已實際讀取[證交所2025-05-14新聞稿PDF第1頁](https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d696b406fc0196ce27c2e90063.pdf)，並核對[元大投信2025-06-17於證交所ETF e添富申報的公告](https://www.twse.com.tw/zh/ETFortune/announcement?company=A00005&date=20250617&fund=0050&seq=1&type=other)。後者說明第3項之一、三及第4項明列實際單位數、比率與時程。發行人網站原公告連結讀取逾時，不冒稱已讀其全文；本模組以可讀的官方證交所刊載內容交叉確認。

原始PDF唯讀副本：`test-results/0050-official-twse-20250514.pdf`；已以Poppler渲染並實際檢視同名PNG，內容可讀。SHA-256：`33a58af2b6377f381d250406ed750999756508c2d96f7a2f45443201d50cbcb7`。兩檔均屬忽略的測試證據，不加入版本追蹤；機器上副本不存在時仍可使用上方官方網址。

| 事項 | 日期／數值 | 本模組用途 |
|---|---|---|
| 分割後／分割前受益權單位數 | 4／1 | `new_units_per_old_unit`，不是股價比率1／4 |
| 舊受益憑證最後交易日 | 2025-06-10 | 時程說明 |
| 停止買賣 | 2025-06-11至2025-06-17 | 時程說明；不是缺日補零依據 |
| 新受益憑證上市買賣及換發基準日 | 2025-06-18 | 比對日期錨點；不是通用除權息日 |
| 淨值分割作業示例日 | 2025-06-11 | 不能直接等同6/18交易日期錨點 |

6/11淨值日期另參照[2025-06-12發行人淨值公告](https://www.twse.com.tw/zh/ETFortune/announcement?company=A00005&date=20250612&fund=0050&seq=3&type=value)。`ex_date`刻意保留null：沒有把恢復交易日、停止過戶日、配息除息日或基金淨值作業日混為同一概念。若來源在6/11列分割，只標記日期語義待查，不擅自移動事件。

## 模組契約

```python
from scripts import corporate_action_audit, market_store

events = market_store.normalize_events(snapshot["payload"])
report = corporate_action_audit.audit(
    "0050.TW", events, source_status="cache",
    window_start="2024-10-23", window_end="2026-10-23",
)
```

`observed_events`接收market_store正規化清單；`None`表示沒有成功回應，空清單表示成功解析但未列事件。只核對該次查詢涵蓋範圍，不能跨不同快照拼湊。來源狀態支援available/live/cache/stale/unavailable/missing；失敗後舊快照stale不當成成功的缺項確認。查詢期間必須是呼叫端已知的來源涵蓋，不能憑不相關資料猜測。

| 狀態 | 意義 |
|---|---|
| matched | 本個案比率與交易日期錨點相符，未認證全部歷史 |
| missing_source_event | 成功來源且涵蓋個案日期，但未列該已查證個案 |
| conflict | 比率矛盾或日期語義待人工核對 |
| source_unavailable | 無成功觀測／更新失敗；不等於來源沒有事件 |
| coverage_unknown | 未提供明確涵蓋期間，不判缺項 |
| out_of_scope | 非已登錄個案或個案在查詢範圍外 |

所有輸出固定`backtest_eligible=false`、`adjustments_applied=false`、`complete_event_history=false`。預設證據以detached copy輸出，外部改寫回傳值不會污染登錄。`evidence_records=`只供明確注入已查證個案，不能以任意外部文字宣稱完整性。

## 本機真實快照實測

2026-10-23唯讀檢查0050兩年日線快照#32，來源取得時間2026-10-23T06:20:55.104083+00:00，區間2024-10-23至2026-10-23，網址契約包含`events=div%2Csplits`。回應列4個dividends、未列splits；結果為`missing_source_event`。這只證明該已保存回應缺少已知0050個案，沒有證明Yahoo所有端點皆缺漏，也沒有證明close/adjclose是否已正確處理分割。並未插入事件或自行乘除價格。

8項單元測試涵蓋比例等價／倒數不等價、6/11與6/18日期語義、臺北／UTC日期、失敗不等於空結果、超出範圍、缺涵蓋與不改輸入。

另查風險歷史診斷：當時0050一年日線快照#26的2026-10-22、10/23收盤為null，沒有重複日期或零收盤。前端保留缺收盤點、風險模組拒絕null，導致`invalid_date_price_or_duplicate_date`；不是已證實由分割引起。此為診斷記錄，不代表目前更新後快照仍相同。
