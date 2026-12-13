# 租戶寄件信箱設定

「設定 → 寄件信箱設定」管理該租戶所有校區共用的寄件者。適用於會員密碼重設、訂單及付款通知、改單、保險提醒、行政通知、背景出站信、課程群組 QR 與聯絡表單通知。訂單行政收件人及聯絡表單通知收件人仍由各自的頁面管理。

## 上線前兩步確認

先由發布人員將兩支 migration 列進同一份部署計畫，向小陌說明影響、執行順序與回退方法。小陌明確同意後，才在核准的環境執行。

1. 備份並核對待套用的 `Client.0020_clientoutboundemailsettings`，再依發布手冊套用。此 migration 接在 `Client.0019_frontend_deployment_cli_request_id`，只建立 `Client_clientoutboundemailsettings`，每個 Client 最多一列。新表的外鍵在建表時指向既有 Client，可能等待 metadata lock。既有表和資料維持原狀，舊版可與新表共存。若回退應用程式，先保留新表與憑證。反向 migration 會刪除新表及其中的設定，須另經小陌核准。
2. 接著套用 `Client.0021_tenant_smtp_password`。它只變更上述寄件設定表，加入 FF 同款的 SMTP 密碼欄位，並刪除舊的密文欄位。曾試用 0020 的環境保留寄件者及 SMTP 欄位，寄件停用，需重填密碼、測試並啟用。從 Release 4 升級時，0020 剛建立的新表是空表。

租戶直接在後台填寄件資料和應用程式密碼即可使用。SMTP 密碼比照 FF 以明文存在資料庫欄位，資料庫及備份的讀取權限也涵蓋該密碼。GET 只以 `password_set` 表示密碼是否已設定。測試成功後先記下驗證結果，儲存時才更新實際寄件密碼。

回退到 Release 4 應用程式版本可保留新表。若需單獨反向套用 0021，會移除新密碼欄位並停用寄件，舊密文無法從 migration 恢復。需要保留憑證時依發布計畫使用核准的備份。

發布後請小陌到「設定 → 員工與權限 → 職位設定」，對 Lily 的全校區總部管理員職位手動勾選「寄件信箱設定」並儲存。既有職位維持原授權。只有具本租戶全校區總部角色及明確 `email_settings` 授權的人可查看、修改與測試。

從套用此版本到 Lily 完成測試並儲存啟用設定，缺少寄件設定期間到期的背景 Email 會被標為 `failed`（`settings_missing`），啟用後不會自動重寄。若正式環境目前依賴全站 `EMAIL_*` 寄信，出站信會停到租戶寄件設定啟用。發布計畫請安排 Lily 在套用後立即操作，並確認這段期間的失敗紀錄。

## Lily 操作步驟

1. 確認要使用的 Google Workspace 信箱可登入、收信和回信。開啟兩步驟驗證並建立專供 SnowLand 的 16 碼應用程式密碼。請把密碼直接貼入後台遮罩欄，避免貼到聊天或工單。[Google 應用程式密碼](https://support.google.com/accounts/answer/185833)
2. 小陌開好職位權限後，重新登入後台並打開「設定 → 寄件信箱設定」。寄件地址填登入信箱或 Workspace 已授權的別名。SMTP 帳號填完整登入信箱，主機填 `smtp.gmail.com`，加密方式用 STARTTLS、連接埠 587（預設），亦可選 SSL、連接埠 465。[Google SMTP 設定](https://knowledge.workspace.google.com/admin/gmail/send-email-from-a-printer-scanner-or-app)
3. 確認畫面上的測試收件對象就是寄件信箱，按「測試寄送」。看到「SMTP 已接受，請查收」後，到收件匣查信並核對 From。測試使用當前輸入，只有儲存才會套用。每分鐘每位操作者在同一租戶最多測試兩次，每租戶合計最多五次。
4. 打開「啟用租戶寄件」並按「儲存設定」。修改欄位或憑證後要重新測試才能使用。密碼欄留白沿用原密碼，變更 SMTP 主機、連接埠、加密方式或帳號時須重填。清除密碼後寄件立即停用。正式驗收時以核准的測試會員確認收到密碼重設信。

## 寄送狀態及 Workspace 限制

- 正式寄信只從所屬租戶已啟用的設定寄出。舊的 `/accounts/` 帳號信沒有租戶路徑，只在啟用中的租戶合計恰好有一筆已啟用寄件設定時使用該設定。符合條件的設定為零筆或多筆時，系統記錄 `legacy_account_email`／`tenant_missing`、不連線，並維持相同的受理回覆。租戶歸屬缺失、未設定、停用或設定不完整時，出站在連線前失敗。全站 `EMAIL_*` 或 localhost SMTP 沒有備援用途。明確選用 Django 的 console、locmem、filebased、dummy backend 時，普通出站走該 backend，舊帳號信可在沒有寄件設定時本機寄送。設定頁的測試寄送直接驗證候選 SMTP。
- 訂單、付款、到期取消、排課及聯絡留言的業務結果與 SMTP 寄送分開。寄送失敗會留下安全原因及原本的失敗狀態，密碼重設維持一般受理回覆。SMTP 已接受只代表伺服器接手，實際投遞請核對收件匣。
- 付費 Workspace 帳號一般限滾動 24 小時約 2,000 封，試用帳號通常 500 封。手動寄信、別名共用同一使用者配額，另有收件人及短時間流量限制。[Google Workspace 寄信上限](https://knowledge.workspace.google.com/admin/gmail/gmail-sending-limits-in-google-workspace)
- 如果 Workspace 政策限制應用程式密碼，由 Workspace 管理員評估 SMTP relay 或 OAuth，再另訂 SnowLand 的設定與驗證。第一版的允許主機僅 `smtp.gmail.com`。[Google SMTP relay](https://knowledge.workspace.google.com/admin/gmail/advanced/route-outgoing-smtp-relay-messages-through-google)

## 忘記密碼信文字與副本收件信箱

「設定 → 寄件信箱設定」同頁另有兩張卡片，權限同樣是 `email_settings`，資料存在 `ClientEmailPolicy`（沒有這一列＝全部預設）。

- 忘記密碼信文字：可改標題、開頭、按鈕、連結備用說明、有效期限說明（必須保留 `{validity}`）、結尾提醒。變數只有 `{brand}`、`{validity}`。不可含網址、換行、`<`、`>`。空白＝預設，儲存值異常時寄信會靜默退回預設。問候語、品牌標題列、重設連結與版面由程式控制。預覽只回傳 HTML，不寄信。忘記密碼信永遠不寄副本。
- 副本收件信箱：最多 3 個，以密件副本（BCC）寄出，只套用「訂單成立」「付款完成」「改單／補款／退款回執」，各自可取消勾選。排除與收件人相同的地址，實際副本記在發送紀錄 `payload.bcc`。手動寄信、客人自寄付款連結、課前提醒等不寄副本。副本內容可能含付款連結，只填可信任的信箱。
- 訂單管理通知信箱（設定 → 收款帳戶與幣別）最多可填 3 個信箱，以逗號分隔存在原欄位；舊的單一信箱照常可用。
