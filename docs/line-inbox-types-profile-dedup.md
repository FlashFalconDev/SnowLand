# LINE 一對一收件匣：類型提示、顯示名稱／頭像、訊息去重

範圍：`/{clientCode}/console/social/inbox`（`chat_support` 權限）與 LINE webhook。

## 行為

- **圖片／貼圖／影片**：存成一則客人訊息，`content=""`、`metadata.line_message_type` 為 `image`／`sticker`／`video`，加上原本就有的 LINE 訊息 ID、事件 ID、時間戳。不下載媒體，也不保存任何內容網址（`contentProvider`、貼圖編號都不收）。不呼叫 AI、不送 loading、不回覆 LINE。其他類型（audio、file、location…）與非 `user` 來源維持原本「ACK 但不入庫」。AI 歷史組裝會略過空內容訊息。
- **顯示名稱／頭像**：新表 `chatbooking_lineuserprofile`，唯一鍵 `(client, line_channel_id, external_user_id)`。**webhook 完全不查 LINE profile**（不影響收訊 ACK，也不會因 LINE 慢或失敗而延遲）。只有後台按「更新 LINE 資料」才讀一次 LINE `GET /v2/bot/profile/{userId}`（`POST chat-support/{id}/refresh-profile/`，同 `chat_support` 權限、同租戶、同已驗證頻道檢查；3 秒上限、不跟轉址、不自動重試）。失敗時保留上一次成功的資料。沒按過就顯示預設圖與使用者代號。
  名稱去除控制字元並限 100 字；頭像只收 `https://*.line-scdn.net/…` 純網址。輸出時再驗一次，前端也再驗，頭像載入失敗就退回預設圖。不按顯示名稱併會話、不關聯會員／訂單。
- **去重**：先在同一個交易、同一把租戶鎖內，用（租戶、LINE 官方帳號、來訊人、LINE 訊息 ID）找已入庫訊息；找到且屬於另一個 webhook 事件就直接回 `duplicate`，不建 session、不跑 AI、不回覆。入庫與 session 建立在同一交易，失敗會一起回滾（不留多餘 session）。同事件重送、失敗後重試原事件仍照舊處理。

## 資料與相容性

- 只有一個新表（migration `0005_lineuserprofile`），沒有改既有欄位或索引。
- 訊息去重沿用 `external_message_key` 的唯一性：優先寫舊格式 `{client}:line:{id}`（舊版與新版互相認得）；只有該舊 key 已屬於「另一個官方帳號或另一位來訊人」時，才改寫範圍 key `{client}:line:s:{sha256(channel,user,id)}`。舊資料不需回填。

## 回退

1. 先回退程式：舊程式忽略新表，不受影響；`line_message_type` 只在 `metadata`，舊後台會把這類訊息顯示成空白氣泡（內容為空），不會報錯。
2. 新表可以保留；要移除用 `migrate chatbooking 0004`（刪除 `chatbooking_lineuserprofile`，已存的名稱／頭像快取會消失，之後可由後台重新查）。
3. 限制：
   - 部署新版後才寫入的「合法跨來源相同 LINE 訊息 ID」（範圍 key 那幾筆）屬於合法資料，回退後舊版仍可讀，但舊版的單一 key 去重邏輯對這類訊息不會認得，同一則訊息被重送時舊版可能重複處理。
   - 圖片／貼圖／影片訊息回退後會留在資料庫，舊版後台以空白訊息顯示；舊版也不會再為新的這三類事件入庫。
   - 滾動部署期間，舊 pod 只認舊格式 key，若同一則訊息先被新 pod 以範圍 key 存入、再被舊 pod 收到重送，舊 pod 可能多存一筆（只發生在上述跨來源相同 ID 的少見情形）。
4. 沒有資料回填或破壞性遷移，不需要在正式庫做額外步驟。

## 驗證範圍與限制

- 後端：`chatbooking.tests_line_inbox`（Django 測試，LINE 全部 mock）。
- 並行（MySQL）：`MySQLConcurrencyTests`（`connection.vendor == "mysql"` 時執行，`backend-mysql` CI 也會跑）。首位進入租戶鎖的 worker 在去重檢查後暫停，主執行緒輪詢 `information_schema.innodb_trx` 直到其餘 worker 都處於 `LOCK WAIT`（斷言觀測到，不是假設），才放行。涵蓋：同訊息 ID、三個不同事件 ID → 1 筆訊息／1 個 session／AI 1 次／reply 1 次；跨來訊人或跨官方帳號相同訊息 ID → 兩筆都入庫、各自 session。任何 worker 例外即失敗，**不重送、不重試**。
- 並行（SQLite，僅輔助）：`FileDbConcurrencyTests` 需 `SNOWLAND_FILE_DB_CONCURRENCY=1` 與檔案式 SQLite，SQLite 單一寫入者，輸家會被拒絕再重送，**不算同時成功**，預設略過。
- 預設 `snowland.test_settings` 對 `chatbooking` 不跑 migration；migration 以 `makemigrations --check` 和 `sqlmigrate` 檢查。
