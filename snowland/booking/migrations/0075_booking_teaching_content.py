from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('booking', '0074_booking_one_time_charge_allocations')]

    operations = [
        migrations.AddField(
            model_name='booking',
            name='teaching_content',
            field=models.TextField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='booking',
            name='undivided_group',
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
    ]
