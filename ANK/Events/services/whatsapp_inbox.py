import re
from datetime import datetime, timedelta, timezone

from django.db import transaction
from django.db.models import F, OuterRef, Subquery, TextField
from django.db.models.functions import Coalesce, NullIf
from django.db.models import Value
from django.utils import timezone as clock

from Events.models import WhatsAppInboxContact, WhatsAppInboxSync, WhatsAppMessageLog, WhatsAppWebhookReceipt

MEDIA_TYPES = {"image", "video", "audio", "document", "sticker"}
BSUID = re.compile(r"[A-Z]{2}\.(?:ENT\.)?[a-zA-Z0-9]{1,128}\Z")
PHONE = re.compile(r"\+?[0-9 ()\-]+\Z")


def identity(value):
    value = str(value or "").strip()
    if BSUID.fullmatch(value):
        return value
    if PHONE.fullmatch(value):
        digits = re.sub(r"[^0-9]", "", value)
        if 7 <= len(digits) <= 15:
            return digits
    return ""


def registration_phone(guest):
    raw = getattr(guest, "phone", "") or ""
    phone = identity(raw)
    if phone.isdigit() and len(phone) == 10 and not raw.strip().startswith("+"):
        return f"91{phone}"
    return phone


def inbox_logs(sender_id):
    contacts = WhatsAppInboxContact.objects.filter(sender_id=sender_id, phone=OuterRef("recipient_id"))
    return WhatsAppMessageLog.objects.filter(sender_phone_number_id=sender_id).exclude(
        recipient_id=""
    ).annotate(
        peer=Coalesce(Subquery(contacts.values("user_id")[:1]), F("recipient_id")),
        message_at=Coalesce("provider_at", "sent_at"),
        preview=Coalesce(NullIf("body", Value("")), "template_name", Value("Attachment"), output_field=TextField()),
    )


def resolve_contact(sender_id, peer):
    lookup = {"user_id" if BSUID.fullmatch(peer) else "phone": peer}
    return WhatsAppInboxContact.objects.filter(sender_id=sender_id, **lookup).first()


def service_window(queryset):
    now = clock.now()
    last = (
        queryset.filter(direction="inbound", message_at__lte=now)
        .exclude(source="history")
        .order_by("-message_at")
        .values_list("message_at", flat=True)
        .first()
    )
    seconds = max(0, int((last + timedelta(hours=24) - now).total_seconds())) if last else 0
    return {"in_window": seconds > 0, "last_inbound": last, "remaining_seconds": seconds}


def upsert_contact(sender, user_id, phone, name):
    if not BSUID.fullmatch(user_id):
        user_id = phone
    if not user_id:
        return
    contact = WhatsAppInboxContact.objects.filter(sender_id=sender, user_id=user_id).first()
    if phone and (not contact or contact.phone != phone):
        earlier = WhatsAppInboxContact.objects.filter(sender_id=sender, phone=phone).first()
        if earlier:
            if earlier.user_id == phone and not contact:
                earlier.user_id = user_id
                earlier.name = name[:255] or earlier.name
                earlier.save(update_fields=["user_id", "name"])
                return
            phone = ""
    if contact:
        if phone:
            contact.phone = phone
        if name:
            contact.name = name[:255]
        contact.save(update_fields=["phone", "name"])
    else:
        WhatsAppInboxContact.objects.create(sender_id=sender, user_id=user_id, phone=phone, name=name[:255])


def message_time(payload):
    try:
        return datetime.fromtimestamp(int(payload.get("timestamp")), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def describe(message):
    kind = message.get("type") or "unsupported"
    data = message.get(kind)
    if not isinstance(data, dict):
        data = {}
    body = {
        "text": lambda: data.get("body"),
        "button": lambda: data.get("text"),
        "interactive": lambda: next(
            (reply.get("title") for reply in (data.get("button_reply"), data.get("list_reply"))
             if isinstance(reply, dict) and reply.get("title")), None
        ),
        "location": lambda: data.get("name") or "Shared location",
        "reaction": lambda: data.get("emoji") or "Removed reaction",
        "media_placeholder": lambda: "Historical attachment unavailable",
    }.get(kind, lambda: data.get("caption"))()
    return kind, data, body or ""


def store_message(sender, message, peer, source, direction, name=""):
    wamid = str(message.get("id") or "")
    if not wamid or len(wamid) > 255:
        return
    when = message_time(message)
    kind, data, body = describe(message)
    if kind in {"edit", "revoke"}:
        target = data.get("original_message_id")
        if target and when:
            receipt, _ = WhatsAppWebhookReceipt.objects.get_or_create(
                event_key=f"inbox-change:{sender}:{wamid}",
                defaults={"event_kind": "inbox_change", "event_name": kind, "wamid": str(target)[:255],
                          "metadata": {"sender": sender, "data": data, "at": when.timestamp()}},
            )
            apply_pending_change(receipt)
        return
    if not peer:
        return
    status = "received" if direction == "inbound" else "sent"
    history_status = (message.get("history_context") or {}).get("status")
    if direction == "outbound":
        status = {"DELIVERED": "delivered", "PLAYED": "read", "READ": "read",
                  "ERROR": "failed", "PENDING": "pending"}.get(history_status, status)
    media_id = str(data.get("id") or "")[:255] if kind in MEDIA_TYPES else ""
    reply_id = str((message.get("context") or {}).get("id") or "")[:255]
    defaults = {
        "sender_phone_number_id": sender, "recipient_id": peer, "source": source,
        "direction": direction, "status": status, "provider_at": when,
        "sent_at": when or clock.now(), "body": body, "message_type": kind[:20],
        "media_id": media_id or None, "media_type": kind if kind in MEDIA_TYPES else None,
        "media_filename": str(data.get("filename") or "")[:255],
        "reply_to_wamid": reply_id, "guest_name": name[:255] or None,
    }
    row, created = WhatsAppMessageLog.objects.select_for_update().get_or_create(wamid=wamid, defaults=defaults)
    if row.sender_phone_number_id not in {None, "", sender}:
        return
    if not created:
        updates = {}
        if not row.source or (row.source == "history" and source != "history"):
            preserved = {"sent_at", "status", "guest_name", "body", "media_id", "media_type"}
            if direction == "inbound":
                preserved.discard("status")
            updates = {key: value for key, value in defaults.items() if key not in preserved and value is not None}
            if row.change_at:
                updates.pop("message_type", None)
            if body and not row.change_at and (direction == "inbound" or not row.body):
                updates["body"] = body
        if media_id and row.message_type != "revoked" and not row.media_id:
            updates.update(media_id=media_id, media_type=kind, media_filename=defaults["media_filename"])
            if row.message_type == "media_placeholder":
                updates.update(message_type=kind, body=body)
        if updates:
            WhatsAppMessageLog.objects.filter(pk=row.pk).update(**updates)
    if reply_id:
        original = WhatsAppMessageLog.objects.filter(wamid=reply_id, sender_phone_number_id=sender).first()
        if original and (original.recipient_id == peer or inbox_logs(sender).filter(pk=original.pk, peer=peer).exists()):
            WhatsAppMessageLog.objects.filter(pk=row.pk, event_id__isnull=True).update(
                event_id=original.event_id, event_registration_id=original.event_registration_id,
                campaign_id=original.campaign_id, guest_id=original.guest_id,
            )

    pending = WhatsAppWebhookReceipt.objects.filter(
        wamid=wamid, event_kind="inbox_change", state="processing", metadata__sender=sender,
    ).order_by("first_seen_at")
    for receipt in pending:
        apply_pending_change(receipt)


def apply_pending_change(receipt):
    if receipt.state == "completed":
        return
    sender = receipt.metadata["sender"]
    if not WhatsAppMessageLog.objects.filter(wamid=receipt.wamid, sender_phone_number_id=sender).exists():
        return
    apply_message_change(sender, receipt.event_name, receipt.metadata["data"],
                         datetime.fromtimestamp(receipt.metadata["at"], tz=timezone.utc))
    receipt.state = "completed"
    receipt.completed_at = clock.now()
    receipt.metadata = {"sender": sender}
    receipt.save(update_fields=["state", "completed_at", "metadata"])


def apply_message_change(sender, kind, data, when):
    target = data.get("original_message_id") or data.get("id")
    if not target or not when:
        return
    messages = WhatsAppMessageLog.objects.filter(wamid=target, sender_phone_number_id=sender)
    messages = messages.exclude(change_at__gte=when)
    if kind == "revoke":
        messages.update(body="", message_type="revoked", media_id=None, media_type=None,
                        media_url=None, media_filename="", change_at=when)
    else:
        edited = data.get("message") or {}
        _, _, body = describe(edited)
        messages.exclude(message_type="revoked").update(body=body, change_at=when)


def ingest_change(sender, field, value):
    sender_id = sender.phone_number_id
    sync, _ = WhatsAppInboxSync.objects.select_for_update().get_or_create(sender_id=sender_id)
    if field in {"messages", "smb_message_echoes"}:
        outbound = field == "smb_message_echoes"
        contacts = value.get("contacts") or []
        phone_key = "to" if outbound else "from"
        messages = value.get("message_echoes" if outbound else "messages") or []
        for message in messages:
            phone = identity(message.get(phone_key))
            user_id = identity(message.get(f"{phone_key}_user_id"))
            contact = next((item for item in contacts if (user_id and item.get("user_id") == user_id)
                            or (phone and identity(item.get("wa_id")) == phone)), {})
            user_id = identity(user_id or contact.get("user_id"))
            profile = contact.get("profile") or {}
            name = str(profile.get("name") or profile.get("username") or "")
            upsert_contact(sender_id, user_id, phone, name)
            store_message(sender_id, message, user_id or phone, "business_app" if outbound else "guest",
                          "outbound" if outbound else "inbound", name)
        if messages:
            setattr(sync, "last_echo_at" if outbound else "last_inbound_at", clock.now())
            if sync.last_error.startswith("A live webhook failed."):
                sync.last_error = ""
    elif field == "smb_app_state_sync":
        if value.get("errors"):
            sync.last_error = "Meta reported a contact sync error."
        for entry in value.get("state_sync") or []:
            contact = entry.get("contact") or {}
            user_id = identity(contact.get("user_id"))
            phone = identity(contact.get("phone_number"))
            name = str(contact.get("full_name") or contact.get("first_name") or "")
            if entry.get("action") == "remove":
                if user_id or phone:
                    lookup = {"user_id": user_id} if user_id else {"phone": phone}
                    WhatsAppInboxContact.objects.filter(sender_id=sender_id, **lookup).update(name="")
            else:
                upsert_contact(sender_id, user_id or phone, phone, name)
        sync.last_contacts_at = clock.now()
    elif field == "history":
        ingest_history(sender, value, sync)
    sync.save()


def ingest_history(sender, value, sync):
    sender_id = sender.phone_number_id
    business_phone = identity(sender.display_phone_number)
    parts = value.get("history") or []
    errors = list(value.get("errors") or [])
    for part in parts:
        errors.extend(part.get("errors") or [])
    for error in errors:
        sync.history_state = "declined" if str(error.get("code")) == "2593109" else "failed"
        sync.last_error = "" if sync.history_state == "declined" else "Meta reported a history sync error."
    for part in parts:
        progress = (part.get("metadata") or {}).get("progress")
        if isinstance(progress, int) and 0 <= progress <= 100:
            sync.history_progress = max(progress, sync.history_progress)
            sync.history_state = "imported" if sync.history_progress == 100 else "importing"
            sync.last_error = ""
        for thread in part.get("threads") or []:
            context = thread.get("context") or {}
            phone = identity(context.get("wa_id") or thread.get("id"))
            user_id = identity(context.get("user_id"))
            name = str(context.get("username") or "")
            upsert_contact(sender_id, user_id, phone, name)
            for item in thread.get("messages") or []:
                outbound = bool(business_phone and identity(item.get("from")) == business_phone)
                store_message(sender_id, item, user_id or phone, "history", "outbound" if outbound else "inbound", name)
    for item in value.get("messages") or []:
        existing = WhatsAppMessageLog.objects.filter(
            wamid=item.get("id"), sender_phone_number_id=sender_id
        ).first()
        if existing:
            store_message(sender_id, item, existing.recipient_id, "history", existing.direction)
        else:
            store_message(sender_id, item, identity(item.get("to") or item.get("from_user_id") or item.get("from")),
                          "history", "outbound" if item.get("to") else "inbound")
