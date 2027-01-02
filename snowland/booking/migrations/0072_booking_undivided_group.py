from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('booking', '0071_payment_confirmation_template_db_defaults')]

    operations = [
        migrations.AddField(
            model_name='booking',
            name='undivided_group',
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
    ]
