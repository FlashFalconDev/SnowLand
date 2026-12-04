import json

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType

from .models import MemberDetail


def set_evaluation_display_name(member, value, *, actor):
    """Update a seat and its audit within the caller's locked transaction."""
    old_value = member.evaluation_display_name
    if old_value == value:
        return
    field = 'evaluation_display_name'
    member.evaluation_display_name = value
    member.save(update_fields=[field])
    LogEntry.objects.create(
        user=actor,
        content_type=ContentType.objects.get_for_model(MemberDetail),
        object_id=str(member.pk),
        object_repr=f'課程名額 #{member.pk}',
        action_flag=CHANGE,
        change_message=json.dumps({'field': field, 'old': old_value, 'new': value}, ensure_ascii=False),
    )
