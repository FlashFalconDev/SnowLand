from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError
import django.db.models.deletion


def protect_lesson_member_origins(apps, schema_editor):
    LessonMemberOrigin = apps.get_model('booking', 'LessonMemberOrigin')
    if not LessonMemberOrigin.objects.using(schema_editor.connection.alias).exists():
        return
    raise IrreversibleError(
        'Cannot reverse booking.0061_lesson_member_origin while LessonMemberOrigin records exist; '
        'lesson member provenance must be preserved.'
    )


class Migration(migrations.Migration):
    dependencies = [
        ('booking', '0060_reservation_requires_support_confirmation'),
    ]

    operations = [
        migrations.CreateModel(
            name='LessonMemberOrigin',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('evidence_kind', models.CharField(max_length=32)),
                ('booking', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='member_origins', to='booking.booking')),
                ('logical_member', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='logical_lesson_origins', to='booking.memberdetail')),
                ('original_member', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='original_lesson_origins', to='booking.memberdetail')),
                ('original_reservation', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='original_lesson_members', to='booking.reservation')),
                ('revision', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='lesson_member_origins', to='booking.orderrevision')),
            ],
            options={
                'indexes': [models.Index(fields=['booking', 'revision'], name='sl_origin_lesson_revision')],
                'constraints': [
                    models.UniqueConstraint(fields=('revision', 'booking', 'logical_member'), name='sl_origin_revision_lesson_seat'),
                    models.UniqueConstraint(fields=('revision', 'booking', 'original_member'), name='sl_origin_revision_lesson_original'),
                ],
            },
        ),
        migrations.RunPython(migrations.RunPython.noop, protect_lesson_member_origins),
    ]
