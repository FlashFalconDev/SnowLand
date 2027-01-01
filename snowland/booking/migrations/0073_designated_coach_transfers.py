import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('Client', '0022_client_email_policy'),
        ('booking', '0072_merge_d0_and_payment_confirmation'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='stafflinkcapacityhold',
            name='coach_transfer_until',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name='StaffLinkCoachHold',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('source_reservation_id', models.PositiveBigIntegerField()),
                ('source_booking_id', models.PositiveBigIntegerField()),
                ('source_coach_id', models.PositiveBigIntegerField()),
                ('source_resort_id', models.PositiveBigIntegerField()),
                ('source_template_id', models.PositiveBigIntegerField(blank=True, null=True)),
                ('coach_id', models.PositiveBigIntegerField()),
                ('date', models.DateField(db_index=True)),
                ('start_time', models.TimeField()),
                ('end_time', models.TimeField()),
                ('capacity_hold', models.ForeignKey(
                    db_constraint=False, on_delete=django.db.models.deletion.CASCADE, to='booking.stafflinkcapacityhold',
                )),
            ],
        ),
        migrations.CreateModel(
            name='CheckoutSubmission',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('request_id', models.UUIDField()),
                ('request_digest', models.CharField(max_length=64)),
                ('response', models.JSONField()),
                ('client', models.ForeignKey(
                    db_constraint=False, on_delete=django.db.models.deletion.CASCADE, to='Client.client',
                )),
                ('user', models.ForeignKey(
                    db_constraint=False, on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL,
                )),
            ],
            options={
                'constraints': [models.UniqueConstraint(
                    fields=('client', 'user', 'request_id'), name='booking_checkout_submission_key',
                )],
            },
        ),
    ]
