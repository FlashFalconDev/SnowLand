from datetime import time, timedelta
from uuid import uuid4
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import time as system_time

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.admin.widgets import AdminSplitDateTime
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db import close_old_connections, transaction
from django.forms import FileInput, JSONField
from django.test import Client as DjangoClient, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from API import tests_order_assignment_scope as fixtures
from Client.models import Client
from Coursekit.models import CourseTemplate, CourseType
from Resorts.models import Resorts
from booking.insurance_ledger_models import InsuranceLedgerEntry, InsurancePrepaidAccount
from booking.models import (
    Booking, CourseEvaluation, InsuranceIdentityCorrection, LearnerProfile, LessonMemberOrigin, MemberCourseDocumentRevision, MemberDetail,
    MemberWaiverSignature, NotificationDelivery, OrderAmendment, OrderDiscountUsage, OrderRevision, ParticipantInvitation, Payment,
    Reservation, ReservationGroup,
)
from booking.participants import ensure_reservation_members


class OrderGroupMergeTests(TestCase):
    coach = fixtures.OrderAssignmentScopeTests.coach

    def setUp(self):
        fixtures.OrderAssignmentScopeTests.setUp(self)
        self.merge_url = f'/api/admin/snowland/orders/{self.group.id}/group-merge/'
        self.target = self.reservation
        Reservation.objects.filter(pk=self.target.pk).update(
            number_of_people=2, course_fee=5000, coach_fee=300, payment_amount=5300, total_fee=5300)
        self.target.refresh_from_db()
        self.source = self.make_reservation(days=3, fee=4000)

    def make_reservation(self, days, fee, group=None, resort=None):
        reservation = Reservation.objects.create(
            group=group or self.group, resort=resort or self.resort, course_type=self.kind,
            course_template=self.template, max_ability_level='no_exp', number_of_people=2, status='created',
            course_fee=fee, language_fee=0)
        Booking.objects.create(reservation=reservation, date=timezone.localdate() + timedelta(days=days),
                               start_time=time(9), end_time=time(13), course_template=self.template)
        return reservation

    def merge(self, source=None, target=None):
        return self.api.post(self.merge_url, {
            'source_reservation_id': (source or self.source).pk,
            'target_reservation_id': (target or self.target).pk}, format='json')

    def candidate(self):
        response = self.api.get(self.merge_url, {'source': self.source.pk})
        self.assertEqual(response.status_code, 200, response.data)
        row, = response.data['data']['targets']
        return row

    def totals(self, group=None):
        group = group or self.group
        live = group.reservations.live()
        return (sum(r.payment_amount for r in live), Booking.objects.live().filter(reservation__group=group).count())

    def test_merge_keeps_total_and_booking_count_and_soft_deletes_source(self):
        before = self.totals()
        response = self.merge()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.totals(), before)
        self.source.refresh_from_db()
        self.target.refresh_from_db()
        self.assertTrue(self.source.is_deleted)
        self.assertEqual(self.target.bookings.live().count(), 2)
        self.assertEqual(self.target.payment_amount, 5300 + 4000)
        revision = OrderRevision.objects.filter(group=self.group).latest('version')
        self.assertEqual(revision.difference_amount, 0)
        self.assertIn('併入同組', revision.reason)
        self.assertTrue(LogEntry.objects.filter(object_id=str(self.target.pk), change_message__contains='併入同組').exists())

    def test_no_coach_leaves_group_for_auto_scheduling(self):
        self.assertEqual(self.merge().status_code, 200)
        self.target.refresh_from_db()
        self.assertIsNone(self.target.preferred_coach_id)
        self.assertFalse(self.target.bookings.live().filter(is_scheduled=True).exists())

    def test_target_coach_is_applied_to_moved_bookings(self):
        coach = self.coach()
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manually_assigned')
        Booking.objects.filter(reservation=self.target).update(is_scheduled=True)
        response = self.merge()
        self.assertEqual(response.status_code, 200, response.data)
        self.target.refresh_from_db()
        self.assertEqual(self.target.preferred_coach_id, coach.pk)
        self.assertEqual(self.target.bookings.live().filter(is_scheduled=True).count(), 2)

    def test_coach_conflict_blocks_and_changes_nothing(self):
        coach = self.coach()
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manually_assigned')
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        busy = self.make_reservation(days=3, fee=1, group=other_group)
        Reservation.objects.filter(pk=busy.pk).update(preferred_coach=coach, status='manually_assigned')
        Booking.objects.filter(reservation=busy).update(is_scheduled=True)
        before = self.totals()
        response = self.merge()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(self.totals(), before)
        self.source.refresh_from_db()
        self.assertFalse(self.source.is_deleted)
        self.assertEqual(self.source.bookings.live().count(), 1)
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), 0)

    def test_only_source_has_coach_is_rejected(self):
        Reservation.objects.filter(pk=self.source.pk).update(preferred_coach=self.coach())
        self.assertEqual(self.merge().status_code, 400)

    def test_paid_order_gets_no_amendment(self):
        Payment.objects.filter(pk=self.payment.pk).update(status='paid')
        self.assertEqual(self.merge().status_code, 200)
        self.assertFalse(OrderAmendment.objects.filter(group=self.group).exists())

    def test_started_lessons_are_blocked(self):
        Booking.objects.filter(reservation=self.source).update(date=timezone.localdate() - timedelta(days=1))
        response = self.merge()
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)

    def test_evaluated_lessons_are_blocked(self):
        member = MemberDetail.objects.create(reservation=self.source, insurance_data={'full_name': 'QA'})
        CourseEvaluation.objects.create(booking=self.source.bookings.get(), member=member)
        self.assertEqual(self.merge().status_code, 409)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)

    def test_unsettled_amendment_blocks(self):
        from booking.operations import record_order_revision
        revision = record_order_revision(self.group, user=None)
        OrderAmendment.objects.create(
            group=self.group, revision=revision, request_key=uuid4(), request_fingerprint='x', reason='t',
            previous_total=1, new_total=2, difference_amount=1, balance_amount=1, status='topup_due')
        response = self.merge()
        self.assertEqual(response.status_code, 409)
        self.assertIn('尚未結清', response.data['msg'])

    def test_cross_order_is_rejected(self):
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        foreign = self.make_reservation(days=3, fee=100, group=other_group)
        response = self.merge(source=foreign)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Reservation.objects.get(pk=foreign.pk).is_deleted)

    def test_cross_resort_headcount_and_course_type_are_rejected(self):
        Reservation.objects.filter(pk=self.source.pk).update(resort=self.other_resort)
        self.assertIn('雪場', self.merge().data['msg'])
        Reservation.objects.filter(pk=self.source.pk).update(resort=self.resort, number_of_people=3)
        self.assertIn('人數', self.merge().data['msg'])
        Reservation.objects.filter(pk=self.source.pk).update(number_of_people=2, course_type=None)
        self.assertIn('課程類型', self.merge().data['msg'])
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)

    def test_candidates_lists_reasons(self):
        Reservation.objects.filter(pk=self.source.pk).update(number_of_people=3)
        response = self.api.get(f'{self.merge_url}?source={self.source.pk}')
        self.assertEqual(response.status_code, 200)
        row, = response.data['data']['targets']
        self.assertFalse(row['eligible'])
        self.assertIn('人數', row['reason'])

    def test_same_name_same_category_different_type_and_missing_types_block(self):
        other_kind = CourseType.objects.create(category=self.kind.category, name=self.kind.name)
        other_template = CourseTemplate.objects.create(course_type=other_kind, name=self.template.name, duration_hours=4)
        Reservation.objects.filter(pk=self.source.pk).update(course_template=other_template)
        Booking.objects.filter(reservation=self.source).update(course_template=other_template)
        cases = [
            (other_kind.pk, self.kind.pk, '兩組課程的課程類型不同'),
            (None, self.kind.pk, '來源課程未設定課程類型'),
            (self.kind.pk, None, '目標課程未設定課程類型'),
            (None, None, '來源與目標課程皆未設定課程類型'),
        ]
        for source_type, target_type, reason in cases:
            with self.subTest(source_type=source_type, target_type=target_type):
                Reservation.objects.filter(pk=self.source.pk).update(course_type_id=source_type)
                Reservation.objects.filter(pk=self.target.pk).update(course_type_id=target_type)
                before = list(self.group.reservations.order_by('pk').values())
                bookings = list(Booking.objects.filter(reservation__group=self.group).order_by('pk').values())
                candidate = self.candidate()
                response = self.merge()
                self.assertFalse(candidate['eligible'])
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(candidate['reason'], reason + '，不能併組')
                self.assertEqual(candidate['reason'], response.data['msg'])
                self.assertEqual(list(self.group.reservations.order_by('pk').values()), before)
                self.assertEqual(list(Booking.objects.filter(reservation__group=self.group).order_by('pk').values()), bookings)
                self.assertFalse(self.group.revisions.exists())

    def test_order_details_and_merge_preserve_different_daily_templates(self):
        full_day = CourseTemplate.objects.create(course_type=self.kind, name='QA全天', duration_hours=8)
        Reservation.objects.filter(pk=self.source.pk).update(course_template=full_day)
        Booking.objects.filter(reservation=self.source).update(course_template=full_day, end_time=time(17))
        Booking.objects.create(reservation=self.target, course_template=full_day,
                               date=timezone.localdate() + timedelta(days=4), start_time=time(9), end_time=time(17))
        details = self.api.get(self.url)
        self.assertEqual(details.status_code, 200, details.data)
        rows = {row['id']: row for row in details.data['data']['reservations']}
        for reservation, templates in ((self.source, [full_day]), (self.target, [self.template, full_day])):
            row = rows[reservation.pk]
            self.assertEqual(row['course_type_id'], self.kind.pk)
            self.assertEqual(row['course_category_id'], self.kind.category_id)
            self.assertCountEqual([booking['course_template_name'] for booking in row['bookings']],
                                  [template.name for template in templates])
        before = list(Booking.objects.filter(reservation__group=self.group).order_by('pk').values_list(
            'pk', 'course_template_id', 'date', 'start_time', 'end_time'))
        totals = self.totals()
        self.assertTrue(self.candidate()['eligible'])
        self.assertEqual(self.merge().status_code, 200)
        self.assertEqual(self.totals(), totals)
        self.assertEqual(list(self.target.bookings.live().order_by('pk').values_list(
            'pk', 'course_template_id', 'date', 'start_time', 'end_time')), before)

    # ---- 第 1 輪審查修正 ----
    def test_overlapping_lessons_are_blocked_without_coach(self):
        Booking.objects.filter(reservation=self.source).update(date=self.target.bookings.get().date)
        response = self.merge()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('重疊', response.data['msg'])
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)
        row, = self.api.get(f'{self.merge_url}?source={self.source.pk}').data['data']['targets']
        self.assertFalse(row['eligible'])

    def test_higher_source_ability_is_enforced_and_kept(self):
        coach = self.coach()
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manually_assigned')
        from Coach.models import CoachCourseLevel
        CoachCourseLevel.objects.filter(coach=coach).update(ability_levels=['no_exp'])
        Reservation.objects.filter(pk=self.source.pk).update(max_ability_level='level4')
        response = self.merge()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)
        self.assertEqual(Reservation.objects.get(pk=self.target.pk).max_ability_level, 'no_exp')
        CoachCourseLevel.objects.filter(coach=coach).update(ability_levels=['level6'])
        self.assertEqual(self.merge().status_code, 200)
        self.assertEqual(Reservation.objects.get(pk=self.target.pk).max_ability_level, 'level4')

    def test_missing_booking_template_is_backfilled_and_representative_template_used(self):
        senior = CourseTemplate.objects.create(course_type=self.kind, name='QA八小時', duration_hours=8)
        Reservation.objects.filter(pk=self.source.pk).update(course_template=senior)
        Booking.objects.filter(reservation=self.source).update(course_template=None)
        Booking.objects.filter(reservation=self.target).update(course_template=None)
        self.assertEqual(self.merge().status_code, 200)
        self.target.refresh_from_db()
        self.assertEqual(self.target.course_template_id, senior.pk)
        self.assertEqual(sorted(self.target.bookings.live().values_list('course_template_id', flat=True)),
                         sorted([self.template.pk, senior.pk]))

    def test_rejected_coach_of_source_blocks_and_is_merged(self):
        coach = self.coach()
        self.source.rejected_coaches.add(coach)
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manually_assigned')
        response = self.merge()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)
        self.assertFalse(self.target.rejected_coaches.exists())
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=None, status='created')
        self.assertEqual(self.merge().status_code, 200)
        self.assertEqual(list(self.target.rejected_coaches.all()), [coach])

    def test_discount_usage_moves_to_target(self):
        Reservation.objects.filter(pk=self.source.pk).update(discount_code='SNOW', discount_name='x', discount_amount=100)
        OrderDiscountUsage.objects.create(reservation=self.source, rule_id=7, checkout_key=uuid4())
        self.assertEqual(self.merge().status_code, 200)
        self.assertEqual(list(OrderDiscountUsage.objects.values_list('reservation_id', flat=True)), [self.target.pk])

    def test_members_move_when_target_has_none_and_block_when_both_have(self):
        member = MemberDetail.objects.create(reservation=self.source, insurance_data={'full_name': 'QA'},
                                             insurance_processing_status='insured')
        self.assertEqual(self.merge().status_code, 200)
        member.refresh_from_db()
        self.assertEqual(member.reservation_id, self.target.pk)
        self.assertFalse(member.is_deleted)

    def test_members_on_both_sides_block_even_with_equal_counts(self):
        MemberDetail.objects.create(reservation=self.target, insurance_data={'full_name': 'A'})
        MemberDetail.objects.create(reservation=self.source, insurance_data={'full_name': 'B'},
                                    insurance_processing_status='insured', waiver_completed_at=timezone.now())
        response = self.merge()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)

    def reconciled_rosters(self):
        owner = User.objects.create_user('reconcile-qa')
        ReservationGroup.objects.filter(pk=self.group.pk).update(user=owner)
        source_members, target_members = [], []
        for index in range(2):
            profile = LearnerProfile.objects.create(client=self.tenant, owner=owner, name=f'QA {index}')
            source_members.append(MemberDetail.objects.create(
                reservation=self.source, user=owner, learner=profile, insurance_processing_status='insured',
                insurance_completed_at=timezone.now(), waiver_completed_at=timezone.now(),
            ))
            target_members.append(MemberDetail.objects.create(reservation=self.target, user=owner, learner=profile))
        return source_members, target_members

    def reconcile_preview(self):
        return self.api.get(self.merge_url, {'source': self.source.pk, 'reconcile_target': self.target.pk})

    def confirm_reconciliation(self, preview, *, pairs=None):
        from API.order_group_merge import merge_reservations
        if pairs is None:
            pairs = [{key: pair[key] for key in ('source_member_id', 'target_member_id')} for pair in preview['pairs']]
        return merge_reservations(
            tenant=self.tenant, user=User.objects.get(username='hq'), group_id=self.group.pk,
            source_id=self.source.pk, target_id=self.target.pk,
            reconciliation={'token': preview['token'], 'pairs': pairs},
        )

    def admin_post_during_merge(self, url, data):
        """併組剛好在後台表單讀完資料、取得客戶鎖之前完成。"""
        from django.db.models.query import QuerySet
        self.reconciled_rosters()
        preview = self.reconcile_preview().data['data']
        admin = DjangoClient()
        admin.force_login(User.objects.create_superuser('qa139-race', email='qa139-race@example.test'))
        original, merged = QuerySet.select_for_update, []

        def lock(queryset, *args, **kwargs):
            if queryset.model is Client and not merged:
                merged.append(True)
                self.confirm_reconciliation(preview)
            return original(queryset, *args, **kwargs)

        with patch.object(QuerySet, 'select_for_update', lock):
            response = admin.post(url, {**data, '_save': 'Save'})
        self.assertTrue(merged)
        return response

    def test_django_admin_rereads_lesson_after_concurrent_reconciliation(self):
        booking = self.source.bookings.get()
        other = self.make_reservation(days=9, fee=1)
        for reservation in (other, self.source):  # 移到別組，以及沒改預約的一般存檔
            with self.subTest(reservation=reservation.pk), transaction.atomic():
                response = self.admin_post_during_merge(reverse('admin:booking_booking_change', args=[booking.pk]), {
                    'reservation': reservation.pk, 'date': str(booking.date), 'start_time': '09:00',
                    'end_time': '13:00', 'course_template': self.template.pk, 'course_type': 'QA',
                    'course_name': 'QA', 'fee_snapshot': '{}'})
                self.assertContains(response, '剛被其他操作變更')
                self.assertEqual(Booking.objects.get(pk=booking.pk).reservation_id, self.target.pk)
                transaction.set_rollback(True)

    def test_django_admin_rereads_reservation_group_after_concurrent_reconciliation(self):
        other = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        response = self.admin_post_during_merge(
            reverse('admin:booking_reservation_change', args=[self.source.pk]),
            self.admin_reservation_data(self.source, other))
        # 來源已被併組封存，Django 改以唯讀頁呈現，錯誤只留在表單物件上。
        self.assertEqual(response.status_code, 200)
        self.assertIn('剛被其他操作變更', str(response.context['adminform'].form.errors))
        self.assertTrue(Reservation.all_objects.get(pk=self.source.pk).is_deleted)
        self.assertEqual(Reservation.all_objects.get(pk=self.source.pk).group_id, self.group.pk)

    def admin_reservation_data(self, reservation, group):
        """以後台表單目前的初始值組出送出內容，只換掉所屬分組。"""
        admin = DjangoClient()
        admin.force_login(User.objects.get_or_create(
            username='qa139-form', defaults={'is_staff': True, 'is_superuser': True})[0])
        response = admin.get(reverse('admin:booking_reservation_change', args=[reservation.pk]))
        form = response.context['adminform'].form
        data = {}
        for bound in form:
            value, widget = bound.value(), bound.field.widget
            if isinstance(widget, AdminSplitDateTime):
                names = [bound.html_name]
                if bound.field.show_hidden_initial:
                    names.append(bound.html_initial_name)
                for name in names:
                    data.update({f'{name}_{i}': str(part) for i, part in enumerate(widget.decompress(value))
                                 if part is not None})
                continue
            if isinstance(bound.field, JSONField) or (
                    value is not None and value is not False and not isinstance(widget, FileInput)):
                data[bound.html_name] = value
            if bound.field.show_hidden_initial and value is not None:
                data[bound.html_initial_name] = value
        data['group'] = group.pk
        return data

    def test_django_admin_group_change_is_blocked_only_with_lesson_origins(self):
        admin = DjangoClient()
        admin.force_login(User.objects.create_superuser('qa139-group', email='qa139-group@example.test'))
        other = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        plain = self.make_reservation(days=9, fee=1, group=ReservationGroup.objects.create(
            client=self.tenant, campus=self.campus))
        url = reverse('admin:booking_reservation_change', args=[plain.pk])
        response = admin.post(url, {**self.admin_reservation_data(plain, other), '_save': 'Save'})
        self.assertEqual(response.status_code, 302, response.context and response.context['adminform'].form.errors)
        self.assertEqual(Reservation.objects.get(pk=plain.pk).group_id, other.pk)

        self.reconciled_rosters()
        self.confirm_reconciliation(self.reconcile_preview().data['data'])
        # 移出已核對組，以及把一般預約移進已核對組。
        for reservation, group in ((self.target, other), (plain, self.group)):
            with self.subTest(reservation=reservation.pk):
                before = Reservation.objects.get(pk=reservation.pk).group_id
                url = reverse('admin:booking_reservation_change', args=[reservation.pk])
                response = admin.post(url, {**self.admin_reservation_data(reservation, group), '_save': 'Save'})
                self.assertContains(response, '不能在此變更所屬分組')
                self.assertEqual(Reservation.objects.get(pk=reservation.pk).group_id, before)

    def test_reconciliation_preserves_original_per_lesson_records(self):
        from booking.lesson_member_origins import members_for_booking, origins_for_booking
        source_members, target_members = self.reconciled_rosters()
        source_booking, target_booking = self.source.bookings.get(), self.target.bookings.get()
        actor = User.objects.get(username='hq')
        account = InsurancePrepaidAccount.objects.create(client=self.tenant, currency='TWD', balance=100)
        ledger = InsuranceLedgerEntry.objects.create(
            account=account, sequence=1, kind='deduction', amount=10, balance_after=90,
            member=source_members[0], member_record_id=source_members[0].pk, order_id=self.group.pk, actor=actor,
        )
        before = self.totals()
        payment = Payment.objects.filter(pk=self.payment.pk).values().get()
        notification_count = NotificationDelivery.objects.count()
        member_state = {row.pk: MemberDetail.all_objects.filter(pk=row.pk).values().get()
                        for row in source_members + target_members}
        preview = self.reconcile_preview()
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['data']['groups'][0]['dates'], [str(source_booking.date)])
        self.assertEqual(LessonMemberOrigin.objects.count(), 0)
        self.assertEqual(self.merge().status_code, 400)  # Existing guard requires explicit reconciliation.
        data = preview.data['data']
        payload = {'source_reservation_id': self.source.pk, 'target_reservation_id': self.target.pk,
                   'mode': 'reconcile', 'preview_token': data['token'],
                   'pairs': [{key: pair[key] for key in ('source_member_id', 'target_member_id')} for pair in data['pairs']]}
        confirmed = self.api.post(self.merge_url, payload, format='json')
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(self.api.post(self.merge_url, payload, format='json').status_code, 400)
        self.assertEqual(self.totals(), before)
        self.assertEqual(Payment.objects.filter(pk=self.payment.pk).values().get(), payment)
        self.assertEqual(NotificationDelivery.objects.count(), notification_count)
        self.source.refresh_from_db()
        source_booking.refresh_from_db()
        target_booking.refresh_from_db()
        self.assertTrue(self.source.is_deleted)
        self.assertEqual(source_booking.reservation_id, self.target.pk)
        self.assertEqual(self.target.members.live().count(), 2)
        self.assertEqual(set(members_for_booking(source_booking)), set(source_members))
        self.assertEqual(set(members_for_booking(target_booking)), set(target_members))
        self.assertEqual(LessonMemberOrigin.objects.count(), 4)
        self.assertEqual(set(origins_for_booking(source_booking).values_list('original_reservation_id', flat=True)), {self.source.pk})
        self.assertEqual(set(origins_for_booking(source_booking).values_list('logical_member_id', flat=True)), {row.pk for row in target_members})
        self.assertEqual({pk: MemberDetail.all_objects.filter(pk=pk).values().get() for pk in member_state}, member_state)
        revision = OrderRevision.objects.get(group=self.group)
        self.assertEqual(revision.created_by.username, 'hq')
        self.assertEqual(revision.difference_amount, 0)
        self.assertEqual(set(revision.lesson_member_origins.values_list('evidence_kind', flat=True)), {'learner_profile'})
        ledger.refresh_from_db()
        self.assertEqual(ledger.member_id, source_members[0].pk)
        self.assertEqual(InsuranceLedgerEntry.objects.count(), 1)
        response = self.api.get(self.merge_url, {'origins': self.target.pk})
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data['data']['origins']
        self.assertEqual(len(rows), 4)
        first = next(row for row in rows if row['original_member_id'] == source_members[0].pk)
        pending = next(row for row in rows if row['original_member_id'] == target_members[0].pk)
        self.assertEqual(first['insurance_status'], 'insured')
        self.assertEqual(first['ledger_count'], 1)
        self.assertEqual(pending['insurance_status'], 'pending')
        self.assertEqual(pending['ledger_count'], 0)
        self.assertNotIn('insurance_data', str(response.data))
        source_record = self.api.get(f'/api/admin/snowland/insurance-records/{source_members[0].pk}/')
        target_record = self.api.get(f'/api/admin/snowland/insurance-records/{target_members[0].pk}/')
        self.assertEqual(source_record.status_code, 200, source_record.data)
        self.assertEqual(target_record.status_code, 200, target_record.data)
        self.assertEqual(source_record.data['course_dates'], [source_booking.date])
        self.assertEqual(target_record.data['course_dates'], [target_booking.date])
        evaluation = CourseEvaluation.objects.create(booking=source_booking, member=source_members[0])
        self.assertTrue(CourseEvaluation.objects.live().filter(pk=evaluation.pk).exists())
        self.api.force_authenticate(source_members[0].user)
        member_center = self.api.get('/booking/snowland/api/member-center/')
        self.assertEqual(member_center.status_code, 200, member_center.data)
        forms = {form['id']: form for form in member_center.data['pre_course_forms']}
        self.assertEqual(forms[source_members[0].pk]['course_dates'], [str(source_booking.date)])
        self.assertEqual(forms[target_members[0].pk]['course_dates'], [str(target_booking.date)])
        self.assertEqual(forms[source_members[0].pk]['reservation_id'], self.target.pk)

    def test_reconciled_split_restores_exact_archived_origin_then_remerges(self):
        from booking.lesson_member_origins import members_for_booking, evidence_dates
        from API.order_group_split import preview_group_split, confirm_group_split
        source_members, target_members = self.reconciled_rosters()
        actor = User.objects.get(username='hq')
        account = InsurancePrepaidAccount.objects.create(client=self.tenant, currency='TWD', balance=90)
        ledger = InsuranceLedgerEntry.objects.create(account=account, sequence=1, kind='deduction', amount=10,
            balance_after=90, member=source_members[0], member_record_id=source_members[0].pk, order_id=self.group.pk, actor=actor)
        signature = MemberWaiverSignature.objects.create(member=source_members[0], signer=actor, signer_name='Synthetic learner',
            signer_role='self', signed_at=timezone.now(), document_version='synthetic-v1', document_snapshot='Synthetic',
            media_consent='decline', strokes=[])
        original_ledger = InsuranceLedgerEntry.objects.filter(pk=ledger.pk).values().get()
        original_signature = MemberWaiverSignature.objects.filter(pk=signature.pk).values().get()
        source_booking = self.source.bookings.get()
        target_booking = self.target.bookings.get()
        Booking.objects.filter(pk=source_booking.pk).update(fee_snapshot={'course': 4000, 'coach': 0})
        Booking.objects.filter(pk=target_booking.pk).update(fee_snapshot={'course': 5000, 'coach': 300})
        self.confirm_reconciliation(self.reconcile_preview().data['data'])
        args = dict(tenant=self.tenant, user=User.objects.get(username='hq'), order_id=self.group.pk)
        preview = preview_group_split(**args, reservation_id=self.target.pk, selected_ids=[source_booking.pk])
        self.assertTrue(preview['can_confirm'], preview)
        self.assertTrue(preview['restore_available'])
        self.assertEqual(preview['restore_reservation_id'], self.source.pk)
        result = confirm_group_split(**args, token=preview['preview_token'])
        self.assertEqual(result['new_reservation_id'], self.source.pk)
        self.source.refresh_from_db()
        self.assertFalse(self.source.is_deleted)
        source_booking.refresh_from_db()
        self.assertEqual(set(members_for_booking(source_booking)), set(source_members))
        self.assertEqual(evidence_dates(source_members[0]), [source_booking.date])
        self.assertEqual(evidence_dates(target_members[0]), [target_booking.date])
        self.assertEqual(self.totals(), (9300, 2))
        self.confirm_reconciliation(self.reconcile_preview().data['data'])
        source_booking.refresh_from_db()
        self.assertEqual(set(members_for_booking(source_booking)), set(source_members))
        self.assertEqual(self.totals(), (9300, 2))
        self.assertEqual(InsuranceLedgerEntry.objects.filter(pk=ledger.pk).values().get(), original_ledger)
        self.assertEqual(MemberWaiverSignature.objects.filter(pk=signature.pk).values().get(), original_signature)
        self.assertEqual(InsuranceLedgerEntry.objects.count(), 1)
        self.assertEqual(MemberWaiverSignature.objects.count(), 1)

    def test_split_keeps_original_evaluation_and_document_history_and_merge_guard(self):
        from booking.lesson_member_origins import members_for_booking
        from API.order_group_split import preview_group_split, confirm_group_split
        source_members, _ = self.reconciled_rosters()
        source_booking = self.source.bookings.get()
        target_booking = self.target.bookings.get()
        Booking.objects.filter(pk=source_booking.pk).update(fee_snapshot={'course': 4000, 'coach': 0})
        Booking.objects.filter(pk=target_booking.pk).update(fee_snapshot={'course': 5000, 'coach': 300})
        self.confirm_reconciliation(self.reconcile_preview().data['data'])
        revision = OrderRevision.objects.get(group=self.group)
        document = MemberCourseDocumentRevision.objects.create(member=source_members[0], revision=revision,
            snapshot={'media_consent': 'decline', 'original_date': str(source_booking.date)})
        evaluation = CourseEvaluation.objects.create(booking=source_booking, member=source_members[0], self_assessment={'synthetic': True})
        args = dict(tenant=self.tenant, user=User.objects.get(username='hq'), order_id=self.group.pk)
        preview = preview_group_split(**args, reservation_id=self.target.pk, selected_ids=[source_booking.pk])
        self.assertTrue(preview['can_confirm'], preview)
        result = confirm_group_split(**args, token=preview['preview_token'])
        self.assertTrue(result['restored_original_group'])
        source_booking.refresh_from_db()
        self.assertEqual(set(members_for_booking(source_booking)), set(source_members))
        self.assertTrue(CourseEvaluation.objects.live().filter(pk=evaluation.pk, member=source_members[0], booking=source_booking).exists())
        self.assertTrue(MemberCourseDocumentRevision.all_objects.filter(pk=document.pk, member=source_members[0], revision=revision).exists())
        self.assertEqual(self.reconcile_preview().status_code, 409)
    def test_reconciled_evaluation_display_name_uses_the_original_seat(self):
        from Coach.models import Coach
        from Control.models import TenantStaffMembership
        from rest_framework.test import APIClient

        source, target = self.reconciled_rosters()
        MemberDetail.all_objects.filter(pk__in=[member.pk for member in source + target]).update(
            insurance_data={'full_name': 'QA Same Name'},
        )
        preview = self.reconcile_preview()
        self.assertEqual(preview.status_code, 200, preview.data)
        self.confirm_reconciliation(preview.data['data'])
        coach_user = User.objects.create_user('reconcile-evaluation-coach')
        coach = Coach.objects.create(client=self.tenant, user=coach_user)
        TenantStaffMembership.objects.create(client=self.tenant, user=coach_user, is_coach=True, role='coach')
        coach_api = APIClient()
        coach_api.force_authenticate(coach_user)
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='completed')
        source_booking = LessonMemberOrigin.objects.get(original_member=source[0]).booking
        evaluation = CourseEvaluation.objects.create(booking=source_booking, member=source[0], coach=coach)
        url = '/api/admin/snowland/coach/evaluations/'
        self.assertEqual(coach_api.get(url).data['data']['list'][0]['member'], source[0].pk)

        before = list(MemberDetail.all_objects.order_by('pk').values())
        origins = list(LessonMemberOrigin.objects.order_by('pk').values())
        rename = {'evaluation_display_name': 'QA Original Nickname'}
        response = coach_api.patch(f'{url}display-name/{source[0].pk}/', rename, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(coach_api.get(f'{url}{evaluation.pk}/').data['member_name'], rename['evaluation_display_name'])
        for row in before:
            if row['id'] == source[0].pk:
                row.update(rename)
        self.assertEqual(list(MemberDetail.all_objects.order_by('pk').values()), before)
        self.assertEqual(list(LessonMemberOrigin.objects.order_by('pk').values()), origins)

        # Removing the original seat's only current lesson invalidates its write scope.
        Booking.all_objects.filter(pk=source_booking.pk).update(is_deleted=True)
        self.assertEqual(coach_api.patch(f'{url}display-name/{source[0].pk}/', rename, format='json').status_code, 404)

    def test_reconciliation_rejects_duplicate_wrong_and_stale_pairs(self):
        from API.order_group_merge import MergeBlocked
        source, target = self.reconciled_rosters()
        preview = self.reconcile_preview().data['data']
        wrong = [{'source_member_id': source[0].pk, 'target_member_id': target[1].pk}]
        with self.assertRaises(MergeBlocked):
            self.confirm_reconciliation(preview, pairs=wrong * 2)
        MemberDetail.all_objects.filter(pk=source[0].pk).update(insurance_processing_status='checking')
        with self.assertRaises(MergeBlocked) as error:
            self.confirm_reconciliation(preview)
        self.assertEqual(error.exception.status, 409)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)
        self.assertFalse(LessonMemberOrigin.objects.exists())

    def test_reconciliation_expired_preview_and_legacy_transfer_without_origin_block(self):
        from API.group_member_reconcile import PREVIEW_MAX_AGE
        from API.order_group_merge import MergeBlocked
        self.reconciled_rosters()
        preview = self.reconcile_preview().data['data']
        with patch('django.core.signing.time.time', return_value=system_time.time() + PREVIEW_MAX_AGE + 5):
            with self.assertRaises(MergeBlocked) as error:
                self.confirm_reconciliation(preview)
        self.assertEqual(error.exception.status, 409)
        booking = self.source.bookings.get()
        OrderRevision.objects.create(group=self.group, version=1, snapshot={
            'reservations': [{'id': self.target.pk, 'bookings': [{'id': booking.pk}]}],
        })
        response = self.reconcile_preview()
        self.assertEqual(response.status_code, 400)
        self.assertIn('缺少原始學員來源', response.data['msg'])
        self.assertFalse(LessonMemberOrigin.objects.exists())

    def test_reconciliation_rejects_legacy_merge_with_only_post_merge_snapshot(self):
        self.reconciled_rosters()
        from booking.operations import order_snapshot

        OrderRevision.objects.create(group=self.group, version=1, reason='併入同組：舊單', snapshot=order_snapshot(self.group))
        response = self.reconcile_preview()
        self.assertEqual(response.status_code, 400)
        self.assertIn('缺少原始學員來源', response.data['msg'])
        self.assertFalse(LessonMemberOrigin.objects.exists())

    def test_reconciliation_further_merge_appends_links_to_original_records(self):
        from API.order_group_merge import merge_reservations, reconciliation_preview
        from booking.lesson_member_origins import current_origins
        source, target = self.reconciled_rosters()
        first = self.reconcile_preview().data['data']
        self.confirm_reconciliation(first)
        third = self.make_reservation(days=5, fee=100)
        for member in target:
            MemberDetail.objects.create(reservation=third, user=member.user, learner=member.learner)
        args = {'tenant': self.tenant, 'user': User.objects.get(username='hq'), 'group_id': self.group.pk,
                'source_id': self.target.pk, 'target_id': third.pk}
        second = reconciliation_preview(**args)
        pairs = [{key: pair[key] for key in ('source_member_id', 'target_member_id')} for pair in second['pairs']]
        merge_reservations(**args, reconciliation={'token': second['token'], 'pairs': pairs})
        self.assertEqual(LessonMemberOrigin.objects.count(), 10)
        self.assertEqual(current_origins().count(), 6)
        self.assertEqual(set(current_origins().filter(original_reservation=self.source).values_list('original_member_id', flat=True)),
                         {row.pk for row in source})
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), 2)

    def test_reconciliation_rejects_same_name_distinct_profiles_and_conflicting_identity(self):
        source, target = self.reconciled_rosters()
        duplicate = LearnerProfile.objects.create(client=self.tenant, owner=target[0].user, name=target[0].learner.name)
        MemberDetail.all_objects.filter(pk=target[0].pk).update(learner=duplicate)
        self.assertEqual(self.reconcile_preview().status_code, 400)
        MemberDetail.all_objects.filter(pk=target[0].pk).update(learner=source[0].learner, insurance_data={'birth_date': '2001-01-01'})
        MemberDetail.all_objects.filter(pk=source[0].pk).update(insurance_data={'birth_date': '2002-01-01'})
        conflict = self.reconcile_preview()
        self.assertEqual(conflict.status_code, 400)
        self.assertIn('身分資料有衝突', conflict.data['msg'])

    def test_reconciliation_accepts_verified_original_documents_without_rebinding_accounts(self):
        from API.tests_insurance_identity import NATIONAL, NEW_RESIDENT
        from booking.learning_views import member_album_bookings

        source, target = self.reconciled_rosters()
        another_account = User.objects.create_user('reconcile-document-qa')
        for index, (id_type, number) in enumerate((NATIONAL, NEW_RESIDENT)):
            data = {'id_type': id_type, 'id_number': number, 'full_name': f'QA document {index}',
                    'birth_date': '2000-01-01', 'insurance_residency': 'resident'}
            MemberDetail.all_objects.filter(pk=source[index].pk).update(learner=None, insurance_data=data)
            MemberDetail.all_objects.filter(pk=target[index].pk).update(
                learner=None, user=another_account, insurance_data=data, insurance_completed_at=timezone.now(),
            )
        preview = self.reconcile_preview()
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual({pair['evidence_kind'] for pair in preview.data['data']['pairs']}, {'insurance_document'})
        self.assertNotIn(NATIONAL[1], str(preview.data))
        self.assertNotIn(NEW_RESIDENT[1], str(preview.data))
        self.confirm_reconciliation(preview.data['data'])
        self.assertEqual(set(LessonMemberOrigin.objects.values_list('evidence_kind', flat=True)), {'insurance_document'})
        source[0].refresh_from_db(); target[0].refresh_from_db()
        self.assertIsNone(source[0].learner_id)
        self.assertIsNone(target[0].learner_id)
        self.assertNotEqual(source[0].user_id, target[0].user_id)
        self.assertNotIn(NATIONAL[1], str(OrderRevision.objects.get(group=self.group).snapshot))
        # Original participant permissions stay tied to each named lesson even
        # when the same learner was booked by two different accounts.
        source_booking = LessonMemberOrigin.objects.filter(original_member=source[0]).get().booking
        target_booking = LessonMemberOrigin.objects.filter(original_member=target[0]).get().booking
        Booking.objects.filter(pk__in=[source_booking.pk, target_booking.pk]).update(date=timezone.localdate() - timedelta(days=1))
        Reservation.objects.filter(pk=self.target.pk).update(status='completed')
        self.assertEqual(set(member_album_bookings(self.tenant, source[0].user).values_list('pk', flat=True)), {source_booking.pk})
        self.assertEqual(set(member_album_bookings(self.tenant, another_account).values_list('pk', flat=True)), {target_booking.pk})

    def test_reconciliation_keeps_course_type_and_draft_evaluation_guards(self):
        source, _ = self.reconciled_rosters()
        Reservation.objects.filter(pk=self.source.pk).update(course_type=None)
        self.assertIn('課程類型', self.reconcile_preview().data['msg'])
        Reservation.objects.filter(pk=self.source.pk).update(course_type=self.kind)
        CourseEvaluation.objects.create(booking=self.source.bookings.get(), member=source[0])
        response = self.reconcile_preview()
        self.assertEqual(response.status_code, 409)
        self.assertIn('評量', response.data['msg'])

    def test_reconciliation_rolls_back_origin_write_failure_and_rejects_repeat(self):
        from API.order_group_merge import MergeBlocked
        self.reconciled_rosters()
        before = self.totals()
        preview = self.reconcile_preview().data['data']
        with patch('API.group_member_reconcile.record_origins', side_effect=RuntimeError('synthetic rollback')):
            with self.assertRaises(RuntimeError):
                self.confirm_reconciliation(preview)
        self.assertEqual(self.totals(), before)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)
        self.assertFalse(OrderRevision.objects.filter(group=self.group).exists())
        self.confirm_reconciliation(preview)
        with self.assertRaises(MergeBlocked):
            self.confirm_reconciliation(preview)
        self.assertEqual(LessonMemberOrigin.objects.count(), 4)

    def test_reconciliation_rejects_cross_order_and_missing_insurance_permission(self):
        self.reconciled_rosters()
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        other = self.make_reservation(days=4, fee=100, group=other_group)
        response = self.api.get(self.merge_url, {'source': self.source.pk, 'reconcile_target': other.pk})
        self.assertEqual(response.status_code, 400)
        original_check = __import__('API.order_group_merge', fromlist=['user_has_admin_permission']).user_has_admin_permission
        with patch('API.order_group_merge.user_has_admin_permission', side_effect=lambda user, key, tenant: key != 'insurance_records' and original_check(user, key, tenant)):
            self.assertEqual(self.reconcile_preview().status_code, 403)
        self.assertFalse(LessonMemberOrigin.objects.exists())

    def test_reconciliation_session_requires_csrf_and_preview_issues_cookie(self):
        from rest_framework.test import APIClient
        self.reconciled_rosters()
        browser = APIClient(enforce_csrf_checks=True)
        browser.force_login(User.objects.get(username='hq'))
        preview = browser.get(self.merge_url, {'source': self.source.pk, 'reconcile_target': self.target.pk})
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.headers['Cache-Control'], 'no-store')
        data = preview.data['data']
        body = {'source_reservation_id': self.source.pk, 'target_reservation_id': self.target.pk,
                'mode': 'reconcile', 'preview_token': data['token'],
                'pairs': [{key: pair[key] for key in ('source_member_id', 'target_member_id')} for pair in data['pairs']]}
        self.assertEqual(browser.post(self.merge_url, body, format='json').status_code, 403)
        response = browser.post(self.merge_url, body, format='json', HTTP_X_CSRFTOKEN=browser.cookies['csrftoken'].value)
        self.assertEqual(response.status_code, 200, response.data)

    def test_system_placeholders_merge_without_duplicating_places(self):
        organizer = User.objects.create_user('organizer')
        ReservationGroup.objects.filter(pk=self.group.pk).update(user=organizer)
        target_members = ensure_reservation_members(self.target)
        source_members = ensure_reservation_members(self.source)
        before = self.totals()

        self.assertTrue(self.candidate()['eligible'])
        response = self.merge()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.totals(), before)
        self.target.refresh_from_db()
        self.assertEqual(self.target.number_of_people, 2)
        self.assertCountEqual(self.target.members.live().values_list('pk', flat=True), [m.pk for m in target_members])
        self.assertEqual(
            MemberDetail.all_objects.filter(pk__in=[m.pk for m in source_members], is_deleted=True).count(), 2,
        )

    def test_system_placeholders_on_one_side_preserve_filled_members_on_either_side(self):
        self.assert_merge_preserves_filled_members(self.source)

    def test_filled_target_keeps_its_members_when_source_has_only_placeholders(self):
        self.assert_merge_preserves_filled_members(self.target)

    def test_blank_target_fills_missing_place_but_keeps_its_archived_history(self):
        archived = MemberDetail.all_objects.create(
            reservation=self.target, is_active=False, archived_at=timezone.now(), insurance_data={'full_name': 'QA留底'},
        )
        filled = MemberDetail.objects.create(reservation=self.source, age_range='25-35y')
        kept_blank, extra_blank = ensure_reservation_members(self.target)
        self.assertTrue(self.candidate()['eligible'])
        response = self.merge()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertCountEqual(self.target.members.live().values_list('pk', flat=True), [filled.pk, kept_blank.pk])
        self.assertTrue(MemberDetail.all_objects.get(pk=extra_blank.pk).is_deleted)
        archived.refresh_from_db()
        self.assertEqual(archived.reservation_id, self.target.pk)
        self.assertFalse(archived.is_deleted)

    def assert_merge_preserves_filled_members(self, filled_reservation):
        filled_members = ensure_reservation_members(filled_reservation)
        other_reservation = self.target if filled_reservation == self.source else self.source
        ensure_reservation_members(other_reservation)
        filled = filled_members[0]
        insurance = {'full_name': 'QA學員'}
        answers = {'experience': False}
        signed_at = timezone.now()
        MemberDetail.all_objects.filter(pk=filled.pk).update(
            insurance_data=insurance, insurance_processing_status='insured',
            pre_course_answers=answers, waiver_signature='QA學員', waiver_completed_at=signed_at,
        )
        before = self.totals()

        self.assertTrue(self.candidate()['eligible'])
        response = self.merge()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.totals(), before)
        filled.refresh_from_db()
        self.assertEqual(filled.reservation_id, self.target.pk)
        self.assertEqual(filled.insurance_data, insurance)
        self.assertEqual(filled.pre_course_answers, answers)
        self.assertEqual(filled.waiver_signature, 'QA學員')
        self.assertEqual(filled.waiver_completed_at, signed_at)
        self.assertCountEqual(
            self.target.members.live().values_list('pk', flat=True), [m.pk for m in filled_members],
        )

    def test_ambiguous_or_filled_placeholder_fields_still_block(self):
        account = User.objects.create_user('learner')
        learner = LearnerProfile.objects.create(client=self.tenant, owner=account, name='QA學員')
        source_member, _ = ensure_reservation_members(self.source)
        MemberDetail.objects.create(reservation=self.target, age_range='25-35y')
        changes = (
            {'user_id': account.pk}, {'guardian_id': account.pk}, {'learner_id': learner.pk},
            {'filled_by': 'coach'}, {'age_range': '19-24y'}, {'ski_skills': ['無經驗']},
            {'insurance_data': {'unknown': None}}, {'insurance_premium_amount': 0},
            {'waiver_resign_required': True}, {'media_consent': 'decline'}, {'is_active': False},
        )
        for fields in changes:
            with self.subTest(fields=fields), transaction.atomic():
                MemberDetail.all_objects.filter(pk=source_member.pk).update(**fields)
                self.assert_both_member_rows_blocked()
                transaction.set_rollback(True)

    def test_related_records_and_audit_are_member_data_even_when_archived(self):
        source_member, _ = ensure_reservation_members(self.source)
        MemberDetail.objects.create(reservation=self.target, age_range='25-35y')
        revision = OrderRevision.objects.create(group=self.group, version=1, change_type='modify')
        actor = User.objects.get(username='hq')
        account = InsurancePrepaidAccount.objects.create(client=self.tenant, currency='TWD')
        records = (
            (ParticipantInvitation.all_objects, {
                'member': source_member, 'expires_at': timezone.now() - timedelta(days=1), 'is_deleted': True,
            }),
            (MemberCourseDocumentRevision.all_objects, {
                'member': source_member, 'revision': revision, 'is_deleted': True,
            }),
            (MemberWaiverSignature.objects, {
                'member': source_member, 'signed_at': timezone.now(), 'strokes': [],
            }),
            (InsuranceIdentityCorrection.objects, {
                'member': source_member, 'reason': 'QA', 'changes': {},
            }),
            (InsuranceLedgerEntry.objects, {
                'account': account, 'sequence': 1, 'kind': 'deduction', 'amount': 1, 'balance_after': 0,
                'member_record_id': source_member.pk, 'actor': actor,
            }),
            (CourseEvaluation.all_objects, {
                'member': source_member, 'booking': self.source.bookings.get(), 'is_deleted': True,
            }),
            (LogEntry.objects, {
                'object_id': str(source_member.pk), 'user': actor, 'action_flag': CHANGE,
                'content_type': ContentType.objects.get_for_model(MemberDetail),
            }),
        )
        for manager, fields in records:
            with self.subTest(model=manager.model.__name__), transaction.atomic():
                manager.create(**fields)
                self.assert_both_member_rows_blocked()
                transaction.set_rollback(True)

    def assert_both_member_rows_blocked(self):
        before = self.totals()
        candidate = self.candidate()
        self.assertFalse(candidate['eligible'])
        response = self.merge()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('都有學員資料', response.data['msg'])
        self.assertEqual(candidate['reason'], response.data['msg'])
        self.assertEqual(self.totals(), before)

    def test_confirmation_rechecks_placeholder_filled_since_candidate_lookup(self):
        source_member, _ = ensure_reservation_members(self.source)
        target_member, _ = ensure_reservation_members(self.target)
        MemberDetail.all_objects.filter(pk=target_member.pk).update(age_range='25-35y')
        self.assertTrue(self.candidate()['eligible'])

        MemberDetail.all_objects.filter(pk=source_member.pk).update(pre_course_answers={'answer': False})
        before = self.totals()
        response = self.merge()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('都有學員資料', response.data['msg'])
        self.assertEqual(self.candidate()['reason'], response.data['msg'])
        self.assertEqual(self.totals(), before)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)
        source_member.refresh_from_db()
        self.assertEqual(source_member.pre_course_answers, {'answer': False})
        self.assertFalse(source_member.is_deleted)

    def test_different_course_types_still_block_with_only_placeholders(self):
        ensure_reservation_members(self.source)
        ensure_reservation_members(self.target)
        other_kind = CourseType.objects.create(category=self.kind.category, name='QA初階雙板')
        other_template = CourseTemplate.objects.create(course_type=other_kind, name='QA四小時雙板', duration_hours=4)
        Reservation.objects.filter(pk=self.source.pk).update(course_type=other_kind, course_template=other_template)
        Booking.objects.filter(reservation=self.source).update(course_template=other_template)
        before = self.totals()

        candidate = self.candidate()
        self.assertFalse(candidate['eligible'])
        response = self.merge()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('課程類型不同', response.data['msg'])
        self.assertEqual(candidate['reason'], response.data['msg'])
        self.assertEqual(self.totals(), before)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)

    def test_deleted_source_members_do_not_block(self):
        MemberDetail.objects.create(reservation=self.target, insurance_data={'full_name': 'A'})
        gone = MemberDetail.objects.create(reservation=self.source, insurance_data={'full_name': 'B'})
        MemberDetail._base_manager.filter(pk=gone.pk).update(is_deleted=True)
        self.assertEqual(self.merge().status_code, 200)

    def test_coach_with_unscheduled_status_keeps_bookings_unscheduled(self):
        coach = self.coach()
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manual_assignment_needed')
        self.assertEqual(self.merge().status_code, 200)
        self.target.refresh_from_db()
        self.assertEqual(self.target.status, 'manual_assignment_needed')
        self.assertFalse(self.target.bookings.live().filter(is_scheduled=True).exists())

    def test_other_extra_rules_still_block(self):
        for field, value, word in [('discount_code', 'A', '折扣碼'), ('language', 'en', '語言')]:
            Reservation.objects.filter(pk=self.target.pk).update(**{field: 'B' if field == 'discount_code' else 'zh'})
            Reservation.objects.filter(pk=self.source.pk).update(**{field: value})
            self.assertIn(word, self.merge().data['msg'])
        Reservation.objects.filter(pk=self.source.pk).update(discount_code='', language='zh')
        Reservation.objects.filter(pk__in=[self.source.pk, self.target.pk]).update(
            need_equipment=True, equipment='purchaseAssistanceTime')
        Reservation.objects.filter(pk=self.target.pk).update(discount_code='')
        from Resorts.models import EquipmentAssistanceTimeSlot
        a = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort, label='早', start_time=time(8), end_time=time(9))
        b = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort, label='午', start_time=time(12), end_time=time(13))
        Reservation.objects.filter(pk=self.source.pk).update(equipment_assistance_time_slot=a)
        Reservation.objects.filter(pk=self.target.pk).update(equipment_assistance_time_slot=b)
        self.assertIn('加購協助', self.merge().data['msg'])
        Reservation.objects.filter(pk=self.target.pk).update(equipment_assistance_time_slot=a)
        Reservation.objects.filter(pk=self.source.pk).update(equipment='rental')
        self.assertIn('裝備', self.merge().data['msg'])

    def _assistance_merge(self, slotted_is_source):
        from Resorts.models import EquipmentAssistanceTimeSlot
        a = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort, label='早', start_time=time(8), end_time=time(9))
        Reservation.objects.filter(pk__in=[self.source.pk, self.target.pk]).update(
            need_equipment=True, equipment='purchaseAssistanceTime')
        slotted = self.source if slotted_is_source else self.target
        Reservation.objects.filter(pk=slotted.pk).update(equipment_assistance_time_slot=a, equipment_assistance_time_label='早')
        self.assertEqual(self.merge().status_code, 200)
        self.target.refresh_from_db()
        self.assertEqual(self.target.equipment_assistance_time_slot_id, a.pk)
        self.assertEqual(self.target.equipment_assistance_time_label, '早')

    def test_assistance_slot_only_on_source_merges_and_keeps_slot(self):
        self._assistance_merge(slotted_is_source=True)

    def test_assistance_slot_only_on_target_merges_and_keeps_slot(self):
        self._assistance_merge(slotted_is_source=False)

    def test_empty_source_does_not_blank_target_discount_name(self):
        Reservation.objects.filter(pk=self.target.pk).update(discount_code='', discount_name='早鳥優惠')
        self.assertEqual(self.merge().status_code, 200)
        self.target.refresh_from_db()
        self.assertEqual(self.target.discount_name, '早鳥優惠')

    def test_scheduled_source_into_unscheduled_target_with_preferred_coach_is_blocked(self):
        coach = self.coach()
        Reservation.objects.filter(pk=self.source.pk).update(preferred_coach=coach, status='manually_assigned')
        Booking.objects.filter(reservation=self.source).update(is_scheduled=True)
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manual_assignment_needed')
        response = self.merge()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertTrue(Booking.objects.get(reservation=self.source).is_scheduled)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)

    def test_soft_deleted_source_discount_cleared_so_legacy_baseline_survives(self):
        Reservation.objects.filter(pk=self.source.pk).update(discount_code='SNOW', discount_name='x', discount_amount=100)
        self.assertEqual(self.merge().status_code, 200)
        source = Reservation.all_objects.get(pk=self.source.pk)
        self.assertTrue(source.is_deleted)
        self.assertEqual((source.discount_code, source.discount_name, source.discount_amount), ('', '', 0))
        self.target.refresh_from_db()
        self.assertEqual(self.target.discount_code, 'SNOW')
        self.assertEqual(self.target.discount_amount, 100)

    def test_permission_and_scope(self):
        from rest_framework.test import APIClient
        from django.contrib.auth.models import User
        plain = APIClient()
        plain.force_authenticate(User.objects.create_user('nobody', 'n@example.test', 'pw'))
        body = {'source_reservation_id': self.source.pk, 'target_reservation_id': self.target.pk}
        self.assertIn(plain.post(self.merge_url, body, format='json').status_code, (401, 403))
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)
        other = Client.objects.create(name='X', internal_code='x')
        from Resorts.models import Campus
        other_campus = Campus.objects.create(client=other, name='Z', code='z')
        foreign = ReservationGroup.objects.create(client=other, campus=other_campus)
        url = f'/api/admin/snowland/orders/{foreign.pk}/group-merge/'
        self.assertEqual(self.api.post(url, body, format='json').status_code, 404)
        self.assertEqual(self.api.get(f'{url}?source={self.source.pk}').status_code, 404)

    def test_no_coach_merge_is_scheduled_as_one_group(self):
        from booking.order_scheduler import assign_order
        coach = self.coach()
        self.assertEqual(self.merge().status_code, 200)
        self.target.refresh_from_db()
        ok, report = assign_order([self.target], new_order=False, fallback=False)
        self.assertTrue(ok, report)
        self.target.refresh_from_db()
        self.assertEqual(self.target.preferred_coach_id, coach.pk)
        self.assertEqual(self.target.bookings.live().filter(is_scheduled=True).count(), 2)
        self.assertEqual(Reservation.objects.live().filter(group=self.group).count(), 1)

    # ---- 只統一教練（2026-12-14 Lily）：同單、同雪場、人數不同的連續日，兩筆保留，只讓來源改由目標的教練上課 ----

    def same_coach(self, source=None, target=None):
        return self.api.post(self.merge_url, {
            'source_reservation_id': (source or self.source).pk,
            'target_reservation_id': (target or self.target).pk, 'mode': 'same_coach'}, format='json')

    def assign_target(self, coach=None):
        coach = coach or self.coach()
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manually_assigned')
        Booking.objects.filter(reservation=self.target).update(is_scheduled=True)
        return coach

    def snapshot(self, reservation):
        reservation = Reservation.objects.get(pk=reservation.pk)
        return (reservation.number_of_people, reservation.payment_amount, reservation.course_fee,
                reservation.bookings.live().count(), reservation.is_deleted)

    def test_different_headcount_cannot_merge_but_can_share_coach(self):
        coach = self.assign_target()
        Reservation.objects.filter(pk=self.source.pk).update(number_of_people=3)
        merge = self.merge()
        self.assertEqual(merge.status_code, 400)
        self.assertIn('只統一教練', merge.data['msg'])
        row, = self.api.get(f'{self.merge_url}?source={self.source.pk}').data['data']['targets']
        self.assertFalse(row['eligible'])
        self.assertTrue(row['same_coach_eligible'], row)
        before_totals, before_source, before_target = self.totals(), self.snapshot(self.source), self.snapshot(self.target)
        response = self.same_coach()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['msg'], '已統一教練')
        self.source.refresh_from_db()
        self.assertEqual(self.source.preferred_coach_id, coach.pk)
        self.assertEqual(self.source.status, 'manually_assigned')
        self.assertTrue(self.source.bookings.live().filter(is_scheduled=True).count())
        # 兩筆保留、人數／金額／堂數都不變，沒有差額。
        self.assertEqual(self.totals(), before_totals)
        self.assertEqual(self.snapshot(self.source), before_source)
        self.assertEqual(self.snapshot(self.target), before_target)
        self.assertEqual(self.source.number_of_people, 3)
        self.assertFalse(OrderAmendment.objects.filter(group=self.group).exists())
        revision = OrderRevision.objects.filter(group=self.group).latest('version')
        self.assertEqual(revision.difference_amount, 0)
        self.assertIn('統一教練', revision.reason)
        self.assertTrue(LogEntry.objects.filter(object_id=str(self.source.pk), change_message__contains='統一教練').exists())

    def test_other_merge_only_fields_do_not_block_same_coach(self):
        self.assign_target()
        Reservation.objects.filter(pk=self.source.pk).update(discount_code='A', need_equipment=True, equipment='rental')
        Reservation.objects.filter(pk=self.target.pk).update(discount_code='B', need_equipment=True, equipment='purchaseAssistanceTime')
        self.assertEqual(self.merge().status_code, 400)
        self.assertEqual(self.same_coach().status_code, 200)
        # 語言不同時由教練資格（語言）把關，不是併組規則。
        Reservation.objects.filter(pk=self.source.pk).update(language='en', preferred_coach=None, status='created')
        self.assertEqual(self.same_coach().status_code, 409)

    def test_different_order_and_resort_still_blocked(self):
        self.assign_target()
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        foreign = self.make_reservation(days=3, fee=1, group=other_group)
        self.assertEqual(self.same_coach(source=foreign).status_code, 400)
        Reservation.objects.filter(pk=self.source.pk).update(resort=self.other_resort)
        response = self.same_coach()
        self.assertEqual(response.status_code, 400)
        self.assertIn('雪場', response.data['msg'])
        self.assertIsNone(Reservation.objects.get(pk=self.source.pk).preferred_coach_id)

    def test_target_without_coach_is_blocked(self):
        response = self.same_coach()
        self.assertEqual(response.status_code, 400)
        self.assertIn('自動排課', response.data['msg'])
        row, = self.api.get(f'{self.merge_url}?source={self.source.pk}').data['data']['targets']
        self.assertFalse(row['same_coach_eligible'])

    def test_coach_conflict_blocks_and_changes_nothing(self):
        coach = self.assign_target()
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        busy = self.make_reservation(days=3, fee=1, group=other_group)
        Reservation.objects.filter(pk=busy.pk).update(preferred_coach=coach, status='manually_assigned')
        Booking.objects.filter(reservation=busy).update(is_scheduled=True)
        response = self.same_coach()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIsNone(Reservation.objects.get(pk=self.source.pk).preferred_coach_id)
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), 0)

    def test_coach_leave_blocks(self):
        from Coach.models import CoachLeaveRequest
        coach = self.assign_target()
        day = self.source.bookings.get().date
        CoachLeaveRequest.objects.create(coach=coach, start_date=day, end_date=day, status='approved')
        self.assertEqual(self.same_coach().status_code, 409)
        self.assertIsNone(Reservation.objects.get(pk=self.source.pk).preferred_coach_id)

    def test_support_coach_follows_manual_rules(self):
        from Coach.models import Coach
        coach = self.assign_target()
        Coach.objects.filter(pk=coach.pk).update(is_support_coach=True)
        self.assertEqual(self.same_coach().status_code, 200)
        self.assertEqual(Reservation.objects.get(pk=self.source.pk).preferred_coach_id, coach.pk)

    def test_customer_designated_other_coach_and_already_same_are_blocked(self):
        coach = self.assign_target()
        other = fixtures.OrderAssignmentScopeTests.coach(self)
        Reservation.objects.filter(pk=self.source.pk).update(
            preferred_coach=other, is_preferred_coach=True, status='manually_assigned')
        self.assertIn('客人指定', self.same_coach().data['msg'])
        Reservation.objects.filter(pk=self.source.pk).update(preferred_coach=coach)
        self.assertIn('同一位教練', self.same_coach().data['msg'])

    def assert_same_coach_blocked(self, status, *needles, source=None, target=None):
        """被擋時：狀態碼對、錯誤文字用「統一教練」而不是「併組」、來源教練與資料完全不變。"""
        before = (self.totals(), self.snapshot(source or self.source), self.snapshot(target or self.target),
                  Reservation.objects.get(pk=(source or self.source).pk).preferred_coach_id,
                  OrderRevision.objects.filter(group=self.group).count())
        response = self.same_coach(source=source, target=target)
        self.assertEqual(response.status_code, status, response.data)
        self.assertNotIn('併組', response.data['msg'])
        for needle in needles:
            self.assertIn(needle, response.data['msg'])
        after = (self.totals(), self.snapshot(source or self.source), self.snapshot(target or self.target),
                 Reservation.objects.get(pk=(source or self.source).pk).preferred_coach_id,
                 OrderRevision.objects.filter(group=self.group).count())
        self.assertEqual(after, before)
        return response

    def test_overlap_is_blocked(self):
        self.assign_target()
        Booking.objects.filter(reservation=self.source).update(date=self.target.bookings.get().date)
        self.assert_same_coach_blocked(409, '重疊')
        row, = self.api.get(f'{self.merge_url}?source={self.source.pk}').data['data']['targets']
        self.assertFalse(row['same_coach_eligible'])

    def test_started_lessons_are_blocked(self):
        self.assign_target()
        Booking.objects.filter(reservation=self.source).update(date=timezone.localdate() - timedelta(days=1))
        self.assert_same_coach_blocked(409, '已開始')

    def test_unsettled_amendment_blocks_same_coach(self):
        from booking.operations import record_order_revision
        self.assign_target()
        revision = record_order_revision(self.group, user=None)
        OrderAmendment.objects.create(
            group=self.group, revision=revision, request_key=uuid4(), request_fingerprint='x', reason='t',
            previous_total=1, new_total=2, difference_amount=1, balance_amount=1, status='topup_due')
        before_revisions = OrderRevision.objects.filter(group=self.group).count()
        response = self.same_coach()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('尚未結清', response.data['msg'])
        self.assertIn('統一教練', response.data['msg'])
        self.assertNotIn('併組', response.data['msg'])
        self.assertIsNone(Reservation.objects.get(pk=self.source.pk).preferred_coach_id)
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), before_revisions)

    def test_evaluated_lessons_block_same_coach(self):
        self.assign_target()
        member = MemberDetail.objects.create(reservation=self.source, insurance_data={'full_name': 'QA'})
        CourseEvaluation.objects.create(booking=self.source.bookings.get(), member=member)
        self.assert_same_coach_blocked(409, '評量')

    def test_cross_order_shared_class_blocks_same_coach(self):
        from booking.models import SharedCourseClass
        self.assign_target()
        shared = SharedCourseClass.objects.create(
            client=self.tenant, campus=self.campus, resort=self.resort, template=self.template,
            date=self.source.bookings.get().date, start_time=time(9), end_time=time(13), ability_level='no_exp')
        Reservation.objects.filter(pk=self.source.pk).update(shared_course_class=shared)
        self.assert_same_coach_blocked(400, '跨訂單團體班')
        Reservation.objects.filter(pk=self.source.pk).update(shared_course_class=None)
        Reservation.objects.filter(pk=self.target.pk).update(shared_course_class=shared)
        self.assert_same_coach_blocked(400, '跨訂單團體班')

    def test_cancelled_or_completed_group_blocks_same_coach(self):
        self.assign_target()
        for status in ('cancelled', 'completed'):
            Reservation.objects.filter(pk=self.source.pk).update(status=status)
            self.assert_same_coach_blocked(400, '統一教練')

    def test_staff_link_hold_blocks_same_coach(self):
        from django.contrib.auth.models import User
        from booking.models import StaffBookingLink, StaffLinkCapacityHold
        coach = self.assign_target()
        slot = self.source.bookings.get()
        expires = timezone.now() + timedelta(hours=1)
        link = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus, created_by=User.objects.get(username='hq'), expires_at=expires,
            cart_snapshot=[{'coach': coach.pk, 'resort': self.resort.name, 'courses': [{
                'courseTemplateId': self.template.pk, 'date': slot.date.isoformat(),
                'timeSlotStart': '09:00', 'timeSlotEnd': '13:00'}]}])
        hold = StaffLinkCapacityHold.objects.create(
            client=self.tenant, staff_link=link, course_template=self.template, resort=self.resort,
            date=slot.date, start_time=slot.start_time, end_time=slot.end_time, expires_at=expires)
        self.assert_same_coach_blocked(409, '代客連結')
        hold.expires_at = timezone.now() - timedelta(seconds=1)
        hold.save(update_fields=['expires_at'])
        self.assertEqual(self.same_coach().status_code, 200)
        self.assertEqual(Reservation.objects.get(pk=self.source.pk).preferred_coach_id, coach.pk)

    def test_passive_coach_needs_confirmation(self):
        from Coach.models import Coach
        coach = self.assign_target()
        Coach.objects.filter(pk=coach.pk).update(availability_status='passive')
        response = self.same_coach()
        self.assertEqual(response.status_code, 200, response.data)
        source = Reservation.objects.get(pk=self.source.pk)
        self.assertEqual(source.preferred_coach_id, coach.pk)
        self.assertEqual(source.status, 'pending_coach_confirmation')
        self.assertTrue(source.bookings.live().filter(is_scheduled=True).exists())

    def test_scheduled_source_with_unscheduled_target_is_blocked(self):
        coach = self.coach()
        Reservation.objects.filter(pk=self.source.pk).update(preferred_coach=coach, status='manually_assigned')
        Booking.objects.filter(reservation=self.source).update(is_scheduled=True)
        self.assert_same_coach_blocked(400, '目標課程尚未排定教練')
        # 目標帶了教練但狀態仍是待排（例如客人指定尚未確認）也算未排定。
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manual_assignment_needed')
        self.assert_same_coach_blocked(400, '目標課程尚未排定教練')

    def test_both_unscheduled_is_blocked(self):
        self.assert_same_coach_blocked(400, '兩組都還沒排定教練')

    def test_different_course_type_follows_coach_qualification(self):
        from Coach.models import CoachCourseLevel
        from Coursekit.models import CourseTemplate, CourseType
        coach = self.assign_target()
        other_kind = CourseType.objects.create(category=self.kind.category, name='QA進階雙板')
        other_template = CourseTemplate.objects.create(course_type=other_kind, name='QA另一種', duration_hours=4)
        other_template.resorts.add(self.resort)
        Reservation.objects.filter(pk=self.source.pk).update(course_type=other_kind, course_template=other_template)
        Booking.objects.filter(reservation=self.source).update(course_template=other_template)
        # 教練沒有來源課程類型的資格 → 409，不能偷偷放行。
        response = self.assert_same_coach_blocked(409, '統一教練後教練時間或資格衝突')
        self.assertTrue(response.data.get('reason_codes'))
        # 補上資格後，不同課程類型也能由同一位教練上課，兩筆各自保留。
        CoachCourseLevel.objects.create(coach=coach, course_type=other_kind, ability_levels=['level6'], price_level='Lv1')
        before_totals = self.totals()
        self.assertEqual(self.same_coach().status_code, 200)
        self.assertEqual(self.totals(), before_totals)
        source = Reservation.objects.get(pk=self.source.pk)
        self.assertEqual((source.course_type_id, source.preferred_coach_id), (other_kind.pk, coach.pk))

    def test_revision_and_log_use_screen_course_numbers(self):
        self.assign_target()
        self.assertEqual(self.same_coach().status_code, 200)
        revision = OrderRevision.objects.filter(group=self.group).latest('version')
        self.assertIn('課程 #2 改由 課程 #1 的教練上課', revision.reason)
        self.assertNotIn('預約', revision.reason)
        entry = LogEntry.objects.filter(object_id=str(self.source.pk), change_message__contains='統一教練').get()
        self.assertIn('課程 #2 改由 課程 #1', entry.change_message)

    def test_same_coach_permission_and_tenant_isolation(self):
        from rest_framework.test import APIClient
        from django.contrib.auth.models import User
        self.assign_target()
        body = {'source_reservation_id': self.source.pk, 'target_reservation_id': self.target.pk, 'mode': 'same_coach'}
        plain = APIClient()
        plain.force_authenticate(User.objects.create_user('nobody2', 'n2@example.test', 'pw'))
        self.assertIn(plain.post(self.merge_url, body, format='json').status_code, (401, 403))
        self.assertIsNone(Reservation.objects.get(pk=self.source.pk).preferred_coach_id)
        other = Client.objects.create(name='X2', internal_code='x2')
        from Resorts.models import Campus
        foreign = ReservationGroup.objects.create(
            client=other, campus=Campus.objects.create(client=other, name='Z2', code='z2'))
        url = f'/api/admin/snowland/orders/{foreign.pk}/group-merge/'
        self.assertEqual(self.api.post(url, body, format='json').status_code, 404)

    def test_same_coach_is_limited_to_admin_campus_scope(self):
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.other_campus)
        url = f'/api/admin/snowland/orders/{other_group.pk}/group-merge/'
        body = {'source_reservation_id': self.source.pk, 'target_reservation_id': self.target.pk, 'mode': 'same_coach'}
        # 預約不屬於這張訂單 → 擋下；不會因為同租戶就跨單改教練。
        self.assertEqual(self.api.post(url, body, format='json').status_code, 400)
        self.assertIsNone(Reservation.objects.get(pk=self.source.pk).preferred_coach_id)

    def test_unknown_mode_rejected(self):
        response = self.api.post(self.merge_url, {
            'source_reservation_id': self.source.pk, 'target_reservation_id': self.target.pk, 'mode': 'x'}, format='json')
        self.assertEqual(response.status_code, 400)


class GroupMemberReconciliationLockTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_concurrent_confirmations_commit_one_provenance_version(self):
        from API.order_group_merge import MergeBlocked, merge_reservations, reconciliation_preview

        fixture = OrderGroupMergeTests()
        fixture.setUp()
        fixture.reconciled_rosters()
        actor = User.objects.get(username='hq')
        args = dict(tenant=fixture.tenant, group_id=fixture.group.pk, source_id=fixture.source.pk,
                    target_id=fixture.target.pk, user=actor)
        preview = reconciliation_preview(**args)
        pairs = [{key: pair[key] for key in ('source_member_id', 'target_member_id')} for pair in preview['pairs']]
        barrier = Barrier(2)

        def confirm():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                merge_reservations(**args, reconciliation={'token': preview['token'], 'pairs': pairs})
                return 'success'
            except MergeBlocked:
                return 'blocked'
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = [workers.submit(confirm) for _ in range(2)]
            self.assertCountEqual([result.result(timeout=30) for result in results], ['success', 'blocked'])
        self.assertEqual(OrderRevision.objects.filter(group=fixture.group).count(), 1)
        self.assertEqual(LessonMemberOrigin.objects.count(), 4)
        print(f'[221 MySQL] {self.id()} assertions passed')
