from datetime import timedelta
from datetime import datetime, time
from io import StringIO
from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.admin.models import LogEntry
from django.core import mail
from django.core.management import call_command
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, Client as DjangoClient, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_group_merge
from API.tests_insurance_identity import NATIONAL, NEW_RESIDENT
from Client.models import ModuleInfo, ModuleSetting
from Coach.models import Coach
from Control.models import TenantStaffMembership
from Coursekit.models import CoursePricing
from Resorts.models import PaymentAccount
from booking.completion_test_fixtures import seed_completion_evidence
from booking.legal_documents import get_current_waiver
from booking.insurance_ledger_models import InsuranceLedgerEntry, InsurancePrepaidAccount
from booking.lesson_member_origins import members_for_booking, evidence_dates
from booking.models import (Booking, CourseAlbumAsset, CourseEvaluation, LearnerProfile, LessonMemberOrigin, MemberCourseDocumentRevision,
                            MemberDetail, MemberWaiverSignature, NotificationDelivery, NotificationTemplate, OrderAmendment,
                            OrderRevision, Payment, Reservation, ReservationGroup)
from booking.notification_recipients import course_notification_recipients, group_documents_missing
from booking.operations import schedule_group_notifications
from booking.tests_pricing_modes import add_pool_coaches


class ReconciledLessonAmendmentTests(TestCase):
    Fixtures = tests_order_group_merge.OrderGroupMergeTests
    coach = Fixtures.coach
    make_reservation = Fixtures.make_reservation
    reconcile_preview = Fixtures.reconcile_preview
    confirm_reconciliation = Fixtures.confirm_reconciliation
    endpoint = '/api/admin/snowland/coach/evaluations/'

    def setUp(self):
        self.Fixtures.setUp(self)
        self.owner = User.objects.create_user('qa267-organizer', email='qa267-owner@example.test')
        self.group.user = self.owner
        self.group.save(update_fields=['user'])
        self.payment.status = 'paid'
        self.payment.save(update_fields=['status'])
        self.original = {}
        self.bookings = [self.target.bookings.get(), self.source.bookings.get()]
        # Seed known original per-lesson charges before merging. A split must
        # never guess missing old prices.
        for booking, reservation in zip(self.bookings, (self.target, self.source)):
            booking.fee_snapshot = {'course': reservation.course_fee, 'coach': reservation.coach_fee}
            booking.save(update_fields=['fee_snapshot'])
        for label, reservation, booking in [('target', self.target, self.bookings[0]), ('source', self.source, self.bookings[1])]:
            for index, (id_type, number) in enumerate((NATIONAL, NEW_RESIDENT)):
                user = User.objects.create_user(f'qa267-{label}-{index}', email=f'qa267-{label}-{index}@example.test')
                signed_at = timezone.now()
                document = get_current_waiver(self.tenant)
                member = MemberDetail.objects.create(reservation=reservation, user=user, insurance_data={
                    'id_type': id_type, 'id_number': number, 'full_name': 'QA Same Name', 'birth_date': '2000-01-01',
                    'insurance_residency': 'resident', 'phone': '0900000000'}, insurance_completed_at=signed_at, insurance_processing_status='insured',
                    waiver_completed_at=signed_at, waiver_signature=f'QA {label} {index}', waiver_document_version=document['version'],
                    waiver_document_snapshot=f'QA document {label} {index}')
                MemberWaiverSignature.objects.create(member=member, signer=user, signer_name=f'QA {label} {index}',
                    signer_role='self', signed_at=signed_at, document_version=document['version'],
                    document_snapshot=f'QA document {label} {index}', form_snapshot={'member': member.pk},
                    course_revision=0, media_consent='agree', strokes=[[[0, 0], [10+index, 10]]])
                self.original[label, index] = member
        preview = self.reconcile_preview()
        self.assertEqual(preview.status_code, 200, preview.data)
        self.confirm_reconciliation(preview.data['data'])
        self.target.refresh_from_db()
        self.source.refresh_from_db()
        self.assertTrue(self.source.is_deleted)
        self.assertEqual(LessonMemberOrigin.objects.count(),4)
        for b in self.bookings:
            b.refresh_from_db()
        self.coach_user = User.objects.create_user('qa267-coach')
        self.assigned = Coach.objects.create(client=self.tenant,user=self.coach_user,name='QA Coach')
        TenantStaffMembership.objects.create(client=self.tenant,user=self.coach_user,is_coach=True,role='coach')
        self.coach_api = APIClient(); self.coach_api.force_authenticate(self.coach_user)

    def assign(self, *, past=False):
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=self.assigned,status='manually_assigned')
        for i,b in enumerate(self.target.bookings.live().order_by('date')):
            b.is_scheduled = True
            if past:
                b.date = timezone.localdate()-timedelta(days=5-i)
            b.save(update_fields=['date','is_scheduled'])
        self.target.refresh_from_db()

    def forms(self, member):
        api=APIClient(); api.force_authenticate(member.user)
        response=api.get('/booking/snowland/api/member-center/')
        self.assertEqual(response.status_code,200)
        return response.data

    def snapshot(self):
        return {
            'members': list(MemberDetail.all_objects.order_by('pk').values()),
            'signatures': list(MemberWaiverSignature.objects.order_by('pk').values()),
            'origins': list(LessonMemberOrigin.objects.order_by('pk').values()),
            'revisions': list(OrderRevision.all_objects.order_by('pk').values()),
            'document_revisions': list(MemberCourseDocumentRevision.objects.order_by('pk').values()),
            'ledger': list(InsuranceLedgerEntry.objects.order_by('pk').values()),
            'bookings': list(Booking.all_objects.order_by('pk').values()),
            'payments': list(Payment.all_objects.order_by('pk').values()),
            'amendments': list(OrderAmendment.all_objects.order_by('pk').values()),
            'deliveries': list(NotificationDelivery.all_objects.order_by('pk').values()),
        }

    def test_rename_reconciled_original(self):
        self.assign(past=True)
        member=self.original['source',0]
        other=self.original['source',1]
        account=InsurancePrepaidAccount.objects.create(client=self.tenant,currency='TWD',balance=90)
        InsuranceLedgerEntry.objects.create(account=account,sequence=1,kind='deduction',amount=10,balance_after=90,
            member=member,member_record_id=member.pk,order_id=self.group.pk,actor=self.coach_user)
        MemberCourseDocumentRevision.objects.create(member=member,revision=self.group.revisions.latest('version'),
            snapshot={'qa':'historic source document'})
        response=self.coach_api.get(self.endpoint+'course-completion/')
        self.assertEqual(response.status_code,200,response.data)
        draft_rows=[e for row in response.data['data']['list'] for e in row['evaluations']]
        self.assertIn(member.pk,[e['member'] for e in draft_rows])
        self.assertIn(other.pk,[e['member'] for e in draft_rows])
        seed_completion_evidence(self.target)
        result=self.coach_api.patch(self.endpoint+'course-completion/',{'reservation_id':self.target.pk},format='json')
        self.assertEqual(result.status_code,200,result.data)
        self.assertEqual(CourseEvaluation.objects.live().count(),4)
        before=self.snapshot()
        url=self.endpoint+f'display-name/{member.pk}/'
        patch_data={'evaluation_display_name':'QA Original Nickname'}
        outsider=User.objects.create_user('qa267-unassigned')
        other_coach=Coach.objects.create(client=self.tenant,user=outsider,name='QA Other Coach')
        TenantStaffMembership.objects.create(client=self.tenant,user=outsider,is_coach=True,role='coach')
        outsider_api=APIClient(); outsider_api.force_authenticate(outsider)
        denied=outsider_api.patch(url,patch_data,format='json')
        self.assertEqual(denied.status_code,403)
        outsider_api.force_authenticate(member.user)
        self.assertEqual(outsider_api.patch(url,patch_data,format='json').status_code,403)
        # A same-name member of a different course in this order is assigned elsewhere.
        sibling=self.make_reservation(days=10,fee=1)
        sibling.preferred_coach=other_coach; sibling.status='manually_assigned'; sibling.save()
        foreign=self.make_reservation(days=11,fee=1,group=ReservationGroup.objects.create(client=self.tenant,campus=self.campus))
        foreign.preferred_coach=other_coach; foreign.status='manually_assigned'; foreign.save()
        for reservation in (sibling,foreign):
            seat=MemberDetail.objects.create(reservation=reservation,insurance_data={'full_name':'QA Same Name'})
            denied=self.coach_api.patch(self.endpoint+f'display-name/{seat.pk}/',patch_data,format='json')
            self.assertEqual(denied.status_code,403)
            seat.refresh_from_db(); self.assertIsNone(seat.evaluation_display_name)
        outside_tenant_group=ReservationGroup.objects.create(client=self.other_tenant)
        outside_tenant=Reservation.objects.create(group=outside_tenant_group,status='manually_assigned')
        outside_seat=MemberDetail.objects.create(reservation=outside_tenant,insurance_data={'full_name':'QA Same Name'})
        self.assertEqual(self.coach_api.patch(self.endpoint+f'display-name/{outside_seat.pk}/',patch_data,format='json').status_code,404)
        campus_user=User.objects.create_user('qa267-other-campus')
        membership=TenantStaffMembership.objects.create(client=self.tenant,user=campus_user,is_manager=True,role='campus_principal',admin_permissions=['evaluations'],all_campuses=False)
        membership.campuses.add(self.other_campus)
        campus_api=APIClient(); campus_api.force_authenticate(campus_user)
        self.assertEqual(campus_api.patch(f'/api/admin/snowland/evaluations/display-name/{member.pk}/',patch_data,format='json').status_code,404)
        before=self.snapshot()
        response=self.coach_api.patch(url,patch_data,format='json')
        self.assertEqual(response.status_code,200,response.data)
        read=self.coach_api.get(self.endpoint)
        self.assertEqual(read.status_code,200)
        names={r['member']:r['member_name'] for r in read.data['data']['list']}
        self.assertEqual(names[member.pk],patch_data['evaluation_display_name'])
        for other_member in self.original.values():
            if other_member.pk!=member.pk:
                self.assertEqual(names[other_member.pk],'QA Same Name')
        expected=before
        for seat in expected['members']:
            if seat['id']==member.pk: seat['evaluation_display_name']=patch_data['evaluation_display_name']
        self.assertEqual(self.snapshot(),expected)
        audit=LogEntry.objects.filter(object_id=str(member.pk),change_message__contains='evaluation_display_name')
        self.assertEqual(audit.count(),1)
        # Existing manager permissions and the exact original seat remain usable.
        admin=self.api.patch(f'/api/admin/snowland/evaluations/display-name/{member.pk}/',{'evaluation_display_name':None},format='json')
        self.assertEqual(admin.status_code,200,admin.data)
        # A deleted original lesson no longer confers write access.
        Booking.all_objects.filter(pk=self.bookings[1].pk).update(is_deleted=True)
        self.assertEqual(self.coach_api.patch(url,patch_data,format='json').status_code,404)


    def prepare_addition(self):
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
        self.assertEqual(options.status_code, 200, options.data)
        self.assertEqual(options['Cache-Control'], 'no-store')
        editor = next(row for row in options.data['data']['items'] if row['reservation_id'] == self.target.pk)
        self.assertEqual(len(editor['lesson_sources']), 2)
        self.assertEqual({source['id'] for member in editor['lesson_sources'] for source in member['options']},
                         set(LessonMemberOrigin.objects.values_list('pk', flat=True)))
        return {'changes': [{'reservation_id': self.target.pk, 'number_of_people': 2,
            'language': self.target.language, 'equipment': self.target.equipment,
            'ability_level_counts': {'no_exp': 2}, 'is_preferred_coach': False,
            'preferred_coach_id': None, 'courses': courses, 'lesson_source_token': editor['lesson_source_token']}]}

    def preview(self, draft):
        return self.api.post(self.quote_url, draft, format='json')

    def confirm(self, draft, preview, *, key=None, reschedule=False, notify_customer=False):
        payload = {**draft, 'quote_token': preview.data['data']['quote_token'],
                   'request_key': str(key or uuid4()), 'reason': 'QA add session', 'confirmed': True,
                   'reschedule': reschedule, 'notify_customer': notify_customer}
        with patch('booking.amendment_notifications.deliver_amendment_notice'):
            return self.api.post(self.confirm_url, payload, format='json')

    def test_missing_and_duplicate_sources_are_rejected_before_writing(self):
        draft = self.prepare_addition()
        before = self.snapshot()
        course = draft['changes'][0]['courses'][-1]
        for ids in (None, [], [self.selected[0].pk], [self.selected[0].pk] * 2,
                    [self.selected[0].pk, 99999999]):
            with self.subTest(ids=ids):
                if ids is None:
                    course.pop('source_origin_ids', None)
                else:
                    course['source_origin_ids'] = ids
                response = self.preview(draft)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('來源', str(response.data))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.target.bookings.live().count(), 2)

    def test_stale_source_previews_are_rejected_without_new_records(self):
        draft = self.prepare_addition()
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        member = self.selected[1].original_member
        MemberDetail.all_objects.filter(pk=member.pk).update(is_active=False)
        before = self.snapshot()
        response = self.confirm(draft, preview)
        self.assertIn(response.status_code, (400, 409), response.data)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.target.bookings.live().count(), 2)

    def test_source_options_lose_validity_when_original_identity_changes(self):
        draft = self.prepare_addition()
        member = self.selected[1].original_member
        member.insurance_data = {}
        member.insurance_completed_at = None
        member.insurance_processing_status = 'pending'
        member.save(update_fields=['insurance_data', 'insurance_completed_at', 'insurance_processing_status'])
        before = self.snapshot()
        stale = self.preview(draft)
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertIn('來源', str(stale.data))
        options = self.api.get(self.quote_url.replace('amendment-quote/', 'amendment-options/'))
        editor = options.data['data']['items'][0]
        self.assertEqual(editor['lesson_sources'], [])
        self.assertIn('證據不足', editor['lesson_source_error'])
        self.assertNotIn('lesson_source_token', editor)
        self.assertEqual(self.snapshot(), before)

    def test_different_same_name_sources_cannot_be_selected_for_one_logical_seat(self):
        draft = self.prepare_addition()
        source = self.selected[0]
        paired = LessonMemberOrigin.objects.get(booking=self.bookings[1], logical_member_id=source.logical_member_id)
        draft['changes'][0]['courses'][-1]['source_origin_ids'] = [source.pk, paired.pk]
        response = self.preview(draft)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('重複', str(response.data))

    def test_conflicting_identity_evidence_and_blank_placeholder_block_source_options(self):
        draft = self.prepare_addition()
        source = self.original['source', 0]
        original_data = source.insurance_data
        source.insurance_data = self.original['source', 1].insurance_data
        source.save(update_fields=['insurance_data'])
        options_url = self.quote_url.replace('amendment-quote/', 'amendment-options/')
        conflicting = self.api.get(options_url).data['data']['items'][0]
        self.assertEqual(conflicting['lesson_sources'], [])
        self.assertIn('矛盾', conflicting['lesson_source_error'])
        self.assertEqual(self.preview(draft).status_code, 409)
        source.insurance_data = original_data
        source.save(update_fields=['insurance_data'])
        self.target.number_of_people = 3
        self.target.save(update_fields=['number_of_people'], recalculate_fees=False)
        MemberDetail.objects.create(reservation=self.target, age_range='')
        blank = self.api.get(options_url).data['data']['items'][0]
        self.assertEqual(blank['lesson_sources'], [])
        self.assertIn('證據', blank['lesson_source_error'])
        self.assertNotIn('lesson_source_token', blank)

    def test_cross_scope_origins_cannot_be_selected(self):
        draft = self.prepare_addition()
        other_order = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        foreign_group = self.make_reservation(days=8, fee=1, group=other_order)
        foreign_member = MemberDetail.objects.create(reservation=foreign_group, insurance_data={'full_name': 'QA Same Name'})
        foreign_revision = OrderRevision.objects.create(group=other_order, version=1)
        foreign_origin = LessonMemberOrigin.objects.create(
            revision=foreign_revision, booking=foreign_group.bookings.get(), original_member=foreign_member,
            logical_member=foreign_member, original_reservation=foreign_group, evidence_kind='insurance_document')
        sibling = self.make_reservation(days=9, fee=1)
        sibling_member = MemberDetail.objects.create(reservation=sibling, insurance_data={'full_name': 'QA Same Name'})
        sibling_revision = self.group.revisions.latest('version')
        sibling_origin = LessonMemberOrigin.objects.create(
            revision=sibling_revision, booking=sibling.bookings.get(), original_member=sibling_member,
            logical_member=sibling_member, original_reservation=sibling, evidence_kind='insurance_document')
        options = self.api.get(self.quote_url.replace('amendment-quote/', 'amendment-options/'))
        editor = next(row for row in options.data['data']['items'] if row['reservation_id'] == self.target.pk)
        draft['changes'][0]['lesson_source_token'] = editor['lesson_source_token']
        before = self.snapshot()
        for origin in (foreign_origin, sibling_origin):
            with self.subTest(origin=origin.pk):
                draft['changes'][0]['courses'][-1]['source_origin_ids'] = [self.selected[0].pk, origin.pk]
                response = self.preview(draft)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('不屬於', str(response.data))
        self.assertEqual(self.snapshot(), before)

    def test_source_visibility_and_write_require_existing_insurance_and_order_permissions(self):
        draft = self.prepare_addition()
        user = User.objects.create_user('qa267-edit-only')
        membership = TenantStaffMembership.objects.create(
            client=self.tenant, user=user, is_manager=True, role='assistant',
            admin_permissions=['order_edit'], all_campuses=True)
        api = APIClient()
        api.force_authenticate(user)
        options = api.get(self.quote_url.replace('amendment-quote/', 'amendment-options/'))
        self.assertEqual(options.status_code, 200, options.data)
        editor = options.data['data']['items'][0]
        self.assertEqual(editor['lesson_sources'], [])
        self.assertNotIn('lesson_source_token', editor)
        self.assertIn('權限', editor['lesson_source_error'])
        self.assertEqual(api.post(self.quote_url, draft, format='json').status_code, 403)
        membership.admin_permissions = ['order_edit', 'insurance_records']
        membership.all_campuses = False
        membership.save(update_fields=['admin_permissions', 'all_campuses'])
        membership.campuses.add(self.other_campus)
        self.assertEqual(api.get(self.quote_url.replace('amendment-quote/', 'amendment-options/')).status_code, 404)

    def test_expired_source_option_token_requires_fresh_review(self):
        draft = self.prepare_addition()
        import time
        with patch('django.core.signing.time.time', return_value=time.time() - 16 * 60):
            options = self.api.get(self.quote_url.replace('amendment-quote/', 'amendment-options/'))
        draft['changes'][0]['lesson_source_token'] = options.data['data']['items'][0]['lesson_source_token']
        before = self.snapshot()
        response = self.preview(draft)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('過期', str(response.data))
        self.assertEqual(self.snapshot(), before)

    def test_failed_transaction_keeps_price_sources_and_notice_events_unchanged(self):
        draft = self.prepare_addition()
        NotificationTemplate.objects.create(client=self.tenant, name='QA missing',
            event='missing_documents', channel='in_app', body='QA only', days_before=1)
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        before = self.snapshot()
        with patch('booking.amendment_notifications.prepare_amendment_notice', side_effect=RuntimeError('synthetic failure')), \
                patch('booking.amendment_notifications.deliver_amendment_notice') as deliver:
            payload = {**draft, 'quote_token': preview.data['data']['quote_token'],
                'request_key': str(uuid4()), 'reason': 'QA failure', 'confirmed': True}
            with self.assertRaisesRegex(RuntimeError, 'synthetic failure'):
                self.api.post(self.confirm_url, payload, format='json')
            deliver.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_ordinary_update_and_django_admin_cannot_bypass_source_review(self):
        draft = self.prepare_addition()
        before = self.snapshot()
        response = self.api.patch(f'/api/admin/snowland/orders/{self.group.pk}/', {
            'action': 'save', 'booking_updates': [{'reservation_id': self.target.pk, 'date': str(self.new_date)}],
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        # The platform Django admin also exposes Booking creation.
        admin_user = User.objects.create_superuser('qa267-platform-admin', email='platform@example.test')
        admin = DjangoClient()
        admin.force_login(admin_user)
        from django.urls import reverse
        response = admin.post(reverse('admin:booking_booking_add'), {
            'reservation': self.target.pk, 'date': str(self.new_date), 'start_time': '09:00',
            'end_time': '13:00', 'course_template': self.template.pk, 'course_type': 'QA', 'course_name': 'QA',
            'fee_snapshot': '{}', '_save': 'Save',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '逐一核對來源後新增堂次')
        self.assertEqual(self.snapshot(), before)

    def test_django_admin_cannot_move_lesson_out_of_reconciled_group(self):
        self.prepare_addition()
        other = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.kind,
                                           course_template=self.template, number_of_people=2)
        before = self.snapshot()
        admin = DjangoClient()
        admin.force_login(User.objects.create_superuser('qa139-admin', email='qa139@example.test'))
        from django.urls import reverse
        booking = self.bookings[0]
        response = admin.post(reverse('admin:booking_booking_change', args=[booking.pk]), {
            'reservation': other.pk, 'date': str(booking.date), 'start_time': '09:00', 'end_time': '13:00',
            'course_template': self.template.pk, 'course_type': 'QA', 'course_name': 'QA',
            'fee_snapshot': '{}', '_save': 'Save',
        })
        self.assertContains(response, '不能在此移出堂次')
        self.assertEqual(self.snapshot(), before)

    def test_ordinary_headcount_change_is_blocked_for_reconciled_group(self):
        draft = self.prepare_addition()
        change = draft['changes'][0]
        change['courses'] = [{key: value for key, value in course.items() if key != 'source_origin_ids'}
                             for course in change['courses'] if course['booking_id']]
        del change['lesson_source_token']
        change.update(number_of_people=3, ability_level_counts={'no_exp': 3})
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        before = self.snapshot()
        response = self.confirm(draft, preview)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('不能在此變更人數', str(response.data))
        self.assertEqual(self.snapshot(), before)

    def test_unpaid_order_preserves_existing_payment_deadline(self):
        self.payment.status = 'unpaid'
        self.payment.expires_at = timezone.now() + timedelta(days=1)
        self.payment.save(update_fields=['status', 'expires_at'])
        draft = self.prepare_addition()
        payment = Payment.objects.filter(pk=self.payment.pk).values().get()
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        response = self.confirm(draft, preview)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['status'], 'included_in_order')
        self.assertEqual(Payment.objects.filter(pk=self.payment.pk).values().get(), payment)

    def test_source_reviewed_auto_scheduling_keeps_all_three_lessons_in_original_group(self):
        draft = self.prepare_addition()
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        response = self.confirm(draft, preview, reschedule=True)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.group.reservations.live().count(), 1)
        self.assertEqual(self.target.bookings.live().count(), 3)

    def test_added_lesson_can_split_and_remerge_with_independent_evidence(self):
        self.check_added_lesson_split_remerge(paid=True)

    def test_unpaid_added_lesson_can_split_and_remerge_with_original_deadline(self):
        self.check_added_lesson_split_remerge(paid=False)

    def check_added_lesson_split_remerge(self, *, paid):
        from booking.lesson_member_origins import evidence_members, origins_for_booking
        from booking.models import OrderAmendmentEvent
        from Coach.models import CoachPayRule
        from Coach.payroll import discipline_for

        self.payment.status = 'paid' if paid else 'unpaid'
        self.payment.expires_at = timezone.now() + timedelta(days=1)
        self.payment.save(update_fields=['status', 'expires_at'])
        reminder = NotificationTemplate.objects.create(client=self.tenant, name='QA missing',
            event='missing_documents', channel='in_app', body='QA only', days_before=1)
        draft = self.prepare_addition()
        old = self.snapshot()
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        result = self.confirm(draft, preview, reschedule=True)
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['data']['status'], 'topup_due' if paid else 'included_in_order')
        new_booking = self.target.bookings.live().get(date=self.new_date)
        added = list(members_for_booking(new_booking).order_by('pk'))
        self.assertEqual({member.lesson_source_id for member in added}, {row.pk for row in self.selected})
        self.assertEqual(len(added), 2)
        after_add = self.snapshot()
        self.assertEqual(after_add['payments'], old['payments'])
        self.assertEqual(after_add['signatures'], old['signatures'])
        self.assertEqual([row for row in after_add['members'] if row['id'] in {m.pk for m in self.original.values()}], old['members'])
        self.target.refresh_from_db()
        self.assertIsNotNone(self.target.preferred_coach_id)
        original_coach = self.target.preferred_coach_id
        CoachPayRule.objects.create(coach_id=original_coach, course_type=self.kind,
            discipline=discipline_for(new_booking), hourly_rate=100, specified_fee=75)
        amount = self.target.payment_amount
        split_url = f'/api/admin/snowland/orders/{self.group.pk}/group-split/'
        split_body = {'action': 'preview', 'reservation_id': self.target.pk,
            'booking_ids': [new_booking.pk], 'coach_id': original_coach}
        if paid:
            blocked = self.api.post(split_url, split_body, format='json')
            self.assertIn('amendment_source_required', {row['code'] for row in blocked.data['data']['blockers']})
            amendment = OrderAmendment.objects.get(group=self.group)
            owner = APIClient(); owner.force_authenticate(self.owner)
            payload = {'amendment_id': amendment.pk, 'request_key': str(uuid4()),
                'expected_updated_at': amendment.updated_at.isoformat(), 'action': 'report_topup', 'reference': '12345'}
            reported = owner.post(f'/booking/snowland/api/member-amendments/{self.group.pk}/', payload, format='json')
            self.assertEqual(reported.status_code, 200, reported.data)
            amendment.refresh_from_db()
            payload = {'amendment_id': amendment.pk, 'request_key': str(uuid4()),
                'expected_updated_at': amendment.updated_at.isoformat(), 'action': 'confirm_topup',
                'confirmed': True, 'note': 'QA receipt confirmed'}
            settled = self.api.post(self.quote_url.replace('amendment-quote/', 'amendment-balances/'), payload, format='json')
            self.assertEqual(settled.status_code, 200, settled.data)
            amendment.refresh_from_db()
            self.assertEqual(amendment.status, 'settled')
        after_add = self.snapshot()
        events = list(OrderAmendmentEvent.objects.order_by('pk').values())
        preview = self.api.post(split_url, split_body, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertTrue(preview.data['data']['can_confirm'], preview.data)
        result = self.api.post(split_url, {'action': 'confirm', 'confirmed': True,
            'preview_token': preview.data['data']['preview_token']}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        split = Reservation.objects.get(pk=result.data['data']['new_reservation_id'])
        self.target.refresh_from_db()
        self.assertEqual(self.target.payment_amount + split.payment_amount, amount)
        self.assertEqual(split.preferred_coach_id, original_coach)

        def check_evidence():
            self.assertEqual(set(members_for_booking(new_booking)), set(added))
            expected = {member.pk for member in self.original.values()} | {member.pk for member in added}
            self.assertEqual(set(evidence_members().filter(reservation__group=self.group).values_list('pk', flat=True)), expected)
            listing = self.api.get('/api/admin/snowland/insurance-records/', {'status': 'all', 'page_size': 100})
            self.assertEqual(listing.status_code, 200, listing.data)
            self.assertEqual({row['id'] for row in listing.data['data']['list']}, expected)
            for label, lesson in zip(('target', 'source'), self.bookings):
                lesson.refresh_from_db()
                self.assertEqual(len(list(origins_for_booking(lesson))), 2)
                self.assertEqual(set(members_for_booking(lesson)), {self.original[label, 0], self.original[label, 1]})
                for index in range(2):
                    self.assertEqual(evidence_dates(self.original[label, index]), [lesson.date])
            dated = self.api.get('/api/admin/snowland/insurance-records/',
                {'status': 'all', 'page_size': 100, 'course_date': str(self.new_date)})
            self.assertEqual(dated.status_code, 200, dated.data)
            self.assertEqual({row['id'] for row in dated.data['data']['list']}, {member.pk for member in added})
            for member in added:
                member.refresh_from_db()
                self.assertEqual(evidence_dates(member), [self.new_date])
                self.assertEqual(member.insurance_processing_status, 'pending')
                self.assertIsNone(member.waiver_completed_at)
                self.assertIsNone(member.insurance_completed_at)
                recipients = course_notification_recipients(self.group, reminder)
                if paid:
                    self.assertEqual(recipients[str(member.user_id)]['first_course'], self.new_date)
                    center = self.forms(member)
                    self.assertEqual(next(row for row in center['pre_course_forms'] if row['id'] == member.pk)['course_dates'], [str(self.new_date)])
                else:
                    self.assertEqual(recipients, {})
                record = self.api.get(f'/api/admin/snowland/insurance-records/{member.pk}/')
                self.assertEqual(record.status_code, 200, record.data)
                self.assertEqual([str(day) for day in record.data['course_dates']], [str(self.new_date)])
            for key in ('payments', 'signatures', 'document_revisions', 'ledger', 'amendments', 'deliveries'):
                self.assertEqual(self.snapshot()[key], after_add[key], key)
            self.assertEqual(list(MemberDetail.all_objects.filter(pk__in=expected).order_by('pk').values()),
                [row for row in after_add['members'] if row['id'] in expected])
            self.assertEqual(list(OrderAmendmentEvent.objects.order_by('pk').values()), events)

        new_booking.refresh_from_db()
        check_evidence()
        preview = self.api.get(self.merge_url, {'source': split.pk, 'reconcile_target': self.target.pk})
        self.assertEqual(preview.status_code, 200, preview.data)
        plan = preview.data['data']
        pairs = [{key: pair[key] for key in ('source_member_id', 'target_member_id')} for pair in plan['pairs']]
        result = self.api.post(self.merge_url, {'mode': 'reconcile', 'source_reservation_id': split.pk, 'target_reservation_id': self.target.pk,
            'preview_token': plan['token'], 'pairs': pairs}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.target.refresh_from_db()
        new_booking.refresh_from_db()
        self.assertEqual(self.target.payment_amount, amount)
        self.assertEqual(new_booking.reservation_id, self.target.pk)
        self.assertEqual(self.target.members.live().count(), 2)
        check_evidence()
        if paid:
            # Advance only the simulated clock to exercise the real completion
            # endpoint with the same bookings and scheduled coach.
            completion_user = User.objects.create_user('qa-integrated-completion')
            Coach.objects.filter(pk=original_coach).update(user=completion_user)
            TenantStaffMembership.objects.create(client=self.tenant, user=completion_user, is_coach=True, role='coach')
            coach_api = APIClient(); coach_api.force_authenticate(completion_user)
            after_course = timezone.now() + timedelta(days=(self.new_date - timezone.localdate()).days + 2)
            with patch('django.utils.timezone.now', return_value=after_course):
                seed_completion_evidence(self.target)
                result = coach_api.patch(self.endpoint+'course-completion/', {'reservation_id': self.target.pk}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(set(CourseEvaluation.objects.live().values_list('booking_id', 'member_id', 'coach_id')),
                {(lesson.pk, member.pk, original_coach) for lesson in [*self.bookings, new_booking] for member in members_for_booking(lesson)})

    def test_new_date_evaluates_age_without_carrying_old_ineligible_status(self):
        new_date = max(booking.date for booking in self.bookings) + timedelta(days=1)
        birthday = new_date.replace(year=new_date.year - 15)
        target = self.original['target', 0]
        source = self.original['source', 0]
        learner = LearnerProfile.objects.create(client=self.tenant, owner=target.user, name='QA Same Name')
        for member in (target, source):
            member.user = target.user
            member.learner = learner
            member.insurance_data = {**member.insurance_data, 'birth_date': str(birthday)}
            member.insurance_processing_status = 'ineligible'
            member.save(update_fields=['user', 'learner', 'insurance_data', 'insurance_processing_status'])
        draft = self.prepare_addition()
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        response = self.confirm(draft, preview)
        self.assertEqual(response.status_code, 201, response.data)
        added = LessonMemberOrigin.objects.get(
            booking__date=self.new_date, logical_member=target,
        ).original_member
        from booking.insurance_eligibility import member_insurance_eligibility
        eligibility, reference = member_insurance_eligibility(added)
        self.assertEqual((eligibility['reason'], reference), ('eligible', self.new_date))
        self.assertEqual(added.insurance_processing_status, 'pending')
        for old in (target, source):
            old.refresh_from_db()
            self.assertEqual(old.insurance_processing_status, 'ineligible')

    def test_unchecked_addition_does_not_queue_or_rearm_customer_email(self):
        draft = self.prepare_addition()
        self.group.line_group_url = 'https://example.test/qa-class'
        self.group.save(update_fields=['line_group_url'])
        self.payment.DataJSON = {'contact': {'messenger_id': 'qa-owner-line'}}
        self.payment.save(update_fields=['DataJSON'])
        for event in ('pre_course', 'missing_documents', 'line_group'):
            NotificationTemplate.objects.create(client=self.tenant, name=f'QA {event}',
                event=event, channel='email', body='QA reminder', days_before=1)
        line_template = NotificationTemplate.objects.create(client=self.tenant, name='QA LINE invitation',
            event='line_group', channel='line', body='QA invitation')
        yesterday = timezone.now() - timedelta(days=1)
        old_reminder = NotificationDelivery.objects.create(group=self.group,
            template=NotificationTemplate.objects.get(client=self.tenant, event='missing_documents', channel='email'),
            recipient=self.selected[0].original_member.user.email,
            status='sent', scheduled_at=yesterday, sent_at=yesterday)

        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        response = self.confirm(draft, preview, notify_customer=False)
        self.assertEqual(response.status_code, 201, response.data)

        emails = NotificationDelivery.objects.filter(group=self.group, template__channel='email')
        self.assertCountEqual(list(emails.values_list('pk', 'status')), [(old_reminder.pk, 'sent')])
        self.assertTrue(NotificationDelivery.objects.filter(group=self.group, template=line_template,
            recipient='qa-owner-line', status='scheduled').exists())

    def test_new_missing_document_reminder_rearms_after_old_notification_sent(self):
        draft = self.prepare_addition()
        self.assertFalse(group_documents_missing(self.group))
        template = NotificationTemplate.objects.create(client=self.tenant, name='QA missing',
            event='missing_documents', channel='email', body='QA new document reminder', days_before=1)
        original = NotificationDelivery.objects.create(
            group=self.group, template=template, recipient=self.selected[0].original_member.user.email,
            status='sent', sent_at=timezone.now() - timedelta(days=1), scheduled_at=timezone.now() - timedelta(days=1),
        )
        before = NotificationDelivery.objects.filter(pk=original.pk).values().get()
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        response = self.confirm(draft, preview, notify_customer=True)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(group_documents_missing(self.group))
        fresh = NotificationDelivery.objects.filter(template=template, status='scheduled')
        self.assertEqual(fresh.count(), 2)
        self.assertEqual(NotificationDelivery.objects.filter(pk=original.pk).values().get(), before)
        self.assertEqual({timezone.localtime(row.scheduled_at).date() for row in fresh}, {self.new_date - timedelta(days=1)})
        self.assertEqual(schedule_group_notifications(self.group, 'missing_documents'), [])
        due = timezone.make_aware(datetime.combine(self.new_date - timedelta(days=1), time(12)))
        with patch('django.utils.timezone.now', return_value=due):
            call_command('process_snowland_jobs', stdout=StringIO())
        reminder_messages = [message for message in mail.outbox if 'QA new document reminder' in message.body]
        self.assertEqual({message.to[0] for message in reminder_messages},
                         {row.original_member.user.email for row in self.selected})
        sent = NotificationDelivery.objects.filter(template=template, status='sent')
        self.assertEqual(sent.exclude(payload__has_key='in_app_mirror_of').count(), 3)
        self.assertEqual(sent.filter(payload__has_key='in_app_mirror_of').count(), 2)

    def test_same_date_unrelated_group_does_not_receive_another_reminder(self):
        new_date = max(booking.date for booking in self.bookings) + timedelta(days=1)
        sibling = self.make_reservation(days=(new_date - timezone.localdate()).days, fee=1)
        unrelated = User.objects.create_user('qa267-unrelated', email='qa267-unrelated@example.test')
        MemberDetail.objects.create(reservation=sibling, user=unrelated)
        template = NotificationTemplate.objects.create(client=self.tenant, name='QA missing',
            event='missing_documents', channel='in_app', body='QA only', days_before=1)
        NotificationDelivery.objects.create(group=self.group, template=template, recipient=str(unrelated.pk),
            status='sent', sent_at=timezone.now(), scheduled_at=timezone.now())
        draft = self.prepare_addition()
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        response = self.confirm(draft, preview)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(NotificationDelivery.objects.filter(template=template, recipient=str(unrelated.pk)).count(), 1)

    def test_new_learner_can_complete_only_new_day_documents_through_existing_services(self):
        draft = self.prepare_addition()
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        response = self.confirm(draft, preview)
        self.assertEqual(response.status_code, 201, response.data)
        added = LessonMemberOrigin.objects.get(
            booking__date=self.new_date, logical_member_id=self.selected[0].logical_member_id,
        ).original_member
        old_members = list(MemberDetail.all_objects.filter(pk__in=[row.pk for row in self.original.values()]).values())
        old_signatures = list(MemberWaiverSignature.objects.filter(member_id__in=[row['id'] for row in old_members]).values())
        client = APIClient()
        client.force_authenticate(added.user)
        url = '/booking/snowland/api/member-center/'
        payload = {
            'action': 'update_pre_course_form', 'member_id': added.pk, 'age_range': '25-35y',
            'insurance_data': {**added.insurance_data, 'phone': '0900000000', 'waiver_signer_role': 'self'},
            'waiver_agreed': True, 'waiver_signature': added.insurance_data['full_name'],
            'waiver_document_version': get_current_waiver(self.tenant)['version'], 'waiver_course_revision': 0,
            'media_consent': 'decline', 'waiver_signature_ink': [[[20, 30], [70, 60]]],
            'experience_assessment': {'kind': 'new', 'recent': 'no', 'finished': True},
        }
        unauthorized = APIClient()
        unauthorized.force_authenticate(self.original['source', 0].user)
        self.assertEqual(unauthorized.post(url, payload, format='json').status_code, 404)
        result = client.post(url, payload, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(result.data['insurance_completed'])
        self.assertTrue(result.data['waiver_completed'])
        self.assertEqual(MemberWaiverSignature.objects.filter(member=added).count(), 1)
        admin = self.api.post(f'/api/admin/snowland/insurance-records/{added.pk}/processing/', {
            'status': 'checking', 'premium_amount': None, 'currency': '', 'expected_updated_at': None,
        }, format='json')
        self.assertEqual(admin.status_code, 200, admin.data)
        added.refresh_from_db()
        self.assertEqual(added.insurance_processing_status, 'checking')
        self.assertEqual(evidence_dates(added), [self.new_date])
        self.assertEqual(list(MemberDetail.all_objects.filter(pk__in=[row['id'] for row in old_members]).values()), old_members)
        self.assertEqual(list(MemberWaiverSignature.objects.filter(member_id__in=[row['id'] for row in old_members]).values()), old_signatures)

    def test_added_lesson_preserves_old_documents_and_has_independent_new_evidence(self):
        draft = self.prepare_addition()
        before = self.snapshot()
        payment_before = type(self.payment).objects.filter(pk=self.payment.pk).values().get()
        reminder = NotificationTemplate.objects.create(client=self.tenant, name='QA missing',
            event='missing_documents', channel='in_app', body='QA only', days_before=1)
        preview = self.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['data']['items'][0]['waiver_resign_count'], 0)
        self.assertEqual(preview.data['data']['items'][0]['insurance_recheck_count'], 0)
        key = uuid4()
        response = self.confirm(draft, preview, key=key)
        self.assertEqual(response.status_code, 201, response.data)
        new_booking = self.target.bookings.live().get(date=self.new_date)
        links = list(LessonMemberOrigin.objects.filter(booking=new_booking).select_related('original_member'))
        self.assertEqual(len(links), 2)
        self.assertEqual({link.logical_member_id for link in links}, {row.logical_member_id for row in self.selected})
        self.assertEqual({link.original_member.user_id for link in links}, {row.original_member.user_id for row in self.selected})
        self.assertEqual(self.target.members.live().count(), 2)
        self.assertEqual(set(members_for_booking(new_booking)), {link.original_member for link in links})
        for link in links:
            member = link.original_member
            self.assertEqual(evidence_dates(member), [self.new_date])
            self.assertEqual(member.insurance_processing_status, 'pending')
            self.assertIsNone(member.insurance_completed_at)
            self.assertIsNone(member.waiver_completed_at)
            self.assertFalse(member.waiver_signature)
            self.assertFalse(MemberWaiverSignature.objects.filter(member=member).exists())
            center = self.forms(member)
            self.assertEqual([row['date'] for row in center['participant_courses'][0]['bookings']].count(str(self.new_date)), 1)
            form = next(row for row in center['pre_course_forms'] if row['id'] == member.pk)
            self.assertEqual(form['course_dates'], [str(self.new_date)])
            self.assertFalse(form['insurance_completed'])
            self.assertFalse(form['waiver_completed'])
            insurance = self.api.get(f'/api/admin/snowland/insurance-records/{member.pk}/')
            self.assertEqual(insurance.status_code, 200, insurance.data)
            self.assertEqual([str(day) for day in insurance.data['course_dates']], [str(self.new_date)])
        after = self.snapshot()
        self.assertEqual([row for row in after['members'] if row['id'] in {m.pk for m in self.original.values()}], before['members'])
        self.assertEqual(after['signatures'], before['signatures'])
        self.assertEqual(after['document_revisions'], before['document_revisions'])
        self.assertEqual(after['ledger'], before['ledger'])
        self.assertEqual(after['origins'][:4], before['origins'])
        self.assertEqual(type(self.payment).objects.filter(pk=self.payment.pk).values().get(), payment_before)
        self.assertEqual(response.data['data']['new_total'], preview.data['data']['new_total'])
        self.assertEqual(response.data['data']['difference_amount'], 11000)
        sources = self.api.get(self.merge_url, {'origins': self.target.pk})
        self.assertEqual(sources.status_code, 200, sources.data)
        rows = [row for row in sources.data['data']['origins'] if row['booking_id'] == new_booking.pk]
        self.assertEqual({row['selected_source']['origin_id'] for row in rows}, {row.pk for row in self.selected})
        options = self.api.get(self.quote_url.replace('amendment-quote/', 'amendment-options/'))
        editor = options.data['data']['items'][0]
        self.assertEqual(len(editor['lesson_sources']), 2)
        self.assertEqual({source['id'] for member in editor['lesson_sources'] for source in member['options']},
                         set(LessonMemberOrigin.objects.values_list('pk', flat=True)))
        # Check the rollback guard directly. No schema operation is executed.
        from importlib import import_module
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection
        from django.db.migrations.exceptions import IrreversibleError
        guard = import_module('booking.migrations.0062_memberdetail_lesson_source').protect_added_lesson_sources
        with self.assertRaises(IrreversibleError):
            guard(apps, SimpleNamespace(connection=connection))
        for member in self.original.values():
            if member.pk not in {row.original_member_id for row in self.selected}:
                center = self.forms(member)
                self.assertNotIn(str(self.new_date), [row['date'] for row in center['participant_courses'][0]['bookings']])
        owner_api = APIClient(); owner_api.force_authenticate(self.owner)
        center = owner_api.get('/booking/snowland/api/member-center/')
        dates = [row['date'] for order in center.data['orders'] for reservation in order['reservations'] for row in reservation['bookings']]
        self.assertEqual(dates.count(str(self.new_date)), 1)
        schedule_group_notifications(self.group, 'missing_documents')
        for row in self.selected:
            recipient = str(row.original_member.user_id)
            self.assertEqual(course_notification_recipients(self.group, reminder)[recipient]['first_course'], self.new_date)
            delivery = NotificationDelivery.objects.get(group=self.group, template=reminder, recipient=recipient)
            self.assertEqual(timezone.localtime(delivery.scheduled_at).date(), self.new_date - timedelta(days=1))
        duplicate = self.confirm(draft, preview, key=key)
        self.assertEqual(duplicate.status_code, 200, duplicate.data)
        self.assertTrue(duplicate.data['data']['duplicate'])
        self.assertEqual(self.snapshot(), after)
        self.assertEqual(self.target.bookings.live().count(), 3)
        self.assign(past=True)
        booking_module, _ = ModuleInfo.objects.get_or_create(
            module_sid='booking', defaults={'module_name': 'QA Booking'},
        )
        first_date = self.target.bookings.live().earliest('date').date
        ModuleSetting.objects.create(client=self.tenant, module=booking_module, settings={
            'lesson_completion_first_lesson_date': first_date.isoformat(),
        })
        seed_completion_evidence(self.target)
        new_booking.refresh_from_db()
        CourseAlbumAsset.objects.filter(booking=new_booking, media_type='photo').delete()
        incomplete = self.coach_api.patch(self.endpoint+'course-completion/', {'reservation_id': self.target.pk}, format='json')
        self.assertEqual(incomplete.status_code, 400, incomplete.data)
        self.assertEqual(incomplete.data['msg'], f'{new_booking.date} {new_booking.start_time:%H:%M} 缺少本堂私有照片')
        self.target.refresh_from_db()
        self.assertNotEqual(self.target.status, 'completed')
        seed_completion_evidence(self.target)
        result = self.coach_api.patch(self.endpoint+'course-completion/', {'reservation_id': self.target.pk}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(CourseEvaluation.objects.live().count(), 6)


class ReconciledLessonAmendmentLockTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_concurrent_same_request_key_commits_one_added_lesson(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        fixture = ReconciledLessonAmendmentTests()
        fixture.setUp()
        draft = fixture.prepare_addition()
        preview = fixture.preview(draft)
        self.assertEqual(preview.status_code, 200, preview.data)
        actor_id = User.objects.get(username='hq').pk
        payload = {
            **draft, 'quote_token': preview.data['data']['quote_token'], 'request_key': str(uuid4()),
            'reason': 'QA concurrent add', 'confirmed': True,
        }
        barrier = Barrier(2)

        def confirm():
            close_old_connections()
            try:
                api = APIClient()
                api.force_authenticate(User.objects.get(pk=actor_id))
                barrier.wait(timeout=10)
                return api.post(fixture.confirm_url, payload, format='json').status_code
            finally:
                close_old_connections()

        with patch('booking.amendment_notifications.deliver_amendment_notice'):
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = [workers.submit(confirm) for _ in range(2)]
                self.assertCountEqual([result.result(timeout=30) for result in results], [200, 201])
        self.assertEqual(fixture.target.bookings.live().count(), 3)
        self.assertEqual(LessonMemberOrigin.objects.count(), 6)
        self.assertEqual(MemberDetail.all_objects.filter(lesson_source__isnull=False).count(), 2)
        self.assertEqual(OrderAmendment.objects.filter(group=fixture.group).count(), 1)
        print(f'[221 MySQL] {self.id()} assertions passed')
