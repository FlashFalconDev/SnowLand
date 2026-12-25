import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    """Additive only: a new table. Old code ignores it, so rolling deploys are safe."""

    dependencies = [
        ('Client', '0018_site_translation'),
        ('chatbooking', '0004_linechannelbinding'),
    ]

    operations = [
        migrations.CreateModel(
            name='LineUserProfile',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('line_channel_id', models.CharField(blank=True, default='', max_length=64)),
                ('external_user_id', models.CharField(max_length=255)),
                ('display_name', models.CharField(blank=True, default='', max_length=100)),
                ('picture_url', models.CharField(blank=True, default='', max_length=500)),
                ('status', models.CharField(choices=[('ok', 'OK'), ('failed', 'Failed')], default='ok', max_length=16)),
                ('fetched_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('client', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='line_user_profiles', to='Client.client')),
            ],
        ),
        migrations.AddConstraint(
            model_name='lineuserprofile',
            constraint=models.UniqueConstraint(fields=('client', 'line_channel_id', 'external_user_id'), name='chatbooking_unique_line_user_profile'),
        ),
    ]
