from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('booking', '0059_reservationgroup_original_ordered_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='reservation',
            name='requires_support_confirmation',
            field=models.BooleanField(db_default=False, default=False, verbose_name='需客服以支援教練確認'),
        ),
    ]
