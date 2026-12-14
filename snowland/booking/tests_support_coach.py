"""支援教練（Coach.is_support_coach）：不占線上名額、不自動排課、不進客人名單；人員路徑與人工分派照舊。"""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from API import tests_order_assignment_scope as scope_fixtures
from API.admin_serializers import CoachAdminSerializer
from Client.models import SiteContent
from Coach.models import Coach, CoachCourseLevel, CoachResort
from . import tests_capacity_recheck as capacity_fixtures
from .api_views import get_group_payment_hold
from .capacity import Slot, private_coach_pool
from .models import Booking, Payment, Reservation, StaffBookingLink
from .scheduler import assign_coachs, get_feasible_coaches
from .staff_link_holds import hold_conflicts


class SupportCoachCapacityTests(TestCase):
    no_default_coach = True
    setUp = capacity_fixtures.CapacityRecheckTests.setUp
    set_limit = capacity_fixtures.CapacityRecheckTests.set_limit
    create_booking = capacity_fixtures.CapacityRecheckTests.create_booking
    add_lesson = capacity_fixtures.CapacityRecheckTests.add_lesson
    sessions = capacity_fixtures.CapacityRecheckTests.sessions
    dates = capacity_fixtures.CapacityRecheckTests.dates
    coach = capacity_fixtures.CapacityRecheckTests.coach
    coach_choices = capacity_fixtures.CapacityRecheckTests.coach_choices
    payment_info = capacity_fixtures.CapacityRecheckTests.payment_info
    counts = capacity_fixtures.CapacityRecheckTests.counts

    def support(self, name='支援教練', *, status='active'):
        coach = self.coach(name, status=status)
        coach.is_support_coach = True
        coach.save(update_fields=['is_support_coach'])
        return coach

    def link(self, **fields):
        return StaffBookingLink.objects.create(
            client=self.client_record, campus=self.campus, created_by=self.user, title='代客測試',
            expires_at=timezone.now() + timedelta(days=1), **fields,
        )

    def fill_own_coaches(self):
        """One own coach, already taken by a coachless order."""
        self.set_limit(1)
        self.create_booking()

    def test_default_is_false_and_serializer_reads_and_writes_it(self):
        coach = self.coach('預設')
        self.assertFalse(coach.is_support_coach)
        self.assertFalse(CoachAdminSerializer(coach).data['is_support_coach'])
        serializer = CoachAdminSerializer(coach, data={'is_support_coach': True}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        coach.refresh_from_db()
        self.assertTrue(coach.is_support_coach)

    def test_pool_excludes_support_unless_staff_asks_for_it(self):
        self.set_limit(2)
        support = self.support()
        public = private_coach_pool(self.private_template, self.resort.pk)
        self.assertEqual(len(public), 2)
        self.assertNotIn(support.pk, public)
        self.assertIn(support.pk, private_coach_pool(self.private_template, self.resort.pk, include_support=True))

    def test_public_calendar_ignores_support_but_marks_support_available(self):
        self.fill_own_coaches()
        self.support()
        result = self.dates()
        self.assertNotIn(str(self.day), result['available_dates'])
        entry = result['unavailable_dates'][str(self.day)]
        self.assertEqual(entry['code'], 'full')
        self.assertTrue(entry['support_available'])
        self.assertEqual(result['support_contact'], 'service')
        session = self.sessions().data[0]
        self.assertTrue(session['is_full'])
        self.assertTrue(session['support_available'])
        self.assertEqual(session['support_contact'], 'service')

    def test_line_contact_follows_the_published_footer_link(self):
        self.fill_own_coaches()
        self.support()
        SiteContent.objects.create(
            client=self.client_record, location_key='site.footer', content_type='setting', status='active', title='頁尾',
            metadata={'social_links': {'line': 'https://line.me/R/ti/p/@qa'}},
        )
        self.assertEqual(self.sessions().data[0]['support_contact'], 'line')
        self.assertEqual(self.dates()['support_contact'], 'line')

    def test_full_without_a_free_support_coach_stays_plain_full(self):
        self.fill_own_coaches()
        result = self.dates()
        self.assertNotIn('support_available', result['unavailable_dates'][str(self.day)])
        self.assertNotIn('support_available', self.sessions().data[0])
        # The support coach is taken by a manual assignment in the same slot.
        support = self.support()
        taken = self.create_booking(is_scheduled=True)
        Reservation.objects.filter(pk=taken.reservation_id).update(preferred_coach=support, status='manually_assigned')
        result = self.dates()
        self.assertNotIn('support_available', result['unavailable_dates'][str(self.day)])
        self.assertNotIn('support_available', self.sessions().data[0])

    def test_support_assignment_does_not_take_public_capacity(self):
        self.set_limit(1)
        support = self.support()
        taken = self.create_booking(is_scheduled=True)
        Reservation.objects.filter(pk=taken.reservation_id).update(preferred_coach=support, status='manually_assigned')
        self.assertIn(str(self.day), self.dates()['available_dates'])

    def test_public_checkout_cannot_use_support_capacity(self):
        self.fill_own_coaches()
        self.support()
        before = self.counts()
        response = self.api.post(self.submit_url, self.payload, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 'slot_full')
        self.assertEqual(self.counts(), before)

    def test_staff_hold_check_counts_support_coaches(self):
        self.fill_own_coaches()
        slot = (Slot(self.private_template, self.day, self.slot.start_time, self.slot.end_time), self.resort.name, None)
        self.assertEqual(hold_conflicts(self.client_record, [slot])[0].code, 'full')
        self.support()
        self.assertEqual(hold_conflicts(self.client_record, [slot]), [])

    def test_staff_link_calendar_and_checkout_count_support(self):
        self.fill_own_coaches()
        self.support()
        link = self.link()
        self.assertIn(str(self.day), self.dates(staff_link=str(link.token))['available_dates'])
        self.assertNotIn('support_available', self.dates(staff_link=str(link.token))['unavailable_dates'].get(str(self.day), {}))
        # A link that is spent or expired no longer unlocks support capacity.
        expired = self.link()
        StaffBookingLink.objects.filter(pk=expired.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertNotIn(str(self.day), self.dates(staff_link=str(expired.token))['available_dates'])

    def test_staff_order_on_support_only_slot_is_blocked_from_payment_until_assigned(self):
        """人員建的單落在只剩支援教練的時段：自動排課不選他 → 排課失敗、付款被擋；人工分派後才放行。"""
        self.fill_own_coaches()
        support = self.support()
        own = Reservation.objects.get()
        other = self.create_booking(is_scheduled=True)
        own_coach = Coach.objects.exclude(pk=support.pk).get()
        Reservation.objects.filter(pk=other.reservation_id).update(preferred_coach=own_coach, status='auto_assigned')
        Reservation.objects.filter(pk=own.pk).update(status='cancelled')
        others_before = list(Reservation.objects.filter(pk=other.reservation_id).values())
        link = self.link()
        response = self.api.post(self.submit_url, {**self.payload, 'staff_link': str(link.token)}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['scheduling_failed'])
        self.assertFalse(response.data['requires_payment'])
        created = Reservation.objects.exclude(pk__in=[own.pk, other.reservation_id]).get()
        self.assertEqual(created.status, 'auto_assignment_failed')
        self.assertIsNone(created.preferred_coach_id)
        # 別人已排好的課完全沒被動到（規則 2A）。
        self.assertEqual(list(Reservation.objects.filter(pk=other.reservation_id).values()), others_before)
        group = created.group
        Payment.objects.get_or_create(reservation_group=group)
        message, code = get_group_payment_hold(group)
        self.assertEqual(code, 'scheduling_failed')
        self.assertEqual(self.payment_info(group).status_code, 400)
        # Staff assigns the support coach by hand: the hold lifts.
        created.preferred_coach = support
        created.status = 'manually_assigned'
        created.save(update_fields=['preferred_coach', 'status'])
        created.bookings.update(is_scheduled=True)
        self.assertEqual(get_group_payment_hold(group), (None, None))

    def test_coach_list_hides_support_coaches_even_when_selectable(self):
        self.set_limit(1)
        support = self.support()
        self.assertTrue(support.customer_selectable)
        ids = {row['pk'] for row in self.coach_choices()['coach_list']}
        self.assertNotIn(support.pk, ids)
        self.assertEqual(len(ids), 1)
        response = self.book_coach(support)
        self.assertEqual(response.status_code, 400, response.data)

    book_coach = capacity_fixtures.CapacityRecheckTests.book_coach


class SupportCoachAssignmentTests(TestCase):
    setUp = scope_fixtures.OrderAssignmentScopeTests.setUp
    coach = scope_fixtures.OrderAssignmentScopeTests.coach

    def support(self):
        coach = self.coach()
        coach.is_support_coach = True
        coach.save(update_fields=['is_support_coach'])
        return coach

    def save_assignment(self, coach):
        return self.api.put(self.url, {
            'action': 'save', 'reservation_updates': [{'reservation_id': self.reservation.id, 'coach_id': coach.id}],
        }, format='json')

    def test_feasible_coaches_skip_support_only_for_automatic_pick(self):
        own, support = self.coach(), self.support()
        args = ('zh', self.resort, self.kind.pk, 'no_exp')
        self.assertEqual([c.pk for c in get_feasible_coaches(*args, automatic_only=True)], [own.pk])
        self.assertEqual({c.pk for c in get_feasible_coaches(*args)}, {own.pk, support.pk})

    def test_auto_assignment_never_picks_support_and_fails_when_only_support_is_left(self):
        self.support()
        success, _ = assign_coachs([self.reservation], new_order=True, fallback=True)
        self.assertFalse(success)
        self.reservation.refresh_from_db()
        self.assertIsNone(self.reservation.preferred_coach_id)  # 呼叫端（結帳）再把狀態標成排課失敗

    def test_auto_assignment_uses_own_coach_when_support_also_exists(self):
        self.support()
        own = self.coach()
        success, _ = assign_coachs([self.reservation], new_order=True, fallback=True)
        self.assertTrue(success)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, own.pk)

    def test_bulk_revert_to_automatic_never_picks_support(self):
        own, support = self.coach(), self.support()
        self.reservation.preferred_coach = support
        self.reservation.status = 'manually_assigned'
        self.reservation.save()
        self.reservation.bookings.update(is_scheduled=True)
        response = self.api.post('/api/admin/snowland/orders/bulk-reschedule/', {'order_ids': [self.group.pk]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.reservation.refresh_from_db()
        self.assertNotEqual(self.reservation.preferred_coach_id, support.pk)
        self.assertEqual(self.reservation.preferred_coach_id, own.pk)

    def test_manual_assignment_to_support_coach_still_works_for_active_and_passive(self):
        support = self.support()
        response = self.save_assignment(support)
        self.assertEqual(response.status_code, 200, response.data)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, support.pk)
        self.assertEqual(self.reservation.status, 'manually_assigned')
        self.assertEqual(get_group_payment_hold(self.group)[1], None)
        # 需確認接課：進等待教練確認，付款被擋。
        self.reservation.preferred_coach = None
        self.reservation.status = 'created'
        self.reservation.save()
        self.reservation.bookings.update(is_scheduled=False)
        Coach.objects.filter(pk=support.pk).update(availability_status='passive')
        response = self.save_assignment(support)
        self.assertEqual(response.status_code, 200, response.data)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'pending_coach_confirmation')
        self.assertEqual(get_group_payment_hold(self.group)[1], 'pending_coach_approval')

    def test_amendment_picker_excludes_support_coach(self):
        from API.order_amendments import _editor_resort_settings

        own, support = self.coach(), self.support()
        listed = {row['id'] for row in _editor_resort_settings(
            self.group, self.reservation, self.resort, [self.template],
        )['coaches']}
        self.assertEqual(listed, {own.pk})

    def payment_link(self):
        return self.api.get(f'{self.url}payment-link/')

    def test_payment_link_is_refused_while_scheduling_failed_and_allowed_after_assignment(self):
        support = self.support()
        Reservation.objects.filter(pk=self.reservation.pk).update(status='auto_assignment_failed')
        response = self.payment_link()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('排課', response.data['msg'])
        self.assertEqual(self.save_assignment(support).status_code, 200)
        self.assertEqual(self.payment_link().status_code, 200)

    def test_current_behaviour_unassigned_created_or_manual_needed_orders_are_not_payment_blocked(self):
        """現況：get_group_payment_hold 只擋 auto_assignment_failed／pending_coach_confirmation 等；
        尚未分派的 created／manual_assignment_needed 不擋付款。本次不新增閘門，只鎖住現況（見 PR 說明）。"""
        for status in ('created', 'manual_assignment_needed'):
            with self.subTest(status=status):
                Reservation.objects.filter(pk=self.reservation.pk).update(status=status)
                self.assertEqual(get_group_payment_hold(self.group), (None, None))
                self.assertEqual(self.payment_link().status_code, 200)
