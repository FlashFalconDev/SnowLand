from django.core.validators import MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('Coursekit', '0021_order_usage_rollups'),
    ]

    operations = [
        migrations.AddField(
            model_name='coursetype',
            name='admin_display_order',
            field=models.IntegerField(null=True, blank=True, editable=False, validators=[MinValueValidator(1)]),
        ),
    ]
