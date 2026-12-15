// 保單用語（2026-12-15）：每個新標籤／提示在 en、ja 都有翻譯，不會退回中文。
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const root = path.resolve(__dirname, '..')
const React = Module.createRequire(path.join(root, 'package.json'))('react')
const loadLocale = require('./helpers/site-locale-harness.cjs')
const identity = fs.readFileSync(path.join(root, 'src/utils/insuranceIdentity.ts'), 'utf8')
const membership = fs.readFileSync(path.join(root, 'src/pages/site/MembershipPage.jsx'), 'utf8')

const keys = [
  '被保險人姓名（與證件一致）', '出生年月日（西元）', '身分證統一編號', '居留證統一證號', '通訊地址',
  '緊急聯絡人姓名', '緊急聯絡人電話', '非台灣居民（無台灣居留證，不提供保險）', '學員投保資料：{status}',
  '台灣籍學員：請填寫國民身分證統一編號。', '持有台灣居留證之外籍學員：請填寫居留證上的統一證號。',
  '請確保填寫資料與本人有效身分證件一致，以利保險投保作業。', '聯絡電話', '證件號碼', '學員姓名',
  '先填這位學員的姓名與年齡即可儲存；學員投保資料與聲明書可稍後補齊。',
  '到會員訂單查看最新安排及付款狀態，並逐位完成學員資料、學員投保資料及課前聲明；資料填妥不代表已完成投保。',
  '續訂會沿用可確認的學員姓名、年齡區間與滑雪程度。其他成人請重新邀請綁定。學員投保資料與聲明簽名須重新確認。',
]
for (const language of ['en', 'ja']) {
  const locale = loadLocale(React, language)
  for (const key of keys) assert.notEqual(locale.translateSiteText(language, key), key, `${language}: ${key}`)
}
// 提示與選項的來源字串必須和翻譯 key 完全一致
for (const hint of ['台灣籍學員：請填寫國民身分證統一編號。', '持有台灣居留證之外籍學員：請填寫居留證上的統一證號。', '請確保填寫資料與本人有效身分證件一致，以利保險投保作業。']) {
  assert.ok(identity.includes(`'${hint}'`), hint)
}
assert.ok(identity.includes("national_id: '身分證統一編號'") && identity.includes("resident_certificate: '居留證統一證號'"))
assert.ok(identity.includes("'非台灣居民（無台灣居留證，不提供保險）'"))
// 舊口語標籤不應再出現在客人端表單
for (const old of ['學員姓名（保險用）', '保險聯絡地址', "'緊急聯絡電話'"]) assert.ok(!membership.includes(old), old)
console.log('PASS insurance terms have en/ja translations')
