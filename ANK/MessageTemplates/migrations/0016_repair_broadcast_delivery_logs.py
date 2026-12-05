from django.db import migrations
from django.utils import timezone


BATCH_SIZE = 500


def restore_accepted_broadcast_logs(apps, schema_editor):
    """Restore the tracking anchor for sends Meta already accepted.

    Delivery/read is intentionally not inferred.  A missing row starts at
    ``sent`` and can progress only when Meta sends a status callback.
    """

    BroadcastRecipient = apps.get_model("MessageTemplates", "BroadcastRecipient")
    WhatsAppMessageLog = apps.get_model("Events", "WhatsAppMessageLog")

    accepted = (
        BroadcastRecipient.objects.exclude(wamid="")
        .exclude(wamid__isnull=True)
        .select_related("campaign")
        .order_by("pk")
    )

    batch = []
    for recipient in accepted.iterator(chunk_size=BATCH_SIZE):
        batch.append(recipient)
        if len(batch) == BATCH_SIZE:
            _restore_batch(WhatsAppMessageLog, batch)
            batch = []
    if batch:
        _restore_batch(WhatsAppMessageLog, batch)


def _restore_batch(WhatsAppMessageLog, recipients):
    wamids = [recipient.wamid for recipient in recipients]
    existing = {
        log.wamid: log
        for log in WhatsAppMessageLog.objects.filter(wamid__in=wamids)
    }
    now = timezone.now()
    create = []
    update = []

    for recipient in recipients:
        campaign = recipient.campaign
        log = existing.get(recipient.wamid)
        if log is None:
            create.append(
                WhatsAppMessageLog(
                    wamid=recipient.wamid,
                    campaign_id=campaign.pk,
                    sender_phone_number_id=campaign.sender_phone_number_id,
                    recipient_id=recipient.phone,
                    guest_name=recipient.name or "",
                    template_name=campaign.template_name,
                    message_type="template",
                    direction="outbound",
                    status="sent",
                    sent_at=recipient.sent_at or recipient.attempted_at or recipient.created_at or now,
                )
            )
            continue

        changed = False
        if not log.campaign_id:
            log.campaign_id = campaign.pk
            changed = True
        if not log.sender_phone_number_id:
            log.sender_phone_number_id = campaign.sender_phone_number_id
            changed = True
        if changed:
            update.append(log)

    if create:
        WhatsAppMessageLog.objects.bulk_create(create, ignore_conflicts=True)
    if update:
        WhatsAppMessageLog.objects.bulk_update(
            update,
            ["campaign", "sender_phone_number_id"],
        )


class Migration(migrations.Migration):
    dependencies = [
        ("Events", "0043_repair_reverted_whatsapp_inbox_schema"),
        ("MessageTemplates", "0015_qr_tracking"),
    ]

    operations = [
        migrations.RunPython(
            restore_accepted_broadcast_logs,
            reverse_code=migrations.RunPython.noop,
        )
    ]
