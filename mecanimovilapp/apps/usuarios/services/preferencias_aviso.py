"""Preferencias personales de notificaciones del taller (diseño v7, navegación).

Las preferencias solo afectan el envío push. El centro de notificaciones guarda
todos los avisos aunque el push de ese tipo esté desactivado o en silencio.
"""
from __future__ import annotations

import datetime as dt
import re

CAMPOS_BOOL = (
    'push_operativo',
    'aviso_enlace_abierto',
    'aviso_aprobacion',
    'aviso_solicitud_hora',
    'aviso_trabajo_extra',
    'aviso_pago',
    'aviso_trabajo_asignado',
    'silencio_activo',
    'ocultar_bloqueada',
)
CAMPOS_HORA = ('silencio_desde', 'silencio_hasta')

# Tipos que ve el mecánico del equipo: trabajos asignados y extras de sus órdenes.
TIPOS_MECANICO = (
    'orden_asignada_mecanico',
    'cita_asignada_mecanico',
    'trabajo_extra_aprobado',
    'trabajo_extra_rechazado',
    'extra_aprobado',
    'extra_rechazado',
    'cotizacion_adicional_aprobada',
    'cotizacion_adicional_rechazada',
)

_MONTO = re.compile(r'\$\s?\d[\d.,]*')


def rol_en_taller(user) -> str:
    """mandante, supervisor o mecanico. Sin membresía activa se asume mandante (dueño)."""
    from mecanimovilapp.apps.usuarios.models import MiembroTaller

    miembro = MiembroTaller.objects.filter(usuario=user, activo=True).only('rol').first()
    if miembro and miembro.rol in ('supervisor', 'mecanico'):
        return miembro.rol
    return 'mandante'


def categoria_de_aviso(data) -> str | None:
    tipo = ''
    if isinstance(data, dict):
        tipo = str(data.get('type') or data.get('tipo') or '').lower()
    if not tipo:
        return None
    if 'enlace' in tipo or 'apertura' in tipo or tipo.endswith('_vista'):
        return 'aviso_enlace_abierto'
    if 'extra' in tipo or 'adicional' in tipo:
        return 'aviso_trabajo_extra'
    if 'asignada_mecanico' in tipo or 'asignado_mecanico' in tipo:
        return 'aviso_trabajo_asignado'
    if 'pago' in tipo or 'cobro' in tipo or 'pagad' in tipo:
        return 'aviso_pago'
    if 'hora' in tipo or 'cita' in tipo or 'agenda' in tipo:
        return 'aviso_solicitud_hora'
    if 'acept' in tipo or 'aprob' in tipo or 'rechaz' in tipo:
        return 'aviso_aprobacion'
    return None


def _prefs(user):
    from django.core.exceptions import ObjectDoesNotExist

    try:
        return user.preferencias_notificacion
    except ObjectDoesNotExist:
        return None


def push_permitido_por_tipo(user, data) -> bool:
    prefs = _prefs(user)
    if prefs is None:
        return True
    campo = categoria_de_aviso(data)
    if campo is None:
        return True
    return bool(getattr(prefs, campo, True))


def segundos_hasta_fin_silencio(user, ahora=None) -> int:
    """0 si no hay silencio ahora; si no, segundos hasta que termine."""
    from django.utils import timezone

    prefs = _prefs(user)
    if prefs is None or not getattr(prefs, 'silencio_activo', False):
        return 0
    desde = prefs.silencio_desde
    hasta = prefs.silencio_hasta
    if desde is None or hasta is None or desde == hasta:
        return 0
    local = timezone.localtime(ahora or timezone.now())
    actual = local.time().replace(second=0, microsecond=0)
    if desde < hasta:
        en_silencio = desde <= actual < hasta
    else:
        en_silencio = actual >= desde or actual < hasta
    if not en_silencio:
        return 0
    fin = local.replace(hour=hasta.hour, minute=hasta.minute, second=0, microsecond=0)
    if fin <= local:
        fin = fin + dt.timedelta(days=1)
    return max(1, int((fin - local).total_seconds()))


def nombre_taller_de(user) -> str:
    from mecanimovilapp.apps.usuarios.models import MiembroTaller, Taller

    taller = Taller.objects.filter(usuario=user).only('nombre').first()
    if taller is None:
        miembro = MiembroTaller.objects.filter(usuario=user, activo=True).select_related('taller').first()
        taller = miembro.taller if miembro else None
    return (getattr(taller, 'nombre', '') or '').strip()


def contenido_push_privado(user, title, body):
    prefs = _prefs(user)
    if prefs is None or not getattr(prefs, 'ocultar_bloqueada', False):
        return title, body
    nombre = nombre_taller_de(user)
    return (nombre or 'MecaniMovil'), (f'Tienes una actualización en {nombre}' if nombre else 'Tienes una actualización en tu taller')


def es_aviso_de_mecanico(notificacion) -> bool:
    data = notificacion.data if isinstance(notificacion.data, dict) else {}
    tipo = str(data.get('type') or '').lower()
    return tipo in TIPOS_MECANICO


def ocultar_montos(texto: str) -> str:
    if not texto:
        return texto
    limpio = _MONTO.sub('', texto)
    limpio = re.sub(r'\s{2,}', ' ', limpio)
    return limpio.replace(' .', '.').replace(' ,', ',').strip(' ·-')
