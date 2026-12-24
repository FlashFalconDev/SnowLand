import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """Additive table only. Rolling back to the previous code leaves it unused; dropping it withdraws every confirmation."""

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('booking', '0070_payment_confirmation_template_flags'),
    ]

    operations = [
        migrations.CreateModel(
            name='PaymentRecipientNameConfirmation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('confirmed_name', models.CharField(max_length=150)),
                ('confirmed_address', models.CharField(max_length=254)),
                ('confirmed_address_source', models.CharField(blank=True, default='', max_length=20)),
                ('confirmed_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('invalidated_at', models.DateTimeField(blank=True, null=True)),
                ('confirmed_user', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('confirmed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('group', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='payment_recipient_name_confirmation', to='booking.reservationgroup')),
            ],
        ),
        migrations.CreateModel(
            name='PaymentRecipientIdentityVersion',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('epoch', models.BigIntegerField(default=0)),
                ('group', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='booking.reservationgroup', db_constraint=False)),
            ],
        ),
    ]
