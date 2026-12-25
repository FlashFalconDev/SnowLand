import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from . import insurance_list_timing as timing
from . import tests_campus_scope as fixtures
from .admin_views import InsuranceRecordAdminViewSet


class InsuranceListTimingTests(TestCase):
    def setUp(self):
        fixtures.CampusScopeApiTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.superuser)

    def test_success_has_only_approved_fields_and_server_generated_key(self):
        with patch.object(timing, 'backend_release', return_value='a' * 40), self.assertLogs(timing.logger) as captured:
            response = self.api.get(timing.ROUTE, {'page_size': 20, 'search': 'synthetic-forbidden-search'},
                                    HTTP_X_INSURANCE_TIMING_ID='synthetic-untrusted-key',
                                    HTTP_X_BACKEND_RELEASE='synthetic-untrusted-release')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(captured.records), 1)
        raw = captured.records[0].getMessage()
        event = json.loads(raw)
        self.assertEqual(set(event), {'route', 'backend_release', 'status', 'timing_id',
                                      'list_query_ms', 'order_summary_ms', 'page_serializer_ms', 'other_ms'})
        self.assertEqual(event['route'], '/api/admin/snowland/insurance-records/')
        self.assertEqual(event['status'], 200)
        self.assertEqual(event['backend_release'], 'a' * 40)
        self.assertEqual(event['timing_id'], response[timing.RESPONSE_HEADER])
        self.assertRegex(event['timing_id'], r'^[a-f0-9]{32}$')
        for phase in ('list_query_ms', 'order_summary_ms', 'page_serializer_ms', 'other_ms'):
            self.assertGreaterEqual(event[phase], 0)
        self.assertNotIn('synthetic-', raw)
        self.assertNotIn(event['timing_id'], response.content.decode())

    def test_handled_error_keeps_http_status_and_omits_error_details(self):
        with patch.object(InsuranceRecordAdminViewSet, '_add_order_summaries',
                          side_effect=ValidationError('synthetic-forbidden-detail')), self.assertLogs(timing.logger) as captured:
            response = self.api.get(timing.ROUTE, {'page_size': 20})

        raw = captured.records[0].getMessage()
        event = json.loads(raw)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(event['status'], response.status_code)
        self.assertEqual(event['timing_id'], response[timing.RESPONSE_HEADER])
        self.assertNotIn('synthetic-forbidden-detail', raw)

    def test_other_routes_methods_tenants_and_nonpaged_requests_are_untimed(self):
        with self.assertNoLogs(timing.logger):
            replies = (
                self.api.get('/api/admin/snowland/customers/', {'page_size': 20}),
                self.api.get('/api/admin/other/insurance-records/', {'page_size': 20}),
                self.api.get(f'{timing.ROUTE}987654/'),
                self.api.head(timing.ROUTE, {'page_size': 20}),
                self.api.options(timing.ROUTE),
                self.api.get(timing.ROUTE, {'page_size': 20, 'export': 'csv'}),
                self.api.get(timing.ROUTE),
                APIClient().get(timing.ROUTE, {'page_size': 20}),
            )
        self.assertEqual([reply.status_code for reply in replies[:-1]], [200, 200, 404, 200, 200, 200, 400])
        self.assertIn(replies[-1].status_code, (401, 403))
        for reply in replies:
            self.assertNotIn(timing.RESPONSE_HEADER, reply)

    def test_logger_failure_preserves_response(self):
        with patch.object(timing.logger, 'info', side_effect=OSError('synthetic sink failure')):
            response = self.api.get(timing.ROUTE, {'page_size': 20})

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(timing.RESPONSE_HEADER, response)


class InsuranceTimingFieldsTests(SimpleTestCase):
    def test_timings_partition_view_elapsed_time(self):
        with patch.object(timing, 'perf_counter_ns', side_effect=[0, 1_000_000, 4_000_000, 6_000_000,
                                                                   8_000_000, 9_000_000, 14_000_000,
                                                                   20_000_000]), self.assertLogs(timing.logger) as captured:
            sample = timing.InsuranceListTiming()
            with sample.measure('list_query_ms'):
                pass
            with sample.measure('page_serializer_ms'):
                pass
            with sample.measure('order_summary_ms'):
                pass
            sample.emit(200)

        event = json.loads(captured.records[0].getMessage())
        self.assertEqual([event[key] for key in ('list_query_ms', 'page_serializer_ms', 'order_summary_ms', 'other_ms')],
                         [3, 2, 5, 10])

    def test_only_a_valid_backend_artifact_stamp_is_used(self):
        self.addCleanup(timing.backend_release.cache_clear)
        with TemporaryDirectory() as directory, patch.object(timing, 'RELEASE_FILE', Path(directory) / 'manifest'):
            timing.backend_release.cache_clear()
            self.assertIsNone(timing.backend_release())
            for contents, expected in ((b'a' * 40 + b'\n', 'a' * 40),
                                       (b'a' * 40 + b'\nsensitive', None), (b'<invalid>', None)):
                timing.backend_release.cache_clear()
                timing.RELEASE_FILE.write_bytes(contents)
                self.assertEqual(timing.backend_release(), expected)
