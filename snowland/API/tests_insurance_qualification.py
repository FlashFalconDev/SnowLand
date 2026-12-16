import csv
from datetime import date, time, timedelta
from io import StringIO

from django.test import SimpleTestCase, TestCase

from API.tests_insurance_identity import ADMIN_URL, MEMBER_URL, NATIONAL, InsuranceIdentityFixtures, document_data
from API.tests_insurance_ledger import premium_data
from Client.models import Client, SiteContent
from booking.insurance_cutoff import insurance_cutoff_date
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
                self.assertEqual(evaluate_insurance_eligibility({
                    **document_data(NATIONAL), 'birth_date': birth,
                }, lesson, 'pending')['reason'], expected)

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

    def test_csv_and_console_default_skip_both_exclusions_but_keep_reviews_and_history(self):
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

        visible = {'QA eligible': '符合', 'QA review': '待核對', 'QA historical': '資格需人工核對（已有投保紀錄）'}
        excluded = {'QA underage': '不投保：未滿 15 歲', 'QA nonresident': '不投保：非台灣居民', 'QA manual': '不投保：人工標記'}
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
