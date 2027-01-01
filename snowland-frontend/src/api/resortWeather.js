const sourceBase = 'https://www.jma.go.jp/bosai/forecast/data/forecast/';
const offices = {
  '012000': ['旭川地方気象台', { '012010': '上川地方' }],
  '014100': ['釧路地方気象台', { '014030': '十勝地方' }],
  '016000': ['札幌管区気象台', { '016010': '石狩地方', '016020': '空知地方', '016030': '後志地方' }],
};

// Exact code labels from the JMA forecast page's TELOPS table.
// https://www.jma.go.jp/bosai/forecast/
export const weatherLabels = {
  100: '晴', 101: '晴時多雲', 102: '晴短暫有雨', 103: '晴時有雨',
  104: '晴短暫有雪', 105: '晴時有雪', 110: '晴後有時多雲', 111: '晴轉陰',
  200: '陰', 201: '陰時放晴', 202: '陰短暫有雨', 203: '陰時有雨',
  204: '陰短暫有雪', 205: '陰時有雪', 210: '陰後有時放晴', 211: '陰轉晴',
  300: '雨', 301: '雨時放晴', 302: '雨有時暫停', 303: '雨時有雪',
  400: '雪', 401: '雪時放晴', 402: '雪有時暫停', 403: '雪時有雨',
  405: '大雪', 406: '強風伴雪', 407: '暴風雪', 411: '雪轉晴', 413: '雪轉陰', 414: '雪轉雨',
};

const jstTimestamp = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+09:00$/;
const datePattern = /^\d{4}-\d{2}-\d{2}$/;
const dayMilliseconds = 86400000;
const jstOffset = 9 * 3600000;

export function nextForecastChange(forecast, now) {
  const midnight = (Math.floor((now + jstOffset) / dayMilliseconds) + 1) * dayMilliseconds - jstOffset;
  return Math.min(Date.parse(forecast.expiresAt), midnight);
}

export function visibleForecast(slug, data, now = Date.now()) {
  if (!data || data.kind !== 'jma-regional-forecast-v1' || data.resortSlug !== slug ||
      !Object.hasOwn(offices, data.officeCode)) return null;
  const [office, areas] = offices[data.officeCode];
  const issued = Date.parse(data.issuedAt);
  const expires = Date.parse(data.expiresAt);
  if (data.publishingOffice !== office || !Object.hasOwn(areas, data.areaCode) || data.areaName !== areas[data.areaCode] ||
      data.sourceUrl !== `${sourceBase}${data.officeCode}.json` ||
      !jstTimestamp.test(data.issuedAt) || !jstTimestamp.test(data.expiresAt) ||
      !Number.isFinite(issued) || !Number.isFinite(expires) ||
      issued > now || expires <= now || expires > issued + dayMilliseconds ||
      !Array.isArray(data.days) || data.days.length > 3) return null;
  const today = new Date(now + jstOffset).toISOString().slice(0, 10);
  const days = data.days.filter((day, index, rows) =>
    typeof day?.forecastDate === 'string' && datePattern.test(day.forecastDate) &&
    day.forecastDate >= today && Number.isFinite(Date.parse(`${day.forecastDate}T00:00:00+09:00`)) &&
    (!index || day.forecastDate > rows[index - 1]?.forecastDate) &&
    typeof day.weatherJa === 'string' && day.weatherJa.length <= 240 && day.weatherJa.trim() &&
    (day.weatherCode === null || (typeof day.weatherCode === 'string' && /^[0-9]{3}$/.test(day.weatherCode))));
  return days.length ? { ...data, days } : null;
}

export async function fetchResortWeather(slug, signal) {
  try {
    const response = await fetch(`/booking/snowland/api/resort-weather/${encodeURIComponent(slug)}/`, {
      credentials: 'omit', signal,
    });
    return response.status === 200 ? await response.json() : null;
  } catch {
    return null;
  }
}
