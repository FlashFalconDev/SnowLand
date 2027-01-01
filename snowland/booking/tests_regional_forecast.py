from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from multiprocessing import get_context
from threading import Barrier, Event
from time import perf_counter
from unittest.mock import Mock, patch

import requests
from django.core.cache.backends.locmem import LocMemCache
from django.test import SimpleTestCase
from django.urls import reverse

from .regional_forecast import (
    FORECAST_URL, JST, OFFICES, RESORTS, RegionalForecast, _fetch_office,
)


def office_report(office, issue, codes=('205', '999'), texts=('くもり 時々 雪', '雪')):
    name, areas = OFFICES[office]
    starts_at = [
        datetime.combine(issue.date() + timedelta(days=index), datetime.min.time(), JST).isoformat()
        for index in range(len(codes))
    ]
    return [{
        'publishingOffice': name,
        'reportDatetime': issue.isoformat(),
        'timeSeries': [{
            'timeDefines': starts_at,
            'areas': [
                {'area': {'code': code, 'name': label}, 'weatherCodes': list(codes), 'weathers': list(texts)}
                for code, label in areas.items()
            ],
        }],
    }]


def _separate_worker(results):
    issue = datetime(2027, 1, 1, 17, tzinfo=JST)
    upstream = Mock(side_effect=lambda office: office_report(office, issue))
    service = RegionalForecast(LocMemCache('jma-test-across-processes', {}), upstream, lambda: issue)
    service.for_resort('teine')
    service.for_resort('mt-racey')
    results.put(upstream.call_count)


class ResortForecastTests(SimpleTestCase):
    def setUp(self):
        self.issue = datetime(2027, 1, 1, 17, tzinfo=JST)
        self.now = self.issue
        self.elapsed = 0
        self.store = LocMemCache(self.id(), {})
        self.store.clear()
        self.upstream = Mock(side_effect=lambda office: office_report(office, self.issue))
        self.service = RegionalForecast(self.store, self.upstream, lambda: self.now,
                                        lambda: perf_counter() + self.elapsed)

    def advance(self, seconds):
        self.elapsed += seconds
        self.now += timedelta(seconds=seconds)

    def get(self, slug='teine'):
        with patch('booking.regional_forecast.regional_forecast', self.service):
            return self.client.get(reverse('booking:api_resort_weather', kwargs={'slug': slug}), secure=True)

    def test_anonymous_get_loads_cold_office_and_returns_attributed_original(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        data = response.json()
        self.assertEqual(data['areaCode'], '016010')
        self.assertEqual(data['sourceUrl'], 'https://www.jma.go.jp/bosai/forecast/#area_type=offices&area_code=016000')
        self.assertEqual(data['days'][0]['weatherJa'], 'くもり 時々 雪')
        self.assertEqual(data['days'][1]['weatherCode'], '999')
        self.assertNotIn('temperatureC', data)
        self.assertEqual(self.get('mt-racey').json()['areaCode'], '016020')
        self.assertEqual(self.get('kiroro').json()['areaCode'], '016030')
        self.upstream.assert_called_once_with('016000')
        self.assertEqual(len(RESORTS), 14)

    def test_source_link_uses_the_official_regional_view_for_each_feed(self):
        for slug, code in [('kamui', '012000'), ('sahoro', '014030'), ('teine', '016000')]:
            response = self.get(slug)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['sourceUrl'],
                             f'https://www.jma.go.jp/bosai/forecast/#area_type=offices&area_code={code}')
        self.assertEqual([call.args[0] for call in self.upstream.call_args_list], ['012000', '014100', '016000'])

    def test_no_region_and_other_tenants_do_not_download(self):
        for slug in ('niseko-annupuri', 'unknown', '__proto__'):
            response = self.get(slug)
            self.assertEqual((response.status_code, response.content), (204, b''))
        self.assertEqual(self.client.get('/booking/elsewhere/api/resort-weather/teine/', secure=True).status_code, 404)
        self.assertEqual(self.client.post(reverse('booking:api_resort_weather', kwargs={'slug': 'teine'}),
                                          secure=True).status_code, 405)
        self.upstream.assert_not_called()

    def test_sapporo_cold_requests_wait_for_one_shared_job(self):
        release = Event()
        fetching = Event()
        together = Barrier(3)

        def fetch(office):
            fetching.set()
            self.assertTrue(release.wait(2))
            return office_report(office, self.issue)

        def get(slug):
            together.wait(timeout=2)
            return self.service.for_resort(slug)

        self.upstream.side_effect = fetch
        with ThreadPoolExecutor(max_workers=3) as callers:
            waiting = [callers.submit(get, slug) for slug in ('teine', 'mt-racey', 'kiroro')]
            try:
                self.assertTrue(fetching.wait(2))
                self.assertTrue(all(not call.done() for call in waiting))
            finally:
                release.set()
            self.assertEqual([call.result(2)['areaCode'] for call in waiting], ['016010', '016020', '016030'])
        self.upstream.assert_called_once_with('016000')

    def test_pending_http_request_times_out_without_replacing_fetch_in_flight(self):
        release = Event()
        self.upstream.side_effect = lambda office: release.wait(10) and office_report(office, self.issue)
        try:
            started = perf_counter()
            self.assertEqual(self.get().status_code, 204)
            self.assertLess(perf_counter() - started, 2.15)
            job = self.service.in_flight['016000']
            self.service.wait_seconds = 0.02
            self.assertEqual(self.get('mt-racey').status_code, 204)
            self.assertIs(self.service.in_flight['016000'], job)
            self.upstream.assert_called_once()
        finally:
            release.set()
        self.assertTrue(job.finished.wait(2))
        self.assertEqual(self.get('kiroro').status_code, 200)

    def test_late_visitors_do_not_get_a_new_wait_for_the_same_download(self):
        release = Event()
        self.service.wait_seconds = 0.25
        self.upstream.side_effect = lambda office: release.wait(5) and office_report(office, self.issue)
        try:
            self.assertEqual(self.get().status_code, 204)
            started = perf_counter()
            for slug in ('teine', 'mt-racey', 'kiroro'):
                self.assertEqual(self.get(slug).status_code, 204)
            self.assertLess(perf_counter() - started, 0.20)
            self.upstream.assert_called_once_with('016000')
        finally:
            release.set()

    def test_unexpected_fetch_error_starts_cooldown_and_logs_only_safe_fields(self):
        self.upstream.side_effect = RecursionError('upstream detail must stay private')
        with self.assertLogs('booking.regional_forecast', 'WARNING') as logs:
            self.assertEqual(self.get().status_code, 204)
            self.advance(59)
            self.assertEqual(self.get().status_code, 204)
        self.upstream.assert_called_once_with('016000')
        self.assertEqual(len(logs.records), 1)
        self.assertIn('016000', logs.output[0])
        self.assertIn('RecursionError', logs.output[0])
        self.assertNotIn('upstream detail', logs.output[0])
        self.assertIsNone(logs.records[0].exc_info)
        self.advance(1)
        self.upstream.side_effect = lambda office: office_report(office, self.issue)
        self.assertEqual(self.get().status_code, 200)

    def test_early_release_is_accepted_for_at_most_30_minutes(self):
        self.now = (self.issue - timedelta(minutes=30)).astimezone(timezone.utc)
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['issuedAt'], self.issue.isoformat())
        self.assertEqual(response.json()['expiresAt'], (self.issue + timedelta(hours=24)).isoformat())
        self.now -= timedelta(seconds=1)
        self.assertEqual(self.get().status_code, 204)  # Validate a cached issue time too.
        self.assertEqual(self.upstream.call_count, 2)

    def test_soft_expiry_returns_old_forecast_and_refreshes_while_hard_expiry_waits(self):
        self.assertEqual(self.get().json()['issuedAt'], self.issue.isoformat())
        release = Event()
        fetching = Event()
        self.advance(1800)
        self.issue += timedelta(minutes=30)

        def fetch(office):
            fetching.set()
            self.assertTrue(release.wait(4))
            return office_report(office, self.issue)

        self.upstream.side_effect = fetch
        try:
            started = perf_counter()
            self.assertEqual(self.get('mt-racey').json()['issuedAt'], (self.issue - timedelta(minutes=30)).isoformat())
            self.assertLess(perf_counter() - started, 0.5)
            self.assertTrue(fetching.wait(2))
            job = self.service.in_flight['016000']
            self.advance(24 * 3600 - 1800)
            self.service.wait_seconds = 0.02
            self.assertEqual(self.get('kiroro').status_code, 204)
            self.assertEqual(self.upstream.call_count, 2)
        finally:
            release.set()
        self.assertTrue(job.finished.wait(2))
        self.assertEqual(self.get().json()['issuedAt'], self.issue.isoformat())

    def test_failed_refresh_keeps_valid_report_and_cooldown_hides_after_hard_end(self):
        issue = self.issue
        self.assertEqual(self.get().status_code, 200)
        self.advance(24 * 3600 - 30)
        self.upstream.side_effect = requests.ConnectTimeout
        self.assertEqual(self.get().json()['issuedAt'], issue.isoformat())
        job = self.service.in_flight.get('016000')
        if job:
            self.assertTrue(job.finished.wait(2))
        self.advance(30)
        self.assertEqual(self.get().status_code, 204)
        self.assertEqual(self.upstream.call_count, 2)
        self.advance(30)
        self.upstream.side_effect = lambda office: office_report(office, self.now)
        self.assertEqual(self.get().status_code, 200)
        self.assertEqual(self.upstream.call_count, 3)

    def test_initial_network_failure_and_invalid_report_are_empty(self):
        self.upstream.side_effect = [requests.ConnectionError, []]
        for seconds in (0, 30, 30, 30):
            self.advance(seconds)
            self.assertEqual(self.get().status_code, 204)
        self.assertEqual(self.upstream.call_count, 2)

    def test_jst_date_and_last_valid_day_can_expire_before_24_hours(self):
        self.assertEqual(self.get().json()['days'][0]['forecastDate'], '2027-01-01')
        self.advance(7 * 3600)
        self.assertEqual([day['forecastDate'] for day in self.get().json()['days']], ['2027-01-02'])
        job = self.service.in_flight.get('016000')
        if job:
            self.assertTrue(job.finished.wait(2))
        self.store.clear()
        self.now = self.issue
        self.upstream.side_effect = lambda office: office_report(office, self.issue, ('400',), ('雪',))
        self.assertEqual(self.get().json()['expiresAt'], '2027-01-02T00:00:00+09:00')
        self.advance(7 * 3600)
        self.assertEqual(self.get().status_code, 204)

    def test_misaligned_office_series_does_not_fall_back_to_weekly(self):
        raw = office_report('014100', self.issue)
        valid_week = office_report('014100', self.issue)
        raw[0]['timeSeries'][0]['areas'][0]['weatherCodes'].pop()
        self.upstream.side_effect = None
        self.upstream.return_value = raw + valid_week
        self.assertEqual(self.get('sahoro').status_code, 204)

    @patch('booking.regional_forecast.requests.get')
    def test_fetch_uses_fixed_https_url_socket_timeouts_and_disallows_redirects(self, get):
        response = get.return_value.__enter__.return_value
        response.status_code = 302
        with self.assertRaises(ValueError):
            _fetch_office('012000')
        get.assert_called_once_with(FORECAST_URL.format('012000'), timeout=(0.65, 1.25),
                                    stream=True, allow_redirects=False)
        response.iter_content.assert_not_called()

    def test_locmem_fetches_once_in_each_real_process(self):
        context = get_context('spawn')
        results = context.Queue()
        processes = [context.Process(target=_separate_worker, args=(results,)) for _ in range(2)]
        try:
            for process in processes:
                process.start()
            self.assertEqual([results.get(timeout=15) for _ in processes], [1, 1])
            for process in processes:
                process.join(5)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(5)
            results.close()
            results.join_thread()
