"""Console projections retain posted totals and hide archived detail."""
from django.db.models import Exists, OuterRef


def with_archived_lines(statements, line_model):
    lines = line_model.all_objects.filter(statement_id=OuterRef('pk')).exclude(line_model.live_filter())
    return statements.annotate(includes_archived_lines=Exists(lines))


def has_archived_lines(statement, line_model):
    if hasattr(statement, 'includes_archived_lines'):
        return statement.includes_archived_lines
    return line_model.all_objects.filter(statement=statement).exclude(line_model.live_filter()).exists()
