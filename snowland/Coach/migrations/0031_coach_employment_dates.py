from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('Coach', '0030_payroll_course_supplement')]

    operations = [
        migrations.AddField(
            model_name='coach',
            name='employment_start',
            field=models.DateField(null=True, blank=True, verbose_name='到職日'),
        ),
        migrations.AddField(
            model_name='coach',
            name='employment_end',
            field=models.DateField(null=True, blank=True, verbose_name='離職日'),
        ),
    ]
