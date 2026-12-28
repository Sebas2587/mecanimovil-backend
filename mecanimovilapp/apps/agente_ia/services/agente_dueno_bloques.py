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


def bloques_desde_lectura(nombre_herramienta: str, resultado: dict[str, Any]) -> list[dict[str, Any]]:
    """Convierte la salida real de una herramienta de lectura en bloques estructurados de UI."""
    if not isinstance(resultado, dict) or resultado.get('error'):
        return []
    if nombre_herramienta == 'listar_y_clasificar_servicios':
        b = _bloque_servicios(resultado)
        return [b] if b else []
    if nombre_herramienta == 'listar_cotizaciones_taller':
        b = _bloque_cotizaciones(resultado)
        return [b] if b else []
    if nombre_herramienta == 'buscar_clientes':
        b = _bloque_clientes(resultado)