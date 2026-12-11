# LINE 工程訊息中繼整合說明

LINE 群組中含「工程」的文字會觸發一筆 Cursor Automation POST。Worker 驗證 LINE 簽章後立即回 HTTP 200，儲存與轉發在背景執行。

## 儲存與設定

- KV 綁定 `CHAT_HISTORY` 以群組和台北日期索引文字與附件資訊，記錄寫入後保留 48 小時（172800 秒）。文字及其中的網址會原樣保存。
- 新寫入使用 `msgr:<清理後群組 ID>:<台北日期>:<15 位反向時間>:<清理後訊息 ID>`。反向時間是 `999999999999999 - Unix 毫秒時間戳`，左側補零到 15 位。KV 依字典序列舉，同一群組和台北日期會先讀到最新時間。
- 過渡期併讀同群組、同日的舊 `msg:`。同一 `messageId` 優先採用新 key，當前 POST 的記憶體資料優先於 KV。所有舊版寫入者停止寫入 `msg:` 後滿 48 小時，且沒有回滾至舊寫入方式，才可移除相容讀取。
- `wrangler.toml` 將私有 R2 bucket `snowland-line-relay-media` 綁定為 `MEDIA_BUCKET`。部署前確認整個 bucket 的物件自建立起 2 天到期，並維持 `r2.dev` 與自訂公開網域停用。單檔大小由 `MEDIA_MAX_BYTES` 設定，預設 52428800 位元組（50 MiB）。
- `LINE_CHANNEL_SECRET` 驗證 LINE webhook，`RELAY_SIGNING_SECRET` 簽署轉發內容與下載網址。啟用媒體暫存時，另以 `LINE_CHANNEL_ACCESS_TOKEN` 下載 LINE 媒體。LINE secrets 由小陌本人在互動提示中輸入。 [Worker 設定與測試步驟](../tools/line-engineering-relay/README.md)

## 轉發格式

JSON 頂層依以下順序序列化。接收端若只能取得 body 前綴，會先讀到觸發文字及最新對話。可取得的完整項目仍取決於接收端保留的位元組數。

1. `summary` 第一行是摘要，列出 `recent` 和 `context` 中較舊訊息的實際筆數。有截斷原因時一併列出。第二行起是[當日訊息索引](#當日訊息索引)。
2. 觸發欄位 `source`（固定為 `line`）、選填 `replyLine`（觸發是回覆訊息時才有）、`text`（完整原文）、`timestamp`（UTC ISO 8601）、`timestampMs`（LINE 原始毫秒時間）、`messageId`、`webhookEventId`、`userId` 及選填 `senderName`。LINE 未提供 `userId` 時，該欄位為 `null`。
3. `recent` 依時間由新到舊，最多 10 則。只選 `timestampMs` 早於觸發的同群組同日訊息。同毫秒的觸發與歷史訊息無法從時間判定先後，因此不納入。`recentCount` 緊接其後，為實際筆數。
4. `truncated`、選填 `truncatedReasons`、`contextCount`、`groupId`、`taipeiDate`、`contextStart`。後兩個日期欄位由觸發訊息決定，例如 `2026-11-25` 和 `2026-11-25T00:00:00+08:00`。
5. `context` 是最後一個欄位。第一則是觸發訊息（`isTrigger: true`，原文完整），之後只有未列入 `recent` 的較舊訊息，依時間由新到舊。其他項目的 `isTrigger` 都是 `false`。

舊版的 `context` 把所有訊息由舊到新排列，接收端截取 JSON 前綴時，晚間訊息可能落在被截掉的尾端。新版把最新訊息提早放進 `recent`，把剩餘項目放在 `context` 尾端，讓較舊訊息優先被截掉。接收端若要重建完整對話，讀取 `context[0]`、`recent`、`context.slice(1)`。`contextCount` 仍是這次送出的訊息總數，等於 `recentCount + context.length`，觸發訊息只計一次。

| 項目 | 欄位 |
| --- | --- |
| 共用 | `messageId`、`webhookEventId`、`userId`、`timestamp`、`timestampMs`、新增的 `taipeiTime`（Asia/Taipei，`YYYY-MM-DD HH:mm:ss`）、`type`、`isTrigger` |
| 文字 | `text` 保留原文前綴。`recent` 單則安全上限 2000 Unicode code points，較舊 `context` 單則上限 200。切點往前移到完整字素叢集邊界，保留完整的 emoji 和 ZWJ 序列。實際縮短時加 `textTruncated: true`。`recent` 的附件項目以 `text: null` 表示無文字。 |
| 顯示名稱 | `senderName` 為選填，僅用於 `recent`、觸發頂層及 `context[0]`。較舊訊息的名稱只出現在 `summary` 的索引。 |
| 回覆 | LINE 回覆（引用）訊息才有。`quotedMessageId` 是被引用訊息的 ID（`quoteToken` 只存在 KV，不轉發）。`replyLine` 是「發話者 回覆 被引用者：被引用文字」，被引用文字壓成一行並取前 30 個字素叢集，超過時加「…」。圖片、影片、檔案分別顯示 `[圖片]`、`[影片]`、`[檔案]`。觸發與 `recent` 的名稱查不到時顯示「未知成員」，較舊 `context` 則省略查不到的名稱。被引用訊息不在本次讀到的同群組同日歷史中時為「回覆（原訊息未存）」。觸發的 `replyLine` 也放在頂層 `text` 之前，並計入轉發大小上限。 |
| 附件 | 若有檔名則提供 `fileName`。`media` 提供 `type`、`contentType`、`size`（位元組）、`duration`（沿用 LINE 毫秒值）及 `status`。成功儲存且 `MEDIA_BUCKET` 仍綁定時，保留完整 `downloadUrl`。取不到 bucket 時省略連結，附件為 `skipped_no_bucket`（另依現有流程標示缺少 LINE 存取憑證的情形）。 |

同批、同群組同日的訊息與 KV 讀取結果依 `messageId` 去重。Worker 使用既有 `readHistory()`，預設最多保留 50 則非觸發項目。可設定正安全整數 `RELAY_HISTORY_LIMIT`，無效時採預設。兩種 key 各最多掃 20 頁、每頁最多 100 個 key。新 key 讀滿上限即停止列舉。舊 key 依舊到新掃描，保留已成功取得的資料。

`truncated: true` 時附上 `truncatedReasons`。多個原因可依序並存。未達以下條件時，`truncated` 為 `false`，省略 `truncatedReasons`。單則文字縮短由 `textTruncated` 表示。

1. `read_interrupted` 表示任一歷史 prefix 的 KV 讀取發生例外、分頁中斷、達 20 頁後仍有下一頁，或[共用額度](#顯示名稱快取)不足而停止讀取。
2. `history_limit` 表示非觸發候選項目達歷史筆數上限，剛好達上限時也回傳。
3. `payload_limit` 表示序列化後的 UTF-8 JSON 超過傳送預算。預設 24 KiB（24576 bytes），可用正安全整數 `RELAY_MAX_PAYLOAD_BYTES` 覆寫，無效值回預設，大於 512 KiB 的值以 512 KiB 計。Worker 從 `context` 尾端整則淘汰最舊項目，更新 `summary` 第一行和 `contextCount`。索引計入預算，且不因預算淘汰或縮短。剩下的觸發、完整 `recent` 與索引若仍超過預算，在 512 KiB 內照送並記一則固定警告。若精簡後仍超過 512 KiB（524288 bytes）硬上限，記固定警告並跳過該筆轉發。

媒體 `status` 可為 `stored`、`skipped_missing_token`、`skipped_no_bucket`、`skipped_too_large`、`download_failed` 或 `storage_failed`。大小或內容類型尚未知時以 `null` 表示。

### 當日訊息索引

接收端只保留 body 前段時，仍能從索引看到這次有哪些訊息。索引放在 `summary` 字串第二行起，由舊到新，每則一行，以 `\n` 分隔：

```text
觸發前最新 3 則見 recent；較舊 0 則在 context；歷史最多取 50 則
15:40 樣本甲 合成需求說明，超過二十字的部分會以刪節號…
15:41 樣本甲 [圖]
15:50 #9f3a [檔]
★15:59 樣本乙 工程請看上面
```

- 第一行固定寫出本次的歷史筆數上限（`歷史最多取 N 則`，依 `RELAY_HISTORY_LIMIT`），有截斷原因時接在後面。
- 索引範圍是觸發訊息，加上本次選入 `recent` 和 `context` 的全部非觸發訊息，包括之後因 `payload_limit` 從 `context` 淘汰的項目。受歷史筆數上限排除、讀取中斷未取得、時間不早於觸發的訊息，以及貼圖等未儲存的類型不在索引內。
- 每行格式是 `HH:MM 發送者 文字`，時間為台北時間。文字訊息不寫類型，直接接內容前 20 個 Unicode code points。附件只寫 `[圖]`、`[影]`、`[檔]`，檔名只在 `recent`／`context` 的 `fileName`。
- 縮短時加 `…`，切點在字素邊界。換行、控制字元與連續空白換成一個空白。半形雙引號換成 `”`、反斜線換成 `＼`，避免 JSON 跳脫讓 body 前段變長。觸發訊息那行以 `★` 開頭。
- 發送者是顯示名稱（最多 6 code points，中英文相同，不加 `…`）。查不到時是 `#` 加 userId 末 4 碼，沒有 userId 時是 `未知`。

#### 長度預算

接收端約只保留 body 開頭 1,000 字元，因此兩個上限都套用在**整個 `summary` 字串**（第一行、換行與索引），兩者都要符合。JSON 的欄位名、引號與換行跳脫另計，29 行時 body 開頭到 `summary` 結束引號比 `summary` 多約 40 字元。

| 設定 | 單位 | 預設 | 最小值 | 最大值 |
| --- | --- | --- | --- | --- |
| `RELAY_SUMMARY_MAX_CHARS` | JavaScript 字串長度（UTF-16 code units） | 900 | 200 | 8192 |
| `RELAY_SUMMARY_MAX_BYTES` | UTF-8 bytes | 1800 | 400 | 8192 |

- 字元上限以 `summary.length` 計，多數 emoji 一個算 2 以上。每行的 20／10 字與名稱的 6 字仍以 code points 計。
- 值須為正安全整數，無效值回預設。低於最小值以最小值計，高於最大值以最大值計。最小值容得下第一行、省略提示與觸發行。
- 接收端實際用什麼單位截斷尚未確認。若按 bytes 在約 1,000 處截斷，預設值下長中文索引的尾端（含觸發行）會被切掉。部署後確認看得到 `★` 行，再決定是否用環境變數調低。
- 舊名稱 `RELAY_INDEX_MAX_BYTES` 未曾部署，Worker 不再讀取。
- 超過時逐行縮短，每縮一行就重新檢查，符合預算即停：
  1. 從最舊的行開始，把內容從 20 縮到 10 code points。加 `…` 後字元數或 bytes 沒有變少時（例如 11 到 13 字的英數），這一行直接切到 10 字、不加 `…`。
  2. 全部縮到 10 仍超過，再從最舊的行開始拿掉內容。
  3. 全部沒有內容仍超過，才從最舊省略，並在索引最前面寫 `（另有 N 則更早）`。
- 觸發行排在最後，每一輪都最後才縮。
- 中文每字 3 bytes，句子長時先碰到 bytes 上限。29 則（5 張圖、24 則超過 20 字的中文、6 字內名稱）在預設值下，每則至少 10 字。保留 20 字的行數隨名稱長度而變：3 字中文名樣本是最新 11 則（含觸發），6 字中文名只剩最新 3 則。
- 計算索引可用長度時，一律預留 `payload_limit` 原因的字數，讓索引不因 payload 淘汰而改變。
- 省略提示指向的較舊訊息，若同時超過 payload 預算，也可能已從 `context` 淘汰（此時 `truncatedReasons` 有 `payload_limit`）。

### 顯示名稱快取

同一個 webhook 依「群組＋使用者」去重，同一人跨台北日期只查一次，同群組同日的全部觸發共用結果。對話歷史仍按群組與台北日期分開。每個分區的查詢順序是觸發者、觸發引用的訊息作者、再由新到舊，整個 webhook 同時最多 4 人。先讀同群組、同使用者在 `CHAT_HISTORY` 的 `profile:<清理後群組 ID>:<清理後使用者 ID>`。快取未命中時，使用 Worker 已配置的 LINE 存取憑證呼叫唯讀的群組成員個人檔案 GET。只取 `displayName`，成功時以文字寫回快取，TTL 為 86400 秒（24 小時）。[LINE 群組成員個人檔案 API](https://developers.line.biz/en/reference/messaging-api/#get-group-member-profile)

名稱查詢與媒體下載、R2 寫入、KV 讀寫、轉發 POST 共用每個 webhook 50 次的額度。這 50 次是 Worker 為選用讀取（名稱查詢、超出預留的歷史分頁）採用的保守預算，並非 Cloudflare 的平台上限。高量或多分區的批次可能因固定預留而提早降級，略過歷史讀取並標示 `read_interrupted`；必要呼叫仍會執行。查名之前，Worker 先為每個分區預留 6 次歷史讀取（新 key 兩頁、舊 key 一頁，各含列舉與批次讀取）與每筆轉發 POST，剩下的才給名稱查詢：快取命中用 1 次，未命中用 3 次（讀、LINE GET、寫）。額度用完的人以短代號顯示，之後的 webhook 會逐步補進快取。超出預留的歷史分頁在額度足夠時才讀，不占用轉發 POST 與後面分區的預留；放棄時保留已讀到的資料，並標示 `read_interrupted`。媒體下載、R2 寫入、歷史寫入與轉發 POST 照常執行，不受額度限制。

分區依事件順序逐一處理：讀歷史、查名、轉發。已就緒的觸發先送出，不等後面分區的歷史讀取。

整個 webhook 的查詢連同快取讀寫共用一個取消訊號與一個約 2 秒的期限，從第一批查詢開始計時。到期後取消進行中的 LINE GET，也不再發出新的快取讀取或 LINE 請求。後面分區的歷史讀取或前面的轉發較慢時，期限可能先到，之後只沿用期限內查到的名稱。期限後才完成的查詢或快取寫入結果不採用，同一 webhook、同一群組內，同一人的顯示一致。LINE 或 KV 失敗、逾時、缺少憑證或查無名稱時，省略對應的 `senderName` 並繼續轉發。

## 驗簽與私有下載

接收端從 `X-Relay-Signature` 的 `t=<Unix 秒>,v1=<小寫十六進位>` 取出時間與摘要。以 `RELAY_SIGNING_SECRET` 對 `t`、一個句點與原始 HTTP body 位元組的串接值計算 HMAC-SHA256，再用固定時間比較核對 `v1`。

下載網址的格式為 `GET /media/<編碼後的物件鍵>?exp=<Unix 秒>&sig=<簽章>`。簽章涵蓋 `media`、解碼後的物件鍵與 `exp`，三者以換行字元相隔。Worker 驗證簽章與有效期後從私有 R2 回傳附件，回應設有 `Cache-Control: private, no-store`。網址有效時間由 `MEDIA_URL_TTL_SECONDS` 設定，預設 3600 秒。接收端可在有效期內直接下載。
