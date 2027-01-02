from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from threading import Barrier
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import connections
from django.forms import modelform_factory
from django.test import SimpleTestCase, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from API.staff_positions import apply_position_access, usable_permissions
from API.tests_insurance_ledger import authenticated, premium_data
from Client.models import Client, ModuleInfo, ModuleSetting
from Control.models import TenantStaffMembership, TenantStaffPosition
from Resorts.models import Campus
from booking.admin import MemberDetailAdminForm, member_state_version
from booking.insurance_cutoff import insurance_cutoff_date
from booking.insurance_identity import insurance_id_ready, insurance_id_type_for_display, insurance_id_valid
from booking.insurance_ledger import append_entry
from booking.models import (
    Booking, InsuranceIdentityCorrection, InsuranceLedgerEntry, InsurancePrepaidAccount, MemberDetail,
    MemberWaiverSignature, Reservation, ReservationGroup,
)


# Synthetic bodies plus independently calculated check digits: totals 195, 177, 156.
NATIONAL = ('national_id', 'I234567895')
NEW_RESIDENT = ('resident_certificate', 'W912345673')
OLD_RESIDENT = ('resident_certificate', 'OD12345674')
LEGACY = 'QA-PASSPORT-LEGACY'
MEMBER_URL = '/booking/snowland/api/member-center/'
ADMIN_URL = '/api/admin/snowland/insurance-records/'
PERMISSIONS = ['insurance_records', 'insurance_id_correct', 'insurance_ledger_deduct']


def document_data(document):
    return dict(zip(('id_type', 'id_number'), document))


class InsuranceIdentityValidationTests(SimpleTestCase):
    def test_missing_type_is_inferred_only_for_valid_numbers(self):
        for kind, number in (NATIONAL, NEW_RESIDENT, OLD_RESIDENT):
            for missing in ({}, {'id_type': ''}, {'id_type': None}, {'id_type': ' '}):
                data = {**missing, 'id_number': f' {number.lower()} '}
                with self.subTest(kind=kind, missing=missing):
                    self.assertEqual(insurance_id_type_for_display(data), kind)
                    self.assertTrue(insurance_id_ready(data))
        for data in (
            {'id_number': NATIONAL[1][:-1] + '0'}, {'id_number': LEGACY}, {'id_number': ''},
            {'id_type': 'resident_certificate', 'id_number': NATIONAL[1]},
            {'id_type': 'passport', 'id_number': NATIONAL[1]}, {'id_type': False, 'id_number': NATIONAL[1]},
        ):
            self.assertFalse(insurance_id_ready(data))

    def test_formats_and_checksums(self):
        for kind, number in (NATIONAL, NEW_RESIDENT, OLD_RESIDENT):
            with self.subTest(kind=kind):
                self.assertTrue(insurance_id_valid(kind, f'  {number.lower()}  '))
                self.assertFalse(insurance_id_valid(kind, number[:-1] + '0'))
                self.assertFalse(insurance_id_valid('passport', number))
        for value in (LEGACY, '123456789', '１２３４５６７８９０', 'I2 34567895'):
            self.assertFalse(insurance_id_valid('national_id', value))
        self.assertFalse(insurance_id_valid(*('national_id', NEW_RESIDENT[1])))
        self.assertFalse(insurance_id_valid(*('resident_certificate', NATIONAL[1])))


class InsuranceIdentityFixtures:
    def setUp(self):
        self.tenant = Client.objects.create(name='QA School', internal_code='snowland')
        self.campus = Campus.objects.create(client=self.tenant, name='QA Campus A', code='qa-a')
        self.other_campus = Campus.objects.create(client=self.tenant, name='QA Campus B', code='qa-b')
        self.owner = User.objects.create_user('qa-identity-owner')
        self.staff = User.objects.create_user('qa-identity-staff')
        self.profile = TenantStaffMembership.objects.create(client=self.tenant, user=self.staff)
        self.position = TenantStaffPosition.objects.create(client=self.tenant, name='QA Insurance',
            role='insurance', permissions=PERMISSIONS, all_campuses=False)
        self.position.campuses.add(self.campus)
        apply_position_access(self.profile, [self.position], False)
        self.profile.positions.add(self.position)
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.owner)
        self.member = MemberDetail.objects.create(reservation=Reservation.objects.create(group=group), user=self.owner)
        self.admin = authenticated(self.staff)
        self.site = authenticated(self.owner)
        self.detail_url = f'{ADMIN_URL}{self.member.pk}/'
        self.correct_url = self.detail_url + 'correct-document/'

    def member_payload(self, form_fields=None, **request_fields):
        return {
            'action': 'update_pre_course_form', 'member_id': self.member.pk, 'age_range': '25-35y',
            'insurance_data': {'full_name': 'QA 學員', 'birth_date': '1998-01-01', 'phone': 'QA-ONLY', **(form_fields or {})},
            **request_fields,
        }

    def correction(self, document=NATIONAL, **fields):
        return {**document_data(document), 'expected_version': 0, 'reason': 'QA 核對證件', **fields}


class InsuranceIdentityApiTests(InsuranceIdentityFixtures, TestCase):
    def add_lesson_at_cutoff(self):
        return Booking.objects.create(
            reservation=self.member.reservation, date=insurance_cutoff_date(self.tenant),
            start_time=time(9), end_time=time(12),
        )

    def test_existing_processing_continues_after_document_correction_at_cutoff(self):
        self.add_lesson_at_cutoff()
        self.member.insurance_data = {'id_number': LEGACY}
        self.member.insurance_processing_status = 'processing'
        self.member.save(update_fields=['insurance_data', 'insurance_processing_status'])

        self.assertEqual(self.admin.post(self.correct_url, self.correction(), format='json').status_code, 200)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'checking')
        self.assertIsNone(self.member.insurance_completed_at)
        self.assertIsNone(self.member.insurance_premium_amount)
        self.assertEqual(self.admin.get(self.detail_url).data['insurance_cutoff_error'], '')
        self.assertEqual(self.site.get(MEMBER_URL).data['pre_course_forms'][0]['insurance_cutoff_error'], '')
        processed = self.admin.post(self.detail_url + 'processing/', premium_data(
            None, expected=self.member.insurance_processing_updated_at.isoformat(),
        ), format='json')
        self.assertEqual(processed.status_code, 200, processed.data)
        self.assertEqual(self.admin.post(self.detail_url + 'complete/', {'field': 'insurance'}, format='json').status_code, 200)

    def test_document_correction_alone_does_not_open_new_intake_at_cutoff(self):
        self.add_lesson_at_cutoff()
        self.member.insurance_data = {'id_number': LEGACY}
        self.member.save(update_fields=['insurance_data'])

        self.assertEqual(self.admin.post(self.correct_url, self.correction(), format='json').status_code, 200)
        self.member.refresh_from_db()
        processed = self.admin.post(self.detail_url + 'processing/', premium_data(
            None, expected=self.member.insurance_processing_updated_at.isoformat(),
        ), format='json')
        self.assertEqual(processed.status_code, 400, processed.data)
        self.assertIn('加保截止', processed.data['msg'])

    def test_member_can_finish_an_existing_form_after_saving_an_incomplete_draft_at_cutoff(self):
        lesson = self.add_lesson_at_cutoff()
        lesson.date += timedelta(days=1)
        lesson.save(update_fields=['date'])
        first = self.site.post(MEMBER_URL, self.member_payload(document_data(NATIONAL)), format='json')
        self.assertTrue(first.data['insurance_completed'])

        lesson.date -= timedelta(days=1)
        lesson.save(update_fields=['date'])
        draft = self.site.post(MEMBER_URL, self.member_payload({'full_name': ''}, insurance_id_version=1), format='json')
        self.assertEqual(draft.status_code, 200, draft.data)
        self.assertFalse(draft.data['insurance_completed'])
        finished = self.site.post(MEMBER_URL, self.member_payload({'address': 'QA 地址'}, insurance_id_version=1), format='json')
        self.assertEqual(finished.status_code, 200, finished.data)
        self.assertTrue(finished.data['insurance_completed'])

    def test_django_admin_blocks_new_documents_at_cutoff(self):
        self.add_lesson_at_cutoff()
        form_class = modelform_factory(MemberDetail, form=MemberDetailAdminForm,
            fields=('reservation', 'insurance_data', 'pre_course_answers'))
        form = form_class(instance=self.member, data={
            'reservation': self.member.reservation_id,
            'insurance_data': document_data(NATIONAL),
            'pre_course_answers': {'insurance_intake_started': True},
            'loaded_state_version': member_state_version(self.member),
        })
        self.assertFalse(form.is_valid())
        self.assertIn('加保截止', str(form.non_field_errors()))

    def test_member_can_save_and_edit_english_only_insured_name(self):
        for name in ('Alex Example', 'Jamie Example'):
            saved = self.site.post(MEMBER_URL, self.member_payload({'full_name': name}), format='json')
            self.assertEqual(saved.status_code, 200, saved.data)
            self.member.refresh_from_db()
            self.assertEqual(self.member.insurance_data['full_name'], name)
            form = self.site.get(MEMBER_URL).data['pre_course_forms'][0]
            self.assertEqual(form['insurance_data']['full_name'], name)

    def test_member_can_save_blank_then_normalized_documents(self):
        draft = self.site.post(MEMBER_URL, self.member_payload(), format='json')
        self.assertEqual(draft.status_code, 200)
        self.assertFalse(draft.data['insurance_completed'])
        for version, (kind, number) in enumerate((NATIONAL, NEW_RESIDENT, OLD_RESIDENT)):
            payload = self.member_payload({'id_type': kind, 'id_number': f' {number.lower()} '}, insurance_id_version=version)
            saved = self.site.post(MEMBER_URL, payload, format='json')
            self.assertEqual(saved.status_code, 200, saved.data)
            self.assertTrue(saved.data['insurance_completed'])
            self.member.refresh_from_db()
            self.assertEqual(self.member.insurance_data['id_number'], number)
            self.assertEqual(self.member.insurance_data['id_version'], version + 1)
        form = self.site.get(MEMBER_URL).data['pre_course_forms'][0]
        self.assertTrue(form['insurance_completed'])
        self.assertNotIn('id_number', form['insurance_data'])
        self.assertEqual(form['insurance_document']['masked_number'], '••••••74')

    def test_both_writes_reject_passport_bad_checksum_and_wrong_type(self):
        for document in (('passport', NATIONAL[1]), ('national_id', LEGACY),
                         ('national_id', '12'), ('national_id', NATIONAL[1][:-1] + '0'),
                         ('resident_certificate', NATIONAL[1])):
            with self.subTest(kind=document[0]):
                site = self.site.post(MEMBER_URL, self.member_payload(document_data(document)), format='json')
                admin = self.admin.post(self.correct_url, self.correction(document), format='json')
                self.assertEqual((site.status_code, admin.status_code), (400, 400))
        self.member.refresh_from_db()
        self.assertIsNone(self.member.insurance_completed_at)
        self.assertFalse(self.member.insurance_data)
        self.assertFalse(InsuranceIdentityCorrection.objects.exists())

    def test_inferred_type_is_shared_on_read_and_saved_when_staff_marks_insured(self):
        lesson = self.add_lesson_at_cutoff()
        lesson.date += timedelta(days=1)
        lesson.save(update_fields=['date'])
        for kind, number in (NATIONAL, NEW_RESIDENT, OLD_RESIDENT):
            with self.subTest(kind=kind, ending=number[-2:]):
                data = self.member_payload({'id_number': number})['insurance_data']
                completed_at = timezone.now()
                MemberDetail.objects.filter(pk=self.member.pk).update(
                    insurance_data=data, insurance_completed_at=completed_at,
                    insurance_processing_status='pending', insurance_processing_updated_at=None,
                )
                detail = self.admin.get(self.detail_url)
                self.assertEqual(detail.status_code, 200)
                self.assertFalse(detail.data['insurance_id_needs_review'])
                self.assertEqual(detail.data['insurance_data']['id_type'], kind)
                self.assertEqual(detail.data['insurance_data']['id_number'], '••••••' + number[-2:])
                self.assertNotIn(number, detail.content.decode())
                member_form = self.site.get(MEMBER_URL).data['pre_course_forms'][0]
                self.assertTrue(member_form['insurance_completed'])
                self.assertFalse(member_form['insurance_document']['needs_review'])
                self.assertEqual(member_form['insurance_document']['id_type'], kind)
                self.assertNotIn('id_number', member_form['insurance_data'])

                listing = self.admin.get(ADMIN_URL + '?page_size=10').data['data']
                self.assertEqual(listing['calendar'][lesson.date.isoformat()]['filled'], 1)
                export = self.admin.get(ADMIN_URL + '?export=csv').content.decode('utf-8-sig')
                self.assertIn('符合', export)
                self.assertNotIn(number, export)
                reminder = self.admin.get(self.detail_url + 'reminder/?field=insurance')
                self.assertEqual(reminder.status_code, 409)
                self.assertIn('已完成', str(reminder.data))
                self.member.refresh_from_db()
                self.assertEqual(self.member.insurance_data, data)

                saved = self.admin.post(self.detail_url + 'processing/', premium_data(
                    None, status='insured', confirm_insured=True,
                ), format='json')
                self.assertEqual(saved.status_code, 200, saved.data)
                self.member.refresh_from_db()
                self.assertEqual(self.member.insurance_data, {**data, 'id_type': kind})
                self.assertEqual(self.member.insurance_completed_at, completed_at)
                self.assertEqual(self.member.insurance_processing_status, 'insured')
        self.assertFalse(InsuranceIdentityCorrection.objects.exists())

    def test_member_normal_save_backfills_type_without_resetting_processing(self):
        original = self.member_payload({'id_number': OLD_RESIDENT[1].lower(), 'id_version': 3})['insurance_data']
        self.member.insurance_data = original
        self.member.insurance_processing_status = 'processing'
        self.member.save(update_fields=['insurance_data', 'insurance_processing_status'])
        result = self.site.post(MEMBER_URL, self.member_payload(insurance_id_version=3), format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'processing')
        self.assertIsNone(self.member.insurance_processing_updated_at)
        self.assertEqual(self.member.insurance_data['id_type'], OLD_RESIDENT[0])
        self.assertEqual(self.member.insurance_data['id_number'], original['id_number'])
        self.assertEqual(self.member.insurance_data['id_version'], 3)
        retry = self.site.post(MEMBER_URL, self.member_payload(insurance_id_version=3), format='json')
        self.assertEqual(retry.status_code, 200, retry.data)

    def signed_legacy_contact_draft(self):
        document = self.site.get(MEMBER_URL).data['waiver_document']
        signed = self.member_payload(
            {**document_data(NATIONAL), 'waiver_signer_role': 'self'},
            waiver_agreed=True, waiver_signature='QA 學員', waiver_document_version=document['version'],
            waiver_course_revision=0, media_consent='decline',
            experience_assessment={'kind': 'new', 'recent': 'no', 'finished': True},
            waiver_signature_ink=[[[20, 30], [70, 60], [120, 25]]],
        )
        result = self.site.post(MEMBER_URL, signed, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.member.refresh_from_db()
        signature = self.member.online_waiver_signatures.get()
        # Simulate an older signed form that stored the number before requiring a type.
        del self.member.insurance_data['id_type']
        self.member.save(update_fields=['insurance_data'])
        opened = self.site.get(MEMBER_URL).data['pre_course_forms'][0]
        return {
            **signed,
            'insurance_data': {**opened['insurance_data'], 'phone': 'QA-UPDATED'},
            'insurance_id_version': opened['insurance_document']['version'],
            'waiver_signature_ink': None,
        }, signature

    def assert_handwritten_signature_preserved(self, signature):
        self.member.refresh_from_db()
        current = self.member.online_waiver_signatures.get()
        self.assertEqual(current.pk, signature.pk)
        self.assertEqual(current.strokes, signature.strokes)
        self.assertEqual(self.member.waiver_completed_at, signature.signed_at)

    def test_open_member_form_can_save_after_staff_updates_progress_and_backfills_type(self):
        draft, signature = self.signed_legacy_contact_draft()
        detail = self.admin.get(self.detail_url).data
        saved = self.admin.post(self.detail_url + 'processing/', premium_data(
            None, status='checking', expected=detail['insurance_processing_updated_at'],
        ), format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_data['id_type'], NATIONAL[0])
        self.assertEqual(self.member.insurance_processing_status, 'checking')

        contact = self.site.post(MEMBER_URL, draft, format='json')
        self.assertEqual(contact.status_code, 200, contact.data)
        self.assert_handwritten_signature_preserved(signature)

        corrected = self.admin.post(self.correct_url, self.correction(
            NEW_RESIDENT, expected_version=draft['insurance_id_version'],
        ), format='json')
        self.assertEqual(corrected.status_code, 200, corrected.data)
        stale = self.site.post(MEMBER_URL, draft, format='json')
        self.assertEqual(stale.status_code, 409)
        self.assert_handwritten_signature_preserved(signature)
        self.assertEqual(self.member.insurance_data['id_number'], NEW_RESIDENT[1])
        self.assertEqual(self.member.insurance_data['phone'], 'QA-UPDATED')

    def test_open_staff_correction_can_save_after_member_backfills_type(self):
        draft, signature = self.signed_legacy_contact_draft()
        original_version = self.admin.get(self.detail_url).data['insurance_document']['version']
        pending_correction = self.correction(NEW_RESIDENT, expected_version=original_version)
        contact = self.site.post(MEMBER_URL, draft, format='json')
        self.assertEqual(contact.status_code, 200, contact.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_data['id_type'], NATIONAL[0])

        corrected = self.admin.post(self.correct_url, pending_correction, format='json')
        self.assertEqual(corrected.status_code, 200, corrected.data)
        stale = self.admin.post(self.correct_url, self.correction(
            OLD_RESIDENT, expected_version=original_version,
        ), format='json')
        self.assertEqual(stale.status_code, 409)
        self.assert_handwritten_signature_preserved(signature)
        self.assertEqual(self.member.insurance_data['id_number'], NEW_RESIDENT[1])
        self.assertEqual(self.member.insurance_data['id_version'], original_version + 1)
        self.assertEqual(self.member.insurance_data['phone'], 'QA-UPDATED')
        self.assertEqual(self.member.insurance_identity_corrections.count(), 1)

    def test_valid_new_number_without_a_type_is_stored_with_one(self):
        result = self.site.post(MEMBER_URL, self.member_payload({'id_number': NEW_RESIDENT[1]}), format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_data['id_type'], NEW_RESIDENT[0])
        self.assertEqual(self.member.insurance_data['id_version'], 1)
        self.assertEqual(self.admin.post(self.correct_url, self.correction(id_type=''), format='json').status_code, 400)

    def test_bad_or_contradictory_stored_documents_are_not_inferred_or_overwritten(self):
        lesson = self.add_lesson_at_cutoff()
        lesson.date += timedelta(days=1)
        lesson.save(update_fields=['date'])
        for document in (
            {'id_number': NATIONAL[1][:-1] + '0'}, {'id_number': ''},
            {'id_type': 'resident_certificate', 'id_number': NATIONAL[1]},
        ):
            with self.subTest(document_has_type='id_type' in document, has_number=bool(document['id_number'])):
                data = self.member_payload(document)['insurance_data']
                MemberDetail.objects.filter(pk=self.member.pk).update(insurance_data=data)
                self.assertTrue(self.admin.get(self.detail_url).data['insurance_id_needs_review'])
                blocked = self.admin.post(self.detail_url + 'processing/', premium_data(
                    None, status='insured', confirm_insured=True,
                ), format='json')
                self.assertEqual(blocked.status_code, 400)
                self.assertIn('證件待核對', blocked.data['msg'])
                saved = self.site.post(MEMBER_URL, self.member_payload(), format='json')
                self.assertEqual(saved.status_code, 200, saved.data)
                self.member.refresh_from_db()
                for field in ('id_type', 'id_number', 'id_version'):
                    self.assertEqual(self.member.insurance_data.get(field), data.get(field))

    def test_insured_legacy_document_is_readable_but_not_backfilled_or_replaced(self):
        data = self.member_payload({'id_number': NATIONAL[1]})['insurance_data']
        MemberDetail.objects.filter(pk=self.member.pk).update(insurance_data=data, insurance_processing_status='insured')
        detail = self.admin.get(self.detail_url).data
        self.assertTrue(detail['insurance_document']['locked'])
        self.assertFalse(detail['insurance_id_needs_review'])
        self.assertEqual(self.admin.post(self.correct_url, self.correction(), format='json').status_code, 409)
        replacement = self.site.post(MEMBER_URL, self.member_payload(document_data(OLD_RESIDENT)), format='json')
        self.assertEqual(replacement.status_code, 409)
        saved = self.site.post(MEMBER_URL, self.member_payload(), format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.member.refresh_from_db()
        self.assertNotIn('id_type', self.member.insurance_data)

    def test_valid_legacy_document_does_not_reopen_intake_or_extra_day_cutoff(self):
        lesson = self.add_lesson_at_cutoff()
        cutoff = lesson.date
        lesson.date -= timedelta(days=1)
        lesson.save(update_fields=['date'])
        Booking.objects.create(
            reservation=lesson.reservation, date=cutoff + timedelta(days=1),
            start_time=lesson.start_time, end_time=lesson.end_time,
        )
        self.member.insurance_data = self.member_payload({'id_number': NATIONAL[1]})['insurance_data']
        self.member.save(update_fields=['insurance_data'])
        detail = self.admin.get(self.detail_url).data
        self.assertFalse(detail['insurance_id_needs_review'])
        self.assertIn('加保截止', detail['insurance_cutoff_error'])
        blocked = self.admin.post(self.detail_url + 'processing/', premium_data(
            None, status='insured', confirm_insured=True,
        ), format='json')
        self.assertEqual(blocked.status_code, 400)
        self.assertIn('加保截止', blocked.data['msg'])
        reminder = self.admin.get(self.detail_url + 'reminder/?field=insurance')
        self.assertIn('加保截止', str(reminder.data))
        extra = self.admin.post(ADMIN_URL + 'extra-days/', {
            'order_id': self.member.reservation.group_id, 'date': cutoff.isoformat(), 'selected': True,
        }, format='json')
        self.assertEqual(extra.status_code, 400)
        self.assertIn('提前天數', extra.data['msg'])
        saved = self.site.post(MEMBER_URL, self.member_payload(), format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.member.refresh_from_db()
        self.assertNotIn('id_type', self.member.insurance_data)
        self.assertIsNone(self.member.insurance_completed_at)

    def test_legacy_stays_visible_and_cannot_be_confirmed_insured_or_charged(self):
        signed_at = timezone.now()
        MemberDetail.objects.filter(pk=self.member.pk).update(
            insurance_data={'id_number': LEGACY}, insurance_completed_at=signed_at, waiver_completed_at=signed_at,
        )
        detail = self.admin.get(self.detail_url)
        self.assertTrue(detail.data['insurance_id_needs_review'])
        self.assertEqual(detail.data['insurance_data']['id_number'], '••••••CY')
        copy = self.admin.get(self.detail_url + 'document-number/')
        self.assertEqual(copy.data['id_number'], LEGACY)
        self.assertEqual(copy['Cache-Control'], 'no-store')
        self.assertEqual(self.admin.get(ADMIN_URL + '?status=missing&page_size=100').data['data']['total'], 1)
        self.assertEqual(self.admin.get(ADMIN_URL + '?status=completed&page_size=100').data['data']['total'], 0)
        self.assertEqual(self.admin.post(self.detail_url + 'complete/', {'field': 'insurance'}, format='json').status_code, 409)
        result = self.admin.post(self.detail_url + 'processing/',
            premium_data(None, status='insured', confirm_insured=True), format='json')
        self.assertEqual(result.status_code, 400)
        self.assertIn('證件待核對', result.data['msg'])
        for enabled in (False, True):
            module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': 'QA'})
            ModuleSetting.objects.update_or_create(client=self.tenant, module=module, defaults={'settings': {
                'insurance_ledger_enabled': enabled, 'insurance_ledger_currency': 'JPY',
            }})
            result = self.admin.post(self.detail_url + 'processing/', premium_data('5'), format='json')
            self.assertEqual(result.status_code, 400)
            self.assertIn('證件待核對', result.data['msg'])
        self.assertFalse(InsuranceLedgerEntry.objects.exists())
        saved = self.site.post(MEMBER_URL, self.member_payload({'id_number': LEGACY}), format='json')
        self.assertEqual(saved.status_code, 200)
        self.assertFalse(saved.data['insurance_completed'])
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_data['id_number'], LEGACY)
        self.assertNotIn('id_type', self.member.insurance_data)

    def test_correction_is_scoped_to_assigned_role_campus_and_tenant(self):
        self.assertTrue(self.admin.get(self.detail_url).data['insurance_document']['can_correct'])
        self.assertNotIn('insurance_id_correct', usable_permissions(PERMISSIONS, 'assistant', True))
        self.assertEqual(self.admin.post(self.correct_url.replace('/snowland/', '/other/'),
            self.correction(), format='json').status_code, 403)
        other = Client.objects.create(name='QA Other', internal_code='other')
        other_member = MemberDetail.objects.create(reservation=Reservation.objects.create(
            group=ReservationGroup.objects.create(client=other)))
        outside = f'{ADMIN_URL}{other_member.pk}/'
        self.assertEqual(self.admin.post(outside + 'correct-document/', self.correction(), format='json').status_code, 404)
        self.assertEqual(self.admin.get(outside + 'document-number/').status_code, 404)
        group = self.member.reservation.group
        group.campus = self.other_campus
        group.save(update_fields=['campus'])
        self.assertEqual(self.admin.post(self.correct_url, self.correction(), format='json').status_code, 404)
        self.assertEqual(self.admin.get(self.detail_url + 'document-number/').status_code, 404)
        group.campus = self.campus
        group.save(update_fields=['campus'])

        for role, permissions in (('insurance', None), ('hq_admin', None), ('assistant', PERMISSIONS)):
            self.profile.role, self.profile.admin_permissions = role, permissions
            self.profile.save(update_fields=['role', 'admin_permissions'])
            self.assertFalse(self.admin.get(self.detail_url).data['insurance_document']['can_correct'])
            self.assertEqual(self.admin.post(self.correct_url, self.correction(), format='json').status_code, 403)
        platform = authenticated(User.objects.create_superuser('qa-identity-platform'))
        self.assertEqual(platform.post(self.correct_url, self.correction(), format='json').status_code, 403)
        self.assertFalse(InsuranceIdentityCorrection.objects.exists())

    def test_correction_masks_audit_preserves_signatures_and_rejects_stale_editors(self):
        signed_at = timezone.now()
        MemberDetail.objects.filter(pk=self.member.pk).update(
            insurance_data={'id_number': LEGACY, 'guardian_id_number': 'QA GUARDIAN'},
            insurance_processing_status='processing', insurance_completed_at=signed_at,
            waiver_completed_at=signed_at, waiver_signature='QA 簽署',
        )
        signature = MemberWaiverSignature.objects.create(member=self.member, signer=self.owner, signer_name='QA 簽署',
            signer_role='self', signed_at=signed_at, document_version='QA-v1', document_snapshot='QA 文件',
            media_consent='decline', strokes=[[[0, 0], [10, 10]]])
        for extra in ({'reason': '  '}, {'expected_version': 8}, {'expected_version': False}, {'guardian_id_number': 'QA-CHANGE'}):
            self.assertIn(self.admin.post(self.correct_url, self.correction(**extra), format='json').status_code, (400, 409))
        result = self.admin.post(self.correct_url, self.correction(OLD_RESIDENT,
            id_number=f' {OLD_RESIDENT[1].lower()} ', reason=f'QA 核對 {LEGACY} / {OLD_RESIDENT[1]}'), format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'checking')
        self.assertIsNone(self.member.insurance_completed_at)
        self.assertEqual(self.member.waiver_signature, 'QA 簽署')
        self.assertEqual(self.member.waiver_completed_at, signed_at)
        self.assertEqual(self.member.online_waiver_signatures.get(), signature)
        self.assertEqual(self.member.insurance_data['guardian_id_number'], 'QA GUARDIAN')
        correction = InsuranceIdentityCorrection.objects.get(member=self.member)
        self.assertEqual(correction.actor, self.staff)
        self.assertIsNotNone(correction.created_at)
        self.assertEqual(correction.changes['id_number'], {'before': '••••••CY', 'after': '••••••74'})
        self.assertEqual(correction.changes['id_type']['after'], 'resident_certificate')
        self.assertNotIn(LEGACY, correction.reason)
        self.assertNotIn(OLD_RESIDENT[1], correction.reason)
        self.assertEqual(self.admin.post(self.correct_url, self.correction(NEW_RESIDENT), format='json').status_code, 409)
        self.assertEqual(self.admin.post(self.detail_url + 'processing/',
            premium_data(None, status='insured', confirm_insured=True), format='json').status_code, 409)
        for version_data in ({}, {'insurance_id_version': 0}):
            response = self.site.post(MEMBER_URL, self.member_payload(document_data(NEW_RESIDENT), **version_data), format='json')
            self.assertEqual(response.status_code, 409)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_data['id_number'], OLD_RESIDENT[1])
        self.assertEqual(self.member.insurance_identity_corrections.count(), 1)
        self.assertEqual(self.admin.post(self.detail_url + 'complete/', {'field': 'insurance'}, format='json').status_code, 200)

    def test_insured_and_accounting_history_are_preserved_and_lock_correction(self):
        MemberDetail.objects.filter(pk=self.member.pk).update(
            insurance_data={'id_number': LEGACY}, insurance_processing_status='insured', waiver_signature='QA 簽署',
        )
        self.assertTrue(self.admin.get(self.detail_url).data['insurance_document']['locked'])
        self.assertEqual(self.admin.post(self.correct_url, self.correction(), format='json').status_code, 409)
        self.assertEqual(self.site.post(MEMBER_URL, self.member_payload(document_data(NATIONAL)), format='json').status_code, 409)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'insured')
        self.assertEqual(self.member.waiver_signature, 'QA 簽署')
        MemberDetail.objects.filter(pk=self.member.pk).update(insurance_processing_status='checking', insurance_premium_amount=3)
        self.assertEqual(self.admin.post(self.correct_url, self.correction(), format='json').status_code, 409)

        account = InsurancePrepaidAccount.objects.create(client=self.tenant, currency='JPY', balance=0)
        append_entry(account, InsuranceLedgerEntry.Kind.OPENING, 10, self.staff)
        append_entry(account, InsuranceLedgerEntry.Kind.DEDUCTION, 3, self.staff, key=uuid4(), member=self.member)
        MemberDetail.objects.filter(pk=self.member.pk).update(insurance_premium_amount=None)
        self.assertEqual(self.admin.post(self.correct_url, self.correction(), format='json').status_code, 409)
        self.assertEqual(self.site.post(MEMBER_URL, self.member_payload(document_data(NATIONAL)), format='json').status_code, 409)
        account.refresh_from_db()
        self.assertEqual(account.balance, 7)
        self.assertEqual(account.entries.count(), 2)
        self.assertFalse(InsuranceIdentityCorrection.objects.exists())

    def test_other_tenant_keeps_its_existing_form_rules(self):
        other = Client.objects.create(name='QA Other', internal_code='other')
        self.member.reservation.group.client = other
        self.member.reservation.group.save(update_fields=['client'])
        response = self.site.post(MEMBER_URL.replace('/snowland/', '/other/'),
            self.member_payload({'id_number': LEGACY}), format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['insurance_completed'])
        form = self.site.get(MEMBER_URL.replace('/snowland/', '/other/')).data['pre_course_forms'][0]
        self.assertNotIn('insurance_document', form)
        self.assertEqual(form['insurance_data']['id_number'], LEGACY)


class InsuranceIdentityRaceTests(InsuranceIdentityFixtures, TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_member_save_and_staff_correction_cannot_both_win_the_same_version(self):
        ready = Barrier(2, timeout=10)
        submissions = (
            (self.correct_url, self.staff, self.correction(NATIONAL)),
            (MEMBER_URL, self.owner, self.member_payload(document_data(NEW_RESIDENT), insurance_id_version=0)),
        )

        def submit(call):
            url, user, payload = call
            try:
                ready.wait()
                return authenticated(user).post(url, payload, format='json').status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            staff, member = pool.map(submit, submissions)
        self.assertEqual(sorted((staff, member)), [200, 409])
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_data['id_version'], 1)
        self.assertEqual(self.member.insurance_data['id_number'], NATIONAL[1] if staff == 200 else NEW_RESIDENT[1])
        self.assertEqual(self.member.insurance_identity_corrections.count(), int(staff == 200))
