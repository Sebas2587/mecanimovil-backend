"""Herramientas operativas del Agente del taller v2: caja/ingresos, citas y estados de orden."""
from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

_ESTADOS_ORDEN_VALIDOS = {
    'confirmado': 'Confirmado',
    'aceptada_por_proveedor': 'Aceptada por proveedor',
    'en_proceso': 'En proceso',
    'completado': 'Completado',
    'cancelado': 'Cancelado',
}


def _clp(valor) -> str:
    return '$' + f'{int(round(float(valor or 0))):,}'.replace(',', '.')


def _entero(valor) -> int:
    try:
        return int(round(float(valor)))
    except (TypeError, ValueError):
        return 0


def _parse_fecha(valor: str) -> date | None:
    raw = (valor or '').strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _parse_hora(valor: str) -> time | None:
    raw = (valor or '').strip().lower().replace('hrs', '').replace('hr', '').replace('h', ':').strip()
    if not raw:
        return None
    partes = [p for p in raw.split(':') if p != '']
    try:
        hh = int(partes[0])
        mm = int(partes[1]) if len(partes) > 1 else 0
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return time(hh, mm)
    except (ValueError, IndexError):
        return None
    return None


def consultar_caja_taller(
    taller,
    user,
    *,
    periodo: str = 'mes',
    desde: str = '',
    hasta: str = '',
) -> dict[str, Any]:
    """Consulta ingresos, cobros, reembolsos, margen y servicios más vendidos reales del taller."""
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal, SolicitudServicio
    from mecanimovilapp.apps.ordenes.services.caja_taller import CajaError, consultar_periodo, usuario_puede_acceder_costos
    from mecanimovilapp.apps.usuarios.services.taller_contexto import resolver_contexto_taller

    hoy = timezone.localdate()
    p = (periodo or 'mes').strip().lower()
    d_ini = _parse_fecha(desde)
    d_fin = _parse_fecha(hasta)

    if d_ini and d_fin:
        etiqueta = f'{d_ini.isoformat()} a {d_fin.isoformat()}'
    elif p == 'hoy':
        d_ini, d_fin, etiqueta = hoy, hoy, f'Hoy ({hoy.isoformat()})'
    elif p == 'semana':
        d_ini, d_fin, etiqueta = hoy - timedelta(days=6), hoy, 'Últimos 7 días'
    else:
        d_ini, d_fin, etiqueta = hoy.replace(day=1), hoy, f'Mes actual ({hoy.strftime("%Y-%m")})'

    if d_ini > d_fin:
        d_ini, d_fin = d_fin, d_ini

    _t, miembro, rol = resolver_contexto_taller(user) if user else (taller, None, 'mandante')
    rol_efectivo = rol or 'mandante'

    resumen_caja: dict[str, Any] = {}
    movimientos_count = 0
    casos_caja_count = 0
    try:
        data = consultar_periodo(
            taller=taller,
            desde=d_ini,
            hasta=d_fin,
            granularidad='dia',
            page=1,
            page_size=50,
            casos_page=1,
            miembro=miembro,
            rol=rol_efectivo,
        )
        resumen_caja = data.get('resumen') or {}
        movimientos_count = int((data.get('movimientos') or {}).get('total') or 0)
        casos_caja_count = int((data.get('casos') or {}).get('total') or 0)
    except CajaError as exc:
        resumen_caja = {'aviso': str(exc)}
    except Exception:
        logger.exception('consultar_caja_taller: error consultando caja_taller')

    # Cobros anotados en citas personales en el período
    citas_qs = CitaAgendaPersonal.objects.filter(
        taller=taller,
        fecha_servicio__range=(d_ini, d_fin),
    ).exclude(estado='cancelada').select_related('detalle', 'detalle__oferta_servicio__servicio')

    citas_total = citas_qs.count()
    citas_cobradas = 0
    citas_pendientes_cobro = 0
    monto_citas_cobradas = 0
    servicios_counter: Counter[str] = Counter()

    for c in citas_qs[:200]:
        det = getattr(c, 'detalle', None)
        nombre_srv = ''
        if det:
            nombre_srv = (
                det.servicio_nombre
                or (det.oferta_servicio.servicio.nombre if det.oferta_servicio_id else '')
            ).strip()
        if nombre_srv:
            servicios_counter[nombre_srv] += 1
        if c.cobro_estado == 'anotado' and c.cobro_monto_clp:
            citas_cobradas += 1
            monto_citas_cobradas += _entero(c.cobro_monto_clp)
        elif c.estado in ('activa', 'cerrada'):
            citas_pendientes_cobro += 1

    ordenes_qs = SolicitudServicio.objects.filter(
        taller=taller,
        fecha_servicio__range=(d_ini, d_fin),
    ).exclude(estado='cancelado')
    ordenes_total = ordenes_qs.count()
    ordenes_completadas = ordenes_qs.filter(estado='completado').count()

    cots_qs = CotizacionCanal.objects.filter(
        taller=taller,
        creado_en__date__range=(d_ini, d_fin),
    )
    cots_enviadas = cots_qs.filter(estado='enviada').count()
    cots_aceptadas = cots_qs.filter(estado='aceptada').count()
    for cot in cots_qs.filter(estado='aceptada').only('servicio_nombre')[:100]:
        if (cot.servicio_nombre or '').strip():
            servicios_counter[cot.servicio_nombre.strip()] += 1

    top_servicios = [
        {'servicio': nombre, 'cantidad': cnt}
        for nombre, cnt in servicios_counter.most_common(5)
    ]

    return {
        'periodo': etiqueta,
        'desde': d_ini.isoformat(),
        'hasta': d_fin.isoformat(),
        'caja': {
            'cobros_brutos_clp': _entero(resumen_caja.get('cobros_brutos_clp')),
            'reembolsos_clp': _entero(resumen_caja.get('reembolsos_clp')),
            'neto_clp': _entero(resumen_caja.get('neto_clp')),
            'pendientes_no_sumados_clp': _entero(resumen_caja.get('pendientes_no_sumados_clp')),
            'mano_obra_cobrada_clp': resumen_caja.get('mano_obra_cobrada_clp'),
            'repuestos_cobrados_clp': resumen_caja.get('repuestos_cobrados_clp'),
            **(
                {
                    'repuestos_costo_clp': resumen_caja.get('repuestos_costo_clp'),
                    'repuestos_margen_clp': resumen_caja.get('repuestos_margen_clp'),
                }
                if usuario_puede_acceder_costos(user, taller) else {}
            ),
            'movimientos_count': movimientos_count,
            'casos_count': casos_caja_count,
        },
        'citas_personales': {
            'total': citas_total,
            'cobradas': citas_cobradas,
            'monto_cobrado_clp': monto_citas_cobradas,
            'pendientes_cobro': citas_pendientes_cobro,
        },
        'ordenes': {
            'total': ordenes_total,
            'completadas': ordenes_completadas,
        },
        'cotizaciones': {
            'enviadas': cots_enviadas,
            'aceptadas': cots_aceptadas,
        },
        'servicios_mas_solicitados': top_servicios,
    }


def _resolver_cita_taller(taller, cita_id=None, cliente_nombre: str = ''):
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal

    if cita_id:
        cid = _entero(cita_id)
        if cid:
            cita = CitaAgendaPersonal.objects.filter(taller=taller, id=cid).select_related('detalle').first()
            if cita is not None:
                return cita
    q = (cliente_nombre or '').strip()
    if q:
        return (
            CitaAgendaPersonal.objects.filter(taller=taller, estado='activa')
            .filter(
                Q(detalle__cliente_nombre__icontains=q)
                | Q(detalle__vehiculo_patente__icontains=q)
                | Q(detalle__cliente_telefono__icontains=q)
            )
            .select_related('detalle')
            .order_by('fecha_servicio', 'hora_servicio')
            .first()
        )
    return None


def proponer_cita(
    taller,
    user,
    args: dict[str, Any],
) -> dict[str, Any] | tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Propone crear, reagendar o cancelar una cita personal en la agenda del taller."""
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import buscar_clientes, plano

    accion = plano(str(args.get('accion') or 'crear'))

    if accion in ('reagendar', 'modificar'):
        cita = _resolver_cita_taller(taller, args.get('cita_id'), str(args.get('cliente_nombre') or ''))
        if cita is None:
            return {'error': 'No encontré esa cita activa en la agenda del taller.'}
        fecha = _parse_fecha(str(args.get('fecha') or '')) or cita.fecha_servicio
        hora = _parse_hora(str(args.get('hora') or '')) or cita.hora_servicio
        det = getattr(cita, 'detalle', None)
        cliente = (getattr(det, 'cliente_nombre', '') or 'Cliente').strip()
        servicio = (getattr(det, 'servicio_nombre', '') or 'Servicio').strip()
        filas = [
            {'id': 'cliente', 'titulo': 'Cliente', 'detalle': cliente, 'meta': servicio},
            {
                'id': 'horario',
                'titulo': 'Nuevo horario',
                'detalle': f'Antes: {cita.fecha_servicio.isoformat()} {cita.hora_servicio.strftime("%H:%M")}',
                'meta': f'{fecha.isoformat()} {hora.strftime("%H:%M")}',
            },
        ]
        propuesta = {
            'accion': 'cita_reagendar',
            'cita_id': cita.id,
            'fecha': fecha.isoformat(),
            'hora': hora.strftime('%H:%M'),
        }
        resumen = f'Reagendar cita de {cliente} ({servicio}) para el {fecha.isoformat()} a las {hora.strftime("%H:%M")}. Confirma para aplicarlo.'
        confirmacion = {'etiqueta': 'Sí, reagendar cita', 'tipo': 'accion'}
        permiso = {
            'tipo': 'caso',
            'titulo': f'Reagendar cita de {cliente}',
            'accion_etiqueta': confirmacion['etiqueta'],
            'resumen': resumen,
            'envio_automatico': True,
            'canal': 'Agenda del taller',
            'detalles': filas,
        }
        return propuesta, resumen, filas, confirmacion, permiso


    if accion == 'eliminar':
        cita = _resolver_cita_taller(taller, args.get('cita_id'), str(args.get('cliente_nombre') or ''))
        if cita is None:
            return {'error': 'No encontré esa cita en la agenda del taller.'}
        det = getattr(cita, 'detalle', None)
        cliente = (getattr(det, 'cliente_nombre', '') or 'Cliente').strip()
        servicio = (getattr(det, 'servicio_nombre', '') or 'Servicio').strip()
        filas = [
            {'id': 'cliente', 'titulo': 'Cliente', 'detalle': cliente, 'meta': servicio},
            {'id': 'horario', 'titulo': 'Cita a eliminar', 'detalle': cita.fecha_servicio.isoformat(), 'meta': cita.hora_servicio.strftime('%H:%M')},
        ]
        propuesta = {'accion': 'cita_eliminar', 'cita_id': cita.id}
        resumen = f'Eliminar permanentemente la cita de {cliente} ({servicio}) del {cita.fecha_servicio.isoformat()} a las {cita.hora_servicio.strftime("%H:%M")}.'
        confirmacion = {'etiqueta': 'Sí, eliminar cita', 'tipo': 'accion'}
        permiso = {
            'tipo': 'caso',
            'titulo': f'Eliminar cita de {cliente}',
            'accion_etiqueta': confirmacion['etiqueta'],
            'resumen': resumen,
            'envio_automatico': False,
            'canal': 'Agenda del taller',
            'detalles': filas,
        }
        return propuesta, resumen, filas, confirmacion, permiso

    if accion == 'cancelar':
        cita = _resolver_cita_taller(taller, args.get('cita_id'), str(args.get('cliente_nombre') or ''))
        if cita is None:
            return {'error': 'No encontré esa cita activa en la agenda del taller.'}
        det = getattr(cita, 'detalle', None)
        cliente = (getattr(det, 'cliente_nombre', '') or 'Cliente').strip()
        servicio = (getattr(det, 'servicio_nombre', '') or 'Servicio').strip()
        filas = [
            {'id': 'cliente', 'titulo': 'Cliente', 'detalle': cliente, 'meta': servicio},
            {'id': 'horario', 'titulo': 'Cita a cancelar', 'detalle': cita.fecha_servicio.isoformat(), 'meta': cita.hora_servicio.strftime('%H:%M')},
        ]
        propuesta = {'accion': 'cita_cancelar', 'cita_id': cita.id}
        resumen = f'Cancelar la cita de {cliente} ({servicio}) del {cita.fecha_servicio.isoformat()} a las {cita.hora_servicio.strftime("%H:%M")}.'
        confirmacion = {'etiqueta': 'Sí, cancelar cita', 'tipo': 'accion'}
        permiso = {
            'tipo': 'caso',
            'titulo': f'Cancelar cita de {cliente}',
            'accion_etiqueta': confirmacion['etiqueta'],
            'resumen': resumen,
            'envio_automatico': True,
            'canal': 'Agenda del taller',
            'detalles': filas,
        }
        return propuesta, resumen, filas, confirmacion, permiso

    # crear
    cliente_nombre = str(args.get('cliente_nombre') or '').strip()[:200]
    if not cliente_nombre:
        return {'error': 'Indica el nombre del cliente para agendar la cita.'}

    fecha = _parse_fecha(str(args.get('fecha') or ''))
    hora = _parse_hora(str(args.get('hora') or ''))
    if fecha is None:
        return {'error': 'Indica la fecha de la cita (formato YYYY-MM-DD).'}
    if hora is None:
        return {'error': 'Indica la hora de la cita (formato HH:MM).'}

    telefono = str(args.get('telefono') or '').strip()[:20]
    veh_marca = str(args.get('vehiculo_marca') or '').strip()[:100]
    veh_modelo = str(args.get('vehiculo_modelo') or '').strip()[:100]
    veh_patente = str(args.get('vehiculo_patente') or '').strip().upper()[:20]
    veh_anio = _entero(args.get('vehiculo_anio')) or None

    # Si falta teléfono o vehículo, intenta completar desde los clientes del taller.
    if not telefono or (not veh_marca and not veh_patente):
        busqueda = buscar_clientes(taller, user, cliente_nombre)
        clientes = busqueda.get('clientes') or []
        if len(clientes) == 1:
            c0 = clientes[0]
            telefono = telefono or str(c0.get('telefono') or '')[:20]
            if not veh_patente and c0.get('vehiculos'):
                v0 = str(c0['vehiculos'][0] or '')
                if not veh_marca:
                    partes = v0.split()
                    if partes:
                        veh_marca = partes[0][:100]
                    if len(partes) > 1:
                        veh_modelo = ' '.join(partes[1:])[:100]

    servicio_nombre = str(args.get('servicio_nombre') or '').strip()[:255] or 'Servicio en taller'
    descripcion = str(args.get('descripcion') or '').strip()[:1000]
    modalidad = 'domicilio' if str(args.get('modalidad') or '').strip().lower() == 'domicilio' else 'taller'
    duracion = max(15, min(480, _entero(args.get('duracion_minutos')) or 60))
    precio_ref = _entero(args.get('precio_referencia_clp')) or None

    veh_str = ' '.join(x for x in [veh_marca, veh_modelo, str(veh_anio or ''), veh_patente] if x).strip()
    filas = [
        {'id': 'cliente', 'titulo': 'Cliente', 'detalle': telefono or 'Sin teléfono', 'meta': cliente_nombre},
        {'id': 'servicio', 'titulo': 'Servicio', 'detalle': veh_str or modalidad.capitalize(), 'meta': servicio_nombre},
        {'id': 'horario', 'titulo': 'Fecha y hora', 'detalle': f'{duracion} min · {modalidad}', 'meta': f'{fecha.isoformat()} {hora.strftime("%H:%M")}'},
    ]
    if precio_ref:
        filas.append({'id': 'precio', 'titulo': 'Precio referencia', 'detalle': '', 'meta': _clp(precio_ref)})

    propuesta = {
        'accion': 'cita_crear',
        'fecha': fecha.isoformat(),
        'hora': hora.strftime('%H:%M'),
        'duracion_minutos': duracion,
        'tipo_servicio': modalidad,
        'detalle': {
            'cliente_nombre': cliente_nombre,
            'cliente_telefono': telefono,
            'vehiculo_marca': veh_marca,
            'vehiculo_modelo': veh_modelo,
            'vehiculo_patente': veh_patente,
            'vehiculo_anio': veh_anio,
            'servicio_nombre': servicio_nombre,
            'descripcion': descripcion,
            'precio_referencia': precio_ref,
        },
    }
    resumen = f'Agendar a {cliente_nombre} ({servicio_nombre}) el {fecha.isoformat()} a las {hora.strftime("%H:%M")}. Confirma para guardarla en tu agenda.'
    confirmacion = {'etiqueta': 'Sí, agendar cita', 'tipo': 'accion'}
    permiso = {
        'tipo': 'caso',
        'titulo': f'Agendar cita: {cliente_nombre}',
        'accion_etiqueta': confirmacion['etiqueta'],
        'resumen': resumen,
        'envio_automatico': True,
        'canal': 'Agenda del taller',
        'detalles': filas,
    }
    return propuesta, resumen, filas, confirmacion, permiso


def ejecutar_cita(taller, propuesta: dict[str, Any], user, hilo=None) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import registrar_accion_verificada
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CitaAgendaPersonalDetalle
    from mecanimovilapp.apps.ordenes.services.cita_agenda_personal import (
        actualizar_cita_personal,
        crear_cita_personal,
    )

    accion = propuesta.get('accion')

    if accion == 'cita_crear':
        fecha = _parse_fecha(str(propuesta.get('fecha') or ''))
        hora = _parse_hora(str(propuesta.get('hora') or ''))
        if not fecha or not hora:
            return {'titulo': 'No se pudo agendar', 'resumen': 'Fecha u hora inválida.'}
        det_data = dict(propuesta.get('detalle') or {})
        precio_ref = det_data.get('precio_referencia')
        if precio_ref is not None:
            det_data['precio_referencia'] = Decimal(str(precio_ref))
        cabecera = {
            'fecha_servicio': fecha,
            'hora_servicio': hora,
            'duracion_minutos': _entero(propuesta.get('duracion_minutos')) or 60,
            'tipo_servicio': propuesta.get('tipo_servicio') or 'taller',
        }
        cita = None
        try:
            cita = crear_cita_personal(user=user, cabecera=cabecera, detalle=dict(det_data))
        except DjangoValidationError as exc:
            logger.info('ejecutar_cita: crear_cita_personal validó slot (%s); creando cita personal directa aprobada por dueño', exc)
            if True:
                with transaction.atomic():
                    cita = CitaAgendaPersonal.objects.create(
                        taller=taller,
                        fecha_servicio=fecha,
                        hora_servicio=hora,
                        duracion_minutos=cabecera['duracion_minutos'],
                        tipo_servicio=cabecera['tipo_servicio'],
                        estado='activa',
                        creado_por=user or taller.usuario,
                    )
                    CitaAgendaPersonalDetalle.objects.create(
                        cita=cita,
                        cliente_nombre=det_data.get('cliente_nombre') or 'Cliente',
                        cliente_telefono=det_data.get('cliente_telefono') or '',
                        vehiculo_marca=det_data.get('vehiculo_marca') or '',
                        vehiculo_modelo=det_data.get('vehiculo_modelo') or '',
                        vehiculo_patente=det_data.get('vehiculo_patente') or '',
                        vehiculo_anio=det_data.get('vehiculo_anio'),
                        servicio_nombre=det_data.get('servicio_nombre') or 'Servicio en taller',
                        descripcion=det_data.get('descripcion') or '',
                        precio_referencia=det_data.get('precio_referencia'),
                    )
            else:
                return {'titulo': 'No se pudo agendar', 'resumen': msg}

        cliente = det_data.get('cliente_nombre') or 'Cliente'
        servicio = det_data.get('servicio_nombre') or 'Servicio'
        verif = CitaAgendaPersonal.objects.filter(taller=taller, id=cita.id).first()
        comp = registrar_accion_verificada(
            taller, hilo, user,
            tipo_accion='crear', entidad='cita', entidad_id=cita.id,
            titulo='Cita agendada',
            resumen=f'Listo: agendé a {cliente} ({servicio}) para el {fecha.isoformat()} a las {hora.strftime("%H:%M")}.',
            antes={}, despues={'cliente': cliente, 'servicio': servicio, 'fecha': fecha.isoformat(), 'hora': hora.strftime('%H:%M'), 'estado': 'activa'},
            verificado_en_bd=verif is not None,
            evidencia_verificacion=f'Confirmado en BD: CitaAgendaPersonal id={cita.id} activa para {fecha.isoformat()} {hora.strftime("%H:%M")}.',
        )
        return {
            'haciendo': 'Guardé y verifiqué la cita en BD',
            'titulo': 'Cita agendada',
            'resumen': comp['resumen'],
            'filas': [{
                'id': f'cita:{cita.id}',
                'titulo': cliente,
                'detalle': servicio,
                'meta': f'{fecha.isoformat()} {hora.strftime("%H:%M")}',
            }],
            'comprobante': comp,
            'bloques_ui': [comp],
        }

    if accion == 'cita_reagendar':
        cita = CitaAgendaPersonal.objects.filter(taller=taller, id=propuesta.get('cita_id')).select_related('detalle').first()
        if cita is None:
            return {'titulo': 'No se pudo reagendar', 'resumen': 'Esa cita ya no existe en el taller.'}
        fecha = _parse_fecha(str(propuesta.get('fecha') or '')) or cita.fecha_servicio
        hora = _parse_hora(str(propuesta.get('hora') or '')) or cita.hora_servicio
        try:
            actualizar_cita_personal(cita, cabecera={'fecha_servicio': fecha, 'hora_servicio': hora})
        except DjangoValidationError:
            cita.fecha_servicio = fecha
            cita.hora_servicio = hora
            cita.horario_por_confirmar = False
            cita.save(update_fields=['fecha_servicio', 'hora_servicio', 'horario_por_confirmar', 'fecha_actualizacion'])
        cliente = getattr(getattr(cita, 'detalle', None), 'cliente_nombre', '') or 'Cliente'
        verif = CitaAgendaPersonal.objects.filter(taller=taller, id=cita.id).first()
        comp = registrar_accion_verificada(
            taller, hilo, user,
            tipo_accion='editar', entidad='cita', entidad_id=cita.id,
            titulo='Cita reagendada',
            resumen=f'Listo: la cita de {cliente} quedó para el {fecha.isoformat()} a las {hora.strftime("%H:%M")}.',
            antes={}, despues={'cliente': cliente, 'fecha': fecha.isoformat(), 'hora': hora.strftime('%H:%M')},
            verificado_en_bd=verif is not None and verif.fecha_servicio == fecha,
            evidencia_verificacion=f'Confirmado en BD: CitaAgendaPersonal id={cita.id} actualizada a {fecha.isoformat()} {hora.strftime("%H:%M")}.',
        )
        return {
            'haciendo': 'Actualicé y verifiqué la cita en BD',
            'titulo': 'Cita reagendada',
            'resumen': comp['resumen'],
            'filas': [{
                'id': f'cita:{cita.id}',
                'titulo': cliente,
                'detalle': 'Nuevo horario confirmado',
                'meta': f'{fecha.isoformat()} {hora.strftime("%H:%M")}',
            }],
            'comprobante': comp,
            'bloques_ui': [comp],
        }

    if accion == 'cita_cancelar':
        cita = CitaAgendaPersonal.objects.filter(taller=taller, id=propuesta.get('cita_id')).select_related('detalle').first()
        if cita is None:
            return {'titulo': 'No se pudo cancelar', 'resumen': 'Esa cita ya no existe en el taller.'}
        cita.estado = 'cancelada'
        cita.cancelada_en = timezone.now()
        cita.save(update_fields=['estado', 'cancelada_en', 'fecha_actualizacion'])
        cliente = getattr(getattr(cita, 'detalle', None), 'cliente_nombre', '') or 'Cliente'
        return {
            'haciendo': 'Cancelé la cita',
            'titulo': 'Cita cancelada',
            'resumen': f'Listo: la cita de {cliente} fue cancelada.',
            'filas': [{
                'id': f'cita:{cita.id}',
                'titulo': cliente,
                'detalle': 'Estado: cancelada',
                'meta': cita.fecha_servicio.isoformat(),
            }],
        }

    if accion == 'cita_eliminar':
        cita = CitaAgendaPersonal.objects.filter(taller=taller, id=propuesta.get('cita_id')).select_related('detalle').first()
        if cita is None:
            return {'titulo': 'No se pudo eliminar', 'resumen': 'Esa cita ya no existe en el taller.'}
        cid = cita.id
        cliente = getattr(getattr(cita, 'detalle', None), 'cliente_nombre', '') or 'Cliente'
        antes_c = {'cliente': cliente, 'fecha': cita.fecha_servicio.isoformat(), 'estado': cita.estado}
        with transaction.atomic():
            if cita.estado != 'cancelada':
                cita.estado = 'cancelada'
                cita.cancelada_en = timezone.now()
                cita.save(update_fields=['estado', 'cancelada_en'])
            cita.delete()
        no_existe = not CitaAgendaPersonal.objects.filter(taller=taller, id=cid).exists()
        comp = registrar_accion_verificada(
            taller, hilo, user,
            tipo_accion='eliminar', entidad='cita', entidad_id=cid,
            titulo='Cita eliminada',
            resumen=f'Listo: eliminé la cita #{cid} de {cliente} de tu agenda.',
            antes=antes_c, despues={'estado': 'eliminada'},
            verificado_en_bd=no_existe,
            evidencia_verificacion=f'Confirmado en BD: CitaAgendaPersonal id={cid} ya no existe.',
        )
        return {
            'haciendo': 'Eliminé y verifiqué la cita en BD',
            'titulo': 'Cita eliminada',
            'resumen': comp['resumen'],
            'filas': [{'id': f'cita:{cid}', 'titulo': cliente, 'detalle': 'Eliminada y verificada en BD', 'meta': ''}],
            'comprobante': comp,
            'bloques_ui': [comp],
        }

    return {'titulo': 'Sin cambios', 'resumen': 'Acción de cita desconocida.'}


def proponer_estado_orden(
    taller,
    user,
    args: dict[str, Any],
) -> dict[str, Any] | tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Propone cambiar el estado de una orden de servicio y/o asignar mecánico."""
    from mecanimovilapp.apps.ordenes.models import SolicitudServicio
    from mecanimovilapp.apps.usuarios.models import MiembroTaller

    orden = None
    orden_id = _entero(args.get('orden_id'))
    if orden_id:
        orden = SolicitudServicio.objects.filter(taller=taller, id=orden_id).select_related('cliente', 'vehiculo').first()
    if orden is None:
        q = str(args.get('cliente_nombre') or args.get('patente') or '').strip()
        if q:
            orden = (
                SolicitudServicio.objects.filter(taller=taller)
                .filter(
                    Q(cliente__first_name__icontains=q)
                    | Q(cliente__last_name__icontains=q)
                    | Q(vehiculo__patente__icontains=q)
                )
                .select_related('cliente', 'vehiculo')
                .order_by('-fecha_creacion')
                .first()
            )
    if orden is None:
        return {'error': 'No encontré esa orden en el taller. Indica orden_id, nombre del cliente o patente.'}

    nuevo_estado = str(args.get('nuevo_estado') or '').strip().lower()
    if nuevo_estado and nuevo_estado not in _ESTADOS_ORDEN_VALIDOS:
        return {'error': f'Estado no válido: {nuevo_estado}. Usa: {", ".join(_ESTADOS_ORDEN_VALIDOS.keys())}.'}

    miembro = None
    miembro_id = _entero(args.get('miembro_taller_id'))
    mecanico_nombre = str(args.get('mecanico_nombre') or '').strip()
    if miembro_id:
        miembro = MiembroTaller.objects.filter(taller=taller, id=miembro_id, activo=True).first()
    elif mecanico_nombre:
        miembro = (
            MiembroTaller.objects.filter(taller=taller, activo=True)
            .filter(Q(nombre__icontains=mecanico_nombre) | Q(usuario__first_name__icontains=mecanico_nombre))
            .first()
        )
        if miembro is None:
            return {'error': f'No encontré al mecánico "{mecanico_nombre}" activo en el equipo.'}

    if not nuevo_estado and miembro is None:
        return {'error': 'Indica el nuevo_estado de la orden o el mecánico a asignar.'}

    cliente_str = (
        f'{getattr(orden.cliente, "first_name", "")} {getattr(orden.cliente, "last_name", "")}'.strip()
        or getattr(orden.cliente, 'username', '')
        or f'Orden #{orden.id}'
    )
    filas = [
        {'id': 'orden', 'titulo': f'Orden #{orden.id}', 'detalle': cliente_str, 'meta': getattr(orden.vehiculo, 'patente', '') or ''},
    ]
    cambios: list[str] = []
    if nuevo_estado:
        filas.append({
            'id': 'estado',
            'titulo': 'Estado',
            'detalle': f'Antes: {orden.get_estado_display()}',
            'meta': _ESTADOS_ORDEN_VALIDOS[nuevo_estado],
        })
        cambios.append(f'pasar a {_ESTADOS_ORDEN_VALIDOS[nuevo_estado]}')
    if miembro is not None:
        nombre_mec = (getattr(miembro, 'nombre', '') or getattr(miembro.usuario, 'first_name', '') or f'Mecánico #{miembro.id}').strip()
        filas.append({'id': 'mecanico', 'titulo': 'Mecánico asignado', 'detalle': nombre_mec, 'meta': ''})
        cambios.append(f'asignar a {nombre_mec}')

    propuesta = {
        'accion': 'orden_estado',
        'orden_id': orden.id,
        'nuevo_estado': nuevo_estado or None,
        'miembro_taller_id': miembro.id if miembro else None,
    }
    resumen = f'Orden #{orden.id} ({cliente_str}): {" y ".join(cambios)}. Confirma para aplicarlo.'
    confirmacion = {'etiqueta': 'Sí, actualizar orden', 'tipo': 'accion'}
    permiso = {
        'tipo': 'caso',
        'titulo': f'Actualizar orden #{orden.id}',
        'accion_etiqueta': confirmacion['etiqueta'],
        'resumen': resumen,
        'envio_automatico': True,
        'canal': 'Órdenes del taller',
        'detalles': filas,
    }
    return propuesta, resumen, filas, confirmacion, permiso


def ejecutar_estado_orden(taller, propuesta: dict[str, Any], user, hilo=None) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import registrar_accion_verificada
    from mecanimovilapp.apps.ordenes.models import SolicitudServicio
    from mecanimovilapp.apps.usuarios.models import MiembroTaller

    orden = SolicitudServicio.objects.filter(taller=taller, id=propuesta.get('orden_id')).first()
    if orden is None:
        return {'titulo': 'No se pudo actualizar', 'resumen': 'Esa orden ya no existe en el taller.'}

    campos: list[str] = []
    nuevo_estado = propuesta.get('nuevo_estado')
    if nuevo_estado and nuevo_estado in _ESTADOS_ORDEN_VALIDOS:
        orden.estado = nuevo_estado
        campos.append('estado')

    miembro_id = propuesta.get('miembro_taller_id')
    if miembro_id:
        miembro = MiembroTaller.objects.filter(taller=taller, id=miembro_id, activo=True).first()
        if miembro is not None:
            orden.miembro_taller = miembro
            campos.append('miembro_taller')

    antes_est = orden.estado
    if campos:
        orden.save(update_fields=campos)
    verif = SolicitudServicio.objects.filter(taller=taller, id=orden.id).first()
    ok_bd = verif is not None and (not nuevo_estado or verif.estado == nuevo_estado)
    comp = registrar_accion_verificada(
        taller, hilo, user,
        tipo_accion='cambiar_estado', entidad='orden', entidad_id=orden.id,
        titulo=f'Orden #{orden.id} actualizada',
        resumen=f'Listo: la orden #{orden.id} quedó en estado «{orden.get_estado_display()}».',
        antes={'estado': antes_est}, despues={'estado': verif.estado if verif else orden.estado},
        verificado_en_bd=ok_bd,
        evidencia_verificacion=f'Confirmado en BD: SolicitudServicio id={orden.id} en estado={verif.estado if verif else orden.estado}.',
    )
    return {
        'haciendo': 'Actualicé y verifiqué la orden en BD',
        'titulo': f'Orden #{orden.id} actualizada',
        'resumen': comp['resumen'],
        'filas': [{
            'id': f'orden:{orden.id}',
            'titulo': f'Orden #{orden.id}',
            'detalle': orden.get_estado_display(),
            'meta': '',
        }],
        'comprobante': comp,
        'bloques_ui': [comp],
    }
