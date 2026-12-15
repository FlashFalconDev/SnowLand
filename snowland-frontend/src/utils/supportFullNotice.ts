// 自己的教練已滿、但還有支援教練可由客服安排時的客人端文案。
// 客人仍可下單，但訂單要等客服指派教練確認後才成立、才能付款（後端也會擋付款）。
export const SUPPORT_FULL_LINE = '目前額滿，仍可下單，但需由客服確認後才成立，確認前無法付款，請聯繫 LINE 客服'
export const SUPPORT_FULL_SERVICE = '目前額滿，仍可下單，但需由客服確認後才成立，確認前無法付款，請聯繫客服'
// 日曆小格子放不下長字，格內只寫短標籤，完整說明在 title／aria-label 與日曆下方。
export const SUPPORT_FULL_CELL = '需客服確認'
// 下單完成頁與會員訂單頁：訂單已成立但尚未能付款。
export const SUPPORT_CONFIRM_DONE_LINE = '您的訂單已建立，需由客服確認後才成立，確認前無法付款，請聯繫 LINE 客服。'
export const SUPPORT_CONFIRM_DONE_SERVICE = '您的訂單已建立，需由客服確認後才成立，確認前無法付款，請聯繫客服。'

// 舊版訂課畫面（booking-legacy）日期、時段仍不可選，維持「請聯繫客服確認」的舊文案。
export const SUPPORT_LEGACY_LINE = '目前額滿，請聯繫 LINE 客服確認'
export const SUPPORT_LEGACY_SERVICE = '目前額滿，請聯繫客服確認'
export const SUPPORT_LEGACY_CELL = '洽客服'
export const supportLegacyNotice = (contact?: string) => (contact === 'line' ? SUPPORT_LEGACY_LINE : SUPPORT_LEGACY_SERVICE)

// 租戶有設定 LINE 才寫 LINE；沒設定就寫「客服」。
export const supportFullNotice = (contact?: string) => (contact === 'line' ? SUPPORT_FULL_LINE : SUPPORT_FULL_SERVICE)
export const supportConfirmDone = (contact?: string) => (contact === 'line' ? SUPPORT_CONFIRM_DONE_LINE : SUPPORT_CONFIRM_DONE_SERVICE)
