import logging
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from Events.models import WhatsAppInboxSync, WhatsAppWebhookReceipt
from Events.services.whatsapp_inbox import ingest_change
from MessageTemplates.models import WhatsAppPhoneNumber

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Process durable WhatsApp Business app history callbacks."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true")

    def handle(self, *args, **options):
        while True:
            try:
                worked = self.process_one()
            except Exception:
                if not options["watch"]:
                    raise
                logger.exception("WhatsApp history worker could not access its queue")
                worked = False
            finally:
                if options["watch"]:
                    close_old_connections()
            if not worked:
                if not options["watch"]:
                    return
                time.sleep(5)

    @transaction.atomic
    def process_one(self):
        receipt = WhatsAppWebhookReceipt.objects.select_for_update(skip_locked=True).filter(
            event_kind="inbox_history",
        ).filter(
            Q(state="processing") | Q(state="failed", attempts__lt=5, lease_expires_at__lte=timezone.now())
        ).order_by("first_seen_at").first()
        if not receipt:
            return False
        receipt.attempts += 1
        sender_id = receipt.metadata["sender"]
        try:
            with transaction.atomic():
                sender = WhatsAppPhoneNumber.objects.get(
                    phone_number_id=sender_id, waba_id=receipt.metadata["waba"], is_active=True,
                )
                ingest_change(sender, "history", receipt.metadata["value"])
        except Exception:
            logger.exception("WhatsApp history processing failed for receipt %s", receipt.pk)
            receipt.state = "failed"
            receipt.lease_expires_at = timezone.now() + timedelta(minutes=receipt.attempts)
            WhatsAppInboxSync.objects.update_or_create(
                sender_id=sender_id, defaults={"history_state": "failed", "last_error": "A history batch could not be imported."},
            )
        else:
            receipt.state = "completed"
            receipt.completed_at = timezone.now()
            receipt.metadata = {"sender": sender_id, "waba": receipt.metadata["waba"]}
        receipt.save()
        return True
