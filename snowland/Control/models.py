from django.db import models
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.dispatch import receiver

# Create your models here.
class UserProfile(models.Model):
    ROLE_CHOICES = [
        ('hq_admin', '總部管理員'),
        ('marketing', '行銷人員'),
        ('web_editor', '網頁人員'),
        ('insurance', '保險人員'),
        ('assistant', '行政小幫手'),
        ('campus_principal', '校區校長'),
        ('campus_manager', '校區主管'),
        ('coach', '教練'),
        ('photographer', '攝影人員'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE)
    is_manager = models.BooleanField(default=False)
    is_coach = models.BooleanField(default=False)
    admin_permissions = models.JSONField(default=None, blank=True, null=True)
    role = models.CharField(max_length=30, choices=ROLE_CHOICES, blank=True, default='')
    campuses = models.ManyToManyField('Resorts.Campus', blank=True, related_name='staff_profiles')
    manager_client = models.ForeignKey('Client.Client', blank=True, null=True, on_delete=models.PROTECT)

    def __str__(self):
        return self.user.username
    class Meta:
        verbose_name = '使用者權限'
        verbose_name_plural = '使用者權限'

@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.create(user=instance)


class TenantStaffMembership(models.Model):
    """School-specific authority; authentication remains on the shared User."""
    ROLE_CHOICES = UserProfile.ROLE_CHOICES
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tenant_staff_memberships')
    client = models.ForeignKey('Client.Client', on_delete=models.PROTECT, related_name='staff_memberships')
    is_manager = models.BooleanField(default=False)
    is_coach = models.BooleanField(default=False)
    vehicle_petty_cash_apply = models.BooleanField(default=False, db_default=False)
    role = models.CharField(max_length=30, choices=ROLE_CHOICES, blank=True, default='')
    admin_permissions = models.JSONField(default=None, blank=True, null=True)
    campuses = models.ManyToManyField('Resorts.Campus', blank=True, related_name='staff_memberships')

    positions = models.ManyToManyField('TenantStaffPosition', blank=True, related_name='memberships')

    # Null preserves the campus scope of memberships created before explicit scope selection.
    all_campuses = models.BooleanField(default=None, null=True, blank=True)

    @property
    def manager_client_id(self):
        return self.client_id if self.is_manager else None

    class Meta:
        constraints = [models.UniqueConstraint(fields=['client', 'user'], name='unique_staff_membership_client_user')]


class TenantStaffPosition(models.Model):
    client = models.ForeignKey('Client.Client', on_delete=models.CASCADE, related_name='staff_positions')
    name = models.CharField(max_length=100)
    role = models.CharField(max_length=30, blank=True, default='')
    permissions = models.JSONField(default=list, blank=True, null=True)
    all_campuses = models.BooleanField(default=False)
    campuses = models.ManyToManyField('Resorts.Campus', blank=True, related_name='staff_positions')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['client', 'name'], name='unique_staff_position_name')]

    def __str__(self):
        return self.name
