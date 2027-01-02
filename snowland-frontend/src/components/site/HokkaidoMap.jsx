import {useSiteLocale} from '../../contexts/SiteLocale';
import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import SiteLink from './SiteLink';

const markerPositions = {
  kamui: { left: "42.83%", top: "47.37%" },
  asahikawasantapresentpark: { left: "43.9%", top: "49.2%" },
  furano: { left: "43.8%", top: "55.2%" },
  pippu: { left: "44.2%", top: "44.8%" },
  canmore: { left: "46.2%", top: "48.2%" },
  tomamu: { left: "46.93%", top: "60.77%" },
  sahoro: { left: "48.49%", top: "58.34%" },
  "mt-racey": { left: "40.35%", top: "61.45%" },
  "sapporo-kokusai": { left: "34.68%", top: "60.29%" },
  teine: { left: "33.34%", top: "60.98%" },
  kiroro: { left: "31.94%", top: "60.98%" },
  onze: { left: "31.9%", top: "58.6%" },
  asari: { left: "32.7%", top: "60.2%" },
  rusutsu: { left: "31.77%", top: "67.61%" },
  "niseko-annupuri": { left: "29.27%", top: "65.35%" },
};

const markerHitRadius = 22;

function HokkaidoMap({ resorts, initialActiveSlug }) {
  const {t, locale} = useSiteLocale();
  const preferredSlug = useMemo(() => (
    resorts.some((resort) => resort.slug === initialActiveSlug)
      ? initialActiveSlug
      : resorts[0]?.slug ?? null
  ), [resorts, initialActiveSlug]);
  const [activeSlug, setActiveSlug] = useState(() => preferredSlug);
  const [isCardVisible, setIsCardVisible] = useState(false);
  const [linePoints, setLinePoints] = useState(null);
  const [mapScale, setMapScale] = useState(1);
  const [mapTranslate, setMapTranslate] = useState({ x: 0, y: 0 });
  const [chooser, setChooser] = useState(null);
  const chooserId = useId();
  const chooserRef = useRef(null);
  const mapRef = useRef(null);
  const cardRef = useRef(null);
  const markerRefs = useRef({});
  const pointerPosition = useRef(null);
  const pressStart = useRef(null);
  const pinchStateRef = useRef({
    initialDistance: 0,
    initialScale: 1,
    initialCenter: null,
    initialTranslate: { x: 0, y: 0 },
  });
  const activeResort = useMemo(
    () => resorts.find((resort) => resort.slug === activeSlug),
    [activeSlug, resorts]
  );
  const activeRoute = activeResort?.detailRoute;
  const mapOrigin = useMemo(() => {
    const points = resorts
      .map((resort) => markerPositions[resort.slug])
      .filter(Boolean)
      .map((position) => {
        const left = Number.parseFloat(position.left);
        const top = Number.parseFloat(position.top);
        if (Number.isNaN(left) || Number.isNaN(top)) {
          return null;
        }
        return { left, top };
      })
      .filter(Boolean);
    if (!points.length) {
      return "center";
    }
    const bounds = points.reduce(
      (acc, point) => ({
        minLeft: Math.min(acc.minLeft, point.left),
        maxLeft: Math.max(acc.maxLeft, point.left),
        minTop: Math.min(acc.minTop, point.top),
        maxTop: Math.max(acc.maxTop, point.top),
      }),
      { minLeft: Infinity, maxLeft: -Infinity, minTop: Infinity, maxTop: -Infinity }
    );
    const centerLeft = (bounds.minLeft + bounds.maxLeft) / 2;
    const centerTop = (bounds.minTop + bounds.maxTop) / 2;
    return `${centerLeft}% ${centerTop}%`;
  }, [resorts]);

  const closeChooser = useCallback((focusSlug = chooser?.triggerSlug) => {
    markerRefs.current[focusSlug]?.focus({ preventScroll: true });
    setChooser(null);
  }, [chooser]);

  useEffect(() => {
    if (!chooser || !chooserRef.current) return;
    chooserRef.current.querySelector("li button")?.focus({ preventScroll: true });
    chooserRef.current.scrollIntoView({ block: "nearest" });
    const handleEscape = (event) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      closeChooser();
    };
    document.addEventListener("keydown", handleEscape);
    return () => document.removeEventListener("keydown", handleEscape);
  }, [chooser, closeChooser]);

  // The names in an open list belong to the language it was opened in.
  useEffect(() => setChooser(null), [locale]);

  const handleMapClick = (event) => {
    // Touch click coordinates can be adjusted to an adjacent interactive element.
    const { clientX, clientY } = pointerPosition.current ?? event;
    pointerPosition.current = null;
    const start = pressStart.current;
    pressStart.current = null;
    // Releasing a mouse drag also fires a click on the map; only a press in place selects.
    if (start && Math.hypot(clientX - start.x, clientY - start.y) > 6) return;
    if (cardRef.current?.contains(event.target)) return;
    const control = event.target.closest("button, a");
    if (event.detail === 0 || (control && !control.dataset.resortMarker)) return;

    // Use the displayed pin centers so this follows the existing zoom and pan.
    const nearby = resorts.filter(({ slug }) => {
      const pin = markerRefs.current[slug];
      if (!pin) return false;
      const { left, top, width, height } = pin.getBoundingClientRect();
      return Math.hypot(clientX - (left + width / 2), clientY - (top + height / 2)) <= markerHitRadius;
    });
    if (nearby.length > 1) {
      setChooser({ resorts: nearby, triggerSlug: control?.dataset.resortMarker ?? nearby[0].slug });
    } else {
      setChooser(null);
      if (nearby.length === 1) {
        const { slug } = nearby[0];
        // With the list open no card is showing, so picking the selected marker shows it again.
        setActiveSlug((current) => current === slug && !chooser ? null : slug);
      }
    }
  };

  useEffect(() => {
    if (preferredSlug) {
      setActiveSlug(preferredSlug);
    }
  }, [preferredSlug]);

  useEffect(() => {
    if (!activeResort) {
      setIsCardVisible(false);
      return;
    }
    const timer = setTimeout(() => setIsCardVisible(true), 160);
    return () => clearTimeout(timer);
  }, [activeResort]);

  useEffect(() => {
    const updateLine = () => {
      const container = mapRef.current;
      const marker = activeSlug ? markerRefs.current[activeSlug] : null;
      const card = cardRef.current;
      if (!container || !marker || !card || window.innerWidth < 768) {
        setLinePoints(null);
        return;
      }
      const containerRect = container.getBoundingClientRect();
      const markerRect = marker.getBoundingClientRect();
      const cardRect = card.getBoundingClientRect();
      const startX = markerRect.left - containerRect.left + markerRect.width / 2;
      const startY = markerRect.top - containerRect.top + markerRect.height / 2;
      const endX = cardRect.left - containerRect.left;
      const endY = cardRect.top - containerRect.top + cardRect.height / 2;
      setLinePoints({ startX, startY, endX, endY });
    };

    updateLine();
    if (!activeResort || !isCardVisible) {
      setLinePoints(null);
      return undefined;
    }
    window.addEventListener("resize", updateLine);
    window.addEventListener("scroll", updateLine, { passive: true });
    return () => {
      window.removeEventListener("resize", updateLine);
      window.removeEventListener("scroll", updateLine);
    };
  }, [activeResort, activeSlug, isCardVisible, chooser, mapScale, mapTranslate]);

  const handleTouchStart = (event) => {
    if (event.touches.length !== 2) {
      return;
    }
    event.preventDefault();
    const [touchA, touchB] = event.touches;
    const distance = Math.hypot(touchB.clientX - touchA.clientX, touchB.clientY - touchA.clientY);
    const centerX = (touchA.clientX + touchB.clientX) / 2;
    const centerY = (touchA.clientY + touchB.clientY) / 2;
    setChooser(null);
    pinchStateRef.current = {
      initialDistance: distance,
      initialScale: mapScale,
      initialCenter: { x: centerX, y: centerY },
      initialTranslate: mapTranslate,
    };
  };

  const handleTouchMove = (event) => {
    if (event.touches.length !== 2) {
      return;
    }
    event.preventDefault();
    const [touchA, touchB] = event.touches;
    const distance = Math.hypot(touchB.clientX - touchA.clientX, touchB.clientY - touchA.clientY);
    const centerX = (touchA.clientX + touchB.clientX) / 2;
    const centerY = (touchA.clientY + touchB.clientY) / 2;
    const { initialDistance, initialScale, initialCenter, initialTranslate } = pinchStateRef.current;
    if (!initialDistance || !initialCenter) {
      return;
    }
    const nextScale = Math.max(1, initialScale * (distance / initialDistance));
    const deltaX = centerX - initialCenter.x;
    const deltaY = centerY - initialCenter.y;
    setMapScale(nextScale);
    setMapTranslate({
      x: initialTranslate.x + deltaX,
      y: initialTranslate.y + deltaY,
    });
  };

  const handleTouchEnd = () => {
    pinchStateRef.current = {
      initialDistance: 0,
      initialScale: mapScale,
      initialCenter: null,
      initialTranslate: mapTranslate,
    };
  };

  const adjustMapScale = (delta) => {
    setChooser(null);
    setMapScale((current) => {
      const nextScale = Math.max(1, current + delta);
      return nextScale;
    });
  };

  return (
    <div
      ref={mapRef}
      className="relative w-full rounded-sm border-0 bg-transparent"
    >
      <div
        className="relative aspect-[16/9] w-full overflow-hidden rounded-sm bg-transparent"
        onClick={handleMapClick}
        onPointerDown={({ clientX, clientY, pointerType }) => {
          pointerPosition.current = null;
          pressStart.current = pointerType === "touch" ? null : { x: clientX, y: clientY };
        }}
        onPointerUp={(event) => {
          if (event.isPrimary) {
            const { clientX, clientY } = event;
            pointerPosition.current = { clientX, clientY };
          }
        }}
        onPointerCancel={() => {
          pointerPosition.current = null;
          pressStart.current = null;
        }}
        onTouchStart={handleTouchStart}
        onTouchMove={handleTouchMove}
        onTouchEnd={handleTouchEnd}
        onTouchCancel={handleTouchEnd}
        style={{ touchAction: "none" }}
      >
        <div className="absolute right-4 top-4 z-30 flex flex-col gap-3">
          <button
            type="button"
            onClick={() => adjustMapScale(0.2)}
            className="flex h-12 w-12 items-center justify-center bg-white/90 text-[#2b5f8f] transition-transform duration-200 hover:scale-105"
            aria-label={t("放大地圖")}
          >
            <svg
              viewBox="0 0 24 24"
              className="h-9 w-9"
              aria-hidden="true"
              focusable="false"
            >
              <path
                d="M12 5V19M5 12H19"
                fill="none"
                stroke="currentColor"
                strokeWidth="1"
                strokeLinecap="round"
              />
            </svg>
          </button>
          <button
            type="button"
            onClick={() => adjustMapScale(-0.2)}
            className="flex h-12 w-12 items-center justify-center bg-white/90 text-[#2b5f8f] transition-transform duration-200 hover:scale-105"
            aria-label={t("縮小地圖")}
          >
            <svg
              viewBox="0 0 24 24"
              className="h-9 w-9"
              aria-hidden="true"
              focusable="false"
            >
              <path
                d="M5 12H19"
                fill="none"
                stroke="currentColor"
                strokeWidth="1"
                strokeLinecap="round"
              />
            </svg>
          </button>
        </div>
        <div
          className="absolute inset-0"
          style={{
            transform: `translate(${mapTranslate.x}px, ${mapTranslate.y}px) scale(${mapScale})`,
            transformOrigin: mapOrigin,
            touchAction: "none",
          }}
        >
          <img loading="lazy" decoding="async"
            src={encodeURI("/Course/Hokkaido map-ski-resorts.svg")}
            alt="Hokkaido map"
            className="absolute inset-0 h-full w-full object-contain opacity-80"
          />
          <div className="pointer-events-none absolute inset-0 text-sm md:text-base font-semibold tracking-[0.2em] text-[#2b5f8f] font-display">
            <span className="absolute left-[22%] top-[14%] md:left-[18%] md:top-[18%] md:translate-x-[100px]">{t("道北")}</span>
            <span className="absolute right-[20%] top-[30%] md:right-[18%] md:top-[32%] md:-translate-x-[200px]">{t("道東")}</span>
            <span className="absolute left-[26%] bottom-[20%] translate-x-[40px] translate-y-[10px] md:left-[28%] md:bottom-[18%] md:translate-x-[100px] md:translate-y-0">{t("道央")}</span>
            <span className="absolute left-[10%] bottom-[8%] md:left-[6%] md:bottom-[10%] md:translate-x-[100px]">{t("道南")}</span>
          </div>
          <div className="absolute inset-0 bg-transparent" />
          {resorts.map((resort) => {
            const position = markerPositions[resort.slug] || { left: "50%", top: "50%" };
            const isActive = resort.slug === activeSlug;

            return (
              <button
                key={resort.slug}
                type="button"
                data-resort-marker={resort.slug}
                onClick={(event) => {
                  if (event.detail !== 0) return;
                  setChooser(null);
                  setActiveSlug((slug) => (slug === resort.slug ? null : resort.slug));
                }}
                ref={(node) => {
                  markerRefs.current[resort.slug] = node;
                }}
                className={`absolute z-10 flex h-4 w-4 md:h-5 md:w-5 -translate-x-1/2 -translate-y-1/2 items-center justify-center border-0 transition-all duration-200 ${
                  isActive
                    ? "text-[#f06150] drop-shadow-[0_0_10px_rgba(240,97,80,0.45)]"
                    : "text-[#f06150] drop-shadow-[0_6px_12px_rgba(240,97,80,0.35)] hover:scale-105"
                }`}
                style={{ left: position.left, top: position.top }}
                aria-pressed={isActive}
                aria-label={t('雪場地圖標記：{name}',{name:resort.nameChinese})}
              >
                {isActive && (
                  <span className="absolute inset-0 rounded-full bg-current opacity-25 animate-ping" />
                )}
                <svg
                  viewBox="0 0 24 24"
                  className={`h-full w-full transition-transform duration-200 ${isActive ? "scale-110" : ""}`}
                  aria-hidden="true"
                  focusable="false"
                >
                  <path
                    fill="currentColor"
                    d="M12 2.5a6.5 6.5 0 0 0-6.5 6.5c0 4.1 4.4 9.2 6.1 11a.5.5 0 0 0 .8 0c1.7-1.8 6.1-6.9 6.1-11A6.5 6.5 0 0 0 12 2.5Zm0 9.5a3 3 0 1 1 0-6 3 3 0 0 1 0 6Z"
                  />
                </svg>
              </button>
            );
          })}
        </div>

        {linePoints && (
          <svg
            className="absolute inset-0 z-[5] hidden md:block pointer-events-none"
            aria-hidden="true"
          >
            <line
              x1={linePoints.startX}
              y1={linePoints.startY}
              x2={linePoints.endX}
              y2={linePoints.endY}
              stroke="#f06150"
              strokeWidth="2"
              strokeLinecap="round"
            />
          </svg>
        )}

      </div>
      {chooser && (
        <section
          id={chooserId}
          ref={chooserRef}
          aria-label={t("選擇雪場標記")}
          className="relative z-20 scroll-mt-28 rounded-sm border border-[#d7dde3] bg-white p-4 shadow-sm"
        >
          <div className="flex flex-wrap items-center justify-between gap-x-3">
            <h3 className="font-semibold text-[#1f2937]">{t("選擇雪場標記")}</h3>
            <button type="button" className="min-h-11 px-2 text-sm font-semibold text-[#2b5f8f]" onClick={() => closeChooser()}>
              {t("關閉")}
            </button>
          </div>
          <ul className="grid gap-2 sm:grid-cols-2">
            {chooser.resorts.map((resort) => (
              <li key={resort.slug}>
                <button type="button" className="min-h-11 w-full rounded-sm border border-[#d7dde3] px-3 py-2 text-left font-semibold text-[#2b5f8f] hover:bg-[#eef3f8]"
                  onClick={() => {
                    closeChooser(resort.slug);
                    setActiveSlug(resort.slug);
                  }}
                >
                  {resort.nameChinese}
                  {resort.nameEnglish && <span className="ml-2 text-xs text-[#64748b]">{resort.nameEnglish}</span>}
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}
      {!chooser && activeResort && (
        <div
          aria-live="polite"
          className={`hidden md:block absolute bottom-6 right-6 z-20 w-72 rounded-sm border border-white/70 bg-white/90 p-4 text-[#1f2937] shadow-[0_16px_30px_rgba(15,23,42,0.18)] backdrop-blur transition-all duration-300 ease-out ${
            isCardVisible ? "opacity-100 translate-y-0" : "opacity-0 translate-y-2"
          }`}
          ref={cardRef}
        >
          {activeResort.region && (
            <div className="text-xs font-semibold tracking-[0.3em] uppercase text-[#94a3b8]">
              {t(activeResort.region)}
            </div>
          )}
          <div className="mt-2 text-lg font-semibold font-display">
            {activeResort.nameChinese}
          </div>
          <div className="text-sm text-[#64748b]">{activeResort.nameEnglish}</div>
          <div className="mt-3 flex flex-wrap gap-2">
            {activeResort.tags.map((tag) => (
              <span
                key={tag}
                className="rounded-full bg-[#e2e8f0] px-3 py-1 text-xs font-semibold text-[#475569]"
              >
                {t(tag)}
              </span>
            ))}
          </div>
          {activeRoute ? <SiteLink
            to={activeRoute}
            className="mt-4 inline-flex w-full items-center justify-center rounded-full border border-[#1f2937] px-4 py-2 text-sm font-semibold text-[#1f2937] transition-colors duration-200 hover:bg-[#1f2937] hover:text-white"
          >{t("查看雪場資訊")}</SiteLink>
            : activeResort.detailPendingPublication && <p className="mt-4 text-center text-sm text-[#475569]">{t("雪場介紹準備中。")}</p>}
        </div>
      )}
      {!chooser && activeResort && (
        <div
          aria-live="polite"
          className={`md:hidden w-full rounded-sm border-t border-[#e2e8f0] bg-white/90 p-4 text-[#1f2937] shadow-[0_16px_30px_rgba(15,23,42,0.18)] transition-all duration-300 ease-out ${
            isCardVisible ? "opacity-100 translate-y-0" : "opacity-0 translate-y-2"
          }`}
        >
          {activeResort.region && (
            <div className="text-xs font-semibold tracking-[0.3em] uppercase text-[#94a3b8]">
              {t(activeResort.region)}
            </div>
          )}
          <div className="mt-2 text-lg font-semibold font-display">
            {activeResort.nameChinese}
          </div>
          <div className="text-sm text-[#64748b]">{activeResort.nameEnglish}</div>
          <div className="mt-3 flex flex-wrap gap-2">
            {activeResort.tags.map((tag) => (
              <span
                key={tag}
                className="rounded-full bg-[#e2e8f0] px-3 py-1 text-xs font-semibold text-[#475569]"
              >
                {t(tag)}
              </span>
            ))}
          </div>
          {activeRoute ? <SiteLink
            to={activeRoute}
            className="mt-4 inline-flex w-full items-center justify-center rounded-full border border-[#1f2937] px-4 py-2 text-sm font-semibold text-[#1f2937] transition-colors duration-200 hover:bg-[#1f2937] hover:text-white"
          >{t("查看雪場資訊")}</SiteLink>
            : activeResort.detailPendingPublication && <p className="mt-4 text-center text-sm text-[#475569]">{t("雪場介紹準備中。")}</p>}
        </div>
      )}
    </div>
  );
}

export default HokkaidoMap;
