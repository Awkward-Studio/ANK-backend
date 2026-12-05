import hashlib
import json
import logging
import os
import re
import uuid
from datetime import timedelta
from urllib.parse import urlparse

import requests
from asgiref.sync import sync_to_async
from django.db import transaction
from django.db.models import F, Max, OuterRef, Q, Subquery, Window
from django.db.models.functions import RowNumber
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils.http import content_disposition_header
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework import serializers
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from Departments.permissions import PermissionChecker
from Events.models import (
    EventRegistration, WhatsAppInboxContact, WhatsAppInboxRead, WhatsAppInboxSync,
    WhatsAppMessageLog, WhatsAppWebhookReceipt,
)
from Events.services.whatsapp_inbox import (
    BSUID, identity, inbox_logs, ingest_change, registration_phone, resolve_contact, service_window,
)
from MessageTemplates.models import WhatsAppPhoneNumber
from MessageTemplates.permissions import IsWhatsAppAdmin

logger = logging.getLogger(__name__)
GRAPH = "https://graph.facebook.com/v27.0"
LIVE_FIELDS = {"messages", "smb_message_echoes", "smb_app_state_sync"}


def get_sender(sender_id, **filters):
    return get_object_or_404(WhatsAppPhoneNumber, phone_number_id=sender_id, is_active=True, **filters)


def sender_token(sender):
    token = sender.get_access_token(allow_env_fallback=sender.phone_number_id == os.getenv("WABA_PHONE_NUMBER_ID"))
    if not token:
        error = APIException("Reconnect this WhatsApp number before sending or opening attachments.")
        error.status_code = 503
        raise error
    return token


@csrf_exempt
@require_POST
def inbox_webhook(request):
    from Events.views.webhooks import _get_header_token, _get_secret

    secret = _get_secret()
    if not secret or _get_header_token(request) != secret:
        return HttpResponse(status=403)
    try:
        data = json.loads(request.body)
        field = data["field"]
        value = data["value"]
        sender_id = str(value["metadata"]["phone_number_id"])
        waba_id = str(data["waba_id"])
    except (TypeError, KeyError, ValueError):
        return JsonResponse({"error": "Malformed WhatsApp change"}, status=400)
    sender = WhatsAppPhoneNumber.objects.filter(phone_number_id=sender_id, waba_id=waba_id, is_active=True).first()
    if not sender:
        logger.warning("Ignored inbox webhook for an unregistered WABA/sender pair (%s, %s)", waba_id, sender_id)
        return JsonResponse({"ok": True, "ignored": True})
    if field == "history":
        digest = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        WhatsAppWebhookReceipt.objects.get_or_create(
            event_key=f"inbox-history:{sender_id}:{digest}",
            defaults={"event_kind": "inbox_history", "state": "processing",
                      "metadata": {"sender": sender_id, "waba": waba_id, "value": value}},
        )
    elif field in LIVE_FIELDS:
        try:
            with transaction.atomic():
                ingest_change(sender, field, value)
        except Exception:
            logger.exception("Could not ingest %s for WhatsApp sender %s", field, sender_id)
            WhatsAppInboxSync.objects.update_or_create(
                sender_id=sender_id, defaults={"last_error": "A live webhook failed. Meta will retry."},
            )
            return JsonResponse({"error": "Could not save WhatsApp change"}, status=503)
    return JsonResponse({"ok": True})


class InboxView(APIView):
    permission_classes = [IsWhatsAppAdmin]


class InboxSyncRequestView(InboxView):
    def post(self, request, sender_id):
        sender = get_sender(sender_id)
        token = sender_token(sender)
        headers = {"Authorization": f"Bearer {token}"}
        try:
            check = requests.get(f"{GRAPH}/{sender_id}", params={"fields": "is_on_biz_app,platform_type"},
                                 headers=headers, timeout=8)
            check.raise_for_status()
            details = check.json()
            if details.get("is_on_biz_app") is not True or details.get("platform_type") != "CLOUD_API":
                return Response({"error": "Meta has not verified coexistence for this number."}, status=409)
        except (requests.RequestException, ValueError):
            return Response({"error": "Could not verify coexistence for this number."}, status=502)

        with transaction.atomic():
            sync, _ = WhatsAppInboxSync.objects.select_for_update().get_or_create(sender_id=sender_id)
            if sync.sync_requested_at or sync.history_state in {"importing", "imported", "declined"}:
                return Response({"error": "History sync has already been requested for this number."}, status=409)
            sync.sync_requested_at = timezone.now()
            sync.history_state = "importing"
            sync.save(update_fields=["sync_requested_at", "history_state"])

        updates = {}
        errors = []
        for sync_type, field in (("smb_app_state_sync", "contact_request_id"), ("history", "history_request_id")):
            try:
                result = requests.post(f"{GRAPH}/{sender_id}/smb_app_data", headers=headers, timeout=8,
                                       json={"messaging_product": "whatsapp", "sync_type": sync_type})
                result.raise_for_status()
                request_id = result.json().get("request_id")
                if not request_id:
                    raise ValueError("Missing request ID")
                updates[field] = str(request_id)[:128]
            except (requests.RequestException, ValueError):
                errors.append(sync_type)
        if updates:
            WhatsAppInboxSync.objects.filter(pk=sender_id).update(**updates)
        if errors:
            with transaction.atomic():
                sync = WhatsAppInboxSync.objects.select_for_update().get(pk=sender_id)
                if sync.history_state == "importing" and not sync.history_progress and "history" in errors:
                    sync.history_state = "failed"
                sync.last_error = "Meta did not confirm all sync requests. Check the primary phone and onboarding time."
                sync.save(update_fields=["history_state", "last_error"])
            return Response({"error": sync.last_error}, status=502)
        return Response({"ok": True}, status=202)


class WhatsAppSendAccessView(APIView):
    def get(self, request):
        if getattr(request.user, "role", None) not in {"admin", "super_admin", "department_head", "staff"}:
            return Response({"error": "Staff access required."}, status=403)
        sender_id = request.query_params.get("sender")
        if not sender_id:
            return Response({"error": "Choose a WhatsApp number."}, status=400)
        from Events.views.webhooks import _get_header_token, _get_secret

        secret = _get_secret()
        if not secret or _get_header_token(request) != secret:
            return Response({"error": "Server authentication required."}, status=403)
        if request.user.role in {"department_head", "staff"}:
            event_id = request.query_params.get("event")
            registration_id = request.query_params.get("registration")
            try:
                if registration_id:
                    event_id = EventRegistration.objects.filter(pk=uuid.UUID(registration_id)).values_list(
                        "event_id", flat=True,
                    ).first()
                elif event_id:
                    event_id = uuid.UUID(event_id)
            except ValueError:
                event_id = None
            if not event_id or not PermissionChecker.get_user_accessible_events(request.user).filter(pk=event_id).exists():
                return Response({"error": "Choose an event you have access to."}, status=403)
        sender = get_sender(sender_id)
        return Response({"ok": True, "access_token": sender_token(sender)}, headers={"Cache-Control": "no-store"})


def peer_context(sender_id, value):
    peer = identity(value)
    if not peer:
        raise ValidationError({"error": "Choose a valid WhatsApp contact."})
    contact = resolve_contact(sender_id, peer)
    peer = contact.user_id if contact else peer
    return peer, contact, inbox_logs(sender_id).filter(peer=peer)


def message_data(row):
    body = row.body or ""
    media_id, media_type = row.media_id, row.media_type
    legacy_media = re.search(r"\[MEDIA:(image|video|document|audio):([^\]]+)\]", body)
    if legacy_media:
        media_type = media_type or legacy_media[1]
        media_id = media_id or legacy_media[2]
        body = body.replace(legacy_media[0], "").strip()
    status = row.status
    if status == "sending" and row.sent_at < timezone.now() - timedelta(minutes=1):
        status = "unknown"
    return {
        "id": row.pk, "direction": row.direction,
        "message_type": "template" if row.template_name else row.message_type,
        "content": body or ("Message deleted" if row.message_type == "revoked" else ""),
        "timestamp": row.provider_at or row.sent_at, "status": status,
        "wa_message_id": row.wamid, "template_name": row.template_name,
        "media_id": media_id, "media_type": media_type, "media_filename": row.media_filename,
        "media_url": f"/api/whatsapp-media-proxy?messageId={row.pk}" if media_id else None,
        "source": row.source or ("guest" if row.direction == "inbound" else "ank"),
        "error_message": row.error_message, "error_code": row.error_code,
        "event_id": row.event_id, "campaign_id": row.campaign_id,
        "campaign_name": row.campaign.name if row.campaign_id else None,
        "reply_to_wamid": row.reply_to_wamid, "edited": bool(row.change_at and row.message_type != "revoked"),
    }


class InboxThreadsView(InboxView):
    def get(self, request, sender_id):
        get_sender(sender_id)
        logs = inbox_logs(sender_id)
        event = request.query_params.get("event")
        campaign = request.query_params.get("campaign")
        search = request.query_params.get("search", "").strip()[:150]
        threads = logs
        if event:
            threads = threads.filter(peer__in=logs.filter(event_id=event).values("peer"))
        if campaign:
            try:
                campaign = uuid.UUID(campaign)
            except ValueError:
                raise ValidationError({"error": "Choose a valid campaign."})
            threads = threads.filter(peer__in=logs.filter(campaign_id=campaign).values("peer"))
        if search:
            matching_contacts = WhatsAppInboxContact.objects.filter(sender_id=sender_id).filter(
                Q(name__icontains=search) | Q(phone__icontains=identity(search) or search)
            )
            match = logs.filter(
                Q(guest_name__icontains=search) | Q(recipient_id__icontains=identity(search) or search)
            ).values("peer")
            threads = threads.filter(Q(peer__in=match) | Q(peer__in=matching_contacts.values("user_id")))
        read = WhatsAppInboxRead.objects.filter(user=request.user, sender_id=sender_id, peer=OuterRef("peer"))
        is_inbound = Q(direction="inbound") & ~Q(source="history")
        is_answered = Q(direction="outbound", status__in=["sent", "delivered", "read"])
        unread_messages = Q(read_through__isnull=True) | Q(message_at__gt=F("read_through"))
        threads = threads.alias(read_through=Subquery(read.values("through")[:1])).values("peer").annotate(
            latest=Max("message_at"),
            inbound=Max("message_at", filter=is_inbound),
            answered=Max("message_at", filter=is_answered),
            unread_at=Max("message_at", filter=is_inbound & unread_messages),
        ).order_by("-latest", "peer")
        filter_by = request.query_params.get("filter")
        if filter_by == "unread":
            threads = threads.filter(unread_at__isnull=False)
        elif filter_by == "needs_reply":
            threads = threads.filter(Q(inbound__isnull=False) & (Q(answered__isnull=True) | Q(inbound__gt=F("answered"))))
        paginator = PageNumberPagination()
        paginator.page_size = 30
        page = paginator.paginate_queryset(threads, request)
        peers = [row["peer"] for row in page]
        contacts = {contact.user_id: contact for contact in WhatsAppInboxContact.objects.filter(
            sender_id=sender_id, user_id__in=peers,
        )}
        page_logs = logs.filter(peer__in=peers)
        newest_first = Window(expression=RowNumber(), partition_by=[F("peer")],
                              order_by=[F("message_at").desc(), F("id").desc()])
        latest = dict(page_logs.annotate(rank=newest_first).filter(rank=1).values_list("peer", "preview"))
        guest_names = dict(page_logs.exclude(guest_name__isnull=True).exclude(guest_name="").annotate(
            rank=newest_first,
        ).filter(rank=1).values_list("peer", "guest_name"))
        results = []
        for row in page:
            peer = row["peer"]
            contact = contacts.get(peer)
            phone = contact.phone if contact else ("" if BSUID.fullmatch(peer) else peer)
            results.append({
                "id": peer, "name": (contact.name if contact else "") or guest_names.get(peer) or phone or peer,
                "phone": phone, "message": latest.get(peer, ""), "timestamp": row["latest"],
                "unread": bool(row["unread_at"]),
                "needs_reply": bool(row["inbound"] and (not row["answered"] or row["inbound"] > row["answered"])),
            })
        response = paginator.get_paginated_response(results)
        response.data["sync"] = WhatsAppInboxSync.objects.filter(sender_id=sender_id).values(
            "last_echo_at", "last_inbound_at", "last_contacts_at", "history_state", "history_progress", "last_error",
        ).first()
        return response


class InboxThreadView(InboxView):
    def get(self, request, sender_id, peer):
        get_sender(sender_id)
        peer, contact, logs = peer_context(sender_id, peer)
        cursor = request.query_params.get("before")
        chronological = logs.select_related("campaign").order_by("-message_at", "-id")
        if cursor:
            try:
                moment, key = cursor.split("|")
                moment = parse_datetime(moment)
                key = uuid.UUID(key)
                if moment is None or timezone.is_naive(moment):
                    raise ValueError
            except (ValueError, TypeError):
                raise ValidationError({"error": "Invalid message cursor."})
            chronological = chronological.filter(Q(message_at__lt=moment) | Q(message_at=moment, id__lt=key))
        rows = list(chronological[:41])
        next_page = None
        if len(rows) > 40:
            rows = rows[:40]
            next_page = f"{rows[-1].message_at.isoformat()}|{rows[-1].pk}"
        status = service_window(logs)
        return Response({
            "peer": peer,
            "name": (contact.name if contact else "") or logs.exclude(guest_name__isnull=True).exclude(guest_name="").order_by("-message_at").values_list("guest_name", flat=True).first() or "",
            "phone": contact.phone if contact else ("" if BSUID.fullmatch(peer) else peer),
            "messages": [message_data(row) for row in reversed(rows)], "next": next_page,
            "service_window": status,
        })

    def patch(self, request, sender_id, peer):
        get_sender(sender_id)
        peer, _, logs = peer_context(sender_id, peer)
        seen = serializers.DateTimeField().run_validation(request.data.get("through"))
        latest = logs.filter(direction="inbound", message_at__lte=seen).aggregate(latest=Max("message_at"))["latest"]
        if latest:
            with transaction.atomic():
                read, _ = WhatsAppInboxRead.objects.select_for_update().get_or_create(
                    user=request.user, sender_id=sender_id, peer=peer, defaults={"through": latest}
                )
                if read.through < latest:
                    read.through = latest
                    read.save(update_fields=["through"])
        return Response({"ok": True})


class InboxRegistrationView(InboxView):
    def get(self, request, sender_id, event_id, registration_id):
        get_sender(sender_id)
        registration = get_object_or_404(
            EventRegistration.objects.select_related("guest"), pk=registration_id, event_id=event_id,
        )
        phone = registration_phone(registration.guest)
        if not phone:
            raise ValidationError({"error": "This guest has no valid WhatsApp number."})
        return Response({"peer": phone, "name": registration.guest.name})


class SendInput(serializers.Serializer):
    request_id = serializers.UUIDField()
    text = serializers.CharField(max_length=4096, allow_blank=True, default="")
    media_id = serializers.RegexField(r"^[0-9]{1,40}$", required=False)
    media_type = serializers.ChoiceField(choices=["image", "video", "document", "audio"], required=False)
    filename = serializers.CharField(max_length=255, allow_blank=True, default="")
    template_name = serializers.RegexField(r"^[a-z0-9_]{1,255}$", required=False)
    language = serializers.RegexField(r"^[a-z]{2,3}(?:_[A-Z]{2})?$", required=False)
    parameters = serializers.ListField(child=serializers.CharField(max_length=1024), max_length=30, default=list)
    event_id = serializers.UUIDField(required=False)
    registration_id = serializers.UUIDField(required=False)


def get_template(sender, token, name, language, parameters):
    response = requests.get(
        f"{GRAPH}/{sender.waba_id}/message_templates",
        params={"name": name, "fields": "name,language,status,components", "limit": 100},
        headers={"Authorization": f"Bearer {token}"}, timeout=10,
    )
    response.raise_for_status()
    template = next((item for item in response.json().get("data", [])
                     if item.get("name") == name and item.get("language") == language
                     and item.get("status") == "APPROVED"), None)
    if not template:
        raise ValidationError({"error": "This template is no longer approved for the selected number."})
    rendered = ""
    components = []
    for component in template.get("components", []):
        kind = component.get("type")
        text = component.get("text", "")
        keys = list(dict.fromkeys(re.findall(r"\{\{\s*(\w+)\s*\}\}", text)))
        if kind == "BODY":
            if len(keys) != len(parameters):
                raise ValidationError({"error": "Fill every required template variable."})
            pairs = dict(zip(keys, parameters))
            if pairs:
                components.append({
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": value, **({"parameter_name": key} if not key.isdigit() else {})}
                        for key, value in pairs.items()
                    ],
                })
            rendered = re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda match: pairs[match[1]], text)
        elif (kind == "HEADER" and (component.get("format") != "TEXT" or keys)) or (
            kind == "BUTTONS" and any(
                button.get("type") not in {"QUICK_REPLY", "URL", "PHONE_NUMBER"} or "{{" in button.get("url", "")
                for button in component.get("buttons", [])
            )
        ) or kind not in {"HEADER", "BUTTONS", "FOOTER"}:
            raise ValidationError({"error": "This template needs a header attachment or button parameters. Use Broadcast."})
    template_data = {"name": name, "language": {"code": language}}
    if components:
        template_data["components"] = components
    return {"type": "template", "template": template_data}, rendered


class InboxSendView(InboxView):
    def post(self, request, sender_id, peer):
        sender = get_sender(sender_id)
        peer, contact, logs = peer_context(sender_id, peer)
        serializer = SendInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        message_id = data["request_id"]
        existing = WhatsAppMessageLog.objects.filter(pk=message_id).first()
        if existing:
            if existing.sender_phone_number_id != sender_id or not logs.filter(pk=existing.pk).exists():
                return Response({"error": "This request belongs to a different conversation."}, status=409)
            return Response(message_data(existing))

        text = data["text"]
        media_id = data.get("media_id")
        media_type = data.get("media_type")
        template_name = data.get("template_name")
        registration = None
        if data.get("registration_id"):
            registration = get_object_or_404(EventRegistration.objects.select_related("guest"),
                                             pk=data["registration_id"], event_id=data.get("event_id"))
            guest_phone = registration_phone(registration.guest)
            if not guest_phone or guest_phone != (contact.phone if contact else peer):
                raise ValidationError({"error": "The registration belongs to a different WhatsApp contact."})
        if bool(media_id) != bool(media_type):
            raise ValidationError({"error": "Choose a valid attachment."})
        if template_name and (media_id or text or not data.get("language")):
            raise ValidationError({"error": "Send the template by itself and choose its language."})
        if not (text or media_id or template_name):
            raise ValidationError({"error": "Write a message or attach a file."})
        if not template_name and not service_window(logs)["in_window"]:
            return Response({"error": "The reply window is closed. Send an approved template."}, status=409)

        token = sender_token(sender)
        if template_name:
            try:
                payload, text = get_template(sender, token, template_name, data["language"], data["parameters"])
            except (requests.RequestException, ValueError):
                return Response({"error": "Could not confirm the template with Meta. Try again."}, status=502)
        elif media_id:
            media = {"id": media_id}
            if text and media_type != "audio":
                media["caption"] = text
            if text and media_type == "audio":
                raise ValidationError({"error": "Send the text separately from the audio attachment."})
            if data["filename"] and media_type == "document":
                media["filename"] = data["filename"]
            payload = {"type": media_type, media_type: media}
        else:
            payload = {"type": "text", "text": {"body": text}}
        row, created = WhatsAppMessageLog.objects.get_or_create(pk=message_id, defaults={
            "wamid": f"ank-inbox:{message_id}", "sender_phone_number_id": sender_id, "recipient_id": peer,
            "status": "sending", "source": "ank", "message_type": payload["type"], "body": text,
            "media_id": media_id, "media_type": media_type, "media_filename": data["filename"],
            "template_name": template_name,
            "event_id": str(registration.event_id) if registration else None,
            "event_registration_id": str(registration.pk) if registration else None,
            "guest_name": registration.guest.name if registration else None,
        })
        if not created:
            if row.sender_phone_number_id != sender_id or row.recipient_id != peer:
                return Response({"error": "This request belongs to a different conversation."}, status=409)
            return Response(message_data(row))

        payload.update(messaging_product="whatsapp", recipient_type="individual",
                       biz_opaque_callback_data=f"ank-inbox:{row.pk}")
        if BSUID.fullmatch(peer):
            payload["recipient"] = peer
        else:
            payload["to"] = peer
        try:
            upstream = requests.post(
                f"{GRAPH}/{sender_id}/messages", json=payload,
                headers={"Authorization": f"Bearer {token}"}, timeout=15,
            )
            result = upstream.json()
            if not isinstance(result, dict):
                raise ValueError("Meta returned an invalid response")
            messages = result.get("messages") or []
            wamid = messages[0].get("id") if isinstance(messages, list) and messages and isinstance(messages[0], dict) else None
            if upstream.ok and wamid:
                bind_sent_message(sender_id, row.pk, wamid)
            elif 400 <= upstream.status_code < 500:
                error = result.get("error") or {}
                WhatsAppMessageLog.objects.filter(pk=row.pk, status="sending").update(
                    status="failed", failed_at=timezone.now(), error_code=str(error.get("code") or "")[:50],
                    error_message=error.get("message") or "Meta rejected the message.",
                )
            else:
                mark_unknown(row.pk)
        except (requests.RequestException, ValueError):
            mark_unknown(row.pk)
        row.refresh_from_db()
        return Response(message_data(row), status=201)


def mark_unknown(row_id):
    WhatsAppMessageLog.objects.filter(pk=row_id, status="sending").update(
        status="unknown", error_message="Delivery could not be confirmed. Check the thread before sending again.",
    )


@transaction.atomic
def bind_sent_message(sender_id, row_id, wamid):
    if not isinstance(wamid, str) or not wamid or len(wamid) > 255:
        return
    row = WhatsAppMessageLog.objects.select_for_update().filter(
        pk=row_id, sender_phone_number_id=sender_id, direction="outbound", source="ank",
    ).first()
    if not row or row.wamid == wamid or row.wamid != f"ank-inbox:{row_id}":
        return
    placeholder = WhatsAppMessageLog.objects.select_for_update().filter(wamid=wamid).first()
    if placeholder and (placeholder.sender_phone_number_id not in {None, "", sender_id} or placeholder.source):
        return
    row.wamid = wamid
    row.status = placeholder.status if placeholder else "sent"
    row.error_code = placeholder.error_code if placeholder else None
    row.error_message = placeholder.error_message if placeholder else None
    if placeholder:
        row.delivered_at, row.read_at, row.failed_at = placeholder.delivered_at, placeholder.read_at, placeholder.failed_at
        placeholder.delete()
    row.save(update_fields=["wamid", "status", "error_code", "error_message", "delivered_at", "read_at", "failed_at"])


class InboxMediaView(InboxView):
    def get(self, request, message_id):
        row = get_object_or_404(WhatsAppMessageLog, pk=message_id)
        sender = get_sender(row.sender_phone_number_id)
        media_id = message_data(row)["media_id"]
        if not media_id or not re.fullmatch(r"[0-9]{1,40}", media_id):
            return Response({"error": "This attachment is unavailable."}, status=404)
        headers = {"Authorization": f"Bearer {sender_token(sender)}"}
        try:
            info = requests.get(f"{GRAPH}/{media_id}", params={"phone_number_id": sender.phone_number_id},
                                headers=headers, timeout=10, allow_redirects=False)
            info.raise_for_status()
            url = info.json().get("url", "")
            parsed = urlparse(url)
            hosts = ("fbsbx.com", "fbcdn.net", "facebook.com", "whatsapp.net")
            if parsed.scheme != "https" or not parsed.hostname or not any(
                parsed.hostname == domain or parsed.hostname.endswith(f".{domain}") for domain in hosts
            ):
                return Response({"error": "Meta did not provide an attachment URL."}, status=502)
            if request.headers.get("Range"):
                headers["Range"] = request.headers["Range"]
            upstream = requests.get(url, headers=headers, timeout=20, stream=True, allow_redirects=False)
            if upstream.status_code not in {200, 206}:
                upstream.close()
                return Response({"error": "This attachment is unavailable from Meta."}, status=404)
        except (requests.RequestException, ValueError):
            return Response({"error": "Could not load the attachment."}, status=502)
        content_type = upstream.headers.get("Content-Type", "application/octet-stream")
        if not re.match(r"^(image/(jpeg|png|webp)|video/|audio/|application/pdf)", content_type):
            content_type = "application/octet-stream"
        iterator = upstream.iter_content(chunk_size=64 * 1024)
        next_chunk = sync_to_async(lambda: next(iterator, None), thread_sensitive=False)

        async def stream():
            try:
                while True:
                    chunk = await next_chunk()
                    if chunk is None:
                        break
                    yield chunk
            finally:
                await sync_to_async(upstream.close, thread_sensitive=False)()

        response = StreamingHttpResponse(stream(), content_type=content_type, status=upstream.status_code)
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        if row.media_type == "document" or content_type == "application/octet-stream":
            response["Content-Disposition"] = content_disposition_header(True, row.media_filename or "attachment")
        for header in ("Content-Range", "Content-Length", "Accept-Ranges"):
            if header in upstream.headers:
                response[header] = upstream.headers[header]
        return response
