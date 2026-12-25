"""Tenant email transport with explicit local backends and fixed failure codes."""
import logging
import smtplib
import socket
from contextlib import suppress
from email.utils import formataddr, make_msgid, parseaddr
from ipaddress import ip_address
from time import monotonic

from django.conf import settings
from django.core.mail import get_connection
from django.core.mail.backends.smtp import EmailBackend
from django.views.decorators.debug import sensitive_variables

from .email_settings import EmailSettingsError, validate_configuration
from .models import ClientOutboundEmailSettings

logger = logging.getLogger(__name__)

LOCAL_BACKENDS = {
    'django.core.mail.backends.console.EmailBackend',
    'django.core.mail.backends.locmem.EmailBackend',
    'django.core.mail.backends.filebased.EmailBackend',
    'django.core.mail.backends.dummy.EmailBackend',
}


def uses_local_email_backend():
    return settings.EMAIL_BACKEND in LOCAL_BACKENDS


class PublicSMTP(smtplib.SMTP):
    def _get_socket(self, host, port, timeout):
        # Resolve once and connect only to the vetted numeric addresses. Keep
        # the original hostname in smtplib for TLS SNI and certificate checks.
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        for _, _, _, _, target in addresses:
            address = ip_address(target[0])
            if address.version == 6 and address.ipv4_mapped:
                address = address.ipv4_mapped
            if (not address.is_global or address.is_multicast or address.is_reserved
                    or (address.version == 6 and address.is_site_local)):
                raise EmailSettingsError('unsafe_smtp_destination')
        if not addresses:
            raise EmailSettingsError('smtp_unavailable')

        deadline = monotonic() + timeout
        for family, kind, protocol, _, target in addresses:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            connection = socket.socket(family, kind, protocol)
            try:
                connection.settimeout(remaining)
                if self.source_address:
                    connection.bind(self.source_address)
                connection.connect(target)
                connection.settimeout(timeout)
                return connection
            except TimeoutError:
                connection.close()
                raise
            except OSError:
                connection.close()
        raise EmailSettingsError('smtp_unavailable')


class PublicSMTPSSL(smtplib.SMTP_SSL, PublicSMTP):
    pass


class TenantSMTPBackend(EmailBackend):
    @property
    def connection_class(self):
        return PublicSMTPSSL if self.use_ssl else PublicSMTP

    @sensitive_variables()
    def open(self):
        try:
            return super().open()
        except Exception:
            # Django can assign the socket before a failed STARTTLS or login.
            if self.connection is not None:
                with suppress(OSError):
                    self.connection.close()
                self.connection = None
            raise


def sender(row):
    return formataddr((row.from_display_name, row.from_email))


@sensitive_variables()
def _smtp_connection(row, timeout):
    validate_configuration(row, complete=True)
    return TenantSMTPBackend(
        host=row.smtp_host, port=row.smtp_port, username=row.smtp_user, password=row.smtp_password,
        use_tls=row.smtp_mode == 'starttls', use_ssl=row.smtp_mode == 'ssl', timeout=timeout,
    )


@sensitive_variables()
def _transport(client_id, timeout, candidate):
    if client_id is None:
        raise EmailSettingsError('tenant_missing')
    if candidate is not None:
        return _smtp_connection(candidate, timeout), sender(candidate)
    if uses_local_email_backend():
        return get_connection(timeout=timeout), settings.DEFAULT_FROM_EMAIL
    row = ClientOutboundEmailSettings.objects.filter(client_id=client_id).first()
    if row is None:
        raise EmailSettingsError('settings_missing')
    if not row.enabled:
        raise EmailSettingsError('settings_disabled')
    return _smtp_connection(row, timeout), sender(row)


def record_email_failure(client_id, email_type, exc):
    code = exc.code if isinstance(exc, EmailSettingsError) else 'email_delivery_failed'
    logger.warning('Tenant email failed client_id=%s type=%s reason=%s', client_id, email_type, code)
    return code


def _use_sender_message_id_domain(message):
    """Message-ID 預設會用伺服器內部主機名；改用寄件人信箱的網域。"""
    _, sep, domain = parseaddr(message.from_email)[1].rpartition('@')
    domain = domain.strip().lower()
    headers = {key.lower() for key in message.extra_headers}
    if sep and domain and 'message-id' not in headers:
        message.extra_headers['Message-ID'] = make_msgid(domain=domain)


@sensitive_variables()
def send_tenant_email(message, *, client_id, timeout=15, candidate=None, track_outcome=False):
    try:
        connection, from_email = _transport(client_id, timeout, candidate)

        message.connection, message.from_email = connection, from_email
        _use_sender_message_id_domain(message)
        if track_outcome:
            # Opening the transport can fail before any message was offered.
            try:
                connection.open()
                try:
                    delivered = message.send()
                except smtplib.SMTPRecipientsRefused:
                    raise EmailSettingsError('smtp_not_accepted') from None
                except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
                    if 400 <= exc.smtp_code < 600:
                        raise EmailSettingsError('smtp_not_accepted') from None
                    raise EmailSettingsError('smtp_result_unknown') from None
                except Exception:
                    # A lost reply cannot tell us whether the server accepted DATA.
                    raise EmailSettingsError('smtp_result_unknown') from None
            finally:
                with suppress(Exception):
                    connection.close()
        else:
            delivered = message.send()
        if delivered != 1:
            raise EmailSettingsError('smtp_not_accepted')
        return 1
    except EmailSettingsError as exc:
        code = exc.code
    except smtplib.SMTPAuthenticationError:
        code = 'smtp_auth_failed'
    except TimeoutError:
        code = 'smtp_timeout'
    except Exception:
        code = 'smtp_unavailable'
    raise EmailSettingsError(code) from None
