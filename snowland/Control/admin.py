from django.contrib import admin
from django import forms
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q

from booking.evaluation_display_names import set_evaluation_display_name
from booking.models import LearnerProfile, MemberDetail, Reservation
from Client.admin import PlatformOnlyAdmin
from .models import UserProfile, TenantStaffMembership


admin.site.unregister(User)


@admin.register(User)
class AccountAdmin(UserAdmin):
    def delete_model(self, request, obj):
        self.delete_queryset(request, User.objects.filter(pk=obj.pk))

    @transaction.atomic
    def delete_queryset(self, request, queryset):
        user_ids = list(queryset.order_by('pk').select_for_update().values_list('pk', flat=True))
        profiles = LearnerProfile.objects.filter(owner_id__in=user_ids)
        deleted_reservations = Reservation.all_objects.filter(group__user_id__in=user_ids)
        # Deleting a guardian or learner profile detaches seats that survive the account deletion.
        seats = MemberDetail.all_objects.select_for_update().filter(
            Q(guardian_id__in=user_ids) | Q(learner_id__in=profiles),
            evaluation_display_name__isnull=False,
        ).exclude(user_id__in=user_ids).exclude(reservation_id__in=deleted_reservations)
        for seat in seats.only('evaluation_display_name').order_by('pk'):
            set_evaluation_display_name(seat, None, actor=request.user)
        super().delete_queryset(request, User.objects.filter(pk__in=user_ids))


class UserProfileAdmin(PlatformOnlyAdmin):
    list_display = ('user', 'is_manager_display', 'is_coach_display')

    def is_manager_display(self, obj):
        return '✅' if obj.is_manager else '❌'
    is_manager_display.short_description = '管理者'

    def is_coach_display(self, obj):
        return '✅' if obj.is_coach else '❌'
    is_coach_display.short_description = '教練'

admin.site.register(UserProfile, UserProfileAdmin)


class TenantStaffForm(forms.ModelForm):
    class Meta:
        model = TenantStaffMembership
        fields = '__all__'

    def clean(self):
        values = super().clean()
        client = values.get('client')
        campuses = values.get('campuses')
        if client and campuses is not None and campuses.exclude(client=client).exists():
            self.add_error('campuses','只能指派這所學校的校區。')
        return values


@admin.register(TenantStaffMembership)
class TenantStaffAdmin(PlatformOnlyAdmin):
    form = TenantStaffForm
    list_display = ['user','client','role','is_manager','is_coach']
    list_filter = ['client','role','is_manager','is_coach']
    search_fields = ['user__email','user__username','client__internal_code']
    autocomplete_fields = ['user','client']
    filter_horizontal = ['campuses']
