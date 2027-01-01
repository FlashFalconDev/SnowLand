"""Read and cache the JMA short-term forecast for approved resort regions."""

import json
import logging
import re
from datetime import datetime, time, timedelta, timezone
from threading import Event, Lock, Thread
from time import perf_counter
from typing import NamedTuple

import requests
from django.core.cache import cache
from rest_framework.response import Response
from rest_framework.views import APIView


logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))
EARLY_RELEASE = timedelta(minutes=30)
REFRESH_SECONDS = 30 * 60
RETRY_SECONDS = 60
WAIT_SECONDS = 2
# Leave time for request/response handling and timer scheduling at the two-second boundary.
FOREGROUND_WAIT_SECONDS = WAIT_SECONDS - 0.05
MAX_RESPONSE_BYTES = 128 * 1024
FORECAST_URL = 'https://www.jma.go.jp/bosai/forecast/data/forecast/{}.json'
FORECAST_PAGE = 'https://www.jma.go.jp/bosai/forecast/#area_type=offices&area_code='
PUBLIC_FORECAST_URLS = {
    '012000': FORECAST_PAGE + '012000',
    '014100': FORECAST_PAGE + '014030',  # JMA's Tokachi view reads the Kushiro feed.
    '016000': FORECAST_PAGE + '016000',
}

# First-level areas from the JMA short-term forecast (not the weekly forecast).
# https://www.jma.go.jp/jma/kishou/know/yougo_hp/shichoson_ichiran.html
OFFICES = {
    '012000': ('旭川地方気象台', {'012010': '上川地方'}),
    '014100': ('釧路地方気象台', {'014030': '十勝地方'}),
    '016000': ('札幌管区気象台', {'016010': '石狩地方', '016020': '空知地方', '016030': '後志地方'}),
}
RESORTS = {
    'tomamu': ('012000', '012010'),
    'kamui': ('012000', '012010'),
    'asahikawasantapresentpark': ('012000', '012010'),
    'furano': ('012000', '012010'),
    'pippu': ('012000', '012010'),
    'canmore': ('012000', '012010'),
    'sahoro': ('014100', '014030'),
    'sapporo-kokusai': ('016000', '016010'),
    'teine': ('016000', '016010'),
    'mt-racey': ('016000', '016020'),
    'rusutsu': ('016000', '016030'),
    'kiroro': ('016000', '016030'),
    'onze': ('016000', '016030'),
    'asari': ('016000', '016030'),
}
JST_TIMESTAMP = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+09:00', re.ASCII)
WEATHER_CODE = re.compile(r'[0-9]{3}')


class _ForecastJob(NamedTuple):
    finished: Event
    wait_until: float


def _jst_datetime(value):
    if not isinstance(value, str) or not JST_TIMESTAMP.fullmatch(value):
        raise ValueError('Invalid JST timestamp')
    return datetime.fromisoformat(value)


def _parse_office(office_code, raw, now):
    office_name, areas = OFFICES[office_code]
    if not isinstance(raw, list) or not raw or not isinstance(raw[0], dict):
        raise ValueError('Missing short-term forecast')
    report = raw[0]
    issued = _jst_datetime(report.get('reportDatetime'))
    series_list = report.get('timeSeries')
    if issued > now + EARLY_RELEASE or report.get('publishingOffice') != office_name or not isinstance(series_list, list):
        raise ValueError('Unexpected forecast office or issue time')

    forecasts = {}
    for area_code, area_name in areas.items():
        matches = []
        for series in series_list:
            if not isinstance(series, dict) or not isinstance(series.get('areas'), list):
                continue
            for entry in series['areas']:
                if not isinstance(entry, dict) or 'weathers' not in entry:
                    continue
                if entry.get('area') == {'code': area_code, 'name': area_name}:
                    matches.append((series.get('timeDefines'), entry.get('weathers'), entry.get('weatherCodes')))
        if len(matches) != 1:
            raise ValueError('Missing or ambiguous weather series')
        times, texts, codes = matches[0]
        if (not all(isinstance(values, list) for values in (times, texts, codes))
                or not 1 <= len(times) == len(texts) == len(codes) <= 3):
            raise ValueError('Misaligned weather series')
        dates = [_jst_datetime(value).date() for value in times]
        if dates != sorted(set(dates)) or any(not 0 <= (date - issued.date()).days <= 2 for date in dates):
            raise ValueError('Unexpected forecast dates')
        days = [
            {'forecastDate': date.isoformat(), 'weatherJa': jp,
             'weatherCode': code if isinstance(code, str) and WEATHER_CODE.fullmatch(code) else None}
            for date, jp, code in zip(dates, texts, codes)
            if isinstance(jp, str) and 0 < len(jp) <= 240 and jp.strip()
        ]
        if not days:
            raise ValueError('Weather text missing')
        last_day_end = datetime.combine(datetime.fromisoformat(days[-1]['forecastDate']).date() + timedelta(days=1),
                                        time(), tzinfo=JST)
        expires = min(issued + timedelta(hours=24), last_day_end)
        if expires <= now:
            raise ValueError('Expired forecast')
        forecasts[area_code] = {
            'kind': 'jma-regional-forecast-v1',
            'officeCode': office_code,
            'areaCode': area_code,
            'areaName': area_name,
            'publishingOffice': office_name,
            'issuedAt': issued.isoformat(),
            'expiresAt': expires.isoformat(),
            'sourceUrl': PUBLIC_FORECAST_URLS[office_code],
            'days': days,
        }
    return forecasts


def _fetch_office(office_code):
    deadline = perf_counter() + WAIT_SECONDS
    body = bytearray()
    # Socket timeouts are separate from the deadline enforced by each waiting request.
    with requests.get(FORECAST_URL.format(office_code), timeout=(0.65, 1.25),
                      stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError('Unexpected forecast response status')
        for chunk in response.iter_content(chunk_size=8192):
            if perf_counter() >= deadline or len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError('Forecast response exceeded limits')
            body.extend(chunk)
    return json.loads(body)


class RegionalForecast:
    def __init__(self, store=cache, fetch=_fetch_office, wall_clock=None, elapsed=perf_counter,
                 wait_seconds=FOREGROUND_WAIT_SECONDS):
        self.store = store
        self.fetch = fetch
        self.now = wall_clock or (lambda: datetime.now(JST))
        self.elapsed = elapsed
        self.wait_seconds = wait_seconds
        self.lock = Lock()
        self.in_flight = {}
        self.cooldown = {}

    @staticmethod
    def _key(office_code):
        return f'jma-regional-forecast-v1:{office_code}'

    def _refresh(self, office_code, finished):
        try:
            forecasts = _parse_office(office_code, self.fetch(office_code), self.now())
            with self.lock:
                key = self._key(office_code)
                previous = self.store.get(key)
                current = next(iter(forecasts.values()))
                if previous and current['issuedAt'] < next(iter(previous[1].values()))['issuedAt']:
                    raise ValueError('Source issue time moved backwards')
                hard_end = max(_jst_datetime(item['expiresAt']) for item in forecasts.values())
                self.store.set(key, (self.elapsed(), forecasts), timeout=(hard_end - self.now()).total_seconds())
        except Exception as error:
            with self.lock:
                self.cooldown[office_code] = self.elapsed() + RETRY_SECONDS
            logger.warning('JMA forecast unavailable for office %s (%s)', office_code, type(error).__name__)
        finally:
            # Keep ownership until the background request has actually returned.
            with self.lock:
                self.in_flight.pop(office_code)
                finished.set()

    def _visible(self, entry, area_code, slug):
        if not entry:
            return None
        forecast = entry[1][area_code]
        now = self.now()
        if now >= _jst_datetime(forecast['expiresAt']) or now + EARLY_RELEASE < _jst_datetime(forecast['issuedAt']):
            return None
        today = now.astimezone(JST).date().isoformat()
        days = [day for day in forecast['days'] if day['forecastDate'] >= today]
        if days:
            return {**forecast, 'resortSlug': slug, 'days': days}
        return None

    def for_resort(self, slug):
        if slug not in RESORTS:
            return None
        office_code, area_code = RESORTS[slug]
        key = self._key(office_code)
        with self.lock:
            entry = self.store.get(key)
            visible = self._visible(entry, area_code, slug)
            if visible and self.elapsed() - entry[0] < REFRESH_SECONDS:
                return visible
            job = self.in_flight.get(office_code)
            if job is None and self.elapsed() >= self.cooldown.get(office_code, 0):
                # The wait budget starts once, when this office's download is launched.
                job = _ForecastJob(Event(), self.elapsed() + self.wait_seconds)
                self.in_flight[office_code] = job
                try:
                    Thread(target=self._refresh, args=(office_code, job.finished), daemon=True).start()
                except RuntimeError:
                    self.in_flight.pop(office_code)
                    self.cooldown[office_code] = self.elapsed() + RETRY_SECONDS
                    job = None
        if visible or job is None:
            return visible
        remaining = job.wait_until - self.elapsed()
        if remaining <= 0 or not job.finished.wait(remaining) or self.elapsed() >= job.wait_until:
            return None
        return self._visible(self.store.get(key), area_code, slug)


regional_forecast = RegionalForecast()


class ResortWeatherAPI(APIView):
    authentication_classes = []
    permission_classes = []
    http_method_names = ['get', 'options']

    def get(self, request, slug):
        data = regional_forecast.for_resort(slug)
        return Response(data, status=200 if data else 204, headers={'Cache-Control': 'no-store'})
