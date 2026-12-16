"""Three writes that used to overwrite newer data (PR #185 last review round). Synthetic data only."""
from datetime import datetime, timedelta

from django.db.models import FileField
from django.urls import reverse
from django.utils import timezone

from API import tests_insurance_order_once as base
from booking import insurance_order_sync
from booking.models import CourseEvaluation, MemberDetail


class EvaluationLinkRaceTests(base.OrderInsuranceFixtures):
    """Two managers open the same legacy evaluation link page and save one after the other."""

    def setUp(self):
        super().setUp()
        self.course_a = self.course(0, status='confirmed')
        self.target = self.place(self.course_a)
        self.first = self.learner('QA 第一位')
        self.second = self.learner('QA 第二位')
        self.evaluation = CourseEvaluation.objects.create(booking=self.course_a.bookings.get(), member=self.target)
        self.url = f'/api/admin/snowland/evaluations/{self.evaluation.pk}/learner-profile/'

    def open_page(self):
        response = self.api.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['link_version']

    def save(self, profile, version):
        return self.api.patch(self.url, {'profile_id': profile.pk, 'verified': True, 'link_version': version},
                              format='json')

    def test_second_manager_with_a_page_opened_before_the_first_bind_gets_a_conflict(self):
        version_a = self.open_page()
        version_b = self.open_page()
        self.assertEqual(self.save(self.first, version_a).status_code, 200)

        response = self.save(self.second, version_b)

        self.assertEqual(response.status_code, 409, response.data)
        self.target.refresh_from_db()
        self.assertEqual(self.target.learner_id, self.first.pk)
        reloaded = self.open_page()
        self.assertNotEqual(reloaded, version_b)
        self.assertEqual(self.save(self.second, reloaded).status_code, 200)

    def test_version_changes_with_the_current_binding(self):
        before = self.open_page()
        MemberDetail.objects.filter(pk=self.target.pk).update(learner=self.first)
        self.assertNotEqual(self.open_page(), before)


class DjangoAdminStaleFormTests(base.OrderInsuranceFixtures):
    """A change page opened before a binding or waiver update must not write the old values back."""

    def setUp(self):
        super().setUp()
        self.target = self.place(self.course(0), self.learner('QA 原綁定'))
        MemberDetail.objects.filter(pk=self.target.pk).update(age_range='25-35y')
        self.client.force_login(self.superuser)
        self.url = reverse('admin:booking_memberdetail_change', args=[self.target.pk])

    def open_form(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        form = response.context['adminform'].form
        data = {}
        for name in form.fields:
            value = form[name].value()
            if value is None or value is False or isinstance(form.fields[name], FileField):
                continue
            if isinstance(value, datetime):
                local = timezone.localtime(value)
                data[f'{name}_0'], data[f'{name}_1'] = local.date().isoformat(), local.time().isoformat()
            else:
                data[name] = 'on' if value is True else value
        return data

    def stored(self):
        self.target.refresh_from_db()
        return (self.target.learner_id, self.target.waiver_signature, self.target.waiver_document_version,
                self.target.waiver_completed_at, self.target.age_range)

    def test_binding_changed_after_the_page_opened_is_kept(self):
        draft = self.open_form()
        newer = self.learner('QA 新綁定')
        MemberDetail.objects.filter(pk=self.target.pk).update(learner=newer)
        before = self.stored()

        response = self.client.post(self.url, {**draft, 'age_range': '36-45y'})

        self.assertEqual(response.status_code, 200, '舊表單應被退回而不是存檔')
        self.assertEqual(self.stored(), before)

    def test_waiver_signed_after_the_page_opened_is_kept(self):
        draft = self.open_form()
        MemberDetail.objects.filter(pk=self.target.pk).update(
            waiver_signature='QA 簽名', waiver_document_version='QA-v2', waiver_completed_at=timezone.now(),
        )
        before = self.stored()

        response = self.client.post(self.url, {**draft, 'age_range': '36-45y'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stored(), before)

    def test_a_fresh_page_still_saves(self):
        response = self.client.post(self.url, {**self.open_form(), 'age_range': '36-45y'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored()[-1], '36-45y')

    def test_a_post_without_the_loaded_version_is_rejected(self):
        draft = self.open_form()
        draft.pop('loaded_state_version', None)
        response = self.client.post(self.url, {**draft, 'age_range': '36-45y'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stored()[-1], '25-35y')


class SyncReviewedSeenMarkersTests(base.OrderInsuranceFixtures):
    """The officer closes only the conflict markers shown when they decided; later ones stay queued."""

    def setUp(self):
        super().setUp()
        self.source_a = self.place(self.course(0))
        self.source_b = self.place(self.course(1))
        self.target = self.place(self.course(2))
        self.url = f'{base.ADMIN_URL}{self.target.pk}/sync-reviewed/'

    def mark(self, source, reason='conflict'):
        insurance_order_sync._set_pending(MemberDetail.objects.get(pk=self.target.pk), source.pk, reason)

    def listed(self):
        return {row['id']: row for row in self.rows(status='all')['list']}[self.target.pk]['insurance_sync_pending']

    def markers(self):
        self.target.refresh_from_db()
        return set(self.target.pre_course_answers.get(insurance_order_sync.PENDING_KEY, {}))

    def test_a_marker_raised_after_the_officer_loaded_the_list_stays(self):
        self.mark(self.source_a)
        seen = self.listed()['seen']
        self.mark(self.source_b, 'locked')

        response = self.api.post(self.url, {'seen': seen}, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.markers(), {str(self.source_b.pk)})
        self.assertTrue(response.data['data']['has_new_markers'])

    def test_a_marker_raised_again_for_the_same_source_stays(self):
        self.mark(self.source_a)
        seen = self.listed()['seen']
        marker = dict(MemberDetail.objects.get(pk=self.target.pk).pre_course_answers[insurance_order_sync.PENDING_KEY])
        marker[str(self.source_a.pk)] = {'reason': 'conflict', 'at': (timezone.now() + timedelta(seconds=5)).isoformat()}
        MemberDetail.objects.filter(pk=self.target.pk).update(
            pre_course_answers={insurance_order_sync.PENDING_KEY: marker})

        self.api.post(self.url, {'seen': seen}, format='json')

        self.assertEqual(self.markers(), {str(self.source_a.pk)})

    def test_all_seen_markers_close_and_no_new_flag(self):
        self.mark(self.source_a)
        self.mark(self.source_b, 'locked')
        response = self.api.post(self.url, {'seen': self.listed()['seen']}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.markers(), set())
        self.assertFalse(response.data['data']['has_new_markers'])

    def test_a_request_without_the_seen_list_closes_nothing(self):
        self.mark(self.source_a)
        for payload in ({}, {'seen': []}, {'seen': 'all'}):
            with self.subTest(payload=payload):
                response = self.api.post(self.url, payload, format='json')
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(self.markers(), {str(self.source_a.pk)})


class StaleReviewAfterSourceChangesTests(base.OrderInsuranceFixtures):
    """A conflict that changed after the officer opened the to-do item is a different conflict."""

    def test_source_phone_changed_again_keeps_the_marker_for_a_page_opened_before(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        target = self.place(self.course(1), learner, insurance_data={**base.FORM, 'phone': '0911111111'},
                            insurance_completed_at=timezone.now(), waiver_signature='QA 簽名',
                            waiver_completed_at=timezone.now(), waiver_document_version='QA')
        self.save_form(source)
        url = f'{base.ADMIN_URL}{target.pk}/sync-reviewed/'
        seen = {row['id']: row for row in self.rows()['list']}[target.pk]['insurance_sync_pending']['seen']

        self.save_form(source, data={'phone': '0922222222'})  # still different from the target
        response = self.api.post(url, {'seen': seen}, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['data']['has_new_markers'])
        target.refresh_from_db()
        self.assertIn(insurance_order_sync.PENDING_KEY, target.pre_course_answers)


class DjangoAdminMediaConsentAndSnapshotTests(DjangoAdminStaleFormTests):
    """Reuses the stale-form fixtures; the inherited tests run again, which is harmless."""

    def test_media_consent_and_snapshot_updated_after_the_page_opened_are_kept(self):
        draft = self.open_form()
        MemberDetail.objects.filter(pk=self.target.pk).update(
            media_consent='agree', waiver_document_snapshot='QA 新聲明書內容')
        response = self.client.post(self.url, {**draft, 'age_range': '36-45y'})
        self.assertEqual(response.status_code, 200)
        self.target.refresh_from_db()
        self.assertEqual((self.target.media_consent, self.target.waiver_document_snapshot, self.target.age_range),
                         ('agree', 'QA 新聲明書內容', '25-35y'))


class ExtraDayCancelledAndCountTests(base.OrderInsuranceFixtures):
    def setUp(self):
        super().setUp()
        self.live_a = self.place(self.course(0, 2))
        self.live_b = self.place(self.course(0, 2))
        self.cancelled = self.place(self.course(0, status='cancelled'))
        self.gap = str(self.day(1))
        response = self.api.post(f'{base.ADMIN_URL}extra-days/', {
            'order_id': self.group.pk, 'date': self.gap, 'selected': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def test_a_cancelled_course_group_member_is_not_on_the_extra_day_list_or_csv(self):
        listed = {row['id'] for row in self.rows(course_date=self.gap)['list']}
        self.assertEqual(listed, {self.live_a.pk, self.live_b.pk})
        export = self.api.get(base.ADMIN_URL, {'status': 'all', 'export': 'csv', 'course_date': self.gap})
        table = list(base.csv.reader(base.StringIO(export.content.decode('utf-8-sig'))))
        self.assertEqual(len(table), 3)

    def test_calendar_count_matches_the_extra_day_list(self):
        data = self.rows(course_date=self.gap)
        self.assertEqual(data['calendar'].get(self.gap, {}).get('total', 0), data['total'])
