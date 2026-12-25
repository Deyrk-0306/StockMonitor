# TradingView 選用嵌入圖表

2026-10-28，依使用者選擇「加入選用嵌入圖表」實作。它是顯示用Widget，不是TradingView行情取數API，不改選股、指標計算、原生K線、持股、帳本或AI資料來源。

直達入口：`http://127.0.0.1:8732/?view=analysis#tradingview`，只展開操作區，仍須核對代號及勾選後才外連。

## 使用

個股研究輸入公開代號，展開「TradingView圖表 · 選用外部連線」。台股`.TW`對應`TWSE:`、`.TWO`對應`TPEX:`；美股需明確選NASDAQ／NYSE／AMEX，不自動猜市場。美股單字母類股尾碼`-B`對應`.B`，仍需人工確認市場／代號。不對應指數、期貨或任意網址。

先核對畫面代號，勾選同意再按載入；預設、開啟收合區、輸入代號皆不連外。換股／換市場、離開個股頁、收合或按移除會卸載iframe並取消同意；再載入需重新確認。載入時使用系統明暗色模式與繁體中文設定。傳入allow_symbol_change=false要求停用一般商品切換，但第三方錯誤視窗或內部功能不由本站控制；若在外部圖表內自行操作，不回寫本機，研究對象仍以父頁代號為準。

本機Yahoo行情失敗不會妨礙選用圖表區；TradingView失敗／授權不支援時仍可使用原生K線或明列的原站連結。iframe的load事件只代表外部文件載入，不是行情可用、即時或正確的證明，父頁不讀取第三方價格或擷取內部錯誤文字。

## 實際涵蓋與限制

2026-10-28實測AAPL（NASDAQ）與家登3680（TPEX）可見K線／成交量；TWSE:2330顯示「此商品僅在TradingView上可用」。因此不是全台股嵌入可用承諾，上市股票可能需原站查看；不繞過授權或用錯交易所假裝載入。TPEX官方Widget市場列表列為延遲資料；美股測試圖表也可能由Cboe等替代行情顯示，須依圖表標示，不宣稱即時交易所原始報價。

不登入使用者帳號、同步私人畫線／Pine腳本、搬移TradingView watchlist、保存帳號Cookie或串券商。圖表內可用項目取決於Widget與授權，不代表取得完整TradingView付費網站功能。

## 隔離與隱私

依官方嵌入腳本所產生的iframe介面直接載入`https://www.tradingview-widget.com/embed-widget/advanced-chart/`；不把外部腳本注入本站父頁，不使用可繼承父頁來源的srcdoc。此為使用者明確同意的選用外部iframe，原生頁面仍無CDN／框架依賴。

iframe具不同來源、sandbox、no-referrer，設定僅包含代號、語系、主題、時區與圖表顯示選項。不附目前頁面網址、數量、成本、現金、備註、研究內容或聊天。TradingView仍可收到IP、瀏覽器／平台資訊、其網域Cookie及自行載入的第三方資源；不能把「不傳持股內容」理解為完全匿名或零第三方追蹤。移除iframe會中止本頁嵌入內容，不能撤銷先前已送出的外部請求。

不同來源阻擋iframe讀取父頁DOM；程式不註冊讀取行情或執行指令的postMessage介面，不把Widget變成後端資料源。原站外連使用noopener／noreferrer。圖表保留TradingView品牌與提示，父頁不代送訂單。

## 既有套件不是同一件事

本機已安裝`tradingview_mcp`與`tradingview_ta`。fetch_data.py目前從`tradingview_mcp.core.services.yahoo_finance_service`取報價，實際是Yahoo服務；`tradingview_ta`是選用第三方技術指標接線，現有adapter略過台股。不能把套件名稱當成官方TradingView即時資料API或本輪已全面接上台股指標。

## 驗證

瀏覽器案例覆蓋320／390／1440px：零預先外連、逐次同意、台股對應／美股明確市場、輸入驗證、明暗主題、no-referrer、跨來源父頁阻擋、換股／分頁卸載、無私人持股寫入／JS錯誤／橫向溢出。Mock只測本站接線，不把Mock算真實行情。

另以tests/live_tradingview_smoke.js連線公開AAPL／3680.TWO／2330.TW，等待畫面穩定並人工看截圖；父頁存取被擋、卸載成功，不登入、不下單、不更新私人持股。證據test-results/tradingview/，canvas存在只代表圖表容器，是否有資料以各檔截圖觀察記錄為準。腳本只允許這三個公開測試代號；STOCKMONITOR_TV_TEST_SYMBOL選擇其中之一。

官方依據（2026-10-28核對）：

- [Widget資料與API限制](https://www.tradingview.com/widget-docs/faq/data/)
- [Widget整合教學](https://www.tradingview.com/widget-docs/tutorials/iframe/build-page/widget-integration/)
- [亞太可用市場與延遲狀態](https://www.tradingview.com/widget-docs/markets/asia-pacific/)
- [Advanced Charts需自備資料源](https://www.tradingview.com/charting-library-docs/latest/connecting_data/datafeed-api/)
