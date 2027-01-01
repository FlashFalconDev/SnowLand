from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('booking', '0070_booking_one_time_charge_allocations')]

    operations = [
        migrations.AlterField(
            model_name='notificationtemplate',
            name='show_order_number',
            field=models.BooleanField(
                default=False, db_default=False, help_text='只用於付款完成 Email：顯示訂單號碼',
            ),
        ),
        migrations.AlterField(
            model_name='notificationtemplate',
            name='show_customer_name',
            field=models.BooleanField(
                default=False, db_default=False, help_text='只用於付款完成 Email：確認是收件人本人時顯示姓名',
            ),
        ),
    ]
