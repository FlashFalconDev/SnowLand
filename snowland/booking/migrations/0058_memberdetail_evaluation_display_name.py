from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('booking', '0057_schedule_lock_and_publication'),
    ]

    operations = [
        migrations.AddField(
            model_name='memberdetail',
            name='evaluation_display_name',
            field=models.CharField(blank=True, editable=False, max_length=60, null=True),
        ),
    ]
