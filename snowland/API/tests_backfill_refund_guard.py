"""Backfilled designation fee (#242): refunds need a confirmable receipt; split amounts need order_payments."""
import uuid

from django.test import TestCase

from API import tests_amendment_workflow as workflow
from API import tests_order_amendment_confirm as fixtures
from API import tests_order_amendments as quote_fixtures
from API.order_amendment_commit import amendment_summary
from Resorts.models import ResortFee
from booking.models import MemberCourseDocumentRevision, OrderAmendment, Payment, Reservation, ReservationGroup
from booking.operations import record_order_revision

UNCONFIRMABLE = {'import_fingerprint': 'qa-no-receipt'}
CONFIRMABLE = {'amount': 9500, 'import_fingerprint': 'qa-receipt'}
SPLIT_KEYS = ('course', 'coach', 'original_coach_fee_shift')


class BackfillRefundGuardTests(TestCase):
    actor = workflow.AmendmentWorkflowTests.actor
    feature = workflow.AmendmentWorkflowTests.feature
    payload = workflow.AmendmentWorkflowTests.payload
    post = workflow.AmendmentWorkflowTests.post
    amend = workflow.AmendmentWorkflowTests.amend
    make_designation_coach = fixtures.OrderAmendmentConfirmTests.make_designation_coach

    def setUp(self):
        workflow.AmendmentWorkflowTests.setUp(self)
        self.feature(True)
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_general', price=700)
        self.next_coach = self.make_designation_coach('QA新指定')
        self.third_coach = self.make_designation_coach('QA第三指定')

    def set_receipt(self, data):
        # update() keeps updated_at, so a signed quote stays valid while the receipt changes.
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON=data)

    def backfill_draft(self, coach, **changes):
        draft = fixtures.OrderAmendmentConfirmTests.designation_backfill_draft(
            self, preferred_coach_id=coach.pk, **changes)
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        return draft

    def preview(self, draft, expected=200, api=None):
        response = (api or self.api).post(self.url, draft, format='json')
        self.assertEqual(response.status_code, expected, response.data)
        return response.data['data'] if expected == 200 else response

    def confirm(self, draft, quote, expected=201):
        body = fixtures.OrderAmendmentConfirmTests.confirm_body(self, draft, quote)
        response = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, expected, response.data)
        return response

    def backfilled_refund_row(self):
        """Backfill and reprice to a lower fee while the receipt is confirmable."""
        original = self.reservation.preferred_coach
        draft = self.backfill_draft(self.next_coach, reprice_coach_fee=True)
        quote = self.preview(draft)
        self.assertEqual(quote['difference_amount'], -400)
        response = self.confirm(draft, quote)
        return self.group.amendments.get(pk=response.data['data']['id']), draft, original

    def backfill_only_row(self):
        """Backfill with no price change, so the split stays on record."""
        draft = self.backfill_draft(self.reservation.preferred_coach or self.next_coach)
        response = self.confirm(draft, self.preview(draft))
        return self.group.amendments.get(pk=response.data['data']['id'])

    # 1. refunds are capped by a confirmable receipt once a backfill is on record

    def test_preview_blocks_backfilled_refund_without_confirmable_receipt(self):
        draft = self.backfill_draft(self.next_coach, reprice_coach_fee=True)
        self.set_receipt(UNCONFIRMABLE)
        self.assertIn('實收', str(self.preview(draft, 400).data))
        self.assertFalse(self.group.amendments.exists())

    def test_later_amendment_of_backfilled_order_blocks_unconfirmable_refund(self):
        draft = self.backfill_draft(self.next_coach)  # backfill only: no money moves
        self.set_receipt(UNCONFIRMABLE)
        self.confirm(draft, self.preview(draft))
        later = quote_fixtures.OrderAmendmentQuoteTests.draft(
            self, number_of_people=1, equipment=self.reservation.equipment, is_preferred_coach=True,
            preferred_coach_id=self.third_coach.pk, reprice_coach_fee=True)
        self.assertIn('實收', str(self.preview(later, 400).data))
        self.set_receipt(CONFIRMABLE)
        self.assertEqual(self.preview(later)['difference_amount'], -400)

    def test_refund_cap_counts_existing_pending_refund(self):
        row = self.backfill_only_row()
        OrderAmendment.objects.filter(pk=row.pk).update(status='refund_due', balance_amount=-400)  # pending refund
        later = quote_fixtures.OrderAmendmentQuoteTests.draft(
            self, number_of_people=1, equipment=self.reservation.equipment, is_preferred_coach=True,
            preferred_coach_id=self.third_coach.pk, reprice_coach_fee=True)
        self.set_receipt({'amount': 700, 'import_fingerprint': 'qa-receipt'})
        # a second -400 would make 800 pending against a 700 receipt
        self.assertIn('實收', str(self.preview(later, 400).data))
        self.set_receipt({'amount': 800, 'import_fingerprint': 'qa-receipt'})
        self.assertEqual(self.preview(later)['difference_amount'], -400)

    def pending_refund(self, row, amount=1000):
        OrderAmendment.objects.filter(pk=row.pk).update(status='refund_due', balance_amount=-amount)

    def test_price_increase_cannot_store_pending_refund_above_receipt(self):
        # receipt 800, pending refund 1000: a price increase must not store a still-excess pending refund
        row = self.backfill_only_row()
        self.pending_refund(row, 1000)
        ResortFee.objects.filter(resort=self.resort_a, fee_type='coach_general').update(price=1200)  # +100 against pending 1000: stores 900 > receipt 800
        later = quote_fixtures.OrderAmendmentQuoteTests.draft(
            self, number_of_people=1, equipment=self.reservation.equipment, is_preferred_coach=True,
            preferred_coach_id=self.third_coach.pk, reprice_coach_fee=True)
        self.set_receipt({'amount': 800, 'import_fingerprint': 'qa-receipt'})
        response = self.preview(later, 400)
        self.assertIn('實收', str(response.data))
        self.assertEqual(self.group.amendments.count(), 1)

    def test_first_zero_difference_backfill_cannot_keep_pending_refund_above_receipt(self):
        draft = self.backfill_draft(self.reservation.preferred_coach or self.next_coach)
        OrderAmendment.objects.create(
            group=self.group, revision=record_order_revision(self.group, user=self.superuser), request_key=uuid.uuid4(),
            previous_total=9500, new_total=8500, difference_amount=-1000, balance_amount=-1000, status='refund_due')
        self.set_receipt({'amount': 800, 'import_fingerprint': 'qa-receipt'})
        self.assertIn('實收', str(self.preview(draft, 400).data))
        self.assertFalse(OrderAmendment.has_fee_backfill(self.group))

    def test_save_rechecks_receipt(self):
        draft = self.backfill_draft(self.next_coach, reprice_coach_fee=True)
        quote = self.preview(draft)
        self.set_receipt(UNCONFIRMABLE)
        self.confirm(draft, quote, expected=400)
        self.assertFalse(self.group.amendments.exists())

    def test_request_approve_record_and_direct_confirm_need_confirmable_receipt(self):
        row, _, _ = self.backfilled_refund_row()
        self.assertTrue(OrderAmendment.has_fee_backfill(self.group))
        self.set_receipt(UNCONFIRMABLE)
        self.post(row, 'request_refund', expected=409)
        self.set_receipt(CONFIRMABLE)
        self.post(row, 'request_refund')
        self.set_receipt(UNCONFIRMABLE)
        self.post(row, 'approve_refund', expected=409)
        self.set_receipt(CONFIRMABLE)
        self.post(row, 'approve_refund')
        self.set_receipt(UNCONFIRMABLE)
        self.post(row, 'record_refund', confirmed=True, external_reference='QA-R1', expected=409)
        row.refresh_from_db()
        self.assertNotEqual(row.status, 'settled')

    def test_direct_confirm_refund_needs_confirmable_receipt(self):
        row, _, _ = self.backfilled_refund_row()
        self.feature(False)
        balances = self.order_url + 'amendment-balances/'
        self.set_receipt(UNCONFIRMABLE)
        response = self.api.post(balances, self.payload(row, 'confirm_refund', confirmed=True), format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.set_receipt(CONFIRMABLE)
        response = self.api.post(balances, self.payload(row, 'confirm_refund', confirmed=True), format='json')
        self.assertEqual(response.status_code, 200, response.data)

    # 3. orders without a backfill keep the old behaviour

    def test_order_without_backfill_is_unchanged(self):
        self.set_receipt({})
        self.assertFalse(OrderAmendment.has_fee_backfill(self.group))
        row = workflow.AmendmentWorkflowTests.refund(self)
        self.assertFalse(row.requires_confirmed_receipt)
        self.post(row, 'request_refund')
        self.post(row, 'approve_refund')
        self.post(row, 'record_refund', confirmed=True, external_reference='QA-R9')

    # 2. split amounts need order_payments

    def test_quote_hides_backfill_split_without_order_payments(self):
        self.backfill_only_row()
        editor = self.actor('assistant', ['order_view', 'order_edit'])
        later = quote_fixtures.OrderAmendmentQuoteTests.draft(
            self, number_of_people=1, equipment=self.reservation.equipment, is_preferred_coach=True,
            preferred_coach_id=self.third_coach.pk, reprice_coach_fee=True)
        full = self.preview(later)['items'][0]
        self.assertEqual(full['coach_fee_change']['previous_fee'], 1100)
        hidden = self.preview(later, api=editor)['items'][0]
        self.assertNotIn('original_coach_fee', hidden)
        self.assertIsNone(hidden['coach_fee_change'])
        self.assertEqual((hidden['course_fee'], hidden['coach_fee']), (None, None))
        for course in hidden['courses']:
            self.assertFalse(set(SPLIT_KEYS) & set(course.get('fee_snapshot') or {}))

    def test_confirm_summary_hides_backfill_without_order_payments(self):
        row, _, _ = self.backfilled_refund_row()
        self.assertEqual(amendment_summary(row)['original_coach_fee_backfills'][0]['amount'], 1100)
        self.assertEqual(amendment_summary(row, include_fee_backfill=False)['original_coach_fee_backfills'], [])

    def test_order_history_uses_the_viewers_payment_permission(self):
        draft = self.backfill_draft(self.next_coach)
        earlier = record_order_revision(self.group, reason='QA一般修改')
        quote = self.preview(draft)
        response = self.confirm(draft, quote)
        row = self.group.amendments.get(pk=response.data['data']['id'])
        later = record_order_revision(self.group, reason='QA補登後一般修改')
        normal = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a, user=self.manager)
        Reservation.objects.create(group=normal, course_fee=3800, coach_fee=600)
        normal_revision = record_order_revision(normal, reason='QA另一張訂單修改')

        for can_view in (False, True):
            grants = ['order_view', 'order_payments'] if can_view else ['order_view']
            api = self.actor('assistant', grants)
            detail = api.get(self.order_url).data['data']
            orders = api.get(self.order_url.rsplit('/', 2)[0] + '/').data['data']['list']
            listed = next(order for order in orders if order['id'] == self.group.pk)
            history = api.get(self.order_url + 'revisions/').data['data']['list']
            self.assertEqual(detail['total_fee'], quote['previous_total'])
            self.assertEqual(listed['total_fee'], detail['total_fee'])
            for revisions in (detail['revisions'], listed['revisions'], history):
                reasons = {revision['id']: revision['reason'] for revision in revisions}
                self.assertEqual(reasons, {
                    earlier.pk: earlier.reason,
                    row.revision_id: 'QA客人指定教練' if can_view else '補登原指定費',
                    later.pk: later.reason,
                })
            for revisions in (detail['revisions'], history):
                for revision in revisions:
                    with self.subTest(can_view=can_view, revision=revision['version']):
                        saved = self.group.revisions.get(pk=revision['id']).snapshot['reservations'][0]
                        item = revision['snapshot']['reservations'][0]
                        self.assertEqual(item['payable'], saved['payable'])
                        if can_view:
                            self.assertEqual(item, saved)
                        else:
                            self.assertEqual((item['course_fee'], item['coach_fee']), (None, None))
                            self.assertFalse(set(SPLIT_KEYS) & item['bookings'][0]['fee_snapshot'].keys())
            normal_order = next(order for order in orders if order['id'] == normal.pk)
            self.assertEqual(normal_order['total_fee'], 4400)
            self.assertEqual(normal_order['revisions'][0]['reason'], normal_revision.reason)
            normal_detail = api.get(self.order_url.rsplit('/', 2)[0] + f'/{normal.pk}/').data['data']
            self.assertEqual(normal_detail['revisions'][0]['snapshot'], normal_revision.snapshot)

        row.refresh_from_db()
        self.assertEqual((row.reason, row.revision.reason), ('QA客人指定教練', 'QA客人指定教練'))
        self.assertEqual(row.before_snapshot['original_coach_fee_backfills'][0]['reason'], '核對 QA 原收據')

    def test_course_document_history_uses_the_same_operation_summary(self):
        row = self.backfill_only_row()
        archive = MemberCourseDocumentRevision.objects.create(member=self.member, revision=row.revision)
        url = f'/api/admin/snowland/insurance-records/{self.member.pk}/'
        grants = ['insurance_records', 'order_view']
        viewer = self.actor('assistant', grants)
        accountant = self.actor('assistant', [*grants, 'order_payments'])
        for api, reason in ((viewer, '補登原指定費'), (accountant, 'QA客人指定教練')):
            response = api.get(url)
            self.assertEqual(response.status_code, 200)
            history, = response.data['document_history']
            self.assertEqual((history['id'], history['reason']), (archive.pk, reason))

    def test_order_detail_hides_backfilled_reservation_split_without_order_payments(self):
        self.backfilled_refund_row()  # reprice leaves the reservation row split changed by the backfill
        editor = self.actor('assistant', ['order_view', 'order_edit'])
        full = self.api.get(self.order_url).data['data']['reservations'][0]
        hidden = editor.get(self.order_url).data['data']['reservations'][0]
        self.assertEqual((hidden['course_fee'], hidden['coach_fee']), (None, None))
        self.assertEqual(hidden['payment_amount'], full['payment_amount'])

    def test_merged_snapshot_hides_split_by_booking_id(self):
        from API.fee_backfill_mask import BackfillScope, mask_snapshot
        scope = BackfillScope({1}, {10}, {55})
        unrelated = {'id': 100, 'course_fee': 7, 'coach_fee': 8, 'bookings': [{'id': 56}]}
        snapshot = {'reservations': [{'id': 99, 'course_fee': 5, 'coach_fee': 6, 'bookings': [
            {'id': 55, 'fee_snapshot': {'course': 1, 'coach': 2, 'original_coach_fee_shift': 3, 'addon': 4}}]}, unrelated]}
        item, other = mask_snapshot(snapshot, scope)['reservations']
        self.assertEqual((item['course_fee'], item['coach_fee']), (None, None))
        self.assertEqual(item['bookings'][0]['fee_snapshot'], {'addon': 4})
        self.assertEqual(other, unrelated)

    def test_quote_masks_whole_order_when_backfilled_lesson_is_merged_away(self):
        # The backfilled lesson moved into another course group, so the preview no longer lists it.
        from API.fee_backfill_mask import mask_quote
        self.backfill_only_row()
        quote = {'items': [{'reservation_id': 987654, 'courses': [{'booking_id': 987655}],
                            'course_fee': 5000, 'coach_fee': 1100}],
                 'breakdown': {'coach_fee_unrecorded': True, 'rows': [
                     {'key': 'course', 'label': 'c', 'previous': 5000, 'new': 4000, 'difference': -1000},
                     {'key': 'coach', 'label': 'k', 'previous': 1100, 'new': 1100, 'difference': 0}]}}
        masked = mask_quote(quote, self.group)
        self.assertEqual([row['key'] for row in masked['breakdown']['rows']], ['course_coach'])
        self.assertIsNone(masked['items'][0]['course_fee'])
        self.assertIsNone(masked['items'][0]['coach_fee'])

    def test_editor_unassign_quote_difference_stays_visible(self):
        # Not masked on purpose: the difference is the order-level change the editor must sign and, if it is a
        # refund, settle. It equals new_total - previous_total, which stay visible; the split stays hidden.
        self.backfill_only_row()
        editor = self.actor('assistant', ['order_view', 'order_edit'])
        draft = quote_fixtures.OrderAmendmentQuoteTests.draft(
            self, number_of_people=1, equipment=self.reservation.equipment, is_preferred_coach=False,
            reprice_coach_fee=True)
        quote = self.preview(draft, api=editor)
        self.assertEqual(quote['new_total'] - quote['previous_total'], quote['difference_amount'])
        self.assertEqual(quote['difference_amount'], -1100)
        self.assertIsNone(quote['items'][0]['coach_fee_change'])
