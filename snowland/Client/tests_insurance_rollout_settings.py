from datetime import date

from django.test import TestCase

from Client.models import Client, ModuleInfo, ModuleSetting
from Client.tenant_settings import insurance_cutoff_days, minor_insurance_first_lesson_date


def set_minor_insurance_rollout(client, value):
    """Set only the rollout key in a test tenant's booking JSON."""
    module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': 'QA booking'})
    row, _ = ModuleSetting.objects.get_or_create(client=client, module=module)
    row.settings = {
        **row.settings, 'minor_insurance_first_lesson_date': value.isoformat() if isinstance(value, date) else value,
    }
    row.save(update_fields=['settings'])
    return row


class MinorInsuranceRolloutSettingsTests(TestCase):
    def setUp(self):
        self.snowland = Client.objects.create(name='QA SnowLand', internal_code='snowland')
        self.other = Client.objects.create(name='QA Other', internal_code='qa-other')
        self.valid = date(2027, 1, 22)

    def test_setting_valid_date_preserves_cutoff_and_per_lesson_coach_fees(self):
        row = set_minor_insurance_rollout(self.snowland, None)
        existing = {'insurance_cutoff_days': 3, 'lesson_coach_fees': {'enabled': True, 'templates': {'12': 'waive'}}}
        row.settings = existing
        row.save(update_fields=['settings'])
        set_minor_insurance_rollout(self.snowland, self.valid)
        row.refresh_from_db()
        self.assertEqual(row.settings, {**existing, 'minor_insurance_first_lesson_date': '2027-01-22'})
        self.assertEqual(insurance_cutoff_days(self.snowland), 3)
        self.assertEqual(minor_insurance_first_lesson_date(self.snowland), self.valid)

    def test_no_booking_row_or_blank_setting_keeps_rollout_closed(self):
        self.assertIsNone(minor_insurance_first_lesson_date(self.snowland))
        for value in (None, '', ' '):
            with self.subTest(value=value):
                set_minor_insurance_rollout(self.snowland, value)
                self.assertIsNone(minor_insurance_first_lesson_date(self.snowland))

    def test_invalid_dates_and_non_string_values_keep_rollout_closed(self):
        for value in ('20270122', '2027-01-32', '2027/01/22', '2027-1-22', '2027-W03-5', True, 20270122, {}):
            with self.subTest(value=value):
                set_minor_insurance_rollout(self.snowland, value)
                self.assertIsNone(minor_insurance_first_lesson_date(self.snowland))

    def test_disabled_module_or_tenant_row_keeps_rollout_closed(self):
        row = set_minor_insurance_rollout(self.snowland, self.valid)
        row.is_active = False
        row.save(update_fields=['is_active'])
        self.assertIsNone(minor_insurance_first_lesson_date(self.snowland))
        row.is_active = True
        row.save(update_fields=['is_active'])
        row.module.is_active = False
        row.module.save(update_fields=['is_active'])
        self.assertIsNone(minor_insurance_first_lesson_date(self.snowland))

    def test_other_tenant_cannot_enable_or_supply_snowland_rollout(self):
        set_minor_insurance_rollout(self.other, self.valid)
        self.assertIsNone(minor_insurance_first_lesson_date(self.snowland))
        with self.assertNumQueries(0):
            self.assertIsNone(minor_insurance_first_lesson_date(self.other))
