import io

from django.test import SimpleTestCase
from openpyxl import load_workbook

from booking.order_import.template import TEMPLATE_PATH


class ImportTemplateEquipmentNoteTests(SimpleTestCase):
    def test_guide_says_blank_assistance_creates_no_addon(self):
        guide = load_workbook(io.BytesIO(TEMPLATE_PATH.read_bytes()))['填寫說明']
        self.assertIn('「協助狀況」留空＝不會建立「加購裝備協助」項目', guide['B5'].value)
