"""Conciliación de cotizaciones estancadas o cerradas fuera de la app (WhatsApp).

Permite:
- Expirar automáticamente cotizaciones sin movimiento tras dias_vencimiento_cotizacion (idempotente).
- Conciliar en 1 toque o por lenguaje natural (realizado_fuera_app, agendado_whatsapp,
  cancelado_cliente, posponer) con registro verificado en BD y caja cuando corresponde.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

DEFAULT_DIAS_ALERTA_CONCILIACION = 3
DEFAULT_DIAS_VENCIMIENTO_COTIZACION = 15
DEFAULT_DIAS_POSPONER = 5

ACCIONES_VALIDAS = frozenset({
    'realizado_fuera_app',
    'agendado_whatsapp',
    'cancelado_cliente',
    'posponer',
})

ESTADOS_CONCILIACION_FINALES = frozenset({
    'realizado_fuera_app',
    'agendado_whatsapp',
    'cancelado_cliente',
    'vencida_sin_cierre',
})


def _norm(texto: str) -> str:
    base = unicodedata.normalize('NFD', (texto or '').lower())
    limpio = ''.join(c for c in base if unicodedata.category(c) != 'Mn')
    return re.sub(r'[^a-z0-9]+', ' ', limpio).strip()


def _solo_alnum(texto: str) -> str:
    return re.sub(r'[^a-z0-9]', '', _norm(texto))


def _digitos(texto: str) -> str:
    return re.sub(r'\D', '', texto or '')


def _clp(valor: Any) -> str:
    try:
        n = int(round(float(valor or 0)))
    except (TypeError, ValueError):
        n = 0
    return f'${n:,}'.replace(',', '.')


def obtener_umbrales_conciliacion(taller) -> tuple[int, int]:
    """Devuelve (dias_alerta_conciliacion, dias_vencimiento_cotizacion) para un taller."""
    from mecanimovilapp.apps.agente_ia.models import TallerAgenteConfig

    cfg = (
        TallerAgenteConfig.objects.filter(taller=taller)
        .only('dias_alerta_conciliacion', 'dias_vencimiento_cotizacion')
        .first()
    )
    dias_alerta = int(getattr(cfg, 'dias_alerta_conciliacion', None) or DEFAULT_DIAS_ALERTA_CONCILIACION)
    dias_venc = int(getattr(cfg, 'dias_vencimiento_cotizacion', None) or DEFAULT_DIAS_VENCIMIENTO_COTIZACION)
    dias_alerta = max(1, min(60, dias_alerta))
    dias_venc = max(dias_alerta + 1, min(180, dias_venc))
    return dias_alerta, dias_venc


def expirar_cotizaciones_estancadas(taller=None) -> dict[str, Any]:
    """Marca como vencida_sin_cierre (idempotente) las cotizaciones abiertas sin movimiento.

    Si taller es None, procesa todos los talleres con cotizaciones abiertas.
    Respeta pospuesto_hasta si sigue vigente.
    """
    from mecanimovilapp.apps.agente_ia.models import ConciliacionCotizacion
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal
    from mecanimovilapp.apps.usuarios.models import Taller

    ahora = timezone.now()
    if taller is not None:
        talleres = [taller]
    else:
        taller_ids = list(
            CotizacionCanal.objects.filter(estado__in=('enviada', 'borrador'))
            .values_list('taller_id', flat=True)
            .distinct()
        )
        talleres = list(Taller.objects.filter(id__in=taller_ids))

    expiradas_ids: list[int] = []

    for t in talleres:
        _, dias_venc = obtener_umbrales_conciliacion(t)
        limite = ahora - timedelta(days=dias_venc)

        candidatas = list(
            CotizacionCanal.objects.filter(
                taller=t,
                estado__in=('enviada', 'borrador'),
                actualizado_en__lte=limite,
            ).select_related('conciliacion')
        )
        for cot in candidatas:
            concil = getattr(cot, 'conciliacion', None)
            if concil is not None:
                if concil.estado in ESTADOS_CONCILIACION_FINALES:
                    continue
                if concil.estado == ConciliacionCotizacion.ESTADO_POSPUESTO and concil.pospuesto_hasta and concil.pospuesto_hasta > ahora:
                    continue

            with transaction.atomic():
                ConciliacionCotizacion.objects.update_or_create(
                    cotizacion=cot,
                    defaults={
                        'taller': t,
                        'estado': ConciliacionCotizacion.ESTADO_VENCIDA_SIN_CIERRE,
                        'pospuesto_hasta': None,
                        'motivo_cierre': f'Sin respuesta ni cierre tras {dias_venc} días.',
                        'canal_cierre': ConciliacionCotizacion.CANAL_APP,
                        'conciliada_en': ahora,
                    },
                )
                CotizacionCanal.objects.filter(pk=cot.pk).update(estado='expirada')
                expiradas_ids.append(cot.id)

    return {
        'ok': True,
        'expiradas': len(expiradas_ids),
        'cotizacion_ids': expiradas_ids,
    }


def _resolver_usuario_creador(taller, cot, usuario):
    if usuario is not None and getattr(usuario, 'is_authenticated', False):
        return usuario
    if getattr(cot, 'creado_por', None) is not None:
        return cot.creado_por
    return getattr(taller, 'usuario', None)


def _parsear_fecha(valor: str) -> date | None:
    raw = (valor or '').strip()
    if not raw:
        return None
    for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y'):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _parsear_hora(valor: str) -> time | None:
    raw = (valor or '').strip()
    if not raw:
        return None
    for fmt in ('%H:%M', '%H:%M:%S'):
        try:
            return datetime.strptime(raw, fmt).time()
        except ValueError:
            continue
    return None


def _crear_cita_desde_cotizacion(
    *,
    taller,
    cot,
    creador,
    fecha_servicio: date,
    hora_servicio: time,
    estado_cita: str,
    monto_cobro_clp: int | None = None,
    ahora=None,
):
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CitaAgendaPersonalDetalle

    ahora = ahora or timezone.now()
    existente = CitaAgendaPersonal.objects.filter(
        taller=taller,
        cotizacion_canal_origen=cot,
    ).order_by('-fecha_creacion').first()

    tipo_srv = 'domicilio' if (cot.modalidad or '') == 'domicilio' else 'taller'
    duracion = int(cot.duracion_minutos_estimada or 60)

    if existente is not None:
        cita = existente
        cita.fecha_servicio = fecha_servicio
        cita.hora_servicio = hora_servicio
        cita.estado = estado_cita
        if estado_cita == 'cerrada':
            cita.cerrada_en = cita.cerrada_en or ahora
        if monto_cobro_clp is not None and monto_cobro_clp > 0:
            cita.cobro_estado = CitaAgendaPersonal.COBRO_ANOTADO
            cita.cobro_medio = 'whatsapp_externo'
            cita.cobro_monto_clp = Decimal(int(monto_cobro_clp))
            cita.cobro_anotado_en = cita.cobro_anotado_en or ahora
        cita.save()
        return cita

    if creador is None:
        return None

    cita = CitaAgendaPersonal.objects.create(
        taller=taller,
        conversation_origen=cot.conversation,
        cotizacion_canal_origen=cot,
        numero_publico=(cot.numero_publico or '')[:16],
        fecha_servicio=fecha_servicio,
        hora_servicio=hora_servicio,
        duracion_minutos=duracion,
        tipo_servicio=tipo_srv,
        estado=estado_cita,
        cerrada_en=ahora if estado_cita == 'cerrada' else None,
        cobro_estado=CitaAgendaPersonal.COBRO_ANOTADO if (monto_cobro_clp and monto_cobro_clp > 0) else CitaAgendaPersonal.COBRO_PENDIENTE,
        cobro_medio='whatsapp_externo' if (monto_cobro_clp and monto_cobro_clp > 0) else '',
        cobro_monto_clp=Decimal(int(monto_cobro_clp)) if (monto_cobro_clp and monto_cobro_clp > 0) else None,
        cobro_anotado_en=ahora if (monto_cobro_clp and monto_cobro_clp > 0) else None,
        creado_por=creador,
    )
    precio_ref = monto_cobro_clp if (monto_cobro_clp and monto_cobro_clp > 0) else int(round(float(cot.total_clp or 0)))
    CitaAgendaPersonalDetalle.objects.create(
        cita=cita,
        cliente_nombre=(cot.cliente_nombre or 'Cliente WhatsApp')[:200],
        cliente_telefono=(cot.cliente_telefono or '')[:20],
        direccion=(cot.direccion_servicio or '')[:500],
        vehiculo_marca=(cot.vehiculo_marca or '')[:100],
        vehiculo_modelo=(cot.vehiculo_modelo or '')[:100],
        vehiculo_patente=(cot.vehiculo_patente or '')[:20],
        vehiculo_anio=cot.vehiculo_anio,
        vehiculo_cilindraje=(cot.vehiculo_cilindraje or '')[:30],
        servicio_nombre=(cot.servicio_nombre or 'Servicio cotizado')[:255],
        descripcion=(cot.descripcion_problema or '')[:500],
        precio_referencia=Decimal(int(precio_ref)) if precio_ref > 0 else None,
    )
    return cita


def _registrar_caja_conciliacion(*, taller, usuario, cita, cot, monto_clp: int, motivo: str) -> str:
    """Registra movimiento manual en CobroTaller si el monto > 0 y existe cita ancla."""
    if not cita or not monto_clp or monto_clp <= 0:
        return ''
    try:
        from mecanimovilapp.apps.ordenes.models_caja import CobroTaller
        from mecanimovilapp.apps.ordenes.services.caja_taller import registrar_manual

        mov, _ = registrar_manual(
            taller=taller,
            usuario=usuario,
            ancla_tipo=CobroTaller.ANCLA_CITA,
            ancla_id=str(cita.id),
            tipo=CobroTaller.TIPO_ENTRADA,
            monto_clp=int(monto_clp),
            fecha_valor=timezone.now(),
            idempotency_key=f'conciliacion-cot-{cot.id}',
            motivo=motivo or f'Servicio realizado fuera de app (Cotización #{cot.id} vía WhatsApp)',
            confirmar_sobrepago=True,
        )
        return str(mov.id)
    except Exception as exc:
        logger.warning('No se pudo registrar cobro en caja para cotización #%s: %s', cot.id, exc)
        return ''


def conciliar_cotizacion(
    taller,
    cotizacion_id: int,
    *,
    accion: str,
    usuario=None,
    monto_real_clp: Any = None,
    fecha_cita: str = '',
    hora_cita: str = '',
    motivo: str = '',
    dias_posponer: Any = DEFAULT_DIAS_POSPONER,
    hilo=None,
) -> dict[str, Any]:
    """Ejecuta una acción de conciliación sobre una CotizacionCanal acotada al taller."""
    from mecanimovilapp.apps.agente_ia.models import AgenteDuenoAccionLog, ConciliacionCotizacion
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal

    accion_norm = (accion or '').strip().lower()
    if accion_norm not in ACCIONES_VALIDAS:
        return {
            'ok': False,
            'status': 400,
            'error': f'Acción inválida: "{accion}". Usa: {", ".join(sorted(ACCIONES_VALIDAS))}.',
        }

    cot = (
        CotizacionCanal.objects.filter(taller=taller, id=cotizacion_id)
        .select_related('conciliacion', 'creado_por', 'conversation')
        .first()
    )
    if cot is None:
        return {
            'ok': False,
            'status': 404,
            'error': 'Cotización no encontrada en este taller.',
        }

    ahora = timezone.now()
    creador = _resolver_usuario_creador(taller, cot, usuario)
    concil_prev = getattr(cot, 'conciliacion', None)
    antes = {
        'cotizacion_estado': cot.estado,
        'conciliacion_estado': concil_prev.estado if concil_prev else 'pendiente',
        'total_clp': int(round(float(cot.total_clp or 0))),
    }

    motivo_limpio = (motivo or '').strip()[:255]
    vehiculo_txt = ' '.join(
        p for p in [cot.vehiculo_marca, cot.vehiculo_modelo, cot.vehiculo_patente] if p
    ).strip() or 'vehículo sin detalle'
    cliente_txt = cot.cliente_nombre or 'Cliente'

    # --- 1) AGENDADO POR WHATSAPP ---
    if accion_norm == 'agendado_whatsapp':
        f_parsed = _parsear_fecha(fecha_cita)
        h_parsed = _parsear_hora(hora_cita)
        if not f_parsed or not h_parsed:
            return {
                'ok': True,
                'requiere_fecha_hora': True,
                'cotizacion_id': cot.id,
                'accion': accion_norm,
                'cliente': cliente_txt,
                'vehiculo': vehiculo_txt,
                'patente': cot.vehiculo_patente or '',
                'servicio': cot.servicio_nombre or '',
                'mensaje': (
                    f'Para agendar la cotización #{cot.id} de {cliente_txt} ({vehiculo_txt}), '
                    'indica la fecha (YYYY-MM-DD) y hora (HH:MM) acordadas por WhatsApp.'
                ),
            }

        with transaction.atomic():
            cot.estado = 'aceptada'
            cot.aceptada_en = cot.aceptada_en or ahora
            cot.save(update_fields=['estado', 'aceptada_en', 'actualizado_en'])

            cita = _crear_cita_desde_cotizacion(
                taller=taller,
                cot=cot,
                creador=creador,
                fecha_servicio=f_parsed,
                hora_servicio=h_parsed,
                estado_cita='activa',
                ahora=ahora,
            )
            concil, _ = ConciliacionCotizacion.objects.update_or_create(
                cotizacion=cot,
                defaults={
                    'taller': taller,
                    'estado': ConciliacionCotizacion.ESTADO_AGENDADO_WHATSAPP,
                    'pospuesto_hasta': None,
                    'motivo_cierre': motivo_limpio or 'Agendado directamente por WhatsApp.',
                    'canal_cierre': ConciliacionCotizacion.CANAL_WHATSAPP_EXTERNO,
                    'cita_creada': cita,
                    'conciliada_en': ahora,
                    'conciliada_por': creador,
                },
            )
            evidencia = (
                f'Verificado en BD: Cotización #{cot.id} marcada como aceptada (agendado_whatsapp) '
                f'y cita #{cita.id if cita else "N/A"} creada para {f_parsed.isoformat()} {h_parsed.strftime("%H:%M")}.'
            )
            log = AgenteDuenoAccionLog.objects.create(
                taller=taller,
                hilo=hilo,
                usuario=creador,
                tipo_accion='conciliar',
                entidad='cotizacion_canal',
                entidad_id=str(cot.id),
                titulo=f'Cotización #{cot.id} agendada vía WhatsApp',
                resumen=f'{cliente_txt} ({vehiculo_txt}) agendado para {f_parsed.isoformat()} {h_parsed.strftime("%H:%M")}.',
                antes=antes,
                despues={
                    'cotizacion_estado': cot.estado,
                    'conciliacion_estado': concil.estado,
                    'cita_id': cita.id if cita else None,
                    'fecha_cita': f_parsed.isoformat(),
                    'hora_cita': h_parsed.strftime('%H:%M'),
                },
                verificado_en_bd=True,
                evidencia_verificacion=evidencia,
            )

        return {
            'ok': True,
            'requiere_fecha_hora': False,
            'cotizacion_id': cot.id,
            'accion': accion_norm,
            'estado_conciliacion': concil.estado,
            'estado_cotizacion': cot.estado,
            'cita_id': cita.id if cita else None,
            'fecha_cita': f_parsed.isoformat(),
            'hora_cita': h_parsed.strftime('%H:%M'),
            'accion_log_id': log.id,
            'evidencia_verificacion': evidencia,
            'mensaje': f'Listo: cotización #{cot.id} de {cliente_txt} marcada como agendada por WhatsApp para el {f_parsed.isoformat()} a las {h_parsed.strftime("%H:%M")}.',
        }

    # --- 2) REALIZADO FUERA DE LA APP ---
    if accion_norm == 'realizado_fuera_app':
        try:
            monto_input = int(round(float(monto_real_clp))) if monto_real_clp not in (None, '') else None
        except (TypeError, ValueError):
            monto_input = None
        monto_final = monto_input if (monto_input is not None and monto_input > 0) else int(round(float(cot.total_clp or 0)))

        with transaction.atomic():
            cot.estado = 'aceptada'
            cot.aceptada_en = cot.aceptada_en or ahora
            cot.save(update_fields=['estado', 'aceptada_en', 'actualizado_en'])

            local_now = timezone.localtime(ahora)
            cita = _crear_cita_desde_cotizacion(
                taller=taller,
                cot=cot,
                creador=creador,
                fecha_servicio=local_now.date(),
                hora_servicio=local_now.time().replace(second=0, microsecond=0),
                estado_cita='cerrada',
                monto_cobro_clp=monto_final if monto_final > 0 else None,
                ahora=ahora,
            )
            cobro_id = _registrar_caja_conciliacion(
                taller=taller,
                usuario=creador,
                cita=cita,
                cot=cot,
                monto_clp=monto_final,
                motivo=motivo_limpio or f'Servicio realizado fuera de app (WhatsApp) — Cotización #{cot.id}',
            )
            concil, _ = ConciliacionCotizacion.objects.update_or_create(
                cotizacion=cot,
                defaults={
                    'taller': taller,
                    'estado': ConciliacionCotizacion.ESTADO_REALIZADO_FUERA_APP,
                    'pospuesto_hasta': None,
                    'monto_real_clp': monto_final if monto_final > 0 else None,
                    'motivo_cierre': motivo_limpio or 'Servicio concretado fuera de la app (WhatsApp).',
                    'canal_cierre': ConciliacionCotizacion.CANAL_WHATSAPP_EXTERNO,
                    'cita_creada': cita,
                    'cobro_caja_id': cobro_id,
                    'conciliada_en': ahora,
                    'conciliada_por': creador,
                },
            )
            evidencia = (
                f'Verificado en BD: Cotización #{cot.id} conciliada como realizado_fuera_app '
                f'por {_clp(monto_final)}'
                + (f', cita cerrada #{cita.id}' if cita else '')
                + (f', movimiento en caja {cobro_id}' if cobro_id else '')
                + '.'
            )
            log = AgenteDuenoAccionLog.objects.create(
                taller=taller,
                hilo=hilo,
                usuario=creador,
                tipo_accion='conciliar',
                entidad='cotizacion_canal',
                entidad_id=str(cot.id),
                titulo=f'Cotización #{cot.id} realizada fuera de la app',
                resumen=f'{cliente_txt} ({vehiculo_txt}) cerrada como realizada por {_clp(monto_final)}.',
                antes=antes,
                despues={
                    'cotizacion_estado': cot.estado,
                    'conciliacion_estado': concil.estado,
                    'monto_real_clp': monto_final,
                    'cita_id': cita.id if cita else None,
                    'cobro_caja_id': cobro_id,
                },
                verificado_en_bd=True,
                evidencia_verificacion=evidencia,
            )

        return {
            'ok': True,
            'cotizacion_id': cot.id,
            'accion': accion_norm,
            'estado_conciliacion': concil.estado,
            'estado_cotizacion': cot.estado,
            'monto_real_clp': monto_final,
            'cita_id': cita.id if cita else None,
            'cobro_caja_id': cobro_id,
            'accion_log_id': log.id,
            'evidencia_verificacion': evidencia,
            'mensaje': (
                f'Listo: cotización #{cot.id} de {cliente_txt} marcada como realizada por {_clp(monto_final)}'
                + (' y sumada a caja.' if cobro_id else '.')
            ),
        }

    # --- 3) CANCELADO / NO CONCRETÓ ---
    if accion_norm == 'cancelado_cliente':
        with transaction.atomic():
            cot.estado = 'cancelada'
            cot.save(update_fields=['estado', 'actualizado_en'])

            concil, _ = ConciliacionCotizacion.objects.update_or_create(
                cotizacion=cot,
                defaults={
                    'taller': taller,
                    'estado': ConciliacionCotizacion.ESTADO_CANCELADO_CLIENTE,
                    'pospuesto_hasta': None,
                    'motivo_cierre': motivo_limpio or 'Cliente no concretó o canceló por WhatsApp.',
                    'canal_cierre': ConciliacionCotizacion.CANAL_WHATSAPP_EXTERNO,
                    'conciliada_en': ahora,
                    'conciliada_por': creador,
                },
            )
            evidencia = (
                f'Verificado en BD: Cotización #{cot.id} marcada como cancelada (cancelado_cliente) '
                f'y retirada del embudo activo.'
            )
            log = AgenteDuenoAccionLog.objects.create(
                taller=taller,
                hilo=hilo,
                usuario=creador,
                tipo_accion='conciliar',
                entidad='cotizacion_canal',
                entidad_id=str(cot.id),
                titulo=f'Cotización #{cot.id} cerrada como no concretada',
                resumen=f'{cliente_txt} ({vehiculo_txt}) marcada como cancelada/no concretada.',
                antes=antes,
                despues={
                    'cotizacion_estado': cot.estado,
                    'conciliacion_estado': concil.estado,
                    'motivo_cierre': concil.motivo_cierre,
                },
                verificado_en_bd=True,
                evidencia_verificacion=evidencia,
            )

        return {
            'ok': True,
            'cotizacion_id': cot.id,
            'accion': accion_norm,
            'estado_conciliacion': concil.estado,
            'estado_cotizacion': cot.estado,
            'accion_log_id': log.id,
            'evidencia_verificacion': evidencia,
            'mensaje': f'Listo: cotización #{cot.id} de {cliente_txt} cerrada como no concretada y retirada de pendientes.',
        }

    # --- 4) POSPONER ---
    try:
        dias = int(dias_posponer or DEFAULT_DIAS_POSPONER)
    except (TypeError, ValueError):
        dias = DEFAULT_DIAS_POSPONER
    dias = max(1, min(30, dias))
    hasta = ahora + timedelta(days=dias)

    with transaction.atomic():
        concil, _ = ConciliacionCotizacion.objects.update_or_create(
            cotizacion=cot,
            defaults={
                'taller': taller,
                'estado': ConciliacionCotizacion.ESTADO_POSPUESTO,
                'pospuesto_hasta': hasta,
                'motivo_cierre': motivo_limpio or f'Pospuesta {dias} días por el taller.',
                'canal_cierre': ConciliacionCotizacion.CANAL_APP,
                'conciliada_en': ahora,
                'conciliada_por': creador,
            },
        )
        evidencia = (
            f'Verificado en BD: Cotización #{cot.id} pospuesta por {dias} días '
            f'hasta {hasta.date().isoformat()}.'
        )
        log = AgenteDuenoAccionLog.objects.create(
            taller=taller,
            hilo=hilo,
            usuario=creador,
            tipo_accion='conciliar',
            entidad='cotizacion_canal',
            entidad_id=str(cot.id),
            titulo=f'Cotización #{cot.id} pospuesta {dias} días',
            resumen=f'Seguimiento de {cliente_txt} ({vehiculo_txt}) pospuesto hasta {hasta.date().isoformat()}.',
            antes=antes,
            despues={
                'cotizacion_estado': cot.estado,
                'conciliacion_estado': concil.estado,
                'pospuesto_hasta': hasta.isoformat(),
            },
            verificado_en_bd=True,
            evidencia_verificacion=evidencia,
        )

    return {
        'ok': True,
        'cotizacion_id': cot.id,
        'accion': accion_norm,
        'estado_conciliacion': concil.estado,
        'estado_cotizacion': cot.estado,
        'pospuesto_hasta': hasta.isoformat(),
        'accion_log_id': log.id,
        'evidencia_verificacion': evidencia,
        'mensaje': f'Listo: recordatorio de cotización #{cot.id} ({cliente_txt}) pospuesto por {dias} días.',
    }


def conciliar_cotizacion_taller(
    taller,
    user,
    *,
    accion: str = '',
    cotizacion_id: Any = None,
    patente: str = '',
    cliente: str = '',
    telefono: str = '',
    monto_real_clp: Any = None,
    fecha_cita: str = '',
    hora_cita: str = '',
    motivo: str = '',
    dias_posponer: Any = DEFAULT_DIAS_POSPONER,
    hilo=None,
) -> dict[str, Any]:
    """Herramienta del Agente del taller para localizar y conciliar una cotización desde texto/WhatsApp."""
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal

    if cotizacion_id not in (None, ''):
        try:
            cid = int(cotizacion_id)
        except (TypeError, ValueError):
            return {'ok': False, 'error': 'cotizacion_id debe ser un número entero.'}
        return conciliar_cotizacion(
            taller,
            cid,
            accion=accion,
            usuario=user,
            monto_real_clp=monto_real_clp,
            fecha_cita=fecha_cita,
            hora_cita=hora_cita,
            motivo=motivo,
            dias_posponer=dias_posponer,
            hilo=hilo,
        )

    pat_q = _solo_alnum(patente)
    cli_q = _norm(cliente)
    tel_q = _digitos(telefono)[-8:] if _digitos(telefono) else ''

    if not pat_q and not cli_q and not tel_q:
        return {
            'ok': False,
            'error': 'Indica cotizacion_id, patente, nombre de cliente o teléfono para ubicar la cotización.',
        }

    ahora = timezone.now()
    desde = ahora - timedelta(days=90)
    qs = list(
        CotizacionCanal.objects.filter(
            taller=taller,
            estado__in=('enviada', 'borrador', 'expirada'),
            creado_en__gte=desde,
        )
        .select_related('conciliacion')
        .order_by('-actualizado_en')[:100]
    )

    coincidencias = []
    for c in qs:
        concil = getattr(c, 'conciliacion', None)
        if concil and concil.estado in ('realizado_fuera_app', 'agendado_whatsapp', 'cancelado_cliente'):
            continue

        score = 0
        if pat_q and _solo_alnum(c.vehiculo_patente) == pat_q:
            score += 10
        if tel_q and _digitos(c.cliente_telefono).endswith(tel_q):
            score += 8
        if cli_q and cli_q in _norm(c.cliente_nombre):
            score += 5
        if score > 0:
            coincidencias.append((score, c))

    if not coincidencias:
        return {
            'ok': False,
            'encontradas': 0,
            'mensaje': 'No encontré ninguna cotización abierta o reciente que coincida con esos datos en este taller.',
        }

    coincidencias.sort(key=lambda item: (item[0], item[1].actualizado_en), reverse=True)
    top_score = coincidencias[0][0]
    mejores = [c for sc, c in coincidencias if sc == top_score]

    if len(mejores) > 1:
        return {
            'ok': False,
            'requiere_desambiguacion': True,
            'encontradas': len(mejores),
            'candidatas': [
                {
                    'cotizacion_id': c.id,
                    'cliente': c.cliente_nombre or 'Cliente',
                    'patente': c.vehiculo_patente or '',
                    'vehiculo': f'{c.vehiculo_marca} {c.vehiculo_modelo}'.strip(),
                    'servicio': c.servicio_nombre or '',
                    'monto_clp': int(round(float(c.total_clp or 0))),
                    'estado': c.estado,
                }
                for c in mejores[:5]
            ],
            'mensaje': f'Encontré {len(mejores)} cotizaciones posibles. Indica el ID de la cotización que quieres conciliar.',
        }

    elegida = mejores[0]
    if not accion or accion.strip().lower() not in ACCIONES_VALIDAS:
        return {
            'ok': True,
            'requiere_accion': True,
            'cotizacion': {
                'cotizacion_id': elegida.id,
                'cliente': elegida.cliente_nombre or 'Cliente',
                'patente': elegida.vehiculo_patente or '',
                'vehiculo': f'{elegida.vehiculo_marca} {elegida.vehiculo_modelo}'.strip(),
                'servicio': elegida.servicio_nombre or '',
                'monto_clp': int(round(float(elegida.total_clp or 0))),
            },
            'mensaje': 'Indica qué ocurrió: realizado_fuera_app, agendado_whatsapp, cancelado_cliente o posponer.',
        }

    return conciliar_cotizacion(
        taller,
        elegida.id,
        accion=accion,
        usuario=user,
        monto_real_clp=monto_real_clp,
        fecha_cita=fecha_cita,
        hora_cita=hora_cita,
        motivo=motivo,
        dias_posponer=dias_posponer,
        hilo=hilo,
    )
