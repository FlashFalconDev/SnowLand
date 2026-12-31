import React, { useId } from 'react';
import { useSiteLocale } from '../../contexts/SiteLocale';
import { siteLanguages } from '../../utils/siteLocale';

export default function SiteLanguageSelect({darkText=true, inline=false}) {
  const {locale,preference,setPreference,storageError,t}=useSiteLocale();
  const id=useId();
  if (inline) {
    const languages = [
      { value: 'zh-Hant', label: '中文', name: '繁體中文' },
      { value: 'ja', label: '日本語', name: '日本語' },
      { value: 'en', label: 'EN', name: 'English' },
    ];
    return <div className={`relative shrink-0 ${darkText ? 'text-[#1f2937]' : 'text-white'}`}>
      <div role="group" aria-label="語言 / Language / 言語" className="flex items-center whitespace-nowrap text-xs font-medium font-display">
        <span aria-hidden="true" className="hidden xl:inline tracking-wide mr-2">Language ›</span>
        {languages.map(({value,label,name}, index) => <React.Fragment key={value}>
          {index > 0 && <span aria-hidden="true" className="opacity-60">/</span>}
          <button type="button" lang={value} aria-label={name} aria-pressed={locale === value}
            onClick={() => setPreference(value)}
            className={`min-h-11 px-1.5 xl:min-h-7 xl:px-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 ${locale === value ? 'font-semibold underline underline-offset-4' : 'hover:underline'}`}>
            {label}
          </button>
        </React.Fragment>)}
      </div>
      {storageError && <p role="status" className="absolute right-0 top-full z-10 w-56 rounded bg-white p-2 text-xs leading-5 text-[#1f2937] shadow">{t('語言偏好無法儲存，本次仍可使用。')}</p>}
    </div>;
  }
  return <div className={darkText?'text-[#1f2937]':'text-white'}>
    <label htmlFor={id} className="sr-only">語言 / Language / 言語</label>
    <select id={id} value={preference} onChange={event=>setPreference(event.target.value)} className="min-h-11 max-w-full rounded border border-current bg-transparent px-2 text-xs font-medium focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2">
      {siteLanguages.map(item=><option key={item.value} value={item.value} className="bg-white text-[#1f2937]">{item.label}</option>)}
    </select>
    {storageError&&<p role="status" className="mt-1 max-w-56 text-xs leading-5">{t('語言偏好無法儲存，本次仍可使用。')}</p>}
  </div>;
}
