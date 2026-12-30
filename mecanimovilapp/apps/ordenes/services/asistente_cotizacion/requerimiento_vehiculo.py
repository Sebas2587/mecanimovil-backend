"""Requerimiento del vehículo con fuente citada, antes de buscar el producto.

Para cada línea se obtiene, por marca, modelo, año y motor, lo que el vehículo
requiere:
- fluido vendido por volumen: litros (con filtro cuando la fuente lo dice),
  viscosidad y norma;
- repuesto: referencia o medida compatible.

Solo cuenta como respaldo un dato con fuente: una página leída que nombra ese
vehículo (y el motor, si se conoce), o lo que escribió el taller o el pedido.
Una respuesta del modelo sin fuente no es respaldo. Si las fuentes se
contradicen o no hay fuente, la línea queda «Por confirmar» con los valores
encontrados.

Presupuesto: como máximo una búsqueda por cotización y hasta tres páginas
leídas, y solo si queda tiempo dentro del límite de la tarea. El resultado se
guarda en metadata para no repetir la búsqueda.
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable

from .precio_tienda_verificado import ahora_iso

MAX_PAGINAS_REQUERIMIENTO = 3
# Margen antes del límite suave de la tarea (300 s) para no cortarla.
LIMITE_TAREA_S = 270.0
MINIMO_RESTANTE_S = 40.0

_RE_VISC = re.compile(r'\b(\d{1,2})\s*[wW]\s*-?\s*(\d{2})\b')
_RE_NORMA = re.compile(
    r'\b(ACEA\s*[A-E]\d(?:/[A-E]?\d)?|API\s*[SJC][A-N](?:/[A-N]?\d)?|'
    r'DEXOS\s*\d?|ILSAC\s*GF-?\d|VW\s*\d{3}\s*\d{2}|MB\s*229\.\d+|'
    r'BMW\s*LL-?\d+|RN\s*\d{3,4}|PSA\s*B\d{2}\s*\d{4}|DOT\s*[345](?:\.1)?)\b',
    re.I,
)
_RE_CAPACIDAD = re.compile(
    r'(?:capacidad|capacity|contiene|lleva|carga|llenado|cantidad)[^.;\n]{0,80}?'
    r'(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:l|lt|lts|litros?|litres?)\b',
    re.I,
)
_RE_CON_FILTRO = re.compile(
    r'(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:l|lt|lts|litros?|litres?)\b[^.;\n]{0,40}?(?:con\s+filtro|with\s+filter|incl\.?\s*filtro)',
    re.I,
)
_RE_REF = re.compile(
    r'(?:referencia|c[oó]digo|oem|n[uú]mero\s+de\s+parte|part\s*(?:number|no\.?)|ref\.?)\s*[:#-]?\s*'
    r'([A-Z0-9][A-Z0-9\-/]{3,20})',
    re.I,
)


def _norm(t: Any) -> str:
    import unicodedata

    s = unicodedata.normalize('NFKD', str(t or '').lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9.]+', ' ', s).strip()


def _texto_plano(html: str) -> str:
    t = re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>', ' ', html or '')
    t = re.sub(r'<[^>]+>', ' ', t)
    t = t.replace('&nbsp;', ' ').replace('&#160;', ' ')
    return re.sub(r'\s+', ' ', t)


def _tokens_modelo(modelo: str) -> list[str]:
    return [t for t in _norm(modelo).split() if len(t) >= 2 and t not in ('sport', 'the')]


def pagina_nombra_vehiculo(texto: str, vehiculo: dict) -> bool:
    """La página nombra marca y modelo, y el motor si se conoce."""
    t = ' ' + _norm(texto) + ' '
    marca = _norm(vehiculo.get('marca'))
    if marca and f' {marca} ' not in t and marca not in t:
        return False
    modelo = _tokens_modelo(str(vehiculo.get('modelo') or ''))
    if modelo and not all(tok in t for tok in modelo[:1]):
        return False
    motor = _norm(vehiculo.get('motor') or vehiculo.get('cilindraje') or '')
    m = re.search(r'(\d)[.,](\d)', motor)
    if m:
        cil = f'{m.group(1)}.{m.group(2)}'
        cil2 = f'{m.group(1)},{m.group(2)}'
        if cil not in t and cil2 not in t and f'{m.group(1)} {m.group(2)}' not in t:
            return False
    return True


def _num(v: Any) -> float:
    try:
        return float(str(v).replace(',', '.'))
    except (TypeError, ValueError):
        return 0.0


def extraer_requerimiento_fluido(texto: str) -> dict[str, Any]:
    plano = _texto_plano(texto)
    litros = 0.0
    m = _RE_CON_FILTRO.search(plano)
    if not m:
        m = _RE_CAPACIDAD.search(plano)
    if m:
        val = _num(m.group(1))
        if 0.3 <= val <= 30:
            litros = val
    visc = ''
    mv = _RE_VISC.search(plano)
    if mv:
        visc = f'{mv.group(1)}W-{mv.group(2)}'
    normas = []
    for mn in _RE_NORMA.finditer(plano):
        n = re.sub(r'\s+', ' ', mn.group(1).upper()).strip()
        if n not in normas:
            normas.append(n)
    return {'litros': litros, 'viscosidad': visc, 'normas': normas[:4]}


def extraer_referencia_repuesto(texto: str) -> dict[str, Any]:
    plano = _texto_plano(texto)
    refs = []
    for m in _RE_REF.finditer(plano):
        r = m.group(1).upper().strip('-/')
        if any(ch.isdigit() for ch in r) and r not in refs:
            refs.append(r)
    return {'referencias': refs[:5]}


def _viscosidad_en(rep: dict) -> bool:
    return bool(_RE_VISC.search(str(rep.get('especificacion') or '') + ' ' + str(rep.get('nombre') or '')))


_RE_NOMBRE_FLUIDO = re.compile(
    r'\b(aceite|lubricante|refrigerante|anticongelante|liquido|coolant|atf)\b'
)


def _nombre_es_fluido(rep: dict) -> bool:
    """La línea pide un fluido por su nombre (un filtro no es un fluido)."""
    n = _norm(rep.get('nombre'))
    if 'filtro' in n:
        return False
    return bool(_RE_NOMBRE_FLUIDO.search(n))


def _es_fluido(rep: dict) -> bool:
    from .busqueda_web_repuestos import litros_envase

    if _nombre_es_fluido(rep):
        return True

    if _num(rep.get('formato_venta_litros')) > 0:
        return True
    if litros_envase(str(rep.get('nombre_producto') or '')) > 0:
        return True
    unidad = _norm(rep.get('unidad') or '')
    return unidad in ('l', 'lt', 'litro', 'litros')


def _consulta(rep: dict, veh: dict, fluido: bool) -> str:
    partes = [str(veh.get(k) or '').strip() for k in ('marca', 'modelo', 'anio')]
    motor = str(veh.get('motor') or veh.get('cilindraje') or '').strip()
    if motor:
        partes.append(motor)
    nombre = str(rep.get('nombre') or '').strip()
    if fluido:
        partes += [nombre, 'capacidad litros con filtro viscosidad especificacion']
    else:
        partes += [nombre, 'referencia compatible']
    return ' '.join(p for p in partes if p)[:300]


def _buscar_por_defecto(query: str) -> list[dict]:
    from .busqueda_web_repuestos import _tavily_buscar_uno

    return _tavily_buscar_uno(query, max_results=6)


def _leer_por_defecto(url: str) -> str:
    from .busqueda_web_repuestos import _leer_html_fichas

    try:
        return (_leer_html_fichas([url]) or {}).get(url) or ''
    except Exception:
        return ''


def resolver_requerimientos(
    repuestos: list,
    *,
    vehiculo: dict,
    metadata: dict,
    pedido: str = '',
    buscar: Callable[[str], list[dict]] | None = None,
    leer: Callable[[str], str] | None = None,
    t_inicio: float | None = None,
    permitir_busqueda: bool = True,
) -> dict[str, Any]:
    """Completa en cada línea su requerimiento con fuente. Devuelve conteo de llamadas."""
    from .precio_tienda_verificado import litros_requeridos_con_respaldo

    buscar = buscar or _buscar_por_defecto
    leer = leer or _leer_por_defecto
    conteo = {'busquedas': 0, 'lecturas': 0, 'omitido': ''}
    cache = dict(metadata.get('requerimientos_vehiculo') or {})
    veh_clave = '|'.join(_norm(vehiculo.get(k)) for k in ('marca', 'modelo', 'anio', 'motor', 'cilindraje'))

    # Los fluidos primero: la única búsqueda de la cotización se usa en los litros.
    orden = sorted(
        [r for r in (repuestos or []) if isinstance(r, dict)],
        key=lambda r: 0 if (_nombre_es_fluido(r) or _es_fluido(r)) else 1,
    )
    for rep in orden:
        if not isinstance(rep, dict):
            continue
        if rep.get('editado_por_taller') or rep.get('editado_manualmente'):
            continue
        fluido = _es_fluido(rep)
        if not fluido and not str(rep.get('nombre_producto') or '').strip() and not _viscosidad_en(rep):
            # Todavía no se sabe si se vende por volumen: se resuelve tras la búsqueda.
            continue
        if not fluido and _viscosidad_en(rep):
            fluido = True
        if str(rep.get('litros_requeridos_origen') or '') == 'taller':
            continue
        if fluido:
            litros, origen = litros_requeridos_con_respaldo(rep, pedido)
            if litros > 0 and origen in ('taller', 'pedido'):
                rep['litros_requeridos'] = litros
                rep['litros_requeridos_origen'] = origen
                rep.setdefault('requerimiento_vehiculo', {
                    'litros': litros, 'origen': origen, 'fuente': origen,
                    'fecha': ahora_iso(), 'vehiculo': veh_clave,
                })
                continue
        clave = ('fluido:' if fluido else 'repuesto:') + _norm(rep.get('nombre'))
        guardado = cache.get(clave)
        if isinstance(guardado, dict) and guardado.get('vehiculo') == veh_clave:
            _aplicar_requerimiento(rep, guardado, fluido)
            continue
        if not fluido:
            reutilizada = evidencia_desde_paginas(rep, vehiculo, metadata)
            if reutilizada:
                cache[clave] = reutilizada
                _aplicar_requerimiento(rep, reutilizada, fluido)
                continue
        if not permitir_busqueda:
            continue
        if t_inicio is not None and LIMITE_TAREA_S - (time.monotonic() - t_inicio) < MINIMO_RESTANTE_S:
            conteo['omitido'] = 'sin_tiempo'
            continue
        if int(metadata.get('requerimientos_busquedas') or 0) >= 1 and clave not in cache:
            # Una sola búsqueda por cotización: las demás líneas quedan por confirmar.
            conteo['omitido'] = 'limite_busquedas'
            _aplicar_requerimiento(rep, {'estado': 'sin_fuente', 'fuentes': [], 'vehiculo': veh_clave}, fluido)
            continue
        resultados = buscar(_consulta(rep, vehiculo, fluido)) or []
        conteo['busquedas'] += 1
        metadata['requerimientos_busquedas'] = int(metadata.get('requerimientos_busquedas') or 0) + 1
        fuentes = []
        for r in resultados:
            if conteo['lecturas'] >= MAX_PAGINAS_REQUERIMIENTO:
                break
            url = str((r or {}).get('url') or '')
            if not url:
                continue
            html = leer(url)
            conteo['lecturas'] += 1
            if not html:
                continue
            texto = _texto_plano(html)
            fragmentos = _fragmentos_html(html)
            paginas_leidas = [
                p for p in (metadata.get('requerimientos_paginas') or [])
                if isinstance(p, dict) and not (p.get('url') == url and p.get('vehiculo') == veh_clave)
            ]
            # Solo fragmentos que pueden traer una referencia, con tamaño acotado.
            utiles = [fr[:400] for fr in fragmentos if re.search(r'\d', fr)]
            paginas_leidas.append({
                'url': url, 'fecha': ahora_iso(), 'vehiculo': veh_clave,
                'nombra_vehiculo': bool(pagina_nombra_vehiculo(texto, vehiculo)),
                'fragmentos': utiles[:60],
            })
            metadata['requerimientos_paginas'] = paginas_leidas[-6:]
            if not pagina_nombra_vehiculo(texto + ' ' + str(r.get('title') or ''), vehiculo):
                continue
            dato = extraer_requerimiento_fluido(html) if fluido else extraer_referencia_repuesto(html)
            if fluido and not (dato['litros'] > 0 or dato['viscosidad']):
                continue
            if not fluido and not dato['referencias']:
                continue
            fuentes.append({'url': url, 'fecha': ahora_iso(), **dato})
        req = _consolidar(fuentes, fluido, veh_clave)
        cache[clave] = req
        _aplicar_requerimiento(rep, req, fluido)
    metadata['requerimientos_vehiculo'] = cache
    return conteo


def _consolidar(fuentes: list[dict], fluido: bool, veh_clave: str) -> dict:
    if not fuentes:
        return {'estado': 'sin_fuente', 'fuentes': [], 'vehiculo': veh_clave, 'fecha': ahora_iso()}
    if fluido:
        litros = sorted({round(f['litros'], 2) for f in fuentes if f.get('litros')})
        visc = sorted({f['viscosidad'] for f in fuentes if f.get('viscosidad')})
        conflicto = len(litros) > 1 or len(visc) > 1
        return {
            'estado': 'contradictorio' if conflicto else 'con_fuente',
            'litros': litros[0] if len(litros) == 1 else None,
            'litros_encontrados': litros,
            'viscosidad': visc[0] if len(visc) == 1 else '',
            'viscosidades_encontradas': visc,
            'normas': sorted({n for f in fuentes for n in f.get('normas') or []}),
            'fuentes': fuentes,
            'origen': 'fuente_web',
            'vehiculo': veh_clave,
            'fecha': ahora_iso(),
        }
    comunes = set(fuentes[0]['referencias'])
    for f in fuentes[1:]:
        comunes &= set(f['referencias'])
    return {
        'estado': 'con_fuente' if comunes or len(fuentes) == 1 else 'contradictorio',
        'referencias': sorted(comunes) if comunes else sorted({r for f in fuentes for r in f['referencias']}),
        'fuentes': fuentes,
        'origen': 'fuente_web',
        'vehiculo': veh_clave,
        'fecha': ahora_iso(),
    }


def _aplicar_requerimiento(rep: dict, req: dict, fluido: bool) -> None:
    rep['requerimiento_vehiculo'] = req
    estado = req.get('estado')
    if fluido:
        if estado == 'con_fuente' and _num(req.get('litros')) > 0:
            rep['litros_requeridos'] = _num(req.get('litros'))
            rep['litros_requeridos_origen'] = 'fuente_web'
        if req.get('viscosidad'):
            rep['especificacion_requerida'] = ' '.join(
                [req['viscosidad']] + list(req.get('normas') or [])
            ).strip()
    elif estado == 'con_fuente' and req.get('referencias'):
        rep['referencia_requerida'] = list(req['referencias'])



_STOP_PIEZA = {'de', 'del', 'la', 'el', 'los', 'las', 'para', 'y', 'con', 'un', 'una'}


def _n_ficha(t: Any) -> str:
    s = re.sub(r'(\d),(\d)', r'\1.\2', str(t or ''))
    return _norm(s)


def _clave_veh(vehiculo: dict) -> str:
    return '|'.join(_norm(vehiculo.get(k)) for k in ('marca', 'modelo', 'anio', 'motor', 'cilindraje'))


def _contiene(t: str, palabra: str) -> bool:
    return bool(palabra) and re.search(r'(?<![a-z0-9])' + re.escape(palabra) + r'(?![a-z0-9])', t) is not None


def cita_vehiculo(texto: str, vehiculo: dict) -> bool:
    """Un mismo fragmento nombra marca, modelo y un motor o año compatible."""
    t = _n_ficha(texto)
    marca = _n_ficha(vehiculo.get('marca'))
    modelo = _tokens_modelo(str(vehiculo.get('modelo') or ''))
    if not marca or not modelo:
        return False
    if not _contiene(t, marca) or not _contiene(t, modelo[0]):
        return False
    if re.search(r'\b(no compatible|no sirve|no aplica|no es compatible|incompatible|excepto|excluye|no apto)\b', t):
        return False

    motor = _n_ficha(str(vehiculo.get('motor') or '') + ' ' + str(vehiculo.get('cilindraje') or ''))
    cils = set(re.findall(r'(?<![\d.])(\d\.\d)(?!\d)', motor))
    cils_txt = set(re.findall(r'(?<![\d.])(\d\.\d)(?!\d)', t))
    motor_ok = bool(cils & cils_txt)
    if cils and cils_txt and not motor_ok:
        return False
    # Código de motor escrito con letras (p. ej. T-Jet), si la ficha lo nombra.
    if not motor_ok:
        palabras = [
            w for w in re.findall(r'[a-z]+', motor.replace('t jet', 'tjet'))
            if len(w) >= 3 and w not in ('motor', 'litro', 'litros', 'gasolina', 'bencina')
        ]
        compacto = t.replace('t jet', 'tjet').replace('t.jet', 'tjet')
        motor_ok = any(_contiene(compacto, w) for w in palabras)

    try:
        anio = int(str(vehiculo.get('anio') or '').strip()[:4])
    except (TypeError, ValueError):
        anio = 0
    anio_ok = False
    if anio:
        rangos = re.findall(r'\b((?:19|20)\d{2})\s*(?:-|–|—|/|a|al|hasta)\s*((?:19|20)\d{2})\b', re.sub(r'\s+', ' ', str(texto or '')).lower())
        anios = [int(x) for x in re.findall(r'\b(?:19|20)\d{2}\b', t)]
        if rangos:
            anio_ok = any(int(a) <= anio <= int(b) for a, b in rangos)
            # Además puede haber años sueltos fuera de los rangos.
            if not anio_ok:
                en_rango = {int(x) for par in rangos for x in par}
                anio_ok = anio in anios and anio not in en_rango
        elif anios:
            anio_ok = anio in anios
            if not anio_ok:
                desde = re.search(r'\b((?:19|20)\d{2})\s*(?:en adelante|\+|-\s*actual)', str(texto or '').lower())
                if desde:
                    anio_ok = anio >= int(desde.group(1))
        if (rangos or anios) and not anio_ok:
            return False
    return motor_ok or anio_ok


def _fragmentos_html(html: str) -> list[str]:
    t = re.sub(r'(?is)<(script|style|nav|header|footer|aside)[^>]*>.*?</\1>', '\n', html or '')
    t = re.sub(r'(?i)<br\s*/?>|</?(?:p|div|li|tr|td|th|h[1-6]|title|section|article|table|ul|ol)[^>]*>', '\n', t)
    import html as _html
    t = _html.unescape(re.sub(r'<[^>]+>', ' ', t))
    out: list[str] = []
    for linea in t.splitlines():
        for frag in re.split(r'(?<=[a-zA-Z0-9)])[.;](?:\s|$)|;', linea):
            frag = re.sub(r'\s+', ' ', frag).strip()
            if frag:
                out.append(frag)
    return out


def _productos_jsonld(html: str) -> list[dict]:
    from .busqueda_web_repuestos import _iter_jsonld

    out: list[dict] = []

    def visitar(n: Any) -> None:
        if isinstance(n, list):
            for x in n:
                visitar(x)
        elif isinstance(n, dict):
            tipo = n.get('@type') or ''
            tipos = tipo if isinstance(tipo, list) else [tipo]
            if any('Product' in str(x) for x in tipos):
                out.append(n)
            if '@graph' in n:
                visitar(n['@graph'])

    for d in _iter_jsonld(html or ''):
        visitar(d)
    return out


def _tokens_pieza(rep: dict) -> list[str]:
    return [w for w in _n_ficha(rep.get('nombre')).split() if w not in _STOP_PIEZA and len(w) > 1]


def _nombra_pieza(texto: str, rep: dict) -> bool:
    tokens = _tokens_pieza(rep)
    t = _n_ficha(texto)
    if not tokens:
        return False
    # Sinónimos habituales entre la línea y la ficha.
    return all(_contiene(t, w) or _contiene(t, w + 's') for w in tokens)


def evidencia_ficha_producto(rep: dict, html: str, vehiculo: dict) -> dict[str, Any] | None:
    """Evidencia de la ficha verificada ya leída. Una ficha genérica no basta."""
    if not html or not vehiculo:
        return None
    fragmentos: list[str] = []
    titulo_producto: list[str] = []
    for p in _productos_jsonld(html):
        nombre = str(p.get('name') or '')
        if nombre:
            titulo_producto.append(nombre)
            fragmentos.append(_texto_plano(nombre))
        desc = str(p.get('description') or '')
        if desc:
            fragmentos.extend(_fragmentos_html(desc))
    for m in re.finditer(r'(?is)<(title|h1)[^>]*>(.*?)</\1>', html):
        txt = _texto_plano(m.group(2)).strip()
        if txt:
            titulo_producto.append(txt)
            fragmentos.append(txt)
    fragmentos.extend(_fragmentos_html(html))

    identidad = ' '.join(titulo_producto)
    if identidad and not _nombra_pieza(identidad, rep):
        # La ficha debe ser de la misma pieza (un filtro de aire no es uno de aceite).
        tokens = _tokens_pieza(rep)
        if tokens and 'filtro' in tokens:
            return None

    for frag in fragmentos:
        if cita_vehiculo(frag, vehiculo):
            return {
                'estado': 'con_fuente',
                'origen': 'ficha_producto',
                'vehiculo': _clave_veh(vehiculo),
                'fecha': ahora_iso(),
                'fuentes': [{
                    'url': str(rep.get('url_producto') or ''),
                    'fecha': ahora_iso(),
                    'cita': frag[:300],
                }],
            }
    return None


def evidencia_desde_paginas(rep: dict, vehiculo: dict, metadata: dict) -> dict[str, Any] | None:
    """Referencia de la pieza en páginas de requerimientos ya leídas."""
    clave = _clave_veh(vehiculo)
    tokens = _tokens_pieza(rep)
    if not tokens:
        return None
    fuentes = []
    for pag in metadata.get('requerimientos_paginas') or []:
        if not isinstance(pag, dict) or pag.get('vehiculo') != clave or not pag.get('nombra_vehiculo'):
            continue
        refs: list[str] = []
        citas: list[str] = []
        for linea in pag.get('fragmentos') or []:
            if not _nombra_pieza(linea, rep):
                continue
            encontrados = list(extraer_referencia_repuesto(linea)['referencias'])
            if not encontrados:
                # Código sin etiqueta, justo después del nombre de la pieza.
                n = _n_ficha(linea)
                partes = [re.escape(w) for w in _norm(rep.get('nombre')).split()]
                patron = r'\b' + r'[\s.]+'.join(partes) + r'\b\s*(?:es|:|-|=)?\s*([A-Z0-9][A-Z0-9./-]{3,20})\b'
                import unicodedata
                plano = unicodedata.normalize('NFKD', str(linea))
                plano = ''.join(c for c in plano if not unicodedata.combining(c))
                m = re.search(patron, plano, re.I)
                if m:
                    code = m.group(1).upper().strip('.-/')
                    if any(ch.isdigit() for ch in code) and not re.fullmatch(r'(?:19|20)\d{2}|\d\.\d.*|\d+(?:L|LT|MM)', code):
                        encontrados.append(code)
            for r in encontrados:
                if r not in refs:
                    refs.append(r)
            if encontrados:
                citas.append(str(linea)[:300])
        if refs:
            fuentes.append({
                'url': pag.get('url'),
                'fecha': pag.get('fecha') or ahora_iso(),
                'referencias': refs[:5],
                'cita': citas[0] if citas else '',
            })
    if not fuentes:
        return None
    req = _consolidar(fuentes, False, clave)
    req['origen'] = 'pagina_requerimientos'
    return req
