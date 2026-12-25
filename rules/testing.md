# 測試慣例（StockMonitor）

## 資料正確性驗證
- `fetch_data.py` 抓完後，檢查 data.json / dividend.json 是否含預期的 symbol 與欄位
- 技術指標（RSI/MACD/SMA/BB）數值合理性抽驗

## 前端驗證
- 開啟 index.html，確認讀到最新 JSON、數字有渲染、無 console 錯誤
- 用 dqe 流程（模擬使用者操作）驗證看板互動

## 驗收標準
- 抓取 + 渲染 + 顯示三關都過才算完成一次更新
- 變更後跑一次完整流程確認沒回歸
