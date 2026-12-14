// 自己的教練已滿、但還有支援教練可由人員安排時的客人端文案。時段仍不可選。
export const SUPPORT_FULL_LINE = '目前額滿，請聯繫 LINE 客服確認'
export const SUPPORT_FULL_SERVICE = '目前額滿，請聯繫客服確認'
export const SUPPORT_FULL_SHORT = '額滿・請洽客服'
// 日曆小格子放不下長字，格內只寫短標籤，完整說明在 title／aria-label 與日曆下方。
export const SUPPORT_FULL_CELL = '洽客服'

// 租戶有設定 LINE 才寫 LINE；沒設定就寫「客服」。
export const supportFullNotice = (contact?: string) => (contact === 'line' ? SUPPORT_FULL_LINE : SUPPORT_FULL_SERVICE)
