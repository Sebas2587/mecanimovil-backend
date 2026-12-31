"""Asociación de repuestos a servicios para la aprobación parcial v7.

Prioridad:
1. Referencia explícita guardada en el repuesto (servicio de origen).
2. Repuestos enumerados dentro de la línea de servicio o en metadata de la cotización.
3. Grupo u oferta de catálogo compartidos.
4. Cotizaciones anteriores sin referencia: catálogo del taller y clasificación existente
   del cotizador, solo si hay un único servicio que corresponda.
Si no hay una asociación clara, el repuesto queda independiente.
"""
from __future__ import annotations

import re
import unicodedata

from mecanimovilapp.apps.ordenes.services.catalogo_pricing import (
    _GENERIC_TOKENS,
    _conflicto_subtipo_aceite,
    _familias_de,
    _tokens_servicio,
    texto_servicio_canonico,
)

_REFERENCIAS = (
    'servicio_linea_id', 'servicio_origen_id', 'mano_obra_id', 'mano_obra_linea_id',
    'linea_mano_obra_id', 'linea_servicio_id', 'servicio_origen', 'servicio_asociado_id',
    'servicio_asociado', 'servicio_id', 'servicio_nombre', 'servicio', 'faena_id',
)
_GRUPOS = ('grupo_id', 'grupo_servicio', 'grupo')
_GENERICOS_EXTRA = {
    'de', 'del', 'la', 'el', 'los', 'las', 'y', 'en', 'con', 'para', 'por', 'un', 'una',
    'mano', 'obra', 'reemplazo', 'instalacion', 'instalar', 'reemplazar', 'cambiar',
    'nuevo', 'nueva', 'nuevos', 'nuevas', 'juego', 'set', 'par', 'sintetico', 'sintetica',
    'semisintetico', 'mineral', 'original', 'alternativo', 'unidad', 'unidades', 'litro',
    'litros', 'pieza', 'piezas', 'filtro', 'filtros', 
}
_POSICIONES = (
    ({'delantero', 'delantera', 'delanteros', 'delanteras'}, {'trasero', 'trasera', 'traseros', 'traseras'}),
    ({'izquierdo', 'izquierda', 'izquierdos', 'izquierdas'}, {'derecho', 'derecha', 'derechos', 'derechas'}),
)
_POSICION_TOKENS = set().union(*(a | b for a, b in _POSICIONES))


def _txt(v) -> str:
    if v is None or isinstance(v, (dict, list, tuple, bool)):
        return ''
    return str(v).strip()


def _norm(v) -> str:
    t = unicodedata.normalize('NFKD', _txt(v).lower())
    return ' '.join(''.join(c for c in t if not unicodedata.combining(c)).split())


def _unico(valores):
    s = list(dict.fromkeys(v for v in valores if v))
    return s[0] if len(s) == 1 else None


def _singular(t: str) -> str:
    if len(t) > 4 and t.endswith('es') and t[-3] not in 'aeiou':
        return t[:-2]
    if len(t) > 3 and t.endswith('s'):
        return t[:-1]
    return t


def _tokens(texto) -> set[str]:
    ts = _tokens_servicio(texto_servicio_canonico(_txt(texto)))
    return {t for t in ts if not re.search(r'\d', t)}


def _nucleo(texto) -> set[str]:
    return {
        _singular(t) for t in _tokens(texto)
        if t not in _GENERIC_TOKENS and t not in _GENERICOS_EXTRA and t not in _POSICION_TOKENS
    }


def _posiciones_conflictivas(a: set[str], b: set[str]) -> bool:
    for x, y in _POSICIONES:
        if (a & x and not a & y and b & y and not b & x) or (a & y and not a & x and b & x and not b & y):
            return True
    return False


def asociar_repuestos(cotizacion, servicios: list[dict], repuestos: list[dict]) -> dict[str, str | None]:
    """Devuelve {id_repuesto: id_servicio | None}. Solo servicios visibles al cliente."""
    meta = cotizacion.metadata if isinstance(getattr(cotizacion, 'metadata', None), dict) else {}
    crudas = [l for l in (meta.get('servicios_lineas') or []) if isinstance(l, dict)] if isinstance(meta.get('servicios_lineas'), list) else []
    cruda_por_id = {}
    for i, l in enumerate(crudas):
        cruda_por_id[str(l.get('id') or f'mo-{i}')] = l
    serv = [(s['id'], {**cruda_por_id.get(s['id'], {}), **s}) for s in servicios]

    def buscar(ref, campo=''):
        ref_s = _txt(ref)
        if not ref_s:
            return None
        exactos = [sid for sid, s in serv if sid == ref_s]
        if len(exactos) == 1:
            return exactos[0]
        if campo in ('servicio_id', 'servicio_origen_id', 'servicio_asociado_id', 'servicio_asociado', 'servicio_origen', 'servicio'):
            m = _unico(sid for sid, s in serv if _txt(s.get('servicio_id')) == ref_s)
            if m:
                return m
        n = _norm(ref_s)
        return _unico(sid for sid, s in serv if n and n == _norm(s.get('nombre')))

    crudos_rep = getattr(cotizacion, 'repuestos', None) or []
    rep_crudo = {}
    for i, r in enumerate(crudos_rep):
        if isinstance(r, dict):
            rep_crudo.setdefault(str(r.get('id') or f'rep-{i}'), r)

    # Repuestos enumerados por el servicio o por metadata del cotizador.
    inversos: dict[str, list[str]] = {}

    def anotar(clave, sid):
        k = _txt(clave.get('id') if isinstance(clave, dict) else clave)
        if k and sid:
            inversos.setdefault('id:' + k, []).append(sid)
        elif isinstance(clave, dict) and sid and _txt(clave.get('nombre')):
            inversos.setdefault('n:' + _norm(clave.get('nombre')), []).append(sid)

    for sid, s in serv:
        for campo in ('repuestos_ids', 'repuestos_asociados', 'repuestos'):
            lista = s.get(campo)
            if isinstance(lista, list):
                for x in lista:
                    anotar(x, sid)
    for campo in ('repuestos_servicio', 'asociaciones_repuestos', 'repuestos_servicios'):
        mapa = meta.get(campo)
        if isinstance(mapa, dict):
            for rid, ref in mapa.items():
                sid = buscar(ref)
                if sid:
                    inversos.setdefault('id:' + str(rid), []).append(sid)
    mapa = meta.get('repuestos_por_servicio')
    if isinstance(mapa, dict):
        for ref, lista in mapa.items():
            sid = buscar(ref)
            if sid and isinstance(lista, list):
                for x in lista:
                    anotar(x, sid)

    # Catálogo del taller asociado a las líneas de servicio, solo si hace falta.
    catalogo = None

    def catalogo_servicios():
        nonlocal catalogo
        if catalogo is None:
            catalogo = []
            ids = {}
            for sid, s in serv:
                oid = _txt(s.get('oferta_servicio_id'))
                if oid.isdigit():
                    ids.setdefault(int(oid), []).append(sid)
            if ids:
                from mecanimovilapp.apps.servicios.models import OfertaServicio
                qs = OfertaServicio.objects.filter(pk__in=list(ids))
                taller_id = getattr(cotizacion, 'taller_id', None)
                if taller_id and any(f.name == 'taller' for f in OfertaServicio._meta.get_fields()):
                    qs = qs.filter(taller_id=taller_id)
                for oferta in qs:
                    for raw in oferta.repuestos_seleccionados or []:
                        if isinstance(raw, dict):
                            nombre = _norm(raw.get('nombre') or raw.get('repuesto'))
                            if nombre:
                                for sid in ids.get(oferta.pk, []):
                                    catalogo.append((nombre, sid))
        return catalogo

    resultado: dict[str, str | None] = {}
    for rp in repuestos:
        rid = str(rp['id'])
        r = rep_crudo.get(rid, rp)
        fuentes = [r]
        if isinstance(r.get('metadata'), dict):
            fuentes.append(r['metadata'])

        asociado = None
        explicito = False
        for fuente in fuentes:
            for campo in _REFERENCIAS:
                valor = fuente.get(campo)
                if isinstance(valor, dict):
                    valor = valor.get('id') or valor.get('nombre')
                if _txt(valor):
                    explicito = True
                    asociado = buscar(valor, campo)
                    break
            if explicito:
                break
        if not explicito:
            cand = inversos.get('id:' + rid) or inversos.get('n:' + _norm(r.get('nombre'))) or []
            if cand:
                explicito = True
                asociado = _unico(cand)
        if not explicito:
            for fuente in fuentes:
                for campo in _GRUPOS:
                    g = _norm(fuente.get(campo))
                    if not g:
                        continue
                    m = _unico(sid for sid, s in serv if any(_norm(s.get(c)) == g for c in _GRUPOS))
                    m = m or buscar(fuente.get(campo), 'servicio')
                    if m:
                        asociado = m
                        break
                if asociado:
                    break
        if not explicito and not asociado:
            # Metadata de clasificación guardada por el cotizador.
            faena = _txt(r.get('faena'))
            if faena:
                asociado = buscar(faena)
            identidad = _txt(r.get('identidad'))
            if not asociado and identidad and identidad not in ('sin_clasificar', 'otra'):
                asociado = _unico(sid for sid, s in serv if _txt(s.get('identidad')) == identidad)
            clave = _txt(r.get('identidad_clave'))
            if not asociado and clave:
                asociado = _unico(sid for sid, s in serv if _txt(s.get('identidad_clave')) == clave)

        if not explicito and not asociado:
            oid = _txt(r.get('oferta_servicio_id'))
            if oid:
                asociado = _unico(sid for sid, s in serv if _txt(s.get('oferta_servicio_id')) == oid)
        if not explicito and not asociado and serv:
            nombre = _norm(r.get('nombre'))
            cat = [sid for n, sid in catalogo_servicios() if nombre and n == nombre]
            if cat:
                asociado = _unico(cat)
            else:
                asociado = _inferir(r, serv)
        resultado[rid] = asociado
    return resultado


def sf_filtros_incompatible(tipo_p: set[str], st: set[str], tipo_s: set[str]) -> bool:
    # Un filtro de aire no pertenece a un cambio de aceite salvo que el servicio lo nombre.
    if 'aceite' in tipo_p:
        return False
    return not bool(tipo_p & tipo_s)


def _inferir(r: dict, serv: list[tuple[str, dict]]) -> str | None:
    """Compatibilidad con cotizaciones que el cotizador guardó sin referencias explícitas."""
    pn = _txt(r.get('nombre'))
    if not pn:
        return None
    pt = _tokens(pn)
    pc = _nucleo(pn)
    pf = _familias_de(pt)
    ident = _txt(r.get('identidad'))
    puntuaciones = []
    for sid, s in serv:
        sn = _txt(s.get('nombre'))
        st = _tokens(sn)
        if _posiciones_conflictivas(pt, st) or _conflicto_subtipo_aceite(pt, st):
            continue
        filtros = {'aire', 'polen', 'habitaculo', 'cabina', 'combustible', 'aceite'}
        if 'filtro' in pt:
            tipo_p = pt & filtros
            tipo_s = st & filtros
            if tipo_p and sf_filtros_incompatible(tipo_p, st, tipo_s):
                continue
        sf = _familias_de(st)
        if pf and sf and pf.isdisjoint(sf):
            continue
        comunes = pc & _nucleo(sn)
        puntos = len(comunes) * 2
        if pf & sf:
            puntos += 1
        if ident and ident not in ('sin_clasificar', 'otra') and ident == _txt(s.get('identidad')):
            puntos += 2
        if not puntos:
            continue
        # Un diagnóstico no instala el repuesto: si hay otro servicio que lo cambia, gana ese.
        if st & {'diagnostico', 'scanner', 'revision', 'revisar', 'inspeccion'} and not (st & {'cambio', 'reemplazo', 'instalacion'}):
            puntos -= 1
        if puntos > 0:
            # Desempata por posición cuando ambos la indican.
            posiciones = sum(1 for x, y in _POSICIONES if (pt & x and st & x) or (pt & y and st & y))
            puntuaciones.append((puntos * 10 + posiciones, sid))
    if not puntuaciones:
        return None
    mejor = max(p for p, _ in puntuaciones)
    return _unico(sid for p, sid in puntuaciones if p == mejor)
