from django import forms
from django.contrib import admin
from django.db.models import FileField

from .evaluation_display_names import set_evaluation_display_name
from .insurance_cutoff import (
    INSURANCE_CUTOFF_MESSAGE, INSURANCE_EVER_SUBMITTED, INSURANCE_INTAKE_STARTED, changes_insurance_fields,
    insurance_course_dates, insurance_cutoff_date, insurance_intake_closed, preserve_insurance_intake,
)
from .insurance_identity import identity_version
from .insurance_order_sync import FORM_VERSION_KEY, PENDING_KEY, form_version, lock_order
from .media_files import PrivateCourseMediaStorage
from .models import (
    InsuranceLedgerEntry, InsurancePrepaidAccount, InsuranceReconciliation, MemberDetail, Reservation,
    ReservationGroup,
)
from .order_archive import SCOPES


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


class ReservationInline(admin.TabularInline):
    model = Reservation
    extra = 0
    fields = ['group', 'course_type', 'status', 'preferred_coach']
    can_delete = False

    def get_queryset(self, request):
        return super().get_queryset(request).live()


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


SERVER_ANSWER_KEYS = (INSURANCE_INTAKE_STARTED, INSURANCE_EVER_SUBMITTED, FORM_VERSION_KEY, PENDING_KEY)
STALE_ADMIN_FORM = '這筆保險資料在表單開啟後已更新，本次修改未儲存。請重新載入後再修改。'


def insurance_revision(member):
    """Changes whenever the server copies a form into the place or its identity document changes."""
    data = member.insurance_data if isinstance(member.insurance_data, dict) else {}
    return f'{form_version(member)}:{identity_version(data)}'


class MemberDetailAdminForm(forms.ModelForm):
    loaded_insurance_revision = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['loaded_insurance_revision'].initial = insurance_revision(self.instance)

    def _locked_current(self):
        """The stored row, locked until the admin transaction ends."""
        if not self.instance.pk:
            return self.instance
        rows = MemberDetail.all_objects.filter(pk=self.instance.pk)
        group_id = rows.values_list('reservation__group_id', flat=True).first()
        if group_id:
            lock_order(group_id)
        return rows.select_for_update().get()

    def _keep_server_keys(self, data, saved):
        """Server-maintained keys always come from the stored row, never from the submitted JSON."""
        if 'pre_course_answers' in data:
            answers = data['pre_course_answers']
            if isinstance(answers, dict):
                answers = {key: value for key, value in answers.items() if key not in SERVER_ANSWER_KEYS}
            answers = preserve_insurance_intake(saved, answers)
            stored = saved.pre_course_answers if isinstance(saved.pre_course_answers, dict) else {}
            kept = {key: stored[key] for key in (FORM_VERSION_KEY, PENDING_KEY) if key in stored}
            if kept:
                answers = {**(answers if isinstance(answers, dict) else {}), **kept}
            data['pre_course_answers'] = answers
        insurance = data.get('insurance_data')
        stored = saved.insurance_data if isinstance(saved.insurance_data, dict) else {}
        if 'id_version' in stored:
            data['insurance_data'] = {**(insurance if isinstance(insurance, dict) else {}),
                                      'id_version': stored['id_version']}

    def clean(self):
        data = super().clean()
        saved = self._locked_current()
        if saved.pk and (data.get('loaded_insurance_revision') or '0:0') != insurance_revision(saved):
            raise forms.ValidationError(STALE_ADMIN_FORM)
        reservation = data.get('reservation')
        if not reservation or not reservation.group.client_id:
            self._keep_server_keys(data, saved)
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
            dates=insurance_course_dates(reservation),
        ):
            raise forms.ValidationError(INSURANCE_CUTOFF_MESSAGE)
        self._keep_server_keys(data, saved)
        return data


class MemberDetailAdmin(ArchivedOrderAdmin):
    form = MemberDetailAdminForm
    readonly_fields = [
        *ArchivedOrderAdmin.readonly_fields,
        'insurance_premium_amount', 'insurance_premium_currency',
        'insurance_processing_status', 'insurance_premium_ledger_key',
    ]

    def save_model(self, request, obj, form, change):
        if change:
            saved = self.model.all_objects.select_for_update().only(
                'user', 'guardian', 'learner', 'evaluation_display_name',
            ).get(pk=obj.pk)
            obj.evaluation_display_name = saved.evaluation_display_name
        super().save_model(request, obj, form, change)
        if change and (saved.user_id, saved.guardian_id, saved.learner_id) != (obj.user_id, obj.guardian_id, obj.learner_id):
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
