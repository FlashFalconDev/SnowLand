import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('Resorts', '0001_initial'),
        ('booking', '0060_reservation_requires_support_confirmation'),
    ]

    operations = [
        migrations.AddField(
            model_name='reservation',
            name='billing_resort',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+',
                to='Resorts.resorts', verbose_name='帳算雪場',
            ),
        ),
        migrations.AddField(
            model_name='reservation',
            name='billing_resort_fixed',
            field=models.BooleanField(default=False, db_default=False, verbose_name='帳算雪場已固定'),
        ),
    ]
