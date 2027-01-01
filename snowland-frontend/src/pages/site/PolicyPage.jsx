import React from 'react';
import { useSiteLocale } from '../../contexts/SiteLocale';
import { useQuery } from '@tanstack/react-query';
import { fetchCheckoutPolicies } from '../../api/booking';
import SiteFooter from '../../components/site/SiteFooter';
import SiteHeader from '../../components/site/SiteHeader';
import { prepareGuideArticleHtml } from '../../utils/guideArticleHtml';

function PolicyPage({ contentKey, eyebrow = "POLICY" }) {
  const { t } = useSiteLocale();
  const tenantCode = typeof window === 'undefined' ? '' : window.location.pathname.split('/').filter(Boolean)[0];
  const policies = useQuery({ queryKey: ['checkout-policies', tenantCode], queryFn: fetchCheckoutPolicies, staleTime: 0 });
  const page = policies.data?.pages?.[contentKey];

  if (!page) {
    return (
      <div className="min-h-screen bg-white text-[#1f2937] flex flex-col">
        <SiteHeader forceTransparent forceDarkText forceLogoColor />
        <main className="flex-1 flex items-center justify-center px-6 pt-32 pb-24">
          <div className="text-sm text-[#64748b]">{policies.isError ? <p role="alert">{t('內容載入失敗。')}<button type="button" onClick={() => policies.refetch()} className="min-h-11 px-3 underline">{t('重新載入')}</button></p> : <p role="status">{t('內容載入中。')}</p>}</div>
        </main>
        <SiteFooter />
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-white text-[#1f2937] flex flex-col">
      <SiteHeader forceTransparent />
      <main className="flex-1 pb-24">
        <section className="relative overflow-hidden">
          <div className="absolute inset-0 bg-gradient-to-br from-[#1c3b5f] via-[#2b5f8f] to-[#7bbbe7]" />
          <div
            className="absolute inset-0 opacity-40"
            style={{
              backgroundImage:
                "radial-gradient(circle at 20% 20%, rgba(255,255,255,0.35), transparent 45%), radial-gradient(circle at 70% 30%, rgba(255,255,255,0.25), transparent 50%), radial-gradient(circle at 40% 80%, rgba(255,255,255,0.2), transparent 55%)",
            }}
          />
          <div className="relative max-w-6xl mx-auto px-6 pt-32 pb-20 md:pt-36 md:pb-24 text-white text-center">
            <p className="text-xs font-semibold tracking-[0.3em] uppercase text-white/70 font-display">
              {eyebrow}
            </p>
            <h1 className="mt-4 text-3xl md:text-4xl font-semibold tracking-wide font-display">
              {page.title}
            </h1>
          </div>
        </section>

        <section className="max-w-5xl mx-auto px-6 mt-12">
          <div
            className="policy-content text-sm md:text-base text-[#475569] leading-relaxed"
            dangerouslySetInnerHTML={{ __html: prepareGuideArticleHtml(page.html, { legacyToc: true }).html }}
          />
        </section>
      </main>
      <SiteFooter />
    </div>
  );
}

export default PolicyPage;
