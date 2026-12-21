import hashlib
import json
import logging
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from Client.models import Client
from booking.api_views import TenantResolutionError, resolve_tenant_client

from .ai.orchestrator import AIReply, AIDisabledError, AITurnBusyError, run_ai_turn
from .ai.provider import AIConfigurationError, AIProviderError
from .channel_binding import legacy_code, line_credentials
from .intents import (
    is_additional_booking_request,
    is_explicit_fresh_order_request,
    is_existing_order_request,
    is_new_booking_request_after_order,
)
from .line import (
    LINE_USER_ID_RE,
    LineAPIError,
    LineConfigurationError,
    LineMessagingClient,
    safe_profile_name,
    safe_profile_picture,
    verify_line_signature,
)
from .line_flex import build_booking_cart_flex, build_booking_confirmation_flex
from .models import (
    ChatBookingDraft,
    ChatBookingEvent,
    ChatBookingMessage,
    ChatBookingSession,
    LineChannelBinding,
    LineUserProfile,
)


logger = logging.getLogger(__name__)

REUSABLE_SESSION_STATUSES = (
    ChatBookingSession.STATUS_ACTIVE,
    ChatBookingSession.STATUS_AWAITING_CONFIRMATION,
    ChatBookingSession.STATUS_CONFIRMED,
    ChatBookingSession.STATUS_ESCALATED,
)


def _event_identity(event):
    hashable_event = {
        key: value
        for key, value in event.items()
        if key not in {"replyToken", "deliveryContext"}
    }
    canonical = json.dumps(
        hashable_event,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    payload_hash = hashlib.sha256(canonical).hexdigest()
    supplied_id = str(event.get("webhookEventId") or "").strip()
    external_event_id = supplied_id[:255] if supplied_id else f"sha256:{payload_hash}"
    return external_event_id, payload_hash


def _push_retry_key(client, event_record):
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            (
                f"snowland:line:{client.pk}:"
                f"{event_record.external_event_id}:final-response"
            ),
        )
    )


@transaction.atomic
def _acquire_event(client, event, channel_id):
    external_event_id, payload_hash = _event_identity(event)
    if channel_id:
        external_event_id = f'{channel_id}:{hashlib.sha256(external_event_id.encode()).hexdigest()}'
    record, created = ChatBookingEvent.objects.get_or_create(
        client=client,
        channel=ChatBookingSession.CHANNEL_LINE,
        external_event_id=external_event_id,
        defaults={
            "payload_hash": payload_hash,
            "status": ChatBookingEvent.STATUS_PROCESSING,
        },
    )
    record = ChatBookingEvent.objects.select_for_update().get(pk=record.pk)
    if created:
        return record, True
    if record.status == ChatBookingEvent.STATUS_PROCESSED:
        return record, False
    if (
        record.status == ChatBookingEvent.STATUS_PROCESSING
        and record.updated_at > timezone.now() - timedelta(minutes=10)
    ):
        return record, False
    record.payload_hash = payload_hash
    record.status = ChatBookingEvent.STATUS_PROCESSING
    record.error = ""
    record.processed_at = None
    record.save(
        update_fields=[
            "payload_hash",
            "status",
            "error",
            "processed_at",
            "updated_at",
        ]
    )
    return record, True


def _create_line_session(client, external_user_id, expires_at, channel_id):
    session = ChatBookingSession.objects.create(
        client=client,
        channel=ChatBookingSession.CHANNEL_LINE,
        external_user_id=external_user_id,
        line_channel_id=channel_id,
        access_token_hash=hashlib.sha256(secrets.token_bytes(32)).hexdigest(),
        expires_at=expires_at,
    )
    ChatBookingDraft.objects.create(session=session)
    ChatBookingMessage.objects.create(
        session=session,
        direction=ChatBookingMessage.DIRECTION_SYSTEM,
        sender_type=ChatBookingMessage.SENDER_SYSTEM,
        content="LINE AI 客服排課對話已建立",
        metadata={"schema_version": 1, "channel": "line"},
    )
    return session


@transaction.atomic
def _line_session(client, external_user_id, event_record, message_text="", channel_id=""):
    now = timezone.now()
    expires_at = now + timedelta(days=settings.LINE_SESSION_TTL_DAYS)
    Client.objects.select_for_update().get(pk=client.pk)

    # A redelivered event must remain bound to its original session.
    if event_record.session_id:
        existing = ChatBookingSession.objects.select_for_update().filter(
            pk=event_record.session_id,
            client=client,
            channel=ChatBookingSession.CHANNEL_LINE,
            line_channel_id=channel_id,
            external_user_id=external_user_id,
        ).first()
        if existing:
            return existing

    candidates = ChatBookingSession.objects.select_for_update().filter(
        client=client,
        channel=ChatBookingSession.CHANNEL_LINE,
        line_channel_id=channel_id,
        external_user_id=external_user_id,
        status__in=REUSABLE_SESSION_STATUSES,
    ).order_by("-updated_at")
    valid_candidates = []
    for candidate in candidates:
        if candidate.expires_at <= now:
            candidate.status = ChatBookingSession.STATUS_EXPIRED
            candidate.save(update_fields=["status", "updated_at"])
            continue
        draft = ChatBookingDraft.objects.filter(session=candidate).first()
        valid_candidates.append((candidate, draft))

    if not valid_candidates:
        return _create_line_session(client, external_user_id, expires_at, channel_id)

    def use(candidate):
        candidate.expires_at = expires_at
        candidate.save(update_fields=["expires_at", "updated_at"])
        return candidate

    committed = next(
        (
            candidate
            for candidate, draft in valid_candidates
            if draft and draft.status == ChatBookingDraft.STATUS_COMMITTED
        ),
        None,
    )
    if committed and is_existing_order_request(message_text):
        return use(committed)

    working_pair = next(
        (
            (candidate, draft)
            for candidate, draft in valid_candidates
            if candidate.ai_enabled
            and candidate.status in {
                ChatBookingSession.STATUS_ACTIVE,
                ChatBookingSession.STATUS_AWAITING_CONFIRMATION,
            }
            and (not draft or draft.status != ChatBookingDraft.STATUS_COMMITTED)
        ),
        None,
    )
    working = working_pair[0] if working_pair else None

    starts_fresh_order = is_explicit_fresh_order_request(message_text)
    starts_another_booking = is_additional_booking_request(message_text)
    starts_new_after_order = bool(
        committed and is_new_booking_request_after_order(message_text)
    )
    if starts_another_booking or starts_new_after_order:
        latest_session, latest_draft = valid_candidates[0]
        latest_is_working_cart = (
            working
            and latest_session.pk == working.pk
            and (not latest_draft or latest_draft.status != ChatBookingDraft.STATUS_COMMITTED)
        )
        if latest_is_working_cart and not starts_fresh_order:
            logger.info(
                "chatbooking.line.cart_continuation session_id=%s "
                "reason=%s",
                working.pk,
                "explicit_additional" if starts_another_booking else "new_request",
            )
            return use(working)
        logger.info(
            "chatbooking.line.new_booking_session previous_session_id=%s "
            "reason=%s",
            committed.pk if committed else latest_session.pk,
            (
                "explicit_fresh_order"
                if starts_fresh_order
                else "explicit_additional"
                if starts_another_booking
                else "new_request_after_order"
            ),
        )
        return _create_line_session(client, external_user_id, expires_at, channel_id)

    if working:
        return use(working)

    return use(valid_candidates[0][0])


# Non-text types shown as a short hint only. Media itself (and any content
# URL) is never downloaded or stored.
HINT_MESSAGE_TYPES = ("image", "sticker", "video")


def _message_keys(client_id, channel_id, external_user_id, identity):
    # Legacy key: what earlier releases wrote. Kept as the first choice so old
    # and new pods agree during a rolling deploy.
    legacy = f"{client_id}:line:{identity}"
    if len(legacy) > 320:
        legacy = f"{client_id}:line:{hashlib.sha256(legacy.encode('utf-8')).hexdigest()}"
    # Scoped key: used only when the legacy key already belongs to another
    # official account / sender (the same LINE message id legitimately recurs).
    scope = "\x00".join((channel_id, external_user_id, identity))
    scoped = f"{client_id}:line:s:{hashlib.sha256(scope.encode('utf-8')).hexdigest()}"
    return legacy, scoped


def _message_identity(event, event_record):
    message_id = str((event.get("message") or {}).get("id") or "").strip()
    return message_id, message_id or event_record.external_event_id


def _find_inbound_message(client, channel_id, external_user_id, identity):
    """Return the stored message for this exact tenant/account/sender/LINE id."""
    for key in _message_keys(client.pk, channel_id, external_user_id, identity):
        message = (
            ChatBookingMessage.objects.select_related("session")
            .filter(external_message_key=key)
            .first()
        )
        if (
            message
            and message.session.client_id == client.pk
            and message.session.line_channel_id == channel_id
            and message.session.external_user_id == external_user_id
        ):
            return message
    return None


def _save_inbound_message(session, event, event_record, message_type="text"):
    """Insert the inbound message; returns (message, created)."""
    line_message = event["message"]
    message_id, identity = _message_identity(event, event_record)
    client = session.client
    existing = _find_inbound_message(
        client, session.line_channel_id, session.external_user_id, identity
    )
    if existing:
        return existing, False
    metadata = {
        "line_webhook_event_id": event_record.external_event_id,
        "line_message_id": message_id,
        "line_timestamp": event.get("timestamp"),
        "is_redelivery": bool(
            (event.get("deliveryContext") or {}).get("isRedelivery")
        ),
    }
    if message_type in HINT_MESSAGE_TYPES:
        metadata["line_message_type"] = message_type
    content = (
        "" if message_type in HINT_MESSAGE_TYPES
        else str(line_message.get("text") or "").strip()
    )
    legacy, scoped = _message_keys(
        client.pk, session.line_channel_id, session.external_user_id, identity
    )
    for key in (legacy, scoped):
        try:
            with transaction.atomic():
                message = ChatBookingMessage.objects.create(
                    external_message_key=key,
                    session=session,
                    direction=ChatBookingMessage.DIRECTION_INBOUND,
                    sender_type=ChatBookingMessage.SENDER_CUSTOMER,
                    content=content,
                    metadata=metadata,
                )
            return message, True
        except IntegrityError:
            existing = _find_inbound_message(
                client, session.line_channel_id, session.external_user_id, identity
            )
            if existing:
                return existing, False
            # The key is held by another account/sender: try the scoped key.
    raise RuntimeError("LINE message identity could not be stored")


def _mark_processed(event_record, session=None):
    now = timezone.now()
    ChatBookingEvent.objects.filter(pk=event_record.pk).update(
        session=session or event_record.session,
        status=ChatBookingEvent.STATUS_PROCESSED,
        error="",
        processed_at=now,
        updated_at=now,
    )


def _mark_failed(event_record, error, session=None):
    if isinstance(error, (LineAPIError, LineConfigurationError)):
        safe_error = str(error)
    else:
        safe_error = error.__class__.__name__
    ChatBookingEvent.objects.filter(pk=event_record.pk).update(
        session=session or event_record.session,
        status=ChatBookingEvent.STATUS_FAILED,
        error=safe_error[:2000],
        processed_at=None,
        updated_at=timezone.now(),
    )


def _supported_message_type(event):
    """"text", one of HINT_MESSAGE_TYPES, or None (ignored as before)."""
    source = event.get("source") or {}
    message = event.get("message") or {}
    if not (
        event.get("type") == "message"
        and source.get("type") == "user"
        and bool(str(source.get("userId") or "").strip())
    ):
        return None
    message_type = message.get("type")
    if message_type == "text":
        return "text" if str(message.get("text") or "").strip() else None
    if message_type in HINT_MESSAGE_TYPES:
        return message_type
    return None


def _system_reply(content):
    return AIReply(
        content=content,
        message_id=0,
        model="snowland-system",
    )


def _reply_for_turn(session, inbound_message):
    try:
        return run_ai_turn(session, inbound_message)
    except AIDisabledError as exc:
        logger.warning(
            "chatbooking.line.ai_unavailable session_id=%s message_id=%s error_type=%s",
            session.pk,
            inbound_message.pk,
            type(exc).__name__,
        )
        return _system_reply("你的需求已登記由真人客服協助，AI 不會再接續處理。")
    except AITurnBusyError as exc:
        logger.warning(
            "chatbooking.line.ai_unavailable session_id=%s message_id=%s error_type=%s",
            session.pk,
            inbound_message.pk,
            type(exc).__name__,
        )
        return _system_reply("上一則訊息仍在處理中，請稍候一下。")
    except AIConfigurationError as exc:
        logger.error(
            "chatbooking.line.ai_unavailable session_id=%s message_id=%s error_type=%s",
            session.pk,
            inbound_message.pk,
            type(exc).__name__,
        )
        return _system_reply("AI 客服目前尚未完成設定，請稍後再試或改由真人客服協助。")
    except AIProviderError as exc:
        logger.error(
            "chatbooking.line.ai_unavailable session_id=%s message_id=%s "
            "error_type=%s error=%s",
            session.pk,
            inbound_message.pk,
            type(exc).__name__,
            str(exc),
        )
        if str(exc) == "AI 工具呼叫超過安全上限":
            return _system_reply(
                "這次提供的資料較多，目前進度已保存。請回覆「繼續」，我會接著完成查詢與報價。"
            )
        return _system_reply("AI 客服目前暫時無法完成回覆，請稍後再試。")


def _quote_flex_for_reply(session, reply):
    tool_names = set(reply.tool_names or [])
    is_quote = "create_booking_quote" in tool_names
    is_cart_view = bool(
        tool_names
        & {
            "add_booking_to_cart",
            "get_booking_cart",
            "remove_cart_item",
        }
    )
    if not is_quote and not is_cart_view:
        return None
    draft = ChatBookingDraft.objects.filter(session=session).first()
    message = (
        build_booking_confirmation_flex(draft)
        if is_quote
        else build_booking_cart_flex(draft)
    )
    if not message:
        logger.warning(
            "chatbooking.line.flex_quote_skipped session_id=%s message_id=%s",
            session.pk,
            reply.message_id,
        )
        return None

    if reply.message_id:
        outbound = ChatBookingMessage.objects.filter(
            pk=reply.message_id,
            session=session,
            sender_type=ChatBookingMessage.SENDER_AI,
        ).first()
        if outbound:
            metadata = dict(outbound.metadata or {})
            if is_quote:
                metadata.update({
                    "line_message_type": "flex_quote_confirmation",
                    "line_flex_quote_hash": draft.quote_hash,
                    "line_flex_quote_total": (draft.quote or {}).get("total"),
                })
            else:
                metadata.update({
                    "line_message_type": "flex_booking_cart",
                    "line_cart_item_count": len(draft.cart or []),
                })
            outbound.metadata = metadata
            outbound.save(update_fields=["metadata"])
    return message


def _ingest(client, event, event_record, message_type, external_user_id,
            message_text, identity, channel_id):
    """Runs inside one transaction. Returns (message, session, duplicate)."""
    Client.objects.select_for_update().get(pk=client.pk)
    existing = _find_inbound_message(client, channel_id, external_user_id, identity)
    if existing and (
        (existing.metadata or {}).get("line_webhook_event_id")
        != event_record.external_event_id
    ):
        # The same LINE message was already stored through another event.
        _mark_processed(event_record, existing.session)
        logger.info(
            "chatbooking.line.duplicate_message event_id=%s session_id=%s",
            event_record.pk,
            existing.session_id,
        )
        return existing, existing.session, True
    session = _line_session(
        client,
        external_user_id,
        event_record,
        message_text=message_text,
        channel_id=channel_id,
    )
    ChatBookingEvent.objects.filter(pk=event_record.pk).update(
        session=session,
        updated_at=timezone.now(),
    )
    message, _ = _save_inbound_message(session, event, event_record, message_type)
    return message, session, False


def process_line_event(client, event, line_client, *, channel_id=""):
    event_record, should_process = _acquire_event(client, event, channel_id)
    if not should_process:
        return "duplicate"

    session = None
    try:
        message_type = _supported_message_type(event)
        if not message_type:
            _mark_processed(event_record)
            return "ignored"

        external_user_id = str(event["source"]["userId"]).strip()
        message_text = (
            str((event.get("message") or {}).get("text") or "")
            if message_type == "text"
            else ""
        )
        _, identity = _message_identity(event, event_record)
        # Resolve the session and store the message in ONE transaction under
        # the tenant lock: a resend (even with a different webhook event id)
        # either sees the committed message and stops here, or waits for it.
        # A failure rolls the session back too, so no stray session remains.
        try:
            with transaction.atomic():
                inbound_message, session, duplicate = _ingest(
                    client, event, event_record, message_type,
                    external_user_id, message_text, identity, channel_id,
                )
        except Exception:
            session = None  # rolled back with the transaction
            raise
        if duplicate:
            return "duplicate"
        logger.info(
            "chatbooking.line.event_started event_id=%s session_id=%s message_id=%s",
            event_record.pk,
            session.pk,
            inbound_message.pk,
        )
        if message_type != "text":
            # Hint-only types: no AI, no loading animation, no LINE reply.
            _mark_processed(event_record, session)
            return "processed"
        if not session.ai_enabled:
            _mark_processed(event_record, session)
            logger.info(
                "chatbooking.line.event_queued_for_agent event_id=%s "
                "session_id=%s message_id=%s",
                event_record.pk,
                session.pk,
                inbound_message.pk,
            )
            return "processed"
        try:
            line_client.start_loading(external_user_id)
        except (LineAPIError, LineConfigurationError):
            # The loading indicator is only a user experience enhancement. A
            # temporary failure must never prevent the booking turn or reply.
            logger.warning(
                "LINE loading animation failed event_id=%s",
                event_record.external_event_id,
            )
        ai_reply = _reply_for_turn(session, inbound_message)
        flex_message = None
        try:
            flex_message = _quote_flex_for_reply(session, ai_reply)
        except Exception:
            # A rendering issue must not hide the authoritative text reply.
            logger.exception(
                "chatbooking.line.flex_quote_failed session_id=%s message_id=%s",
                session.pk,
                ai_reply.message_id,
            )
        delivery_method = "existing"
        if not event_record.response_sent_at:
            reply_kwargs = {}
            if flex_message:
                reply_kwargs["message"] = flex_message
            try:
                line_client.reply(
                    event.get("replyToken"),
                    ai_reply.content,
                    **reply_kwargs,
                )
                delivery_method = "reply"
            except LineAPIError:
                # Reply tokens are short-lived. Only use paid push delivery as
                # a fallback so a slow AI turn never leaves the customer
                # without a response.
                logger.warning(
                    "LINE final reply failed; falling back to push event_id=%s",
                    event_record.external_event_id,
                )
                push_kwargs = {
                    "retry_key": _push_retry_key(client, event_record),
                    **reply_kwargs,
                }
                line_client.push(
                    external_user_id,
                    ai_reply.content,
                    **push_kwargs,
                )
                delivery_method = "push_fallback"
            response_sent_at = timezone.now()
            ChatBookingEvent.objects.filter(pk=event_record.pk).update(
                response_sent_at=response_sent_at,
                updated_at=response_sent_at,
            )
            event_record.response_sent_at = response_sent_at
        _mark_processed(event_record, session)
        logger.info(
            "chatbooking.line.event_succeeded event_id=%s session_id=%s "
            "message_id=%s response_sent=%s delivery_method=%s",
            event_record.pk,
            session.pk,
            inbound_message.pk,
            bool(event_record.response_sent_at),
            delivery_method,
        )
        return "processed"
    except Exception as exc:
        _mark_failed(event_record, exc, session)
        raise


def save_line_profile(client, channel_id, external_user_id, line_client):
    """Fetch and store one LINE profile. Never raises; never retries.

    A failed lookup is recorded so it is not attempted again automatically;
    only an explicit back-office refresh asks LINE again.
    """
    if not LINE_USER_ID_RE.fullmatch(external_user_id or ""):
        return None
    try:
        name, picture = line_client.get_profile(external_user_id)
        name, picture = safe_profile_name(name), safe_profile_picture(picture)
    except Exception as exc:  # LINE failures must never affect message intake
        logger.warning(
            "chatbooking.line.profile_failed error_type=%s", type(exc).__name__
        )
        try:
            # Keep an earlier good snapshot; otherwise remember the failure so
            # it is not retried automatically.
            LineUserProfile.objects.get_or_create(
                client=client,
                line_channel_id=channel_id,
                external_user_id=external_user_id,
                defaults={"status": LineUserProfile.STATUS_FAILED},
            )
        except Exception:
            logger.exception("chatbooking.line.profile_store_failed")
        return None
    try:
        profile, _ = LineUserProfile.objects.update_or_create(
            client=client,
            line_channel_id=channel_id,
            external_user_id=external_user_id,
            defaults={
                "display_name": name,
                "picture_url": picture,
                "status": LineUserProfile.STATUS_OK,
                "fetched_at": timezone.now(),
            },
        )
        return profile
    except Exception:
        logger.exception("chatbooking.line.profile_store_failed")
        return None


def _ensure_line_profile(client, channel_id, event, line_client):
    """After a message is safely stored, look up a missing profile once."""
    try:
        user_id = str((event.get("source") or {}).get("userId") or "").strip()
        if not user_id or LineUserProfile.objects.filter(
            client=client, line_channel_id=channel_id, external_user_id=user_id
        ).exists():
            return
        save_line_profile(client, channel_id, user_id, line_client)
    except Exception:
        logger.exception("chatbooking.line.profile_ensure_failed")


class LineWebhookAPI(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = []

    def post(self, request, client_code):
        try:
            content_length = int(request.META.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            content_length = 0
        if content_length > settings.LINE_WEBHOOK_MAX_BODY_BYTES:
            return Response(
                {"error": "LINE webhook payload 過大"},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        raw_body = request.body
        if len(raw_body) > settings.LINE_WEBHOOK_MAX_BODY_BYTES:
            return Response(
                {"error": "LINE webhook payload 過大"},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        try:
            client = resolve_tenant_client(client_code)
        except TenantResolutionError:
            return Response({"error": "LINE webhook 簽章無效"}, status=401)
        try:
            binding, channel_secret, access_token = line_credentials(client)
        except LineConfigurationError:
            if client.internal_code != legacy_code():
                return Response({"error": "LINE webhook 簽章無效"}, status=401)
            return Response({"error": "LINE webhook 尚未完成伺服器設定"}, status=503)
        if not channel_secret:
            return Response({"error": "LINE webhook 尚未完成伺服器設定"}, status=503)
        signature = request.META.get("HTTP_X_LINE_SIGNATURE", "")
        if not verify_line_signature(raw_body, signature, channel_secret):
            return Response(
                {"error": "LINE webhook 簽章無效"},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return Response(
                {"error": "LINE webhook JSON 格式錯誤"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        events = payload.get("events") if isinstance(payload, dict) else None
        if not isinstance(events, list):
            return Response(
                {"error": "LINE webhook events 格式錯誤"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if binding:
            if payload.get('destination') != binding.bot_id:
                return Response({"error": "LINE webhook 帳號不符"}, status=401)
            active = LineChannelBinding.objects.filter(pk=binding.pk, enabled=True, credentials=binding.credentials)
            if not active.update(webhook_verified_at=timezone.now()):
                return Response({"error": "LINE 頻道設定已變更，請重試"}, status=409)

        if not events:
            return Response({"ok": True, "processed": 0})

        line_client = LineMessagingClient(access_token=access_token)
        counts = {"processed": 0, "ignored": 0, "duplicate": 0, "failed": 0}
        configuration_failed = False
        for event in events:
            if not isinstance(event, dict):
                counts["ignored"] += 1
                continue
            external_event_id, _ = _event_identity(event)
            try:
                outcome = process_line_event(client, event, line_client, channel_id=binding.bot_id if binding else "")
                counts[outcome] += 1
                if outcome == "processed" and _supported_message_type(event):
                    _ensure_line_profile(
                        client,
                        binding.bot_id if binding else "",
                        event,
                        line_client,
                    )
            except LineConfigurationError:
                configuration_failed = True
                counts["failed"] += 1
                logger.error(
                    "LINE webhook server configuration failed event_id=%s",
                    external_event_id,
                )
            except LineAPIError:
                counts["failed"] += 1
                logger.warning(
                    "LINE reply failed event_id=%s",
                    external_event_id,
                )
            except Exception:
                counts["failed"] += 1
                logger.exception(
                    "LINE webhook event processing failed event_id=%s",
                    external_event_id,
                )

        response_status = status.HTTP_200_OK
        if configuration_failed:
            response_status = status.HTTP_503_SERVICE_UNAVAILABLE
        elif counts["failed"]:
            response_status = status.HTTP_502_BAD_GATEWAY
        return Response({"ok": not counts["failed"], **counts}, status=response_status)
