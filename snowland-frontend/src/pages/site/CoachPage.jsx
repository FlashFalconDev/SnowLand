import {useSiteLocale} from '../../contexts/SiteLocale';
import { translateCoachLanguages } from '../../utils/siteLocale';
import React, { forwardRef, useEffect, useRef, useState } from 'react';
import { Link as RouterLink, useParams } from 'react-router-dom';
import SiteLink from '../../components/site/SiteLink';
import SiteFooter from '../../components/site/SiteFooter';
import SiteHeader from '../../components/site/SiteHeader';
import SiteImage from '../../components/site/SiteImage';
import { fetchWebsiteCoaches, websiteCoachDetail } from '../../api/websiteCoaches';

const prefersReducedMotion = () => typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

const CashFadeIn = forwardRef(function CashFadeIn(
  { as: Tag = "div", className = "", delay = 0, style, children, ...props },
  forwardedRef
) {
  const ref = useRef(null);
  const [isVisible, setIsVisible] = useState(
    () => typeof window === "undefined" || typeof IntersectionObserver === "undefined"
  );

  useEffect(() => {
    const node = ref.current;
    if (!node) return;

    if (typeof window === "undefined" || typeof IntersectionObserver === "undefined") return;

    const observer = new IntersectionObserver(
      ([entry]) => {
        if (!entry.isIntersecting) return;
        setIsVisible(true);
        observer.unobserve(node);
      },
      {
        threshold: 0,
        rootMargin: "0px 0px -8% 0px",
      }
    );

    observer.observe(node);

    return () => observer.disconnect();
  }, []);

  const setRefs = (node) => {
    ref.current = node;

    if (typeof forwardedRef === "function") {
      forwardedRef(node);
      return;
    }

    if (forwardedRef && typeof forwardedRef === "object") {
      forwardedRef.current = node;
    }
  };

  const Component = Tag;
  void Component;

  return (
    <Component
      ref={setRefs}
      className={`opacity-0 transition-opacity duration-700 ease-out motion-reduce:opacity-100 motion-reduce:transition-none focus-within:opacity-100 ${
        isVisible ? "opacity-100" : ""
      } ${className}`}
      style={{ transitionDelay: `${delay}ms`, ...style }}
      {...props}
    >
      {children}
    </Component>
  );
});

const CashScrollFade = forwardRef(function CashScrollFade(
  { as: Tag = "div", className = "", delay = 0, style, children, ...props },
  forwardedRef
) {
  const ref = useRef(null);
  const [isVisible, setIsVisible] = useState(
    () => typeof window === "undefined" || typeof IntersectionObserver === "undefined"
  );

  useEffect(() => {
    const node = ref.current;
    if (!node) return;

    if (typeof window === "undefined" || typeof IntersectionObserver === "undefined") return;

    const observer = new IntersectionObserver(
      ([entry]) => {
        setIsVisible(entry.isIntersecting);
      },
      {
        threshold: 0.45,
        rootMargin: "0px 0px -12% 0px",
      }
    );

    observer.observe(node);

    return () => observer.disconnect();
  }, []);

  const setRefs = (node) => {
    ref.current = node;

    if (typeof forwardedRef === "function") {
      forwardedRef(node);
      return;
    }

    if (forwardedRef && typeof forwardedRef === "object") {
      forwardedRef.current = node;
    }
  };

  const Component = Tag;
  void Component;

  return (
    <Component
      ref={setRefs}
      className={`opacity-0 translate-y-4 transition-all duration-700 ease-out motion-reduce:opacity-100 motion-reduce:translate-y-0 motion-reduce:transition-none ${
        isVisible ? "opacity-100 translate-y-0" : ""
      } ${className}`}
      style={{ transitionDelay: `${delay}ms`, ...style }}
      {...props}
    >
      {children}
    </Component>
  );
});

function CashPhotoCarousel({ images, mediaSurfaceClass, mediaShadowClass, label }) {
  const {t} = useSiteLocale();
  const carouselRef = useRef(null);
  const slideRefs = useRef([]);
  const [activeIndex, setActiveIndex] = useState(0);
  const [scrollProgress, setScrollProgress] = useState(0);

  useEffect(() => {
    const node = carouselRef.current;
    if (!node || images.length === 0) return;

    slideRefs.current = slideRefs.current.slice(0, images.length);

    const updateCarouselState = () => {
      const maxScrollLeft = Math.max(node.scrollWidth - node.clientWidth, 0);
      const nextProgress = maxScrollLeft > 0 ? node.scrollLeft / maxScrollLeft : 1;
      const centerPoint = node.scrollLeft + node.clientWidth / 2;
      let nextIndex = 0;

      slideRefs.current.forEach((slide, index) => {
        if (!slide) return;
        const slideStart = slide.offsetLeft;
        const slideEnd = slideStart + slide.offsetWidth;
        if (centerPoint >= slideStart && centerPoint < slideEnd) {
          nextIndex = index;
        }
      });

      setScrollProgress((current) =>
        Math.abs(current - nextProgress) < 0.002 ? current : nextProgress
      );
      setActiveIndex((current) => (current === nextIndex ? current : nextIndex));
    };

    let rafId = 0;
    const requestUpdate = () => {
      if (rafId) return;
      rafId = window.requestAnimationFrame(() => {
        rafId = 0;
        updateCarouselState();
      });
    };

    requestUpdate();
    node.addEventListener("scroll", requestUpdate, { passive: true });
    window.addEventListener("resize", requestUpdate);

    return () => {
      if (rafId) window.cancelAnimationFrame(rafId);
      node.removeEventListener("scroll", requestUpdate);
      window.removeEventListener("resize", requestUpdate);
    };
  }, [images.length]);

  useEffect(() => {
    if (images.length < 2 || prefersReducedMotion()) return;

    const timer = window.setInterval(() => {
      if (prefersReducedMotion()) return;
      const node = carouselRef.current;
      if (!node) return;
      const nextIndex = (activeIndex + 1) % images.length;
      const slide = slideRefs.current[nextIndex];
      if (!slide) return;

      node.scrollTo({
        left: slide.offsetLeft,
        behavior: prefersReducedMotion() ? "auto" : "smooth",
      });
      setActiveIndex(nextIndex);

      const maxScrollLeft = Math.max(node.scrollWidth - node.clientWidth, 0);
      const nextProgress = maxScrollLeft > 0 ? slide.offsetLeft / maxScrollLeft : 1;
      setScrollProgress(nextProgress);
    }, 4800);

    return () => window.clearInterval(timer);
  }, [activeIndex, images.length]);

  const scrollToRelativeIndex = (step) => {
    if (images.length < 2) return;

    const node = carouselRef.current;
    if (!node) return;

    const nextIndex = (activeIndex + step + images.length) % images.length;
    const slide = slideRefs.current[nextIndex];
    if (!slide) return;

    node.scrollTo({
      left: slide.offsetLeft,
      behavior: prefersReducedMotion() ? "auto" : "smooth",
    });
    setActiveIndex(nextIndex);

    const maxScrollLeft = Math.max(node.scrollWidth - node.clientWidth, 0);
    const nextProgress = maxScrollLeft > 0 ? slide.offsetLeft / maxScrollLeft : 1;
    setScrollProgress(nextProgress);
  };

  const handleFrameClick = (event) => {
    const node = carouselRef.current;
    if (!node) return;

    const rect = node.getBoundingClientRect();
    const isRightSide = event.clientX - rect.left >= rect.width / 2;
    scrollToRelativeIndex(isRightSide ? 1 : -1);
  };

  return (
    <div className="space-y-3">
      <div
        role="button"
        tabIndex={0}
        aria-label={label}
        onClick={handleFrameClick}
        onKeyDown={(event) => {
          if (event.key !== "Enter" && event.key !== " ") return;
          event.preventDefault();
          scrollToRelativeIndex(1);
        }}
        className={`overflow-hidden rounded-sm ${mediaSurfaceClass} ${mediaShadowClass} cursor-pointer select-none`}
      >
        <div
          ref={carouselRef}
          className="flex overflow-x-auto snap-x snap-mandatory scroll-smooth motion-reduce:scroll-auto hide-scrollbar"
        >
          {images.map((image, imageIndex) => (
            <figure
              key={`${label}-${imageIndex}`}
              ref={(node) => {
                slideRefs.current[imageIndex] = node;
              }}
              className="flex w-full shrink-0 snap-start overflow-hidden aspect-[495/400]"
            >
              <SiteImage loading="lazy" decoding="async"
                src={image.src}
                alt={image.alt}
                fallbackLabel={t("教練照片準備中")}
                className="block h-full w-full object-cover"
                style={image.objectPosition ? { objectPosition: image.objectPosition } : undefined}
              />
            </figure>
          ))}
        </div>
      </div>
      <div className="mt-2 flex items-center gap-4">
        <div className="relative h-px flex-1 bg-[#d7dde3]">
          <div
            className="absolute left-0 top-0 h-px rounded-full bg-[#2b5f8f] transition-all duration-700 ease-out"
            style={{
              width: `${scrollProgress * 100}%`,
              minWidth: scrollProgress > 0 ? "2px" : "0px",
            }}
          />
        </div>
        <p className="text-[10px] font-semibold tracking-[0.3em] text-[#94a3b8] font-display">
          {String(activeIndex + 1).padStart(2, "0")} / {String(images.length).padStart(2, "0")}
        </p>
      </div>
    </div>
  );
}

function CoachPage() {
  const {t} = useSiteLocale();
  const { slug } = useParams();
  const [coach, setCoach] = useState(null);
  const [coachStatus, setCoachStatus] = useState('loading');
  const [coachRetry, setCoachRetry] = useState(0);
  const isCashLikeCoach = true;
  const coachDetailImage = coach?.detailImage ?? coach?.image;
  const coachVideos = coach?.videos ?? [];
  const coachReviews = coach?.reviews ?? [];
  const coachAbilityTags = coach?.abilityTags ?? null;
  const coachHeroBadges = coach?.heroBadges ?? [];
  const coachTypeTags = coach?.coachType
    ? coach.coachType.split("/").map((tag) => tag.trim()).filter(Boolean)
    : [];
  const coachLanguages = coach?.languages
    ? coach.languages.split("/").map((language) => language.trim()).filter(Boolean)
    : [];
  const coachSections = coach?.sections.filter(section =>
    section.lines.some(line => line.trim()) || section.media?.length || section.lead?.trim()
  ) ?? [];
  const coachExperienceSection = coachSections.find((section) => section.title === "個人經歷") ?? null;
  const coachTeachingSection = coachSections.find((section) => section.title === "教學理念") ?? null;
  const coachIntroSection = coachSections.find((section) => section.title === "自我介紹") ?? null;
  const coachSkiExperienceSection = coachSections.find((section) => section.title === "滑雪經驗") ?? null;
  const coachRenderedSectionTitles = new Set([
    "個人經歷",
    "教學理念",
    "專業證照",
    "自我介紹",
    "滑雪經驗",
    "滑雪證照",
  ]);
  const coachExtraSections = coachSections.filter((section) => !coachRenderedSectionTitles.has(section.title));
  const coachSplitTeachingCards = Boolean(coach?.splitTeachingCards);
  const coachCertificateSection = (() => {
    const professionalSection = coach?.sections.find((section) => section.title === "專業證照") ?? null;
    const skiCertificateSection = coach?.sections.find((section) => section.title === "滑雪證照") ?? null;

    if (!professionalSection && !skiCertificateSection) return null;

    return {
      ...(professionalSection ?? skiCertificateSection),
      media: [
        ...(professionalSection?.media ?? []),
        ...(skiCertificateSection?.media ?? []),
      ],
    };
  })();
  const cashCertificateSection = coachCertificateSection;
  const cashHeroSections = coach?.slug === "lin"
    ? [coachExperienceSection].filter(Boolean)
    : isCashLikeCoach
      ? [coachExperienceSection].filter(Boolean)
      : coachSections.slice(0, 2);
  const heroAbilityTags = coachAbilityTags;
  const cashVideos = coachVideos;
  const cashStudentReviews = coachReviews;
  const cashVideoCarouselRef = useRef(null);
  const cashVideoSlideRefs = useRef([]);
  const cashVideoTargetRef = useRef(null);
  const cashReviewPreviewRefs = useRef({});
  const [cashVideoScrollEdges, setCashVideoScrollEdges] = useState({ atStart: true, atEnd: true });
  const [cashVideoScrollProgress, setCashVideoScrollProgress] = useState(0);
  const [selectedCashReview, setSelectedCashReview] = useState(null);
  const [selectedCashReviewPhoto, setSelectedCashReviewPhoto] = useState(null);
  const reviewDialogRef = useRef(null);
  const reviewPhotoDialogRef = useRef(null);
  useEffect(() => {
    const dialog = selectedCashReviewPhoto ? reviewPhotoDialogRef.current : reviewDialogRef.current;
    if (!dialog) return;
    const previousFocus = document.activeElement;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    const controls = () => [...dialog.querySelectorAll('button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex="0"]')];
    (controls()[0] || dialog).focus();
    const onKeyDown = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        if (selectedCashReviewPhoto) setSelectedCashReviewPhoto(null);
        else setSelectedCashReview(null);
      } else if (event.key === 'Tab') {
        const items = controls();
        const first = items[0] || dialog;
        const last = items[items.length - 1] || dialog;
        if (!dialog.contains(document.activeElement) || (event.shiftKey ? document.activeElement === first : document.activeElement === last)) {
          event.preventDefault();
          (event.shiftKey ? last : first).focus();
        }
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      document.body.style.overflow = previousOverflow;
      if (previousFocus?.isConnected) previousFocus.focus();
    };
  }, [selectedCashReview, selectedCashReviewPhoto]);
  const [cashReviewPaging, setCashReviewPaging] = useState({ slug, page: 1 });
  const [cashReviewHasMoreMap, setCashReviewHasMoreMap] = useState({});
  const cashReviewPage = cashReviewPaging.slug === slug ? cashReviewPaging.page : 1;
  const cashHeadingClass = "text-2xl font-semibold tracking-wide text-[#1f2937] font-display";
  const cashBodyClass = "text-sm md:text-base text-[#475569] leading-relaxed";
  const cashHeroTitleClass = "text-3xl md:text-4xl font-semibold tracking-wide text-[#111827] font-display";
  const pinIcon = (
    <span aria-hidden="true" className="inline-flex items-center text-[0.75rem] leading-none">
      📌
    </span>
  );

  useEffect(() => {
    let active = true;
    setCoach(null);
    setCoachStatus('loading');
    fetchWebsiteCoaches({ includeProfile: true, slug })
      .then((apiCoaches) => {
        if (!active) return;
        const item = apiCoaches.find((entry) => entry.slug === slug);
        setCoach(item ? websiteCoachDetail(item) : null);
        setCoachStatus('ready');
      })
      .catch(() => {
        if (!active) return;
        setCoachStatus('error');
      });

    return () => {
      active = false;
    };
  }, [slug, coachRetry]);
  const cashVideoSlides = cashVideos.map((video) => {
    const videoIdMatch = video.src.match(/(?:v=|\/embed\/|youtu\.be\/|shorts\/)([^?&#/]+)/);
    const videoId = videoIdMatch?.[1] ?? "";

    return {
      ...video,
      videoId,
      thumbnailSrc: videoId ? `https://img.youtube.com/vi/${videoId}/hqdefault.jpg` : "",
      watchUrl: videoId ? `https://www.youtube.com/watch?v=${videoId}` : video.src,
    };
  });
  const cashReviewPageSize = 4;
  const cashReviewPageCount = Math.max(1, Math.ceil(cashStudentReviews.length / cashReviewPageSize));
  const cashReviewCountLabel = t('{count} 則已評價',{count:cashStudentReviews.length});
  const visibleCashStudentReviews = cashStudentReviews.slice(
    (cashReviewPage - 1) * cashReviewPageSize,
    cashReviewPage * cashReviewPageSize
  );
  const cashReviewPageItems = (() => {
    if (cashReviewPageCount <= 5) {
      return Array.from({ length: cashReviewPageCount }, (_, index) => index + 1);
    }

    const items = [1];

    const appendPage = (page) => {
      if (items[items.length - 1] !== page) {
        items.push(page);
      }
    };

    const appendEllipsis = () => {
      if (items[items.length - 1] !== "ellipsis") {
        items.push("ellipsis");
      }
    };

    if (cashReviewPage <= 3) {
      appendPage(2);
      appendPage(3);
      appendEllipsis();
    } else if (cashReviewPage >= cashReviewPageCount - 2) {
      appendEllipsis();
      appendPage(cashReviewPageCount - 2);
      appendPage(cashReviewPageCount - 1);
    } else {
      appendEllipsis();
      appendPage(cashReviewPage - 1);
      appendPage(cashReviewPage);
      appendPage(cashReviewPage + 1);
      appendEllipsis();
    }

    appendPage(cashReviewPageCount);
    return items;
  })();

  useEffect(() => {
    const rafId = window.requestAnimationFrame(() => {
      const nextHasMoreMap = {};

      visibleCashStudentReviews.forEach((review) => {
        const key = `${review.name}-${review.time}`;
        const node = cashReviewPreviewRefs.current[key];
        nextHasMoreMap[key] = Boolean(node && node.scrollHeight > node.clientHeight + 1);
      });

      setCashReviewHasMoreMap((current) => {
        const currentKeys = Object.keys(current);
        const nextKeys = Object.keys(nextHasMoreMap);
        if (
          currentKeys.length === nextKeys.length &&
          nextKeys.every((key) => current[key] === nextHasMoreMap[key])
        ) {
          return current;
        }

        return nextHasMoreMap;
      });
    });

    return () => window.cancelAnimationFrame(rafId);
  }, [cashReviewPage, cashStudentReviews.length, slug, visibleCashStudentReviews]);
  const createTeachingCard = (id, lines) => ({
    id,
    title: coachTeachingSection.title,
    type: "teaching",
    lead: id === "teaching" ? coachTeachingSection.lead || "" : "",
    bgClass: "bg-[#dbe2f0]",
    textClass: "text-[#2b5f8f]",
    bodyClass: "text-[#2b5f8f]",
    metaClass: "text-[#2b5f8f]",
    mediaBorderClass: "border-[#d8e0ee]",
    mediaSurfaceClass: "bg-[#eef3fb]",
    mediaShadowClass: "shadow-[0_14px_32px_rgba(15,23,42,0.08)]",
    media: id === "teaching" ? coachTeachingSection.media : [],
    lines,
  });
  const coachTeachingCards = coachTeachingSection
    ? coachSplitTeachingCards && coachTeachingSection.lines.length > 1
      ? coachTeachingSection.lines.map((line, index) =>
          createTeachingCard(index === 0 ? "teaching" : `teaching-${index + 1}`, [line])
        )
      : [createTeachingCard("teaching", coachTeachingSection.lines)]
    : [];
  const cashCoachStackCards = [
    ...coachTeachingCards,
    coachIntroSection
      ? {
          id: "intro",
          title: coachIntroSection.title,
          type: "intro",
          lead: coachIntroSection.lead || coachIntroSection.lines[0] || "",
          bgClass: "bg-white",
          borderClass: "border-[#d7dde3]",
          textClass: "text-[#1f2937]",
          bodyClass: "text-[#475569]",
          metaClass: "text-[#94a3b8]",
          mediaBorderClass: "border-[#d7dde3]",
          mediaSurfaceClass: "bg-inherit",
          mediaShadowClass: "shadow-[0_14px_32px_rgba(15,23,42,0.08)]",
          media: coachIntroSection?.media ?? [],
          lines: coachIntroSection.lines,
        }
      : null,
    coachSkiExperienceSection
      ? {
          id: "ski-experience",
          title: coachSkiExperienceSection.title,
          type: "ski-experience",
          lead: coachSkiExperienceSection.lead || coachSkiExperienceSection.lines[0] || "",
          bgClass: "bg-[#dbe2f0]",
          borderClass: "border-[#cfd8e8]",
          textClass: "text-[#1f2937]",
          bodyClass: "text-[#475569]",
          metaClass: "text-[#94a3b8]",
          mediaBorderClass: "border-[#cfd8e8]",
          mediaSurfaceClass: "bg-inherit",
          mediaShadowClass: "shadow-[0_14px_32px_rgba(15,23,42,0.08)]",
          media: coachSkiExperienceSection?.media ?? [],
          lines: coachSkiExperienceSection.lines,
        }
      : null,
    ...coachExtraSections.map((section, index) => ({
      id: `extra-${index}`,
      title: section.title,
      type: section.media?.length ? "ski-experience" : "extra",
      lead: section.lead || "",
      bgClass: "bg-[#dbe2f0]",
      borderClass: "border-[#cfd8e8]",
      textClass: "text-[#1f2937]",
      bodyClass: "text-[#475569]",
      metaClass: "text-[#94a3b8]",
      mediaBorderClass: "border-[#cfd8e8]",
      mediaSurfaceClass: "bg-inherit",
      mediaShadowClass: "shadow-[0_14px_32px_rgba(15,23,42,0.08)]",
      media: section.media ?? [],
      lines: section.lines,
    })),
  ].filter(Boolean);
  const cashTeachingCard = coachSplitTeachingCards
    ? null
    : cashCoachStackCards.find((card) => card.id === "teaching") ?? null;
  const cashCoachStackCardsBelowHero = coachSplitTeachingCards
    ? cashCoachStackCards
    : cashCoachStackCards.filter((card) => card.id !== "teaching");

  const renderStackCardMedia = (card) => {
    if (!card.media.length) return null;
    return (
      <CashPhotoCarousel
        images={card.media}
        mediaSurfaceClass={card.mediaSurfaceClass}
        mediaShadowClass={card.mediaShadowClass}
        label={t('{title} 照片，按 Enter 或空白鍵切換',{title:t(card.title)})}
      />
    );
  };

  useEffect(() => {
    cashVideoTargetRef.current = null;
    if (!isCashLikeCoach) return;

    const node = cashVideoCarouselRef.current;
    if (!node) return;

    cashVideoSlideRefs.current = cashVideoSlideRefs.current.slice(0, cashVideoSlides.length);
    let rafId = 0;

    const updateCarouselState = () => {
      rafId = 0;
      const maxScrollLeft = Math.max(node.scrollWidth - node.clientWidth, 0);
      const nextProgress = maxScrollLeft > 0 ? node.scrollLeft / maxScrollLeft : 1;
      if (cashVideoTargetRef.current !== null && Math.abs(node.scrollLeft - cashVideoTargetRef.current) <= 1) {
        cashVideoTargetRef.current = null;
      }
      const edgeLeft = cashVideoTargetRef.current ?? node.scrollLeft;
      const atStart = edgeLeft <= 1;
      const atEnd = edgeLeft >= maxScrollLeft - 1;
      const clampedProgress = Math.min(1, Math.max(0, nextProgress));

      setCashVideoScrollProgress((current) =>
        Math.abs(current - clampedProgress) < 0.002 ? current : clampedProgress
      );
      setCashVideoScrollEdges((current) =>
        current.atStart === atStart && current.atEnd === atEnd ? current : { atStart, atEnd }
      );
    };

    const requestUpdate = () => {
      if (rafId) return;
      rafId = window.requestAnimationFrame(updateCarouselState);
    };

    const rebase = () => {
      cashVideoTargetRef.current = null;
      requestUpdate();
    };
    const motionPreference = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    const rebaseEvents = ["scrollend", "wheel", "pointerdown", "touchmove", "keydown"];
    requestUpdate();
    node.addEventListener("scroll", requestUpdate, { passive: true });
    rebaseEvents.forEach((event) => node.addEventListener(event, rebase, { passive: true }));
    window.addEventListener("resize", rebase);
    motionPreference?.addEventListener("change", rebase);

    return () => {
      if (rafId) window.cancelAnimationFrame(rafId);
      node.removeEventListener("scroll", requestUpdate);
      rebaseEvents.forEach((event) => node.removeEventListener(event, rebase));
      window.removeEventListener("resize", rebase);
      motionPreference?.removeEventListener("change", rebase);
    };
  }, [slug, coach, cashVideoSlides.length, isCashLikeCoach]);

  const scrollCashVideoCarousel = (direction) => {
    const node = cashVideoCarouselRef.current;
    if (!node) return;

    const maxScrollLeft = Math.max(node.scrollWidth - node.clientWidth, 0);
    const currentLeft = node.scrollLeft;
    const viewportLeft = node.getBoundingClientRect().left + node.clientLeft;
    const positions = cashVideoSlideRefs.current.filter(Boolean).map((slide) => {
      const left = slide.getBoundingClientRect().left - viewportLeft + currentLeft;
      return Math.min(maxScrollLeft, Math.max(0, left));
    });
    // Rapid clicks advance from the last command while native scrolling catches up.
    const fromLeft = cashVideoTargetRef.current ?? currentLeft;
    const targetLeft = direction < 0
      ? positions.reverse().find((left) => left < fromLeft - 1) ?? 0
      : positions.find((left) => left > fromLeft + 1) ?? maxScrollLeft;

    cashVideoTargetRef.current = targetLeft;
    setCashVideoScrollEdges({ atStart: targetLeft <= 1, atEnd: targetLeft >= maxScrollLeft - 1 });
    node.scrollTo({
      left: targetLeft,
      behavior: prefersReducedMotion() ? "auto" : "smooth",
    });
  };

  const groupTeachingQuoteBlocks = (lines) => {
    const blocks = [];
    let currentBlock = null;

    const flushBlock = () => {
      if (!currentBlock) return;
      blocks.push(currentBlock);
      currentBlock = null;
    };

    lines.forEach((line) => {
      const match = line.match(/^【([^】]+)】\s*(.*)$/);
      if (match) {
        flushBlock();
        currentBlock = {
          title: match[1],
          paragraphs: match[2] ? [match[2]] : [],
        };
        return;
      }

      if (!currentBlock) {
        currentBlock = {
          title: "",
          paragraphs: [line],
        };
        return;
      }

      currentBlock.paragraphs.push(line);
    });

    flushBlock();
    return blocks;
  };

  const renderTeachingQuoteBlock = (block, prefix, index) => (
    <blockquote
      key={`${prefix}-${index}`}
      className="relative overflow-hidden rounded-sm bg-white px-5 py-5 shadow-[0_10px_30px_rgba(15,23,42,0.04)] md:px-6 md:py-6"
    >
      <span
        aria-hidden="true"
        className="pointer-events-none absolute left-4 top-1 text-5xl leading-none text-[#2b5f8f]/18 font-serif select-none"
      >
        “
      </span>
      <span
        aria-hidden="true"
        className="pointer-events-none absolute bottom-1 right-4 text-5xl leading-none text-[#2b5f8f]/18 font-serif select-none"
      >
        ”
      </span>
      <div className="relative space-y-3 pl-6 pr-6">
        {block.title ? (
          <h3 className="text-lg md:text-xl font-semibold tracking-tight text-[#111827] font-display">
            {block.title}
          </h3>
        ) : null}
        <div className="space-y-3">
          {block.paragraphs.map((paragraph, paragraphIndex) => (
            <p
              key={`${prefix}-${index}-${paragraphIndex}`}
              className="text-sm md:text-base leading-relaxed text-[#475569]"
            >
              {paragraph}
            </p>
          ))}
        </div>
      </div>
    </blockquote>
  );

  const renderTeachingQuoteSection = (section, prefix) => {
    const blocks = groupTeachingQuoteBlocks(section.lines);

    return (
      <div className="space-y-5">
        {blocks.map((block, index) => (
          <CashFadeIn
            key={`${prefix}-${index}`}
            as="div"
            delay={index * 140}
            className="transform-gpu"
          >
            {renderTeachingQuoteBlock(block, prefix, index)}
          </CashFadeIn>
        ))}
      </div>
    );
  };

  const renderReviewParagraphs = (paragraphs, className = "text-sm md:text-base leading-relaxed text-[#334155]") => (
    <div className="space-y-3">
      {paragraphs.map((paragraph, index) => (
        <p key={`${className}-${index}`} className={className}>
          {paragraph}
        </p>
      ))}
    </div>
  );

  const groupStackCardBlocks = (lines) => {
    const blocks = [];
    let currentBlock = null;

    const flushBlock = () => {
      if (!currentBlock) return;
      blocks.push(currentBlock);
      currentBlock = null;
    };

    lines.forEach((line) => {
      const match = line.match(/^【([^】]+)】\s*(.*)$/);
      if (match) {
        flushBlock();
        currentBlock = {
          title: match[1],
          paragraphs: match[2] ? [match[2]] : [],
        };
        return;
      }

      if (!currentBlock) {
        currentBlock = {
          title: "",
          paragraphs: [line],
        };
        return;
      }

      currentBlock.paragraphs.push(line);
    });

    flushBlock();
    return blocks;
  };

  const renderStackCardLines = (card) => {
    const isBulletedList = card.lines.length > 0 && card.lines.every((line) => line.trim().startsWith("•"));
    const stackBlocks = groupStackCardBlocks(card.lines);
    const hasSectionTitles = stackBlocks.some((block) => block.title);

    if (isBulletedList) {
      return (
        <ul className="space-y-3 pl-5 text-left list-disc">
          {card.lines.map((line, lineIndex) => (
            <li
              key={`cash-stack-${card.id}-${lineIndex}`}
              className={`${card.bodyClass} text-sm md:text-base leading-relaxed`}
            >
              {line.replace(/^•\s*/, "")}
            </li>
          ))}
        </ul>
      );
    }

    if (hasSectionTitles) {
      return (
        <div className="space-y-5 pt-4">
          {stackBlocks.map((block, blockIndex) => (
            <div key={`cash-stack-${card.id}-block-${blockIndex}`} className="space-y-3">
              {block.title ? (
                <h4 className="text-lg md:text-xl font-semibold tracking-tight text-brand-orange font-display">
                  {block.title}
                </h4>
              ) : null}
              {block.paragraphs.length > 0 && block.paragraphs.every((line) => line.trim().startsWith("•")) ? (
                <ul className="space-y-3 pl-5 text-left list-disc">
                  {block.paragraphs.map((paragraph, paragraphIndex) => (
                    <li
                      key={`cash-stack-${card.id}-block-${blockIndex}-paragraph-${paragraphIndex}`}
                      className={`${card.bodyClass} text-sm md:text-base leading-relaxed`}
                    >
                      {paragraph.replace(/^•\s*/, "")}
                    </li>
                  ))}
                </ul>
              ) : (
                <div className="space-y-4">
                  {block.paragraphs.map((paragraph, paragraphIndex) => (
                    <p
                      key={`cash-stack-${card.id}-block-${blockIndex}-paragraph-${paragraphIndex}`}
                      className={`${card.bodyClass} text-sm md:text-base leading-relaxed`}
                    >
                      {paragraph}
                    </p>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      );
    }

    return (
      <div className="space-y-4 pt-4">
        {card.lines.map((line, lineIndex) => (
          <p
            key={`cash-stack-${card.id}-${lineIndex}`}
            className={`${card.bodyClass} text-sm md:text-base leading-relaxed`}
          >
            {line}
          </p>
        ))}
      </div>
    );
  };

  if (coachStatus === 'loading' || coachStatus === 'error') {
    return <div className="min-h-screen bg-[#f6f8fb] flex flex-col">
      <SiteHeader forceTransparent forceDarkText forceLogoColor />
      <main className="flex-1 px-6 pt-36 pb-16 text-center text-[#1f2937]" aria-live="polite">
        <h1 className="text-2xl font-semibold">{coachStatus === 'loading' ? t("正在載入教練介紹…") : t("教練介紹載入失敗")}</h1>
        {coachStatus === 'error' && <><p className="mt-4">{t("請稍後重試，不會顯示過期的教練資料。")}</p><button type="button" onClick={() => setCoachRetry(value => value + 1)} className="mt-6 rounded-xl bg-brand-orange px-6 py-3 font-semibold text-white">{t("重新載入")}</button></>}
      </main><SiteFooter />
    </div>;
  }

  if (!coach) {
    return (
      <div className="min-h-screen bg-[#f6f8fb] flex flex-col">
        <SiteHeader forceTransparent forceDarkText forceLogoColor />
        <main className="flex-1 flex items-center justify-center px-6 pt-28 pb-16">
          <div className="text-center">
            <h1 className="text-2xl font-semibold text-[#1f2937] font-display">{t("找不到教練頁面")}</h1>
            <p className="mt-4 text-[#6b7280]">{t("請返回首頁選擇其他教練。")}</p>
            <SiteLink
              to="/"
              className="mt-6 inline-flex items-center justify-center px-6 py-3 rounded-xl bg-brand-orange text-white font-semibold"
            >{t("回到首頁")}</SiteLink>
          </div>
        </main>
        <SiteFooter />
      </div>
    );
  }

  const mainClassName = "pt-28 pb-0 flex-1 w-full";

  return (
    <div className="coach-detail-page min-h-screen bg-[#f6f8fb] flex flex-col">
      <SiteHeader forceTransparent forceDarkText forceLogoColor />
      <main className={mainClassName}>
        {isCashLikeCoach ? (
          <>
            <section className="w-full bg-[#f7f8fa]">
              <div className="max-w-6xl mx-auto px-6 md:px-10 py-10 md:py-16">
                <CashFadeIn as="div" className="flex justify-start">
                  <nav
                    aria-label="breadcrumb"
                    className="text-sm font-semibold text-[#1f2937] font-display"
                  >
                    <div className="inline-flex items-center gap-1">
                      <SiteLink to="/" className="transition-colors hover:text-[#2b5f8f]">{t("首頁")}</SiteLink>
                      <span className="text-[#cbd5e1]">/</span>
                      <SiteLink to="/coach" className="transition-colors hover:text-[#2b5f8f]">{t("教練團隊")}</SiteLink>
                      <span className="text-[#cbd5e1]">/</span>
                      <span className="text-[#1f2937]">{coach.name}</span>
                    </div>
                  </nav>
                </CashFadeIn>

                <div className="mt-8 grid gap-10 lg:grid-cols-[minmax(0,0.92fr)_minmax(0,1.08fr)] items-start">
                  <CashFadeIn
                    as="figure"
                    delay={40}
                    className="overflow-hidden rounded-sm bg-[#e2e8f0] motion-safe:lg:sticky lg:top-24 lg:h-[calc(100svh-12rem)] lg:w-fit lg:max-w-full lg:self-start"
                  >
                    <SiteImage loading="lazy" decoding="async"
                      src={coachDetailImage}
                      alt={coach.name}
                      className="block h-auto w-full object-cover object-top lg:h-full lg:w-auto lg:max-w-none lg:object-contain"
                      fallback={<div role="img" aria-label={t("尚未提供教練照片")} className="flex min-h-64 items-center justify-center px-8 text-[#475569]">{t("教練照片準備中")}</div>}
                    />
                  </CashFadeIn>

                  <CashFadeIn as="div" delay={120} className="space-y-8 text-center lg:pt-10">
                    <div className="space-y-4 max-w-2xl mx-auto">
                      <CashFadeIn as="h1" delay={180} className={cashHeroTitleClass}>
                        {coach.name}
                      </CashFadeIn>
                      {coach.cardBio && <p className={cashBodyClass}>{coach.cardBio}</p>}
                      {!coachSections.some(section => !['專業證照', '滑雪證照'].includes(section.title)) && <p className="text-sm text-[#6b7280]">{t("詳細介紹整理中，課程資訊請以預約頁為準。")}</p>}
                      <CashFadeIn
                        as="p"
                        delay={240}
                        className="flex flex-wrap items-center justify-center gap-4"
                      >
                        {coachTypeTags.map((tag) => {
                          const iconSrc = tag.includes("單板")
                            ? "/coach-images/icon-snowboard.png"
                            : "/coach-images/icon-skiing.png";

                          return (
                            <span
                              key={tag}
                              className="inline-flex h-7 items-center gap-1.5 rounded-full bg-gradient-to-br from-[#2b5f8f] via-[#3c78b6] to-[#5aa6c9] px-3 sm:px-4"
                            >
                              <img
                                src={iconSrc}
                                alt={tag}
                                className="h-4 w-4 object-contain brightness-0 invert"
                                loading="lazy"
                              />
                              <span className="text-[0.7rem] font-semibold tracking-wide text-white">
                                {tag}
                              </span>
                            </span>
                          );
                        })}
                        {coachHeroBadges.map((badge) => (
                          <span
                            key={badge}
                            className="inline-flex h-7 items-center gap-1.5 rounded-full bg-gradient-to-br from-[#2b5f8f] via-[#3c78b6] to-[#5aa6c9] px-3 sm:px-4"
                          >
                            <svg
                              aria-hidden="true"
                              viewBox="0 0 24 24"
                              className="h-4 w-4 shrink-0 text-white"
                              fill="none"
                              stroke="currentColor"
                              strokeWidth="1.8"
                              strokeLinecap="round"
                              strokeLinejoin="round"
                            >
                              <path d="M4 7h3l1.5-2h7L17 7h3a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2z" />
                              <circle cx="12" cy="13" r="3.2" />
                              <path d="M8 7l1-2" />
                            </svg>
                            <span className="text-[0.7rem] font-semibold tracking-wide text-white">
                              {badge}
                            </span>
                          </span>
                        ))}
                      </CashFadeIn>
                      <CashFadeIn
                        as="p"
                        delay={300}
                        className="text-sm md:text-base text-[#475569] leading-relaxed"
                      >
                        {translateCoachLanguages(coachLanguages.join(" / "), t)}
                      </CashFadeIn>
                    </div>

                    {cashHeroSections.map((section) => (
                      (() => {
                        const sectionHasBullets =
                          section.lines.length > 0 &&
                          section.lines.every((line) => line.trim().startsWith("•"));

                        return (
                      <CashFadeIn
                        key={section.title}
                        delay={420}
                        className={`space-y-4 max-w-2xl mx-auto border-t border-[#d7dde3] pt-6 ${
                          section.title === "個人經歷" ? "text-left" : "text-center"
                        }`}
                      >
                        {section.title.trim() && <h3 className={cashHeadingClass}>{t(section.title)}</h3>}
                        {sectionHasBullets || section.title === "個人經歷" ? (
                          <ul className="space-y-3 pl-5 text-left list-disc">
                            {section.lines.map((line, lineIndex) => (
                              <li key={`${section.title}-${lineIndex}`} className={cashBodyClass}>
                                {line.replace(/^•\s*/, "")}
                              </li>
                            ))}
                          </ul>
                        ) : (
                          <div className="space-y-3">
                            {section.lines.map((line, lineIndex) => (
                              <p key={`${section.title}-${lineIndex}`} className={cashBodyClass}>
                                {line}
                              </p>
                            ))}
                          </div>
                        )}
                      </CashFadeIn>
                        );
                      })()
                    ))}

                    {cashTeachingCard ? (
                      <CashFadeIn as="div" delay={520} className="mt-2 max-w-2xl mx-auto">
                        <div
                          className={`overflow-hidden rounded-sm shadow-[0_20px_50px_rgba(15,23,42,0.08)] ${cashTeachingCard.bgClass}`}
                        >
                          <div className="px-6 md:px-8 py-5 md:py-6 space-y-5">
                            <div className="space-y-4">
                              <h3 className={`${cashHeadingClass} ${cashTeachingCard.textClass} text-center`}>
                                {t(cashTeachingCard.title)}
                              </h3>
                              {cashTeachingCard.lead ? (
                                <p className={`${cashTeachingCard.bodyClass} mx-auto max-w-xl text-center`}>
                                  {cashTeachingCard.lead}
                                </p>
                              ) : null}
                            </div>

                            {renderStackCardMedia(cashTeachingCard)}
                            <div className="space-y-5 pt-2">
                              {renderTeachingQuoteSection(
                                { title: cashTeachingCard.title, lines: cashTeachingCard.lines },
                                "cash-hero-teaching"
                              )}
                            </div>
                          </div>
                        </div>
                      </CashFadeIn>
                    ) : null}
                  </CashFadeIn>
                </div>
              </div>
            </section>

            {(cashCertificateSection || heroAbilityTags?.snowboard?.length > 0 || heroAbilityTags?.ski?.length > 0) && <section className="max-w-6xl mx-auto px-6 md:px-10 py-14 md:py-16 border-t border-[#d7dde3]">
              <div
                className={`grid gap-10 ${
                  heroAbilityTags?.snowboard?.length || heroAbilityTags?.ski?.length
                    ? "lg:grid-cols-[minmax(0,0.92fr)_minmax(0,1.08fr)]"
                    : "lg:grid-cols-1"
                } lg:items-start`}
              >
                {cashCertificateSection ? (
                  <CashFadeIn as="div" className="space-y-4">
                    <h2 className={cashHeadingClass}>{t(cashCertificateSection.title)}</h2>
                    <ul className={`space-y-3 ${cashBodyClass}`}>
                      {cashCertificateSection.lines.map((line, index) => (
                        <li key={`cash-cert-${index}`} className="flex gap-2">
                          <span className="shrink-0 text-[#2b5f8f]" aria-hidden="true">
                            ▸
                          </span>
                          <span>{line}</span>
                        </li>
                      ))}
                    </ul>
                  </CashFadeIn>
                ) : null}

                <div className="space-y-6">
                  {heroAbilityTags?.snowboard?.length ? (
                    <CashFadeIn
                      as="div"
                      delay={80}
                      className="rounded-sm bg-white p-5 md:p-6 space-y-5 shadow-[0_10px_30px_rgba(15,23,42,0.04)] transition-colors duration-300 hover:bg-[#eaf4ff]"
                    >
                      <div className="flex flex-col items-center gap-3 text-center">
                        <div className="flex h-14 w-14 items-center justify-center">
                          <img
                            src="/coach-images/icon-snowboard.png"
                            alt="Snowboard icon"
                            className="h-8 w-8 object-contain"
                            loading="lazy"
                          />
                        </div>
                        <h3 className="text-lg md:text-xl font-semibold text-[#1f2937] font-display">{t("Snowboard 單板")}</h3>
                      </div>
                      <div className="flex flex-wrap gap-2">
                        {heroAbilityTags.snowboard.map((tag) => (
                          <span
                            key={`snowboard-${tag}`}
                            className="inline-flex items-center rounded-full border border-[#d7dde3] bg-white px-3 py-1 text-xs md:text-sm font-semibold text-[#475569]"
                          >
                            {tag}
                          </span>
                        ))}
                      </div>
                    </CashFadeIn>
                  ) : null}

                  {heroAbilityTags?.ski?.length ? (
                    <CashFadeIn
                      as="div"
                      delay={160}
                      className="rounded-sm bg-white p-5 md:p-6 space-y-5 shadow-[0_10px_30px_rgba(15,23,42,0.04)] transition-colors duration-300 hover:bg-[#eaf4ff]"
                    >
                      <div className="flex flex-col items-center gap-3 text-center">
                        <div className="flex h-14 w-14 items-center justify-center">
                          <img
                            src="/coach-images/icon-skiing.png"
                            alt="Skiing icon"
                            className="h-8 w-8 object-contain"
                            loading="lazy"
                          />
                        </div>
                        <h3 className="text-lg md:text-xl font-semibold text-[#1f2937] font-display">{t("Ski 雙板")}</h3>
                      </div>
                      <div className="flex flex-wrap gap-2">
                        {heroAbilityTags.ski.map((tag) => (
                          <span
                            key={`ski-${tag}`}
                            className="inline-flex items-center rounded-full border border-[#d7dde3] bg-white px-3 py-1 text-xs md:text-sm font-semibold text-[#475569]"
                          >
                            {tag}
                          </span>
                        ))}
                      </div>
                    </CashFadeIn>
                  ) : null}
                </div>
              </div>
            </section>}

            {cashCoachStackCardsBelowHero.length > 0 ? (
              <section
                className="w-full pt-0 pb-14 md:pb-16 space-y-4 lg:space-y-0"
              >
                {cashCoachStackCardsBelowHero.map((card, index) => {
                  const renderCard = card;
                  const isIntroCard = renderCard.type === "intro";

                  return (
                    <CashFadeIn
                      as="article"
                      key={renderCard.id}
                      delay={index * 160}
                      className="relative w-full"
                      >
                      <div
                        className={`rounded-sm shadow-[0_20px_50px_rgba(15,23,42,0.08)] ${
                          isIntroCard ? "overflow-visible md:overflow-hidden" : "overflow-hidden"
                        } ${renderCard.bgClass}`}
                      >
                        <div className="max-w-6xl mx-auto px-6 md:px-10 py-4 md:py-6">
                          <div className="flex items-center justify-between">
                            <p
                              className={`text-xs font-semibold tracking-[0.35em] uppercase font-display ${renderCard.metaClass}`}
                            >{t("教練介紹")}</p>
                            <p
                              className={`text-xs font-semibold tracking-[0.3em] uppercase font-display ${renderCard.metaClass}`}
                            >
                              {String(index + 1).padStart(2, "0")}
                            </p>
                          </div>

                          {isIntroCard ? (
                            <div className="md:hidden -mx-6 mt-6 bg-white/95 px-6 py-4 shadow-[0_8px_24px_rgba(15,23,42,0.06)]">
                              <div className="space-y-4">
                                <div className="space-y-4">
                                  {renderStackCardMedia(renderCard)}
                                </div>
                                <h3 className={`${cashHeroTitleClass} ${renderCard.textClass}`}>
                                  {t(renderCard.title)}
                                </h3>
                              </div>
                            </div>
                          ) : null}

                          <div
                            className={`grid gap-8 pt-8 md:pt-10 ${
                              renderCard.media.length > 0
                                ? "lg:grid-cols-[0.96fr_1.04fr] lg:gap-12 lg:items-start"
                                : "lg:grid-cols-1"
                            }`}
                          >
                            {renderCard.media.length > 0 ? (
                              <div
                                className={`space-y-4 lg:pt-8 ${
                                  isIntroCard ? "hidden md:block" : ""
                                }`}
                              >
                                {renderStackCardMedia(renderCard)}
                              </div>
                            ) : null}

                            <div className={`${isIntroCard ? "space-y-0 md:space-y-5" : "space-y-4 md:space-y-5"} lg:pt-8`}>
                              <div className={`space-y-4 ${isIntroCard ? 'hidden md:block' : ''}`}>
                                {renderCard.title.trim() && <h3
                                  className={`${cashHeroTitleClass} ${renderCard.textClass} ${
                                    renderCard.type === "teaching" ? "text-center" : ""
                                  }`}
                                >
                                  {t(renderCard.title)}
                                </h3>}
                                {renderCard.type !== "intro" && renderCard.type !== "ski-experience" && renderCard.lead ? (
                                  <p
                                    className={`max-w-xl text-sm md:text-base leading-relaxed ${renderCard.bodyClass} ${
                                      renderCard.type === "teaching" ? "mx-auto text-center" : ""
                                    }`}
                                  >
                                    {renderCard.lead}
                                  </p>
                                ) : null}
                              </div>
                              {renderCard.type === "teaching" ? (
                                <div className="space-y-5 pt-4">
                                  {renderTeachingQuoteSection(
                                    { title: renderCard.title, lines: renderCard.lines },
                                    `cash-stack-${renderCard.id}`
                                  )}
                                </div>
                              ) : (
                                renderStackCardLines(renderCard)
                              )}
                            </div>
                          </div>
                        </div>
                      </div>
                    </CashFadeIn>
                  );
                })}
              </section>
            ) : null}

            {cashVideoSlides.length > 0 ? (
            <section className="max-w-6xl mx-auto px-6 md:px-10 py-14 md:py-16 border-t border-[#d7dde3]">
              <div className="space-y-6">
                <CashFadeIn as="div" className="space-y-3 text-center">
                  <h2 className={cashHeroTitleClass}>{t("影音短片")}</h2>
                </CashFadeIn>
                <CashFadeIn as="div" delay={80} className="flex items-center justify-end gap-4 pt-1">
                  <button
                    type="button"
                    onClick={() => scrollCashVideoCarousel(-1)}
                    disabled={cashVideoScrollEdges.atStart}
                    aria-label={t("上一部影片")}
                    className="inline-flex min-h-11 min-w-11 items-center justify-center text-[#1f2937] transition-colors hover:text-[#2b5f8f] disabled:cursor-not-allowed disabled:text-[#cbd5e1]"
                  >
                    <svg
                      aria-hidden="true"
                      viewBox="0 0 24 24"
                      className="h-6 w-6"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.5"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    >
                      <path d="M15 5l-7 7 7 7" />
                    </svg>
                  </button>
                  <button
                    type="button"
                    onClick={() => scrollCashVideoCarousel(1)}
                    disabled={cashVideoScrollEdges.atEnd}
                    aria-label={t("下一部影片")}
                    className="inline-flex min-h-11 min-w-11 items-center justify-center text-[#1f2937] transition-colors hover:text-[#2b5f8f] disabled:cursor-not-allowed disabled:text-[#cbd5e1]"
                  >
                    <svg
                      aria-hidden="true"
                      viewBox="0 0 24 24"
                      className="h-6 w-6"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.5"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    >
                      <path d="M9 5l7 7-7 7" />
                    </svg>
                  </button>
                </CashFadeIn>
              </div>

              <div className="mt-8">
                <CashFadeIn
                  as="div"
                  ref={cashVideoCarouselRef}
                  className="flex gap-4 overflow-x-auto snap-x snap-mandatory scroll-smooth motion-reduce:scroll-auto hide-scrollbar"
                >
                  {cashVideoSlides.map((video, index) => (
                    <CashFadeIn
                      as="a"
                      key={video.src}
                      ref={(node) => {
                        cashVideoSlideRefs.current[index] = node;
                      }}
                      delay={index * 80}
                      data-cash-video-slide
                      href={video.watchUrl}
                      target="_blank"
                      rel="noreferrer"
                      className="group shrink-0 snap-start w-[calc((100%-1rem)/2)] lg:w-[calc((100%-4.5rem)/4)]"
                    >
                      <article className="space-y-3">
                        <div className="relative overflow-hidden rounded-sm bg-black">
                          <div className="relative aspect-video">
                            <img
                              src={video.thumbnailSrc}
                              alt={video.title}
                              className="h-full w-full object-cover transition-transform duration-700 group-hover:scale-[1.03]"
                              loading="lazy"
                            />
                            <div className="absolute inset-0 flex items-center justify-center">
                              <span className="flex h-12 w-12 items-center justify-center rounded-full border border-white/85 bg-black/30 text-white">
                                <span className="ml-0.5 text-lg leading-none" aria-hidden="true">
                                  ▶
                                </span>
                              </span>
                            </div>
                          </div>
                        </div>
                        <p className="line-clamp-2 text-sm md:text-base font-semibold leading-relaxed text-[#1f2937]">
                          {video.title}
                        </p>
                      </article>
                    </CashFadeIn>
                  ))}
                </CashFadeIn>

                <div className="mt-8 flex items-center gap-4">
                  <div className="relative h-px flex-1 overflow-hidden bg-[#d7dde3]">
                    <div
                      className="absolute left-0 top-0 h-px rounded-full bg-[#2b5f8f] transition-all duration-700 ease-out"
                      style={{
                        width: `${cashVideoScrollProgress * 100}%`,
                        minWidth: cashVideoScrollProgress > 0 ? "2px" : "0px",
                      }}
                    />
                  </div>
                </div>
              </div>
            </section>

            ) : null}

            <section className="bg-[#eef3f8]">
              <div className="max-w-6xl mx-auto px-6 md:px-10 py-14 md:py-16 space-y-8">
                <CashFadeIn as="div" className="space-y-4 text-center">
                  <h2 className={cashHeroTitleClass}>{t("學員評價")}</h2>
                  {cashStudentReviews.length > 0 ? (
                    <div className="flex flex-col items-center gap-2">
                      <div className="flex items-center gap-1 text-[#f5c542]">
                        {Array.from({ length: 5 }).map((_, starIndex) => (
                          <svg
                            key={`review-summary-star-${starIndex}`}
                            viewBox="0 0 24 24"
                            className="h-5 w-5 md:h-6 md:w-6"
                            fill="currentColor"
                            aria-hidden="true"
                          >
                            <path d="M12 17.27L18.18 21l-1.64-7.03L22 9.24l-7.19-.61L12 2 9.19 8.63 2 9.24l5.46 4.73L5.82 21z" />
                          </svg>
                        ))}
                      </div>
                      <div className="flex items-baseline gap-2 text-[#1f2937] font-display">
                        <span className="text-sm md:text-base font-semibold tracking-[0.18em] uppercase">
                          {cashReviewCountLabel}
                        </span>
                      </div>
                    </div>
                  ) : null}
                </CashFadeIn>

                {cashStudentReviews.length > 0 ? (
                  <>
                    <div className="grid gap-4 md:gap-6 lg:grid-cols-2">
                      {visibleCashStudentReviews.map((review, index) => (
                        <CashFadeIn
                          as="article"
                          key={`${review.name}-${review.time}`}
                          delay={index * 90}
                          role="button"
                          tabIndex={0}
                          onClick={() => setSelectedCashReview(review)}
                          onKeyDown={(event) => {
                            if (event.key !== "Enter" && event.key !== " ") return;
                            event.preventDefault();
                            setSelectedCashReview(review);
                          }}
                          className="group relative h-[260px] overflow-hidden rounded-sm border border-[#d7dde3] bg-white p-0 text-left shadow-[0_12px_30px_rgba(15,23,42,0.05)] transition-transform duration-300 hover:-translate-y-0.5 focus:outline-none focus-visible:ring-2 focus-visible:ring-[#2b5f8f]/40 md:h-[280px]"
                        >
                          <div className="pointer-events-none absolute right-4 top-4 flex items-center gap-0.5 text-[#f5c542] md:right-5 md:top-5">
                            {Array.from({ length: 5 }).map((_, starIndex) => (
                              <span key={`review-star-${review.name}-${starIndex}`} aria-hidden="true">
                                <svg
                                  viewBox="0 0 24 24"
                                  className="h-4 w-4 md:h-[18px] md:w-[18px]"
                                  fill="currentColor"
                                  aria-hidden="true"
                                >
                                  <path d="M12 17.27L18.18 21l-1.64-7.03L22 9.24l-7.19-.61L12 2 9.19 8.63 2 9.24l5.46 4.73L5.82 21z" />
                                </svg>
                              </span>
                            ))}
                          </div>
                          <div className="flex h-full min-h-0 flex-col gap-3 overflow-hidden p-5 md:gap-4 md:p-6">
                            <div className="flex items-start gap-4 pr-24 md:pr-28">
                              <div className="flex h-12 w-12 shrink-0 items-center justify-center rounded-full bg-gradient-to-br from-[#2b5f8f] via-[#3c78b6] to-[#5aa6c9] text-sm font-semibold text-white">
                                {review.name.slice(0, 1)}
                              </div>
                              <div className="min-w-0 flex-1">
                                <div className="flex flex-wrap items-center gap-2">
                                  <h3 className="text-base font-semibold text-[#111827] font-display">
                                    {review.name}
                                  </h3>
                                  <span className="inline-flex items-center gap-1 text-xs font-semibold tracking-[0.2em] uppercase text-[#94a3b8]">
                                    <span>{review.time}</span>
                                    {review.pinned ? (
                                      <span className="inline-flex items-center text-[#2b5f8f]" aria-label={t("釘選")}>
                                        {pinIcon}
                                      </span>
                                    ) : null}
                                  </span>
                                </div>
                              </div>
                            </div>

                            <div className="space-y-2">
                              <p
                                ref={(node) => {
                                  const key = `${review.name}-${review.time}`;
                                  if (node) {
                                    cashReviewPreviewRefs.current[key] = node;
                                    return;
                                  }

                                  delete cashReviewPreviewRefs.current[key];
                                }}
                                className="line-clamp-3 text-sm md:text-base leading-relaxed text-[#334155]"
                              >
                                {review.paragraphs.join(" ")}
                              </p>
                              {cashReviewHasMoreMap[`${review.name}-${review.time}`] ? (
                                <p className="text-xs font-semibold tracking-[0.25em] uppercase text-[#94a3b8] font-lora leading-none">
                                  {t('查看完整評價')}
                                </p>
                              ) : null}
                            </div>

                            {review.photos?.length ? (
                              <div className="pt-2">
                                <div className="flex flex-wrap gap-2">
                                  {review.photos.map((photo, photoIndex) => (
                                    <button
                                      key={`${review.name}-photo-${photoIndex}`}
                                      type="button"
                                      onClick={(event) => {
                                        event.stopPropagation();
                                        setSelectedCashReviewPhoto({
                                          src: photo.src,
                                          alt: photo.alt ?? t('{name} 評價照片 {number}',{name:review.name,number:photoIndex+1}),
                                        });
                                      }}
                                      className="h-11 w-11 overflow-hidden rounded-sm border border-[#d7dde3] bg-[#f8fafc] shadow-sm transition-transform duration-200 hover:-translate-y-0.5 hover:shadow-md md:h-12 md:w-12"
                                      aria-label={t('放大 {name} 的評價照片 {number}',{name:review.name,number:photoIndex+1})}
                                    >
                                      <img
                                        src={photo.src}
                                        alt={photo.alt ?? t('{name} 評價照片 {number}',{name:review.name,number:photoIndex+1})}
                                        className="h-full w-full object-cover"
                                        loading="lazy"
                                      />
                                    </button>
                                  ))}
                                </div>
                              </div>
                            ) : null}
                          </div>
                        </CashFadeIn>
                      ))}
                    </div>

                    <div className="mt-2 flex flex-wrap items-center justify-center gap-4">
                      <button
                        type="button"
                        onClick={() => setCashReviewPaging({ slug, page: Math.max(1, cashReviewPage - 1) })}
                        disabled={cashReviewPage === 1}
                        aria-label={t("上一頁評價")}
                        className="inline-flex min-h-11 min-w-11 items-center justify-center text-[#1f2937] transition-colors hover:text-[#2b5f8f] disabled:cursor-not-allowed disabled:text-[#cbd5e1]"
                      >
                        <svg
                          aria-hidden="true"
                          viewBox="0 0 24 24"
                          className="h-6 w-6"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="1.5"
                          strokeLinecap="round"
                          strokeLinejoin="round"
                        >
                          <path d="M15 5l-7 7 7 7" />
                        </svg>
                      </button>

                      <div className="flex max-w-full flex-wrap items-center justify-center gap-2 text-[10px] font-semibold tracking-[0.3em] text-[#94a3b8] font-display">
                        {cashReviewPageItems.map((item, index) => {
                          if (item === "ellipsis") {
                            return (
                              <span key={`review-page-ellipsis-${index}`} className="px-1 text-[#cbd5e1]">
                                ...
                              </span>
                            );
                          }

                          return (
                            <button
                              key={`review-page-${item}`}
                              type="button"
                              onClick={() => setCashReviewPaging({ slug, page: item })}
                              aria-current={cashReviewPage === item ? "page" : undefined}
                              aria-label={t('評價第 {number} 頁',{number:item})}
                              className={`min-h-11 min-w-11 transition-colors ${
                                cashReviewPage === item ? "text-[#1f2937]" : "text-[#94a3b8] hover:text-[#2b5f8f]"
                              }`}
                            >
                              {String(item).padStart(2, "0")}
                            </button>
                          );
                        })}
                      </div>

                      <button
                        type="button"
                        onClick={() => setCashReviewPaging({ slug, page: Math.min(cashReviewPageCount, cashReviewPage + 1) })}
                        disabled={cashReviewPage === cashReviewPageCount}
                        aria-label={t("下一頁評價")}
                        className="inline-flex min-h-11 min-w-11 items-center justify-center text-[#1f2937] transition-colors hover:text-[#2b5f8f] disabled:cursor-not-allowed disabled:text-[#cbd5e1]"
                      >
                        <svg
                          aria-hidden="true"
                          viewBox="0 0 24 24"
                          className="h-6 w-6"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="1.5"
                          strokeLinecap="round"
                          strokeLinejoin="round"
                        >
                          <path d="M9 5l7 7-7 7" />
                        </svg>
                      </button>
                    </div>
                  </>
                ) : (
                  <CashFadeIn
                    as="div"
                    className="mx-auto flex max-w-2xl flex-col items-center gap-5 rounded-sm border border-dashed border-[#cfd8e8] bg-white px-6 py-10 text-center shadow-[0_12px_30px_rgba(15,23,42,0.04)]"
                  >
                    <p className="text-base md:text-lg leading-relaxed text-[#475569]">{t("尚未有評價，立即登入為您喜歡的教練留下評價")}</p>
                    <SiteLink
                      to="/membership"
                      className="inline-flex items-center justify-center rounded-full bg-[#a8d8f4] px-6 py-3 text-sm font-semibold text-[#1f3a57] shadow-[0_12px_30px_rgba(43,95,143,0.14)] transition-colors duration-200 hover:bg-[#94cdee]"
                    >{t("會員登入")}</SiteLink>
                  </CashFadeIn>
                )}
              </div>
            </section>

            {selectedCashReview ? (
              <div
                className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 px-4 py-8"
                role="dialog"
                aria-modal="true"
                aria-label={t("學員評價詳情")}
                ref={reviewDialogRef}
                tabIndex={-1}
                onClick={() => setSelectedCashReview(null)}
              >
                <button
                  type="button"
                  className="absolute right-4 top-4 inline-flex min-h-11 min-w-11 items-center justify-center rounded-full bg-white/10 px-3 py-2 text-sm font-semibold text-white backdrop-blur transition-colors hover:bg-white/20"
                  onClick={() => setSelectedCashReview(null)}
                >{t("關閉")}</button>
                <div
                  className="max-h-[88vh] w-full max-w-3xl overflow-hidden rounded-sm bg-white text-left shadow-[0_24px_80px_rgba(0,0,0,0.45)]"
                  onClick={(event) => event.stopPropagation()}
                >
                  <article className="max-h-[88vh] overflow-y-auto p-5 md:p-7">
                    <div className="flex items-start gap-4">
                      <div className="flex h-14 w-14 shrink-0 items-center justify-center rounded-full bg-gradient-to-br from-[#2b5f8f] via-[#3c78b6] to-[#5aa6c9] text-base font-semibold text-white">
                        {selectedCashReview.name.slice(0, 1)}
                      </div>
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <h3 className="text-xl font-semibold text-[#111827] font-display">
                            {selectedCashReview.name}
                          </h3>
                          <span className="inline-flex items-center gap-1 text-xs font-semibold tracking-[0.2em] uppercase text-[#94a3b8]">
                            <span>{selectedCashReview.time}</span>
                            {selectedCashReview.pinned ? (
                              <span className="inline-flex items-center text-[#2b5f8f]" aria-label={t("釘選")}>
                                {pinIcon}
                              </span>
                            ) : null}
                          </span>
                        </div>
                      </div>
                    </div>

                    <div className="mt-6 space-y-4">
                      {renderReviewParagraphs(
                        selectedCashReview.paragraphs,
                        "text-base md:text-lg leading-relaxed text-[#334155] whitespace-pre-line"
                      )}
                    </div>

                    {selectedCashReview.photos?.length ? (
                      <div className="mt-7 grid grid-cols-3 gap-3 sm:grid-cols-4 md:grid-cols-5">
                        {selectedCashReview.photos.map((photo, photoIndex) => (
                          <button
                            key={`${selectedCashReview.name}-modal-photo-${photoIndex}`}
                            type="button"
                            onClick={() =>
                              setSelectedCashReviewPhoto({
                                src: photo.src,
                                alt: photo.alt ?? t('{name} 評價照片 {number}',{name:selectedCashReview.name,number:photoIndex+1}),
                              })
                            }
                            className="aspect-square overflow-hidden rounded-sm border border-[#d7dde3] bg-[#f8fafc]"
                            aria-label={t('放大 {name} 的評價照片 {number}',{name:selectedCashReview.name,number:photoIndex+1})}
                          >
                            <img
                              src={photo.src}
                              alt={photo.alt ?? t('{name} 評價照片 {number}',{name:selectedCashReview.name,number:photoIndex+1})}
                              className="h-full w-full object-cover"
                              loading="lazy"
                            />
                          </button>
                        ))}
                      </div>
                    ) : null}
                  </article>
                </div>
              </div>
            ) : null}

            {selectedCashReviewPhoto ? (
              <div
                className="fixed inset-0 z-[60] flex items-center justify-center bg-black/80 px-4 py-8"
                role="dialog"
                aria-modal="true"
                aria-label={t("評價照片預覽")}
                ref={reviewPhotoDialogRef}
                tabIndex={-1}
                onClick={() => setSelectedCashReviewPhoto(null)}
              >
                <button
                  type="button"
                  className="absolute right-4 top-4 inline-flex min-h-11 min-w-11 items-center justify-center rounded-full bg-white/10 px-3 py-2 text-sm font-semibold text-white backdrop-blur transition-colors hover:bg-white/20"
                  onClick={() => setSelectedCashReviewPhoto(null)}
                >{t("關閉")}</button>
                <button
                  type="button"
                  className="max-h-[85vh] max-w-[92vw] overflow-hidden rounded-sm bg-white shadow-[0_24px_80px_rgba(0,0,0,0.45)]"
                  onClick={(event) => event.stopPropagation()}
                >
                  <img loading="lazy" decoding="async"
                    src={selectedCashReviewPhoto.src}
                    alt={selectedCashReviewPhoto.alt}
                    className="block max-h-[85vh] max-w-[92vw] object-contain"
                  />
                </button>
              </div>
            ) : null}
          </>
        ) : null}
      </main>
      <SiteFooter />
    </div>
  );
}

export default CoachPage;
