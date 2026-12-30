"""Datos de presentación coherentes con la ficha enlazada. Solo lecturas: no reescribe lo guardado."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit


def host(url) -> str:
    u = str(url or '').strip()
    if not u:
        return ''
    try:
        h = (urlsplit(u if '://' in u else '//' + u).hostname or '').lower()
    except ValueError:
        return ''
    return h[4:] if h.startswith('www.') else h


def _n(t) -> str:
    s = unicodedata.normalize('NFKD', str(t or '').lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', '', s)


def _en(h: str, d) -> bool:
    d = host(d)
    return bool(h and d and (h == d or h.endswith('.' + d)))


def _registro() -> list[tuple[str, str]]:
    from mecanimovilapp.apps.ordenes.casas_especialistas import PERFILES
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        _especialistas,
        _fuentes,
    )

    out = []
    for p in list(PERFILES) + list(_fuentes()) + list(_especialistas()):
        if not isinstance(p, dict):
            continue
        d = str(p.get('dominio') or '')
        for k in ('nombre', 'alias'):
            nombre = str(p.get(k) or '').strip()
            if nombre and d:
                out.append((nombre, d))
    return out


def tienda_conocida_de_url(url) -> str:
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        nombre_tienda_visible,
    )

    h = host(url)
    if not h:
        return ''
    for nombre, d in _registro():
        if _en(h, d):
            return nombre_tienda_visible(nombre) or nombre
    if h == 'mercadolibre.cl' or h.endswith('.mercadolibre.cl') or h == 'mercadolibre.com':
        return 'Mercado Libre'
    return ''


def corresponde(rotulo, url) -> bool:
    """False si el rótulo nombra una tienda conocida de otro dominio."""
    r = _n(rotulo)
    h = host(url)
    if not r or not h:
        return True
    dominios = [d for nombre, d in _registro() if _n(nombre) == r]
    if not dominios:
        return True
    return any(_en(h, d) for d in dominios)


def misma_tienda(rotulo, tienda, url) -> bool:
    a, b = _n(rotulo), _n(tienda)
    if not a:
        return False
    if a == b:
        return True
    h = host(url)
    return any(_n(nombre) == a and _en(h, d) for nombre, d in _registro())


def tienda_de_ficha(rep: dict) -> str:
    """Tienda guardada con el producto enlazado; si no hay, dominio de la URL."""
    if not isinstance(rep, dict):
        return ''
    url = str(rep.get('url_producto') or '').strip()
    h = host(url)
    if not h:
        return ''
    guardada = str(rep.get('tienda_ficha') or '').strip()
    if guardada and str(rep.get('tienda_ficha_url') or '') == url and corresponde(guardada, url):
        return guardada

    conocida = tienda_conocida_de_url(url)
    raices = _n(h)
    for clave in ('opciones', 'alternativas_busqueda', 'fuentes_detalle'):
        for item in rep.get(clave) or []:
            if not isinstance(item, dict) or str(item.get('url') or '').strip() != url:
                continue
            t = str(item.get('tienda') or '').strip()
            if t and corresponde(t, url) and (not conocida or misma_tienda(t, conocida, url)):
                # Una casa sugerida copiada a la opción no prueba que el producto sea de ahí.
                if conocida or _n(t) != _n(rep.get('casa_sugerida') or '') or _nombre_en_dominio(t, h):
                    return conocida or t
    if conocida:
        # Se conserva el nombre guardado si corresponde a la misma tienda.
        for k in ('proveedor_nombre', 'referencia_tienda', 'casa_repuesto_nombre', 'tienda_ml'):
            t = str(rep.get(k) or '').strip()
            if t and _n(t) == _n(conocida):
                return t
        return conocida

    sugeridas = {_n(rep.get(k)) for k in ('casa_sugerida',) if rep.get(k)}
    for k in ('proveedor_nombre', 'referencia_tienda', 'tienda_ml', 'casa_repuesto_nombre'):
        t = str(rep.get(k) or '').strip()
        if not t or _n(t) in ('estimado', 'catalogomecanimovil', 'tienda'):
            continue
        if not corresponde(t, url):
            continue
        if _n(t) in sugeridas and not _nombre_en_dominio(t, h):
            continue
        if k == 'casa_repuesto_nombre' and not _nombre_en_dominio(t, h):
            continue
        return t
    return h if raices else ''


def _nombre_en_dominio(nombre, h) -> bool:
    a = _n(nombre)
    b = _n(h)
    return bool(a and b and a in b)


def comentario_interno(texto, rep: dict | None = None) -> bool:
    """Nota generada por la búsqueda o la selección de tienda; no una nota escrita por el taller."""
    t = str(texto or '').strip()
    if not t:
        return False
    rep = rep if isinstance(rep, dict) else {}
    if rep.get('comentario_manual') is True:
        return False
    s = unicodedata.normalize('NFKD', t.lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    for k in ('motivo_seleccion', 'motivo_tienda', 'nota_referencia'):
        v = str(rep.get(k) or '').strip()
        if v and v == t:
            return True
    patrones = (
        r'\(especialista [^)]*\)', r':\s*especialista ', r'consulta disponibilidad y precio',
        r'referencia:\s*.+\$', r'mejor precio encontrado', r'precio en oferta \(normal',
        r'\(solo en linea\)', r'tiene todos los repuestos', r'precio referencial de ',
        r'^se busc', r'^no se pudo consultar', r'^sin ficha de', r'^no pudimos consultar',
        r'^precio estimado', r'no encontramos este repuesto', r'^cotizado:', r'^cotizado por ',
        r'unica casa', r'^mejor precio con stock', r'^balance precio', r'^proveedor confiable',
        r'^stock inmediato', r'^consolidado', r'^no se encontraron proveedores',
        r'envase de [\d.,]+ l a \$', r'se cotiza \$', r'^desde catalogo del taller',
        r'^sugerido por el servicio pedido', r'^estimacion de mercado', r'^precio asumido',
        r'^referencia historial', r'^el monto sale del historial', r'escribe el precio y la casa',
    )
    return any(re.search(p, s) for p in patrones)


def comentario_cliente(rep: dict) -> str:
    c = str((rep or {}).get('comentario') or '').strip()
    return '' if comentario_interno(c, rep) else c


def _litros(v) -> str:
    return f'{float(v):g}'.replace('.', ',')


def descripcion_envases(rep: dict) -> str:
    """Descripción pública de los envases comprados, sin costos."""
    env = (rep or {}).get('envases')
    if not isinstance(env, list) or not env:
        return ''
    try:
        cantidad = int(rep.get('cantidad') or 1)
    except (TypeError, ValueError):
        return ''
    if len(env) != cantidad:
        return ''
    grupos: dict[float, int] = {}
    for e in env:
        if not isinstance(e, dict):
            return ''
        try:
            lt = float(e.get('litros') or 0)
        except (TypeError, ValueError):
            return ''
        if lt <= 0:
            return ''
        grupos[lt] = grupos.get(lt, 0) + 1
    if len(env) == 1:
        return f'{_litros(next(iter(grupos)))} L (1 × {_litros(next(iter(grupos)))} L)'
    total = sum(lt * n for lt, n in grupos.items())
    detalle = ' + '.join(f'{n} × {_litros(lt)} L' for lt, n in sorted(grupos.items(), reverse=True))
    return f'{_litros(total)} L ({detalle})'


def envases_con_enlaces(rep: dict) -> list[dict]:
    """Cada envase con la ficha de la que salió su precio. Reconstruye cotizaciones guardadas."""
    env = rep.get('envases')
    if not isinstance(env, list):
        return []
    url = str(rep.get('url_producto') or '')
    candidatos = []
    if url:
        candidatos.append({
            'url': url,
            'litros': rep.get('formato_venta_litros'),
            'precio': rep.get('precio_tienda_clp'),
        })
    for clave in ('alternativas_busqueda', 'candidatos_envase'):
        for a in rep.get(clave) or []:
            if isinstance(a, dict) and a.get('url') and a.get('precio_tienda_verificado') is True:
                from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
                    litros_envase,
                )
                lt = a.get('litros') or litros_envase(str(a.get('nombre_producto') or ''))
                candidatos.append({
                    'url': a.get('url'),
                    'litros': lt,
                    'precio': a.get('precio_clp') or a.get('precio_unitario_clp'),
                })
    out = []
    for e in env:
        if not isinstance(e, dict):
            continue
        nuevo = dict(e)
        if not nuevo.get('url'):
            for c in candidatos:
                try:
                    ok = (
                        float(c.get('litros') or 0) == float(e.get('litros') or 0)
                        and int(round(float(c.get('precio') or 0))) == int(round(float(e.get('precio_tienda_clp') or 0)))
                    )
                except (TypeError, ValueError):
                    ok = False
                if ok and host(c.get('url')) == host(url):
                    nuevo['url'] = str(c['url'])
                    break
        out.append(nuevo)
    return out


def vista_taller(rep: dict, original: dict) -> dict:
    """Ajusta la copia que ve el taller. No modifica la línea guardada."""
    url = str(rep.get('url_producto') or '').strip()
    if url:
        # Solo lo guardado: la validación al leer puede derivar otros rótulos.
        tienda = tienda_de_ficha(original) if str(original.get('url_producto') or '').strip() == url else tienda_de_ficha(rep)
        if tienda:
            rep['tienda_ficha'] = tienda
            anterior = str(rep.get('casa_repuesto_nombre') or '').strip()
            rep['casa_repuesto_nombre'] = tienda
            rep['proveedor_nombre'] = tienda
            if anterior and not misma_tienda(anterior, tienda, url):
                for k in ('casa_sucursal', 'casa_telefono'):
                    if k in rep:
                        rep[k] = ''
            if rep.get('tienda_ml') and not corresponde(rep.get('tienda_ml'), url):
                rep['tienda_ml'] = tienda
            sugerida = str(rep.get('casa_sugerida') or '').strip()
            if sugerida and not misma_tienda(sugerida, tienda, url):
                rep['casa_sugerida'] = ''
                rep['nota_referencia'] = ''
            if rep.get('precio_tienda_verificado') is True:
                rep['url_referencia'] = url
                rep['tienda_referencia'] = tienda
    if isinstance(rep.get('envases'), list) and rep.get('envases'):
        rep['envases'] = envases_con_enlaces(rep)

    if url and rep.get('precio_tienda_verificado') is True:
        manual = comentario_cliente(original)
        rep['comentario'] = manual
        for k in ('motivo_seleccion', 'motivo_tienda'):
            v = str(rep.get(k) or '')
            if v and comentario_interno(v, rep):
                rep[k] = ''
    else:
        manual = comentario_cliente(original)
        if manual:
            rep['comentario'] = manual
    return rep


def envases_mixtos(rep: dict) -> bool:
    env = [e for e in (rep.get('envases') or []) if isinstance(e, dict)]
    return len({float(e.get('litros') or 0) for e in env}) > 1


def tienda_declarada(html: str) -> str:
    """Nombre del sitio que declara la propia ficha (og:site_name)."""
    from html.parser import HTMLParser

    class P(HTMLParser):
        nombre = ''

        def handle_starttag(self, tag, attrs):
            d = {k.lower(): (v or '') for k, v in attrs}
            if tag == 'meta' and (d.get('property') or d.get('name') or '').lower() == 'og:site_name':
                self.nombre = d.get('content', '').strip()[:200]

    parser = P()
    parser.feed(html or '')
    return parser.nombre
