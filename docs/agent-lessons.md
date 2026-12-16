# 代理工作教訓

- 長度與唯一性（#62 `age_range`）。GitHub CI 的 SQLite 測試不強制執行 Django 欄位的 `max_length`，CI 的 MySQL 測試與部署前的隔離 MySQL 驗證會拒絕超長字串。例如 `age_range='PRIVATE_AGE'` 有 11 字元，超過欄位上限 10。測試資料須遵守欄位長度與唯一鍵，使用實際取得的主鍵，避免依賴自增 ID。
- 串流關閉（#71／#78）。測試中直接呼叫 `StreamingHttpResponse`／`FileResponse` 的 `.close()` 會觸發 `request_finished` → `close_old_connections`。MySQL 會關閉 `TestCase` 交易中的連線，後續查詢會拋出 `TransactionManagementError`，權限流程也可能把錯誤轉成 403。記憶體 SQLite 不會關閉這條連線。用 `b''.join(response.streaming_content)` 讀完內容，讓測試用戶端收尾。請勿手動呼叫 `.close()`。
- 多堂匯入。Q 填每堂實收，首列 AB 填整單實收。Q 全部相同且 AB 等於加總時，逐堂 Y、Z 是核對基礎。試算失敗也要保留各堂和整單的核對數字。
- 待補折讓。用新版本記錄減少的應收，將原待補差額標記為已取代。`settled` 會進入現金、退款上限和紅利計算，保留給真的已收退差額。舊單歸屬不明時要求人工核對，避免任意分攤。
- 部分取消。取消整組可涵蓋只有一堂的課程，並應留下至少一個有效組。取消組保留原金額及堂次歷史。訂單總額、完課日期、營業額及行政獎金只採有效組。部分退款使用既有差額流程，已預扣保費另核對帳本。
- 指定費與裝備協助改單。堂次、模板、人數及語言相同時，以原議定應收為底，只計費用及人工折抵的變動額。已購協助換時段沿用原費用。確認後核對實際儲存的應收，因為排課儲存會依費用欄位重算。原付款仍是實收依據。
- CI 費用（小陌 2026-12-08）。CI 會花錢（SnowLand 目前是公開 repo，標準 runner 免費；若改成私有就會計費，其他私有 repo 也會計費）。push 前先在本機跑檢查（前端 `npm test`、`npm run build`，後端 Django 測試），修改合成一次再 push，避免每修一點就推。
- 合併前確認落後（#189）。合併任何 PR 進 `bot` 之前，確認 PR 分支沒有落後 base（`behind_by=0`）。落後就先更新分支（update branch／同步 base），讓 CI 重跑通過再合。#189 拿掉 `bot` 合併後的 push CI，`bot` 上不會再重測合併結果，兩個各自通過的 PR 合在一起仍可能衝突（例如兩個 migration leaf）。查法：`gh api repos/FlashFalconDev/SnowLand/compare/<base>...<head> --jq .behind_by`。
- 前端不自動重送（小陌 2026-12-10／11）。前端一律不可自動重試、自動重抓（含切回分頁、聚焦、重連）、自動輪詢或自動整頁重新載入（含 reload、導向目前網址）。請求失敗或資料過期時顯示提示，加上使用者手動按的「重試」或「重新整理」按鈕。`snowland-frontend/tests/test-no-auto-retry.cjs` 會擋下違規寫法。
- 列表端點的逐筆查詢（保險名單 2026-12-10／11 正式機逾時）。保險與聲明書名單在序列化器內逐筆查權限（`get_can_remind` → `user_has_admin_permission`）與相關資料，每筆 4–6 個 SQL。正式機兩天內 107 次請求全部逾時（499、gunicorn WORKER TIMEOUT），也卡住其他後台請求。列表端點的權限每個請求只算一次，再傳進序列化器。關聯資料用 `select_related`、`prefetch_related` 或子查詢。新增或修改列表端點時，測試要用 `CaptureQueriesContext` 比較少量與大量資料的查詢數，確認查詢數不隨筆數增加，例如 `API/tests_admin_list_paging.py`。分頁列表缺少 `page_size` 時回明確錯誤，避免舊分頁靜默只拿到第一頁。
- 匯入併組與計價口徑（小陌 2026-12-13）。匯入把同客人不同天的全天＋半天併成同一組（一筆 Reservation），Reservation 的課程模板用代表模板（教練門檻最高者），每堂 Booking 仍用自己的模板。匯入 `price_lessons` 逐堂用各自模板算模板教練門檻費；線上訂課（`booking/api_views.py`）與改單重計價（`API/order_amendments.py` 換雪場且重新計價時）用代表模板乘以總堂數，半天也會被套用最高門檻費。匯入單改單時，只要沒換教練就沿用歷史逐堂教練費（`_historical_lesson_fees`），不會多收；換教練並重新計價才會用代表模板，此為既有混合模板口徑，金額由行政改單時核對。自動排課先整組找同一位教練（各堂依自己模板資格），找不到才逐堂拆；併組後的 part 仍受規則 1A（最多換一次、不准 A→B→A、同天同教練）約束，由 `order_scheduler._solve` 以每堂 booking 的 (日期, 時段, 教練) 檢查，與 part 大小無關；退回逐堂後若會變 A→B→A，該堂轉人工。
- 匯入重複堂次（2026-12-16，第 3 版判準）。同一張匯入單內，同雪場同課程同日期同時段（與 #246 代客連結的堂次鍵一致）的兩列，依序判斷，能證明不同組才放行，否則擋下（`duplicate_lesson`）：①組別標記（「堂次備註」或「備註」任一欄，兩列可用不同欄）兩列都有且內容不同 → 放行，優先於②③；只有一列有標記不算依據。②兩列學員都有填：名單（不計順序）不同放行，相同就擋（教練不同、只有一列有普通備註也擋）。③任一列學員留空：兩列都指定教練且不同才放行，否則擋。為什麼改：上一版把「學員不同」「教練不同」各自當放行條件，導致同組學員只換教練就繞過、學員一列有填一列留空也一律放行；備註只認同欄位，兩列分別填堂次備註與備註的不同組別被誤擋。改到的測試：上一版的 `test_different_learners_or_coaches_same_slot_are_not_blocked`、`test_reordered_names_or_single_plain_note_do_not_bypass_duplicate` 併入 `test_duplicate_slot_decision_table`（逐格涵蓋三條判準，含「學員相同但教練不同要擋」「一列留空教練相同要擋」這幾格，舊判準下會失敗）。預覽與確認匯入共用 `Validator.validate`。錯誤訊息只指向真正重複的兩列，並寫出日期時段及改法，不靜默去重。

後端改動請檢查 CI 的 `backend-mysql` job，審查者須跑 MySQL 測試。
