import django.core.validators
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('Coach', '0031_coach_employment_dates')]

    operations = [
        migrations.CreateModel(
            name='PayrollCourseSupplement',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('booking_id', models.PositiveBigIntegerField()),
                ('work_key', models.CharField(max_length=32)),
                ('source_order_id', models.PositiveBigIntegerField(db_index=True)),
                ('included_awards', models.JSONField(blank=True, default=list)),
                ('amount', models.PositiveIntegerField(validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(10000000)])),
                ('note', models.CharField(max_length=200)),
                ('verified_by_id', models.PositiveBigIntegerField()),
                ('verified_at', models.DateTimeField(auto_now_add=True)),
                ('source_statement', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='course_supplements', to='Coach.payrollstatement')),
            ],
            options={'constraints': [models.UniqueConstraint(fields=('source_statement', 'work_key'), name='uniq_payroll_supplement_work')]},
        ),
    ]
