"""Normalización de respuesta IA de cotización."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


def _to_int_clp(valor: Any, default: int = 0) -> int:
    if valor is None:
        return default
    if isinstance(valor, (int, float)):
        return max(0, int(round(valor)))
    texto = str(valor).strip()
    if not texto:
        return default
    digits = ''.join(ch for ch in texto if ch.isdigit())
    if not digits:
        return default
    try:
        return max(0, int(digits))
    except ValueError:
        return default


def _parse_rango_clp(texto: str) -> int:
    """Toma el promedio de un rango tipo '$40.000 - $80.000 CLP'."""
    partes = [p.strip() for p in str(texto).replace('–', '-').split('-') if p.strip()]
    valores = [_to_int_clp(p) for p in partes if _to_int_clp(p) > 0]
    if not valores:
        return _to_int_clp(texto)
    return int(sum(valores) / len(valores))


def normalizar_repuesto(item: Any, idx: int) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {
            'id': f'rep-{idx}',
            'nombre': str(item)[:200],
            'cantidad': 1,
            'precio_unitario_clp': 0,
            'precio_referencia_ia': 0,
            'comentario': '',
            'certeza': 'sin_precio',
            'precio_estimado': True,
        }
    nombre = str(item.get('nombre') or item.get('repuesto') or f'Repuesto {idx + 1}').strip()[:200]
    cantidad = max(1, _to_int_clp(item.get('cantidad'), 1))
    precio_raw = item.get('precio_unitario_clp')
    if precio_raw is None:
        precio_raw = item.get('precio_estimado_clp')
    if isinstance(precio_raw, str) and '-' in precio_raw:
        precio = _parse_rango_clp(precio_raw)
    else:
        precio = _to_int_clp(precio_raw)
    fuente_marketplace = str(
        item.get('fuente_marketplace') or item.get('fuente_repuesto') or '',
    ).strip()[:50]
    marca_repuesto = str(item.get('marca_repuesto') or '').strip()[:100]
    tienda_ml = str(item.get('tienda_ml') or '').strip()[:200]
    proveedor_nombre = str(item.get('proveedor_nombre') or '').strip()[:200]
    url_producto = str(item.get('url_producto') or '').strip()[:500]
    out: dict[str, Any] = {
        'id': str(item.get('id') or f'rep-{idx}'),
        'nombre': nombre,
        'cantidad': cantidad,
        # Precio final al cliente (IVA 19% incluido).
        'precio_unitario_clp': precio,
        'precio_referencia_ia': _to_int_clp(item.get('precio_referencia_ia'), precio),
        'precio_iva_incluido': True,
        'comentario': str(item.get('comentario') or '')[:500],
    }
    if fuente_marketplace:
        out['fuente_marketplace'] = fuente_marketplace
    if marca_repuesto:
        out['marca_repuesto'] = marca_repuesto
    if tienda_ml:
        out['tienda_ml'] = tienda_ml
    if proveedor_nombre:
        out['proveedor_nombre'] = proveedor_nombre
    if url_producto:
        out['url_producto'] = url_producto

    for key, caster in (
        ('certeza', lambda v: str(v or '').strip()[:20]),
        ('precio_min_clp', _to_int_clp),
        ('precio_max_clp', _to_int_clp),
        ('fuentes_n', _to_int_clp),
        ('precio_capturado_en', lambda v: str(v or '').strip()[:40]),
        ('proveedor_id', lambda v: int(v) if v not in (None, '') else None),
        ('precio_marketplace_clp', _to_int_clp),
        ('factor_mercado', lambda v: float(v) if v not in (None, '') else None),
        ('categoria', lambda v: str(v or '').strip()[:40]),
        ('especificacion', lambda v: str(v or '').strip()[:120]),
        ('familia_sensible', lambda v: str(v or '').strip()[:40]),
        ('codigo_parte', lambda v: str(v or '').strip()[:60]),
        ('compatibilidad', lambda v: str(v or '').strip()[:20]),
        ('motivo_sin_precio', lambda v: str(v or '').strip()[:40]),
        ('calidad', lambda v: str(v or '').strip()[:16]),
        ('pais_origen', lambda v: str(v or '').strip()[:40]),
        ('imagen_url', lambda v: str(v or '').strip()[:500]),
        ('nombre_producto', lambda v: str(v or '').strip()[:200]),
        ('seleccion_cliente_en', lambda v: str(v or '').strip()[:40]),
    ):
        if key not in item or item.get(key) in (None, ''):
            continue
        try:
            val = caster(item.get(key))
        except (TypeError, ValueError):
            continue
        if val in (None, '', 0) and key not in ('proveedor_id', 'factor_mercado'):
            continue
        out[key] = val
    if item.get('especificacion_pendiente') is True:
        out['especificacion_pendiente'] = True
    if item.get('calidad_pendiente') is True:
        out['calidad_pendiente'] = True
    if item.get('seleccion_cliente') is True:
        out['seleccion_cliente'] = True
    if item.get('precio_a_consultar') is True:
        out['precio_a_consultar'] = True
    if item.get('precio_por_confirmar') is True:
        out['precio_por_confirmar'] = True
    for k_str in ('origen_precio', 'tienda_sugerida_consulta', 'identidad_clave'):
        val_s = str(item.get(k_str) or '').strip()
        if val_s:
            out[k_str] = val_s[:120]
    mo_sug = _to_int_clp(item.get('mano_obra_sugerida_clp') or item.get('mano_obra_clp'))
    if str(item.get('origen') or '').strip() == 'sugerencia' and mo_sug > 0:
        out['mano_obra_sugerida_clp'] = mo_sug
    origen = str(item.get('origen') or '').strip()
    if origen in ('pedido', 'sugerencia'):
        out['origen'] = origen
    motivo = str(item.get('motivo_sugerencia') or '').strip()
    if motivo:
        out['motivo_sugerencia'] = motivo[:300]
    estado_sug = str(item.get('estado_sugerencia') or '').strip()
    if estado_sug in ('pendiente', 'aceptada', 'descartada'):
        out['estado_sugerencia'] = estado_sug
    alts = item.get('alternativas')
    if isinstance(alts, list) and alts:
        out['alternativas'] = alts[:6]
    fuentes = item.get('fuentes_detalle')
    if isinstance(fuentes, list) and fuentes:
        out['fuentes_detalle'] = [f for f in fuentes[:3] if isinstance(f, dict)]
    opciones = item.get('opciones')
    if isinstance(opciones, list) and opciones:
        out['opciones'] = [o for o in opciones[:8] if isinstance(o, dict)]

    from .calidad_repuesto import anotar_calidad_en_linea
    from .familias_sensibles import anotar_familia_en_linea
    from .resolver_precio import aplicar_derivados_certeza

    out = anotar_familia_en_linea(out)
    out = anotar_calidad_en_linea(out, descartar_invalida=False)
    aplicar_derivados_certeza(out)
    precio_out = _to_int_clp(out.get('precio_unitario_clp'))
    if precio_out > 0:
        out.setdefault('precio_min_clp', precio_out)
        out.setdefault('precio_max_clp', precio_out)
    return out


def recalcular_totales(
    repuestos: list[dict[str, Any]],
    mano_obra_clp: int,
) -> tuple[int, int, int]:
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
        linea_cuenta_en_total,
    )

    costo_rep = 0
    for rep in repuestos:
        if not linea_cuenta_en_total(rep):
            continue
        cant = max(1, int(rep.get('cantidad') or 1))
        precio = _to_int_clp(rep.get('precio_unitario_clp'))
        costo_rep += cant * precio
    mo = max(0, int(mano_obra_clp or 0))
    return costo_rep, mo, costo_rep + mo


DESCUENTO_TIPO_MONTO = 'monto'
DESCUENTO_TIPO_PORCENTAJE = 'porcentaje'
DESCUENTO_ALCANCE_MANO_OBRA = 'mano_obra'
DESCUENTO_ALCANCE_TOTAL = 'total'


def calcular_descuento_aplicado(
    *,
    costo_repuestos_clp: int,
    mano_obra_clp: int,
    descuento_tipo: str = '',
    descuento_alcance: str = DESCUENTO_ALCANCE_MANO_OBRA,
    descuento_valor=0,
) -> tuple[int, int]:
    """Descuento sobre bruto IVA-incl. Retorna (descuento_clp, total_clp)."""
    costo_rep = max(0, int(costo_repuestos_clp or 0))
    mo = max(0, int(mano_obra_clp or 0))
    bruto = costo_rep + mo
    tipo = (descuento_tipo or '').strip()
    if tipo not in (DESCUENTO_TIPO_MONTO, DESCUENTO_TIPO_PORCENTAJE):
        return 0, bruto
    alcance = (
        descuento_alcance
        if descuento_alcance in (DESCUENTO_ALCANCE_MANO_OBRA, DESCUENTO_ALCANCE_TOTAL)
        else DESCUENTO_ALCANCE_MANO_OBRA
    )
    base = mo if alcance == DESCUENTO_ALCANCE_MANO_OBRA else bruto
    if tipo == DESCUENTO_TIPO_PORCENTAJE:
        try:
            pct = float(descuento_valor or 0)
        except (TypeError, ValueError):
            pct = 0.0
        pct = min(100.0, max(0.0, pct))
        desc = int(round(base * pct / 100.0))
    else:
        desc = _to_int_clp(descuento_valor)
    desc = max(0, min(desc, base))
    return desc, max(0, bruto - desc)


def etiqueta_descuento(
    *,
    descuento_tipo: str = '',
    descuento_alcance: str = DESCUENTO_ALCANCE_MANO_OBRA,
    descuento_valor=0,
    descuento_clp: int = 0,
) -> str:
    if int(descuento_clp or 0) <= 0:
        return ''
    alcance_txt = (
        'mano de obra'
        if descuento_alcance != DESCUENTO_ALCANCE_TOTAL
        else 'total'
    )
    if (descuento_tipo or '').strip() == DESCUENTO_TIPO_PORCENTAJE:
        try:
            pct = float(descuento_valor or 0)
        except (TypeError, ValueError):
            pct = 0.0
        pct_txt = str(int(pct)) if pct == int(pct) else f'{pct:g}'
        return f'Descuento {pct_txt}% sobre {alcance_txt}'
    n = int(descuento_clp or 0)
    monto_txt = f'Descuento ${n:,}'.replace(',', '.')
    if (descuento_tipo or '').strip() == DESCUENTO_TIPO_MONTO:
        return f'{monto_txt} sobre {alcance_txt}'
    return monto_txt


def descuento_visible_clp(
    *,
    costo_repuestos_clp=0,
    mano_obra_clp=0,
    total_clp=0,
    descuento_clp=0,
) -> int:
    """Monto a mostrar: persistido o diferencia bruto − total a pagar."""
    stored = max(0, int(descuento_clp or 0))
    if stored > 0:
        return stored
    bruto = max(0, int(costo_repuestos_clp or 0)) + max(0, int(mano_obra_clp or 0))
    total = max(0, int(total_clp or 0))
    return max(0, bruto - total)


def totales_desde_lineas_respuesta(
    repuestos,
    mano_obra_lineas,
    *,
    descuento_tipo: str = '',
    descuento_alcance: str = DESCUENTO_ALCANCE_MANO_OBRA,
    descuento_valor=0,
    total_persistido=0,
) -> dict[str, Any]:
    """Total de la respuesta. No persiste. IVA ya va dentro de los montos."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
        linea_cuenta_en_total,
    )

    faltantes: list[str] = []
    costo_rep = 0
    for i, rep in enumerate(repuestos or []):
        if not isinstance(rep, dict):
            faltantes.append(str(i))
            continue
        if not linea_cuenta_en_total(rep):
            continue
        precio = rep.get('precio_unitario_clp')
        if precio is None or (isinstance(precio, str) and not precio.strip()):
            faltantes.append(str(rep.get('nombre') or rep.get('id') or i))
            continue
        cant = max(1, int(rep.get('cantidad') or 1))
        costo_rep += cant * _to_int_clp(precio)
    mo = 0
    for i, lin in enumerate(mano_obra_lineas or []):
        if not isinstance(lin, dict):
            continue
        if str(lin.get('origen') or '') == 'sugerencia' and str(lin.get('estado_sugerencia') or '') != 'aceptada':
            continue
        if lin.get('precio_pendiente') is True or lin.get('monto_clp') is None:
            faltantes.append(str(lin.get('nombre') or lin.get('id') or f'mo-{i}'))
            continue
        mo += _to_int_clp(lin.get('monto_clp'))
    desc, total = calcular_descuento_aplicado(
        costo_repuestos_clp=costo_rep,
        mano_obra_clp=mo,
        descuento_tipo=descuento_tipo or '',
        descuento_alcance=descuento_alcance or DESCUENTO_ALCANCE_MANO_OBRA,
        descuento_valor=descuento_valor or 0,
    )
    completo = not faltantes
    persistido = _to_int_clp(total_persistido)
    return {
        'costo_repuestos_clp': costo_rep if completo else None,
        'mano_obra_clp': mo,
        'descuento_clp': desc,
        'total_clp': total if completo else None,
        'total_persistido_clp': persistido,
        'total_conocido_parcial_clp': total,
        'total_alineado': bool(completo and total == persistido),
        'totales_completos': completo,
        'totales_faltantes': faltantes,
        'totales_fuente': 'lineas_respuesta',
        'precios_iva': 'incluido',
    }


def resolver_obligacion_cotizacion(cotizacion) -> dict[str, Any]:
    """Obligación aceptada. No persiste. Una cotización flotante no es deuda.

    Si el total guardado no coincide con las líneas de esta misma respuesta,
    la obligación queda desconocida: no se usa ni el número viejo ni el nuevo.
    `metadata.obligacion_congelada_clp` gana solo cuando ya fue escrita en un
    guardado de aceptación, nunca en un GET.
    """
    estado = str(getattr(cotizacion, 'estado', '') or '')
    meta = getattr(cotizacion, 'metadata', None)
    meta = meta if isinstance(meta, dict) else {}
    if estado == 'aceptada' and meta.get('obligacion_congelada_clp') not in (None, ''):
        try:
            monto = int(meta.get('obligacion_congelada_clp'))
        except (TypeError, ValueError):
            monto = None
        if monto is not None and monto >= 0:
            return {
                'obligacion_clp': monto,
                'obligacion_conocida': True,
                'obligacion_fuente': 'congelada',
                'obligacion_faltantes': [],
            }
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.mano_obra_lineas import (
        resolver_mano_obra_lineas,
    )

    canon = totales_desde_lineas_respuesta(
        list(getattr(cotizacion, 'repuestos', None) or []),
        resolver_mano_obra_lineas(cotizacion),
        descuento_tipo=getattr(cotizacion, 'descuento_tipo', '') or '',
        descuento_alcance=getattr(cotizacion, 'descuento_alcance', '') or DESCUENTO_ALCANCE_MANO_OBRA,
        descuento_valor=getattr(cotizacion, 'descuento_valor', 0) or 0,
        total_persistido=getattr(cotizacion, 'total_clp', 0),
    )
    if estado != 'aceptada':
        return {
            'obligacion_clp': None,
            'obligacion_conocida': False,
            'obligacion_fuente': 'no_aceptada',
            'obligacion_faltantes': [],
        }
    if not canon['totales_completos'] or canon['total_clp'] is None:
        return {
            'obligacion_clp': None,
            'obligacion_conocida': False,
            'obligacion_fuente': 'incompleto',
            'obligacion_faltantes': list(canon['totales_faltantes']),
        }
    if not canon['total_alineado']:
        return {
            'obligacion_clp': None,
            'obligacion_conocida': False,
            'obligacion_fuente': 'discrepancia',
            'obligacion_faltantes': ['total_no_alineado'],
        }
    return {
        'obligacion_clp': int(canon['total_clp']),
        'obligacion_conocida': True,
        'obligacion_fuente': 'lineas_respuesta',
        'obligacion_faltantes': [],
    }


def aplicar_totales_cotizacion(cotizacion) -> None:
    """Recalcula repuestos, mano de obra bruta, descuento_clp y total a pagar."""
    costo_rep, mo, _bruto = recalcular_totales(
        list(cotizacion.repuestos or []),
        int(cotizacion.mano_obra_clp or 0),
    )
    desc, total = calcular_descuento_aplicado(
        costo_repuestos_clp=costo_rep,
        mano_obra_clp=mo,
        descuento_tipo=getattr(cotizacion, 'descuento_tipo', '') or '',
        descuento_alcance=getattr(cotizacion, 'descuento_alcance', '') or DESCUENTO_ALCANCE_MANO_OBRA,
        descuento_valor=getattr(cotizacion, 'descuento_valor', 0) or 0,
    )
    cotizacion.costo_repuestos_clp = costo_rep
    cotizacion.mano_obra_clp = mo
    cotizacion.descuento_clp = desc
    cotizacion.total_clp = total


def normalizar_cotizacion_ia(data: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    repuestos_raw = data.get('repuestos') or []
    if not isinstance(repuestos_raw, list):
        repuestos_raw = []
    repuestos = [normalizar_repuesto(r, i) for i, r in enumerate(repuestos_raw[:12])]
    sugerencias_raw = data.get('sugerencias') or []
    if isinstance(sugerencias_raw, list):
        for j, sug in enumerate(sugerencias_raw[:6]):
            if not isinstance(sug, dict):
                continue
            item_sug = dict(sug)
            item_sug['origen'] = 'sugerencia'
            item_sug['estado_sugerencia'] = 'pendiente'
            if not str(item_sug.get('motivo_sugerencia') or '').strip():
                item_sug['motivo_sugerencia'] = str(item_sug.get('motivo') or '').strip()
            repuestos.append(normalizar_repuesto(item_sug, len(repuestos) + j))

    mano_obra = _to_int_clp(data.get('mano_obra_clp'))
    if mano_obra == 0:
        mano_obra = _to_int_clp(data.get('costo_mano_obra_clp'))

    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.separar_pedido_taller import (
        aplicar_lectura_taller,
        texto_pedido_taller,
    )

    lectura = texto_pedido_taller(
        str(ctx.get('servicio_nombre') or data.get('servicio_nombre') or ''),
        str(ctx.get('descripcion_problema') or ''),
    )
    repuestos, servicios_lineas, mano_obra = aplicar_lectura_taller(
        repuestos,
        data.get('servicios_lineas'),
        mano_obra,
        pedido=lectura,
        taller=ctx.get('taller'),
        marca=str(ctx.get('marca') or ''),
        modelo=str(ctx.get('modelo') or ''),
        tipo_motor=str(ctx.get('tipo_motor_efectivo') or ''),
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        aplicar_cantidad_aceite_motor,
    )

    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
        deduplicar_mano_obra_lineas,
        deduplicar_repuestos,
    )

    # Preservar metadatos de horas/tarifa/explicación que devolvió el modelo en servicios_lineas
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
        clave_canonica_mano_obra,
    )
    meta_por_clave: dict[str, dict[str, Any]] = {}
    for raw_lin in (data.get('servicios_lineas') or []):
        if isinstance(raw_lin, dict):
            ck = clave_canonica_mano_obra(raw_lin)
            if ck and ck not in meta_por_clave:
                meta_por_clave[ck] = raw_lin
    for lin in servicios_lineas:
        if not isinstance(lin, dict):
            continue
        ck = clave_canonica_mano_obra(lin)
        src_lin = meta_por_clave.get(ck)
        if not src_lin:
            continue
        for k_meta in ('horas_estimadas', 'tarifa_hora_clp', 'origen_tarifa', 'explicacion_mano_obra', 'solape_aplicado'):
            if src_lin.get(k_meta) not in (None, '') and not lin.get(k_meta):
                lin[k_meta] = src_lin[k_meta]

    repuestos = deduplicar_repuestos(repuestos)
    servicios_lineas = deduplicar_mano_obra_lineas(servicios_lineas)
    for rep in repuestos:
        aplicar_cantidad_aceite_motor(
            rep,
            marca=str(ctx.get('marca') or ''),
            modelo=str(ctx.get('modelo') or ''),
            cilindraje=str(ctx.get('cilindraje') or ''),
            tipo_motor=str(
                ctx.get('tipo_motor_efectivo') or data.get('tipo_motor_efectivo') or '',
            ),
        )
    costo_rep, mo, total = recalcular_totales(repuestos, mano_obra)

    advertencias = data.get('advertencias') or []
    if not isinstance(advertencias, list):
        advertencias = [str(advertencias)]
    advertencias = [str(a).strip() for a in advertencias if str(a).strip()][:8]

    pedido = str(ctx.get('servicio_nombre') or '').strip()
    servicio = (
        pedido
        or str(data.get('servicio_nombre') or data.get('servicio') or 'Servicio mecánico').strip()
    )[:255]

    descripcion = str(
        data.get('descripcion_resumen')
        or data.get('descripcion_problema')
        or ctx.get('descripcion_problema')
        or ''
    ).strip()

    tipo_motor = str(data.get('tipo_motor_efectivo') or ctx.get('tipo_motor_efectivo') or '').strip()
    tipo_motor_label = str(
        data.get('tipo_motor_label')
        or ctx.get('tipo_motor_efectivo_label')
        or ''
    ).strip()
    aviso_motor = str(data.get('aviso_motor') or ctx.get('tipo_motor_conflicto_detalle') or '').strip()

    duracion = data.get('duracion_minutos_estimada')
    try:
        duracion_int = int(duracion) if duracion else None
        if duracion_int is not None and duracion_int <= 0:
            duracion_int = None
    except (TypeError, ValueError):
        duracion_int = None

    return {
        'servicio_nombre': servicio,
        'descripcion_problema': descripcion,
        'tipo_motor': tipo_motor,
        'tipo_motor_label': tipo_motor_label,
        'aviso_motor': aviso_motor,
        'duracion_minutos_estimada': duracion_int,
        'repuestos': repuestos,
        'servicios_lineas': servicios_lineas,
        'mano_obra_clp': mo,
        'costo_repuestos_clp': costo_rep,
        'total_clp': total,
        'advertencias': advertencias,
    }
