"""Supply current tenant catalog options without changing the locked import sheet."""

from copy import copy
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.writer.excel import ExcelWriter

from Coursekit.models import CourseCategory, CourseTemplate
from Resorts.models import Campus, Resorts
from booking.models import ABILITY_LEVEL_CHOICES, Payment, Reservation

from .parser import (
    CUSTOMER_COACH, ORIGINAL_ORDERED,
    ACTUAL, ADDON_FEE, ADDON_ID, ATTACH, COACH_FEE, EXPECTED, GENERAL, MAIN_BOOKING, MAIN_NUMBER, NUMBER_TYPE, PHOTO, PHOTO_DAY,
    PHOTO_HEADERS, PHOTO_MODE, PHOTO_PEOPLE, PHOTO_TEMPLATE, SHEET_NAME, SOURCE_NUMBER, STANDALONE, SYSTEM_NUMBER,
)
from .validation import (
    ABILITY_ALIASES, ADDON_MARKER, IMPORT_EQUIPMENT_CHOICES, LANGUAGE_ALIASES, METHOD_ALIASES, PAID_ALIASES, PAID_CHOICES,
    BANK_LAST_FIVE, CAMPUS, EMAIL, END, KEY, METHOD, NAME, NOTE, PAID, PHONE, POSTED, RESORT, START, course_label, template_resort_ids,
)

TEMPLATE_PATH = Path(__file__).parent / 'assets' / 'snowland-order-import-template.xlsx'
PHOTO_TEMPLATE_FILENAME = 'snowland-photo-import-template.xlsx'


def photo_workbook():
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET_NAME
    sheet.append(PHOTO_HEADERS)
    instructions = {
        PHOTO_MODE: '必填「掛回」或「獨立」',
        CAMPUS: '必填代碼或名稱，選全部校區仍須填寫。',
        NUMBER_TYPE: '掛回必填，依選項選單號類型',
        MAIN_NUMBER: '掛回必填，依單號類型取用，詳見填寫說明。',
        MAIN_BOOKING: '掛回選填，多堂且拍攝日期、開始時間或雪場無法區分時填。',
        ADDON_ID: '掛回選填，重送同筆時沿用原識別。',
        PHOTO_TEMPLATE: '兩種模式必填，獨立須填啟用的攝影課程名稱或 ID。',
        RESORT: '獨立必填。掛回可用來篩選主堂。',
        KEY: '獨立必填，每張訂單使用不同單號。',
        PHOTO_DAY: '獨立必填。掛回選填，填主課那堂的日期即可指定是哪一堂。',
        START: '獨立必填。掛回選填，同一天有多堂時填，用來指定是哪一堂。',
        END: '獨立必填。掛回不使用，可留空。',
        EXPECTED: '獨立必填，填本攝影單的台幣應收；掛回留空。',
        ACTUAL: '獨立必填，填本攝影單的台幣實收；掛回留空。',
        POSTED: '獨立依學校設定',
        BANK_LAST_FIVE: '獨立匯款選填',
        NOTE: '兩種模式選填',
    }
    sheet.append(['正式留空，從第 5 列開始填。', *(
        instructions.get(column, '獨立必填') for column in PHOTO_HEADERS[1:]
    )])
    examples = [
        {PHOTO_MODE: ATTACH, CAMPUS: 'demo', NUMBER_TYPE: SOURCE_NUMBER, MAIN_NUMBER: 'DEMO-SKI',
         PHOTO_TEMPLATE: '攝影加購', ADDON_ID: 'DEMO-ADDON'},
        {PHOTO_MODE: STANDALONE, KEY: 'DEMO-PHOTO', CAMPUS: 'demo', RESORT: '範例雪場', PHOTO_TEMPLATE: '範例攝影方案',
         PHOTO_DAY: '2027-01-20', START: '09:00', END: '12:00', PHOTO_PEOPLE: 2,
         NAME: '範例聯絡人', PHONE: '0900000000', EMAIL: 'photo@example.com',
         EXPECTED: 4000, ACTUAL: 3500, PAID: '已付款', METHOD: '匯款'},
    ]
    for example in examples:
        sheet.append(['範例', *(example.get(column) for column in PHOTO_HEADERS[1:])])
    for cell in sheet[1]:
        cell.fill = PatternFill('solid', fgColor='1E3A5F')
        cell.font = Font(name='Microsoft JhengHei', color='FFFFFF', bold=True)
        sheet.column_dimensions[cell.column_letter].width = 23
    for cell in sheet[2]:
        cell.alignment = Alignment(wrap_text=True, vertical='top')
        cell.fill = PatternFill('solid', fgColor='E7EFF8')
    sheet.row_dimensions[2].height = 48
    sheet.freeze_panes = 'C3'
    for column in (MAIN_NUMBER, ADDON_ID, KEY, PHONE, BANK_LAST_FIVE):
        sheet.column_dimensions[get_column_letter(PHOTO_HEADERS.index(column) + 1)].number_format = '@'
    for column, choices in ((PHOTO_MODE, (ATTACH, STANDALONE)), (NUMBER_TYPE, (SYSTEM_NUMBER, SOURCE_NUMBER))):
        letter = get_column_letter(PHOTO_HEADERS.index(column) + 1)
        rule = DataValidation(type='list', formula1='"' + ','.join(choices) + '"', showErrorMessage=True)
        sheet.add_data_validation(rule)
        rule.add(f'{letter}5:{letter}1048576')

    guide = book.create_sheet('填寫說明')
    guide.column_dimensions['A'].width = 100
    for line in (
        '正式資料從第 5 列開始。每列填寫一筆掛回或一張獨立攝影訂單。',
        '掛回時，填主課的校區代碼或名稱、單號類型、主課訂單編號與攝影項目。選「全部校區」仍會依這一列填的校區比對。',
        '選「系統訂單編號」時，從主課訂單詳情複製同名欄位。請勿填訂單列表顯示的 YYYYMMDD-NNNN。',
        '選「原匯入訂單編號」時，填當初匯入主課的檔案 B 欄「匯入訂單編號」。',
        '預覽會顯示主堂，補記後由行政安排。',
        '掛回可以用拍攝日期（和開始時間）指定是哪一天那堂主課，也可以填雪場或主堂 ID；預覽會顯示掛到哪一堂。',
        '掛回只補記項目，攝影金額依一般課程範本在主課列填寫。匯入訂單編號、拍攝人數、聯絡、金額與付款欄全部留空。',
        '重送同筆掛回時可沿用加購識別。預覽會顯示主堂已記錄的隨單加購金額。',
        '獨立：主課欄留空。參照「選項」填啟用的攝影項目、雪場與時段，另填日期、人數、聯絡和付款資料。',
        '獨立攝影只匯入已實際收款的台幣訂單。應收與實收請照實填，由後台「對帳與差額」結清差額。',
    ):
        guide.append([line])
        guide.cell(guide.max_row, 1).alignment = Alignment(wrap_text=True, vertical='top')
        guide.row_dimensions[guide.max_row].height = 33
    options = book.create_sheet('選項')
    for letter, width in zip('ABCD', (24, 24, 44, 35)):
        options.column_dimensions[letter].width = width
    options.freeze_panes = 'A4'
    options.append(['雪地攝影可用選項'])
    options.append([''])
    options.append(['類型', '代碼', '名稱', '適用校區或雪場'])
    return book


def build_template():
    """Rebuild the bundled workbook as reproducible XLSX bytes."""
    book = load_workbook(TEMPLATE_PATH)
    sheet = book[SHEET_NAME]
    sheet['A2'] = '正式留空\n從第 7 列開始填。'
    sheet['B2'] = '每堂必填\n同一團連續天要合成一單時，各堂複製相同單號。不同單號會各自建單。'
    sheet['H2'] = f'每列必填\n主課照「選項」填。同單攝影另列填項目，堂次備註寫「{ADDON_MARKER}」。'
    sheet['P2'] = '選填\n填行政安排的教練姓名或 ID。客人指定填 AF 欄。兩欄留空或填「不指定」會自動排課。'
    sheet['Q2'] = '每堂必填\n填這一堂分到的台幣實收，含這堂已收的攝影加購。整單實收填首列 AB。同價多堂請填 Y 與適用的 Z。'
    sheet['R2'] = '只填首列\n必填「已付款」，表示回填已收款項。'
    sheet['V2'] = f'選填／可後補\n同單攝影整格只寫「{ADDON_MARKER}」。日期、時間、人數、程度、金額留空。'
    sheet['Y2'] = '選填\n填正確的折扣前總額（含指定費與加購）。有拆帳或差價必填。'
    sheet['Z2'] = '選填\n留空為 0，可填 200 或 -200，折扣不得超過原價。'
    sheet['AB2'] = '只填首列\n多堂或有差價必填整單實收，須等於各堂 Q 欄加總。待補款／待退款到後台結清。'
    for column, header in (('AD', COACH_FEE), ('AE', ADDON_FEE)):
        sheet[f'{column}1'] = header
        sheet[f'{column}2'] = '主課列選填\n填非負整數。留空表示未知，0 表示確認無此費用。填金額時必填原價。'
        for row in (1, 2):
            sheet[f'{column}{row}']._style = copy(sheet[f'Y{row}']._style)
        sheet.column_dimensions[column].width = 24
    sheet['AF1'] = CUSTOMER_COACH
    sheet['AF2'] = '選填\n填客人指定的教練姓名或 ID。此欄優先於 P 欄，依現行規則計算指定費。'
    for row in (1, 2):
        sheet[f'AF{row}']._style = copy(sheet[f'P{row}']._style)
    sheet.column_dimensions['AF'].width = 26
    sheet['AG1'] = ORIGINAL_ORDERED
    sheet['AG2'] = '選填，只填首列\n客人實際下單的日期，YYYY-MM-DD 或 YYYY/MM/DD，可加時間。留空則以匯入當天為訂購日期。'
    for row in (1, 2):
        sheet[f'AG{row}']._style = copy(sheet[f'AF{row}']._style)
    sheet.column_dimensions['AG'].width = 26
    sheet.row_dimensions[2].height = 84

    for example_row, source_row in ((5, 3), (6, 4)):
        sheet.row_dimensions[example_row].height = sheet.row_dimensions[source_row].height
        for source, target in zip(sheet[source_row], sheet[example_row]):
            target._style = copy(source._style)
            target.value = source.value if example_row == 5 else None
    sheet['A6'] = '範例'
    sheet['B5'] = sheet['B6'] = 'DEMO-002'
    sheet['E5'] = 'photo-demo@example.com'
    sheet['U5'] = '虛構範例：滑雪主課與攝影同單。'
    sheet['Q5'] = sheet['AB5'] = 5000
    sheet['Y5'] = 5200
    sheet['AD5'] = 0
    sheet['AE5'] = 1000
    sheet['H6'] = '攝影加購（範例）'
    sheet['V6'] = ADDON_MARKER

    prompt_range = 'V7:V1048576'
    price_prompts = {
        'Q5:Q1048576': '填分給這堂的台幣實收，包含這堂已收的攝影費。整單實收填首列 AB。',
        'Y5:Y1048576': '填含指定費與加購的折扣前金額。拆帳或有差價時必填。',
        'AB5:AB1048576': '多堂或有差價時首列必填。整單實收須等於各堂 Q 欄加總。',
    }
    for rule in list(sheet.data_validations.dataValidation):
        cell_range = str(rule.sqref)
        if cell_range == prompt_range:
            sheet.data_validations.dataValidation.remove(rule)
        elif cell_range in price_prompts:
            rule.prompt = price_prompts[cell_range]
    # Omit the validation type and formulas so any lesson note can be entered.
    prompt = DataValidation(
        allow_blank=True, showInputMessage=True, showErrorMessage=False,
        promptTitle='堂次備註',
        prompt=f'攝影和滑雪課同單時，這格只寫「{ADDON_MARKER}」。加購列的排課資料及金額留空。',
    )
    prompt.add(prompt_range)
    sheet.add_data_validation(prompt)

    guide = book['填寫說明']
    guide['A2'] = '正式資料從第 7 列開始'
    guide['B4'] = '首列填聯絡人、電話、信箱、校區、付款狀態和方式。只匯入已收到款項的台幣訂單。後續列的聯絡和付款欄可留空。'
    guide['B5'] = (
        '用「選項」查雪場、課程和啟用時段。每堂一列，填日期、時間、人數和程度。'
        '同一團連續天要合成一單，各堂 B 欄複製相同單號。教練留空或填「不指定」，符合排課條件時會優先安排同一位教練。'
        '「協助狀況」留空＝不會建立「加購裝備協助」項目；要加購請填「加購協助時間」。'
    )
    guide.row_dimensions[5].height = 84
    guide['B6'] = (
        'Q 填每堂分到的實收。多堂或有差價時，首列 AB 必填整單實收。'
        '例如兩堂 Q 各填 4,000 元、2,500 元，首列 AB 填 6,500 元。'
        '應收＝Y 原價－Z 折扣。各堂實收相同或有差價時，請逐堂填正確的原價與適用的折扣。'
        '整單有差額會建成待補款／待退款，之後在後台「對帳與差額」結清。各堂差額互抵時只顯示警告。'
    )
    guide.row_dimensions[6].height = 84
    guide['B7'] = '確認前先核對待補事項、各堂分攤和滿堂狀態。建單後佔用名額。未指定的課程尚未開始且雪場開啟自動排課時，系統會嘗試排課。請核對匯入結果。'
    guide['B8'] = (
        f'攝影和滑雪課同單時另填一列，匯入訂單編號與主課相同。H 欄填攝影項目，V 欄「堂次備註」整格只寫「{ADDON_MARKER}」。\n'
        '加購列的上課日期、開始與結束時間、學員人數、程度、姓名、語言、教練、協助狀況、各項金額及折扣原因都留空。\n'
        '攝影應收填在對應主課的 AE，並計入該堂原價（Y）。攝影實收也要計入同一堂 Q。首列 AB「已收款金額」填各主課實收加總。\n'
        '範例主課原價 4,200 元、折扣 200 元，攝影 1,000 元已收清。主課列填 Y 5,200、Z −200、AE 1,000、Q 5,000；一堂的首列 AB 即填 5,000。'
    )
    guide.row_dimensions[8].height = 112
    guide['B9'] = '獨立攝影課請用雪地攝影範本。課前資料建單後再補。跨訂單湊班、外幣、分期及既有退款請由行政個別處理。'
    guide['D28'] = '行政已安排請填教練姓名或 ID，同名請填 ID。留空或填「不指定」會依上課時間與雪場設定嘗試自動排課。'
    guide['D30'] = '填「已付款」或「已收清」。有待補或待退時，仍按實際已收款填寫金額。'
    guide['D37'] = '填含指定費及加購的折扣前台幣金額。拆帳或有差價時必填，其他情形留空則用本堂已付加折扣推算。'
    guide['D38'] = '填 200 或 -200 均代表折抵 200 元，留空為 0。原價減折扣為本堂應收。'
    guide['D40'] = '多堂或有堂次差價時首列 AB 必填，須等於各堂 Q 欄加總。'

    serialized = BytesIO()
    with ZipFile(serialized, 'w', ZIP_DEFLATED) as archive:
        # Preserve the workbook's core properties, including its modified time.
        ExcelWriter(book, archive).write_data()

    output = BytesIO()
    with ZipFile(serialized) as source, ZipFile(output, 'w') as target:
        for name in source.namelist():
            data = source.read(name)
            if name.startswith('xl/worksheets/') and name.endswith('.xml'):
                # et_xmlfile writes worksheet XML in text mode with native newlines.
                data = data.replace(b'&#13;', b'\r').replace(b'\r\n', b'\n').replace(b'\r', b'\n')
            member = ZipInfo(name)  # Use the fixed ZIP epoch for every member.
            member.create_system = 0
            target.writestr(member, data, compress_type=ZIP_DEFLATED)
    return output.getvalue()


def workbook_for_tenant(tenant, *, import_type=GENERAL, campus_ids=None):
    photo = import_type == PHOTO
    book = photo_workbook() if photo else load_workbook(TEMPLATE_PATH)
    options = book['選項']
    options['A2'] = '下方是本校目前啟用的選項。請依同一校區與雪場的課程時段填寫。'
    if photo:
        choices = ((PHOTO_MODE, ((ATTACH, ATTACH), (STANDALONE, STANDALONE))),
                   (NUMBER_TYPE, ((SYSTEM_NUMBER, SYSTEM_NUMBER), (SOURCE_NUMBER, SOURCE_NUMBER))),
                   (METHOD, Payment.PAYMENT_METHOD_CHOICES), (PAID, PAID_CHOICES))
        for label, pairs in choices:
            for key, value in pairs:
                append_option(options, label, key, value)
    else:
        options.delete_rows(4, options.max_row - 3)
        options['C3'] = '名稱'
        options['D3'] = '適用校區或雪場'
        append_standard_options(options)

    campuses = Campus.objects.filter(client=tenant, is_active=True)
    if photo and campus_ids is not None:
        campuses = campuses.filter(pk__in=campus_ids)
    for campus in campuses:
        append_option(options, '校區', campus.code, campus.name)
    active_resorts = {}
    for resort in Resorts.objects.filter(campuses__in=campuses, client=tenant).distinct():
        resort_campuses = campuses.filter(resorts=resort)
        append_option(options, '雪場', resort.name, resort.display_name, '、'.join(campus.name for campus in resort_campuses))
        active_resorts[resort.pk] = resort.display_name
    templates = CourseTemplate.objects.filter(
        course_type__category__client=tenant, is_active=True, shared_class_enabled=False,
    ).select_related(
        'course_type__category',
    ).prefetch_related('resorts', 'pricing_options', 'sessions')
    photo_categories = {'course_type__category__service_type': CourseCategory.SERVICE_TYPE_PHOTO}
    templates = templates.filter(**photo_categories) if photo else templates.exclude(**photo_categories)
    for template in templates:
        resort_ids = template_resort_ids(template)
        resort_names = '、'.join(name for pk, name in active_resorts.items() if pk in resort_ids)
        if not resort_names:
            continue
        course = course_label(template)
        append_option(options, PHOTO_TEMPLATE if photo else '課程代碼或名稱', str(template.pk), course, resort_names)
        for session in template.sessions.all():
            if session.is_active:
                window = f'{session.start_time:%H:%M}–{session.end_time:%H:%M}'
                append_option(options, '時段', window, course, resort_names)
    if not photo:
        append_input_examples(options)
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return output


def append_standard_options(options):
    for label, choices in (
        ('學員程度', ABILITY_LEVEL_CHOICES),
        ('上課語言', Reservation.SINGLE_LANGUAGE_CHOICES),
        ('付款方式', Payment.PAYMENT_METHOD_CHOICES),
        ('付款狀態', PAID_CHOICES),
        ('協助狀況', IMPORT_EQUIPMENT_CHOICES),
    ):
        for key, display in choices:
            append_option(options, label, key, display)


def append_input_examples(options):
    options.auto_filter.ref = f'A3:D{options.max_row}'
    append_option(options, '也可以這樣寫', '例子', '系統會記成或如何處理')
    for cell in options[options.max_row]:
        cell.fill = PatternFill('solid', fgColor='DDEBF7')
        cell.font = Font(name='Microsoft JhengHei', size=11, bold=True)
    for field, choices, aliases, examples in (
        ('付款方式', Payment.PAYMENT_METHOD_CHOICES, METHOD_ALIASES, ('轉帳', '匯款轉帳')),
        ('付款狀態', PAID_CHOICES, PAID_ALIASES, ('已收清', '已付清')),
        ('上課語言', Reservation.SINGLE_LANGUAGE_CHOICES, LANGUAGE_ALIASES, ('華語', '英語', '廣東話')),
        ('學員程度', ABILITY_LEVEL_CHOICES, ABILITY_ALIASES, ('等級0', 'lv1')),
    ):
        labels = dict(choices)
        for alias in examples:
            append_option(options, field, alias, labels[aliases[alias]])
    for values in (
        ('上課日期、入帳日', '2027/1/20、2027年1月20日', '同一天。保留四位數年份，推薦填 2027-01-20。'),
        ('開始與結束時間', '9:00、０９：００', '同一時間。用 24 小時制，填到整分鐘。'),
        ('聯絡電話', '保留前導 0 或 + 國碼', '先把儲存格設成文字，再輸入或貼上。'),
        ('匯入訂單編號', '保留前導 0 與完整單號', '先把儲存格設成文字。同一張單的每堂都用相同編號。'),
    ):
        append_option(options, *values)


def append_option(sheet, *values):
    # Catalog names are literal spreadsheet text even when they begin with '='.
    cells = [Cell(sheet, row=sheet.max_row + 1, column=index, value=value) for index, value in enumerate(values, start=1)]
    for cell in cells:
        cell.data_type = 's'
    sheet.append(cells)
    for cell in sheet[sheet.max_row]:
        cell.font = Font(name='Microsoft JhengHei', size=11)
        cell.alignment = Alignment(wrap_text=True, vertical='top')
