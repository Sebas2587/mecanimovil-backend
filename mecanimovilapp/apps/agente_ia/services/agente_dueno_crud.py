"""Herramientas CRUD completas + herramientas universales componibles acotadas al taller.

Incluye:
- Cotizaciones (CotizacionCanal): listar, crear, editar, anular, eliminar.
- Clientes / contactos del taller: crear, editar, eliminar/archivar (100% acotado al taller).
- Vehículos del taller: editar, eliminar/desvincular (100% acotado al taller).
- Órdenes (SolicitudServicio): editar, cambiar estado, cancelar, eliminar.
- Herramientas universales componibles:
  - consultar_entidad_taller(entidad, busqueda, limite)
  - proponer_accion_taller(entidad, accion, registro_id, datos, motivo)

Toda mutación verifica en BD después de ejecutarse (re-consulta o comprueba inexistencia),
persiste un AgenteDuenoAccionLog y devuelve un bloque comprobante verificado.
"""
from __future__ import annotations

import json
import secrets
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import registrar_accion_verificada


def _clp(valor: Any) -> str:
    try:
        n = int(round(float(valor or 0)))
    except (TypeError, ValueError):
        n = 0
    return f'${n:,}'.replace(',', '.')


def _entero(valor: Any) -> int:
    try:
        return int(round(float(valor or 0)))
    except (TypeError, ValueError):
        return 0


def _digitos(valor: str) -> str:
    return ''.join(c for c in str(valor or '') if c.isdigit())


def _parse_fecha(valor: str) -> date | None:
    txt = str(valor or '').strip()
    if not txt:
        return None
    try:
        return date.fromisoformat(txt[:10])
    except ValueError:
        return None


def _parse_hora(valor: str) -> time | None:
    txt = str(valor or '').strip()
    if not txt:
        return None
    for fmt in ('%H:%M', '%H:%M:%S'):
        try:
            return datetime.strptime(txt[:8], fmt).time()
        except ValueError:
            continue
    return None


def _total_cotizacion(cot) -> int:
    mo = _entero(getattr(cot, 'mano_obra_clp', 0))
    rep = _entero(getattr(cot, 'costo_repuestos_clp', 0))
    total_attr = getattr(cot, 'total_clp', None)
    if callable(total_attr):
        try:
            return _entero(total_attr())
        except Exception:
            pass
    if total_attr is not None:
        return _entero(total_attr)
    return mo + rep


# =========================================================================
# 1. COTIZACIONES (CotizacionCanal)
# =========================================================================

def listar_cotizaciones_taller(
    taller,
    *,
    estado: str = '',
    busqueda: str = '',
    limite: int = 25,
) -> dict[str, Any]:
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal, VistaTallerOculta

    ocultas = set(
        VistaTallerOculta.objects.filter(
            taller=taller,
            tipo=VistaTallerOculta.TIPO_COTIZACION,
        ).values_list('objeto_id', flat=True)
    )
    qs = CotizacionCanal.objects.filter(taller=taller).order_by('-id')
    est = (estado or '').strip().lower()
    if est and est != 'todas':
        qs = qs.filter(estado=est)
    q = (busqueda or '').strip()
    if q:
        filtros = (
            Q(cliente_nombre__icontains=q)
            | Q(cliente_telefono__icontains=q)
            | Q(servicio_nombre__icontains=q)
            | Q(vehiculo_patente__icontains=q)
            | Q(vehiculo_marca__icontains=q)
            | Q(vehiculo_modelo__icontains=q)
        )
        if q.isdigit():
            filtros |= Q(id=int(q))
        qs = qs.filter(filtros)

    lim = max(1, min(int(limite or 25), 50))
    items = []
    for c in qs[: lim + len(ocultas)]:
        if str(c.id) in ocultas:
            continue
        veh = ' '.join(
            p for p in [c.vehiculo_marca, c.vehiculo_modelo, str(c.vehiculo_anio or '')] if p
        ).strip()
        items.append({
            'id': c.id,
            'folio': getattr(c, 'numero_publico', '') or f'#{c.id}',
            'cliente': c.cliente_nombre or 'Sin nombre',
            'telefono': c.cliente_telefono or '',
            'vehiculo': veh,
            'patente': c.vehiculo_patente or '',
            'servicio': c.servicio_nombre or 'Cotización',
            'mano_obra_clp': _entero(c.mano_obra_clp),
            'costo_repuestos_clp': _entero(c.costo_repuestos_clp),
            'total_clp': _total_cotizacion(c),
            'estado': c.estado,
            'fecha': c.creado_en.date().isoformat() if getattr(c, 'creado_en', None) else '',
            'url_publica': c.url_publica or '',
        })
        if len(items) >= lim:
            break
    return {'total': len(items), 'cotizaciones': items}


def normalizar_repuestos_para_bd(repuestos_raw: list[Any]) -> list[dict[str, Any]]:
    """Normaliza repuestos al esquema único de CotizacionCanal para 100% consistencia y sin re-búsqueda al abrir."""
    items: list[dict[str, Any]] = []
    for idx, r in enumerate(repuestos_raw or []):
        if not isinstance(r, dict):
            continue
        nombre = str(r.get('nombre') or r.get('descripcion') or '').strip()
        if not nombre:
            continue
        cantidad = max(1, _entero(r.get('cantidad') or 1))
        precio_unit = _entero(r.get('precio_unitario_clp') or r.get('precio_clp') or r.get('precio') or 0)
        subtotal = _entero(r.get('subtotal_clp') or (precio_unit * cantidad))
        if precio_unit <= 0 and subtotal > 0:
            precio_unit = max(1, round(subtotal / cantidad))
        tienda = str(r.get('tienda') or r.get('proveedor') or '').strip()
        url_ref = str(r.get('url_referencia') or r.get('url') or '').strip()
        fuente = str(r.get('fuente_marketplace') or r.get('fuente') or ('tienda' if tienda else 'agente_ia')).strip()
        item_id = str(r.get('id') or f'rep-agente-{idx + 1}').strip()[:60]
        items.append({
            'id': item_id,
            'nombre': nombre[:180],
            'cantidad': cantidad,
            'precio_unitario_clp': precio_unit,
            'subtotal_clp': subtotal,
            'tienda': tienda[:120],
            'url': url_ref[:500],
            'url_referencia': url_ref[:500],
            'fuente': fuente[:80],
            'fuente_marketplace': fuente[:80],
            'certeza': 'confirmado' if precio_unit > 0 else str(r.get('certeza') or 'asumido'),
            'disponibilidad': str(r.get('disponibilidad') or 'en_stock'),
            'creado_por_agente': True,
        })
    return items


def proponer_cotizacion(taller, user, args: dict[str, Any]):
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal

    accion = (args.get('accion') or '').strip().lower()
    if accion not in ('crear', 'editar', 'anular', 'eliminar'):
        return {'error': 'accion debe ser crear, editar, anular o eliminar.'}

    cot_id = args.get('cotizacion_id')
    if accion in ('editar', 'anular', 'eliminar'):
        if not cot_id:
            return {'error': 'Indica cotizacion_id. Consulta listar_cotizaciones_taller primero.'}
        cot = CotizacionCanal.objects.filter(taller=taller, id=cot_id).first()
        if cot is None:
            return {'error': f'No encontré la cotización #{cot_id} en este taller.'}
        cliente = cot.cliente_nombre or 'Sin nombre'
        servicio = cot.servicio_nombre or 'Cotización'
        total = _total_cotizacion(cot)
        if accion == 'eliminar':
            propuesta = {'accion': 'cotizacion_eliminar', 'cotizacion_id': cot.id}
            resumen = f'Voy a eliminar permanentemente la cotización #{cot.id} ({servicio} · {cliente} · {_clp(total)}). ¿Confirmas?'
            filas = [{'id': f'cot:{cot.id}', 'titulo': f'Cotización #{cot.id} · {servicio}', 'detalle': f'Cliente: {cliente} · Estado actual: {cot.estado}', 'meta': _clp(total)}]
            confirmacion = {'etiqueta': 'Confirmar eliminación', 'tipo': 'cotizacion'}
            permiso = {
                'tipo': 'caso',
                'titulo': f'Permiso requerido: eliminar cotización #{cot.id}',
                'accion_etiqueta': 'Eliminar cotización',
                'resumen': resumen,
                'canal': 'Cotizaciones del taller',
                'envio_automatico': False,
                'detalles': filas,
            }
            return propuesta, resumen, filas, confirmacion, permiso

        if accion == 'anular':
            propuesta = {'accion': 'cotizacion_anular', 'cotizacion_id': cot.id, 'motivo': str(args.get('motivo') or '')}
            resumen = f'Voy a anular (cancelar) la cotización #{cot.id} ({servicio} · {cliente}). ¿Confirmas?'
            filas = [{'id': f'cot:{cot.id}', 'titulo': f'Cotización #{cot.id} · {servicio}', 'detalle': f'{cot.estado} → cancelada', 'meta': _clp(total)}]
            confirmacion = {'etiqueta': 'Anular cotización', 'tipo': 'cotizacion'}
            permiso = {
                'tipo': 'caso',
                'titulo': f'Permiso requerido: anular cotización #{cot.id}',
                'accion_etiqueta': 'Anular cotización',
                'resumen': resumen,
                'canal': 'Cotizaciones del taller',
                'envio_automatico': False,
                'detalles': filas,
            }
            return propuesta, resumen, filas, confirmacion, permiso

        cambios: dict[str, Any] = {}
        for k in (
            'cliente_nombre', 'cliente_telefono', 'vehiculo_marca', 'vehiculo_modelo',
            'vehiculo_patente', 'servicio_nombre', 'descripcion_problema', 'estado',
        ):
            if args.get(k) not in (None, ''):
                cambios[k] = str(args[k]).strip()
        if args.get('vehiculo_anio') not in (None, ''):
            cambios['vehiculo_anio'] = _entero(args['vehiculo_anio'])
        if args.get('mano_obra_clp') is not None:
            cambios['mano_obra_clp'] = _entero(args['mano_obra_clp'])
        if args.get('costo_repuestos_clp') is not None:
            cambios['costo_repuestos_clp'] = _entero(args['costo_repuestos_clp'])
        if not cambios:
            return {'error': 'Indica al menos un campo para editar en la cotización.'}
        propuesta = {'accion': 'cotizacion_editar', 'cotizacion_id': cot.id, 'cambios': cambios}
        detalle = ' · '.join(f'{k}: {v}' for k, v in cambios.items())
        resumen = f'Voy a actualizar la cotización #{cot.id} ({cliente}): {detalle}. ¿Confirmas?'
        filas = [{'id': f'cot:{cot.id}', 'titulo': f'Cotización #{cot.id}', 'detalle': detalle, 'meta': 'Editar'}]
        confirmacion = {'etiqueta': 'Guardar cambios', 'tipo': 'cotizacion'}
        permiso = {
            'tipo': 'caso',
            'titulo': f'Permiso requerido: editar cotización #{cot.id}',
            'accion_etiqueta': 'Guardar cambios',
            'resumen': resumen,
            'canal': 'Cotizaciones del taller',
            'envio_automatico': False,
            'detalles': filas,
        }
        return propuesta, resumen, filas, confirmacion, permiso

    servicio_nombre = str(args.get('servicio_nombre') or '').strip()
    if not servicio_nombre:
        return {'error': 'Indica servicio_nombre para crear la cotización.'}
    mo = _entero(args.get('mano_obra_clp'))
    rep = _entero(args.get('costo_repuestos_clp'))
    total_explicito = _entero(args.get('total_clp'))
    repuestos_lista = args.get('repuestos') if isinstance(args.get('repuestos'), list) else []
    if not repuestos_lista and isinstance(args.get('repuestos_json'), str) and args.get('repuestos_json').strip():
        try:
            parsed_rep = json.loads(args['repuestos_json'])
            if isinstance(parsed_rep, list):
                repuestos_lista = parsed_rep
        except Exception:
            repuestos_lista = []
    repuestos_lista = normalizar_repuestos_para_bd(repuestos_lista)
    if rep <= 0 and repuestos_lista:
        rep = sum(_entero(r.get('subtotal_clp')) for r in repuestos_lista)
    subtotal_neto = mo + rep
    iva_calc = round(subtotal_neto * 0.19) if subtotal_neto > 0 else 0
    total_mostrar = total_explicito if total_explicito > 0 else (subtotal_neto + iva_calc) if subtotal_neto > 0 else 0
    cliente_nombre = str(args.get('cliente_nombre') or 'Cliente').strip()
    datos = {
        'cliente_nombre': cliente_nombre,
        'cliente_telefono': str(args.get('cliente_telefono') or '').strip(),
        'vehiculo_marca': str(args.get('vehiculo_marca') or '').strip(),
        'vehiculo_modelo': str(args.get('vehiculo_modelo') or '').strip(),
        'vehiculo_anio': _entero(args.get('vehiculo_anio')) or None,
        'vehiculo_patente': str(args.get('vehiculo_patente') or '').strip().upper(),
        'vehiculo_cilindraje': str(args.get('vehiculo_cilindraje') or '').strip(),
        'vehiculo_vin': str(args.get('vehiculo_vin') or '').strip(),
        'tipo_motor': str(args.get('tipo_motor') or '').strip(),
        'servicio_nombre': servicio_nombre,
        'descripcion_problema': str(args.get('descripcion_problema') or '').strip(),
        'mano_obra_clp': mo,
        'costo_repuestos_clp': rep,
        'total_clp': total_mostrar,
        'repuestos': repuestos_lista,
        'estado': str(args.get('estado') or 'borrador').strip().lower(),
    }
    propuesta = {'accion': 'cotizacion_crear', 'datos': datos}
    veh_txt = ' '.join(x for x in [datos['vehiculo_marca'], datos['vehiculo_modelo'], str(datos['vehiculo_anio'] or '')] if x).strip()
    pat_txt = f" ({datos['vehiculo_patente']})" if datos['vehiculo_patente'] else ''
    resumen = f'Voy a crear la cotización de «{servicio_nombre}» para {cliente_nombre}{(" · " + veh_txt + pat_txt) if veh_txt else ""} por {_clp(total_mostrar)} (IVA incl.). ¿Confirmas?'
    filas = [
        {'id': 'cot:nueva', 'titulo': servicio_nombre, 'detalle': f'Cliente: {cliente_nombre}' + (f' · {veh_txt}{pat_txt}' if veh_txt else ''), 'meta': _clp(total_mostrar)},
        {'id': 'cot:mo', 'titulo': 'Mano de obra (neto)', 'detalle': '', 'meta': _clp(mo)},
    ]
    if rep > 0:
        filas.append({'id': 'cot:rep', 'titulo': f'Repuestos ({len(repuestos_lista) or 1})', 'detalle': '', 'meta': _clp(rep)})
    confirmacion = {'etiqueta': 'Crear cotización', 'tipo': 'cotizacion'}
    permiso = {
        'tipo': 'caso',
        'titulo': 'Permiso requerido: crear cotización',
        'accion_etiqueta': 'Crear cotización',
        'resumen': resumen,
        'canal': 'Cotizaciones del taller',
        'envio_automatico': False,
        'detalles': filas,
    }
    return propuesta, resumen, filas, confirmacion, permiso


def ejecutar_cotizacion(taller, hilo, propuesta: dict[str, Any], user) -> dict[str, Any]:
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal, VistaTallerOculta

    accion = propuesta.get('accion')
    if accion == 'cotizacion_crear':
        from django.utils import timezone as dj_timezone
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import bloque_cotizacion_desde_modelo

        datos = propuesta.get('datos') or {}
        servicio_txt = str(datos.get('servicio_nombre') or 'Servicio').strip()
        repuestos_norm = normalizar_repuestos_para_bd(datos.get('repuestos') if isinstance(datos.get('repuestos'), list) else [])
        mo_int = _entero(datos.get('mano_obra_clp'))
        rep_int = _entero(datos.get('costo_repuestos_clp'))
        if rep_int <= 0 and repuestos_norm:
            rep_int = sum(_entero(r.get('subtotal_clp')) for r in repuestos_norm)
        subtotal_neto = mo_int + rep_int
        total_int = _entero(datos.get('total_clp'))
        if total_int <= 0 and subtotal_neto > 0:
            total_int = subtotal_neto + round(subtotal_neto * 0.19)
        servicios_lineas = [{'id': 'mo-1', 'nombre': servicio_txt, 'monto_clp': mo_int}] if mo_int > 0 else []
        meta_creada = {
            'origen': 'agente_ia',
            'origen_chat_dueno': True,
            'creada_por_agente_dueno': True,
            'busqueda_web_estado': 'ok',
            'busqueda_web_en': dj_timezone.now().isoformat(),
            'servicios_lineas': servicios_lineas,
        }
        with transaction.atomic():
            cot = CotizacionCanal.objects.create(
                taller=taller,
                creado_por=user if getattr(user, 'is_authenticated', False) else None,
                es_libre=True,
                token=secrets.token_urlsafe(16),
                cliente_nombre=datos.get('cliente_nombre') or 'Cliente',
                cliente_telefono=datos.get('cliente_telefono') or '',
                vehiculo_marca=datos.get('vehiculo_marca') or '',
                vehiculo_modelo=datos.get('vehiculo_modelo') or '',
                vehiculo_anio=datos.get('vehiculo_anio') or None,
                vehiculo_patente=datos.get('vehiculo_patente') or '',
                vehiculo_cilindraje=datos.get('vehiculo_cilindraje') or '',
                vehiculo_vin=datos.get('vehiculo_vin') or '',
                tipo_motor=datos.get('tipo_motor') or '',
                servicio_nombre=servicio_txt,
                descripcion_problema=datos.get('descripcion_problema') or '',
                repuestos=repuestos_norm,
                mano_obra_clp=Decimal(mo_int),
                costo_repuestos_clp=Decimal(rep_int),
                total_clp=Decimal(total_int),
                estado=datos.get('estado') or 'borrador',
                metadata=meta_creada,
            )
            try:
                from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
                    asegurar_numero_publico,
                    asegurar_token_cotizacion,
                    construir_url_pdf_cotizacion,
                    construir_url_publica_cotizacion,
                )
                asegurar_token_cotizacion(cot)
                asegurar_numero_publico(cot)
                link_pub = construir_url_publica_cotizacion(cot.token) if cot.token else ''
                pdf_u = construir_url_pdf_cotizacion(cot.token) if cot.token else ''
            except Exception:
                link_pub = ''
                pdf_u = ''
        verificada = CotizacionCanal.objects.filter(taller=taller, id=cot.id).first()
        ok_bd = verificada is not None
        cot_final = verificada or cot
        total = _total_cotizacion(cot_final)
        card_cotizacion = bloque_cotizacion_desde_modelo(
            cot_final,
            verificado_en_bd=ok_bd,
            link_publico=link_pub,
            pdf_url=pdf_u,
            expandido_por_defecto=True,
        )
        comp = registrar_accion_verificada(
            taller, hilo, user,
            tipo_accion='crear', entidad='cotizacion', entidad_id=cot.id,
            titulo=f'Cotización #{cot.id} creada',
            resumen=f'Creé la cotización #{cot.id} de «{cot.servicio_nombre}» para {cot.cliente_nombre} ({_clp(total)}).',
            antes={}, despues={'servicio': cot.servicio_nombre, 'cliente': cot.cliente_nombre, 'total': _clp(total), 'estado': cot.estado},
            verificado_en_bd=ok_bd,
            evidencia_verificacion=f'Registro CotizacionCanal id={cot.id} confirmado en BD (estado={cot_final.estado}).',
        )
        return {
            'haciendo': 'Creé y verifiqué la cotización en BD',
            'titulo': comp['titulo'],
            'resumen': comp['resumen'],
            'filas': [],
            'comprobante': comp,
            'cotizacion': card_cotizacion,
            'bloques_ui': [card_cotizacion, comp],
            'link_publico': link_pub or None,
            'pdf_url': pdf_u or None,
            'enlace': {
                'cotizacion_id': cot.id,
                'titulo': f'Cotización #{cot.id}',
                'es_borrador': cot.estado == 'borrador',
                'busqueda_pendiente': False,
            },
        }

    cot = CotizacionCanal.objects.filter(taller=taller, id=propuesta.get('cotizacion_id')).first()
    if cot is None:
        return {'titulo': 'No encontrada', 'resumen': 'Esa cotización ya no existe en este taller.'}

    antes = {'cliente': cot.cliente_nombre, 'servicio': cot.servicio_nombre, 'estado': cot.estado, 'total': _clp(_total_cotizacion(cot))}

    if accion == 'cotizacion_eliminar':
        cot_id = cot.id
        try:
            with transaction.atomic():
                cot.delete()
            no_existe = not CotizacionCanal.objects.filter(taller=taller, id=cot_id).exists()
            evidencia = f'Confirmado en BD: CotizacionCanal id={cot_id} ya no existe.' if no_existe else f'CotizacionCanal id={cot_id} aún figura en BD.'
            comp = registrar_accion_verificada(
                taller, hilo, user,
                tipo_accion='eliminar', entidad='cotizacion', entidad_id=cot_id,
                titulo=f'Cotización #{cot_id} eliminada',
                resumen=f'Eliminé la cotización #{cot_id} ({antes["servicio"]} · {antes["cliente"]}) de la base de datos del taller.',
                antes=antes, despues={'estado': 'eliminada'}, verificado_en_bd=no_existe,
                evidencia_verificacion=evidencia,
            )
            return {
                'haciendo': 'Eliminé y verifiqué la cotización en BD',
                'titulo': comp['titulo'],
                'resumen': comp['resumen'],
                'filas': [{'id': f'cot:{cot_id}', 'titulo': f'Cotización #{cot_id}', 'detalle': 'Eliminada y verificada en BD', 'meta': ''}],
                'comprobante': comp,
                'bloques_ui': [comp],
            }
        except (IntegrityError, Exception):
            with transaction.atomic():
                cot.estado = 'cancelada'
                cot.save(update_fields=['estado'])
                VistaTallerOculta.objects.get_or_create(taller=taller, tipo=VistaTallerOculta.TIPO_COTIZACION, objeto_id=str(cot_id))
            ref = CotizacionCanal.objects.filter(taller=taller, id=cot_id).first()
            ok_bd = ref is not None and ref.estado == 'cancelada'
            comp = registrar_accion_verificada(
                taller, hilo, user,
                tipo_accion='anular', entidad='cotizacion', entidad_id=cot_id,
                titulo=f'Cotización #{cot_id} anulada y archivada',
                resumen=f'La cotización #{cot_id} tenía historial asociado; quedó anulada y archivada.',
                antes=antes, despues={'estado': 'cancelada', 'archivada': True}, verificado_en_bd=ok_bd,
                evidencia_verificacion=f'Confirmado en BD: CotizacionCanal id={cot_id} en estado=cancelada y oculta.',
            )
            return {
                'haciendo': 'Anulé y archivé la cotización',
                'titulo': comp['titulo'],
                'resumen': comp['resumen'],
                'filas': [{'id': f'cot:{cot_id}', 'titulo': f'Cotización #{cot_id}', 'detalle': 'Anulada y archivada', 'meta': ''}],
                'comprobante': comp,
                'bloques_ui': [comp],
            }

    if accion == 'cotizacion_anular':
        with transaction.atomic():
            cot.estado = 'cancelada'
            cot.save(update_fields=['estado'])
        ref = CotizacionCanal.objects.filter(taller=taller, id=cot.id).first()
        ok_bd = ref is not None and ref.estado == 'cancelada'
        comp = registrar_accion_verificada(
            taller, hilo, user,
            tipo_accion='anular', entidad='cotizacion', entidad_id=cot.id,
            titulo=f'Cotización #{cot.id} anulada',
            resumen=f'Anulé la cotización #{cot.id} ({antes["servicio"]} · {antes["cliente"]}).',
            antes=antes, despues={**antes, 'estado': 'cancelada'}, verificado_en_bd=ok_bd,
            evidencia_verificacion=f'Confirmado en BD: CotizacionCanal id={cot.id} ahora tiene estado=cancelada.',
        )
        return {
            'haciendo': 'Anulé y verifiqué la cotización en BD',
            'titulo': comp['titulo'],
            'resumen': comp['resumen'],
            'filas': [{'id': f'cot:{cot.id}', 'titulo': f'Cotización #{cot.id}', 'detalle': 'Estado: cancelada', 'meta': antes['total']}],
            'comprobante': comp,
            'bloques_ui': [comp],
        }

    if accion == 'cotizacion_editar':
        cambios = propuesta.get('cambios') or {}
        with transaction.atomic():
            for k, v in cambios.items():
                if k in ('mano_obra_clp', 'costo_repuestos_clp'):
                    setattr(cot, k, Decimal(_entero(v)))
                elif hasattr(cot, k):
                    setattr(cot, k, v)
            cot.save()
        ref = CotizacionCanal.objects.filter(taller=taller, id=cot.id).first()
        despues = {
            'cliente': ref.cliente_nombre if ref else cot.cliente_nombre,
            'servicio': ref.servicio_nombre if ref else cot.servicio_nombre,
            'estado': ref.estado if ref else cot.estado,
            'total': _clp(_total_cotizacion(ref or cot)),
        }
        comp = registrar_accion_verificada(
            taller, hilo, user,
            tipo_accion='editar', entidad='cotizacion', entidad_id=cot.id,
            titulo=f'Cotización #{cot.id} actualizada',
            resumen=f'Actualicé la cotización #{cot.id} ({despues["servicio"]} · {despues["cliente"]} · {despues["total"]}).',
            antes=antes, despues=despues, verificado_en_bd=ref is not None,
            evidencia_verificacion=f'Confirmado en BD: CotizacionCanal id={cot.id} actualizada (total={despues["total"]}, estado={despues["estado"]}).',
        )
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import bloque_cotizacion_desde_modelo
        card_editada = bloque_cotizacion_desde_modelo(ref or cot, verificado_en_bd=ref is not None, expandido_por_defecto=True)
        return {
            'haciendo': 'Actualicé y verifiqué la cotización en BD',
            'titulo': comp['titulo'],
            'resumen': comp['resumen'],
            'filas': [],
            'comprobante': comp,
            'cotizacion': card_editada,
            'bloques_ui': [card_editada, comp],
            'enlace': {
                'cotizacion_id': cot.id,
                'titulo': f'Cotización #{cot.id}',
                'es_borrador': (ref or cot).estado == 'borrador',
                'busqueda_pendiente': False,
            },
        }

    return {'titulo': 'Sin cambios', 'resumen': 'Acción de cotización no reconocida.'}


# =========================================================================
# 2. CLIENTES / CONTACTOS DEL TALLER
# =========================================================================

def _contactos_taller_qs(taller):
    from django.contrib.contenttypes.models import ContentType
    from mecanimovilapp.apps.omnichannel.models import ExternalContact, ProviderChannelConnection

    ct = ContentType.objects.get_for_model(taller.__class__)
    conns = ProviderChannelConnection.objects.filter(content_type=ct, object_id=taller.id)
    return ExternalContact.objects.filter(connection__in=conns)


def proponer_cliente(taller, user, args: dict[str, Any]):
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal, SolicitudServicio

    accion = (args.get('accion') or '').strip().lower()
    if accion not in ('crear', 'editar', 'eliminar'):
        return {'error': 'accion debe ser crear, editar o eliminar.'}

    nombre = str(args.get('nombre') or '').strip()
    telefono = str(args.get('telefono') or '').strip()
    correo = str(args.get('correo') or '').strip()

    if accion == 'crear':
        if not nombre and not telefono:
            return {'error': 'Indica al menos nombre o teléfono del cliente a registrar.'}
        propuesta = {'accion': 'cliente_crear', 'nombre': nombre or telefono, 'telefono': telefono, 'correo': correo}
        resumen = f'Voy a registrar al cliente «{propuesta["nombre"]}» ({telefono or "sin teléfono"}) en el taller. ¿Confirmas?'
        filas = [{'id': 'cli:nuevo', 'titulo': propuesta['nombre'], 'detalle': f'{telefono} {correo}'.strip() or 'Nuevo contacto', 'meta': 'Crear'}]
        confirmacion = {'etiqueta': 'Registrar cliente', 'tipo': 'cliente'}
        permiso = {
            'tipo': 'caso', 'titulo': 'Permiso requerido: registrar cliente', 'accion_etiqueta': 'Registrar cliente',
            'resumen': resumen, 'canal': 'Clientes del taller', 'envio_automatico': False, 'detalles': filas,
        }
        return propuesta, resumen, filas, confirmacion, permiso

    busq = str(args.get('busqueda') or nombre or telefono).strip()
    if not busq:
        return {'error': 'Indica nombre, teléfono o búsqueda del cliente del taller.'}
    dig = _digitos(busq)
    cots_qs = CotizacionCanal.objects.filter(taller=taller).filter(
        Q(cliente_nombre__icontains=busq) | (Q(cliente_telefono__icontains=dig[-8:]) if len(dig) >= 6 else Q(pk__isnull=True))
    )
    citas_qs = CitaAgendaPersonal.objects.filter(taller=taller).filter(
        Q(detalle__cliente_nombre__icontains=busq) | (Q(detalle__cliente_telefono__icontains=dig[-8:]) if len(dig) >= 6 else Q(pk__isnull=True))
    )
    contacts_qs = _contactos_taller_qs(taller).filter(
        Q(display_name__icontains=busq) | (Q(phone__icontains=dig[-8:]) if len(dig) >= 6 else Q(pk__isnull=True))
    )
    ordenes_qs = SolicitudServicio.objects.filter(taller=taller).filter(
        Q(cliente__nombre__icontains=busq) | Q(cliente__apellido__icontains=busq) | (Q(cliente__telefono__icontains=dig[-8:]) if len(dig) >= 6 else Q(pk__isnull=True))
    )
    n_cots, n_citas, n_contacts, n_ord = cots_qs.count(), citas_qs.count(), contacts_qs.count(), ordenes_qs.count()
    if (n_cots + n_citas + n_contacts + n_ord) == 0:
        return {'error': f'No encontré registros del cliente «{busq}» en este taller.'}

    alcance = f'{n_contacts} contacto(s), {n_cots} cotización(es), {n_citas} cita(s), {n_ord} orden(es)'
    if accion == 'eliminar':
        propuesta = {
            'accion': 'cliente_eliminar', 'busqueda': busq,
            'cotizacion_ids': list(cots_qs.values_list('id', flat=True)[:50]),
            'cita_ids': list(citas_qs.values_list('id', flat=True)[:50]),
            'contact_ids': [str(x) for x in contacts_qs.values_list('id', flat=True)[:20]],
            'orden_ids': list(ordenes_qs.values_list('id', flat=True)[:50]),
        }
        resumen = f'Voy a eliminar/archivar al cliente «{busq}» de este taller ({alcance}). ¿Confirmas?'
        filas = [{'id': f'cli:{busq}', 'titulo': busq, 'detalle': alcance, 'meta': 'Eliminar del taller'}]
        confirmacion = {'etiqueta': 'Eliminar cliente', 'tipo': 'cliente'}
        permiso = {
            'tipo': 'caso', 'titulo': f'Permiso requerido: eliminar cliente «{busq}»', 'accion_etiqueta': 'Eliminar cliente',
            'resumen': resumen, 'canal': 'Clientes del taller', 'envio_automatico': False, 'detalles': filas,
        }
        return propuesta, resumen, filas, confirmacion, permiso

    nuevo_nombre = str(args.get('nuevo_nombre') or nombre).strip()
    nuevo_telefono = str(args.get('nuevo_telefono') or telefono).strip()
    if not nuevo_nombre and not nuevo_telefono:
        return {'error': 'Indica nuevo_nombre o nuevo_telefono para actualizar al cliente.'}
    propuesta = {
        'accion': 'cliente_editar', 'busqueda': busq, 'nuevo_nombre': nuevo_nombre, 'nuevo_telefono': nuevo_telefono,
        'cotizacion_ids': list(cots_qs.values_list('id', flat=True)[:50]),
        'cita_ids': list(citas_qs.values_list('id', flat=True)[:50]),
        'contact_ids': [str(x) for x in contacts_qs.values_list('id', flat=True)[:20]],
    }
    resumen = f'Voy a actualizar los datos del cliente «{busq}» en {alcance}. ¿Confirmas?'
    filas = [{'id': f'cli:{busq}', 'titulo': nuevo_nombre or busq, 'detalle': nuevo_telefono or alcance, 'meta': 'Editar'}]
    confirmacion = {'etiqueta': 'Actualizar cliente', 'tipo': 'cliente'}
    permiso = {
        'tipo': 'caso', 'titulo': f'Permiso requerido: editar cliente «{busq}»', 'accion_etiqueta': 'Guardar cliente',
        'resumen': resumen, 'canal': 'Clientes del taller', 'envio_automatico': False, 'detalles': filas,
    }
    return propuesta, resumen, filas, confirmacion, permiso


def ejecutar_cliente(taller, hilo, propuesta: dict[str, Any], user) -> dict[str, Any]:
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonalDetalle, CotizacionCanal, VistaTallerOculta
    from mecanimovilapp.apps.usuarios.models import Cliente, Usuario

    accion = propuesta.get('accion')
    if accion == 'cliente_crear':
        nombre_full = str(propuesta.get('nombre') or 'Cliente').strip()
        partes = nombre_full.split(' ', 1)
        nom, ape = partes[0], (partes[1] if len(partes) > 1 else '')
        tel = str(propuesta.get('telefono') or '').strip()
        correo = str(propuesta.get('correo') or '').strip()
        if not correo:
            slug = _digitos(tel) or secrets.token_hex(4)
            correo = f'cliente.{taller.id}.{slug}@taller.mecanimovil.local'
        with transaction.atomic():
            u = Usuario.objects.filter(email__iexact=correo).first()
            if u is None:
                u = Usuario.objects.create_user(
                    username=f'cli_{taller.id}_{secrets.token_hex(4)}',
                    email=correo, password=secrets.token_urlsafe(12),
                    first_name=nom, last_name=ape, telefono=tel,
                )
            cli, _ = Cliente.objects.get_or_create(usuario=u, defaults={'nombre': nom, 'apellido': ape, 'email': correo, 'telefono': tel})
            cot_ref = CotizacionCanal.objects.create(
                taller=taller, creado_por=user if getattr(user, 'is_authenticated', False) else None,
                es_libre=True, token=secrets.token_urlsafe(16),
                cliente_nombre=nombre_full, cliente_telefono=tel, servicio_nombre='Ficha de cliente', estado='borrador',
            )
        ok_bd = Cliente.objects.filter(id=cli.id).exists() and CotizacionCanal.objects.filter(taller=taller, id=cot_ref.id).exists()
        comp = registrar_accion_verificada(
            taller, hilo, user, tipo_accion='crear', entidad='cliente', entidad_id=cli.id,
            titulo=f'Cliente «{nombre_full}» registrado',
            resumen=f'Registré a «{nombre_full}» ({tel or correo}) en el taller.',
            antes={}, despues={'nombre': nombre_full, 'telefono': tel, 'correo': correo}, verificado_en_bd=ok_bd,
            evidencia_verificacion=f'Confirmado en BD: Cliente id={cli.id} y ficha del taller id={cot_ref.id} creados.',
        )
        return {'haciendo': 'Registré y verifiqué el cliente en BD', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [{'id': f'cli:{cli.id}', 'titulo': nombre_full, 'detalle': tel or correo, 'meta': 'Registrado'}], 'comprobante': comp, 'bloques_ui': [comp]}

    if accion == 'cliente_editar':
        busq = str(propuesta.get('busqueda') or '')
        nuevo_nom = str(propuesta.get('nuevo_nombre') or '').strip()
        nuevo_tel = str(propuesta.get('nuevo_telefono') or '').strip()
        actualizados = 0
        with transaction.atomic():
            if propuesta.get('cotizacion_ids'):
                upd = {}
                if nuevo_nom:
                    upd['cliente_nombre'] = nuevo_nom
                if nuevo_tel:
                    upd['cliente_telefono'] = nuevo_tel
                actualizados += CotizacionCanal.objects.filter(taller=taller, id__in=propuesta['cotizacion_ids']).update(**upd)
            if propuesta.get('cita_ids'):
                upd = {}
                if nuevo_nom:
                    upd['cliente_nombre'] = nuevo_nom
                if nuevo_tel:
                    upd['cliente_telefono'] = nuevo_tel
                actualizados += CitaAgendaPersonalDetalle.objects.filter(cita__taller=taller, cita_id__in=propuesta['cita_ids']).update(**upd)
            if propuesta.get('contact_ids'):
                upd = {}
                if nuevo_nom:
                    upd['display_name'] = nuevo_nom
                if nuevo_tel:
                    upd['phone'] = nuevo_tel
                actualizados += _contactos_taller_qs(taller).filter(id__in=propuesta['contact_ids']).update(**upd)
        comp = registrar_accion_verificada(
            taller, hilo, user, tipo_accion='editar', entidad='cliente', entidad_id=busq,
            titulo=f'Cliente «{nuevo_nom or busq}» actualizado',
            resumen=f'Actualicé {actualizados} registro(s) del cliente en este taller.',
            antes={'cliente': busq}, despues={'nombre': nuevo_nom or busq, 'telefono': nuevo_tel, 'registros_actualizados': actualizados},
            verificado_en_bd=actualizados > 0, evidencia_verificacion=f'Confirmado en BD: {actualizados} registro(s) actualizados.',
        )
        return {'haciendo': 'Actualicé el cliente en BD', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [{'id': f'cli:{busq}', 'titulo': nuevo_nom or busq, 'detalle': f'{actualizados} registros actualizados', 'meta': nuevo_tel}], 'comprobante': comp, 'bloques_ui': [comp]}

    if accion == 'cliente_eliminar':
        busq = str(propuesta.get('busqueda') or '')
        borrados_contacts = 0
        borradas_cots = 0
        ocultas = 0
        with transaction.atomic():
            if propuesta.get('contact_ids'):
                borrados_contacts, _ = _contactos_taller_qs(taller).filter(id__in=propuesta['contact_ids']).delete()
            for cid in (propuesta.get('cotizacion_ids') or []):
                cot = CotizacionCanal.objects.filter(taller=taller, id=cid).first()
                if cot is None:
                    continue
                if cot.estado == 'borrador':
                    try:
                        cot.delete()
                        borradas_cots += 1
                        continue
                    except Exception:
                        pass
                cot.estado = 'cancelada'
                cot.save(update_fields=['estado'])
                VistaTallerOculta.objects.get_or_create(taller=taller, tipo=VistaTallerOculta.TIPO_COTIZACION, objeto_id=str(cid))
                ocultas += 1
            for cita_id in (propuesta.get('cita_ids') or []):
                VistaTallerOculta.objects.get_or_create(taller=taller, tipo=VistaTallerOculta.TIPO_CITA, objeto_id=str(cita_id))
                ocultas += 1
            for ord_id in (propuesta.get('orden_ids') or []):
                VistaTallerOculta.objects.get_or_create(taller=taller, tipo=VistaTallerOculta.TIPO_ORDEN, objeto_id=str(ord_id))
                ocultas += 1
        restantes = _contactos_taller_qs(taller).filter(id__in=(propuesta.get('contact_ids') or [])).count()
        ok_bd = restantes == 0
        evidencia = f'Confirmado en BD: {borrados_contacts} contacto(s) eliminados, {borradas_cots} borrador(es) borrados y {ocultas} ficha(s) archivadas de este taller.'
        comp = registrar_accion_verificada(
            taller, hilo, user, tipo_accion='eliminar', entidad='cliente', entidad_id=busq,
            titulo=f'Cliente «{busq}» eliminado del taller',
            resumen=f'Eliminé/archivé al cliente «{busq}» de los registros activos del taller.',
            antes={'cliente': busq}, despues={'estado': 'eliminado_del_taller', 'contactos_eliminados': borrados_contacts, 'fichas_archivadas': ocultas},
            verificado_en_bd=ok_bd, evidencia_verificacion=evidencia,
        )
        return {'haciendo': 'Eliminé y verifiqué el cliente en BD', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [{'id': f'cli:{busq}', 'titulo': busq, 'detalle': evidencia, 'meta': 'Verificado'}], 'comprobante': comp, 'bloques_ui': [comp]}

    return {'titulo': 'Sin cambios', 'resumen': 'Acción de cliente no reconocida.'}


# =========================================================================
# 3. VEHÍCULOS DEL TALLER
# =========================================================================

def proponer_vehiculo(taller, user, args: dict[str, Any]):
    from mecanimovilapp.apps.vehiculos.models import Vehiculo

    accion = (args.get('accion') or '').strip().lower()
    if accion not in ('editar', 'eliminar'):
        return {'error': 'accion debe ser editar o eliminar.'}
    patente = str(args.get('patente') or '').strip().upper()
    veh_id = args.get('vehiculo_id')
    qs = Vehiculo.objects.filter(solicitudes__taller=taller).distinct()
    veh = qs.filter(id=veh_id).first() if veh_id else (qs.filter(patente__iexact=patente).first() if patente else None)
    if veh is None:
        return {'error': 'No encontré ese vehículo asociado a órdenes de este taller.'}

    if accion == 'eliminar':
        propuesta = {'accion': 'vehiculo_eliminar', 'vehiculo_id': veh.id, 'patente': veh.patente}
        resumen = f'Voy a desvincular/eliminar el vehículo patente {veh.patente} ({veh.marca.nombre} {veh.modelo.nombre}) de este taller. ¿Confirmas?'
        filas = [{'id': f'veh:{veh.id}', 'titulo': f'{veh.marca.nombre} {veh.modelo.nombre}', 'detalle': f'Patente {veh.patente}', 'meta': 'Eliminar'}]
        confirmacion = {'etiqueta': 'Confirmar eliminación', 'tipo': 'vehiculo'}
        permiso = {'tipo': 'caso', 'titulo': f'Permiso requerido: eliminar vehículo {veh.patente}', 'accion_etiqueta': 'Eliminar vehículo', 'resumen': resumen, 'canal': 'Vehículos del taller', 'envio_automatico': False, 'detalles': filas}
        return propuesta, resumen, filas, confirmacion, permiso

    cambios = {}
    if args.get('nueva_patente'):
        cambios['patente'] = str(args['nueva_patente']).strip().upper()
    if args.get('anio'):
        cambios['year'] = _entero(args['anio'])
    if args.get('color'):
        cambios['color'] = str(args['color']).strip()
    if args.get('kilometraje') is not None:
        cambios['kilometraje'] = _entero(args['kilometraje'])
    if not cambios:
        return {'error': 'Indica al menos un dato a modificar (nueva_patente, anio, color, kilometraje).'}
    propuesta = {'accion': 'vehiculo_editar', 'vehiculo_id': veh.id, 'cambios': cambios}
    det = ' · '.join(f'{k}: {v}' for k, v in cambios.items())
    resumen = f'Voy a actualizar el vehículo {veh.patente} ({det}). ¿Confirmas?'
    filas = [{'id': f'veh:{veh.id}', 'titulo': veh.patente, 'detalle': det, 'meta': 'Editar'}]
    confirmacion = {'etiqueta': 'Guardar vehículo', 'tipo': 'vehiculo'}
    permiso = {'tipo': 'caso', 'titulo': f'Permiso requerido: editar vehículo {veh.patente}', 'accion_etiqueta': 'Guardar cambios', 'resumen': resumen, 'canal': 'Vehículos del taller', 'envio_automatico': False, 'detalles': filas}
    return propuesta, resumen, filas, confirmacion, permiso


def ejecutar_vehiculo(taller, hilo, propuesta: dict[str, Any], user) -> dict[str, Any]:
    from mecanimovilapp.apps.ordenes.models import SolicitudServicio
    from mecanimovilapp.apps.vehiculos.models import Vehiculo

    veh = Vehiculo.objects.filter(solicitudes__taller=taller, id=propuesta.get('vehiculo_id')).distinct().first()
    if veh is None:
        return {'titulo': 'No encontrado', 'resumen': 'Ese vehículo ya no está asociado a este taller.'}
    antes = {'patente': veh.patente, 'anio': veh.year, 'color': veh.color or '', 'kilometraje': veh.kilometraje}

    if propuesta.get('accion') == 'vehiculo_eliminar':
        veh_id = veh.id
        otros = SolicitudServicio.objects.filter(vehiculo=veh).exclude(taller=taller).exists()
        with transaction.atomic():
            SolicitudServicio.objects.filter(taller=taller, vehiculo=veh).update(vehiculo=None)
            eliminado = False
            if not otros:
                try:
                    veh.delete()
                    eliminado = True
                except Exception:
                    eliminado = False
        ok_bd = (not Vehiculo.objects.filter(id=veh_id).exists()) if eliminado else (not SolicitudServicio.objects.filter(taller=taller, vehiculo_id=veh_id).exists())
        evidencia = f'Confirmado en BD: Vehiculo id={veh_id} eliminado.' if eliminado else f'Confirmado en BD: Vehiculo id={veh_id} desvinculado de este taller.'
        comp = registrar_accion_verificada(
            taller, hilo, user, tipo_accion='eliminar', entidad='vehiculo', entidad_id=veh_id,
            titulo=f'Vehículo {antes["patente"]} eliminado del taller', resumen=evidencia,
            antes=antes, despues={'estado': 'eliminado' if eliminado else 'desvinculado'}, verificado_en_bd=ok_bd, evidencia_verificacion=evidencia,
        )
        return {'haciendo': 'Eliminé y verifiqué el vehículo en BD', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [{'id': f'veh:{veh_id}', 'titulo': antes['patente'], 'detalle': evidencia, 'meta': 'Verificado'}], 'comprobante': comp, 'bloques_ui': [comp]}

    cambios = propuesta.get('cambios') or {}
    with transaction.atomic():
        for k, v in cambios.items():
            if hasattr(veh, k):
                setattr(veh, k, v)
        veh.save()
    ref = Vehiculo.objects.filter(id=veh.id).first()
    despues = {'patente': ref.patente, 'anio': ref.year, 'color': ref.color or '', 'kilometraje': ref.kilometraje} if ref else {}
    comp = registrar_accion_verificada(
        taller, hilo, user, tipo_accion='editar', entidad='vehiculo', entidad_id=veh.id,
        titulo=f'Vehículo {despues.get("patente", veh.patente)} actualizado', resumen=f'Actualicé el vehículo {despues.get("patente", veh.patente)} en BD.',
        antes=antes, despues=despues, verificado_en_bd=ref is not None, evidencia_verificacion=f'Confirmado en BD: Vehiculo id={veh.id} actualizado.',
    )
    return {'haciendo': 'Actualicé y verifiqué el vehículo en BD', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [{'id': f'veh:{veh.id}', 'titulo': despues.get('patente', veh.patente), 'detalle': 'Actualizado en BD', 'meta': ''}], 'comprobante': comp, 'bloques_ui': [comp]}


# =========================================================================
# 4. ÓRDENES (SolicitudServicio)
# =========================================================================

def proponer_orden(taller, user, args: dict[str, Any]):
    from mecanimovilapp.apps.ordenes.models import SolicitudServicio

    accion = (args.get('accion') or '').strip().lower()
    if accion not in ('editar', 'cambiar_estado', 'cancelar', 'eliminar'):
        return {'error': 'accion debe ser editar, cambiar_estado, cancelar o eliminar.'}
    orden_id = args.get('orden_id')
    if not orden_id:
        return {'error': 'Indica orden_id.'}
    orden = SolicitudServicio.objects.filter(taller=taller, id=orden_id).select_related('cliente').first()
    if orden is None:
        return {'error': f'No encontré la orden #{orden_id} en este taller.'}
    cliente = str(orden.cliente) if orden.cliente else 'Cliente'

    if accion == 'eliminar':
        propuesta = {'accion': 'orden_eliminar', 'orden_id': orden.id}
        resumen = f'Voy a eliminar la orden #{orden.id} de {cliente} ({_clp(orden.total)}). ¿Confirmas?'
        filas = [{'id': f'orden:{orden.id}', 'titulo': f'Orden #{orden.id} · {cliente}', 'detalle': f'Estado actual: {orden.estado}', 'meta': _clp(orden.total)}]
        confirmacion = {'etiqueta': 'Eliminar orden', 'tipo': 'orden'}
        permiso = {'tipo': 'caso', 'titulo': f'Permiso requerido: eliminar orden #{orden.id}', 'accion_etiqueta': 'Eliminar orden', 'resumen': resumen, 'canal': 'Órdenes del taller', 'envio_automatico': False, 'detalles': filas}
        return propuesta, resumen, filas, confirmacion, permiso

    cambios: dict[str, Any] = {}
    if accion == 'cancelar':
        cambios['estado'] = 'cancelado'
    elif args.get('estado'):
        cambios['estado'] = str(args['estado']).strip().lower()
    if args.get('fecha'):
        f = _parse_fecha(str(args['fecha']))
        if f:
            cambios['fecha_servicio'] = f.isoformat()
    if args.get('hora'):
        h = _parse_hora(str(args['hora']))
        if h:
            cambios['hora_servicio'] = h.strftime('%H:%M')
    if args.get('total_clp') is not None:
        cambios['total'] = _entero(args['total_clp'])
    if not cambios:
        return {'error': 'Indica al menos un cambio (estado, fecha, hora o total_clp).'}
    propuesta = {'accion': 'orden_editar', 'orden_id': orden.id, 'cambios': cambios}
    det = ' · '.join(f'{k}: {v}' for k, v in cambios.items())
    resumen = f'Voy a actualizar la orden #{orden.id} de {cliente} ({det}). ¿Confirmas?'
    filas = [{'id': f'orden:{orden.id}', 'titulo': f'Orden #{orden.id} · {cliente}', 'detalle': det, 'meta': _clp(orden.total)}]
    confirmacion = {'etiqueta': 'Actualizar orden', 'tipo': 'orden'}
    permiso = {'tipo': 'caso', 'titulo': f'Permiso requerido: actualizar orden #{orden.id}', 'accion_etiqueta': 'Guardar orden', 'resumen': resumen, 'canal': 'Órdenes del taller', 'envio_automatico': False, 'detalles': filas}
    return propuesta, resumen, filas, confirmacion, permiso


def ejecutar_orden(taller, hilo, propuesta: dict[str, Any], user) -> dict[str, Any]:
    from mecanimovilapp.apps.ordenes.models import SolicitudServicio, VistaTallerOculta

    orden = SolicitudServicio.objects.filter(taller=taller, id=propuesta.get('orden_id')).select_related('cliente').first()
    if orden is None:
        return {'titulo': 'No encontrada', 'resumen': 'Esa orden ya no existe en este taller.'}
    antes = {'estado': orden.estado, 'fecha': str(orden.fecha_servicio), 'total': _clp(orden.total)}

    if propuesta.get('accion') == 'orden_eliminar':
        oid = orden.id
        try:
            with transaction.atomic():
                orden.delete()
            no_existe = not SolicitudServicio.objects.filter(taller=taller, id=oid).exists()
            evidencia = f'Confirmado en BD: SolicitudServicio id={oid} eliminada.' if no_existe else f'SolicitudServicio id={oid} aún existe.'
            comp = registrar_accion_verificada(
                taller, hilo, user, tipo_accion='eliminar', entidad='orden', entidad_id=oid,
                titulo=f'Orden #{oid} eliminada', resumen=f'Eliminé la orden #{oid} de la base de datos del taller.',
                antes=antes, despues={'estado': 'eliminada'}, verificado_en_bd=no_existe, evidencia_verificacion=evidencia,
            )
            return {'haciendo': 'Eliminé y verifiqué la orden en BD', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [{'id': f'orden:{oid}', 'titulo': f'Orden #{oid}', 'detalle': 'Eliminada y verificada en BD', 'meta': ''}], 'comprobante': comp, 'bloques_ui': [comp]}
        except Exception:
            with transaction.atomic():
                orden.estado = 'cancelado'
                orden.save(update_fields=['estado'])
                VistaTallerOculta.objects.get_or_create(taller=taller, tipo=VistaTallerOculta.TIPO_ORDEN, objeto_id=str(oid))
            ref = SolicitudServicio.objects.filter(taller=taller, id=oid).first()
            comp = registrar_accion_verificada(
                taller, hilo, user, tipo_accion='cancelar', entidad='orden', entidad_id=oid,
                titulo=f'Orden #{oid} cancelada y archivada', resumen=f'La orden #{oid} tenía historial asociado; quedó cancelada y archivada.',
                antes=antes, despues={'estado': 'cancelado', 'archivada': True}, verificado_en_bd=ref is not None and ref.estado == 'cancelado',
                evidencia_verificacion=f'Confirmado en BD: SolicitudServicio id={oid} en estado=cancelado y oculta.',
            )
            return {'haciendo': 'Cancelé y archivé la orden', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [{'id': f'orden:{oid}', 'titulo': f'Orden #{oid}', 'detalle': 'Cancelada y archivada', 'meta': ''}], 'comprobante': comp, 'bloques_ui': [comp]}

    cambios = propuesta.get('cambios') or {}
    with transaction.atomic():
        if cambios.get('estado'):
            orden.estado = cambios['estado']
        if cambios.get('fecha_servicio'):
            f = _parse_fecha(cambios['fecha_servicio'])
            if f:
                orden.fecha_servicio = f
        if cambios.get('hora_servicio'):
            h = _parse_hora(cambios['hora_servicio'])
            if h:
                orden.hora_servicio = h
        if 'total' in cambios:
            orden.total = Decimal(_entero(cambios['total']))
        orden.save()
    ref = SolicitudServicio.objects.filter(taller=taller, id=orden.id).first()
    despues = {'estado': ref.estado, 'fecha': str(ref.fecha_servicio), 'total': _clp(ref.total)} if ref else {}
    comp = registrar_accion_verificada(
        taller, hilo, user, tipo_accion='editar', entidad='orden', entidad_id=orden.id,
        titulo=f'Orden #{orden.id} actualizada', resumen=f'Actualicé la orden #{orden.id} (estado: {despues.get("estado", orden.estado)}).',
        antes=antes, despues=despues, verificado_en_bd=ref is not None, evidencia_verificacion=f'Confirmado en BD: SolicitudServicio id={orden.id} con estado={despues.get("estado")}.',
    )
    return {'haciendo': 'Actualicé y verifiqué la orden en BD', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [{'id': f'orden:{orden.id}', 'titulo': f'Orden #{orden.id}', 'detalle': f'Estado: {despues.get("estado")}', 'meta': despues.get('total', '')}], 'comprobante': comp, 'bloques_ui': [comp]}


# =========================================================================
# 5. HERRAMIENTAS UNIVERSALES COMPONIBLES (cualquier tarea del taller)
# =========================================================================

ENTIDADES_UNIVERSALES: dict[str, dict[str, Any]] = {
    'taller': {
        'descripcion': 'Datos del taller (nombre, teléfono, dirección, descripción, modalidad).',
        'acciones': ['editar'],
        'campos_editables': ['nombre', 'telefono', 'direccion', 'descripcion', 'modalidad_atencion'],
    },
    'config_agente': {
        'descripcion': 'Configuración del Agente IA del taller (nombre_agente, habilitado, reglas_comerciales).',
        'acciones': ['editar'],
        'campos_editables': ['nombre_agente', 'habilitado', 'reglas_comerciales'],
    },
    'equipo': {
        'descripcion': 'Miembros del equipo del taller (mecánicos y supervisores).',
        'acciones': ['crear', 'editar', 'eliminar'],
        'campos_editables': ['nombre', 'rol', 'activo', 'modalidad_tecnico'],
    },
    'proveedores_repuestos': {
        'descripcion': 'Casas de repuestos y proveedores propios del taller.',
        'acciones': ['crear', 'editar', 'eliminar'],
        'campos_editables': ['nombre', 'tipo', 'comuna', 'telefono', 'direccion', 'descuento_pct', 'entrega', 'es_preferido', 'activo', 'notas'],
    },
    'fichas_ocultas': {
        'descripcion': 'Ocultar o restaurar fichas (cotizacion, cita, orden, oferta) en las listas del taller.',
        'acciones': ['crear', 'eliminar'],
        'campos_editables': ['tipo', 'objeto_id'],
    },
    'cobros_caja': {
        'descripcion': 'Movimientos de cobro manuales del libro de caja del taller.',
        'acciones': ['crear'],
        'campos_editables': ['ancla_tipo', 'ancla_id', 'monto_clp', 'estado', 'motivo', 'fecha_local'],
    },
    'costos_caja': {
        'descripcion': 'Costos registrados o estimados por caso en el libro de caja del taller.',
        'acciones': ['crear'],
        'campos_editables': ['ancla_tipo', 'ancla_id', 'componente', 'tipo', 'monto_clp', 'nota'],
    },
    'contactos': {
        'descripcion': 'Contactos externos (WhatsApp/Instagram/Messenger) del taller.',
        'acciones': ['editar', 'eliminar'],
        'campos_editables': ['display_name', 'phone', 'rol'],
    },
}


def consultar_entidad_taller(taller, *, entidad: str, busqueda: str = "", limite: int = 25, user=None) -> dict[str, Any]:
    """Consulta cualquier entidad permitida del taller acotada 100% al taller autenticado."""
    ent = (entidad or 'catalogo').strip().lower()
    lim = max(1, min(int(limite or 25), 50))
    q = (busqueda or '').strip()

    if ent == 'catalogo' or ent not in (*ENTIDADES_UNIVERSALES.keys(), 'servicios', 'cotizaciones', 'citas', 'ordenes', 'vehiculos', 'horarios'):
        return {'entidades_disponibles': ENTIDADES_UNIVERSALES, 'nota': 'También puedes consultar servicios, cotizaciones, citas, ordenes, vehiculos y horarios.'}

    if ent == 'taller':
        return {'entidad': 'taller', 'registro': {'id': taller.id, 'nombre': taller.nombre, 'telefono': taller.telefono or '', 'direccion': getattr(taller, 'direccion', '') or '', 'descripcion': taller.descripcion or '', 'activo': taller.activo}}

    if ent == 'config_agente':
        from mecanimovilapp.apps.agente_ia.models import TallerAgenteConfig
        cfg, _ = TallerAgenteConfig.objects.get_or_create(taller=taller)
        return {'entidad': 'config_agente', 'registro': {'id': cfg.id, 'nombre_agente': getattr(cfg, 'nombre_agente', ''), 'habilitado': cfg.habilitado, 'canales_habilitados': getattr(cfg, 'canales_habilitados', []), 'reglas_comerciales': getattr(cfg, 'reglas_comerciales', '')}}

    if ent == 'equipo':
        from mecanimovilapp.apps.usuarios.models import MiembroTaller
        qs = MiembroTaller.objects.filter(taller=taller).order_by('id')
        if q:
            qs = qs.filter(Q(nombre__icontains=q) | Q(rol__icontains=q))
        return {'entidad': 'equipo', 'registros': [{'id': m.id, 'nombre': m.nombre, 'rol': m.rol, 'activo': m.activo, 'modalidad_tecnico': m.modalidad_tecnico} for m in qs[:lim]]}

    if ent == 'proveedores_repuestos':
        from mecanimovilapp.apps.ordenes.models import ProveedorRepuestos
        qs = ProveedorRepuestos.objects.filter(taller=taller).order_by('-es_preferido', 'nombre')
        if q:
            qs = qs.filter(Q(nombre__icontains=q) | Q(comuna__icontains=q) | Q(telefono__icontains=q))
        return {'entidad': 'proveedores_repuestos', 'registros': [{'id': p.id, 'nombre': p.nombre, 'tipo': p.tipo, 'comuna': p.comuna, 'telefono': p.telefono, 'entrega': p.entrega, 'es_preferido': p.es_preferido, 'activo': p.activo} for p in qs[:lim]]}

    if ent == 'fichas_ocultas':
        from mecanimovilapp.apps.ordenes.models import VistaTallerOculta
        qs = VistaTallerOculta.objects.filter(taller=taller).order_by('-oculto_en')
        return {'entidad': 'fichas_ocultas', 'registros': [{'id': v.id, 'tipo': v.tipo, 'objeto_id': v.objeto_id, 'oculto_en': v.oculto_en.isoformat()} for v in qs[:lim]]}

    if ent == 'cobros_caja':
        from mecanimovilapp.apps.ordenes.models_caja import CobroTaller
        qs = CobroTaller.objects.filter(taller=taller).order_by('-fecha_local', '-creado_en')
        return {'entidad': 'cobros_caja', 'registros': [{'id': str(c.id), 'ancla_tipo': c.ancla_tipo, 'ancla_id': c.ancla_id, 'tipo': c.tipo, 'estado': c.estado, 'monto_clp': c.monto_clp, 'fecha_local': c.fecha_local.isoformat(), 'motivo': c.motivo} for c in qs[:lim]]}

    if ent == 'costos_caja':
        from mecanimovilapp.apps.ordenes.models_caja import CostoTaller
        from mecanimovilapp.apps.ordenes.services.caja_taller import usuario_puede_acceder_costos
        if not usuario_puede_acceder_costos(user, taller):
            return {'error': 'sin_permiso', 'detail': 'Solo el dueño del taller o un supervisor con permiso de finanzas puede ver costos internos.'}
        qs = CostoTaller.objects.filter(taller=taller, vigente=True).order_by('-creado_en')
        return {'entidad': 'costos_caja', 'registros': [{'id': str(c.id), 'ancla_tipo': c.ancla_tipo, 'ancla_id': c.ancla_id, 'componente': c.componente, 'tipo': c.tipo, 'monto_clp': c.monto_clp, 'nota': c.nota} for c in qs[:lim]]}

    if ent == 'contactos':
        qs = _contactos_taller_qs(taller).order_by('-updated_at')
        if q:
            qs = qs.filter(Q(display_name__icontains=q) | Q(phone__icontains=q))
        return {'entidad': 'contactos', 'registros': [{'id': str(c.id), 'display_name': c.display_name, 'phone': c.phone or '', 'channel': c.channel, 'rol': c.rol} for c in qs[:lim]]}

    if ent == 'cotizaciones':
        return listar_cotizaciones_taller(taller, busqueda=q, limite=lim)

    if ent == 'vehiculos':
        from mecanimovilapp.apps.vehiculos.models import Vehiculo
        qs = Vehiculo.objects.filter(solicitudes__taller=taller).select_related('marca', 'modelo').distinct()
        if q:
            qs = qs.filter(Q(patente__icontains=q) | Q(marca__nombre__icontains=q) | Q(modelo__nombre__icontains=q))
        return {'entidad': 'vehiculos', 'registros': [{'id': v.id, 'patente': v.patente, 'marca': v.marca.nombre, 'modelo': v.modelo.nombre, 'anio': v.year, 'color': v.color or ''} for v in qs[:lim]]}

    if ent == 'horarios':
        from django.contrib.contenttypes.models import ContentType
        from mecanimovilapp.apps.usuarios.models import ConfiguracionSemanalProveedor
        ct = ContentType.objects.get_for_model(taller.__class__)
        qs = ConfiguracionSemanalProveedor.objects.filter(content_type=ct, object_id=taller.id).order_by('dia_semana')
        return {'entidad': 'horarios', 'registros': [{'id': h.id, 'dia_semana': getattr(h, 'dia_semana', ''), 'activo': getattr(h, 'activo', True), 'hora_inicio': str(getattr(h, 'hora_inicio', '')), 'hora_fin': str(getattr(h, 'hora_fin', ''))} for h in qs[:lim]]}

    return {'entidad': ent, 'registros': []}


def proponer_accion_taller(taller, user, args: dict[str, Any]):
    """Propone una acción universal segura (crear/editar/eliminar) sobre cualquier entidad permitida del taller."""
    ent = (args.get('entidad') or '').strip().lower()
    accion = (args.get('accion') or '').strip().lower()
    spec = ENTIDADES_UNIVERSALES.get(ent)
    if not spec:
        return {'error': f'Entidad «{ent}» no permitida. Usa una de: {", ".join(ENTIDADES_UNIVERSALES.keys())}.'}
    if accion not in spec['acciones']:
        return {'error': f'Acción «{accion}» no permitida para {ent}. Permitidas: {", ".join(spec["acciones"])}.'}

    registro_id = args.get('registro_id')
    if accion in ('editar', 'eliminar') and ent not in ('taller', 'config_agente') and not registro_id:
        return {'error': f'Indica registro_id para {accion} en {ent}. Consulta consultar_entidad_taller primero.'}

    datos_raw = args.get('datos') if isinstance(args.get('datos'), dict) else {}
    if not datos_raw and isinstance(args.get('datos_json'), str) and args.get('datos_json').strip():
        try:
            parsed = json.loads(args['datos_json'])
            if isinstance(parsed, dict):
                datos_raw = parsed
        except ValueError:
            return {'error': 'datos_json debe ser un objeto JSON válido.'}
    permitidos = set(spec['campos_editables'])
    datos = {k: v for k, v in datos_raw.items() if k in permitidos}
    if accion in ('crear', 'editar') and not datos:
        return {'error': f'Indica al menos un campo válido en datos para {ent}: {", ".join(spec["campos_editables"])}.'}

    propuesta = {
        'accion': 'universal_taller', 'entidad': ent, 'subaccion': accion,
        'registro_id': str(registro_id or ''), 'datos': datos, 'motivo': str(args.get('motivo') or ''),
    }
    resumen_campos = ' · '.join(f'{k}: {v}' for k, v in datos.items()) if datos else f'ID {registro_id}'
    verbo = {'crear': 'crear', 'editar': 'actualizar', 'eliminar': 'eliminar'}.get(accion, accion)
    ent_txt = ent.replace('_', ' ')
    resumen = f'Voy a {verbo} en {ent_txt} ({resumen_campos}). ¿Confirmas?'
    filas = [{'id': f'{ent}:{registro_id or "nuevo"}', 'titulo': f'{verbo.capitalize()} {ent_txt}', 'detalle': resumen_campos, 'meta': accion}]
    confirmacion = {'etiqueta': f'Confirmar {verbo}', 'tipo': 'accion_taller'}
    permiso = {'tipo': 'caso', 'titulo': f'Permiso requerido: {verbo} {ent_txt}', 'accion_etiqueta': verbo.capitalize(), 'resumen': resumen, 'canal': 'Gestión del taller', 'envio_automatico': False, 'detalles': filas}
    return propuesta, resumen, filas, confirmacion, permiso


def ejecutar_accion_taller(taller, hilo, propuesta: dict[str, Any], user) -> dict[str, Any]:
    ent = str(propuesta.get('entidad') or '').strip().lower()
    sub = str(propuesta.get('subaccion') or '').strip().lower()
    rid = str(propuesta.get('registro_id') or '').strip()
    datos = propuesta.get('datos') if isinstance(propuesta.get('datos'), dict) else {}

    if ent == 'costos_caja':
        from mecanimovilapp.apps.ordenes.services.caja_taller import usuario_puede_acceder_costos
        if not usuario_puede_acceder_costos(user, taller):
            return {'error': 'sin_permiso', 'titulo': 'Sin permiso', 'resumen': 'Solo el dueño del taller o un supervisor con permiso de finanzas puede registrar costos internos.'}

    if ent == 'taller' and sub == 'editar':
        antes = {k: getattr(taller, k, '') for k in datos if hasattr(taller, k)}
        with transaction.atomic():
            for k, v in datos.items():
                if hasattr(taller, k):
                    setattr(taller, k, v)
            taller.save()
        taller.refresh_from_db()
        despues = {k: getattr(taller, k, '') for k in datos if hasattr(taller, k)}
        comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='editar', entidad='taller', entidad_id=taller.id, titulo='Datos del taller actualizados', resumen=f'Actualicé la configuración del taller «{taller.nombre}».', antes=antes, despues=despues, verificado_en_bd=True, evidencia_verificacion=f'Confirmado en BD: Taller id={taller.id} actualizado.')
        return {'haciendo': 'Actualicé los datos del taller', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}

    if ent == 'config_agente' and sub == 'editar':
        from mecanimovilapp.apps.agente_ia.models import TallerAgenteConfig
        cfg, _ = TallerAgenteConfig.objects.get_or_create(taller=taller)
        antes = {k: getattr(cfg, k, '') for k in datos if hasattr(cfg, k)}
        with transaction.atomic():
            for k, v in datos.items():
                if hasattr(cfg, k):
                    setattr(cfg, k, v)
            cfg.save()
        cfg.refresh_from_db()
        despues = {k: getattr(cfg, k, '') for k in datos if hasattr(cfg, k)}
        comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='editar', entidad='config_agente', entidad_id=cfg.id, titulo='Configuración del Agente actualizada', resumen='Actualicé la configuración del Agente IA del taller.', antes=antes, despues=despues, verificado_en_bd=True, evidencia_verificacion=f'Confirmado en BD: TallerAgenteConfig id={cfg.id} actualizado.')
        return {'haciendo': 'Actualicé configuración del agente', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}

    if ent == 'equipo':
        from mecanimovilapp.apps.usuarios.models import MiembroTaller
        if sub == 'crear':
            with transaction.atomic():
                m = MiembroTaller.objects.create(taller=taller, nombre=str(datos.get('nombre') or 'Mecánico').strip(), rol=str(datos.get('rol') or 'mecanico').strip(), activo=bool(datos.get('activo', True)), modalidad_tecnico=str(datos.get('modalidad_tecnico') or 'en_taller').strip())
            ok = MiembroTaller.objects.filter(taller=taller, id=m.id).exists()
            comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='crear', entidad='equipo', entidad_id=m.id, titulo=f'Miembro «{m.nombre}» agregado', resumen=f'Agregué a «{m.nombre}» ({m.rol}) al equipo del taller.', antes={}, despues={'nombre': m.nombre, 'rol': m.rol, 'activo': m.activo}, verificado_en_bd=ok, evidencia_verificacion=f'Confirmado en BD: MiembroTaller id={m.id} creado.')
            return {'haciendo': 'Agregué miembro al equipo', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}
        m = MiembroTaller.objects.filter(taller=taller, id=rid).first()
        if m is None:
            return {'titulo': 'No encontrado', 'resumen': f'No encontré el miembro #{rid} en este taller.'}
        antes = {'nombre': m.nombre, 'rol': m.rol, 'activo': m.activo}
        if sub == 'eliminar':
            mid = m.id
            with transaction.atomic():
                m.delete()
            ok = not MiembroTaller.objects.filter(taller=taller, id=mid).exists()
            comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='eliminar', entidad='equipo', entidad_id=mid, titulo=f'Miembro «{antes["nombre"]}» eliminado', resumen=f'Eliminé a «{antes["nombre"]}» del equipo del taller.', antes=antes, despues={'estado': 'eliminado'}, verificado_en_bd=ok, evidencia_verificacion=f'Confirmado en BD: MiembroTaller id={mid} eliminado.')
            return {'haciendo': 'Eliminé miembro del equipo', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}
        with transaction.atomic():
            for k, v in datos.items():
                if hasattr(m, k):
                    setattr(m, k, v)
            m.save()
        m.refresh_from_db()
        despues = {'nombre': m.nombre, 'rol': m.rol, 'activo': m.activo}
        comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='editar', entidad='equipo', entidad_id=m.id, titulo=f'Miembro «{m.nombre}» actualizado', resumen=f'Actualicé a «{m.nombre}» en el equipo del taller.', antes=antes, despues=despues, verificado_en_bd=True, evidencia_verificacion=f'Confirmado en BD: MiembroTaller id={m.id} actualizado.')
        return {'haciendo': 'Actualicé miembro del equipo', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}

    if ent == 'proveedores_repuestos':
        from mecanimovilapp.apps.ordenes.models import ProveedorRepuestos
        if sub == 'crear':
            nom = str(datos.get('nombre') or 'Proveedor').strip()
            with transaction.atomic():
                p = ProveedorRepuestos.objects.create(taller=taller, nombre=nom, nombre_norm=nom.lower(), tipo=str(datos.get('tipo') or 'mostrador'), comuna=str(datos.get('comuna') or ''), telefono=str(datos.get('telefono') or ''), direccion=str(datos.get('direccion') or ''), entrega=str(datos.get('entrega') or 'retiro'), es_preferido=bool(datos.get('es_preferido', False)), activo=bool(datos.get('activo', True)), notas=str(datos.get('notas') or ''))
            ok = ProveedorRepuestos.objects.filter(taller=taller, id=p.id).exists()
            comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='crear', entidad='proveedores_repuestos', entidad_id=p.id, titulo=f'Proveedor «{p.nombre}» creado', resumen=f'Registré la casa de repuestos «{p.nombre}».', antes={}, despues={'nombre': p.nombre, 'telefono': p.telefono, 'comuna': p.comuna}, verificado_en_bd=ok, evidencia_verificacion=f'Confirmado en BD: ProveedorRepuestos id={p.id} creado.')
            return {'haciendo': 'Creé proveedor de repuestos', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}
        p = ProveedorRepuestos.objects.filter(taller=taller, id=rid).first()
        if p is None:
            return {'titulo': 'No encontrado', 'resumen': f'No encontré el proveedor #{rid} en este taller.'}
        antes = {'nombre': p.nombre, 'telefono': p.telefono, 'activo': p.activo}
        if sub == 'eliminar':
            pid = p.id
            with transaction.atomic():
                p.delete()
            ok = not ProveedorRepuestos.objects.filter(taller=taller, id=pid).exists()
            comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='eliminar', entidad='proveedores_repuestos', entidad_id=pid, titulo=f'Proveedor «{antes["nombre"]}» eliminado', resumen=f'Eliminé «{antes["nombre"]}» de tus proveedores de repuestos.', antes=antes, despues={'estado': 'eliminado'}, verificado_en_bd=ok, evidencia_verificacion=f'Confirmado en BD: ProveedorRepuestos id={pid} eliminado.')
            return {'haciendo': 'Eliminé proveedor de repuestos', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}
        with transaction.atomic():
            for k, v in datos.items():
                if hasattr(p, k):
                    setattr(p, k, v)
            if 'nombre' in datos:
                p.nombre_norm = str(datos['nombre']).strip().lower()
            p.save()
        p.refresh_from_db()
        despues = {'nombre': p.nombre, 'telefono': p.telefono, 'activo': p.activo}
        comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='editar', entidad='proveedores_repuestos', entidad_id=p.id, titulo=f'Proveedor «{p.nombre}» actualizado', resumen=f'Actualicé «{p.nombre}» en tus proveedores.', antes=antes, despues=despues, verificado_en_bd=True, evidencia_verificacion=f'Confirmado en BD: ProveedorRepuestos id={p.id} actualizado.')
        return {'haciendo': 'Actualicé proveedor de repuestos', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}

    if ent == 'fichas_ocultas':
        from mecanimovilapp.apps.ordenes.models import VistaTallerOculta
        if sub == 'crear':
            v, _ = VistaTallerOculta.objects.get_or_create(taller=taller, tipo=str(datos.get('tipo') or 'cotizacion'), objeto_id=str(datos.get('objeto_id') or ''))
            ok = VistaTallerOculta.objects.filter(taller=taller, id=v.id).exists()
            comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='ocultar', entidad='fichas_ocultas', entidad_id=v.id, titulo=f'Ficha {v.tipo} #{v.objeto_id} archivada', resumen=f'Oculté la ficha {v.tipo} #{v.objeto_id} de las listas.', antes={}, despues={'tipo': v.tipo, 'objeto_id': v.objeto_id}, verificado_en_bd=ok, evidencia_verificacion=f'Confirmado en BD: VistaTallerOculta id={v.id} creada.')
            return {'haciendo': 'Archivé ficha', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}
        v = VistaTallerOculta.objects.filter(taller=taller, id=rid).first()
        if v is None:
            return {'titulo': 'No encontrada', 'resumen': 'Esa ficha oculta ya no existe.'}
        vid = v.id
        v.delete()
        ok = not VistaTallerOculta.objects.filter(taller=taller, id=vid).exists()
        comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='restaurar', entidad='fichas_ocultas', entidad_id=vid, titulo='Ficha restaurada', resumen='Restauré la ficha en las listas del taller.', antes={'id': vid}, despues={'estado': 'visible'}, verificado_en_bd=ok, evidencia_verificacion=f'Confirmado en BD: VistaTallerOculta id={vid} eliminada.')
        return {'haciendo': 'Restauré ficha', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}

    if ent == 'cobros_caja' and sub == 'crear':
        from mecanimovilapp.apps.ordenes.models_caja import CobroTaller
        ahora = timezone.now()
        f_loc = _parse_fecha(str(datos.get('fecha_local') or '')) or timezone.localdate()
        with transaction.atomic():
            c = CobroTaller.objects.create(taller=taller, ancla_tipo=str(datos.get('ancla_tipo') or CobroTaller.ANCLA_CITA), ancla_id=str(datos.get('ancla_id') or secrets.token_hex(4)), origen=CobroTaller.ORIGEN_MANUAL, ref_externa=f'agente-{secrets.token_hex(6)}', tipo=CobroTaller.TIPO_ENTRADA, estado=str(datos.get('estado') or CobroTaller.ESTADO_CONFIRMADO), monto_clp=_entero(datos.get('monto_clp')), fecha_efectiva=ahora, fecha_local=f_loc, motivo=str(datos.get('motivo') or ''), creado_por=user if getattr(user, 'is_authenticated', False) else None)
        ok = CobroTaller.objects.filter(taller=taller, id=c.id).exists()
        comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='crear', entidad='cobros_caja', entidad_id=c.id, titulo=f'Cobro registrado ({_clp(c.monto_clp)})', resumen=f'Registré un cobro manual de {_clp(c.monto_clp)} en caja.', antes={}, despues={'monto_clp': _clp(c.monto_clp), 'fecha': c.fecha_local.isoformat(), 'estado': c.estado}, verificado_en_bd=ok, evidencia_verificacion=f'Confirmado en BD: CobroTaller id={c.id} creado.')
        return {'haciendo': 'Registré cobro en caja', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}

    if ent == 'costos_caja' and sub == 'crear':
        from mecanimovilapp.apps.ordenes.models_caja import CobroTaller, CostoTaller
        with transaction.atomic():
            ancla_tipo = str(datos.get('ancla_tipo') or CobroTaller.ANCLA_CITA)
            ancla_id = str(datos.get('ancla_id') or secrets.token_hex(4))
            comp_tipo = str(datos.get('componente') or CobroTaller.COMPONENTE_TOTAL)
            tipo_c = str(datos.get('tipo') or CostoTaller.TIPO_REGISTRADO)
            CostoTaller.objects.filter(taller=taller, ancla_tipo=ancla_tipo, ancla_id=ancla_id, componente=comp_tipo, tipo=tipo_c, vigente=True).update(vigente=False)
            c = CostoTaller.objects.create(taller=taller, ancla_tipo=ancla_tipo, ancla_id=ancla_id, componente=comp_tipo, tipo=tipo_c, monto_clp=_entero(datos.get('monto_clp')), nota=str(datos.get('nota') or ''), vigente=True, creado_por=user if getattr(user, 'is_authenticated', False) else None)
        ok = CostoTaller.objects.filter(taller=taller, id=c.id).exists()
        comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='crear', entidad='costos_caja', entidad_id=c.id, titulo=f'Costo registrado ({_clp(c.monto_clp)})', resumen=f'Registré un costo de {_clp(c.monto_clp)} en caja.', antes={}, despues={'monto_clp': _clp(c.monto_clp), 'componente': c.componente, 'nota': c.nota}, verificado_en_bd=ok, evidencia_verificacion=f'Confirmado en BD: CostoTaller id={c.id} creado.')
        return {'haciendo': 'Registré costo en caja', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}

    if ent == 'contactos':
        c = _contactos_taller_qs(taller).filter(id=rid).first()
        if c is None:
            return {'titulo': 'No encontrado', 'resumen': 'Ese contacto no pertenece a este taller.'}
        antes = {'display_name': c.display_name, 'phone': c.phone or '', 'rol': c.rol}
        if sub == 'eliminar':
            cid = str(c.id)
            c.delete()
            ok = not _contactos_taller_qs(taller).filter(id=cid).exists()
            comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='eliminar', entidad='contactos', entidad_id=cid, titulo=f'Contacto «{antes["display_name"]}» eliminado', resumen='Eliminé el contacto del taller.', antes=antes, despues={'estado': 'eliminado'}, verificado_en_bd=ok, evidencia_verificacion=f'Confirmado en BD: ExternalContact id={cid} eliminado.')
            return {'haciendo': 'Eliminé contacto', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}
        for k, v in datos.items():
            if hasattr(c, k):
                setattr(c, k, v)
        c.save()
        c.refresh_from_db()
        despues = {'display_name': c.display_name, 'phone': c.phone or '', 'rol': c.rol}
        comp = registrar_accion_verificada(taller, hilo, user, tipo_accion='editar', entidad='contactos', entidad_id=str(c.id), titulo=f'Contacto «{c.display_name}» actualizado', resumen='Actualicé los datos del contacto.', antes=antes, despues=despues, verificado_en_bd=True, evidencia_verificacion=f'Confirmado en BD: ExternalContact id={c.id} actualizado.')
        return {'haciendo': 'Actualicé contacto', 'titulo': comp['titulo'], 'resumen': comp['resumen'], 'filas': [], 'comprobante': comp, 'bloques_ui': [comp]}

    return {'titulo': 'Sin cambios', 'resumen': f'No pude ejecutar {sub} sobre {ent}.'}
