"""Atomic, versioned order changes and separate outstanding-balance records. No money transfer."""
from types import SimpleNamespace

from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from Client.models import Client
from Coach.employment import is_employed_on, outside_employment_message
from Coach.models import Coach, CoachLeaveRequest
from Coursekit.models import CourseTemplate
from booking.models import Booking, LearnerProfile, LessonMemberOrigin, MemberDetail, OrderAmendment, Reservation, ReservationGroup
from booking.capacity import lock_booking_resources
from booking.lesson_member_origins import has_reconciled_lessons
from booking.amendment_workflow import active_refunds
from booking.one_time_charges import amended_allocations, store_allocations
from booking.course_documents import capture_course_documents, save_course_documents
from booking.operations import (
    order_snapshot, outstanding_amendments, record_order_revision, reset_rescheduled_assessment,
    resolve_payment_account, sync_group_payment_window, sync_pending_assessment_coach,
    advance_existing_pre_course_emails, pending_pre_course_email_schedule,
)
from .manual_notifications import NotificationConflict
from .reconciled_lesson_additions import can_review_sources, create_added_lesson_origins
from .original_equipment_coverage import AUDIT, COVERAGE, covered_lesson
from .order_amendment_coach_conflicts import (
    AmendmentCoachConflict, coach_interval_conflicts, course_slot, lesson_conflict,
)
from .order_amendments import (
    AmendmentQuoteInput, amendment_digest, amendment_state, booking_schedule_changed,
    check_amendment_capacity, quote_order_amendment, split_purchase_locked, validate_split_amendment,
)
from .split_coach_substitution import SUBSTITUTION_NOTICE_CANCELLED_MESSAGE, settle_waiting_substitution_notices


class AmendmentConfirmInput(AmendmentQuoteInput):
    quote_token=serializers.CharField(max_length=4000)
    request_key=serializers.UUIDField()
    reason=serializers.CharField(max_length=1000)
    confirmed=serializers.BooleanField()
    reschedule=serializers.BooleanField(default=False)
    resort_operations_reviewed=serializers.BooleanField(default=False)
    notify_customer=serializers.BooleanField(default=False)

    def validate_confirmed(self,value):
        if not value:raise serializers.ValidationError('請核對原價、新價、差額及學員後確認修改')
        return value


def amendment_summary(row,duplicate=False,include_fee_backfill=True,*,include_equipment_coverage=False):
    from booking.amendment_notifications import notice_receipt
    document_notice=' 課程變更的舊文件已留底；已簽學員須重新簽署，已投保者請行政重新核對。' if row.revision.member_document_revisions.exists() else ''
    preserved_balances=row.before_snapshot.get('preserved_balances',[])
    adjustment_details = row.revision.snapshot.get('adjustment_details')
    if adjustment_details and adjustment_details.get('insurance_review_required'):
        document_notice += ' 此組有預付保費扣款，請另核對保險預付帳本。'
    notice = '訂單修改已留底；通知狀態另列，系統沒有執行收款或退款。' + document_notice
    if row.before_snapshot.get('customer_notice_cancelled'):
        notice += ' ' + SUBSTITUTION_NOTICE_CANCELLED_MESSAGE
    return {**({'settlement':row.currency_snapshot} if row.currency_snapshot else {}),'id':row.pk,'version':row.revision.version,'previous_total':row.previous_total,'new_total':row.new_total,
        'difference_amount':row.difference_amount,'balance_amount':row.balance_amount,'status':row.status,
        'preserved_balances':preserved_balances,'resort_changes':row.before_snapshot.get('resort_changes',[]),
        'participant_changes':row.participant_changes,'bank_snapshot':row.bank_snapshot,'duplicate':duplicate,
        'original_coach_fee_backfills': row.before_snapshot.get('original_coach_fee_backfills', []) if include_fee_backfill else [],
        **({AUDIT: row.before_snapshot[AUDIT]} if include_equipment_coverage and row.before_snapshot.get(AUDIT) else {}),
        **({'adjustment_details': adjustment_details} if adjustment_details else {}),
        'notification_status':notice_receipt(row)['email'],'notification':notice_receipt(row),
        'notice':notice}


def _load_quote_token(group,data,actor):
    try:original=signing.loads(data['quote_token'],salt='snowland.order-amendment',max_age=15*60)
    except signing.BadSignature:raise NotificationConflict('價格預覽已過期或無效，請重新預覽後確認')
    if (original.get('actor')!=actor.pk or original.get('group')!=group.pk
            or original.get('draft')!=amendment_digest({'changes':data['changes']})):
        raise NotificationConflict('訂單修改內容已變更，請重新預覽後確認')
    return original


def _verify_quote(group,data,actor,original):
    draft={'changes':data['changes']}
    if original.get('state')!=amendment_state(group):
        raise NotificationConflict('訂單、學員、付款或價格已變更，請重新預覽後確認')
    quote=quote_order_amendment(group,draft,actor)
    quote.pop('quote_token')
    for item in quote['items']:
        if item.get('fee_review_blocker'):
            raise NotificationConflict(item['fee_review_blocker'])
        availability = item['coach_availability']
        if availability and availability['blocked']:
            if availability.get('coach_conflicts'):
                raise AmendmentCoachConflict(
                    availability['message'], availability['conflict_coach_id'], availability['coach_conflicts'],
                )
            raise NotificationConflict(availability['message'])
    if original.get('quote')!=amendment_digest(quote):
        raise NotificationConflict('訂單、學員、付款或價格已變更，請重新預覽後確認')
    return quote


def _participants(reservation,item):
    from booking.api_views import ABILITY_LEVEL_KEYS, normalize_student_level_counts
    active=list(MemberDetail.objects.live().select_for_update().filter(reservation=reservation).order_by('pk'))
    provided=item['retained_member_ids']
    # 逐堂學員來源無法由一般修改同步；人數或名單有變動就留給行政人工核對。
    if (item['number_of_people']!=reservation.number_of_people
            or (provided is not None and set(provided)!={member.pk for member in active})) and has_reconciled_lessons(reservation):
        raise NotificationConflict('已核對學員的組別不能在此變更人數或學員名單，請由行政人工核對逐堂學員來源後處理；原訂單未變更')
    if provided is None:
        if item['number_of_people']<len(active):
            raise serializers.ValidationError({'retained_member_ids':'減少人數時請明確選擇保留哪些學員，不會自動刪除任何人'})
        keep={member.pk for member in active}
    else:
        keep=set(provided)
        if len(keep)!=len(provided) or not keep.issubset({member.pk for member in active}) or len(keep)>item['number_of_people']:
            raise serializers.ValidationError({'retained_member_ids':'保留學員必須屬於這組目前學員，且不能重複或超過新的人數'})
        if item['number_of_people']<len(active) and len(keep)!=item['number_of_people']:
            raise serializers.ValidationError({'retained_member_ids':'請選足修改後要保留的學員人數'})
    if item['number_of_people']!=reservation.number_of_people and item['ability_level_counts'] is None:
        raise serializers.ValidationError({'ability_level_counts':'變更人數時請核對新組別的程度人數，不能猜測新學員程度'})
    levels=None
    if item['ability_level_counts'] is not None:
        if not item['ability_level_counts']:
            raise serializers.ValidationError({'ability_level_counts':'請明確填寫學員程度人數，不可留空'})
        try:levels=normalize_student_level_counts({'abilityLevelCounts':item['ability_level_counts']},item['number_of_people'])
        except ValueError as error:raise serializers.ValidationError({'ability_level_counts':str(error)})
    effective_levels=levels or reservation.ability_level_counts or {reservation.max_ability_level or 'no_exp':item['number_of_people']}
    for course in item['courses']:
        minimum=CourseTemplate.objects.get(pk=course['template_id']).minimum_student_level
        if minimum and any(ABILITY_LEVEL_KEYS.index(level)<ABILITY_LEVEL_KEYS.index(minimum) for level in effective_levels):
            raise serializers.ValidationError({'ability_level_counts':'學員程度不符合新課程模板限制'})
    return active,keep,levels


def _assignment(reservation, item, busy, levels, previous_bookings):
    from booking.api_views import ABILITY_LEVEL_KEYS
    from booking.scheduler import can_assign_all_bookings, get_feasible_coaches
    removes_specification=reservation.is_preferred_coach and not item['is_preferred_coach']
    availability = item['coach_availability']
    if availability is not None:
        coach_id = availability.get('selected_coach_id') or availability.get('retained_coach_id')
    else:
        coach_id = (item['preferred_coach_id'] if item['is_preferred_coach']
                    else None if removes_specification else reservation.preferred_coach_id)
    if not coach_id:
        if item['is_preferred_coach']:
            # 不留下「客人指定、但沒有教練」的訂單：排課器與重試都會跳過這種堂次。
            raise NotificationConflict('客人指定教練但沒有選擇教練：請選擇指定教練或改為不指定')
        return None,'created',False
    coach=Coach.objects.get(pk=coach_id)
    campus_id = reservation.group.campus_id
    if (coach.client_id != reservation.group.client_id or coach.availability_status == 'unavailable'
            or (campus_id and not coach.campuses.filter(pk=campus_id).exists())):
        raise NotificationConflict('原教練目前不能接此校區，請先選擇可接課的教練或重新排課')
    required_level=max(levels,key=ABILITY_LEVEL_KEYS.index) if levels else reservation.max_ability_level or 'no_exp'
    for template in CourseTemplate.objects.filter(pk__in={row['template_id'] for row in item['courses']}):
        feasible=get_feasible_coaches(item['language'],reservation.resort,template.course_type_id,
            required_level,course_template=template,coach_ids=[coach_id])
        if coach_id not in {candidate.pk for candidate in feasible}:
            raise NotificationConflict('原教練不符合新語言、程度或模板條件，請重新選擇教練')
    course_slots=[SimpleNamespace(reservation=reservation,date=course['date'],start_time=course['start_time'],end_time=course['end_time']) for course in item['courses']]
    occupied = busy[coach_id]
    for number, (course, row) in enumerate(zip(course_slots, item['courses']), 1):
        interval = course_slot(row)
        previous = previous_bookings.get(row['booking_id'])
        keeps_scheduled_lesson = (
            coach_id == reservation.preferred_coach_id
            and item['is_preferred_coach'] == reservation.is_preferred_coach
            and previous is not None and previous.is_scheduled
            and not booking_schedule_changed(row, previous, reservation.course_template_id)
        )
        if not keeps_scheduled_lesson and not is_employed_on(coach, course.date):
            message = outside_employment_message(coach, [course.date])
            if item['is_preferred_coach']:
                raise AmendmentCoachConflict(
                    message, coach_id, [lesson_conflict(number, interval, ['outside_employment'])],
                )
            raise NotificationConflict(message)
        if CoachLeaveRequest.objects.filter(coach_id=coach_id,status='approved',start_date__lte=course.date,end_date__gte=course.date).exists():
            message = '教練在新日期已請假，原訂單未變更'
            if item['is_preferred_coach']:
                raise AmendmentCoachConflict(message, coach_id, [lesson_conflict(number, interval, ['on_leave'])])
            raise NotificationConflict(message)
        if not can_assign_all_bookings(
            [course], coach_id, {coach_id: [slot for _, slot in occupied]}, check_employment=not keeps_scheduled_lesson,
        ):
            message = '新時段與教練其他課程或同組課程衝突，原訂單未變更'
            if item['is_preferred_coach']:
                details = coach_interval_conflicts(reservation, [row], occupied, first_lesson=number)
                if details:
                    raise AmendmentCoachConflict(message, coach_id, details)
            raise NotificationConflict(message)
        occupied.append((reservation.pk, interval))
    status=reservation.status
    if removes_specification or reservation.preferred_coach_id!=coach_id or item['is_preferred_coach']:
        status='pending_coach_confirmation' if coach.availability_status=='passive' else 'manually_assigned'
    return coach,status,True


def _move_assignment(reservation, item, busy):
    from booking.scheduler import is_conflict

    coach_id = item['resort_change']['coach_id']
    if not coach_id:
        return None, 'created', False
    coach = Coach.objects.get(pk=coach_id)
    occupied = busy[coach_id]
    for number, course in enumerate(item['courses'], 1):
        interval = course_slot(course)
        if not is_employed_on(coach, interval[0]):
            message = outside_employment_message(coach, [interval[0]])
            if item['is_preferred_coach']:
                raise AmendmentCoachConflict(
                    message, coach_id, [lesson_conflict(number, interval, ['outside_employment'])],
                )
            raise NotificationConflict(message)
        if is_conflict(*interval, [slot for _, slot in occupied]):
            message = '新時段與教練其他課程衝突，原訂單未變更'
            if item['is_preferred_coach']:
                details = coach_interval_conflicts(reservation, [course], occupied, first_lesson=number)
                raise AmendmentCoachConflict(message, coach_id, details)
            raise NotificationConflict(message)
        occupied.append((reservation.pk, interval))
    status = 'pending_coach_confirmation' if coach.availability_status == 'passive' else 'manually_assigned'
    return coach, status, True


def _store_charge_changes(reservation, old, lessons, item, order_bookings, *, preserve_specified_keys):
    store_allocations(lessons, amended_allocations(
        reservation, old, lessons, item, order_bookings=order_bookings,
        preserve_specified_keys=preserve_specified_keys,
    ))


@transaction.atomic
def confirm_order_amendment(request,group_id,data,scope, *, lesson_fee_scope=None):
    from .order_amendments import has_lesson_fee_input
    Client.objects.select_for_update().get(pk=request.tenant.pk)
    group=get_object_or_404(ReservationGroup.objects.live().select_for_update().select_related('client','user','campus'),
        pk=group_id,client=request.tenant,pk__in=scope.values('pk'))
    if any(course.get('source_origin_ids') for change in data['changes'] for course in change['courses']):
        if not can_review_sources(request.user, group):
            raise PermissionDenied('沒有核對新增堂次學員來源的權限')
    if has_lesson_fee_input(data['changes']) and not (
        lesson_fee_scope and lesson_fee_scope(group, data['changes'])
    ):
        raise PermissionDenied('訂單堂次超出可調整的校區或模板範圍')
    review = data['resort_operations_reviewed']
    fingerprint=amendment_digest({'actor':request.user.pk,'changes':data['changes'],'reason':data['reason'],'reschedule':data['reschedule'],
                                  **({'resort_operations_reviewed': True} if review else {})})
    existing=OrderAmendment.all_objects.select_related('revision').filter(request_key=data['request_key']).first()
    if existing:
        if (existing.is_deleted or existing.revision.is_deleted or existing.group_id!=group.pk
                or existing.created_by_id!=request.user.pk or existing.request_fingerprint!=fingerprint):
            raise NotificationConflict('此修改識別碼已使用，請重新開啟修改視窗')
        return existing,True
    if active_refunds(group).exists():
        raise NotificationConflict('已有差額退款處理中，請先完成或駁回再修改訂單')
    reservations={row.pk:row for row in Reservation.objects.live().select_for_update().filter(group=group).select_related('group','resort','course_type','course_template').order_by('pk')}
    validate_split_amendment(group, data['changes'], reservations)
    order_bookings = list(Booking.objects.live().select_for_update().filter(reservation__group=group).order_by('pk'))
    preserve_specified_keys = (any(row.one_time_charge_allocations is not None for row in order_bookings)
                               and split_purchase_locked(group))
    members = list(MemberDetail.all_objects.select_for_update().filter(reservation__group=group).order_by('pk'))
    list(LearnerProfile.objects.select_for_update().filter(
        pk__in={member.learner_id for member in members if member.learner_id},
    ).order_by('pk'))
    original = _load_quote_token(group,data,request.user)
    changed_ids = {change['reservation_id'] for change in data['changes']}
    coach_ids = {row.preferred_coach_id for row in reservations.values() if row.pk in changed_ids and row.preferred_coach_id}
    coach_ids.update(change['preferred_coach_id'] for change in data['changes'] if change.get('preferred_coach_id'))
    coach_ids.update(change['replacement_coach_id'] for change in data['changes'] if change.get('replacement_coach_id'))
    coach_ids.update(original.get('move_coaches', ()))
    template_ids = {course['template_id'] for change in data['changes'] for course in change['courses']}
    template_ids.update(
        row.course_template_id or reservations[row.reservation_id].course_template_id
        for row in order_bookings if row.reservation_id in changed_ids and row.reservation_id in reservations
    )
    lock_booking_resources(template_ids=template_ids - {None}, coach_ids=coach_ids)
    quote=_verify_quote(group,data,request.user,original)
    moves = [item['resort_change'] for item in quote['items'] if item['resort_change']]
    if (quote.get('payment_review_required') or any(move['vehicle']['review_required'] for move in moves)) and not review:
        raise serializers.ValidationError({'resort_operations_reviewed':'請先核對付款連結、排車與集合通知等適用事項'})
    if moves and data['reschedule']:
        raise serializers.ValidationError({'reschedule':'更換雪場請依預覽的目標教練確認，未排課可待確認後再排課'})
    previous=group.payments.live().select_for_update().order_by('-created_at','-pk').first()
    if previous and previous.status in {'pending','expired','refunded'}:
        raise NotificationConflict('請先核對待確認、逾期或已退款的付款狀態，再修改訂單')
    # A zero-difference coach change leaves prior balance records and payment links active.
    pending=[] if 'preserved_balances' in quote else list(outstanding_amendments(group).select_for_update())
    if any(row.status=='topup_reported' for row in pending):raise NotificationConflict('已有回報補款待核對，請先確認實際收款再修改')
    from .order_amendments import settle_amendment
    try:outcome=settle_amendment(group,quote,previous,pending)
    except ValueError as error:raise serializers.ValidationError({'settlement':str(error)})
    balance,status,settlement=outcome['balance'],outcome['status'],outcome['settlement']
    destinations = {item['reservation_id']: item['resort_id'] for item in quote['items']}
    resort_ids = [destinations.get(pk, row.resort_id) for pk,row in reservations.items()
                  if row.resort_id and row.status not in {'cancelled','deleted'}] if moves else None
    bank=resolve_payment_account(group, resort_ids=resort_ids) if balance>0 and not settlement else None
    bank_snapshot={key:getattr(bank,key) for key in ['name','bank_name','bank_branch','account_number','account_holder','overseas_details']} if bank else {}
    if settlement and settlement['balance_amount']>0:
        original=group.currency_snapshot.get('bank_info',{})
        bank_snapshot={'currency':settlement['currency'],'bank_name':original.get('bank_name',''),'bank_branch':original.get('bank_branch',''),
            'account_number':original.get('bank_account_number',''),'account_holder':original.get('bank_account_holder',''),'overseas_details':original.get('overseas_details','')}
    if status=='topup_due' and not all(bank_snapshot.get(key) for key in ['bank_name','account_number','account_holder']):
        raise serializers.ValidationError({'bank_snapshot':'補款前請先在後台設定此校區可用的銀行、帳號及戶名'})
    if not moves:  # Resort previews already ran this check inside _verify_quote under the locks.
        check_amendment_capacity(group,reservations,quote['items'])

    from booking.scheduler import manual_assignment_occupancy
    busy=manual_assignment_occupancy(
        coach_ids, {course['date'] for item in quote['items'] for course in item['courses']},
        released_reservations=changed_ids, hold_client_id=group.client_id,
    )
    before=order_snapshot(group);plans=[];document_archives=[]
    coverages = [item[COVERAGE] for item in quote['items'] if COVERAGE in item]
    if coverages:
        before[AUDIT] = [{**entry, 'actor_id': request.user.pk, 'recorded_at': timezone.now().isoformat()}
                         for entry in coverages]
    zero_fee_charges = [
        {'reservation_id': item['reservation_id'], 'actor_id': request.user.pk, 'amount': item['coach_fee']}
        for item in quote['items'] if item.get('charge_original_zero_coach_fee')
    ]
    if zero_fee_charges:
        before['zero_coach_fee_charges'] = zero_fee_charges
    previous_reminder_schedule = pending_pre_course_email_schedule(group)
    backfills = [item['original_coach_fee'] for item in quote['items'] if 'original_coach_fee' in item]
    if backfills:
        before['original_coach_fee_backfills'] = [
            {**entry, 'actor_id': request.user.pk, 'recorded_at': timezone.now().isoformat()}
            for entry in backfills
        ]
    if any(item.get('lesson_coach_fee_adjusted') for item in quote['items']):
        before['lesson_coach_fee_adjustment'] = True
    if quote.get('preserved_balances'):
        before['preserved_balances']=quote['preserved_balances']
    if moves:
        before['resort_changes'] = [dict(move, reservation_id=item['reservation_id'])
                                   for item in quote['items'] if (move := item['resort_change'])]
        before['resort_operations_reviewed'] = review
    lesson_fee_only = []
    for item in quote['items']:
        reservation=reservations[item['reservation_id']]
        if item.get('lesson_coach_fee_only'):
            if data['reschedule']:
                raise serializers.ValidationError({'reschedule': '請單獨保存逐堂指定費，排課可另行處理'})
            lesson_fee_only.append((reservation, item))
            continue
        bookings=list(reservation.bookings.live().order_by('pk'))
        old={booking.pk:booking for booking in bookings}
        active,keep,levels=_participants(reservation,item)
        if item['course_documents_changed']:
            document_archives.extend(capture_course_documents([member for member in active if member.pk in keep],
                [{'id':row.pk,'date':row.date,'start_time':row.start_time,'end_time':row.end_time,
                  'resort_id':reservation.resort_id,
                  'template_id':row.course_template_id or reservation.course_template_id} for row in bookings],
                [{**course, 'resort_id':item['resort_id']} for course in item['courses']]))
        assignment = (
            _move_assignment(reservation, item, busy) if item['resort_change']
            else _assignment(reservation, item, busy, levels, old)
        )
        plans.append((reservation,item,old,active,keep,levels,assignment))
    if not group.revisions.exists():record_order_revision(group,user=request.user,change_type='create',reason='首次修改前原單留底')
    for reservation, item in lesson_fee_only:
        Reservation.objects.filter(pk=reservation.pk).update(
            coach_fee=item['coach_fee'], payment_amount=item['new_amount'],
            total_fee=reservation.total_fee + item['coach_fee_change']['difference_amount'],
        )
        for course in item['courses']:
            if course.get('coach_fee_override', {}).get('mode') in ('charge', 'waive'):
                Booking.objects.filter(pk=course['booking_id'], reservation=reservation).update(
                    fee_snapshot=course['fee_snapshot'],
                )
    participants={};to_schedule=[];protected_prices={};added_lesson_sources=[];reconciled_to_schedule=[]
    for reservation,item,old,active,keep,levels,(coach,next_status,scheduled) in plans:
        archived=[member.pk for member in active if member.pk not in keep]
        MemberDetail.objects.live().filter(pk__in=archived).update(is_active=False,archived_at=timezone.now())
        created=[MemberDetail.objects.create(reservation=reservation,user=None,filled_by='user',age_range='').pk
            for _ in range(item['number_of_people']-len(keep))]
        participants[str(reservation.pk)]={'retained_ids':sorted(keep),'archived_ids':archived,'created_ids':created}
        reservation.number_of_people=item['number_of_people'];reservation.language=item['language'];reservation.equipment=item['equipment']
        reservation.need_equipment=item['equipment'] in {'assistDuringCourse','purchaseAssistanceTime'}
        reservation.is_preferred_coach=item['is_preferred_coach'];reservation.preferred_coach=coach;reservation.status=next_status
        reservation.assignment_unpublished_until = None
        if levels is not None:
            from booking.api_views import ABILITY_LEVEL_KEYS
            reservation.ability_level_counts=levels;reservation.max_ability_level=max(levels,key=ABILITY_LEVEL_KEYS.index)
        needs_reschedule=data['reschedule'] and reservation.status=='created' and not reservation.scheduling_locked
        if needs_reschedule:
            (reconciled_to_schedule if item.get('reconciled_addition') else to_schedule).append(reservation)
        preserve_same_resort_price = item['price_mode'] == 'preserve' and not item['resort_change']
        if not item['resort_change'] and item['price_mode'] != 'standard':
            protected_prices[reservation.pk] = {
                'payment_amount': item['new_amount'],
                'total_fee': reservation.total_fee if preserve_same_resort_price else (
                    item['course_fee'] + item['coach_fee'] + item['language_fee'] + item['equipment_fee']
                    + (item['addon_fee'] or 0)
                ),
            }
        # Price preservation also applies to edits that need to save a new lesson schedule.
        if item['price_mode']!='standard' and not item['resort_change'] and not any(
            booking_schedule_changed(course, old[course['booking_id']], reservation.course_template_id)
            for course in item['courses']
        ):
            fields={'is_preferred_coach':reservation.is_preferred_coach,'preferred_coach':coach,'status':next_status,
                    'assignment_unpublished_until':None}
            if levels is not None:
                fields.update(ability_level_counts=levels,max_ability_level=reservation.max_ability_level)
            if item['price_mode'] == 'addon_fees':
                fields.update(equipment=reservation.equipment, need_equipment=reservation.need_equipment,
                    equipment_assistance_time_slot_id=item['equipment_assistance_time_slot_id'],
                    equipment_assistance_time_label=item['equipment_assistance_time_label'],
                    equipment_rental_fee=item['equipment_fee'], discount_amount=item['discount_amount'])
            coach_fee_changed = item['coach_fee_change'] is not None
            if coach_fee_changed:
                fields.update(coach_fee=item['coach_fee'], course_fee=item['course_fee'])
                reservation.coach_fee, reservation.course_fee = item['coach_fee'], item['course_fee']
            Reservation.objects.filter(pk=reservation.pk).update(**fields)
            if needs_reschedule:
                reservation.refresh_from_db()
            for course in item['courses']:
                booking=old[course['booking_id']]
                booking.is_scheduled=scheduled
                snapshot_changed = booking.fee_snapshot != course['fee_snapshot']
                booking.fee_snapshot = course['fee_snapshot']
                booking.save(update_fields=['is_scheduled','fee_snapshot'] if snapshot_changed else ['is_scheduled'])
            _store_charge_changes(reservation, old, list(old.values()), item, order_bookings,
                                  preserve_specified_keys=preserve_specified_keys)
            continue
        from booking.api_views import resolve_equipment_assistance_time_slot
        reservation.resort_id = item['resort_id']
        if item['resort_change'] and item['price_mode'] == 'preserve':
            protected_prices[reservation.pk] = {'payment_amount':reservation.payment_amount,'total_fee':reservation.total_fee}
        reservation.course_type_id = item['course_type_id']
        reservation.course_template_id = item['representative_template_id']
        templates = CourseTemplate.objects.select_related('course_type').in_bulk(
            {course['template_id'] for course in item['courses']},
        )
        covered_booking = item.get(COVERAGE, {}).get('booking_id') or covered_lesson(old.values(), item['addon_fee'])
        service_course = next((course for course in item['courses'] if course['booking_id'] == covered_booking),
                              item['courses'][0]) if covered_booking else item['courses'][0]
        try:
            slot,label=resolve_equipment_assistance_time_slot(reservation.resort,item['equipment'],item['equipment_assistance_time_slot_id'],
                duration_hours=templates[service_course['template_id']].duration_hours,
                session_start_time=service_course['start_time'],course_template_id=service_course['template_id'])
        except ValueError:
            raise NotificationConflict('裝備協助時段已變更，請重新預覽；原訂單未變更')
        reservation.equipment_assistance_time_slot=slot;reservation.equipment_assistance_time_label=label
        reservation.course_fee=item['course_fee'];reservation.coach_fee=item['coach_fee'];reservation.language_fee=item['language_fee']
        reservation.equipment_rental_fee=item['equipment_fee'];reservation.discount_amount=item['discount_amount']
        reservation.save(recalculate_fees=not preserve_same_resort_price)
        if item['removed_booking_ids']:
            removed_ids = item['removed_booking_ids']
            removed = reservation.bookings.live().filter(pk__in=removed_ids)
            traced = LessonMemberOrigin.objects.filter(booking_id__in=removed_ids).values('booking_id')
            # Versioned learner evidence must continue to point at the original lesson.
            removed.filter(pk__in=traced).update(is_deleted=True, deleted_at=timezone.now(), deleted_by=request.user)
            try:
                removed.exclude(pk__in=traced).delete()
            except ProtectedError as error:
                raise NotificationConflict('這堂課仍有受保護的歷史紀錄，無法移除，請先核對。原訂單未變更。') from error
        saved_lessons = []
        for course in item['courses']:
            booking = old.get(course['booking_id'])
            previous_slot = (booking.date, booking.start_time, booking.end_time) if booking else None
            if booking is None:
                booking = Booking(reservation=reservation)
            booking.course_type = templates[course['template_id']].course_type.name[:50]
            booking.date=course['date'];booking.start_time=course['start_time'];booking.end_time=course['end_time']
            booking.course_template_id=course['template_id'];booking.course_name=course['template_name'];booking.is_scheduled=scheduled
            booking.fee_snapshot = course['fee_snapshot']
            booking.save()
            saved_lessons.append(booking)
            if item.get('reconciled_addition') and previous_slot is None:
                added_lesson_sources.append((booking, course['source_origin_ids']))
            if previous_slot is not None:
                reset_rescheduled_assessment(booking, previous_slot)
        _store_charge_changes(reservation, old, saved_lessons, item, order_bookings,
                              preserve_specified_keys=preserve_specified_keys)
    # The scheduler reads these prices before allocating them across any split reservations.
    for reservation_id,prices in protected_prices.items():
        Reservation.objects.filter(pk=reservation_id).update(**prices)
    if reconciled_to_schedule:
        from booking.scheduler import assign_coachs
        ok,_=assign_coachs(reservations_to_assign=reconciled_to_schedule, fallback=False)
        if not ok:raise NotificationConflict('新增堂次無法留在原組排入同一位教練，已恢復原訂單；請調整後重新預覽')
    if to_schedule:
        from booking.scheduler import assign_coachs
        ok,_=assign_coachs(reservations_to_assign=to_schedule)
        if not ok:raise NotificationConflict('新條件無法排入教練，已恢復原訂單；請調整後重新預覽')
    from booking.lesson_member_origins import has_origin_day_coach_conflict
    if has_origin_day_coach_conflict(group):
        raise NotificationConflict('同一原組同日堂次須由同一位教練授課，原訂單未變更')
    assessment_ids = changed_ids - {reservation.pk for reservation, _ in lesson_fee_only}
    for reservation in group.reservations.live().filter(pk__in=assessment_ids):
        sync_pending_assessment_coach(reservation)
    group=ReservationGroup.objects.live().get(pk=group.pk)
    if moves and previous is None:
        sync_group_payment_window(group)
    adjustment_details = None
    if negotiated := quote.get('negotiated_difference'):
        adjustment_details = {
            'kind': OrderAmendment.NEGOTIATED_RESORT_DIFFERENCE, **negotiated,
            'reason': data['changes'][0]['negotiated_difference']['reason'],
            'actor_id': request.user.pk, 'recorded_at': timezone.now().isoformat(), 'currency': 'TWD',
        }
    revision=record_order_revision(group,user=request.user,change_type='modify',reason=data['reason'],
                                   previous_total=quote['previous_total'],adjustment_details=adjustment_details)
    if settle_waiting_substitution_notices(group):
        before['customer_notice_cancelled'] = True
    for booking, source_ids in added_lesson_sources:
        create_added_lesson_origins(revision, booking, source_ids)
    notify_customer = data.get('notify_customer', False)
    if added_lesson_sources:
        from booking.operations import schedule_group_notifications
        added_booking_ids = {booking.pk for booking, _ in added_lesson_sources}
        for event in ('pre_course', 'missing_documents', 'line_group'):
            schedule_group_notifications(group, event, rearm_booking_ids=added_booking_ids,
                                         allow_new_customer_email=notify_customer)
    group.amendments.filter(pk__in=[row.pk for row in pending]).update(status='superseded',updated_at=timezone.now())
    try:
        with transaction.atomic():
            amendment=OrderAmendment.objects.create(group=group,revision=revision,request_key=data['request_key'],request_fingerprint=fingerprint,
                reason=data['reason'],previous_total=quote['previous_total'],new_total=quote['new_total'],difference_amount=quote['difference_amount'],
                balance_amount=balance,status=status,before_snapshot=before,participant_changes=participants,created_by=request.user,
                bank_snapshot=bank_snapshot,currency_snapshot=settlement)
    except IntegrityError:raise NotificationConflict('修改識別碼已使用，原訂單未重複修改，請重新載入確認')
    save_course_documents(document_archives,revision,request.user)
    advance_existing_pre_course_emails(group, previous_reminder_schedule)
    from booking.amendment_notifications import prepare_amendment_notice
    prepare_amendment_notice(amendment,request.user,notify_email=notify_customer)
    return amendment,False
