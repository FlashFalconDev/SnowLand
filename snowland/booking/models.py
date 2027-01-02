from django.db import models, transaction
from django.core.validators import MaxValueValidator
from multiselectfield import MultiSelectField
from django.dispatch import receiver
from allauth.account.signals import user_signed_up
from django.contrib.auth.models import User
from django.utils import timezone
import uuid
from Resorts.models import Resorts
from Coursekit.models import CourseType
from .media_files import PrivateCourseMediaStorage
from snowland.soft_delete import SoftDeleteManager, SoftDeleteModel


class BookingClosure(SoftDeleteModel):
    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE)
    resort = models.ForeignKey('Resorts.Resorts', on_delete=models.CASCADE, null=True, blank=True)
    course_template = models.ForeignKey('Coursekit.CourseTemplate', on_delete=models.CASCADE, null=True, blank=True)
    date_from = models.DateField()
    date_to = models.DateField()
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    reason = models.CharField(max_length=255, blank=True, default='')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(SoftDeleteModel.Meta):
        indexes = [
            models.Index(fields=['client', 'date_from', 'date_to'], name='booking_closure_client_dates'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(resort__isnull=False) | models.Q(course_template__isnull=False),
                name='booking_closure_has_scope',
            ),
            models.CheckConstraint(
                condition=models.Q(date_to__gte=models.F('date_from')),
                name='booking_closure_ordered_dates',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(start_time__isnull=True, end_time__isnull=True)
                    | models.Q(start_time__isnull=False, end_time__isnull=False, end_time__gt=models.F('start_time'))
                ),
                name='booking_closure_ordered_times',
            ),
        ]


class OrderImportBatch(models.Model):
    STATUS_CHOICES = [
        ('previewed', '已預覽'), ('committed', '已處理'), ('partial', '部分成功'), ('failed', '失敗'),
    ]
    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE, related_name='order_import_batches')
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    filename = models.CharField(max_length=255)
    file_sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='previewed')
    summary = models.JSONField(default=dict)
    row_results = models.JSONField(default=list)
    order_results = models.JSONField(default=list)
    commit_results = models.JSONField(default=dict)
    staged_input = models.BinaryField(null=True, editable=False)
    commit_started = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    committed_at = models.DateTimeField(null=True)
    allow_overbook = models.BooleanField(default=False)
    overbook_reason = models.TextField(blank=True, default='')

    class Meta:
        indexes = [models.Index(fields=['client', 'status', 'created_at'], name='sl_import_client_status_date')]


ABILITY_LEVEL_CHOICES = [
    ('no_exp', '等級 0'),
    ('level1', '等級 1'),
    ('level2', '等級 2'),
    ('level3', '等級 3'),
    ('level4', '等級 4'),
    ('level5', '等級 5'),
    ('level6', '等級 6'),
]

EQUIPMENT_CHOICES = [
        ('rentWithoutyourself', '自行租借不須協助'),
        ('ownWithoutAssistance', '自備裝備不須協助'),
        ('assistDuringCourse', '課程時間內協助'),
        ('purchaseAssistanceTime', '加購協助時間'),
    ]
class ReservationGroup(SoftDeleteModel):
    objects = SoftDeleteManager()

    newebpay_override = models.BooleanField(null=True, blank=True)
    newebpay_form_issued = models.BooleanField(default=False)
    newebpay_merchant = models.ForeignKey(
        'NewebpayMerchant', null=True, blank=True, on_delete=models.PROTECT,
    )
    client = models.ForeignKey(
        'Client.Client',
        on_delete=models.CASCADE,
        related_name='reservation_groups',
        verbose_name='所屬客戶',
        null=True,  # 暫時允許為 null 以便進行 migration
        blank=True
    )
    name = models.CharField(max_length=100, verbose_name='預約分組名稱', blank=True, null=True)
    campus = models.ForeignKey(
        'Resorts.Campus',
        on_delete=models.PROTECT,
        related_name='reservation_groups',
        null=True,
        blank=True,
        verbose_name='訂單校區',
    )
    order_number = models.CharField(max_length=40, blank=True, default='', db_index=True, verbose_name='訂單編號')
    is_test = models.BooleanField(default=False, db_default=False, db_index=True, editable=False, verbose_name='測試訂單')
    test_marked_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, editable=False,
        related_name='marked_test_orders', verbose_name='測試標記人',
    )
    test_marked_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name='測試標記時間')
    marketing_source = models.CharField(max_length=60, blank=True, default='', verbose_name='行銷來源')
    marketing_source_detail = models.CharField(max_length=200, blank=True, default='', verbose_name='行銷來源說明')
    marketing_source_override = models.TextField(null=True, blank=True, editable=False, verbose_name='補登客人來源')
    referral_user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='referred_reservation_groups', verbose_name='介紹人'
    )
    line_group_url = models.URLField(max_length=500, blank=True, default='', verbose_name='LINE 群組連結')
    line_group_qr = models.FileField(storage=PrivateCourseMediaStorage(), upload_to='class_group_qr', blank=True, verbose_name='上課群組 QR 碼')
    source_ip = models.GenericIPAddressField(null=True, blank=True, verbose_name='下單 IP')
    source_country = models.CharField(max_length=2, blank=True, default='', verbose_name='下單國家')
    user = models.ForeignKey(User, on_delete=models.CASCADE, blank=True, null=True, verbose_name='使用者')
    booking_contact = models.JSONField(default=dict, blank=True, verbose_name='訂課聯絡資料')
    currency_snapshot = models.JSONField(default=dict, blank=True, editable=False, verbose_name='成立時收款幣別與匯率')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='建立時間')
    original_ordered_at = models.DateTimeField(null=True, blank=True, verbose_name='原始訂購日期')
    # Only checkout sets arrangement_tracked, so older orders can never claim a "first" arrangement.
    arrangement_tracked = models.BooleanField(default=False, db_default=False, editable=False)
    first_arranged_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name='首次安排時間')

    @property
    def effective_ordered_at(self):
        """客人實際下單時間：有補原始訂購日期就用它，否則用建立時間。"""
        return self.original_ordered_at or self.created_at

    def __str__(self):
        return self.name or self.order_number or f"ReservationGroup #{self.pk}"

    def latest_live_payment(self):
        if hasattr(self, 'payments_by_recency'):
            return next(iter(self.payments_by_recency), None)
        return self.payments.live().order_by('-created_at', '-pk').first()

    @transaction.atomic
    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.order_number:
            self.order_number = f"SL-{self.created_at:%Y%m%d}-{self.pk:06d}"
            type(self).objects.filter(pk=self.pk).update(order_number=self.order_number)

    class Meta(SoftDeleteModel.Meta):
        verbose_name = '預約分組'
        verbose_name_plural = '2-0.預約分組'
        indexes = [
            models.Index(fields=['client', 'is_deleted', 'created_at'], name='sl_group_client_live_date'),
        ]


class SharedCourseClass(SoftDeleteModel):
    """One lesson shared by separate customer orders at the same campus and resort."""

    OPENING_CHOICES = [('school', '學校開班'), ('customer', '客人發起')]
    STATUS_CHOICES = [('collecting', '湊班中'), ('ready', '已成班'), ('cancelled', '已取消')]
    client = models.ForeignKey('Client.Client', on_delete=models.PROTECT, related_name='shared_course_classes')
    campus = models.ForeignKey('Resorts.Campus', on_delete=models.PROTECT, related_name='shared_course_classes')
    resort = models.ForeignKey('Resorts.Resorts', on_delete=models.PROTECT, related_name='shared_course_classes')
    template = models.ForeignKey('Coursekit.CourseTemplate', on_delete=models.PROTECT, related_name='shared_course_classes')
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    ability_level = models.CharField(max_length=20, choices=ABILITY_LEVEL_CHOICES)
    language = models.CharField(max_length=10, choices=[('zh', '中文'), ('en', '英文'), ('yue', '粵語')], default='zh')
    opening_mode = models.CharField(max_length=10, choices=OPENING_CHOICES, default='customer')
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='collecting')
    minimum_students = models.PositiveSmallIntegerField(default=3)
    max_capacity = models.PositiveSmallIntegerField(default=6)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def registered_students(self):
        return self.reservations.live().exclude(status__in=['cancelled', 'deleted']).aggregate(
            total=models.Sum('number_of_people'),
        )['total'] or 0

    def refresh_readiness(self):
        if self.status == 'cancelled':
            return self.status
        next_status = 'ready' if self.registered_students >= self.minimum_students else 'collecting'
        if self.status != next_status:
            self.status = next_status
            self.save(update_fields=['status'])
        return self.status

    class Meta(SoftDeleteModel.Meta):
        constraints = [models.UniqueConstraint(
            fields=['client', 'campus', 'resort', 'template', 'date', 'start_time', 'end_time', 'ability_level', 'language'],
            name='unique_shared_course_class_slot',
        )]
        indexes = [
            models.Index(fields=['client', 'is_deleted', 'campus', 'date'], name='sl_class_client_live_date'),
        ]


class Reservation(SoftDeleteModel):
    objects = SoftDeleteManager()
    soft_delete_parents = ('group', 'shared_course_class',)

    group = models.ForeignKey(
        'ReservationGroup',
        on_delete=models.CASCADE,
        related_name='reservations',
        verbose_name='所屬分組'
    )

    # is_preferred_coach = True 代表使用者要「指定」教練
    is_preferred_coach = models.BooleanField(default=False)
    scheduling_locked = models.BooleanField(default=False, db_default=False, editable=False)
    # 自家教練額滿、只靠支援教練才成立的訂單：客服指派教練前不開放付款（狀態仍是 created／manual_assignment_needed）。
    requires_support_confirmation = models.BooleanField(
        default=False, db_default=False, verbose_name='需客服以支援教練確認',
    )
    assignment_unpublished_until = models.DateTimeField(null=True, blank=True, editable=False)
    preferred_coach = models.ForeignKey(
        'Coach.Coach',  # <--- 改成字串
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )

    # 記錄拒絕過的教練，避免重複分配
    rejected_coaches = models.ManyToManyField(
        'Coach.Coach',  # <--- 改成字串
        blank=True,
        related_name='rejected_reservations',
        verbose_name='拒絕過的教練'
    )

    # 在 Reservation 新增『是否租借裝備』
    need_equipment = models.BooleanField(default=False)

    equipment = models.CharField(
        max_length=100,
        choices=EQUIPMENT_CHOICES,
        blank=True,
        null=True,
        verbose_name='租借裝備'
    )
    
    # 新增『語言』只能選一個
    SINGLE_LANGUAGE_CHOICES = [
        ('zh', '中文'),
        ('en', '英文'),
        ('yue', '粵語'),
    ]
    equipment_assistance_time_slot = models.ForeignKey(
        'Resorts.EquipmentAssistanceTimeSlot',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reservations',
        verbose_name='Equipment assistance time slot'
    )
    equipment_assistance_time_label = models.CharField(
        max_length=120,
        blank=True,
        default='',
        verbose_name='Equipment assistance time label'
    )

    def get_equipment_assistance_time_display(self):
        if self.equipment_assistance_time_label:
            return self.equipment_assistance_time_label
        if self.equipment_assistance_time_slot:
            return self.equipment_assistance_time_slot.display_label()
        return ''

    language = models.CharField(
        max_length=10,
        choices=SINGLE_LANGUAGE_CHOICES,
        default='zh'
    )

    def get_language_display(self):
        # 使用 SINGLE_LANGUAGE_CHOICES 生成字典
        language_map = dict(self.SINGLE_LANGUAGE_CHOICES)
        return language_map.get(self.language, '未知语言')

    # 刪除舊的 resort_str 欄位
    # 將新的外鍵欄位命名為 'resort' 並設為不可為空
    resort = models.ForeignKey(
        Resorts,
        on_delete=models.SET_NULL,
        null=True, # 保持 null=True，因為 on_delete 是 SET_NULL
        blank=True,
        verbose_name='雪場'
    )
    # 帳算在哪個雪場：完課後更正實際授課雪場時，首次更正寫入原雪場；營收依雪場統計時
    # 以它為準，空值退回 resort（未更正過的訂單行為不變）。
    billing_resort = models.ForeignKey(
        Resorts, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        verbose_name='帳算雪場',
    )

    # 首次更正後為 True：此時帳算雪場以 billing_resort 為準（空值＝原單沒填雪場，不歸任何雪場）。
    billing_resort_fixed = models.BooleanField(default=False, db_default=False, verbose_name='帳算雪場已固定')

    @property
    def billing_resort_key(self):
        return self.billing_resort_id if self.billing_resort_fixed else self.resort_id

    def get_resort_display(self):
        # 現在只需要簡單地返回關聯名稱
        if self.resort:
            return self.resort.display_name
        return "未知雪場"
    
    course_type = models.ForeignKey(
        CourseType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name='課程類型'
    )
    course_template = models.ForeignKey(
        'Coursekit.CourseTemplate',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reservations',
        verbose_name='課程模板'
    )
    def get_course_type_display(self):
        try:
            if self.course_type:
                return self.course_type.name
        except Exception:
            # 如果課程類型不存在或無法訪問，返回預設值
            pass
        return "未知課程"
    
    max_ability_level = models.CharField(
        max_length=20,
        choices=ABILITY_LEVEL_CHOICES,
        blank=True,
        null=True,
        verbose_name='最高滑雪能力'
    )
    shared_course_class = models.ForeignKey(
        SharedCourseClass, on_delete=models.PROTECT, null=True, blank=True,
        related_name='reservations', verbose_name='跨訂單團體班',
    )
    ability_level_counts = models.JSONField(default=dict, blank=True, verbose_name='各等級學員人數')

    # 新增預約狀態選擇
    STATUS_CHOICES = [
        ('created', '創建預約'),                 # Was 0
        ('cancelled', '已取消'),                 # Was 1
        ('deleted', '已刪除'),                   # Was 2
        ('auto_assignment_failed', '無法自動排定教練'),  # Was 9
        ('manual_assignment_needed', '需人工排定教練'),# Was 10
        ('auto_assigned', '已自動排定教練'),          # Was 20
        ('manually_assigned', '人工手動排定教練'),     # Was 21
        ('pending_coach_confirmation', '等待教練確認'),# Was 22
        ('form_filled', '已填表單'),                 # Was 30
        ('completed', '已完成'),                   # Was 99
    ]
    status = models.CharField(
        max_length=30,
        choices=STATUS_CHOICES,
        default='created',
        verbose_name='預約狀態'
    )
    def get_status_display(self):
        # 使用 STATUS_CHOICES 生成字典
        status_map = dict(self.STATUS_CHOICES)
        return status_map.get(self.status, '未知狀態')


    mdt_add = models.DateTimeField(auto_now_add=True, null=True)

    # 新增人數
    number_of_people = models.IntegerField(default=0, verbose_name='人數')
    
    equipment_rental_fee = models.PositiveIntegerField(default=0, verbose_name='租借裝備費用')
    language_fee = models.PositiveIntegerField(default=0, verbose_name='語言指定費用')
    coach_fee = models.PositiveIntegerField(default=0, verbose_name='教練指定費用')
    course_fee = models.PositiveIntegerField(default=0, verbose_name='課程費用')
    addon_fee = models.PositiveIntegerField(null=True, blank=True, verbose_name='隨單加購費用')
    discount_amount = models.PositiveIntegerField(default=0, verbose_name='折扣金額')
    discount_code = models.CharField(max_length=255, blank=True, default='', verbose_name='折扣碼')
    discount_name = models.CharField(max_length=255, blank=True, default='', verbose_name='折扣名稱')
    total_fee = models.PositiveIntegerField(default=0, verbose_name='總和費用')
    payment_amount = models.PositiveIntegerField(default=0, verbose_name='付款費用')

    def save(self, *args, recalculate_fees=True, **kwargs):
        if recalculate_fees:
            self.total_fee = (
                self.equipment_rental_fee +
                self.language_fee +
                self.coach_fee +
                self.course_fee +
                (self.addon_fee or 0)
            )
            self.payment_amount = max(self.total_fee - int(self.discount_amount or 0), 0)
        super().save(*args, **kwargs)

    def __str__(self):
        user_name = f"{self.group.user}" if self.group.user else "未知使用者"
        coach_name = self.preferred_coach.name if self.preferred_coach else "無"
        if self.is_preferred_coach and self.preferred_coach:
            coach_info = f"指定教練: {coach_name}"
        else:
            coach_info = f"未指定教練: {coach_name}"
        return f"{self.pk} - 課程預約: {user_name} - {coach_info}"

    class Meta(SoftDeleteModel.Meta):
        verbose_name = '預約'
        verbose_name_plural = '2-1.預約列表'
        indexes = [
            models.Index(fields=['group', 'is_deleted', 'status'], name='sl_res_group_live_status'),
        ]

class Booking(SoftDeleteModel):
    objects = SoftDeleteManager()
    soft_delete_parents = (
        'reservation',
        'reservation__group',
        'reservation__shared_course_class',
    )

    fee_snapshot = models.JSONField(null=True, blank=True, verbose_name='堂次計價紀錄')
    one_time_charge_allocations = models.JSONField(null=True, blank=True, editable=False)
    course_template = models.ForeignKey(
        'Coursekit.CourseTemplate',on_delete=models.SET_NULL,null=True,blank=True,
        related_name='booking_sessions',verbose_name='每堂課程模板',
    )
    reservation = models.ForeignKey(
        Reservation,
        on_delete=models.CASCADE,
        related_name="bookings"
    )
    # 課程名稱或類型
    course_type = models.CharField(max_length=50, default='')
    course_name = models.CharField(max_length=50, default='')
    teaching_content = models.TextField(null=True, blank=True, editable=False)
    undivided_group = models.JSONField(null=True, blank=True, editable=False)
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()

    # （原本在 Booking 的 need_equipment 已被移除，轉移到 Reservation）

    is_scheduled = models.BooleanField(default=False)

    def __str__(self):
        user_name = self.reservation.group.user if self.reservation.group.user else "未知使用者"
        coach_name = self.reservation.preferred_coach.name if self.reservation.preferred_coach else "無"
        coach_info = f"指定教練: {coach_name}" if self.reservation.is_preferred_coach else f"未指定教練: {coach_name}"
        return f"{self.date} {self.course_name} 預約者: {user_name} {coach_info}"

    class Meta(SoftDeleteModel.Meta):
        verbose_name = '預約課程'
        verbose_name_plural = '2-2.預約課程'
        indexes = [
            models.Index(fields=['reservation', 'is_deleted', 'date'], name='sl_booking_res_live_date'),
            models.Index(fields=['date', 'is_deleted'], name='sl_booking_date_live'),
        ]

class LearnerProfile(models.Model):
    """A household-managed learner identity within one school."""

    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE)
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='learner_profiles')
    name = models.CharField(max_length=120)


class ActiveMemberDetailManager(SoftDeleteManager):
    def get_queryset(self):
        return super().get_queryset().filter(is_active=True, lesson_source__isnull=True)


class MemberDetail(SoftDeleteModel):
    soft_delete_parents = (
        'reservation',
        'reservation__group',
        'reservation__shared_course_class',
    )

    objects = ActiveMemberDetailManager()
    is_active = models.BooleanField(default=True,db_index=True,verbose_name='目前參課學員')
    archived_at = models.DateTimeField(null=True,blank=True,verbose_name='退出課程留底時間')
    evaluation_display_name = models.CharField(max_length=60, null=True, blank=True, editable=False)
    """
    用來儲存單一位學員的資訊，如年齡、單板程度、雙板程度。
    透過 ForeignKey 連到 Reservation (或 User)，看你需求。
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, blank=True, null=True)
    learner = models.ForeignKey(LearnerProfile, on_delete=models.SET_NULL, null=True, blank=True, related_name='course_places')
    # Added lessons in reconciled reservations have independent document records.
    # Only the original logical places count towards the reservation's roster.
    lesson_source = models.ForeignKey(
        'LessonMemberOrigin', on_delete=models.PROTECT, null=True, blank=True, editable=False,
        related_name='additional_lesson_members',
    )
    # 與哪個 Reservation 關聯？（若整筆預約有多個學員，就一對多）
    reservation = models.ForeignKey(
        "Reservation",  # 你的 Reservation 模型所在app的命名空間
        on_delete=models.CASCADE,
        related_name="members"
    )
    
    # 新增填寫人選擇
    FILLED_BY_CHOICES = [
        ('coach', '教練'),
        ('user', '使用者'),
    ]
    filled_by = models.CharField(
        max_length=10,
        choices=FILLED_BY_CHOICES,
        default='user',
        verbose_name='填寫人'
    )
    # 年齡 - 單選 (radio)
    # 可以事先定義一組 CHOICES
    AGE_CHOICES = [
        ("4-6y", "幼兒4-6y"),
        ("7-12y", "兒童7-12y"),
        ("13-18y", "青少年13-18y"),
        ("19-24y", "成人19-24y"),
        ("25-35y", "成人25-35y"),
        ("36-45y", "成人36-45y"),
        ("46-55y", "成人46-55y"),
        ("56y以上", "56y以上"),
    ]
    age_range = models.CharField(
        max_length=10,
        choices=AGE_CHOICES,
        default="19-24y",
        verbose_name="年齡區間"
    )

    # 單板 (Snowboard) 程度 - 多選 (checkbox)
    # 你可把「無經驗、室內滑雪機橫滑...」等統整成 CHOICES
    SNOWBOARD_CHOICES = [
        ("無經驗", "無經驗"),
        ("室內滑雪機橫滑", "室內滑雪機橫滑"),
        ("室內滑雪機Healside落葉飄", "室內滑雪機Healside落葉飄"),
        ("室內滑雪機C turn", "室內滑雪機C turn"),
        ("室內滑雪機S turn", "室內滑雪機S turn"),
        ("室內滑雪機Toeside落葉飄", "室內滑雪機Toeside落葉飄"),
        ("小叮噹橫滑", "小叮噹橫滑"),
        ("小叮噹Healside落葉飄", "小叮噹Healside落葉飄"),
        ("小叮噹Toeside落葉飄", "小叮噹Toeside落葉飄"),
        ("小叮噹 C turn", "小叮噹 C turn"),
        ("小叮噹S turn", "小叮噹S turn"),
        ("雪場橫滑", "雪場橫滑"),
        ("雪場Healside落葉飄", "雪場Healside落葉飄"),
        ("雪場Toeside落葉飄", "雪場Toeside落葉飄"),
        ("雪場C turn", "雪場C turn"),
        ("雪場S turn", "雪場S turn"),
        ("雪場綠線順滑", "雪場綠線順滑"),
        ("雪場藍(紅)線順滑", "雪場藍(紅)線順滑"),
        ("雪場黑線順滑", "雪場黑線順滑"),
        ("雪場樹林", "雪場樹林"),
        ("雪場界外", "雪場界外"),
    ]

    snowboard_skills = MultiSelectField(
        choices=SNOWBOARD_CHOICES,
        blank=True,
        null=True,
        verbose_name="單板程度"
    )

    # 雙板 (Ski) 程度 - 多選 (checkbox)
    SKI_CHOICES = [
        ("無經驗", "無經驗"),
        ("室內滑雪機全制動煞車", "室內滑雪機全制動煞車"),
        ("室內滑雪機全制動轉彎", "室內滑雪機全制動轉彎"),
        ("室內滑雪機半制動轉彎", "室內滑雪機半制動轉彎"),
        ("室內滑雪機並腿轉彎", "室內滑雪機並腿轉彎"),
        ("小叮噹全制動煞車", "小叮噹全制動煞車"),
        ("小叮噹全制動轉彎", "小叮噹全制動轉彎"),
        ("小叮噹半制動轉彎", "小叮噹半制動轉彎"),
        ("小叮噹並腿轉彎", "小叮噹並腿轉彎"),
        ("雪場全制動煞車", "雪場全制動煞車"),
        ("雪場全制動轉彎", "雪場全制動轉彎"),
        ("雪場半制動轉彎", "雪場半制動轉彎"),
        ("雪場並腿轉彎", "雪場並腿轉彎"),
        ("雪場綠線順滑", "雪場綠線順滑"),
        ("雪場藍(紅)線順滑", "雪場藍(紅)線順滑"),
        ("雪場黑線順滑", "雪場黑線順滑"),
        ("雪場樹林", "雪場樹林"),
        ("雪場界外", "雪場界外"),
    ]

    ski_skills = MultiSelectField(
        choices=SKI_CHOICES,
        blank=True,
        null=True,
        verbose_name="雙板程度"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    guardian = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='guarded_member_details', verbose_name='家長帳號'
    )
    insurance_data = models.JSONField(default=dict, blank=True, verbose_name='保險資料')
    INSURANCE_PROCESSING_CHOICES = [
        ('pending', '尚未投保'), ('checking', '對資料中'), ('processing', '處理中'),
        ('insured', '已投保完成'), ('ineligible', '不符投保資格'),
    ]
    insurance_processing_status = models.CharField(max_length=12, default='pending', choices=INSURANCE_PROCESSING_CHOICES, verbose_name='投保作業狀態')
    insurance_premium_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name='投保金額')
    insurance_premium_ledger_key = models.UUIDField(null=True, blank=True, editable=False)
    insurance_premium_currency = models.CharField(max_length=3, blank=True, default='', verbose_name='投保金額幣別')
    insurance_processing_updated_at = models.DateTimeField(null=True, blank=True, verbose_name='投保作業更新時間')
    insurance_processing_updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='updated_insurance_reports', verbose_name='投保作業更新人')
    waiver_signature = models.CharField(max_length=120, blank=True, default='', verbose_name='聲明書簽署姓名')
    waiver_document_version = models.CharField(max_length=80, blank=True, default='', verbose_name='聲明書版本')
    pre_course_answers = models.JSONField(default=dict, blank=True)
    waiver_document_snapshot = models.TextField(blank=True, default='', verbose_name='簽署時聲明書內容')
    media_consent = models.CharField(
        max_length=10,
        choices=[('agree', '同意公開宣傳'), ('decline', '不同意公開宣傳')],
        blank=True,
        default='',
        verbose_name='宣傳影像授權',
    )
    insurance_completed_at = models.DateTimeField(null=True, blank=True, verbose_name='保險資料完成時間')
    waiver_completed_at = models.DateTimeField(null=True, blank=True, verbose_name='聲明書完成時間')
    waiver_resign_required = models.BooleanField(default=False, verbose_name='課程變更須重新簽署')

    @property
    def display_name(self):
        insurance = self.insurance_data if isinstance(self.insurance_data, dict) else {}
        name = str(insurance.get('full_name') or '').strip()
        if name:
            return name
        if self.learner_id and self.learner.owner_id == (self.guardian_id or self.user_id):
            return self.learner.name
        if self.user:
            return self.user.get_full_name() or self.user.username
        return f'學員 #{self.pk}'

    def __str__(self):
        coach_name = self.reservation.preferred_coach.name if self.reservation.preferred_coach else "無"
        coach_info = f"指定教練: {coach_name}" if self.reservation.is_preferred_coach else f"未指定教練: {coach_name}"
        user_name = f"{self.user.last_name}{self.user.first_name}" if self.user else "未知使用者"
        return f"課程預約者: {user_name}, {coach_info},[學員]年齡: {self.age_range}, 單板程度: {self.snowboard_skills}, 雙板程度: {self.ski_skills}"

    class Meta(SoftDeleteModel.Meta):
        verbose_name = '學員程度表單'
        verbose_name_plural = '2-3.學員程度表單'
        indexes = [
            models.Index(fields=['reservation', 'is_deleted', 'is_active'], name='sl_member_res_live_active'),
        ]

class InsuranceIdentityCorrection(models.Model):
    """Audit evidence with masked values, separate from waiver and course history."""

    member = models.ForeignKey(MemberDetail, on_delete=models.CASCADE, related_name='insurance_identity_corrections')
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField(max_length=500)
    changes = models.JSONField()


class InsuranceExtraDay(models.Model):
    """A day without a class that an insurance officer also insures. Removed rows stay as history."""

    # No database constraints: a rollback to the previous release can still delete orders and users.
    group = models.ForeignKey(ReservationGroup, on_delete=models.CASCADE, db_constraint=False,
                              related_name='insurance_extra_days')
    date = models.DateField()
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                   db_constraint=False, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    removed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                   db_constraint=False, related_name='+')
    removed_at = models.DateTimeField(null=True, blank=True)


class MemberCourseDocumentRevision(SoftDeleteModel):
    objects = SoftDeleteManager()
    soft_delete_parents = (
        'member',
        'member__reservation',
        'member__reservation__group',
        'member__reservation__shared_course_class',
        'revision',
        'revision__group',
    )

    """Private course-change evidence; never included in public order snapshots."""
    member = models.ForeignKey(MemberDetail, on_delete=models.CASCADE, related_name='course_document_revisions')
    revision = models.ForeignKey('OrderRevision', on_delete=models.CASCADE, related_name='member_document_revisions')
    snapshot = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(SoftDeleteModel.Meta):
        indexes = [
            models.Index(fields=['member', 'is_deleted'], name='sl_document_member_live'),
        ]


class MemberWaiverSignature(models.Model):
    """Evidence for a handwritten signature on a specific waiver and course version."""

    member = models.ForeignKey(MemberDetail, on_delete=models.CASCADE, related_name='online_waiver_signatures')
    signer = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    signer_name = models.CharField(max_length=120)
    signer_role = models.CharField(max_length=10)
    signed_at = models.DateTimeField()
    document_version = models.CharField(max_length=80)
    document_snapshot = models.TextField()
    form_snapshot = models.JSONField(default=dict, blank=True)
    course_revision = models.PositiveBigIntegerField(default=0)
    media_consent = models.CharField(max_length=10)
    strokes = models.JSONField()


class ParticipantInvitation(SoftDeleteModel):
    soft_delete_parents = (
        'member',
        'member__reservation',
        'member__reservation__group',
        'member__reservation__shared_course_class',
    )

    member = models.OneToOneField(MemberDetail, on_delete=models.CASCADE, related_name='invitation')
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    expires_at = models.DateTimeField()
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='participant_invitations_created')
    accepted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='participant_invitations_accepted')
    accepted_at = models.DateTimeField(null=True, blank=True)
    binding_role = models.CharField(max_length=10, blank=True, default='', choices=[('self', '學員本人'), ('guardian', '家長／監護人')])

    class Meta(SoftDeleteModel.Meta):
        indexes = [
            models.Index(fields=['member', 'is_deleted'], name='sl_invite_member_live'),
        ]


class Payment(SoftDeleteModel):
    objects = SoftDeleteManager()
    soft_delete_parents = ('reservation_group',)

    STATUS_CHOICES = [
        ('unpaid', '未付款'),
        ('pending', '待確認付款'),
        ('paid', '已付款'),
        ('expired', '付款時間已過期'),
        ('refunded', '已退款'),
    ]
    PAYMENT_METHOD_CHOICES = [
        ('newebpay', '藍新支付'),
        ('TT', '匯款'),
        ('credit_card', '信用卡'),
        ('apple_pay', 'Apple Pay'),
        ('google_pay', 'Google Pay'),
    ]
    reservation_group = models.ForeignKey(
        ReservationGroup,
        on_delete=models.CASCADE,
        related_name='payments',
        verbose_name='關聯預約分組'
    )
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='payments',
        verbose_name='付款用戶'
    )
    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default='unpaid',
        verbose_name='付款狀態'
    )
    payment_method = models.CharField(
        max_length=20,
        choices=PAYMENT_METHOD_CHOICES,
        default='TT',
        verbose_name='付款方式'
    )
    bank_account = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        verbose_name='匯款帳號'
    )
    payment_account = models.ForeignKey(
        'Resorts.PaymentAccount', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='payments', verbose_name='收款帳戶'
    )
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name='付款保留到期時間')
    bank_posted_date = models.DateField(null=True, blank=True, verbose_name='入帳日期')
    DataJSON = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='建立時間')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='更新時間')

    def save(self, *args, **kwargs):
        from django.db import router
        from booking.payment_confirmation_fields import recipient_identity, withdraw_if_changed

        update_fields = kwargs.get('update_fields')
        if update_fields is not None and not {'DataJSON', 'is_deleted', 'reservation_group', 'reservation_group_id'}.intersection(update_fields):
            return super().save(*args, **kwargs)
        using = kwargs.get('using') or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            previous_group_id = (
                type(self).all_objects.using(using).filter(pk=self.pk)
                .values_list('reservation_group_id', flat=True).first()
                if self.pk else None
            )
            groups = list(ReservationGroup.all_objects.using(using).select_for_update().filter(
                pk__in={self.reservation_group_id, previous_group_id},
            ).order_by('pk'))
            before = {group.pk: recipient_identity(group) for group in groups}
            result = super().save(*args, **kwargs)
            for group in groups:
                if recipient_identity(group) != before[group.pk]:
                    withdraw_if_changed(group=group.pk)
            return result

    def __str__(self):
        return f"付款單#{self.pk} - 預約{self.reservation_group} - 狀態: {self.get_status_display()}"

    class Meta(SoftDeleteModel.Meta):
        verbose_name = '付款紀錄'
        verbose_name_plural = '2-4.付款紀錄'
        indexes = [
            models.Index(fields=['reservation_group', 'is_deleted', 'status'], name='sl_payment_group_live_status'),
            models.Index(fields=['is_deleted', 'status', 'expires_at'], name='sl_payment_live_expiry'),
        ]



class NewebpayReceipt(models.Model):
    """An authenticated NewebPay receipt, independent of the order's payment status."""

    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE)
    environment = models.CharField(max_length=10)
    merchant_id = models.CharField(max_length=64)
    trade_no = models.CharField(max_length=64)
    merchant_order_no = models.CharField(max_length=20)
    reservation_group = models.ForeignKey(
        ReservationGroup, null=True, on_delete=models.SET_NULL, related_name='newebpay_receipts',
    )
    amount_twd = models.PositiveBigIntegerField()
    gateway_paid_at = models.CharField(max_length=40, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)
    applied_payment = models.OneToOneField(
        Payment, null=True, on_delete=models.SET_NULL, related_name='newebpay_receipt',
    )
    prior_transfer_report = models.JSONField(null=True)
    reconciliation_reason = models.CharField(max_length=80, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['client', 'environment', 'merchant_id', 'trade_no'],
                name='booking_unique_newebpay_trade',
            ),
        ]


def referral_code_default():
    return uuid.uuid4().hex[:10].upper()


class MemberProfile(models.Model):
    LEVEL_CHOICES = [('new', '新會員'), ('alumni', '舊生'), ('silver', '銀級'), ('gold', '金級')]
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='snowland_member_profile')
    referral_code = models.CharField(max_length=20, unique=True, default=referral_code_default, verbose_name='專屬推薦碼')
    points = models.PositiveIntegerField(default=0, verbose_name='點數')
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES, default='new', verbose_name='會員等級')
    alumni_verified = models.BooleanField(default=False, verbose_name='舊生已審核')
    previous_points = models.PositiveIntegerField(default=0, verbose_name='手動補登點數')
    line_user_id = models.CharField(max_length=100, blank=True, default='', verbose_name='LINE 帳號')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.user} - {self.referral_code}'


class MemberLoyaltyAccount(models.Model):
    """A school's reviewed membership state, never shared between tenants."""
    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    points = models.PositiveBigIntegerField(default=0)
    reward_balance = models.BigIntegerField(default=0)
    opening_points = models.BigIntegerField(null=True, editable=False)
    opening_rewards = models.BigIntegerField(null=True, editable=False)
    previous_points = models.PositiveIntegerField(default=0)
    level = models.CharField(max_length=20, choices=MemberProfile.LEVEL_CHOICES, default='new')
    alumni_verified = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['client', 'user'], name='unique_member_loyalty_client_user')]


class MemberLoyaltyReview(models.Model):
    account = models.ForeignKey(MemberLoyaltyAccount, on_delete=models.CASCADE, related_name='reviews')
    reviewed_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    reason = models.CharField(max_length=1000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']


class MemberLoyaltyPolicy(models.Model):
    client = models.OneToOneField('Client.Client', on_delete=models.CASCADE)
    revision = models.PositiveIntegerField(default=0)
    rules = models.JSONField(default=dict)


class OrderLoyalty(SoftDeleteModel):
    soft_delete_parents = ('group',)

    group = models.OneToOneField(ReservationGroup, on_delete=models.PROTECT, related_name='loyalty')
    account = models.ForeignKey(MemberLoyaltyAccount, on_delete=models.PROTECT, related_name='orders')
    policy_revision = models.PositiveIntegerField()
    rules = models.JSONField()
    paid_base = models.PositiveIntegerField(null=True)
    points_earned = models.PositiveBigIntegerField(default=0)
    rewards_earned = models.PositiveBigIntegerField(default=0)
    rewards_spent = models.PositiveBigIntegerField(default=0)
    rewards_restored = models.PositiveBigIntegerField(default=0)
    discount_floor = models.PositiveIntegerField(default=0)
    referrer = models.ForeignKey(MemberLoyaltyAccount, null=True, on_delete=models.PROTECT, related_name='referred_orders')
    referral_earned = models.PositiveIntegerField(default=0)

    class Meta(SoftDeleteModel.Meta):
        indexes = [
            models.Index(fields=['account', 'is_deleted'], name='sl_order_loyalty_account_live'),
        ]


class MemberLoyaltyEntry(SoftDeleteModel):
    soft_delete_parents = ('order', 'order__group',)

    account = models.ForeignKey(MemberLoyaltyAccount, on_delete=models.PROTECT, related_name='entries')
    order = models.ForeignKey(OrderLoyalty, on_delete=models.PROTECT, related_name='entries')
    kind = models.CharField(max_length=24)
    points_delta = models.BigIntegerField(default=0)
    rewards_delta = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(SoftDeleteModel.Meta):
        indexes = [
            models.Index(fields=['account', 'is_deleted', 'created_at'], name='sl_loyalty_account_live_date'),
        ]


class OrderDiscountUsage(models.Model):
    reservation = models.ForeignKey(Reservation, on_delete=models.CASCADE, related_name='discount_usages')
    # Keep the checkout's rule identity even if the catalog rule is removed.
    rule_id = models.PositiveBigIntegerField()
    checkout_key = models.UUIDField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['reservation', 'rule_id'], name='unique_reservation_discount_use'),
        ]
        indexes = [models.Index(fields=['rule_id', 'checkout_key'], name='discount_use_checkout_idx')]


class TenantOrderArchiveBatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client = models.ForeignKey('Client.Client', on_delete=models.PROTECT)
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    deleted_at = models.DateTimeField()
    plan_digest = models.CharField(max_length=64)
    targets = models.JSONField()
    restored_at = models.DateTimeField(null=True)
    restored_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')


class OrderRevision(SoftDeleteModel):
    soft_delete_parents = ('group',)

    CHANGE_CHOICES = [
        ('create', '建立'), ('modify', '修改'), ('add', '追加'), ('reduce', '追減'), ('cancel', '取消'),
        ('mark_test', '標記測試訂單'), ('unmark_test', '取消測試標記'),
    ]
    group = models.ForeignKey(ReservationGroup, on_delete=models.CASCADE, related_name='revisions', verbose_name='訂單')
    version = models.PositiveIntegerField(verbose_name='版本')
    change_type = models.CharField(max_length=20, choices=CHANGE_CHOICES, default='modify')
    snapshot = models.JSONField(default=dict, verbose_name='當時訂單內容')
    difference_amount = models.IntegerField(default=0, verbose_name='與上一版差額')
    reason = models.TextField(blank=True, default='', verbose_name='修改原因')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='order_revisions')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(SoftDeleteModel.Meta):
        ordering = ['group', '-version']
        unique_together = ('group', 'version')
        indexes = [
            models.Index(fields=['group', 'is_deleted', 'version'], name='sl_revision_group_live_ver'),
        ]


class LessonMemberOrigin(models.Model):
    """A versioned link from a logical course place to its original lesson evidence.

    Booking IDs survive a reservation transfer. Historical links are retained when
    the same booking is transferred again. No personal form data is copied here.
    """

    revision = models.ForeignKey(OrderRevision, on_delete=models.PROTECT, related_name='lesson_member_origins')
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name='member_origins')
    logical_member = models.ForeignKey(MemberDetail, on_delete=models.PROTECT, related_name='logical_lesson_origins')
    original_member = models.ForeignKey(MemberDetail, on_delete=models.PROTECT, related_name='original_lesson_origins')
    original_reservation = models.ForeignKey(Reservation, on_delete=models.PROTECT, related_name='original_lesson_members')
    evidence_kind = models.CharField(max_length=32)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['revision', 'booking', 'logical_member'], name='sl_origin_revision_lesson_seat'),
            models.UniqueConstraint(fields=['revision', 'booking', 'original_member'], name='sl_origin_revision_lesson_original'),
        ]
        indexes = [models.Index(fields=['booking', 'revision'], name='sl_origin_lesson_revision')]


class OrderAmendment(SoftDeleteModel):
    soft_delete_parents = ('group', 'revision', 'revision__group',)
    NEGOTIATED_RESORT_DIFFERENCE = 'resort_negotiated_difference'

    STATUS_CHOICES=[('included_in_order','併入原訂單付款'),('no_difference','無待收退差額'),('topup_due','待補款'),
        ('topup_reported','補款待核對'),('refund_account_due','待填退款帳戶'),('refund_due','待退款'),('settled','已結清'),('superseded','已由新版取代'),('cancelled','已併入取消結算')]
    group=models.ForeignKey(ReservationGroup,on_delete=models.CASCADE,related_name='amendments')
    revision=models.OneToOneField(OrderRevision,on_delete=models.CASCADE,related_name='amendment')
    request_key=models.UUIDField(unique=True)
    request_fingerprint=models.CharField(max_length=64)
    reason=models.TextField()
    previous_total=models.PositiveIntegerField()
    new_total=models.PositiveIntegerField()
    difference_amount=models.IntegerField()
    balance_amount=models.IntegerField(default=0)
    currency_snapshot=models.JSONField(default=dict,blank=True,editable=False,verbose_name='修改時原幣金額與待收退差額')
    status=models.CharField(max_length=24,choices=STATUS_CHOICES,default='no_difference')
    before_snapshot=models.JSONField(default=dict)
    participant_changes=models.JSONField(default=dict)
    bank_snapshot=models.JSONField(default=dict)
    refund_bank=models.JSONField(default=dict)
    topup_reference=models.CharField(max_length=100,blank=True,default='')
    created_by=models.ForeignKey(User,on_delete=models.SET_NULL,null=True,related_name='order_amendments_created')
    created_at=models.DateTimeField(default=timezone.now)
    updated_at=models.DateTimeField(default=timezone.now)
    settled_at=models.DateTimeField(null=True,blank=True)
    settled_by=models.ForeignKey(User,on_delete=models.SET_NULL,null=True,blank=True,related_name='order_amendments_settled')

    @staticmethod
    def has_fee_backfill(group):
        """The order has a supplemented original designation fee on record (#242)."""
        return group.amendments.filter(before_snapshot__has_key='original_coach_fee_backfills').exists()

    @property
    def requires_confirmed_receipt(self):
        """These adjustments refund only up to a receipt the system can confirm."""
        from .lesson_coach_fees import order_has_lesson_fee_history

        return (self.is_resort_negotiated or self.has_fee_backfill(self.group)
                or self.before_snapshot.get('lesson_coach_fee_adjustment') is True
                or order_has_lesson_fee_history(self.group))

    @property
    def is_resort_negotiated(self):
        details = self.revision.snapshot.get('adjustment_details') or {}
        return details.get('kind') == self.NEGOTIATED_RESORT_DIFFERENCE

    class Meta(SoftDeleteModel.Meta):
        ordering=['-created_at','-id']
        verbose_name='訂單修改與差額'
        verbose_name_plural='訂單修改與差額'
        indexes = [
            models.Index(fields=['group', 'is_deleted', 'status'], name='sl_amend_group_live_status'),
        ]


class OrderAmendmentEvent(SoftDeleteModel):
    soft_delete_parents = (
        'amendment',
        'amendment__group',
        'amendment__revision',
        'amendment__revision__group',
    )

    amendment=models.ForeignKey(OrderAmendment,on_delete=models.CASCADE,related_name='events')
    request_key=models.UUIDField(unique=True)
    request_fingerprint=models.CharField(max_length=64)
    action=models.CharField(max_length=24)
    previous_status=models.CharField(max_length=24)
    status=models.CharField(max_length=24)
    payload=models.JSONField(default=dict)
    actor=models.ForeignKey(User,on_delete=models.SET_NULL,null=True,related_name='order_amendment_events')
    created_at=models.DateTimeField(default=timezone.now)

    class Meta(SoftDeleteModel.Meta):
        ordering=['created_at','id']
        verbose_name='訂單差額處理紀錄'
        indexes = [
            models.Index(fields=['amendment', 'is_deleted'], name='sl_event_amend_live'),
        ]


class CancellationRequest(SoftDeleteModel):
    soft_delete_parents = ('group',)

    STATUS_CHOICES = [('requested', '待處理'), ('approved', '已核准'), ('rejected', '已拒絕'), ('refunded', '已退款')]
    CALCULATION_CHOICES = [('auto', '依訂單日期'), ('rule', '指定退費方案'), ('manual', '特殊金額')]
    REASON_CHOICES = [('schedule', '行程變更'), ('health', '健康因素'), ('weather', '天候因素'), ('duplicate', '重複訂單'), ('other', '其他')]
    group = models.ForeignKey(ReservationGroup, on_delete=models.PROTECT, related_name='cancellation_requests')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='requested')
    reason = models.CharField(max_length=30, choices=REASON_CHOICES)
    reason_note = models.TextField(blank=True, default='')
    original_amount = models.PositiveIntegerField(default=0)
    days_before = models.IntegerField(default=0)
    refund_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    handling_fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=5)
    refund_amount = models.PositiveIntegerField(default=0)
    calculation_mode = models.CharField(max_length=10, choices=CALCULATION_CHOICES, default='auto')
    requires_cash_review = models.BooleanField(default=False)
    actual_received_amount = models.PositiveIntegerField(null=True, blank=True)
    cash_review_note = models.TextField(blank=True, default='')
    cash_review_snapshot = models.JSONField(default=dict, blank=True)
    currency_snapshot = models.JSONField(default=dict,blank=True,editable=False,verbose_name='取消時原幣退款快照')
    refund_overseas_details = models.TextField(blank=True,default='')
    selected_rule_days_before = models.IntegerField(null=True, blank=True)
    refund_bank_name = models.CharField(max_length=100, blank=True, default='')
    refund_account_number = models.CharField(max_length=100, blank=True, default='')
    refund_account_holder = models.CharField(max_length=100, blank=True, default='')
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_cancellations')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(SoftDeleteModel.Meta):
        indexes = [
            models.Index(fields=['group', 'is_deleted', 'status'], name='sl_cancel_group_live_status'),
        ]


class NotificationTemplate(models.Model):
    manual_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    CHANNEL_CHOICES = [('email', 'Email'), ('line', 'LINE'), ('in_app', '站內通知')]
    EVENT_CHOICES = [
        ('order_created', '訂單成立'), ('shared_class_ready', '團體班成班付款'),
        ('payment_confirmed', '付款完成'),
        ('pre_course', '課前提醒'), ('missing_documents', '資料未完成'),
        ('line_group', 'LINE 群組邀請'), ('evaluation_due', '評量未完成'),
        ('manual', '手動站內通知'),
    ]
    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE, related_name='notification_templates')
    campus = models.ForeignKey('Resorts.Campus', on_delete=models.CASCADE, null=True, blank=True, related_name='notification_templates')
    name = models.CharField(max_length=100)
    event = models.CharField(max_length=30, choices=EVENT_CHOICES)
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES)
    subject = models.CharField(max_length=200, blank=True, default='')
    body = models.TextField()
    days_before = models.IntegerField(default=0, help_text='課前幾天；事件立即發送請填 0')
    repeat_interval_days = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(365)], help_text='資料未完成時每隔幾天提醒；0 為只提醒一次')
    course_templates = models.ManyToManyField('Coursekit.CourseTemplate', blank=True, related_name='notification_templates')
    show_order_number = models.BooleanField(default=False, db_default=False, help_text='只用於付款完成 Email：顯示訂單號碼')
    show_customer_name = models.BooleanField(default=False, db_default=False, help_text='只用於付款完成 Email：確認是收件人本人時顯示姓名')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class PaymentRecipientNameConfirmation(models.Model):
    """School staff's explicit, per-order confirmation that a name belongs to the actual payment Email recipient.

    Nothing creates this row automatically. It only counts while the name and address it recorded still match
    the order's current candidate name and computed recipient address; deleting it withdraws the confirmation.
    """
    group = models.OneToOneField(ReservationGroup, on_delete=models.CASCADE, related_name='payment_recipient_name_confirmation')
    confirmed_name = models.CharField(max_length=150)
    confirmed_address = models.CharField(max_length=254)
    # Where that address came from (payment contact / booking contact / order account): a different basis is a different recipient claim.
    confirmed_address_source = models.CharField(max_length=20, blank=True, default='')
    # The order account the staff actually checked: a different account on the same address/name never inherits it.
    confirmed_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    confirmed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    confirmed_at = models.DateTimeField(default=timezone.now)
    # Set the first time anything it covers is seen to differ; changing the data back never revives it, only a new confirmation.
    invalidated_at = models.DateTimeField(null=True, blank=True)


class PaymentRecipientIdentityVersion(models.Model):
    """Counter bumped by every write that can change who receives an order's payment Email.

    The back-office screen carries it; a confirmation is accepted only against the same value. Unlike comparing name
    and address, it also catches an account swapped for a look-alike and a change that was written and written back.
    """
    # Account writes bump the version without taking the order row after locking the account.
    group = models.OneToOneField(ReservationGroup, on_delete=models.CASCADE, related_name='+', db_constraint=False)
    epoch = models.BigIntegerField(default=0)


class NotificationDelivery(SoftDeleteModel):
    soft_delete_parents = ('group',)

    STATUS_CHOICES = [('scheduled', '已排程'), ('sending', '發送中／結果待確認'), ('sent', '已發送'), ('failed', '發送失敗'), ('cancelled', '已取消')]
    template = models.ForeignKey(NotificationTemplate, on_delete=models.PROTECT, related_name='deliveries')
    group = models.ForeignKey(ReservationGroup, on_delete=models.CASCADE, null=True, blank=True, related_name='notification_deliveries')
    recipient = models.CharField(max_length=200)
    scheduled_at = models.DateTimeField(db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='scheduled')
    error_message = models.TextField(blank=True, default='')
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(SoftDeleteModel.Meta):
        indexes = [
            models.Index(fields=['is_deleted', 'status', 'scheduled_at'], name='sl_delivery_live_status_date'),
        ]


class CourseEvaluation(SoftDeleteModel):
    soft_delete_parents = (
        'booking',
        'booking__reservation',
        'booking__reservation__group',
        'booking__reservation__shared_course_class',
        'member',
        'member__reservation',
        'member__reservation__group',
        'member__reservation__shared_course_class',
    )

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name='evaluations')
    member = models.ForeignKey(MemberDetail, on_delete=models.CASCADE, related_name='evaluations')
    coach = models.ForeignKey('Coach.Coach', on_delete=models.SET_NULL, null=True, blank=True, related_name='course_evaluations')
    self_assessment = models.JSONField(default=dict, blank=True)
    coach_assessment = models.JSONField(default=dict, blank=True)
    learning_progress = models.JSONField(default=dict, blank=True)
    trail_names = models.JSONField(default=list, blank=True)
    coach_notes = models.TextField(blank=True, default='')
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def live_filter(cls, relation=''):
        from .lesson_member_origins import live_origins

        prefix = f'{relation}__' if relation else ''
        linked = live_origins().filter(booking_id=models.OuterRef(f'{prefix}booking_id'),
                                       original_member_id=models.OuterRef(f'{prefix}member_id'))
        return super().live_filter(relation) | (models.Q(**{f'{prefix}is_deleted': False}) & models.Exists(linked))

    class Meta(SoftDeleteModel.Meta):
        unique_together = ('booking', 'member')
        indexes = [
            models.Index(fields=['booking', 'is_deleted'], name='sl_eval_booking_live'),
            models.Index(fields=['member', 'is_deleted'], name='sl_eval_member_live'),
        ]


class CourseMedia(models.Model):
    evaluation = models.ForeignKey(CourseEvaluation, on_delete=models.CASCADE, related_name='media')
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    media_type = models.CharField(max_length=10, choices=[('photo', '照片'), ('video', '影片')])
    url = models.URLField(max_length=800)
    file = models.FileField(storage=PrivateCourseMediaStorage(), upload_to='course-records/', max_length=240, blank=True, default='')
    caption = models.CharField(max_length=200, blank=True, default='')
    is_public = models.BooleanField(default=False, verbose_name='可於官網顯示')
    created_at = models.DateTimeField(auto_now_add=True)


class CourseAlbumAsset(models.Model):
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name='album_assets')
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    media_type = models.CharField(max_length=10, choices=[('photo', '照片'), ('video', '影片')])
    file = models.FileField(storage=PrivateCourseMediaStorage(), upload_to='course-albums/', max_length=240)
    tagged_members = models.ManyToManyField(MemberDetail, blank=True, related_name='tagged_course_assets')
    created_at = models.DateTimeField(auto_now_add=True)


class StaffBookingLink(models.Model):
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE, related_name='staff_booking_links')
    campus = models.ForeignKey('Resorts.Campus', on_delete=models.PROTECT, related_name='staff_booking_links')
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='staff_booking_links')
    title = models.CharField(max_length=120, blank=True, default='')
    cart_snapshot = models.JSONField(default=list)
    snapshot_version = models.PositiveIntegerField(default=0, db_default=0)
    quoted_total = models.PositiveIntegerField(null=True, blank=True)
    expires_at = models.DateTimeField()
    used_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='used_staff_booking_links')
    used_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_open(self):
        return (
            self.is_active and self.campus.is_active and self.campus.client_id == self.client_id
            and not self.used_at and self.expires_at > timezone.now()
        )

    @property
    def is_available(self):
        if not self.is_open:
            return False
        from .staff_link_snapshot import staff_cart_is_current
        return staff_cart_is_current(self)

class StaffLinkCapacityHold(models.Model):
    # Django handles related deletes. Database constraints would block old
    # application versions from deleting objects they don't know are referenced.
    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE, db_constraint=False)
    staff_link = models.ForeignKey(
        StaffBookingLink, on_delete=models.CASCADE, related_name='capacity_holds', db_constraint=False,
    )
    course_template = models.ForeignKey('Coursekit.CourseTemplate', on_delete=models.CASCADE, db_constraint=False)
    resort = models.ForeignKey('Resorts.Resorts', on_delete=models.CASCADE, db_constraint=False)
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    expires_at = models.DateTimeField()
    coach_transfer_until = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    converted_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+', db_constraint=False)

    class Meta:
        indexes = [models.Index(
            fields=['client', 'course_template', 'date', 'start_time', 'end_time'],
            name='booking_staff_hold_slot_idx',
        )]


class StaffLinkCoachHold(models.Model):
    capacity_hold = models.ForeignKey(StaffLinkCapacityHold, on_delete=models.CASCADE, db_constraint=False)
    source_reservation_id = models.PositiveBigIntegerField()
    source_booking_id = models.PositiveBigIntegerField()
    source_coach_id = models.PositiveBigIntegerField()
    source_resort_id = models.PositiveBigIntegerField()
    source_template_id = models.PositiveBigIntegerField(null=True, blank=True)
    coach_id = models.PositiveBigIntegerField()
    date = models.DateField(db_index=True)
    start_time = models.TimeField()
    end_time = models.TimeField()


class CheckoutSubmission(models.Model):
    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE, db_constraint=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, db_constraint=False)
    request_id = models.UUIDField()
    request_digest = models.CharField(max_length=64)
    response = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=['client', 'user', 'request_id'], name='booking_checkout_submission_key',
        )]


class NewebpayMerchant(models.Model):
    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE)
    encrypted_credentials = models.TextField(editable=False)
    environment = models.CharField(max_length=10, choices=[('sandbox', '測試'), ('production', '正式')])
    enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)


class SchedulingRun(models.Model):
    class Source(models.TextChoices):
        CHECKOUT = 'checkout', '新單排課'
        CONSOLE = 'console', '後台 AI 排課'
        REJECTION = 'rejection', '拒接後重派'

    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE)
    source = models.CharField(max_length=12, choices=Source.choices)
    started_at = models.DateTimeField()
    elapsed_ms = models.PositiveBigIntegerField()

    class Meta:
        indexes = [models.Index(fields=['client', 'started_at'], name='booking_sched_client_date_idx')]


@receiver(user_signed_up)
def user_signed_up_callback(request, user, **kwargs):
    # 在这里可以自定义用户创建后的操作
    # 例如，自动将用户添加到某个组或设置某些默认值
    pass

def get_booked_slots(self):
    """
    获取教练的预订信息，返回格式化的字典。
    过滤掉没有指定教练的预订。
    """
    bookings = Booking.objects.live().filter(reservation__preferred_coach=self)
    booked_slots = {}
    for booking in bookings:
        date_str = booking.date.strftime("%Y-%m-%d")
        if date_str not in booked_slots:
            booked_slots[date_str] = []
        booked_slots[date_str].append({
            "start_time": booking.start_time.strftime("%H:%M"),
            "end_time": booking.end_time.strftime("%H:%M"),
            "course_type": booking.course_type
        })
    return booked_slots


from .insurance_ledger_models import (  # noqa: E402,F401
    InsuranceLedgerEntry, InsurancePrepaidAccount, InsuranceReconciliation,
)
