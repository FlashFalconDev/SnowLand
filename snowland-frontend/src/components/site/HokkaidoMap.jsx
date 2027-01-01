import {useSiteLocale} from '../../contexts/SiteLocale';
import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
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

const markerSize = 44;

export function groupMapMarkers(resorts, viewport, scale) {
  const groups = resorts.map((resort) => {
    const {left, top} = markerPositions[resort.slug] ?? {left: "50%", top: "50%"};
    return {resorts: [resort], left: parseFloat(left), top: parseFloat(top)};
  });
  if (!viewport.width || !viewport.height) return groups;

  // Recheck nearby hit areas each time a group moves to its new center.
  for (let index = 0; index < groups.length;) {
    const group = groups[index];
    const overlap = groups.findIndex((other, otherIndex) => otherIndex > index
      && Math.abs(group.left - other.left) * viewport.width * scale < markerSize * 100
      && Math.abs(group.top - other.top) * viewport.height * scale < markerSize * 100);
    if (overlap < 0) {
      index += 1;
      continue;
    }

    const other = groups[overlap];
    const count = group.resorts.length + other.resorts.length;
    group.left = (group.left * group.resorts.length + other.left * other.resorts.length) / count;
    group.top = (group.top * group.resorts.length + other.top * other.resorts.length) / count;
    group.resorts.push(...other.resorts);
    groups.splice(overlap, 1);
    index = 0;
  }
  return groups;
}

function HokkaidoMap({ resorts, initialActiveSlug }) {
  const {t} = useSiteLocale();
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
  const [viewport, setViewport] = useState({ width: 0, height: 0 });
  const [openGroupKey, setOpenGroupKey] = useState(null);
  const chooserId = useId();
  const chooserRef = useRef(null);
  const viewportRef = useRef(null);
  const mapRef = useRef(null);
  const cardRef = useRef(null);
  const markerRefs = useRef({});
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

  const markerGroups = useMemo(() => groupMapMarkers(resorts, viewport, mapScale).map((group) => ({
    ...group,
    key: group.resorts.map((resort) => resort.slug).join(":"),
  })), [resorts, viewport, mapScale]);
  const openGroup = markerGroups.find((group) => group.key === openGroupKey);
  const activeMarkerKey = markerGroups.find((group) => group.resorts.some(({slug}) => slug === activeSlug))?.key;

  useEffect(() => {
    const node = viewportRef.current;
    if (!node) return undefined;
    const measure = () => {
      const width = node.clientWidth;
      const height = node.clientHeight;
      setViewport((previous) => previous.width === width && previous.height === height ? previous : {width, height});
    };
    measure();
    if (typeof ResizeObserver === "undefined") {
      window.addEventListener("resize", measure);
      return () => window.removeEventListener("resize", measure);
    }
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (openGroupKey && !openGroup) setOpenGroupKey(null);
  }, [openGroupKey, openGroup]);

  useEffect(() => {
    if (!openGroupKey || !chooserRef.current) return;
    chooserRef.current.querySelector("li button")?.focus({ preventScroll: true });
    chooserRef.current.scrollIntoView({ block: "nearest" });
  }, [openGroupKey]);

  const closeChooser = () => {
    markerRefs.current[openGroupKey]?.focus({ preventScroll: true });
    setOpenGroupKey(null);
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
    setIsCardVisible(false);
    const timer = setTimeout(() => setIsCardVisible(true), 160);
    return () => clearTimeout(timer);
  }, [activeResort]);

  useEffect(() => {
    const updateLine = () => {
      const container = mapRef.current;
      const marker = activeMarkerKey ? markerRefs.current[activeMarkerKey] : null;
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
  }, [activeResort, activeMarkerKey, isCardVisible, openGroupKey, mapScale, mapTranslate]);

  const handleTouchStart = (event) => {
    if (event.touches.length !== 2) {
      return;
    }
    event.preventDefault();
    const [touchA, touchB] = event.touches;
    const distance = Math.hypot(touchB.clientX - touchA.clientX, touchB.clientY - touchA.clientY);
    const centerX = (touchA.clientX + touchB.clientX) / 2;
    const centerY = (touchA.clientY + touchB.clientY) / 2;
    setOpenGroupKey(null);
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
    setOpenGroupKey(null);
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
        ref={viewportRef}
        className="relative aspect-[16/9] w-full overflow-hidden rounded-sm bg-transparent"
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
          {markerGroups.map((group) => {
            const [resort] = group.resorts;
            const count = group.resorts.length;
            const isGroup = count > 1;
            const isActive = group.key === activeMarkerKey;
            const isExpanded = isGroup && openGroup?.key === group.key;
            const size = markerSize / mapScale;
            const markerShadow = isActive
              ? "drop-shadow-[0_0_10px_rgba(240,97,80,0.45)]"
              : "drop-shadow-[0_6px_12px_rgba(240,97,80,0.35)]";

            return (
              <button
                key={group.key}
                type="button"
                onClick={() => {
                  if (isGroup) {
                    setOpenGroupKey((key) => key === group.key ? null : group.key);
                  } else {
                    setOpenGroupKey(null);
                    setActiveSlug((slug) => slug === resort.slug ? null : resort.slug);
                  }
                }}
                ref={(node) => { markerRefs.current[group.key] = node; }}
                className={"absolute z-10 flex -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full border-0 text-[#f06150] focus-visible:outline focus-visible:outline-2 focus-visible:outline-[#2b5f8f] " + markerShadow}
                style={{ left: group.left + "%", top: group.top + "%", width: size, height: size }}
                aria-expanded={isGroup ? isExpanded : undefined}
                aria-controls={isExpanded ? chooserId : undefined}
                aria-pressed={isGroup ? undefined : isActive}
                aria-label={isGroup ? t("選擇重疊的雪場（{count} 個）", { count }) : t("雪場地圖標記：{name}", { name: resort.nameChinese })}
              >
                {isGroup ? (
                  <span aria-hidden="true"
                    className={"flex shrink-0 items-center justify-center rounded-full border-2 border-white bg-[#b8382a] font-bold text-white " + (isExpanded ? "ring-2 ring-[#2b5f8f]" : "")}
                    style={{ width: 28 / mapScale, height: 28 / mapScale, fontSize: 13 / mapScale }}>{count}</span>
                ) : <>
                  {isActive && <span className="absolute rounded-full bg-current opacity-25 animate-ping" style={{width: 22 / mapScale, height: 22 / mapScale}} />}
                  <svg
                    viewBox="0 0 24 24"
                    className={"pointer-events-none transition-transform duration-200 " + (isActive ? "scale-110" : "")}
                    style={{ width: 20 / mapScale, height: 20 / mapScale }}
                    aria-hidden="true"
                    focusable="false"
                  >
                    <path
                      fill="currentColor"
                      d="M12 2.5a6.5 6.5 0 0 0-6.5 6.5c0 4.1 4.4 9.2 6.1 11a.5.5 0 0 0 .8 0c1.7-1.8 6.1-6.9 6.1-11A6.5 6.5 0 0 0 12 2.5Zm0 9.5a3 3 0 1 1 0-6 3 3 0 0 1 0 6Z"
                    />
                  </svg>
                </>}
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
      {openGroup && (
        <section
          id={chooserId}
          ref={chooserRef}
          aria-label={t("選擇雪場標記")}
          className="relative z-20 scroll-mt-28 rounded-sm border border-[#d7dde3] bg-white p-4 shadow-sm"
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              closeChooser();
            }
          }}
        >
          <div className="flex flex-wrap items-center justify-between gap-x-3">
            <h3 className="font-semibold text-[#1f2937]">{t("選擇雪場標記")}</h3>
            <button type="button" className="min-h-11 px-2 text-sm font-semibold text-[#2b5f8f]" onClick={closeChooser}>
              {t("關閉")}
            </button>
          </div>
          <ul className="grid gap-2 sm:grid-cols-2">
            {openGroup.resorts.map((resort) => (
              <li key={resort.slug}>
                <button type="button" className="min-h-11 w-full rounded-sm border border-[#d7dde3] px-3 py-2 text-left font-semibold text-[#2b5f8f] hover:bg-[#eef3f8]"
                  onClick={() => {
                    closeChooser();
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
      {!openGroup && activeResort && (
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
      {!openGroup && activeResort && (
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
