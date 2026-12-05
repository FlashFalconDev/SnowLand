"""Keep archived order references out of chat projections."""
import re

from booking.models import ReservationGroup


def visible_draft_orders(draft):
    if not draft or not draft.reservation_group_ids:
        return [], ()
    groups = ReservationGroup.all_objects.filter(
        client_id=draft.session.client_id, pk__in=draft.reservation_group_ids,
    )
    live = []
    hidden = []
    for group in groups:
        if group.is_deleted:
            hidden.extend((group.order_number, str(group.pk)))
        else:
            live.append(group.pk)
    live_ids = set(live)
    return [pk for pk in draft.reservation_group_ids if int(pk) in live_ids], tuple(filter(None, hidden))


def redact_order_text(content, hidden):
    if not content or not hidden:
        return content
    for value in hidden:
        content = re.sub(rf"(?<![0-9]){re.escape(value)}(?![0-9])", "…", content)
    return content


def redact_order_metadata(value, hidden):
    if not hidden:
        return value
    if isinstance(value, dict):
        return {key: redact_order_metadata(item, hidden) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_order_metadata(item, hidden) for item in value]
    if isinstance(value, str):
        return redact_order_text(value, hidden)
    if type(value) is int and str(value) in hidden:
        return None
    return value
