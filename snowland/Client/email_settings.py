"""Validate and update tenant SMTP settings without exposing credentials."""
import hmac
import json
import re
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from .models import Client, ClientOutboundEmailSettings

SMTP_ENDPOINTS = {'smtp.gmail.com': {'starttls': 587, 'ssl': 465}}
SMTP_IDENTITY_FIELDS = ('smtp_host', 'smtp_port', 'smtp_mode', 'smtp_user')
CONFIGURATION_FIELDS = (*SMTP_IDENTITY_FIELDS, 'from_email', 'from_display_name')
FQDN = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', re.ASCII)
CONTROL_CHARACTER = re.compile(r'[\x00-\x1f\x7f]')
TEST_WINDOW = timedelta(minutes=1)
TESTS_PER_ACTOR = 2
TESTS_PER_TENANT = 5


class EmailSettingsError(Exception):
    """Only fixed error codes and known field names may cross the service boundary."""

    def __init__(self, code, field=None):
        super().__init__(code)
        self.code = code
        self.field = field


def valid_smtp_address(value):
    if not value.isascii() or CONTROL_CHARACTER.search(value) or '.' not in value.rpartition('@')[2]:
        return False
    try:
        validate_email(value)
    except ValidationError:
        return False
    return True


def validate_endpoint(host, port, mode):
    if not FQDN.fullmatch(host) or host not in SMTP_ENDPOINTS:
        raise EmailSettingsError('invalid_smtp_host', 'smtp_host')
    if type(port) is not int or not 1 <= port <= 65535 or SMTP_ENDPOINTS[host].get(mode) != port:
        raise EmailSettingsError('invalid_smtp_transport', 'smtp_port')


@sensitive_variables()
def validate_configuration(row, *, complete=False):
    validate_endpoint(row.smtp_host, row.smtp_port, row.smtp_mode)
    if CONTROL_CHARACTER.search(row.from_display_name):
        raise EmailSettingsError('invalid_settings', 'from_display_name')
    for field in ('smtp_user', 'from_email'):
        address = getattr(row, field)
        if address and not valid_smtp_address(address):
            raise EmailSettingsError('invalid_email', field)
        if not address and complete:
            raise EmailSettingsError('settings_incomplete', field)
    if complete and not row.smtp_password:
        raise EmailSettingsError('settings_incomplete', 'smtp_password')


@sensitive_variables()
def _fingerprint(row):
    # Bind a successful test to the draft without persisting its unsaved password.
    fields = (*CONFIGURATION_FIELDS, 'smtp_password')
    values = [row.client_id, *(getattr(row, field) for field in fields)]
    return salted_hmac('Client.tenant_smtp_settings', json.dumps(values), algorithm='sha256').hexdigest()


def _tested(row, fingerprint):
    return bool(fingerprint and row.smtp_password and hmac.compare_digest(fingerprint, _fingerprint(row)))


def configuration_status(client, row=None):
    if row is None:
        row = ClientOutboundEmailSettings.objects.filter(client=client).first() or ClientOutboundEmailSettings(client=client)
    tested = _tested(row, row.last_tested_fingerprint) or _tested(row, row.pending_test_fingerprint)
    return {
        **{field: getattr(row, field) for field in CONFIGURATION_FIELDS},
        'enabled': row.enabled,
        'configured': bool(row.from_email or row.smtp_user or row.smtp_password),
        'password_set': bool(row.smtp_password),
        'tested': tested,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def _locked_row(client, expected_version):
    # The tenant lock serializes creation too, including the first test or save.
    Client.objects.select_for_update().only('pk').get(pk=client.pk)
    row = ClientOutboundEmailSettings.objects.select_for_update().filter(client=client).first()
    if row is None:
        row = ClientOutboundEmailSettings(client=client)
    if expected_version != row.updated_at:
        raise EmailSettingsError('settings_conflict')
    return row


@sensitive_variables()
def _candidate(row, payload):
    candidate = ClientOutboundEmailSettings(client_id=row.client_id)
    for field in CONFIGURATION_FIELDS:
        setattr(candidate, field, payload.get(field, getattr(row, field)))
    validate_configuration(candidate)
    if payload.get('clear_password'):
        return candidate

    password = payload.get('smtp_password')
    if password:
        candidate.smtp_password = password
    else:
        if any(getattr(candidate, field) != getattr(row, field) for field in SMTP_IDENTITY_FIELDS):
            raise EmailSettingsError('password_required', 'smtp_password')
        candidate.smtp_password = row.smtp_password
    return candidate


@sensitive_variables()
@transaction.atomic
def save_configuration(client, payload):
    row = _locked_row(client, payload['updated_at'])
    candidate = _candidate(row, payload)
    changed = _fingerprint(candidate) != _fingerprint(row)
    tested = _tested(candidate, row.last_tested_fingerprint) or _tested(candidate, row.pending_test_fingerprint)
    enabled = payload.get('enabled', row.enabled and not changed)
    if payload.get('clear_password'):
        enabled = False
    if enabled:
        validate_configuration(candidate, complete=True)
        if not tested:
            raise EmailSettingsError('test_required')
    for field in (*CONFIGURATION_FIELDS, 'smtp_password'):
        setattr(row, field, getattr(candidate, field))
    row.enabled = enabled
    row.last_tested_fingerprint = _fingerprint(candidate) if tested else ''
    row.pending_test_fingerprint = ''
    row.updated_at = timezone.now()
    row.save()
    return configuration_status(client, row)


@sensitive_variables()
@transaction.atomic
def prepare_test(client, actor_id, payload):
    row = _locked_row(client, payload['updated_at'])
    candidate = _candidate(row, payload)
    validate_configuration(candidate, complete=True)

    now = timezone.now()
    cutoff = (now - TEST_WINDOW).timestamp()
    attempts = [attempt for attempt in row.recent_test_attempts if attempt['at'] > cutoff]
    if len(attempts) >= TESTS_PER_TENANT or sum(attempt['actor'] == actor_id for attempt in attempts) >= TESTS_PER_ACTOR:
        raise EmailSettingsError('rate_limited')
    row.recent_test_attempts = [*attempts, {'actor': actor_id, 'at': now.timestamp()}]
    if row.pk:
        row.save(update_fields=['recent_test_attempts'])
    else:
        row.save()
    return candidate


@sensitive_variables()
@transaction.atomic
def record_test_success(client, expected_version, candidate):
    row = _locked_row(client, expected_version)
    row.pending_test_fingerprint = _fingerprint(candidate)
    row.updated_at = timezone.now()
    row.save(update_fields=['pending_test_fingerprint', 'updated_at'])
    return row.updated_at.isoformat()
