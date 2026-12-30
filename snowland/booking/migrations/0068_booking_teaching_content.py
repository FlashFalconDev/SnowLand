from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('booking', '0067_merge_lesson_sources_and_payment')]

    operations = [
        migrations.AddField(
            model_name='booking',
            name='teaching_content',
            field=models.TextField(blank=True, editable=False, null=True),
        ),
    ]
