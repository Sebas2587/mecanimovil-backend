"""Herramientas reales de consulta de patente (GetAPI/BD) y cotizador con repuestos para el Agente del taller."""
from __future__ import annotations

import logging
import re
import time
from typing import Any

from django.db.models import Q

logger = logging.getLogger(__name__)

_SEGUNDOS_BUSQUEDA = 18
_IVA_CHILE = 0.19

# Reglas de familia de repuestos: pastillas != balatas; kit de embrague != bomba/cilindro salvo pedido explícito.
_FAMILIAS_REPUESTOS: list[tuple[re.Pattern[str], list[str], int]] = [
    (re.compile(r'kit\s+de\s+embrague|embrague|clutch'), ['kit de embrague'], 120000),
    (re.compile(r'bomba\s+de\s+embrague'), ['bomba de embrague'], 55000),
    (re.compile(r'cilindro\s+(?:esclavo|maestro)?\s*de\s+embrague'), ['cilindro de embrague'], 55000),
    (re.compile(r'pastillas?\s+de\s+freno|cambio\s+de\s+pastillas?'), ['juego de pastillas de freno'], 35000),
    (re.compile(r'balatas?\s+de\s+freno|cambio\s+de\s+balatas?'), ['juego de balatas de freno'], 40000),
    (re.compile(r'discos?\s+de\s+freno'), ['discos de freno'], 45000),
    (re.compile(r'liquido\s+de\s+freno'), ['líquido de frenos DOT4'], 25000),
    (re.compile(r'kit\s+de\s+distribucion|correa\s+de\s+distribucion'), ['kit de distribución'], 110000),
    (re.compile(r'aceite\s+(?:de\s+)?motor|cambio\s+de\s+aceite'), ['aceite de motor', 'filtro de aceite'], 35000),
    (re.compile(r'mantencion|mantenimiento'), ['aceite de motor', 'filtro de aceite', 'filtro de aire'], 55000),
    (re.compile(r'bateria'), ['batería automotriz'], 20000),
    (re.compile(r'amortiguador'), ['par de amortiguadores'], 55000),
    (re.compile(r'bujia'), ['juego de bujías'], 30000),
    (re.compile(r'alternador'), ['alternador'], 65000),
    (re.compile(r'motor\s+de\s+partida|arranque'), ['motor de partida'], 55000),
    (re.compile(r'bomba\s+de\s+agua'), ['bomba de agua'], 65000),
    (re.compile(r'radiador'), ['radiador'], 60000),
    (re.compile(r'termostato'), ['termostato'], 35000),
    (re.compile(r'bandeja|rotula|terminal\s+de\s+direccion|bieleta'), ['kit tren delantero'], 50000),
]


def _entero(v: Any) -> int:
    try:
        return int(round(float(v or 0)))
    except (TypeError, ValueError):
        return 0


def _plano(texto: str) -> str:
    import unicodedata
    base = unicodedata.normalize('NFD', (texto or '').lower())
    return ''.join(c for c in base if unicodedata.category(c) != 'Mn').strip()


def consultar_patente_vehiculo(taller, user, patente: str) -> dict[str, Any]:
    """
    Consulta una patente chilena en orden de prioridad:
    1. Vehículo registrado en MecaniMovil (Vehiculo).
    2. API externa de patentes chilenas (GetAPI.cl via enriquecer_contexto_patente).
    3. Cotizaciones/citas previas del propio taller como respaldo local.
    """
    from mecanimovilapp.apps.agente_ia.services.contexto_patente import (
        enriquecer_contexto_patente,
        normalizar_patente,
    )
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal

    patente_norm = normalizar_patente(patente)
    if not patente_norm or len(patente_norm) < 5:
        return {
            'encontrado': False,
            'patente': patente_norm,
            'fuente': 'ninguna',
            'vehiculo': {},
            'error': 'Patente inválida o demasiado corta.',
        }

    ctx = enriquecer_contexto_patente(
        patente=patente_norm,
        taller_id=taller.id,
        proveedor_user=user,
    )
    veh = dict(ctx.get('vehiculo') or {})
    fuente = str(ctx.get('vehiculo_fuente') or 'ninguna')

    # Respaldo 3: historial local del taller (cotizaciones / citas previas con esa patente)
    if fuente == 'ninguna' or not (veh.get('marca') or veh.get('modelo')):
        cot = (
            CotizacionCanal.objects.filter(taller=taller, vehiculo_patente__iexact=patente_norm)
            .exclude(vehiculo_marca='')
            .order_by('-id')
            .first()
        )
        if cot:
            fuente = 'historial_taller'
            veh = {
                'patente': patente_norm,
                'marca': cot.vehiculo_marca or '',
                'modelo': cot.vehiculo_modelo or '',
                'anio': str(cot.vehiculo_anio or ''),
                'cilindraje': cot.vehiculo_cilindraje or '',
                'tipo_motor': cot.tipo_motor or '',
                'vin': cot.vehiculo_vin or '',
            }
        else:
            cita = (
                CitaAgendaPersonal.objects.filter(taller=taller, vehiculo_patente__iexact=patente_norm)
                .exclude(vehiculo_marca='')
                .order_by('-id')
                .first()
            )
            if cita:
                fuente = 'historial_taller'
                veh = {
                    'patente': patente_norm,
                    'marca': cita.vehiculo_marca or '',
                    'modelo': cita.vehiculo_modelo or '',
                    'anio': str(cita.vehiculo_anio or ''),
                    'cilindraje': '',
                    'tipo_motor': '',
                    'vin': '',
                }

    encontrado = bool(veh.get('marca') or veh.get('modelo'))
    error = None
    if not encontrado:
        err_raw = str(ctx.get('error') or 'sin_datos')
        motivos = {
            'cuota_agotada': 'Se agotó la cuota mensual de consultas de patente.',
            'servicio_externo': 'El servicio externo de patentes (GetAPI) no respondió en este momento.',
            'sin_datos': f'La patente {patente_norm} no devolvió marca ni modelo en MecaniMovil ni en GetAPI.',
        }
        error = motivos.get(err_raw, f'No fue posible obtener datos de la patente {patente_norm} ({err_raw}).')

    return {
        'encontrado': encontrado,
        'patente': patente_norm,
        'fuente': fuente if encontrado else 'ninguna',
        'vehiculo': veh,
        'vehiculo_id': ctx.get('vehiculo_id'),
        'ofertas_compatibles': list(ctx.get('ofertas') or [])[:8],
        'historial': list(ctx.get('historial') or [])[:5],
        'salud': str(ctx.get('salud') or ''),
        'error': error,
    }


def _inferir_repuestos_y_mo_base(servicio_nombre: str, repuestos_solicitados: list[str] | None = None) -> tuple[list[str], int]:
    """Devuelve (lista de repuestos concretos, mano_obra_referencia_clp) respetando familias distintas."""
    explicitos = [str(r).strip() for r in (repuestos_solicitados or []) if str(r).strip()]
    p = _plano(servicio_nombre)
    mo_ref = 45000
    inferidos: list[str] = []
    for patron, piezas, mo in _FAMILIAS_REPUESTOS:
        if patron.search(p):
            mo_ref = max(mo_ref, mo)
            for pieza in piezas:
                if pieza not in inferidos:
                    inferidos.append(pieza)
    if explicitos:
        return explicitos[:6], mo_ref
    if inferidos:
        return inferidos[:6], mo_ref
    limpio = re.sub(r'^(cambio|reparacion|instalacion|reemplazo)\s+(?:de\s+)?', '', p).strip()
    return ([limpio] if limpio else ['repuesto principal']), mo_ref


def _margen_repuestos_taller(taller) -> float:
    """Obtiene el margen de repuestos del taller (ej. 0.20 = 20%) para aplicarlo UNA sola vez."""
    for attr in ('margen_repuestos_porcentaje', 'porcentaje_margen_repuestos', 'margen_repuestos'):
        val = getattr(taller, attr, None)
        if val not in (None, ''):
            try:
                num = float(val)
                if 0 <= num <= 100:
                    return num / 100.0
            except (TypeError, ValueError):
                pass
    try:
        from mecanimovilapp.apps.agente_ia.models import ConfiguracionAgenteIA

        cfg = ConfiguracionAgenteIA.objects.filter(taller=taller).first()
        for attr in ('margen_repuestos_porcentaje', 'porcentaje_margen_repuestos'):
            val = getattr(cfg, attr, None) if cfg else None
            if val not in (None, ''):
                num = float(val)
                if 0 <= num <= 100:
                    return num / 100.0
    except Exception:
        pass
    return 0.20


def _buscar_mano_obra_taller(taller, servicio_nombre: str, marca: str, modelo: str) -> tuple[int, str, int]:
    """
    Busca mano de obra (neta) y eventual costo de repuestos de catálogo en OfertaServicio del taller.
    Devuelve (mano_obra_clp, fuente, costo_repuestos_catalogo_clp).
    """
    from mecanimovilapp.apps.servicios.models import OfertaServicio

    p_serv = _plano(servicio_nombre)
    tokens = [t for t in re.findall(r'[a-z0-9]+', p_serv) if len(t) >= 3 and t not in ('cambio', 'para', 'con', 'sin', 'del', 'los', 'las')]
    qs = OfertaServicio.objects.filter(taller=taller).select_related(
        'servicio', 'marca_vehiculo_seleccionada', 'modelo_vehiculo_seleccionado',
    )
    if marca:
        qs = qs.filter(
            Q(marca_vehiculo_seleccionada__nombre__iexact=marca)
            | Q(marca_vehiculo_seleccionada__isnull=True)
        )
    if modelo:
        qs = qs.filter(
            Q(modelo_vehiculo_seleccionado__nombre__iexact=modelo)
            | Q(modelo_vehiculo_seleccionado__isnull=True)
        )

    mejor = None
    mejor_score = 0
    for oferta in qs[:80]:
        nom = _plano(getattr(oferta.servicio, 'nombre', '') or '')
        if not nom:
            continue
        score = 0
        if p_serv and (p_serv in nom or nom in p_serv):
            score += 5
        for tok in tokens:
            if tok in nom:
                score += 2
        if marca and getattr(oferta.marca_vehiculo_seleccionada, 'nombre', '').lower() == marca.lower():
            score += 2
        if modelo and getattr(oferta.modelo_vehiculo_seleccionado, 'nombre', '').lower() == modelo.lower():
            score += 2
        if score > mejor_score:
            mejor_score = score
            mejor = oferta

    if mejor is not None and mejor_score >= 2:
        mo = _entero(mejor.costo_mano_de_obra_sin_iva or mejor.precio_sin_repuestos or 0)
        rep_cat = _entero(mejor.costo_repuestos_sin_iva or 0)
        if mo > 0:
            return mo, f'catalogo_taller:{mejor.servicio.nombre}', rep_cat
    return 0, '', 0


def cotizar_servicio_con_repuestos(
    taller,
    user,
    *,
    servicio_nombre: str,
    marca: str = '',
    modelo: str = '',
    anio: Any = None,
    patente: str = '',
    cilindraje: str = '',
    tipo_motor: str = '',
    con_repuestos: bool = True,
    repuestos_solicitados: list[str] | None = None,
    cliente_nombre: str = '',
    cliente_telefono: str = '',
    ya_busco_web: bool = False,
) -> tuple[dict[str, Any], bool]:
    """
    Motor cotizador real para el Agente de Cotizaciones del dueño.
    1. Si viene patente y faltan marca/modelo, consulta automáticamente la patente primero.
    2. Obtiene mano de obra del catálogo (OfertaServicio), cotizaciones previas o referencia base (nunca $0).
    3. Si con_repuestos=True, busca precios reales en cotizaciones previas del taller y tiendas chilenas
       (busqueda_web_repuestos), aplica el margen del taller UNA sola vez y garantiza precios > 0.
    4. Calcula subtotal neto, IVA 19% y total CLP.
    """
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_tareas import _precios_de_mercado
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion import busqueda_web_repuestos as web

    servicio = (servicio_nombre or '').strip()
    if not servicio:
        return {'error': 'Indica el nombre del servicio a cotizar.'}, ya_busco_web

    marca = (marca or '').strip()
    modelo = (modelo or '').strip()
    anio_str = str(anio or '').strip()
    patente_str = (patente or '').strip().upper()
    vehiculo_info = {
        'patente': patente_str,
        'marca': marca,
        'modelo': modelo,
        'anio': anio_str,
        'cilindraje': (cilindraje or '').strip(),
        'tipo_motor': (tipo_motor or '').strip(),
    }

    # Auto-resolución de patente si falta marca o modelo
    if patente_str and (not marca or not modelo):
        res_pat = consultar_patente_vehiculo(taller, user, patente_str)
        if res_pat.get('encontrado'):
            v = res_pat.get('vehiculo') or {}
            marca = marca or str(v.get('marca') or '')
            modelo = modelo or str(v.get('modelo') or '')
            anio_str = anio_str or str(v.get('anio') or '')
            vehiculo_info.update({
                'marca': marca,
                'modelo': modelo,
                'anio': anio_str,
                'cilindraje': vehiculo_info['cilindraje'] or str(v.get('cilindraje') or ''),
                'tipo_motor': vehiculo_info['tipo_motor'] or str(v.get('tipo_motor') or ''),
                'vin': str(v.get('vin') or ''),
            })

    if not marca and not modelo:
        return {
            'error': 'Faltan marca y modelo del vehículo (y no se pudieron resolver desde la patente).',
            'vehiculo': vehiculo_info,
        }, ya_busco_web

    nombres_repuestos, mo_referencia = _inferir_repuestos_y_mo_base(servicio, repuestos_solicitados)
    advertencias: list[str] = []

    # 1) Mano de obra: catálogo -> historial del taller -> referencia base
    mo_clp, fuente_mo, rep_cat_clp = _buscar_mano_obra_taller(taller, servicio, marca, modelo)
    mo_hist, rep_hist = _precios_de_mercado(taller, servicio, [n.lower() for n in nombres_repuestos])
    if mo_clp <= 0 and _entero(mo_hist) > 0:
        mo_clp = _entero(mo_hist)
        fuente_mo = 'cotizaciones_previas_taller'
    if mo_clp <= 0:
        mo_clp = mo_referencia
        fuente_mo = 'referencia_estimada'
        advertencias.append('Mano de obra calculada con valor referencial del rubro (puedes ajustarla antes de enviar).')

    # 2) Repuestos con margen aplicado UNA sola vez
    margen_pct = _margen_repuestos_taller(taller)
    repuestos_items: list[dict[str, Any]] = []
    busco_web_ahora = ya_busco_web

    if con_repuestos:
        hits_web: dict[str, Any] = {}
        if not ya_busco_web and (web.tavily_habilitada() or web.busqueda_web_habilitada()):
            limite = time.monotonic() + _SEGUNDOS_BUSQUEDA
            try:
                hits_web = web.buscar_repuestos_web(
                    nombres_repuestos,
                    vehiculo={'marca': marca, 'modelo': modelo, 'anio': anio_str},
                    servicio_nombre=servicio,
                    deberia_cancelar=lambda: time.monotonic() > limite,
                ) or {}
                busco_web_ahora = True
            except Exception as exc:
                logger.warning('cotizar_servicio_con_repuestos web search failed: %s', exc)
                busco_web_ahora = True

        # Indexar resultados web por nombre normalizado
        web_por_clave: dict[str, dict[str, Any]] = {}
        for clave, hit in hits_web.items():
            if isinstance(hit, dict) and _entero(hit.get('precio_clp')) > 0:
                web_por_clave[_plano(str(hit.get('nombre_buscado') or clave))] = hit
                web_por_clave[_plano(str(clave))] = hit

        # Indexar historial de repuestos del taller
        hist_por_clave: dict[str, dict[str, Any]] = {}
        if isinstance(rep_hist, dict):
            for k, v in rep_hist.items():
                if isinstance(v, dict) and _entero(v.get('precio_clp') or v.get('precio')) > 0:
                    hist_por_clave[_plano(str(k))] = v
                elif _entero(v) > 0:
                    hist_por_clave[_plano(str(k))] = {'precio_clp': _entero(v)}
        elif isinstance(rep_hist, list):
            for item in rep_hist:
                if isinstance(item, dict) and _entero(item.get('precio_clp') or item.get('precio')) > 0:
                    hist_por_clave[_plano(str(item.get('nombre') or item.get('repuesto') or ''))] = item

        for nombre_rep in nombres_repuestos:
            clave = _plano(nombre_rep)
            hit = web_por_clave.get(clave)
            if hit is None:
                # Búsqueda parcial en resultados web
                for k_web, v_web in web_por_clave.items():
                    if clave in k_web or k_web in clave:
                        hit = v_web
                        break

            if hit is not None:
                precio_base = _entero(hit.get('precio_clp'))
                # Aplicar margen UNA sola vez sobre el costo tienda
                precio_con_margen = _entero(precio_base * (1.0 + margen_pct))
                repuestos_items.append({
                    'nombre': str(hit.get('nombre') or hit.get('nombre_buscado') or nombre_rep).strip(),
                    'cantidad': 1,
                    'precio_costo_clp': precio_base,
                    'precio_unitario_clp': precio_con_margen,
                    'tienda': str(hit.get('tienda') or 'Tienda online').strip(),
                    'url': str(hit.get('url') or '').strip(),
                    'fuente': 'tienda_web',
                })
                continue

            hist_hit = hist_por_clave.get(clave)
            if hist_hit is not None:
                # Historial del taller ya suele incluir precio cotizado; no duplicar margen
                precio_hist = _entero(hist_hit.get('precio_clp') or hist_hit.get('precio'))
                repuestos_items.append({
                    'nombre': nombre_rep,
                    'cantidad': 1,
                    'precio_costo_clp': precio_hist,
                    'precio_unitario_clp': precio_hist,
                    'tienda': str(hist_hit.get('tienda') or 'Historial del taller').strip(),
                    'url': str(hist_hit.get('url') or '').strip(),
                    'fuente': 'historial_taller',
                })
                continue

            if rep_cat_clp > 0 and len(nombres_repuestos) == 1:
                repuestos_items.append({
                    'nombre': nombre_rep,
                    'cantidad': 1,
                    'precio_costo_clp': rep_cat_clp,
                    'precio_unitario_clp': rep_cat_clp,
                    'tienda': 'Catálogo del taller',
                    'url': '',
                    'fuente': 'catalogo_taller',
                })
                continue

            # Respaldo referencial (nunca $0 ni en blanco) con advertencia explícita
            ref_rep = 145000 if 'embrague' in clave or 'distribucion' in clave else 45000
            precio_con_margen = _entero(ref_rep * (1.0 + margen_pct))
            repuestos_items.append({
                'nombre': nombre_rep,
                'cantidad': 1,
                'precio_costo_clp': ref_rep,
                'precio_unitario_clp': precio_con_margen,
                'tienda': 'Referencia mercado Chile (por confirmar proveedor)',
                'url': '',
                'fuente': 'referencia_estimada',
            })
            advertencias.append(f'Precio de «{nombre_rep}» es referencial; confirma valor exacto con tu proveedor.')

    costo_repuestos_clp = sum(_entero(r['precio_unitario_clp']) * max(1, _entero(r.get('cantidad') or 1)) for r in repuestos_items)
    subtotal_neto_clp = mo_clp + costo_repuestos_clp
    iva_clp = _entero(subtotal_neto_clp * _IVA_CHILE)
    total_clp = subtotal_neto_clp + iva_clp

    return {
        'ok': True,
        'cliente_nombre': (cliente_nombre or '').strip(),
        'cliente_telefono': (cliente_telefono or '').strip(),
        'vehiculo': vehiculo_info,
        'servicio_nombre': servicio,
        'con_repuestos': bool(con_repuestos),
        'mano_obra_clp': mo_clp,
        'fuente_mano_obra': fuente_mo,
        'repuestos': repuestos_items,
        'costo_repuestos_clp': costo_repuestos_clp,
        'margen_aplicado_pct': int(round(margen_pct * 100)),
        'subtotal_neto_clp': subtotal_neto_clp,
        'iva_clp': iva_clp,
        'total_clp': total_clp,
        'advertencias': advertencias,
    }, busco_web_ahora
