import json
import re
import unicodedata
import uuid

from medico.models import Turno
from .models import WebhookLog


def _normalize(text: str) -> str:
    text = (text or "").strip().lower()
    return "".join(
        c for c in unicodedata.normalize("NFD", text)
        if unicodedata.category(c) != "Mn"
    )


def serialize_turno(turno: Turno) -> dict:
    """Serializa un objeto Turno para respuestas JSON del canal WhatsApp."""
    return {
        "id_turno": turno.id_turno,
        "nombre": turno.nombre,
        "dni": turno.dni,
        "especialidad": turno.especialidad,
        "profesional": turno.profesional,
        "fecha": turno.fecha.isoformat(),
        "fecha_display": turno.fecha.strftime("%d/%m/%Y"),
        "hora": turno.hora.strftime("%H:%M"),
        "estado": turno.estado,
    }


def extract_whatsapp_payload(request) -> tuple[str, str, dict, str]:
    """
    Extrae (mensaje, remitente, payload_crudo, event_id) soportando:
    - JSON simple del simulador o integraciones custom: {"message": "...", "from": "..."}
    - Form-urlencoded estilo Twilio: Body=...&From=whatsapp:+549...
    - JSON estilo Meta WhatsApp Cloud API: entry[0].changes[0].value.messages[0]
    """
    raw_payload = {}
    message = ""
    sender = ""
    event_id = ""

    content_type = (request.content_type or "").lower()
    if "application/json" in content_type or not request.POST:
        try:
            body_text = request.body.decode("utf-8") if request.body else "{}"
            parsed = json.loads(body_text or "{}")
            if isinstance(parsed, dict):
                raw_payload = parsed
        except (ValueError, UnicodeDecodeError):
            raw_payload = {}

        # Meta WhatsApp Cloud API format
        entries = raw_payload.get("entry")
        if isinstance(entries, list) and entries:
            try:
                value = entries[0]["changes"][0]["value"]
                messages = value.get("messages") or []
                if messages:
                    msg_obj = messages[0]
                    sender = str(msg_obj.get("from", "")).strip()
                    event_id = str(msg_obj.get("id", "")).strip()
                    text_obj = msg_obj.get("text") or {}
                    message = str(text_obj.get("body", "")).strip()
            except (KeyError, IndexError, TypeError):
                pass

        if not message:
            for key in ("message", "Body", "body", "text", "mensaje"):
                if raw_payload.get(key):
                    message = str(raw_payload[key]).strip()
                    break
        if not sender:
            for key in ("from", "From", "phone", "telefono", "sender"):
                if raw_payload.get(key):
                    sender = str(raw_payload[key]).strip()
                    break
        if not event_id:
            event_id = str(raw_payload.get("event_id") or raw_payload.get("MessageSid") or "")
    else:
        raw_payload = request.POST.dict()
        message = str(
            request.POST.get("Body")
            or request.POST.get("message")
            or request.POST.get("text")
            or request.POST.get("mensaje")
            or ""
        ).strip()
        sender = str(
            request.POST.get("From")
            or request.POST.get("from")
            or request.POST.get("phone")
            or ""
        ).strip()
        event_id = str(request.POST.get("MessageSid") or request.POST.get("event_id") or "")

    if not event_id:
        event_id = f"wa-{uuid.uuid4().hex[:12]}"

    return message, sender, raw_payload, event_id


def _find_turno_for_action(id_turno: str | None, dni: str | None) -> Turno | None:
    if id_turno:
        turno = Turno.objects.filter(id_turno__iexact=id_turno).first()
        if turno:
            return turno
    if dni:
        turno = (
            Turno.objects.filter(dni=dni)
            .exclude(estado="Cancelado")
            .order_by("-fecha", "-hora", "-registro")
            .first()
        )
        if turno:
            return turno
        return Turno.objects.filter(dni=dni).order_by("-fecha", "-hora", "-registro").first()
    return None


def _format_turnos_list(turnos_data: list[dict]) -> str:
    lines = []
    for item in turnos_data:
        lines.append(
            f"• **{item['id_turno']}** — {item['fecha_display']} a las {item['hora']} hs. "
            f"| {item['especialidad']} ({item['profesional']}) | Estado: {item['estado']}"
        )
    return "\n".join(lines)


def process_whatsapp_message(message: str, sender: str = "") -> dict:
    """
    Procesa un mensaje entrante de WhatsApp para consultar, confirmar o cancelar
    turnos reales del modelo medico.Turno.
    """
    raw_msg = (message or "").strip()
    norm = _normalize(raw_msg)

    id_match = re.search(r"\b(UMSA-[A-Z0-9-]+)\b", raw_msg, re.IGNORECASE)
    dni_match = re.search(r"\b(\d{7,8})\b", raw_msg)
    id_turno = id_match.group(1).upper() if id_match else None
    dni = dni_match.group(1) if dni_match else None

    # 1. Confirmar turno
    if any(kw in norm for kw in ("confirmar", "confirmo", "asisto", "reconfirmar")):
        turno = _find_turno_for_action(id_turno, dni)
        if not turno:
            target_desc = id_turno or (f"DNI {dni}" if dni else "los datos indicados")
            return {
                "ok": True,
                "action": "confirmar",
                "found": False,
                "reply": (
                    f"No encontramos un turno registrado para {target_desc}. "
                    'Verificá el número o consultá con "turno DNI 35123456".'
                ),
                "turnos": [],
                "turno": None,
            }

        turno.estado = "Confirmado"
        turno.save(update_fields=["estado"])
        serialized = serialize_turno(turno)
        return {
            "ok": True,
            "action": "confirmar",
            "found": True,
            "reply": (
                f"✅ Turno {serialized['id_turno']} CONFIRMADO para {serialized['nombre']}: "
                f"{serialized['fecha_display']} a las {serialized['hora']} hs. "
                f"({serialized['especialidad']} - {serialized['profesional']})."
            ),
            "turnos": [serialized],
            "turno": serialized,
        }

    # 2. Cancelar turno
    if any(kw in norm for kw in ("cancelar", "cancelo", "anular", "baja")):
        turno = _find_turno_for_action(id_turno, dni)
        if not turno:
            target_desc = id_turno or (f"DNI {dni}" if dni else "los datos indicados")
            return {
                "ok": True,
                "action": "cancelar",
                "found": False,
                "reply": f"No encontramos un turno registrado para {target_desc}.",
                "turnos": [],
                "turno": None,
            }

        turno.estado = "Cancelado"
        turno.save(update_fields=["estado"])
        serialized = serialize_turno(turno)
        return {
            "ok": True,
            "action": "cancelar",
            "found": True,
            "reply": (
                f"❌ Turno {serialized['id_turno']} CANCELADO para {serialized['nombre']} "
                f"({serialized['fecha_display']} {serialized['hora']} hs.)."
            ),
            "turnos": [serialized],
            "turno": serialized,
        }

    # 3. Consultar turno por ID o DNI
    if id_turno or dni or any(kw in norm for kw in ("turno", "dni", "consultar", "fecha", "hora")):
        if id_turno:
            qs = Turno.objects.filter(id_turno__iexact=id_turno)
        elif dni:
            qs = Turno.objects.filter(dni=dni).order_by("-fecha", "-hora", "-registro")
        else:
            return {
                "ok": True,
                "action": "consultar",
                "found": False,
                "reply": (
                    'Indicá tu DNI o código de turno. Ejemplo: "turno DNI 35123456" '
                    'o "confirmar DNI 35123456".'
                ),
                "turnos": [],
                "turno": None,
            }

        turnos = list(qs[:5])
        if not turnos:
            target_desc = id_turno or f"DNI {dni}"
            return {
                "ok": True,
                "action": "consultar",
                "found": False,
                "reply": f"No se encontraron turnos registrados para {target_desc}.",
                "turnos": [],
                "turno": None,
            }

        serialized_list = [serialize_turno(t) for t in turnos]
        first = serialized_list[0]
        if len(serialized_list) == 1:
            reply = (
                f"📅 Turno {first['id_turno']} de {first['nombre']} (DNI {first['dni']}): "
                f"{first['fecha_display']} a las {first['hora']} hs. "
                f"— {first['especialidad']} ({first['profesional']}). Estado: {first['estado']}."
            )
            if first["estado"] == "Pendiente":
                reply += f' Respondé "confirmar {first["id_turno"]}" para confirmar.'
        else:
            reply = (
                f"📅 Encontramos {len(serialized_list)} turnos para {first['nombre']} (DNI {first['dni']}):\n"
                + _format_turnos_list(serialized_list)
            )

        return {
            "ok": True,
            "action": "consultar",
            "found": True,
            "reply": reply,
            "turnos": serialized_list,
            "turno": first,
        }

    # 4. Saludo / Ayuda
    return {
        "ok": True,
        "action": "ayuda",
        "found": False,
        "reply": (
            "👋 ¡Hola! Soy el canal automático de WhatsApp de UMSA Centro Médico.\n"
            "Podés enviarme:\n"
            '• "turno DNI 35123456" para consultar fecha, hora y profesional\n'
            '• "confirmar DNI 35123456" para confirmar tu asistencia\n'
            '• "cancelar DNI 35123456" para cancelar un turno'
        ),
        "turnos": [],
        "turno": None,
    }


def log_whatsapp_webhook(event_id: str, sender: str, message: str, raw_payload: dict, result: dict) -> WebhookLog:
    """Persiste auditoría de eventos del webhook de WhatsApp en WebhookLog."""
    return WebhookLog.objects.create(
        provider="whatsapp",
        event_id=event_id,
        payload={
            "from": sender,
            "message": message,
            "raw": raw_payload,
            "action": result.get("action"),
            "reply": result.get("reply"),
        },
        processed=True,
        status_message=f"{result.get('action', 'unknown')}: {'found' if result.get('found') else 'no_match'}",
    )


def get_recent_whatsapp_logs(limit: int = 10) -> list[dict]:
    """Retorna los últimos eventos registrados para el canal WhatsApp."""
    logs = WebhookLog.objects.filter(provider="whatsapp").order_by("-created_at")[:limit]
    return [
        {
            "id": log.id,
            "event_id": log.event_id,
            "from": (log.payload or {}).get("from", ""),
            "message": (log.payload or {}).get("message", ""),
            "reply": (log.payload or {}).get("reply", ""),
            "action": (log.payload or {}).get("action", ""),
            "status_message": log.status_message,
            "created_at": log.created_at.strftime("%d/%m/%Y %H:%M:%S") if log.created_at else "",
        }
        for log in logs
    ]
