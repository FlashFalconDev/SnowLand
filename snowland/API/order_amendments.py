"""Read-only order-change quotes. Applying/settling an amendment is a separate workflow."""
import hashlib
import json
import re
from datetime import date, datetime

from django.core import signing
from django.utils import timezone
from rest_framework import serializers

from Coach.models import Coach
from Coursekit.models import CoursePricing, CourseTemplate, SeasonSetting
from Resorts.models import EquipmentPricingTier, ResortFee
from booking.closures import active_booking_closures, closed_slot_message, matching_booking_closure
from booking.models import Booking, EQUIPMENT_CHOICES, MemberDetail, Payment
from booking.course_documents import INSURANCE_RECHECK_STATUSES
from booking.operations import order_snapshot, outstanding_amendments
from .manual_notifications import NotificationConflict


class StrictInput(serializers.Serializer):
    def to_internal_value(self, data):
        if not isinstance(data,dict) or set(data)-set(self.fields):
            raise serializers.ValidationError({'non_field_errors':['修改資料包含不支援的欄位或格式']})
        return super().to_internal_value(data)


class WholeNumber(serializers.IntegerField):
    def to_internal_value(self,value):
        if type(value) is not int and not (isinstance(value,str) and re.fullmatch(r'\d+',value.strip())):
            self.fail('invalid')
        return super().to_internal_value(value)


class AmendmentCourseInput(StrictInput):
    booking_id=WholeNumber(min_value=1,required=False,allow_null=True)
    template_id=WholeNumber(min_value=1)
    date=serializers.DateField()
    start_time=serializers.TimeField()
    end_time=serializers.TimeField()


class AmendmentItemInput(StrictInput):
    reservation_id=WholeNumber(min_value=1)
    number_of_people=WholeNumber(min_value=1,required=False)
    language=serializers.ChoiceField(choices=['zh','en','yue'],required=False)
    equipment=serializers.ChoiceField(choices=[key for key,_ in EQUIPMENT_CHOICES],allow_null=True,required=False)
    equipment_assistance_time_slot_id=WholeNumber(min_value=1,allow_null=True,required=False)
    is_preferred_coach=serializers.BooleanField(required=False)
    preferred_coach_id=WholeNumber(min_value=1,allow_null=True,required=False)
    reprice_coach_fee=serializers.BooleanField(required=False)
    discount_amount=WholeNumber(min_value=0,required=False)
    retained_member_ids=serializers.ListField(child=WholeNumber(min_value=1),required=False,allow_empty=True)
    ability_level_counts=serializers.DictField(child=WholeNumber(min_value=0),required=False)
    removed_booking_ids=serializers.ListField(child=WholeNumber(min_value=1),required=False,max_length=100)
    courses=AmendmentCourseInput(many=True,allow_empty=False,max_length=100)


class AmendmentQuoteInput(StrictInput):
    changes=AmendmentItemInput(many=True,allow_empty=False,max_length=50)


def _seconds(start,end):
    return (datetime.combine(date.min,end)-datetime.combine(date.min,start)).total_seconds()


def _editor_time(value):
    return value.isoformat(timespec='auto' if value.second or value.microsecond else 'minutes')


def _fail(message):
    raise serializers.ValidationError({'changes':message})


def _can_remove_booking(booking, now):
    return ((booking.date, booking.start_time) > (now.date(), now.time())
        and not booking.evaluations.exists() and not booking.payroll_lines.exists())


def _configured_addons(resort,coach,template,people,equipment, *, preserve_coach_fee=False):
    from booking.api_views import _resolve_coach_price_level, _resolve_template_coach_price_level
    level=_resolve_coach_price_level(coach,template.course_type) if coach else _resolve_template_coach_price_level(template,template.course_type)
    if level and not preserve_coach_fee:
        fee={'director':'coach_director','Lv2':'coach_lv2'}.get(level,'coach_general')
        if not ResortFee.objects.filter(resort=resort,fee_type=fee,is_active=True).exists():
            _fail('請先在雪場費用設定指定教練費，不能以未設定的預設金額修改訂單')
    if equipment=='purchaseAssistanceTime':
        tier=EquipmentPricingTier.objects.filter(resort=resort,is_active=True,min_people__lte=people,max_people__gte=people).exists()
        legacy='equipment_1to3' if people<=3 else 'equipment_4to6' if people<=6 else ''
        if not tier and not ResortFee.objects.filter(resort=resort,fee_type=legacy,is_active=True).exists():
            _fail('請先設定這個人數的裝備協助費用，不能套用寫死的預設金額')


def _lesson_fee(resort, template, people, day):
    pricing = CoursePricing.objects.filter(resort=resort, templates=template, is_active=True).first()
    if not pricing:
        _fail('找不到這個雪場與課程的有效定價，請先在課程定價設定')
    try:
        return int(pricing.calculate_price(people, SeasonSetting.get_season_type_for_date(day) == 'peak',
                                           billing_mode=template.billing_mode))
    except ValueError as error:
        _fail(str(error))


def _historical_lesson_fees(reservation, bookings):
    fees = {pk: row.fee_snapshot for pk, row in bookings.items() if row.fee_snapshot is not None}
    remaining = {key: total - sum(fee[key] for fee in fees.values())
                 for key, total in (('course', reservation.course_fee), ('coach', reservation.coach_fee))}
    unknown = set(bookings) - fees.keys()
    if any(value < 0 for value in remaining.values()) or (not unknown and any(remaining.values())):
        return {}
    if len(unknown) == 1:
        fees[unknown.pop()] = remaining
    return fees


def _was_imported(group):
    # The original receipt may have been archived after a later payment.
    return Payment.all_objects.filter(reservation_group=group, DataJSON__has_key='import_fingerprint').exists()


def _coach_fee_known(bookings, imported):
    return all((booking.fee_snapshot or {}).get('coach_fee_known', not imported) for booking in bookings)


def _quote_item(group,reservation,change, *, imported=False):
    from booking.api_views import compute_addon_fees_authoritative, resolve_equipment_assistance_time_slot, select_cart_group_course_template
    from booking.scheduler import coach_matches_course_template
    if reservation.status in {'completed','cancelled','deleted'} or reservation.shared_course_class_id:
        raise NotificationConflict('完課／取消／刪除課程或跨訂單團體班不能在單一訂單直接改價')
    if not reservation.resort_id or reservation.resort.client_id!=group.client_id:
        _fail('這筆課程缺少可使用的雪場設定')
    people=change.get('number_of_people',reservation.number_of_people)
    language=change.get('language',reservation.language)
    equipment=change.get('equipment',reservation.equipment)
    slot_id=change.get('equipment_assistance_time_slot_id',reservation.equipment_assistance_time_slot_id)
    old_discount=int(reservation.discount_amount or 0)
    discount=change.get('discount_amount',old_discount)
    specified=change.get('is_preferred_coach',reservation.is_preferred_coach)
    coach_id=change.get('preferred_coach_id',reservation.preferred_coach_id if specified else None)
    old_coach_id=reservation.preferred_coach_id if reservation.is_preferred_coach else None
    coach_changed=(specified,coach_id)!=(reservation.is_preferred_coach,old_coach_id)
    if bool(coach_id)!=specified:
        _fail('指定教練時須選擇教練；不指定時請清除指定教練編號')
    coach=None
    if specified:
        candidates=Coach.objects.filter(pk=coach_id,client=group.client).exclude(availability_status='unavailable')
        if not (reservation.is_preferred_coach and reservation.preferred_coach_id==coach_id):
            candidates=candidates.filter(customer_selectable=True)
        if group.campus_id:candidates=candidates.filter(campuses__id=group.campus_id)
        coach=candidates.filter(coachresort__resort_id=reservation.resort_id).distinct().first()
        if not coach or language not in coach.languages:
            _fail('這位教練不符合校區、雪場、語言或開放指定條件')
    existing={booking.pk:booking for booking in reservation.bookings.live().all()}
    coach_fee_known = _coach_fee_known(existing.values(), imported)
    addon_fee = reservation.addon_fee
    removed_ids=change.get('removed_booking_ids',[])
    ids=[course['booking_id'] for course in change['courses'] if course.get('booking_id') is not None]+removed_ids
    if len(set(ids))!=len(ids) or set(ids)!=set(existing):
        _fail('請明確保留或移除每一堂原有課程，不可混入其他訂單、重複或漏掉課程')
    now=timezone.localtime()
    if any(not _can_remove_booking(existing[pk],now) for pk in removed_ids):
        _fail('已開課、已有評量或已進入薪資紀錄的堂次不能移除')
    same_price_basis=(people==reservation.number_of_people and language==reservation.language and equipment==reservation.equipment
        and slot_id==reservation.equipment_assistance_time_slot_id and discount==old_discount)
    same_slots=not removed_ids
    courses=[];templates=[]
    for item in change['courses']:
        booking=existing.get(item.get('booking_id'))
        template=CourseTemplate.objects.select_related('course_type__category').prefetch_related('resorts','allowed_coaches','sessions').filter(
            pk=item['template_id'],course_type__category__client=group.client,course_type_id=reservation.course_type_id).first()
        if not template or (template.resorts.exists() and not template.resorts.filter(pk=reservation.resort_id).exists()):
            _fail('課程模板不屬於此公司、課程類型或雪場')
        if item['end_time']<=item['start_time']:_fail('課程結束時間必須晚於開始時間')
        duration=_seconds(item['start_time'],item['end_time'])
        old_duration=_seconds(booking.start_time,booking.end_time) if booking else None
        unchanged_template=booking is not None and template.pk==(booking.course_template_id or reservation.course_template_id)
        if booking is None and (item['date'],item['start_time'])<=(now.date(),now.time()):
            _fail('新加堂次須安排在未來的上課時段')
        allowed={template.duration_hours*3600,*(_seconds(session.start_time,session.end_time) for session in template.sessions.all() if session.is_active)}
        if duration not in allowed and not (unchanged_template and duration==old_duration):
            _fail('追加時數須選擇已設定時長與價格的課程模板，不會依時數猜測或免費加時')
        if people>template.max_capacity or (people<template.minimum_group_size and not template.shared_class_enabled):
            _fail('人數不符合課程模板的最低人數或最大容量')
        if template.shared_class_enabled:_fail('跨訂單團體班需使用整班調整流程')
        if template.course_start_date and item['date']<template.course_start_date or template.course_end_date and item['date']>template.course_end_date:
            _fail('修改日期不在課程模板開放的上課期間')
        if coach and (not coach_matches_course_template(coach,template) or template.allowed_coaches.exists() and not template.allowed_coaches.filter(pk=coach.pk).exists()):
            _fail('指定教練不符合這個課程模板的等級或名單')
        if booking is not None:
            same_price_basis=same_price_basis and unchanged_template and item['date']==booking.date and duration==old_duration
        same_slots=same_slots and booking is not None and (item['start_time'],item['end_time'])==(booking.start_time,booking.end_time)
        templates.append(template);courses.append({**item,'booking_id':booking.pk if booking else None,'template_name':template.name})
    dates_changed=bool(removed_ids) or any(course['booking_id'] is None for course in courses)
    if dates_changed:
        ordered=sorted((course['date'],course['start_time'],course['end_time']) for course in courses)
        if any(left[0]==right[0] and left[2]>right[1] for left,right in zip(ordered,ordered[1:])):
            _fail('同一組的上課時段不可重疊')
    coach_only=coach_changed and same_price_basis and same_slots
    if not coach_fee_known and (change.get('reprice_coach_fee') or (coach_changed and not coach_only)):
        _fail('原指定費金額未知。請先人工核對原單，或單獨更換教練以保留原議價。')
    price_mode='standard'
    coach_fee_change=None
    if not coach_only:
        try:
            resolve_equipment_assistance_time_slot(reservation.resort,equipment,slot_id,
                duration_hours=templates[0].duration_hours,session_start_time=courses[0]['start_time'],course_template_id=templates[0].pk)
        except ValueError:_fail('請選擇適用於新課程、雪場與時段的裝備協助時間')
    if coach_only:
        course_fee,coach_fee,language_fee,equipment_fee=reservation.course_fee,reservation.coach_fee,reservation.language_fee,reservation.equipment_rental_fee
        price_mode='preserve'
        if change.get('reprice_coach_fee'):
            price_mode='coach_fee'
            representative=select_cart_group_course_template([{'courseTemplateId':template.pk} for template in templates],reservation.course_type,reservation.resort)
            _configured_addons(reservation.resort,coach,representative,people,None)
            coach_fee,_,_=compute_addon_fees_authoritative(resort=reservation.resort,coach=coach,course_type=reservation.course_type,
                language=language,equipment_value=None,people_count=people,bookings_count=len(courses),course_template=representative)
            coach_fee_change={'previous_fee':reservation.coach_fee,'new_fee':coach_fee,'difference_amount':coach_fee-reservation.coach_fee}
        per_lesson, remainder = divmod(coach_fee, len(courses))
        for index, course in enumerate(courses):
            snapshot=existing[course['booking_id']].fee_snapshot
            if coach_fee_change and snapshot is not None:
                snapshot={**snapshot,'coach':per_lesson + (index < remainder)}
            course['fee_snapshot']=snapshot
    elif same_price_basis and not coach_changed:
        course_fee,coach_fee,language_fee,equipment_fee=reservation.course_fee,reservation.coach_fee,reservation.language_fee,reservation.equipment_rental_fee
        historical = _historical_lesson_fees(reservation, existing)
        if any(pk not in historical for pk in removed_ids):
            _fail('這筆舊訂單缺少要移除堂次的原始價格，請先人工核對；系統不會以現行價格代算退款')
        for pk in removed_ids:
            course_fee -= historical[pk]['course']
            coach_fee -= historical[pk]['coach']
        for course, template in zip(courses, templates):
            if course['booking_id'] is not None:
                course['fee_snapshot'] = historical.get(course['booking_id'])
                continue
            if not template.is_active:
                _fail('課程模板已停用，請先確認可使用的課程與定價')
            _configured_addons(reservation.resort, coach, template, people, None)
            lesson_fee = _lesson_fee(reservation.resort, template, people, course['date'])
            lesson_coach_fee, _, _ = compute_addon_fees_authoritative(
                resort=reservation.resort, coach=coach, course_type=reservation.course_type, language=language,
                equipment_value=None, people_count=people, bookings_count=1, course_template=template)
            course['fee_snapshot'] = {'course': lesson_fee, 'coach': lesson_coach_fee}
            if imported:
                course['fee_snapshot']['coach_fee_known'] = True
            course_fee += lesson_fee
            coach_fee += lesson_coach_fee
    else:
        if any(not template.is_active for template in templates):_fail('課程模板已停用，請先確認可使用的課程與定價')
        representative=select_cart_group_course_template([{'courseTemplateId':template.pk} for template in templates],reservation.course_type,reservation.resort)
        preserve_imported_coach_fee = imported and not coach_changed
        _configured_addons(reservation.resort,coach,representative,people,equipment,
                           preserve_coach_fee=preserve_imported_coach_fee)
        coach_fee,language_fee,equipment_fee=compute_addon_fees_authoritative(resort=reservation.resort,coach=coach,course_type=reservation.course_type,
            language=language,equipment_value=equipment,people_count=people,bookings_count=len(courses),course_template=representative)
        if preserve_imported_coach_fee:
            historical = _historical_lesson_fees(reservation, existing)
            if any(pk not in historical for pk in removed_ids):
                _fail('這筆舊訂單缺少要移除堂次的原始指定費，請先人工核對。')
            coach_fee = reservation.coach_fee - sum(historical[pk]['coach'] for pk in removed_ids)
        per_lesson, remainder = divmod(coach_fee, len(courses))
        for index, (course, template) in enumerate(zip(courses, templates)):
            course['fee_snapshot'] = {'course': _lesson_fee(reservation.resort, template, people, course['date']),
                                      'coach': per_lesson + (index < remainder)}
        course_fee = sum(course['fee_snapshot']['course'] for course in courses)
    if price_mode == 'standard' and (imported or addon_fee is not None):
        snapshots = []
        for course in courses:
            if course['fee_snapshot'] is None:
                continue
            previous = existing.get(course['booking_id'])
            old_snapshot = (previous.fee_snapshot or {}) if previous else {}
            snapshot = dict(course['fee_snapshot'])
            if imported:
                snapshot.setdefault('coach_fee_known', old_snapshot.get('coach_fee_known', coach_fee_known))
            snapshot['addon'] = old_snapshot.get('addon')
            course['fee_snapshot'] = snapshot
            snapshots.append(snapshot)
        if addon_fee is not None and snapshots:
            # Keep the add-on total even when its original lesson is removed.
            allocated = sum(snapshot['addon'] or 0 for snapshot in snapshots)
            if allocated != addon_fee or all(snapshot['addon'] is None for snapshot in snapshots):
                snapshots[0]['addon'] = (snapshots[0]['addon'] or 0) + addon_fee - allocated
    subtotal=course_fee+coach_fee+language_fee+equipment_fee+(addon_fee or 0)
    new_amount=subtotal-discount
    if coach_only:
        new_amount=reservation.payment_amount+coach_fee-reservation.coach_fee
    if price_mode!='preserve' and (discount>subtotal or new_amount<0):
        _fail('原折抵金額超過修改後總價，請先核對並調整折抵金額')
    changed_documents=dates_changed or any(course['date']!=existing[course['booking_id']].date or course['template_id']!=(existing[course['booking_id']].course_template_id or reservation.course_template_id) for course in courses)
    retained=change.get('retained_member_ids')
    reviewed_members=[member for member in reservation.members.live().all() if retained is None or member.pk in retained] if changed_documents else []
    return {'reservation_id':reservation.pk,'number_of_people':people,'language':language,'equipment':equipment,
        'is_preferred_coach':specified,'preferred_coach_id':coach_id,'courses':courses,'removed_booking_ids':removed_ids,
        'course_documents_changed':changed_documents,'course_fee':course_fee,'coach_fee':coach_fee,'addon_fee':addon_fee,
        'language_fee':language_fee,'equipment_fee':equipment_fee,'discount_amount':discount,'previous_amount':reservation.payment_amount,
        'new_amount':new_amount,'price_basis_changed':dates_changed or not same_price_basis or (coach_changed and not coach_only),
        'price_mode':price_mode,'coach_fee_change':coach_fee_change,
        'participant_review_required':people!=reservation.number_of_people,
        'discount_changed':discount!=old_discount,'ability_level_counts':change.get('ability_level_counts'),
        'retained_member_ids':change.get('retained_member_ids'),
        'waiver_resign_count':sum(bool(member.waiver_signature or member.waiver_completed_at) for member in reviewed_members),
        'insurance_recheck_count':sum(member.insurance_processing_status in INSURANCE_RECHECK_STATUSES for member in reviewed_members)}


def amendment_digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str,separators=(',',':')).encode()).hexdigest()


def amendment_editor_options(group):
    from django.db.models import Q
    from Resorts.models import EquipmentAssistanceTimeSlot
    result=[]
    imported = _was_imported(group)
    now=timezone.localtime()
    for reservation in group.reservations.live().select_related('resort','course_type').prefetch_related('bookings','members'):
        bookings=list(reservation.bookings.live().all())
        current_templates={booking.course_template_id or reservation.course_template_id for booking in bookings}
        templates=CourseTemplate.objects.filter(course_type__category__client=group.client,course_type_id=reservation.course_type_id).filter(
            Q(is_active=True)|Q(pk__in=current_templates)).filter(Q(resorts=reservation.resort)|Q(resorts__isnull=True)).distinct().prefetch_related('sessions')
        coaches=Coach.objects.filter(client=group.client,coachresort__resort=reservation.resort).exclude(availability_status='unavailable')
        if group.campus_id:coaches=coaches.filter(campuses=group.campus)
        coaches=coaches.filter(Q(customer_selectable=True)|Q(pk=reservation.preferred_coach_id)).distinct()
        blocked='此課程已結束或取消，不能直接修改' if reservation.status in {'completed','cancelled','deleted'} else '跨訂單團體班請使用整班調整' if reservation.shared_course_class_id else ''
        result.append({'reservation_id':reservation.pk,'resort':reservation.resort.display_name if reservation.resort else '',
            'course_type':reservation.course_type.name if reservation.course_type else '', 'blocked_reason':blocked,
            'number_of_people':reservation.number_of_people,'language':reservation.language,'equipment':reservation.equipment,
            'equipment_assistance_time_slot_id':reservation.equipment_assistance_time_slot_id,
            'is_preferred_coach':reservation.is_preferred_coach,'preferred_coach_id':reservation.preferred_coach_id if reservation.is_preferred_coach else None,
            'coach_fee_known':_coach_fee_known(bookings, imported),'addon_fee':reservation.addon_fee,
            'discount_amount':reservation.discount_amount,'ability_level_counts':reservation.ability_level_counts or {reservation.max_ability_level or 'no_exp':reservation.number_of_people},
            'members':[{'id':member.pk,'name':member.display_name} for member in reservation.members.live().all()],
            'courses':[{'booking_id':booking.pk,'can_remove':_can_remove_booking(booking,now),'template_id':booking.course_template_id or reservation.course_template_id,
                'date':str(booking.date),'start_time':_editor_time(booking.start_time),'end_time':_editor_time(booking.end_time)} for booking in bookings],
            'templates':[{'id':template.pk,'name':template.name,'is_active':template.is_active,'duration_hours':template.duration_hours,
                'minimum_group_size':template.minimum_group_size,'max_capacity':template.max_capacity,
                'sessions':[{'start_time':str(session.start_time)[:5],'end_time':str(session.end_time)[:5]} for session in template.sessions.all() if session.is_active]} for template in templates],
            'coaches':[{'id':coach.pk,'name':coach.name,'customer_selectable':coach.customer_selectable} for coach in coaches],
            'equipment_slots':[{'id':slot.pk,'name':slot.display_label()} for slot in EquipmentAssistanceTimeSlot.objects.filter(resort=reservation.resort,is_active=True,equipment_option='purchaseAssistanceTime')]})
    return {'items':result}


def amendment_state(group):
    return amendment_digest({'order':order_snapshot(group),
        'members':list(MemberDetail.objects.live().filter(reservation__group=group).order_by('pk').values()),
        'payments':list(group.payments.live().order_by('pk').values('pk','status','updated_at')),
        'amendments':list(group.amendments.order_by('pk').values('pk','status','balance_amount','updated_at'))})


def amendment_closure_warnings(group, items):
    courses = [course for item in items for course in item['courses']]
    days = [course['date'] for course in courses]
    if not days:
        return []
    closures = active_booking_closures(group.client, min(days), max(days))
    if not closures:
        return []
    resorts = dict(group.reservations.live().values_list('pk', 'resort_id'))
    existing = {
        pk: (template or fallback, day, start, end)
        for pk, template, fallback, day, start, end in Booking.objects.live().filter(
            reservation__group=group, pk__in=[course['booking_id'] for course in courses],
        ).values_list('pk', 'course_template_id', 'reservation__course_template_id', 'date', 'start_time', 'end_time')
    }
    warnings = []
    for item in items:
        for course in item['courses']:
            template, day, start, end = (course[key] for key in ('template_id', 'date', 'start_time', 'end_time'))
            if existing.get(course['booking_id']) == (template, day, start, end):
                continue
            if matching_booking_closure(
                closures, day=day, resort_id=resorts[item['reservation_id']], template_id=template,
                start_time=start, end_time=end,
            ):
                warnings.append(f"{course['template_name']}：{closed_slot_message(day)}（{start:%H:%M}–{end:%H:%M}）")
    return list(dict.fromkeys(warnings))


def quote_order_amendment(group,data,actor):
    if group.cancellation_requests.filter(status__in=['requested','approved','refunded']).exists():
        raise NotificationConflict('訂單已有取消或退款流程，請先處理完成再修改')
    reservations={reservation.pk:reservation for reservation in group.reservations.live().all()}
    ids=[change['reservation_id'] for change in data['changes']]
    if len(set(ids))!=len(ids) or any(pk not in reservations for pk in ids):
        _fail('預約必須屬於這張訂單，且不可重複')
    imported = _was_imported(group)
    items=[_quote_item(group,reservations[change['reservation_id']],change,imported=imported) for change in data['changes']]
    from booking.models import OrderLoyalty
    locked_discount = OrderLoyalty.objects.filter(group=group).values_list('discount_floor', flat=True).first() or 0
    revised_discounts = {item['reservation_id']: item['discount_amount'] for item in items}
    if locked_discount > sum(revised_discounts.get(reservation.pk, reservation.discount_amount or 0)
                             for reservation in reservations.values() if reservation.status not in ('deleted', 'cancelled')):
        _fail('已使用的會員紅利及推薦折抵須保留；請確認修改後的折抵金額')
    previous=sum(reservation.payment_amount for reservation in reservations.values() if reservation.status not in {'deleted','cancelled'})
    difference=sum(item['new_amount']-item['previous_amount'] for item in items)
    result={'previous_total':previous,'new_total':previous+difference,'difference_amount':difference,'items':items,
        'status':'preview_only','notice':'只預覽價格；尚未修改訂單、重排教練、寄信、收款或退款。原折抵金額保留，不會重新兌換優惠碼。'}
    from booking.currency import amendment_settlement, foreign_currency
    if difference==0 and all(item['price_mode']!='standard' for item in items):
        result['preserved_balances']=[]
        for row in outstanding_amendments(group).order_by('pk'):
            currency=row.currency_snapshot.get('currency')
            if foreign_currency(currency) and 'balance_amount' in row.currency_snapshot:
                result['preserved_balances'].append({'amount':row.currency_snapshot['balance_amount'],'currency':currency})
            else:
                result['preserved_balances'].append({'amount':row.balance_amount,'currency':'TWD'})
    try:settlement=amendment_settlement(group,previous,previous+difference)
    except ValueError as error:_fail(str(error))
    if settlement:result['settlement']=settlement
    result['quote_token']=signing.dumps({'actor':actor.pk,'group':group.pk,'state':amendment_state(group),
        'quote':amendment_digest(result),'draft':amendment_digest(data)},salt='snowland.order-amendment',compress=True)
    return result
