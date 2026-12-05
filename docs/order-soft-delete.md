# SnowLand 訂單軟刪除

## 管理入口

平台管理者可在 Django [/admin/](/admin/) 選擇「封存狀態」，可查有效紀錄、含已刪除或僅已刪除。此路由在 `snowland/snowland/urls.py` 掛接 `admin.site.urls`。Django AdminSite 先要求使用者啟用且具 `is_staff`，封存篩選另要求 `is_superuser`。封存明細可讀，編輯和刪除入口關閉。既有訂單管理頁仍依 Django 權限供有效資料使用，新註冊的封存模型僅供平台管理者查看。

`/:clientCode/console/` 的總部管理員（`hq_admin`）由 `Control.TenantStaffMembership` 授權存取該租戶及其校區。Console 的列表、詳情、匯出及操作統一使用有效訂單，即使由平台管理者登入 Console 亦同。`/control/` 是舊管理介面，平台限定的部分路由另由 `Control/legacy_access.py` 守門。會員與教練的課程紀錄和相簿、管理者相簿、上課群組 QR、薪資簽名及車趟附件均需通過有效狀態及既有權限檢查。會員合併仍會搬移封存關聯，預覽的訂單清單只列有效訂單。保險預付帳本、車輛零用金和薪資／獎金母單隱藏封存關聯的明細。影響報酬單時，完整快照和簽名僅供平台管理查核。已儲存的餘額、月結快照與薪資／獎金總額維持原值，畫面標註「含已封存項目」。會員清單隱藏該租戶只有封存訂單的會員，有有效訂單即重新列出。登入和帳號狀態照常。

## Console 查詢與附件

下表以 \`/api/admin/{client_code}/\` 為管理 API 前綴。帳務與排課採租戶及角色原有的存取範圍。

| 畫面與 API | 可見範圍 |
| --- | --- |
| \`orders/\` 列表、搜尋、詳情、付款與差額、匯出，\`cancellations/\`，儀表板與對帳報表 | 以有效訂單、預約與付款為準，子表及彙總均套用有效條件。 |
| \`bookings/\`、教練課表與可用時段、\`coach/vehicles/lesson-resorts/\` | 有效堂次、預約及訂單才顯示與占用時段。 |
| \`insurance-records/\`、\`evaluations/\`、\`coach/evaluations/\`、\`notification-deliveries/\` | 同時檢查子列與訂單有效狀態。 |
| \`course-albums/{id}/\`、\`coach/course-albums/{id}/\`、會員相簿與私有檔案、QR 圖片 | 透過有效堂次／訂單查找，媒體刪除、上傳、標籤與直接連結使用相同範圍。 |
| \`payroll-statements/\`、\`coach/payroll/\`、\`staff-incentive-statements/\` | 列示有效明細。原始報酬單有封存明細時，文件與簽名僅供平台管理查核。 |
| \`insurance-ledger/\`、\`vehicle-petty-cash/\`、\`coach/vehicle-petty-cash/\`、零用金匯出和收據 | 隱藏以 FK 或保存的來源 ID 可辨認的封存明細。沖正依原始分錄判定。對帳仍用完整帳務數字。 |
| \`customers/\`、\`customers/merge/preview/\`、會員訂單與課前紀錄 | 會員目錄隱藏僅有封存單的帳號。合併預覽只列有效單，合併照常更新歷史歸屬。 |
| \`vehicles/\`、\`coach/vehicles/\`、\`staff-booking-links/\` | 用車附件沿用有效車趟範圍。員工訂課連結僅在對應訂單全已封存時隱藏。 |
| \`chat-support/\`、客戶聊天付款與建單重試 | 報表、會話與付款讀取排除封存訂單，已封存付款無法透過會話連結重送。 |
| \`/control/\` 訂單及教練課程查詢 | 訂單根查詢、搜尋關聯與預先載入的課程／付款都採有效條件。 |
| \`order-import/\` 預覽與結果重試 | 隨匯入待確認功能更新，封存單號與付款引用只在內部留痕。 |

## 批次指令

在 `snowland/` 執行。以下示例使用隔離環境及合成租戶。

```powershell
python manage.py soft_delete_tenant_orders --client-code archive-fixture --order-ids 101 102 --dry-run
python manage.py soft_delete_tenant_orders --client-code archive-fixture --order-ids 101 102 --apply --confirm-client-code archive-fixture --expected-plan-digest <digest> --actor-id <platform-user-id>
python manage.py soft_delete_tenant_orders --client-code archive-fixture --import-batch 31 --dry-run
python manage.py soft_delete_tenant_orders --client-code archive-fixture --restore --batch <uuid>
\`\`\`

1. **預覽**必須提供精確訂單 ID 或匯入批次。批次只展開成功新建的同租戶訂單。工具拒絕測試單、缺少匯入證據的單及已封存的單。預覽分開顯示待標的根單、差額／改單與付款筆數，並按 24 個模型列出已標、需保護、歸戶矛盾、在途筆數及計畫摘要。
2. **標記**使用原白名單、同一租戶代碼、摘要及啟用中的平台管理者 ID。指令持租戶鎖重新驗證。歸戶矛盾、在途付款或寄送中通知會擋下整批。存在白名單外有效預約的共班和校方預開班保留。薪資與獎金母單保留原值。車趟缺少直接訂單關聯，預覽列出範圍校區的可能共用資源並保留。
3. **還原**使用原封存批次 UUID，核對逐列歸戶、旗標、時間與操作人。還原前檢查教練撞期、替代單／款項衝突、薪資期間和業務唯一鍵。可加 \`--actor-id\` 留痕。

4. **營運結果**是資料可見性與帳務彙總更新。既有金流紀錄及附件持續保存。已驗證的晚到藍新回呼若指向封存單，回 409 並留下供核對的訂單識別，付款與點數維持原樣。薪資與獎金草稿刪除會封存明細並留批次，同一期間或月份須還原原單。已封存共班仍占用既有唯一時段。

## 重匯前核對補差額

在隔離資料庫上執行這個唯讀指令。省略 `--csv` 時只顯示訂單及輸出列數。`--csv` 會建立新檔，支援 `--order-ids` 或 `--import-batch` 選取即將封存或已封存的匯入單。

```powershell
python manage.py export_import_adjustments --client-code archive-fixture --order-ids 101 102 --csv adjustments.csv
```

CSV 每筆差額／改單一列。差額以 TWD 列示，實收以收款幣別列示，付款時間取自結清紀錄或入帳／確認資料。改單說明使用操作類型與狀態。其他付款會另列供人工核對用途，請先確認是否已記在改單。用 Excel 匯入時，將「來源訂單編號」設為文字以保留前導零。

封存批次包含訂單獨占的改單版本、差額事件與付款。重匯待確認區會重新檢查前身及其款項的封存狀態，逐筆核對後沿用原帳號及原收款。Lily 對照 CSV 和收款紀錄，在新單補登實際收到的差額。

## 重算與歷史資料

- 會員點數由人工覆核的 `previous_points`、期初基線及有效流水組成，紅利餘額保留正負值。第一次重算以原帳戶值與全列流水差額推回基線。新結帳、收付款或退款產生的點數流水在帳戶鎖下更新。
- 新結帳以每次結帳 UUID、折扣規則 ID 和套用的預約列記錄使用量。同一結帳對同一規則計一次，只要仍有有效預約即保留該次使用量。規則移除後仍保留結帳時的規則 ID。一般結帳、標記與還原使用共同重算方式。
- 舊折扣列只有文字和金額，無法重建原始購物車。保留各規則的舊使用基線，當租戶可辨識的舊折扣預約均封存時，從有效用量排除該基線。部分舊單保留的情形仍使用原基線，需由帳務確認後才能精確拆分。
- 批次提交後清除該租戶的課程快取。營運 Console 使用經有效條件計算的 API 回應，原有畫面上的舊付款或訂單連結會依 API 回到缺件／找不到的狀態。

## 資料庫變更

`booking/0043_order_soft_delete.py` 與 `Coach/0025_order_soft_delete.py` 對下列各表新增相同三欄。`is_deleted` 為有索引的布林值，舊列是 `False`。`deleted_at` 可為空。`deleted_by_id` 是可為空的使用者 FK，Django 外鍵刪除策略為 `SET_NULL`。表的既有業務唯一約束保留，**未改薪資／獎金唯一約束**。

| App | 模型 | 新增複合索引與欄位 |
|---|---|---|
| `booking` | `ReservationGroup` | `sl_group_client_live_date` (client, is_deleted, created_at) |
| `booking` | `SharedCourseClass` | `sl_class_client_live_date` (client, is_deleted, campus, date) |
| `booking` | `Reservation` | `sl_res_group_live_status` (group, is_deleted, status) |
| `booking` | `Booking` | `sl_booking_res_live_date` (reservation, is_deleted, date) |
| `booking` | `MemberDetail` | `sl_member_res_live_active` (reservation, is_deleted, is_active) |
| `booking` | `MemberCourseDocumentRevision` | `sl_document_member_live` (member, is_deleted) |
| `booking` | `ParticipantInvitation` | `sl_invite_member_live` (member, is_deleted) |
| `booking` | `Payment` | `sl_payment_group_live_status` (reservation_group, is_deleted, status)；`sl_payment_live_expiry` (is_deleted, status, expires_at) |
| `booking` | `CancellationRequest` | `sl_cancel_group_live_status` (group, is_deleted, status) |
| `booking` | `OrderRevision` | `sl_revision_group_live_ver` (group, is_deleted, version) |
| `booking` | `OrderAmendment` | `sl_amend_group_live_status` (group, is_deleted, status) |
| `booking` | `OrderAmendmentEvent` | `sl_event_amend_live` (amendment, is_deleted) |
| `booking` | `NotificationDelivery` | `sl_delivery_live_status_date` (is_deleted, status, scheduled_at) |
| `booking` | `OrderLoyalty` | `sl_order_loyalty_account_live` (account, is_deleted) |
| `booking` | `MemberLoyaltyEntry` | `sl_loyalty_account_live_date` (account, is_deleted, created_at) |
| `booking` | `CourseEvaluation` | `sl_eval_booking_live` (booking, is_deleted)；`sl_eval_member_live` (member, is_deleted) |
| `Coach` | `PayrollStatement` | `sl_payroll_campus_live_period` (campus, is_deleted, period_start) |
| `Coach` | `PayrollLine` | `sl_payline_stmt_live_type` (statement, is_deleted, line_type) |
| `Coach` | `StaffIncentiveStatement` | `sl_incentive_campus_live_month` (campus, is_deleted, month) |
| `Coach` | `StaffIncentiveLine` | `sl_incline_stmt_live_type` (statement, is_deleted, line_type)；`sl_incline_source_live` (source_line, is_deleted) |
| `Coach` | `VehicleTrip` | `sl_trip_campus_live_purpose` (campus, is_deleted, purpose, starts_at)；`sl_trip_vehicle_live_status` (vehicle, is_deleted, status, starts_at) |
| `Coach` | `VehicleExpense` | `sl_expense_trip_live` (trip, is_deleted) |
| `Coach` | `VehicleCharge` | `sl_charge_coach_live_month` (coach, is_deleted, first_month) |
| `Coach` | `VehicleDeduction` | `sl_deduct_stmt_live` (statement, is_deleted)；`sl_deduct_charge_live` (charge, is_deleted) |

| Migration | 變更 |
|---|---|
| `Coursekit/0021_order_usage_rollups.py` | `DiscountCode.legacy_used_count` 為可空的非負整數，保存可辨識的舊使用基線。 |
| `booking/0044_order_usage_rollups.py` | `MemberLoyaltyAccount.opening_points`、`opening_rewards` 為可空的有號大整數。新表 `OrderDiscountUsage` 保存 `id`、預約 FK `reservation_id`、數值 `rule_id` 和 UUID `checkout_key`，唯一鍵 `unique_reservation_discount_use` 為 (reservation_id, rule_id)，索引 `discount_use_checkout_idx` 為 (rule_id, checkout_key)。 |
| `booking/0045_tenant_order_archive_batch.py` | 新表 `TenantOrderArchiveBatch` 保存 UUID `id`、`client_id`、`actor_id`、`deleted_at`、`plan_digest`、`targets`、`restored_at`、`restored_by_id`。以交易內的 PK 清單界定單批還原範圍。 |

`snowland.test_settings` 以 SQLite 測試日常查詢與交易。檢查 migration 狀態時可在該設定中暫時啟用 migration graph 並執行 `makemigrations --check --dry-run`，完整套用實際 migration 則使用獨立的 MySQL 8.0。批次演練請使用合成資料。
