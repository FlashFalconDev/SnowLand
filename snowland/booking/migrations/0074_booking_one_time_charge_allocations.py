from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('booking', '0073_designated_coach_transfers')]

    operations = [
        migrations.AddField(
            model_name='booking',
            name='one_time_charge_allocations',
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
    ]
