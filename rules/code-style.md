# 程式碼風格慣例（StockMonitor）

## Python（fetch_data.py / scripts/）
- 使用 anaconda3 python 執行
- 抓取邏輯集中於 fetch_data.py；API 於 scripts/api_server.py
- 錯誤處理：單一資料源失敗不可中止整個流程，寫入 log 並降級
- 用 `requests` 抓 Yahoo Finance，`tradingview_ta` 算技術指標

## HTML/CSS/JS（index.html）
- **零外部依賴**：不 import CDN、不載入外部框架
- 使用 Apple／系統字體堆疊；數字需要對齊時使用系統等寬字體
- Apple 風格：毛玻璃表面、明暗色模式、圓角卡片與克制的動畫
- 維持繁體中文、鍵盤操作、ARIA 狀態與至少 44px 的行動裝置觸控目標
- JS 資料綁定：讀取 data.json / dividend.json 後渲染，初始化安全（render-first, fetch-later）

## 提交慣例
- 每次變更更新 CHANGELOG.md（版本 + 變更摘要）
