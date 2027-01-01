from datetime import date, time, timedelta

from django.db.models import Prefetch, prefetch_related_objects
from django.utils import timezone
from django.utils.functional import cached_property
from rest_framework import serializers

from Coach.models import PayrollLine
from Control.tenant_memberships import staff_profile
from Resorts.models import EquipmentAssistanceTimeSlot
from booking.order_dates import BUSINESS_TZ

from .admin_serializers import PayrollStatementAdminSerializer


def _source(line, statement):
    if line.booking_id is None:
        return None
    reservation = line.booking.reservation
    group = reservation.group
    if group.client_id == statement.campus.client_id and group.campus_id == statement.campus_id:
        return reservation
    return None


def _equipment_slot_id(line, reservation):
    metadata = line.metadata if isinstance(line.metadata, dict) else {}
    key = metadata.get('charge_key')
    allocations = getattr(line.booking, 'one_time_charge_allocations', None)
    if key and allocations is not None:
        matches = [entry for entry in allocations if isinstance(entry, dict)
                   and entry.get('kind') == 'assistance' and entry.get('key') == key]
        if len(matches) != 1:
            return None
        service = matches[0].get('service') or {}
        slot_id = service.get('equipment_assistance_time_slot_id')
        return slot_id if type(slot_id) is int and slot_id > 0 else None
    return reservation.equipment_assistance_time_slot_id


def _ordered_fields(group, fields):
    fields['order_number'] = group.order_number or None
    timestamp = group.effective_ordered_at
    if timestamp:
        local = timezone.localtime(timestamp, BUSINESS_TZ)
        fields['ordered_date'] = local.date().isoformat()
        # The original-date importer stores date-only inputs as local midnight.
        if group.original_ordered_at is None or local.time() != time.min:
            fields['ordered_at'] = local.isoformat()


def _snapshot_date(line, field):
    metadata = line.metadata if isinstance(line.metadata, dict) else {}
    value = metadata.get(field)
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _line_context(line, statement, reservation, slot, can_view_order):
    fields = dict.fromkeys(('resort_name', 'lesson_date', 'service_date'))
    if line.line_type == 'referral':
        fields['referral_completion_date'] = _snapshot_date(line, 'referral_completion_date')
        if can_view_order:
            fields.update(dict.fromkeys(('order_number', 'ordered_date', 'ordered_at')))
    if reservation is None:
        return fields

    lesson_date = line.booking.date
    fields['lesson_date'] = lesson_date.isoformat() if lesson_date else None
    resort = reservation.resort
    if resort and resort.client_id in (None, statement.campus.client_id):
        fields['resort_name'] = resort.display_name or resort.name or None
    if line.line_type == 'referral' and can_view_order:
        _ordered_fields(reservation.group, fields)
    if line.line_type in ('specified', 'assistance'):
        service_date = _snapshot_date(line, 'service_date')
        if service_date:
            fields['lesson_date'] = _snapshot_date(line, 'lesson_date') or fields['lesson_date']
            fields['service_date'] = service_date
            return fields
    if line.line_type == 'specified':
        fields['service_date'] = fields['lesson_date']
    if line.line_type == 'assistance' and lesson_date and slot and slot.resort.client_id in (None, statement.campus.client_id):
        if slot.day_type in ('same_day', 'previous_day'):
            fields['service_date'] = (lesson_date - timedelta(days=int(slot.day_type == 'previous_day'))).isoformat()
    return fields


class PayrollDisplayListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        statements = list(data)
        self.child.prepare_display(statements)
        return super().to_representation(statements)


class PayrollConsoleStatementSerializer(PayrollStatementAdminSerializer):
    class Meta(PayrollStatementAdminSerializer.Meta):
        list_serializer_class = PayrollDisplayListSerializer

    @cached_property
    def can_view_order(self):
        request = self.context.get('request')
        if request is None:
            return False
        if request.user.is_superuser:
            profile = staff_profile(request.user, request.tenant)
            # The order list's IsTenantManager admits platform administrators.
            return bool(profile and profile.is_manager and profile.role == 'hq_admin')
        profile = getattr(request, 'tenant_staff_profile', None)
        return bool(profile and profile.role == 'hq_admin'
                    and 'order_view' in getattr(request, 'tenant_admin_permissions', ()))

    def prepare_display(self, statements):
        lines = PayrollLine.objects.select_related(
            'booking__reservation__group', 'booking__reservation__resort',
            'booking__reservation__equipment_assistance_time_slot__resort',
        )
        prefetch_related_objects(statements, Prefetch('lines', queryset=lines))
        rows, slots, needed = {}, {}, set()
        for statement in statements:
            rows[statement.pk] = []
            for line in statement.lines.all():
                reservation = _source(line, statement)
                slot_id = None
                if reservation and line.line_type == 'assistance':
                    if reservation.equipment_assistance_time_slot_id:
                        slot = reservation.equipment_assistance_time_slot
                        slots[slot.pk] = slot
                    slot_id = _equipment_slot_id(line, reservation)
                    if slot_id:
                        needed.add(slot_id)
                rows[statement.pk].append((line, reservation, slot_id))
        slots.update(EquipmentAssistanceTimeSlot.objects.select_related('resort').in_bulk(needed - slots.keys()))
        self._projection = {
            statement.pk: {
                line.pk: _line_context(line, statement, reservation, slots.get(slot_id), self.can_view_order)
                for line, reservation, slot_id in rows[statement.pk]
            }
            for statement in statements
        }

    def to_representation(self, instance):
        if instance.pk not in getattr(self, '_projection', {}):
            self.prepare_display([instance])
        data = super().to_representation(instance)
        fields = self._projection[instance.pk]
        names = {}
        for line in data['lines']:
            display = fields[line['id']]
            line['display_context'] = display
            if line['line_type'] == 'course' and display['resort_name']:
                names[display['resort_name']] = None
        data['resort_summary'] = list(names)
        return data
