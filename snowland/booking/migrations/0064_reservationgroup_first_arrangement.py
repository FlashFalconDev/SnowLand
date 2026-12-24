from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('booking', '0062_memberdetail_lesson_source')]

    operations = [
        migrations.AddField(
            model_name='reservationgroup',
            name='arrangement_tracked',
            field=models.BooleanField(db_default=False, default=False, editable=False),
        ),
        migrations.AddField(
            model_name='reservationgroup',
            name='first_arranged_at',
            field=models.DateTimeField(blank=True, editable=False, null=True, verbose_name='首次安排時間'),
        ),
    ]
