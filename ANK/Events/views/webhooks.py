import json
import logging
import os
import uuid
from datetime import timedelta
from datetime import datetime, timezone as tz

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.utils import timezone as dj_tz
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.pagination import PageNumberPagination
from django.utils.dateparse import parse_datetime
from django.shortcuts import get_object_or_404

from Events.models.event_registration_model import EventRegistration
from Events.models.wa_send_map import WaSendMap
from Events.models.whatsapp_message_log import WhatsAppMessageLog
from Events.models.whatsapp_webhook_receipt import WhatsAppWebhookReceipt
from Events.serializers.whatsapp_message_log_serializer import WhatsAppMessageLogSerializer
from MessageTemplates.models import FlowSession, FlowBlueprint
from MessageTemplates.services.flow_runner import FlowRunner

log = logging.getLogger("whatsapp_webhooks")

def _norm_digits(s):
    if not s: return ""
    return "".join(c for c in str(s) if c.isdigit())

def _ensure_aware(dt):
    if dt and dt.tzinfo is None:
        return dt.replace(tzinfo=tz.utc)
    return dt


def _meta_error_summary(errors):
    """Return a stable code, readable explanation, and complete Meta payload."""
    error_list = errors if isinstance(errors, list) else ([errors] if isinstance(errors, dict) else [])
    first = error_list[0] if error_list else {}
    error_data = first.get("error_data") if isinstance(first.get("error_data"), dict) else {}
    parts = []
    for value in (first.get("title"), first.get("message"), error_data.get("details")):
        text = str(value or "").strip()
        if text and text not in parts:
            parts.append(text)
    return (
        str(first.get("code") or ""),
        " — ".join(parts) or "Meta reported that the message failed without an explanation.",
        {"errors": error_list},
    )

def _get_header_token(request):
    return request.headers.get("X-Webhook-Token")

def _get_secret():
    return os.getenv("DJANGO_RSVP_SECRET")


@csrf_exempt
@require_http_methods(["POST"])
def webhook_event_receipt(request):
    """Claim or finalize a Meta webhook event using the database as the lock."""
    token = _get_header_token(request)
    secret = _get_secret()
    if not secret or token != secret:
        return HttpResponseForbidden("invalid token")

    try:
        body = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("invalid json")

    action = str(body.get("action") or "claim").strip().lower()
    event_key = str(body.get("event_key") or "").strip()
    if not event_key or len(event_key) > 512:
        return JsonResponse({"ok": False, "error": "invalid event_key"}, status=400)

    if action == "claim":
        now = dj_tz.now()
        lease_expires_at = now + timedelta(minutes=2)
        with transaction.atomic():
            receipt, created = WhatsAppWebhookReceipt.objects.select_for_update().get_or_create(
                event_key=event_key,
                defaults={
                    "wamid": str(body.get("wamid") or "")[:255],
                    "event_kind": str(body.get("event_kind") or "")[:32],
                    "event_name": str(body.get("event_name") or "")[:64],
                    "source_app": str(body.get("source_app") or "")[:64],
                    "metadata": body.get("metadata") if isinstance(body.get("metadata"), dict) else {},
                    "state": "processing",
                    "claim_token": uuid.uuid4(),
                    "lease_expires_at": lease_expires_at,
                    "attempts": 1,
                },
            )

            if not created:
                if receipt.state == "completed":
                    return JsonResponse({"ok": True, "claimed": False, "state": "completed"})
                if (
                    receipt.state == "processing"
                    and receipt.lease_expires_at
                    and receipt.lease_expires_at > now
                ):
                    return JsonResponse({"ok": True, "claimed": False, "state": "processing", "retry": True})

                receipt.state = "processing"
                receipt.claim_token = uuid.uuid4()
                receipt.lease_expires_at = lease_expires_at
                receipt.attempts += 1
                receipt.source_app = str(body.get("source_app") or receipt.source_app)[:64]
                receipt.metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else receipt.metadata
                receipt.completed_at = None
                receipt.save()

            return JsonResponse({
                "ok": True,
                "claimed": True,
                "state": "processing",
                "claim_token": str(receipt.claim_token),
                "attempts": receipt.attempts,
            })

    if action not in {"complete", "fail"}:
        return JsonResponse({"ok": False, "error": "invalid action"}, status=400)

    claim_token = str(body.get("claim_token") or "").strip()
    if not claim_token:
        return JsonResponse({"ok": False, "error": "missing claim_token"}, status=400)

    with transaction.atomic():
        receipt = WhatsAppWebhookReceipt.objects.select_for_update().filter(event_key=event_key).first()
        if not receipt:
            return JsonResponse({"ok": False, "error": "receipt not found"}, status=404)
        if str(receipt.claim_token or "") != claim_token:
            return JsonResponse({"ok": False, "error": "claim token mismatch"}, status=409)

        if action == "complete":
            receipt.state = "completed"
            receipt.completed_at = dj_tz.now()
        else:
            receipt.state = "failed"
            receipt.completed_at = None
        receipt.lease_expires_at = None
        receipt.save(update_fields=["state", "completed_at", "lease_expires_at", "last_seen_at"])

    return JsonResponse({"ok": True, "state": receipt.state})

@csrf_exempt
@require_http_methods(["POST"])
def whatsapp_rsvp(request):
    """
    Unified Inbound Webhook for WhatsApp.
    """
    token = _get_header_token(request)
    secret = _get_secret()
    if not secret or token != secret:
        return HttpResponseForbidden("invalid token")

    try:
        body = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("invalid json")

    raw_status = (body.get("rsvp_status") or body.get("body") or "").strip()
    wa_id_raw = body.get("wa_id", "")
    wa_digits = _norm_digits(wa_id_raw)
    
    # [FIX] Support both field names for sender number ID (Next.js vs Internal)
    to_phone_number_id = body.get("to_phone_number_id") or body.get("sender_phone_number_id")
    
    # [FIX] Support explicit WhatsApp Message ID (wamid) from Next.js proxy
    wamid = body.get("wamid") or body.get("wa_message_id")
    
    media_id = body.get("media_id")
    media_type = body.get("media_type")

    log.info(f"[WEBHOOK-IN] From: {wa_id_raw} | Text: '{raw_status}' | ToNumberID: {to_phone_number_id} | WAMID: {wamid}")

    # 1. Resolve Registration Context
    er = None
    reg_id = body.get("event_registration_id")
    if reg_id:
        er = EventRegistration.objects.filter(pk=reg_id).first()
        if er: log.info(f"[WEBHOOK-RESOLVE] Found via direct registration_id: {er.id}")
    
    # 2. Match by Template Context (Strongest Match)
    # When a guest replies to a template, Next.js sends the original template's wamid as template_wamid
    template_wamid = body.get("template_wamid")
    if not er and template_wamid:
        latest_map = WaSendMap.objects.filter(
            template_wamid=template_wamid, 
            expires_at__gt=dj_tz.now()
        ).order_by("-created_at").first()
        if latest_map:
            er = latest_map.event_registration
            log.info(f"[WEBHOOK-RESOLVE] Found via template_wamid context '{template_wamid}': {er.id if er else 'Map found but no er'}")

    # 3. Match by Phone Number (Last 10 digits suffix)
    search_suffix = wa_digits[-10:] if len(wa_digits) >= 10 else wa_digits
    if not er and search_suffix:
        map_qs = WaSendMap.objects.filter(
            wa_id__endswith=search_suffix,
            expires_at__gt=dj_tz.now()
        )
        latest_map = (
            map_qs.exclude(event_registration=None).order_by("-created_at").first()
            or map_qs.order_by("-created_at").first()
        )
        
        if latest_map:
            er = latest_map.event_registration
            log.info(f"[WEBHOOK-RESOLVE] Found via WaSendMap suffix '{search_suffix}': {er.id if er else 'Map found but no er'}")
        
        if not er:
            # BROAD SEARCH: Try to find any registration where the guest's phone ends with our suffix
            # We use __contains to handle cases where there might be spaces or other characters in the DB
            er = EventRegistration.objects.filter(
                guest__phone__contains=search_suffix
            ).order_by("-created_at").first()
            if er: log.info(f"[WEBHOOK-RESOLVE] Found via Guest Phone contains '{search_suffix}': {er.id}")

    # 4. LAST RESORT: Find registration via active FlowSession for this phone
    if not er and search_suffix:
        _active_fs = (
            FlowSession.objects
            .filter(registration__guest__phone__endswith=search_suffix, status='WAITING_FOR_INPUT')
            .select_related('registration')
            .order_by("-last_interaction")
            .first()
        )
        if _active_fs:
            er = _active_fs.registration
            log.info(f"[WEBHOOK-RESOLVE] Found via active FlowSession for phone '{search_suffix}': reg {er.id}")

    if not er:
        log.warning(f"[WEBHOOK] Could not resolve registration for phone {wa_digits}. Logging as standalone message.")
        
        # [NEW] Try to find the Guest anyway to at least get a name for the standalone log
        guest_name = None
        guest_id = None
        if search_suffix:
            from Guest.models import Guest
            guest = Guest.objects.filter(phone__contains=search_suffix).first()
            if guest:
                guest_name = guest.name
                guest_id = str(guest.id)
                log.info(f"[WEBHOOK-RESOLVE] Found Guest '{guest_name}' (ID: {guest_id}) but no active registration.")

        # Log as standalone message
        if wa_digits:
            WhatsAppMessageLog.objects.update_or_create(
                wamid=wamid or f"inbound_{wa_digits}_{dj_tz.now().timestamp()}",
                defaults={
                    "recipient_id": wa_digits,
                    "status": "received",
                    "sent_at": dj_tz.now(),
                    "direction": "inbound",
                    "body": raw_status,
                    "media_id": media_id,
                    "media_type": media_type,
                    "sender_phone_number_id": to_phone_number_id,
                    "message_type": "custom",
                    "guest_name": guest_name,
                    "guest_id": guest_id,
                }
            )
        return JsonResponse({"ok": True, "resolved": False, "logged": True, "guest_name": guest_name})

    # 2. PRIORITY: Delegate to Active Visual Flow
    button_id = body.get("button_id") or ""
    is_flow_button = button_id.startswith("flow|")
    is_reset_cmd = raw_status.lower().strip() in {"restart", "stop", "unsubscribe"}

    if is_flow_button or not is_reset_cmd:
        from django.db import transaction
        try:
            with transaction.atomic():
                waiting_flow_session = (
                    FlowSession.objects
                    .select_for_update(skip_locked=True)
                    .filter(registration=er, status='WAITING_FOR_INPUT')
                    .order_by("-last_interaction")
                    .first()
                )
                if not waiting_flow_session and search_suffix:
                    waiting_flow_session = (
                        FlowSession.objects
                        .select_for_update(skip_locked=True)
                        .filter(
                            registration__guest__phone__endswith=search_suffix,
                            status='WAITING_FOR_INPUT',
                        )
                        .order_by("-last_interaction")
                        .first()
                    )
                    if waiting_flow_session:
                        er = waiting_flow_session.registration
                        log.info(f"[WEBHOOK-FLOW] Corrected registration via phone fallback: {er.id}")

                if waiting_flow_session:
                    flow_input = button_id or raw_status
                    log.info(f"[WEBHOOK-FLOW] Delegating '{flow_input}' to Flow {waiting_flow_session.flow.name}")
                    runner = FlowRunner(waiting_flow_session, sender_phone_number_id=to_phone_number_id)

                    payload_type = "interactive" if bool(button_id) else "text"
                    error_reply, is_done = runner.process_input(flow_input, payload_type=payload_type)

                    if error_reply:
                        from Events.services.message_logger import MessageLogger
                        MessageLogger.send_text(er, error_reply, "flow", phone_number_id=to_phone_number_id)

                    return JsonResponse({"ok": True, "delegated_flow": True, "done": is_done})
        except Exception as e:
            log.exception(f"[WEBHOOK-FLOW] Execution Failed: {e}")
            return JsonResponse({"ok": False, "error": "flow_execution_failed", "detail": str(e)}, status=500)

    # 3. Handle STOP / Unsubscribe
    if raw_status.lower().strip() in {"stop", "unsubscribe"}:
         er.whatsapp_opt_in_status = 'opt_out'
         er.save(update_fields=['whatsapp_opt_in_status'])
         from MessageTemplates.services.whatsapp import send_freeform_text
         try: send_freeform_text(wa_id_raw, "You have been unsubscribed from updates.", phone_number_id=to_phone_number_id)
         except: pass
         return JsonResponse({"ok": True, "status": "opt_out"})

    # 4. START FLOW BY KEYWORD
    blueprint = FlowBlueprint.objects.filter(trigger_keyword__iexact=raw_status, is_active=True).first()
    if blueprint:
        log.info(f"[WEBHOOK-KEYWORD] Starting Flow {blueprint.name} for reg {er.id}")
        FlowSession.objects.filter(registration=er, flow=blueprint).delete()
        session = FlowSession.objects.create(registration=er, flow=blueprint, status='RUNNING')
        runner = FlowRunner(session, sender_phone_number_id=to_phone_number_id)
        runner.start()
        return JsonResponse({"ok": True, "flow_started": blueprint.name})

    # 5. Log as general interaction
    from Events.services.message_logger import MessageLogger
    MessageLogger.log_inbound(
        event_registration=er,
        content=raw_status,
        message_type="custom",
        wa_message_id=wamid or wa_id_raw or "no_wamid",
        media_id=media_id,
        media_type=media_type,
        metadata=body,
        sender_phone_number_id=to_phone_number_id,
    )

    try: WaSendMap.objects.filter(wa_id__endswith=wa_digits[-10:], event_registration=er).update(consumed_at=dj_tz.now())
    except: pass

    return JsonResponse({"ok": True})

@csrf_exempt
@require_http_methods(["POST"])
def track_send(request):
    """
    Creates a WaSendMap entry to ensure inbound replies are correctly routed.
    Also logs the outbound message to WhatsAppMessageLog for tracking.
    """
    token = _get_header_token(request)
    secret = _get_secret()
    if not secret or token != secret: return HttpResponseForbidden("invalid token")

    try: body = json.loads(request.body.decode("utf-8"))
    except: return HttpResponseBadRequest("invalid json")

    wa_id = _norm_digits(body.get("wa_id", ""))
    template_wamid = body.get("template_wamid")
    event_registration_id = body.get("event_registration_id")
    sender_phone_number_id = body.get("sender_phone_number_id")
    flow_type = body.get("flow_type")
    
    # [NEW] Tracking metadata for WhatsAppMessageLog
    campaign_id = body.get("campaign_id")
    guest_name = body.get("guest_name")
    template_name = body.get("template_name")
    qr_ticket_id = body.get("qr_ticket_id")
    message_type = body.get("message_type") or (template_name and "template") or "custom"
    content = body.get("body") or body.get("text") or body.get("content") or body.get("message")

    try:
        from datetime import timedelta
        from Events.services.message_logger import MessageLogger
        
        er = None
        if event_registration_id:
            er = EventRegistration.objects.filter(pk=event_registration_id).first()
        
        # 1. Log the outbound message first. Delivery reporting must not depend
        # on the optional reply-routing map succeeding.
        if template_wamid:
            # Always perform the authoritative delivery-tracking write here.
            # MessageLogger intentionally treats its history write as non-fatal,
            # which is useful for conversations but unsafe for campaign reports.
            # This write must raise so the caller can retry instead of silently
            # losing delivery tracking.
            WhatsAppMessageLog.objects.update_or_create(
                wamid=template_wamid,
                defaults={
                    "recipient_id": wa_id,
                    "sent_at": dj_tz.now(),
                    "message_type": message_type,
                    "template_name": template_name,
                    "guest_name": guest_name,
                    "direction": "outbound",
                    "body": content,
                    "sender_phone_number_id": sender_phone_number_id,
                    "campaign_id": campaign_id,
                    "event_registration_id": str(er.id) if er else None,
                    "event_id": str(er.event_id) if er and er.event_id else body.get("event_id"),
                    "guest_id": str(er.guest_id) if er and er.guest_id else body.get("guest_id"),
                }
            )

        # Preserve event conversation history after the authoritative tracking
        # row exists. In this request path failures must be returned to the
        # sender, not reduced to server-only log messages.
        if er and template_wamid:
            MessageLogger.log_outbound(
                event_registration=er,
                content=content or (f"Template: {template_name}" if template_name else "Outbound message"),
                wa_message_id=template_wamid,
                message_type=message_type,
                template_name=template_name,
                sender_phone_number_id=sender_phone_number_id,
                campaign_id=campaign_id,
                metadata=body,
                raise_on_error=True,
            )

        # 2. Create a reply-routing map only when there is event context to
        # route back to. A standalone marketing broadcast has no registration,
        # and a null-context map adds no routing value.
        routing_warning = None
        if template_wamid and (er or body.get("event_id")):
            try:
                WaSendMap.objects.update_or_create(
                    template_wamid=template_wamid,
                    defaults={
                        "wa_id": wa_id,
                        "event_registration": er,
                        "event_id": er.event_id if er else body.get("event_id"),
                        "sender_phone_number_id": sender_phone_number_id,
                        "flow_type": flow_type,
                        "expires_at": dj_tz.now() + timedelta(days=4),
                    }
                )
            except Exception as routing_error:
                routing_warning = str(routing_error)
                log.exception("[track-send] Reply routing map could not be saved")

        if qr_ticket_id and template_wamid:
            from MessageTemplates.models import QrTicket
            QrTicket.objects.filter(pk=qr_ticket_id).update(message_wamid=template_wamid)

        # A second durable path repairs a missing attempt completion after Meta
        # accepted, without changing an already-recorded delivery webhook status.
        if campaign_id and body.get("campaign_recipient_id") and template_wamid:
            from MessageTemplates.models import BroadcastRecipient
            recipient_repaired = BroadcastRecipient.objects.filter(
                campaign_id=campaign_id, client_id=str(body["campaign_recipient_id"]),
                phone=wa_id, campaign__sender_phone_number_id=sender_phone_number_id,
                status__in=["sending", "unknown"], wamid="",
            ).update(status="sent", wamid=template_wamid, sent_at=dj_tz.now(),
                     error_code="", error_message="", error_details={})
        else:
            recipient_repaired = 0

        return JsonResponse({
            "ok": True,
            "routing_warning": routing_warning,
            "recipient_repaired": bool(recipient_repaired),
        })
    except Exception as e:
        log.exception(f"[track-send] Failed: {e}")
        return JsonResponse({
            "ok": False,
            "error": str(e),
            "error_type": type(e).__name__,
            "stage": "delivery_tracking",
        }, status=400)

@csrf_exempt
@require_http_methods(["GET"])
def resolve_wa(request, wa_id):
    token = request.headers.get("X-Webhook-Token", "")
    if token != os.getenv("DJANGO_RSVP_SECRET"):
        return JsonResponse({"ok": False, "error": "forbidden"}, status=403)

    wa_digits = _norm_digits(wa_id)
    sender_phone_number_id = request.GET.get("sender_phone_number_id")

    qs = WaSendMap.objects.filter(wa_id__endswith=wa_digits[-10:], expires_at__gt=dj_tz.now())
    if sender_phone_number_id:
        qs = qs.filter(sender_phone_number_id=sender_phone_number_id)

    row = qs.exclude(event_registration_id=None).order_by("-created_at").values("event_id", "event_registration_id", "flow_type").first()
    if not row:
        row = qs.order_by("-created_at").values("event_id", "event_registration_id", "flow_type").first()
    if not row: return JsonResponse({"ok": False, "found": False})

    return JsonResponse({
        "ok": True,
        "found": True,
        "event_id": row["event_id"],
        "registration_id": row["event_registration_id"],
        "flow_type": row.get("flow_type"),
    })

@csrf_exempt
@require_http_methods(["POST"])
def message_status_webhook(request):
    token = _get_header_token(request)
    secret = _get_secret()
    if not secret or token != secret: return HttpResponseForbidden("invalid token")

    try: body = json.loads(request.body.decode("utf-8"))
    except: return HttpResponseBadRequest("invalid json")

    wamid = body.get("wamid")
    status = body.get("status")
    recipient_id = _norm_digits(body.get("recipient_id", ""))
    sender_phone_number_id = body.get("sender_phone_number_id")
    errors = body.get("errors")

    valid_statuses = {choice[0] for choice in WhatsAppMessageLog.STATUS_CHOICES}
    if not wamid or status not in valid_statuses:
        return JsonResponse({"ok": False, "error": "Missing wamid or invalid status"}, status=400)

    event_at = parse_datetime(str(body.get("timestamp") or "")) or dj_tz.now()
    event_at = _ensure_aware(event_at)

    with transaction.atomic():
        msg_log, created = WhatsAppMessageLog.objects.select_for_update().get_or_create(
            wamid=wamid,
            defaults={
                "recipient_id": recipient_id,
                "status": status,
                "sender_phone_number_id": sender_phone_number_id,
            },
        )

        status_order = {"sent": 1, "delivered": 2, "read": 3, "failed": 4}
        should_update = created or status == "failed" or (
            msg_log.status != "failed"
            and status_order.get(status, 0) > status_order.get(msg_log.status, 0)
        )
        if should_update:
            msg_log.status = status
            update_fields = {"status"}
            if recipient_id:
                msg_log.recipient_id = recipient_id
                update_fields.add("recipient_id")
            if sender_phone_number_id and not msg_log.sender_phone_number_id:
                msg_log.sender_phone_number_id = sender_phone_number_id
                update_fields.add("sender_phone_number_id")
            if status == "sent":
                msg_log.sent_at = event_at
                update_fields.add("sent_at")
            elif status == "delivered":
                msg_log.delivered_at = event_at
                update_fields.add("delivered_at")
            elif status == "read":
                msg_log.read_at = event_at
                update_fields.add("read_at")
            elif status == "failed":
                msg_log.failed_at = event_at
                update_fields.add("failed_at")
            if status == "failed":
                error_code, error_message, callback_details = _meta_error_summary(errors)
                callback_details["pricing"] = body.get("pricing") or {}
                callback_details["status_payload"] = body.get("status_payload") or {}
                msg_log.error_code = error_code
                msg_log.error_message = error_message
                msg_log.error_details = {**(msg_log.error_details or {}), **callback_details}
                update_fields.update({"error_code", "error_message", "error_details"})
                log.warning(
                    "[MESSAGE-DELIVERY-FAILED] wamid=%s recipient=%s code=%s reason=%s payload=%s",
                    wamid,
                    recipient_id,
                    error_code,
                    error_message,
                    json.dumps(msg_log.error_details, default=str),
                )
            msg_log.save(update_fields=sorted(update_fields))

        # Never acknowledge a failed callback unless the database row really
        # contains the failure. This makes persistence failure retryable.
        msg_log.refresh_from_db()
        if status == "failed" and msg_log.status != "failed":
            log.error(
                "[MESSAGE-DELIVERY-PERSISTENCE-ERROR] wamid=%s expected=failed actual=%s",
                wamid,
                msg_log.status,
            )
            return JsonResponse(
                {"ok": False, "error": "Failed delivery status was not persisted"},
                status=500,
            )

    return JsonResponse({
        "ok": True,
        "status": msg_log.status,
        "error_code": msg_log.error_code,
        "error_message": msg_log.error_message,
    })

@csrf_exempt
@require_http_methods(["POST"])
def message_status_lookup(request):
    token = _get_header_token(request)
    secret = _get_secret()
    if not secret or token != secret: return HttpResponseForbidden("invalid token")

    try: body = json.loads(request.body.decode("utf-8"))
    except: return HttpResponseBadRequest("invalid json")

    wamids = body.get("wamids", [])
    logs = WhatsAppMessageLog.objects.filter(wamid__in=wamids)
    statuses = {
        msg_log.wamid: {
            "status": msg_log.status,
            "error": msg_log.error_message,
            "error_code": msg_log.error_code,
            "error_details": msg_log.error_details,
            "sent_at": msg_log.sent_at.isoformat() if msg_log.sent_at else None,
            "delivered_at": msg_log.delivered_at.isoformat() if msg_log.delivered_at else None,
            "read_at": msg_log.read_at.isoformat() if msg_log.read_at else None,
            "failed_at": msg_log.failed_at.isoformat() if msg_log.failed_at else None,
        }
        for msg_log in logs
    }
    found_wamids = set(statuses)
    for missing_wamid in set(wamids) - found_wamids:
        statuses[missing_wamid] = {
            "status": "unknown",
            "error": "No delivery-status record was found for this WhatsApp message ID.",
            "error_code": "STATUS_NOT_TRACKED",
            "error_details": {},
        }
    return JsonResponse({"statuses": statuses})

@api_view(["GET"])
@permission_classes([AllowAny])
def message_logs(request):
    token = _get_header_token(request)
    secret = _get_secret()
    if not secret or token != secret: return JsonResponse({"detail": "Invalid token"}, status=403)

    queryset = WhatsAppMessageLog.objects.all().order_by("-sent_at")
    
    # 1. Filter by Registration
    rid = request.GET.get("registration_id")
    if rid: queryset = queryset.filter(event_registration_id=rid)
    
    # 2. Filter by Event
    eid = request.GET.get("event_id")
    if eid: queryset = queryset.filter(event_id=eid)

    # 3. Filter by Recipient (Phone Number)
    recipient_id = request.GET.get("recipient_id")
    if recipient_id:
        # Normalize incoming phone for search
        clean_recipient = _norm_digits(recipient_id)
        if clean_recipient:
            # Match either full number or last 10 digits to be safe with E.164 variations
            queryset = queryset.filter(
                Q(recipient_id=clean_recipient) | 
                Q(recipient_id__endswith=clean_recipient[-10:])
            )

    # 4. Filter by Sender (Multi-number support)
    sender_id = request.GET.get("sender_phone_number_id")
    if sender_id:
        queryset = queryset.filter(sender_phone_number_id=sender_id)

    # 5. Filter by Guest
    gid = request.GET.get("guest_id")
    if gid: queryset = queryset.filter(guest_id=gid)

    # 6. Filter by Standalone
    standalone = request.GET.get("standalone")
    if standalone == "true":
        queryset = queryset.filter(event_registration_id__isnull=True)

    log.info(f"[API-LOGS] Fetching logs. Rid: {rid}, Eid: {eid}, Recipient: {recipient_id}, Sender: {sender_id}. Total matches: {queryset.count()}")

    paginator = PageNumberPagination()
    try:
        requested_limit = int(request.GET.get("limit", 20))
    except (TypeError, ValueError):
        requested_limit = 20
    paginator.page_size = max(1, min(requested_limit, 100))
    result_page = paginator.paginate_queryset(queryset, request)
    serializer = WhatsAppMessageLogSerializer(result_page, many=True)
    return paginator.get_paginated_response(serializer.data)

@csrf_exempt
@require_http_methods(["GET"])
def message_logs_latest(request):
    token = _get_header_token(request)
    secret = _get_secret()
    if not secret or token != secret: return HttpResponseForbidden("invalid token")

    registration_id = request.GET.get("registration_id")
    msg_log = WhatsAppMessageLog.objects.filter(event_registration_id=registration_id).order_by("-sent_at").first()
    if not msg_log: return JsonResponse({"log": None})

    return JsonResponse({
        "log": {
            "id": str(msg_log.id),
            "wamid": msg_log.wamid,
            "status": msg_log.status,
            "sent_at": msg_log.sent_at.isoformat() if msg_log.sent_at else None,
            "error_message": msg_log.error_message,
        }
    })
