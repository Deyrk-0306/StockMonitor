# API / 資料慣例（StockMonitor）

## 資料源
- 主要：Yahoo Finance（經 tradingview-mcp-server）
- 備援：資料源失敗時使用最近一次 data.json 快取，並標示為「快取/舊資料」

## 資料格式
- 抓取結果統一寫入 `data.json`（即時快取）與 `dividend.json`（股利）
- JSON 結構：陣列或物件應有一致的 schema，前端依此渲染
- 欄位命名保持一致（symbol、price、rsi、macd、sma、bb 等）

## API server（scripts/api_server.py）
- 對外提供資料查詢端點
- 回傳 JSON；錯誤時回傳明確 error 欄位，不回空 200

## 資料標註
- 前端顯示資料來源與時間戳，讓使用者知道看的是即時還是快取
