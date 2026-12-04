from django.db import migrations, models
from django.utils import timezone


def reset_verification(apps, schema_editor):
    settings = apps.get_model('Client', 'ClientOutboundEmailSettings')
    settings.objects.using(schema_editor.connection.alias).update(
        enabled=False,
        last_tested_fingerprint='',
        pending_test_fingerprint='',
        updated_at=timezone.now(),
    )


class Migration(migrations.Migration):
    dependencies = [
        ('Client', '0020_clientoutboundemailsettings'),
    ]

    operations = [
        migrations.AddField(
            model_name='clientoutboundemailsettings',
            name='smtp_password',
            field=models.CharField(max_length=512, blank=True, default='', editable=False),
        ),
        # Credentials cannot be copied between the two storage formats. On
        # either migration direction, require re-entry and a successful test.
        migrations.RunPython(reset_verification, reset_verification),
        migrations.RemoveField(
            model_name='clientoutboundemailsettings',
            name='pending_test_password_ciphertext',
        ),
        migrations.RemoveField(
            model_name='clientoutboundemailsettings',
            name='smtp_password_ciphertext',
        ),
    ]
