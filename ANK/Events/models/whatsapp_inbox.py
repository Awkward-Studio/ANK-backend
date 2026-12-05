from django.conf import settings
from django.db import models


class WhatsAppInboxContact(models.Model):
    sender_id = models.CharField(max_length=100)
    user_id = models.CharField(max_length=135)
    phone = models.CharField(max_length=20, blank=True)
    name = models.CharField(max_length=255, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["sender_id", "user_id"], name="wa_inbox_contact_identity"),
            models.UniqueConstraint(fields=["sender_id", "phone"], condition=~models.Q(phone=""),
                                    name="wa_inbox_contact_phone"),
        ]


class WhatsAppInboxRead(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    sender_id = models.CharField(max_length=100)
    peer = models.CharField(max_length=135)
    through = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "sender_id", "peer"], name="wa_inbox_read_identity"),
        ]


class WhatsAppInboxSync(models.Model):
    sender_id = models.CharField(max_length=100, primary_key=True)
    last_inbound_at = models.DateTimeField(null=True)
    last_echo_at = models.DateTimeField(null=True)
    last_contacts_at = models.DateTimeField(null=True)
    history_state = models.CharField(max_length=16, default="unavailable")
    history_progress = models.PositiveSmallIntegerField(default=0)
    sync_requested_at = models.DateTimeField(null=True)
    contact_request_id = models.CharField(max_length=128, blank=True)
    history_request_id = models.CharField(max_length=128, blank=True)
    last_error = models.CharField(max_length=255, blank=True)
