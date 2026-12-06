import { useEffect } from 'react'
import ScrollToTop from '@/components/site/ScrollToTop'
import SiteFooter from '@/components/site/SiteFooter'
import SiteHeader from '@/components/site/SiteHeader'
import { SiteBasePathContext } from '@/components/site/SiteLink'
import { useSiteLocale } from '@/contexts/SiteLocale'
import { legalContact, legalUpdatedOn, publicLegalDocuments } from '@/data/site/publicLegalDocuments'
import type { LegalDocument, LegalListItem } from '@/data/site/publicLegalDocuments'
import { useSiteBasePath } from '@/hooks/useSiteBasePath'

function LegalList({ items }: { items: LegalListItem[] }) {
  return (
    <ul>
      {items.map(item => typeof item === 'string' ? (
        <li key={item}>{item}</li>
      ) : (
        <li key={item[0]}>
          {item[0]}
          <LegalList items={item[1]} />
        </li>
      ))}
    </ul>
  )
}

export default function PublicLegalPage({ document: documentKey }: { document: LegalDocument }) {
  const { locale, t } = useSiteLocale()
  const basePath = useSiteBasePath() || '/snowland'
  const { title, introduction, sections } = publicLegalDocuments[locale][documentKey]

  useEffect(() => {
    const previousTitle = document.title
    document.title = `${title} | SnowLand`
    return () => { document.title = previousTitle }
  }, [title])

  return (
    <SiteBasePathContext.Provider value={basePath}>
      <ScrollToTop />
      <div className="min-h-screen bg-white text-[#1f2937] print:min-h-0">
        <div className="print:hidden"><SiteHeader forceCompact /></div>
        <main>
          <div className="bg-gradient-to-br from-[#1c3b5f] to-[#2b5f8f] px-6 pb-10 pt-28 text-center text-white md:pb-14 md:pt-32 print:bg-none print:p-0 print:text-left print:text-black">
            <h1 className="font-display text-3xl font-semibold md:text-4xl">{title}</h1>
            <p className="mt-3 text-sm">{t('更新日期')} <time dateTime={legalUpdatedOn}>{legalUpdatedOn}</time></p>
          </div>
          <article className="mx-auto max-w-3xl space-y-7 px-6 py-9 text-base leading-relaxed text-[#475569] md:px-10 md:py-12 print:max-w-none print:space-y-4 print:px-0 print:py-5 print:text-black">
            <p>{introduction}</p>
            {sections.map(([heading, content]) => (
              <section key={heading} className="print:break-inside-avoid">
                <h2 className="mb-2 font-display text-lg font-semibold text-[#1f2937]">{heading}</h2>
                {typeof content === 'string' ? (
                  <p>{content}</p>
                ) : (
                  <div className="policy-content"><LegalList items={content} /></div>
                )}
              </section>
            ))}
            <section className="print:break-inside-avoid">
              <h2 className="mb-2 font-display text-lg font-semibold text-[#1f2937]">{t('聯絡我們')}</h2>
              <a className="break-words text-[#2b5f8f] underline underline-offset-2 print:text-black" href={`mailto:${legalContact}`}>{legalContact}</a>
            </section>
          </article>
        </main>
        <div className="print:hidden"><SiteFooter /></div>
      </div>
    </SiteBasePathContext.Provider>
  )
}
