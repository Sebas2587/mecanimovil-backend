"""Deduplicación general, plan previo interactivo, explicación y dictado del cotizador."""
from __future__ import annotations

import base64
import logging
import re
import unicodedata
from typing import Any

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

_PREFIJOS_EMPAQUE = (
    'juego de ',
    'set de ',
    'par de ',
    'unidad de ',
    'repuesto de ',
    'repuesto ',
    'cambio de ',
    'cambio ',
    'reemplazo de ',
    'reemplazo ',
)

_STOPWORDS_CLAVE = frozenset({
    'de', 'del', 'la', 'el', 'los', 'las', 'para', 'con', 'en', 'un', 'una', 'unos', 'unas', 'y', 'o',
})

_EJES_Y_LADOS = {
    'delantera': 'delantero',
    'delanteras': 'delantero',
    'delantero': 'delantero',
    'delanteros': 'delantero',
    'frontal': 'delantero',
    'frontales': 'delantero',
    'trasera': 'trasero',
    'traseras': 'trasero',
    'trasero': 'trasero',
    'traseros': 'trasero',
    'posterior': 'trasero',
    'posteriores': 'trasero',
    'izquierda': 'izquierdo',
    'izquierdo': 'izquierdo',
    'derecha': 'derecho',
    'derecho': 'derecho',
}

_MIME_AUDIO_PERMITIDOS = frozenset({
    'audio/webm',
    'audio/mp4',
    'audio/x-m4a',
    'audio/m4a',
    'audio/mpeg',
    'audio/mp3',
    'audio/ogg',
    'audio/wav',
    'audio/x-wav',
    'audio/aac',
})

MAX_AUDIO_BYTES = 5 * 1024 * 1024


def _norm_plano(texto: str) -> str:
    plano = unicodedata.normalize('NFD', str(texto or ''))
    plano = ''.join(ch for ch in plano if unicodedata.category(ch) != 'Mn')
    plano = re.sub(r'[^a-z0-9]+', ' ', plano.lower())
    return re.sub(r'\s+', ' ', plano).strip()


def _singular_token(tok: str) -> str:
    if tok in _EJES_Y_LADOS:
        return _EJES_Y_LADOS[tok]
    if len(tok) <= 3:
        return tok
    if tok.endswith('ces') and len(tok) > 4:
        return tok[:-3] + 'z'
    if tok.endswith('es') and len(tok) > 5 and tok[-3] in 'rlnzds':
        return tok[:-2]
    if tok.endswith('s') and not tok.endswith('ss') and len(tok) > 4:
        return tok[:-1]
    return tok


def _tokens_marca_repuesto(rep: dict[str, Any]) -> set[str]:
    marca = _norm_plano(str(rep.get('marca_repuesto') or ''))
    if not marca:
        return set()
    return {_singular_token(t) for t in marca.split() if t and t not in _STOPWORDS_CLAVE}


# Palabras de empaque/presentación: en mano de obra son opcionales ("cambio de kit de embrague" == "cambio de embrague");
# en repuestos "kit" se conserva como núcleo para no fusionar "kit de embrague" con "bomba de embrague" o "cilindro de embrague".
_TOKENS_EMPAQUE = frozenset({'kit', 'juego', 'set', 'pack'})
_EJES = frozenset({'delantero', 'trasero'})
_LADOS = frozenset({'izquierdo', 'derecho'})


def _es_especificacion(tok: str) -> bool:
    """Token con dígitos: viscosidad (5w30), medida, voltaje, etc."""
    return any(ch.isdigit() for ch in tok)


def _estructura_nominal(texto: str, *, marca_toks: set[str] | None = None, quitar_kit: bool = False) -> dict[str, Any]:
    """Analiza la estructura gramatical en español sin listas de piezas escritas a mano:
    [núcleo] (de [complemento_de])? [ejes]? [lados]? [specs]? [calificadores]?

    - "Pastillas de freno delanteras" -> nucleo="pastilla", de="freno", ejes={"delantero"}
    - "Pastillas delanteras"          -> nucleo="pastilla", de="",      ejes={"delantero"}
    - "Pastillas de freno delanteras Bosch" -> nucleo="pastilla", de="freno", ejes={"delantero"}
    - "Filtro de aceite" vs "Filtro de aire" -> nucleo="filtro", de="aceite" != de="aire"
    - "Kit de embrague" vs "Bomba de embrague" -> nucleo="kit" != nucleo="bomba"
    """
    nombre = _norm_plano(texto)
    for pref in _PREFIJOS_EMPAQUE:
        if nombre.startswith(pref):
            nombre = nombre[len(pref):].strip()
    raw_words = [w for w in nombre.split() if w]
    if not raw_words:
        return {'nucleo': '', 'de': '', 'ejes': frozenset(), 'lados': frozenset(), 'specs': frozenset(), 'tokens': frozenset()}

    # Extraer complemento inmediato después de "de" / "del" (antes de quitar stopwords)
    comp_de = ''
    for i, w in enumerate(raw_words):
        if w in ('de', 'del') and i + 1 < len(raw_words):
            cand = _singular_token(raw_words[i + 1])
            if cand not in _STOPWORDS_CLAVE and cand not in _EJES and cand not in _LADOS and not _es_especificacion(cand):
                comp_de = cand
                break

    m_toks = marca_toks or set()
    ordenados: list[str] = []
    for w in raw_words:
        if w in _STOPWORDS_CLAVE:
            continue
        t = _singular_token(w)
        if t in m_toks:
            continue
        if quitar_kit and t in _TOKENS_EMPAQUE:
            continue
        ordenados.append(t)

    ejes = frozenset(t for t in ordenados if t in _EJES)
    lados = frozenset(t for t in ordenados if t in _LADOS)
    specs = frozenset(t for t in ordenados if _es_especificacion(t))
    sustantivos = [t for t in ordenados if t not in _EJES and t not in _LADOS and not _es_especificacion(t)]
    nucleo = sustantivos[0] if sustantivos else ''
    if quitar_kit and comp_de and nucleo == comp_de:
        comp_de = ''
    # Si el núcleo es un empaque ("kit") y tiene complemento ("embrague"), la clave de repuesto incluye ambos
    return {
        'nucleo': nucleo,
        'de': comp_de,
        'ejes': ejes,
        'lados': lados,
        'specs': specs,
        'tokens': frozenset(ordenados),
    }


def clave_canonica_repuesto(rep: dict[str, Any]) -> str:
    """Clave estructural general para repuestos sin listas hardcodeadas de piezas.

    Preserva distinciones reales: pastilla != balata, kit != bomba != cilindro,
    filtro de aceite != filtro de aire, delantero != trasero, izquierdo != derecho.
    """
    est = _estructura_nominal(
        str(rep.get('nombre') or ''),
        marca_toks=_tokens_marca_repuesto(rep),
        quitar_kit=False,
    )
    if not est['nucleo']:
        return ''
    partes = [est['nucleo']]
    # Conservar el complemento "de X" cuando el núcleo es genérico/empaque o tiene complemento estructural
    # Nota: para permitir que "Pastillas de freno delanteras" == "Pastillas delanteras",
    # la clave exacta usa núcleo + ejes + lados + specs, y _compatibles verifica que comp_de no se contradiga
    # (ej. "Filtro de aceite" vs "Filtro de aire" tienen comp_de distintos -> NO se fusionan).
    if est['nucleo'] in _TOKENS_EMPAQUE and est['de']:
        partes.append(est['de'])
    partes.extend(sorted(est['ejes']))
    partes.extend(sorted(est['lados']))
    partes.extend(sorted(est['specs']))
    return ' '.join(partes)


def clave_canonica_mano_obra(linea: dict[str, Any]) -> str:
    est = _estructura_nominal(
        str(linea.get('nombre') or ''),
        quitar_kit=True,
    )
    if not est['nucleo']:
        return ''
    partes = [est['nucleo']]
    if est['de'] and est['de'] != est['nucleo']:
        # En "cambio de pastillas de freno delanteras" vs "cambio de pastillas delanteras",
        # el núcleo ya identifica la pieza; si es "cambio de bomba de embrague" vs "cambio de bomba de agua",
        # se distingue por comp_de en _compatibles_mano_obra.
        pass
    partes.extend(sorted(est['ejes']))
    partes.extend(sorted(est['lados']))
    partes.extend(sorted(est['specs']))
    return ' '.join(partes)


def _tokens_repuesto(rep: dict[str, Any]) -> frozenset[str]:
    est = _estructura_nominal(
        str(rep.get('nombre') or ''),
        marca_toks=_tokens_marca_repuesto(rep),
        quitar_kit=False,
    )
    return est['tokens']


def _partes_clave(tokens: frozenset[str]) -> dict[str, frozenset[str]]:
    return {
        'base': frozenset(
            t for t in tokens
            if t not in _TOKENS_EMPAQUE and t not in _EJES and t not in _LADOS and not _es_especificacion(t)
        ),
        'specs': frozenset(t for t in tokens if _es_especificacion(t)),
        'ejes': frozenset(t for t in tokens if t in _EJES),
        'lados': frozenset(t for t in tokens if t in _LADOS),
    }


def _son_repuestos_compatibles(rep_a: dict[str, Any], rep_b: dict[str, Any]) -> bool:
    """Dos repuestos representan la misma pieza si comparten núcleo gramatical y no
    contradicen su complemento "de X", eje, lado ni especificación numérica.
    """
    ea = _estructura_nominal(str(rep_a.get('nombre') or ''), marca_toks=_tokens_marca_repuesto(rep_a), quitar_kit=False)
    eb = _estructura_nominal(str(rep_b.get('nombre') or ''), marca_toks=_tokens_marca_repuesto(rep_b), quitar_kit=False)
    if not ea['nucleo'] or not eb['nucleo']:
        return False
    # Permitir "Kit de embrague" == "Embrague" (empaque vs objeto directo)
    nucleos_ok = (
        ea['nucleo'] == eb['nucleo']
        or (ea['nucleo'] in _TOKENS_EMPAQUE and ea['de'] and ea['de'] == eb['nucleo'])
        or (eb['nucleo'] in _TOKENS_EMPAQUE and eb['de'] and eb['de'] == ea['nucleo'])
    )
    if not nucleos_ok:
        return False
    # Si ambos especifican complemento "de X" y son distintos (ej. "filtro de aceite" vs "filtro de aire"), NO fusionar
    if ea['de'] and eb['de'] and ea['de'] != eb['de']:
        if not (ea['nucleo'] in _TOKENS_EMPAQUE or eb['nucleo'] in _TOKENS_EMPAQUE):
            return False
    for campo in ('specs', 'ejes', 'lados'):
        if ea[campo] and eb[campo] and ea[campo] != eb[campo]:
            return False
    return True


def _detalle(tokens: frozenset[str]) -> int:
    p = _partes_clave(tokens)
    return len(p['specs']) + len(p['ejes']) + len(p['lados'])


def _puntaje_calidad_repuesto(rep: dict[str, Any]) -> tuple[int, int, int, int, int]:
    precio = int(rep.get('precio_unitario_clp') or 0)
    tiene_precio = 1 if precio > 0 else 0
    tiene_url = 1 if str(rep.get('url_producto') or '').strip() else 0
    tiene_tienda = 1 if (
        str(rep.get('casa_repuesto_nombre') or '').strip()
        or str(rep.get('proveedor_nombre') or '').strip()
        or str(rep.get('tienda_ml') or '').strip()
    ) else 0
    es_pedido = 1 if str(rep.get('origen') or 'pedido') == 'pedido' else 0
    certeza_real = 1 if str(rep.get('certeza') or '') in ('exacta', 'taller', 'catalogo', 'referencia') else 0
    return (tiene_precio, tiene_url, tiene_tienda, certeza_real, es_pedido)


def _combinar_repuestos_duplicados(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Fusiona dos líneas que representan la misma pieza conservando la más completa."""
    primero, segundo = (a, b) if _puntaje_calidad_repuesto(a) >= _puntaje_calidad_repuesto(b) else (b, a)
    out = dict(primero)
    if str(segundo.get('origen') or '') == 'pedido':
        out['origen'] = 'pedido'
        out['estado_sugerencia'] = 'aceptada'
    for campo in (
        'url_producto', 'casa_repuesto_nombre', 'proveedor_nombre', 'tienda_ml',
        'marca_repuesto', 'especificacion', 'motivo_seleccion', 'comentario',
        'fuente_marketplace', 'imagen_url', 'codigo_parte',
    ):
        if not str(out.get(campo) or '').strip() and str(segundo.get(campo) or '').strip():
            out[campo] = segundo[campo]
    if not out.get('fuentes_detalle') and segundo.get('fuentes_detalle'):
        out['fuentes_detalle'] = segundo['fuentes_detalle']
    if not out.get('opciones') and segundo.get('opciones'):
        out['opciones'] = segundo['opciones']
    cant_a = max(1, int(primero.get('cantidad') or 1))
    cant_b = max(1, int(segundo.get('cantidad') or 1))
    out['cantidad'] = max(cant_a, cant_b)
    return out


def deduplicar_repuestos(repuestos: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Elimina repuestos duplicados de raíz y marca claramente los ítems sin precio.

    1) Fusiona claves canónicas idénticas.
    2) Fusiona una línea menos detallada con otra más detallada de la misma pieza
       (sin eje vs con eje, sin viscosidad vs con viscosidad, "embrague" vs
       "kit de embrague") solo si la línea detallada compatible es única. Si hay
       dos detalles distintos (delantero y trasero, 5W30 y 10W40), la genérica
       queda separada porque no se sabe a cuál corresponde.
    La cantidad resultante es el máximo de las fusionadas: nunca se pierden unidades.
    """
    if not repuestos:
        return []
    salida: list[dict[str, Any]] = []
    indice_por_clave: dict[str, int] = {}

    for raw in repuestos:
        if not isinstance(raw, dict):
            continue
        rep = dict(raw)
        nombre = str(rep.get('nombre') or '').strip()
        if not nombre:
            continue
        clave = clave_canonica_repuesto(rep)
        fusionado = False
        for pos, prev in enumerate(salida):
            if _son_repuestos_compatibles(prev, rep):
                # Solo fusionar directo si tienen los mismos ejes/lados/specs (la fusión por detalle resuelve genérico vs específico)
                ea = _estructura_nominal(str(prev.get('nombre') or ''), marca_toks=_tokens_marca_repuesto(prev), quitar_kit=False)
                eb = _estructura_nominal(str(rep.get('nombre') or ''), marca_toks=_tokens_marca_repuesto(rep), quitar_kit=False)
                if ea['ejes'] == eb['ejes'] and ea['lados'] == eb['lados'] and ea['specs'] == eb['specs']:
                    salida[pos] = _combinar_repuestos_duplicados(prev, rep)
                    fusionado = True
                    break
        if not fusionado:
            if clave:
                indice_por_clave[clave] = len(salida)
            salida.append(rep)

    salida = _fusionar_por_detalle(salida)

    for rep in salida:
        clave = clave_canonica_repuesto(rep)
        if clave:
            rep['identidad_clave'] = clave
        precio = int(rep.get('precio_unitario_clp') or 0)
        if precio <= 0:
            rep['precio_unitario_clp'] = 0
            rep['certeza'] = 'sin_precio'
            if not str(rep.get('motivo_sin_precio') or '').strip():
                rep['motivo_sin_precio'] = (
                    'No se encontró precio verificado en tienda; ingrésalo manualmente.'
                )
    return salida


def _fusionar_por_detalle(lineas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tokens = [_tokens_repuesto(r) for r in lineas]
    resultado = [dict(r) for r in lineas]
    eliminar: set[int] = set()

    grupos_compat: list[list[int]] = []
    for i in sorted(range(len(lineas)), key=lambda k: -_detalle(tokens[k])):
        calzan = [
            g for g in grupos_compat
            if all(_son_repuestos_compatibles(lineas[i], lineas[j]) for j in g)
        ]
        if len(calzan) == 1:
            calzan[0].append(i)
        else:
            grupos_compat.append([i])

    for g in grupos_compat:
        if len(g) < 2:
            continue
        destino = max(g, key=lambda j: (_detalle(tokens[j]), _puntaje_calidad_repuesto(resultado[j])))
        nombre_detallado = lineas[max(g, key=lambda j: _detalle(tokens[j]))].get('nombre')
        for i in g:
            if i == destino:
                continue
            resultado[destino] = _combinar_repuestos_duplicados(resultado[destino], resultado[i])
            eliminar.add(i)
        if nombre_detallado:
            resultado[destino]['nombre'] = nombre_detallado
    return [r for k, r in enumerate(resultado) if k not in eliminar]


def _son_faenas_compatibles(a: dict[str, Any], b: dict[str, Any]) -> bool:
    ea = _estructura_nominal(str(a.get('nombre') or ''), quitar_kit=True)
    eb = _estructura_nominal(str(b.get('nombre') or ''), quitar_kit=True)
    if not ea['nucleo'] or ea['nucleo'] != eb['nucleo']:
        return False
    if ea['de'] and eb['de'] and ea['de'] != eb['de']:
        return False
    for campo in ('specs', 'ejes', 'lados'):
        if ea[campo] and eb[campo] and ea[campo] != eb[campo]:
            return False
    return True


def deduplicar_mano_obra_lineas(lineas: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Elimina líneas de mano de obra duplicadas conservando la que tiene monto real."""
    if not lineas:
        return []
    salida: list[dict[str, Any]] = []
    for raw in lineas:
        if not isinstance(raw, dict):
            continue
        lin = dict(raw)
        nombre = str(lin.get('nombre') or '').strip()
        if not nombre:
            continue
        clave = clave_canonica_mano_obra(lin)
        if clave:
            lin['identidad_clave'] = clave
        monto = int(lin.get('monto_clp') or 0)
        pos_match = next(
            (idx for idx, prev in enumerate(salida) if _son_faenas_compatibles(prev, lin)),
            None,
        )
        if pos_match is not None:
            prev = salida[pos_match]
            prev_monto = int(prev.get('monto_clp') or 0)
            if monto > prev_monto:
                for extra_k in ('id', 'horas_estimadas', 'tarifa_hora_clp', 'origen_tarifa', 'explicacion_mano_obra', 'solape_aplicado'):
                    if not lin.get(extra_k) and prev.get(extra_k):
                        lin[extra_k] = prev[extra_k]
                salida[pos_match] = lin
            else:
                for extra_k in ('id', 'horas_estimadas', 'tarifa_hora_clp', 'origen_tarifa', 'explicacion_mano_obra', 'solape_aplicado'):
                    if not prev.get(extra_k) and lin.get(extra_k):
                        prev[extra_k] = lin[extra_k]
        else:
            salida.append(lin)
    return salida


def interpretar_pedido_previo(
    *,
    servicio_nombre: str = '',
    descripcion_problema: str = '',
    vehiculo: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Devuelve qué entendió el sistema antes de ejecutar la búsqueda de precios."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.comprension_pedido import (
        piezas_del_pedido,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
        piezas_para_busqueda,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.separar_pedido_taller import (
        interpretar_pedido_taller,
        texto_pedido_taller,
    )

    veh = vehiculo or {}
    texto = texto_pedido_taller(servicio_nombre, descripcion_problema) or (servicio_nombre or descripcion_problema).strip()
    auto_txt = ' '.join(
        str(x).strip()
        for x in (veh.get('marca'), veh.get('modelo'), veh.get('anio'), veh.get('cilindraje'))
        if x
    ).strip()

    interp = interpretar_pedido_taller(texto)
    piezas_tax = piezas_del_pedido(texto)
    plan_busq = piezas_para_busqueda(texto, auto_txt)

    repuestos_crudos: list[dict[str, Any]] = []
    dudas_iniciales: list[str] = []

    for item in piezas_tax:
        ident = str(item.get('identidad') or '')
        rol = str(item.get('rol') or '')
        nombre = str(item.get('nombre') or '').strip()
        if not nombre:
            continue
        if ident in ('sin_clasificar', 'otra') or rol in ('duda', 'sistema'):
            dudas_iniciales.append(f'Confirmar alcance de «{nombre}»')
            continue
        repuestos_crudos.append({'nombre': nombre, 'cantidad': 1, 'origen': 'pedido'})

    for nombre in interp.get('repuestos') or []:
        n = str(nombre or '').strip()
        if n:
            repuestos_crudos.append({'nombre': n, 'cantidad': 1, 'origen': 'pedido'})

    sugerencias_posibles: list[dict[str, str]] = []
    for p in plan_busq.get('piezas') or []:
        if not isinstance(p, dict):
            continue
        n = str(p.get('nombre') or '').strip()
        if not n:
            continue
        if p.get('origen') == 'sugerencia':
            sugerencias_posibles.append({
                'nombre': n,
                'motivo': str(p.get('motivo') or 'Complemento sugerido para revisar antes de enviar.'),
            })
        else:
            repuestos_crudos.append({'nombre': n, 'cantidad': 1, 'origen': 'pedido'})

    repuestos_dedup = deduplicar_repuestos(repuestos_crudos)
    repuestos_nombres = [r['nombre'] for r in repuestos_dedup]

    mano_obra_raw = [
        {'nombre': str(m).strip(), 'monto_clp': 0}
        for m in (interp.get('mano_obra') or [])
        if str(m).strip()
    ]
    if not mano_obra_raw and texto:
        mano_obra_raw.append({'nombre': texto[:120], 'monto_clp': 0})
    mano_obra_dedup = deduplicar_mano_obra_lineas(mano_obra_raw)
    mano_obra_nombres = [m['nombre'] for m in mano_obra_dedup]

    servicio_interpretado = (
        ' + '.join(mano_obra_nombres)
        if len(mano_obra_nombres) > 1
        else (
            mano_obra_nombres[0]
            if mano_obra_nombres
            else (servicio_nombre.strip() or texto[:120] or 'Servicio mecánico')
        )
    )

    return {
        'servicio_interpretado': servicio_interpretado,
        'mano_obra_prevista': mano_obra_nombres,
        'repuestos_a_buscar': repuestos_nombres,
        'sugerencias_posibles': sugerencias_posibles,
        'dudas_iniciales': list(dict.fromkeys(dudas_iniciales)),
        'vehiculo_resumen': auto_txt,
    }


def construir_explicacion_cotizacion(cotizacion) -> dict[str, Any]:
    """Explicación clara para el taller (nunca visible al cliente) sobre origen y cálculo."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
        linea_cuenta_en_total,
    )

    reps = [
        r for r in (getattr(cotizacion, 'repuestos', None) or [])
        if isinstance(r, dict) and linea_cuenta_en_total(r)
    ]
    meta = getattr(cotizacion, 'metadata', None) or {}
    if not isinstance(meta, dict):
        meta = {}

    con_tienda = 0
    catalogo_o_hist = 0
    manual_taller = 0
    sin_precio = 0
    tiendas_vistas: list[str] = []

    for rep in reps:
        precio = int(rep.get('precio_unitario_clp') or 0)
        fuente = str(rep.get('fuente_marketplace') or rep.get('fuente_repuesto') or '').strip().lower()
        certeza = str(rep.get('certeza') or '').strip().lower()
        from mecanimovilapp.apps.ordenes.services.transparencia_linea import tienda_de_ficha
        tienda = tienda_de_ficha(rep) or str(
            rep.get('casa_repuesto_nombre')
            or rep.get('proveedor_nombre')
            or rep.get('tienda_ml')
            or ''
        ).strip()
        if precio <= 0:
            sin_precio += 1
        elif certeza == 'taller' or fuente in ('manual', 'taller'):
            manual_taller += 1
        elif fuente in ('catalogo', 'historial'):
            catalogo_o_hist += 1
        else:
            con_tienda += 1
            if tienda and tienda not in tiendas_vistas:
                tiendas_vistas.append(tienda)

    partes_mo: list[str] = []
    mo_clp = int(getattr(cotizacion, 'mano_obra_clp', 0) or 0)
    duracion = getattr(cotizacion, 'duracion_minutos_estimada', None)
    recargo_dom = int(meta.get('recargo_domicilio_aplicado_clp') or 0)
    if meta.get('precio_desde_catalogo'):
        partes_mo.append('Calculada según la tarifa de referencia del taller para este vehículo.')
    elif meta.get('mano_obra_manual_clp'):
        partes_mo.append('Ajustada manualmente por el taller.')
    elif mo_clp > 0:
        if duracion:
            horas = round(duracion / 60.0, 1)
            partes_mo.append(f'Estimada según complejidad del servicio (~{horas:g} h de trabajo).')
        else:
            partes_mo.append('Estimada según la complejidad del servicio solicitado y el vehículo.')
    else:
        partes_mo.append('Sin monto de mano de obra asignado aún; puedes ingresarlo manualmente.')

    if getattr(cotizacion, 'modalidad', '') == 'domicilio' and recargo_dom > 0:
        rec_fmt = '$' + f'{recargo_dom:,}'.replace(',', '.')
        partes_mo.append(f'Incluye {rec_fmt} por atención a domicilio.')
    elif getattr(cotizacion, 'modalidad', '') == 'domicilio':
        partes_mo.append('Modalidad a domicilio seleccionada.')

    mano_obra_detalle = ' '.join(partes_mo)

    frases_resumen: list[str] = []
    serv = str(getattr(cotizacion, 'servicio_nombre', '') or 'el servicio solicitado').strip()
    if reps:
        if con_tienda > 0 and tiendas_vistas:
            tiendas_txt = ', '.join(tiendas_vistas[:2])
            if len(tiendas_vistas) == 1 and con_tienda > 1:
                frases_resumen.append(
                    f'Para «{serv}» se consolidaron {con_tienda} repuestos en {tiendas_txt} con enlace verificable.',
                )
            else:
                frases_resumen.append(
                    f'Para «{serv}» se tomaron precios de referencia en {tiendas_txt}.',
                )
        elif catalogo_o_hist > 0:
            frases_resumen.append(
                f'Para «{serv}» se usaron referencias previas del taller como contexto.',
            )
        elif manual_taller > 0:
            frases_resumen.append(
                f'Para «{serv}» los repuestos tienen montos confirmados por el taller.',
            )
        if sin_precio > 0:
            frases_resumen.append(
                (
                    f'1 repuesto no tuvo precio verificable en tienda y queda listo para ingresar a mano (nunca se inventan precios).'
                    if sin_precio == 1
                    else f'{sin_precio} repuestos no tuvieron precio verificable en tienda y quedan listos para ingresar a mano (nunca se inventan precios).'
                ),
            )
    else:
        frases_resumen.append(f'Cotización armada para «{serv}» solo con mano de obra.')

    if not frases_resumen:
        frases_resumen.append(f'Cotización generada para «{serv}» según el vehículo indicado.')

    return {
        'resumen': ' '.join(frases_resumen),
        'mano_obra_detalle': mano_obra_detalle,
        'origen_precios': {
            'con_tienda': con_tienda,
            'catalogo_o_historial': catalogo_o_hist,
            'manual_taller': manual_taller,
            'sin_precio': sin_precio,
        },
    }


def transcribir_audio_cotizacion(audio_bytes: bytes, mime_type: str = 'audio/webm') -> dict[str, Any]:
    """Transcribe un audio corto usando el modelo Gemini multimodal ya configurado."""
    if not audio_bytes:
        return {'disponible': False, 'texto': '', 'error': 'El audio está vacío.'}
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        return {'disponible': False, 'texto': '', 'error': 'El audio supera el máximo permitido (5 MB).'}

    mime_clean = (mime_type or 'audio/webm').split(';')[0].strip().lower()
    if mime_clean not in _MIME_AUDIO_PERMITIDOS:
        mime_clean = 'audio/webm'

    api_key = (getattr(settings, 'GEMINI_API_KEY', '') or '').strip()
    if not api_key:
        return {
            'disponible': False,
            'texto': '',
            'error': 'La transcripción de voz no está configurada en el servidor.',
        }

    model = (
        getattr(settings, 'AGENTE_IA_MULTIMODAL_MODEL', '') or 'gemini-2.5-flash'
    ).strip()
    url = (
        f'https://generativelanguage.googleapis.com/v1beta/models/{model}:'
        f'generateContent?key={api_key}'
    )
    timeout = int(getattr(settings, 'AGENTE_IA_MULTIMODAL_TIMEOUT', 30) or 30)
    b64 = base64.b64encode(audio_bytes).decode('ascii')

    payload = {
        'contents': [
            {
                'parts': [
                    {
                        'text': (
                            'Transcribe exactamente en español de Chile lo que dice el mecánico '
                            'sobre un servicio o repuesto automotriz. '
                            'Devuelve únicamente el texto transcrito, sin comillas ni comentarios.'
                        ),
                    },
                    {
                        'inline_data': {
                            'mime_type': mime_clean,
                            'data': b64,
                        },
                    },
                ],
            },
        ],
        'generationConfig': {
            'temperature': 0.0,
            'maxOutputTokens': 300,
        },
    }

    try:
        resp = requests.post(url, json=payload, timeout=min(timeout, 30))
        if resp.status_code != 200:
            logger.warning('transcribir_audio_cotizacion HTTP %s', resp.status_code)
            return {
                'disponible': False,
                'texto': '',
                'error': 'No se pudo transcribir el audio en este momento.',
            }
        body = resp.json()
        cands = body.get('candidates') or []
        parts = ((cands[0].get('content') or {}).get('parts') or []) if cands else []
        texto = ''.join(
            str(p.get('text') or '') for p in parts if isinstance(p, dict) and not p.get('thought')
        ).strip()
        if not texto:
            return {
                'disponible': False,
                'texto': '',
                'error': 'No se detectó voz clara en la grabación.',
            }
        return {'disponible': True, 'texto': texto, 'error': ''}
    except Exception as exc:
        logger.warning('transcribir_audio_cotizacion error: %s', exc)
        return {
            'disponible': False,
            'texto': '',
            'error': 'Error de conexión al transcribir el audio.',
        }
