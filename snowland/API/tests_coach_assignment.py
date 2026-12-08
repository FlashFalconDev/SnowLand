"""Every way of replacing a coach releases a supplemented designation fee (booking.coach_assignment)."""
import ast
from datetime import time, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models.fields.files import FieldFile
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_amendment_breakdown as breakdown
from Coach.models import Coach, CoachLeaveRequest
from booking import coach_assignment
from booking.coach_assignment import ASSIGNMENT_FIELDS, assign_coach, clear_designation
from booking.models import Booking, Payment, Reservation
from booking.tasks import expire_unpaid_payment

CONTROL_PAY = [('course', 3000)]
RELEASED = (10000, 0, 10000, 9500)
APPLIED = (8600, 1400, 10000, 9500)
ENTRIES = (
    'amendment_clear', 'amendment_switch', 'rejection_automatic', 'rejection_manual', 'legacy_rejection',
    'leave_approval', 'legacy_save', 'legacy_schedule', 'batch_schedule', 'expired_recovery',
    'admin_reservation', 'admin_inline',
)


class CoachAssignmentTests(TestCase):
    # The supplemented, paid order of the breakdown tests, without running those tests again.
    for _name, _value in vars(breakdown.OrderAmendmentBreakdownTests).items():
        if not _name.startswith(('test_', '__')):
            locals()[_name] = _value
    del _name, _value

    def prepare(self, *, supplement, automatic=True):
        self.pay_rule()
        self.imported_without_coach_fee()
        substitute = self.substitute(automatic=automatic)
        if supplement:
            self.record_supplement()
        return substitute

    def state(self):
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        return (self.fees(), self.reservation.preferred_coach_id, self.reservation.is_preferred_coach,
                self.booking.fee_snapshot)

    # -- entry points: each returns a callable that sends the same request again --

    def amendment(self, **changes):
        draft = self.draft(**changes)
        body = {**draft, 'quote_token': self.preview(draft)['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA改單', 'confirmed': True}

        def send():
            response = self.api.post(self.url_confirm, body, format='json')
            self.assertIn(response.status_code, (200, 201), response.data)
        return send

    def amendment_clear(self, substitute):
        return self.amendment(is_preferred_coach=False, preferred_coach_id=None)

    def amendment_switch(self, substitute):
        return self.amendment(is_preferred_coach=True, preferred_coach_id=substitute.pk)

    def coach_rejection(self):
        self.awaiting_confirmation()
        api = self.coach_login()

        def send():
            api.post(f'/api/admin/snowland/coach/confirm/{self.reservation.pk}/', {'action': 'reject'},
                     format='json')
        return send

    def rejection_automatic(self, substitute):
        return self.coach_rejection()

    def rejection_manual(self, substitute):
        reject = self.coach_rejection()
        url = f'/api/admin/snowland/orders/{self.group.pk}/'
        change = {'action': 'save',
                  'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': substitute.pk}]}

        def send():
            reject()
            response = self.api.put(url, change, format='json')
            self.assertEqual(response.status_code, 200, response.data)
        return send

    def legacy_rejection(self, substitute):
        self.awaiting_confirmation()
        api = self.coach_login()
        return lambda: self.legacy_post(api, 'api/manager/coach_confirm_course/',
                                        {'reservation_id': self.reservation.pk, 'action': 'reject'})

    def leave_approval(self, substitute):
        leave = CoachLeaveRequest.objects.create(coach=self.coach, start_date=self.day, end_date=self.day,
                                                 reason='QA')
        leave.affected_reservations.set([self.reservation])
        api = self.coach_login(substitute)
        return lambda: self.legacy_post(api, 'coach/leave_review/',
                                        {'request_id': leave.pk, 'action': 'approve', 'review_comment': 'QA'})

    def legacy_course(self, substitute, action, *extra):
        api = self.coach_login(substitute)
        updates = [{'reservation_id': pk, 'coach_id': substitute.pk} for pk in (self.reservation.pk, *extra)]

        def send():
            result = self.legacy_post(api, 'api/manager/all_course_permission/',
                                      {'id': self.group.pk, 'action': action, 'reservation_updates': updates})
            self.assertEqual(result['code'], 100, result)
        return send

    def legacy_save(self, substitute):
        return self.legacy_course(substitute, 'save')

    def legacy_schedule(self, substitute):
        return self.legacy_course(substitute, 'schedule')

    def batch_schedule(self, substitute):
        sibling = Reservation.objects.get(pk=self.reservation.pk)
        sibling.pk = None
        sibling._state.adding = True
        sibling.preferred_coach, sibling.is_preferred_coach, sibling.status = None, False, 'created'
        sibling.course_fee, sibling.coach_fee = 1000, 0
        sibling.save()
        Booking.objects.create(reservation=sibling, date=self.day, start_time=time(18), end_time=time(19),
                               course_template=self.template)
        return self.legacy_course(substitute, 'schedule', sibling.pk)

    def expired_recovery(self, substitute):
        payment = Payment.objects.get(reservation_group=self.group)
        Payment.objects.filter(pk=payment.pk).update(status='unpaid', expires_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(expire_unpaid_payment(payment.pk), (1, 1))
        url = f'/api/admin/snowland/orders/{self.group.pk}/'
        response = self.api.patch(url, {'payment_status': 'paid'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        Coach.objects.filter(pk=self.coach.pk).update(availability_status='unavailable')
        preview = self.api.get(url + 'restore-expired/')
        self.assertEqual(preview.status_code, 200, preview.data)
        plan = preview.data['data']
        self.assertFalse(plan['courses'][0]['coach_retained'])

        def send():
            response = self.api.post(url + 'restore-expired/',
                                     {'quote_token': plan['quote_token'], 'legacy_verified': True}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
        return send

    # -- Django Admin: coach and designation are read-only ------------------

    def admin_login(self):
        user = User.objects.create_superuser('qa-admin', 'qa-admin@example.test', 'QA-only')
        self.client.force_login(user)

    def form_data(self, form):
        data = {}
        for bound in form:
            value = bound.value()
            if value is None or value is False or isinstance(value, FieldFile) and not value:
                continue
            widget = bound.field.widget
            if hasattr(widget, 'widgets'):
                for index, part in enumerate(widget.decompress(value) if not isinstance(value, list) else value):
                    data[f'{bound.html_name}_{index}'] = '' if part is None else part
            else:
                data[bound.html_name] = [getattr(item, 'pk', item) for item in value] if isinstance(value, list) else value
        return data

    def admin_post(self, url, change):
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        form = page.context['adminform'].form
        self.assertFalse({'preferred_coach', 'is_preferred_coach'} & set(form.fields))
        data = self.form_data(form)
        for inline in page.context['inline_admin_formsets']:
            data.update(self.form_data(inline.formset.management_form))
            for row in inline.formset.forms:
                self.assertNotIn('preferred_coach', row.fields)
                data.update(self.form_data(row))
        change(data)

        def send():
            response = self.client.post(url, data)
            errors = response.context['errors'] if response.status_code == 200 else None
            self.assertEqual(response.status_code, 302, errors)
        return send

    def admin_reservation(self, substitute):
        self.admin_login()
        return self.admin_post(f'/admin/booking/reservation/{self.reservation.pk}/change/',
                               lambda data: data.update(preferred_coach=substitute.pk, is_preferred_coach=''))

    def admin_inline(self, substitute):
        self.admin_login()

        def change(data):
            prefix = next(key[:-len('-id')] for key in data if key.endswith('-0-id'))
            data[f'{prefix}-preferred_coach'] = substitute.pk
        return self.admin_post(f'/admin/booking/reservationgroup/{self.group.pk}/change/', change)

    def test_every_entry_pays_the_substitute_like_the_control_and_is_idempotent(self):
        for entry in ENTRIES:
            for supplement in (False, True):
                self.reservation.refresh_from_db()
                self.booking.refresh_from_db()
                self.client.logout()
                with self.subTest(entry=entry, supplement=supplement), transaction.atomic():
                    substitute = self.prepare(supplement=supplement, automatic=entry != 'rejection_manual')
                    send = getattr(self, entry)(substitute)
                    send()
                    first = self.state()
                    if entry.startswith('admin_'):
                        # Read-only: the posted coach is ignored, so nothing is replaced or moved.
                        self.assertEqual((first[0], first[1], first[2]),
                                         (APPLIED if supplement else RELEASED, self.coach.pk, True))
                        send()
                        self.assertEqual(self.state(), first)
                        transaction.set_rollback(True)
                        continue
                    self.assertNotEqual((first[1], first[2]), (self.coach.pk, True), 'coach was not replaced')
                    self.assertEqual(first[0], RELEASED)
                    self.assertNotIn('supplement_shift', first[3])
                    self.assertEqual(first[3].get('deferred_coach_fee'), 1400 if supplement else None)
                    self.assertEqual(self.completed_pay(substitute), CONTROL_PAY)
                    send()
                    self.assertEqual(self.state(), first)
                    self.assertEqual(self.completed_pay(substitute), CONTROL_PAY)
                    transaction.set_rollback(True)

    # -- failures and concurrency on the legacy page -------------------------

    def test_legacy_save_failing_in_the_release_writes_nothing_and_can_be_resent(self):
        substitute = self.prepare(supplement=True)
        api = self.coach_login(substitute)
        body = {'id': self.group.pk, 'action': 'save',
                'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': substitute.pk}]}
        before = self.state()
        with patch.object(coach_assignment, 'restored_snapshot', side_effect=RuntimeError('QA')):
            result = self.legacy_post(api, 'api/manager/all_course_permission/', body)
        self.assertEqual(result['code'], 500, result)
        self.assertEqual(self.state(), before)
        result = self.legacy_post(api, 'api/manager/all_course_permission/', body)
        self.assertEqual(result['code'], 100, result)
        self.assertEqual((self.fees(), self.reservation.preferred_coach_id), (RELEASED, substitute.pk))
        self.assertEqual(self.completed_pay(substitute), CONTROL_PAY)

    def test_failure_after_the_first_write_rolls_back_both_legacy_actions(self):
        substitute = self.prepare(supplement=True)
        api = self.coach_login(substitute)
        before = self.state()
        real = coach_assignment.assign_coach

        def write_then_fail(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError('QA')

        for action in ('save', 'schedule'):
            with self.subTest(action), patch('Control.views.assign_coach', side_effect=write_then_fail):
                result = self.legacy_post(api, 'api/manager/all_course_permission/', {
                    'id': self.group.pk, 'action': action,
                    'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': substitute.pk}]})
                self.assertEqual(result['code'], 500, result)
                self.assertEqual(self.state(), before)

    def test_a_supplement_saved_after_the_page_was_read_is_still_released(self):
        substitute = self.prepare(supplement=False)
        stale = Reservation.objects.get(pk=self.reservation.pk)
        self.record_supplement()
        stale.preferred_coach = substitute
        stale.save()
        self.assertEqual(self.fees(), RELEASED)
        self.assertEqual(self.completed_pay(substitute), CONTROL_PAY)

    # -- the model layer covers writers that do not call the service ----------

    def test_every_model_write_releases_the_supplement(self):
        substitute = self.prepare(supplement=True)
        rows = Reservation.objects.filter(pk=self.reservation.pk)

        def save_fields():
            row = rows.get()
            row.preferred_coach = substitute
            row.save(update_fields=['preferred_coach'])

        def undesignate():
            row = rows.get()
            row.is_preferred_coach = False
            row.save()

        def bulk():
            row = rows.get()
            row.preferred_coach = substitute
            Reservation.objects.bulk_update([row], ['preferred_coach'])

        writes = {
            'save_fields': save_fields,
            'undesignate': undesignate,
            'bulk_update': bulk,
            'queryset': lambda: rows.update(preferred_coach=substitute),
            'all_objects': lambda: Reservation.all_objects.filter(pk=self.reservation.pk).update(
                preferred_coach_id=substitute.pk),
            'related_manager': lambda: self.group.reservations.live().update(is_preferred_coach=False),
            'reverse_relation': lambda: self.coach.reservation_set.clear(),
            'assign_coach': lambda: assign_coach(rows.get(), substitute),
            'clear_designation': lambda: clear_designation(rows.get()),
        }
        for name, write in writes.items():
            with self.subTest(name), transaction.atomic():
                write()
                self.assertEqual(self.fees(), RELEASED)
                self.booking.refresh_from_db()
                self.assertEqual(self.booking.fee_snapshot['deferred_coach_fee'], 1400)
                transaction.set_rollback(True)

    def test_writes_that_keep_the_designated_coach_keep_the_split(self):
        self.prepare(supplement=True)
        row = Reservation.objects.get(pk=self.reservation.pk)
        row.save()
        row.status = 'manually_assigned'
        row.save(update_fields=['status'])
        assign_coach(row, self.coach)
        assign_coach(row, str(self.coach.pk), designated=True)
        Reservation.objects.filter(pk=row.pk).update(preferred_coach=self.coach, status='manually_assigned')
        self.assertEqual(self.fees(), APPLIED)
        self.assertEqual((row.course_fee, row.coach_fee), (8600, 1400))


FIELD_NAMES = ASSIGNMENT_FIELDS
# Files that may write the assignment columns directly, and why.
ALLOWED_FILES = {
    'booking/coach_assignment.py': 'the service itself',
    'Client/management/commands/seed_console_demo.py': 'local demo seed; its save() still runs the release',
}
WRITE_CALLS = {'update', 'bulk_update', 'update_or_create', 'get_or_create'}


def _names_a_field(node):
    return any(isinstance(item, ast.Constant) and item.value in FIELD_NAMES for item in ast.walk(node))


def direct_assignment_writes(source):
    """Line numbers that write a coach or designation column without the service.

    Creating a row (create, Model(...)) is allowed: a new row has nothing to release.
    """
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in (item for root in targets for item in ast.walk(root)):
                if isinstance(target, ast.Attribute) and isinstance(target.ctx, ast.Store) and target.attr in FIELD_NAMES:
                    found.add(node.lineno)
                if (isinstance(target, ast.Name) and target.id == 'update_fields'
                        and node.value is not None and _names_a_field(node.value)):
                    found.add(node.lineno)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, 'attr', getattr(node.func, 'id', ''))
            arguments = [*node.args, *(keyword.value for keyword in node.keywords)]
            if name == 'setattr' and len(node.args) > 1 and _names_a_field(node.args[1]):
                found.add(node.lineno)
            if name in WRITE_CALLS:
                inner = [item for value in arguments for item in ast.walk(value)]
                keys = [key for item in inner if isinstance(item, ast.Dict) for key in item.keys if key is not None]
                keywords = [*node.keywords, *(key for item in inner if isinstance(item, ast.Call) for key in item.keywords)]
                if (any(keyword.arg in FIELD_NAMES for keyword in keywords) or any(map(_names_a_field, keys))
                        or name == 'bulk_update' and any(map(_names_a_field, arguments))):
                    found.add(node.lineno)
            if any(keyword.arg == 'update_fields' and _names_a_field(keyword.value) for keyword in node.keywords):
                found.add(node.lineno)
    return sorted(found)


class CoachAssignmentGuardTests(SimpleTestCase):
    def test_only_the_service_writes_coach_or_designation_columns(self):
        root = Path(settings.BASE_DIR)
        offenders, scanned = [], 0
        for path in root.rglob('*.py'):
            relative = path.relative_to(root).as_posix()
            parts = relative.split('/')
            if ({'migrations', 'tests', 'venv', '.venv', 'site-packages'} & set(parts)
                    or parts[-1].startswith(('test_', 'tests')) or relative in ALLOWED_FILES):
                continue
            scanned += 1
            offenders += [f'{relative}:{line}' for line in direct_assignment_writes(
                path.read_text(encoding='utf-8-sig'))]
        self.assertGreater(scanned, 100)
        self.assertEqual(offenders, [], '改教練／解除指定請走 booking.coach_assignment.assign_coach／clear_designation')

    def test_the_scan_recognises_direct_writes(self):
        for source in (
            'row.preferred_coach = coach', 'row.preferred_coach_id = 1', 'row.is_preferred_coach = False',
            'row.preferred_coach, row.status = coach, status', "setattr(row, 'preferred_coach', coach)",
            'rows.update(preferred_coach=None)', 'rows.update(is_preferred_coach=False)',
            "rows.update(**{'preferred_coach_id': 1})", "Reservation.objects.bulk_update(rows, ['preferred_coach'])",
            "rows.update_or_create(pk=1, defaults={'preferred_coach': coach})",
            "row.save(update_fields=['preferred_coach'])", "update_fields += ['is_preferred_coach']",
        ):
            with self.subTest(source):
                self.assertEqual(direct_assignment_writes(source), [1])
        for source in (
            'Reservation.objects.create(preferred_coach=coach)', 'rows.filter(preferred_coach=coach)',
            "data = {'preferred_coach_id': row.preferred_coach_id}", 'assign_coach(row, coach, designated=False)',
        ):
            with self.subTest(source):
                self.assertEqual(direct_assignment_writes(source), [])
