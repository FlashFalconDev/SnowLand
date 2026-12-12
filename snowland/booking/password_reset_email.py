"""會員忘記密碼信：重設連結、有效期限文字、純文字＋HTML 內容。"""
from urllib.parse import urlencode

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils.html import escape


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


def _text_body(name, url, validity):
    return (
        f'{name}\n\n'
        '您好，\n\n'
        f'我們收到有人為此電子郵件申請重設「{name}」會員密碼。\n'
        '請開啟以下連結，設定新的密碼：\n\n'
        f'{url}\n\n'
        f'此連結自寄出起 {validity}內有效，逾期請重新申請。\n\n'
        '如果不是您本人申請，請忽略這封信，您的密碼不會被更改。\n'
    )


def _html_body(name, url, validity):
    name_h, url_h, validity_h = escape(name), escape(url), escape(validity)
    return f'''<!DOCTYPE html>
<html lang="zh-Hant">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{name_h} 會員密碼重設</title></head>
<body style="margin:0;padding:0;background:#eef3f8;font-family:'Microsoft JhengHei','PingFang TC','Noto Sans TC',Arial,sans-serif;color:#1f2d3d;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef3f8;padding:24px 12px;">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:8px;overflow:hidden;">
<tr><td style="background:#16436b;color:#ffffff;padding:24px 28px;font-size:22px;font-weight:bold;letter-spacing:2px;">{name_h}</td></tr>
<tr><td style="padding:28px 28px 8px;font-size:16px;line-height:1.7;">
<p style="margin:0 0 14px;">您好，</p>
<p style="margin:0 0 14px;">我們收到有人為此電子郵件申請重設「{name_h}」會員密碼。請按下方按鈕設定新的密碼。</p>
</td></tr>
<tr><td align="center" style="padding:8px 28px 20px;">
<a href="{url_h}" style="display:inline-block;background:#1b74c5;color:#ffffff;text-decoration:none;font-size:16px;font-weight:bold;padding:13px 32px;border-radius:6px;">重設密碼</a>
</td></tr>
<tr><td style="padding:0 28px 8px;font-size:14px;line-height:1.7;color:#4a5b6c;">
<p style="margin:0 0 6px;">若按鈕無法開啟，請複製以下完整連結到瀏覽器：</p>
<p style="margin:0 0 16px;word-break:break-all;"><a href="{url_h}" style="color:#1b74c5;">{url_h}</a></p>
<p style="margin:0 0 16px;">此連結自寄出起 <strong>{validity_h}</strong>內有效，逾期請重新申請。</p>
</td></tr>
<tr><td style="padding:16px 28px 26px;font-size:13px;line-height:1.7;color:#6b7a8a;border-top:1px solid #e3e9ef;">
如果不是您本人申請，請忽略這封信，您的密碼不會被更改。
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>
'''


def build_password_reset_message(tenant_name, client_code, uid, token, to_email):
    url = reset_url(client_code, uid, token)
    validity = validity_text()
    message = EmailMultiAlternatives(
        f'{tenant_name} 會員密碼重設',
        _text_body(tenant_name, url, validity),
        to=[to_email],
    )
    message.attach_alternative(_html_body(tenant_name, url, validity), 'text/html')
    return message
