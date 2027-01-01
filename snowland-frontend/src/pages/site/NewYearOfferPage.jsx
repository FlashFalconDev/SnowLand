import React, { useEffect, useState } from 'react';
import { CalendarDays, Copy } from 'lucide-react';
import HokkaidoMap from '../../components/site/HokkaidoMap';
import SiteFooter from '../../components/site/SiteFooter';
import SiteHeader from '../../components/site/SiteHeader';
import SiteLink from '../../components/site/SiteLink';
import { useSiteLocale } from '../../contexts/SiteLocale';
import { getNewYearOfferCopy, readNewYearOffer } from '../../data/site/newYearOffer';
import { siteContentToResort, useSiteContent } from '../../hooks/useSiteContent';

const contentWidth = 'mx-auto w-full max-w-6xl px-5 sm:px-8';
const headingStyle = 'font-display text-2xl font-semibold leading-snug text-[#142e48] sm:text-4xl';
const bookStyle = 'inline-flex min-h-11 items-center justify-center rounded-full bg-[#2b5f8f] px-6 py-3 text-center text-sm font-semibold text-white hover:bg-[#214b70]';
function useOfferEnded(deadline) {
  const [, redraw] = useState(0);
  useEffect(() => {
    let timer;
    function schedule() {
      const remaining = deadline - Date.now();
      if (remaining <= 0) redraw(value => value + 1);
      else timer = window.setTimeout(schedule, Math.min(remaining, 2_147_483_647));
    }
    if (Number.isFinite(deadline)) schedule();
    return () => window.clearTimeout(timer);
  }, [deadline]);
  return Date.now() >= deadline;
}

function calendarMonths(periods) {
  const months = new Map();
  for (const { start, end } of periods) {
    const [year, month] = start.split('-').map(Number);
    const cursor = new Date(Date.UTC(year, month - 1, 1));
    while (cursor.toISOString().slice(0, 10) <= end) {
      months.set(cursor.toISOString().slice(0, 7), new Date(cursor));
      cursor.setUTCMonth(cursor.getUTCMonth() + 1);
    }
  }
  return [...months.values()].sort((first, second) => first - second);
}

function LessonCalendar({ month, periods, copy }) {
  const title = new Intl.DateTimeFormat(copy.lang, { year: 'numeric', month: 'long', timeZone: 'UTC' }).format(month);
  const firstWeekday = month.getUTCDay();
  const lastDay = new Date(Date.UTC(month.getUTCFullYear(), month.getUTCMonth() + 1, 0)).getUTCDate();
  const weekCount = Math.ceil((firstWeekday + lastDay) / 7);
  const monthKey = month.toISOString().slice(0, 7);

  return (
    <table className="w-full table-fixed border-x border-b border-[#cbdae7] bg-white text-center">
      <caption className="border border-[#cbdae7] border-b-0 border-t-2 border-t-[#2b5f8f] bg-white px-4 py-4 text-left font-display text-lg font-semibold text-[#142e48] sm:px-6 sm:text-xl">{title}</caption>
      <thead>
        <tr>{copy.weekdays.map((day) => <th key={day} scope="col" className="py-2 text-sm font-medium text-[#52677e]">{day}</th>)}</tr>
      </thead>
      <tbody>
        {Array.from({ length: weekCount }, (_, week) => (
          <tr key={week}>
            {copy.weekdays.map((weekday, column) => {
              const day = week * 7 + column - firstWeekday + 1;
              if (day < 1 || day > lastDay) return <td key={weekday} />;
              const date = `${monthKey}-${String(day).padStart(2, '0')}`;
              const qualifies = periods.some(({ start, end }) => start <= date && date <= end);
              return (
                <td key={weekday} className={qualifies ? 'h-10 border-y-2 border-white bg-[#fbe0de] font-bold text-[#9e2520]' : 'h-10 text-[#52677e]'}>
                  <time dateTime={date}>{day}</time>
                  {qualifies && <span className="sr-only">{copy.qualifyingDate}</span>}
                </td>
              );
            })}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function OfferSummary({ copy, offer, ended, deadlineLabel }) {
  const [message, setMessage] = useState('');

  async function copyCode() {
    if (ended || Date.now() >= offer.deadline) return;
    try {
      await navigator.clipboard.writeText(offer.code);
      setMessage(copy.copied);
    } catch {
      setMessage(copy.copyFailed);
    }
  }

  return (
    <div className={`${contentWidth} grid gap-5 py-6 md:grid-cols-[1.1fr_1fr_auto] md:items-start md:divide-x md:divide-[#d9e4ec] md:py-8`}>
      <div>
        <p className="text-sm text-[#52677e]">{copy.codeLabel}</p>
        <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-2">
          <strong className="select-all font-display text-2xl tracking-wider text-[#142e48]">{offer.code}</strong>
          <button type="button" onClick={copyCode} disabled={ended} className="inline-flex min-h-11 items-center gap-2 rounded-md border border-dashed border-[#2b5f8f] bg-[#eff6fb] px-3 text-sm font-semibold text-[#214b70] enabled:hover:bg-[#e0eef9] disabled:cursor-not-allowed disabled:opacity-60">
            <Copy size={16} aria-hidden="true" /> {copy.copyLabel}
          </button>
        </div>
        <p role="status" className="text-sm text-[#214b70]">{!ended && message}</p>
      </div>
      <div className="md:px-6">
        <p className="flex items-center gap-2 text-sm text-[#52677e]"><CalendarDays size={16} aria-hidden="true" />{copy.deadlineLabel}</p>
        <time className="mt-1 block font-display text-2xl text-[#142e48]" dateTime={new Date(offer.deadline).toISOString()}>{deadlineLabel}</time>
      </div>
      <div className="md:pl-6">
        {ended ? <p role="status" className="inline-flex min-h-11 items-center rounded-full bg-[#e6edf4] px-5 text-sm font-semibold text-[#142e48]">{copy.ended}</p> : <SiteLink to="/booking" className={bookStyle}>{copy.booking}</SiteLink>}
      </div>
    </div>
  );
}

export default function NewYearOfferPage() {
  const { locale } = useSiteLocale();
  const copy = getNewYearOfferCopy(locale);
  const offers = useSiteContent('homepage.offers', { contentType: 'offer', includeEnded: true });
  const resortCatalog = useSiteContent('course.resorts');
  const resortDetails = useSiteContent('course.resort-pages');
  const offer = readNewYearOffer(offers.items);
  const pastDeadline = useOfferEnded(offer?.deadline);

  return (
    <div className="flex min-h-screen flex-col bg-white text-[#354d65]">
      <SiteHeader forceDarkText forceLogoColor />
      <main className="flex-1 pt-[calc(4.5rem+var(--site-announcement-height,0px))] md:pt-[calc(7rem+var(--site-announcement-height,0px))]">
        {offer && !offers.isLoading && !offers.error ? <OfferContent
          offer={offer}
          copy={copy}
          ended={offer.ended || pastDeadline}
          resorts={resortCatalog.items.map(item => siteContentToResort(item, resortDetails))}
        /> : (
          <div className={`${contentWidth} py-12`}>
            <h1 className={headingStyle}>{copy.heading}</h1>
            <p role="status" className="mt-4">{offers.isLoading ? copy.loading : copy.unavailable}</p>
          </div>
        )}
      </main>
      <SiteFooter />
    </div>
  );
}

function OfferContent({ offer, copy, ended, resorts }) {
  const lessonDateFormatter = new Intl.DateTimeFormat(copy.lang, { timeZone: 'UTC', month: 'numeric', day: 'numeric' });
  const deadlineLabel = new Intl.DateTimeFormat(copy.lang, {
    timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit',
  }).format(new Date(offer.deadline - 1));
  const { lessonPeriods } = offer;

  return (
    <>
      {offer.heroImage && <img src={offer.heroImage} alt="" className="block h-auto w-full" fetchPriority="high" />}
      <div className={`${contentWidth} pt-6`}>
        <h1 className={headingStyle}>{offer.title}</h1>
        {offer.summary && <p className="mt-3 whitespace-pre-line">{offer.summary}</p>}
        <a href="#lesson-dates" className="inline-flex min-h-11 items-center font-semibold text-[#2b5f8f] underline underline-offset-4">{copy.datesLink}</a>
      </div>
      <OfferSummary copy={copy} offer={offer} ended={ended} deadlineLabel={deadlineLabel} />
      <section id="lesson-dates" aria-labelledby="lesson-dates-title" className="scroll-mt-28 bg-[#f2f6f9] py-12 text-center sm:scroll-mt-36 sm:py-20">
        <div className={contentWidth}>
          <h2 id="lesson-dates-title" className={headingStyle}>{copy.lessonDates}</h2>
          <p className="mx-auto mt-4 max-w-2xl leading-7">{copy.lessonTerms}</p>
          <ul className="mt-5 flex flex-wrap justify-center gap-x-8 gap-y-2 font-semibold text-[#2b5f8f]">
            {lessonPeriods.map(({ start, end }) => <li key={`${start}:${end}`}>
              {lessonDateFormatter.formatRange(new Date(start), new Date(end))}
            </li>)}
          </ul>
          <p className="mt-6 inline-flex items-center gap-2 text-sm"><span aria-hidden="true" className="h-3 w-3 bg-[#fbe0de]" />{copy.qualifyingDate}</p>
          <div className="mt-4 grid items-start gap-5 md:grid-cols-2">
            {calendarMonths(lessonPeriods).map(month => <LessonCalendar key={month.toISOString()} month={month} periods={lessonPeriods} copy={copy} />)}
          </div>
        </div>
      </section>
      {resorts.length > 0 && (
        <section className={`${contentWidth} py-12`} aria-labelledby="offer-resorts">
          <h2 id="offer-resorts" className={headingStyle}>{copy.resortHeading}</h2>
          <HokkaidoMap resorts={resorts} initialActiveSlug={undefined} />
        </section>
      )}
      {(offer.instructions || offer.faq.length > 0) && <section className={`${contentWidth} space-y-6 py-12`}>
        {offer.instructions && <div>
          <h2 className={headingStyle}>{copy.instructions}</h2>
          <p className="mt-4 whitespace-pre-line">{offer.instructions}</p>
        </div>}
        {offer.faq.length > 0 && <div>
          <h2 className={headingStyle}>{copy.faqHeading}</h2>
          {offer.faq.map(({ question, answer }) => <details key={question} className="border-b border-[#d9e4ec]">
            <summary className="cursor-pointer py-3 font-semibold">{question}</summary>
            <p className="whitespace-pre-line pb-4">{answer}</p>
          </details>)}
        </div>}
      </section>}
    </>
  );
}
