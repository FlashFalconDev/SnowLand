"""會員忘記密碼信：重設連結、有效期限文字、純文字＋HTML 內容。"""
from urllib.parse import urlencode

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils.html import escape

from Client.email_policy import RESET_TEXT_FIELDS, fill_variables, reset_texts_for


def reset_url(client_code, uid, token):
    """連結一律以設定的公開網站網址（FRONTEND_URL）為基底，不從請求推算 scheme。"""
    query = urlencode({'reset_uid': uid, 'reset_token': token})
    return f'{settings.FRONTEND_URL.rstrip("/")}/{client_code or "snowland"}/membership?{query}'


def validity_text():
    """從 Django 實際的 PASSWORD_RESET_TIMEOUT（秒）換算，與 token 驗證用同一個值。"""
    seconds = int(settings.PASSWORD_RESET_TIMEOUT)
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    parts = []
    if days:
        parts.append(f'{days} 天')
    if hours:
        parts.append(f'{hours} 小時')
    if minutes and not days:
        parts.append(f'{minutes} 分鐘')
    return ' '.join(parts) or f'{seconds} 秒'


def default_texts():
    return {key: spec['default'] for key, spec in RESET_TEXT_FIELDS.items()}


def _text_body(name, url, validity, texts):
    defaults = default_texts()
    intro = fill_variables(texts['intro'], name, validity)
    hint = fill_variables(texts['fallback_hint'], name, validity)
    # 預設文字沿用原本純文字信的兩行寫法；被覆寫時直接用同一組句子。
    if texts['intro'] == defaults['intro']:
        intro = f'我們收到有人為此電子郵件申請重設「{name}」會員密碼。'
    if texts['fallback_hint'] == defaults['fallback_hint']:
        hint = '請開啟以下連結，設定新的密碼：'
    validity_line = fill_variables(texts['validity_line'], name, validity)
    footer = fill_variables(texts['footer'], name, validity)
    return (
        f'{name}\n\n'
        '您好，\n\n'
        f'{intro}\n'
        f'{hint}\n\n'
        f'{url}\n\n'
        f'{validity_line}\n\n'
        f'{footer}\n'
    )


def _html_body(name, url, validity, texts):
    name_h, url_h, validity_h = escape(name), escape(url), escape(validity)
    subject_h = escape(fill_variables(texts['subject'], name, validity))
    intro_h = escape(fill_variables(texts['intro'], name, validity))
    button_h = escape(fill_variables(texts['button'], name, validity))
    hint_h = escape(fill_variables(texts['fallback_hint'], name, validity))
    # 有效期限在這句以粗體顯示：先依 {validity} 切開，各段分別取代 {brand} 並跳脫，再用 <strong> 接回。
    validity_line_h = f'<strong>{validity_h}</strong>'.join(
        escape(part.replace('{brand}', name)) for part in texts['validity_line'].split('{validity}'))
    footer_h = escape(fill_variables(texts['footer'], name, validity))
    return f'''<!DOCTYPE html>
<html lang="zh-Hant">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{subject_h}</title></head>
<body style="margin:0;padding:0;background:#eef3f8;font-family:'Microsoft JhengHei','PingFang TC','Noto Sans TC',Arial,sans-serif;color:#1f2d3d;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef3f8;padding:24px 12px;">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:8px;overflow:hidden;">
<tr><td style="background:#16436b;color:#ffffff;padding:24px 28px;font-size:22px;font-weight:bold;letter-spacing:2px;">{name_h}</td></tr>
<tr><td style="padding:28px 28px 8px;font-size:16px;line-height:1.7;">
<p style="margin:0 0 14px;">您好，</p>
<p style="margin:0 0 14px;">{intro_h}</p>
</td></tr>
<tr><td align="center" style="padding:8px 28px 20px;">
<a href="{url_h}" style="display:inline-block;background:#1b74c5;color:#ffffff;text-decoration:none;font-size:16px;font-weight:bold;padding:13px 32px;border-radius:6px;">{button_h}</a>
</td></tr>
<tr><td style="padding:0 28px 8px;font-size:14px;line-height:1.7;color:#4a5b6c;">
<p style="margin:0 0 6px;">{hint_h}</p>
<p style="margin:0 0 16px;word-break:break-all;"><a href="{url_h}" style="color:#1b74c5;">{url_h}</a></p>
<p style="margin:0 0 16px;">{validity_line_h}</p>
</td></tr>
<tr><td style="padding:16px 28px 26px;font-size:13px;line-height:1.7;color:#6b7a8a;border-top:1px solid #e3e9ef;">
{footer_h}
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>
'''


def build_password_reset_message(tenant_name, client_code, uid, token, to_email, client_id=None, texts=None):
    """忘記密碼信。永不加副本（沒有 bcc）。texts 為 None 時依租戶設定讀取，壞值回預設。"""
    url = reset_url(client_code, uid, token)
    validity = validity_text()
    if texts is None:
        texts = reset_texts_for(client_id)
    message = EmailMultiAlternatives(
        fill_variables(texts['subject'], tenant_name, validity),
        _text_body(tenant_name, url, validity, texts),
        to=[to_email],
    )
    message.attach_alternative(_html_body(tenant_name, url, validity, texts), 'text/html')
    return message


def preview_password_reset(texts, brand):
    """後台預覽：假資料，不寄信。texts 為已驗證的覆寫（空白用預設）。"""
    merged = {key: texts.get(key) or spec['default'] for key, spec in RESET_TEXT_FIELDS.items()}
    validity = validity_text()
    return {
        'subject': fill_variables(merged['subject'], brand, validity),
        'html': _html_body(brand, 'https://example.invalid/membership?reset_uid=PREVIEW&reset_token=PREVIEW',
                           validity, merged),
    }
