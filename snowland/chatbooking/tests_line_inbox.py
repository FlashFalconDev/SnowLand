"""LINE inbox: image/sticker/video hints, read-only profiles, message dedup.

All LINE traffic is mocked; nothing here touches the network or real data.
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.db import OperationalError, connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from Client.models import Client

from . import line_webhook
from .ai.orchestrator import AIReply, _conversation_input
from .line import (
    LineAPIError,
    LineMessagingClient,
    safe_profile_name,
    safe_profile_picture,
)
from .models import (
    ChatBookingDraft,
    ChatBookingEvent,
    ChatBookingHandoff,
    ChatBookingMessage,
    ChatBookingSession,
    LineChannelBinding,
    LineUserProfile,
)

LEGACY_SECRET = "test-line-secret"
UID_A = "U" + "a" * 32
UID_B = "U" + "b" * 32
GOOD_PIC = "https://profile.line-scdn.net/synthetic-avatar-a"
FAKE_REPLY = AIReply(content="synthetic reply", message_id=0, model="fake")

SETTINGS = dict(
    LINE_CHANNEL_SECRET=LEGACY_SECRET,
    LINE_CHANNEL_ACCESS_TOKEN="test-line-access-token",
    LINE_CLIENT_CODE="snowland-test",
    LINE_API_TIMEOUT_SECONDS=3,
    LINE_LOADING_SECONDS=60,
    LINE_SESSION_TTL_DAYS=30,
    LINE_WEBHOOK_MAX_BODY_BYTES=1024 * 1024,
)


def make_event(kind="text", user="U-test-customer", message_id="m-1", event_id="e-1",
               text="你好", source_type="user", extra=None):
    message = {"id": message_id, "type": kind}
    if kind == "text":
        message["text"] = text
    message.update(extra or {})
    return {
        "type": "message",
        "mode": "active",
        "timestamp": 1784545200000,
        "source": {"type": source_type, "userId": user},
        "webhookEventId": event_id,
        "deliveryContext": {"isRedelivery": False},
        "replyToken": "temporary-reply-token",
        "message": message,
    }


class WebhookMixin:
    def post(self, events, *, secret=LEGACY_SECRET, destination="test-bot", url=None):
        raw = json.dumps(
            {"destination": destination, "events": events},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(secret.encode(), raw, hashlib.sha256).digest()
        ).decode("ascii")
        return self.client.post(
            url or self.url,
            data=raw,
            content_type="application/json",
            HTTP_X_LINE_SIGNATURE=signature,
        )

    def start_patches(self):
        names = {
            "loading": "chatbooking.line_webhook.LineMessagingClient.start_loading",
            "push": "chatbooking.line_webhook.LineMessagingClient.push",
            "reply": "chatbooking.line_webhook.LineMessagingClient.reply",
            "profile": "chatbooking.line_webhook.LineMessagingClient.get_profile",
        }
        for attr, target in names.items():
            patcher = patch(target)
            setattr(self, f"line_{attr}", patcher.start())
            self.addCleanup(patcher.stop)
        self.line_profile.return_value = ("", "")
        ai = patch("chatbooking.line_webhook.run_ai_turn", return_value=FAKE_REPLY)
        self.ai = ai.start()
        self.addCleanup(ai.stop)

    def assert_no_line_side_effects(self):
        self.ai.assert_not_called()
        self.line_reply.assert_not_called()
        self.line_push.assert_not_called()
        self.line_loading.assert_not_called()


@override_settings(**SETTINGS)
class HintTypeTests(WebhookMixin, TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name="T", internal_code="snowland-test")
        self.url = "/booking/snowland-test/api/chat/line/webhook/"
        self.start_patches()

    def test_each_hint_type_is_stored_as_a_marker_only(self):
        for index, kind in enumerate(("image", "sticker", "video")):
            event = make_event(
                kind,
                message_id=f"m-{kind}",
                event_id=f"e-{kind}",
                extra={
                    "contentProvider": {
                        "type": "external",
                        "originalContentUrl": "https://media.invalid/private-original",
                        "previewImageUrl": "https://media.invalid/private-preview",
                    },
                    "packageId": "pkg-1",
                    "stickerId": "stk-1",
                    "duration": 1000,
                },
            )
            response = self.post([event])
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["processed"], 1)
        self.assertEqual(ChatBookingSession.objects.count(), 1)
        messages = list(
            ChatBookingMessage.objects.filter(sender_type="customer").order_by("id")
        )
        self.assertEqual(
            [m.metadata["line_message_type"] for m in messages],
            ["image", "sticker", "video"],
        )
        for message in messages:
            self.assertEqual(message.content, "")
            blob = json.dumps(message.metadata)
            self.assertNotIn("media.invalid", blob)
            self.assertNotIn("pkg-1", blob)
            self.assertNotIn("temporary-reply-token", blob)
        self.assert_no_line_side_effects()
        self.assertEqual(
            set(ChatBookingEvent.objects.values_list("status", flat=True)),
            {ChatBookingEvent.STATUS_PROCESSED},
        )

    def test_hint_types_keep_time_order_with_text_in_one_session(self):
        self.post([make_event("text", message_id="m1", event_id="e1", text="第一句")])
        self.post([make_event("image", message_id="m2", event_id="e2")])
        self.post([make_event("sticker", message_id="m3", event_id="e3")])
        self.post([make_event("text", message_id="m4", event_id="e4", text="最後一句")])
        self.assertEqual(ChatBookingSession.objects.count(), 1)
        session = ChatBookingSession.objects.get()
        customer = list(
            session.messages.filter(sender_type="customer").order_by("created_at", "id")
        )
        self.assertEqual(
            [m.metadata.get("line_message_type", "text") for m in customer],
            ["text", "image", "sticker", "text"],
        )
        # AI ran only for the two text turns.
        self.assertEqual(self.ai.call_count, 2)

    def test_hint_types_do_not_reach_ai_history(self):
        self.post([make_event("text", message_id="m1", event_id="e1")])
        self.post([make_event("image", message_id="m2", event_id="e2")])
        session = ChatBookingSession.objects.get()
        last = ChatBookingMessage.objects.filter(session=session).order_by("-id").first()
        items = _conversation_input(session, last)
        self.assertTrue(items)
        self.assertTrue(all(item["content"] for item in items))

    def test_other_types_and_non_user_sources_keep_existing_ignored_behavior(self):
        for kind in ("audio", "file", "location"):
            self.post([make_event(kind, message_id=f"m-{kind}", event_id=f"e-{kind}")])
        self.post([make_event("image", source_type="group", message_id="g", event_id="eg")])
        self.assertEqual(ChatBookingMessage.objects.count(), 0)
        self.assertEqual(ChatBookingSession.objects.count(), 0)
        self.assertEqual(
            set(ChatBookingEvent.objects.values_list("status", flat=True)),
            {ChatBookingEvent.STATUS_PROCESSED},
        )
        self.assert_no_line_side_effects()

    def test_hint_type_on_human_claimed_session_stays_quiet(self):
        self.post([make_event("text", message_id="m1", event_id="e1")])
        session = ChatBookingSession.objects.get()
        session.ai_enabled = False
        session.status = ChatBookingSession.STATUS_ESCALATED
        session.save()
        self.ai.reset_mock()
        self.line_reply.reset_mock()
        self.post([make_event("video", message_id="m2", event_id="e2")])
        self.assertEqual(ChatBookingSession.objects.count(), 1)
        self.assertEqual(session.messages.filter(sender_type="customer").count(), 2)
        self.ai.assert_not_called()
        self.line_reply.assert_not_called()


@override_settings(**SETTINGS)
class DedupTests(WebhookMixin, TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name="T", internal_code="snowland-test")
        self.url = "/booking/snowland-test/api/chat/line/webhook/"
        self.start_patches()

    def counts(self):
        return (
            ChatBookingSession.objects.count(),
            ChatBookingMessage.objects.filter(sender_type="customer").count(),
        )

    def test_same_message_different_event_ids_is_one_message_one_reply(self):
        first = self.post([make_event(event_id="e-1")])
        second = self.post([make_event(event_id="e-2")])
        self.assertEqual(first.json()["processed"], 1)
        self.assertEqual(second.json()["duplicate"], 1)
        self.assertEqual(self.counts(), (1, 1))
        self.assertEqual(self.ai.call_count, 1)
        self.assertEqual(self.line_reply.call_count, 1)
        self.assertEqual(self.line_loading.call_count, 1)
        self.assertEqual(ChatBookingEvent.objects.count(), 2)
        self.assertEqual(
            set(ChatBookingEvent.objects.values_list("status", flat=True)),
            {ChatBookingEvent.STATUS_PROCESSED},
        )

    def test_same_event_redelivery_and_hint_resend(self):
        self.post([make_event("image", event_id="e-1", message_id="m-i")])
        again = self.post([make_event("image", event_id="e-1", message_id="m-i")])
        other = self.post([make_event("image", event_id="e-9", message_id="m-i")])
        self.assertEqual(again.json()["duplicate"], 1)
        self.assertEqual(other.json()["duplicate"], 1)
        self.assertEqual(self.counts(), (1, 1))

    def test_resend_never_creates_an_extra_session(self):
        self.post([make_event(event_id="e-1")])
        with patch.object(line_webhook, "_line_session") as session_factory:
            response = self.post([make_event(event_id="e-2")])
        self.assertEqual(response.json()["duplicate"], 1)
        session_factory.assert_not_called()
        self.assertEqual(ChatBookingSession.objects.count(), 1)

    def test_same_id_for_different_senders_is_not_deduped(self):
        self.post([make_event(user="U-one", event_id="e-1", message_id="same")])
        self.post([make_event(user="U-two", event_id="e-2", message_id="same")])
        self.assertEqual(self.counts(), (2, 2))
        self.assertEqual(self.ai.call_count, 2)
        keys = set(
            ChatBookingMessage.objects.filter(sender_type="customer")
            .values_list("external_message_key", flat=True)
        )
        self.assertEqual(len(keys), 2)
        # Each sender's own resend is still caught.
        again = self.post([make_event(user="U-two", event_id="e-3", message_id="same")])
        self.assertEqual(again.json()["duplicate"], 1)
        self.assertEqual(self.counts(), (2, 2))

    def test_same_id_for_different_tenants_is_not_deduped(self):
        Client.objects.create(name="Other", internal_code="other-tenant")
        # other tenant has no LINE binding: its webhook is rejected, never mixed in
        self.post([make_event(event_id="e-1")])
        response = self.post(
            [make_event(event_id="e-1")],
            url="/booking/other-tenant/api/chat/line/webhook/",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.counts(), (1, 1))

    def test_legacy_key_rows_still_dedupe_and_foreign_legacy_key_does_not(self):
        # Row written by the previous release: legacy key, same sender.
        self.post([make_event(user="U-old", event_id="e-0", message_id="legacy-id")])
        message = ChatBookingMessage.objects.get(sender_type="customer")
        self.assertEqual(
            message.external_message_key, f"{self.tenant.pk}:line:legacy-id"
        )
        again = self.post([make_event(user="U-old", event_id="e-5", message_id="legacy-id")])
        self.assertEqual(again.json()["duplicate"], 1)
        # A different sender with the same LINE id is a separate message.
        other = self.post([make_event(user="U-new", event_id="e-6", message_id="legacy-id")])
        self.assertEqual(other.json()["processed"], 1)
        self.assertEqual(self.counts(), (2, 2))
        scoped = ChatBookingMessage.objects.exclude(pk=message.pk).get(
            sender_type="customer"
        )
        self.assertIn(":line:s:", scoped.external_message_key)

    def test_failed_event_retry_still_replies_once(self):
        self.ai.side_effect = [RuntimeError("boom"), FAKE_REPLY]
        first = self.post([make_event(event_id="e-1")])
        self.assertEqual(first.status_code, 502)
        second = self.post([make_event(event_id="e-1")])
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.counts(), (1, 1))
        self.assertEqual(self.line_reply.call_count, 1)

    def test_failure_while_storing_leaves_no_stray_session(self):
        with patch.object(
            line_webhook, "_save_inbound_message", side_effect=RuntimeError("x")
        ):
            response = self.post([make_event(event_id="e-1")])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(ChatBookingSession.objects.count(), 0)

    def test_loser_of_a_commit_race_gets_duplicate_without_side_effects(self):
        self.post([make_event(event_id="e-1")])
        session = ChatBookingSession.objects.get()
        real_find = line_webhook._find_inbound_message
        calls = {"n": 0}

        def blind_first_lookup(*args, **kwargs):
            calls["n"] += 1
            return None if calls["n"] == 1 else real_find(*args, **kwargs)

        record = ChatBookingEvent.objects.create(
            client=self.tenant, channel="line", external_event_id="e-2"
        )
        with patch.object(line_webhook, "_find_inbound_message", blind_first_lookup):
            message, created = line_webhook._save_inbound_message(
                session, make_event(event_id="e-2"), record
            )
        self.assertFalse(created)
        self.assertEqual(message.session_id, session.pk)
        self.assertEqual(self.counts(), (1, 1))


@override_settings(**SETTINGS)
class BoundChannelTests(WebhookMixin, TestCase):
    """Two tenants, each with its own verified official account."""

    def setUp(self):
        key = Fernet.generate_key().decode()
        env = patch.dict(os.environ, {"SNOWLAND_SOCIAL_CREDENTIAL_KEY": key})
        env.start()
        self.addCleanup(env.stop)
        self.start_patches()
        self.tenants = {}
        for code, bot, secret in (
            ("tenant-a", "U" + "1" * 32, "secret-a"),
            ("tenant-b", "U" + "2" * 32, "secret-b"),
        ):
            tenant = Client.objects.create(name=code, internal_code=code)
            LineChannelBinding.objects.create(
                client=tenant,
                bot_id=bot,
                display_name=code,
                enabled=True,
                webhook_verified_at=timezone.now(),
                credentials=Fernet(key.encode())
                .encrypt(
                    json.dumps(
                        {"client": tenant.pk, "bot": bot, "secret": secret, "token": "t" * 24}
                    ).encode()
                )
                .decode(),
            )
            self.tenants[code] = (tenant, bot, secret)

    def send(self, code, events):
        tenant, bot, secret = self.tenants[code]
        return self.post(
            events,
            secret=secret,
            destination=bot,
            url=f"/booking/{code}/api/chat/line/webhook/",
        )

    def test_same_ids_across_tenants_and_accounts_are_independent(self):
        for code in ("tenant-a", "tenant-b"):
            response = self.send(code, [make_event(user=UID_A, message_id="same", event_id="same-e")])
            self.assertEqual(response.json()["processed"], 1, response.content)
        self.assertEqual(ChatBookingSession.objects.count(), 2)
        self.assertEqual(
            ChatBookingMessage.objects.filter(sender_type="customer").count(), 2
        )
        self.assertEqual(
            set(ChatBookingSession.objects.values_list("line_channel_id", flat=True)),
            {"U" + "1" * 32, "U" + "2" * 32},
        )
        # Resend inside one tenant is still a duplicate.
        again = self.send("tenant-a", [make_event(user=UID_A, message_id="same", event_id="other-e")])
        self.assertEqual(again.json()["duplicate"], 1)
        self.assertEqual(
            ChatBookingMessage.objects.filter(sender_type="customer").count(), 2
        )

    def test_same_user_after_channel_change_gets_independent_conversation(self):
        tenant, bot, secret = self.tenants["tenant-a"]
        self.send("tenant-a", [make_event(user=UID_A, message_id="x", event_id="e1")])
        old_bot = bot
        new_bot = "U" + "9" * 32
        binding = LineChannelBinding.objects.get(client=tenant)
        data = json.loads(
            Fernet(os.environ["SNOWLAND_SOCIAL_CREDENTIAL_KEY"].encode()).decrypt(
                binding.credentials.encode()
            )
        )
        data["bot"] = new_bot
        binding.bot_id = new_bot
        binding.credentials = (
            Fernet(os.environ["SNOWLAND_SOCIAL_CREDENTIAL_KEY"].encode())
            .encrypt(json.dumps(data).encode())
            .decode()
        )
        binding.save()
        self.tenants["tenant-a"] = (tenant, new_bot, secret)
        response = self.send("tenant-a", [make_event(user=UID_A, message_id="x", event_id="e2")])
        self.assertEqual(response.json()["processed"], 1)
        self.assertEqual(
            sorted(ChatBookingSession.objects.values_list("line_channel_id", flat=True)),
            sorted([old_bot, new_bot]),
        )


@override_settings(**SETTINGS)
class ProfileIntakeTests(WebhookMixin, TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name="T", internal_code="snowland-test")
        self.url = "/booking/snowland-test/api/chat/line/webhook/"
        self.start_patches()

    def test_webhook_never_calls_line_profile(self):
        self.line_profile.side_effect = AssertionError("webhook must not look up profiles")
        for index, kind in enumerate(("text", "image", "sticker", "video")):
            response = self.post(
                [make_event(kind, user=UID_A, event_id=f"e{index}", message_id=f"m{index}")]
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["processed"], 1)
        self.line_profile.assert_not_called()
        self.assertEqual(LineUserProfile.objects.count(), 0)
        self.assertEqual(ChatBookingMessage.objects.filter(sender_type="customer").count(), 4)

    def test_profile_is_scoped_by_tenant_account_and_user(self):
        from chatbooking.line_webhook import save_line_profile

        other = Client.objects.create(name="T2", internal_code="snowland-other")
        line = LineMessagingClient(access_token="t" * 24)
        self.line_profile.side_effect = [
            ("同名客人", GOOD_PIC + "-1"),
            ("同名客人", GOOD_PIC + "-2"),
            ("同名客人", GOOD_PIC + "-3"),
        ]
        save_line_profile(self.tenant, "U" + "1" * 32, UID_A, line)
        save_line_profile(other, "U" + "1" * 32, UID_A, line)
        save_line_profile(self.tenant, "U" + "2" * 32, UID_A, line)
        self.assertEqual(LineUserProfile.objects.count(), 3)
        self.assertEqual(
            sorted(LineUserProfile.objects.values_list("picture_url", flat=True)),
            [GOOD_PIC + "-1", GOOD_PIC + "-2", GOOD_PIC + "-3"],
        )

    def test_non_line_user_id_never_triggers_a_lookup(self):
        self.post([make_event(user="../../etc?x=1", event_id="e1", message_id="m1")])
        self.line_profile.assert_not_called()
        self.assertEqual(LineUserProfile.objects.count(), 0)

    def test_duplicate_and_ignored_events_do_not_look_up(self):
        self.post([make_event(user=UID_A, event_id="e1", message_id="m1")])
        LineUserProfile.objects.all().delete()
        self.line_profile.reset_mock()
        self.post([make_event(user=UID_A, event_id="e2", message_id="m1")])
        self.post([make_event("audio", user=UID_A, event_id="e3", message_id="m3")])
        self.line_profile.assert_not_called()


class ProfileSafetyTests(SimpleTestCase):
    def test_picture_allowlist(self):
        self.assertEqual(safe_profile_picture(GOOD_PIC), GOOD_PIC)
        for bad in (
            "", None, 5, "http://profile.line-scdn.net/a",
            "https://evil.example/a", "https://line-scdn.net.evil.example/a",
            "https://user:pw@profile.line-scdn.net/a", "https://profile.line-scdn.net:444/a",
            "javascript:alert(1)", "data:image/png;base64,AAAA",
            "https://profile.line-scdn.net/a b", "https://profile.line-scdn.net/a\"onerror=1",
            "https://profile.line-scdn.net/a#x", "//profile.line-scdn.net/a",
            "https://profile.line-scdn.net/" + "a" * 600,
        ):
            self.assertEqual(safe_profile_picture(bad), "", bad)

    def test_name_is_plain_and_bounded(self):
        self.assertEqual(safe_profile_name("A\u200bB\x00\n"), "AB")
        self.assertEqual(len(safe_profile_name("x" * 500)), 100)
        self.assertEqual(safe_profile_name(None), "")
        self.assertEqual(safe_profile_name({"a": 1}), "")

    def test_get_profile_is_read_only_no_redirect_short_timeout(self):
        http = Mock()
        http.get.return_value = Mock(
            status_code=200,
            json=lambda: {"displayName": "雪友", "pictureUrl": GOOD_PIC, "userId": UID_A},
        )
        client = LineMessagingClient(access_token="t" * 24, timeout=10, http_client=http)
        self.assertEqual(client.get_profile(UID_A), ("雪友", GOOD_PIC))
        args, kwargs = http.get.call_args
        self.assertEqual(args[0], f"https://api.line.me/v2/bot/profile/{UID_A}")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertLessEqual(kwargs["timeout"], 3)
        http.post.assert_not_called()

    def test_get_profile_failures_raise_without_requests_for_bad_ids(self):
        http = Mock()
        client = LineMessagingClient(access_token="t" * 24, http_client=http)
        with self.assertRaises(LineAPIError):
            client.get_profile("../x")
        http.get.assert_not_called()
        http.get.return_value = Mock(status_code=404)
        with self.assertRaises(LineAPIError):
            client.get_profile(UID_A)
        http.get.return_value = Mock(status_code=200, json=Mock(side_effect=ValueError))
        with self.assertRaises(LineAPIError):
            client.get_profile(UID_A)
        http.get.return_value = Mock(status_code=200, json=lambda: ["x"])
        with self.assertRaises(LineAPIError):
            client.get_profile(UID_A)
        http.get.return_value = Mock(
            status_code=200, json=lambda: {"displayName": 5, "pictureUrl": "http://x"}
        )
        self.assertEqual(client.get_profile(UID_A), ("", ""))


@override_settings(LINE_CLIENT_CODE="snowland-test", LINE_CHANNEL_ACCESS_TOKEN="test-line-token",
                   LINE_CHANNEL_SECRET=LEGACY_SECRET)
class AdminProfileAndHintTests(TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name="T", internal_code="snowland-test")
        self.other = Client.objects.create(name="O", internal_code="other-tenant")
        self.manager = self.make_manager("mgr", self.tenant, ["chat_support"])
        self.client.force_login(self.manager)
        self.base = "/api/admin/snowland-test/chat-support/"
        self.session = self.make_session(self.tenant, UID_A)
        self.session2 = self.make_session(self.tenant, UID_B)

    def make_manager(self, name, tenant, permissions):
        user = User.objects.create_user(username=name, email=f"{name}@example.com", password="x")
        profile = user.userprofile
        profile.is_manager = True
        profile.manager_client = tenant
        profile.role = "hq_admin"
        profile.admin_permissions = permissions
        profile.save()
        return user

    def make_session(self, tenant, user, channel=""):
        session = ChatBookingSession.objects.create(
            client=tenant, channel="line", external_user_id=user, line_channel_id=channel,
            access_token_hash="h", expires_at=timezone.now() + timedelta(days=1),
        )
        ChatBookingDraft.objects.create(session=session)
        return session

    def add(self, session, content="", kind=None, sender="customer", seconds=0):
        message = ChatBookingMessage.objects.create(
            session=session,
            direction="inbound" if sender == "customer" else "outbound",
            sender_type=sender, content=content,
            metadata={"line_message_type": kind} if kind else {},
        )
        ChatBookingMessage.objects.filter(pk=message.pk).update(
            created_at=timezone.now() + timedelta(seconds=seconds)
        )
        return message

    def test_detail_shows_hints_in_order_and_list_hint(self):
        self.add(self.session, "文字一", seconds=1)
        self.add(self.session, "", "image", seconds=2)
        self.add(self.session, "", "sticker", seconds=3)
        self.add(self.session, "", "video", seconds=4)
        detail = self.client.get(f"{self.base}{self.session.pk}/").json()["data"]
        self.assertEqual(
            [m["line_message_type"] for m in detail["messages"]],
            ["", "image", "sticker", "video"],
        )
        listing = self.client.get(self.base).json()["data"]["list"]
        row = next(r for r in listing if r["id"] == str(self.session.pk))
        self.assertEqual(row["last_message"], "［影片］")

    def test_unknown_marker_is_not_exposed(self):
        self.add(self.session, "", "audio")
        detail = self.client.get(f"{self.base}{self.session.pk}/").json()["data"]
        self.assertEqual(detail["messages"][0]["line_message_type"], "")

    def test_profile_shown_default_when_missing_failed_or_unsafe(self):
        LineUserProfile.objects.create(
            client=self.tenant, external_user_id=UID_A, display_name="同名", picture_url=GOOD_PIC,
        )
        LineUserProfile.objects.create(
            client=self.tenant, external_user_id=UID_B, display_name="同名",
            picture_url="https://evil.example/x.png",
        )
        listing = self.client.get(self.base).json()["data"]["list"]
        by_id = {r["id"]: r for r in listing}
        a = by_id[str(self.session.pk)]["line_profile"]
        b = by_id[str(self.session2.pk)]["line_profile"]
        self.assertEqual(a, {"display_name": "同名", "avatar_url": GOOD_PIC})
        self.assertEqual(b, {"display_name": "同名", "avatar_url": ""})
        self.assertEqual(len(listing), 2)  # same name, still two conversations
        LineUserProfile.objects.filter(external_user_id=UID_A).update(status="failed")
        detail = self.client.get(f"{self.base}{self.session.pk}/").json()["data"]
        self.assertEqual(detail["line_profile"], {"display_name": "", "avatar_url": ""})

    def test_profile_never_crosses_channel_or_tenant(self):
        bound = self.make_session(self.tenant, UID_A, channel="U" + "5" * 32)
        LineUserProfile.objects.create(
            client=self.tenant, line_channel_id="", external_user_id=UID_A,
            display_name="舊頻道", picture_url=GOOD_PIC,
        )
        LineUserProfile.objects.create(
            client=self.other, line_channel_id="", external_user_id=UID_A,
            display_name="別租戶", picture_url=GOOD_PIC + "-o",
        )
        listing = {r["id"]: r for r in self.client.get(self.base).json()["data"]["list"]}
        self.assertEqual(listing[str(self.session.pk)]["line_profile"]["display_name"], "舊頻道")
        self.assertEqual(listing[str(bound.pk)]["line_profile"]["display_name"], "")

    def test_list_profile_lookup_is_one_query_not_per_row(self):
        from django.test.utils import CaptureQueriesContext

        def profile_queries(extra):
            for index in range(extra):
                self.make_session(self.tenant, "U" + f"{index:032x}")
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(self.base)
            return sum("chatbooking_lineuserprofile" in q["sql"] for q in ctx.captured_queries)

        self.assertEqual(profile_queries(0), 1)
        self.assertEqual(profile_queries(8), 1)

    @patch("chatbooking.admin_views.line_credentials")
    def test_refresh_profile_is_explicit_scoped_and_permissioned(self, creds):
        creds.return_value = (None, "s", "t" * 24)
        url = f"{self.base}{self.session.pk}/refresh-profile/"
        with patch.object(
            LineMessagingClient, "get_profile", return_value=("新名", GOOD_PIC)
        ) as lookup:
            self.assertEqual(self.client.get(self.base).status_code, 200)
            lookup.assert_not_called()  # reading never fetches
            ok = self.client.post(url)
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(ok.json()["data"]["line_profile"]["display_name"], "新名")
        lookup.assert_called_once_with(UID_A)
        # failure keeps the previous good snapshot and reports 502
        with patch.object(LineMessagingClient, "get_profile", side_effect=LineAPIError("x")):
            failed = self.client.post(url)
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.json()["data"]["line_profile"]["display_name"], "新名")
        # other tenant's session is not reachable
        foreign = self.make_session(self.other, UID_B)
        self.assertEqual(
            self.client.post(f"{self.base}{foreign.pk}/refresh-profile/").status_code, 404
        )
        # no chat_support permission
        self.client.force_login(self.make_manager("noperm", self.tenant, []))
        self.assertEqual(self.client.post(url).status_code, 403)

    def test_refresh_profile_rejects_non_line_ids_without_calling_line(self):
        session = self.make_session(self.tenant, "U-not-real")
        with patch.object(LineMessagingClient, "get_profile") as lookup:
            response = self.client.post(f"{self.base}{session.pk}/refresh-profile/")
        self.assertEqual(response.status_code, 409)
        lookup.assert_not_called()

    def test_claim_reply_resolve_still_work_with_hint_messages(self):
        self.add(self.session, "", "image")
        claim = self.client.post(f"{self.base}{self.session.pk}/claim/")
        self.assertEqual(claim.status_code, 200)
        self.assertIn("line_profile", claim.json()["data"])
        with patch("chatbooking.admin_views.line_credentials", return_value=(None, "s", "t" * 24)), \
                patch.object(LineMessagingClient, "push") as push:
            reply = self.client.post(
                f"{self.base}{self.session.pk}/reply/",
                data={"content": "收到圖片了", "client_message_id": "11111111-1111-4111-8111-111111111111"},
                content_type="application/json",
            )
        self.assertEqual(reply.status_code, 200, reply.content)
        push.assert_called_once()
        resolve = self.client.post(
            f"{self.base}{self.session.pk}/resolve/",
            data={"resume_ai": False}, content_type="application/json",
        )
        self.assertEqual(resolve.status_code, 200)


@override_settings(**SETTINGS)
@skipUnless(
    os.environ.get("SNOWLAND_FILE_DB_CONCURRENCY") == "1"
    and connection.vendor == "sqlite",
    "needs a file-backed SQLite test DB (see docs/line-inbox-types-profile-dedup.md)",
)
class FileDbConcurrencyTests(WebhookMixin, TransactionTestCase):
    """Real thread overlap on SQLite.

    SQLite serialises writers, so this proves the DB-level uniqueness and the
    one-transaction ingest hold under overlap; it says nothing about MySQL
    row-lock timing, which only the MySQL CI job can exercise.
    """

    def setUp(self):
        self.tenant = Client.objects.create(name="T", internal_code="snowland-test")
        self.url = "/booking/snowland-test/api/chat/line/webhook/"
        self.start_patches()

    def run_overlapped(self, events):
        barrier = threading.Barrier(len(events), timeout=10)
        real_find = line_webhook._find_inbound_message
        first_call = threading.local()

        def find_then_wait(*args, **kwargs):
            result = real_find(*args, **kwargs)
            if not getattr(first_call, "done", False):
                first_call.done = True
                try:
                    barrier.wait()  # every worker has finished its duplicate check
                except threading.BrokenBarrierError:
                    pass
            return result

        outcomes = [None] * len(events)

        def worker(index, event):
            try:
                line_client = LineMessagingClient(access_token="t" * 24)
                outcomes[index] = line_webhook.process_line_event(
                    self.tenant, event, line_client
                )
            except OperationalError:
                outcomes[index] = "busy"  # SQLite writer lock: LINE would redeliver
            except Exception as exc:  # noqa: BLE001
                outcomes[index] = f"error:{type(exc).__name__}"
            finally:
                connections.close_all()

        with patch.object(line_webhook, "_find_inbound_message", find_then_wait):
            threads = [
                threading.Thread(target=worker, args=(i, e)) for i, e in enumerate(events)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        return outcomes

    def test_same_message_with_distinct_event_ids_overlapping(self):
        events = [make_event(event_id=f"e-{i}") for i in range(3)]
        outcomes = self.run_overlapped(events)
        self.assertFalse([o for o in outcomes if str(o).startswith("error:")], outcomes)
        self.assertEqual(outcomes.count("processed"), 1, outcomes)
        self.assertEqual(ChatBookingSession.objects.count(), 1)
        self.assertEqual(
            ChatBookingMessage.objects.filter(sender_type="customer").count(), 1
        )
        self.assertEqual(self.ai.call_count, 1)
        self.assertEqual(self.line_reply.call_count, 1)
        # Any worker the SQLite writer lock turned away is safe to redeliver.
        for index, event in enumerate(events):
            if outcomes[index] == "busy":
                again = line_webhook.process_line_event(
                    self.tenant, event, LineMessagingClient(access_token="t" * 24)
                )
                self.assertIn(again, {"duplicate"})
        self.assertEqual(
            ChatBookingMessage.objects.filter(sender_type="customer").count(), 1
        )
        self.assertEqual(self.ai.call_count, 1)

    def test_same_id_for_different_senders_overlapping_both_land(self):
        events = [
            make_event(user="U-one", event_id="e-1", message_id="same"),
            make_event(user="U-two", event_id="e-2", message_id="same"),
        ]
        outcomes = self.run_overlapped(events)
        for index, event in enumerate(events):
            if outcomes[index] == "busy":
                outcomes[index] = line_webhook.process_line_event(
                    self.tenant, event, LineMessagingClient(access_token="t" * 24)
                )
        self.assertEqual(outcomes, ["processed", "processed"])
        self.assertEqual(ChatBookingSession.objects.count(), 2)
        self.assertEqual(
            ChatBookingMessage.objects.filter(sender_type="customer").count(), 2
        )


@override_settings(**SETTINGS)
@skipUnless(connection.vendor == "mysql", "needs a real MySQL connection")
class MySQLConcurrencyTests(WebhookMixin, TransactionTestCase):
    """Real overlap on MySQL/InnoDB row locks, with no retry of any delivery.

    The first worker to reach the duplicate check holds the tenant row lock and
    is paused there. The main thread then polls ``information_schema.innodb_trx``
    until every other worker is observed in ``LOCK WAIT``; only then is the
    leader released. So overlap is observed, not assumed.
    """

    def setUp(self):
        self.tenant = Client.objects.create(name="T", internal_code="snowland-test")
        self.url = "/booking/snowland-test/api/chat/line/webhook/"
        self.start_patches()

    def run_overlapped(self, jobs):
        """jobs: list of (event, channel_id). Returns (outcomes, waiters_seen)."""
        real_find = line_webhook._find_inbound_message
        state_lock = threading.Lock()
        state = {"leader": None}
        leader_in = threading.Event()
        release = threading.Event()

        def find_then_hold(*args, **kwargs):
            result = real_find(*args, **kwargs)
            with state_lock:
                if state["leader"] is None:
                    state["leader"] = threading.get_ident()
            if state["leader"] == threading.get_ident() and not leader_in.is_set():
                leader_in.set()
                release.wait(30)
            return result

        outcomes = [None] * len(jobs)

        def worker(index, event, channel_id):
            try:
                line_client = LineMessagingClient(access_token="t" * 24)
                outcomes[index] = line_webhook.process_line_event(
                    self.tenant, event, line_client, channel_id=channel_id
                )
            except Exception as exc:  # noqa: BLE001 - recorded, never retried
                outcomes[index] = f"error:{type(exc).__name__}:{exc}"
            finally:
                connections.close_all()

        waiters_seen = 0
        with patch.object(line_webhook, "_find_inbound_message", find_then_hold):
            threads = [
                threading.Thread(target=worker, args=(i, e, c))
                for i, (e, c) in enumerate(jobs)
            ]
            for thread in threads:
                thread.start()
            self.assertTrue(leader_in.wait(20), "no worker reached the lock")
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT COUNT(*) FROM information_schema.innodb_trx "
                        "WHERE trx_state = 'LOCK WAIT'"
                    )
                    waiters_seen = cursor.fetchone()[0]
                if waiters_seen >= len(jobs) - 1:
                    break
                time.sleep(0.05)
            release.set()
            for thread in threads:
                thread.join(30)
        return outcomes, waiters_seen

    def customer_messages(self):
        return ChatBookingMessage.objects.filter(sender_type="customer")

    def test_same_message_distinct_events_one_message_one_side_effect(self):
        jobs = [(make_event(event_id=f"e-{i}"), "") for i in range(3)]
        outcomes, waiters = self.run_overlapped(jobs)
        self.assertEqual(waiters, 2, "workers did not truly overlap")
        self.assertEqual(sorted(outcomes), ["duplicate", "duplicate", "processed"])
        self.assertEqual(ChatBookingSession.objects.count(), 1)
        self.assertEqual(self.customer_messages().count(), 1)
        self.assertEqual(self.ai.call_count, 1)
        self.assertEqual(self.line_reply.call_count, 1)
        self.assertEqual(self.line_push.call_count, 0)

    def test_same_message_id_different_senders_both_land(self):
        jobs = [
            (make_event(user="U-one", event_id="e-1", message_id="same"), ""),
            (make_event(user="U-two", event_id="e-2", message_id="same"), ""),
        ]
        outcomes, waiters = self.run_overlapped(jobs)
        self.assertEqual(waiters, 1, "workers did not truly overlap")
        self.assertEqual(outcomes, ["processed", "processed"])
        self.assertEqual(ChatBookingSession.objects.count(), 2)
        self.assertEqual(self.customer_messages().count(), 2)
        self.assertEqual(self.ai.call_count, 2)

    def test_same_message_id_different_official_accounts_both_land(self):
        jobs = [
            (make_event(event_id="e-1", message_id="same"), "U" + "1" * 32),
            (make_event(event_id="e-2", message_id="same"), "U" + "2" * 32),
        ]
        outcomes, waiters = self.run_overlapped(jobs)
        self.assertEqual(waiters, 1, "workers did not truly overlap")
        self.assertEqual(outcomes, ["processed", "processed"])
        self.assertEqual(
            sorted(ChatBookingSession.objects.values_list("line_channel_id", flat=True)),
            ["U" + "1" * 32, "U" + "2" * 32],
        )
        self.assertEqual(self.customer_messages().count(), 2)
        self.assertEqual(self.ai.call_count, 2)
