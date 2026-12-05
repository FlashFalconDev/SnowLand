import csv
import re
from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db.models import F, Q
from django.utils.dateparse import parse_datetime

from Client.models import Client
from booking.amendment_workflow import cash_amount
from booking.models import OrderAmendment, Payment, ReservationGroup
from booking.order_archive import ArchiveError, archive_order_ids, confirm_import_evidence


HEADERS = ('來源訂單編號', '系統單號', '差額／改單編號', '差額金額（TWD）', '已付金額', '已付幣別', '付款時間', '說明')


def csv_identifier(value):
    # Keep source keys that look like formulas inert when opened in Excel.
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r', '\n')) else value


def amendment_fields(amendment):
    currency, amount = cash_amount(amendment)
    paid = amendment.status == 'settled' and amount > 0
    reason = '匯入差額' if amendment.revision.change_type == 'create' else amendment.revision.get_change_type_display()
    return (
        f'改單 #{amendment.pk}', amendment.difference_amount, amount if paid else 0, currency,
        amendment.settled_at.isoformat() if paid and amendment.settled_at else '',
        f'{reason}／{amendment.get_status_display()}',
    )


def payment_fields(payment):
    payload = payment.DataJSON
    settlement = payload.get('settlement') or {}
    amount = settlement.get('amount', payload.get('amount'))
    paid = payment.status == 'paid'
    posted_at = payment.bank_posted_date
    if paid and not posted_at and isinstance(settlement.get('confirmed_at'), str):
        try:
            posted_at = parse_datetime(settlement['confirmed_at'])
        except ValueError:
            posted_at = None
    return (
        f'付款 #{payment.pk}', '', (amount if type(amount) is int else '') if paid else 0,
        settlement.get('currency', 'TWD'), posted_at.isoformat() if paid and posted_at else '',
        f'其他付款／{payment.get_status_display()}，請核對用途與是否已記錄於改單',
    )


def adjustment_rows(tenant, groups, sources):
    details = defaultdict(list)
    for amendment in OrderAmendment.all_objects.filter(
        group_id__in=sources, revision__group_id=F('group_id'),
    ).select_related('revision').order_by('group_id', 'revision__version'):
        details[amendment.group_id].append(amendment_fields(amendment))
    for payment in Payment.all_objects.filter(reservation_group_id__in=sources).filter(
        Q(payment_account_id=None) | Q(payment_account__client=tenant),
    ).order_by('reservation_group_id', 'pk'):
        group_id = payment.reservation_group_id
        payload = payment.DataJSON
        if (payload.get('import_source') in ('內部導入', '2627_訂單清單表_匯入系統')
                and payload.get('source_order_number') == sources[group_id]):
            continue
        details[group_id].append(payment_fields(payment))
    for group in groups:
        identifiers = (csv_identifier(sources[group.pk]), csv_identifier(group.order_number))
        for fields in details.get(group.pk, [('', '', 0, '', '', '無差額／改單紀錄')]):
            yield (*identifiers, *fields)


class Command(BaseCommand):
    help = '唯讀預覽同租戶匯入單的差額與改單，可輸出 CSV 供人工核對。'

    def add_arguments(self, parser):
        parser.add_argument('--client-code', required=True)
        selectors = parser.add_mutually_exclusive_group()
        selectors.add_argument('--order-ids', nargs='+', type=int)
        selectors.add_argument('--import-batch', type=int)
        parser.add_argument('--dry-run', action='store_true', default=True, help='預設模式，資料庫唯讀')
        parser.add_argument('--csv', help='寫入新的 UTF-8 CSV 檔案')

    def handle(self, *args, **options):
        code = options['client_code']
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,49}', code):
            raise CommandError('請提供精確租戶代碼')
        tenant = Client.objects.filter(internal_code=code).first()
        if tenant is None or tenant.internal_code != code:
            raise CommandError('找不到完全相同的租戶代碼')
        try:
            ids = archive_order_ids(tenant, options['order_ids'], options['import_batch'])
            groups = list(ReservationGroup.all_objects.filter(pk__in=ids, client=tenant, is_test=False).order_by('pk'))
            if len(groups) != len(ids):
                raise ArchiveError('白名單有不存在、跨租戶或屬於測試資料的訂單')
            sources = confirm_import_evidence(tenant, groups, include_archived=True)
        except ArchiveError as exc:
            raise CommandError(str(exc)) from exc
        rows = list(adjustment_rows(tenant, groups, sources))
        if options['csv']:
            try:
                with open(options['csv'], 'x', encoding='utf-8-sig', newline='') as output:
                    writer = csv.writer(output)
                    writer.writerow(HEADERS)
                    writer.writerows(rows)
            except OSError as exc:
                raise CommandError('無法建立 CSV，請確認目錄存在且檔名未被使用') from exc
        self.stdout.write(f'dry_run=1 root_orders={len(groups)} csv_rows={len(rows)}')
