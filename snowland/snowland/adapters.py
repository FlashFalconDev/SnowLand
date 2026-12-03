from allauth.account.adapter import DefaultAccountAdapter
from allauth.core import context as account_context
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from django.conf import settings
from django.contrib.sites.shortcuts import get_current_site
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme
from urllib.parse import urlsplit


def _frontend_callback_url(request):
    next_url = request.GET.get('next')
    allowed_hosts = {request.get_host(), urlsplit(settings.FRONTEND_URL).netloc}
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts=allowed_hosts, require_https=request.is_secure(),
    ):
        return next_url
    # OAuth providers may omit Referer or send their own origin; never infer a
    # trusted frontend from that header (including arbitrary ngrok substrings).
    return settings.LOGIN_REDIRECT_URL


class MyAccountAdapter(DefaultAccountAdapter):
    def __init__(self, *args, **kwargs):
        print("DEBUG: MyAccountAdapter 已載入！")
        super().__init__(*args, **kwargs)

    def send_mail(self, template_prefix, email, context):
        from Client.email_settings import EmailSettingsError
        from Client.models import ClientOutboundEmailSettings
        from Client.outbound_email import record_email_failure, send_tenant_email, uses_local_email_backend

        client_id = None
        try:
            if uses_local_email_backend():
                return super().send_mail(template_prefix, email, context)

            # Legacy /accounts/ URLs have no tenant segment. Only a unique
            # enabled sender on an active tenant can handle this mail.
            senders = list(ClientOutboundEmailSettings.objects.filter(
                enabled=True, client__is_active=True,
            ).values_list('client_id', flat=True)[:2])
            if len(senders) != 1:
                raise EmailSettingsError('tenant_missing')
            client_id = senders[0]

            request = account_context.request
            message = self.render_mail(template_prefix, email, {
                'request': request, 'email': email, 'current_site': get_current_site(request), **context,
            })
            send_tenant_email(message, client_id=client_id)
        except Exception as exc:
            record_email_failure(client_id, 'legacy_account_email', exc)

    def get_login_redirect_url(self, request):
        print("DEBUG: MyAccountAdapter.get_login_redirect_url 被調用！")
        return _frontend_callback_url(request)

    def logout(self, request):
        print("DEBUG: MyAccountAdapter.logout 被調用！")
        # 在此处添加自定义注销逻辑
        # 例如，重定向到特定页面或执行其他操作
        next_url = request.GET.get('next')
        response = super().logout(request)
        if next_url:
            return redirect(next_url)
        return response

class MySocialAccountAdapter(DefaultSocialAccountAdapter):
    def __init__(self, *args, **kwargs):
        print("DEBUG: MySocialAccountAdapter 已載入！")
        super().__init__(*args, **kwargs)

    def _get_frontend_callback_url(self, request):
        """Use the configured frontend and retain only trusted next targets."""
        return _frontend_callback_url(request)

    def get_login_redirect_url(self, request, sociallogin):
        print("DEBUG: MySocialAccountAdapter.get_login_redirect_url 被調用！")
        return self._get_frontend_callback_url(request)

    def get_signup_redirect_url(self, request, sociallogin):
        print("DEBUG: MySocialAccountAdapter.get_signup_redirect_url 被調用！")
        return self._get_frontend_callback_url(request)

    def get_redirect_url(self, request):
        print("DEBUG: MySocialAccountAdapter.get_redirect_url 被調用！")
        return self._get_frontend_callback_url(request)
