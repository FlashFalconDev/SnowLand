const sourcePage = 'https://www.jma.go.jp/bosai/forecast/#area_type=offices&area_code=';
const offices = {
  '012000': ['旭川地方気象台', { '012010': '上川地方' }, sourcePage + '012000'],
  '014100': ['釧路地方気象台', { '014030': '十勝地方' }, sourcePage + '014030'],
  '016000': ['札幌管区気象台', { '016010': '石狩地方', '016020': '空知地方', '016030': '後志地方' }, sourcePage + '016000'],
};

// JMA forecast-page TELOPS; snapshot ETag cdb20299c9468d5082845937acb1240f.
// https://www.jma.go.jp/bosai/forecast/ (2026-12-22 update)
export const weatherLabels = {
  100: '晴',
  101: '晴時多雲',
  102: '晴短暫有雨',
  103: '晴時有雨',
  104: '晴短暫有雪',
  105: '晴時有雪',
  106: '晴短暫有雨或雪',
  107: '晴時有雨或雪',
  108: '晴短暫有雨或雷雨',
  110: '晴後有時多雲',
  111: '晴轉陰',
  112: '晴後短暫有雨',
  113: '晴後有時有雨',
  114: '晴轉雨',
  115: '晴後短暫有雪',
  116: '晴後有時有雪',
  117: '晴轉雪',
  118: '晴後有雨或雪',
  119: '晴後有雨或雷雨',
  120: '晴，早晚短暫有雨',
  121: '晴，早上短暫有雨',
  122: '晴，傍晚短暫有雨',
  123: '晴，山區有雷雨',
  124: '晴，山區有雪',
  125: '晴，午後有雷雨',
  126: '晴，中午前後起有雨',
  127: '晴，傍晚起有雨',
  128: '晴，夜間有雨',
  130: '早上有霧，後轉晴',
  131: '晴，清晨有霧',
  132: '晴，早晚多雲',
  140: '晴時有雨並伴雷',
  160: '晴短暫有雪或雨',
  170: '晴時有雪或雨',
  181: '晴後有雪或雨',
  200: '陰',
  201: '陰時放晴',
  202: '陰短暫有雨',
  203: '陰時有雨',
  204: '陰短暫有雪',
  205: '陰時有雪',
  206: '陰短暫有雨或雪',
  207: '陰時有雨或雪',
  208: '陰短暫有雨或雷雨',
  209: '霧',
  210: '陰後有時放晴',
  211: '陰轉晴',
  212: '陰後短暫有雨',
  213: '陰後有時有雨',
  214: '陰轉雨',
  215: '陰後短暫有雪',
  216: '陰後有時有雪',
  217: '陰轉雪',
  218: '陰後有雨或雪',
  219: '陰後有雨或雷雨',
  220: '陰，早晚短暫有雨',
  221: '陰，早上短暫有雨',
  222: '陰，傍晚短暫有雨',
  223: '陰，白天有時放晴',
  224: '陰，中午前後起有雨',
  225: '陰，傍晚起有雨',
  226: '陰，夜間有雨',
  228: '陰，中午前後起有雪',
  229: '陰，傍晚起有雪',
  230: '陰，夜間有雪',
  231: '陰，海上及沿岸有霧或毛毛雨',
  240: '陰時有雨並伴雷',
  250: '陰時有雪並伴雷',
  260: '陰短暫有雪或雨',
  270: '陰時有雪或雨',
  281: '陰後有雪或雨',
  300: '雨',
  301: '雨時放晴',
  302: '雨有時暫停',
  303: '雨時有雪',
  304: '雨或雪',
  306: '大雨',
  308: '雨伴暴風',
  309: '雨短暫有雪',
  311: '雨轉晴',
  313: '雨轉陰',
  314: '雨後有時有雪',
  315: '雨轉雪',
  316: '雨或雪後轉晴',
  317: '雨或雪後轉陰',
  320: '早上有雨，後轉晴',
  321: '早上有雨，後轉陰',
  322: '雨，早晚短暫有雪',
  323: '雨，中午前後起轉晴',
  324: '雨，傍晚起轉晴',
  325: '雨，夜間放晴',
  326: '雨，傍晚起有雪',
  327: '雨，夜間有雪',
  328: '雨，短暫有強降雨',
  329: '雨短暫有雨夾雪',
  340: '雪或雨',
  350: '雨伴雷',
  361: '雪或雨後轉晴',
  371: '雪或雨後轉陰',
  400: '雪',
  401: '雪時放晴',
  402: '雪有時暫停',
  403: '雪時有雨',
  405: '大雪',
  406: '強風伴雪',
  407: '暴風雪',
  409: '雪短暫有雨',
  411: '雪轉晴',
  413: '雪轉陰',
  414: '雪轉雨',
  420: '早上有雪，後轉晴',
  421: '早上有雪，後轉陰',
  422: '雪，中午前後起有雨',
  423: '雪，傍晚起有雨',
  425: '雪，短暫有強降雪',
  426: '雪後有雨夾雪',
  427: '雪短暫有雨夾雪',
  450: '雪伴雷',
};

const jstTimestamp = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+09:00$/;
const datePattern = /^\d{4}-\d{2}-\d{2}$/;
const dayMilliseconds = 86400000;
const jstOffset = 9 * 3600000;
const earlyRelease = 30 * 60000;

export function nextForecastChange(forecast, now) {
  const midnight = (Math.floor((now + jstOffset) / dayMilliseconds) + 1) * dayMilliseconds - jstOffset;
  return Math.min(Date.parse(forecast.expiresAt), midnight);
}

export function visibleForecast(slug, data, now = Date.now()) {
  if (!data || data.kind !== 'jma-regional-forecast-v1' || data.resortSlug !== slug ||
      !Object.hasOwn(offices, data.officeCode)) return null;
  const [office, areas, sourceUrl] = offices[data.officeCode];
  const issued = Date.parse(data.issuedAt);
  const expires = Date.parse(data.expiresAt);
  if (data.publishingOffice !== office || !Object.hasOwn(areas, data.areaCode) || data.areaName !== areas[data.areaCode] ||
      data.sourceUrl !== sourceUrl ||
      !jstTimestamp.test(data.issuedAt) || !jstTimestamp.test(data.expiresAt) ||
      !Number.isFinite(issued) || !Number.isFinite(expires) ||
      issued > now + earlyRelease || expires <= now || expires > issued + dayMilliseconds ||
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
