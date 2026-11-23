"""Resuelve precio, banda y certeza de una línea de repuesto."""
from __future__ import annotations

from typing import Any

from .categoria_repuesto import categoria_de_repuesto, factor_mercado_categoria
from .familias_sensibles import linea_especificacion_pendiente


CERTEZA_CONFIRMADO = 'confirmado'
CERTEZA_ASUMIDO = 'asumido'
CERTEZA_REFERENCIAL = 'referencial'
CERTEZA_SIN_PRECIO = 'sin_precio'

_FUENTES_TALLER = ('proveedor', 'catalogo')
_FUENTES_REFERENCIAL = ('historial', 'web', 'mercadolibre')
_FUENTES_MERCADO = ('web', 'mercadolibre')

MOTIVO_ESPECIFICACION = 'especificacion'
MOTIVO_SIN_REFERENCIA = 'sin_referencia'

_MAX_FUENTES_DETALLE = 3
_ETIQUETA_FUENTE = {
    'proveedor': 'Mis precios',
    'catalogo': 'Catálogo del taller',
    'historial': 'Historial del taller',
    'web': 'Tienda web',
    'mercadolibre': 'Mercado Libre',
}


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


def _confianza_habilitada() -> bool:
    try:
        from django.conf import settings

        return bool(getattr(settings, 'PRECIO_CONFIANZA_ENABLED', False))
    except Exception:
        return False


def linea_es_firme(rep: dict[str, Any] | None) -> bool:
    """True solo si el monto (> 0) lo escribió o aceptó explícitamente el taller."""
    if not isinstance(rep, dict):
        return False
    precio = _to_int_clp(rep.get('precio_unitario_clp'))
    if precio <= 0:
        return False
    origen = str(rep.get('origen_precio') or '').strip().lower()
    if origen == 'taller':
        return True
    if origen:
        return False
    fuente = str(rep.get('fuente_marketplace') or rep.get('fuente_repuesto') or '').strip().lower()
    if fuente in (*_FUENTES_TALLER, *_FUENTES_MERCADO):
        return False
    return bool(
        rep.get('aceptado_por_taller') is True
        or rep.get('precio_aceptado_taller') is True
        or rep.get('confirmado_por_taller') is True
    )


def marcar_linea_firme_taller(
    rep: dict[str, Any],
    precio_clp: int | None = None,
) -> dict[str, Any]:
    """Fija una línea con monto escrito o aceptado por el taller."""
    precio = _to_int_clp(
        precio_clp if precio_clp is not None else rep.get('precio_unitario_clp'),
    )
    if precio <= 0:
        return rep
    rep['precio_unitario_clp'] = precio
    rep['precio_min_clp'] = precio
    rep['precio_max_clp'] = precio
    rep['certeza'] = CERTEZA_CONFIRMADO
    rep['origen_precio'] = 'taller'
    rep['precio_estimado'] = False
    rep.pop('precio_referencia_mercado', None)
    rep.pop('motivo_sin_precio', None)
    rep.pop('_estimado', None)
    return rep


def backfill_certeza(rep: dict[str, Any]) -> str:
    """Deriva certeza de fuente/monto (PRD §7.9). No pisa una certeza ya válida."""
    if str(rep.get('origen_precio') or '').strip().lower() == 'taller' and _to_int_clp(
        rep.get('precio_unitario_clp'),
    ) > 0:
        return CERTEZA_CONFIRMADO
    actual = str(rep.get('certeza') or '').strip()
    if actual in (
        CERTEZA_CONFIRMADO, CERTEZA_ASUMIDO, CERTEZA_REFERENCIAL, CERTEZA_SIN_PRECIO,
    ):
        return actual
    fuente = str(rep.get('fuente_marketplace') or rep.get('fuente_repuesto') or '').strip().lower()
    if fuente in _FUENTES_TALLER:
        return CERTEZA_CONFIRMADO
    if fuente in _FUENTES_REFERENCIAL:
        return CERTEZA_REFERENCIAL
    precio = _to_int_clp(rep.get('precio_unitario_clp'))
    if precio > 0:
        return CERTEZA_REFERENCIAL
    return CERTEZA_SIN_PRECIO


def aplicar_derivados_certeza(rep: dict[str, Any]) -> None:
    """precio_estimado / precio_referencia_mercado se derivan de certeza."""
    if linea_es_firme(rep):
        precio = _to_int_clp(rep.get('precio_unitario_clp'))
        rep['certeza'] = CERTEZA_CONFIRMADO
        origen = str(rep.get('origen_precio') or '').strip().lower()
        fuente = str(rep.get('fuente_marketplace') or rep.get('fuente_repuesto') or '').strip().lower()
        if not origen and fuente not in (*_FUENTES_TALLER, *_FUENTES_MERCADO):
            rep['origen_precio'] = 'taller'
        rep['precio_estimado'] = False
        rep['precio_min_clp'] = precio
        rep['precio_max_clp'] = precio
        rep.pop('precio_referencia_mercado', None)
        rep.pop('motivo_sin_precio', None)
        rep.pop('_estimado', None)
        return
    certeza = backfill_certeza(rep)
    rep['certeza'] = certeza
    rep['precio_estimado'] = certeza != CERTEZA_CONFIRMADO
    if certeza == CERTEZA_REFERENCIAL:
        rep['precio_referencia_mercado'] = True
    else:
        rep.pop('precio_referencia_mercado', None)


def _partir_bujia_asumida(next_rep: dict[str, Any]) -> dict[str, Any]:
    """$32.000 × 4 sin tienda es el juego de bujías, no cada una. La banda queda."""
    from .busqueda_web_repuestos import precio_unitario_bujia_asumido

    tiene_ficha = bool(
        str(next_rep.get('url_producto') or '').strip()
        or str(next_rep.get('proveedor_nombre') or '').strip()
    )
    unit = _to_int_clp(next_rep.get('precio_unitario_clp'))
    nuevo, nota = precio_unitario_bujia_asumido(
        str(next_rep.get('nombre') or ''),
        unit,
        next_rep.get('cantidad'),
        tiene_ficha=tiene_ficha,
    )
    if not nota or nuevo == unit:
        nuevo = unit
    else:
        next_rep['precio_unitario_clp'] = nuevo
        if not str(next_rep.get('comentario') or '').strip():
            next_rep['comentario'] = nota[:300]
    if tiene_ficha:
        return next_rep
    from .busqueda_web_repuestos import _monto_banda_por_unidad

    techo = _monto_banda_por_unidad(
        str(next_rep.get('nombre') or ''),
        _to_int_clp(next_rep.get('precio_max_clp')),
        next_rep.get('cantidad'),
    )
    unitario = _to_int_clp(next_rep.get('precio_unitario_clp'))
    if techo > 0 and unitario > techo:
        next_rep['precio_unitario_clp'] = techo
    return next_rep


def aplicar_techo_ia_si_falta_unitario(rep: dict[str, Any]) -> dict[str, Any]:
    """Si no hay ficha, cobra el techo del rango que Gemini ya entregó.

    Un techo fuera de la banda de esa pieza (aceite a $300.000, rodamiento
    piloto al precio de un volante) no se usa: queda sin precio para buscarlo.
    En bujías, un techo de $32.000 con cantidad 4 es el juego, no cada NGK.
    """
    next_rep = dict(rep)
    if linea_es_firme(next_rep):
        aplicar_derivados_certeza(next_rep)
        return next_rep
    if _to_int_clp(next_rep.get('precio_unitario_clp')) > 0:
        return _partir_bujia_asumida(next_rep)
    techo = _to_int_clp(next_rep.get('precio_max_clp'))
    piso = _to_int_clp(next_rep.get('precio_min_clp'))
    if techo <= 0 and piso <= 0:
        return next_rep
    if techo <= 0:
        techo = piso
    if piso <= 0:
        piso = techo
    if piso > techo:
        piso, techo = techo, piso
    nombre = str(next_rep.get('nombre') or '')
    if not _monto_en_banda_de_pieza(nombre, techo):
        if _monto_en_banda_de_pieza(nombre, piso):
            techo = piso
        else:
            next_rep['precio_min_clp'] = 0
            next_rep['precio_max_clp'] = 0
            return next_rep
    if not _monto_en_banda_de_pieza(nombre, piso):
        piso = techo
    next_rep['precio_unitario_clp'] = techo
    next_rep['precio_min_clp'] = piso
    next_rep['precio_max_clp'] = techo
    if _to_int_clp(next_rep.get('precio_referencia_ia')) <= 0:
        next_rep['precio_referencia_ia'] = techo
    next_rep['certeza'] = CERTEZA_ASUMIDO
    next_rep.pop('motivo_sin_precio', None)
    aplicar_derivados_certeza(next_rep)
    return _partir_bujia_asumida(next_rep)


def _monto_en_banda_de_pieza(nombre: str, precio: int) -> bool:
    if precio <= 0:
        return False
    from .busqueda_web_repuestos import _precio_plausible_para_linea

    return _precio_plausible_para_linea(nombre, precio)


def aplicar_techo_ia_en_repuestos(repuestos: list | None) -> list:
    out: list = []
    for row in repuestos or []:
        if isinstance(row, dict):
            out.append(aplicar_techo_ia_si_falta_unitario(row))
        else:
            out.append(row)
    return out


def _hits_con_precio(hits: list[dict[str, Any]], fuentes: tuple[str, ...]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for hit in hits:
        if str(hit.get('fuente_marketplace') or '') not in fuentes:
            continue
        if _to_int_clp(hit.get('precio_unitario_clp')) > 0:
            out.append(hit)
    return out


def _dominio_de_url(url: str) -> str:
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or '').lower()
    except Exception:
        return ''
    return host[4:] if host.startswith('www.') else host


def _detalle_fuentes(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fuentes que sostienen el precio, con nombre de tienda y link (solo taller)."""
    out: list[dict[str, Any]] = []
    for hit in hits[:_MAX_FUENTES_DETALLE]:
        fuente = str(hit.get('fuente_marketplace') or '').strip()
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
            nombre_tienda_visible,
        )

        cruda = str(hit.get('proveedor_nombre') or hit.get('tienda_ml') or hit.get('tienda') or '').strip()
        tienda = nombre_tienda_visible(cruda) or cruda
        url = str(hit.get('url_producto') or hit.get('url') or '').strip()[:500]
        nombre = str(hit.get('nombre_producto') or hit.get('nombre') or '').strip()[:200]
        row = {
            'fuente': fuente[:40],
            'tienda': (tienda or _ETIQUETA_FUENTE.get(fuente) or 'Referencia')[:120],
            'dominio': _dominio_de_url(url)[:120],
            'precio_clp': _to_int_clp(hit.get('precio_unitario_clp') or hit.get('precio_clp')),
            'url': url,
        }
        if nombre:
            row['nombre'] = nombre
        out.append(row)
    return out


def _anotar_ficha_en_linea(next_rep: dict[str, Any], hit: dict[str, Any]) -> None:
    """Deja en la línea el título y el link de la ficha que sostiene el monto."""
    url = str(hit.get('url_producto') or hit.get('url') or '').strip()[:500]
    if url:
        next_rep['url_producto'] = url
    nombre_prod = str(hit.get('nombre_producto') or hit.get('nombre') or '').strip()[:200]
    if nombre_prod:
        next_rep['nombre_producto'] = nombre_prod
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        nombre_tienda_visible,
    )

    cruda = str(hit.get('proveedor_nombre') or hit.get('tienda') or hit.get('tienda_ml') or '').strip()
    tienda = (nombre_tienda_visible(cruda) or cruda)[:200]
    if tienda and not str(next_rep.get('proveedor_nombre') or '').strip():
        next_rep['proveedor_nombre'] = tienda


def _aplicar_precio_legacy(next_rep: dict[str, Any], hits: list[dict[str, Any]]) -> None:
    """Catálogo y historial primero. La web solo entra si la ficha es esa pieza y el monto cabe."""
    from .busqueda_web_repuestos import _ficha_cubre_pieza, _precio_plausible_para_linea

    precio_ia = _to_int_clp(next_rep.get('precio_unitario_clp'))
    nombre = str(next_rep.get('nombre') or '')

    def _hit_sirve(hit: dict[str, Any], precio_hit: int) -> bool:
        fuente = str(hit.get('fuente_marketplace') or '')
        titulo = str(hit.get('nombre_producto') or hit.get('nombre') or '')
        if titulo and not _ficha_cubre_pieza(nombre, titulo):
            return False
        if fuente in ('web', 'mercadolibre') and not _precio_plausible_para_linea(nombre, precio_hit):
            return False
        return True

    for fuente in ('catalogo', 'historial', 'web'):
        for hit in hits:
            if str(hit.get('fuente_marketplace') or '') != fuente:
                continue
            precio_hit = _to_int_clp(hit.get('precio_unitario_clp'))
            if precio_hit > 0 and _hit_sirve(hit, precio_hit):
                next_rep['precio_unitario_clp'] = precio_hit
                if fuente == 'historial' and (
                    str(hit.get('origen_precio') or '').strip().lower() == 'taller'
                    or str(hit.get('certeza') or '').strip().lower() == CERTEZA_CONFIRMADO
                ):
                    next_rep['certeza'] = CERTEZA_CONFIRMADO
                    next_rep['origen_precio'] = 'taller'
                    next_rep['precio_estimado'] = False
                    next_rep['precio_min_clp'] = precio_hit
                    next_rep['precio_max_clp'] = precio_hit
                elif fuente == 'web':
                    next_rep['precio_referencia_mercado'] = True
                return
    if precio_ia <= 0:
        for hit in hits:
            if str(hit.get('fuente_marketplace') or '') != 'mercadolibre':
                continue
            precio_hit = _to_int_clp(hit.get('precio_unitario_clp'))
            if precio_hit > 0 and _hit_sirve(hit, precio_hit):
                next_rep['precio_unitario_clp'] = precio_hit
                return


def resolver_precio_linea(
    next_rep: dict[str, Any],
    hits: list[dict[str, Any]],
    *,
    confianza_enabled: bool | None = None,
) -> None:
    """Asigna precio, banda y certeza. Mutación in-place.

    Con el flag apagado conserva el monto del pipeline actual y solo anota
    certeza/banda. Con el flag encendido: jerarquía nueva, factor de mostrador
    y la IA no escribe monto.
    """
    if linea_es_firme(next_rep):
        aplicar_derivados_certeza(next_rep)
        return

    enabled = _confianza_habilitada() if confianza_enabled is None else confianza_enabled
    categoria = categoria_de_repuesto(next_rep)
    next_rep['categoria'] = categoria

    if not enabled:
        _aplicar_precio_legacy(next_rep, hits)
        precio = _to_int_clp(next_rep.get('precio_unitario_clp'))
        if precio > 0:
            next_rep.setdefault('precio_min_clp', precio)
            next_rep.setdefault('precio_max_clp', precio)
        aplicar_derivados_certeza(next_rep)
        return

    spec_pendiente = linea_especificacion_pendiente(next_rep)
    _resolver_con_confianza(next_rep, hits, categoria)

    if not spec_pendiente:
        return

    # La variante sigue pendiente de revisión, pero el monto de la ficha queda
    # en la línea: el taller lo vio en la búsqueda y tiene que poder comprobarlo.
    next_rep['especificacion_pendiente'] = True
    next_rep['compatibilidad'] = next_rep.get('compatibilidad') or 'no_verificada'
    if next_rep.get('certeza') == CERTEZA_CONFIRMADO:
        return
    if _to_int_clp(next_rep.get('precio_unitario_clp')) > 0:
        next_rep.pop('motivo_sin_precio', None)
        aplicar_derivados_certeza(next_rep)
        return
    next_rep['precio_unitario_clp'] = 0
    next_rep['certeza'] = CERTEZA_SIN_PRECIO
    next_rep['motivo_sin_precio'] = MOTIVO_ESPECIFICACION
    aplicar_derivados_certeza(next_rep)


def _resolver_con_confianza(
    next_rep: dict[str, Any],
    hits: list[dict[str, Any]],
    categoria: str,
) -> None:
    """Jerarquía proveedor → catalogo → historial → web/ML × factor → nada."""
    if linea_es_firme(next_rep):
        aplicar_derivados_certeza(next_rep)
        return
    for fuente, certeza in (
        ('proveedor', CERTEZA_CONFIRMADO),
        ('catalogo', CERTEZA_CONFIRMADO),
    ):
        taller_hits = _hits_con_precio(hits, (fuente,))
        if taller_hits:
            precio = _to_int_clp(taller_hits[0].get('precio_unitario_clp'))
            next_rep['precio_unitario_clp'] = precio
            next_rep['precio_min_clp'] = precio
            next_rep['precio_max_clp'] = precio
            next_rep['fuentes_n'] = 1
            next_rep['certeza'] = certeza
            next_rep['origen_precio'] = fuente
            next_rep['factor_mercado'] = 1.0
            next_rep['fuentes_detalle'] = _detalle_fuentes(taller_hits[:1])
            next_rep.pop('motivo_sin_precio', None)
            _anotar_ficha_en_linea(next_rep, taller_hits[0])
            aplicar_derivados_certeza(next_rep)
            return

    hist_taller_hits = [
        h for h in _hits_con_precio(hits, ('historial',))
        if str(h.get('origen_precio') or '').strip().lower() == 'taller'
        or str(h.get('certeza') or '').strip().lower() == CERTEZA_CONFIRMADO
    ]
    if hist_taller_hits:
        precio = _to_int_clp(hist_taller_hits[0].get('precio_unitario_clp'))
        next_rep['precio_unitario_clp'] = precio
        next_rep['precio_min_clp'] = precio
        next_rep['precio_max_clp'] = precio
        next_rep['fuentes_n'] = 1
        next_rep['certeza'] = CERTEZA_CONFIRMADO
        next_rep['origen_precio'] = 'taller'
        next_rep['factor_mercado'] = 1.0
        next_rep['fuentes_detalle'] = _detalle_fuentes(hist_taller_hits[:1])
        next_rep.pop('motivo_sin_precio', None)
        _anotar_ficha_en_linea(next_rep, hist_taller_hits[0])
        aplicar_derivados_certeza(next_rep)
        return

    hist_hits = _hits_con_precio(hits, ('historial',))
    mercado_hits = [
        h for h in _hits_con_precio(hits, _FUENTES_MERCADO)
        if str(h.get('url_producto') or h.get('url') or '').strip()
    ]
    reales = hist_hits + mercado_hits
    if not reales:
        next_rep['precio_unitario_clp'] = 0
        next_rep['certeza'] = CERTEZA_SIN_PRECIO
        next_rep['motivo_sin_precio'] = MOTIVO_SIN_REFERENCIA
        next_rep.pop('fuentes_detalle', None)
        next_rep.pop('fuentes_n', None)
        min_ia = _to_int_clp(next_rep.get('precio_min_clp'))
        max_ia = _to_int_clp(next_rep.get('precio_max_clp'))
        if min_ia > 0 and max_ia > 0:
            if min_ia > max_ia:
                min_ia, max_ia = max_ia, min_ia
            next_rep['precio_min_clp'] = min_ia
            next_rep['precio_max_clp'] = max_ia
        aplicar_derivados_certeza(next_rep)
        return

    precios_crudos = [_to_int_clp(h.get('precio_unitario_clp')) for h in reales]
    precios_ajustados: list[int] = []
    factor = 1.0
    crudo_ml = 0
    for hit, crudo in zip(reales, precios_crudos):
        fuente = str(hit.get('fuente_marketplace') or '')
        if fuente in _FUENTES_MERCADO:
            factor = factor_mercado_categoria(categoria)
            try:
                from django.conf import settings

                tope = float(getattr(settings, 'FACTOR_MERCADO_MAX', 2.50) or 2.50)
            except Exception:
                tope = 2.50
            factor = max(1.0, min(float(factor), tope))
            ajustado = int(round(crudo * factor))
            precios_ajustados.append(ajustado)
            if not crudo_ml:
                crudo_ml = crudo
        else:
            precios_ajustados.append(crudo)

    precio_min = min(precios_ajustados)
    precio_max = max(precios_ajustados)
    if len(mercado_hits) == 1 and not hist_hits:
        # 1 hit web: min = crudo de ficha, max = crudo × factor (techo sugerido).
        precio_min = crudo_ml or precios_crudos[0]
        precio_max = precios_ajustados[0]
    next_rep['precio_min_clp'] = precio_min
    next_rep['precio_max_clp'] = precio_max
    # El unitario es el de la ficha, no el techo con factor. El taller ve el
    # link y decide si cobra más.
    next_rep['precio_unitario_clp'] = precios_crudos[0]
    next_rep['fuentes_n'] = len(reales)
    next_rep['certeza'] = CERTEZA_REFERENCIAL
    next_rep['fuentes_detalle'] = _detalle_fuentes(reales)
    next_rep.pop('motivo_sin_precio', None)
    _anotar_ficha_en_linea(next_rep, reales[0])
    if crudo_ml:
        next_rep['precio_marketplace_clp'] = crudo_ml
        next_rep['factor_mercado'] = factor
    else:
        next_rep['factor_mercado'] = 1.0
    aplicar_derivados_certeza(next_rep)
