from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError
import django.db.models.deletion


def protect_added_lesson_sources(apps, schema_editor):
    MemberDetail = apps.get_model('booking', 'MemberDetail')
    if MemberDetail._base_manager.using(schema_editor.connection.alias).filter(lesson_source__isnull=False).exists():
        raise IrreversibleError('Cannot reverse added lesson source links while additional lesson evidence exists.')


class Migration(migrations.Migration):
    dependencies = [('booking', '0061_lesson_member_origin')]

    operations = [
        migrations.AddField(
            model_name='memberdetail',
            name='lesson_source',
            field=models.ForeignKey(
                to='booking.lessonmemberorigin', on_delete=django.db.models.deletion.PROTECT,
                null=True, blank=True, editable=False, related_name='additional_lesson_members',
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, protect_added_lesson_sources),
    ]
