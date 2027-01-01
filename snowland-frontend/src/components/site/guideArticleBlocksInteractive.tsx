import { useId, useState } from 'react'
import type { ReactNode } from 'react'
import { Check, ChevronDown, Copy, Ticket } from 'lucide-react'
import { useSiteLocale } from '../../contexts/SiteLocale'
import './guideArticleBlocksInteractive.css'

export function GuideFaq({ items }: { items: { question: string; answer: ReactNode }[] }) {
  const { t } = useSiteLocale()
  const id = useId()
  const [opened, setOpened] = useState<number | null>(null)
  return <section className="guide-faq" aria-label={t('常見問題')}>
    {items.map(({ question, answer }, index) => {
      const panelId = `${id}-answer-${index}`
      const open = index === opened
      return <div key={index} className="guide-faq-item">
        <button type="button" aria-expanded={open} aria-controls={panelId} onClick={() => setOpened(open ? null : index)}>
          {question}<ChevronDown aria-hidden="true" size={20} />
        </button>
        <p id={panelId} hidden={!open}>{answer}</p>
      </div>
    })}
  </section>
}

export function GuideCoupon({ code, description }: { code: string; description: string }) {
  const { t } = useSiteLocale()
  const [feedback, setFeedback] = useState<{ code: string; copied: boolean }>()
  const result = feedback?.code === code ? feedback : undefined
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code)
      setFeedback({ code, copied: true })
    } catch {
      setFeedback({ code, copied: false })
    }
  }

  return <div className="guide-coupon">
    <div className="guide-coupon-box">
      <div className="guide-coupon-text">
        <p><Ticket aria-hidden="true" size={21} />{description}</p>
        <code tabIndex={0}>{code}</code>
      </div>
      <button type="button" disabled={!code} onClick={copy}>
        {result?.copied ? <Check aria-hidden="true" size={18} /> : <Copy aria-hidden="true" size={18} />}
        <span>{t('複製優惠碼')}</span>
      </button>
    </div>
    <div className="guide-coupon-status" role="status">{result && t(result.copied ? '優惠碼已複製' : '無法自動複製，請手動選取優惠碼。')}</div>
  </div>
}
