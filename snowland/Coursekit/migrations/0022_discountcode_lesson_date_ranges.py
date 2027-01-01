from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('Coursekit', '0021_order_usage_rollups')]

    operations = [
        migrations.SeparateDatabaseAndState(
            # Keep SQL NULL available for rows inserted by the previous release.
            database_operations=[migrations.AddField(
                model_name='discountcode',
                name='lesson_date_ranges',
                field=models.JSONField(null=True),
            )],
            state_operations=[migrations.AddField(
                model_name='discountcode',
                name='lesson_date_ranges',
                field=models.JSONField(default=list, null=True, blank=True, verbose_name='可用的上課日期'),
            )],
        ),
    ]
