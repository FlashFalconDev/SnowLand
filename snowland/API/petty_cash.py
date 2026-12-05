from types import SimpleNamespace
from uuid import uuid4

from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from Client.models import Client
from Coach.models import Coach
from Coach.petty_cash_models import PettyCashAccount, PettyCashEntry, PettyCashExpense
from Coach.vehicle_models import VehicleCharge, VehicleExpense, VehicleTrip
from Coach.vehicle_payroll import JAPAN_TIME
from Control.tenant_memberships import staff_profile
from booking.media_files import private_file_response

from .admin_permissions import can_manage_vehicle_petty_cash, has_vehicle_petty_cash_apply_grant
from .admin_views import _resolve_tenant
from .dashboard_reports import csv_report
from .payroll_security import PayrollCsrfMixin
from .vehicle_views import VehicleDesk


MAX_AMOUNT = 10_000_000
MAX_BALANCE = 9_223_372_036_854_775_807
Status = PettyCashExpense.Status
Kind = PettyCashEntry.Kind


class ExpenseForm(serializers.Serializer):
    request_id = serializers.UUIDField()
    amount = serializers.IntegerField(min_value=1, max_value=MAX_AMOUNT)
    expense_date = serializers.DateField()
    category = serializers.ChoiceField(choices=VehicleExpense.KINDS)
    purpose = serializers.CharField(max_length=200)
    vehicle_expense_id = serializers.IntegerField(min_value=1, required=False)
    standalone_confirmed = serializers.BooleanField(required=False, default=False)
    receipt = serializers.FileField()

    def validate(self, values):
        if not values.get('vehicle_expense_id') and not values['standalone_confirmed']:
            raise ValidationError('請確認這筆支出未登記為用車費用、薪資或其他核銷')
        if values['expense_date'] > timezone.localdate(timezone=JAPAN_TIME):
            raise ValidationError('支出日期不可晚於日本時間今天')
        return values


class DepositForm(serializers.Serializer):
    request_id = serializers.UUIDField(source='source_id')
    amount = serializers.IntegerField(min_value=1, max_value=MAX_AMOUNT)
    voucher = serializers.CharField(max_length=100)
    note = serializers.CharField(max_length=200, allow_blank=True, default='')
    receipt = serializers.FileField(required=False)


class LedgerRefForm(serializers.Serializer):
    ledger_ref = serializers.CharField(max_length=100)


class DecisionForm(serializers.Serializer):
    reason = serializers.CharField(max_length=200)


class ApproveForm(serializers.Serializer):
    reason = serializers.CharField(max_length=200, allow_blank=True, default='')


def append_entry(account, actor, kind, amount, **fields):
    balance = account.balance - amount if kind == Kind.EXPENSE else account.balance + amount
    if balance < 0:
        raise ValidationError('可用餘額不足，申請仍待審。儲值後可重新核准。')
    if balance > MAX_BALANCE:
        raise ValidationError('金額超過可登錄的餘額上限')
    account.balance = balance
    account.version += 1
    account.save(update_fields=['balance', 'version'])
    return PettyCashEntry(account=account, actor=actor, kind=kind, amount=amount, balance_after=balance, **fields)


def public_trip_sources(tenant, user):
    return VehicleExpense.objects.live().filter(
        trip__campus__client=tenant, trip__driver__client=tenant, trip__driver__user=user,
        trip__status='reviewed', trip__is_deleted=False, amount_yen__gt=0, amount_yen__lte=MAX_AMOUNT,
    ).exclude(trip__purpose='private')


def lock_source(tenant, user, source_id, amount, category):
    sources = public_trip_sources(tenant, user)
    trip_id = sources.filter(pk=source_id).values_list('trip_id', flat=True).first()
    if trip_id is None or not VehicleTrip.objects.live().select_for_update().filter(pk=trip_id).exists():
        raise ValidationError('只可送出本人駕駛、已審核且尚未核銷的公用行程支出')
    if (VehicleCharge.all_objects.filter(trip_id=trip_id).exists()
            or not sources.filter(pk=source_id, amount_yen=amount, kind=category).exists()):
        raise ValidationError('來源金額或分類不符，或已進入薪資扣抵流程')


def archived_vehicle_expenses():
    return VehicleExpense.all_objects.exclude(VehicleExpense.live_filter()).values('pk')


def visible_expenses(rows):
    return rows.exclude(vehicle_expense_id__in=archived_vehicle_expenses())


def visible_entries(rows):
    return rows.exclude(expense__vehicle_expense_id__in=archived_vehicle_expenses())


def ledger_status(entry):
    if entry.kind == Kind.DEPOSIT:
        return None
    return 'posted' if entry.posted_at else 'pending'


def page_data(queryset, query, key, serialize):
    page = Paginator(queryset, 20).get_page(query.get(key))
    return {'rows': [serialize(row) for row in page], 'page': page.number, 'pages': page.paginator.num_pages}


@method_decorator(never_cache, name='dispatch')
class PettyCashAccess(PayrollCsrfMixin, APIView):
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.tenant = _resolve_tenant(request, self)
        self.personal = kwargs.get('personal', False)
        self.authorize()

    def authorize(self):
        user = self.request.user
        profile = staff_profile(user, self.tenant) if self.tenant and user.is_active else None
        if self.personal:
            if (has_vehicle_petty_cash_apply_grant(profile)
                    and Coach.objects.filter(client=self.tenant, user=user).exists()):
                return
        elif can_manage_vehicle_petty_cash(user, self.tenant, profile):
            return
        raise PermissionDenied('沒有本校的車輛零用金權限')

    def lock_account(self, *, create=False):
        # Match the vehicle desk's tenant lock, then lock the account before any claim or entry.
        Client.objects.select_for_update().get(pk=self.tenant.pk)
        self.authorize()
        accounts = PettyCashAccount.objects.select_for_update()
        if create:
            return accounts.get_or_create(client=self.tenant)[0]
        return get_object_or_404(accounts, client=self.tenant)

    def expense_payload(self, expense):
        booked_kind = Kind.REVERSAL if expense.status == Status.REVERSED else Kind.EXPENSE
        return {
            'id': expense.pk, 'applicant': expense.applicant.get_full_name() or expense.applicant.username,
            'amount': expense.amount, 'expense_date': expense.expense_date, 'category': expense.category,
            'purpose': expense.purpose, 'status': expense.status, 'reason': expense.review_reason,
            'reviewed_at': expense.reviewed_at, 'vehicle_expense_id': expense.vehicle_expense_id,
            'ledger_status': next((ledger_status(entry) for entry in expense.entries.all()
                                   if entry.kind == booked_kind), None),
            'can_review': not self.personal and expense.applicant_id != self.request.user.pk,
            'receipt_url': reverse('coach-petty-cash-receipt' if self.personal else 'admin-petty-cash-receipt',
                                   args=[self.tenant.internal_code, expense.pk]),
        }

    def entry_payload(self, entry):
        data = {
            'id': entry.pk, 'kind': entry.kind, 'amount': entry.amount, 'expense_id': entry.expense_id,
            'created_at': entry.created_at, 'source_id': entry.ledger_source, 'ledger_status': ledger_status(entry),
            'ledger_ref': entry.ledger_ref, 'note': entry.note,
        }
        if not self.personal:
            data.update(balance_after=str(entry.balance_after), voucher=entry.voucher,
                        actor=entry.actor.get_full_name() or entry.actor.username,
                        receipt_url=reverse('admin-petty-cash-deposit-receipt', args=[self.tenant.internal_code, entry.pk])
                        if entry.receipt else None)
        return data


class PettyCashDesk(PettyCashAccess):
    def get(self, request, client_code, personal=False):
        account = PettyCashAccount.objects.filter(client=self.tenant).first()
        expenses = PettyCashExpense.objects.none()
        entries = PettyCashEntry.objects.none()
        includes_archived = False
        if account:
            includes_archived = account.entries.filter(expense__vehicle_expense_id__in=archived_vehicle_expenses()).exists()
            expenses = visible_expenses(account.expenses.all()).select_related('applicant').prefetch_related('entries')
            entries = visible_entries(account.entries.all()).select_related('actor')
        if personal:
            expenses = expenses.filter(applicant=request.user)
            entries = entries.filter(expense__applicant=request.user)
        status = request.query_params.get('status')
        if status in Status.values:
            expenses = expenses.filter(status=status)
        entry_status = request.query_params.get('entry_status')
        if entry_status in {'pending', 'posted'}:
            entries = entries.exclude(kind=Kind.DEPOSIT).filter(posted_at__isnull=entry_status == 'pending')
        data = {
            'balance': str(account.balance if account else 0), 'currency': 'JPY',
            'includes_archived_entries': includes_archived,
            'expenses': page_data(expenses.order_by('-pk'), request.query_params, 'expenses_page', self.expense_payload),
            'entries': page_data(entries.order_by('-pk'), request.query_params, 'entries_page', self.entry_payload),
        }
        if personal:
            sources = public_trip_sources(self.tenant, request.user).filter(petty_cash_claim__isnull=True)
            data['vehicle_expenses'] = list(sources.order_by('-pk').values(
                'id', 'kind', 'amount_yen', 'trip_id', 'trip__starts_at',
            ))
        return Response({'data': data})

    def post(self, request, client_code, personal=False):
        form = (ExpenseForm if personal else DepositForm)(data=request.data)
        form.is_valid(raise_exception=True)
        values = dict(form.validated_data)
        upload = values.pop('receipt', None)
        extension = VehicleDesk.photo_extension(upload) if upload else None
        values.pop('standalone_confirmed', None)
        item, created = None, False
        try:
            with transaction.atomic():
                account = self.lock_account(create=True)
                item, created = (self.submit_expense if personal else self.deposit)(account, values)
                if created:
                    if upload:
                        directory, key = ('expenses', item.request_id) if personal else ('deposits', item.source_id)
                        item.receipt.save(f'{account.client_id}/{directory}/{key}/{uuid4().hex}{extension}', upload, save=False)
                    item.save(force_insert=True)
        except Exception:
            if item and upload and item.receipt.name and created:
                item.receipt.storage.delete(item.receipt.name)
            raise
        payload = self.expense_payload(item) if personal else self.entry_payload(item)
        return Response({'data': payload}, status=201 if created else 200)

    def submit_expense(self, account, values):
        applicant = self.request.user
        existing = account.expenses.filter(request_id=values['request_id']).first()
        if existing:
            get_object_or_404(visible_expenses(account.expenses.all()), pk=existing.pk)
            if existing.applicant_id != applicant.pk or any(getattr(existing, key) != value for key, value in values.items()):
                raise ValidationError('申請識別碼已使用')
            return existing, False
        source_id = values.get('vehicle_expense_id')
        if source_id:
            lock_source(self.tenant, applicant, source_id, values['amount'], values['category'])
            if PettyCashExpense.objects.filter(vehicle_expense_id=source_id).exists():
                raise ValidationError('這筆用車支出已送過零用金')
        return PettyCashExpense(account=account, applicant=applicant, **values), True

    def deposit(self, account, values):
        actor = self.request.user
        existing = account.entries.filter(source_id=values['source_id']).first()
        if existing:
            if (existing.kind != Kind.DEPOSIT or existing.actor_id != actor.pk
                    or any(getattr(existing, key) != value for key, value in values.items())):
                raise ValidationError('儲值識別碼已使用')
            return existing, False
        return append_entry(account, actor, Kind.DEPOSIT, **values), True


class PettyCashDecision(PettyCashAccess):
    @transaction.atomic
    def post(self, request, client_code, expense_id, action):
        account = self.lock_account()
        expense = get_object_or_404(visible_expenses(account.expenses.select_for_update()), pk=expense_id)
        if expense.applicant_id == request.user.pk:
            raise PermissionDenied('申請人不可審核自己的申請')
        if action == 'reverse':
            if expense.status == Status.REVERSED:
                return Response({'data': self.expense_payload(expense)})
            if expense.status != Status.APPROVED:
                raise ValidationError('只有已核准的支出可沖正')
            form = DecisionForm(data=request.data)
            form.is_valid(raise_exception=True)
            reason = form.validated_data['reason']
            append_entry(account, request.user, Kind.REVERSAL, expense.amount, expense=expense, note=reason).save()
            expense.status = Status.REVERSED
            expense.save(update_fields=['status'])
            return Response({'data': self.expense_payload(expense)})

        approved = action == 'approve'
        target = Status.APPROVED if approved else Status.REJECTED
        if expense.status == target:
            return Response({'data': self.expense_payload(expense)})
        if expense.status != Status.PENDING:
            raise ValidationError('只有待審申請可核准或退回')
        form = (ApproveForm if approved else DecisionForm)(data=request.data)
        form.is_valid(raise_exception=True)
        reason = form.validated_data['reason']
        if approved:
            if expense.vehicle_expense_id:
                lock_source(self.tenant, expense.applicant, expense.vehicle_expense_id, expense.amount, expense.category)
            append_entry(account, request.user, Kind.EXPENSE, expense.amount, expense=expense).save()
        expense.status, expense.review_reason = target, reason
        expense.reviewed_by, expense.reviewed_at = request.user, timezone.now()
        expense.save(update_fields=['status', 'review_reason', 'reviewed_by', 'reviewed_at'])
        return Response({'data': self.expense_payload(expense)})


class PettyCashReceipt(PettyCashAccess):
    def get(self, request, client_code, item_id, personal=False, deposit=False):
        if deposit:
            item = get_object_or_404(PettyCashEntry, account__client=self.tenant, kind=Kind.DEPOSIT, pk=item_id)
        else:
            item = get_object_or_404(visible_expenses(PettyCashExpense.objects.all()), account__client=self.tenant, pk=item_id)
            if personal and item.applicant_id != request.user.pk:
                raise PermissionDenied('只有申請人可以從此處讀取收據')
        if not item.receipt:
            raise Http404('沒有收據')
        try:
            return private_file_response(SimpleNamespace(file=item.receipt))
        except FileNotFoundError as exc:
            raise Http404('找不到收據') from exc


class PettyCashLedger(PettyCashAccess):
    @transaction.atomic
    def post(self, request, client_code, entry_id):
        account = self.lock_account()
        entry = get_object_or_404(visible_entries(account.entries.select_for_update()).exclude(kind=Kind.DEPOSIT), pk=entry_id)
        form = LedgerRefForm(data=request.data)
        form.is_valid(raise_exception=True)
        ref = form.validated_data['ledger_ref']
        if entry.posted_at:
            if entry.ledger_ref != ref:
                raise ValidationError('此分錄已入帳，請保留原參考號')
            return Response({'data': self.entry_payload(entry)})
        if entry.kind == Kind.REVERSAL and not entry.expense.entries.filter(
            kind=Kind.EXPENSE, posted_at__isnull=False,
        ).exists():
            raise ValidationError('請先回填原支出的入帳參考號')
        entry.ledger_ref, entry.posted_at, entry.posted_by = ref, timezone.now(), request.user
        entry.save(update_fields=['ledger_ref', 'posted_at', 'posted_by'])
        return Response({'data': self.entry_payload(entry)})


class PettyCashExport(PettyCashAccess):
    def get(self, request, client_code):
        rows = [[
            'source_id', 'type', 'currency', 'expense_amount', 'expense_date', 'recorded_at',
            'category', 'purpose', 'expense_id', 'vehicle_expense_id', 'reverses_source_id', 'note',
        ]]
        pending = visible_entries(PettyCashEntry.objects.filter(
            account__client=self.tenant, posted_at__isnull=True,
        )).exclude(kind=Kind.DEPOSIT).select_related('expense').order_by('pk')
        for entry in pending.iterator():
            expense = entry.expense
            reversed_source = expense.entries.get(kind=Kind.EXPENSE).ledger_source if entry.kind == Kind.REVERSAL else ''
            rows.append([
                entry.ledger_source, entry.kind, 'JPY', -entry.amount if reversed_source else entry.amount,
                expense.expense_date.isoformat(), timezone.localtime(entry.created_at, JAPAN_TIME).isoformat(),
                expense.category, expense.purpose, expense.pk, expense.vehicle_expense_id, reversed_source, entry.note,
            ])
        return csv_report(rows, 'vehicle-petty-cash-pending.csv')
