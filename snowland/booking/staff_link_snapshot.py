"""Fields a staff booking link may share with the customer booking flow."""

CART_FIELDS = {
    'id', 'serviceType', 'coach', 'coachName', 'peopleCount', 'abilityLevel', 'abilityLevelName',
    'abilityLevelCounts', 'equipment', 'equipmentOption',
    'equipmentAssistanceTimeSlotId', 'equipmentAssistanceTimeLabel',
    'language', 'resort', 'resortName', 'campusId', 'campusName',
    'courseCategory', 'courseFee', 'coachFee', 'languageFee',
    'equipmentRentalFee', 'totalPrice',
}
COURSE_FIELDS = {
    'segmentId', 'date', 'courseTypeId', 'courseTypeName',
    'courseTemplateId', 'courseTemplateName', 'sharedClassEnabled',
    'durationHours', 'timeSlotId', 'timeSlotStart', 'timeSlotEnd', 'price', 'coachFee',
}


from .lesson_coach_fees import STAFF_FEE_KEY, policy_for


def public_staff_cart_snapshot(snapshot, *, include_staff_fee=False):
    course_fields = COURSE_FIELDS | {STAFF_FEE_KEY} if include_staff_fee else COURSE_FIELDS
    result = []
    for item in snapshot if isinstance(snapshot, list) else []:
        if not isinstance(item, dict):
            continue
        courses = item.get('courses')
        result.append({
            **{key: value for key, value in item.items() if key in CART_FIELDS},
            'courses': [
                {key: value for key, value in course.items() if key in course_fields}
                for course in courses if isinstance(course, dict)
            ] if isinstance(courses, list) else [],
        })
    return result


def staff_cart_course_names(snapshot, *, client_id):
    """Look up omitted names for display without changing the checkout snapshot."""
    from Coursekit.models import CourseTemplate, CourseType

    def needs_name(course, field):
        name = course.get(field)
        return not isinstance(name, str) or not name.strip()

    courses = [course for item in snapshot for course in item['courses']]
    template_ids = {
        course['courseTemplateId'] for course in courses
        if type(course.get('courseTemplateId')) is int and needs_name(course, 'courseTemplateName')
    }
    type_ids = {
        course['courseTypeId'] for course in courses
        if type(course.get('courseTypeId')) is int and needs_name(course, 'courseTypeName')
    }
    names = {}
    if template_ids:
        names['templates'] = dict(CourseTemplate.objects.filter(
            pk__in=template_ids, is_active=True, course_type__category__client_id=client_id,
        ).values_list('pk', 'name'))
    if type_ids:
        names['types'] = dict(CourseType.objects.filter(
            pk__in=type_ids, category__client_id=client_id,
        ).values_list('pk', 'name'))
    return names


def staff_cart_price_preview(link, snapshot):
    from .api_views import calculate_cart_discount_summary

    # An unnamed recipient may be a returning member. Count only automatic
    # discounts available without a member, code, or new-customer status.
    summary = calculate_cart_discount_summary(snapshot, link.client, assume_returning_customer=True, trusted_staff=True)
    priced_snapshot = [
        {
            **item,
            'serviceType': pricing['service_type'],
            'courses': [
                {**{key: value for key, value in course.items() if key != 'coachFee'}, 'price': price,
                 **({'coachFee': pricing['lesson_coach_fees'][index]['coach']}
                    if pricing['lesson_coach_fees'] is not None else {})}
                for index, (course, price) in enumerate(zip(item['courses'], pricing['course_fees']))
            ],
            'courseFee': pricing['course_fee'],
            'coachFee': pricing['coach_fee'],
            'languageFee': pricing['language_fee'],
            'equipmentRentalFee': pricing['equipment_fee'],
            'totalPrice': pricing['subtotal'],
        }
        for item, pricing in zip(snapshot, summary['item_pricing'])
    ]
    old_snapshot = public_staff_cart_snapshot(link.cart_snapshot)
    old_prices = [item.get('totalPrice') for item in old_snapshot]
    previous_subtotal = sum(old_prices) if old_prices and all(type(price) is int for price in old_prices) else None
    subtotal = summary['subtotal']
    return priced_snapshot, {
        'groups': _price_groups(old_snapshot, snapshot, summary['item_pricing']),
        'previous_subtotal': previous_subtotal,
        'subtotal': subtotal,
        'subtotal_difference': subtotal - previous_subtotal if previous_subtotal is not None else None,
        'discount_total': summary['discount_total'],
        'total': summary['total'],
        'previous_total': link.quoted_total,
        'total_difference': summary['total'] - link.quoted_total if link.quoted_total is not None else None,
    }


def _int_or_none(value):
    return value if type(value) is int else None


def _stored_group_price(item):
    """Prices staff saw for a group, as stored in the link snapshot."""
    courses = item.get('courses') if isinstance(item.get('courses'), list) else []
    return {
        'lessons': len(courses),
        'course_fee': _int_or_none(item.get('courseFee')),
        'coach_fee': _int_or_none(item.get('coachFee')),
        'language_fee': _int_or_none(item.get('languageFee')),
        'equipment_fee': _int_or_none(item.get('equipmentRentalFee')),
        'subtotal': _int_or_none(item.get('totalPrice')),
    }


def _group_label(item):
    return {
        'id': item.get('id') if isinstance(item.get('id'), str) else None,
        'resort_name': item.get('resortName') or item.get('resort') or '',
        'course_category': item.get('courseCategory') or '',
    }


def _price_groups(old_snapshot, new_snapshot, item_pricing):
    """Per-group breakdown so staff can see which fee changed.

    Groups are matched by cart item id, falling back to position when an id
    is missing. Old values come from the stored snapshot; new values come from
    the server pricing used for checkout.
    """
    old_by_id = {item['id']: item for item in old_snapshot if isinstance(item.get('id'), str)}
    used = set()
    groups = []
    for index, (item, pricing) in enumerate(zip(new_snapshot, item_pricing)):
        item_id = item.get('id') if isinstance(item.get('id'), str) else None
        old = old_by_id.get(item_id) if item_id else None
        if old is None and not item_id and index < len(old_snapshot) and not isinstance(old_snapshot[index].get('id'), str):
            old = old_snapshot[index]
        if old is not None:
            used.add(id(old))
        groups.append({
            **_group_label(item),
            'old': _stored_group_price(old) if old is not None else None,
            'new': {
                'lessons': pricing['course_count'],
                'course_fee': pricing['course_fee'],
                'coach_fee': pricing['coach_fee'],
                **({'lesson_coach_fees': [
                    {'date': course['date'], 'start': course.get('timeSlotStart'), 'amount': fee['coach']}
                    for course, fee in zip(item['courses'], pricing['lesson_coach_fees'])
                ]} if pricing['lesson_coach_fees'] is not None else {}),
                'language_fee': pricing['language_fee'],
                'equipment_fee': pricing['equipment_fee'],
                'subtotal': pricing['subtotal'],
            },
        })
    for old in old_snapshot:
        if id(old) not in used:
            groups.append({**_group_label(old), 'old': _stored_group_price(old), 'new': None})
    return groups


def has_lesson_fee_snapshot(snapshot):
    if not isinstance(snapshot, list):
        return False
    return any(
        'coachFee' in course or STAFF_FEE_KEY in course
        for item in snapshot if isinstance(item, dict) and isinstance(item.get('courses'), list)
        for course in item['courses'] if isinstance(course, dict)
    )


def staff_cart_is_current(link):
    """Recheck current assignments; do not offer a withdrawn preselected course."""
    from Coursekit.models import CourseTemplate
    from Resorts.models import Resorts
    snapshot=link.cart_snapshot
    if link.campus.client_id!=link.client_id:return False
    # Older generic links carry only a campus, rather than a preselected cart.
    if snapshot==[]:
        return True
    if not isinstance(snapshot,list):
        return False
    if has_lesson_fee_snapshot(snapshot) and policy_for(link.client) is None:
        return False
    required=set();resorts=set()
    for item in snapshot:
        if not isinstance(item,dict) or not isinstance(item.get('resort'),str):return False
        if item.get('campusId') not in (None,link.campus_id):return False
        courses=item.get('courses')
        if not isinstance(courses,list) or not courses:return False
        resorts.add(item['resort'])
        for course in courses:
            if not isinstance(course,dict) or type(course.get('courseTemplateId')) is not int:return False
            required.add((course['courseTemplateId'],item['resort']))
    assigned=set(Resorts.objects.filter(client_id=link.client_id,campuses=link.campus_id,name__in=resorts).values_list('name',flat=True))
    if assigned!=resorts:return False
    available=set(CourseTemplate.objects.filter(
        id__in={template for template,_ in required},is_active=True,
        course_type__category__client_id=link.client_id,resorts__client_id=link.client_id,
        resorts__name__in=resorts,
    ).values_list('id','resorts__name'))
    # Legacy templates without explicit resort bindings use their active price association.
    available.update(CourseTemplate.objects.filter(
        id__in={template for template,_ in required},is_active=True,resorts__isnull=True,
        course_type__category__client_id=link.client_id,pricing_options__is_active=True,
        pricing_options__resort__client_id=link.client_id,pricing_options__resort__name__in=resorts,
    ).values_list('id','pricing_options__resort__name'))
    return required.issubset(available)


def has_staff_fee_overrides(snapshot):
    return any(STAFF_FEE_KEY in course
               for item in public_staff_cart_snapshot(snapshot, include_staff_fee=True) for course in item['courses'])


def staff_fee_draft(snapshot):
    draft = public_staff_cart_snapshot(snapshot, include_staff_fee=True)
    for item in draft:
        for course in item['courses']:
            if decision := course.get(STAFF_FEE_KEY):
                course[STAFF_FEE_KEY] = {'mode': decision['mode'], 'reason': decision['reason']}
    return draft


def approved_staff_fee_snapshot(link, snapshot, actor_id):
    from .lesson_coach_fees import fee_decision

    def lesson_key(item, course):
        return (item.get('id'), item.get('campusId'), item.get('resort'), item.get('coach'),
                course.get('courseTemplateId'), course.get('date'), course.get('timeSlotId'),
                course.get('timeSlotStart'), course.get('timeSlotEnd'))

    old = {
        lesson_key(item, course): course[STAFF_FEE_KEY]
        for item in public_staff_cart_snapshot(link.cart_snapshot, include_staff_fee=True)
        for course in item['courses'] if STAFF_FEE_KEY in course
    }
    approved = staff_fee_draft(snapshot)
    for item in approved:
        for course in item['courses']:
            if decision := course.get(STAFF_FEE_KEY):
                previous = old.get(lesson_key(item, course))
                if previous and all(previous.get(key) == value for key, value in decision.items()):
                    course[STAFF_FEE_KEY] = previous
                else:
                    course[STAFF_FEE_KEY] = fee_decision(**decision, source='staff_link', actor_id=actor_id)
    return approved
