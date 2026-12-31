"""v7 parte 5: lógica pública del cliente (aprobación parcial, agenda, extras, seguimiento y pago).

Reglas:
- Reutiliza CotizacionCanal, CitaAgendaPersonal, disponibilidad_proveedor,
  cita_agenda_personal y calcular_total (sin duplicar fórmulas).
- Nunca expone costos internos, caja, notas internas ni sugerencias no aprobadas.
- Pago: CotizacionCanal/CitaAgendaPersonal no tienen pasarela online configurada;
  el estado se expone como «Pago en el taller» (o «Pagado en el taller» si cobro_estado == 'anotado').
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal
from mecanimovilapp.apps.ordenes.services.asociacion_repuestos_v7 import asociar_repuestos
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.mano_obra_lineas import (
    _lineas_crudas,
    monto_linea_mo,
    resolver_mano_obra_lineas,
)
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
    linea_cuenta_en_total,
)
from mecanimovilapp.apps.ordenes.services.cita_agenda_personal import validar_slot_disponible
from mecanimovilapp.apps.ordenes.services.cotizacion_canal import cita_activa_de_cotizacion
from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
    crear_cita_desde_cotizacion_aceptada,
)
from mecanimovilapp.apps.servicios.calculo_precios_v7 import MODOS_IVA, calcular_total
from mecanimovilapp.apps.usuarios.services.disponibilidad_proveedor import (
    disponibilidad_con_duracion,
)


def _es_sugerencia_oculta(lin: dict) -> bool:
    return str(lin.get('origen') or '') == 'sugerencia' and not linea_cuenta_en_total(lin)


def _iva_modo(cotizacion: CotizacionCanal) -> str:
    modo = (getattr(cotizacion, 'iva_modo', None) or 'todo').strip()
    return modo if modo in MODOS_IVA else 'todo'


def _lineas_mano_obra_publicas(cotizacion: CotizacionCanal) -> list[dict]:
    crudas = _lineas_crudas(cotizacion) or resolver_mano_obra_lineas(cotizacion, backfill=False)
    salida = []
    for i, lin in enumerate(crudas):
        if not isinstance(lin, dict) or _es_sugerencia_oculta(lin):
            continue
        monto = monto_linea_mo(lin)
        if monto <= 0:
            continue
        salida.append({
            'id': str(lin.get('id') or f'mo-{i}'),
            'nombre': str(lin.get('nombre') or 'Mano de obra'),
            'monto_clp': int(monto),
            'aprobado_cliente': lin.get('aprobado_cliente', True),
        })
    if not salida and int(cotizacion.mano_obra_clp or 0) > 0:
        salida.append({
            'id': 'mo-total',
            'nombre': cotizacion.servicio_nombre or 'Mano de obra',
            'monto_clp': int(cotizacion.mano_obra_clp),
            'aprobado_cliente': True,
        })
    return salida


def _repuestos_publicos(cotizacion: CotizacionCanal) -> list[dict]:
    salida = []
    for i, rep in enumerate(cotizacion.repuestos or []):
        if not isinstance(rep, dict) or not linea_cuenta_en_total(rep):
            continue
        cant = max(1, int(rep.get('cantidad') or 1))
        unit = int(rep.get('precio_unitario_clp') or 0)
        salida.append({
            'id': str(rep.get('id') or f'rep-{i}'),
            'nombre': str(rep.get('nombre') or 'Repuesto'),
            'cantidad': cant,
            'precio_unitario_clp': unit,
            'subtotal_clp': cant * unit,
            'aprobado_cliente': rep.get('aprobado_cliente', True),
        })
    return salida


def recalcular_seleccion_publica(
    cotizacion: CotizacionCanal,
    *,
    servicios_ids: list[str] | None = None,
    repuestos_ids: list[str] | None = None,
) -> dict:
    """Recalcula totales de una selección parcial con calcular_total (sin mutar la BD)."""
    lineas_mo = _lineas_mano_obra_publicas(cotizacion)
    reps = _repuestos_publicos(cotizacion)

    for seleccion in (servicios_ids, repuestos_ids):
        if seleccion is not None and not isinstance(seleccion, (list, tuple)):
            raise ValueError('La selección de servicios y repuestos debe ser una lista.')

    if servicios_ids is None:
        mo_sel = lineas_mo
    else:
        ids_mo = {str(x) for x in servicios_ids}
        mo_sel = [l for l in lineas_mo if l['id'] in ids_mo]

    if repuestos_ids is None:
        rep_sel = reps
    else:
        ids_rep = {str(x) for x in repuestos_ids}
        rep_sel = [r for r in reps if r['id'] in ids_rep]

    asociaciones = asociar_repuestos(cotizacion, lineas_mo, reps)
    ids_mo_sel = {l['id'] for l in mo_sel}
    quitados = [
        r for r in rep_sel
        if asociaciones.get(r['id']) and asociaciones[r['id']] not in ids_mo_sel
    ]
    ids_quitados = {r['id'] for r in quitados}
    rep_sel = [r for r in rep_sel if r['id'] not in ids_quitados]
    aviso_repuestos = ''
    if quitados:
        aviso_repuestos = (
            'Se quitaron repuestos de servicios no aprobados: '
            + ', '.join(r['nombre'] for r in quitados) + '.'
        )

    if not mo_sel and not rep_sel:
        raise ValueError('Debes aprobar al menos un servicio o repuesto.')

    mano_total = sum(int(l['monto_clp']) for l in mo_sel)
    rep_total = sum(int(r['subtotal_clp']) for r in rep_sel)

    desc_tipo = (cotizacion.descuento_tipo or '').strip()
    if desc_tipo not in ('monto', 'porcentaje'):
        desc_tipo = 'ninguno'
    desc_base = cotizacion.descuento_alcance if cotizacion.descuento_alcance in ('mano_obra', 'total') else 'mano_obra'
    desc_valor = Decimal(cotizacion.descuento_valor or 0)
    if desc_tipo == 'monto':
        tope = mano_total if desc_base == 'mano_obra' else (mano_total + rep_total)
        if desc_valor > tope:
            desc_valor = Decimal(tope)

    calc = calcular_total(
        mano_total,
        rep_total,
        desc_tipo,
        desc_valor,
        desc_base,
        iva_modo=_iva_modo(cotizacion),
    )
    es_parcial = len(mo_sel) < len(lineas_mo) or len(rep_sel) < len(reps)
    return {
        'calculo': calc,
        'repuestos_quitados': [
            {'id': r['id'], 'nombre': r['nombre'], 'servicio_linea_id': asociaciones[r['id']]}
            for r in quitados
        ],
        'aviso_repuestos': aviso_repuestos,
        'mano_obra_aprobada': mo_sel,
        'repuestos_aprobados': rep_sel,
        'servicios_ids': [l['id'] for l in mo_sel],
        'repuestos_ids': [r['id'] for r in rep_sel],
        'es_parcial': es_parcial,
        'total_original_clp': int(cotizacion.total_clp or 0),
        'lineas_mo_total': lineas_mo,
        'reps_total': reps,
    }


def aplicar_aprobacion_parcial(
    cotizacion: CotizacionCanal,
    *,
    servicios_ids: list[str] | None = None,
    repuestos_ids: list[str] | None = None,
) -> dict:
    """Persiste la selección del cliente y recalcula totales con calcular_total."""
    res = recalcular_seleccion_publica(
        cotizacion,
        servicios_ids=servicios_ids,
        repuestos_ids=repuestos_ids,
    )
    calc = res['calculo']
    ids_mo = set(res['servicios_ids'])
    ids_rep = set(res['repuestos_ids'])

    meta = dict(cotizacion.metadata or {})
    crudas = _lineas_crudas(cotizacion)
    if crudas:
        nuevas_mo = []
        for i, lin in enumerate(crudas):
            fila = dict(lin)
            if not _es_sugerencia_oculta(fila) and monto_linea_mo(fila) > 0:
                lid = str(fila.get('id') or f'mo-{i}')
                fila['id'] = lid
                fila['aprobado_cliente'] = lid in ids_mo
            nuevas_mo.append(fila)
        meta['servicios_lineas'] = nuevas_mo

    nuevos_reps = []
    for i, rep in enumerate(cotizacion.repuestos or []):
        if not isinstance(rep, dict):
            continue
        fila = dict(rep)
        if linea_cuenta_en_total(fila):
            rid = str(fila.get('id') or f'rep-{i}')
            fila['id'] = rid
            fila['aprobado_cliente'] = rid in ids_rep
        nuevos_reps.append(fila)

    meta['aprobacion_parcial_v7'] = {
        'parcial': res['es_parcial'],
        'servicios_aprobados': [l['nombre'] for l in res['mano_obra_aprobada']],
        'servicios_rechazados': [l['nombre'] for l in res['lineas_mo_total'] if l['id'] not in ids_mo],
        'repuestos_aprobados': [r['nombre'] for r in res['repuestos_aprobados']],
        'repuestos_rechazados': [r['nombre'] for r in res['reps_total'] if r['id'] not in ids_rep],
        'total_original_clp': res['total_original_clp'],
        'total_aprobado_clp': calc['total_con_iva'],
        'respondido_en': timezone.now().isoformat(),
    }

    if res['repuestos_quitados']:
        meta['aprobacion_parcial_v7']['repuestos_quitados'] = res['repuestos_quitados']
        meta['aprobacion_parcial_v7']['aviso_repuestos'] = res['aviso_repuestos']

    cotizacion.metadata = meta
    cotizacion.repuestos = nuevos_reps
    cotizacion.mano_obra_clp = calc['mano_obra_con_iva']
    cotizacion.costo_repuestos_clp = calc['repuestos_con_iva']
    cotizacion.descuento_clp = calc['descuento_con_iva']
    cotizacion.total_clp = calc['total_con_iva']
    cotizacion.save(update_fields=[
        'metadata', 'repuestos', 'mano_obra_clp', 'costo_repuestos_clp',
        'descuento_clp', 'total_clp', 'actualizado_en',
    ])
    return res


def disponibilidad_publica_v7(cotizacion: CotizacionCanal, dias: int = 14) -> dict:
    """Devuelve días y horarios disponibles reales del taller para agendar sin sesión."""
    duracion = int(cotizacion.duracion_minutos_estimada or 60)
    if cotizacion.taller is None:
        return {'duracion_minutos': duracion, 'dias': []}
    hoy = timezone.localdate()
    salida = []
    for offset in range(max(1, min(dias, 21))):
        fecha = hoy + timedelta(days=offset)
        disp = disponibilidad_con_duracion(
            taller=cotizacion.taller,
            fecha=fecha,
            duracion_minutos=duracion,
        )
        if not disp.get('proveedor_disponible'):
            continue
        horas = []
        vistos = set()
        for slot in disp.get('slots_disponibles') or []:
            if not slot.get('disponible', True):
                continue
            h = str(slot.get('hora') or '')[:5]
            if h and h not in vistos:
                vistos.add(h)
                horas.append(h)
        if horas:
            salida.append({'fecha': fecha.isoformat(), 'slots': horas})
    return {'duracion_minutos': duracion, 'dias': salida}


def _parse_fecha(valor: str) -> date:
    try:
        return date.fromisoformat(str(valor or '').strip())
    except ValueError:
        raise ValueError('Fecha inválida. Usa formato AAAA-MM-DD.')


def _parse_hora(valor: str) -> time:
    txt = str(valor or '').strip()
    for fmt in ('%H:%M', '%H:%M:%S'):
        try:
            return datetime.strptime(txt, fmt).time()
        except ValueError:
            continue
    raise ValueError('Hora inválida. Usa formato HH:MM.')


def agendar_cotizacion_publica_v7(
    cotizacion: CotizacionCanal,
    *,
    fecha_str: str,
    hora_str: str,
) -> CitaAgendaPersonal:
    """Confirma un horario real del taller sin dobles reservas."""
    if cotizacion.estado != 'aceptada':
        raise PermissionError('Debes aprobar la cotización antes de elegir un horario.')
    if cotizacion.taller is None:
        raise ValueError('Esta cotización no tiene un taller asociado para agendar.')

    fecha = _parse_fecha(fecha_str)
    hora = _parse_hora(hora_str)
    duracion = int(cotizacion.duracion_minutos_estimada or 60)

    with transaction.atomic():
        # Bloquea citas activas del taller en esa fecha para impedir dobles reservas concurrentes.
        list(
            CitaAgendaPersonal.objects.select_for_update().filter(
                taller=cotizacion.taller,
                fecha_servicio=fecha,
                estado='activa',
            )
        )
        cita = cita_activa_de_cotizacion(cotizacion)
        if cita is None:
            cita = crear_cita_desde_cotizacion_aceptada(cotizacion)
        inst = getattr(cita, 'checklist_instance', None)
        if inst is not None and inst.estado not in (None, '', 'PENDIENTE'):
            raise PermissionError('El trabajo ya comenzó en el taller; contáctalos si necesitas cambiar la hora.')

        try:
            validar_slot_disponible(
                taller=cotizacion.taller,
                mecanico=None,
                fecha=fecha,
                hora=hora,
                duracion_minutos=duracion,
                excluir_cita_id=cita.id,
            )
        except ValidationError as exc:
            msg = exc.messages[0] if getattr(exc, 'messages', None) else str(exc)
            raise FileExistsError(msg)

        cita.fecha_servicio = fecha
        cita.hora_servicio = hora
        cita.duracion_minutos = duracion
        cita.horario_por_confirmar = False
        cita.save(update_fields=['fecha_servicio', 'hora_servicio', 'duracion_minutos', 'horario_por_confirmar', 'fecha_actualizacion'])
        return cita


def _extras_publicos(cotizacion: CotizacionCanal, cita: CitaAgendaPersonal | None) -> list[dict]:
    """Solo extras que el taller envió al cliente (nunca borradores ni sugerencias)."""
    vistos = set()
    candidatos = list(
        cotizacion.cotizaciones_adicionales.filter(estado__in=('enviada', 'aceptada', 'rechazada')).order_by('creado_en')
    )
    if cita is not None:
        candidatos.extend(
            cita.cotizaciones_adicionales.filter(estado__in=('enviada', 'aceptada', 'rechazada')).order_by('creado_en')
        )
    salida = []
    for ex in candidatos:
        if ex.id in vistos or not (ex.token or '').strip():
            continue
        vistos.add(ex.id)
        modo = _iva_modo(ex)
        total = int(ex.total_clp or 0)
        mano = int(ex.mano_obra_clp or 0)
        reps = int(ex.costo_repuestos_clp or 0)
        if modo == 'solo_mano_obra':
            calc = calcular_total(mano, reps, 'ninguno', 0, 'total', iva_modo='solo_mano_obra')
        else:
            calc = calcular_total(total, 0, 'ninguno', 0, 'total', iva_modo='todo')
        salida.append({
            'id': ex.id,
            'token': ex.token,
            'numero_publico': ex.numero_publico or str(ex.id),
            'titulo': ex.servicio_nombre or 'Trabajo adicional',
            'motivo': (ex.descripcion_problema or '').strip(),
            'estado': ex.estado,
            'puede_responder': ex.estado == 'enviada',
            'mano_obra_clp': mano,
            'costo_repuestos_clp': reps,
            'total_clp': total,
            'iva_modo': modo,
            'neto': calc['neto'],
            'iva': calc['iva'],
            'repuestos_exentos': calc['repuestos_exentos'],
            'plan_ejecucion': getattr(ex, 'plan_ejecucion', 'misma_visita') or 'misma_visita',
        })
    return salida


def _seguimiento_y_pago(cotizacion: CotizacionCanal, cita: CitaAgendaPersonal | None) -> tuple[dict, dict]:
    """Traduce los estados internos del backend a lenguaje simple para el cliente."""
    estado_cot = cotizacion.estado
    cita_estado = cita.estado if cita is not None else None
    por_confirmar = bool(getattr(cita, 'horario_por_confirmar', True)) if cita is not None else True
    chk = getattr(cita, 'checklist_instance', None) if cita is not None else None
    chk_estado = getattr(chk, 'estado', None) if chk is not None else None
    cobro = getattr(cita, 'cobro_estado', 'pendiente') if cita is not None else 'pendiente'

    pago = {
        'modo': 'taller',
        'estado': 'pagado' if cobro == 'anotado' else 'pendiente',
        'etiqueta': 'Pagado en el taller' if cobro == 'anotado' else 'Pago en el taller',
        'detalle': (
            'El taller registró el pago de este trabajo.'
            if cobro == 'anotado'
            else 'Se paga directamente en el taller al retirar tu auto. MecaniMovil no cobra este trabajo.'
        ),
    }

    if estado_cot == 'rechazada':
        return ({
            'estado_codigo': 'rechazada',
            'titulo': 'Cotización rechazada',
            'descripcion': 'Avisamos al taller que no realizarás este trabajo.',
            'pasos': [],
        }, pago)

    if estado_cot != 'aceptada':
        return ({
            'estado_codigo': 'por_aprobar',
            'titulo': 'Esperando tu aprobación',
            'descripcion': 'Revisa el detalle y aprueba los trabajos que quieras hacer.',
            'pasos': [
                {'clave': 'cotizacion', 'titulo': 'Cotización recibida', 'completado': False, 'actual': True},
                {'clave': 'agenda', 'titulo': 'Elegir horario', 'completado': False, 'actual': False},
                {'clave': 'taller', 'titulo': 'Trabajo en el taller', 'completado': False, 'actual': False},
                {'clave': 'entrega', 'titulo': 'Listo para retirar', 'completado': False, 'actual': False},
            ],
        }, pago)

    agendada = cita is not None and not por_confirmar and cita_estado in ('activa', 'cerrada')
    en_trabajo = cita_estado == 'activa' and chk_estado in ('EN_PROGRESO', 'PAUSADO')
    terminado = cita_estado == 'cerrada' or chk_estado == 'COMPLETADO'

    if terminado:
        codigo = 'entregado' if cobro == 'anotado' else 'listo_para_retirar'
        titulo = 'Trabajo terminado y pagado' if cobro == 'anotado' else 'Tu auto está listo para retirar'
        desc = (
            'Gracias por confiar en el taller.'
            if cobro == 'anotado'
            else 'El taller terminó el trabajo. Puedes coordinar el retiro y pago en el taller.'
        )
        pasos = [
            {'clave': 'cotizacion', 'titulo': 'Cotización aprobada', 'completado': True, 'actual': False},
            {'clave': 'agenda', 'titulo': 'Horario confirmado', 'completado': True, 'actual': False},
            {'clave': 'taller', 'titulo': 'Trabajo terminado', 'completado': True, 'actual': False},
            {'clave': 'entrega', 'titulo': 'Pagado en el taller' if cobro == 'anotado' else 'Listo para retirar', 'completado': cobro == 'anotado', 'actual': cobro != 'anotado'},
        ]
    elif en_trabajo:
        codigo = 'en_taller'
        titulo = 'Tu auto está en trabajo'
        desc = 'El taller está realizando los servicios aprobados. Si encuentran algo extra, te avisarán aquí.'
        pasos = [
            {'clave': 'cotizacion', 'titulo': 'Cotización aprobada', 'completado': True, 'actual': False},
            {'clave': 'agenda', 'titulo': 'Horario confirmado', 'completado': True, 'actual': False},
            {'clave': 'taller', 'titulo': 'En trabajo en el taller', 'completado': False, 'actual': True},
            {'clave': 'entrega', 'titulo': 'Entrega y pago en el taller', 'completado': False, 'actual': False},
        ]
    elif agendada:
        codigo = 'agendada'
        fecha_txt = cita.fecha_servicio.strftime('%d/%m') if cita.fecha_servicio else ''
        hora_txt = cita.hora_servicio.strftime('%H:%M') if cita.hora_servicio else ''
        titulo = f'Cita confirmada para el {fecha_txt} a las {hora_txt}'.strip()
        desc = 'Te esperamos en el taller en el horario elegido.'
        pasos = [
            {'clave': 'cotizacion', 'titulo': 'Cotización aprobada', 'completado': True, 'actual': False},
            {'clave': 'agenda', 'titulo': f'Agendada · {fecha_txt} {hora_txt}'.strip(), 'completado': True, 'actual': False},
            {'clave': 'taller', 'titulo': 'Esperando tu visita', 'completado': False, 'actual': True},
            {'clave': 'entrega', 'titulo': 'Entrega y pago en el taller', 'completado': False, 'actual': False},
        ]
    else:
        codigo = 'por_agendar'
        titulo = 'Cotización aprobada · Elige tu horario'
        desc = 'Elige un día y hora disponible en el taller para llevar tu auto.'
        pasos = [
            {'clave': 'cotizacion', 'titulo': 'Cotización aprobada', 'completado': True, 'actual': False},
            {'clave': 'agenda', 'titulo': 'Elegir horario', 'completado': False, 'actual': True},
            {'clave': 'taller', 'titulo': 'Trabajo en el taller', 'completado': False, 'actual': False},
            {'clave': 'entrega', 'titulo': 'Entrega y pago en el taller', 'completado': False, 'actual': False},
        ]

    return ({'estado_codigo': codigo, 'titulo': titulo, 'descripcion': desc, 'pasos': pasos}, pago)


def enriquecer_publico_v7(cotizacion: CotizacionCanal, data: dict) -> dict:
    """Agrega campos públicos seguros de parte 5 (aprobación parcial, agenda, extras, seguimiento, pago)."""
    cita = (
        cotizacion.citas_generadas.select_related('checklist_instance')
        .order_by('horario_por_confirmar', '-fecha_creacion')
        .first()
    )
    meta = cotizacion.metadata if isinstance(cotizacion.metadata, dict) else {}
    aprob_parcial = meta.get('aprobacion_parcial_v7')

    # Conserva todos los campos públicos existentes (comentario, envases, etc.) y garantiza id/aprobado_cliente.
    lineas_actuales = _lineas_mano_obra_publicas(cotizacion)
    reps_actuales = _repuestos_publicos(cotizacion)

    def _alinear(publicas, actuales, prefijo):
        if not isinstance(publicas, list):
            return [dict(x) for x in actuales]
        salida = []
        inicio = 0
        for i, item in enumerate(publicas):
            if not isinstance(item, dict):
                continue
            fila = dict(item)
            encontrado = None
            if fila.get('id'):
                fid = str(fila['id'])
            else:
                # La vista pública omite los id; se empareja en orden con las líneas reales.
                for j in range(inicio, len(actuales)):
                    if str(actuales[j].get('nombre') or '').strip() == str(fila.get('nombre') or '').strip():
                        encontrado = j
                        break
                if encontrado is not None:
                    fid = actuales[encontrado]['id']
                    inicio = encontrado + 1
                else:
                    fid = f'{prefijo}-{i}'
            fila['id'] = fid
            real = next((x for x in actuales if x['id'] == fid), {})
            fila.setdefault('aprobado_cliente', real.get('aprobado_cliente', True))
            salida.append(fila)
        return salida

    if isinstance(data.get('mano_obra_lineas'), list) and data['mano_obra_lineas']:
        data['mano_obra_lineas'] = _alinear(data['mano_obra_lineas'], lineas_actuales, 'mo')
    else:
        data['mano_obra_lineas'] = lineas_actuales

    data['repuestos'] = _alinear(data.get('repuestos'), reps_actuales, 'rep')
    asociaciones = asociar_repuestos(cotizacion, lineas_actuales, reps_actuales)
    ids_publicos = {l['id'] for l in data['mano_obra_lineas']}
    for fila in data['repuestos']:
        cant = max(1, int(fila.get('cantidad') or 1))
        unit = int(fila.get('precio_unitario_clp') or 0)
        fila.setdefault('subtotal_clp', cant * unit)
        sid = asociaciones.get(fila['id'])
        fila['servicio_linea_id'] = sid if sid in ids_publicos else None
    if isinstance(aprob_parcial, dict):
        data['aprobacion_parcial'] = aprob_parcial

    por_confirmar = bool(getattr(cita, 'horario_por_confirmar', True)) if cita is not None else True
    chk = getattr(cita, 'checklist_instance', None) if cita is not None else None
    chk_iniciado = chk is not None and getattr(chk, 'estado', None) not in (None, '', 'PENDIENTE')
    puede_agendar = (
        cotizacion.estado == 'aceptada'
        and not cotizacion.es_cotizacion_adicional
        and (cita is None or (cita.estado == 'activa' and not chk_iniciado))
    )
    data['agenda'] = {
        'cita_id': cita.id if cita is not None else None,
        'fecha': cita.fecha_servicio.isoformat() if (cita is not None and not por_confirmar and cita.fecha_servicio) else None,
        'hora': cita.hora_servicio.strftime('%H:%M') if (cita is not None and not por_confirmar and cita.hora_servicio) else None,
        'duracion_minutos': int((cita.duracion_minutos if cita is not None else None) or cotizacion.duracion_minutos_estimada or 60),
        'confirmada': bool(cita is not None and not por_confirmar),
        'puede_agendar': puede_agendar,
    }
    data['extras'] = _extras_publicos(cotizacion, cita)
    seguimiento, pago = _seguimiento_y_pago(cotizacion, cita)
    data['seguimiento'] = seguimiento
    data['pago'] = pago
    return data
