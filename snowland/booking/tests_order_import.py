from zoneinfo import ZoneInfo
import csv
import hashlib
import io
import json
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from datetime import date, datetime, time, timedelta
from urllib.parse import parse_qs, urlsplit
from itertools import repeat
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, close_old_connections, connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.utils.datetime import to_excel
from rest_framework.test import APIClient

from Client.models import Client, ClientMemberProfile, ModuleInfo, ModuleSetting
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CoursePricing, CourseSession, CourseTemplate, CourseType
from Resorts.models import Campus, PaymentAccount, ResortFee, Resorts
from booking.amendment_workflow import available_refund
from booking.capacity import Slot, occupied_count
from booking.currency import received_settlement_summary
from booking.models import (
    Booking, BookingClosure, NotificationDelivery, NotificationTemplate, OrderAmendment, OrderAmendmentEvent, OrderImportBatch, OrderLoyalty,
    OrderRevision, Payment, PaymentRecipientIdentityVersion, Reservation, ReservationGroup, StaffBookingLink,
)
from booking import order_archive
from booking.order_import.parser import (
    ACTUAL, ADDON_FEE, ADDON_ID, ATTACH, COACH_FEE, CUSTOMER_COACH, EXPECTED, GENERAL, HEADERS, LEGACY_HEADERS, MAIN_BOOKING, MAIN_NUMBER, MAX_BYTES,
    MAX_ROWS, NUMBER_TYPE, PHOTO, PHOTO_DAY, PHOTO_HEADERS, PHOTO_MODE, PHOTO_PEOPLE, PHOTO_TEMPLATE, SHEET_NAME,
    SOURCE_NUMBER, STANDALONE, SYSTEM_NUMBER, parse_xlsx,
)
from booking.order_import.service import batch_cipher, json_bytes
from booking.order_import.staging import create_order, preview_general, review_batch
from booking.order_import.template import TEMPLATE_PATH, build_template
from booking.order_import.validation import (
    ABILITY, BANK_LAST_FIVE, CAMPUS, COACH, DAY, DISCOUNT, DISCOUNT_NOTE, EMAIL, END, EQUIPMENT, FEE, FLAG, KEY,
    LANGUAGE, LESSON_NOTE, MARKETING, METHOD, NAME, NAMES, NOTE, ORIGINAL, PAID, PEOPLE, PHONE, POSTED, RECEIVED,
    RESORT, START, TEMPLATE,
)
from booking.participant_invitations import issue_invitation
from booking.schedule_publication import TAIPEI, visible_assignments
from booking.scheduler import assign_coachs
from booking.staff_link_holds import create_holds


def xlsx(rows, *, header=HEADERS):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET_NAME
    sheet.append(header)
    sheet.append(['按範本跳過第 2 列'])
    for row in rows:
        sheet.append([row.get(column) for column in header] if isinstance(row, dict) else row)
    binary = io.BytesIO()
    workbook.save(binary)
    return binary.getvalue()


from booking.tests_pricing_modes import add_pool_coaches


class ImportFixtures:
    url = '/api/admin/snowland/order-import/'

    def setUp(self):
        self.tenant = Client.objects.create(name='測試學校', internal_code='snowland')
        self.resort = Resorts.objects.create(client=self.tenant, name='snow', display_name='測試雪場', auto_scheduling_enabled=False)
        self.campus = Campus.objects.create(client=self.tenant, name='測試校區', code='jp')
        self.campus.resorts.add(self.resort)
        category = CourseCategory.objects.create(client=self.tenant, name='單板')
        self.kind = CourseType.objects.create(category=category, name='私人課')
        self.template = CourseTemplate.objects.create(course_type=self.kind, name='上午', duration_hours=3, max_capacity=6)
        self.template.resorts.add(self.resort)
        self.session = CourseSession.objects.create(template=self.template, start_time=time(9), end_time=time(12))
        price = CoursePricing.objects.create(
            resort=self.resort, base_price_off_peak=1000, peak_season_surcharge=0, additional_person_fee=0,
            max_capacity=3,
        )
        price.templates.add(self.template)
        self.default_pool = add_pool_coaches(self.tenant, self.resort, self.kind)
        self.day = date.today() + timedelta(days=15)
        self.actor, self.hq = self.client_for('import-hq', 'hq_admin')

    def client_for(self, username, role, *, tenant=None, grants=None, all_campuses=None):
        user = User.objects.create_user(username)
        membership = TenantStaffMembership.objects.create(
            user=user, client=tenant or self.tenant, is_manager=True, role=role,
            all_campuses=(role == 'hq_admin') if all_campuses is None else all_campuses, admin_permissions=grants,
        )
        if tenant is None:
            membership.campuses.add(self.campus)
        api = APIClient()
        api.force_authenticate(user)
        return user, api

    def row(self, **changes):
        return {
            KEY: '0001', NAME: '買家姓名', PHONE: '0912-345-678', EMAIL: 'import@example.com',
            CAMPUS: 'jp', RESORT: 'snow', TEMPLATE: '單板／私人課／上午', DAY: self.day,
            START: time(9), END: time(12), PEOPLE: 2, ABILITY: '等級 0:1、等級 1：1',
            NAMES: '學員一、學員二', FEE: 1000, PAID: '已付款', METHOD: '匯款', NOTE: '行政備註',
            **changes,
        }

    def preview_response(self, content, filename='orders.xlsx', *, api=None, url=None, import_type=GENERAL, **headers):
        return (api or self.hq).post((url or self.url) + 'preview/', {
            'file': SimpleUploadedFile(filename, content), **({'import_type': import_type} if import_type != GENERAL else {}),
        }, format='multipart', **headers)

    def preview(self, *rows, content=None, filename='orders.xlsx'):
        result = self.preview_response(content or xlsx(rows), filename)
        self.assertEqual(result.status_code, 200, result.data)
        return result.data['data']

    def commit_response(self, preview, *, api=None, url=None, campus_scope=None, **changes):
        return (api or self.hq).post((url or self.url) + 'commit/', {
            'batch_id': preview['batch_id'], 'confirm': True, **changes,
        }, format='json', **({'HTTP_X_CAMPUS_ID': str(campus_scope)} if campus_scope else {}))

    def review(self, preview, operation, row_number=None, **changes):
        response = self.hq.post(self.url + 'review/', {
            'batch_id': preview['batch_id'], 'operation': operation,
            **({'row_number': row_number} if row_number is not None else {}), **changes,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def commit(self, preview, **changes):
        if not preview['summary'].get('staging_version'):
            response = self.commit_response(preview, **changes)
            self.assertEqual(response.status_code, 200, response.data)
            return response.data['data']
        response = self.commit_response(preview)
        self.assertEqual(response.status_code, 200, response.data)
        result = response.data['data']
        completed = {row['row_number'] for row in result.get('commit_results', [])}
        for row in result['order_results']:
            if row['row_number'] in completed or not row['review_required'] or row['status'] == 'error':
                continue
            if row['status'] == 'full' and not changes.get('allow_overbook'):
                continue
            result = self.review(result, 'confirm', row['row_number'], **changes)
            issues = next(order['issues'] for order in result['order_results'] if order['row_number'] == row['row_number'])
            if any(item['code'] in ('member_changed_during_review', 'issues_changed_during_review') for item in issues):
                result = self.review(result, 'confirm', row['row_number'], **changes)
        return result

    def flags(self, **settings):
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '訂課'})
        row, _ = ModuleSetting.objects.update_or_create(client=self.tenant, module=module, defaults={'settings': settings})
        return row

    def photo_template(self):
        category = CourseCategory.objects.create(client=self.tenant, name='雪地攝影', service_type='photo')
        kind = CourseType.objects.create(category=category, name='家庭外拍')
        template = CourseTemplate.objects.create(course_type=kind, name='雪景紀念', duration_hours=3, max_capacity=4)
        template.resorts.add(self.resort)
        CourseSession.objects.create(template=template, start_time=time(9), end_time=time(12))
        return template

    def photo_row(self, template, **changes):
        return {
            PHOTO_MODE: STANDALONE, KEY: 'PHOTO-1', CAMPUS: 'jp', RESORT: 'snow', PHOTO_TEMPLATE: template.pk,
            PHOTO_DAY: self.day, START: time(9), END: time(12), PHOTO_PEOPLE: 2,
            NAME: '攝影聯絡人', EMAIL: 'photo-import@example.com', PHONE: '0900123456',
            EXPECTED: 1500, ACTUAL: 1500, PAID: '已付款', METHOD: '匯款', **changes,
        }

    def attachment_row(self, **changes):
        return {PHOTO_MODE: ATTACH, CAMPUS: 'jp', NUMBER_TYPE: SOURCE_NUMBER, MAIN_NUMBER: '0001',
                PHOTO_TEMPLATE: '雪景攝影加購', ADDON_ID: 'PHOTO-ADDON', **changes}

    def preview_photo(self, *rows, **headers):
        response = self.preview_response(xlsx(rows, header=PHOTO_HEADERS), import_type=PHOTO, **headers)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def coach(self, name='行政已排教練'):
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        coach = Coach.objects.create(client=self.tenant, name=name, languages=['zh'], availability_status='active')
        coach.campuses.add(self.campus)
        CoachResort.objects.create(coach=coach, resort=self.resort, assignment_score=1)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.kind, ability_levels=['level1'], price_level='Lv1')
        return coach

    def pool_coach(self, name='唯一教練'):
        # Qualified for the template, so one slot holds one order; automatic scheduling stays as configured.
        Coach.objects.filter(pk__in=[default.pk for default in self.default_pool]).delete()
        coach = Coach.objects.create(client=self.tenant, name=name, languages=['zh'], availability_status='active')
        coach.campuses.add(self.campus)
        CoachResort.objects.create(coach=coach, resort=self.resort, assignment_score=1)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.kind, ability_levels=['level1'], price_level='Lv1')
        return coach

    def occupy_coach(self, coach, day):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        existing = Reservation.objects.create(group=group, resort=self.resort, preferred_coach=coach,
                                              status='manually_assigned')
        return Booking.objects.create(reservation=existing, date=day, start_time=time(9), end_time=time(12),
                                      is_scheduled=True)

    def add_settled_amendment(self, group):
        revision = OrderRevision.objects.create(group=group, version=2, change_type='add')
        amendment = OrderAmendment.objects.create(
            group=group, revision=revision, request_key=uuid4(), previous_total=1000, new_total=1250,
            difference_amount=250, balance_amount=250, status='settled', settled_at=timezone.now(),
        )
        event = OrderAmendmentEvent.objects.create(
            amendment=amendment, request_key=uuid4(), action='record_topup', status='settled',
        )
        return amendment, event


class OrderImportTests(ImportFixtures, TestCase):
    def test_photo_template_is_scoped_and_rejects_wrong_upload_type(self):
        template = self.photo_template()
        foreign = Client.objects.create(name='其他學校', internal_code='other')
        foreign_category = CourseCategory.objects.create(client=foreign, name='外校攝影', service_type='photo')
        CourseTemplate.objects.create(course_type=CourseType.objects.create(category=foreign_category, name='外拍'),
                                      name='外校攝影', duration_hours=3)
        response = self.hq.get(self.url + 'template/', {'import_type': PHOTO})
        self.assertEqual(response.status_code, 200)
        self.assertIn('snowland-photo-import-template.xlsx', response['Content-Disposition'])
        content = b''.join(response.streaming_content)
        workbook = load_workbook(io.BytesIO(content))
        self.assertEqual(tuple(cell.value for cell in workbook[SHEET_NAME][1]), PHOTO_HEADERS)
        options = list(workbook['選項'].values)
        self.assertIn((PHOTO_TEMPLATE, str(template.pk), '雪地攝影／家庭外拍／雪景紀念', '測試雪場'), options)
        self.assertNotIn('外校攝影', str(options))
        self.assertNotIn('私人課', str(options))
        workbook.close()
        blank_template = self.preview_response(content, import_type=PHOTO)
        self.assertEqual(blank_template.data['data']['summary']['skipped_examples'], 2)
        for payload, import_type in ((content, GENERAL), (xlsx([self.row()]), PHOTO)):
            result = self.preview_response(payload, import_type=import_type)
            self.assertEqual((result.status_code, result.data['code']), (400, 'invalid_header'))

        csv_file = io.StringIO()
        writer = csv.writer(csv_file)
        writer.writerows((PHOTO_HEADERS, ('說明',), [self.photo_row(template).get(field) for field in PHOTO_HEADERS]))
        result = self.preview_response(csv_file.getvalue().encode('utf-8-sig'), 'photo.csv', import_type=PHOTO)
        self.assertEqual(result.data['data']['summary']['committable'], 1)

    def test_standalone_photo_import_creates_paid_order_and_skips_ski_scheduler(self):
        template = self.photo_template()
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        row = self.photo_row(template, **{BANK_LAST_FIVE: '00123'})
        preview = self.preview_photo(row)
        self.assertEqual(preview['summary']['committable'], 1, preview)
        order, = preview['order_results']
        self.assertEqual((order['photo_mode'], order['expected_amount'], order['amount']), ('standalone', 1500, 1500))
        self.assertFalse(ReservationGroup.objects.exists())
        with patch('booking.order_import.service.assign_coachs') as schedule:
            result = self.commit(preview)
            schedule.assert_not_called()
        item, = result['commit_results']
        group = ReservationGroup.objects.get(pk=item['order_id'])
        self.assertEqual(item['order_number'], group.order_number)
        self.assertEqual(item['scheduling'][0]['status'], 'manual')
        self.assertIn('已建立獨立攝影訂單', item['issues'][-1]['message_zh'])
        reservation = group.reservations.get()
        booking = reservation.bookings.get()
        payment = group.payments.get()
        self.assertEqual((reservation.course_template, reservation.status, reservation.number_of_people),
                         (template, 'manual_assignment_needed', 2))
        self.assertEqual(reservation.ability_level_counts, {})
        self.assertIsNone(reservation.preferred_coach_id)
        self.assertEqual((booking.date, booking.start_time, booking.end_time), (self.day, time(9), time(12)))
        self.assertFalse(booking.is_scheduled)
        self.assertEqual((payment.status, payment.payment_method, payment.DataJSON['amount'], payment.bank_account),
                         ('paid', 'TT', 1500, '00123'))
        self.assertEqual(occupied_count(Slot(template, self.day, time(9), time(12))), 1)
        member = APIClient()
        member.force_authenticate(group.user)
        member_order, = member.get('/booking/snowland/api/member-center/').data['orders']
        self.assertEqual(member_order['reservations'][0]['service_type'], 'photo')
        self.assertEqual(self.commit(preview)['commit_results'], result['commit_results'])
        self.assertEqual(self.preview_photo(row)['summary']['already_imported'], 1)
        self.assertEqual(self.preview_photo({**row, ACTUAL: 1400})['order_results'][0]['code'], 'source_order_conflict')
        self.assertEqual(Payment.objects.count(), 1)

    def test_standalone_photo_uses_existing_twd_price_gap_rules(self):
        template = self.photo_template()
        under = self.photo_row(template, **{ACTUAL: 1000})
        over = self.photo_row(template, **{KEY: 'PHOTO-OVER', ACTUAL: 1800})
        self.assertIn('price_gap_workflow_disabled', [i['code'] for i in self.preview_photo(under)['row_results']])
        self.flags(order_refund_charge_enabled=True)
        self.assertIn('price_gap_bank_required', [i['code'] for i in self.preview_photo(under)['row_results']])
        self.price_gap_bank()
        self.commit(self.preview(self.row(**{ORIGINAL: 1000, ADDON_FEE: 250})))
        ski = Reservation.objects.get()
        ski_payment = ski.group.payments.get()
        preview = self.preview_photo(under, over)
        self.assertEqual(preview['summary']['committable'], 2, preview)
        items = self.commit(preview)['commit_results']
        for item, status, actual, gap in zip(items, ('topup_due', 'refund_account_due'), (1000, 1800), (500, -300)):
            with self.subTest(status=status):
                self.assertEqual((item['status'], item['expected_amount'], item['amount']), ('created', 1500, actual))
                group = ReservationGroup.objects.get(pk=item['order_id'])
                payment = group.payments.get()
                amendment = group.amendments.get()
                self.assertEqual((payment.DataJSON['amount'], amendment.status, amendment.balance_amount), (actual, status, gap))
                photo = group.reservations.get()
                self.assertEqual((photo.course_fee, photo.payment_amount, photo.addon_fee), (1500, 1500, None))
                self.assertEqual(group.currency_snapshot['currency'], 'TWD')
        ski.refresh_from_db()
        ski_payment.refresh_from_db()
        self.assertEqual((ski.course_fee, ski.addon_fee, ski.payment_amount, ski_payment.DataJSON['amount']),
                         (750, 250, 1000, 1000))

    def test_photo_validation_blocks_ambiguous_mode_and_missing_or_incompatible_fields(self):
        template = self.photo_template()
        for missing in (PHOTO_TEMPLATE, RESORT, PHOTO_DAY, START, PHOTO_PEOPLE, NAME, PHONE, EMAIL, EXPECTED, ACTUAL, PAID, METHOD):
            with self.subTest(missing=missing):
                end = {END: None} if missing == START else {}
                preview = self.preview_photo(self.photo_row(template, **{missing: None, **end}))
                self.assertEqual(preview['summary']['committable'], 0, preview)
                self.assertIn(missing, [column for i in preview['row_results'] for column in i['columns']])
        invalid = [
            (self.attachment_row(**{MAIN_NUMBER: None}), 'invalid_order_number'),
            (self.attachment_row(**{NUMBER_TYPE: None}), 'invalid_photo_attachment'),
            (self.attachment_row(**{ACTUAL: 0}), 'attach_has_details'),
            (self.photo_row(template, **{PHOTO_MODE: None}), 'invalid_photo_mode'),
            (self.photo_row(template, **{MAIN_NUMBER: '0001'}), 'standalone_has_main_order'),
            (self.photo_row(self.template), 'photo_template_required'),
            (self.photo_row(template, **{PAID: '未付款'}), 'invalid_value'),
            (self.photo_row(template, **{END: time(10)}), 'unknown_session'),
        ]
        for row, code in invalid:
            with self.subTest(code=code):
                preview = self.preview_photo(row)
                self.assertEqual(preview['summary']['committable'], 0, preview)
                self.assertIn(code, [item['code'] for item in preview['row_results']])
        template.is_active = False
        template.save(update_fields=['is_active'])
        self.assertIn('course_inactive', [i['code'] for i in self.preview_photo(self.photo_row(template))['row_results']])
        self.assertFalse(ReservationGroup.objects.exists())

    def test_attach_by_source_or_system_number_preserves_payment_and_lessons(self):
        self.commit(self.preview(self.row(**{ORIGINAL: 1000, RECEIVED: 2000}),
                                 self.row(**{DAY: self.day + timedelta(days=1), ORIGINAL: 1000, ADDON_FEE: 250})))
        group = ReservationGroup.objects.get()
        first, second = Booking.objects.order_by('pk')
        payment = group.payments.get()
        original_payment = dict(payment.DataJSON)
        row = self.attachment_row(**{MAIN_BOOKING: second.pk, NOTE: '行政確認'})
        ambiguous = self.preview_photo(self.attachment_row())
        self.assertEqual(ambiguous['row_results'][0]['code'], 'ambiguous_main_lesson')
        preview = self.preview_photo(row)
        self.assertEqual(preview['order_results'][0]['booking_id'], second.pk)
        self.assertEqual(preview['order_results'][0]['main_addon_fee'], 250)
        self.assertIn(f'（主堂 ID {second.pk}）', preview['row_results'][0]['message_zh'])
        second_row = self.attachment_row(**{NUMBER_TYPE: SYSTEM_NUMBER, MAIN_NUMBER: group.order_number,
                                            MAIN_BOOKING: first.pk, ADDON_ID: 'SECOND-ADDON'})
        system_preview = self.preview_photo(second_row)
        first_result = self.commit(preview)
        self.assertEqual(first_result['commit_results'][0]['code'], 'photo_attached')
        self.assertEqual(self.commit(system_preview)['commit_results'][0]['order_number'], group.order_number)
        self.assertEqual(self.commit(preview)['commit_results'], first_result['commit_results'])
        payment.refresh_from_db()
        self.assertEqual(ReservationGroup.objects.count(), 1)
        self.assertEqual((group.reservations.count(), Booking.objects.count(), group.payments.count()), (1, 2, 1))
        self.assertEqual({key: payment.DataJSON[key] for key in original_payment}, original_payment)
        self.assertEqual(payment.status, 'paid')
        self.assertEqual(second.reservation.addon_fee, 250)
        self.assertEqual(second.fee_snapshot['addon'], 250)
        self.assertIn('攝影已補記，待行政安排', payment.DataJSON['import_lesson_notes'][str(second.pk)])
        self.assertIn('行政確認', payment.DataJSON['import_lesson_notes'][str(second.pk)])
        self.assertTrue(all(revision.difference_amount == 0 for revision in group.revisions.all()))
        self.assertEqual(group.revisions.count(), 3)
        same_target_by_system = {**row, NUMBER_TYPE: SYSTEM_NUMBER, MAIN_NUMBER: group.order_number}
        self.assertEqual(self.preview_photo(same_target_by_system)['row_results'][0]['code'], 'photo_addon_already_recorded')
        self.assertEqual(self.preview_photo({**row, NOTE: '不同備註'})['row_results'][0]['code'], 'photo_addon_conflict')

    def test_photo_system_lookup_uses_order_detail_and_explains_failures(self):
        self.commit(self.preview(self.row()))
        group = ReservationGroup.objects.get()
        detail = self.hq.get(f'/api/admin/snowland/orders/{group.pk}/')
        self.assertEqual(detail.status_code, 200, detail.data)
        order = detail.data['data']
        self.assertEqual((order['order_number'], order['campus_code']), (group.order_number, self.campus.code))
        row = self.attachment_row(**{NUMBER_TYPE: SYSTEM_NUMBER, MAIN_NUMBER: order['order_number'], CAMPUS: order['campus_code']})

        accepted = self.preview_photo(row)
        self.assertEqual(accepted['summary']['committable'], 1, accepted)
        self.assertEqual(accepted['order_results'][0]['booking_id'], Booking.objects.get().pk)

        other_campus = Campus.objects.create(client=self.tenant, name='其他校區', code='other')
        inactive = Campus.objects.create(client=self.tenant, name='停用校區', code='inactive', is_active=False)
        for changes, message in (
            ({MAIN_NUMBER: order['sn']}, '請從主課訂單詳情複製系統訂單編號'),
            ({CAMPUS: other_campus.code}, '在這一列的校區找不到符合的系統訂單編號'),
            ({CAMPUS: inactive.code}, '找不到唯一的啟用校區'),
            ({CAMPUS: None}, '選「全部校區」也須逐列填寫'),
        ):
            with self.subTest(changes=changes):
                rejected = self.preview_photo({**row, **changes})
                self.assertEqual(rejected['summary']['committable'], 0, rejected)
                self.assertIn(message, rejected['row_results'][0]['message_zh'])

        group.payments.update(status='unpaid')
        rejected = self.preview_photo(row)
        self.assertEqual(rejected['summary']['committable'], 0, rejected)
        self.assertIn('最新有效付款須為已付款', rejected['row_results'][0]['message_zh'])

        ReservationGroup.objects.create(client=self.tenant, campus=self.campus, order_number=group.order_number)
        rejected = self.preview_photo(row)
        self.assertEqual(rejected['summary']['committable'], 0, rejected)
        self.assertIn('找到多筆符合此系統訂單編號的主課訂單', rejected['row_results'][0]['message_zh'])

    def test_attachment_rechecks_target_and_campus_at_commit_and_rejects_archived_orders(self):
        self.commit(self.preview(self.row()))
        group = ReservationGroup.objects.get()
        original = group.reservations.get()
        row = self.attachment_row()
        different = Campus.objects.create(client=self.tenant, name='其他校區', code='other')
        foreign = Client.objects.create(name='外校', internal_code='foreign')
        foreign_campus = Campus.objects.create(client=foreign, name='外校校區', code='jp')
        foreign_group = ReservationGroup.objects.create(client=foreign, campus=foreign_campus)
        Payment.objects.create(reservation_group=foreign_group, status='paid', DataJSON={'source_order_number': 'FOREIGN-REF'})
        for wrong in ({CAMPUS: different.code}, {MAIN_NUMBER: 'FOREIGN-REF'},
                      {MAIN_NUMBER: foreign_group.order_number, NUMBER_TYPE: SYSTEM_NUMBER}):
            self.assertEqual(self.preview_photo({**row, **wrong})['summary']['committable'], 0)
        preview = self.preview_photo(row)
        self.assertEqual(self.commit(preview, campus_scope=different.pk)['summary']['failed'], 1)
        preview = self.preview_photo(row)
        original.status = 'cancelled'
        original.save(update_fields=['status'])
        self.assertEqual(self.preview_photo(row)['row_results'][0]['code'], 'missing_main_lesson')
        new = Reservation.objects.create(group=group, resort=self.resort, course_type=self.kind)
        Booking.objects.create(reservation=new, date=self.day, start_time=time(9), end_time=time(12))
        self.assertEqual(self.commit(preview)['commit_results'][0]['code'], 'photo_attach_target_changed')
        group.is_deleted = True
        group.save(update_fields=['is_deleted'])
        self.assertEqual(self.preview_photo(row)['summary']['committable'], 0)
        self.assertNotIn('import_lesson_notes', group.payments.get().DataJSON)

    def test_existing_mixed_import_and_photo_attachment_recognize_each_others_notes(self):
        addon = {KEY: '0001', TEMPLATE: '雪景攝影加購', LESSON_NOTE: '隨單加購'}
        source = self.row(**{RECEIVED: 1000})
        self.commit(self.preview(source, addon))
        duplicate = self.preview_photo(self.attachment_row())
        self.assertEqual(duplicate['row_results'][0]['code'], 'photo_addon_already_recorded')
        self.assertEqual(duplicate['summary']['committable'], 0)

        self.commit(self.preview({**source, KEY: '0002', DAY: self.day + timedelta(days=1)}))
        row = self.attachment_row(**{MAIN_NUMBER: '0002'})
        first_preview, concurrent_preview = self.preview_photo(row), self.preview_photo(row)
        self.assertEqual(self.commit(first_preview)['summary']['created'], 1)
        self.assertEqual(self.commit(concurrent_preview)['commit_results'][0]['code'], 'photo_addon_already_recorded')
        mixed = self.preview({**source, KEY: '0002', DAY: self.day + timedelta(days=1)}, {**addon, KEY: '0002'})
        self.assertEqual(mixed['order_results'][0]['status'], 'error')
        self.assertIn('source_order_conflict', [item['code'] for item in mixed['row_results']])
        self.assertEqual(Payment.objects.count(), 2)

    def test_repository_template_matches_builder_and_skips_all_examples(self):
        content = TEMPLATE_PATH.read_bytes()
        rebuilt = build_template()
        with ZipFile(io.BytesIO(content)) as asset, ZipFile(io.BytesIO(rebuilt)) as generated:
            self.assertCountEqual(asset.namelist(), generated.namelist())
            for name in asset.namelist():
                self.assertEqual(asset.read(name), generated.read(name), name)
        self.assertEqual(content, rebuilt)
        workbook = load_workbook(TEMPLATE_PATH, read_only=True)
        self.assertEqual(tuple(cell.value for cell in workbook[SHEET_NAME][1]), HEADERS)
        workbook.close()
        preview = self.preview(content=content)
        self.assertEqual(preview['row_results'], [])
        self.assertEqual(preview['summary']['errors'], 0)
        self.assertEqual(preview['summary']['skipped_examples'], 4)
        self.assertEqual(preview['file_sha256'], hashlib.sha256(content).hexdigest())

    def test_template_download_preserves_main_sheet_and_uses_tenant_catalog(self):
        other = Client.objects.create(name='其他學校', internal_code='other')
        Campus.objects.create(client=other, name='外校校區', code='other')
        response = self.hq.get(self.url + 'template/')
        self.assertEqual(response.status_code, 200)
        distributed = load_workbook(io.BytesIO(b''.join(response.streaming_content)))
        locked = load_workbook(TEMPLATE_PATH)
        self.assertEqual(list(distributed[SHEET_NAME].values), list(locked[SHEET_NAME].values))
        self.assertIn('請勿填姓名、電話或 Email。', distributed['填寫說明']['D14'].value)
        for workbook in (locked, distributed):
            self.assertEqual(workbook.sheetnames, [SHEET_NAME, '填寫說明', '選項'])
            sheet = workbook[SHEET_NAME]
            self.assertEqual(sheet.max_column, len(HEADERS))
            self.assertEqual((sheet['AD1'].value, sheet['AE1'].value), (COACH_FEE, ADDON_FEE))
            self.assertIn('留空表示未知', sheet['AD2'].value)
            self.assertEqual((sheet['AD5'].value, sheet['AE5'].value), (0, 1000))
            self.assertEqual((sheet['Q5'].value, sheet['AB5'].value, sheet['Y5'].value + sheet['Z5'].value),
                             (5000, 5000, 5000))
            self.assertIn('各堂複製相同單號', sheet['B2'].value)
            self.assertIn('含這堂已收的攝影加購', sheet['Q2'].value)
            self.assertIn('第 7 列', sheet['A2'].value)
            for col, label in {'L': '每堂必填', 'R': '只填首列', 'W': '選填／可後補', 'T': '依學校設定'}.items():
                self.assertIn(label, sheet[f'{col}2'].value)
                self.assertEqual(sheet[f'{col}2'].fill.patternType, 'solid')
            self.assertIn('填這一堂分到的台幣實收', sheet['Q2'].value)
            self.assertIn('多堂或有差價必填整單實收', sheet['AB2'].value)
            self.assertIn('各堂 Q 欄加總', sheet['AB2'].value)
            self.assertIn('有拆帳或差價必填', sheet['Y2'].value)
            self.assertIn('折扣不得超過原價', sheet['Z2'].value)
            self.assertIn('待補款／待退款到後台結清', sheet['AB2'].value)
            self.assertIn('折扣原因', sheet['AA2'].value)
            self.assertIn('隨單加購', sheet['H2'].value)
            self.assertIn('隨單加購', sheet['V2'].value)
            self.assertIn('日期、時間、人數、程度、金額留空', sheet['V2'].value)
            self.assertEqual([sheet[f'A{row}'].value for row in range(3, 7)], ['範例'] * 4)
            self.assertEqual(sheet['B3'].value, sheet['B4'].value)
            self.assertEqual((sheet['Q3'].value, sheet['Q4'].value, sheet['AB3'].value), (4000, 2500, 6500))
            self.assertTrue(all(sheet[f'{col}4'].value is None for col in ('C', 'D', 'E', 'F', 'R', 'S', 'T', 'AB')))
            self.assertEqual(sheet['B5'].value, sheet['B6'].value)
            self.assertNotEqual(sheet['B3'].value, sheet['B5'].value)
            self.assertEqual(sheet['H5'].value, sheet['H3'].value)
            self.assertEqual(sheet['AB5'].value, sheet['Q5'].value)
            self.assertIn('攝影', sheet['H6'].value)
            self.assertEqual(sheet['V6'].value, '隨單加購')
            self.assertEqual({cell.column_letter for cell in sheet[6] if cell.value is not None}, {'A', 'B', 'H', 'V'})
            validation = {str(rule.sqref): rule for rule in sheet.data_validations.dataValidation}
            self.assertEqual(set(validation), {
                f'{col}5:{col}1048576' for col in ('L', 'Q', 'R', 'S', 'O', 'W', 'Y', 'Z', 'AB')
            } | {'V7:V1048576'})
            self.assertTrue(all(rule.showInputMessage and rule.prompt and not rule.showErrorMessage for rule in validation.values()))
            for col in ('R', 'S', 'O', 'W'):
                rule = validation[f'{col}5:{col}1048576']
                self.assertEqual(rule.type, 'list')
                self.assertFalse(rule.showDropDown)
            prompt = validation['V7:V1048576']
            self.assertIn('隨單加購', prompt.prompt)
            self.assertIsNone(prompt.type)
            self.assertIsNone(prompt.errorStyle)
            self.assertIsNone(prompt.formula1)
            self.assertIsNone(prompt.formula2)
            guide = workbook['填寫說明']
            self.assertIn('第 7 列', guide['A2'].value)
            for phrase in ('應收＝Y 原價－Z 折扣', 'Q 填每堂分到的實收', '首列 AB 必填整單實收', '待補款／待退款', '「對帳與差額」結清'):
                self.assertIn(phrase, guide['B6'].value)
            for phrase in ('隨單加購', '堂次備註', '匯入訂單編號與主課相同', '已收款金額', '主課實收加總', '計入該堂原價'):
                self.assertIn(phrase, guide['B8'].value)
            self.assertIn('獨立攝影課', guide['B9'].value)
            self.assertIn(('付款方式', '轉帳', '匯款', None), list(workbook['選項'].values))
        options = list(distributed['選項'].values)
        self.assertIn(('校區', 'jp', '測試校區', None), options)
        self.assertIn(('時段', '09:00–12:00', '單板／私人課／上午', '測試雪場'), options)
        self.assertIn(('協助狀況', 'assistDuringCourse', '課程時間內協助', None), options)
        self.assertNotIn('外校校區', str(options))
        distributed['填寫說明'].title = '說明'
        sheet = distributed[SHEET_NAME]
        sheet['B2'] = 'documentation-with-a-key'
        for header, value in self.row(**{LESSON_NOTE: '第二組'}).items():
            sheet.cell(7, HEADERS.index(header) + 1, value)
        payload = io.BytesIO()
        distributed.save(payload)
        parsed = parse_xlsx(payload.getvalue())
        self.assertEqual((parsed.skipped_examples, [row.number for row in parsed.rows]), (4, [7]))
        self.assertEqual(self.commit(self.preview(content=payload.getvalue()))['summary']['created'], 1)

    def test_native_cells_merge_order_preserve_phone_and_create_audited_paid_order(self):
        native_day = datetime.combine(self.day, time())
        result = self.preview(self.row(**{DAY: native_day, POSTED: date.today(), RECEIVED: 2500}), self.row(**{
            DAY: self.day + timedelta(days=1), NAME: None, PHONE: '0912345678', EMAIL: 'IMPORT@example.com',
            CAMPUS: '測試校區', PAID: None, METHOD: None, NOTE: None, FEE: 1500,
        }))
        self.assertEqual(result['summary']['errors'], 0, result)
        self.assertEqual(result['summary']['orders'], 1)
        self.assertEqual(result['order_results'][0]['member']['message_zh'], '將建立會員帳號')
        self.assertFalse(ReservationGroup.objects.exists())
        self.assertFalse(User.objects.filter(email='import@example.com').exists())
        batch = OrderImportBatch.objects.get(pk=result['batch_id'])
        self.assertNotIn(b'import@example.com', bytes(batch.staged_input))
        self.assertNotIn('0912345678', json.dumps(batch.row_results))
        before_mail = len(mail.outbox) if hasattr(mail, 'outbox') else 0
        committed = self.commit(result)
        self.assertEqual(committed['summary']['created'], 1, committed)
        group = ReservationGroup.objects.get()
        payment = Payment.objects.get()
        self.assertEqual(group.booking_contact['phone'], '0912345678')
        self.assertEqual(group.marketing_source, '內部導入')
        self.assertFalse(group.is_test)
        self.assertFalse(group.user.has_usable_password())
        self.assertEqual(group.user, payment.user)
        self.assertTrue(ClientMemberProfile.objects.filter(client=self.tenant, user=group.user).exists())
        self.assertEqual(payment.DataJSON['source_order_number'], '0001')
        self.assertEqual(payment.DataJSON['import_batch_id'], batch.pk)
        self.assertEqual((payment.status, payment.payment_method, payment.bank_posted_date), ('paid', 'TT', date.today()))
        self.assertEqual(group.currency_snapshot['base_amount'], 2500)
        revision = group.revisions.get()
        self.assertEqual((revision.change_type, revision.created_by, revision.reason), ('create', self.actor, '內部導入：行政備註'))
        self.assertEqual(revision.snapshot['import_batch_id'], batch.pk)
        for reservation in group.reservations.order_by('pk'):
            self.assertEqual(reservation.status, 'manual_assignment_needed')
            self.assertEqual(reservation.ability_level_counts, {'no_exp': 1, 'level1': 1})
            self.assertEqual(reservation.max_ability_level, 'level1')
            bookings = list(reservation.bookings.order_by('date'))
            self.assertEqual(len(bookings), 2)
            for booking, price in zip(bookings, (1000, 1500)):
                self.assertFalse(booking.is_scheduled)
                self.assertEqual(booking.course_template, self.template)
                self.assertEqual(booking.fee_snapshot, {
                    'coach': 0, 'course': price, 'coach_fee_known': False, 'addon': None,
                })
            members = list(reservation.members.order_by('pk'))
            self.assertEqual([m.insurance_data['full_name'] for m in members], ['學員一', '學員二'])
            self.assertTrue(all(m.age_range == '' for m in members))
            self.assertIsNotNone(issue_invitation(self.tenant, group.user, members[-1].pk))
        self.assertEqual(len(getattr(mail, 'outbox', [])), before_mail)
        self.assertFalse(NotificationDelivery.objects.exists())
        self.assertFalse(OrderLoyalty.objects.exists())
        batch.refresh_from_db()
        self.assertIsNone(batch.staged_input)
        self.assertEqual(batch.committed_at is not None, True)
        self.assertEqual(self.commit(result)['commit_results'], committed['commit_results'])

    def test_validation_reports_each_bad_field_and_returns_mixed_commit(self):
        invalid = self.row(**{
            KEY: 'invalid', FLAG: '任意值', NAME: '甲' * 101, PHONE: 912345678, EMAIL: 'bad',
            CAMPUS: '不存在', RESORT: '不存在', TEMPLATE: '2026-02-30 早課', DAY: '2026-02-30',
            START: time(9, 0, 1), END: '晚點', PEOPLE: True, ABILITY: '等級 0:0',
            NAMES: '甲、', LANGUAGE: '紐約語', COACH: 987, FEE: -1, PAID: '未付款',
            METHOD: '未知', POSTED: '2026-02-30', NOTE: '甲' * 2001,
        })
        preview = self.preview(invalid, self.row())
        columns = {col for item in preview['row_results'] if item['level'] == 'error' for col in item['columns']}
        self.assertEqual(columns, set(LEGACY_HEADERS) - {KEY})
        result = self.commit(preview)
        self.assertEqual(result['status'], 'previewed')
        self.assertEqual([item['status'] for item in result['commit_results']], ['created'])
        self.assertEqual(result['summary']['pending'], 1)

    def test_repeated_order_fields_and_lesson_conflicts(self):
        preview = self.preview(self.row(**{FEE: 900, RECEIVED: 1900}), self.row(**{NAME: '不同姓名', POSTED: date.today()}))
        issues = preview['order_results'][0]['issues']
        errors = [item for item in issues if item['level'] == 'error']
        self.assertEqual({item['code'] for item in errors}, {'order_field_conflict', 'duplicate_lesson'})
        self.assertTrue(all(item['row_number'] == 4 for item in errors))
        self.assertEqual(self.commit(preview)['status'], 'previewed')
        self.assertFalse(ReservationGroup.objects.exists())

    def test_old_headers_float_key_and_legacy_lesson_note(self):
        row = self.row(**{KEY: 3123456789.0, POSTED: to_excel(date.today()), PHONE: '０９１２　３４５－６７８'})
        content = io.BytesIO()
        with ZipFile(io.BytesIO(xlsx([row], header=LEGACY_HEADERS))) as source, ZipFile(content, 'w') as target:
            for entry in source.namelist():
                value = source.read(entry)
                if entry == 'xl/worksheets/sheet1.xml':
                    # openpyxl writes whole floats as integers. Excel can store an explicit decimal.
                    value = value.replace(b'<v>3123456789</v>', b'<v>3123456789.0</v>', 1)
                target.writestr(entry, value)
        preview = self.preview(content=content.getvalue())
        self.assertEqual(preview['summary']['committable'], 1)
        self.assertEqual(preview['order_results'][0]['amount'], 1000)
        self.assertEqual(preview['order_results'][0]['group_key'], '3123456789')
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        payment = Payment.objects.get()
        self.assertEqual(payment.bank_posted_date, date.today())
        self.assertEqual(payment.DataJSON['source_order_number'], '3123456789')
        group = payment.reservation_group
        self.assertEqual(group.reservations.count(), 1)
        self.assertEqual(group.revisions.get().reason, '內部導入：行政備註')

    def test_partial_optional_headers_are_mapped_by_name_and_have_fixed_order(self):
        first = self.row(**{RECEIVED: 1000, MARKETING: '虛構來源'})
        header = LEGACY_HEADERS + (RECEIVED, MARKETING)
        preview = self.preview(content=xlsx([first], header=header))
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        self.assertEqual(ReservationGroup.objects.get().marketing_source, '虛構來源')
        for wrong in ((MARKETING, RECEIVED), (RECEIVED, RECEIVED), ('未知欄位',)):
            with self.subTest(wrong=wrong):
                response = self.preview_response(xlsx([first], header=LEGACY_HEADERS + wrong))
                self.assertEqual(response.data['code'], 'invalid_header')

    def test_original_ordered_date_column_is_stored_without_touching_created_at(self):
        from booking.order_import.parser import ORIGINAL_ORDERED
        for index, value in enumerate(('2026/03/05 14:30', '2026-03-05')):
            with self.subTest(value=value):
                ReservationGroup.objects.all().delete()
                first = self.row(**{KEY: f'OD-{index}', RECEIVED: 1000, ORIGINAL_ORDERED: value})
                preview = self.preview(content=xlsx([first], header=LEGACY_HEADERS + (RECEIVED, ORIGINAL_ORDERED)))
                self.assertEqual(self.commit(preview)['summary']['created'], 1)
                group = ReservationGroup.objects.get()
                local = timezone.localtime(group.original_ordered_at, ZoneInfo('Asia/Taipei'))
                self.assertEqual((local.date().isoformat(), local.hour), ('2026-03-05', 14 if index == 0 else 0))
                self.assertGreater(group.created_at, group.original_ordered_at)

    def test_original_ordered_date_excel_datetime_cell_keeps_time_through_staging(self):
        import datetime as dt
        from booking.order_import.parser import ORIGINAL_ORDERED
        from booking.order_import.service import serialize
        self.assertEqual(serialize(dt.datetime(2026, 3, 5, 14, 30)), '2026-03-05 14:30')
        self.assertEqual(serialize(dt.datetime(2026, 3, 5, 14, 30, 45)), '2026-03-05 14:30:45')
        self.assertEqual(serialize(dt.datetime(2026, 3, 5)), '2026-03-05')  # 午夜維持舊格式
        header = LEGACY_HEADERS + (RECEIVED, ORIGINAL_ORDERED)
        for value, hour, minute, second in ((dt.datetime(2026, 3, 5, 14, 30), 14, 30, 0),
                                            (dt.datetime(2026, 3, 5, 14, 30, 45), 14, 30, 45)):
            with self.subTest(value=value):
                ReservationGroup.objects.all().delete()
                first = self.row(**{KEY: 'XL-1', RECEIVED: 1000, ORIGINAL_ORDERED: value})
                preview = self.preview(content=xlsx([first], header=header))
                self.assertEqual(self.commit(preview)['summary']['created'], 1)
                local = timezone.localtime(ReservationGroup.objects.get().original_ordered_at, ZoneInfo('Asia/Taipei'))
                self.assertEqual((local.date().isoformat(), local.hour, local.minute, local.second),
                                 ('2026-03-05', hour, minute, second))

    def test_original_ordered_date_blank_bad_and_future_values(self):
        from booking.order_import.parser import ORIGINAL_ORDERED
        header = LEGACY_HEADERS + (RECEIVED, ORIGINAL_ORDERED)
        preview = self.preview(content=xlsx([self.row(**{RECEIVED: 1000})], header=header))
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        self.assertIsNone(ReservationGroup.objects.get().original_ordered_at)
        for bad in ('昨天', '2999-01-01'):
            with self.subTest(bad=bad):
                result = self.preview(content=xlsx([self.row(**{KEY: 'BAD', RECEIVED: 1000, ORIGINAL_ORDERED: bad})], header=header))
                self.assertEqual(result['summary']['committable'], 0)
                self.assertIn(ORIGINAL_ORDERED, [column for row in result['row_results'] for column in row['columns']])

    def test_template_has_original_ordered_date_column(self):
        from booking.order_import.parser import ORIGINAL_ORDERED
        sheet = load_workbook(TEMPLATE_PATH)['訂單匯入']
        self.assertEqual(sheet['AG1'].value, ORIGINAL_ORDERED)
        self.assertEqual(HEADERS[-1], ORIGINAL_ORDERED)

    def test_same_slot_allows_separate_group_labels(self):
        first = self.row(**{NOTE: '第一組', RECEIVED: 2500})
        second = self.row(**{NOTE: '第二組', FEE: 1500})
        preview = self.preview(first, second)
        self.assertEqual(preview['summary']['errors'], 0)
        self.assertEqual(self.commit(preview, allow_overbook=True, overbook_reason='已確認兩組皆收款')['summary']['created'], 1)
        self.assertEqual(ReservationGroup.objects.get().reservations.count(), 2)
        repeating = self.preview(first, second, {**second})
        self.assertIn('duplicate_lesson', [item['code'] for item in repeating['row_results'] if item['row_number'] == 5])

    def test_same_group_same_slot_with_different_coach_is_blocked_with_row_numbers(self):
        coach = self.coach()
        first = self.row(**{FEE: 900, RECEIVED: 1900})
        second = self.row(**{COACH: coach.pk})
        preview = self.preview(first, second)
        errors = [item for item in preview['row_results'] if item['code'] == 'duplicate_lesson']
        self.assertEqual([item['row_number'] for item in errors], [4])
        message = errors[0]['message_zh']
        for expected in ('第 3 列', '第 4 列', self.day.isoformat(), '09:00', '12:00', '堂次備註'):
            self.assertIn(expected, message)
        self.assertEqual(preview['summary']['committable'], 0)
        self.assertEqual(self.commit(preview)['status'], 'previewed')
        self.assertFalse(ReservationGroup.objects.exists())

    def test_server_rechecks_duplicate_slot_when_confirming(self):
        from booking.order_import.validation import Validator
        from booking.order_import.parser import InputRow
        coach = self.coach()
        rows = [InputRow(number, tuple(self.row(**changes).get(header) for header in HEADERS))
                for number, changes in ((3, {FEE: 900, RECEIVED: 1900}), (4, {COACH: coach.pk}))]
        _, issues, _ = Validator(self.tenant).validate('0001', rows)
        self.assertIn('duplicate_lesson', [item['code'] for item in issues])

    def test_legitimate_same_slot_layouts_are_not_blocked(self):
        coach = self.coach()
        other = self.coach('另一位教練')
        cases = {
            'different learners and coaches': (
                self.row(**{FEE: 900, RECEIVED: 1900, COACH: coach.pk}),
                self.row(**{NAMES: '學員三、學員四', COACH: other.pk}),
            ),
            'same day other slot': (
                self.row(**{FEE: 900, RECEIVED: 1900}),
                self.row(**{START: time(13), END: time(16)}),
            ),
            'other day': (
                self.row(**{FEE: 900, RECEIVED: 1900}),
                self.row(**{DAY: self.day + timedelta(days=1)}),
            ),
            'other order number': (self.row(), self.row(**{KEY: '0002'})),
        }
        for name, rows in cases.items():
            with self.subTest(name):
                preview = self.preview(*rows)
                self.assertNotIn('duplicate_lesson', [item['code'] for item in preview['row_results']])

    def dup_rows(self, preview):
        return {item['row_number']: item['message_zh'] for item in preview['row_results'] if item['code'] == 'duplicate_lesson'}

    def test_duplicate_slot_decision_table(self):
        """同單、同雪場、課程、日期、時段兩列：1 組別標記優先；2 學員都有填比名單；3 任一留空比雙方指定教練。"""
        A, B, A_REORDERED = '學員一、學員二', '學員三、學員四', '學員二、學員一'
        c1, c2 = self.coach(), self.coach('另一位教練')
        N, L = NOTE, LESSON_NOTE
        # (名稱, 第一列變更, 第二列變更, 是否擋下)
        table = [
            # 判準 1：標記
            ('1 兩列堂次備註不同、其餘全同', {L: '第一組'}, {L: '第二組'}, False),
            ('1 兩列備註不同、其餘全同', {N: '第一組'}, {N: '第二組'}, False),
            ('1 一列堂次備註、一列備註，內容不同', {L: '第一組'}, {N: '第二組'}, False),
            ('1 標記不同優先於學員相同、教練相同', {L: '甲'}, {L: '乙', COACH: c1.pk}, False),
            ('1 標記不同優先於學員留空', {L: '甲', NAMES: None}, {L: '乙', NAMES: None}, False),
            ('1 兩列標記相同、學員相同', {L: '同組'}, {L: '同組'}, True),
            ('1 兩列標記相同、學員不同 → 回到判準 2 放行', {L: '同組'}, {L: '同組', NAMES: B}, False),
            ('1 只有第二列有標記、其餘全同', {}, {L: '普通備註'}, True),
            ('1 只有第一列有標記、其餘全同', {L: '普通備註'}, {}, True),
            ('1 只有一列有標記、教練不同、學員相同', {L: '普通備註', COACH: c1.pk}, {COACH: c2.pk}, True),
            # 判準 2：兩列學員都有填
            ('2 名單不同', {}, {NAMES: B}, False),
            ('2 名單不同、教練相同', {COACH: c1.pk}, {NAMES: B, COACH: c1.pk}, False),
            ('2 名單部分重疊仍不同', {}, {NAMES: '學員一、學員三'}, False),
            ('2 名單相同、順序對調', {}, {NAMES: A_REORDERED}, True),
            ('2 同名學員 1 位與 2 位、教練不同 → 人數不同視為不同組', {NAMES: '王小明、王小明', COACH: c1.pk},
             {NAMES: '王小明', PEOPLE: 1, ABILITY: '等級 0:1', COACH: c2.pk}, False),
            ('2 同名學員 1 位與 2 位、教練相同 → 仍是不同組', {NAMES: '王小明、王小明'},
             {NAMES: '王小明', PEOPLE: 1, ABILITY: '等級 0:1'}, False),
            ('2 同名學員各 2 位、教練不同 → 同組', {NAMES: '王小明、王小明', COACH: c1.pk},
             {NAMES: '王小明、王小明', COACH: c2.pk}, True),
            ('2 名單相同、教練不同', {COACH: c1.pk}, {COACH: c2.pk}, True),
            ('2 名單相同、一列指定一列未指定教練', {COACH: c1.pk}, {}, True),
            # 判準 3：任一列學員留空
            ('3 兩列留空、教練不同', {NAMES: None, COACH: c1.pk}, {NAMES: None, COACH: c2.pk}, False),
            ('3 兩列留空、教練相同', {NAMES: None, COACH: c1.pk}, {NAMES: None, COACH: c1.pk}, True),
            ('3 兩列留空、都未指定教練', {NAMES: None}, {NAMES: None}, True),
            ('3 兩列留空、只有一列指定教練', {NAMES: None, COACH: c1.pk}, {NAMES: None}, True),
            ('3 第一列留空、第二列有填、教練不同', {NAMES: None, COACH: c1.pk}, {COACH: c2.pk}, False),
            ('3 第二列留空、第一列有填、教練不同', {COACH: c1.pk}, {NAMES: None, COACH: c2.pk}, False),
            ('3 一列留空、教練相同', {NAMES: None, COACH: c1.pk}, {COACH: c1.pk}, True),
            ('3 一列留空、都未指定教練', {NAMES: None}, {}, True),
            ('3 一列留空、只有一列指定教練', {}, {NAMES: None, COACH: c2.pk}, True),
        ]
        for name, first, second, blocked in table:
            with self.subTest(name):
                base = {NOTE: None, LESSON_NOTE: None}
                rows = (self.row(**{**base, FEE: 900, RECEIVED: 1900, **first}), self.row(**{**base, **second}))
                preview = self.preview(*rows)
                self.assertEqual(list(self.dup_rows(preview)), [4] if blocked else [])
                if blocked:
                    self.assertEqual(preview['summary']['committable'], 0)
                    self.assertEqual(self.commit(preview)['status'], 'previewed')

    def test_duplicate_message_points_to_the_real_duplicate_rows(self):
        rows = (
            self.row(**{FEE: 900, RECEIVED: 2900}),
            self.row(**{NAMES: '學員三、學員四'}),
            self.row(**{NAMES: '學員四、學員三'}),
        )
        found = self.dup_rows(self.preview(*rows))
        self.assertEqual(list(found), [5])
        self.assertIn('第 4 列', found[5])
        self.assertIn('第 5 列', found[5])
        self.assertNotIn('第 3 列', found[5])

    def test_optional_columns_create_consistent_paid_order(self):
        first = self.row(**{
            LESSON_NOTE: '上午組', EQUIPMENT: '課程時間內協助', BANK_LAST_FIVE: 123.0,
            ORIGINAL: 1200, DISCOUNT: '-200', DISCOUNT_NOTE: '虛構折扣', RECEIVED: 2100, MARKETING: 'Google搜尋',
        })
        second = self.row(**{
            DAY: self.day + timedelta(days=1), FEE: 1100, DISCOUNT: -100, NOTE: '舊標籤', LESSON_NOTE: '下午組',
        })
        preview = self.preview(first, second)
        self.assertEqual(preview['summary']['errors'], 0)
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        payment = Payment.objects.get()
        group = payment.reservation_group
        self.assertEqual((group.marketing_source, group.marketing_source_override), ('Google搜尋', None))
        self.assertEqual((payment.bank_account, payment.DataJSON['amount']), ('00123', 2100))
        self.assertEqual(payment.DataJSON['import_source'], '內部導入')
        self.assertFalse(group.amendments.exists())
        self.assertIsNone(received_settlement_summary(group))
        self.assertEqual(group.currency_snapshot['base_amount'], 2100)
        first_reservation, second_reservation = group.reservations.order_by('pk')
        self.assertEqual(
            (first_reservation.course_fee, first_reservation.discount_amount, first_reservation.payment_amount),
            (1200, 200, 1000),
        )
        self.assertEqual((first_reservation.equipment, first_reservation.need_equipment), ('assistDuringCourse', True))
        self.assertEqual(first_reservation.discount_name, '虛構折扣')
        self.assertEqual((second_reservation.course_fee, second_reservation.payment_amount), (1200, 1100))
        self.assertEqual(payment.DataJSON['import_lesson_notes'], {
            str(first_reservation.bookings.get().pk): '上午組', str(second_reservation.bookings.get().pk): '下午組',
        })
        detail = self.hq.get(f'/api/admin/snowland/orders/{group.pk}/')
        self.assertEqual(detail.data['data']['import_lesson_notes'], payment.DataJSON['import_lesson_notes'])
        repeated = self.preview(first, second)
        self.assertEqual(repeated['order_results'][0]['status'], 'error')
        first[DISCOUNT_NOTE] = '另一種折扣'
        self.assertEqual(self.preview(first, second)['order_results'][0]['code'], 'source_order_conflict')

    def test_price_checks_and_warnings_have_preview_amounts(self):
        bad = self.preview(self.row(**{RECEIVED: 1000, ORIGINAL: 1100, DISCOUNT: -200}), self.row(**{
            DAY: self.day + timedelta(days=1),
        }))
        self.assertEqual(bad['order_results'][0]['amount'], 2000)
        self.assertEqual(bad['summary']['committable'], 0)
        self.assertEqual(bad['summary']['amount'], 0)
        self.assertEqual(bad['order_results'][0]['reported_amount'], 1000)
        self.assertEqual(bad['order_results'][0]['amount_difference'], 1000)
        self.assertEqual([(row['row_number'], row['amount']) for row in bad['order_results'][0]['lesson_amounts']],
                         [(3, 1000), (4, 1000)])
        self.assertEqual({item['code'] for item in bad['row_results'] if item['level'] == 'error'}, {
            'received_total_mismatch', 'repeated_lesson_amount',
        })
        self.assertEqual(self.commit(bad)['summary']['created'], 0)
        self.assertFalse(ReservationGroup.objects.exists())
        good = self.preview(self.row(**{EMAIL: 'fake@example.con', RECEIVED: 2000, ORIGINAL: 1000}), self.row(**{
            EMAIL: None, DAY: self.day + timedelta(days=1), ORIGINAL: 1000,
        }))
        self.assertEqual(good['summary']['committable'], 1)
        self.assertEqual([item['code'] for item in good['row_results'] if item['level'] == 'warning'], ['email_domain_con'])
        self.assertIn('用原信箱登入與綁定', good['row_results'][0]['message_zh'])
        self.assertNotIn('fake@example.con', json.dumps(good))
        self.assertEqual(self.commit(good)['summary']['created'], 1)
        self.assertEqual(ReservationGroup.objects.get().user.email, 'fake@example.con')

    def price_gap_row(self, **changes):
        return self.row(**{
            PHONE: '+12025550101', EMAIL: 'price-gap@example.test',
            ORIGINAL: 1500, DISCOUNT: 200, FEE: 1000, RECEIVED: 1000,
            **changes,
        })

    def test_nonadjacent_lessons_have_complete_order_reconciliation(self):
        first = self.row(**{FEE: 900, RECEIVED: 2300})
        other = self.row(**{KEY: 'other', DAY: self.day + timedelta(days=2)})
        last = self.row(**{FEE: 1400, DAY: self.day + timedelta(days=1)})
        preview = self.preview(first, other, last)
        self.assertEqual(preview['summary']['committable'], 1)
        grouped, single = preview['order_results']
        self.assertTrue(grouped['review_required'])
        self.assertEqual([grouped[key] for key in ('amount', 'reported_amount', 'amount_difference', 'expected_amount', 'balance_amount')],
                         [2300, 2300, 0, 2300, 0])
        self.assertEqual([(item['row_number'], item['amount'], item['expected_amount'], item['balance_amount'])
                          for item in grouped['lesson_amounts']], [(3, 900, 900, 0), (5, 1400, 1400, 0)])
        self.assertIsNone(single['reported_amount'])
        self.assertEqual(self.commit(preview)['summary']['created'], 2)
        self.assertEqual(self.preview(first, other, last)['summary']['already_imported'], 2)

    def test_missing_or_repeated_order_receipt_points_to_actual_cells(self):
        last = self.row(**{FEE: 1300, DAY: self.day + timedelta(days=1)})
        cases = (
            ({FEE: 900}, 'multi_lesson_receipt_required', ('首列 AB',)),
            ({FEE: 1300}, 'repeated_lesson_amount', ('第 3 列 Q 欄', '第 4 列 Q 欄', '2 倍')),
            ({FEE: 1300, RECEIVED: 2600}, 'repeated_lesson_amount', ('首列 AB', '第 4 列 Q 欄', '2 倍')),
            ({FEE: 900, RECEIVED: 2199}, 'received_total_mismatch', ('首列 AB', '第 3 列 Q 欄', '第 4 列 Q 欄')),
        )
        for inputs, code, messages in cases:
            with self.subTest(code=code, inputs=inputs):
                preview = self.preview(self.row(**inputs), last)
                self.assertEqual(preview['summary']['committable'], 0)
                error = next(issue for issue in preview['row_results'] if issue['code'] == code)
                self.assertEqual(error['level'], 'error')
                for message in messages:
                    self.assertIn(message, error['message_zh'])
                self.assertEqual(preview['order_results'][0]['balance_amount'], 0)
                self.assertEqual(self.commit(preview)['summary']['created'], 0)
        first = self.row(**{FEE: 1300, ORIGINAL: 650, RECEIVED: 2600})
        duplicated = self.preview(first, {**last, ORIGINAL: 650})
        self.assertEqual(duplicated['order_results'][0]['code'], 'repeated_lesson_amount')
        self.assertEqual(duplicated['order_results'][0]['amount_difference'], 0)

    def price_gap_bank(self, **changes):
        account = PaymentAccount.objects.create(**{
            'client': self.tenant, 'name': 'QA差額帳戶', 'bank_name': 'QA銀行',
            'account_number': 'QA-TWD-001', 'account_holder': 'QA戶名', **changes,
        })
        account.campuses.add(self.campus)
        account.resorts.add(self.resort)
        return account

    def test_blank_split_keeps_legacy_fingerprint_and_zero_is_explicit(self):
        row = self.row(**{NAMES: None, NOTE: None, ABILITY: 'no_exp'})
        legacy = self.preview(content=xlsx([row], header=LEGACY_HEADERS))
        lesson, = legacy['order_results'][0]['lesson_amounts']
        self.assertEqual((lesson['course_fee'], lesson['coach_fee'], lesson['addon_fee']), (1000, None, None))
        self.assertEqual(self.commit(legacy)['summary']['created'], 1)
        legacy_lesson = json_bytes([
            self.template.pk, self.resort.pk, self.day, time(9), time(12), 2, {'no_exp': 2}, [], 'zh', None, 1000,
        ]).decode()
        legacy_fingerprint = hashlib.sha256(json_bytes([
            {'name': row[NAME], 'phone': '0912345678', 'email': row[EMAIL]}, self.campus.pk, 'TT', None, None,
            [legacy_lesson],
        ])).hexdigest()
        self.assertEqual(Payment.objects.get().DataJSON['import_fingerprint'], legacy_fingerprint)
        self.assertEqual(self.preview(row)['summary']['already_imported'], 1)
        self.assertEqual(self.preview({**row, ORIGINAL: 1000, COACH_FEE: 0, ADDON_FEE: 0})['order_results'][0]['code'],
                         'source_order_conflict')

        zero = self.preview({**row, KEY: 'ZERO', DAY: self.day + timedelta(days=1), ORIGINAL: 1000, COACH_FEE: 0, ADDON_FEE: 0})
        lesson, = zero['order_results'][0]['lesson_amounts']
        self.assertEqual((lesson['course_fee'], lesson['coach_fee'], lesson['addon_fee']), (1000, 0, 0))
        self.assertEqual(self.commit(zero)['summary']['created'], 1)
        reservation = Payment.objects.get(DataJSON__source_order_number='ZERO').reservation_group.reservations.get()
        self.assertEqual(reservation.addon_fee, 0)
        self.assertEqual(reservation.bookings.get().fee_snapshot, {'course': 1000, 'coach': 0, 'coach_fee_known': True, 'addon': 0})

    def test_fee_split_validates_explicit_original_and_nonnegative_whole_values(self):
        for changes, column, code in (
            ({COACH_FEE: 0}, ORIGINAL, 'required'),
            ({ADDON_FEE: 0}, ORIGINAL, 'required'),
            ({ORIGINAL: 1000, COACH_FEE: 400, ADDON_FEE: 601}, ADDON_FEE, 'fee_split_exceeds_original'),
            ({ORIGINAL: 1000, COACH_FEE: -1}, COACH_FEE, 'invalid_value'),
            ({ORIGINAL: 1000, ADDON_FEE: 5.25}, ADDON_FEE, 'invalid_value'),
            ({ORIGINAL: 1000, ADDON_FEE: 100, DISCOUNT: 1001}, DISCOUNT, 'lesson_price_conflict'),
        ):
            with self.subTest(changes=changes):
                preview = self.preview(self.row(**changes))
                self.assertEqual(preview['summary']['committable'], 0)
                self.assertIn((code, column), [(item['code'], field) for item in preview['row_results'] for field in item['columns']])
        self.assertFalse(ReservationGroup.objects.exists())

    def test_imported_split_and_photo_note_preserve_agreed_total_and_actual_payment(self):
        self.flags(order_refund_charge_enabled=True)
        self.price_gap_bank()
        coach = self.coach()
        main = self.price_gap_row(**{COACH: coach.pk, COACH_FEE: 200, ADDON_FEE: 300})
        addon = {KEY: '0001', TEMPLATE: '攝影相簿', LESSON_NOTE: '隨單加購'}
        preview = self.preview(main, addon)
        lesson, = preview['order_results'][0]['lesson_amounts']
        self.assertEqual(lesson, {'row_number': 3, 'course_fee': 1000, 'coach_fee': 200, 'addon_fee': 300,
                                  'expected_amount': 1300, 'amount': 1000, 'balance_amount': 300})
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        group = ReservationGroup.objects.get()
        reservation = group.reservations.get()
        booking = reservation.bookings.get()
        payment = group.payments.get()
        self.assertEqual((reservation.course_fee, reservation.coach_fee, reservation.addon_fee), (1000, 200, 300))
        self.assertEqual((reservation.total_fee, reservation.payment_amount, payment.DataJSON['amount']), (1500, 1300, 1000))
        self.assertEqual((reservation.preferred_coach_id, reservation.is_preferred_coach), (coach.pk, False))
        self.assertIn('攝影相簿', payment.DataJSON['import_lesson_notes'][str(booking.pk)])
        self.assertEqual(booking.fee_snapshot, {'course': 1000, 'coach': 200, 'coach_fee_known': True, 'addon': 300})
        revision = group.revisions.get()
        self.assertEqual(revision.snapshot['reservations'][0]['addon_fee'], 300)
        self.assertEqual(revision.snapshot['reservations'][0]['bookings'][0]['fee_snapshot'], booking.fee_snapshot)
        self.assertEqual(group.amendments.get().balance_amount, 300)
        detail = self.hq.get(f'/api/admin/snowland/orders/{group.pk}/').data['data']['reservations'][0]
        self.assertEqual((detail['course_fee'], detail['coach_fee'], detail['addon_fee']), (1000, 200, 300))
        self.assertEqual(self.preview(main, addon)['summary']['already_imported'], 1)
        self.assertEqual(self.preview({**main, ADDON_FEE: 301}, addon)['order_results'][0]['code'], 'source_order_conflict')

    def amendment_draft(self, reservation, **changes):
        booking = reservation.bookings.get()
        return {'changes': [{
            'reservation_id': reservation.pk, 'courses': [{
                'booking_id': booking.pk, 'template_id': booking.course_template_id, 'date': str(booking.date),
                'start_time': '09:00', 'end_time': '12:00',
            }], **changes,
        }]}

    def test_imported_known_coach_fee_reprices_only_net_difference_after_preserving_quote(self):
        self.flags(order_refund_charge_enabled=True)
        self.price_gap_bank(is_default=True)
        self.commit(self.preview(self.price_gap_row(**{PEOPLE: 1, ABILITY: 'level1', NAMES: '學員一', COACH_FEE: 200, ADDON_FEE: 300})))
        group = ReservationGroup.objects.get()
        reservation = group.reservations.get()
        root = f'/api/admin/snowland/orders/{group.pk}/'
        coach, next_coach = self.coach(), self.coach()
        Coach.objects.filter(pk__in=[coach.pk, next_coach.pk]).update(customer_selectable=True)
        ResortFee.objects.create(resort=self.resort, fee_type='coach_general', price=700)
        outstanding = group.amendments.get()
        for target, reprice, difference in ((coach, False, 0), (next_coach, True, 500)):
            draft = self.amendment_draft(reservation, is_preferred_coach=True, preferred_coach_id=target.pk,
                                         reprice_coach_fee=reprice)
            preview = self.hq.post(root + 'amendment-quote/', draft, format='json')
            self.assertEqual(preview.status_code, 200, preview.data)
            quote = preview.data['data']
            self.assertEqual((quote['previous_total'], quote['difference_amount']), (1300, difference))
            item, = quote['items']
            self.assertEqual(item['addon_fee'], 300)
            if reprice:
                self.assertEqual(item['coach_fee_change'], {'previous_fee': 200, 'new_fee': 700, 'difference_amount': 500})
            else:
                self.assertEqual(quote['preserved_balances'], [{'amount': 300, 'currency': 'TWD'}])
            response = self.hq.post(root + 'amendment-confirm/', {
                **draft, 'quote_token': quote['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA 更換教練', 'confirmed': True,
            }, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            outstanding.refresh_from_db()
            self.assertEqual(outstanding.status, 'superseded' if reprice else 'topup_due')
        reservation.refresh_from_db()
        self.assertEqual((reservation.course_fee, reservation.coach_fee, reservation.addon_fee,
                          reservation.total_fee, reservation.payment_amount), (1000, 700, 300, 2000, 1800))
        self.assertEqual(reservation.bookings.get().fee_snapshot, {'course': 1000, 'coach': 700, 'coach_fee_known': True, 'addon': 300})
        self.assertEqual(group.payments.get().DataJSON['amount'], 1000)

    def test_unknown_imported_coach_fee_blocks_opt_in_including_legacy_snapshot(self):
        self.commit(self.preview(self.row(**{PEOPLE: 1, ABILITY: 'level1', NAMES: '學員一'})))
        reservation = Reservation.objects.get()
        booking = reservation.bookings.get()
        coach = self.coach()
        Coach.objects.filter(pk=coach.pk).update(customer_selectable=True)
        root = f'/api/admin/snowland/orders/{reservation.group_id}/'
        for snapshot in (booking.fee_snapshot, {'course': 1000, 'coach': 0}):
            Booking.objects.filter(pk=booking.pk).update(fee_snapshot=snapshot)
            options = self.hq.get(root + 'amendment-options/')
            self.assertFalse(options.data['data']['items'][0]['coach_fee_known'])
            draft = self.amendment_draft(reservation, is_preferred_coach=True, preferred_coach_id=coach.pk)
            response = self.hq.post(root + 'amendment-quote/', draft, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data']['difference_amount'], 0)
            draft['changes'][0]['reprice_coach_fee'] = True
            response = self.hq.post(root + 'amendment-quote/', draft, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('原指定費金額未知', str(response.data))

    def test_imported_addon_survives_date_people_and_removal_quotes(self):
        self.template.max_capacity = 3
        self.template.save(update_fields=['max_capacity'])
        self.commit(self.preview(self.row(**{ORIGINAL: 1000, COACH_FEE: 100, ADDON_FEE: 300})))
        reservation = Reservation.objects.get()
        booking = reservation.bookings.get()
        root = f'/api/admin/snowland/orders/{reservation.group_id}/'
        draft = self.amendment_draft(reservation)
        change, = draft['changes']
        course, = change['courses']
        for edits in ({'courses': [{**course, 'date': str(self.day + timedelta(days=1))}]}, {'number_of_people': 3}):
            preview = self.hq.post(root + 'amendment-quote/', {'changes': [{**change, **edits}]}, format='json')
            self.assertEqual(preview.status_code, 200, preview.data)
            item, = preview.data['data']['items']
            self.assertEqual(item['new_amount'], item['course_fee'] + 100 + 300)
            self.assertEqual(item['courses'][0]['fee_snapshot']['addon'], 300)

        second = Booking.objects.create(reservation=reservation, course_template=self.template,
                                        date=self.day + timedelta(days=2), start_time=time(9), end_time=time(12),
                                        fee_snapshot={'course': 1000, 'coach': 0, 'coach_fee_known': True})
        reservation.course_fee += 1000
        reservation.save()
        draft = {'changes': [{**change, 'removed_booking_ids': [booking.pk],
                              'courses': [{**course, 'booking_id': second.pk, 'date': str(second.date)}]}]}
        preview = self.hq.post(root + 'amendment-quote/', draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertEqual(quote['new_total'], 1300)
        self.assertEqual(quote['items'][0]['courses'][0]['fee_snapshot']['addon'], 300)
        confirmed = self.hq.post(root + 'amendment-confirm/', {
            **draft, 'quote_token': quote['quote_token'], 'request_key': str(uuid4()),
            'reason': 'QA 移除堂次', 'confirmed': True,
        }, format='json')
        self.assertEqual(confirmed.status_code, 201, confirmed.data)
        reservation.refresh_from_db()
        self.assertEqual((reservation.addon_fee, reservation.payment_amount), (300, 1300))
        self.assertEqual(reservation.bookings.live().get().fee_snapshot['addon'], 300)

    def assert_imported_price_gap(self, row, *, status, balance):
        preview = self.preview(row)
        self.assertEqual(preview['summary']['committable'], 0)
        self.assertEqual(preview['summary']['errors'], 0)
        order = preview['order_results'][0]
        self.assertEqual(order['price_gap'], {'expected_amount': 1300, 'balance_amount': balance})
        self.assertEqual((order['amount'], order['reported_amount'], order['amount_difference']), (row[FEE], row[FEE], 0))
        warnings = {issue['code']: issue['message_zh'] for issue in order['issues'] if issue['level'] == 'warning'}
        self.assertIn(f'Q 實收 {row[FEE]:,} 元', warnings['lesson_price_gap'])
        direction = '待補款' if balance > 0 else '待退款'
        self.assertIn(f'{direction} {abs(balance):,} 元', warnings['order_price_gap'])

        result = self.commit(preview)
        self.assertEqual(result['summary']['created'], 1)
        group = ReservationGroup.objects.get(pk=result['commit_results'][0]['order_id'])
        reservation = group.reservations.get()
        self.assertEqual((reservation.course_fee, reservation.discount_amount, reservation.payment_amount), (1500, 200, 1300))
        self.assertEqual(group.currency_snapshot['base_amount'], 1300)
        payment = group.payments.get()
        self.assertEqual((payment.status, payment.DataJSON['amount']), ('paid', row[FEE]))
        self.assertEqual(received_settlement_summary(group)['amount'], row[FEE])
        self.assertEqual(available_refund(group, payment, 'TWD'), row[FEE])
        amendment = group.amendments.get()
        self.assertEqual(amendment.status, status)
        self.assertEqual((amendment.previous_total, amendment.new_total), (row[FEE], 1300))
        self.assertEqual((amendment.difference_amount, amendment.balance_amount), (balance, balance))
        self.assertEqual((amendment.reason, amendment.created_by), ('匯入差額', self.actor))
        self.assertEqual(amendment.revision.change_type, 'create')
        self.assertEqual(amendment.request_fingerprint, payment.DataJSON['import_fingerprint'])
        self.assertEqual(amendment.currency_snapshot, {})

        root = '/api/admin/snowland/orders/'
        detail = self.hq.get(f'{root}{group.pk}/')
        listing = self.hq.get(root)
        balances = self.hq.get(f'{root}{group.pk}/amendment-balances/')
        for response in (detail, listing, balances):
            self.assertEqual(response.status_code, 200)
        listed_order, = listing.data['data']['list']
        for serialized in (listed_order, detail.data['data']):
            self.assertEqual(serialized['amendment_balance'], {'amount': balance, 'statuses': [status]})
            self.assertEqual(serialized['received_settlement']['amount'], row[FEE])
        item, = balances.data['data']['items']
        self.assertEqual((item['id'], item['balance_amount'], item['status']), (amendment.pk, balance, status))
        return preview, result, group, payment, amendment

    def test_underpaid_import_creates_topup_and_freezes_account(self):
        self.flags(order_refund_charge_enabled=True)
        account = self.price_gap_bank()
        posting_date = timezone.localdate() - timedelta(days=1)
        row = self.price_gap_row(**{POSTED: posting_date, BANK_LAST_FIVE: '01234'})
        preview, result, group, payment, amendment = self.assert_imported_price_gap(row, status='topup_due', balance=300)
        self.assertEqual((payment.payment_method, payment.bank_posted_date, payment.bank_account), ('TT', posting_date, '01234'))
        self.assertEqual(amendment.bank_snapshot['account_number'], 'QA-TWD-001')
        self.assertNotIn('QA-TWD-001', json.dumps(preview))
        account.account_number = 'QA-TWD-002'
        account.save(update_fields=['account_number'])
        amendment.refresh_from_db()
        self.assertEqual(amendment.bank_snapshot['account_number'], 'QA-TWD-001')
        self.assertEqual(self.commit(preview)['commit_results'], result['commit_results'])
        duplicate = self.preview(row)['order_results'][0]
        self.assertEqual(duplicate['status'], 'error')
        self.assertIn('source_order_conflict', [item['code'] for item in duplicate['issues']])
        changed = self.preview({**row, ORIGINAL: 1600})
        self.assertEqual(changed['order_results'][0]['code'], 'source_order_conflict')
        self.assertEqual(ReservationGroup.objects.count(), 1)
        self.assertEqual(group.amendments.count(), 1)
        workflow_url = f'/api/admin/snowland/orders/{group.pk}/amendment-workflow/'
        self.assertEqual(self.hq.get(workflow_url, {'amendment_id': amendment.pk}).status_code, 403)
        _, operator = self.client_for('import-charge-operator', 'hq_admin', grants=['order_payments', 'order_charge_operate'])
        link = operator.get(workflow_url, {'amendment_id': amendment.pk})
        self.assertEqual(link.status_code, 200)
        self.assertTrue(link.data['data']['path'].endswith(f'#amendment-{amendment.pk}'))

    def test_overpaid_import_creates_refund_without_a_collection_account(self):
        self.flags(order_refund_charge_enabled=True)
        row = self.price_gap_row(**{FEE: 1800, RECEIVED: 1800, METHOD: 'credit_card'})
        _, _, _, payment, amendment = self.assert_imported_price_gap(row, status='refund_account_due', balance=-500)
        self.assertEqual(payment.payment_method, 'credit_card')
        self.assertEqual(amendment.bank_snapshot, {})

    def test_price_gaps_net_to_zero_without_an_amendment(self):
        first = self.price_gap_row(**{RECEIVED: 2000})
        second = self.price_gap_row(**{DAY: self.day + timedelta(days=1), ORIGINAL: 700, DISCOUNT: None, RECEIVED: None})
        preview = self.preview(first, second)
        self.assertEqual(preview['summary']['committable'], 0)
        order = preview['order_results'][0]
        self.assertEqual(order['price_gap'], {'expected_amount': 2000, 'balance_amount': 0})
        self.assertEqual([item['code'] for item in order['issues'] if item['level'] == 'warning'].count('lesson_price_gap'), 2)
        self.assertIn('各堂差額互抵', next(item['message_zh'] for item in order['issues'] if item['code'] == 'order_price_gap'))
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        group = ReservationGroup.objects.get()
        self.assertFalse(group.amendments.exists())
        self.assertIsNone(received_settlement_summary(group))
        self.assertEqual(group.payments.get().DataJSON['amount'], 2000)

    def test_price_gaps_reject_invalid_amounts_and_unverified_receipts(self):
        self.flags(order_refund_charge_enabled=True)
        self.price_gap_bank()
        cases = (
            ({FEE: -1}, 'invalid_value', FEE),
            ({FEE: '未收'}, 'invalid_value', FEE),
            ({FEE: '=1000'}, 'invalid_cell', FEE),
            ({FEE: '10%'}, 'invalid_value', FEE),
            ({FEE: 2_147_483_648}, 'invalid_value', FEE),
            ({ORIGINAL: '未定'}, 'invalid_value', ORIGINAL),
            ({ORIGINAL: -1}, 'invalid_value', ORIGINAL),
            ({ORIGINAL: 2_147_483_648}, 'invalid_value', ORIGINAL),
            ({DISCOUNT: 1600}, 'lesson_price_conflict', DISCOUNT),
            ({RECEIVED: 999}, 'received_total_mismatch', RECEIVED),
            ({RECEIVED: None}, 'price_gap_receipt_required', RECEIVED),
        )
        for changes, code, column in cases:
            with self.subTest(code=code, column=column, value=tuple(changes.values())):
                preview = self.preview(self.price_gap_row(**changes))
                self.assertEqual(preview['summary']['committable'], 0)
                self.assertTrue(any(item['code'] == code and item['level'] == 'error' and column in item['columns']
                                    for item in preview['row_results']))
        self.assertFalse(ReservationGroup.objects.exists())

    def test_price_gap_rejects_conflicting_ab_and_totals_outside_order_limits(self):
        first = self.price_gap_row(**{RECEIVED: 2000})
        later = self.price_gap_row(**{DAY: self.day + timedelta(days=1), RECEIVED: 1000})
        self.assertEqual(self.preview(first, later)['order_results'][0]['code'], 'order_field_conflict')
        later[RECEIVED] = None
        later[ORIGINAL] = 2_147_483_647
        self.assertEqual(self.preview(first, later)['order_results'][0]['code'], 'invalid_expected_total')
        self.assertEqual(self.preview(self.price_gap_row(**{FEE: 0, RECEIVED: 0}))['order_results'][0]['code'], 'invalid_total')

    def test_import_still_rejects_explicit_foreign_currency(self):
        row = self.price_gap_row(**{'付款幣別': 'JPY'})
        response = self.preview_response(xlsx([row], header=HEADERS + ('付款幣別',)))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 'invalid_header')
        preview = self.preview(self.price_gap_row(**{FEE: 'JPY 1000', RECEIVED: 'JPY 1000'}))
        self.assertEqual(preview['order_results'][0]['status'], 'error')
        self.assertEqual(preview['summary']['committable'], 0)

    def test_price_gap_requires_workflow_and_a_usable_twd_account_for_topup(self):
        row = self.price_gap_row()
        for amounts in ({}, {FEE: 1800, RECEIVED: 1800}):
            preview = self.preview({**row, **amounts})
            self.assertEqual(preview['order_results'][0]['code'], 'price_gap_workflow_disabled')
        self.flags(order_refund_charge_enabled=True)
        self.price_gap_bank(currency='JPY')
        self.assertEqual(self.preview(row)['order_results'][0]['code'], 'price_gap_bank_required')
        self.price_gap_bank(account_holder=' ')
        self.assertEqual(self.preview(row)['order_results'][0]['code'], 'price_gap_bank_required')

    def test_confirmation_rechecks_account_and_workflow_settings(self):
        self.flags(order_refund_charge_enabled=True)
        bank = self.price_gap_bank()
        row = self.price_gap_row()
        preview = self.preview(row)
        bank.is_active = False
        bank.save(update_fields=['is_active'])
        self.assertEqual(self.review(preview, 'confirm', 3)['order_results'][0]['code'], 'price_gap_bank_required')
        preview = self.preview({**row, FEE: 1800, RECEIVED: 1800})
        self.flags(order_refund_charge_enabled=False)
        self.assertEqual(self.review(preview, 'confirm', 3)['order_results'][0]['code'], 'price_gap_workflow_disabled')
        self.assertFalse(ReservationGroup.objects.exists())

    def test_amendment_write_failure_rolls_back_entire_imported_order(self):
        self.flags(order_refund_charge_enabled=True)
        self.price_gap_bank()
        row = self.price_gap_row()
        preview = self.preview(row)
        with patch('booking.order_import.service.OrderAmendment.objects.create', side_effect=IntegrityError):
            result = self.commit(preview)
        self.assertEqual(result['order_results'][0]['code'], 'write_failed')
        for model in (ReservationGroup, Reservation, Booking, Payment, OrderRevision, OrderAmendment, ClientMemberProfile):
            self.assertFalse(model.objects.exists(), model.__name__)
        self.assertFalse(User.objects.filter(email=row[EMAIL]).exists())
        self.assertEqual(self.commit(self.preview(row))['summary']['created'], 1)
        self.assertEqual(OrderAmendment.objects.count(), 1)

    def test_coach_payment_token_and_later_contact_campus_use_first_row(self):
        Campus.objects.create(client=self.tenant, name='另一校區', code='other')
        preview = self.preview(self.row(**{MARKETING: '虛構來源', FEE: 900, RECEIVED: 1900}), self.row(**{
            COACH: 'Ｃａｓｈ', CAMPUS: 'other', PHONE: '0900-000-000', NAME: '虛構後列',
            EMAIL: 'different@example.test', MARKETING: '虛構後列來源', DAY: self.day + timedelta(days=1),
        }))
        warnings = {item['code']: item for item in preview['row_results'] if item['level'] == 'warning'}
        self.assertEqual(set(warnings), {'coach_pending', 'use_first_campus', 'use_first_contact', 'price_mismatch'})
        self.assertEqual(warnings['use_first_contact']['columns'], [NAME, PHONE, EMAIL, MARKETING])
        self.assertEqual(warnings['coach_pending']['row_number'], 4)
        self.assertIn('已視為不指定', warnings['coach_pending']['message_zh'])
        for code in ('use_first_campus', 'use_first_contact'):
            self.assertEqual(warnings[code]['row_number'], 4)
            self.assertIn('首列（第 3 列）', warnings[code]['message_zh'])
        self.assertEqual(preview['summary']['committable'], 0)
        result = self.commit(preview)
        self.assertEqual(result['summary']['created'], 1)
        for payload in (preview, result):
            audit = json.dumps(payload, ensure_ascii=False)
            for private in ('0912345678', '0900-000-000', '不同姓名', '虛構後列', 'different@example.test'):
                self.assertNotIn(private, audit)
        group = ReservationGroup.objects.get()
        self.assertEqual((group.campus, group.marketing_source), (self.campus, '虛構來源'))
        self.assertEqual(group.booking_contact, {'name': '買家姓名', 'phone': '0912345678', 'email': 'import@example.com'})
        self.assertEqual(group.payments.get().payment_method, 'TT')
        lesson = group.reservations.order_by('pk').last()
        self.assertEqual(lesson.status, 'manual_assignment_needed')
        self.assertIsNone(lesson.preferred_coach)
        self.assertEqual(lesson.bookings.count(), 2)
        self.assertFalse(lesson.bookings.filter(is_scheduled=True).exists())

    def test_cross_campus_and_unresolved_campus_remain_blocked(self):
        other = Campus.objects.create(client=self.tenant, name='另一校區', code='other')
        resort = Resorts.objects.create(client=self.tenant, name='other-snow', display_name='另校雪場')
        other.resorts.add(resort)
        self.template.resorts.add(resort)
        preview = self.preview(
            self.row(), self.row(**{CAMPUS: 'other', RESORT: resort.name}),
            self.row(**{KEY: 'unknown'}), self.row(**{KEY: 'unknown', CAMPUS: '拼錯校區', DAY: self.day + timedelta(days=1)}),
        )
        error = next(issue for issue in preview['row_results'] if issue['code'] == 'order_campus_conflict')
        self.assertIn('拆單', error['message_zh'])
        self.assertEqual(preview['summary']['blocked_orders'], 2)
        self.assertEqual(self.commit(preview)['summary']['created'], 0)
        self.assertFalse(ReservationGroup.objects.exists())

    def test_aliases_unambiguous_formats_and_missing_time_are_normalized(self):
        alias = self.row(**{
            CAMPUS: ' Ｊ Ｐ ', RESORT: ' 測試　雪場 ', TEMPLATE: '單板 /私人課／上 午',
            PAID: '已收清', METHOD: '匯款轉帳', LANGUAGE: '廣東話', ABILITY: 'ＬＶ０：１；等級１：１',
            DAY: f'{self.day.year}年{self.day.month}月{self.day.day}日', START: '９：００', END: None,
            PHONE: '（０９１２）３４５－６７８', FEE: '１，０００',
        })
        result = self.preview(alias)
        issues = result['row_results']
        self.assertEqual({item['code'] for item in issues}, {'choice_normalized', 'time_format_normalized', 'session_time_completed'})
        self.assertEqual({tuple(item['columns']) for item in issues}, {(PAID,), (METHOD,), (LANGUAGE,), (DAY,), (START,), (END,)})
        self.assertEqual(result['summary']['warning_orders'], 1)
        self.assertEqual(result['summary']['committable'], 1)
        self.assertNotIn('０９１２', json.dumps(result, ensure_ascii=False))
        self.assertEqual(self.commit(result)['summary']['created'], 1)
        group = ReservationGroup.objects.get()
        lesson = group.reservations.get()
        booking = lesson.bookings.get()
        self.assertEqual((group.campus, group.booking_contact['phone']), (self.campus, '0912345678'))
        self.assertEqual((lesson.resort, lesson.language, lesson.ability_level_counts), (self.resort, 'yue', {'no_exp': 1, 'level1': 1}))
        self.assertEqual((booking.date, booking.start_time, booking.end_time), (self.day, time(9), time(12)))
        payment = group.payments.get()
        self.assertEqual((payment.payment_method, payment.status, payment.DataJSON['amount']), ('TT', 'paid', 1000))

    def test_single_time_endpoint_requires_a_unique_enabled_window(self):
        CourseSession.objects.create(template=self.template, start_time=time(9), end_time=time(13))
        CourseSession.objects.create(template=self.template, start_time=time(8), end_time=time(12), is_active=False)
        preview = self.preview(
            self.row(**{KEY: 'ambiguous', END: None}),
            self.row(**{KEY: 'both-missing', START: None, END: None}),
            self.row(**{KEY: 'whole-minute', START: None, END: '12:00:00'}),
        )
        self.assertEqual([item['status'] for item in preview['order_results']], ['error', 'error', 'ready'])
        self.assertEqual(preview['row_results'][-1]['code'], 'session_time_completed')
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        self.assertEqual(ReservationGroup.objects.get().reservations.get().bookings.get().start_time, time(9))

    def test_nonessential_equipment_and_marketing_stay_blank_for_staff(self):
        for index, (equipment, marketing) in enumerate((
            ('加購協助時間', '訊' * 61), ('未定方案', '不知道'), ('選' * 61, 123),
        ), start=1):
            with self.subTest(index=index):
                result = self.preview(self.row(**{
                    KEY: f'optional-{index}', DAY: self.day + timedelta(days=index),
                    EQUIPMENT: equipment, MARKETING: marketing,
                }))
                codes = {'equipment_pending', 'marketing_pending'} | ({'price_mismatch'} if index == 1 else set())
                self.assertEqual({item['code'] for item in result['row_results']}, codes)
                if index == 1:
                    self.assertIn('由行政另排', next(item['message_zh'] for item in result['row_results'] if item['code'] == 'equipment_pending'))
                self.assertNotIn('訊' * 61, json.dumps(result, ensure_ascii=False))
                self.assertEqual(self.commit(result)['summary']['created'], 1)
                group = ReservationGroup.objects.latest('pk')
                self.assertEqual(group.marketing_source, '')
                reservation = group.reservations.get()
                self.assertEqual(reservation.equipment, 'purchaseAssistanceTime' if index == 1 else None)
                self.assertEqual(reservation.need_equipment, index == 1)

    def test_catalog_error_suggests_unique_candidate_without_assigning_it(self):
        for column, value, candidate in (
            (CAMPUS, '測試校', self.campus.name), (RESORT, '測試雪', self.resort.display_name),
            (TEMPLATE, '私人課／上', str(self.template.pk)),
        ):
            with self.subTest(column=column):
                result = self.preview(self.row(**{column: value}))
                hint = next(item for item in result['row_results'] if item['columns'] == [column])
                self.assertIn(f'照填「{candidate}」', hint['message_zh'])
                self.assertEqual(hint['level'], 'error')
                self.assertEqual(self.commit(result)['summary']['created'], 0)
        Campus.objects.create(client=self.tenant, name='測試校區', code='second')
        duplicate = self.preview(self.row(**{CAMPUS: '測試校區'}))
        self.assertNotIn('照填', duplicate['row_results'][0]['message_zh'])
        self.assertFalse(ReservationGroup.objects.exists())

    def test_addon_leaves_a_note_without_creating_a_lesson_or_changing_funds(self):
        addon = {KEY: '0001', TEMPLATE: '攝影相簿', LESSON_NOTE: '隨單加購', FEE: 0}
        main = self.row(**{RECEIVED: 1000, LESSON_NOTE: '第一組'})
        preview = self.preview(main, addon)
        order, = preview['order_results']
        self.assertEqual((order['source_rows'], order['lessons'], order['amount'], order['amount_difference']), (2, 1, 1000, 0))
        warning, = order['issues']
        self.assertEqual((warning['code'], warning['row_number'], warning['level']), ('addon_pending', 4, 'warning'))
        self.assertIn('加購金額（台幣）', warning['message_zh'])
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        group = ReservationGroup.objects.get()
        payment = group.payments.get()
        self.assertEqual((payment.DataJSON['amount'], group.currency_snapshot['base_amount']), (1000, 1000))
        lesson = group.reservations.get()
        booking = lesson.bookings.get()
        self.assertEqual(lesson.members.count(), 2)
        self.assertIn('第一組\n第 4 列隨單加購，待後台補記', payment.DataJSON['import_lesson_notes'][str(booking.pk)])
        self.assertIn('第 4 列隨單加購，待後台補記', group.revisions.get().reason)
        self.assertEqual(self.preview(main, addon)['summary']['already_imported'], 1)
        addon[TEMPLATE] = '另一個攝影相簿'
        self.assertEqual(self.preview(main, addon)['order_results'][0]['code'], 'source_order_conflict')

    def test_addon_with_no_main_no_reconciled_total_or_independent_details_is_blocked(self):
        for overrides, expected in (
            ({}, 'addon_total_unverified'),
            ({FEE: 200}, 'addon_has_details'),
            ({ADDON_FEE: 200}, 'addon_has_details'),
            ({DAY: self.day, START: time(9)}, 'addon_has_details'),
            ({LESSON_NOTE: '非隨單加購'}, 'unmatched_addon'),
        ):
            with self.subTest(expected=expected):
                main = self.row(**{RECEIVED: None if not overrides else 1000})
                addon = {KEY: '0001', TEMPLATE: '攝影相簿', LESSON_NOTE: '隨單加購', **overrides}
                preview = self.preview(main, addon)
                self.assertIn(expected, {item['code'] for item in preview['row_results'] if item['level'] == 'error'})
                self.assertEqual(self.commit(preview)['summary']['created'], 0)
        orphan = {field: value for field, value in self.row().items() if field in (KEY, NAME, PHONE, EMAIL, CAMPUS, PAID, METHOD)}
        orphan.update({TEMPLATE: '攝影相簿', NOTE: '隨單加購', RECEIVED: 1000})
        preview = self.preview(orphan)
        self.assertEqual(preview['order_results'][0]['code'], 'addon_no_main')
        self.assertEqual(self.commit(preview)['summary']['created'], 0)
        self.assertFalse(ReservationGroup.objects.exists())

    def test_paid_photo_requires_reconciling_receipts_on_the_main_lesson(self):
        first = self.row(**{FEE: 1521, ORIGINAL: 1690, DISCOUNT: -169, RECEIVED: 4242})
        second = self.row(**{DAY: self.day + timedelta(days=1), FEE: 1521, ORIGINAL: 2890, DISCOUNT: -169})
        note_row = {KEY: '0001', TEMPLATE: '攝影相簿', LESSON_NOTE: '隨單加購'}
        for rows, code in (
            ([first, second, note_row], 'addon_total_unverified'),
            ([first, second, {**note_row, FEE: 1200}], 'addon_has_details'),
            ([first, second], 'received_total_mismatch'),
        ):
            with self.subTest(code=code):
                preview = self.preview(content=xlsx(rows, header=HEADERS[:-2]))
                self.assertEqual(preview['summary']['committable'], 0)
                error = next(item for item in preview['row_results'] if item['code'] == code)
                self.assertEqual(error['level'], 'error')
                for field in ('Y 原價', 'AE', 'Q 實收', '首列 AB'):
                    self.assertIn(field, error['message_zh'])
        self.assertFalse(Payment.objects.exists())
        preview = self.preview(first, {**second, FEE: 2721, ADDON_FEE: 1200}, note_row)
        order, = preview['order_results']
        self.assertEqual((order['status'], order['lessons'], order['amount'], order['expected_amount']),
                         ('ready', 2, 4242, 4242))
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        group = ReservationGroup.objects.get()
        self.assertEqual(group.payments.get().DataJSON['amount'], 4242)
        self.assertEqual(group.reservations.get(bookings__date=second[DAY]).addon_fee, 1200)
        self.assertFalse(OrderAmendment.objects.exists())

    def test_first_row_and_money_fields_reject_missing_data_conflicts_or_unpaid(self):
        bad_orders = []
        for index, field in enumerate((NAME, PHONE, EMAIL, CAMPUS, PAID, METHOD)):
            key = f'missing-{index}'
            bad_orders.extend([
                self.row(**{KEY: key, field: None}),
                self.row(**{KEY: key, DAY: self.day + timedelta(days=1)}),
            ])
        for index, changes in enumerate((
            {PAID: '部分付款'}, {METHOD: '現金'}, {FEE: 0}, {FEE: 2_147_483_648},
            {EMAIL: 'broken'}, {PEOPLE: 3, NAMES: None},
        )):
            bad_orders.append(self.row(**{KEY: f'invalid-{index}', **changes}))
        for index, (field, first_value, second_value) in enumerate((
            (PAID, '已付款', '未付款'), (METHOD, '匯款', '信用卡'), (BANK_LAST_FIVE, '00123', '01234'),
            (POSTED, date.today() - timedelta(days=1), date.today()), (RECEIVED, 2000, 1000),
        )):
            key = f'conflict-{index}'
            bad_orders.extend([
                self.row(**{KEY: key, field: first_value}),
                self.row(**{KEY: key, field: second_value, DAY: self.day + timedelta(days=1)}),
            ])
        preview = self.preview(*bad_orders)
        self.assertEqual(preview['summary']['blocked_orders'], 17)
        self.assertTrue(all(order['status'] == 'error' for order in preview['order_results']))
        self.assertEqual(self.commit(preview)['summary']['created'], 0)
        self.assertFalse(ReservationGroup.objects.exists())

    def test_member_conflicts_do_not_create_orders(self):
        User.objects.create_user('anonymous-inactive', email='disabled@example.test', is_active=False)
        User.objects.create_user('anonymous-a', email='ambiguous@example.test')
        User.objects.create_user('anonymous-b', email='ambiguous@example.test')
        preview = self.preview(
            self.row(**{KEY: 'disabled', EMAIL: 'disabled@example.test'}),
            self.row(**{KEY: 'duplicate-member', EMAIL: 'ambiguous@example.test'}),
        )
        self.assertEqual([item['code'] for item in preview['row_results']], ['member_conflict', 'member_conflict'])
        self.assertEqual(self.commit(preview)['summary']['created'], 0)
        self.assertFalse(ReservationGroup.objects.exists())

    def test_capacity_limits_check_minimum_pricing_and_template_fallback(self):
        self.template.minimum_group_size = 2
        self.template.save(update_fields=['minimum_group_size'])
        for people, expected_maximum in ((1, 3), (4, 3), (3, 2)):
            with self.subTest(people=people, maximum=expected_maximum):
                if expected_maximum == 2:
                    self.template.pricing_options.update(is_active=False)
                    self.template.max_capacity = 2
                    self.template.save(update_fields=['max_capacity'])
                preview = self.preview(self.row(**{PEOPLE: people, ABILITY: '等級 1', NAMES: None}))
                issue, = preview['order_results'][0]['issues']
                self.assertEqual(issue['code'], 'people_limit')
                self.assertIn(f'至 {expected_maximum} 人', issue['message_zh'])
                self.assertEqual(self.commit(preview)['summary']['created'], 0)
        self.template.minimum_student_level = 'level2'
        self.template.save(update_fields=['minimum_student_level'])
        preview = self.preview(self.row(**{ABILITY: '等級 1'}))
        self.assertEqual(preview['order_results'][0]['code'], 'ability_limit')
        self.assertEqual(self.commit(preview)['summary']['created'], 0)
        self.assertFalse(ReservationGroup.objects.exists())

    def test_explicit_coaches_without_campus_or_course_qualification_are_blocked(self):
        outside = self.coach()
        outside.campuses.clear()
        unqualified = Coach.objects.create(client=self.tenant, name='虛構待考教練', languages=['zh'], availability_status='active')
        unqualified.campuses.add(self.campus)
        CoachResort.objects.create(coach=unqualified, resort=self.resort, assignment_score=1)
        preview = self.preview(self.row(**{COACH: outside.pk}), self.row(**{KEY: 'unqualified', COACH: unqualified.pk}))
        self.assertEqual([item['code'] for item in preview['order_results']], ['coach_conflict', 'coach_conflict'])
        self.assertEqual(preview['summary']['committable'], 0)
        self.assertEqual(self.commit(preview)['summary']['created'], 0)
        self.assertFalse(ReservationGroup.objects.exists())

    def test_preview_and_commit_still_require_csrf(self):
        api = APIClient(enforce_csrf_checks=True)
        api.force_authenticate(self.actor)
        content = xlsx([self.row()])
        self.assertEqual(self.preview_response(content, api=api).status_code, 403)
        preview = self.preview(content=content)
        self.assertEqual(self.commit_response(preview, api=api).status_code, 403)
        self.assertFalse(ReservationGroup.objects.exists())
        csrf = 'A' * 32
        api.cookies['csrftoken'] = csrf
        response = api.post(self.url + 'commit/', {
            'batch_id': preview['batch_id'], 'confirm': True,
        }, format='json', HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['summary']['created'], 1)

    def test_old_previews_must_be_reuploaded_under_the_current_rules(self):
        preview = self.preview(self.row())
        self.assertEqual(preview['summary']['staging_version'], 2)
        batch = OrderImportBatch.objects.get(pk=preview['batch_id'])
        batch.summary['staging_version'] = 0
        batch.save(update_fields=['summary'])
        response = self.commit_response(preview)
        self.assertEqual(response.status_code, 409)
        self.assertIn('請重新上傳', response.data['detail'])
        self.assertFalse(ReservationGroup.objects.exists())
        self.assertEqual(self.commit(self.preview(self.row()))['summary']['created'], 1)

    def test_course_matching_uses_resort_pricing_and_distinguishes_catalog_problems(self):
        self.template.resorts.clear()
        self.assertEqual(self.preview(self.row(**{TEMPLATE: '  單板 / 私人課  ／  上午 '}))['summary']['errors'], 0)
        response = self.hq.get(self.url + 'template/')
        workbook = load_workbook(io.BytesIO(b''.join(response.streaming_content)))
        self.assertIn(('時段', '09:00–12:00', '單板／私人課／上午', '測試雪場'), list(workbook['選項'].values))
        other = CourseTemplate.objects.create(course_type=self.kind, name='上午', duration_hours=3)
        other.resorts.add(self.resort)
        CourseSession.objects.create(template=other, start_time=time(10), end_time=time(13))
        self.assertEqual(self.preview(self.row())['summary']['errors'], 0)
        self.assertEqual(self.preview(self.row(**{END: time(13)}))['row_results'][0]['code'], 'unknown_session')
        CourseSession.objects.create(template=other, start_time=time(9), end_time=time(12))
        self.assertEqual(self.preview(self.row())['row_results'][0]['code'], 'course_ambiguous')
        self.assertEqual(self.preview(self.row(**{TEMPLATE: self.template.pk}))['summary']['errors'], 0)
        self.template.is_active = False
        self.template.save(update_fields=['is_active'])
        self.assertEqual(self.preview(self.row(**{TEMPLATE: self.template.pk}))['row_results'][0]['code'], 'course_inactive')
        foreign_tenant = Client.objects.create(name='另一校', internal_code='other')
        foreign_category = CourseCategory.objects.create(client=foreign_tenant, name='另一類')
        foreign_kind = CourseType.objects.create(category=foreign_category, name='另一種')
        foreign_course = CourseTemplate.objects.create(course_type=foreign_kind, name='外校課程', duration_hours=3)
        self.assertEqual(self.preview(self.row(**{TEMPLATE: foreign_course.pk}))['row_results'][0]['code'], 'course_not_found')
        different_resort = Resorts.objects.create(client=self.tenant, name='new-resort', display_name='另一雪場')
        self.campus.resorts.add(different_resort)
        self.assertEqual(self.preview(self.row(**{RESORT: different_resort.name}))['row_results'][0]['code'], 'course_not_at_resort')

    def test_photo_course_or_addon_explains_missing_data(self):
        token = '雪地攝影 / 全家福/寫真 / 滑雪攝影_1H'
        row = self.row(**{TEMPLATE: token, DAY: None, PEOPLE: None, ABILITY: None})
        self.assertEqual(self.preview(row)['row_results'][0]['code'], 'unmatched_addon')
        category = CourseCategory.objects.create(client=self.tenant, name='雪地攝影', service_type='photo')
        kind = CourseType.objects.create(category=category, name='全家福／寫真')
        photo = CourseTemplate.objects.create(course_type=kind, name='滑雪攝影_1H', duration_hours=1)
        photo.resorts.add(self.resort)
        CourseSession.objects.create(template=photo, start_time=time(9), end_time=time(10))
        row[END] = time(10)
        result = self.preview(row)['row_results']
        self.assertEqual([(item['code'], item['columns']) for item in result], [
            ('photo_fields_required', [DAY, PEOPLE, ABILITY]),
        ])
        row.update({DAY: self.day, PEOPLE: 2, ABILITY: '等級 0'})
        preview = self.preview(row)
        error = preview['row_results'][0]
        self.assertEqual((error['code'], error['level'], error['columns']), ('standalone_photo', 'error', [TEMPLATE]))
        self.assertIn('隨單加購', error['message_zh'])
        self.assertIn('堂次備註', error['message_zh'])
        self.assertEqual(self.commit(preview)['summary']['created'], 0)
        self.assertFalse(ReservationGroup.objects.exists())
        addon = {KEY: '0001', TEMPLATE: token, LESSON_NOTE: '隨單加購'}
        marked = self.preview(self.row(**{RECEIVED: 1000}), addon)
        self.assertEqual(marked['summary']['committable'], 1)
        warning, = marked['order_results'][0]['issues']
        self.assertEqual((warning['code'], warning['level']), ('addon_pending', 'warning'))

    def test_import_prefers_one_coach_for_adjacent_days_and_same_day_sessions(self):
        ranked_first, covering = self.coach(), self.coach()
        tomorrow = self.day + timedelta(days=1)
        self.occupy_coach(ranked_first, tomorrow)
        CourseSession.objects.create(template=self.template, start_time=time(13), end_time=time(16))
        result, = self.commit(self.preview(
            self.row(**{DAY: tomorrow, COACH: '不指定', FEE: 900, RECEIVED: 2900}),
            self.row(),
            self.row(**{START: time(13), END: time(16)}),
        ))['commit_results']

        self.assertEqual(result['status'], 'created')
        self.assertEqual([row['status'] for row in result['scheduling']], ['assigned'] * 3)
        self.assertNotIn('split_coaches', [issue['code'] for issue in result['issues']])
        group = ReservationGroup.objects.get(pk=result['order_id'])
        self.assertEqual(list(group.reservations.values_list('preferred_coach_id', flat=True)), [covering.pk] * 2)
        self.assertEqual(Booking.objects.filter(reservation__group=group, is_scheduled=True).count(), 3)

    def test_consecutive_lessons_group_by_source_number_not_contact(self):
        rows = [self.row(**{DAY: self.day + timedelta(days=index), KEY: f'EXT-{index}', FEE: 1000 + index})
                for index in range(3)]
        separate = self.preview(*rows)
        self.assertEqual([order['lessons'] for order in separate['order_results']], [1, 1, 1])
        merged = self.preview(
            {**rows[0], RECEIVED: 3003}, *({**row, KEY: rows[0][KEY]} for row in rows[1:]),
        )
        order, = merged['order_results']
        self.assertEqual((order['lessons'], order['amount'], order['status']), (3, 3003, 'ready'))
        self.assertEqual(self.commit(merged)['summary']['created'], 1)
        self.assertEqual(ReservationGroup.objects.get().reservations.count(), 1)

    def test_import_splits_only_the_block_without_a_common_coach_and_warns(self):
        first, second, unqualified = self.coach(), self.coach(), self.coach()
        later = self.day + timedelta(days=3)
        second_day = self.day + timedelta(days=1)
        existing = self.occupy_coach(first, second_day)
        CoachLeaveRequest.objects.create(coach=second, start_date=self.day, end_date=self.day, status='approved')
        CoachCourseLevel.objects.filter(coach=unqualified, course_type=self.kind).delete()
        result, = self.commit(self.preview(
            self.row(**{FEE: 900, RECEIVED: 3900}),
            self.row(**{DAY: second_day}),
            self.row(**{DAY: later}),
            self.row(**{DAY: later + timedelta(days=1)}),
        ))['commit_results']

        self.assertEqual(result['status'], 'created')
        warning, = [issue for issue in result['issues'] if issue['code'] == 'split_coaches']
        self.assertEqual(warning['level'], 'warning')
        self.assertIn('不同教練，請核對', warning['message_zh'])
        self.assertEqual([row['status'] for row in result['scheduling']], ['assigned'] * 4)
        group = ReservationGroup.objects.get(pk=result['order_id'])
        self.assertIn('不同教練，請核對', OrderRevision.objects.get(group=group).reason)
        assignments = list(Booking.objects.filter(reservation__group=group).order_by('date')
                           .values_list('reservation__preferred_coach_id', flat=True))
        self.assertEqual(assignments[:2], [first.pk, second.pk])
        self.assertIn(assignments[2], (first.pk, second.pk))
        self.assertEqual(assignments[2], assignments[3])
        existing.refresh_from_db()
        self.assertEqual(existing.reservation.preferred_coach_id, first.pk)
        self.assertTrue(existing.is_scheduled)

    def test_import_warns_about_split_coaches_even_across_a_date_gap(self):
        first, second = self.coach(), self.coach()
        later = self.day + timedelta(days=2)
        self.occupy_coach(first, later)
        self.occupy_coach(second, self.day)
        result, = self.commit(self.preview(
            self.row(**{FEE: 900, RECEIVED: 1900}), self.row(**{DAY: later}),
        ))['commit_results']

        self.assertEqual(result['status'], 'created')
        # Mergeable lessons are meant to share a coach (小陌 2026-12-13), so a forced split warns whatever the gap.
        self.assertIn('split_coaches', [issue['code'] for issue in result['issues']])
        bookings = Booking.objects.filter(reservation__group_id=result['order_id']).order_by('date')
        self.assertEqual(list(bookings.values_list('reservation__preferred_coach_id', flat=True)), [first.pk, second.pk])

    def test_import_overlapping_sessions_need_separate_coaches(self):
        coaches = [self.coach(), self.coach()]
        CourseSession.objects.create(template=self.template, start_time=time(10), end_time=time(13))
        result, = self.commit(self.preview(
            self.row(**{FEE: 900, RECEIVED: 1900}), self.row(**{START: time(10), END: time(13)}),
        ))['commit_results']

        self.assertEqual(result['status'], 'created')
        self.assertIn('split_coaches', [issue['code'] for issue in result['issues']])
        bookings = Booking.objects.filter(reservation__group_id=result['order_id'], is_scheduled=True)
        self.assertCountEqual(bookings.values_list('reservation__preferred_coach_id', flat=True),
                              [coach.pk for coach in coaches])

    def _check_parallel_import(self, groups, days, coaches, *, repeats=1):
        self.template.max_capacity = 50
        self.template.save(update_fields=['max_capacity'])
        monday = self.day + timedelta(days=-self.day.weekday() % 7)
        for index in range(coaches):
            existing = self.occupy_coach(self.coach(), monday + timedelta(days=6))
            existing.start_time, existing.end_time = time(6), time(7, index)
            existing.save(update_fields=['start_time', 'end_time'])

        for run in range(repeats):
            with self.subTest(groups=groups, days=days, coaches=coaches, run=run + 1):
                dates = [monday + timedelta(days=run + offset) for offset in range(days)]
                rows = [
                    self.row(**{DAY: day, KEY: f'parallel-{run}', NOTE: f'第{group}組', ORIGINAL: 1000})
                    for day in dates for group in range(groups)
                ]
                rows[0][RECEIVED] = 1000 * len(rows)
                preview = self.preview(*rows)
                order, = preview['order_results']
                self.assertEqual(order['status'], 'ready')
                began = monotonic()
                result, = self.commit(preview)['commit_results']
                elapsed = monotonic() - began

                self.assertEqual(result['status'], 'created')
                self.assertEqual([row['status'] for row in result['scheduling']], ['assigned'] * len(rows))
                bookings = Booking.objects.filter(reservation__group_id=result['order_id'], is_scheduled=True)
                for day in dates:
                    assigned = list(bookings.filter(date=day).values_list('reservation__preferred_coach_id', flat=True))
                    self.assertEqual(len(assigned), groups)
                    self.assertNotIn(None, assigned)
                    self.assertEqual(len(set(assigned)), groups)
                self.assertLess(elapsed, 2 * days + 1, f'Import commit took {elapsed:.2f}s')

    def test_import_two_parallel_groups_over_three_days(self):
        self._check_parallel_import(groups=2, days=3, coaches=18)

    def test_import_three_parallel_groups_over_two_days(self):
        self._check_parallel_import(groups=3, days=2, coaches=12)

    def test_import_four_parallel_groups_repeatedly(self):
        self._check_parallel_import(groups=4, days=1, coaches=18, repeats=3)

    def test_import_two_parallel_groups_on_one_day(self):
        self._check_parallel_import(groups=2, days=1, coaches=18)

    def test_import_unfillable_order_keeps_named_and_unassigned_lessons_in_review(self):
        coach = self.coach()
        tomorrow = self.day + timedelta(days=1)
        blocked = self.day + timedelta(days=2)
        self.occupy_coach(coach, blocked)
        preview = self.preview(
            self.row(**{COACH: coach.pk, FEE: 900, RECEIVED: 2900}),
            self.row(**{DAY: tomorrow}), self.row(**{DAY: blocked}),
        )
        result = self.commit_response(preview).data['data']
        self.assertEqual(result['order_results'][0]['code'], 'no_available_coach')
        self.assertEqual(result['summary']['pending'], 1)
        self.assertFalse(Payment.objects.exists())

    def test_blank_and_no_preference_schedule_using_prior_orders_in_the_same_batch(self):
        first, second = self.coach(), self.coach()
        monday = self.day - timedelta(days=self.day.weekday())
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        for coach, ends in ((first, time(15)), (second, time(13))):
            existing = Reservation.objects.create(group=group, resort=self.resort, preferred_coach=coach,
                                                  status='manually_assigned')
            Booking.objects.create(reservation=existing, date=monday, start_time=time(9), end_time=ends,
                                   is_scheduled=True)
        blank = self.row(**{DAY: monday + timedelta(days=1)})
        no_preference = self.row(**{KEY: '0002', DAY: monday + timedelta(days=2), COACH: ' 不指定 '})
        preview = self.preview(blank, no_preference)
        self.assertEqual(preview['summary']['committable'], 2, preview)
        result = self.commit(preview)
        rows = result['commit_results']
        self.assertEqual([item['scheduling'] for item in rows], [
            [{'row_number': 3, 'status': 'assigned'}], [{'row_number': 4, 'status': 'assigned'}],
        ])
        for row in rows:
            imported = ReservationGroup.objects.get(pk=row['order_id'])
            lesson = imported.reservations.get()
            self.assertEqual(lesson.status, 'auto_assigned')
            self.assertIn(lesson.preferred_coach_id, (first.pk, second.pk))
            self.assertFalse(lesson.is_preferred_coach)
            self.assertTrue(lesson.bookings.get().is_scheduled)
            payment = imported.payments.get()
            self.assertEqual(payment.status, 'paid')
            self.assertIsNone(payment.expires_at)
        with patch('booking.order_import.service.assign_coachs') as schedule:
            self.assertEqual(self.commit(preview)['commit_results'], rows)
            retry = self.preview({**blank, COACH: '不指定'}, {**no_preference, COACH: None})
            self.assertEqual(retry['summary']['already_imported'], 2)
            schedule.assert_not_called()
        self.assertEqual(Payment.objects.count(), 2)

    def test_passive_choice_and_named_assignment_keep_their_pending_status_and_exclude_photo_addon(self):
        coach = self.coach()
        coach.availability_status = 'passive'
        coach.save(update_fields=['availability_status'])
        preview = self.preview(
            self.row(**{COACH: coach.pk, FEE: 900, RECEIVED: 1900}),
            self.row(**{COACH: '不指定', DAY: self.day + timedelta(days=1)}),
            {KEY: '0001', TEMPLATE: '攝影', LESSON_NOTE: '隨單加購'},
        )
        with patch('booking.order_import.service.assign_coachs', wraps=assign_coachs) as schedule:
            result, = self.commit(preview)['commit_results']
        self.assertEqual(result['scheduling'], [
            {'row_number': 3, 'status': 'pending_confirmation'},
            {'row_number': 4, 'status': 'pending_confirmation'},
        ])
        named, automatic = Reservation.objects.order_by('pk')
        schedule.assert_not_called()
        for lesson in (named, automatic):
            self.assertEqual((lesson.status, lesson.preferred_coach_id), ('pending_coach_confirmation', coach.pk))
            self.assertTrue(lesson.bookings.get().is_scheduled)
            self.assertFalse(lesson.is_preferred_coach)

    def test_disabled_resort_and_started_lesson_keep_manual_status_with_reasons(self):
        self.coach()
        past = timezone.localdate() - timedelta(days=1)
        self.resort.auto_scheduling_enabled = False
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        preview = self.preview(self.row(**{DAY: past}), self.row(**{KEY: '0002', COACH: '不指定'}))
        with patch('booking.order_import.service.assign_coachs') as schedule:
            result = self.commit(preview)
        schedule.assert_not_called()
        results = [order['scheduling'][0] for order in result['commit_results']]
        self.assertEqual([lesson['status'] for lesson in results], ['manual', 'manual'])
        self.assertIn('上課時間已到', results[0]['reason'])
        self.assertIn('雪場未開啟', results[1]['reason'])
        self.assertEqual(set(Reservation.objects.values_list('status', flat=True)), {'manual_assignment_needed'})

    def test_unavailable_order_does_not_block_a_later_assignable_order(self):
        coach = self.coach()
        busy = self.occupy_coach(coach, self.day)
        preview = self.preview(self.row(), self.row(**{KEY: '0002', DAY: self.day + timedelta(days=1)}))
        result = self.commit_response(preview).data['data']
        self.assertEqual(result['summary']['created'], 1)
        self.assertEqual(result['summary']['pending'], 1)
        self.assertEqual(result['order_results'][0]['code'], 'no_available_coach')
        self.assertEqual(result['commit_results'][0]['scheduling'][0]['status'], 'assigned')
        self.assertEqual(Payment.objects.count(), 1)
        busy.refresh_from_db()
        self.assertEqual(busy.reservation.preferred_coach, coach)

    def test_both_same_priority_administrative_assignments_need_review(self):
        coach = self.coach()
        preview = self.preview(self.row(**{COACH: coach.name}), self.row(**{KEY: '0002', COACH: coach.pk}))
        self.assertEqual([order['code'] for order in preview['order_results']], ['coach_conflict', 'coach_conflict'])
        self.assertEqual(preview['summary']['committable'], 0)
        self.assertEqual(preview['summary']['blocked_orders'], 2)
        stored = OrderImportBatch.objects.get(pk=preview['batch_id'])
        self.assertEqual(len(json.loads(batch_cipher().decrypt(bytes(stored.staged_input)))), 2)
        result = self.commit_response(preview).data['data']
        self.assertEqual(result['commit_results'], [])
        result = self.review(result, 'discard', 4)
        result = self.review(result, 'confirm', 3)
        self.assertEqual([item['status'] for item in result['commit_results']], ['created', 'skipped'])
        reservation = ReservationGroup.objects.get().reservations.get()
        self.assertEqual(reservation.preferred_coach, coach)
        self.assertFalse(reservation.is_preferred_coach)
        self.assertEqual(reservation.status, 'manually_assigned')
        self.assertTrue(reservation.bookings.get().is_scheduled)
        self.assertEqual(result['commit_results'][0]['scheduling'], [{'row_number': 3, 'status': 'assigned'}])

    def test_capacity_includes_prior_groups_and_frontend_sees_import(self):
        self.pool_coach()
        first = self.row()
        second = self.row(**{KEY: '0002'})
        preview = self.preview(first, second)
        self.assertEqual(preview['summary']['full'], 1)
        self.assertEqual(preview['summary']['committable'], 1)
        self.assertEqual(preview['summary']['skipped_full'], 1)
        self.assertEqual((preview['summary']['amount'], preview['summary']['full_amount']), (1000, 1000))
        self.assertEqual([item['status'] for item in preview['order_results']], ['full', 'ready'])
        result = self.commit(preview)
        self.assertEqual([item['status'] for item in result['commit_results']], ['created'])
        sessions = self.client.get('/booking/snowland/api/course-sessions/', {
            'template_id': self.template.pk, 'date': self.day.isoformat(), 'resort': self.resort.name,
        })
        self.assertEqual(sessions.status_code, 200)
        self.assertTrue(sessions.json()[0]['is_full'])
        preview = self.preview(second)
        self.assertEqual(self.commit_response(preview, allow_overbook=True).status_code, 400)
        result = self.commit(preview, allow_overbook=True, overbook_reason='紙本已收款')
        self.assertTrue(result['commit_results'][0]['overbooked'])
        payment = Payment.objects.get(DataJSON__source_order_number='0002')
        self.assertTrue(payment.DataJSON['overbooked_import'])
        self.assertIn('超賣匯入：紙本已收款', payment.reservation_group.revisions.get().reason)
        self.assertEqual(OrderImportBatch.objects.get(pk=result['batch_id']).overbook_reason, '紙本已收款')

    def test_capacity_includes_staff_link_holds_at_preview_and_commit(self):
        self.pool_coach()
        before_hold = self.preview(self.row())
        self.assertEqual(before_hold['summary']['full'], 0)
        link = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus, created_by=self.actor,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        slot = Slot(self.template, self.day, self.session.start_time, self.session.end_time)
        create_holds(link, [(slot, self.resort.name)], self.actor)

        preview = self.preview(self.row())
        self.assertEqual(preview['summary']['full'], 1)
        self.assertEqual([issue['code'] for issue in preview['order_results'][0]['issues']], ['full'])
        committed, = self.commit_response(before_hold).data['data']['order_results']
        self.assertEqual(committed['status'], 'full')
        self.assertEqual([issue['code'] for issue in committed['issues']], ['full'])
        self.assertFalse(ReservationGroup.objects.exists())

    def test_required_posting_mode_imports_paid_order_without_posting_date(self):
        self.flags(manual_payment_posting_date_mode='required')
        result = self.commit(self.preview(self.row()))
        self.assertEqual(result['commit_results'][0]['status'], 'created')
        self.assertIn('posting_date_pending', [issue['code'] for issue in result['commit_results'][0]['issues']])
        payment = Payment.objects.get(reservation_group=ReservationGroup.objects.get())
        self.assertEqual((payment.status, payment.bank_posted_date), ('paid', None))

    def test_commit_rechecks_closure_and_availability(self):
        preview = self.preview(self.row())
        BookingClosure.objects.create(client=self.tenant, resort=self.resort, date_from=self.day, date_to=self.day)
        result = self.commit(preview)
        self.assertEqual(result['commit_results'][0]['status'], 'created')
        self.assertIn('closed', [issue['code'] for issue in result['commit_results'][0]['issues']])
        later = self.preview(self.row(**{KEY: 'later'}))
        self.assertEqual(later['summary']['closed'], 1)
        self.session.is_active = False
        self.session.save(update_fields=['is_active'])
        self.assertEqual(self.review(later, 'confirm', 3)['order_results'][0]['status'], 'error')

    def test_idempotency_existing_member_and_different_content(self):
        member = User.objects.create_user('existing', email='import@example.com', password='long test password')
        profile = ClientMemberProfile.objects.create(client=self.tenant, user=member, referral_code='import-existing')
        preview = self.preview(self.row())
        self.assertEqual(preview['order_results'][0]['member']['code'], 'existing_member')
        self.commit(preview)
        group = ReservationGroup.objects.get()
        self.assertEqual(group.user_id, profile.user_id)
        self.assertTrue(group.user.has_usable_password())
        preview = self.preview(self.row(**{EMAIL: 'IMPORT@example.com', METHOD: 'TT'}))
        self.assertEqual(preview['order_results'][0]['issues'][0]['code'], 'source_order_conflict')
        self.assertEqual(self.commit_response(preview).data['data']['summary']['pending'], 1)
        preview = self.preview(self.row(**{FEE: 999}))
        self.assertEqual(preview['order_results'][0]['issues'][0]['code'], 'source_order_conflict')
        self.assertEqual(self.commit_response(preview).data['data']['status'], 'previewed')
        self.assertEqual(ReservationGroup.objects.count(), 1)

    def test_hq_setting_and_tenant_batch_isolation(self):
        preview = self.preview(self.row())
        _, assistant = self.client_for('assistant', 'assistant', grants=['order_edit'])
        _, limited = self.client_for('limited', 'hq_admin', all_campuses=False)
        _, reader = self.client_for('reader', 'hq_admin', grants=['order_view'])
        other = Client.objects.create(name='其他學校', internal_code='other')
        _, outsider = self.client_for('other-hq', 'hq_admin', tenant=other)
        for actor in (assistant, limited, reader, outsider):
            self.assertEqual(actor.get(self.url + 'template/').status_code, 403)
            self.assertEqual(self.preview_response(xlsx([self.row()]), api=actor).status_code, 403)
            self.assertEqual(self.commit_response(preview, api=actor).status_code, 403)
        other_url = self.url.replace('snowland', 'other')
        self.assertEqual(self.commit_response(preview, api=outsider, url=other_url).status_code, 404)
        result = self.preview_response(xlsx([self.row()]), api=outsider, url=other_url)
        self.assertEqual(result.status_code, 200)
        self.assertGreater(result.data['data']['summary']['errors'], 0)
        self.flags(order_import_enabled=False)
        self.assertEqual(self.hq.get(self.url + 'template/').status_code, 403)
        self.assertEqual(self.preview_response(xlsx([self.row()])).status_code, 403)
        self.assertEqual(self.commit_response(preview).status_code, 403)
        self.assertIs(self.hq.get('/api/admin/snowland/me/').data['data']['order_import_enabled'], False)

    def test_cross_school_existing_login_provisions_local_membership(self):
        other = Client.objects.create(name='其他學校', internal_code='other')
        user = User.objects.create_user('shared-login', email='import@example.com', password='long test password')
        ClientMemberProfile.objects.create(client=other, user=user, referral_code='other-member')
        preview = self.preview(self.row())
        self.assertEqual(preview['order_results'][0]['member']['code'], 'new_membership')
        self.commit(preview)
        self.assertEqual(ReservationGroup.objects.get().user, user)
        self.assertEqual(user.school_member_profiles.count(), 2)
        self.assertEqual(User.objects.filter(email=user.email).count(), 1)

    def test_posting_modes_template_periods_people_limits_and_shared_classes(self):
        self.flags(manual_payment_posting_date_mode='required')
        # 入帳日必填只限後台手動改已付款：匯入只提醒，不擋。
        issues = self.preview(self.row())['row_results']
        self.assertEqual([(item['level'], item['code'], item['columns']) for item in issues],
                         [('warning', 'posting_date_pending', [POSTED])])
        self.assertEqual(issues[0]['message_zh'], '入帳日未填，之後請補')
        for method, expected in [('匯款轉帳', 'posting_date_pending'), ('credit_card', None), (None, 'required')]:
            with self.subTest(method=method):
                codes = [item['code'] for item in self.preview(self.row(**{METHOD: method}))['row_results']]
                self.assertEqual('posting_date_pending' in codes, expected == 'posting_date_pending')
                self.assertEqual('required' in codes, expected == 'required')
        dated = self.preview(self.row(**{POSTED: date.today()}))['row_results']
        self.assertEqual([item['code'] for item in dated], ['ok'])
        self.flags(manual_payment_posting_date_mode='optional')
        self.assertEqual([item['code'] for item in self.preview(self.row())['row_results']], ['ok'])
        self.flags(manual_payment_posting_date_mode='disabled')
        issues = self.preview(self.row(**{POSTED: date.today()}))['row_results']
        self.assertIn('posting_date_disabled', [item['code'] for item in issues])
        self.flags()
        self.template.minimum_student_level = 'level2'
        self.template.course_start_date = self.day + timedelta(days=1)
        self.template.booking_close_date = timezone.localdate() - timedelta(days=2)
        self.template.save()
        issues = self.preview(self.row(**{PEOPLE: 4, NAMES: None, ABILITY: 'level1', POSTED: self.day}))['row_results']
        self.assertEqual({item['code'] for item in issues}, {
            'people_limit', 'ability_limit', 'booking_window', 'course_date_range', 'future_posting_date',
        })
        self.template.shared_class_enabled = True
        self.template.save(update_fields=['shared_class_enabled'])
        self.assertIn('個別處理', self.preview(self.row())['row_results'][0]['message_zh'])

    def test_csv_encodings_and_untrusted_file_limits(self):
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(HEADERS)
        writer.writerow(['第 2 列'])
        writer.writerow([' 範例 ', 'discard'])
        row = self.row(**{START: '09:00', END: '12:00'})
        writer.writerow([row.get(column) for column in HEADERS])
        for encoding in ('utf-8-sig', 'cp950'):
            with self.subTest(encoding=encoding):
                preview = self.preview(content=stream.getvalue().encode(encoding), filename='orders.csv')
                self.assertEqual(preview['summary']['errors'], 0)
                self.assertEqual(preview['summary']['skipped_examples'], 1)
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        cases = [
            (xlsx([], header=(*HEADERS[:-1], ' 備註')), 'invalid_header', 400),
            (xlsx([[*repeat('', len(HEADERS)), '額外資料']]), 'extra_column', 400),
            (xlsx(repeat([None], MAX_ROWS + 1)), 'too_many_rows', 400),
            (b'malformed\x00bytes', 'invalid_xlsx', 400),
            (b'x' * (MAX_BYTES + 1), 'file_too_large', 413),
        ]
        for content, code, status in cases:
            with self.subTest(code=code):
                result = self.preview_response(content)
                self.assertEqual(result.status_code, status, result.data)
                self.assertEqual(result.data['code'], code)
        formula = self.preview(self.row(**{NAME: '=SUM(1,1)'}))
        self.assertEqual(formula['row_results'][0]['code'], 'invalid_cell')

    def test_member_login_reset_and_existing_pre_course_flow(self):
        self.commit(self.preview(self.row()))
        group = ReservationGroup.objects.get()
        member = APIClient()
        with patch('snowland.google_auth.verify_google_oauth2_token', return_value={'email': group.user.email}):
            google = member.post('/booking/snowland/api/google-login/', {'credential': 'test-token'}, format='json')
        self.assertEqual(google.status_code, 200, google.data)

        def verify_portal(client):
            center = client.get('/booking/snowland/api/member-center/')
            self.assertEqual(center.status_code, 200, center.data)
            order, = center.data['orders']
            self.assertEqual(order['id'], group.pk)
            self.assertEqual(len(center.data['pre_course_forms']), 2)
            self.assertTrue(order['reservations'][0]['participants'][0]['can_invite'])

        verify_portal(member)
        auth = '/booking/snowland/api/member-auth/'
        visitor = APIClient()
        with patch('booking.api_views.send_tenant_email') as send:
            result = visitor.post(auth, {'action': 'request_reset', 'email': group.user.email.upper()}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        send.assert_called_once()
        url = re.search(r'https?://\S+reset_uid=\S+', send.call_args.args[0].body).group(0)
        params = parse_qs(urlsplit(url).query)
        password = 'a-local-test-password'
        result = visitor.post(auth, {
            'action': 'reset_password', 'uid': params['reset_uid'][0], 'token': params['reset_token'][0], 'password': password,
        }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        result = visitor.post(auth, {'action': 'login', 'email': group.user.email, 'password': password}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        verify_portal(visitor)

    def test_automatic_jobs_skip_import_notifications_and_erase_expired_staging(self):
        self.commit(self.preview(self.row()))
        expiring = self.preview(self.row(**{KEY: 'expires', DAY: self.day + timedelta(days=1)}))
        OrderImportBatch.objects.filter(pk=expiring['batch_id']).update(created_at=timezone.now() - timedelta(days=2))
        NotificationTemplate.objects.create(
            client=self.tenant, event='pre_course', channel='email', name='通知測試',
            subject='課前提醒', body='測試', days_before=30, is_active=True,
        )
        with patch('booking.management.commands.process_snowland_jobs.send_tenant_email') as send:
            call_command('process_snowland_jobs', stdout=io.StringIO())
        send.assert_not_called()
        self.assertFalse(NotificationDelivery.objects.exists())
        pending = OrderImportBatch.objects.get(pk=expiring['batch_id'])
        self.assertIsNone(pending.staged_input)
        self.assertEqual(pending.status, 'partial')
        self.assertTrue(pending.summary['expired'])
        self.assertEqual(pending.commit_results['3']['code'], 'expired')
        self.assertEqual(self.commit_response(expiring).data['data']['summary']['created'], 0)

    def test_commit_rolls_back_one_order_without_blocking_the_rest(self):
        from booking.order_import import staging

        create = staging.create_order

        def write_order(tenant, actor, batch, order, fingerprint, **options):
            result = create(tenant, actor, batch, order, fingerprint, **options)
            group, _, _ = result
            payment = group.payments.get()
            payment.DataJSON = {**payment.DataJSON, 'contact': {'email': 'billing@example.test'}}
            payment.save(update_fields=['DataJSON'])
            self.assertTrue(PaymentRecipientIdentityVersion.objects.filter(group=group).exists())
            if order.key == '0001':
                raise ValueError('test rollback')
            return result

        self.template.max_capacity = 10
        self.template.save(update_fields=['max_capacity'])
        batch = self.preview(self.row(), self.row(**{KEY: '0002'}))
        with patch.object(staging, 'create_order', side_effect=write_order):
            result = self.commit(batch)
        self.assertEqual([item['status'] for item in result['commit_results']], ['created'])
        self.assertEqual(result['order_results'][0]['code'], 'write_failed')
        self.assertEqual(Payment.objects.get().DataJSON['source_order_number'], '0002')
        self.assertEqual(list(PaymentRecipientIdentityVersion.objects.values_list('group_id', flat=True)),
                         [Payment.objects.get().reservation_group_id])

    def test_hard_deleting_a_live_import_does_not_recreate_its_recipient_version(self):
        self.commit(self.preview(self.row()))
        group = ReservationGroup.objects.get()
        payment = group.payments.get()
        payment.DataJSON = {**payment.DataJSON, 'contact': {'email': 'billing@example.test'}}
        payment.save(update_fields=['DataJSON'])
        order_id = group.pk
        self.assertTrue(PaymentRecipientIdentityVersion.objects.filter(group_id=order_id).exists())

        ReservationGroup.objects.filter(pk=order_id).delete()

        self.assertFalse(Payment.all_objects.filter(reservation_group_id=order_id).exists())
        self.assertFalse(PaymentRecipientIdentityVersion.objects.filter(group_id=order_id).exists())


class ImportStagingTests(ImportFixtures, TestCase):
    def test_administrative_coach_name_takes_priority_over_payment_token(self):
        expected = self.coach('Cash')
        self.coach('測試備援教練')
        preview = self.preview(self.row(**{COACH: 'Cash'}))
        order, = preview['order_results']
        self.assertEqual(order['status'], 'ready')
        self.assertNotIn('coach_pending', {item['code'] for item in order['issues']})
        self.assertEqual(order['lesson_details'][0]['coach'], expected.name)

        self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 1)
        reservation = Reservation.objects.get()
        self.assertEqual(reservation.preferred_coach_id, expected.pk)
        self.assertFalse(reservation.is_preferred_coach)
        self.assertTrue(reservation.bookings.get().is_scheduled)

    def test_payment_token_without_a_local_coach_remains_a_bulk_approvable_warning(self):
        other_school = Client.objects.create(name='另一測試學校', internal_code='other-import-school')
        Coach.objects.create(client=other_school, name='Cash')
        preview = self.preview(self.row(**{COACH: 'Cash'}))
        order, = preview['order_results']
        warning, = order['issues']
        self.assertEqual((warning['code'], warning['level'], warning['columns']), ('coach_pending', 'warning', [COACH]))
        self.assertFalse(order['review_required'])
        self.assertIsNone(order['lesson_details'][0]['coach'])

        self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 1)
        reservation = Reservation.objects.get()
        self.assertIsNone(reservation.preferred_coach_id)
        self.assertFalse(reservation.bookings.get().is_scheduled)

    def test_ambiguous_administrative_coach_name_blocks_bulk_and_individual_approval(self):
        for name in ('Cash', '測試同名教練'):
            with self.subTest(name=name):
                self.coach(name)
                self.coach(name)
                preview = self.preview(self.row(**{COACH: name}))
                order, = preview['order_results']
                error, = order['issues']
                self.assertEqual(order['status'], 'error')
                self.assertEqual((error['code'], error['level'], error['columns']), ('coach_ambiguous', 'error', [COACH]))
                self.assertIn('教練 ID', error['message_zh'])
                self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 0)
                self.assertEqual(self.review(preview, 'confirm', 3)['summary']['created'], 0)
                self.assertFalse(ReservationGroup.objects.exists())

    def test_administrative_coach_id_and_customer_designation_keep_existing_priority(self):
        administrative = self.coach('Cash')
        designated = self.coach('測試指定教練')
        preview = self.preview(
            self.row(**{COACH: administrative.pk, ORIGINAL: 1000, RECEIVED: 2000}),
            self.row(**{DAY: self.day + timedelta(days=1), COACH: 'Cash', CUSTOMER_COACH: designated.pk, ORIGINAL: 1000}),
        )
        order, = preview['order_results']
        self.assertEqual(order['status'], 'ready', [item['code'] for item in order['issues']])
        self.assertEqual([lesson['coach'] for lesson in order['lesson_details']], [administrative.name, designated.name])
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        self.assertEqual(
            list(Reservation.objects.order_by('pk').values_list('preferred_coach_id', 'is_preferred_coach')),
            [(administrative.pk, False), (designated.pk, True)],
        )

    def test_conflicting_designations_keep_the_requested_coach_out_of_automatic_assignment(self):
        requested = self.coach()
        self.template.max_capacity = 5
        self.template.save(update_fields=['max_capacity'])
        rows = (
            self.row(**{CUSTOMER_COACH: requested.pk, ORIGINAL: 1000}),
            self.row(**{KEY: 'automatic'}),
            self.row(**{KEY: 'second-designation', CUSTOMER_COACH: requested.pk, ORIGINAL: 1000}),
        )

        preview = self.preview(*rows)
        approved = self.commit_response(preview).data['data']
        by_row = {row['row_number']: row for row in approved['order_results']}
        self.assertEqual(by_row[4]['code'], 'no_available_coach')
        self.assertEqual(approved['summary']['pending'], 3)
        self.assertFalse(Payment.objects.exists())
        for number in (3, 5):
            self.assertEqual(by_row[number]['code'], 'coach_conflict')
            self.assertTrue(by_row[number]['can_defer_assignment'])

        alternative = self.coach()
        preview = self.preview(*rows)
        approved = self.commit_response(preview).data['data']
        self.assertEqual(approved['summary']['pending'], 2)
        payment = Payment.objects.get(DataJSON__source_order_number='automatic')
        self.assertEqual(payment.reservation_group.reservations.get().preferred_coach_id, alternative.pk)

    def test_conflicting_designations_block_administrative_assignment_even_with_alternatives(self):
        requested = self.coach()
        self.template.max_capacity = 5
        self.template.save(update_fields=['max_capacity'])
        rows = (
            self.row(**{KEY: 'designation-a', CUSTOMER_COACH: requested.pk, COACH_FEE: 1000, ORIGINAL: 2000, FEE: 2000}),
            self.row(**{KEY: 'designation-c', CUSTOMER_COACH: requested.pk, COACH_FEE: 1000, ORIGINAL: 2000, FEE: 2000}),
            self.row(**{KEY: 'administrative-d', COACH: requested.pk,
                        EMAIL: 'manual-d@example.test', PHONE: '0900000004'}),
        )

        for coach_count in (1, 3):
            with self.subTest(coach_count=coach_count):
                if coach_count == 3:
                    self.coach()
                    self.coach()
                preview = self.preview(*rows)
                self.assertEqual(preview['summary']['blocked_orders'], 3)
                approved = self.commit_response(preview).data['data']
                self.assertEqual(approved['summary']['created'], 0)
                self.assertEqual(approved['summary']['pending'], 3)
                self.assertCountEqual([order['row_number'] for order in approved['order_results']], [3, 4, 5])
                for order in approved['order_results']:
                    self.assertEqual((order['status'], order['code']), ('error', 'coach_conflict'))
                    self.assertTrue(order['review_required'])
                    self.assertTrue(order['can_defer_assignment'])
                    self.assertIsNone(order['lesson_details'][0]['coach'])

        self.assertFalse(Payment.objects.exists())
        deferred = self.review(preview, 'confirm', 5, defer_assignment=True)
        self.assertEqual(deferred['summary']['created'], 1)
        administrative = Payment.objects.get(DataJSON__source_order_number='administrative-d')
        reservation = administrative.reservation_group.reservations.get()
        self.assertEqual(reservation.status, 'manual_assignment_needed')
        self.assertIsNone(reservation.preferred_coach_id)
        self.assertFalse(reservation.bookings.get().is_scheduled)

        deferred = self.review(deferred, 'confirm', 3, defer_assignment=True)
        self.assertEqual(deferred['summary']['created'], 2)
        designated = Payment.objects.get(DataJSON__source_order_number='designation-a')
        reservation = designated.reservation_group.reservations.get()
        self.assertEqual(reservation.status, 'manual_assignment_needed')
        self.assertIsNone(reservation.preferred_coach_id)
        self.assertTrue(reservation.is_preferred_coach)

    def test_single_designation_still_takes_priority_over_administrative_assignment(self):
        requested = self.coach()
        self.template.max_capacity = 5
        self.template.save(update_fields=['max_capacity'])
        preview = self.preview(
            self.row(**{KEY: 'administrative-d', COACH: requested.pk}),
            self.row(**{KEY: 'designation-a', CUSTOMER_COACH: requested.pk, COACH_FEE: 1000, ORIGINAL: 2000, FEE: 2000}),
        )

        approved = self.commit_response(preview).data['data']
        self.assertEqual(approved['summary']['created'], 1)
        self.assertEqual(approved['summary']['pending'], 1)
        blocked = next(row for row in approved['order_results'] if row['row_number'] == 3)
        self.assertEqual((blocked['status'], blocked['code']), ('error', 'coach_conflict'))
        self.assertTrue(blocked['review_required'])
        payment = Payment.objects.get()
        self.assertEqual(payment.DataJSON['source_order_number'], 'designation-a')
        self.assertEqual(payment.reservation_group.reservations.get().preferred_coach_id, requested.pk)

    def test_bulk_approval_keeps_the_available_designation_of_a_partly_conflicting_order(self):
        busy_coach, requested_coach = self.coach(), self.coach()
        self.template.max_capacity = 5
        self.template.save(update_fields=['max_capacity'])
        next_day = self.day + timedelta(days=1)
        self.occupy_coach(busy_coach, self.day)
        self.occupy_coach(busy_coach, next_day)
        preview = self.preview(
            self.row(**{CUSTOMER_COACH: busy_coach.pk, ORIGINAL: 1000, RECEIVED: 2000}),
            self.row(**{DAY: next_day, CUSTOMER_COACH: requested_coach.pk, ORIGINAL: 1000}),
            self.row(**{KEY: 'automatic', DAY: next_day}),
        )

        approved = self.commit_response(preview).data['data']
        self.assertFalse(Payment.objects.filter(DataJSON__source_order_number='automatic').exists())
        self.assertEqual([row['code'] for row in approved['order_results']], ['coach_conflict', 'no_available_coach'])
        self.assertEqual(approved['summary']['created'], 0)

        reviewed = self.review(approved, 'confirm', 3, defer_assignment=True)
        self.assertEqual(reviewed['summary']['created'], 1)
        reservations = Payment.objects.get().reservation_group.reservations
        self.assertEqual(reservations.get(bookings__date=self.day).status, 'manual_assignment_needed')
        self.assertEqual(reservations.get(bookings__date=next_day).preferred_coach_id, requested_coach.pk)

    def test_order_detail_and_manual_save_use_the_original_deferred_designation(self):
        coach, alternative = self.coach(), self.coach()
        coach.customer_selectable = False
        coach.save(update_fields=['customer_selectable'])
        busy = self.occupy_coach(coach, self.day)
        ResortFee.objects.create(resort=self.resort, fee_type='coach_general', price=100)
        preview = self.preview(self.row(**{CUSTOMER_COACH: coach.pk, COACH_FEE: 100, ORIGINAL: 1100, FEE: 1100}))
        confirmed = self.review(preview, 'confirm', 3, defer_assignment=True)
        self.assertEqual(confirmed['summary']['created'], 1)
        payment = Payment.objects.get()
        reservation = payment.reservation_group.reservations.get()
        booking = reservation.bookings.get()
        order_url = f'/api/admin/snowland/orders/{payment.reservation_group_id}/'

        def assign(target, *, api=self.hq, action='save'):
            return api.put(order_url, {'action': action, 'reservation_updates': [
                {'reservation_id': reservation.pk, 'coach_id': target},
            ]}, format='json')

        detail, = self.hq.get(order_url).data['data']['reservations']
        reason = preview['order_results'][0]['message_zh']
        self.assertEqual(detail['import_designation'], {
            'coach_id': coach.pk, 'coach_name': coach.name, 'reasons': {str(booking.pk): reason},
        })
        _, reader = self.client_for('designation-reader', 'hq_admin', grants=['order_view'])
        self.assertEqual(assign(coach.pk, api=reader).status_code, 403)
        self.assertEqual(assign(alternative.pk).status_code, 400)
        self.assertEqual(assign(coach.pk, action='schedule').status_code, 400)
        blocked = assign(coach.pk)
        self.assertEqual(blocked.status_code, 400)
        self.assertIn('schedule_conflict', blocked.data['reason_codes'])
        reservation.refresh_from_db()
        self.assertIsNone(reservation.preferred_coach_id)
        self.assertEqual(reservation.group.revisions.count(), 1)

        busy.delete()
        self.assertEqual(assign(coach.pk).status_code, 200)
        reservation.refresh_from_db()
        booking.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual((reservation.preferred_coach_id, reservation.is_preferred_coach, reservation.status),
                         (coach.pk, True, 'manually_assigned'))
        self.assertTrue(booking.is_scheduled)
        self.assertEqual((reservation.coach_fee, reservation.payment_amount), (100, 1100))
        self.assertEqual((payment.status, payment.expires_at, payment.DataJSON['amount']), ('paid', None, 1100))
        self.assertEqual(reservation.group.revisions.get(version=2).difference_amount, 0)
        self.assertEqual(assign(alternative.pk).status_code, 400)
        self.assertEqual(assign(None).status_code, 400)
        updated, = self.hq.get(order_url).data['data']['reservations']
        self.assertNotIn('import_designation', updated)

    def test_automatic_import_stays_put_when_a_new_designation_wants_the_same_slot(self):
        coach, alternative = self.coach(), self.coach()
        Coach.objects.filter(pk__in=[coach.pk, alternative.pk]).update(schedule_visibility='fourteen_days')
        self.template.max_capacity = 5
        self.template.save(update_fields=['max_capacity'])
        day = timezone.localdate(timezone=TAIPEI) + timedelta(days=15)
        preview = self.preview(self.row(**{DAY: day}))
        self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 1)
        imported = Reservation.objects.get()
        self.assertEqual(imported.status, 'auto_assigned')
        self.assertEqual(imported.assignment_unpublished_until, datetime.combine(day - timedelta(days=14), time.min, TAIPEI))
        self.assertFalse(Reservation.objects.filter(visible_assignments(), pk=imported.pk).exists())

        requested = imported.preferred_coach
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        designated = Reservation.objects.create(
            group=group, resort=self.resort, course_template=self.template, course_type=self.kind,
            preferred_coach=requested, is_preferred_coach=True, language=imported.language,
            max_ability_level=imported.max_ability_level,
        )
        Booking.objects.create(reservation=designated, date=day, start_time=time(9), end_time=time(12))
        success, report = assign_coachs([designated], new_order=True)
        # 規則 2A：不挪動其他客人已排定的課。指定單排不進去時回報衝突原因，由行政處理。
        self.assertFalse(success)
        self.assertIn('衝突', report['error'])
        imported.refresh_from_db()
        designated.refresh_from_db()
        self.assertEqual(imported.preferred_coach, requested)
        self.assertEqual(imported.status, 'auto_assigned')
        self.assertNotIn(designated.status, ('auto_assigned', 'manually_assigned'))
        self.assertFalse(imported.group.revisions.filter(snapshot__has_key='displaced_reservation_ids').exists())

    def test_partial_batch_expires_and_preserves_created_result(self):
        preview = self.preview(self.row(), self.row(**{KEY: 'unfinished', DAY: None}))
        partial = self.commit_response(preview).data['data']
        created, = partial['commit_results']
        self.assertEqual(partial['status'], 'previewed')
        OrderImportBatch.objects.filter(pk=preview['batch_id']).update(created_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(self.hq.get(self.url + 'pending/').data['data'], [])
        expired = self.hq.get(self.url + str(preview['batch_id']) + '/').data['data']
        self.assertEqual(expired['status'], 'partial')
        self.assertTrue(expired['summary']['expired'])
        self.assertEqual(expired['summary']['pending'], 0)
        self.assertEqual(expired['commit_results'][0], created)
        self.assertEqual(expired['commit_results'][1]['code'], 'expired')
        self.assertNotIn('field_values', expired['order_results'][0])
        self.assertIsNone(OrderImportBatch.objects.get(pk=preview['batch_id']).staged_input)

    @skipUnless(hasattr(order_archive, 'successful_import_ids'), 'Requires whitelist archive support (#156).')
    def test_partial_import_whitelist_archive_reimport_and_restore_guard(self):
        row = self.row()
        preview = self.preview(row, self.row(**{KEY: 'unfinished', DAY: None}))
        partial = self.commit_response(preview).data['data']
        self.assertEqual((partial['status'], partial['summary']['pending']), ('previewed', 1))
        payment = Payment.objects.get()
        original_order_id = payment.reservation_group_id
        actor = User.objects.create_superuser('fixture-archive-actor')

        def archive(*args):
            output = io.StringIO()
            call_command('soft_delete_tenant_orders', '--client-code', self.tenant.internal_code, *args, stdout=output)
            return output.getvalue().strip()

        by_batch = ['--import-batch', str(preview['batch_id'])]
        by_order = ['--order-ids', str(original_order_id)]
        batch_preview = archive('--dry-run', *by_batch)
        self.assertEqual(archive('--dry-run', *by_order), batch_preview)
        digest = batch_preview.split('plan_digest=')[1]
        archive_id = archive(
            '--apply', *by_batch, '--confirm-client-code', self.tenant.internal_code,
            '--expected-plan-digest', digest, '--actor-id', str(actor.pk),
        ).split('batch=')[1]

        replacement = self.preview(row)
        self.assertIn('replacement_receipt', [item['code'] for item in replacement['order_results'][0]['issues']])
        new_order, = self.review(replacement, 'confirm', 3)['commit_results']
        payment.refresh_from_db()
        self.assertEqual(Payment.all_objects.count(), 1)
        self.assertEqual(payment.reservation_group_id, new_order['order_id'])
        self.assertEqual(payment.DataJSON['import_predecessor_ids'], [original_order_id])
        with self.assertRaisesMessage(CommandError, '付款與還原衝突'):
            archive('--restore', '--batch', archive_id)
        self.assertTrue(ReservationGroup.all_objects.get(pk=original_order_id).is_deleted)
        self.assertEqual(OrderImportBatch.objects.get(pk=preview['batch_id']).status, 'previewed')

    def test_phone_only_match_is_masked_and_requires_a_choice(self):
        owner = User.objects.create_user('old-account', email='fixture-owner@example.test')
        row = self.row(**{EMAIL: 'fixture-buyer@example.test'})
        phone = '0912345678'
        ReservationGroup.objects.create(client=self.tenant, user=owner, booking_contact={'phone': phone})
        preview = self.preview(row)
        result, = preview['order_results']
        self.assertTrue(result['review_required'])
        self.assertEqual(result['code'], 'member_phone_review')
        existing, = result['member_choices']
        self.assertNotIn(owner.email, json.dumps(result, ensure_ascii=False))
        self.assertIn('＊＊＊', existing['label'])
        self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 0)
        self.assertEqual(self.review(preview, 'confirm', 3)['summary']['created'], 0)
        self.assertEqual(self.review(preview, 'confirm', 3, member_choice=existing['ref'])['summary']['created'], 1)
        self.assertEqual(Payment.objects.get().user, owner)

    def test_same_batch_different_emails_can_create_separate_accounts_after_refresh(self):
        first_email, second_email = 'fixture-first@example.test', 'fixture-second@example.test'
        preview = self.preview(
            self.row(**{EMAIL: first_email}),
            self.row(**{EMAIL: second_email, KEY: 'share-phone', DAY: self.day + timedelta(days=1)}),
        )
        self.assertEqual([order['member_choices'] for order in preview['order_results']], [[], []])
        self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 0)
        self.assertEqual(self.review(preview, 'confirm', 3, member_choice='new')['summary']['created'], 1)
        refreshed = self.review(preview, 'confirm', 4, member_choice='new')
        self.assertEqual(refreshed['summary']['created'], 1)
        self.assertIn('member_changed_during_review', [item['code'] for item in refreshed['order_results'][1]['issues']])
        confirmed = self.review(refreshed, 'confirm', 4, member_choice='new')
        self.assertEqual(confirmed['summary']['created'], 2)
        self.assertCountEqual(Payment.objects.values_list('user__email', flat=True), [first_email, second_email])

    def test_new_exact_email_match_during_review_requires_fresh_confirmation(self):
        preview = self.preview(self.row())
        owner = User.objects.create_user('late-account', email=self.row()[EMAIL])
        stale = preview['order_results'][0]['review_token']
        refreshed = self.review(preview, 'confirm', 3, review_token=stale)
        self.assertEqual(refreshed['summary']['created'], 0)
        self.assertEqual(refreshed['order_results'][0]['code'], 'member_changed_during_review')
        self.assertEqual(self.review(preview, 'confirm', 3, review_token=stale)['summary']['created'], 0)
        current = refreshed['order_results'][0]['review_token']
        self.assertEqual(self.review(refreshed, 'confirm', 3, review_token=current)['summary']['created'], 1)
        self.assertEqual(Payment.objects.get().user, owner)

    def test_standard_lesson_price_mismatch_and_unavailable_price_require_confirmation(self):
        pricing = CoursePricing.objects.get(templates=self.template)
        pricing.additional_person_fee = 500
        pricing.save(update_fields=['additional_person_fee'])
        self.template.max_capacity = 3
        self.template.save(update_fields=['max_capacity'])
        row = self.row(**{ORIGINAL: 1, FEE: 1})
        preview = self.preview(row)
        order, = preview['order_results']
        self.assertEqual(order['code'], 'price_mismatch')
        self.assertIn('系統 1,500 元，Excel 1 元', order['message_zh'])
        self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 0)
        pricing.is_active = False
        pricing.save(update_fields=['is_active'])
        refreshed = self.review(preview, 'confirm', 3)
        self.assertEqual(refreshed['summary']['created'], 0)
        self.assertIn('price_unavailable', [item['code'] for item in refreshed['order_results'][0]['issues']])
        self.assertEqual(self.review(refreshed, 'confirm', 3)['summary']['created'], 1)
        self.assertEqual(Payment.objects.get().DataJSON['amount'], 1)

    def test_conflicting_designation_or_unavailable_coach_can_be_deferred_explicitly(self):
        coach = self.coach()
        busy = self.occupy_coach(coach, self.day)
        # Counts as free qualified capacity, but cannot be scheduled automatically (language).
        for name in ('英文教練 A', '英文教練 B'):
            Coach.objects.filter(pk=self.coach(name).pk).update(languages=['en'])
        preview = self.preview(self.row(**{CUSTOMER_COACH: coach.pk}), self.row(**{KEY: 'unavailable'}))
        self.assertEqual([order['code'] for order in preview['order_results']], ['coach_conflict', 'no_available_coach'])
        self.assertTrue(all(order['can_defer_assignment'] for order in preview['order_results']))
        self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 0)
        self.assertEqual(self.review(preview, 'confirm', 3)['summary']['created'], 0)
        confirmed = self.review(preview, 'confirm', 3, defer_assignment=True)
        designated = Payment.objects.get().reservation_group.reservations.get()
        self.assertEqual(designated.status, 'manual_assignment_needed')
        self.assertTrue(designated.is_preferred_coach)
        self.assertIsNone(designated.preferred_coach)
        booking = designated.bookings.get()
        self.assertFalse(booking.is_scheduled)
        intent = designated.group.revisions.get().snapshot['import_manual_assignments'][str(booking.pk)]
        self.assertEqual(intent['requested_coach_id'], coach.pk)
        self.assertTrue(intent['reason'])
        self.assertEqual(busy.reservation.preferred_coach_id, coach.pk)
        refreshed = self.review(confirmed, 'confirm', 4, defer_assignment=True)
        self.assertEqual(refreshed['summary']['created'], 1)
        completed = self.review(refreshed, 'confirm', 4, defer_assignment=True)
        self.assertEqual(completed['summary']['created'], 2)
        self.assertEqual(Payment.objects.get(DataJSON__source_order_number='unavailable').reservation_group.reservations.get().status,
                         'manual_assignment_needed')

    def test_confirmation_refreshes_new_closure_and_manual_schedule_warnings(self):
        preview = self.preview(self.row())
        BookingClosure.objects.create(client=self.tenant, resort=self.resort, date_from=self.day, date_to=self.day)
        refreshed = self.review(preview, 'confirm', 3)
        self.assertEqual(refreshed['summary']['created'], 0)
        self.assertIn('closed', [item['code'] for item in refreshed['order_results'][0]['issues']])
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        future = datetime.combine(self.day + timedelta(days=1), time(9), TAIPEI)
        with patch('booking.order_import.staging.timezone.localtime', return_value=future):
            refreshed = self.review(refreshed, 'confirm', 3)
        self.assertEqual(refreshed['summary']['created'], 0)
        self.assertIn('manual_schedule', [item['code'] for item in refreshed['order_results'][0]['issues']])

    def test_edit_values_are_prefilled_and_audited_and_overbook_reason_survives(self):
        self.pool_coach()
        preview = self.preview(self.row(), self.row(**{KEY: 'second'}), self.row(**{KEY: 'third', DAY: self.day + timedelta(days=1)}))
        first = next(order for order in preview['order_results'] if order['row_number'] == 3)
        self.assertEqual(first['field_values'][3][START], '09:00')
        self.assertNotIn(EMAIL, first['field_values'][3])
        fields = self.hq.get(self.url + f"{preview['batch_id']}/fields/", {'row_number': 3})
        self.assertEqual(fields.status_code, 200)
        self.assertEqual(fields['Cache-Control'], 'private, no-store')
        self.assertEqual(fields.data['data'][3][EMAIL], self.row()[EMAIL])
        self.assertEqual(first['lesson_details'][0]['resort'], self.resort.display_name)
        rejected = self.hq.post(self.url + 'review/', {
            'batch_id': preview['batch_id'], 'operation': 'edit', 'row_number': 3,
            'edits': [{'row_number': 3, 'column': START, 'value': ''}],
        }, format='json')
        self.assertEqual(rejected.status_code, 409)
        changed = self.review(preview, 'edit', 3, edits=[{'row_number': 3, 'column': ORIGINAL, 'value': '1000'}])
        entry, = changed['summary']['edit_history']
        self.assertEqual(entry['reviewed_by_id'], self.actor.pk)
        self.assertTrue(entry['reviewed_at'])
        self.assertEqual(entry['changes'], [{'row_number': 3, 'column': ORIGINAL, 'before': None, 'after': '1000', 'cleared': False}])

        confirmed = self.review(changed, 'confirm', 4, allow_overbook=True, overbook_reason='合成收款資料')
        created, = confirmed['commit_results']
        self.assertEqual(created['overbook_reason'], '合成收款資料')
        refreshed = self.review(confirmed, 'confirm', 5)
        self.assertEqual(self.review(refreshed, 'confirm', 5)['summary']['created'], 2)
        self.assertEqual(OrderImportBatch.objects.get(pk=preview['batch_id']).overbook_reason, '合成收款資料')

    def test_priority_fees_bulk_guard_and_pending_edit(self):
        requested, manual, alternative = self.coach(), self.coach(), self.coach()
        self.template.max_capacity = 20
        self.template.save(update_fields=['max_capacity'])
        ResortFee.objects.create(resort=self.resort, fee_type='coach_general', price=100)
        orders = self.preview(
            self.row(**{KEY: 'SYNTHETIC-AUTO'}),
            self.row(**{KEY: 'SYNTHETIC-MANUAL', COACH: requested.pk}),
            self.row(**{KEY: 'SYNTHETIC-CUSTOMER', CUSTOMER_COACH: requested.pk, COACH_FEE: 0, ORIGINAL: 1000}),
            self.row(**{KEY: 'SYNTHETIC-MISSING', DAY: None}),
        )
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(Payment.objects.exists())
        by_row = {item['row_number']: item for item in orders['order_results']}
        self.assertIn('coach_conflict', [item['code'] for item in by_row[4]['issues']])
        self.assertTrue(by_row[5]['review_required'])
        mismatch = next(item for item in by_row[5]['issues'] if item['code'] == 'price_mismatch')
        self.assertIn('系統 100 元，Excel 0 元', mismatch['message_zh'])
        bulk = self.commit_response(orders).data['data']
        self.assertEqual(bulk['summary']['created'], 1)
        automatic_coach = Payment.objects.get().reservation_group.reservations.get().preferred_coach
        self.assertNotEqual(automatic_coach, requested)
        self.assertEqual(bulk['summary']['pending'], 3)
        refreshed = self.review(bulk, 'confirm', 5)
        self.assertEqual(refreshed['summary']['created'], 1)
        confirmed = self.review(refreshed, 'confirm', 5)
        designated = Payment.objects.get(DataJSON__source_order_number='SYNTHETIC-CUSTOMER').reservation_group.reservations.get()
        self.assertEqual((designated.preferred_coach, designated.is_preferred_coach, designated.coach_fee), (requested, True, 100))
        self.assertEqual(designated.payment_amount, 1000)
        edited = self.review(confirmed, 'edit', 4, edits=[{'row_number': 4, 'column': COACH, 'value': str((alternative if automatic_coach == manual else manual).pk)}])
        self.assertEqual(self.commit_response(edited).data['data']['summary']['created'], 2)
        confirmed = self.review(edited, 'confirm', 4)
        self.assertEqual(confirmed['summary']['created'], 3)
        self.review(confirmed, 'discard', 6)
        self.assertFalse(Payment.objects.filter(DataJSON__source_order_number='SYNTHETIC-MISSING').exists())

    def test_unavailable_and_late_collision_do_not_write(self):
        coach = self.coach()
        staged = self.preview(self.row(**{COACH: coach.pk}))
        self.assertEqual(staged['summary']['committable'], 1)
        existing = self.occupy_coach(coach, self.day)
        existing.reservation.status = 'auto_assigned'
        existing.reservation.save(update_fields=['status'])
        bulk = self.commit_response(staged).data['data']
        self.assertEqual(bulk['summary']['created'], 0)
        self.assertEqual(bulk['order_results'][0]['code'], 'coach_conflict')
        preview = self.preview(self.row())
        self.assertEqual(preview['order_results'][0]['code'], 'no_available_coach')
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(existing.reservation.preferred_coach, coach)

    def test_reimport_uses_same_receipt_and_phone_account_and_hides_archived_results(self):
        coach = self.coach()
        first = self.preview(self.row(**{COACH: coach.pk}))
        created = self.commit_response(first).data['data']['commit_results'][0]
        payment = Payment.objects.get()
        member = payment.user
        original_created_at = payment.created_at
        original_number = created['order_number']
        group_id = payment.reservation_group_id
        ReservationGroup.all_objects.filter(pk=group_id).update(is_deleted=True)
        Payment.all_objects.filter(pk=payment.pk).update(is_deleted=True)
        history = self.hq.get(self.url + str(first['batch_id']) + '/').data['data']
        self.assertNotIn(original_number, json.dumps(history))
        preview = self.preview(self.row(**{EMAIL: 'replacement@example.test', COACH: coach.pk}))
        self.assertIn('replacement_receipt', [item['code'] for item in preview['order_results'][0]['issues']])
        self.assertNotIn(original_number, json.dumps(preview))
        self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 0)
        ref = preview['order_results'][0]['member_choices'][0]['ref']
        self.assertEqual(self.review(preview, 'confirm', 3, member_choice='new')['summary']['created'], 0)
        data = self.review(preview, 'confirm', 3, member_choice=ref)
        new = data['commit_results'][0]
        self.assertNotEqual(new['order_id'], group_id)
        payment.refresh_from_db()
        self.assertEqual(Payment.all_objects.count(), 1)
        self.assertEqual((payment.reservation_group_id, payment.created_at, payment.user), (new['order_id'], original_created_at, member))
        self.assertFalse(payment.is_deleted)
        self.assertEqual(payment.DataJSON['import_predecessor_ids'], [group_id])
        self.assertFalse(User.objects.filter(email='replacement@example.test').exists())
        self.assertEqual(OrderAmendment.objects.count(), 0)
        self.assertEqual(self.review(preview, 'confirm', 3)['commit_results'], [new])
        duplicate = self.preview(self.row(**{COACH: coach.pk}))
        self.assertEqual(duplicate['order_results'][0]['code'], 'source_order_conflict')

    def test_reimport_archived_adjustments_reuses_the_main_receipt_and_exports_history(self):
        self.flags(order_refund_charge_enabled=True)
        bank = PaymentAccount.objects.create(
            client=self.tenant, name='Fixture bank', bank_name='Fixture bank',
            account_number='FIXTURE-001', account_holder='Fixture account',
        )
        bank.campuses.add(self.campus)
        bank.resorts.add(self.resort)
        row = self.row(**{ORIGINAL: 1300, RECEIVED: 1000})
        first = self.commit(self.preview(row))
        payment = Payment.objects.get()
        original_group = payment.reservation_group
        receipt = payment.DataJSON['settlement']
        amendment, event = self.add_settled_amendment(original_group)
        extra_payment = Payment.objects.create(
            reservation_group=original_group, status='paid', DataJSON={'source_order_number': row[KEY], 'amount': 50},
        )
        with transaction.atomic():
            archive = order_archive.apply_archive(self.tenant, self.actor, order_archive.build_archive_plan(
                self.tenant, import_batch=first['batch_id'],
            ))
        for item in (amendment, event, extra_payment, payment):
            item.refresh_from_db()
            self.assertTrue(item.is_deleted)

        preview = self.preview(row)
        result, = preview['order_results']
        self.assertIn('replacement_receipt', [issue['code'] for issue in result['issues']])
        self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 0)
        replacement, = self.review(preview, 'confirm', 3)['commit_results']
        new_group = ReservationGroup.objects.live().get(pk=replacement['order_id'])
        payment.refresh_from_db()
        self.assertEqual((payment.reservation_group_id, payment.user_id), (new_group.pk, original_group.user_id))
        self.assertEqual(payment.DataJSON['settlement'], receipt)
        self.assertEqual(payment.DataJSON['import_predecessor_ids'], [original_group.pk])
        self.assertEqual(available_refund(new_group, payment, 'TWD'), 1000)
        self.assertEqual(new_group.amendments.live().get().status, 'topup_due')
        self.assertEqual(Payment.all_objects.count(), 2)
        self.assertEqual(Payment.objects.live().count(), 1)
        with self.assertRaisesMessage(order_archive.ArchiveError, '付款與還原衝突'):
            order_archive.restore_archive(self.tenant, archive, self.actor)

        with TemporaryDirectory() as directory:
            path = Path(directory) / 'history.csv'
            call_command('export_import_adjustments', '--client-code', self.tenant.internal_code,
                         '--order-ids', str(original_group.pk), '--csv', str(path), stdout=io.StringIO())
            with path.open(encoding='utf-8-sig', newline='') as source:
                exported = list(csv.DictReader(source))
        self.assertEqual(len(exported), 3)
        self.assertEqual({entry['來源訂單編號'] for entry in exported}, {row[KEY]})
        self.assertEqual({entry['已付金額'] for entry in exported}, {'0', '50', '250'})

    def test_unarchived_adjustment_or_payment_blocks_even_single_review(self):
        row = self.row()
        self.commit(self.preview(row))
        original = Payment.objects.get()
        group = original.reservation_group
        amendment, event = self.add_settled_amendment(group)
        extra = Payment.objects.create(reservation_group=group, status='paid')

        def assert_blocked(code):
            preview = self.preview(row)
            result, = preview['order_results']
            self.assertEqual(result['status'], 'error')
            self.assertTrue(result['review_required'])
            self.assertIn(code, [issue['code'] for issue in result['issues']])
            self.assertEqual(self.commit_response(preview).data['data']['summary']['created'], 0)
            self.assertEqual(self.review(preview, 'confirm', 3)['summary']['created'], 0)

        assert_blocked('source_order_conflict')
        with transaction.atomic():
            order_archive.apply_archive(self.tenant, self.actor, order_archive.build_archive_plan(self.tenant, [group.pk]))
        for child in (amendment, amendment.revision, event, extra):
            with self.subTest(model=type(child).__name__):
                manager = type(child).all_objects
                manager.filter(pk=child.pk).update(is_deleted=False)
                assert_blocked('replacement_receipt_conflict')
                manager.filter(pk=child.pk).update(is_deleted=True)
        self.assertEqual(ReservationGroup.all_objects.count(), 1)
        self.assertEqual(Payment.all_objects.count(), 2)

    def test_confirmation_writes_one_reservation_for_compatible_days(self):
        coach = self.coach()
        staged = self.preview(
            self.row(**{KEY: 'SYNTHETIC-MULTIDAY', COACH: coach.pk, ORIGINAL: 1000, RECEIVED: 2000}),
            self.row(**{KEY: 'SYNTHETIC-MULTIDAY', DAY: self.day + timedelta(days=2), COACH: coach.pk, ORIGINAL: 1000}),
        )
        self.assertFalse(ReservationGroup.objects.exists())
        self.assertEqual(staged['summary']['committable'], 1)
        confirmed = self.commit_response(staged).data['data']
        reservation = Reservation.objects.get()
        self.assertEqual(reservation.bookings.count(), 2)
        self.assertEqual(reservation.members.count(), 2)
        self.assertEqual(reservation.payment_amount, 2000)
        result, = confirmed['commit_results']
        self.assertEqual(result['reviewed_by_id'], self.actor.pk)
        self.assertTrue(result['reviewed_at'])


class ImportPartialFailureTests(ImportFixtures, TestCase):
    """單堂找不到教練只標那一堂、逾時要說逾時、預覽標出誰占用與客人指定。"""

    def three_day_order(self, key='0001'):
        rows = [self.row(**{KEY: key, DAY: self.day + timedelta(days=offset), ORIGINAL: 1000}) for offset in range(3)]
        rows[0][RECEIVED] = 3000
        return rows

    def issues_of(self, order):
        return [(item['code'], item['row_number']) for item in order['issues'] if item['level'] == 'error']

    def test_one_lesson_without_a_coach_does_not_fail_the_rest_of_the_order(self):
        coach = self.pool_coach()
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        self.occupy_coach(coach, self.day + timedelta(days=1))
        preview = self.preview(*self.three_day_order())
        order, = preview['order_results']

        self.assertEqual(self.issues_of(order), [('no_available_coach', 4)], '只有中間那一天沒有教練')
        self.assertEqual([lesson['coach'] for lesson in order['lesson_details']], [coach.name, None, coach.name])
        self.assertTrue(order['can_defer_assignment'])

        confirmed = self.review(preview, 'confirm', 3, defer_assignment=True, allow_overbook=True, overbook_reason='QA 超賣')
        self.assertEqual(confirmed['summary']['created'], 1)
        by_day = {booking.date: booking.reservation for booking in Booking.objects.filter(
            reservation__group__payments__DataJSON__source_order_number='0001')}
        self.assertEqual(by_day[self.day].status, 'auto_assigned')
        self.assertEqual(by_day[self.day + timedelta(days=2)].status, 'auto_assigned')
        self.assertEqual(by_day[self.day + timedelta(days=1)].status, 'manual_assignment_needed')
        self.assertIsNone(by_day[self.day + timedelta(days=1)].preferred_coach_id)
        self.assertEqual(by_day[self.day].preferred_coach_id, coach.pk)

    def test_search_timeout_is_reported_as_a_timeout_not_as_no_available_coach(self):
        from booking.order_scheduler import ReoptimizationTimedOut

        self.coach()
        with patch('booking.order_import.staging._solve', side_effect=ReoptimizationTimedOut):
            preview = self.preview(*self.three_day_order())
        order, = preview['order_results']
        codes = {code for code, _ in self.issues_of(order)}
        self.assertEqual(codes, {'schedule_timeout'})
        messages = {item['message_zh'] for item in order['issues'] if item['code'] == 'schedule_timeout'}
        self.assertTrue(all('逾時' in message and '不是沒有教練' in message for message in messages), messages)
        self.assertTrue(order['can_defer_assignment'], '逾時的課可以先建單待人工排課')

    def test_coach_search_timeout_before_solving_is_also_a_timeout(self):
        from booking.order_scheduler import ReoptimizationTimedOut

        self.coach()
        with patch('booking.order_import.staging.get_feasible_coaches', side_effect=ReoptimizationTimedOut):
            preview = self.preview(*self.three_day_order())
        order, = preview['order_results']
        self.assertEqual({code for code, _ in self.issues_of(order)}, {'schedule_timeout'})

    def test_a_lesson_blocked_by_an_unconfirmed_order_names_the_occupying_row(self):
        self.pool_coach()
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        preview = self.preview(self.row(**{KEY: 'first'}), self.row(**{KEY: 'second'}))
        by_key = {order['group_key']: order for order in preview['order_results']}
        self.assertEqual(self.issues_of(by_key['first']), [])
        issue = next(item for item in by_key['second']['issues'] if item['code'] == 'no_available_coach')
        self.assertIn('第 3 列', issue['message_zh'])
        self.assertIn('還沒建立', issue['message_zh'])

    def test_a_lesson_with_no_qualified_coach_keeps_the_plain_message(self):
        self.pool_coach()
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        CoachCourseLevel.objects.all().delete()
        preview = self.preview(self.row())
        order, = preview['order_results']
        issue = next(item for item in order['issues'] if item['code'] == 'no_available_coach')
        self.assertNotIn('第', issue['message_zh'].split('列')[0] if '列' in issue['message_zh'] else '')
        self.assertIn('沒有符合', issue['message_zh'])

    def test_preview_marks_which_lessons_are_customer_designated(self):
        requested = self.coach('Elma')
        preview = self.preview(
            self.row(**{KEY: 'designated', CUSTOMER_COACH: requested.pk, ORIGINAL: 1000}),
            self.row(**{KEY: 'plain', DAY: self.day + timedelta(days=3)}),
        )
        by_key = {order['group_key']: order for order in preview['order_results']}
        lesson, = by_key['designated']['lesson_details']
        self.assertEqual((lesson['designated'], lesson['requested_coach']), (True, 'Elma'))
        plain, = by_key['plain']['lesson_details']
        self.assertEqual((plain['designated'], plain['requested_coach']), (False, None))

    def test_creation_time_scheduling_failure_only_marks_the_reservation_that_failed(self):
        from booking.order_import import service

        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        reservations = [Reservation.objects.create(
            group=group, resort=self.resort, course_template=self.template, course_type=self.kind, status='created',
            max_ability_level='no_exp') for _ in range(2)]
        coach = self.coach()
        for index, reservation in enumerate(reservations):
            Booking.objects.create(reservation=reservation, date=self.day + timedelta(days=index * 3),
                                   start_time=time(9), end_time=time(12))
        failing, passing = reservations

        def fake_assign(reservations_to_assign=None, **kwargs):
            if len(reservations_to_assign) > 1 or any(row.pk == failing.pk for row in reservations_to_assign):
                return False, {'error': '找不到教練', 'reservation_id': failing.pk}
            row = reservations_to_assign[0]
            Reservation.objects.filter(pk=row.pk).update(preferred_coach=coach, status='auto_assigned')
            return True, {}

        batch = OrderImportBatch.objects.create(client=self.tenant, filename='x.xlsx', file_sha256='0' * 64)
        lessons = [(3, failing, None), (4, passing, None)]
        with patch.object(service, 'assign_coachs', side_effect=fake_assign):
            results, _ = service.schedule_imported_lessons(batch, group, lessons)
        failing.refresh_from_db()
        passing.refresh_from_db()
        self.assertEqual(failing.status, 'auto_assignment_failed')
        self.assertEqual((passing.status, passing.preferred_coach_id), ('auto_assigned', coach.pk))
        self.assertEqual([(row['row_number'], row['status']) for row in results], [(3, 'manual'), (4, 'assigned')])

    # ---- 獨立審查第 1 輪（第 3、4 條）----

    def test_an_order_with_a_failed_lesson_does_not_hold_the_coach_for_later_orders(self):
        from booking.order_import import staging

        self.pool_coach()
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        failing_day = self.day + timedelta(days=1)
        real = staging._solve

        def solve(parts, tenant_id, check, fixed=None):
            # 第 2 天單獨試排時失敗（模擬那一堂排不進去），其他照常。
            if len(parts) == 1 and parts[0].slots[0][0] == failing_day:
                return None
            return real(parts, tenant_id, check, fixed)

        with patch.object(staging, '_solve', side_effect=solve):
            preview = self.preview(*self.three_day_order('first'), self.row(**{KEY: 'second'}))
        by_key = {order['group_key']: order for order in preview['order_results']}
        self.assertEqual(self.issues_of(by_key['first']), [('no_available_coach', 4)], '第 2 天沒有教練，整張單有錯誤')
        self.assertEqual(self.issues_of(by_key['second']), [], '有錯誤的單不能替第 1 天預占教練而擋住後面的正常單')

    def test_fixed_lessons_of_the_same_order_are_given_to_the_solver(self):
        from booking.order_import import staging

        requested = self.coach('Elma')
        self.coach('乙')
        rows = [
            self.row(**{KEY: 'mixed', CUSTOMER_COACH: requested.pk, ORIGINAL: 1000}),
            self.row(**{KEY: 'mixed', DAY: self.day + timedelta(days=1), ORIGINAL: 1000}),
        ]
        rows[0][RECEIVED] = 2000
        real = staging._solve
        seen = []

        def spy(parts, tenant_id, check, fixed=None):
            seen.append(fixed)
            return real(parts, tenant_id, check, fixed)

        with patch.object(staging, '_solve', side_effect=spy):
            preview = self.preview(*rows)
        entries = [entry for fixed in seen if fixed for entries in fixed.values() for entry in entries]
        self.assertTrue(entries and all(entry[3] == requested.pk for entry in entries), seen)
        order, = preview['order_results']
        self.assertEqual(self.issues_of(order), [])

    def test_a_lesson_held_by_an_unconfirmed_order_keeps_that_reason_when_the_other_coach_is_busy(self):
        first_coach = self.pool_coach()
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        other = self.coach('乙')
        self.occupy_coach(other, self.day)
        preview = self.preview(self.row(**{KEY: 'first'}), self.row(**{KEY: 'second'}))
        by_key = {order['group_key']: order for order in preview['order_results']}
        self.assertEqual(self.issues_of(by_key['first']), [])
        issue = next(item for item in by_key['second']['issues'] if item['code'] == 'no_available_coach')
        self.assertIn('第 3 列', issue['message_zh'], '同批占用的原因不能被一般忙碌訊息蓋掉')
        self.assertIsNotNone(first_coach)

    def test_failed_batch_is_retried_per_day_before_per_reservation(self):
        from booking.order_import import service

        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        coach = self.coach()
        reservations = []
        for day_offset in (0, 0, 3):
            reservation = Reservation.objects.create(
                group=group, resort=self.resort, course_template=self.template, course_type=self.kind,
                status='created', max_ability_level='no_exp')
            Booking.objects.create(reservation=reservation, date=self.day + timedelta(days=day_offset),
                                   start_time=time(9) if len(reservations) == 0 else time(13),
                                   end_time=time(12) if len(reservations) == 0 else time(16))
            reservations.append(reservation)
        morning, afternoon, later = reservations
        attempts = []

        def fake_assign(reservations_to_assign=None, **kwargs):
            ids = [row.pk for row in reservations_to_assign]
            attempts.append(ids)
            if len(ids) == 3:
                return False, {'error': '整批排不進去', 'reservation_id': morning.pk}
            Reservation.objects.filter(pk__in=ids).update(preferred_coach=coach, status='auto_assigned')
            return True, {}

        batch = OrderImportBatch.objects.create(client=self.tenant, filename='x.xlsx', file_sha256='0' * 64)
        lessons = [(3, morning, None), (4, afternoon, None), (5, later, None)]
        with patch.object(service, 'assign_coachs', side_effect=fake_assign):
            results, _ = service.schedule_imported_lessons(batch, group, lessons)
        self.assertEqual(attempts, [[morning.pk, afternoon.pk, later.pk], [morning.pk, afternoon.pk], [later.pk]],
                         '同一天的上午、下午要一起排，不能拆成逐堂各排')
        self.assertEqual([row['status'] for row in results], ['assigned'] * 3)

    def test_a_same_day_unit_that_fails_falls_back_to_each_reservation(self):
        from booking.order_import import service

        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        coach = self.coach()
        pair = []
        for start in (9, 13):
            reservation = Reservation.objects.create(
                group=group, resort=self.resort, course_template=self.template, course_type=self.kind,
                status='created', max_ability_level='no_exp')
            Booking.objects.create(reservation=reservation, date=self.day, start_time=time(start), end_time=time(start + 3))
            pair.append(reservation)
        morning, afternoon = pair

        def fake_assign(reservations_to_assign=None, **kwargs):
            if len(reservations_to_assign) > 1 or reservations_to_assign[0].pk == afternoon.pk:
                return False, {'error': '排不進去', 'reservation_id': afternoon.pk}
            Reservation.objects.filter(pk=reservations_to_assign[0].pk).update(preferred_coach=coach, status='auto_assigned')
            return True, {}

        batch = OrderImportBatch.objects.create(client=self.tenant, filename='x.xlsx', file_sha256='0' * 64)
        with patch.object(service, 'assign_coachs', side_effect=fake_assign):
            results, _ = service.schedule_imported_lessons(batch, group, [(3, morning, None), (4, afternoon, None)])
        self.assertEqual([(row['row_number'], row['status']) for row in results], [(3, 'assigned'), (4, 'manual')])


class ConcurrentImportStagingTests(ImportFixtures, TransactionTestCase):
    def compete(self, first, second, **review_options):
        winner_writing = Event()
        competitor_started = Event()

        def wait_with_lock(*args, **kwargs):
            winner_writing.set()
            if not competitor_started.wait(15):
                raise RuntimeError('Second import did not start')
            return create_order(*args, **kwargs)

        def worker(batch_id, *, competitor=False):
            close_old_connections()
            try:
                if competitor:
                    competitor_started.set()
                batch = review_batch(self.tenant, self.actor, batch_id, **review_options)
                return batch.summary
            finally:
                connections.close_all()

        with patch('booking.order_import.staging.create_order', side_effect=wait_with_lock), ThreadPoolExecutor(max_workers=2) as pool:
            winning = pool.submit(worker, first.pk)
            self.assertTrue(winner_writing.wait(15))
            competing = pool.submit(worker, second.pk, competitor=True)
            self.assertEqual(winning.result(timeout=30)['created'], 1)
            self.assertEqual(competing.result(timeout=30)['created'], 0)
        return worker

    @skipUnlessDBFeature('has_select_for_update')
    def test_distinct_batches_and_same_batch_retry_post_once(self):
        first = preview_general(self.tenant, self.actor, 'synthetic.xlsx', xlsx([self.row()]))
        second = preview_general(self.tenant, self.actor, 'synthetic.xlsx', xlsx([self.row()]))
        worker = self.compete(first, second, operation='bulk')
        with ThreadPoolExecutor(max_workers=2) as pool:
            retries = [pool.submit(worker, first.pk) for _ in range(2)]
            self.assertEqual([retry.result(timeout=30)['created'] for retry in retries], [1, 1])
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(ReservationGroup.objects.count(), 1)

    @skipUnlessDBFeature('has_select_for_update')
    def test_distinct_batches_reimport_one_archived_adjusted_order_once(self):
        content = xlsx([self.row()])
        original = preview_general(self.tenant, self.actor, 'synthetic.xlsx', content)
        review_batch(self.tenant, self.actor, original.pk, operation='bulk')
        payment = Payment.objects.live().get()
        group = payment.reservation_group
        amendment, _ = self.add_settled_amendment(group)
        with transaction.atomic():
            order_archive.apply_archive(self.tenant, self.actor, order_archive.build_archive_plan(self.tenant, [group.pk]))
        first = preview_general(self.tenant, self.actor, 'synthetic.xlsx', content)
        second = preview_general(self.tenant, self.actor, 'synthetic.xlsx', content)
        self.compete(first, second, operation='confirm', row_number=3)
        current = ReservationGroup.objects.live().get()
        self.assertEqual(Payment.all_objects.count(), 1)
        self.assertEqual(current.payments.live().get().pk, payment.pk)
        self.assertEqual(ReservationGroup.all_objects.count(), 2)
        amendment.refresh_from_db()
        self.assertTrue(amendment.is_deleted)
