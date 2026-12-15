from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('booking', '0058_memberdetail_evaluation_display_name'),
    ]

    operations = [
        migrations.AddField(
            model_name='reservationgroup',
            name='original_ordered_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='原始訂購日期'),
        ),
    ]
