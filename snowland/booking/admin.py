import hashlib

from django import forms
from django.contrib import admin
from django.db.models import FileField
from django.forms.models import BaseInlineFormSet

from Coach.employment import is_employed_on, outside_employment_message
from Coach.models import Coach, PayrollLine

from .evaluation_display_names import set_evaluation_display_name
from .insurance_cutoff import (
    INSURANCE_CUTOFF_MESSAGE, INSURANCE_INTAKE_STARTED, changes_insurance_fields,
    insurance_course_dates, insurance_cutoff_date, insurance_intake_closed, preserve_insurance_intake,
)
from .lesson_member_origins import evidence_dates, has_member_origins, has_reconciled_lessons
from .media_files import PrivateCourseMediaStorage
from .models import (
    InsuranceLedgerEntry, InsurancePrepaidAccount, InsuranceReconciliation, Reservation, ReservationGroup,
)
from .order_archive import SCOPES
from .scheduler import ASSIGNED_RESERVATION_STATUSES
from .split_history import SPLIT_AMENDMENT_MESSAGE, changes_split_purchase, was_manually_split

STALE_MESSAGE = '此預約或堂次剛被其他操作變更，請重新整理頁面後再試'
PAYROLL_COMPLETION_LOCKED = (
    '這門課有已送出、已確認、已發放或已封存的薪資明細，不能改回未完成，也不能移到別組。請先退回這張薪資單。'
    '若薪資單已封存，請先還原。'
)


class ArchiveVisibilityFilter(admin.SimpleListFilter):
    title = '封存狀態'
    parameter_name = 'archive'

    def lookups(self, request, model_admin):
        return [('all', '含已刪除'), ('deleted', '僅已刪除')]

    def queryset(self, request, queryset):
        if self.value() == 'all':
            return queryset
        if self.value() == 'deleted':
            return queryset.exclude(pk__in=queryset.live().order_by().values('pk'))
        return queryset.live()


def private_file_name(field):
    @admin.display(description=field.verbose_name)
    def display(obj):
        name = getattr(obj, field.name).name
        return name.rsplit('/', 1)[-1] if name else None

    return display


class ArchivedOrderAdmin(admin.ModelAdmin):
    list_display = ['pk', 'is_deleted', 'deleted_at']
    actions = None
    readonly_fields = ['is_deleted', 'deleted_at', 'deleted_by']

    def __init__(self, model, admin_site):
        super().__init__(model, admin_site)
        self.private_file_displays = {
            field.name: private_file_name(field) for field in model._meta.fields
            if isinstance(field, FileField) and isinstance(field.storage, PrivateCourseMediaStorage)
        }

    def get_queryset(self, request):
        if request.user.is_superuser:
            return self.model.all_objects.all()
        return super().get_queryset(request).live()

    def get_list_filter(self, request):
        return [ArchiveVisibilityFilter] if request.user.is_superuser else []

    def has_delete_permission(self, request, obj=None):
        return False

    def is_archived(self, obj):
        return obj is not None and (
            obj.is_deleted or not self.model.all_objects.live().filter(pk=obj.pk).exists()
        )

    def has_change_permission(self, request, obj=None):
        return not self.is_archived(obj) and super().has_change_permission(request, obj)

    def get_fields(self, request, obj=None):
        if obj is not None and not self.has_change_permission(request, obj):
            # Django normally calls FileField.url to render read-only fields.
            # Private storage serves files only through their authorized endpoints.
            return [
                self.private_file_displays.get(field.name, field.name)
                for field in (*self.model._meta.fields, *self.model._meta.many_to_many)
            ]
        return super().get_fields(request, obj)


RESERVATION_FEE_FIELDS = {
    'equipment_rental_fee', 'language_fee', 'coach_fee', 'course_fee', 'addon_fee', 'discount_amount',
}


RESERVATION_MONEY_FIELDS = RESERVATION_FEE_FIELDS | {'total_fee', 'payment_amount'}


class RenderedValueGuardForm(forms.ModelForm):
    """Remember the value each field was rendered with.

    A form opened before someone else changed the reservation (an amendment, a
    rejection, a reassignment) must not write its old values back. Django then
    compares the posted value with the rendered one, so only what the person
    really edited counts as changed, and an edit on top of a newer value is
    refused instead of overwriting it.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            model_field = self._meta.model._meta.get_field(name) if name in {
                f.name for f in self._meta.model._meta.get_fields()
            } else None
            if model_field is None or model_field.many_to_many or isinstance(field.widget, forms.FileInput):
                continue
            field.show_hidden_initial = True

    def _money_changed_since_rendered(self, name):
        field = self.fields[name]
        # A form without the rendered value (opened before this guard existed)
        # cannot prove the amounts are unchanged, so it counts as changed.
        rendered = field.hidden_widget().value_from_datadict(
            self.data, self.files, self.add_initial_prefix(name))
        try:
            return field.has_changed(self.initial.get(name), rendered)
        except forms.ValidationError:
            return True

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk is None:
            return cleaned
        money = [
            str(self.fields[name].label or name) for name in sorted(RESERVATION_MONEY_FIELDS & set(self.fields))
            if self.fields[name].show_hidden_initial and self._money_changed_since_rendered(name)
        ]
        if money:
            raise forms.ValidationError(
                '這筆預約的金額在您開啟表單後已被更新（%s）。為避免算錯應收，已拒絕儲存，請重新載入後再修改。'
                % '、'.join(money))
        stale = []
        for name in self.changed_data:
            field = self.fields[name]
            if not field.show_hidden_initial:
                continue
            rendered = field.hidden_widget().value_from_datadict(
                self.data, self.files, self.add_initial_prefix(name))
            try:
                # Posting the value the row already has again (a resend) is harmless.
                posted = field.hidden_widget().value_from_datadict(self.data, self.files, self.add_prefix(name))
                if field.has_changed(self.initial.get(name), rendered) and field.has_changed(
                        self.initial.get(name), posted):
                    stale.append(str(field.label or name))
            except forms.ValidationError:
                stale.append(str(field.label or name))
        if stale:
            raise forms.ValidationError(
                '這筆預約已被更新，頁面上的舊值已過期（%s）。請重新載入後再修改，避免覆蓋新資料。' % '、'.join(stale))
        return cleaned


def _saved_field_names(model, form):
    return [
        name for name in form.changed_data
        if name in {f.name for f in model._meta.concrete_fields} and not model._meta.get_field(name).primary_key
    ]


def _settle_admin_substitution_notices(group, changed_rows):
    from API.split_coach_substitution import settle_waiting_substitution_notices

    if any({'status', 'preferred_coach'}.intersection(fields) for _, fields in changed_rows):
        settle_waiting_substitution_notices(group)


def _require_unlocked_payroll(**lesson_scope):
    if PayrollLine.all_objects.filter(**lesson_scope).exclude(
        statement__status='draft', statement__is_deleted=False,
    ).exists():
        raise forms.ValidationError(PAYROLL_COMPLETION_LOCKED)


class CoachAssignmentForm(RenderedValueGuardForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and 'rejected_coaches' in self.fields:
            self.fields['rejected_coaches'].show_hidden_initial = True

    def clean_status(self):
        status = self.cleaned_data['status']
        if self.instance.pk:
            # Even an unchanged posted status can become stale before the form takes its locks.
            lock_reservations([self.instance])
            if status != 'completed' and Reservation.all_objects.filter(pk=self.instance.pk, status='completed').exists():
                _require_unlocked_payroll(booking__reservation_id=self.instance.pk)
        return status

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk and 'rejected_coaches' not in self.changed_data:
            cleaned.pop('rejected_coaches', None)
        purchase_fields = {'preferred_coach', 'is_preferred_coach', 'equipment', 'equipment_assistance_time_slot'}
        if purchase_fields.intersection(self.changed_data):
            proposed = {name: cleaned[name] for name in ('is_preferred_coach', 'equipment') if name in cleaned}
            for name in ('preferred_coach', 'equipment_assistance_time_slot'):
                if name in cleaned:
                    proposed[f'{name}_id'] = cleaned[name].pk if cleaned[name] else None
            if self.instance.pk:
                lock_reservations([self.instance])
                current = Reservation.all_objects.select_related('group').get(pk=self.instance.pk)
                group = cleaned.get('group') or current.group
            else:
                current, group = self.instance, cleaned.get('group')
                if group:
                    lock_reservations([], [group])
            if group and changes_split_purchase(proposed, current) and was_manually_split(group):
                raise forms.ValidationError(SPLIT_AMENDMENT_MESSAGE)
        coach = cleaned.get('preferred_coach')
        becomes_assigned = (
            self.instance.status not in ASSIGNED_RESERVATION_STATUSES
            and cleaned.get('status') in ASSIGNED_RESERVATION_STATUSES
        )
        if coach and self.instance.pk and ('preferred_coach' in self.changed_data or becomes_assigned):
            coach = Coach.objects.select_for_update().get(pk=coach.pk)
            dates = self.instance.bookings.live().values_list('date', flat=True)
            unavailable = [day for day in dates if not is_employed_on(coach, day)]
            if unavailable:
                self.add_error('preferred_coach', outside_employment_message(coach, unavailable))
        return cleaned


class ReservationInlineFormSet(BaseInlineFormSet):
    def save(self, commit=True):
        saved = super().save(commit=commit)
        if commit:
            _settle_admin_substitution_notices(self.instance, self.changed_objects)
        return saved

    def save_existing(self, form, instance, commit=True):
        instance = form.save(commit=False)
        names = _saved_field_names(type(instance), form)
        if commit and names:
            instance.save(update_fields=names, recalculate_fees=False)
        return instance


class ReservationInline(admin.TabularInline):
    model = Reservation
    form = CoachAssignmentForm
    formset = ReservationInlineFormSet
    extra = 0
    fields = ['group', 'course_type', 'status', 'preferred_coach']
    can_delete = False

    def get_queryset(self, request):
        return super().get_queryset(request).live()


def lock_reservations(reservations, extra_groups=()):
    """依併組的順序（客戶→訂單→預約）加鎖並重讀；預約與表單載入時不同就擋下。"""
    from Client.models import Client
    groups = [row.group for row in reservations] + list(extra_groups)
    list(Client.objects.select_for_update().filter(pk__in={g.client_id for g in groups}).order_by('pk'))
    rows = Reservation.all_objects.filter(pk__in={row.pk for row in reservations})
    group_ids = {g.pk for g in groups} | set(rows.values_list('group_id', flat=True))
    list(ReservationGroup.objects.select_for_update().filter(pk__in=group_ids).order_by('pk'))
    current = {row.pk: (row.group_id, row.is_deleted) for row in rows.select_for_update().order_by('pk')}
    if any(current.get(row.pk) != (row.group_id, row.is_deleted) for row in reservations):
        raise forms.ValidationError(STALE_MESSAGE)


class BookingAdminForm(forms.ModelForm):
    def clean(self):
        cleaned = super().clean()
        reservation = cleaned.get('reservation')
        day = cleaned.get('date')
        changes_assignment = (
            not self.instance.pk
            or {'reservation', 'date', 'start_time', 'end_time'}.intersection(self.changed_data)
            or ('is_scheduled' in self.changed_data and cleaned.get('is_scheduled'))
        )
        if reservation and day and changes_assignment:
            coach_id = Reservation.objects.values_list('preferred_coach_id', flat=True).get(pk=reservation.pk)
            coach = Coach.objects.select_for_update().filter(pk=coach_id).first() if coach_id else None
            if coach and not is_employed_on(coach, day):
                self.add_error('date', outside_employment_message(coach, [day]))
        return cleaned

    def clean_reservation(self):
        reservation = self.cleaned_data['reservation']
        previous = self.instance.reservation if self.instance.pk else None
        # 後台新增／修改頁本身是一個交易，鎖會留到存檔完成。
        lock_reservations([row for row in (previous, reservation) if row])
        # 併組不改預約的組別，而是把堂次改掛到另一筆預約，所以堂次也要重讀。
        if previous and not type(self.instance).all_objects.filter(
                pk=self.instance.pk, reservation_id=previous.pk).exists():
            raise forms.ValidationError(STALE_MESSAGE)
        if not previous or previous.pk != reservation.pk:
            if previous:
                # Awards are matched through the lesson's current group, so a settled lesson never leaves it.
                _require_unlocked_payroll(booking_id=self.instance.pk)
            if previous and has_reconciled_lessons(previous):
                raise forms.ValidationError('已核對學員的組別不能在此移出堂次，請由行政人工核對逐堂學員來源後處理')
            if has_reconciled_lessons(reservation):
                raise forms.ValidationError('已核對學員的組別須使用訂單「修改課程／人數與差額」逐一核對來源後新增堂次')
        return reservation


class ReservationAdminForm(CoachAssignmentForm):
    def clean_group(self):
        group = self.cleaned_data['group']
        if not self.instance.pk:
            return group
        lock_reservations([self.instance], [group])
        if group.pk != self.instance.group_id and has_member_origins(
                self.instance, {group.pk, self.instance.group_id}):
            raise forms.ValidationError('有逐堂學員來源或已核對學員的組別不能在此變更所屬分組，請由行政人工核對逐堂學員來源後處理')
        return group


class ReservationAdmin(ArchivedOrderAdmin):
    form = ReservationAdminForm

    def get_readonly_fields(self, request, obj=None):
        # Billing resort decides revenue and the payment account; only the correction flow may write it.
        return [*super().get_readonly_fields(request, obj), 'billing_resort', 'billing_resort_fixed']

    def save_model(self, request, obj, form, change):
        if not change:
            return super().save_model(request, obj, form, change)
        names = _saved_field_names(type(obj), form)
        if not names:
            return
        # Only what was edited is written; the agreed receivable is recalculated
        # only when a fee component or discount itself was edited.
        if RESERVATION_FEE_FIELDS & set(names):
            obj.save(update_fields=sorted({*names, 'total_fee', 'payment_amount'}))
        else:
            obj.save(update_fields=names, recalculate_fees=False)
        _settle_admin_substitution_notices(obj.group, [(obj, names)])


class BookingAdmin(ArchivedOrderAdmin):
    form = BookingAdminForm


class PlatformArchiveAdmin(ArchivedOrderAdmin):
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class PaymentAdminForm(forms.ModelForm):
    def clean_reservation_group(self):
        group = self.cleaned_data['reservation_group']
        group_ids = {group.pk, self.instance.reservation_group_id} - {None}
        locked_groups = ReservationGroup.objects.select_for_update().filter(pk__in=group_ids).order_by('pk')
        if any(row.is_test for row in locked_groups):
            raise forms.ValidationError('測試訂單不能變更正式付款紀錄')
        return group


class PaymentArchiveAdmin(ArchivedOrderAdmin):
    form = PaymentAdminForm


STATE_FIELDS = (
    'user_id', 'guardian_id', 'learner_id',
    'waiver_signature', 'waiver_document_version', 'waiver_document_snapshot', 'waiver_completed_at',
    'waiver_resign_required', 'media_consent',
)
STALE_ADMIN_FORM = '這筆學員資料的學員綁定或聲明書在你開啟頁面後已被更新，請重新整理頁面後再修改'


def member_state_version(member):
    """Opaque token of the binding and the current waiver that this form can overwrite."""
    raw = '|'.join(str(getattr(member, name)) for name in STATE_FIELDS)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


class MemberDetailAdminForm(forms.ModelForm):
    # The version the page was opened with. It travels with the form, so a page left open
    # cannot write an old binding or waiver over a newer one.
    loaded_state_version = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields['loaded_state_version'].initial = member_state_version(self.instance)

    def clean(self):
        data = super().clean()
        saved = self.instance
        if saved.pk:
            # Lock the row for the rest of the admin transaction, then compare with what is stored now.
            saved = self._meta.model.all_objects.select_for_update().get(pk=saved.pk)
            if data.get('loaded_state_version') != member_state_version(saved):
                raise forms.ValidationError(STALE_ADMIN_FORM)
        reservation = data.get('reservation')
        if not reservation or not reservation.group.client_id:
            return data
        answers = data.get('pre_course_answers')
        old_answers = saved.pre_course_answers
        new_answers = isinstance(answers, dict) and answers.get('insurance', {}) != (
            old_answers.get('insurance', {}) if isinstance(old_answers, dict) else {}
        )
        new_request = (
            (data.get('insurance_completed_at') and not saved.insurance_completed_at)
            or changes_insurance_fields(data.get('insurance_data'), saved.insurance_data)
            or new_answers
        )
        if new_request and insurance_intake_closed(
            saved, insurance_cutoff_date(reservation.group.client),
            dates=evidence_dates(saved) if saved.pk and saved.reservation_id == reservation.pk else insurance_course_dates(reservation),
        ):
            raise forms.ValidationError(INSURANCE_CUTOFF_MESSAGE)
        if 'pre_course_answers' in data:
            if isinstance(answers, dict):
                answers = {key: value for key, value in answers.items() if key != INSURANCE_INTAKE_STARTED}
            data['pre_course_answers'] = preserve_insurance_intake(saved, answers)
        return data


class MemberDetailAdmin(ArchivedOrderAdmin):
    form = MemberDetailAdminForm
    # Insurance records change only through the member form and the console, which validate and lock them.
    # pre_course_answers is one JSON column, so its other sections are read-only here too.
    readonly_fields = [
        *ArchivedOrderAdmin.readonly_fields,
        'insurance_data', 'pre_course_answers', 'insurance_completed_at',
        'insurance_processing_status', 'insurance_processing_updated_at', 'insurance_processing_updated_by',
        'insurance_premium_amount', 'insurance_premium_currency', 'insurance_premium_ledger_key',
    ]

    def save_model(self, request, obj, form, change):
        if not change:
            super().save_model(request, obj, form, change)
            return
        saved = self.model.all_objects.select_for_update().only(
            'user', 'guardian', 'learner', 'evaluation_display_name',
        ).get(pk=obj.pk)
        obj.evaluation_display_name = saved.evaluation_display_name
        # Write only what the form can edit, so an insurance write made during this request survives.
        obj.save(update_fields=[field.name for field in obj._meta.concrete_fields if field.name in form.fields])
        if (saved.user_id, saved.guardian_id, saved.learner_id) != (obj.user_id, obj.guardian_id, obj.learner_id):
            set_evaluation_display_name(obj, None, actor=request.user)


@admin.register(ReservationGroup)
class ReservationGroupAdmin(ArchivedOrderAdmin):
    list_display = ['id', 'name', 'user', 'created_at', 'is_deleted', 'deleted_at']
    inlines = [ReservationInline]

    def get_list_filter(self, request):
        filters = super().get_list_filter(request)
        return [*filters, 'client'] if request.user.is_superuser else filters

    def get_inlines(self, request, obj=None):
        return [] if self.is_archived(obj) else super().get_inlines(request, obj)


for scope in SCOPES:
    if scope.model is not ReservationGroup:
        admin_class = ArchivedOrderAdmin if scope.model._meta.model_name in {
            'reservation', 'booking',
        } else PlatformArchiveAdmin
        if scope.model._meta.model_name == 'payment':
            admin_class = PaymentArchiveAdmin
        elif scope.model._meta.model_name == 'memberdetail':
            admin_class = MemberDetailAdmin
        elif scope.model._meta.model_name == 'booking':
            admin_class = BookingAdmin
        elif scope.model._meta.model_name == 'reservation':
            admin_class = ReservationAdmin
        admin.site.register(scope.model, admin_class)


@admin.register(InsurancePrepaidAccount, InsuranceLedgerEntry, InsuranceReconciliation)
class InsuranceLedgerAdmin(admin.ModelAdmin):
    actions = None

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
