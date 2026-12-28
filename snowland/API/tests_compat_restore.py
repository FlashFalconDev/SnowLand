"""Compatible restore build: the 98/97 write entries are off, their data stays readable."""
from datetime import timedelta

from django.test import TestCase

from API.tests_reconciled_lesson_amendment import CoursePricing, LessonMemberOrigin, PaymentAccount, add_pool_coaches

from API import tests_reconciled_lesson_amendment as amendment
from API.order_group_merge import RESTORE_BLOCKED


class CompatRestoreTests(TestCase):
    Base = amendment.ReconciledLessonAmendmentTests
    Fixtures = Base.Fixtures
    coach = Base.coach
    make_reservation = Base.make_reservation
    confirm_reconciliation = Base.confirm_reconciliation
    snapshot = Base.snapshot
    prepare_addition = Base.prepare_addition
    preview = Base.preview

    def prepare_addition_without_sources(self):
        self.template.max_capacity = 4
        self.template.save(update_fields=['max_capacity'])
        cost = CoursePricing.objects.create(resort=self.resort, base_price_off_peak=10000,
            peak_season_surcharge=0, additional_person_fee=1000, max_capacity=4)
        cost.templates.add(self.template)
        for coach in add_pool_coaches(self.tenant, self.resort, self.kind):
            coach.campuses.add(self.campus)
        PaymentAccount.objects.create(client=self.tenant, name='QA receipt', bank_name='QA bank',
            account_number='QA-123', account_holder='QA', is_default=True)
        self.quote_url = f'/api/admin/snowland/orders/{self.group.pk}/amendment-quote/'
        self.confirm_url = self.quote_url.replace('amendment-quote/', 'amendment-confirm/')
        self.new_date = max(booking.date for booking in self.bookings) + timedelta(days=1)
        courses = [
            {'booking_id': booking.pk, 'template_id': self.template.pk, 'date': str(booking.date),
             'start_time': '09:00', 'end_time': '13:00'}
            for booking in self.bookings
        ]
        self.selected = [
            LessonMemberOrigin.objects.get(booking=self.bookings[0], original_member=self.original['target', 0]),
            LessonMemberOrigin.objects.get(booking=self.bookings[1], original_member=self.original['source', 1]),
        ]
        courses.append({**courses[0], 'booking_id': None, 'date': str(self.new_date),
                        'source_origin_ids': [row.pk for row in self.selected]})
        options = self.api.get(self.quote_url.replace('amendment-quote/', 'amendment-options/'))
        editor = next(row for row in options.data['data']['items'] if row['reservation_id'] == self.target.pk)
        self.assertEqual(editor['lesson_sources'], [])
        self.assertEqual(editor['lesson_source_error'], RESTORE_BLOCKED)
        return {'changes': [{'reservation_id': self.target.pk, 'number_of_people': 2,
            'language': self.target.language, 'equipment': self.target.equipment,
            'ability_level_counts': {'no_exp': 2}, 'is_preferred_coach': False,
            'preferred_coach_id': None, 'courses': courses}]}

    def reconcile_preview(self):
        # The HTTP entry is closed here; build the already-reconciled data through the service.
        from types import SimpleNamespace

        from API.order_group_merge import reconciliation_preview

        data = reconciliation_preview(tenant=self.tenant, user=self.api.handler._force_user,
                                      group_id=self.group.pk, source_id=self.source.pk, target_id=self.target.pk)
        return SimpleNamespace(status_code=200, data={'data': data})

    def setUp(self):
        self.Base.setUp(self)

    def test_reconcile_entries_are_closed(self):
        before = self.snapshot()
        preview = self.api.get(self.merge_url, {'source': self.source.pk, 'reconcile_target': self.target.pk})
        self.assertEqual(preview.status_code, 409)
        result = self.api.post(self.merge_url, {
            'mode': 'reconcile', 'source_reservation_id': self.source.pk,
            'target_reservation_id': self.target.pk, 'preview_token': 'x', 'pairs': []}, format='json')
        self.assertEqual((result.status_code, result.data['msg']), (409, RESTORE_BLOCKED))
        self.assertEqual(self.snapshot(), before)
        origins = self.api.get(self.merge_url, {'origins': self.target.pk})
        self.assertEqual(len(origins.data['data']['origins']), 4)

    def test_split_is_closed(self):
        before = self.snapshot()
        result = self.api.post(f'/api/admin/snowland/orders/{self.group.pk}/group-split/', {
            'action': 'preview', 'reservation_id': self.target.pk,
            'booking_ids': [self.bookings[0].pk]}, format='json')
        self.assertEqual((result.status_code, result.data['reason_code']), (409, 'compat_restore'))
        self.assertEqual(self.snapshot(), before)

    def test_adding_a_lesson_to_a_reconciled_course_is_closed(self):
        draft = self.prepare_addition_without_sources()
        before = self.snapshot()
        result = self.preview(draft)
        self.assertEqual(result.status_code, 400, result.data)
        self.assertIn(RESTORE_BLOCKED, str(result.data))
        self.assertEqual(self.snapshot(), before)
