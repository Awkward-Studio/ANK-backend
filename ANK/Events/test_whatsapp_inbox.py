from datetime import timedelta
import os
from io import StringIO
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Events.models import WhatsAppInboxSync, WhatsAppMessageLog, WhatsAppWebhookReceipt
from MessageTemplates.models import WhatsAppPhoneNumber
from Staff.models import User


@patch.dict(os.environ, {"DJANGO_RSVP_SECRET": "inbox-test"})
class WhatsAppInboxTests(TestCase):
    sender_id = "1001"
    peer = "US.1234567890"
    phone = "919000000001"

    def setUp(self):
        for sender_id in (self.sender_id, "1002"):
            WhatsAppPhoneNumber.objects.create(
                phone_number_id=sender_id, waba_id="500", display_phone_number="+919000000999",
            )
        self.staff = User.objects.create(name="Inbox Admin", email="admin@example.test", role="admin")
        self.client = APIClient()
        self.client.force_authenticate(self.staff)
        self.root = f"/api/whatsapp/inbox/{self.sender_id}/"

    def webhook(self, field, waba="500", **value):
        return self.client.post("/api/webhooks/whatsapp-inbox/", {
            "waba_id": waba, "field": field, "value": {
                "metadata": {"phone_number_id": self.sender_id}, **value,
            },
        }, format="json", HTTP_X_WEBHOOK_TOKEN="inbox-test")

    def incoming(self, wamid="incoming", at=None, **overrides):
        data = {
            "id": wamid, "from": self.phone, "from_user_id": self.peer,
            "timestamp": str(int((at or timezone.now()).timestamp())),
            "type": "text", "text": {"body": "Where is the venue?"},
        }
        return self.webhook("messages", messages=[{**data, **overrides}])

    def thread(self, peer=None):
        return self.client.get(f"{self.root}thread/{peer or self.peer}/")

    def test_echo_replay_and_alias_are_in_one_exact_sender_thread(self):
        WhatsAppMessageLog.objects.create(
            wamid="broadcast", recipient_id=self.phone, sender_phone_number_id=self.sender_id,
            message_type="template", template_name="invite", event_id=str(uuid4()),
        )
        WhatsAppMessageLog.objects.create(
            wamid="other-sender", recipient_id=self.phone, sender_phone_number_id="1002",
        )
        WhatsAppMessageLog.objects.create(
            wamid="same-suffix", recipient_id="449000000001", sender_phone_number_id=self.sender_id,
        )
        self.incoming(context={"id": "broadcast"})
        echo = {
            "id": "phone-reply", "to_user_id": self.peer, "timestamp": str(int(timezone.now().timestamp())),
            "type": "text", "text": {"body": "Sent from the phone"},
        }
        for _ in range(2):
            self.assertEqual(self.webhook("smb_message_echoes", message_echoes=[echo]).status_code, 200)
        self.assertEqual(WhatsAppMessageLog.objects.get(wamid="incoming").event_id,
                         WhatsAppMessageLog.objects.get(wamid="broadcast").event_id)
        self.assertEqual({m["wa_message_id"] for m in self.thread(self.phone).json()["messages"]},
                         {"incoming", "phone-reply", "broadcast"})
        listing = self.client.get(f"{self.root}threads/")
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual({row["id"] for row in listing.json()["results"]}, {self.peer, "449000000001"})
        searched = self.client.get(f"{self.root}threads/", {"search": self.phone}).json()
        self.assertEqual(searched["count"], 1, searched)
        self.assertEqual(self.client.get(f"{self.root}threads/", {"filter": "unread"}).json()["count"], 1)
        status = self.thread().json()["service_window"]
        self.client.patch(f"{self.root}thread/{self.peer}/", {"through": status["last_inbound"]}, format="json")
        self.assertEqual(self.client.get(f"{self.root}threads/", {"filter": "unread"}).json()["count"], 0)

    def test_history_is_queued_and_preserves_dates_and_media(self):
        past = timezone.now() - timedelta(days=40)
        timestamp = str(int(past.timestamp()))
        self.webhook("history", history=[{"metadata": {"progress": 100}, "threads": [{
            "context": {"wa_id": self.phone, "user_id": self.peer},
            "messages": [{"id": "older-media", "from": self.phone, "timestamp": timestamp,
                          "type": "media_placeholder"}],
        }]}])
        self.webhook("history", messages=[{
            "id": "older-media", "from": self.phone, "from_user_id": self.peer, "timestamp": timestamp,
            "type": "image", "image": {"id": "1234"},
        }])
        self.assertFalse(WhatsAppMessageLog.objects.exists())
        call_command("process_whatsapp_inbox", stdout=StringIO())
        row = WhatsAppMessageLog.objects.get(wamid="older-media")
        self.assertEqual(int(row.provider_at.timestamp()), int(past.timestamp()))
        self.assertEqual(row.media_id, "1234")
        self.assertEqual(WhatsAppInboxSync.objects.get(pk=self.sender_id).history_state, "imported")
        self.assertFalse(self.thread().json()["service_window"]["in_window"])
        self.assertFalse(WhatsAppWebhookReceipt.objects.exclude(state="completed").exists())

    def test_recent_pre_onboarding_history_does_not_open_service_window(self):
        past = timezone.now() - timedelta(minutes=5)
        self.webhook("history", history=[{"threads": [{
            "context": {"wa_id": self.phone, "user_id": self.peer},
            "messages": [{"id": "before-onboarding", "from": self.phone, "timestamp": str(int(past.timestamp())),
                          "type": "text", "text": {"body": "Previous conversation"}}],
        }]}])
        call_command("process_whatsapp_inbox", stdout=StringIO())
        thread = self.thread().json()
        self.assertEqual(thread["messages"][0]["wa_message_id"], "before-onboarding")
        self.assertFalse(thread["service_window"]["in_window"])

        self.incoming("after-onboarding")
        self.assertTrue(self.thread().json()["service_window"]["in_window"])

    def test_stale_edit_cannot_restore_revoked_echo(self):
        now = int(timezone.now().timestamp())
        echo = {"to_user_id": self.peer, "id": "original", "timestamp": str(now)}
        self.webhook("smb_message_echoes", message_echoes=[{**echo, "type": "text", "text": {"body": "Original"}}])
        self.webhook("smb_message_echoes", message_echoes=[{
            **echo, "id": "revoke", "timestamp": str(now + 2), "type": "revoke",
            "revoke": {"original_message_id": "original"},
        }])
        self.webhook("smb_message_echoes", message_echoes=[{
            **echo, "id": "edit", "timestamp": str(now + 1), "type": "edit",
            "edit": {"original_message_id": "original", "message": {"type": "text", "text": {"body": "Edit"}}},
        }])
        self.assertEqual(self.thread().json()["messages"][0]["content"], "Message deleted")

    def test_wrong_waba_is_ignored_and_reads_require_admin(self):
        self.webhook("smb_message_echoes", waba="999", message_echoes=[{"id": "bad"}])
        self.assertFalse(WhatsAppMessageLog.objects.exists())
        self.client.force_authenticate(None)
        self.assertEqual(self.thread().status_code, 401)
        self.staff.role = "staff"
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.thread().status_code, 403)

    @patch.object(WhatsAppPhoneNumber, "get_access_token", return_value="fixture")
    @patch("Events.views.whatsapp_inbox.requests.post")
    def test_captionless_send_and_duplicate_request(self, send, _token):
        self.incoming()
        send.return_value = Mock(ok=True, status_code=200)
        send.return_value.json.return_value = {"messages": [{"id": "outgoing"}]}
        request = {"request_id": str(uuid4()), "media_type": "image", "media_id": "1234"}
        for status in (201, 200):
            response = self.client.post(f"{self.root}thread/{self.peer}/send/", request, format="json")
            self.assertEqual(response.status_code, status, response.content)
            self.assertEqual(response.json()["status"], "sent")
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["json"]["recipient"], self.peer)
        self.assertEqual(send.call_args.kwargs["json"]["image"], {"id": "1234"})

    @patch("Events.views.whatsapp_inbox.requests.post")
    def test_new_template_or_wrong_sender_does_not_open_freeform_window(self, send):
        self.incoming()
        response = self.client.post(f"/api/whatsapp/inbox/1002/thread/{self.peer}/send/", {
            "request_id": str(uuid4()), "text": "Wrong sender",
        }, format="json")
        self.assertEqual(response.status_code, 409)
        send.assert_not_called()

    def test_interrupted_outbound_is_reconciled_by_meta_callback(self):
        row = WhatsAppMessageLog.objects.create(
            sender_phone_number_id=self.sender_id, source="ank", status="unknown",
            recipient_id=self.peer, wamid="preflight", body="Already attempted",
        )
        row.wamid = f"ank-inbox:{row.pk}"
        row.save(update_fields=["wamid"])
        response = self.client.post("/api/webhooks/message-status/", {
            "status": "delivered", "wamid": "confirmed-by-meta", "sender_phone_number_id": self.sender_id,
            "status_payload": {"biz_opaque_callback_data": row.wamid},
        }, format="json", HTTP_X_WEBHOOK_TOKEN="inbox-test")
        self.assertEqual(response.status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.wamid, "confirmed-by-meta")
        self.assertEqual(row.status, "delivered")
        self.assertEqual(WhatsAppMessageLog.objects.count(), 1)

    def test_edit_arriving_before_original_is_applied_on_ingest(self):
        now = int(timezone.now().timestamp())
        echo = {"to_user_id": self.peer, "id": "original", "timestamp": str(now)}
        self.webhook("smb_message_echoes", message_echoes=[{
            **echo, "type": "edit", "id": "edit-first", "timestamp": str(now + 1),
            "edit": {"original_message_id": "original", "message": {"type": "text", "text": {"body": "After"}}},
        }])
        self.webhook("smb_message_echoes", message_echoes=[{**echo, "type": "text", "text": {"body": "Before"}}])
        self.assertEqual(self.thread().json()["messages"][0]["content"], "After")

    @patch.object(WhatsAppPhoneNumber, "get_access_token", return_value="fixture")
    @patch("Events.views.whatsapp_inbox.requests.post")
    @patch("Events.views.whatsapp_inbox.requests.get")
    def test_approved_template_sends_outside_window_without_opening_it(self, lookup, send, _token):
        lookup.return_value.json.return_value = {"data": [{
            "name": "venue", "language": "en_US", "status": "APPROVED",
            "components": [{"type": "BODY", "text": "Meet at {{1}}."}],
        }]}
        send.return_value = Mock(ok=True, status_code=200)
        send.return_value.json.return_value = {"messages": [{"id": "template-out"}]}
        response = self.client.post(f"{self.root}thread/{self.peer}/send/", {
            "request_id": str(uuid4()), "template_name": "venue", "language": "en_US",
            "parameters": ["Lotus Hall"],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["content"], "Meet at Lotus Hall.")
        self.assertFalse(self.thread().json()["service_window"]["in_window"])
