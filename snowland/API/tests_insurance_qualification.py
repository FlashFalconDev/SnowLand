import csv
from datetime import date, time, timedelta
from io import StringIO

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from API.tests_insurance_identity import ADMIN_URL, MEMBER_URL, NATIONAL, NEW_RESIDENT, InsuranceIdentityFixtures, document_data
from API.tests_insurance_ledger import premium_data
from Client.models import Client, SiteContent
from booking.insurance_cutoff import INSURANCE_INTAKE_STARTED, insurance_cutoff_date
from booking.insurance_eligibility import evaluate_insurance_eligibility
from booking.insurance_ledger import append_entry
from booking.models import Booking, InsuranceLedgerEntry, InsurancePrepaidAccount, MemberDetail


class InsuranceQualificationTests(SimpleTestCase):
    def test_fifteenth_birthday_and_leap_day_considered_on_the_lesson_date(self):
        for birth, lesson, expected in (
            ('2011-12-08', date(2026, 12, 7), 'under_15'),
            ('2011-12-08', date(2026, 12, 8), 'eligible'),
            ('2012-02-29', date(2027, 2, 28), 'under_15'),
            ('2012-02-29', date(2027, 3, 1), 'eligible'),
        ):
            with self.subTest(birth=birth, lesson=lesson):
                data = {**document_data(NATIONAL), 'birth_date': birth}
                self.assertEqual(evaluate_insurance_eligibility(data, lesson, 'pending', cutoff=lesson)['reason'], expected)
                self.assertEqual(evaluate_insurance_eligibility(
                    data, lesson, 'pending', cutoff=lesson - timedelta(days=1),
                )['reason'], 'eligible')

    def test_missing_inputs_need_review_and_a_known_exclusion_still_applies(self):
        lesson = date(2026, 12, 7)
        birth = {'birth_date': '1990-01-01'}
        document = document_data(NATIONAL)
        for data, day, reason in (
            (document, lesson, 'missing_birth_date'),
            ({**birth, **document}, None, 'missing_lesson_date'),
            (birth, lesson, 'residency_unknown'),
            ({**birth, 'insurance_residency': 'resident'}, lesson, 'residency_unknown'),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(evaluate_insurance_eligibility(data, day, 'checking'), {
                    'status': 'review', 'reason': reason, 'label': '待核對',
                })
        self.assertEqual(evaluate_insurance_eligibility({**birth, **document, 'insurance_residency': 'resident'},
                                                       lesson, 'checking')['status'], 'eligible')
        self.assertEqual(evaluate_insurance_eligibility({'insurance_residency': 'non_resident'},
                                                       None, 'pending')['reason'], 'non_resident')


class InsuranceQualificationApiTests(InsuranceIdentityFixtures, TestCase):
    def lesson(self, offset=7, **fields):
        return Booking.objects.create(reservation=self.member.reservation,
                                      date=insurance_cutoff_date(self.tenant) + timedelta(days=offset),
                                      start_time=time(9), end_time=time(12), **fields)

    def save(self, fields, **request_fields):
        return self.site.post(MEMBER_URL, self.member_payload(fields, **request_fields), format='json')

    def form(self):
        return self.site.get(MEMBER_URL).json()['pre_course_forms'][0]

    def test_only_future_minors_still_inside_intake_appear_in_the_list_and_export(self):
        for name, offset in (('QA Past Minor', -5), ('QA At Cutoff Minor', 0), ('QA Open Minor', 7)):
            reservation = self.member.reservation.group.reservations.create()
            day = insurance_cutoff_date(self.tenant) + timedelta(days=offset)
            Booking.objects.create(reservation=reservation, date=day, start_time=time(9), end_time=time(12))
            MemberDetail.objects.create(
                reservation=reservation, insurance_completed_at=timezone.now(),
                insurance_data={'full_name': name, 'birth_date': day.replace(year=day.year - 14, day=1).isoformat(),
                                **document_data(NATIONAL)},
            )

        records = self.admin.get(ADMIN_URL, {'page_size': 100}).data['data']['list']
        self.assertEqual([row['member_name'] for row in records if row['member_name'].endswith('Minor')],
                         ['QA Open Minor'])
        result = self.admin.get(ADMIN_URL, {'export': 'csv'})
        export = list(csv.reader(StringIO(result.content.decode('utf-8-sig'))))
        self.assertEqual([(row[0], row[5]) for row in export[1:] if row[0].endswith('Minor')],
                         [('QA Open Minor', '符合')])

    def test_minor_with_old_intake_trace_is_not_reminded_after_course_or_cutoff(self):
        self.owner.email = 'qa-owner@example.test'
        self.owner.save(update_fields=['email'])
        self.member.pre_course_answers = {INSURANCE_INTAKE_STARTED: True}
        self.member.insurance_data = {'full_name': 'QA Minor', 'birth_date': '2020-01-01'}
        self.member.save(update_fields=['pre_course_answers', 'insurance_data'])
        past = self.lesson(-5)
        self.lesson()
        url = self.detail_url + 'reminder/'
        self.assertEqual(self.admin.get(url, {'field': 'insurance'}).status_code, 409)
        self.assertEqual(self.admin.get(url, {'field': 'waiver'}).status_code, 200)
        self.assertTrue(self.form()['insurance_cutoff_error'])
        past.date = insurance_cutoff_date(self.tenant)
        past.save(update_fields=['date'])
        self.assertEqual(self.admin.get(url, {'field': 'insurance'}).status_code, 409)
        past.is_deleted = True
        past.save(update_fields=['is_deleted'])
        preview = self.admin.get(url, {'field': 'insurance'})
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['data']['recipient_email'], 'qa-owner@example.test')
        self.assertFalse(self.form()['insurance_completed'])

    def test_a_minor_with_a_resident_certificate_can_complete_the_normal_form(self):
        day = self.lesson().date
        fields = {
            'birth_date': day.replace(year=day.year - 14, day=1).isoformat(),
            'waiver_signer_role': 'guardian', 'guardian_name': 'QA guardian',
            'guardian_relationship': 'QA parent', 'guardian_id_number': NATIONAL[1],
        }
        partial = self.save(fields)
        self.assertEqual(partial.status_code, 200, partial.data)
        self.assertFalse(partial.data['insurance_completed'])
        saved = self.save({**fields, **document_data(NEW_RESIDENT), 'insurance_residency': 'resident'})
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data['insurance_eligibility']['reason'], 'eligible')
        self.assertTrue(saved.data['insurance_completed'])
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'pending')

    def test_a_minor_nonresident_can_save_pre_course_data_without_insurance(self):
        day = self.lesson().date
        result = self.save({
            'birth_date': day.replace(year=day.year - 14, day=1).isoformat(),
            'insurance_residency': 'non_resident', 'emergency_contact': 'QA contact', 'emergency_phone': 'QA phone',
            'waiver_signer_role': 'guardian', 'guardian_name': 'QA guardian', 'guardian_relationship': 'QA parent',
        })
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['insurance_eligibility']['reason'], 'non_resident')
        self.assertEqual(self.form()['insurance_data']['insurance_residency'], 'non_resident')
        self.member.refresh_from_db()
        self.assertIsNone(self.member.insurance_completed_at)

    def test_reference_date_uses_earliest_live_lesson_including_past_days(self):
        early = self.lesson(-3)
        later = self.lesson()
        self.lesson(-6, is_deleted=True)
        birth = later.date.replace(year=later.date.year - 15).isoformat()
        self.assertEqual(self.save({'birth_date': birth}).status_code, 200)
        form = self.form()
        self.assertEqual(form['insurance_eligibility_reference_date'], early.date.isoformat())
        self.assertEqual(form['insurance_eligibility']['reason'], 'under_15')
        early.is_deleted = True
        early.save(update_fields=['is_deleted'])
        self.assertEqual(self.form()['insurance_eligibility']['reason'], 'residency_unknown')

    def test_residency_save_clears_unlocked_document_and_preserves_the_key_for_old_callers(self):
        self.lesson()
        self.assertEqual(self.save(document_data(NATIONAL)).status_code, 200)
        self.assertEqual(self.form()['insurance_eligibility']['status'], 'eligible')
        for bad in ({'insurance_residency': 'unknown'}, {'insurance_residency': None},
                    {'id_type': 'non_resident', 'insurance_residency': 'non_resident'}):
            self.assertEqual(self.save(bad).status_code, 400)
        submitted = self.save({'insurance_residency': 'non_resident'}, insurance_id_version=1)
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(submitted.data['insurance_eligibility']['reason'], 'non_resident')
        self.member.refresh_from_db()
        self.assertNotIn('id_type', self.member.insurance_data)
        self.assertNotIn('id_number', self.member.insurance_data)
        self.assertEqual(self.member.insurance_data['id_version'], 2)
        self.assertEqual(self.save(document_data(NATIONAL), insurance_id_version=1).status_code, 409)
        self.assertEqual(self.save(document_data(NATIONAL)).status_code, 200)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_data['insurance_residency'], 'non_resident')
        self.assertNotIn('id_number', self.member.insurance_data)
        restored = self.save({**document_data(NATIONAL), 'insurance_residency': 'resident'}, insurance_id_version=2)
        self.assertEqual(restored.status_code, 200, restored.data)
        self.assertEqual(restored.data['insurance_eligibility']['status'], 'eligible')

    def test_non_resident_change_preserves_documents_for_insured_processing_and_deduction_history(self):
        self.lesson()
        account = InsurancePrepaidAccount.objects.create(client=self.tenant, currency='TWD', balance=100)
        for state, premium in (('insured', None), ('processing', None), ('pending', '25.00'), ('checking', None)):
            with self.subTest(state=state, premium=premium):
                if state == 'checking':
                    append_entry(account, InsuranceLedgerEntry.Kind.DEDUCTION, 10, self.staff, member=self.member)
                MemberDetail.objects.filter(pk=self.member.pk).update(
                    insurance_data={**document_data(NATIONAL), 'id_version': 3},
                    insurance_processing_status=state, insurance_premium_amount=premium,
                )
                result = self.save({'insurance_residency': 'non_resident'}, insurance_id_version=3)
                self.assertEqual(result.status_code, 200, result.data)
                self.assertEqual(result.data['insurance_eligibility']['reason'], 'needs_manual_review')
                self.member.refresh_from_db()
                self.assertEqual(self.member.insurance_data['id_number'], NATIONAL[1])
                self.assertEqual(self.member.insurance_data['id_type'], NATIONAL[0])
                self.assertEqual(self.member.insurance_data['id_version'], 3)
                self.assertEqual(self.member.insurance_processing_status, state)

    def test_exempt_form_requires_basic_details_and_can_sign_without_insurance_questions(self):
        self.lesson()
        questions = [
            {'key': key, 'title': f'QA {key}', 'kind': 'text', 'required': True, 'section': section, 'options': []}
            for key, section in (('insurance-required', 'insurance'), ('waiver-required', 'waiver'))
        ]
        SiteContent.objects.create(client=self.tenant, content_type='page', location_key='membership.waiver',
                                   title='QA 課前文件', body='QA 內文', status='active',
                                   metadata={'version': 'QA-W1', 'questions': questions})
        fields = {'insurance_residency': 'non_resident', 'emergency_contact': 'QA 聯絡人', 'emergency_phone': 'QA 聯絡電話'}
        payload = {
            'waiver_agreed': True, 'waiver_signature': 'QA 學員', 'media_consent': 'decline',
            'waiver_document_version': 'QA-W1', 'waiver_signature_ink': [[[20, 30], [70, 60], [120, 25]]],
            'experience_assessment': {'kind': 'new', 'recent': 'no', 'finished': True},
        }
        missing = self.save(fields, **payload, question_answers={})
        self.assertEqual(missing.status_code, 400, missing.data)
        signed = self.save(fields, **payload, question_answers={'waiver-required': 'QA 回答'})
        self.assertEqual(signed.status_code, 200, signed.data)
        self.assertTrue(signed.data['insurance_completed'])
        self.assertTrue(signed.data['waiver_completed'])
        self.assertTrue(self.form()['insurance_completed'])
        self.assertTrue(self.form()['waiver_completed'])
        self.assertEqual(self.member.online_waiver_signatures.count(), 1)
        self.member.refresh_from_db()
        self.assertIsNone(self.member.insurance_completed_at)
        incomplete = self.save({**fields, 'emergency_phone': ''}, **payload, question_answers={'waiver-required': 'QA 回答'})
        self.assertEqual(incomplete.status_code, 200, incomplete.data)
        self.assertFalse(self.form()['insurance_completed'])

    def test_csv_and_console_exclude_nonresidents_and_manual_blocks_but_keep_minors_and_reviews(self):
        lesson = self.lesson()
        minor = lesson.date.replace(year=lesson.date.year - 14).isoformat()
        for name, data, processing in (
            ('QA eligible', document_data(NATIONAL), 'pending'),
            ('QA underage', {'birth_date': minor}, 'pending'),
            ('QA nonresident', {'insurance_residency': 'non_resident'}, 'pending'),
            ('QA manual', {}, 'ineligible'),
            ('QA review', {}, 'checking'),
            ('QA historical', {'birth_date': minor}, 'insured'),
        ):
            MemberDetail.objects.create(reservation=self.member.reservation, insurance_processing_status=processing,
                                        insurance_data={'full_name': name, 'birth_date': '1990-01-01', **data})

        def rows(include):
            response = self.admin.get(ADMIN_URL, {'export': 'csv', 'include_ineligible': include})
            self.assertEqual(response.status_code, 200)
            result = list(csv.reader(StringIO(response.content.decode('utf-8-sig'))))
            self.assertEqual(result[0], ['學員', '訂單編號', '校區', '課程日期', '投保進度', '投保資格', '加保日'])
            return {item[0]: item[5] for item in result[1:] if item[0].startswith('QA ')}

        visible = {'QA eligible': '符合', 'QA underage': '待核對', 'QA review': '待核對', 'QA historical': '待核對'}
        excluded = {'QA nonresident': '不投保：非台灣居民', 'QA manual': '不投保：人工標記'}
        self.assertEqual(rows('0'), visible)
        self.assertEqual(rows('1'), {**visible, **excluded})
        filters = {'include_ineligible': '1', 'processing_status': 'ineligible', 'page_size': 100}
        records = self.admin.get(ADMIN_URL, filters).data['data']['list']
        self.assertEqual({row['member_name']: row['insurance_qualification']['label'] for row in records}, excluded)

    def test_admin_operations_and_reminders_obey_eligibility(self):
        self.lesson()
        self.owner.email = 'qa-owner@example.test'
        self.owner.save(update_fields=['email'])
        self.member.insurance_data = {**document_data(NATIONAL), 'birth_date': '1990-01-01',
                                      'insurance_residency': 'non_resident'}
        self.member.save(update_fields=['insurance_data'])
        for response in (
            self.admin.post(self.detail_url + 'complete/', {'field': 'insurance'}, format='json'),
            self.admin.get(self.detail_url + 'document-number/'),
            self.admin.post(self.detail_url + 'processing/', premium_data('120', status='checking'), format='json'),
            self.admin.get(self.detail_url + 'reminder/', {'field': 'insurance'}),
        ):
            self.assertIn(response.status_code, {400, 409}, response.data)
            self.assertIn('非台灣居民', str(response.data))
        self.assertEqual(self.admin.get(self.detail_url + 'reminder/', {'field': 'waiver'}).status_code, 200)
        self.member.refresh_from_db()
        self.assertIsNone(self.member.insurance_premium_amount)
        self.assertIsNone(self.member.insurance_completed_at)
        self.member.insurance_data = document_data(NATIONAL)
        self.member.save(update_fields=['insurance_data'])
        reviewed = self.admin.post(self.detail_url + 'processing/', premium_data(None, status='insured', confirm_insured=True), format='json')
        self.assertEqual(reviewed.status_code, 400, reviewed.data)
        self.assertIn('待核對', reviewed.data['msg'])

    def test_other_tenant_ignores_the_new_residency_field(self):
        self.member.reservation.group.client = Client.objects.create(name='QA Other', internal_code='qa-other')
        self.member.reservation.group.save(update_fields=['client'])
        self.lesson()
        url = MEMBER_URL.replace('/snowland/', '/qa-other/')
        data = self.member_payload({'insurance_residency': 'non_resident', 'id_number': 'QA LEGACY'})
        result = self.site.post(url, data, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertNotIn('insurance_eligibility', result.data)
        form = self.site.get(url).json()['pre_course_forms'][0]
        self.assertNotIn('insurance_eligibility', form)
        self.assertNotIn('insurance_residency', form['insurance_data'])
        self.assertEqual(form['insurance_data']['id_number'], 'QA LEGACY')
