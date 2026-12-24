# SnowLand 官網 GTM-53Z559DD

## 開啟方式（預設關閉，兩道開關都要成立）

1. **後端先部署**含本功能的版本（`site-content` 的 `gtm_preview=unique-v1` 唯一性讀取）。
2. **後台**「網站追蹤設定」要有唯一一筆公開中的 SnowLand 設定，且**不勾**「啟用公開頁面與導覽按鈕追蹤」。
3. **建置指令**明確指定容器（`.env` 檔案無法開啟）：

```powershell
$env:SNOWLAND_GTM_CONTAINER='GTM-53Z559DD'; npm run build
```

一般的 `npm run build` 完全不載入。

## 退回

- 免重建：把該筆追蹤設定改為不公開。之後新開或重新整理的頁面不載入。已開著的頁面要重新整理。
- 整版：清掉環境變數（`Remove-Item Env:SNOWLAND_GTM_CONTAINER`）後重建，依 [SnowLand 資料夾發布](frontend-folder-publishing.md) 發布或復原前一版。無資料結構變更。

## 載入條件

全部成立才載入，每份頁面文件最多一次：

- 訪客對 Google 分析與 Meta 行銷**兩者都同意**。容器內的 Meta 標籤不讀取訪客同意，所以只同意一項也不能載入。
- 網址完全等於 `https://snowland.tw/snowland/`（根網址轉址到此也算）。帶 query 或 hash（含 utm、gclid、fbclid）不載入。
- 這份頁面文件沒有顯示過其他路徑；referrer 不含 query、hash 或本站非公開頁。
- 沒有 GPC／DNT 訊號，頁面上沒有其他追蹤 SDK。

同意紀錄獨立存放（`snowland:tracking-gtm:/snowland`），保留 90 天，綁定目前的追蹤設定版本。

## 與既有 GA4／Meta 設定

既有設定「啟用」時以它為準，**不載入容器**，避免重複上報。既有的同意流程不變。

## 載入之後

- 點往任何其他頁面都改成整頁前往，新頁面沒有容器。
- 撤回、跨分頁撤回、隱私訊號、設定改變或讀取失敗：設定 Google 的停用旗標、送出 consent denied、呼叫 `fbq('consent','revoke')`，並顯示「重新整理」提示。同一文件不會再次載入。不自動重新整理。
- 返回快取還原時只重讀本機偏好：同意仍有效就沿用原本那一份，否則停用並提示。
- 切換語系、重讀設定不重複載入。

## 限制

- **已載入的程式無法卸載**。停用旗標與 consent 訊號不保證容器內自訂標籤停止，只有重新整理能完全移除。已送出的資料不會刪除。
- 容器程式在首頁有完整頁面權限（DOM、cookie、localStorage）。網站端無法限制容器內容，容器發布權限需另行管控。
- 同一文件內的 hash 變更或上一頁只能停用並提示，不能移除程式。
- 廣告流量的網址通常帶追蹤參數，目前不會載入。
- 隱私設定按鈕只出現在首頁。
- 設定讀取回應的時間早於本機請求開始時間時視為過期（訪客時鐘偏快會發生），追蹤保持關閉。開啟建置下，這也影響既有 GA4／Meta 路徑。
- 開啟建置下，`site.tracking` 有兩筆以上公開資料時全部追蹤關閉。
- 自動測試使用假 DOM 與攔截的 script，沒有連到 Google 或 Meta，也沒有真實瀏覽器驗收。

## 隔離預覽模式

`npm run build -- --mode snowland-gtm-preview` 產生測試用產物：只需 Google 同意，在 `sandbox="allow-scripts"` 的 opaque iframe 執行合成程式，沒有外部網址。不可當正式發布產物。此模式下正式載入一律關閉。

## 測試

在 `snowland-frontend` 執行 `npm test`（`test-snowland-gtm-live.cjs`、`-preview.cjs`、`-lifecycle.cjs`）。後端：`API.tests_site_tracking`。
