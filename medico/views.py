import json
import os
import uuid
import logging
import requests
from decimal import Decimal, InvalidOperation
from datetime import datetime
from PIL import Image, UnidentifiedImageError
from django.conf import settings
from django.shortcuts import render, redirect
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.http import JsonResponse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from .models import Turno

logger = logging.getLogger(__name__)

DEFAULT_APPS_SCRIPT_URL = (
    "https://script.google.com/macros/s/AKfycbzMm1Z-NmUE7eyaySRKPYLTjYInRB4JpY_1gybHAiXHTZmBJs8n7O_8J5poovR2wOS1/exec"
)
FERIADOS_API_BASE_URL = "https://api.argentinadatos.com/v1/feriados"


def inicio(request):
    """
    Vista principal de la web de UMSA Centro Médico.
    Protegida por AuthRequiredMiddleware.
    """
    return render(request, 'medico/index.html')


def login_view(request):
    """
    Pantalla previa de autenticación mediante usuarios reales de Django
    (creados con User.objects.create_user() y contraseñas hasheadas).
    """
    if request.user.is_authenticated and request.user.is_active:
        return redirect('/')

    error = None
    email_val = ''

    if request.method == 'POST':
        email = request.POST.get('email', '').strip().lower()
        password = request.POST.get('password', '').strip()
        email_val = email

        user = authenticate(request, username=email, password=password)
        if user is None and email:
            User = get_user_model()
            matched_user = User.objects.filter(email__iexact=email).first()
            if matched_user:
                user = authenticate(request, username=matched_user.username, password=password)

        if user is not None and user.is_active:
            login(request, user)
            next_url = request.GET.get('next') or request.POST.get('next') or '/'
            if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                next_url = '/'
            return redirect(next_url)

        error = 'Credenciales no válidas. Verifique su correo electrónico y contraseña.'

    return render(request, 'medico/login.html', {
        'error': error,
        'email': email_val,
        'next': request.GET.get('next', '')
    })


def logout_view(request):
    """
    Cierre de sesión y redirección a la pantalla de login.
    """
    logout(request)
    return redirect('/login/')


def consultar_feriado_nacional(fecha_obj):
    """
    Consulta en vivo la API pública de feriados nacionales de ArgentinaDatos
    para verificar si `fecha_obj` corresponde a un feriado nacional.
    Ante errores de red o respuesta inválida, degrada sin interrumpir el turno.
    """
    fecha_iso = fecha_obj.isoformat()
    base_url = getattr(settings, 'FERIADOS_API_URL', FERIADOS_API_BASE_URL).rstrip('/')
    url = f"{base_url}/{fecha_obj.year}"

    try:
        res = requests.get(url, timeout=5)
        res.raise_for_status()
        feriados = res.json()
        if not isinstance(feriados, list):
            raise ValueError("Formato inesperado en la respuesta de feriados.")

        for item in feriados:
            if isinstance(item, dict) and item.get('fecha') == fecha_iso:
                return {
                    'checked': True,
                    'es_feriado': True,
                    'fecha': fecha_iso,
                    'nombre': item.get('nombre') or 'Feriado nacional',
                    'tipo': item.get('tipo') or '',
                }

        return {
            'checked': True,
            'es_feriado': False,
            'fecha': fecha_iso,
            'nombre': None,
            'tipo': None,
        }
    except Exception as exc:
        logger.warning(f"No se pudo consultar la API externa de feriados ({url}): {exc}")
        return {
            'checked': False,
            'es_feriado': False,
            'fecha': fecha_iso,
            'nombre': None,
            'tipo': None,
        }


def _build_feriado_notice(fecha_obj, feriado_info):
    if not feriado_info or not feriado_info.get('es_feriado'):
        return None
    tipo_txt = f" ({feriado_info['tipo']})" if feriado_info.get('tipo') else ""
    return (
        f"Aviso: el {fecha_obj.strftime('%d/%m/%Y')} es feriado nacional "
        f"({feriado_info['nombre']}{tipo_txt}). La secretaría confirmará la atención disponible."
    )


def _serialize_turno(turno):
    return {
        'id_turno': turno.id_turno,
        'nombre': turno.nombre,
        'dni': turno.dni,
        'telefono': turno.telefono,
        'especialidad': turno.especialidad,
        'profesional': turno.profesional,
        'fecha': turno.fecha.isoformat(),
        'fecha_display': turno.fecha.strftime('%d/%m/%Y'),
        'hora': turno.hora.strftime('%H:%M'),
        'estado': turno.estado,
        'registro': turno.registro.strftime('%d/%m/%Y %H:%M') if turno.registro else '',
        'orden_medica_url': turno.orden_medica.url if turno.orden_medica else None,
        'latitud': float(turno.latitud) if turno.latitud is not None else None,
        'longitud': float(turno.longitud) if turno.longitud is not None else None,
    }


def _parse_request_data(request):
    if request.content_type and 'application/json' in request.content_type.lower():
        try:
            data = json.loads(request.body or '{}')
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    return request.POST


def crear_turno(request):
    """
    Creación y confirmación de turno.
    Valida en tiempo real si la fecha elegida es feriado nacional,
    sincroniza con Google Sheets (Google Apps Script) y persiste en Django.
    """
    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        dni = request.POST.get('dni', '').strip()
        telefono = request.POST.get('telefono', '').strip()
        especialidad = request.POST.get('especialidad', '').strip()
        profesional = request.POST.get('profesional', '').strip()
        fecha_str = request.POST.get('fecha', '').strip()
        hora_str = request.POST.get('hora', '').strip()

        if not all([nombre, dni, telefono, especialidad, profesional, fecha_str, hora_str]):
            return JsonResponse({
                'ok': False,
                'error': 'Todos los campos son obligatorios.'
            }, status=400)

        try:
            fecha_obj = datetime.strptime(fecha_str, '%Y-%m-%d').date()
            hora_obj = datetime.strptime(hora_str, '%H:%M').time()
        except ValueError:
            return JsonResponse({
                'ok': False,
                'error': 'Formato de fecha u hora no válido.'
            }, status=400)

        # Validación opcional de orden médica (imagen hacia MEDIA_ROOT/ordenes/)
        orden_medica = request.FILES.get('orden_medica')
        if orden_medica is not None:
            if orden_medica.size > 5 * 1024 * 1024:
                return JsonResponse({
                    'ok': False,
                    'error': 'La imagen de la orden médica no puede superar los 5 MB.'
                }, status=400)
            try:
                with Image.open(orden_medica) as img:
                    img.verify()
                orden_medica.seek(0)
            except (UnidentifiedImageError, OSError, ValueError):
                return JsonResponse({
                    'ok': False,
                    'error': 'El archivo adjunto debe ser una imagen válida (JPG, PNG, WEBP, etc.).'
                }, status=400)

        # Validación opcional de coordenadas GPS (latitud / longitud)
        lat_raw = request.POST.get('latitud', '').strip()
        lon_raw = request.POST.get('longitud', '').strip()
        latitud = None
        longitud = None
        if lat_raw or lon_raw:
            if not (lat_raw and lon_raw):
                return JsonResponse({
                    'ok': False,
                    'error': 'Debe proporcionar tanto la latitud como la longitud GPS.'
                }, status=400)
            try:
                latitud = Decimal(lat_raw).quantize(Decimal('0.000001'))
                longitud = Decimal(lon_raw).quantize(Decimal('0.000001'))
            except InvalidOperation:
                return JsonResponse({
                    'ok': False,
                    'error': 'Formato de coordenadas GPS no válido.'
                }, status=400)
            if not (Decimal('-90') <= latitud <= Decimal('90') and Decimal('-180') <= longitud <= Decimal('180')):
                return JsonResponse({
                    'ok': False,
                    'error': 'Coordenadas GPS fuera de rango válido.'
                }, status=400)

        feriado_info = consultar_feriado_nacional(fecha_obj)
        aviso_feriado = _build_feriado_notice(fecha_obj, feriado_info)

        id_generado = f"UMSA-{uuid.uuid4().hex[:8].upper()}"
        sheets_synced = False

        # 1. Enviar a Google Sheets vía Google Apps Script Web App
        apps_script_url = getattr(
            settings,
            'GOOGLE_APPS_SCRIPT_URL',
            os.environ.get('GOOGLE_APPS_SCRIPT_URL', DEFAULT_APPS_SCRIPT_URL)
        )
        try:
            payload = {
                'action': 'create',
                'token': '',
                'nombre': nombre,
                'dni': dni,
                'telefono': telefono,
                'especialidad': especialidad,
                'profesional': profesional,
                'fecha': fecha_str,
                'hora': hora_str,
            }
            res = requests.post(
                apps_script_url,
                json=payload,
                headers={'Content-Type': 'text/plain;charset=utf-8'},
                timeout=12
            )
            if res.ok:
                data_gs = res.json()
                if data_gs.get('ok'):
                    sheets_synced = True
                    if data_gs.get('idTurno'):
                        id_generado = data_gs['idTurno']
                    logger.info(f"Turno sincronizado con Google Sheets exitosamente: {id_generado}")
                else:
                    logger.warning(f"Google Apps Script respondió con error: {data_gs.get('message')}")
            else:
                logger.warning(f"Google Apps Script HTTP status: {res.status_code}")
        except Exception as exc:
            logger.error(f"Excepción al conectar con Google Apps Script: {exc}")

        # 2. Guardar en Base de Datos de Django
        turno = Turno.objects.create(
            id_turno=id_generado,
            nombre=nombre,
            dni=dni,
            telefono=telefono,
            especialidad=especialidad,
            profesional=profesional,
            fecha=fecha_obj,
            hora=hora_obj,
            orden_medica=orden_medica,
            latitud=latitud,
            longitud=longitud,
        )

        return JsonResponse({
            'ok': True,
            'id_turno': turno.id_turno,
            'sheets_synced': sheets_synced,
            'es_feriado': feriado_info['es_feriado'],
            'feriado_checked': feriado_info['checked'],
            'feriado': feriado_info if feriado_info['es_feriado'] else None,
            'aviso_feriado': aviso_feriado,
            'orden_medica_url': turno.orden_medica.url if turno.orden_medica else None,
            'latitud': float(turno.latitud) if turno.latitud is not None else None,
            'longitud': float(turno.longitud) if turno.longitud is not None else None,
        })

    return JsonResponse({
        'ok': False,
        'error': 'Método no permitido.'
    }, status=405)


@require_GET
def consultar_turnos_api(request):
    """Consulta turnos reales en la base de datos de Django por DNI."""
    dni = ''.join(ch for ch in request.GET.get('dni', '') if ch.isdigit())
    if len(dni) < 7 or len(dni) > 8:
        return JsonResponse({
            'ok': False,
            'error': 'Ingresá un DNI válido de 7 u 8 números.'
        }, status=400)

    turnos = list(Turno.objects.filter(dni=dni).order_by('-fecha', '-hora', '-registro')[:10])
    serialized = [_serialize_turno(t) for t in turnos]
    return JsonResponse({
        'ok': True,
        'found': len(serialized) > 0,
        'turnos': serialized,
        'turno': serialized[0] if serialized else None,
    })


@csrf_exempt
@require_POST
def cancelar_turno_api(request):
    """Cancela un turno existente por id_turno (con validación opcional de DNI)."""
    data = _parse_request_data(request)
    id_turno = str(data.get('id_turno', '')).strip()
    dni = ''.join(ch for ch in str(data.get('dni', '')) if ch.isdigit())
    if not id_turno:
        return JsonResponse({'ok': False, 'error': 'Debe indicar el ID del turno.'}, status=400)

    turno = Turno.objects.filter(id_turno__iexact=id_turno).first()
    if not turno or (dni and turno.dni != dni):
        return JsonResponse({'ok': False, 'error': 'Turno no encontrado.'}, status=404)

    if turno.estado == 'Cancelado':
        return JsonResponse({'ok': False, 'error': 'El turno ya se encontraba cancelado.'}, status=400)

    turno.estado = 'Cancelado'
    turno.save(update_fields=['estado'])
    return JsonResponse({
        'ok': True,
        'message': f'Turno {turno.id_turno} cancelado correctamente.',
        'turno': _serialize_turno(turno),
    })


@csrf_exempt
@require_POST
def reprogramar_turno_api(request):
    """Reprograma la fecha y hora de un turno existente validando feriados nacionales."""
    data = _parse_request_data(request)
    id_turno = str(data.get('id_turno', '')).strip()
    fecha_str = str(data.get('fecha', '')).strip()
    hora_str = str(data.get('hora', '')).strip()
    dni = ''.join(ch for ch in str(data.get('dni', '')) if ch.isdigit())

    if not all([id_turno, fecha_str, hora_str]):
        return JsonResponse({
            'ok': False,
            'error': 'Debe indicar ID de turno, nueva fecha y nuevo horario.'
        }, status=400)

    try:
        fecha_obj = datetime.strptime(fecha_str, '%Y-%m-%d').date()
        hora_obj = datetime.strptime(hora_str, '%H:%M').time()
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Formato de fecha u hora no válido.'}, status=400)

    turno = Turno.objects.filter(id_turno__iexact=id_turno).first()
    if not turno or (dni and turno.dni != dni):
        return JsonResponse({'ok': False, 'error': 'Turno no encontrado.'}, status=404)

    if turno.estado == 'Cancelado':
        return JsonResponse({
            'ok': False,
            'error': 'No es posible reprogramar un turno cancelado.'
        }, status=400)

    feriado_info = consultar_feriado_nacional(fecha_obj)
    aviso_feriado = _build_feriado_notice(fecha_obj, feriado_info)

    turno.fecha = fecha_obj
    turno.hora = hora_obj
    turno.estado = 'Pendiente'
    turno.save(update_fields=['fecha', 'hora', 'estado'])

    return JsonResponse({
        'ok': True,
        'message': f'Turno {turno.id_turno} reprogramado para el {fecha_obj.strftime("%d/%m/%Y")} a las {hora_obj.strftime("%H:%M")} hs.',
        'turno': _serialize_turno(turno),
        'es_feriado': feriado_info['es_feriado'],
        'aviso_feriado': aviso_feriado,
    })
