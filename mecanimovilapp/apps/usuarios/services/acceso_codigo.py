"""
Servicio de ingreso por código de un solo uso (OTP) enviado por correo electrónico.

Seguridad:
- El código de 6 dígitos se guarda con hash HMAC-SHA256 + salt por registro.
- Expira en 10 minutos (configurable).
- Límite de intentos por código (default 5) y rate limit por correo e IP.
- Respuesta idéntica en solicitud exista o no la cuenta (anti-enumeración).
- Un solo uso (atomic update) y solicitar un nuevo código invalida el anterior.
- Respeta usuarios inactivos/eliminados y supervisores/mecánicos deshabilitados.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.authtoken.models import Token

from mecanimovilapp.apps.usuarios.models import (
    CodigoAccesoEmail,
    MecanicoDomicilio,
    MiembroTaller,
    Taller,
    Usuario,
)

logger = logging.getLogger(__name__)

OTP_TTL_MINUTES = getattr(settings, 'OTP_TTL_MINUTES', 10)
OTP_MAX_ATTEMPTS = getattr(settings, 'OTP_MAX_ATTEMPTS', 5)
OTP_RATE_WINDOW_SECONDS = getattr(settings, 'OTP_RATE_WINDOW_SECONDS', 900)
OTP_EMAIL_MAX_PER_WINDOW = getattr(settings, 'OTP_EMAIL_MAX_PER_WINDOW', 5)
OTP_IP_MAX_PER_WINDOW = getattr(settings, 'OTP_IP_MAX_PER_WINDOW', 20)
OTP_VERIFY_EMAIL_MAX_PER_WINDOW = 10
OTP_VERIFY_IP_MAX_PER_WINDOW = 40

RESPUESTA_SOLICITUD_GENERICA = (
    'Si el correo corresponde a una cuenta activa, enviaremos un código de 6 dígitos.'
)


def normalizar_email(email: str) -> str:
    return (email or '').strip().lower()


def _ip_valida(valor: str) -> bool:
    import ipaddress
    try:
        ipaddress.ip_address(valor)
        return True
    except ValueError:
        return False


def obtener_ip_cliente(request) -> str:
    """
    IP del cliente para límites de tasa.

    X-Forwarded-For puede traer valores escritos por el propio cliente al inicio de la
    lista. El proxy de confianza (Render) agrega al final la IP real de quien se conecta,
    por eso se usa el último valor y nunca el primero. Si no es una IP válida se usa
    REMOTE_ADDR.
    """
    if request is None:
        return ''
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    if xff:
        partes = [p.strip() for p in xff.split(',') if p.strip()]
        if partes and _ip_valida(partes[-1]):
            return partes[-1]
    remote = (request.META.get('REMOTE_ADDR') or '').strip()
    return remote if _ip_valida(remote) else ''


def _hash_codigo(codigo: str, salt: str) -> str:
    key = (settings.SECRET_KEY or 'mecanimovil').encode('utf-8')
    msg = f'{salt}:{codigo}'.encode('utf-8')
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _verificar_hash(codigo: str, salt: str, esperado: str) -> bool:
    calculado = _hash_codigo(codigo, salt)
    return hmac.compare_digest(calculado, esperado or '')


_FALLBACK_RL: dict[str, list[float]] = {}


def limpiar_rate_limit_fallback():
    _FALLBACK_RL.clear()


def _consumir_rate_limit(clave: str, limite: int, ventana_seg: int) -> bool:
    """
    Devuelve True si está permitido, False si excedió el límite.
    Usa Django cache (Redis en prod) y cae a ventana en memoria si Redis no responde.
    """
    actual = cache.get(clave)
    if actual is not None:
        if int(actual) >= limite:
            return False
        try:
            cache.incr(clave)
        except Exception:
            cache.set(clave, int(actual) + 1, timeout=ventana_seg)
        return True

    # Intentar escribir en cache y verificar si el backend realmente almacena
    cache.set(clave, 1, timeout=ventana_seg)
    if cache.get(clave) is not None:
        return True

    # Fallback en memoria cuando Redis está caído con IGNORE_EXCEPTIONS=True
    ahora_ts = timezone.now().timestamp()
    corte = ahora_ts - ventana_seg
    marcas = [t for t in _FALLBACK_RL.get(clave, []) if t > corte]
    if len(marcas) >= limite:
        _FALLBACK_RL[clave] = marcas
        return False
    marcas.append(ahora_ts)
    _FALLBACK_RL[clave] = marcas
    return True


def _email_smtp_sin_credenciales() -> bool:
    backend = str(getattr(settings, 'EMAIL_BACKEND', '') or '')
    if 'smtp' not in backend.lower():
        return False
    user = (getattr(settings, 'EMAIL_HOST_USER', '') or '').strip()
    pwd = (getattr(settings, 'EMAIL_HOST_PASSWORD', '') or '').strip()
    return not (user and pwd)


def enviar_correo_seguro(*, subject: str, message: str, recipient_list: list[str]) -> bool:
    """
    Envía un correo usando el EMAIL_BACKEND configurado en Django.
    Si SMTP está activo sin credenciales, registra advertencia y devuelve False sin caer.
    """
    if _email_smtp_sin_credenciales():
        logger.warning(
            'EMAIL_HOST_USER o EMAIL_HOST_PASSWORD no configurados; correo no enviado a %s',
            recipient_list,
        )
        return False
    from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@mecanimovil.com')
    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=from_email,
            recipient_list=recipient_list,
            fail_silently=False,
        )
        return True
    except Exception as exc:
        logger.error('Error enviando correo a %s: %s', recipient_list, exc)
        return False


def resolver_perfil_proveedor(user: Usuario) -> dict:
    """
    Verifica si un Usuario puede iniciar sesión en la app de proveedores y devuelve
    su contexto. Respeta usuarios inactivos/eliminados y miembros deshabilitados.
    """
    if user.deleted_at is not None or not user.is_active:
        return {
            'permitido': False,
            'error': 'Esta cuenta fue eliminada o está inactiva.',
        }

    taller_obj = Taller.objects.filter(usuario=user).first()
    if taller_obj is not None:
        return {
            'permitido': True,
            'tipo_proveedor': 'taller',
            'rol_taller': 'mandante',
            'permisos': None,
            'taller_id': taller_obj.id,
            'miembro_id': None,
        }

    if MecanicoDomicilio.objects.filter(usuario=user).exists():
        return {
            'permitido': True,
            'tipo_proveedor': 'mecanico',
            'rol_taller': 'mandante',
            'permisos': None,
            'taller_id': None,
            'miembro_id': None,
        }

    supervisor = (
        MiembroTaller.objects
        .filter(usuario=user, rol='supervisor')
        .select_related('taller')
        .first()
    )
    if supervisor is not None:
        if not supervisor.activo:
            return {
                'permitido': False,
                'error': 'Tu acceso como supervisor está deshabilitado. Contacta al dueño del taller.',
            }
        return {
            'permitido': True,
            'tipo_proveedor': 'taller',
            'rol_taller': 'supervisor',
            'permisos': supervisor.permisos or {},
            'taller_id': supervisor.taller_id,
            'miembro_id': supervisor.id,
        }

    mecanico_equipo = (
        MiembroTaller.objects
        .filter(usuario=user, rol='mecanico')
        .select_related('taller')
        .first()
    )
    if mecanico_equipo is not None:
        if not mecanico_equipo.activo:
            return {
                'permitido': False,
                'error': 'Tu acceso como mecánico está deshabilitado. Contacta al dueño del taller.',
            }
        return {
            'permitido': True,
            'tipo_proveedor': 'taller',
            'rol_taller': 'mecanico',
            'permisos': None,
            'taller_id': mecanico_equipo.taller_id,
            'miembro_id': mecanico_equipo.id,
        }

    return {
        'permitido': False,
        'error': 'Esta cuenta no es de proveedor. Por favor, utiliza la aplicación de usuarios para iniciar sesión.',
    }


def construir_payload_login_proveedor(user: Usuario, perfil: dict, request=None) -> dict:
    """Rota el Token DRF y construye el payload estándar de login de proveedores."""
    Token.objects.filter(user=user).delete()
    token = Token.objects.create(user=user)

    user_data = {
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'first_name': user.first_name,
        'last_name': user.last_name,
        'telefono': user.telefono,
        'direccion': user.direccion,
        'foto_perfil': user.foto_perfil.url if user.foto_perfil else None,
        'es_mecanico': user.es_mecanico,
        'tipo_proveedor': perfil['tipo_proveedor'],
        'rol_taller': perfil['rol_taller'],
        'taller_id': perfil['taller_id'],
        'miembro_id': perfil['miembro_id'] if perfil['rol_taller'] == 'mecanico' else None,
        'permisos': perfil['permisos'],
    }

    if request is not None:
        acepta_terminos = request.data.get('acepta_terminos') in (True, 'true', 'True', 1, '1')
        if acepta_terminos:
            from mecanimovilapp.apps.usuarios.services.consent import registrar_consentimiento_registro
            registrar_consentimiento_registro(user, canal='app_prov', request=request)

    from mecanimovilapp.apps.usuarios.services.consent import requiere_consentimiento_legal
    from mecanimovilapp.apps.usuarios.legal_constants import LEGAL_DOCS_VERSION

    return {
        'token': token.key,
        'user': user_data,
        'requiere_consentimiento': requiere_consentimiento_legal(user),
        'version_documento_legal': LEGAL_DOCS_VERSION,
    }


class RateLimitExceeded(Exception):
    pass


def solicitar_codigo_acceso(email_raw: str, ip_address: str = '') -> dict:
    """
    Genera y envía un código OTP de 6 dígitos si el correo corresponde a una cuenta
    de proveedor activa. Siempre devuelve la misma respuesta para evitar enumeración.
    """
    email = normalizar_email(email_raw)
    ventana = getattr(settings, 'OTP_RATE_WINDOW_SECONDS', OTP_RATE_WINDOW_SECONDS)
    max_email = getattr(settings, 'OTP_EMAIL_MAX_PER_WINDOW', OTP_EMAIL_MAX_PER_WINDOW)
    max_ip = getattr(settings, 'OTP_IP_MAX_PER_WINDOW', OTP_IP_MAX_PER_WINDOW)
    ttl_min = getattr(settings, 'OTP_TTL_MINUTES', OTP_TTL_MINUTES)
    max_intentos = getattr(settings, 'OTP_MAX_ATTEMPTS', OTP_MAX_ATTEMPTS)

    if ip_address:
        ip_key = f'otp_req:ip:{hashlib.sha256(ip_address.encode()).hexdigest()[:24]}'
        if not _consumir_rate_limit(ip_key, max_ip, ventana):
            raise RateLimitExceeded('Demasiadas solicitudes desde esta dirección. Intenta más tarde.')

    email_key = f'otp_req:email:{hashlib.sha256(email.encode()).hexdigest()[:24]}'
    if not _consumir_rate_limit(email_key, max_email, ventana):
        raise RateLimitExceeded('Demasiadas solicitudes para este correo. Intenta más tarde.')

    user = Usuario.objects.filter(email__iexact=email).order_by('id').first()
    if user is not None:
        perfil = resolver_perfil_proveedor(user)
        if perfil['permitido']:
            codigo = f'{secrets.randbelow(1_000_000):06d}'
            salt = secrets.token_hex(16)
            codigo_hash = _hash_codigo(codigo, salt)
            ahora = timezone.now()
            expira_en = ahora + timedelta(minutes=ttl_min)

            with transaction.atomic():
                CodigoAccesoEmail.objects.filter(
                    email=email,
                    invalidado=False,
                    usado_en__isnull=True,
                ).update(invalidado=True)

                CodigoAccesoEmail.objects.create(
                    email=email,
                    usuario=user,
                    codigo_hash=codigo_hash,
                    salt=salt,
                    max_intentos=max_intentos,
                    expira_en=expira_en,
                    ip_solicitud=ip_address or None,
                )

            enviar_correo_seguro(
                subject='Tu código de acceso a MecaniMóvil',
                message=(
                    f'Hola {user.first_name or user.username},\n\n'
                    f'Tu código de acceso de 6 dígitos es: {codigo}\n\n'
                    f'Este código vence en {ttl_min} minutos y es de un solo uso.\n'
                    'Si no solicitaste este ingreso, puedes ignorar este correo.\n\n'
                    'Equipo MecaniMóvil'
                ),
                recipient_list=[user.email],
            )

    return {
        'detail': RESPUESTA_SOLICITUD_GENERICA,
        'expira_en_segundos': ttl_min * 60,
    }


def verificar_codigo_acceso(email_raw: str, codigo_raw: str, request=None) -> tuple[int, dict]:
    """
    Valida el código OTP de 6 dígitos y entrega el payload de login estándar.
    Devuelve (status_code, data).
    """
    email = normalizar_email(email_raw)
    codigo = (codigo_raw or '').strip()
    if not email or not codigo or not codigo.isdigit() or len(codigo) != 6:
        return 400, {'non_field_errors': ['Ingresa un correo válido y un código de 6 dígitos.']}

    # Límite de verificaciones por correo y por IP (además del límite de intentos por código).
    ventana = getattr(settings, 'OTP_RATE_WINDOW_SECONDS', OTP_RATE_WINDOW_SECONDS)
    ip = obtener_ip_cliente(request)
    if ip:
        ip_key = f'otp_ver:ip:{hashlib.sha256(ip.encode()).hexdigest()[:24]}'
        if not _consumir_rate_limit(ip_key, OTP_VERIFY_IP_MAX_PER_WINDOW, ventana):
            return 429, {'detail': 'Demasiados intentos desde esta dirección. Intenta más tarde.'}
    email_key = f'otp_ver:email:{hashlib.sha256(email.encode()).hexdigest()[:24]}'
    if not _consumir_rate_limit(email_key, OTP_VERIFY_EMAIL_MAX_PER_WINDOW, ventana):
        return 429, {'detail': 'Demasiados intentos para este correo. Intenta más tarde.'}

    ahora = timezone.now()
    error_generico = {'non_field_errors': ['Código inválido o expirado. Solicita uno nuevo.']}

    with transaction.atomic():
        registro = (
            CodigoAccesoEmail.objects
            .select_for_update()
            .filter(email=email, invalidado=False, usado_en__isnull=True)
            .order_by('-creado_en')
            .first()
        )
        if registro is None:
            return 400, error_generico

        if ahora >= registro.expira_en:
            registro.invalidado = True
            registro.save(update_fields=['invalidado'])
            return 400, error_generico

        if registro.intentos >= registro.max_intentos:
            registro.invalidado = True
            registro.save(update_fields=['invalidado'])
            return 400, error_generico

        if not _verificar_hash(codigo, registro.salt, registro.codigo_hash):
            nuevos_intentos = registro.intentos + 1
            registro.intentos = nuevos_intentos
            if nuevos_intentos >= registro.max_intentos:
                registro.invalidado = True
            registro.save(update_fields=['intentos', 'invalidado'])
            return 400, error_generico

        # Marcar como usado de forma atómica (un solo uso)
        actualizado = CodigoAccesoEmail.objects.filter(
            pk=registro.pk,
            usado_en__isnull=True,
            invalidado=False,
        ).update(usado_en=ahora, invalidado=True)
        if actualizado != 1:
            return 400, error_generico

        user = registro.usuario or Usuario.objects.filter(email__iexact=email).order_by('id').first()
        if user is None:
            return 400, error_generico

    # Re-verificar estado del usuario y rol de proveedor (inactivo/bloqueado/deshabilitado)
    perfil = resolver_perfil_proveedor(user)
    if not perfil['permitido']:
        return 403, {'non_field_errors': [perfil['error']]}

    payload = construir_payload_login_proveedor(user, perfil, request=request)
    return 200, payload
