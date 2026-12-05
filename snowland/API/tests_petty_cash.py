import csv
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Coach.petty_cash_models import PettyCashAccount, PettyCashEntry, PettyCashExpense
from Coach.vehicle_models import VehicleCharge, VehicleDeduction, VehicleExpense, VehicleTrip
from Control.models import TenantStaffMembership
from booking.insurance_ledger_models import InsuranceLedgerEntry, InsurancePrepaidAccount

from .tests_vehicles import png_bytes, vehicle_fixture


class PettyCashFixture:
    management = '/api/admin/qa-vehicles/vehicle-petty-cash/'
    personal = '/api/admin/qa-vehicles/coach/vehicle-petty-cash/'

    def setUp(self):
        super().setUp()
        self.tenant, self.campus, _, _, _, coaches, self.vehicle_reviewer, self.superuser = vehicle_fixture()
        self.coach, self.rider, self.other_coach = coaches
        self.applicant = self.coach.user
        self.finance = User.objects.create_user('qa-petty-cash-finance')
        self.finance_membership = TenantStaffMembership.objects.create(
            client=self.tenant, user=self.finance, is_manager=True, role='assistant',
            all_campuses=True, admin_permissions=['vehicle_petty_cash_finance'],
        )
        self.applicant_membership = TenantStaffMembership.objects.get(client=self.tenant, user=self.applicant)
        self.applicant_membership.vehicle_petty_cash_apply = True
        self.applicant_membership.save()
        self.api = APIClient()
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(PRIVATE_COURSE_MEDIA_ROOT=directory))

    def call(self, user, method, url, expected=200, data=None, format='json', api=None):
        api = api or self.api
        api.force_authenticate(user)
        if method == 'get':
            response = api.get(url, data=data)
        else:
            response = api.post(url, data=data or {}, format=format)
        self.assertEqual(response.status_code, expected, getattr(response, 'data', response))
        return response

    def deposit(self, amount=1000, expected=201, **fields):
        return self.call(self.finance, 'post', self.management, expected=expected, format='multipart',
                         data={'request_id': str(uuid4()), 'amount': amount, 'voucher': 'QA-TRANSFER-1', **fields})

    def apply(self, amount=600, expected=201, user=None, **fields):
        return self.call(user or self.applicant, 'post', self.personal, expected=expected, format='multipart', data={
            'request_id': str(uuid4()), 'amount': amount, 'expense_date': '2026-01-01', 'category': 'fuel',
            'purpose': '例行車務採買', 'standalone_confirmed': 'true',
            'receipt': SimpleUploadedFile('fake.png', png_bytes(), 'image/png'), **fields,
        })

    def decision(self, expense, action='approve', expected=200, user=None, **fields):
        return self.call(user or self.finance, 'post', f'{self.management}expenses/{expense}/{action}/', expected, fields)

    def ledger_ref(self, entry, ref, expected=200):
        return self.call(self.finance, 'post', f'{self.management}entries/{entry}/ledger-ref/', expected, {'ledger_ref': ref})

    def state(self, balance, version):
        account = PettyCashAccount.objects.get(client=self.tenant)
        self.assertEqual((account.balance, account.version, account.currency), (balance, version, 'JPY'))
        return account

    def linkable(self, *, status='reviewed', purpose='business', driver=None, campus=None):
        moment = timezone.now()
        trip = VehicleTrip.objects.create(
            campus=campus or self.campus, driver=driver or self.coach, purpose=purpose, status=status,
            starts_at=moment - timedelta(hours=2), ends_at=moment, returned_at=moment,
        )
        return VehicleExpense.objects.create(trip=trip, kind='fuel', amount_yen=600)


class PettyCashTests(PettyCashFixture, TestCase):
    def test_archived_trip_hides_expense_receipt_and_export_without_reposting(self):
        self.deposit(2000)
        source = self.linkable()
        linked = self.apply(vehicle_expense_id=source.pk).data['data']
        stand_alone = self.apply(amount=200).data['data']
        for row in (linked, stand_alone):
            self.decision(row['id'], reason='')
        source.trip.is_deleted = True
        source.trip.save(update_fields=['is_deleted'])
        for user, path in ((self.finance, self.management), (self.applicant, self.personal)):
            data = self.call(user, 'get', path).data['data']
            self.assertEqual([row['id'] for row in data['expenses']['rows']], [stand_alone['id']])
            self.assertEqual(data['balance'], '1200')
            self.assertTrue(data['includes_archived_entries'])
        self.call(self.applicant, 'get', linked['receipt_url'], expected=404)
        export = self.call(self.finance, 'get', self.management + 'export/')
        body = export.content if not export.streaming else b''.join(export.streaming_content)
        linked_entry = PettyCashEntry.objects.get(expense_id=linked['id'])
        standalone_entry = PettyCashEntry.objects.get(expense_id=stand_alone['id'])
        self.assertNotIn(linked_entry.ledger_source.encode(), body)
        self.assertIn(standalone_entry.ledger_source.encode(), body)
        self.state(1200, 3)

    def test_deposit_and_approval_are_idempotent_and_preserve_running_balance(self):
        self.assertEqual(self.call(self.applicant, 'get', self.personal).data['data']['balance'], '0')
        self.assertFalse(PettyCashAccount.objects.exists())
        request_id = str(uuid4())
        deposit = self.deposit(request_id=request_id).data['data']
        self.assertEqual(self.deposit(request_id=request_id, expected=200).data['data']['id'], deposit['id'])
        self.deposit(amount=1, request_id=request_id, expected=400)
        account = self.state(1000, 1)
        request_id = str(uuid4())
        expense = self.apply(request_id=request_id).data['data']
        self.assertEqual(self.apply(request_id=request_id, expected=200).data['data']['id'], expense['id'])
        self.assertEqual(expense['status'], 'pending')
        self.assertEqual(self.decision(expense['id']).data['data']['ledger_status'], 'pending')
        self.assertEqual(self.decision(expense['id']).data['data']['status'], 'approved')
        self.state(400, 2)
        self.assertEqual(list(account.entries.order_by('pk').values_list('kind', 'amount', 'balance_after')),
                         [('deposit', 1000, 1000), ('expense', 600, 400)])
        self.assertFalse(InsurancePrepaidAccount.objects.exists())
        self.assertFalse(InsuranceLedgerEntry.objects.exists())
        self.assertFalse(VehicleCharge.objects.exists())
        self.assertFalse(VehicleDeduction.objects.exists())

    def test_insufficient_funds_remain_pending_then_funding_allows_approval(self):
        expense = self.apply().data['data']['id']
        self.decision(expense, expected=400)
        account = self.state(0, 0)
        self.assertEqual(account.expenses.get().status, 'pending')
        self.assertFalse(account.entries.exists())
        self.deposit(600)
        self.decision(expense)
        self.state(0, 2)

    def test_rejection_requires_reason_and_never_deducts(self):
        self.deposit()
        expense = self.apply().data['data']['id']
        self.decision(expense, 'reject', expected=400)
        rejected = self.decision(expense, 'reject', reason='請補正核對憑據').data['data']
        self.assertEqual((rejected['status'], rejected['reason']), ('rejected', '請補正核對憑據'))
        self.decision(expense, expected=400)
        self.assertEqual(self.state(1000, 1).entries.count(), 1)

    def test_posting_and_reversal_keep_both_sources_and_exclude_cash_transfers(self):
        self.deposit()
        expense = self.apply(purpose='  =1+1').data['data']['id']
        self.decision(expense, reason='收據已核對')
        self.decision(expense, 'reverse', expected=400)
        self.decision(expense, 'reverse', reason='原始費用重複列帳')
        self.decision(expense, 'reverse', reason='相同請求重送')
        self.decision(expense, expected=400)
        account = self.state(1000, 3)
        original = account.entries.get(kind='expense')
        reversal = account.entries.get(kind='reversal')
        self.assertEqual(account.expenses.get().review_reason, '收據已核對')
        self.assertEqual(reversal.note, '原始費用重複列帳')

        def export():
            response = self.call(self.finance, 'get', self.management + 'export/')
            return list(csv.DictReader(StringIO(response.content.decode('utf-8-sig'))))

        first, second = export()
        self.assertEqual((first['source_id'], second['source_id']), (original.ledger_source, reversal.ledger_source))
        self.assertEqual(first['purpose'], "'=1+1")
        self.assertEqual(second['reverses_source_id'], first['source_id'])
        self.assertEqual((first['expense_amount'], second['expense_amount']), ('600', '-600'))
        self.assertEqual(export(), [first, second])
        self.ledger_ref(account.entries.get(kind='deposit').pk, 'QA-TRANSFER-1', expected=404)
        self.ledger_ref(reversal.pk, 'QA-002', expected=400)
        self.assertEqual(self.ledger_ref(original.pk, 'QA-001').data['data']['ledger_status'], 'posted')
        self.ledger_ref(original.pk, 'QA-001')
        self.ledger_ref(original.pk, 'QA-REWRITE', expected=400)
        self.assertEqual(export(), [second])
        personal = self.call(self.applicant, 'get', self.personal, data={'entry_status': 'pending'}).data['data']
        self.assertEqual(personal['expenses']['rows'][0]['ledger_status'], 'pending')
        self.assertEqual([row['id'] for row in personal['entries']['rows']], [reversal.pk])
        self.ledger_ref(reversal.pk, 'QA-002')
        self.assertEqual(export(), [])
        personal = self.call(self.applicant, 'get', self.personal).data['data']
        self.assertEqual(personal['expenses']['rows'][0]['ledger_status'], 'posted')
        self.assertEqual([row['ledger_ref'] for row in personal['entries']['rows']], ['QA-002', 'QA-001'])

    def test_dual_role_cannot_self_review_and_existing_vehicle_roles_are_insufficient(self):
        self.deposit()
        expense = self.apply().data['data']['id']
        for user in (self.vehicle_reviewer, self.superuser, self.other_coach.user):
            self.call(user, 'get', self.management, 403)
        self.finance_membership.all_campuses = False
        self.finance_membership.save()
        self.call(self.finance, 'get', self.management, 403)
        self.applicant_membership.is_manager = self.applicant_membership.all_campuses = True
        self.applicant_membership.role = 'hq_admin'
        self.applicant_membership.admin_permissions = ['vehicle_petty_cash_finance']
        self.applicant_membership.save()
        self.decision(expense, expected=403, user=self.applicant)
        self.decision(expense, 'reject', expected=403, user=self.applicant, reason='自審')
        self.assertEqual(self.state(1000, 1).expenses.get().status, 'pending')

    def test_tenant_authority_receipt_validation_and_owner_only_download(self):
        other = Client.objects.create(name='QA Other Tenant', internal_code='qa-other-petty')
        other_finance = User.objects.create_user('qa-other-finance')
        TenantStaffMembership.objects.create(client=other, user=other_finance, is_manager=True, role='hq_admin',
                                             all_campuses=True, admin_permissions=['vehicle_petty_cash_finance'])
        other_membership = TenantStaffMembership.objects.get(client=self.tenant, user=self.other_coach.user)
        other_membership.vehicle_petty_cash_apply = True
        other_membership.save()
        self.apply(expected=403, user=self.rider.user)
        self.apply(expected=400, receipt=SimpleUploadedFile('bad.png', b'not a photo', 'image/png'))
        self.apply(expected=400, amount=0)
        self.apply(expected=400, standalone_confirmed='false')
        item = self.apply().data['data']
        storage_key = PettyCashExpense.objects.get(pk=item['id']).receipt.name
        self.assertIn('/expenses/', storage_key)
        self.assertNotIn('fake.png', storage_key)
        for user, url in [
            (self.applicant, item['receipt_url']),
            (self.finance, f"{self.management}expenses/{item['id']}/receipt/"),
        ]:
            response = self.call(user, 'get', url)
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.assertEqual(b''.join(response.streaming_content), png_bytes())
        self.call(self.other_coach.user, 'get', item['receipt_url'], 403)
        self.call(other_finance, 'get', f"{self.management}expenses/{item['id']}/receipt/", 403)
        self.call(other_finance, 'get', f"{self.management}expenses/{item['id']}/receipt/".replace('qa-vehicles', other.internal_code), 404)
        self.assertEqual(self.call(self.other_coach.user, 'get', self.personal).data['data']['expenses']['rows'], [])
        deposit = self.deposit(receipt=SimpleUploadedFile('deposit.png', png_bytes(), 'image/png')).data['data']
        response = self.call(self.finance, 'get', deposit['receipt_url'])
        self.assertEqual(b''.join(response.streaming_content), png_bytes())
        self.call(self.applicant, 'get', deposit['receipt_url'], 403)
        self.applicant_membership.is_coach = False
        self.applicant_membership.save()
        self.call(self.applicant, 'get', item['receipt_url'], 403)

    def test_vehicle_expense_has_one_funding_path_and_no_payroll_charge(self):
        settled = self.linkable(status='settled')
        private = self.linkable(purpose='private')
        another_driver = self.linkable(driver=self.rider)
        source = self.linkable()
        self.deposit()
        options = self.call(self.applicant, 'get', self.personal).data['data']['vehicle_expenses']
        self.assertEqual([item['id'] for item in options], [source.pk])
        for bad_source in (settled, private, another_driver):
            self.apply(vehicle_expense_id=bad_source.pk, expected=400)
        self.apply(vehicle_expense_id=source.pk, category='toll', expected=400)
        expense = self.apply(vehicle_expense_id=source.pk, standalone_confirmed='false').data['data']['id']
        self.apply(vehicle_expense_id=source.pk, expected=400)
        vehicle_url = '/api/admin/qa-vehicles/vehicles/'
        data = {'action': 'settle', 'trip': source.trip_id}
        self.call(self.superuser, 'post', vehicle_url, 400, data)
        self.decision(expense)
        trip = self.call(self.superuser, 'post', vehicle_url, data=data).data['data']
        self.assertEqual(trip['status'], 'settled')
        self.assertFalse(trip['expenses'][0]['reimbursable'])
        self.assertEqual(trip['expenses'][0]['petty_cash_status'], 'approved')
        self.apply(vehicle_expense_id=source.pk, expected=400)
        self.assertFalse(VehicleCharge.objects.exists())
        self.assertFalse(VehicleDeduction.objects.exists())

    def test_rejected_link_restores_existing_vehicle_path(self):
        source = self.linkable()
        expense = self.apply(vehicle_expense_id=source.pk).data['data']['id']
        self.decision(expense, 'reject', reason='由行程費用核對')
        trip = self.call(self.superuser, 'post', '/api/admin/qa-vehicles/vehicles/',
                         data={'action': 'settle', 'trip': source.trip_id}).data['data']
        self.assertTrue(trip['expenses'][0]['reimbursable'])
        self.assertFalse(PettyCashEntry.objects.exists())

    def test_linked_vehicle_expense_cannot_be_removed_or_rewritten_in_return_correction(self):
        source = self.linkable()
        trip = source.trip
        trip.departure_km, trip.return_km, trip.return_photo = 100, 120, 'vehicle-trips/qa-return.png'
        trip.save(update_fields=['departure_km', 'return_km', 'return_photo'])
        self.deposit()
        expense = self.apply(vehicle_expense_id=source.pk).data['data']['id']
        self.decision(expense)
        desk = '/api/admin/qa-vehicles/coach/vehicles/'
        claimed_row = {'id': source.pk, 'kind': 'fuel', 'amount_yen': 600, 'note': ''}
        for rows, expected in (([], 400), ([{**claimed_row, 'amount_yen': 500}], 400), ([claimed_row], 200)):
            self.call(self.applicant, 'post', desk, expected,
                      {'action': 'return', 'trip': trip.pk, 'km': 121, 'expenses': json.dumps(rows)}, 'multipart')
            source.refresh_from_db()
            self.assertEqual(source.amount_yen, 600)
        self.assertEqual(self.state(400, 2).entries.filter(kind='expense').count(), 1)

    def test_staff_can_assign_and_remove_the_tenant_grant_and_api_enforces_csrf(self):
        path = f'/api/admin/qa-vehicles/customers/{self.rider.user_id}/permission/'
        self.call(self.superuser, 'post', path, 400, {'position_ids': [], 'vehicle_petty_cash_apply': True})
        self.call(self.superuser, 'post', path, data={'position_ids': [0], 'vehicle_petty_cash_apply': True})
        me = '/api/admin/qa-vehicles/me/'
        self.assertTrue(self.call(self.rider.user, 'get', me).data['data']['vehicle_petty_cash_apply'])
        browser = APIClient(enforce_csrf_checks=True)
        browser.force_login(self.rider.user)
        self.assertEqual(browser.post(self.personal, {}, format='multipart').status_code, 403)
        self.call(self.superuser, 'post', path, data={'position_ids': []})
        rider_membership = TenantStaffMembership.objects.get(client=self.tenant, user=self.rider.user)
        self.assertFalse(rider_membership.vehicle_petty_cash_apply)
        self.call(self.rider.user, 'get', self.personal, 403)


class PettyCashConcurrencyTests(PettyCashFixture, TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_concurrent_approvals_can_spend_available_funds_only_once(self):
        self.deposit(100)
        expense_ids = [self.apply(80).data['data']['id'] for _ in range(2)]
        barrier = Barrier(2)

        def approve(pk):
            api = APIClient()
            api.force_authenticate(User.objects.get(pk=self.finance.pk))
            try:
                barrier.wait(timeout=10)
                return api.post(f'{self.management}expenses/{pk}/approve/', {}, format='json').status_code
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as workers:
            statuses = list(workers.map(approve, expense_ids))
        self.assertCountEqual(statuses, [200, 400])
        account = self.state(20, 2)
        self.assertCountEqual(account.expenses.values_list('status', flat=True), ['approved', 'pending'])
        self.assertEqual(account.entries.filter(kind='expense').count(), 1)
