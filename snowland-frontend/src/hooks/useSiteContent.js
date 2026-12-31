import { useEffect, useState } from 'react';
import { fetchSiteContent } from '../api/booking';
import { useSiteLocale } from '../contexts/SiteLocale';

export function useSiteContent(locationKey, options = {}) {
  const {locale} = useSiteLocale();
  const uniqueTracking = locationKey === 'site.tracking' && options.uniqueTracking === true;
  const [items, setItems] = useState([]);
  const [isLoading, setIsLoading] = useState(Boolean(locationKey));
  const [error, setError] = useState(null);
  const [settledLocale, setSettledLocale] = useState(null);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    if (!locationKey) {
      setItems([]);
      setIsLoading(false);
      setError(null);
      return undefined;
    }

    let active = true;
    const requestedAt = Date.now();
    const requestedMono = uniqueTracking ? performance.now() : null;
    // Echoed by the server, so a replayed response is told apart without
    // comparing the visitor's clock with the server's.
    const nonce = `${requestedAt.toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
    setIsLoading(true);
    setError(null);
    fetchSiteContent({
      location_key: locationKey,
      locale,
      limit: options.limit ?? 500,
      ...(options.contentType ? { content_type: options.contentType } : {}),
      ...(uniqueTracking ? {gtm_preview: 'unique-v1', gtm_nonce: nonce} : {}),
      ...(options.includeEnded ? { include_ended: true } : {}),
      ...(options.contentId ? { content_id: options.contentId } : {}),
      ...(locationKey === 'guides.articles' && !options.contentId ? {view:'cards'} : {}),
    })
      .then((result) => {
        if (active) {
          if (locationKey === 'site.tracking' && (!Array.isArray(result) || result.length > 1)) {
            setItems([]);
            setError(new Error('Invalid tracking settings response'));
          } else if (uniqueTracking) {
            // An unmatched proof is dropped, which keeps the container off. The
            // row itself still serves existing GA4/Meta settings.
            setItems(result.map(row => {
              const {gtm_preview_proof: proof, ...rest} = row ?? {};
              return proof?.locale === locale && proof.nonce === nonce
                ? {...row, gtm_preview_requested_at: requestedAt, gtm_preview_requested_mono: requestedMono} : rest;
            }));
          } else setItems(Array.isArray(result) ? result : []);
        }
      })
      .catch((requestError) => {
        if (active) {
          setItems([]);
          setError(requestError);
        }
      })
      .finally(() => {
        if (active) {
          setSettledLocale(locale);
          setIsLoading(false);
        }
      });

    return () => {
      active = false;
    };
  }, [locationKey, options.contentType, options.includeEnded, options.limit, options.contentId, locale, reloadKey, uniqueTracking]);

  const resortDetailsPending = locationKey === 'course.resort-pages' && settledLocale !== locale;
  return { items, isLoading: isLoading || resortDetailsPending, error, refetch: () => setReloadKey(value => value + 1) };
}

export function useSummerPhotographyAvailable(enabled = true) {
  const { items, isLoading, error } = useSiteContent(enabled ? 'photography.summer' : null, { limit: 1 });
  return !isLoading && !error && items.length > 0;
}

export function useCoursePricing(resortSlug) {
  const result = useSiteContent('course.pricing');
  const item = result.items.find((candidate) => candidate.external_id === resortSlug);
  const storedPricing = item?.metadata?.pricing ?? null;
  const seasonYears = String(storedPricing?.season_label ?? '').match(/(\d{2})\s*[-–]\s*(\d{2})/);
  const isStale = Boolean(seasonYears && Date.now() >= new Date(2000 + Number(seasonYears[2]), 6, 1).getTime());
  return {
    ...result,
    pricing: isStale ? null : storedPricing,
    isStale,
  };
}

export const GUIDE_CATEGORIES = ['滑雪初心者', '北海道滑雪場', '行程規劃與實戰攻略', '裝備與技巧', '北海道生活', '限時活動'];
export const guideArticleMode = (item) => item.metadata?.article_mode || (item.link_url && !item.body ? 'external' : 'internal');
export const guideArticleTarget = (item) => {
  const url = item.link_url || item.metadata?.url || '';
  if (guideArticleMode(item) === 'internal' && Number.isInteger(item.id) && item.id > 0) return `/guides/articles/${item.id}`;
  const local = {
    'https://land110602.com/%e6%9e%97%e9%96%93%e9%9b%aa%e9%81%93/': '/guides/best-hokkaido-tree-runs',
    'https://land110602.com/packing-checklist/': '/guides/packing-checklist',
    'https://land110602.com/%e7%ac%ac%e4%b8%80%e6%ac%a1%e6%bb%91%e9%9b%aa%ef%bc%8c%e6%96%b0%e6%89%8b%e6%87%b6%e4%ba%ba%e5%8c%85/': '/guides/preparation',
  };
  if (Object.hasOwn(local, url)) return local[url];
  if (typeof url !== 'string' || /[\u0000-\u001f\\]/.test(url)) return '';
  if (url.startsWith('/') && !url.startsWith('//')) return url;
  try { const parsed = new URL(url); return ['http:', 'https:'].includes(parsed.protocol) ? url : ''; } catch { return ''; }
};

export const siteContentToArticle = (item) => ({
  id: item.id,
  title: item.title,
  date: item.metadata?.date ?? '',
  excerpt: item.summary ?? item.metadata?.excerpt ?? '',
  category: item.metadata?.category ?? item.tags?.[0] ?? '',
  image: item.image_url ?? item.metadata?.image ?? '',
  url: item.location_key === 'guides.articles' && guideArticleMode(item) === 'internal' ? guideArticleTarget(item) : item.link_url || item.metadata?.url || '',
});

export function publishedResortDetail(items, slug) {
  const item = items.find(candidate => candidate?.external_id === slug);
  const resort = item?.metadata?.resort;
  if (item?.status !== 'active' || !resort || typeof resort !== 'object' || Array.isArray(resort)) return null;
  const hasContent = [item.summary, resort.description].some(text => typeof text === 'string' && text.trim())
    || (Array.isArray(resort.tabs) && resort.tabs.some(tab => typeof tab?.slug === 'string' && tab.slug.trim()));
  return hasContent ? item : null;
}

function resortDetailRoute(slug, route, status, details) {
  if (slug === 'tomamu') return '/course/tomamu';
  if (typeof slug !== 'string' || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug) || !details || details.isLoading) return null;
  const canonicalRoute = `/course/${slug}`;
  // During an outage, preserve the published catalog's existing detail entry.
  if (details.error) return status === 'active' && route === canonicalRoute ? route : null;
  return publishedResortDetail(details.items, slug) ? canonicalRoute : null;
}

export const siteContentToResort = (item, details) => {
  const slug = item.metadata?.slug ?? item.external_id;
  const route = item.metadata?.route ?? item.link_url ?? `/course/${item.external_id}`;
  const detailRoute = resortDetailRoute(slug, route, item.status, details);
  return {
    ...(item.metadata ?? {}),
    slug,
    detailRoute,
    detailPendingPublication: Boolean(details && !details.isLoading && !details.error && !detailRoute),
    nameChinese: item.metadata?.nameChinese ?? item.title,
    nameEnglish: item.metadata?.nameEnglish ?? item.subtitle,
    tags: item.tags ?? item.metadata?.tags ?? [],
    heroImage: item.metadata?.heroImage ?? item.image_url,
    imagePlaceholder: item.metadata?.imagePlaceholder ?? item.image_url,
    route,
  };
};

export const siteContentToPage = (item) => {
  if (!item) return null;
  const storedPage = item.metadata?.page;
  if (storedPage && typeof storedPage === 'object') {
    return {
      ...storedPage,
      layout: item.metadata?.layout,
      title: item.title || storedPage.title,
      subtitle: item.subtitle || storedPage.subtitle,
      summary: item.summary || storedPage.summary,
      heroImage: item.image_url || storedPage.heroImage,
      blocks: Array.isArray(item.metadata?.blocks) ? item.metadata.blocks : storedPage.blocks,
    };
  }
  return {
    layout: item.metadata?.layout,
    title: item.title,
    subtitle: item.subtitle,
    summary: item.summary,
    heroImage: item.image_url,
    blocks: Array.isArray(item.metadata?.blocks) ? item.metadata.blocks : [],
  };
};
