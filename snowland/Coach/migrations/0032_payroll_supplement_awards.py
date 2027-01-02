from django.db import migrations, models
from django.db.models import OuterRef, Subquery


def backfill_legacy_supplements(apps, schema_editor):
    database = schema_editor.connection.alias
    Booking = apps.get_model('booking', 'Booking')
    Supplement = apps.get_model('Coach', 'PayrollCourseSupplement')
    source_orders = Booking._base_manager.using(database).filter(
        pk=OuterRef('booking_id'),
    ).values('reservation__group_id')[:1]
    Supplement._base_manager.using(database).filter(included_awards__isnull=True).update(
        source_order_id=Subquery(source_orders),
        included_awards=[],
    )


class Migration(migrations.Migration):
    dependencies = [
        ('Coach', '0031_coach_employment_dates'),
        ('booking', '0072_booking_undivided_group'),
    ]

    operations = [
        migrations.AddField(
            model_name='payrollcoursesupplement',
            name='source_order_id',
            field=models.PositiveBigIntegerField(db_index=True, null=True),
        ),
        migrations.AddField(
            model_name='payrollcoursesupplement',
            name='included_awards',
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.RunPython(backfill_legacy_supplements, migrations.RunPython.noop),
        # Backfill before making the column required so MySQL doesn't retain a temporary default.
        migrations.AlterField(
            model_name='payrollcoursesupplement',
            name='included_awards',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
