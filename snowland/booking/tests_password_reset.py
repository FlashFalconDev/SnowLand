from smtplib import SMTPRecipientsRefused
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from Client.models import Client


class PasswordResetDeliveryTests(TestCase):
    def test_response_is_uniform_and_delivery_failures_are_logged_safely(self):
        Client.objects.create(name='SnowLand', internal_code='snowland')
        User.objects.create_user('reset-student', email='reset-student@example.test')
        client = APIClient()

        def request(email):
            response = client.post('/booking/snowland/api/member-auth/', {
                'action': 'request_reset', 'email': email,
            }, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            return response.data

        with patch('booking.api_views.send_mail', return_value=1) as send:
            with self.assertNoLogs('booking.api_views', level='ERROR'):
                unknown = request('unknown@example.test')
                send.assert_not_called()
                self.assertEqual(request('RESET-STUDENT@example.test'), unknown)
            self.assertIs(send.call_args.kwargs['fail_silently'], False)
            self.assertIn('/snowland/membership?reset_uid=', send.call_args.args[1])

        with patch('booking.api_views.send_mail', return_value=0):
            with self.assertLogs('booking.api_views', level='ERROR') as logs:
                self.assertEqual(request('reset-student@example.test'), unknown)
            self.assertIn('zero sent', logs.output[0])

        failure = SMTPRecipientsRefused({'reset-student@example.test': (550, b'private reply')})
        with patch('booking.api_views.send_mail', side_effect=failure):
            with self.assertLogs('booking.api_views', level='ERROR') as logs:
                self.assertEqual(request('reset-student@example.test'), unknown)
            self.assertIn('SMTPRecipientsRefused', logs.output[0])
            self.assertNotIn('reset-student@example.test', logs.output[0])
            self.assertNotIn('private reply', logs.output[0])
