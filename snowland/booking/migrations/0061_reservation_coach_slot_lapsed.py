from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('booking', '0060_reservation_requires_support_confirmation'),
    ]

    operations = [
        migrations.AddField(
            model_name='reservation',
            name='coach_slot_lapsed',
            field=models.BooleanField(db_default=False, default=False, editable=False, verbose_name='指定教練名額已失效'),
        ),
    ]
