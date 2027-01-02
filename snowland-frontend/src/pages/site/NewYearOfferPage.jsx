import React, { useEffect, useState } from 'react';
import { CalendarDays, Copy, Plus, ZoomIn } from 'lucide-react';
import HokkaidoMap from '../../components/site/HokkaidoMap';
import SiteFooter from '../../components/site/SiteFooter';
import SiteHeader from '../../components/site/SiteHeader';
import SiteLink from '../../components/site/SiteLink';
import { useSiteLocale } from '../../contexts/SiteLocale';
import { getNewYearOfferCopy, newYearOffer } from '../../data/site/newYearOffer';
import { siteContentToResort, useSiteContent } from '../../hooks/useSiteContent';
import { useClientInfo } from '../../hooks/useClient';

const contentWidth = 'mx-auto w-full max-w-6xl px-5 sm:px-8';
const headingStyle = 'font-display text-2xl font-semibold leading-snug text-[#142e48] sm:text-4xl';
const bookStyle = 'inline-flex min-h-11 items-center justify-center rounded-full bg-[#2b5f8f] px-6 py-3 text-center text-sm font-semibold text-white hover:bg-[#214b70]';
const deadline = Date.parse(newYearOffer.closesAt);
const lastBookingDate = new Date(deadline - 1);

function useOfferEnded() {
  const [ended, setEnded] = useState(() => Date.now() >= deadline);

  useEffect(() => {
    let timer;
    function update() {
      const remaining = deadline - Date.now();
      if (remaining <= 0) setEnded(true);
      else timer = window.setTimeout(update, Math.min(remaining, 2_147_483_647));
    }
    update();
    return () => window.clearTimeout(timer);
  }, []);

  return ended;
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

function OfferSummary({ copy, ended, deadlineLabel }) {
  const [message, setMessage] = useState('');

  async function copyCode() {
    if (Date.now() >= deadline) return;
    try {
      await navigator.clipboard.writeText(newYearOffer.code);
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
          <strong className="select-all font-display text-2xl tracking-wider text-[#142e48]">{newYearOffer.code}</strong>
          <button type="button" onClick={copyCode} disabled={ended} className="inline-flex min-h-11 items-center gap-2 rounded-md border border-dashed border-[#2b5f8f] bg-[#eff6fb] px-3 text-sm font-semibold text-[#214b70] enabled:hover:bg-[#e0eef9] disabled:cursor-not-allowed disabled:opacity-60">
            <Copy size={16} aria-hidden="true" /> {copy.copyLabel}
          </button>
        </div>
        <p role="status" className="text-sm text-[#214b70]">{!ended && message}</p>
      </div>
      <div className="md:px-6">
        <p className="flex items-center gap-2 text-sm text-[#52677e]"><CalendarDays size={16} aria-hidden="true" />{copy.deadlineLabel}</p>
        <time className="mt-1 block font-display text-2xl text-[#142e48]" dateTime={newYearOffer.closesAt}>{deadlineLabel}</time>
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
  const { clientInfo } = useClientInfo();
  const lessonTerms = !clientInfo ? copy.lessonTermsUnavailable
    : clientInfo.hny_order_lesson_dates ? copy.orderLessonTerms : copy.lessonTerms;
  const ended = useOfferEnded();
  const { items } = useSiteContent('course.resorts');
  const resortDetails = useSiteContent('course.resort-pages');
  const resorts = items.map(item => siteContentToResort(item, resortDetails));
  const { lessonPeriods, code, discountPercent, timeZone, heroImage, mapImage } = newYearOffer;
  const dateStyle = { timeZone: 'UTC', month: 'numeric', day: 'numeric' };
  const lessonDateFormatter = new Intl.DateTimeFormat(copy.lang, dateStyle);
  const deadlineLabel = new Intl.DateTimeFormat(copy.lang, { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' }).format(lastBookingDate);
  const writtenDeadline = new Intl.DateTimeFormat(copy.lang, { timeZone, month: 'long', day: 'numeric' }).format(lastBookingDate);

  return (
    <div className="flex min-h-screen flex-col bg-white text-[#354d65]">
      <SiteHeader forceDarkText forceLogoColor />
      <main lang={copy.lang} className="flex-1 pt-[calc(4.5rem+var(--site-announcement-height,0px))] md:pt-[calc(7rem+var(--site-announcement-height,0px))]">
        <div className="relative">
          <img src={heroImage} width={1942} height={809} fetchPriority="high" alt={copy.heroAlt} className="block h-auto w-full" />
          <a href="#lesson-dates" aria-label={copy.datesLink} className="absolute left-[19.5%] top-[51.3%] h-[10%] min-h-11 w-[14%] min-w-14 -translate-x-1/2 -translate-y-1/2 rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-white" />
        </div>
        <h1 className={`${contentWidth} ${headingStyle} pt-6 md:sr-only`}>{copy.title}</h1>
        <div className={`${contentWidth} mt-2 md:hidden`}>
          <p className="font-semibold text-[#9e2520]">{copy.offerLine.replace('{percent}', String(discountPercent))}</p>
          <a href="#lesson-dates" className="inline-flex min-h-11 items-center font-semibold text-[#2b5f8f] underline underline-offset-4">{copy.datesLink}</a>
        </div>
        <OfferSummary copy={copy} ended={ended} deadlineLabel={deadlineLabel} />

        <section id="lesson-dates" aria-labelledby="lesson-dates-title" className="scroll-mt-28 bg-[#f2f6f9] py-12 text-center sm:scroll-mt-36 sm:py-20">
          <div className={contentWidth}>
            <h2 id="lesson-dates-title" className={headingStyle}>{copy.lessonDates}</h2>
            <p className="mx-auto mt-4 max-w-2xl leading-7">{lessonTerms}</p>
            <ul className="mt-5 flex flex-wrap justify-center gap-x-8 gap-y-2 font-semibold text-[#2b5f8f]">
              {lessonPeriods.map(({ start, end }) => <li key={start}>{lessonDateFormatter.format(new Date(start))} 至 {lessonDateFormatter.format(new Date(end))}</li>)}
            </ul>
            <p className="mt-6 inline-flex items-center gap-2 text-sm"><span aria-hidden="true" className="h-3 w-3 bg-[#fbe0de]" />{copy.qualifyingDate}</p>
            <div className="mt-4 grid items-start gap-5 md:grid-cols-2">
              {calendarMonths(lessonPeriods).map((month) => <LessonCalendar key={month.toISOString()} month={month} periods={lessonPeriods} copy={copy} />)}
            </div>
            {!ended && <SiteLink to="/booking" className={`${bookStyle} mt-8`}>{copy.booking}</SiteLink>}
          </div>
        </section>

        <section aria-labelledby="offer-resorts" className={`${contentWidth} grid items-center gap-6 py-12 md:grid-cols-2 md:gap-10 sm:py-20`}>
          <div>
            <h2 id="offer-resorts" className={headingStyle}>{copy.resortHeading}</h2>
            <p className="mt-4 leading-7">{copy.resortDetails}</p>
            {!ended && <SiteLink to="/booking" className={`${bookStyle} mt-6`}>{copy.resortBooking}</SiteLink>}
          </div>
          {resorts.length ? <HokkaidoMap resorts={resorts} initialActiveSlug={undefined} /> : (
            <a href={mapImage} target="_blank" rel="noopener noreferrer" aria-label={copy.openMap} className="relative block mx-auto w-full max-w-[460px]">
              <img src={mapImage} alt={copy.mapAlt} width={1200} height={1200} loading="lazy" className="h-auto w-full" />
              <ZoomIn aria-hidden="true" className="absolute right-3 top-3 h-10 w-10 rounded-full bg-white p-2 text-[#2b5f8f]" />
            </a>
          )}
        </section>

        <section aria-labelledby="offer-instructions" className={contentWidth}>
          <div className="grid gap-6 border-t border-[#d9e4ec] py-12 md:grid-cols-[1fr_1.8fr] md:gap-10 sm:py-16">
            <h2 id="offer-instructions" className={headingStyle}>{ended ? copy.pastInstructions : copy.instructions}</h2>
            <div className="space-y-6 leading-7">
              <div>
                <h3 className="font-display text-xl font-semibold text-[#142e48]">{copy.newBooking}</h3>
                <p className="mt-2">{copy.newBookingDetails.replace('{code}', code).replace('{percent}', String(discountPercent))}</p>
              </div>
              <div>
                <h3 className="font-display text-xl font-semibold text-[#142e48]">{copy.addLesson}</h3>
                <p className="mt-2">{copy.addLessonDetails}</p>
                <dl className="mt-4 divide-y divide-[#d9e4ec] bg-[#f2f6f9] px-4 sm:px-6">
                  {copy.previousOrder.map(({ title, details }) => (
                    <div key={title} className="py-4">
                      <dt className="font-semibold text-[#2b5f8f]">{title}</dt>
                      <dd>{details.replace('{rate}', String(100 - discountPercent))}</dd>
                    </div>
                  ))}
                </dl>
                <SiteLink to="/contact" className="mt-4 inline-flex min-h-11 items-center font-semibold text-[#2b5f8f] underline underline-offset-4">{copy.askSupport}</SiteLink>
              </div>
            </div>
          </div>
        </section>

        <section aria-labelledby="offer-faq" className={contentWidth}>
          <div className="grid gap-6 border-y border-[#d9e4ec] py-12 md:grid-cols-[1fr_1.8fr] md:gap-10 sm:py-16">
            <h2 id="offer-faq" className={headingStyle}>{copy.faqHeading}</h2>
            <div className="divide-y divide-[#d9e4ec]">
              {copy.faq.map(({ question, answer }) => (
                <details key={question} className="group">
                  <summary className="flex min-h-12 cursor-pointer list-none items-center justify-between gap-4 py-3 font-semibold text-[#142e48] [&::-webkit-details-marker]:hidden">
                    {question}<Plus size={18} aria-hidden="true" className="shrink-0 text-[#2b5f8f] group-open:rotate-45" />
                  </summary>
                  <p className="pb-4 leading-7">{answer.replace('{deadline}', writtenDeadline)}</p>
                </details>
              ))}
            </div>
          </div>
          <div className="flex flex-wrap justify-center gap-3 py-10">
            {!ended && <SiteLink to="/booking" className={bookStyle}>{copy.booking}</SiteLink>}
            <SiteLink to="/contact" className="inline-flex min-h-11 items-center rounded-full border border-[#2b5f8f] px-6 py-3 text-sm font-semibold text-[#2b5f8f] hover:bg-[#eff6fb]">{copy.contact}</SiteLink>
          </div>
        </section>
      </main>
      <SiteFooter />
    </div>
  );
}
