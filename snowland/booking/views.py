from .tenant_scope import require_open_booking_resorts, resort_for_course, selected_coach_for_school
from Client.models import Client
from Client.tenant_settings import module_enabled
from .api_views import get_booked_slots as public_coach_booked_slots, parse_people_count
from .capacity import Slot, checkout_booking_conflicts, party_limit_message, slot_conflict_response
from django.shortcuts import render, get_object_or_404
from django.http import Http404, HttpResponse, JsonResponse
from django.views.decorators.http import require_GET
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from django.http import JsonResponse
from .models import *
from booking.scheduler import assign_coachs
from datetime import datetime, timedelta
from snowland.settings import RUN_HOST, PAYMENT_HOST
import json
import re
from django.db import transaction
from Coach.models import CoachCourseLevel, CoachResort, Coach, CoachLeaveRequest
from Resorts.models import Resorts # 1. 匯入 Resorts model
from Control.views import login_required_control
from Coursekit.models import CourseCategory, CourseType, CourseTemplate, CourseSession, SeasonSetting
from .utils import build_course_data_optimized  # 新增：匯入優化的資料建構函數
from django.core.cache import cache  # 新增：快取支援
from .payment_access import can_access_payment, payment_url_for_group


def get_client_ip(request):
    """取得用戶端 IP 位址"""
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0]
    else:
        ip = request.META.get('REMOTE_ADDR')
    return ip

def log_ip(view_func):
    def wrapper(request, *args, **kwargs):
        user_ip = get_client_ip(request)
        print("用戶IP:", user_ip)
        return view_func(request, *args, **kwargs)
    return wrapper

def home(request, client_code):
    """Render the legacy private booking page for the school in the URL."""
    tenant = get_object_or_404(Client, internal_code=client_code, is_active=True)

    next_url = RUN_HOST + f'/booking/{client_code}/'

    # 🔥 教練列表（過濾租戶）
    coach_query = Coach.objects.filter(is_support_coach=False)
    if tenant:
        coach_query = coach_query.filter(client=tenant)
    coachs_list = list(coach_query.values('pk', 'name'))

    # 🔥 雪場選項（過濾租戶）
    resort_query = Resorts.objects.filter(frontend_booking_enabled=True)
    if tenant:
        resort_query = resort_query.filter(client=tenant)
    resorts = resort_query.all()
    resort_choices = {
        resort.name: {
            'display_name': resort.display_name,
            'auto_scheduling_enabled': resort.auto_scheduling_enabled
        } for resort in resorts
    }

    # 🔥 課程類型選項（過濾租戶）
    course_type_query = CourseType.objects
    if tenant:
        course_type_query = course_type_query.filter(category__client=tenant)
    course_types = course_type_query.all().order_by('display_order')
    course_type_choices = {ct.id: ct.name for ct in course_types}

    # ========== 使用快取獲取課程資料（按租戶分開快取）==========
    cache_key = f'course_data_legacy_private_{client_code}'
    course_data = cache.get(cache_key)

    if not course_data:
        # 快取未命中，重新建立資料
        print(f"快取未命中 [{client_code}]，重新查詢資料庫")
        course_data = build_course_data_optimized(tenant=tenant, private_only=True)
        # 快取 15 分鐘（課程資料不常變動）
        cache.set(cache_key, course_data, 60 * 15)
    else:
        print(f"使用快取資料 [{client_code}]")

    # ========== 返回模板 ==========
    return render(request, 'booking/booking_complete.html', {
        'next_url': next_url,
        'resort_choices': json.dumps(resort_choices),
        'ability_level_choices': dict(ABILITY_LEVEL_CHOICES),
        'course_type_choices': course_type_choices,
        'equipment_choices': dict(EQUIPMENT_CHOICES),
        'coachs_list': coachs_list,
        # 以下所有變數名稱保持不變，確保前端向後相容
        'time_slot_config': json.dumps(course_data['time_slot_config']),
        'template_slots_config': json.dumps(course_data['template_slots_config']),
        'all_courses_data': json.dumps(course_data['all_courses_data']),
        'course_categories': json.dumps(course_data['course_categories']),
        'course_types': json.dumps(course_data['course_types']),
        'course_templates': json.dumps(course_data['course_templates']),
        'course_sessions': json.dumps(course_data['course_sessions']),
    })

@log_ip
@require_GET
def payment(request, client_code):
    """Keep the old HTML entrypoint, sharing the current payment read rules."""
    from .api_views import PaymentInfoAPI, TenantResolutionError, resolve_tenant_client

    try:
        tenant = resolve_tenant_client(client_code)
        group_id = int(request.GET.get('reservation_group', ''))
        group = ReservationGroup.objects.live().get(pk=group_id, client=tenant)
    except (TenantResolutionError, ReservationGroup.DoesNotExist, ValueError, TypeError, OverflowError):
        raise Http404
    token = request.GET.get('access_token', '')
    if not can_access_payment(group, request.user, token):
        raise Http404

    result = PaymentInfoAPI.as_view()(request, client_code=client_code)
    if result.status_code == 404:
        raise Http404
    if result.status_code >= 500:
        return HttpResponse('付款資訊暫時無法載入，請稍後重試。', status=503)
    data = result.data
    bank = data.get('bank_info', {})
    bank_info = {
        'bank_name': bank.get('bank_name', ''), 'branch_name': bank.get('bank_branch', ''),
        'account_number': bank.get('bank_account_number', ''), 'account_name': bank.get('bank_account_holder', ''),
    }
    methods = data.get('payment_methods', [])
    context = {
        'next_url': payment_url_for_group(PAYMENT_HOST.replace('/booking/', f'/booking/{client_code}/'), group),
        'reservation_group_pk': group.pk, 'payment_access_token': token if not group.user_id else '',
        'booking_home_url': f'/{client_code}/booking',
        'member_order_url': f'/{client_code}/membership/orders/{group.pk}' if group.user_id else '',
        'payment_status': data.get('payment_status', 'processing'), 'message': data.get('error', ''),
        'total_amount': data.get('total_amount', 0), 'order_details': data.get('order_details', []),
        'bank_info': bank_info, 'bank_transfer_ready': 'bank_transfer' in methods,
        'payment_type': 'newebpay' if (group.source_country or 'TW') != 'TW' and 'newebpay' in methods else 'TT',
    }
    if context['payment_status'] == 'refunded':
        context['message'] = '此訂單已退款，請勿再次付款。'
    elif context['payment_status'] == 'unpaid' and context['total_amount'] <= 0:
        context.update(payment_status='zero_amount', message='此預約群組的總費用為0，無需付款。')
    elif context['payment_status'] == 'unpaid' and group.reservations.live().exclude(
        status__in=['auto_assigned', 'manually_assigned', 'completed', 'form_filled', 'cancelled', 'deleted'],
    ).exists():
        context.update(payment_status='processing', message='您的預約正在處理中，確認排課前不需要付款。')
    context['payment_data'] = {
        'currency': data.get('settlement', {}).get('currency', 'TWD'),
        'expected_amount': data.get('settlement', {}).get('amount', data.get('total_amount', 0)),
        'paymentType': context['payment_type'], 'paymentStatus': context['payment_status'],
        'reservation_group_pk': str(group.pk), 'access_token': context['payment_access_token'],
    }
    from .currency import format_payment_amount
    currency = context['payment_data']['currency']
    context['settlement_amount'] = format_payment_amount(context['payment_data']['expected_amount'], currency)
    context['settlement_label'] = {'TWD': '台幣 NT$', 'JPY': '日幣 JPY ¥'}.get(currency, currency)
    return render(request, 'booking/payment.html', context)

@api_view(['GET'])
@login_required_control
def calculate_price_api(request, Client_Info=None):
    """計算課程價格的 API"""
    try:
        template_id = request.GET.get('template_id')
        people_count = parse_people_count({'peopleCount': request.GET.get('people_count', 1)})
        date_str = request.GET.get('date')
        resort_name = request.GET.get('resort')
        
        if not all([template_id, date_str, resort_name]):
            return JsonResponse({'error': '缺少必要參數'}, status=400)
        
        # 獲取課程模板
        template = CourseTemplate.objects.get(id=template_id)
        if people_count < template.minimum_group_size:
            return JsonResponse(
                {'error': f'此課程每筆預約至少 {template.minimum_group_size} 人'},
                status=400,
            )
        if party_limit_message(template, people_count):
            return JsonResponse({'error': party_limit_message(template, people_count)}, status=400)
        
        # 獲取雪場
        resort = resort_for_course(resort_name,client=getattr(request,'tenant',None))
        
        # 獲取價格策略
        from Coursekit.models import CoursePricing
        pricing_strategy = CoursePricing.objects.filter(
            templates=template,
            resort=resort,
            is_active=True
        ).first()
        
        if not pricing_strategy:
            return JsonResponse({'error': '找不到對應的價格設定'}, status=404)
        
        # 判斷季節類型
        booking_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        season_type = SeasonSetting.get_season_type_for_date(booking_date)
        is_peak_season = (season_type == 'peak')
        
        # 計算價格
        price = pricing_strategy.calculate_price(
            people_count,
            is_peak_season,
            billing_mode=template.billing_mode,
        )
        
        return JsonResponse({'price': price})
        
    except ValueError as e:
        return JsonResponse({'error': str(e)}, status=400)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

def legacy_course_slot(slot_id, *, session_id=None):
    class TempCourse:
        def __init__(self, template, session):
            self.template = template
            self.main_time = (
                f"{session.start_time.strftime('%H:%M')}-{session.end_time.strftime('%H:%M')}"
                if session else '09:00-17:00'
            )

    if session_id is not None:
        session = CourseSession.objects.select_related('template').get(pk=session_id, is_active=True)
        return TempCourse(session.template, session)
    try:
        template = CourseTemplate.objects.get(id=slot_id)
    except CourseTemplate.DoesNotExist:
        session = CourseSession.objects.select_related('template').get(id=slot_id)
        return TempCourse(session.template, session)
    session = CourseSession.objects.filter(template=template, is_active=True).first()
    return TempCourse(template, session)


def legacy_checkout_slots(courses, *, split_reservations=False):
    slots = []
    for course in courses:
        reservation_slots = []
        for slot_info in course.get('booking') or []:
            try:
                course_slot = legacy_course_slot(
                    slot_info['timeSlot'], **({'session_id': slot_info['session_id']} if 'session_id' in slot_info else {}),
                )
            except CourseSession.DoesNotExist as exc:
                raise LookupError(f"無效的時段ID: {slot_info.get('timeSlot')}") from exc
            day = datetime.strptime(slot_info['date'], '%Y-%m-%d').date()
            reservation_slots.extend(
                Slot(course_slot.template, day, str_to_time(start), str_to_time(end))
                for start, end in parse_time_ranges(course_slot.main_time)
            )
        slots.extend(
            (slot, course.get('resort'), None if split_reservations else course.get('coach'))
            for slot in dict.fromkeys(reservation_slots)
        )
    return slots


def _parse_primary_key(value):
    """只接受正整數或其十進位字串；其他型別交給 ORM 可能被轉成別筆主鍵。"""
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,18}', value):
        value = int(value)
    if type(value) is int and 0 < value < 2 ** 63:
        return value
    return None


def _can_edit_order_members(request, group):
    """訂單本人，或在學校後台有權編輯這張訂單的人員。"""
    if group.user_id == request.user.id:
        return True
    if not group.client:
        return False
    from API.admin_views import IsTenantManager, OrderAdminViewSet
    console = OrderAdminViewSet(
        request=request, action='update', permission_key='order_edit',
        kwargs={'client_code': group.client.internal_code},
    )
    return (IsTenantManager().has_permission(request, console)
            and not console._is_campus_order_viewer()
            and console._order_scope().filter(pk=group.pk).exists())


@api_view(['GET', 'POST'])
@login_required_control
def API(request, tunnel, Client_Info=None, client_code=None):
    print('API', tunnel)
    if tunnel == 'courses':
        if request.method == 'GET':
            resort_name = request.GET.get('resort', '') # 變數名改為 resort_name 更清晰
            course_type = request.GET.get('courseType', '')
            ability_level = request.GET.get('abilityLevel', '')

            # 1. 攝影課程不可指定教練
            if course_type == 'Photography':
                return JsonResponse({
                    'coach_list': [],
                    'courses': []
                }, status=200)

            # 2. 根據新的 'auto_scheduling_enabled' 欄位來判斷
            try:
                # 先用傳入的名稱找到對應的 Resort 物件
                resort_obj = resort_for_course(resort_name,client=getattr(request,'tenant',None))
                print('resort_obj', resort_obj)
                # 如果該雪場不啟用自動排課（即不提供教練），則直接返回空列表
                if not resort_obj.auto_scheduling_enabled:
                    print('不啟用自動排課')
                    return JsonResponse({
                        'coach_list': [],
                        'courses': []
                    }, status=200)
            except Resorts.DoesNotExist:
                # 如果找不到對應的雪場，也返回空列表
                return JsonResponse({
                    'coach_list': [],
                    'courses': []
                }, status=404)

            # 3. 使用查詢到的 resort_obj 來正確地過濾 CoachResort
            #    使用 'resort__id' 來明確指定我們要用 Resort 物件的 id 進行過濾
            coach_ids_resort = CoachResort.objects.filter(resort__id=resort_obj.id).values_list('coach_id', flat=True)
            coach_ids_course = CoachCourseLevel.objects.filter(course_type=course_type).values_list('coach_id', flat=True)
            if ability_level:
                coach_ids_ability = [
                    ccl.coach_id
                    for ccl in CoachCourseLevel.objects.filter(course_type=course_type)
                    if ability_level in ccl.ability_levels
                ]
                # coach_ids_ability = CoachCourseLevel.objects.filter(
                #     course_type=course_type,
                #     ability_levels__contains=[ability_level]
                # ).values_list('coach_id', flat=True)
                coach_ids = set(coach_ids_resort) & set(coach_ids_course) & set(coach_ids_ability)
            else:
                coach_ids = set(coach_ids_resort) & set(coach_ids_course)

            # 判斷登入用戶權限
            is_manager = False
            if Client_Info and Client_Info.get('user_profile'):
                is_manager = Client_Info['user_profile'].is_manager

            # 根據權限查詢教練
            if is_manager:
                # 如果是管理員，顯示所有教練
                coachs = Coach.objects.filter(id__in=coach_ids)
            else:
                # 一般用戶只顯示主動接課的教練（不顯示被動接課和不可接課的教練）
                coachs = Coach.objects.filter(id__in=coach_ids, availability_status='active', is_support_coach=False)
            coach_list = []
            for coach in coachs:
                # 處理 languages - 如果是字符串則分割為列表  
                languages = coach.languages or ""
                if isinstance(languages, str):
                    languages = [l.strip() for l in languages.split(',') if l.strip()]
                elif not isinstance(languages, list):
                    languages = ['中文']  # 預設值

                # 新增：語言代碼轉中文
                lang_map = {
                    "zh": "中文",
                    "en": "英文",
                    "yue": "粵語",
                }
                languages = [lang_map.get(l, l) for l in languages]
                
                # 處理圖片路徑
                image_url = coach.img if coach.img else 'https://host.flashfalcon.info/static/manager/img/logo.png'
                
                coach_data = {
                    'pk': coach.pk,
                    'name': f"{coach.name} (僅管理員可見)" if is_manager and coach.availability_status != 'active' else coach.name,
                    # 'description': coach.description or '專業滑雪教練',
                    'description': "",
                    'specialties': [],  # Coach模型沒有specialties字段，設為空列表
                    'languages': languages,
                    'image': image_url
                }
                coach_list.append(coach_data)

            return JsonResponse({
                'coach_list': coach_list,
                'courses': []  # 課程資料由前端從預載入的資料中獲取
            }, status=200)
    elif tunnel == 'coach_bookings':
        if request.method == 'GET':
            coach_id = request.GET.get('coach_id', '')
            booked_slots = {}
            unavailable_dates = []
            
            if coach_id and coach_id != "any":
                coaches = Coach.objects.filter(customer_selectable=True, is_support_coach=False)
                if client_code:
                    coaches = coaches.filter(client__internal_code=client_code, client__is_active=True)
                coach_instance = get_object_or_404(coaches, pk=coach_id)
                for slot in public_coach_booked_slots(coach_instance):
                    booked_slots.setdefault(slot['date'].isoformat(), []).append(slot)
                
                # 獲取已批准的請假日期
                approved_leaves = CoachLeaveRequest.objects.filter(
                    coach=coach_instance,
                    status='approved'
                )
                
                for leave in approved_leaves:
                    current_date = leave.start_date
                    while current_date <= leave.end_date:
                        unavailable_dates.append(current_date.strftime('%Y-%m-%d'))
                        current_date += timedelta(days=1)

            booking_data = {
                "coach_id": coach_id,
                "booked_slots": booked_slots,
                "unavailable_dates": unavailable_dates
            }
            return JsonResponse(booking_data, status=200)
        
    elif tunnel == 'create_reservation':
        if request.method == 'POST':
            body = request.data
            courses = body.get("courses", [])
            user = Client_Info.get('user')
            if not user:
                return JsonResponse({"message": "User not found or not authenticated."}, status=401)
            
            # 整合點：檢查是否為超級排課模式
            is_super_schedule = body.get("tunnel") == "super_schedule"
            
            courses_to_process = []
            if is_super_schedule:
                # 如果是超級排課，先將課程拆分為單日單元
                for course_data in courses:
                    for booking_slot in course_data.get("booking", []):
                        new_course_unit = course_data.copy()
                        new_course_unit['booking'] = [booking_slot]
                        courses_to_process.append(new_course_unit)
            else:
                # 普通排課，直接使用原課程
                courses_to_process = courses
            
            # --- 統一的預約創建流程 ---
            try:
                with transaction.atomic():
                    tenants = Client.objects.select_for_update().filter(is_active=True)
                    if client_code:
                        tenant = get_object_or_404(tenants, internal_code=client_code)
                    else:
                        first = courses_to_process[0] if courses_to_process else {}
                        resort = resort_for_course(first.get('resort'), course_type_id=first.get('courseType'))
                        tenant = get_object_or_404(tenants, pk=resort.client_id)
                    if not module_enabled(tenant, 'booking'):
                        return JsonResponse({'message': '此學校目前未開放新增預約'}, status=503)
                    require_open_booking_resorts((course.get('resort') for course in courses_to_process), client=tenant)
                    slots = legacy_checkout_slots(courses_to_process, split_reservations=is_super_schedule)
                    if not slots or any(slot.template.course_type.category.client_id != tenant.pk for slot, _, _ in slots):
                        raise ValueError('請選擇同一學校的有效課程')
                    if any(slot.template.shared_class_enabled for slot, _, _ in slots):
                        raise ValueError('團體班請使用新版預約頁選擇校區與班級')
                    requests = []
                    for slot, resort_name, raw_coach_id in slots:
                        coach = selected_coach_for_school(raw_coach_id, tenant.pk)
                        requests.append((slot, resort_name, coach.pk if coach else None))
                    conflicts = checkout_booking_conflicts(tenant, requests)
                    if conflicts:
                        return JsonResponse(slot_conflict_response(conflicts), status=409)
                    group = ReservationGroup.objects.create(user=user, client=tenant)
                    payment = Payment.objects.create(
                        reservation_group=group,
                        status='unpaid',
                    )

                    new_reservations = []
                    for course_data in courses_to_process:
                        # --- 這段邏輯對兩種模式都通用 ---
                        equipment = course_data.get("equipment")
                        language = course_data.get("language")
                        lang_map_reverse = {"中文": "zh", "英文": "en", "粵語": "yue"}
                        language = lang_map_reverse.get(language, language)
                        
                        resort_name = course_data.get("resort")
                        resort_instance = get_object_or_404(Resorts, name=resort_name, client=tenant)

                        course_type_str = course_data.get("courseType")
                        course_type = get_object_or_404(CourseType, id=course_type_str, category__client=tenant)
                        
                        number_of_people = parse_people_count(course_data) if 'peopleCount' in course_data else None
                        if number_of_people is None:
                            raise ValueError('請提供預約人數')
                        ability_level = course_data.get("abilityLevel")
                        booking_list = course_data.get("booking", [])
                        # season = "off"  <- This is now dynamically determined

                        # 在超級排課模式下，強制不指定教練
                        # 普通模式下，則尊重前端的選擇
                        coach_instance = None if is_super_schedule else selected_coach_for_school(course_data.get('coach'), tenant.pk)
                        is_preferred = coach_instance is not None

                        reservation = Reservation.objects.create(
                            is_preferred_coach=is_preferred,
                            preferred_coach=coach_instance,
                            language=language,
                            resort=resort_instance,
                            course_type=course_type,
                            status='created',
                            number_of_people=number_of_people,
                            equipment=equipment,
                            group=group,
                            max_ability_level=ability_level,
                        )
                        
                        for slot_info in booking_list:
                            ctype = slot_info.get("course")
                            slot_id = slot_info.get("timeSlot")
                            date = slot_info.get("date")

                            try:
                                course_slot = legacy_course_slot(
                                    slot_id, **({'session_id': slot_info['session_id']} if 'session_id' in slot_info else {}),
                                )
                            except CourseSession.DoesNotExist:
                                raise ValueError(f"無效的時段ID: {slot_id}")
                            if course_slot.template.course_type_id != course_type.pk:
                                raise ValueError('課程模板不屬於此課程類型')

                            if number_of_people < course_slot.template.minimum_group_size:
                                raise ValueError(
                                    f'此課程每筆預約至少 {course_slot.template.minimum_group_size} 人'
                                )
                            if party_limit_message(course_slot.template, number_of_people):
                                raise ValueError(party_limit_message(course_slot.template, number_of_people))
                            main_time_str = course_slot.main_time
                            main_segments = parse_time_ranges(main_time_str)
                            
                            for (start_s, end_s) in main_segments:
                                Booking.objects.create(
                                    reservation=reservation,
                                    course_template=course_slot.template,
                                    course_type=ctype,
                                    course_name=course_slot.template.name,
                                    date=date,
                                    start_time=str_to_time(start_s),
                                    end_time=str_to_time(end_s),
                                )

                            # --- 動態價格計算邏輯 ---
                            booking_date = datetime.strptime(date, '%Y-%m-%d').date()
                            season_type = SeasonSetting.get_season_type_for_date(booking_date)
                            
                            try:
                                # 使用CoursePricing模型
                                from Coursekit.models import CoursePricing
                                pricing_strategy = CoursePricing.objects.filter(
                                    templates=course_slot.template,
                                    resort=resort_instance,
                                    is_active=True
                                ).first()
                                if pricing_strategy:
                                    is_peak_season = (season_type == 'peak')
                                    course_fee = pricing_strategy.calculate_price(
                                        number_of_people,
                                        is_peak_season,
                                        billing_mode=course_slot.template.billing_mode,
                                    )
                                else:
                                    raise Exception(f"找不到對應的價格設定: 課程='{course_slot.template.name}', 雪場='{resort_instance.name}'")
                            except Exception as e:
                                raise Exception(f"價格計算失敗: {str(e)}")
                            
                            reservation.course_fee += course_fee

                        if is_preferred and coach_instance:
                            # 注意: coach_course_level 的 course_type 應該是 CourseType instance
                            coach_course_level = CoachCourseLevel.objects.filter(coach=coach_instance, course_type=course_type).first()
                            if coach_course_level:
                                # 使用雪場綁定的教練指定費用
                                from Resorts.models import ResortFee
                                price_level = coach_course_level.price_level
                                if price_level == 'director':
                                    reservation.coach_fee = ResortFee.get_coach_fee(resort_instance, 'director') * len(booking_list)
                                elif price_level == 'Lv2':
                                    reservation.coach_fee = ResortFee.get_coach_fee(resort_instance, 'Lv2') * len(booking_list)
                                else:
                                    reservation.coach_fee = ResortFee.get_coach_fee(resort_instance, 'general') * len(booking_list)
                        
                        # 語言只作為教練篩選條件,不另外收費;指定教練時才依教練等級收指定費
                        reservation.language_fee = 0
                        
                        # 新增：計算裝備租借費用
                        if equipment == 'purchaseAssistanceTime':
                            from Resorts.models import ResortFee
                            reservation.equipment_rental_fee = ResortFee.get_equipment_fee(resort_instance, number_of_people) * len(booking_list)
                        
                        reservation.save()
                        new_reservations.append(reservation)

                    # 執行標準排程
                    schedule_success, schedule_report = assign_coachs(
                        reservations_to_assign=[resv for resv in new_reservations if resv.resort.auto_scheduling_enabled],
                    )
                    
                    if not schedule_success:
                        error_message = "進階排課失敗，即使將您的預約拆開，目前時段依然非常搶手，請調整日期後再試一次。" if is_super_schedule else "自動排課失敗，所有預約已取消。"
                        raise Exception(error_message)

                    # --- 優化的資料回傳邏輯 ---
                    # 初始化狀態標記
                    has_status_10 = False
                    has_status_22 = False
                    
                    # 檢查所有預約的狀態
                    for reservation in new_reservations:
                        if reservation.status == 10:
                            # 狀態10表示需要人工排定教練,保持不變
                            has_status_10 = True
                        elif reservation.status == 0:
                            # 只將狀態0(創建預約)改為20(已自動排定教練)
                            # 其他狀態(如22等待教練確認) 由scheduler.py處理,不在此處覆蓋
                            reservation.status = 20
                            reservation.save()
                        elif reservation.status == 22:
                            # 狀態22表示等待教練確認
                            has_status_22 = True
                            # 其他狀態保持不變
                    
                    # 根據不同情況提供相應的用戶提示
                    if has_status_10 and has_status_22:
                        response_data = {"message": "預約成功,部分課程等待教練確認,部分需要人工安排"}
                    elif has_status_10:
                        response_data = {"message": "預約成功,請等待相關人員協助確認"}
                    elif has_status_22:
                        response_data = {"message": "預約成功,正在等待教練確認接課"}
                    else:
                        # 所有預約都成功自動分配
                        payment_url = payment_url_for_group(PAYMENT_HOST, group)
                        response_data = {
                            "message": "預約成功,已排定教練",
                            "payment_url": payment_url,
                            "status": "success", 
                            "payment_id": payment.id, 
                            "group_id": group.id
                        }
                    
                    return JsonResponse(response_data, status=200)
                    
            except ValueError as exc:
                return JsonResponse({"message": str(exc)}, status=400)
            except Exception as e:
                # 統一的錯誤處理
                if "排課失敗" in str(e):
                    report = locals().get('schedule_report', {})
                    return JsonResponse({
                        "success": False,
                        "message": str(e),
                        "details": report.get("conflict_details", {})
                    }, status=409)
                return JsonResponse({"message": "預約失敗，系統錯誤請聯繫客服人員", "error": str(e)}, status=500)

    elif tunnel == 'member_detail': #!!!待確認是否還需要
        if request.method == 'POST':
            body = request.data
            if not isinstance(body, dict):
                return JsonResponse({"message": "請求格式錯誤"}, status=400)
            reservation_pk = _parse_primary_key(body.get("reservation_pk"))
            if reservation_pk is None:
                return JsonResponse({"message": "reservation_pk 格式錯誤"}, status=400)
            with transaction.atomic():
                members_data = body.get("members_data", [])
                # Archive locks the order before its reservations. Recheck both in that order.
                group_ids = Reservation.objects.live().filter(pk=reservation_pk).values('group_id')
                group = get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk__in=group_ids)
                resv = get_object_or_404(Reservation.objects.live().select_for_update(),
                                         pk=reservation_pk, group=group)
                if not _can_edit_order_members(request, group):
                    raise Http404  # 與不存在的訂單同樣回應，不透露他人訂單

                # 先刪除與 resv 關聯的所有 MemberDetail 對象
                MemberDetail.objects.live().filter(reservation=resv).delete()

                created_list = []
                for md in members_data:
                    age_range = md.get("age_range", "19-24y")
                    snowboard_skills = md.get("snowboard_skills", [])
                    ski_skills = md.get("ski_skills", [])

                    # 創建 MemberDetail 對象
                    member_obj = MemberDetail.objects.create(
                        user=group.user,  # 不信任前端傳來的 user_id
                        reservation=resv,
                        filled_by='user',
                        age_range=age_range,
                        snowboard_skills=snowboard_skills,  # MultiSelectField可以接受list
                        ski_skills=ski_skills
                    )
                    created_list.append(member_obj.id)

                # # 更新 resv 的 member_count
                # resv.number_of_people = len(created_list)

                # 计算总课程费用
                season = "off"  # 或 "peak"，根据实际情况设置
                total_course_fee = 0
                bookings = Booking.objects.live().filter(reservation=resv)
                # 使用集合来跟踪已经计算过的日期和课程类型组合
                calculated_courses = set()
                for booking in bookings:
                    # 创建一个唯一的标识符用于日期和课程类型组合
                    course_key = (booking.date, booking.course_type)
                    if course_key not in calculated_courses:
                        # 使用新的價格計算邏輯
                        booking_date = datetime.strptime(booking.date, '%Y-%m-%d').date()
                        season_type = SeasonSetting.get_season_type_for_date(booking_date)
                        try:
                            # 使用新的CoursePricing模型
                            from Coursekit.models import CoursePricing
                            pricing_strategy = CoursePricing.objects.filter(
                                templates=booking.course_type,
                                resort=resv.resort,
                                is_active=True
                            ).first()
                            if pricing_strategy:
                                is_peak_season = (season_type == 'peak')
                                course_fee = pricing_strategy.calculate_price(resv.number_of_people, is_peak_season)
                            else:
                                raise Exception("找不到定價策略")
                        except Exception as e:
                            # 如果找不到定價策略，嘗試使用CoursePricing模型
                            try:
                                from Coursekit.models import CoursePricing
                                pricing = CoursePricing.objects.filter(
                                    templates=booking.course_type,
                                    resort=resv.resort,
                                    is_active=True
                                ).first()
                                if pricing:
                                    is_peak_season = (season_type == 'peak')
                                    course_fee = pricing.calculate_price(resv.number_of_people, is_peak_season)
                                else:
                                    raise Exception(f"找不到對應的價格設定: 課程='{booking.course_type.name}', 雪場='{resv.resort.name}'")
                            except Exception as e:
                                raise Exception(f"找不到對應的價格設定: 課程='{booking.course_type.name}', 人數={resv.number_of_people}, 季節='{season_type}': {str(e)}")
                        total_course_fee += course_fee
                        # 将此组合添加到集合中，避免重复计算
                        calculated_courses.add(course_key)

                resv.course_fee = total_course_fee  # 假设 Reservation 模型有 course_fee 字段

                # 计算设备租赁费
                number_of_courses = 0
                calculated_courses = set()  # 用于跟踪已计算的课程组合
                for booking in bookings:
                    # 创建一个唯一的标识符用于日期和课程类型组合
                    course_key = (booking.date, booking.course_type)
                    if course_key not in calculated_courses:
                        number_of_courses += 1
                        # 将此组合添加到集合中，避免重复计算
                        calculated_courses.add(course_key)

                # 使用雪場綁定的裝備費用
                if resv.resort:
                    from Resorts.models import ResortFee
                    resv.equipment_rental_fee = ResortFee.get_equipment_fee(resv.resort, resv.number_of_people) * number_of_courses
                else:
                    # 如果沒有雪場信息，使用預設費用（保持向後兼容）
                    if 1 <= resv.number_of_people <= 3:
                        resv.equipment_rental_fee = 1000 * number_of_courses
                    elif 4 <= resv.number_of_people <= 6:
                        resv.equipment_rental_fee = 2000 * number_of_courses
                    else:
                        resv.equipment_rental_fee = 0

                resv.status = 'form_filled'
                resv.save()

                price_list = {
                    "equipment_rental_fee": resv.equipment_rental_fee,
                    "language_fee": resv.language_fee,
                    "coach_fee": resv.coach_fee,
                    "course_fee": resv.course_fee,
                    "total_fee": resv.total_fee
                }
                # 返回成功信息
                return JsonResponse({
                    "message": "Members created",
                    "price_list": price_list
                }, status=200)
    elif tunnel == 'process_payment':
        from .legacy_payment import process_legacy_payment
        return process_legacy_payment(request)
    elif tunnel == 'history_reservations':
        if request.method == 'GET':
            reservations = Reservation.objects.live().filter(user=request.user)
            reservations_list = []
            for resv in reservations:
                # 获取与预订相关的学生信息
                students = MemberDetail.objects.live().filter(reservation=resv, filled_by='user').values(
                    'age_range', 'snowboard_skills', 'ski_skills'
                )
                students_coach = MemberDetail.objects.live().filter(reservation=resv, filled_by='coach').values(
                    'age_range', 'snowboard_skills', 'ski_skills'
                )
                bookings = Booking.objects.live().filter(reservation=resv)
                sessions = []
                # 格式化学生信息
                formatted_students = [
                    {
                        'age': student['age_range'],
                        'snowboardLevel': student['snowboard_skills'] if student['snowboard_skills'] else ["無"],
                        'skiLevel': student['ski_skills'] if student['ski_skills'] else ["無"]
                    }
                    for student in students
                ]
                formatted_students_coach = [
                    {
                        'age': student_coach['age_range'],
                        'snowboardLevel': student_coach['snowboard_skills'] if student_coach['snowboard_skills'] else ["無"],
                        'skiLevel': student_coach['ski_skills'] if student_coach['ski_skills'] else ["無"]
                    }
                    for student_coach in students_coach
                ]
                for booking in bookings:
                    if booking.course_type == "full-day-5h":
                        # 合并全天课程
                        existing = next((b for b in sessions if b['course_name'] == booking.course_name and b['date'] == booking.date), None)
                        if existing:
                            # 更新结束时间为最新的结束时间
                            existing['endTime'] = max(existing['endTime'], booking.end_time.strftime('%H:%M'))
                        else:
                            sessions.append({
                                'course_name': booking.course_name,
                                'date': booking.date,
                                'startTime': booking.start_time.strftime('%H:%M'),
                                'endTime': booking.end_time.strftime('%H:%M')
                            })
                    else:
                        sessions.append({
                            'course_name': booking.course_name,
                            'date': booking.date,
                            'startTime': booking.start_time.strftime('%H:%M'),
                            'endTime': booking.end_time.strftime('%H:%M')
                        })
                
                # 添加格式化后的预订信息
                reservations_list.append({
                    # 'id': resv.id,
                    'sessions': sessions,
                    'courseType': resv.get_course_type_display(),
                    'language': resv.get_language_display(),
                    'resort': resv.get_resort_display(),
                    'status': resv.get_status_display(),
                    'students': formatted_students,
                    'coach_info': formatted_students_coach,
                })
            return JsonResponse(reservations_list, safe=False, status=200)
        
    elif tunnel == 'payment_gmail':
        from .payment_email import send_payment_email
        return send_payment_email(request)


# # 後端自己的時段配置表 (舊版，已由 Coursekit.models.Course 取代)
# TIME_SLOT_CONFIG = {
#     "full-day-equipment": {
#         "course_type": "full-day-5h",
#         "course_name": "全天5小時教學課程",
#         "start_time": "09:00",
#         "end_time": "15:00",
#         "date": "(12/01~03/31)",
#         "period": "全天",
#         "totalTime": "09:00-15:00",
#         "mainTime": "09:00-11:30 / 12:30-15:00",
#         "equipmentTime": "08:30-09:00 or 前一日16:00",
#         "need_equipment": True
#     },
#     "full-day": {
#         "course_type": "full-day-5h",
#         "course_name": "全天5小時教學課程",
#         "start_time": "09:00",
#         "end_time": "15:00",
#         "date": "(12/01~03/31)",
#         "period": "全天",
#         "totalTime": "09:00-15:00",
#         "mainTime": "09:00-11:30 / 12:30-15:00",
#         "equipmentTime": None,
#         "need_equipment": False
#     },#5hr
#     "morning-equipment": {
#         "course_type": "half-day-3h",
#         "course_name": "上午3小時教學課程",
#         "start_time": "09:00",
#         "end_time": "12:00",
#         "date": "(12/01~03/31)",
#         "period": "上午",
#         "totalTime": "09:00-12:00",
#         "mainTime": "09:00-12:00",
#         "equipmentTime": "08:30-09:00 or 前一日16:00",
#         "need_equipment": True
#     },
#     "morning": {
#         "course_type": "half-day-3h",
#         "course_name": "上午3小時教學課程",
#         "start_time": "09:00",
#         "end_time": "12:00",
#         "date": "(12/01~03/31)",
#         "period": "上午",
#         "totalTime": "09:00-12:00",
#         "mainTime": "09:00-12:00",
#         "equipmentTime": None,
#         "need_equipment": False
#     },
#     "afternoon-equipment-limited": {
#         "course_type": "half-day-3h",
#         "course_name": "下午3小時教學課程",
#         "start_time": "12:30",
#         "end_time": "15:30",
#         "date": "(12/01~12/25)",
#         "period": "下午",
#         "totalTime": "12:30-15:30",
#         "mainTime": "12:30-15:30",
#         "equipmentTime": "12:30-16:00 or 前一日16:00",
#         "need_equipment": True
#     },
#     "afternoon-limited": {
#         "course_type": "half-day-3h",
#         "course_name": "下午3小時教學課程",
#         "start_time": "12:30",
#         "end_time": "15:30",
#         "date": "(12/01~12/25)",
#         "period": "下午",
#         "totalTime": "12:30-15:30",
#         "mainTime": "12:30-15:30",
#         "equipmentTime": None,
#         "need_equipment": False
#     },
#     "afternoon-equipment": {
#         "course_type": "half-day-3h",
#         "course_name": "下午3小時教學課程",
#         "start_time": "13:00",
#         "end_time": "16:00",
#         "date": "(12/26~03/31)",
#         "period": "下午",
#         "totalTime": "13:00-16:00",
#         "mainTime": "13:30-16:00",
#         "equipmentTime": "12:30-13:00 or 前一日16:00",
#         "need_equipment": True
#     },
#     "afternoon": {
#         "course_type": "half-day-3h",
#         "course_name": "下午3小時教學課程",
#         "start_time": "13:00",
#         "end_time": "16:00",
#         "date": "(12/26~03/31)",
#         "period": "下午",
#         "totalTime": "13:00-16:00",
#         "mainTime": "13:00-16:00",
#         "equipmentTime": None,
#         "need_equipment": False
#     },#3hr
#     "morning-equipment-2h": {
#         "course_type": "half-day-2h",
#         "course_name": "上午2小時教學課程",
#         "start_time": "08:30",
#         "end_time": "11:00",
#         "date": "當日",
#         "period": "上午",
#         "totalTime": "08:30-11:00",
#         "mainTime": "09:00-11:00",
#         "equipmentTime": "08:30-09:00",
#         "need_equipment": True
#     },  
#     "morning-2h": {
#         "course_type": "half-day-2h",
#         "course_name": "上午2小時教學課程",
#         "start_time": "09:00",
#         "end_time": "11:00",
#         "date": "當日",
#         "period": "上午",
#         "totalTime": "09:00-11:00",
#         "mainTime": "09:10-11:00",
#         "equipmentTime": None,
#         "need_equipment": False
#     },
#     "noon-2h": {
#         "course_type": "half-day-2h",
#         "course_name": "中午2小時教學課程",
#         "start_time": "11:30",
#         "end_time": "13:30",
#         "date": "當日",
#         "period": "中午",
#         "totalTime": "11:30-13:30",
#         "mainTime": "11:40-13:30",
#         "equipmentTime": None,
#         "need_equipment": False
#     },
#     "afternoon-2h": {
#         "course_type": "half-day-2h",
#         "course_name": "下午2小時教學課程",
#         "start_time": "13:30",
#         "end_time": "15:30",
#         "date": "當日",
#         "period": "下午",
#         "totalTime": "13:30-15:30",
#         "mainTime": "13:40-15:30",
#         "equipmentTime": None,
#         "need_equipment": False
#     },#2hr
# }

def parse_time_ranges(time_str):
    """
    將類似 '09:10-11:30 / 13:30-15:30' 的字串
    拆成 [(start1, end1), (start2, end2)] (皆為 string)
    """
    segments = [seg.strip() for seg in time_str.split('/') if seg.strip()]
    result = []
    for seg in segments:
        start_end = seg.split('-')
        if len(start_end) == 2:
            start_str = start_end[0].strip()
            end_str   = start_end[1].strip()
            result.append((start_str, end_str))
    return result

def str_to_time(time_s):
    """
    將 '09:10' 轉成 datetime.time(9, 10)
    """
    # 假設格式一定是 HH:MM
    hh, mm = time_s.split(':')
    return datetime.strptime(f"{hh}:{mm}", "%H:%M").time()
