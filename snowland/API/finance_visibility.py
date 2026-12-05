"""Console projections retain posted totals and hide archived detail."""
from collections import Counter

from django.db.models import Exists, OuterRef

from Coach.models import PayrollLine
from Coach.vehicle_models import VehicleTrip


def with_archived_lines(statements, line_model):
    lines = line_model.all_objects.filter(statement_id=OuterRef('pk')).exclude(line_model.live_filter())
    return statements.annotate(includes_archived_lines=Exists(lines))


def has_archived_lines(statement, line_model):
    if hasattr(statement, 'includes_archived_lines'):
        return statement.includes_archived_lines
    return line_model.all_objects.filter(statement=statement).exclude(line_model.live_filter()).exists()

def payroll_console_settlement(statement, snapshot=None):
    if snapshot is None:
        snapshot = statement.settlement_snapshot
    deductions = snapshot.get('vehicle_deductions') or []
    trip_ids = {row['trip_id'] for row in deductions if row.get('trip_id')}
    archived_ids = set(VehicleTrip.all_objects.filter(
        campus__client_id=statement.campus.client_id, pk__in=trip_ids, is_deleted=True,
    ).values_list('pk', flat=True))
    hidden = bool(archived_ids) or has_archived_lines(statement, PayrollLine)
    if hidden:
        snapshot = {**snapshot, 'note': ''}
        if deductions:
            snapshot['vehicle_deductions'] = [row for row in deductions if row.get('trip_id') not in archived_ids]
    return snapshot, hidden


def payroll_console_document(statement, *, hidden=None):
    document = statement.document_snapshot
    if not document:
        return document
    if hidden is None:
        _, hidden = payroll_console_settlement(statement)
    settlement, document_hidden = payroll_console_settlement(statement, document.get('settlement') or {})
    if not (hidden or document_hidden):
        return document

    # Stored snapshots predate line IDs. Retain only saved entries that can be
    # matched to a currently visible line, accounting for duplicate entries.
    fields = ('line_type', 'description', 'quantity', 'unit_amount', 'total_amount')
    live = Counter(
        tuple(str(value) for value in row)
        for row in statement.lines.live().values_list(*fields)
    )
    lines = []
    for line in document.get('lines', []):
        key = tuple(str(line.get(field)) for field in fields)
        if live[key]:
            lines.append(line)
            live[key] -= 1
    return {**document, 'lines': lines, 'settlement': settlement}
