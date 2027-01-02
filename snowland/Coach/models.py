from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.contrib.auth.models import User
from multiselectfield import MultiSelectField
# 1. 匯入新的 Resorts model 和 CourseType model
from Resorts.models import Resorts
from Coursekit.models import CourseType
from django.db.utils import ProgrammingError
from booking.media_files import PrivateCourseMediaStorage
from snowland.soft_delete import SoftDeleteManager, SoftDeleteModel



ABILITY_LEVEL_CHOICES = [
    ('no_exp', '等級 0'),
    ('level1', '等級 1'),
    ('level2', '等級 2'),
    ('level3', '等級 3'),
    ('level4', '等級 4'),
    ('level5', '等級 5'),
    ('level6', '等級 6'),
]

ABILITY_LEVEL_LEGACY_MAP = {
    'entry': 'level1',
    'basic': 'level2',
    'intermediate': 'level3',
    'advanced': 'level4',
    'expert': 'level6',
}


def normalize_ability_level(level):
    value = str(level or '').strip()
    return ABILITY_LEVEL_LEGACY_MAP.get(value, value)


def normalize_ability_levels(levels):
    if not levels:
        return []
    if isinstance(levels, str):
        raw_levels = [item.strip() for item in levels.split(',') if item.strip()]
    else:
        raw_levels = [str(item or '').strip() for item in levels if str(item or '').strip()]

    normalized = []
    for level in raw_levels:
        next_level = normalize_ability_level(level)
        if next_level and next_level not in normalized:
            normalized.append(next_level)
    return normalized
class Coach(models.Model):
    client = models.ForeignKey(
        'Client.Client',
        on_delete=models.CASCADE,
        related_name='coaches',
        verbose_name='所屬客戶',
        null=True,  # 暫時允許為 null 以便進行 migration
        blank=True
    )
    campuses = models.ManyToManyField(
        'Resorts.Campus',
        blank=True,
        related_name='coaches',
        verbose_name='所屬校區',
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='school_coach_profiles', verbose_name='使用者')
    name = models.CharField(max_length=100, null=True, blank=True, default='')
    # 語言選單
    LANGUAGE_CHOICES = [
        ('en', 'EN'),
        ('zh', '中文'),
        ('yue', '廣東'),
    ]
    languages = MultiSelectField(
        choices=LANGUAGE_CHOICES,
        default='zh'  # 若只允許單選可改成 CharField + choices
    )
    
    # 修改為三種狀態的可用性設定
    AVAILABILITY_CHOICES = [
        ('active', '主動接課'),      # 接課且在用戶界面顯示
        ('passive', '需確認接課'),     # 接課但不在用戶界面主動顯示
        ('unavailable', '不可接課'), # 完全不參與排課
    ]
    availability_status = models.CharField(
        max_length=20,
        choices=AVAILABILITY_CHOICES,
        default='active',
        verbose_name='接課狀態'
    )
    auto_assignment_enabled = models.BooleanField(default=True, verbose_name='參與自動排課')
    employment_start = models.DateField(null=True, blank=True, verbose_name='到職日')
    employment_end = models.DateField(null=True, blank=True, verbose_name='離職日')
    customer_selectable = models.BooleanField(
        default=True, verbose_name='顯示在客人指定教練名單',
        help_text='關閉不影響自動排課與後台人工指派。',
    )
    is_support_coach = models.BooleanField(
        default=False, db_default=False, verbose_name='支援教練',
        help_text='支援教練不算入線上訂課名額、不參與自動排課、不出現在客人指定教練名單；後台仍可人工分派。',
    )

    SCHEDULE_VISIBILITY_CHOICES = [
        ('ten_days', '過往及未來 10 天'),
        ('fourteen_days', '過往及未來 14 天'),
        ('full', '全部課程'),
    ]
    schedule_visibility = models.CharField(
        max_length=20,
        choices=SCHEDULE_VISIBILITY_CHOICES,
        default='fourteen_days',
        verbose_name='課程可見範圍',
    )

    assignment_score = models.IntegerField(
        default=0,
        verbose_name='教練分派權重分數',
        help_text='分數越低越優先。只在整季時數、單／雙板占比與接課順序都相同時才比較；系統不會自動調整。'
    )
    hour_ratio = models.DecimalField(
        max_digits=4, decimal_places=2, default=Decimal('1.00'), db_default=Decimal('1.00'),
        validators=[MinValueValidator(Decimal('0.10')), MaxValueValidator(Decimal('5.00'))],
        verbose_name='時數比例',
        help_text='自動排課比較整季時數時，以時數除以此比例。1.10 表示可比別人多接 10%。',
    )
    # Signed on purpose: a positive integer field adds a CHECK constraint, which makes
    # MySQL copy the coach table instead of adding the column instantly.
    snowboard_share_pct = models.SmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name='單板占比目標（%）',
        help_text='整季單板時數占比目標，只在時數相近時作為次要考量；留空表示不套用。',
    )

    # 新增圖片URL字段
    img = models.URLField(max_length=200, blank=True, null=True, verbose_name='教練圖片URL')

    website_enabled = models.BooleanField(default=False, db_index=True, verbose_name='官網顯示')
    website_slug = models.SlugField(max_length=80, blank=True, default='', db_index=True, verbose_name='官網代號')
    website_sort_order = models.IntegerField(default=0, verbose_name='官網排序')
    website_card_bio = models.CharField(max_length=160, blank=True, default='', verbose_name='官網卡片簡介')
    certifications = models.JSONField(default=list, blank=True, verbose_name='教練證照')

    created_at = models.DateTimeField(auto_now_add=True, verbose_name='建立時間')

    def clean(self):
        super().clean()
        if self.employment_start and self.employment_end and self.employment_start > self.employment_end:
            raise ValidationError({'employment_end': '離職日不能早於到職日'})

    def __str__(self):
        return f"教練: {self.name}"

    class Meta:
        verbose_name = '教練'
        verbose_name_plural = '教練基礎設定'
        constraints = [models.UniqueConstraint(fields=['client','user'],name='unique_coach_client_user')]

class CoachResort(models.Model):
    coach = models.ForeignKey(Coach, on_delete=models.CASCADE, verbose_name='教練')
    
    # 使用 db_column 明確告訴 Django，
    # 這個 'resort' 欄位在資料庫中對應的欄位叫做 'resort_fk_id'
    resort = models.ForeignKey(
        Resorts, 
        on_delete=models.CASCADE, 
        verbose_name='雪場',
        db_column='resort_fk_id'  # <--- 核心修正！
    )

    resort_priority = models.IntegerField(default=0, verbose_name='雪場優先順序')
    assignment_score = models.IntegerField(
        default=0,
        verbose_name='雪場分派權重分數',
        help_text='同一位教練在不同雪場的分派優先順序，分數越低越優先。'
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='建立時間')

    def __str__(self):
        return f"{self.coach.name} - {self.resort.display_name} (優先順序: {self.resort_priority})"

    class Meta:
        verbose_name = '教練雪場'
        verbose_name_plural = '教練雪場設定'

class CoachCourseLevel(models.Model):
    PRICE_LEVEL_CHOICES = [
        ('Lv1', 'Lv1'),
        ('Lv2', 'Lv2'),
        ('Lv3', 'Lv3'),
        ('director', '校長&總監'),
    ]
    coach = models.ForeignKey(Coach, on_delete=models.CASCADE, related_name='course_levels')
    
    # --- START OF CHANGES ---
    course_type = models.ForeignKey(
        CourseType,
        on_delete=models.CASCADE,
        verbose_name='課程類型',
        null=True # 暫時允許為空，以便順利進行 migration
    )
    # --- END OF CHANGES ---

    ability_levels = MultiSelectField(
        choices=ABILITY_LEVEL_CHOICES,
        verbose_name='可接課等級',
        blank=True,
        null=True
    )
    price_level = models.CharField(max_length=20, choices=PRICE_LEVEL_CHOICES, verbose_name='價格等級')
    course_order = models.IntegerField(default=0, verbose_name='接課順序')

    class Meta:
        verbose_name = '教練課程等級'
        verbose_name_plural = '教練課程等級'

    def __str__(self):
        # ability_levels_display 用中文顯示
        ability_map = dict(ABILITY_LEVEL_CHOICES)
        ability_levels_display = ', '.join([
            ability_map.get(normalize_ability_level(al), al)
            for al in self.ability_levels
        ])
        
        # 修正：直接存取ForeignKey的屬性，並處理可能為空的情況
        course_type_name = self.course_type.name if self.course_type else "未指定類型"
        
        return f"{self.coach.name} - {course_type_name} - {ability_levels_display} - {self.get_price_level_display()} - 順序:{self.course_order}"

class CoachLeaveRequest(models.Model):
    """教練請假申請"""
    coach = models.ForeignKey(
        Coach, 
        on_delete=models.CASCADE, 
        verbose_name='教練'
    )
    start_date = models.DateField(verbose_name='請假開始日期')
    end_date = models.DateField(verbose_name='請假結束日期')
    reason = models.TextField(verbose_name='請假原因')
    
    STATUS_CHOICES = [
        ('pending', '待審核'),
        ('approved', '已批准'),
        ('rejected', '已拒絕'),
        ('cancelled', '已取消'),
    ]
    status = models.CharField(
        max_length=20, 
        choices=STATUS_CHOICES, 
        default='pending',
        verbose_name='狀態'
    )
    
    # 受影響的預約 - 需要import booking模型
    affected_reservations = models.ManyToManyField(
        'booking.Reservation', 
        blank=True,
        verbose_name='受影響的預約'
    )
    
    # 處理結果
    processing_result = models.TextField(
        blank=True,
        verbose_name='處理結果'
    )
    
    # 審核人
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_leave_requests',
        verbose_name='審核人'
    )
    
    reviewed_at = models.DateTimeField(
        null=True, 
        blank=True,
        verbose_name='審核時間'
    )
    
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='申請時間')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='更新時間')
    
    def __str__(self):
        return f"{self.coach.name} - {self.start_date} 到 {self.end_date} ({self.get_status_display()})"
    
    @property
    def leave_days(self):
        """計算請假天數"""
        if self.start_date and self.end_date:
            return (self.end_date - self.start_date).days + 1
        return 0
    
    class Meta:
        verbose_name = '教練請假申請'
        verbose_name_plural = '教練請假申請'


class CoachPayRule(models.Model):
    DISCIPLINE_CHOICES = [('snowboard', '單板'), ('ski', '雙板'), ('photo', '攝影')]
    coach = models.ForeignKey(Coach, on_delete=models.CASCADE, related_name='pay_rules')
    course_type = models.ForeignKey('Coursekit.CourseType', on_delete=models.CASCADE, null=True, blank=True, related_name='coach_pay_rules')
    discipline = models.CharField(max_length=20, choices=DISCIPLINE_CHOICES)
    certification_level = models.CharField(max_length=30, blank=True, default='')
    effective_from = models.DateField(null=True, blank=True, verbose_name='新薪率生效日')
    hourly_rate = models.PositiveIntegerField(default=0)
    specified_fee = models.PositiveIntegerField(default=0, help_text='每組計算')
    referral_percent = models.DecimalField(max_digits=5, decimal_places=2, default=10)
    assistance_hour_factor = models.DecimalField(max_digits=4, decimal_places=2, default=0.5)
    supervisor_allowance = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('coach', 'course_type', 'discipline', 'certification_level')


class PayrollDocumentSettings(models.Model):
    client = models.OneToOneField('Client.Client', on_delete=models.CASCADE, related_name='payroll_document_settings')
    title = models.CharField(max_length=100, default='勞務報酬單')
    body = models.TextField(blank=True, default='')
    is_active = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class PayrollStatement(SoftDeleteModel):
    objects = SoftDeleteManager()

    STATUS_CHOICES = [('draft', '草稿'), ('review', '待教練確認'), ('confirmed', '已確認'), ('paid', '已發放')]
    coach = models.ForeignKey(Coach, on_delete=models.PROTECT, related_name='payroll_statements')
    campus = models.ForeignKey('Resorts.Campus', on_delete=models.PROTECT, related_name='payroll_statements')
    period_start = models.DateField()
    period_end = models.DateField()
    course_pay = models.PositiveIntegerField(default=0)
    specified_fees = models.PositiveIntegerField(default=0)
    referral_commission = models.PositiveIntegerField(default=0)
    assistance_pay = models.PositiveIntegerField(default=0)
    supervisor_allowance = models.PositiveIntegerField(default=0)
    adjustment = models.IntegerField(default=0)
    total_amount = models.IntegerField(default=0)
    settlement_snapshot = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    notes = models.TextField(blank=True, default='')
    published_at = models.DateTimeField(null=True, blank=True)
    confirmation_deadline = models.DateField(null=True, blank=True)
    review_token = models.UUIDField(null=True, blank=True, editable=False)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmation_method = models.CharField(max_length=20, blank=True, default='')
    confirmed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='confirmed_coach_payrolls')
    document_snapshot = models.JSONField(default=dict, blank=True)
    signature_file = models.FileField(storage=PrivateCourseMediaStorage(), upload_to='payroll-signatures', max_length=240, blank=True)
    signature_sha256 = models.CharField(max_length=64, blank=True, default='')
    signer_name = models.CharField(max_length=100, blank=True, default='')
    signed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(SoftDeleteModel.Meta):
        unique_together = ('coach', 'campus', 'period_start', 'period_end')
        indexes = [
            models.Index(fields=['campus', 'is_deleted', 'period_start'], name='sl_payroll_campus_live_period'),
        ]


class PayrollCourseSupplement(models.Model):
    source_statement = models.ForeignKey(PayrollStatement, on_delete=models.PROTECT, related_name='course_supplements')
    booking_id = models.PositiveBigIntegerField()
    work_key = models.CharField(max_length=32)
    source_order_id = models.PositiveBigIntegerField(null=True, db_index=True)
    included_awards = models.JSONField(blank=True, default=list)
    amount = models.PositiveIntegerField(validators=[MinValueValidator(1), MaxValueValidator(10000000)])
    note = models.CharField(max_length=200)
    verified_by_id = models.PositiveBigIntegerField()
    verified_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['source_statement', 'work_key'], name='uniq_payroll_supplement_work')]


class PayrollLine(SoftDeleteModel):
    soft_delete_parents = (
        'statement',
        'booking',
        'booking__reservation',
        'booking__reservation__group',
        'booking__reservation__shared_course_class',
    )

    LINE_TYPES = [('course', '課程時薪'), ('specified', '指定費'), ('referral', '介紹費'), ('assistance', '協助費'), ('allowance', '主管加給'), ('adjustment', '調整')]
    statement = models.ForeignKey(PayrollStatement, on_delete=models.CASCADE, related_name='lines')
    booking = models.ForeignKey('booking.Booking', on_delete=models.SET_NULL, null=True, blank=True, related_name='payroll_lines')
    line_type = models.CharField(max_length=20, choices=LINE_TYPES)
    description = models.CharField(max_length=200)
    quantity = models.DecimalField(max_digits=8, decimal_places=2, default=1)
    unit_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total_amount = models.IntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta(SoftDeleteModel.Meta):
        indexes = [
            models.Index(fields=['statement', 'is_deleted', 'line_type'], name='sl_payline_stmt_live_type'),
        ]


class StaffIncentiveRule(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='snowland_incentive_rules')
    campus = models.ForeignKey('Resorts.Campus', on_delete=models.CASCADE, related_name='staff_incentive_rules')
    completed_order_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    monthly_salary = models.PositiveIntegerField(default=0)
    employment_start = models.DateField(null=True, blank=True)
    employment_end = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = ('user', 'campus')


class StaffIncentiveStatement(SoftDeleteModel):
    STATUS_CHOICES = [('draft', '草稿'), ('confirmed', '已確認'), ('paid', '已記錄發放')]
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name='staff_incentive_statements')
    campus = models.ForeignKey('Resorts.Campus', on_delete=models.PROTECT, related_name='staff_incentive_statements')
    month = models.DateField()
    user_name = models.CharField(max_length=301)
    campus_name = models.CharField(max_length=100)
    percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    revenue = models.PositiveBigIntegerField(default=0)
    earned_amount = models.PositiveBigIntegerField(default=0)
    monthly_salary_amount = models.PositiveIntegerField(default=0)
    monthly_salary_snapshot = models.JSONField(default=dict, blank=True)
    refund_deduction = models.PositiveBigIntegerField(default=0)
    adjustment = models.IntegerField(default=0)
    adjustment_note = models.CharField(max_length=300, blank=True, default='')
    total_amount = models.BigIntegerField(default=0)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='confirmed_staff_incentives')
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='recorded_staff_incentive_payments')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(SoftDeleteModel.Meta):
        unique_together = ('user', 'campus', 'month')
        indexes = [
            models.Index(fields=['campus', 'is_deleted', 'month'], name='sl_incentive_campus_live_month'),
        ]


class StaffIncentiveLine(SoftDeleteModel):
    soft_delete_parents = (
        'statement',
        'group',
        'cancellation',
        'cancellation__group',
        'source_line',
        'source_line__group',
        'source_line__statement',
    )

    statement = models.ForeignKey(StaffIncentiveStatement, on_delete=models.CASCADE, related_name='lines')
    group = models.ForeignKey('booking.ReservationGroup', on_delete=models.PROTECT, related_name='staff_incentive_lines')
    cancellation = models.ForeignKey('booking.CancellationRequest', on_delete=models.PROTECT, null=True, blank=True, related_name='staff_incentive_lines')
    source_line = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='refund_lines')
    entry_key = models.CharField(max_length=150, unique=True)
    line_type = models.CharField(max_length=10, choices=[('earning', '完成訂單獎金'), ('refund', '已發獎金退款扣回')])
    order_number = models.CharField(max_length=40)
    event_date = models.DateField()
    base_amount = models.PositiveBigIntegerField()
    percent = models.DecimalField(max_digits=5, decimal_places=2)
    amount = models.BigIntegerField()

    class Meta(SoftDeleteModel.Meta):
        indexes = [
            models.Index(fields=['statement', 'is_deleted', 'line_type'], name='sl_incline_stmt_live_type'),
            models.Index(fields=['source_line', 'is_deleted'], name='sl_incline_source_live'),
        ]


from .vehicle_models import Vehicle, VehicleCharge, VehicleDeduction, VehicleExpense, VehiclePolicy, VehicleTrip  # noqa: E402,F401
from .petty_cash_models import PettyCashAccount, PettyCashEntry, PettyCashExpense  # noqa: E402,F401
