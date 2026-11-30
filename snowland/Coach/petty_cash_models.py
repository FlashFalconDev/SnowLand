import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from booking.media_files import PrivateCourseMediaStorage


class PettyCashAccount(models.Model):
    client = models.OneToOneField('Client.Client', on_delete=models.PROTECT)
    name = models.CharField(max_length=80, default='車輛零用金')
    currency = models.CharField(max_length=3, default='JPY', editable=False)
    balance = models.PositiveBigIntegerField(default=0)
    version = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(currency='JPY'), name='petty_account_jpy'),
        ]


class PettyCashExpense(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', '待審'
        APPROVED = 'approved', '已核准'
        REJECTED = 'rejected', '已退回'
        REVERSED = 'reversed', '已沖正'

    account = models.ForeignKey(PettyCashAccount, on_delete=models.PROTECT, related_name='expenses')
    request_id = models.UUIDField(default=uuid.uuid4, editable=False)
    applicant = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    amount = models.PositiveBigIntegerField()
    expense_date = models.DateField()
    category = models.CharField(max_length=8, choices=[('fuel', '加油'), ('toll', '過路費'), ('other', '車輛雜支')])
    purpose = models.CharField(max_length=200)
    receipt = models.FileField(storage=PrivateCourseMediaStorage(), upload_to='vehicle-petty-cash', max_length=240)
    vehicle_expense = models.OneToOneField('Coach.VehicleExpense', on_delete=models.PROTECT,
                                          null=True, blank=True, related_name='petty_cash_claim')
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.PENDING)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name='+')
    reviewed_at = models.DateTimeField(null=True)
    review_reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['account', 'request_id'], name='petty_expense_request_unique'),
            models.CheckConstraint(condition=Q(amount__gt=0), name='petty_expense_amount_positive'),
        ]
        indexes = [
            models.Index(fields=['account', 'status', 'id'], name='petty_expense_account_status'),
            models.Index(fields=['account', 'applicant', 'id'], name='petty_expense_account_user'),
        ]


class PettyCashEntry(models.Model):
    class Kind(models.TextChoices):
        DEPOSIT = 'deposit', '儲值'
        EXPENSE = 'expense', '支出'
        REVERSAL = 'reversal', '沖正'

    account = models.ForeignKey(PettyCashAccount, on_delete=models.PROTECT, related_name='entries')
    source_id = models.UUIDField(default=uuid.uuid4, editable=False)
    expense = models.ForeignKey(PettyCashExpense, on_delete=models.PROTECT, null=True, blank=True, related_name='entries')
    kind = models.CharField(max_length=8, choices=Kind.choices)
    amount = models.PositiveBigIntegerField()
    balance_after = models.PositiveBigIntegerField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    voucher = models.CharField(max_length=100, blank=True)
    note = models.CharField(max_length=200, blank=True)
    receipt = models.FileField(storage=PrivateCourseMediaStorage(), upload_to='vehicle-petty-cash',
                               max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    ledger_ref = models.CharField(max_length=100, blank=True)
    posted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name='+')
    posted_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['account', 'source_id'], name='petty_entry_source_unique'),
            models.UniqueConstraint(fields=['expense', 'kind'], name='petty_entry_expense_kind'),
            models.CheckConstraint(condition=Q(amount__gt=0), name='petty_entry_amount_positive'),
            models.CheckConstraint(
                condition=Q(kind='deposit', expense__isnull=True) | Q(kind__in=['expense', 'reversal'], expense__isnull=False),
                name='petty_entry_kind_source',
            ),
        ]
        indexes = [
            models.Index(fields=['account', 'id'], name='petty_entry_account_id'),
            models.Index(fields=['account', 'posted_at', 'id'], name='petty_entry_pending_idx'),
        ]

    @property
    def ledger_source(self):
        return f'VEH-PC-{self.account_id}-{self.source_id}'
