"""Precio de tienda verificado y cantidad según formato de venta.

Reglas generales (sin tablas por pieza, marca ni tienda):
- El precio de tienda es el de la ficha enlazada, leído de esa página. Si no se
  puede leer o no coincide con lo guardado, la línea queda «Por confirmar».
- Un producto vendido por volumen se cotiza por envase. La cantidad de envases
  sale de lo que requiere el vehículo y del formato de venta; si lo requerido no
  tiene respaldo, queda «Por confirmar».
- El margen del taller se aplica una sola vez sobre el precio del envase.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Callable

_RE_LITROS_TEXTO = re.compile(r'(\d+(?:[.,]\d+)?)\s*(?:l|lt|lts|litro|litros)\b', re.I)


def _entero(v: Any) -> int:
    try:
        return int(round(float(v or 0)))
    except (TypeError, ValueError):
        return 0


def _num(v: Any) -> float:
    try:
        return float(str(v).replace(',', '.'))
    except (TypeError, ValueError):
        return 0.0


def ahora_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def litros_requeridos_con_respaldo(rep: dict, pedido: str = '') -> tuple[float, str]:
    """Litros que requiere el vehículo, solo si hay respaldo.

    Respaldo aceptado: dato guardado con origen del taller o de una ficha del
    vehículo, o litros escritos en el pedido. Una estimación del modelo no es
    respaldo. Devuelve (litros, origen) o (0, '').
    """
    guardado = _num(rep.get('litros_requeridos'))
    origen = str(rep.get('litros_requeridos_origen') or '')
    if guardado > 0 and origen in ('taller', 'ficha_vehiculo', 'pedido', 'fuente_web'):
        return guardado, origen
    nombre = str(rep.get('nombre') or '').strip().lower()
    texto = str(pedido or '').lower()
    if nombre and texto:
        # "5 litros de <nombre>" o "<nombre> 5 litros" dentro del pedido.
        clave = re.escape(nombre.split()[0])
        for patron in (
            rf'(\d+(?:[.,]\d+)?)\s*(?:l|lt|lts|litro|litros)\b[^.;\n]{{0,30}}\b{clave}',
            rf'\b{clave}[^.;\n]{{0,30}}?(\d+(?:[.,]\d+)?)\s*(?:l|lt|lts|litro|litros)\b',
        ):
            m = re.search(patron, texto)
            if m:
                val = _num(m.group(1))
                if 0 < val <= 30:
                    return val, 'pedido'
    return 0.0, ''


def envases_para_cubrir(litros_requeridos: float, litros_envase: float) -> int:
    if litros_requeridos <= 0 or litros_envase <= 0:
        return 0
    return max(1, math.ceil(litros_requeridos / litros_envase - 1e-9))


def combinacion_envases(
    litros_requeridos: float,
    opciones: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Envases que cubren los litros requeridos al menor costo.

    opciones: [{'litros': 4, 'precio': 20000, 'url': ...}, ...]. Devuelve la lista
    de envases elegidos (uno por envase) o [] si no hay opción con precio.
    """
    validas = [
        o for o in opciones
        if isinstance(o, dict) and _num(o.get('litros')) > 0 and _entero(o.get('precio')) > 0
    ]
    if litros_requeridos <= 0 or not validas:
        return []
    mejor: tuple[int, list[dict[str, Any]]] | None = None
    # Búsqueda acotada: hasta 12 envases por formato.
    def buscar(i: int, restante: float, costo: int, elegidos: list[dict[str, Any]]) -> None:
        nonlocal mejor
        if restante <= 1e-9:
            if mejor is None or costo < mejor[0]:
                mejor = (costo, list(elegidos))
            return
        if i >= len(validas) or len(elegidos) >= 12:
            return
        o = validas[i]
        max_n = min(12, math.ceil(restante / _num(o.get('litros')) - 1e-9))
        for n in range(max_n, -1, -1):
            buscar(
                i + 1,
                restante - n * _num(o.get('litros')),
                costo + n * _entero(o.get('precio')),
                elegidos + [o] * n,
            )
    buscar(0, litros_requeridos, 0, [])
    return mejor[1] if mejor else []


def _marcar_por_confirmar(rep: dict, motivo: str) -> None:
    rep['precio_por_confirmar'] = True
    rep['precio_estimado'] = True
    if str(rep.get('certeza') or '') != 'confirmado':
        rep['certeza'] = 'referencial'
    motivos = [m for m in (rep.get('motivos_por_confirmar') or []) if isinstance(m, str)]
    if motivo not in motivos:
        motivos.append(motivo)
    rep['motivos_por_confirmar'] = motivos[:5]


def verificar_precio_en_ficha(
    rep: dict,
    *,
    leer_html: Callable[[str], str] | None = None,
) -> dict:
    """Lee la ficha enlazada y compara su precio con el precio de tienda guardado."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        _precio_desde_html,
    )

    url = str(rep.get('url_producto') or '').strip()
    if not url:
        return {'verificado': False, 'motivo': 'sin_enlace'}
    if leer_html is None:
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
            _leer_html_fichas,
        )

        def leer_html(u: str) -> str:
            try:
                return (_leer_html_fichas([u]) or {}).get(u) or ''
            except Exception:
                return ''
    html = leer_html(url) or ''
    if not html.strip():
        return {'verificado': False, 'motivo': 'ficha_no_legible'}
    if _parece_listado(html, url):
        return {'verificado': False, 'motivo': 'enlace_no_es_ficha'}
    # Precio de oferta visible (<ins> junto a un <del> tachado): es el que se
    # cobra, aunque los datos estructurados traigan el precio anterior.
    precio = _precio_oferta_con_tachado(html)
    if precio <= 0:
        precio = _precio_producto_jsonld(html)
    if precio <= 0:
        precio = _precio_desde_html(html, str(rep.get('nombre') or ''), url)
    if precio <= 0:
        return {'verificado': False, 'motivo': 'ficha_sin_precio', 'html': html}
    return {'verificado': True, 'precio_ficha': int(precio), 'motivo': '', 'html': html}


def _parece_listado(html: str, url: str) -> bool:
    """Categoría o búsqueda: muchos productos y ningún Product único en JSON-LD."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        _iter_jsonld,
    )

    u = (url or '').lower()
    if re.search(r'[?&](q|s|search|query|buscar)=', u) or re.search(r'/(search|buscar|categoria|category|collections?)/?(\?|$)', u):
        return True
    productos = 0
    listado = False
    for data in _iter_jsonld(html):
        nodos = data if isinstance(data, list) else [data]
        for n in nodos:
            if not isinstance(n, dict):
                continue
            tipo = str(n.get('@type') or '')
            if 'Product' in tipo:
                productos += 1
            if any(t in tipo for t in ('ItemList', 'CollectionPage', 'SearchResultsPage')):
                listado = True
            for g in n.get('@graph') or []:
                if isinstance(g, dict):
                    tg = str(g.get('@type') or '')
                    productos += 'Product' in tg
                    listado = listado or any(t in tg for t in ('ItemList', 'CollectionPage', 'SearchResultsPage'))
    return listado and productos != 1


def normalizar_linea_tienda(
    rep: dict,
    *,
    pedido: str = '',
    margen_pct: float | None = None,
    leer_html: Callable[[str], str] | None = None,
    verificar: bool = True,
    vehiculo: dict | None = None,
    metadata_requerimientos: dict | None = None,
) -> dict:
    """Deja la línea con precio de envase verificado, envases y margen una vez."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        litros_envase,
    )

    if not isinstance(rep, dict):
        return rep
    if rep.get('editado_por_taller') or rep.get('editado_manualmente') or rep.get('costo_registrado_clp'):
        return rep
    if str(rep.get('certeza') or '') == 'confirmado':
        return rep
    url = str(rep.get('url_producto') or '').strip()
    fuente = str(rep.get('fuente_marketplace') or '').lower()
    if not url or fuente in ('catalogo', 'catálogo', 'historial', 'proveedor'):
        return rep

    titulo = str(rep.get('nombre_producto') or '')
    precio_actual = _entero(rep.get('precio_unitario_clp'))
    costo = _entero(rep.get('costo_estimado_clp'))

    # Precio de tienda del envase. Si una versión anterior guardó el precio por
    # litro, se recupera el del envase desde la nota o desde el costo.
    precio_tienda = _entero(rep.get('precio_tienda_clp'))
    if precio_tienda <= 0:
        nota = str(rep.get('comentario') or '')
        m = re.search(r'envase de ([\d.,]+) L a \$([\d.]+) CLP', nota)
        if m:
            precio_tienda = _entero(m.group(2).replace('.', ''))
        elif costo > 0 and _costo_explica_precio(costo, precio_actual, margen_pct, litros_envase(titulo)):
            precio_tienda = costo
        else:
            precio_tienda = precio_actual if precio_actual > 0 else costo

    if not verificar and rep.get('precio_tienda_verificado') is not True:
        rep['precio_tienda_verificado'] = False
        _marcar_por_confirmar(rep, 'Precio de tienda pendiente de verificar en la ficha.')
    res_html = ''
    if verificar:
        res = verificar_precio_en_ficha(rep, leer_html=leer_html)
        res_html = res.get('html') or '' 
        if res.get('verificado'):
            rep['motivos_por_confirmar'] = [
                m for m in (rep.get('motivos_por_confirmar') or [])
                if 'verificar' not in m and 'no coincide' not in m
            ]
        if res.get('verificado'):
            precio_ficha = _entero(res.get('precio_ficha'))
            if precio_tienda > 0 and abs(precio_ficha - precio_tienda) > max(2, int(precio_tienda * 0.02)):
                # Lo guardado no es el precio de esta ficha: manda la ficha, pero
                # queda por confirmar para que el taller lo revise.
                _marcar_por_confirmar(rep, 'El precio guardado no coincide con la ficha enlazada.')
            precio_tienda = precio_ficha
            rep['precio_verificado_en'] = ahora_iso()
            rep['precio_tienda_verificado'] = True
        else:
            rep['precio_tienda_verificado'] = False
            _marcar_por_confirmar(rep, {
                'sin_enlace': 'Sin enlace de tienda.',
                'ficha_no_legible': 'No se pudo leer la ficha enlazada.',
                'enlace_no_es_ficha': 'El enlace es una categoría o búsqueda, no una ficha.',
                'ficha_sin_precio': 'La ficha enlazada no muestra precio.',
            }.get(str(res.get('motivo')), 'Precio de tienda sin verificar.'))

    html_ficha = str(res_html or '')
    alternativas = []
    if verificar and (rep.get('alternativas_busqueda') or []):
        alternativas = revisar_alternativas(rep, leer_html=leer_html)
    # Ficha enlazada ilegible (p. ej. 403): probar otra tienda cuya ficha sí se verifique.
    if verificar and rep.get('precio_tienda_verificado') is not True:
        # Primero otra ficha legible de la misma tienda; si no hay, otra tienda.
        dominio_original = _dominio(url)
        orden_alt = sorted(
            alternativas,
            key=lambda a: 0 if _dominio(a.get('url')) == dominio_original else 1,
        )
        for alt in orden_alt:
            if alt.get('precio_tienda_verificado') is True and alt.get('compatibilidad') != 'contradice':
                rep['url_alternativa_ilegible'] = url
                url = str(alt.get('url') or url)
                rep['url_producto'] = url
                if alt.get('nombre_producto'):
                    rep['nombre_producto'] = str(alt['nombre_producto'])[:200]
                    titulo = rep['nombre_producto']
                if alt.get('tienda'):
                    rep['proveedor_nombre'] = str(alt['tienda'])[:200]
                precio_tienda = _entero(alt.get('precio_unitario_clp'))
                rep['precio_tienda_verificado'] = True
                rep['precio_verificado_en'] = ahora_iso()
                rep['motivos_por_confirmar'] = [
                    m for m in (rep.get('motivos_por_confirmar') or [])
                    if 'leer la ficha' not in m and 'verificar' not in m and 'categoría' not in m and 'no muestra precio' not in m
                ]
                html_ficha = _leer_url(url, leer_html)
                break
    evidencia_reutilizada = False
    if vehiculo and rep.get('precio_tienda_verificado') is True:
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.requerimiento_vehiculo import (
            _es_fluido,
            _aplicar_requerimiento,
            evidencia_desde_paginas,
            evidencia_ficha_producto,
        )
        req_actual = rep.get('requerimiento_vehiculo') if isinstance(rep.get('requerimiento_vehiculo'), dict) else {}
        previo_ficha = req_actual.get('origen') == 'ficha_producto'
        if not _es_fluido(rep) and (
            not req_actual or req_actual.get('estado') == 'sin_fuente' or previo_ficha
        ):
            evidencia = evidencia_desde_paginas(rep, vehiculo, metadata_requerimientos or {})
            if not evidencia and html_ficha:
                evidencia = evidencia_ficha_producto(rep, html_ficha, vehiculo)
            if evidencia:
                _aplicar_requerimiento(rep, evidencia, False)
                evidencia_reutilizada = evidencia.get('estado') == 'con_fuente'
            elif previo_ficha and html_ficha:
                rep['requerimiento_vehiculo'] = {'estado': 'sin_fuente', 'fuentes': []}
                _marcar_por_confirmar(rep, 'Requerimiento del vehículo sin fuente citada.')

    estado_compat, motivo_compat = compatibilidad_producto(rep, titulo + ' ' + html_ficha)
    if estado_compat == 'contradice':
        reemplazo = next(
            (a for a in alternativas if a.get('precio_tienda_verificado') is True and a.get('compatibilidad') == 'cumple'),
            None,
        )
        if reemplazo:
            url = str(reemplazo.get('url') or url)
            rep['url_producto'] = url
            if reemplazo.get('nombre_producto'):
                rep['nombre_producto'] = str(reemplazo['nombre_producto'])[:200]
                titulo = rep['nombre_producto']
            precio_tienda = _entero(reemplazo.get('precio_unitario_clp'))
            if reemplazo.get('tienda'):
                rep['proveedor_nombre'] = str(reemplazo['tienda'])[:200]
            html_ficha = _leer_url(url, leer_html)
            rep['precio_tienda_verificado'] = True
            estado_compat = 'cumple'
        else:
            _marcar_por_confirmar(rep, motivo_compat + ' Sin alternativa que cumpla.')
    elif estado_compat == 'sin_comprobar' and motivo_compat:
        _marcar_por_confirmar(rep, motivo_compat)
    rep['compatibilidad_producto'] = estado_compat
    if evidencia_reutilizada:
        rep['motivos_por_confirmar'] = [
            m for m in (rep.get('motivos_por_confirmar') or [])
            if m != 'Requerimiento del vehículo sin fuente citada.'
        ]

    if rep.get('precio_tienda_verificado') is True:
        from mecanimovilapp.apps.ordenes.services.transparencia_linea import tienda_de_ficha, tienda_declarada
        tienda_linea = tienda_de_ficha(rep)
        declarada = tienda_declarada(html_ficha)
        if declarada and tienda_linea:
            from mecanimovilapp.apps.ordenes.services.transparencia_linea import host as _host_linea
            if tienda_linea == _host_linea(url):
                tienda_linea = declarada
        if tienda_linea:
            from mecanimovilapp.apps.ordenes.services.transparencia_linea import misma_tienda
            anterior_casa = str(rep.get('casa_repuesto_nombre') or '').strip()
            if anterior_casa and not misma_tienda(anterior_casa, tienda_linea, url):
                rep.pop('casa_sucursal', None)
                rep.pop('casa_telefono', None)
            rep['tienda_ficha'] = tienda_linea
            rep['tienda_ficha_url'] = url
            rep['proveedor_nombre'] = tienda_linea
            rep['casa_repuesto_nombre'] = tienda_linea
            if rep.get('tienda_ml'):
                rep['tienda_ml'] = tienda_linea

    rep['precio_tienda_clp'] = precio_tienda
    envase = litros_envase(titulo)
    if envase > 0:
        rep['formato_venta_litros'] = envase
        requeridos, origen = litros_requeridos_con_respaldo(rep, pedido)
        _req = rep.get('requerimiento_vehiculo') if isinstance(rep.get('requerimiento_vehiculo'), dict) else {}
        if origen != 'taller' and _req.get('estado') == 'contradictorio':
            requeridos, origen = 0.0, ''
            vals = ', '.join(f'{v:g} L' for v in (_req.get('litros_encontrados') or []))
            _marcar_por_confirmar(rep, f'Fuentes del vehículo se contradicen: {vals}.')
        if requeridos > 0:
            opciones = [
                {'litros': envase, 'precio': precio_tienda, 'url': url, 'titulo': titulo},
            ]
            dominio_elegido = _dominio(url)
            vistos_alt = set()
            for c in list(rep.get('candidatos_envase') or []) + [
                a for a in (rep.get('alternativas_busqueda') or [])
                if isinstance(a, dict) and _dominio(a.get('url')) == dominio_elegido
            ]:
                if isinstance(c, dict) and c.get('url') in vistos_alt:
                    continue
                if isinstance(c, dict):
                    vistos_alt.add(c.get('url'))
                if isinstance(c, dict):
                    lt = litros_envase(str(c.get('nombre_producto') or c.get('titulo') or '')) or _num(c.get('litros'))
                    pr = _entero(c.get('precio_clp') or c.get('precio_unitario_clp'))
                    if lt > 0 and pr > 0 and c.get('precio_tienda_verificado'):
                        opciones.append({'litros': lt, 'precio': pr, 'url': c.get('url') or '', 'titulo': c.get('nombre_producto') or ''})
            combo = combinacion_envases(requeridos, opciones)
            n_envases = len(combo) or envases_para_cubrir(requeridos, envase)
            rep['litros_requeridos'] = requeridos
            rep['litros_requeridos_origen'] = origen
            rep['envases'] = [
                {'litros': e['litros'], 'precio_tienda_clp': e['precio'], 'url': str(e.get('url') or '')} for e in combo
            ] or [{'litros': envase, 'precio_tienda_clp': precio_tienda, 'url': url} for _ in range(n_envases)]
            rep['cantidad'] = n_envases
            costo_total_envases = sum(_entero(e.get('precio_tienda_clp')) for e in rep['envases'])
            # Precio unitario = costo promedio por envase si hay formatos distintos.
            precio_tienda_unit = int(round(costo_total_envases / max(1, n_envases)))
        else:
            rep['cantidad'] = 1
            rep.pop('litros_requeridos', None)
            _marcar_por_confirmar(rep, 'Litros requeridos por el vehículo sin respaldo.')
            precio_tienda_unit = precio_tienda
    else:
        precio_tienda_unit = precio_tienda
        if _num(rep.get('cantidad')) <= 0:
            rep['cantidad'] = 1

    # Margen una sola vez sobre el precio del envase.
    pct = _num(margen_pct)
    rep['costo_estimado_clp'] = precio_tienda_unit
    if pct > 0:
        rep['precio_unitario_clp'] = int(round(precio_tienda_unit * (1 + pct / 100)))
        rep['margen_aplicado_pct'] = pct
    else:
        rep['precio_unitario_clp'] = precio_tienda_unit
    rep['precio_tienda_unitario_clp'] = precio_tienda_unit
    if (
        rep.get('precio_tienda_verificado') is True
        and not rep.get('motivos_por_confirmar')
        and str(rep.get('certeza') or '') != 'confirmado'
    ):
        rep['precio_por_confirmar'] = False
    return rep


def _precio_producto_jsonld(html: str) -> int:
    """Precio del Product principal de la ficha en sus datos estructurados.

    Solo si hay un único Product con precio. Con varios productos (listado o
    relacionados marcados como Product) no se decide aquí.
    """
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        _iter_jsonld,
        _moneda_es_clp,
        _parse_monto_clp,
    )

    productos: list[dict] = []

    def visitar(n):
        if isinstance(n, list):
            for x in n:
                visitar(x)
            return
        if not isinstance(n, dict):
            return
        if '@graph' in n:
            visitar(n.get('@graph'))
        tipo = n.get('@type') or ''
        tipo_s = ' '.join(str(t) for t in tipo) if isinstance(tipo, list) else str(tipo)
        if 'Product' in tipo_s:
            productos.append(n)
        for clave in ('mainEntity',):
            if clave in n:
                visitar(n.get(clave))

    for data in _iter_jsonld(html):
        visitar(data)
    if len(productos) != 1:
        return 0
    ofertas = productos[0].get('offers')
    if isinstance(ofertas, dict) and isinstance(ofertas.get('offers'), list):
        ofertas = ofertas.get('offers')
    if isinstance(ofertas, dict):
        ofertas = [ofertas]
    precios = []
    for o in ofertas or []:
        if not isinstance(o, dict) or not _moneda_es_clp(o.get('priceCurrency')):
            continue
        monto = _parse_monto_clp(o.get('price'))
        if monto <= 0 and isinstance(o.get('priceSpecification'), dict):
            monto = _parse_monto_clp(o['priceSpecification'].get('price'))
        if monto > 0:
            precios.append(monto)
    if not precios:
        return 0
    return min(precios)


def _precio_oferta_con_tachado(html: str) -> int:
    """Precio dentro de <ins> cuando la ficha muestra ademas un <del> tachado."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        _parse_monto_clp,
    )

    pagina = html or ''
    if not re.search(r'<del\b', pagina, re.I):
        return 0
    m = re.search(r'<ins\b[^>]*>(.*?)</ins>', pagina, re.I | re.S)
    if not m:
        return 0
    texto = re.sub(r'<[^>]+>', ' ', m.group(1)).replace('&nbsp;', ' ')
    monto = re.search(r'\$\s*(\d{1,3}(?:\.\d{3})+|\d+)', texto)
    if not monto:
        return 0
    return _parse_monto_clp(monto.group(1))


def _costo_explica_precio(costo: int, precio: int, margen_pct, litros: float) -> bool:
    """El costo guardado es la base del precio actual (con o sin margen, por envase o por litro).

    Si no lo explica, es un costo viejo de otra búsqueda y no reemplaza el precio actual.
    """
    if precio <= 0:
        return True
    pct = _num(margen_pct)
    candidatos = [costo]
    if litros and litros >= 1.5:
        candidatos.append(costo / litros)
    for base in candidatos:
        for factor in (1.0, 1 + pct / 100 if pct > 0 else 1.0):
            esperado = base * factor
            if abs(esperado - precio) <= max(2, esperado * 0.02):
                return True
    return False


def _dominio(url: str) -> str:
    from urllib.parse import urlparse

    host = (urlparse(str(url or '')).hostname or '').lower()
    return host[4:] if host.startswith('www.') else host


def _leer_url(url: str, leer_html) -> str:
    if leer_html is not None:
        try:
            return leer_html(url) or ''
        except Exception:
            return ''
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        _leer_html_fichas,
    )

    try:
        return (_leer_html_fichas([url]) or {}).get(url) or ''
    except Exception:
        return ''


def _viscosidad(texto: str) -> str:
    m = re.search(r'\b(\d{1,2})\s*[wW]\s*-?\s*(\d{2})\b', str(texto or ''))
    return f'{m.group(1)}W-{m.group(2)}' if m else ''


def _normas(texto: str) -> list[str]:
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.requerimiento_vehiculo import _RE_NORMA

    salida: list[str] = []
    for m in _RE_NORMA.finditer(re.sub(r'<[^>]+>', ' ', str(texto or ''))):
        n = re.sub(r'\s+', ' ', m.group(1).upper()).strip()
        if n not in salida:
            salida.append(n)
    return salida


def _norma_clave(n: str) -> str:
    return re.sub(r'[^A-Z0-9]', '', str(n).upper())


def compatibilidad_producto(rep: dict, texto_ficha: str) -> tuple[str, str]:
    """('cumple'|'contradice'|'sin_comprobar', motivo) según el requerimiento con fuente."""
    req = rep.get('requerimiento_vehiculo') if isinstance(rep.get('requerimiento_vehiculo'), dict) else {}
    texto = re.sub(r'<[^>]+>', ' ', texto_ficha or '')
    visc_req = _viscosidad(rep.get('especificacion_requerida') or '')
    refs = [str(r).upper() for r in (rep.get('referencia_requerida') or []) if str(r).strip()]
    if req.get('estado') == 'contradictorio':
        if req.get('litros_encontrados'):
            return 'sin_comprobar', ''  # el motivo con los litros ya se marca al calcular envases
        vals = req.get('viscosidades_encontradas') or req.get('referencias') or []
        return 'sin_comprobar', 'Fuentes del vehículo se contradicen: ' + ', '.join(str(v) for v in vals)
    if visc_req:
        visc_prod = _viscosidad(texto)
        if not visc_prod:
            return 'sin_comprobar', f'La ficha no indica la viscosidad requerida ({visc_req}).'
        if visc_prod != visc_req:
            return 'contradice', f'La ficha indica {visc_prod} y el vehículo requiere {visc_req}.'
        normas_req = _normas(rep.get('especificacion_requerida') or '')
        if normas_req:
            normas_prod = _normas(texto)
            if not normas_prod:
                return 'sin_comprobar', 'La ficha no indica la norma requerida (' + ', '.join(normas_req) + ').'
            if not any(_norma_clave(n) in {_norma_clave(x) for x in normas_prod} for n in normas_req):
                return 'contradice', 'La ficha indica ' + ', '.join(normas_prod) + ' y el vehículo requiere ' + ', '.join(normas_req) + '.'
        return 'cumple', ''
    if refs:
        plano = re.sub(r'[^A-Z0-9]', '', texto.upper())
        if any(re.sub(r'[^A-Z0-9]', '', r) in plano for r in refs):
            return 'cumple', ''
        otras = re.findall(r'(?:REFERENCIA|CODIGO|CÓDIGO|OEM)\s*[:#-]?\s*([A-Z0-9\-/]{4,20})', texto.upper())
        if otras:
            return 'contradice', 'La referencia de la ficha no es la compatible con el vehículo.'
        return 'sin_comprobar', 'No se pudo comprobar la referencia compatible en la ficha.'
    if req and req.get('estado') == 'sin_fuente':
        return 'sin_comprobar', 'Requerimiento del vehículo sin fuente citada.'
    return 'cumple', ''


def revisar_alternativas(rep: dict, leer_html=None, max_lecturas: int = 4) -> list[dict]:
    """Lee alternativas de la búsqueda y deja solo las verificadas en su ficha."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        litros_envase,
    )

    salida = []
    lecturas = 0
    for alt in rep.get('alternativas_busqueda') or []:
        if not isinstance(alt, dict):
            continue
        if alt.get('precio_tienda_verificado') is True:
            salida.append(alt)
            continue
        url = str(alt.get('url') or '')
        if not url or lecturas >= max_lecturas:
            continue
        lecturas += 1
        html = _leer_url(url, leer_html)
        if not html or _parece_listado(html, url):
            salida.append({**alt, 'precio_tienda_verificado': False})
            continue
        precio = _precio_producto_jsonld(html)
        oferta = _precio_oferta_con_tachado(html)
        if oferta > 0:
            precio = oferta
        if precio <= 0:
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
                _precio_desde_html,
            )

            precio = _precio_desde_html(html, titulo_alt := str(alt.get('nombre_producto') or ''), url)
        if precio <= 0:
            salida.append({**alt, 'precio_tienda_verificado': False})
            continue
        titulo = str(alt.get('nombre_producto') or '')
        salida.append({
            **alt,
            'precio_unitario_clp': int(precio),
            'precio_tienda_verificado': True,
            'litros': litros_envase(titulo) or litros_envase(_texto_titulo_html(html)),
            'compatibilidad': compatibilidad_producto(rep, titulo + ' ' + html)[0],
        })
    rep['alternativas_busqueda'] = salida
    return salida


def _texto_titulo_html(html: str) -> str:
    m = re.search(r'<title[^>]*>(.*?)</title>', html or '', re.I | re.S)
    h = re.search(r'<h1[^>]*>(.*?)</h1>', html or '', re.I | re.S)
    return re.sub(r'<[^>]+>', ' ', (m.group(1) if m else '') + ' ' + (h.group(1) if h else ''))


def recalcular_con_litros_taller(rep: dict, litros: float, margen_pct=None) -> dict:
    """Litros escritos por el taller: origen taller, recalcula envases sin releer fichas."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        litros_envase,
    )

    rep['litros_requeridos'] = float(litros)
    rep['litros_requeridos_origen'] = 'taller'
    req = dict(rep.get('requerimiento_vehiculo') or {}) if isinstance(rep.get('requerimiento_vehiculo'), dict) else {}
    req.update({'litros': float(litros), 'origen': 'taller', 'estado': 'con_fuente', 'fecha': ahora_iso()})
    rep['requerimiento_vehiculo'] = req
    rep['motivos_por_confirmar'] = [
        m for m in (rep.get('motivos_por_confirmar') or [])
        if 'Litros requeridos' not in m and 'se contradicen' not in m and 'sin fuente citada' not in m
    ]
    envase = _num(rep.get('formato_venta_litros')) or litros_envase(str(rep.get('nombre_producto') or ''))
    precio_tienda = _entero(rep.get('precio_tienda_clp'))
    if envase > 0 and precio_tienda > 0:
        opciones = [{'litros': envase, 'precio': precio_tienda, 'url': rep.get('url_producto') or ''}]
        dom = _dominio(rep.get('url_producto'))
        for a in rep.get('alternativas_busqueda') or []:
            if isinstance(a, dict) and a.get('precio_tienda_verificado') is True and _dominio(a.get('url')) == dom:
                lt = _num(a.get('litros')) or litros_envase(str(a.get('nombre_producto') or ''))
                pr = _entero(a.get('precio_unitario_clp'))
                if lt > 0 and pr > 0:
                    opciones.append({'litros': lt, 'precio': pr, 'url': a.get('url')})
        combo = combinacion_envases(float(litros), opciones)
        n = len(combo) or envases_para_cubrir(float(litros), envase)
        rep['envases'] = [
            {'litros': e['litros'], 'precio_tienda_clp': e['precio'], 'url': str(e.get('url') or '')} for e in combo
        ] or [{'litros': envase, 'precio_tienda_clp': precio_tienda, 'url': str(rep.get('url_producto') or '')} for _ in range(n)]
        rep['cantidad'] = n
        unit = int(round(sum(_entero(e['precio_tienda_clp']) for e in rep['envases']) / max(1, n)))
        pct = _num(margen_pct if margen_pct is not None else rep.get('margen_aplicado_pct'))
        rep['costo_estimado_clp'] = unit
        rep['precio_tienda_unitario_clp'] = unit
        rep['precio_unitario_clp'] = int(round(unit * (1 + pct / 100))) if pct > 0 else unit
    if not rep.get('motivos_por_confirmar') and rep.get('precio_tienda_verificado') is True:
        rep['precio_por_confirmar'] = False
    return rep
