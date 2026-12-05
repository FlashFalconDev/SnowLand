"""Console projections retain posted totals and hide archived detail."""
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

def payroll_console_settlement(statement):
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
