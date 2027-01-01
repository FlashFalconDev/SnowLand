# main 與 bot 的遷移對照

兩個分支保留各自的 Django migration graph。功能移植時，以目標分支現有的葉節點接續。相同欄位、資料表及資料轉換已在目標分支有紀錄時，沿用原先的 migration 名稱和相依。

| 結構或行為 | main 的遷移 | bot 的遷移 |
| --- | --- | --- |
| 堂次來源、帳算雪場、藍新收據、首次排課 | booking `0062_memberdetail_lesson_source`、`0062_reservation_billing_resort`、`0063_newebpay_receipt`、`0064_reservationgroup_first_arrangement` | 同名檔案 |
| 付款信模板顯示欄位，從既有模板推斷旗標 | booking `0070_payment_confirmation_template_flags` | booking `0065_notificationtemplate_payment_fields`，持久預設值接在 `0071_payment_confirmation_template_db_defaults` |
| 付款信收件人確認及身分版本 | booking `0071_payment_recipient_confirmation` | booking `0066_paymentrecipientnameconfirmation` |
| 合流至帳算、堂次來源與付款信 | booking `0067_merge_bot_schema_and_lesson_origin`、`0072_merge_d0_and_payment_confirmation` | booking `0067_merge_lesson_sources_and_payment` |
| 代客教練保留、重送識別 | booking `0073_designated_coach_transfers` | booking `0069_designated_coach_transfers` |
| 堂次的一次性費用配置 | booking `0074_booking_one_time_charge_allocations` | booking `0070_booking_one_time_charge_allocations` |
| 教練到職及離職日 | Coach `0031_coach_employment_dates` 接 `0029_coach_is_support_coach` | Coach `0031_coach_employment_dates` 接 `0030_payroll_course_supplement` |

bot 保留逐堂教學內容 `booking/0068_booking_teaching_content` 以及原期補計 `Coach/0030_payroll_course_supplement`。付款信預設值接在 bot 現有的 booking `0070` 後，僅設定兩欄的資料庫預設值為關閉。舊程式建立模板時可以略過這兩欄，既有模板的旗標不會重新推斷。

Coursekit 在 main 的 `0022_discountcode_lesson_date_ranges` 是優惠的課程日範圍，bot 的 `0022_coursetype_admin_display_order` 是行政課程類型排序。同步日期範圍時以 bot 的 `0022` 為父節點新增下一號遷移，保留現有排序欄。

更新後 bot 的三個相關葉節點為 booking `0071_payment_confirmation_template_db_defaults`、Coach `0031_coach_employment_dates` 和 Coursekit `0022_coursetype_admin_display_order`。main 的對應葉節點為 booking `0074_booking_one_time_charge_allocations`、Coach `0031_coach_employment_dates` 和 Coursekit `0022_discountcode_lesson_date_ranges`。相同編號可能代表不同結構；部署或回退程序應依各環境已套用的完整 migration 名稱判斷。
