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
| 原期補計表及已選費用 | Coach `0032_payroll_course_supplement` 一次建表 | Coach `0030_payroll_course_supplement` 建表，`0032_payroll_supplement_awards` 加訂單來源及已選費用 |
| 教練完課的逐堂教學內容 | booking `0075_booking_teaching_content` | booking `0068_booking_teaching_content` |
| 自動拆組前的原組資訊 | booking `0075_booking_teaching_content` | booking `0072_booking_undivided_group` |

bot 保留逐堂教學內容 `booking/0068_booking_teaching_content` 以及原期補計 `Coach/0030_payroll_course_supplement`。付款信預設值接在 bot 現有的 booking `0070` 後，僅設定兩欄的資料庫預設值為關閉。舊程式建立模板時可以略過這兩欄，既有模板的旗標不會重新推斷。

Coursekit 的 `0022_discountcode_lesson_date_ranges` 在兩邊都設定優惠的課程日範圍。bot 另有 `0022_coursetype_admin_display_order` 設定行政課程類型排序。

同步完課與補計程式時，保留上表所列目標分支的遷移。正式版的 Coach `0032_payroll_course_supplement` 和 booking `0075_booking_teaching_content` 分別會重複建立 bot 已有的表和教學內容欄位。Bot 的補計表、教學內容、原組記錄與補計費用遷移也只留在 bot。

Bot 舊補計以 `booking_id` 找回訂單。原堂次仍在軟刪除資料中時依然可對回，完全找不到時保留 `NULL`。因此 bot 的 `source_order_id` 可空，新建補計仍寫入實際訂單 ID。正式版該欄必填。三個欄位的型別與預設、其他欄位的可空性，以及補計表的唯一限制皆相同。舊補計的 `included_awards` 是空清單。

回退 Coach `0032_payroll_supplement_awards` 會刪掉補計的訂單來源與已選費用。再次升級時，訂單來源可由堂次找回，已選費用會變成空清單，已補過的指定費和裝備協助費會重新出現在「只補費用」。已有新補計時，回退前先匯出這兩欄，升級後寫回。

相關葉節點為 bot 的 booking `0072_booking_undivided_group`、Coach `0032_payroll_supplement_awards`，以及 main 的 booking `0075_booking_teaching_content`、Coach `0032_payroll_course_supplement`。Coursekit 在 bot 兩支 `0022` 已由 `0023_merge_discount_dates_and_course_type_order` 合流。部署或回退程序應依各環境已套用的完整 migration 名稱判斷。
