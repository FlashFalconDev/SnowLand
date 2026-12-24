from django.db import migrations, models


def infer_flags(apps, schema_editor):
    """Existing payment_confirmed Email templates keep what they already typed by hand."""
    Template = apps.get_model('booking', 'NotificationTemplate')
    for template in Template.objects.filter(event='payment_confirmed', channel='email'):
        text = f'{template.subject}\n{template.body}'
        template.show_order_number = '{order_number}' in text
        template.show_customer_name = '{customer_name}' in text
        template.save(update_fields=['show_order_number', 'show_customer_name'])


class Migration(migrations.Migration):

    dependencies = [
        ('booking', '0062_memberdetail_lesson_source'),
    ]

    operations = [
        migrations.AddField(
            model_name='notificationtemplate',
            name='show_order_number',
            field=models.BooleanField(default=False, db_default=False, help_text='只用於付款完成 Email：顯示訂單號碼'),
        ),
        migrations.AddField(
            model_name='notificationtemplate',
            name='show_customer_name',
            field=models.BooleanField(default=False, db_default=False, help_text='只用於付款完成 Email：確認是收件人本人時顯示姓名'),
        ),
        migrations.RunPython(infer_flags, migrations.RunPython.noop),
    ]
