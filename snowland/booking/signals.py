from django.db import transaction
from django.contrib.auth import get_user_model
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver

from .models import CourseMedia, Payment, ReservationGroup


@receiver(post_delete, sender=CourseMedia)
def delete_private_course_file(sender, instance, **kwargs):
    if instance.file.name:
        storage, name = instance.file.storage, instance.file.name
        transaction.on_commit(lambda: storage.delete(name), using=kwargs.get('using'))


@receiver(post_delete, sender=ReservationGroup)
def delete_private_group_qr(sender, instance, **kwargs):
    if instance.line_group_qr.name:
        storage, name = instance.line_group_qr.storage, instance.line_group_qr.name
        transaction.on_commit(lambda: storage.delete(name), using=kwargs.get('using'), robust=True)


_ACCOUNT_FIELDS = {'email', 'first_name', 'last_name', 'is_active'}
_GROUP_FIELDS = {'user', 'user_id', 'booking_contact'}


@receiver(post_save, sender=get_user_model(), dispatch_uid='payment_name_confirmation_account')
def withdraw_name_confirmation_on_account_change(sender, instance, update_fields=None, **kwargs):
    if update_fields is None or _ACCOUNT_FIELDS & set(update_fields):
        from .payment_confirmation_fields import withdraw_if_changed
        withdraw_if_changed(group__user=instance.pk, confirmed_user=instance.pk)


@receiver(post_save, sender=ReservationGroup, dispatch_uid='payment_name_confirmation_order')
def withdraw_name_confirmation_on_order_change(sender, instance, created=False, update_fields=None, **kwargs):
    if not created and (update_fields is None or _GROUP_FIELDS & set(update_fields)):
        from .payment_confirmation_fields import withdraw_if_changed
        withdraw_if_changed(group=instance.pk)


def _direct_payment_delete(origin):
    return isinstance(origin, Payment) or getattr(origin, 'model', None) is Payment


@receiver(pre_delete, sender=Payment, dispatch_uid='payment_name_confirmation_payment_delete_lock')
def lock_order_on_payment_delete(sender, instance, origin, using, **kwargs):
    if _direct_payment_delete(origin):
        list(ReservationGroup.all_objects.using(using).select_for_update().filter(
            pk=instance.reservation_group_id,
        ).values_list('pk', flat=True))


@receiver(post_delete, sender=Payment, dispatch_uid='payment_name_confirmation_payment_delete')
def withdraw_name_confirmation_on_payment_delete(sender, instance, origin, **kwargs):
    # A parent cascade will delete the confirmation and its version. Only direct payment
    # deletion can change the recipient of an order that survives this operation.
    if _direct_payment_delete(origin) and instance.reservation_group_id:
        from .payment_confirmation_fields import withdraw_if_changed
        withdraw_if_changed(group=instance.reservation_group_id)
