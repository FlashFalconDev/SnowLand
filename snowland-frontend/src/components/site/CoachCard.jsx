import React, { forwardRef } from 'react';
import SiteLink from './SiteLink';
import SiteImage from './SiteImage';
import { useSiteLocale } from '../../contexts/SiteLocale';
import { translateCoachLanguages } from '../../utils/siteLocale';

const CoachCard = forwardRef(function CoachCard({ coach, className = '' }, ref) {
  const { t } = useSiteLocale();
  const specialtyText = coach.certificationText || coach.coachType;
  const specialtyClassName = coach.certificationText
    ? "mt-4 text-xs font-semibold leading-relaxed text-[#c2410c]"
    : "mt-4 text-sm font-semibold text-[#4b5563]";
  const cardClassName = `bg-white border border-[#e5e9f2] rounded-sm overflow-hidden text-center shadow-[0_20px_40px_rgba(15,23,42,0.08)] ${coach.slug ? 'transition-transform duration-300 hover:-translate-y-1' : ''} ${className}`;
  const content = (
    <>
      <div className="w-full aspect-[5/4] bg-[#f8fafc]">
        <SiteImage
          src={coach.image}
          alt={coach.alt}
          className="w-full h-full object-cover object-top"
          loading="lazy"
          decoding="async"
          fallback={<div aria-hidden="true" className="flex h-full w-full items-center justify-center bg-[#eef3f8] text-3xl font-semibold text-[#94a3b8] font-display">
            {coach.name?.slice(0, 1)}
          </div>}
        />
      </div>
      <div className="px-8 py-10">
        <h3 className="text-lg font-semibold text-[#1f2937] font-lora">{coach.name}</h3>
        {specialtyText && <p className={specialtyClassName}>{specialtyText}</p>}
        {coach.cardBio && <p className="mt-4 text-sm text-[#6b7280] leading-relaxed">{coach.cardBio}</p>}
        {coach.languages && <p className="mt-4 text-sm font-semibold text-[#64748b]">{translateCoachLanguages(coach.languages, t)}</p>}
      </div>
    </>
  );
  return coach.slug ? (
    <SiteLink ref={ref} to={`/coach/${coach.slug}`} className={cardClassName}>{content}</SiteLink>
  ) : (
    <article ref={ref} className={cardClassName}>{content}</article>
  );
});

export default CoachCard;
