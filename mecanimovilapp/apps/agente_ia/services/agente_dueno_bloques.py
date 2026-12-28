"""Bloques estructurados de UI (cards) y bitácora verificada en BD para el Agente del taller.

Los bloques se construyen de forma determinista desde los datos reales devueltos por
las herramientas (nunca inventados por el LLM), para que el frontend muestre cards limpias
y ordenadas sin Markdown crudo, y un comprobante verde verificado tras cada mutación en BD.
"""
from __future__ import annotations

from typing import Any

from django.utils import timezone


def _clp(valor: Any) -> str:
    try:
        n = int(round(float(valor or 0)))
    except (TypeError, ValueError):
        n = 0
    return f'${n:,}'.replace(',', '.')


def _cambios_lista(antes: dict[str, Any] | None, despues: dict[str, Any] | None) -> list[dict[str, str]]:
    a = antes or {}
    d = despues or {}
    claves = list(dict.fromkeys([*a.keys(), *d.keys()]))
    cambios: list[dict[str, str]] = []
    for k in claves[:10]:
        va = a.get(k)
        vd = d.get(k)
        if va == vd:
            continue
        etiqueta = str(k).replace('_', ' ').capitalize()
        cambios.append({
            'campo': etiqueta,
            'antes': '' if va is None else str(va),
            'despues': '' if vd is None else str(vd),
        })
    return cambios


def registrar_accion_verificada(
    taller,
    hilo,
    user,
    *,
    tipo_accion: str,
    entidad: str,
    entidad_id: Any,
    titulo: str,
    resumen: str,
    antes: dict[str, Any] | None = None,
    despues: dict[str, Any] | None = None,
    verificado_en_bd: bool = True,
    evidencia_verificacion: str = '',
) -> dict[str, Any]:
    """Persiste un registro en AgenteDuenoAccionLog y devuelve el bloque comprobante."""
    from mecanimovilapp.apps.agente_ia.models import AgenteDuenoAccionLog

    eid = '' if entidad_id is None else str(entidad_id)
    log = AgenteDuenoAccionLog.objects.create(
        taller=taller,
        hilo=hilo if getattr(hilo, 'id', None) else None,
        usuario=user if getattr(user, 'is_authenticated', False) else None,
        tipo_accion=str(tipo_accion)[:32],
        entidad=str(entidad)[:32],
        entidad_id=eid[:64],
        titulo=str(titulo)[:160],
        resumen=str(resumen)[:2000],
        antes=antes or {},
        despues=despues or {},
        verificado_en_bd=bool(verificado_en_bd),
        evidencia_verificacion=str(evidencia_verificacion)[:1000],
    )
    return {
        'tipo': 'comprobante',
        'id': log.id,
        'tipo_accion': log.tipo_accion,
        'entidad': log.entidad,
        'entidad_id': log.entidad_id,
        'titulo': log.titulo,
        'resumen': log.resumen,
        'verificado_en_bd': log.verificado_en_bd,
        'evidencia': log.evidencia_verificacion,
        'antes': log.antes,
        'despues': log.despues,
        'cambios': _cambios_lista(log.antes, log.despues),
        'creado_en': (log.creado_en or timezone.now()).isoformat(),
    }


def _bloque_servicios(res: dict[str, Any]) -> dict[str, Any] | None:
    ofertas = res.get('ofertas')
    if not isinstance(ofertas, list) or not ofertas:
        return None
    agrupado: dict[str, list[dict[str, Any]]] = {}
    for s in ofertas[:60]:
        if not isinstance(s, dict):
            continue
        cats = s.get('categorias') or ['Sin categoría']
        cat_nom = str(cats[0] if isinstance(cats, list) and cats else cats or 'Sin categoría')
        marca = str(s.get('marca') or 'Todas las marcas')
        modelo = str(s.get('modelo') or 'Todos los modelos')
        activo = bool(s.get('disponible', True))
        precio = int(s.get('precio_publicado_clp') or s.get('precio_publicado') or 0)
        mo = int(s.get('mano_obra_clp') or s.get('mano_obra') or 0)
        rep = int(s.get('repuestos_clp') or s.get('repuestos') or 0) if not isinstance(s.get('repuestos'), list) else int(s.get('repuestos_clp') or 0)
        agrupado.setdefault(cat_nom, []).append({
            'id': s.get('oferta_id') or s.get('id'),
            'nombre': str(s.get('nombre') or 'Servicio'),
            'estado': 'En línea' if activo else 'Pausado',
            'activo': activo,
            'precio_clp': _clp(precio),
            'mano_obra_clp': _clp(mo) if mo > 0 else '',
            'repuestos_clp': _clp(rep) if rep > 0 else '',
            'marcas_modelos': f'{marca} · {modelo}',
        })
    categorias = [
        {'nombre': k, 'cantidad': len(v), 'items': v}
        for k, v in sorted(agrupado.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    if not categorias:
        return None
    return {
        'tipo': 'servicios_agrupados',
        'titulo': 'Servicios del taller',
        'total': int(res.get('total') or sum(c['cantidad'] for c in categorias)),
        'activos': int(res.get('en_linea') or res.get('activos') or 0),
        'pausados': int(res.get('pausados') or 0),
        'categorias': categorias,
    }


def _bloque_cotizaciones(res: dict[str, Any]) -> dict[str, Any] | None:
    items = res.get('cotizaciones')
    if not isinstance(items, list) or not items:
        return None
    limpias = []
    for c in items[:25]:
        if not isinstance(c, dict):
            continue
        limpias.append({
            'id': c.get('id'),
            'folio': str(c.get('folio') or f"#{c.get('id')}"),
            'cliente': str(c.get('cliente') or 'Sin nombre'),
            'telefono': str(c.get('telefono') or ''),
            'vehiculo': str(c.get('vehiculo') or ''),
            'patente': str(c.get('patente') or ''),
            'servicio': str(c.get('servicio') or 'Cotización'),
            'total_clp': _clp(c.get('total_clp') or 0),
            'estado': str(c.get('estado') or 'borrador'),
            'fecha': str(c.get('fecha') or ''),
            'url_publica': str(c.get('url_publica') or ''),
        })
    return {
        'tipo': 'cotizaciones',
        'titulo': 'Cotizaciones del taller',
        'total': int(res.get('total') or len(limpias)),
        'items': limpias,
    }


def _bloque_clientes(res: dict[str, Any]) -> dict[str, Any] | None:
    items = res.get('clientes')
    if not isinstance(items, list) or not items:
        return None
    limpias = []
    for c in items[:20]:
        if not isinstance(c, dict):
            continue
        limpias.append({
            'id': c.get('cliente_id') or c.get('conversacion_id') or c.get('telefono') or c.get('nombre'),
            'nombre': str(c.get('nombre') or 'Cliente'),
            'telefono': str(c.get('telefono') or ''),
            'correo': str(c.get('correo') or ''),
            'patentes': [str(p) for p in (c.get('patentes') or [])[:5]],
            'canal': str(c.get('canal') or ''),
            'fuentes': [str(f) for f in (c.get('fuentes') or [])[:4]],
        })
    return {
        'tipo': 'clientes',
        'titulo': 'Clientes encontrados',
        'total': len(limpias),
        'items': limpias,
    }


def _bloque_operacion(res: dict[str, Any]) -> dict[str, Any] | None:
    filas = res.get('filas')
    if not isinstance(filas, list) or not filas:
        return None
    items = []
    for f in filas[:25]:
        if not isinstance(f, dict):
            continue
        items.append({
            'id': str(f.get('id') or len(items)),
            'titulo': str(f.get('titulo') or ''),
            'detalle': str(f.get('detalle') or ''),
            'meta': str(f.get('meta') or ''),
        })
    return {
        'tipo': 'agenda',
        'titulo': str(res.get('titulo') or 'Operación del taller'),
        'total': len(items),
        'items': items,
    }


def _bloque_caja(res: dict[str, Any]) -> dict[str, Any] | None:
    if res.get('error'):
        return None
    kpis: list[dict[str, str]] = []
    resumen_caja = res.get('caja') if isinstance(res.get('caja'), dict) else {}
    ingresos = resumen_caja.get('total_ingresos') or resumen_caja.get('ingresos_clp') or res.get('ingresos_citas_clp') or 0
    egresos = resumen_caja.get('total_egresos') or resumen_caja.get('egresos_clp') or 0
    neto = resumen_caja.get('resultado_neto') or resumen_caja.get('neto_clp') or (int(ingresos or 0) - int(egresos or 0))
    kpis.append({'etiqueta': 'Ingresos', 'valor': _clp(ingresos), 'tono': 'positivo'})
    if egresos:
        kpis.append({'etiqueta': 'Egresos', 'valor': _clp(egresos), 'tono': 'neutro'})
    kpis.append({'etiqueta': 'Neto', 'valor': _clp(neto), 'tono': 'marca'})
    if 'ordenes_completadas' in res:
        kpis.append({'etiqueta': 'Órdenes', 'valor': str(res.get('ordenes_completadas') or 0), 'tono': 'neutro'})
    if 'citas_con_cobro' in res:
        kpis.append({'etiqueta': 'Citas cobradas', 'valor': str(res.get('citas_con_cobro') or 0), 'tono': 'neutro'})
    if 'cotizaciones_aceptadas' in res:
        kpis.append({'etiqueta': 'Cotiz. aceptadas', 'valor': str(res.get('cotizaciones_aceptadas') or 0), 'tono': 'neutro'})
    return {
        'tipo': 'resumen_kpis',
        'titulo': f"Resumen de caja · {res.get('periodo') or 'Período'}",
        'kpis': kpis,
    }


def _bloque_pendientes(res: dict[str, Any]) -> list[dict[str, Any]]:
    bloques: list[dict[str, Any]] = []
    cots = res.get('cotizaciones')
    if isinstance(cots, list) and cots:
        b = _bloque_cotizaciones({'cotizaciones': cots, 'total': len(cots)})
        if b:
            b['titulo'] = 'Cotizaciones del cliente'
            bloques.append(b)
    ordenes = res.get('ordenes') or []
    citas = res.get('citas') or []
    items = []
    for o in ordenes[:15]:
        if isinstance(o, dict):
            items.append({
                'id': f"orden:{o.get('id')}",
                'titulo': f"Orden #{o.get('id')} · {o.get('servicio') or o.get('vehiculo') or 'Servicio'}",
                'detalle': f"{o.get('estado') or ''} · {o.get('fecha') or ''}".strip(' ·'),
                'meta': _clp(o.get('total') or 0),
            })
    for c in citas[:15]:
        if isinstance(c, dict):
            items.append({
                'id': f"cita:{c.get('id')}",
                'titulo': f"Cita #{c.get('id')} · {c.get('servicio') or 'Agenda'}",
                'detalle': f"{c.get('estado') or ''} · {c.get('fecha') or ''} {c.get('hora') or ''}".strip(' ·'),
                'meta': _clp(c.get('monto') or 0) if c.get('monto') else '',
            })
    if items:
        bloques.append({
            'tipo': 'agenda',
            'titulo': 'Órdenes y citas del cliente',
            'total': len(items),
            'items': items,
        })
    return bloques



def _bloque_entidad_generica(res: dict[str, Any]) -> dict[str, Any] | None:
    ent = str(res.get('entidad') or '').strip()
    if not ent:
        return None
    if ent == 'cotizaciones' and isinstance(res.get('cotizaciones'), list):
        return _bloque_cotizaciones(res)
    registros = res.get('registros')
    if isinstance(registros, list) and registros:
        items = []
        for idx, r in enumerate(registros[:25]):
            if not isinstance(r, dict):
                continue
            titulo = str(r.get('nombre') or r.get('display_name') or r.get('patente') or r.get('dia_semana') or f'#{r.get("id", idx + 1)}')
            meta = ''
            if r.get('monto_clp') is not None:
                meta = _clp(r.get('monto_clp'))
            elif r.get('rol'):
                meta = str(r.get('rol'))
            elif r.get('estado'):
                meta = str(r.get('estado'))
            elif r.get('activo') is not None:
                meta = 'Activo' if r.get('activo') else 'Inactivo'
            partes = [
                f'{k.replace("_", " ")}: {v}'
                for k, v in r.items()
                if k not in ('id', 'nombre', 'display_name', 'monto_clp') and v not in (None, '', [])
            ]
            items.append({
                'id': str(r.get('id') or idx),
                'titulo': titulo,
                'detalle': ' · '.join(partes[:4]),
                'meta': meta,
            })
        return {
            'tipo': 'agenda',
            'titulo': f'Taller · {ent.replace("_", " ").capitalize()}',
            'total': len(items),
            'items': items,
        }
    reg = res.get('registro')
    if isinstance(reg, dict) and reg:
        items = [
            {'id': k, 'titulo': k.replace('_', ' ').capitalize(), 'detalle': '', 'meta': str(v)}
            for k, v in reg.items()
            if k != 'id' and v not in (None, '')
        ]
        if items:
            return {
                'tipo': 'agenda',
                'titulo': f'Taller · {ent.replace("_", " ").capitalize()}',
                'total': len(items),
                'items': items,
            }
    return None




def _bloque_vehiculo_resuelto(res: dict[str, Any]) -> dict[str, Any] | None:
    if not res.get('encontrado'):
        return None
    v = res.get('vehiculo') if isinstance(res.get('vehiculo'), dict) else {}
    patente = str(res.get('patente') or v.get('patente') or '').upper()
    marca = str(v.get('marca') or '').strip()
    modelo = str(v.get('modelo') or '').strip()
    anio = str(v.get('anio') or '').strip()
    if not (marca or modelo or patente):
        return None
    fuente_raw = str(res.get('fuente') or '')
    fuente_label = {
        'getapi': 'GetAPI Chile',
        'registro_mecanimovil': 'Registro MecaniMovil',
        'historial_taller': 'Historial del taller',
    }.get(fuente_raw, fuente_raw or 'Verificado')
    return {
        'tipo': 'vehiculo_resuelto',
        'titulo': f'Vehículo identificado · {patente}' if patente else 'Vehículo identificado',
        'patente': patente,
        'marca': marca,
        'modelo': modelo,
        'anio': anio,
        'cilindraje': str(v.get('cilindraje') or '').strip(),
        'tipo_motor': str(v.get('tipo_motor') or '').strip(),
        'vin': str(v.get('vin') or '').strip(),
        'fuente': fuente_label,
        'historial': list(res.get('historial') or [])[:3],
    }


def _normalizar_items_repuestos_bloque(repuestos_raw: list[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for r in (repuestos_raw or [])[:15]:
        if not isinstance(r, dict):
            continue
        cant = max(1, int(r.get('cantidad') or 1))
        unit = int(round(float(r.get('precio_unitario_clp') or r.get('precio_clp') or r.get('precio') or 0)))
        sub = int(round(float(r.get('subtotal_clp') or (unit * cant))))
        items.append({
            'nombre': str(r.get('nombre') or r.get('descripcion') or 'Repuesto'),
            'cantidad': cant,
            'precio_unitario_clp': unit,
            'precio_fmt': _clp(unit),
            'subtotal_clp': sub,
            'subtotal_fmt': _clp(sub),
            'tienda': str(r.get('tienda') or r.get('proveedor') or ''),
            'url': str(r.get('url') or r.get('url_referencia') or ''),
            'fuente': str(r.get('fuente') or r.get('fuente_marketplace') or ''),
        })
    return items


def _bloque_solo_taller(*, mano_obra_clp: int, costo_repuestos_clp: int, subtotal_neto_clp: int) -> dict[str, Any]:
    costo_interno = max(0, int(costo_repuestos_clp))
    margen_estimado = max(0, int(subtotal_neto_clp) - costo_interno)
    return {
        'costo_repuestos_clp': costo_interno,
        'costo_repuestos_fmt': _clp(costo_interno),
        'mano_obra_clp': max(0, int(mano_obra_clp)),
        'mano_obra_fmt': _clp(mano_obra_clp),
        'margen_estimado_clp': margen_estimado,
        'margen_estimado_fmt': _clp(margen_estimado),
    }


def _bloque_cotizacion_desglose(res: dict[str, Any]) -> dict[str, Any] | None:
    if not res.get('ok'):
        return None
    v = res.get('vehiculo') if isinstance(res.get('vehiculo'), dict) else {}
    veh_txt = ' '.join(x for x in [str(v.get('marca') or ''), str(v.get('modelo') or ''), str(v.get('anio') or '')] if x).strip()
    repuestos = _normalizar_items_repuestos_bloque(res.get('repuestos') or [])
    mo = int(res.get('mano_obra_clp') or 0)
    costo_rep = int(res.get('costo_repuestos_clp') or sum(r['subtotal_clp'] for r in repuestos))
    subtotal = int(res.get('subtotal_neto_clp') or (mo + costo_rep))
    iva = int(res.get('iva_clp') or round(subtotal * 0.19))
    total = int(res.get('total_clp') or (subtotal + iva))
    return {
        'tipo': 'cotizacion_desglose',
        'titulo': f'Cotización · {res.get("servicio_nombre") or "Servicio"}',
        'estado': str(res.get('estado') or 'borrador'),
        'verificado_en_bd': bool(res.get('verificado_en_bd', False)),
        'expandido_por_defecto': True,
        'cliente': str(res.get('cliente_nombre') or ''),
        'telefono': str(res.get('cliente_telefono') or ''),
        'vehiculo': veh_txt,
        'patente': str(v.get('patente') or '').upper(),
        'servicio': str(res.get('servicio_nombre') or ''),
        'mano_obra_clp': mo,
        'mano_obra_fmt': _clp(mo),
        'fuente_mano_obra': str(res.get('fuente_mano_obra') or ''),
        'repuestos': repuestos,
        'costo_repuestos_clp': costo_rep,
        'costo_repuestos_fmt': _clp(costo_rep),
        'subtotal_neto_clp': subtotal,
        'subtotal_neto_fmt': _clp(subtotal),
        'iva_clp': iva,
        'iva_fmt': _clp(iva),
        'total_clp': total,
        'total_fmt': _clp(total),
        'solo_taller': _bloque_solo_taller(mano_obra_clp=mo, costo_repuestos_clp=costo_rep, subtotal_neto_clp=subtotal),
        'advertencias': list(res.get('advertencias') or [])[:4],
    }


def bloque_cotizacion_desde_propuesta(datos: dict[str, Any], *, expandido_por_defecto: bool = True) -> dict[str, Any]:
    """Construye la card desplegable de cotización a partir de una propuesta lista para aprobar."""
    veh_txt = ' '.join(
        x for x in [
            str(datos.get('vehiculo_marca') or '').strip(),
            str(datos.get('vehiculo_modelo') or '').strip(),
            str(datos.get('vehiculo_anio') or '').strip(),
        ] if x
    ).strip()
    repuestos = _normalizar_items_repuestos_bloque(datos.get('repuestos') or [])
    mo = int(round(float(datos.get('mano_obra_clp') or 0)))
    costo_rep = int(round(float(datos.get('costo_repuestos_clp') or sum(r['subtotal_clp'] for r in repuestos))))
    subtotal = mo + costo_rep
    iva = int(round(subtotal * 0.19))
    total = int(round(float(datos.get('total_clp') or (subtotal + iva))))
    if total > 0 and subtotal == 0:
        subtotal = int(round(total / 1.19))
        iva = total - subtotal
    servicio = str(datos.get('servicio_nombre') or 'Servicio').strip()
    return {
        'tipo': 'cotizacion_desglose',
        'titulo': f'Cotización · {servicio}',
        'estado': str(datos.get('estado') or 'borrador'),
        'verificado_en_bd': False,
        'expandido_por_defecto': expandido_por_defecto,
        'cliente': str(datos.get('cliente_nombre') or '').strip(),
        'telefono': str(datos.get('cliente_telefono') or '').strip(),
        'vehiculo': veh_txt,
        'patente': str(datos.get('vehiculo_patente') or '').strip().upper(),
        'servicio': servicio,
        'observaciones': str(datos.get('descripcion_problema') or '').strip(),
        'mano_obra_clp': mo,
        'mano_obra_fmt': _clp(mo),
        'repuestos': repuestos,
        'costo_repuestos_clp': costo_rep,
        'costo_repuestos_fmt': _clp(costo_rep),
        'subtotal_neto_clp': subtotal,
        'subtotal_neto_fmt': _clp(subtotal),
        'iva_clp': iva,
        'iva_fmt': _clp(iva),
        'total_clp': total,
        'total_fmt': _clp(total),
        'solo_taller': _bloque_solo_taller(mano_obra_clp=mo, costo_repuestos_clp=costo_rep, subtotal_neto_clp=subtotal),
        'advertencias': list(datos.get('advertencias') or [])[:4],
    }


def bloque_cotizacion_desde_modelo(
    cot,
    *,
    verificado_en_bd: bool = True,
    link_publico: str = '',
    pdf_url: str = '',
    expandido_por_defecto: bool = True,
) -> dict[str, Any]:
    """Construye la card desplegable 100% consistente con el registro persistido en CotizacionCanal."""
    veh_txt = ' '.join(
        x for x in [
            str(getattr(cot, 'vehiculo_marca', '') or '').strip(),
            str(getattr(cot, 'vehiculo_modelo', '') or '').strip(),
            str(getattr(cot, 'vehiculo_anio', '') or '').strip(),
        ] if x
    ).strip()
    repuestos = _normalizar_items_repuestos_bloque(getattr(cot, 'repuestos', None) or [])
    mo = int(round(float(getattr(cot, 'mano_obra_clp', 0) or 0)))
    costo_rep = int(round(float(getattr(cot, 'costo_repuestos_clp', 0) or sum(r['subtotal_clp'] for r in repuestos))))
    subtotal = mo + costo_rep
    iva = int(round(subtotal * 0.19))
    total = int(round(float(getattr(cot, 'total_clp', 0) or (subtotal + iva))))
    if total > 0 and subtotal > 0 and abs((subtotal + iva) - total) <= 5:
        iva = total - subtotal
    elif total > 0 and subtotal == 0:
        subtotal = int(round(total / 1.19))
        iva = total - subtotal
    folio = str(getattr(cot, 'numero_publico', '') or '').strip() or f'#{cot.id}'
    servicio = str(getattr(cot, 'servicio_nombre', '') or 'Servicio').strip()
    return {
        'tipo': 'cotizacion_desglose',
        'cotizacion_id': cot.id,
        'folio': folio,
        'titulo': f'Cotización {folio} · {servicio}',
        'estado': str(getattr(cot, 'estado', 'borrador') or 'borrador'),
        'verificado_en_bd': bool(verificado_en_bd),
        'expandido_por_defecto': expandido_por_defecto,
        'cliente': str(getattr(cot, 'cliente_nombre', '') or '').strip(),
        'telefono': str(getattr(cot, 'cliente_telefono', '') or '').strip(),
        'vehiculo': veh_txt,
        'patente': str(getattr(cot, 'vehiculo_patente', '') or '').strip().upper(),
        'servicio': servicio,
        'observaciones': str(getattr(cot, 'descripcion_problema', '') or '').strip(),
        'mano_obra_clp': mo,
        'mano_obra_fmt': _clp(mo),
        'repuestos': repuestos,
        'costo_repuestos_clp': costo_rep,
        'costo_repuestos_fmt': _clp(costo_rep),
        'subtotal_neto_clp': subtotal,
        'subtotal_neto_fmt': _clp(subtotal),
        'iva_clp': iva,
        'iva_fmt': _clp(iva),
        'total_clp': total,
        'total_fmt': _clp(total),
        'solo_taller': _bloque_solo_taller(mano_obra_clp=mo, costo_repuestos_clp=costo_rep, subtotal_neto_clp=subtotal),
        'advertencias': list(getattr(cot, 'advertencias', None) or [])[:4],
        'link_publico': link_publico or '',
        'pdf_url': pdf_url or '',
    }


def bloque_preguntas_aclaratorias(
    preguntas: list[dict[str, Any]],
    *,
    titulo: str = 'Para afinar tu cotización',
    contexto: str = '',
) -> dict[str, Any]:
    """Card estructurada con 1 a 3 preguntas concretas y chips de respuesta rápida."""
    limpias = []
    for i, p in enumerate((preguntas or [])[:3]):
        if not isinstance(p, dict) or not (p.get('pregunta') or '').strip():
            continue
        opciones = []
        for op in (p.get('opciones') or [])[:4]:
            if isinstance(op, dict) and (op.get('etiqueta') or '').strip():
                opciones.append({
                    'etiqueta': str(op['etiqueta']).strip()[:64],
                    'envia': str(op.get('envia') or op['etiqueta']).strip()[:160],
                })
            elif isinstance(op, str) and op.strip():
                opciones.append({'etiqueta': op.strip()[:64], 'envia': op.strip()[:160]})
        limpias.append({
            'id': str(p.get('id') or f'q-{i + 1}')[:40],
            'campo': str(p.get('campo') or 'general')[:40],
            'pregunta': str(p['pregunta']).strip()[:220],
            'opciones': opciones,
        })
    return {
        'tipo': 'preguntas_aclaratorias',
        'titulo': titulo[:80],
        'contexto': contexto[:200],
        'preguntas': limpias,
    }


def bloque_orquestacion(
    *,
    intencion: str,
    fases_completadas: list[str],
    agentes: list[dict[str, Any]],
    evaluador: dict[str, Any],
    aprendizaje: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Card compacta y colapsable con la traza multi-agente de las 6 fases."""
    return {
        'tipo': 'orquestacion',
        'titulo': 'Orquestación multi-agente',
        'intencion': str(intencion or 'general'),
        'fases_completadas': list(fases_completadas),
        'agentes': [
            {
                'id': str(a.get('id') or ''),
                'nombre': str(a.get('nombre') or ''),
                'estado': str(a.get('estado') or 'hecho'),
                'resumen': str(a.get('resumen') or '')[:180],
            }
            for a in (agentes or [])[:8]
        ],
        'evaluador': {
            'aprobado': bool(evaluador.get('aprobado', True)),
            'ciclos': int(evaluador.get('ciclos', 1)),
            'observaciones': [str(o)[:160] for o in (evaluador.get('observaciones') or [])[:4]],
        },
        'aprendizaje': aprendizaje,
    }


def bloques_desde_lectura(nombre_herramienta: str, resultado: dict[str, Any]) -> list[dict[str, Any]]:
    """Convierte la salida real de una herramienta de lectura en bloques estructurados de UI."""
    if not isinstance(resultado, dict) or resultado.get('error'):
        return []
    if nombre_herramienta == 'consultar_patente_vehiculo':
        b = _bloque_vehiculo_resuelto(resultado)
        return [b] if b else []
    if nombre_herramienta == 'cotizar_servicio_con_repuestos':
        b = _bloque_cotizacion_desglose(resultado)
        return [b] if b else []
    if nombre_herramienta == 'listar_y_clasificar_servicios':
        b = _bloque_servicios(resultado)
        return [b] if b else []
    if nombre_herramienta == 'listar_cotizaciones_taller':
        b = _bloque_cotizaciones(resultado)
        return [b] if b else []
    if nombre_herramienta == 'buscar_clientes':
        b = _bloque_clientes(resultado)