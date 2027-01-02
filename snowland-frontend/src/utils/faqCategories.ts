export const FAQ_LOCATION = 'guides.faq'

export const FAQ_CATEGORIES = [
  { slug: 'course', label: '關於課程', sections: ['預訂課程時', '上課期間'] },
  { slug: 'preparation', label: '行前準備', sections: ['行前準備'] },
  { slug: 'skiresort', label: '雪場選擇', sections: ['雪場選擇'] },
  { slug: 'familyski', label: '親子相關', sections: ['親子課程'] },
]

export function faqCategoryForSection(section: string) {
  return FAQ_CATEGORIES.find(({ sections }) => sections.includes(section))
}

export function faqSectionTitle(item: { metadata?: Record<string, unknown>; tags?: string[] }) {
  const section = item.metadata?.section ?? item.tags?.[0]
  return typeof section === 'string' ? section : '其他問題'
}
