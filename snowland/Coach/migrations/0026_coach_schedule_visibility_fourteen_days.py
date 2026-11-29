from django.db import migrations, models


def adopt_fourteen_day_default(apps, schema_editor):
    Coach = apps.get_model('Coach', 'Coach')
    # The old default and an explicit 10-day selection share the same value.
    Coach.objects.using(schema_editor.connection.alias).filter(
        schedule_visibility='ten_days',
    ).update(schedule_visibility='fourteen_days')


class Migration(migrations.Migration):
    dependencies = [('Coach', '0025_order_soft_delete')]

    operations = [
        migrations.AlterField(
            model_name='coach',
            name='schedule_visibility',
            field=models.CharField(
                choices=[
                    ('ten_days', '過往及未來 10 天'),
                    ('fourteen_days', '過往及未來 14 天'),
                    ('full', '全部課程'),
                ],
                default='fourteen_days',
                max_length=20,
                verbose_name='課程可見範圍',
            ),
        ),
        # Reversing the field state must preserve any explicit choices made since the backfill.
        migrations.RunPython(adopt_fourteen_day_default, migrations.RunPython.noop),
    ]
