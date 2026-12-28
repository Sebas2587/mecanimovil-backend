"""Motor proactivo del Agente del taller: alertas fundamentadas y compatibilidad de repuestos.

Analiza el día a día real del taller en BD (CotizacionCanal, SolicitudServicio,
CitaAgendaPersonal, OfertaServicio) — nunca inventa datos — y genera alertas
accionables con evidencia concreta y conocimiento técnico de plataformas automotrices
compartidas en Chile.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any

from django.utils import timezone

logger = logging.getLogger(__name__)

DIAS_VENTANA_DEMANDA = 90
HORAS_SEGUIMIENTO_COTIZACION = 48
DIAS_DESCARTE_ALERTA = 14
MAX_ALERTAS = 12


def _norm(texto: str) -> str:
    base = unicodedata.normalize('NFD', (texto or '').lower())
    limpio = ''.join(c for c in base if unicodedata.category(c) != 'Mn')
    limpio = re.sub(r'[^a-z0-9]+', ' ', limpio).strip()
    return limpio


def _slug(texto: str) -> str:
    return _norm(texto).replace(' ', '_')[:48] or 'item'


def _clp(valor: Any) -> str:
    try:
        n = int(round(float(valor or 0)))
    except (TypeError, ValueError):
        n = 0
    return f'${n:,}'.replace(',', '.')


# Conocimiento técnico verificado de plataformas y repuestos compartidos en el parque automotriz de Chile.
PLATAFORMAS_COMPATIBLES: list[dict[str, Any]] = [
    {
        'id': 'hyundai_kia_subcompacto',
        'grupo': 'Hyundai / Kia',
        'nombre': 'Plataforma PB / GB (subcompactos 1.4-1.6 Gamma/Kappa)',
        'modelos': [
            ('Hyundai', 'Accent'),
            ('Kia', 'Rio'),
            ('Hyundai', 'i20'),
            ('Hyundai', 'HB20'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros de aceite/aire/polen y bujías)',
            'Frenos (pastillas y discos delanteros)',
            'Kit de embrague y tren delantero',
        ],
        'nota_tecnica': (
            'Hyundai Accent y Kia Rio (y líneas i20/HB20 equivalentes) comparten arquitectura PB/GB '
            'y motorizaciones 1.4/1.6 Gamma-Kappa en Chile: mismos filtros, pastillas y kit de embrague.'
        ),
    },
    {
        'id': 'hyundai_kia_compacto',
        'grupo': 'Hyundai / Kia',
        'nombre': 'Plataforma MD / AD / CN7 (compactos)',
        'modelos': [
            ('Hyundai', 'Elantra'),
            ('Kia', 'Cerato'),
            ('Kia', 'Forte'),
            ('Hyundai', 'i30'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros y bujías)',
            'Frenos (pastillas y discos)',
            'Embrague y suspensión delantera',
        ],
        'nota_tecnica': (
            'Hyundai Elantra, Kia Cerato/Forte e i30 comparten plataforma y tren motriz 1.6/2.0: '
            'los consumibles de mantención y frenos son equivalentes.'
        ),
    },
    {
        'id': 'hyundai_kia_suv',
        'grupo': 'Hyundai / Kia',
        'nombre': 'Plataforma TL / QL / NX4 (SUV compactos)',
        'modelos': [
            ('Hyundai', 'Tucson'),
            ('Kia', 'Sportage'),
            ('Hyundai', 'Creta'),
            ('Kia', 'Seltos'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros y aceites)',
            'Frenos (pastillas y discos)',
            'Suspensión y correa de accesorios',
        ],
        'nota_tecnica': (
            'Tucson/Sportage (y Creta/Seltos en segmento B-SUV) comparten arquitectura y repuestos '
            'de mantención, frenos y suspensión del grupo Hyundai-Kia.'
        ),
    },
    {
        'id': 'hyundai_kia_citycar',
        'grupo': 'Hyundai / Kia',
        'nombre': 'Plataforma BA / JA (citycars 1.0-1.2 Kappa)',
        'modelos': [
            ('Hyundai', 'Grand i10'),
            ('Hyundai', 'i10'),
            ('Kia', 'Morning'),
            ('Kia', 'Picanto'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros y bujías 1.0/1.2)',
            'Frenos (pastillas y balatas)',
            'Kit de embrague Kappa',
        ],
        'nota_tecnica': (
            'Hyundai Grand i10 y Kia Morning/Picanto comparten motor 1.0/1.2 Kappa, filtros, '
            'frenos y kit de embrague de altísima rotación en Chile.'
        ),
    },
    {
        'id': 'vag_pq25_mqba0',
        'grupo': 'Grupo Volkswagen (VAG)',
        'nombre': 'Plataforma PQ24 / PQ25 / MQB-A0 (EA111 / EA211)',
        'modelos': [
            ('Volkswagen', 'Gol'),
            ('Volkswagen', 'Voyage'),
            ('Volkswagen', 'Polo'),
            ('Volkswagen', 'Virtus'),
            ('Volkswagen', 'T-Cross'),
            ('Volkswagen', 'Nivus'),
            ('Seat', 'Ibiza'),
            ('Seat', 'Arona'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros y bujías EA211/EA111)',
            'Frenos (pastillas y discos)',
            'Kit de distribución y embrague',
        ],
        'nota_tecnica': (
            'La familia VW Gol/Polo/Virtus/T-Cross/Nivus y Seat Ibiza/Arona comparte motores EA111/EA211, '
            'consumibles de mantención, frenos y kits de distribución.'
        ),
    },
    {
        'id': 'vag_mqb_compacto',
        'grupo': 'Grupo Volkswagen (VAG)',
        'nombre': 'Plataforma MQB (compactos)',
        'modelos': [
            ('Volkswagen', 'Golf'),
            ('Volkswagen', 'Jetta'),
            ('Audi', 'A3'),
            ('Seat', 'Leon'),
            ('Skoda', 'Octavia'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros TSI/TDI)',
            'Frenos (pastillas y discos)',
            'Suspensión y embrague',
        ],
        'nota_tecnica': (
            'VW Golf/Jetta, Audi A3, Seat León y Skoda Octavia comparten plataforma MQB, '
            'frenos, tren delantero y repuestos de mantención.'
        ),
    },
    {
        'id': 'stellantis_pf1_cmp',
        'grupo': 'Stellantis (PSA / Opel)',
        'nombre': 'Plataforma PF1 / CMP (PureTech / HDi)',
        'modelos': [
            ('Peugeot', '208'),
            ('Peugeot', '2008'),
            ('Peugeot', '301'),
            ('Citroen', 'C3'),
            ('Citroen', 'C-Elysee'),
            ('Opel', 'Corsa'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros y aceite norma PSA)',
            'Frenos (pastillas y discos)',
            'Kit de embrague y correa de distribución',
        ],
        'nota_tecnica': (
            'Peugeot 208/2008/301, Citroën C3/C-Elysée y Opel Corsa comparten plataformas PF1/CMP '
            'y motores PureTech/BlueHDi con los mismos repuestos de mantención, frenos y distribución.'
        ),
    },
    {
        'id': 'stellantis_emp2',
        'grupo': 'Stellantis (PSA / Opel)',
        'nombre': 'Plataforma EMP2 (medianos y SUV)',
        'modelos': [
            ('Peugeot', '308'),
            ('Peugeot', '3008'),
            ('Citroen', 'C4'),
            ('Citroen', 'C5 Aircross'),
            ('Opel', 'Grandland'),
        ],
        'sistemas_compartidos': [
            'Mantención y filtros',
            'Frenos (pastillas y discos)',
            'Suspensión delantera',
        ],
        'nota_tecnica': (
            'Peugeot 308/3008, Citroën C4/C5 Aircross y Opel Grandland comparten plataforma EMP2 '
            'y repuestos de mantención y frenos.'
        ),
    },
    {
        'id': 'renault_nissan_v_b0',
        'grupo': 'Alianza Renault-Nissan',
        'nombre': 'Plataforma V / B0 (1.5-1.6 HR16 / K4M)',
        'modelos': [
            ('Nissan', 'Versa'),
            ('Nissan', 'March'),
            ('Nissan', 'Kicks'),
            ('Renault', 'Clio'),
            ('Renault', 'Symbol'),
            ('Renault', 'Logan'),
            ('Renault', 'Sandero'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros y bujías)',
            'Frenos (pastillas y discos)',
            'Embrague y suspensión',
        ],
        'nota_tecnica': (
            'Nissan Versa/March/Kicks y Renault Clio/Symbol/Logan/Sandero comparten arquitectura '
            'de la Alianza Renault-Nissan y componentes de mantención, frenos y embrague.'
        ),
    },
    {
        'id': 'suzuki_toyota_heartect',
        'grupo': 'Suzuki / Toyota',
        'nombre': 'Plataforma Heartect (K12 / K15)',
        'modelos': [
            ('Suzuki', 'Baleno'),
            ('Toyota', 'Starlet'),
            ('Suzuki', 'Swift'),
            ('Suzuki', 'Dzire'),
            ('Suzuki', 'Fronx'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros y bujías serie K)',
            'Frenos (pastillas y discos)',
            'Kit de embrague',
        ],
        'nota_tecnica': (
            'Suzuki Baleno y Toyota Starlet (junto a Swift/Dzire/Fronx con motores K12/K15) '
            'comparten plataforma Heartect y repuestos de mantención, frenos y embrague.'
        ),
    },
    {
        'id': 'chevrolet_suzuki_compactos',
        'grupo': 'Chevrolet / Suzuki (compactos urbanos)',
        'nombre': 'Segmento urbano 1.2-1.4 (mantención y frenos comunes)',
        'modelos': [
            ('Chevrolet', 'Spark'),
            ('Chevrolet', 'Sail'),
            ('Suzuki', 'Celerio'),
            ('Suzuki', 'Alto'),
        ],
        'sistemas_compartidos': [
            'Mantención básica (filtros y bujías según motorización)',
            'Frenos urbanos (pastillas y balatas)',
            'Batería y embrague urbano',
        ],
        'nota_tecnica': (
            'Alta rotación urbana en Chile: compartir proveedores y stock base de frenos/filtros '
            'entre Chevrolet Spark/Sail y Suzuki Celerio/Alto reduce costos de compra.'
        ),
    },
    {
        'id': 'toyota_tnga_lexus',
        'grupo': 'Toyota / Lexus',
        'nombre': 'Plataforma TNGA-C / TNGA-K',
        'modelos': [
            ('Toyota', 'Corolla'),
            ('Toyota', 'Corolla Cross'),
            ('Toyota', 'RAV4'),
            ('Lexus', 'UX'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros de aceite/cabina y bujías)',
            'Frenos (pastillas y discos)',
            'Suspensión y líquidos',
        ],
        'nota_tecnica': (
            'Toyota Corolla, Corolla Cross, RAV4 y Lexus UX comparten plataforma TNGA y consumibles '
            'de mantención y frenos.'
        ),
    },
    {
        'id': 'chery_omoda_t1x',
        'grupo': 'Chery / Omoda',
        'nombre': 'Plataforma T1X (1.5 / 1.5T)',
        'modelos': [
            ('Chery', 'Tiggo 2'),
            ('Chery', 'Tiggo 3'),
            ('Chery', 'Tiggo 7'),
            ('Chery', 'Tiggo 8'),
            ('Omoda', 'C5'),
        ],
        'sistemas_compartidos': [
            'Mantención (filtros y aceite 1.5/1.5T)',
            'Frenos (pastillas y discos)',
            'Suspensión y correa de accesorios',
        ],
        'nota_tecnica': (
            'La línea Chery Tiggo y Omoda C5 comparte plataforma T1X y consumibles de mantención '
            'y frenos de creciente demanda en Chile.'
        ),
    },
]


def _coincide_modelo(marca_a: str, modelo_a: str, marca_b: str, modelo_b: str) -> bool:
    ma, moa = _norm(marca_a), _norm(modelo_a)
    mb, mob = _norm(marca_b), _norm(modelo_b)
    if not ma or not mb or not moa or not mob:
        return False
    marca_ok = (ma == mb) or (ma in mb) or (mb in ma)
    if not marca_ok:
        return False
    return (moa == mob) or (mob in moa) or (moa in mob)


def buscar_compatibilidad_modelo(marca: str, modelo: str) -> list[dict[str, Any]]:
    """Devuelve las plataformas y modelos que comparten repuestos con (marca, modelo)."""
    resultados: list[dict[str, Any]] = []
    for plat in PLATAFORMAS_COMPATIBLES:
        encontrado = None
        for pm, pmo in plat['modelos']:
            if _coincide_modelo(marca, modelo, pm, pmo):
                encontrado = (pm, pmo)
                break
        if not encontrado:
            continue
        hermanos = [
            f'{pm} {pmo}'
            for pm, pmo in plat['modelos']
            if (pm, pmo) != encontrado
        ]
        resultados.append({
            'plataforma_id': plat['id'],
            'grupo': plat['grupo'],
            'plataforma': plat['nombre'],
            'modelo_base': f'{encontrado[0]} {encontrado[1]}',
            'modelos_compatibles': hermanos,
            'sistemas_compartidos': list(plat['sistemas_compartidos']),
            'nota_tecnica': plat['nota_tecnica'],
        })
    return resultados


def _obtener_descartadas_activas(taller) -> set[str]:
    from mecanimovilapp.apps.agente_ia.models import TallerAgenteConfig

    cfg = TallerAgenteConfig.objects.filter(taller=taller).only('alertas_proactivas_descartadas').first()
    if not cfg or not isinstance(cfg.alertas_proactivas_descartadas, dict):
        return set()
    ahora = timezone.now()
    limite = ahora - timedelta(days=DIAS_DESCARTE_ALERTA)
    activas: set[str] = set()
    for alerta_id, ts_str in cfg.alertas_proactivas_descartadas.items():
        if not alerta_id or not isinstance(ts_str, str):
            continue
        try:
            dt = datetime.fromisoformat(ts_str.replace('Z', '+00:00'))
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt, timezone.get_current_timezone())
            if dt >= limite:
                activas.add(str(alerta_id))
        except ValueError:
            continue
    return activas


def descartar_alerta_proactiva(taller, alerta_id: str) -> dict[str, Any]:
    """Persiste el descarte de una alerta proactiva en TallerAgenteConfig."""
    from mecanimovilapp.apps.agente_ia.models import TallerAgenteConfig

    aid = (alerta_id or '').strip()[:120]
    if not aid:
        return {'ok': False, 'error': 'alerta_id es requerido.'}

    cfg, _ = TallerAgenteConfig.objects.get_or_create(taller=taller)
    ahora = timezone.now()
    limite = ahora - timedelta(days=DIAS_DESCARTE_ALERTA)

    mapa_actual = dict(cfg.alertas_proactivas_descartadas or {})
    # Limpiar descartes expirados para mantener el JSON liviano
    limpio: dict[str, str] = {}
    for k, ts_str in mapa_actual.items():
        try:
            dt = datetime.fromisoformat(str(ts_str).replace('Z', '+00:00'))
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt, timezone.get_current_timezone())
            if dt >= limite:
                limpio[str(k)] = str(ts_str)
        except ValueError:
            continue

    iso_ahora = ahora.isoformat()
    limpio[aid] = iso_ahora
    cfg.alertas_proactivas_descartadas = limpio
    cfg.save(update_fields=['alertas_proactivas_descartadas', 'actualizado_en'])
    return {'ok': True, 'alerta_id': aid, 'descartada_en': iso_ahora}


def _estado_conciliacion(cot) -> str:
    concil = getattr(cot, 'conciliacion', None)
    return concil.estado if concil is not None else 'pendiente'


def _es_cotizacion_zombie_o_cancelada(cot) -> bool:
    est_c = _estado_conciliacion(cot)
    if est_c in ('vencida_sin_cierre', 'cancelado_cliente'):
        return True
    return cot.estado in ('expirada', 'cancelada', 'rechazada')


def _es_cotizacion_realizada(cot) -> bool:
    est_c = _estado_conciliacion(cot)
    if est_c in ('realizado_fuera_app', 'agendado_whatsapp'):
        return True
    return cot.estado == 'aceptada'


def calcular_metricas_cotizaciones(cotizaciones: list[Any]) -> dict[str, Any]:
    """Separa explícitamente cotizado, realizado (incl. fuera de app) y vencido_sin_cierre."""
    total_cotizado = len(cotizaciones)
    realizado = 0
    realizado_fuera_app = 0
    agendado_whatsapp = 0
    vencido_sin_cierre = 0
    cancelado = 0
    abierto = 0

    for c in cotizaciones:
        est_c = _estado_conciliacion(c)
        if est_c == 'realizado_fuera_app':
            realizado += 1
            realizado_fuera_app += 1
        elif est_c == 'agendado_whatsapp':
            realizado += 1
            agendado_whatsapp += 1
        elif c.estado == 'aceptada':
            realizado += 1
        elif est_c == 'vencida_sin_cierre' or c.estado == 'expirada':
            vencido_sin_cierre += 1
        elif est_c == 'cancelado_cliente' or c.estado in ('cancelada', 'rechazada'):
            cancelado += 1
        else:
            abierto += 1

    base_efectiva = max(total_cotizado - vencido_sin_cierre, 0)
    tasa_cierre_pct = int(round((realizado * 100) / base_efectiva)) if base_efectiva > 0 else 0

    return {
        'cotizado': total_cotizado,
        'realizado': realizado,
        'realizado_fuera_app': realizado_fuera_app,
        'agendado_whatsapp': agendado_whatsapp,
        'vencido_sin_cierre': vencido_sin_cierre,
        'cancelado': cancelado,
        'abierto': abierto,
        'tasa_cierre_efectiva_pct': tasa_cierre_pct,
    }


def generar_alertas_proactivas(
    taller,
    *,
    incluir_descartadas: bool = False,
    enfoque: str = 'todo',
) -> list[dict[str, Any]]:
    """Analiza datos reales del taller en BD y genera alertas accionables con evidencia."""
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_conciliacion import (
        expirar_cotizaciones_estancadas,
        obtener_umbrales_conciliacion,
    )
    from mecanimovilapp.apps.ordenes.models import (
        CitaAgendaPersonal,
        CotizacionCanal,
        SolicitudServicio,
    )
    from mecanimovilapp.apps.servicios.models import OfertaServicio

    # Expirar idempotentemente cotizaciones zombis antes de evaluar métricas y alertas
    try:
        expirar_cotizaciones_estancadas(taller=taller)
    except Exception:
        logger.exception('Error expirando cotizaciones estancadas para taller=%s', getattr(taller, 'id', None))

    ahora = timezone.now()
    desde_demanda = ahora - timedelta(days=DIAS_VENTANA_DEMANDA)
    limite_48h = ahora - timedelta(hours=HORAS_SEGUIMIENTO_COTIZACION)
    dias_alerta_concil, dias_venc_concil = obtener_umbrales_conciliacion(taller)
    limite_concil = ahora - timedelta(days=dias_alerta_concil)
    hoy = timezone.localdate()

    descartadas = set() if incluir_descartadas else _obtener_descartadas_activas(taller)

    # 1) Cargar datos reales del taller (100% acotados a taller=taller)
    cotizaciones = list(
        CotizacionCanal.objects.filter(taller=taller, creado_en__gte=desde_demanda)
        .select_related('conciliacion')
        .order_by('-creado_en')[:200]
    )
    solicitudes = list(
        SolicitudServicio.objects.filter(taller=taller, fecha_hora_solicitud__gte=desde_demanda)
        .select_related('vehiculo', 'vehiculo__marca', 'vehiculo__modelo')
        .order_by('-fecha_hora_solicitud')[:200]
    )
    citas = list(
        CitaAgendaPersonal.objects.filter(taller=taller, fecha_creacion__gte=desde_demanda)
        .order_by('-fecha_creacion')[:200]
    )
    ofertas = list(
        OfertaServicio.objects.filter(taller=taller)
        .select_related('servicio', 'marca_vehiculo_seleccionada', 'modelo_vehiculo_seleccionado')
    )

    ofertas_activas = [o for o in ofertas if o.disponible]
    ofertas_pausadas = [o for o in ofertas if not o.disponible]

    # Índices de cobertura de ofertas activas
    servicios_activos_norm = {_norm(o.servicio.nombre) for o in ofertas_activas if o.servicio_id}
    marcas_activas_norm = {
        _norm(o.marca_vehiculo_seleccionada.nombre)
        for o in ofertas_activas
        if o.marca_vehiculo_seleccionada_id
    }
    modelos_activos_norm = {
        (
            _norm(o.marca_vehiculo_seleccionada.nombre) if o.marca_vehiculo_seleccionada_id else '',
            _norm(o.modelo_vehiculo_seleccionado.nombre) if o.modelo_vehiculo_seleccionado_id else '',
        )
        for o in ofertas_activas
        if o.modelo_vehiculo_seleccionado_id
    }

    # Conteo real de demanda por (marca, modelo) y por servicio
    demanda_vehiculos: Counter[tuple[str, str]] = Counter()
    demanda_vehiculos_display: dict[tuple[str, str], tuple[str, str]] = {}
    demanda_servicios: Counter[str] = Counter()
    demanda_servicios_display: dict[str, str] = {}
    cot_precios_por_servicio: dict[str, list[int]] = defaultdict(list)

    for c in cotizaciones:
        if _es_cotizacion_zombie_o_cancelada(c):
            continue
        ma = (c.vehiculo_marca or '').strip()
        mo = (c.vehiculo_modelo or '').strip()
        if ma and mo:
            clave = (_norm(ma), _norm(mo))
            demanda_vehiculos[clave] += 1
            demanda_vehiculos_display.setdefault(clave, (ma, mo))
        srv = (c.servicio_nombre or '').strip()
        if srv:
            ksrv = _norm(srv)
            demanda_servicios[ksrv] += 1
            demanda_servicios_display.setdefault(ksrv, srv)
            total_val = int(round(float(c.total_clp or 0)))
            if total_val > 0:
                cot_precios_por_servicio[ksrv].append(total_val)

    for sol in solicitudes:
        veh = getattr(sol, 'vehiculo', None)
        if veh and getattr(veh, 'marca', None) and getattr(veh, 'modelo', None):
            ma = (veh.marca.nombre or '').strip()
            mo = (veh.modelo.nombre or '').strip()
            if ma and mo:
                clave = (_norm(ma), _norm(mo))
                demanda_vehiculos[clave] += 1
                demanda_vehiculos_display.setdefault(clave, (ma, mo))
        srv = (sol.tipo_servicio or '').strip()
        if srv:
            ksrv = _norm(srv)
            demanda_servicios[ksrv] += 1
            demanda_servicios_display.setdefault(ksrv, srv)

    for cita in citas:
        srv = (cita.tipo_servicio or '').strip()
        if srv:
            ksrv = _norm(srv)
            demanda_servicios[ksrv] += 1
            demanda_servicios_display.setdefault(ksrv, srv)

    alertas: list[dict[str, Any]] = []
    enfoque_norm = _norm(enfoque or 'todo')
    quiere_todo = enfoque_norm in ('', 'todo', 'todos', 'general')

    # --- A0) ALERTAS DE CONCILIACIÓN (COTIZACIONES ESTANCADAS >= dias_alerta_conciliacion) ---
    if quiere_todo or 'conciliacion' in enfoque_norm or 'seguimiento' in enfoque_norm or 'operacion' in enfoque_norm:
        cots_conciliar = []
        for c in cotizaciones:
            if c.estado not in ('enviada', 'borrador'):
                continue
            concil = getattr(c, 'conciliacion', None)
            if concil is not None:
                if concil.estado in ('realizado_fuera_app', 'agendado_whatsapp', 'cancelado_cliente', 'vencida_sin_cierre'):
                    continue
                if concil.estado == 'pospuesto' and concil.pospuesto_hasta and concil.pospuesto_hasta > ahora:
                    continue
            if c.actualizado_en <= limite_concil:
                dias_sin_mov = max(dias_alerta_concil, int((ahora - c.actualizado_en).total_seconds() // 86400))
                if dias_sin_mov < dias_venc_concil:
                    cots_conciliar.append((dias_sin_mov, c))

        cots_conciliar.sort(key=lambda item: (-item[0], item[1].actualizado_en))
        for dias_sin_mov, c in cots_conciliar[:5]:
            cli = (c.cliente_nombre or 'Cliente').strip()
            veh = ' '.join(p for p in [c.vehiculo_marca, c.vehiculo_modelo] if p).strip()
            pat = (c.vehiculo_patente or '').strip().upper()
            veh_display = f'{veh} ({pat})'.strip() if pat else (veh or 'Vehículo sin detalle')
            srv = (c.servicio_nombre or 'Servicio cotizado').strip()
            monto_val = int(round(float(c.total_clp or 0)))
            alerta_id = f'conciliacion:cotizacion:{c.id}'
            alertas.append({
                'id': alerta_id,
                'categoria': 'conciliacion',
                'prioridad': 'alta' if dias_sin_mov >= 7 else 'media',
                'titulo': f'¿Qué pasó con {cli}? ({dias_sin_mov} días sin movimiento)',
                'resumen': (
                    f'Cotización #{c.id} de {srv} para {veh_display} por {_clp(monto_val)} '
                    f'lleva {dias_sin_mov} días abierta. Confirma si se concretó por WhatsApp o si se canceló.'
                ),
                'fundamento': (
                    f'Basado en cotización #{c.id} abierta hace {dias_sin_mov} días '
                    f'(vence automáticamente a los {dias_venc_concil} días).'
                ),
                'datos_evidencia': {
                    'cotizacion_id': c.id,
                    'cliente': cli,
                    'telefono': (c.cliente_telefono or '').strip(),
                    'vehiculo': veh,
                    'patente': pat,
                    'servicio': srv,
                    'monto_clp': monto_val,
                    'dias_sin_movimiento': dias_sin_mov,
                    'dias_vencimiento': dias_venc_concil,
                    'acciones_conciliacion': [
                        'realizado_fuera_app',
                        'agendado_whatsapp',
                        'cancelado_cliente',
                        'posponer',
                    ],
                },
                'modelos_compatibles': [],
                'sistemas_compartidos': [],
                'accion_sugerida': {
                    'etiqueta': 'Conciliar en chat',
                    'prompt': (
                        f'Conciliemos la cotización #{c.id} de {cli}'
                        + (f' (patente {pat})' if pat else '')
                        + f' por {srv}.'
                    ),
                },
            })

    # --- A) ALERTAS DE SEGUIMIENTO / OPERACIÓN DEL DÍA A DÍA ---
    if quiere_todo or 'seguimiento' in enfoque_norm or 'operacion' in enfoque_norm:
        cots_sin_seguimiento = []
        for c in cotizaciones:
            if c.estado not in ('enviada', 'borrador'):
                continue
            concil = getattr(c, 'conciliacion', None)
            if concil is not None:
                if concil.estado in ('realizado_fuera_app', 'agendado_whatsapp', 'cancelado_cliente', 'vencida_sin_cierre'):
                    continue
                if concil.estado == 'pospuesto' and concil.pospuesto_hasta and concil.pospuesto_hasta > ahora:
                    continue
            if limite_concil < c.actualizado_en <= limite_48h:
                cots_sin_seguimiento.append(c)
        if cots_sin_seguimiento:
            total_monto = sum(int(round(float(c.total_clp or 0))) for c in cots_sin_seguimiento)
            n = len(cots_sin_seguimiento)
            nombres = [c.cliente_nombre or 'Cliente' for c in cots_sin_seguimiento[:3]]
            alerta_id = f'seguimiento:cotizaciones_48h:{n}'
            alertas.append({
                'id': alerta_id,
                'categoria': 'seguimiento',
                'prioridad': 'alta',
                'titulo': f'{n} cotización{"es" if n != 1 else ""} sin seguimiento hace más de 48h',
                'resumen': (
                    f'Tienes {n} cotización{"es" if n != 1 else ""} abierta{"s" if n != 1 else ""} '
                    f'({", ".join(nombres)}) por un total estimado de {_clp(total_monto)}.'
                ),
                'fundamento': f'Basado en {n} cotizaciones abiertas con más de 48 horas sin respuesta.',
                'datos_evidencia': {
                    'cantidad_cotizaciones': n,
                    'monto_total_clp': total_monto,
                    'cotizacion_ids': [c.id for c in cots_sin_seguimiento[:5]],
                    'clientes': nombres,
                },
                'modelos_compatibles': [],
                'sistemas_compartidos': [],
                'accion_sugerida': {
                    'etiqueta': 'Hacer seguimiento',
                    'prompt': 'Revisa las cotizaciones abiertas sin respuesta hace más de 48 horas y propón un mensaje de seguimiento para cada cliente.',
                },
            })

        citas_por_confirmar = [
            c for c in citas
            if c.estado not in ('cancelada', 'completada', 'cerrada')
            and (c.horario_por_confirmar or (c.estado == 'pendiente' and c.fecha_servicio and c.fecha_servicio >= hoy))
        ]
        if citas_por_confirmar:
            n = len(citas_por_confirmar)
            alerta_id = f'operacion:citas_por_confirmar:{n}'
            alertas.append({
                'id': alerta_id,
                'categoria': 'seguimiento',
                'prioridad': 'alta',
                'titulo': f'{n} cita{"s" if n != 1 else ""} activa{"s" if n != 1 else ""} por confirmar',
                'resumen': (
                    f'Hay {n} cita{"s" if n != 1 else ""} en tu agenda pendiente{"s" if n != 1 else ""} '
                    'de confirmación de horario o estado.'
                ),
                'fundamento': f'Basado en {n} citas activas en tu agenda personal.',
                'datos_evidencia': {
                    'cantidad_citas': n,
                    'cita_ids': [c.id for c in citas_por_confirmar[:5]],
                },
                'modelos_compatibles': [],
                'sistemas_compartidos': [],
                'accion_sugerida': {
                    'etiqueta': 'Revisar citas',
                    'prompt': 'Muéstrame las citas pendientes o con horario por confirmar y ayúdame a confirmarlas.',
                },
            })

    # --- B) COMPATIBILIDAD DE REPUESTOS Y PLATAFORMAS COMPARTIDAS ---
    if quiere_todo or 'repuesto' in enfoque_norm or 'compat' in enfoque_norm or 'especializ' in enfoque_norm:
        plataformas_emitidas: set[str] = set()
        for (kma, kmo), conteo in demanda_vehiculos.most_common(6):
            ma_disp, mo_disp = demanda_vehiculos_display[(kma, kmo)]
            compats = buscar_compatibilidad_modelo(ma_disp, mo_disp)
            for comp in compats:
                pid = comp['plataforma_id']
                if pid in plataformas_emitidas:
                    continue
                # Filtrar modelos hermanos que aún no tienen oferta activa específica
                hermanos_sin_oferta = []
                for mod_str in comp['modelos_compatibles']:
                    partes = mod_str.split(' ', 1)
                    hma = _norm(partes[0])
                    hmo = _norm(partes[1] if len(partes) > 1 else '')
                    if (hma, hmo) not in modelos_activos_norm:
                        hermanos_sin_oferta.append(mod_str)
                if not hermanos_sin_oferta:
                    continue
                plataformas_emitidas.add(pid)
                top_hermanos = hermanos_sin_oferta[:3]
                hermanos_txt = ', '.join(top_hermanos)
                sistemas_cortos = ' / '.join(s.split(' (')[0] for s in comp['sistemas_compartidos'][:3])
                alerta_id = f'compat:{pid}:{_slug(ma_disp)}_{_slug(mo_disp)}'
                alertas.append({
                    'id': alerta_id,
                    'categoria': 'repuestos_compartidos',
                    'prioridad': 'alta' if conteo >= 2 else 'media',
                    'titulo': f'Repuestos compartidos: {ma_disp} {mo_disp} ↔ {top_hermanos[0]}',
                    'resumen': (
                        f'Atendiste/cotizaste {conteo} caso{"s" if conteo != 1 else ""} de {ma_disp} {mo_disp}. '
                        f'Comparte repuestos de {sistemas_cortos.lower()} con {hermanos_txt}: '
                        'puedes publicar ofertas para ambos sin ampliar stock.'
                    ),
                    'fundamento': (
                        f'Basado en {conteo} registro{"s" if conteo != 1 else ""} reales de {ma_disp} {mo_disp} '
                        f'({comp["plataforma"]}).'
                    ),
                    'datos_evidencia': {
                        'modelo_atendido': f'{ma_disp} {mo_disp}',
                        'casos_reales': conteo,
                        'plataforma': comp['plataforma'],
                        'grupo': comp['grupo'],
                        'modelos_compatibles': top_hermanos,
                        'sistemas_compartidos': comp['sistemas_compartidos'],
                    },
                    'modelos_compatibles': top_hermanos,
                    'sistemas_compartidos': comp['sistemas_compartidos'],
                    'accion_sugerida': {
                        'etiqueta': 'Publicar oferta compartida',
                        'prompt': (
                            f'Quiero aprovechar que {ma_disp} {mo_disp} comparte repuestos con {top_hermanos[0]}. '
                            f'Propón crear o ampliar mis servicios activos para cubrir también {top_hermanos[0]} '
                            'con mis precios actuales.'
                        ),
                    },
                })
                break

    # --- C) OPORTUNIDADES DE ESPECIALIZACIÓN Y CATÁLOGO ---
    if quiere_todo or 'especializ' in enfoque_norm or 'servicio' in enfoque_norm or 'catalogo' in enfoque_norm:
        # 1. Servicios demandados que están pausados en OfertaServicio
        for of in ofertas_pausadas:
            if not of.servicio_id:
                continue
            ksrv = _norm(of.servicio.nombre)
            conteo_match = sum(
                cnt for k, cnt in demanda_servicios.items()
                if ksrv in k or k in ksrv
            )
            if conteo_match >= 1:
                alerta_id = f'espec:reactivar_oferta:{of.id}'
                alertas.append({
                    'id': alerta_id,
                    'categoria': 'especializacion',
                    'prioridad': 'alta',
                    'titulo': f'Servicio pausado con demanda: {of.servicio.nombre}',
                    'resumen': (
                        f'Tuviste {conteo_match} solicitud{"es" if conteo_match != 1 else ""} reciente{"s" if conteo_match != 1 else ""} '
                        f'de «{of.servicio.nombre}», pero tu oferta está pausada.'
                    ),
                    'fundamento': f'Basado en {conteo_match} cotizaciones/órdenes reales y oferta #{of.id} pausada.',
                    'datos_evidencia': {
                        'oferta_id': of.id,
                        'servicio': of.servicio.nombre,
                        'casos_reales': conteo_match,
                    },
                    'modelos_compatibles': [],
                    'sistemas_compartidos': [],
                    'accion_sugerida': {
                        'etiqueta': 'Reactivar servicio',
                        'prompt': f'Reactiva mi oferta pausada de {of.servicio.nombre} (id {of.id}) para volver a publicarla.',
                    },
                })

        # 2. Servicios demandados que no tienen ninguna oferta activa
        for ksrv, conteo in demanda_servicios.most_common(5):
            if conteo < 2 and len(demanda_servicios) > 2:
                continue
            tiene_activa = any(ksrv in s or s in ksrv for s in servicios_activos_norm)
            if tiene_activa:
                continue
            srv_disp = demanda_servicios_display[ksrv]
            alerta_id = f'espec:servicio_sin_oferta:{_slug(srv_disp)}'
            alertas.append({
                'id': alerta_id,
                'categoria': 'especializacion',
                'prioridad': 'alta' if conteo >= 2 else 'media',
                'titulo': f'Alta demanda sin oferta activa: {srv_disp}',
                'resumen': (
                    f'Registraste {conteo} pedido{"s" if conteo != 1 else ""} de «{srv_disp}» en los últimos '
                    f'{DIAS_VENTANA_DEMANDA} días y aún no tienes este servicio publicado.'
                ),
                'fundamento': f'Basado en {conteo} cotizaciones/citas/órdenes reales de {srv_disp}.',
                'datos_evidencia': {
                    'servicio': srv_disp,
                    'casos_reales': conteo,
                    'ventana_dias': DIAS_VENTANA_DEMANDA,
                },
                'modelos_compatibles': [],
                'sistemas_compartidos': [],
                'accion_sugerida': {
                    'etiqueta': 'Crear oferta',
                    'prompt': f'Ayúdame a crear y publicar una oferta de servicio para «{srv_disp}» usando mis cotizaciones recientes como referencia de precio.',
                },
            })
            if len([a for a in alertas if a['categoria'] == 'especializacion']) >= 3:
                break

        # 3. Marca/modelo top del taller sin especialización publicada
        for (kma, kmo), conteo in demanda_vehiculos.most_common(3):
            if conteo < 2:
                continue
            ma_disp, mo_disp = demanda_vehiculos_display[(kma, kmo)]
            if kma not in marcas_activas_norm:
                alerta_id = f'espec:marca_frecuente:{_slug(ma_disp)}'
                alertas.append({
                    'id': alerta_id,
                    'categoria': 'especializacion',
                    'prioridad': 'media',
                    'titulo': f'Oportunidad de especialización en {ma_disp}',
                    'resumen': (
                        f'Atendiste {conteo} casos de {ma_disp} {mo_disp}, pero no tienes ofertas '
                        f'activas dirigidas a {ma_disp}.'
                    ),
                    'fundamento': f'Basado en {conteo} registros reales de {ma_disp} {mo_disp} sin oferta activa para la marca.',
                    'datos_evidencia': {
                        'marca': ma_disp,
                        'modelo_principal': mo_disp,
                        'casos_reales': conteo,
                    },
                    'modelos_compatibles': [],
                    'sistemas_compartidos': [],
                    'accion_sugerida': {
                        'etiqueta': f'Especializar en {ma_disp}',
                        'prompt': f'Propón qué servicios publicar para especializar mi taller en {ma_disp} ({mo_disp}) según lo que más cotizo.',
                    },
                })
                break

    # --- D) ALERTAS DE PRECIOS Y RENTABILIDAD ---
    if quiere_todo or 'precio' in enfoque_norm or 'rentabilidad' in enfoque_norm or 'margen' in enfoque_norm:
        for of in ofertas_activas:
            if not of.servicio_id:
                continue
            precio_pub = int(round(float(of.precio_publicado_cliente or 0)))
            mano_obra = int(round(float(of.costo_mano_de_obra_sin_iva or 0)))
            repuestos_costo = int(round(float(of.costo_repuestos_sin_iva or 0)))
            ganancia = int(round(float(of.ganancia_neta_proveedor or 0)))

            if precio_pub <= 0 or mano_obra <= 0:
                alerta_id = f'precios:sin_tarifa:{of.id}'
                alertas.append({
                    'id': alerta_id,
                    'categoria': 'precios',
                    'prioridad': 'alta',
                    'titulo': f'Oferta activa sin precio completo: {of.servicio.nombre}',
                    'resumen': (
                        f'«{of.servicio.nombre}» está publicada con precio {_clp(precio_pub)} '
                        f'(mano de obra {_clp(mano_obra)}). Conviene actualizarla para evitar cotizaciones en $0.'
                    ),
                    'fundamento': f'Basado en oferta activa #{of.id} en BD.',
                    'datos_evidencia': {
                        'oferta_id': of.id,
                        'servicio': of.servicio.nombre,
                        'precio_publicado_clp': precio_pub,
                        'mano_obra_clp': mano_obra,
                    },
                    'modelos_compatibles': [],
                    'sistemas_compartidos': [],
                    'accion_sugerida': {
                        'etiqueta': 'Actualizar precio',
                        'prompt': f'Actualicemos el precio y mano de obra de mi oferta «{of.servicio.nombre}» (id {of.id}).',
                    },
                })
                continue

            # Comparar contra promedio de cotizaciones reales recientes del mismo servicio
            ksrv = _norm(of.servicio.nombre)
            precios_cots = []
            for kcot, lista_p in cot_precios_por_servicio.items():
                if ksrv in kcot or kcot in ksrv:
                    precios_cots.extend(lista_p)
            if precios_cots:
                promedio_cot = int(round(sum(precios_cots) / len(precios_cots)))
                if promedio_cot > 0 and precio_pub < int(promedio_cot * 0.80):
                    brecha_pct = int(round((promedio_cot - precio_pub) * 100 / promedio_cot))
                    alerta_id = f'precios:desfase:{of.id}'
                    alertas.append({
                        'id': alerta_id,
                        'categoria': 'precios',
                        'prioridad': 'media',
                        'titulo': f'Precio desactualizado en {of.servicio.nombre}',
                        'resumen': (
                            f'Tu oferta publicada está en {_clp(precio_pub)}, un {brecha_pct}% por debajo '
                            f'de tu promedio cotizado recientemente ({_clp(promedio_cot)} en {len(precios_cots)} cotización{"es" if len(precios_cots) != 1 else ""}).'
                        ),
                        'fundamento': (
                            f'Basado en {len(precios_cots)} cotizaciones recientes vs oferta activa #{of.id}.'
                        ),
                        'datos_evidencia': {
                            'oferta_id': of.id,
                            'servicio': of.servicio.nombre,
                            'precio_publicado_clp': precio_pub,
                            'promedio_cotizado_clp': promedio_cot,
                            'brecha_porcentaje': brecha_pct,
                            'muestra_cotizaciones': len(precios_cots),
                        },
                        'modelos_compatibles': [],
                        'sistemas_compartidos': [],
                        'accion_sugerida': {
                            'etiqueta': 'Ajustar tarifa',
                            'prompt': (
                                f'Ajusta el precio de mi oferta «{of.servicio.nombre}» (id {of.id}) '
                                f'hacia mi promedio cotizado real de {_clp(promedio_cot)}.'
                            ),
                        },
                    })
                    continue

            # Margen neto bajo cuando incluye repuestos
            if repuestos_costo > 0 and ganancia > 0 and precio_pub > 0:
                margen_neto_pct = int(round((ganancia - repuestos_costo) * 100 / precio_pub))
                if margen_neto_pct < 20:
                    alerta_id = f'precios:margen_bajo:{of.id}'
                    alertas.append({
                        'id': alerta_id,
                        'categoria': 'precios',
                        'prioridad': 'media',
                        'titulo': f'Margen ajustado en {of.servicio.nombre}',
                        'resumen': (
                            f'Con precio {_clp(precio_pub)} y repuestos en {_clp(repuestos_costo)}, '
                            f'el margen estimado sobre la venta es de ~{max(margen_neto_pct, 0)}%.'
                        ),
                        'fundamento': f'Basado en costos y precio publicado de la oferta #{of.id}.',
                        'datos_evidencia': {
                            'oferta_id': of.id,
                            'servicio': of.servicio.nombre,
                            'precio_publicado_clp': precio_pub,
                            'costo_repuestos_clp': repuestos_costo,
                            'margen_estimado_pct': margen_neto_pct,
                        },
                        'modelos_compatibles': [],
                        'sistemas_compartidos': [],
                        'accion_sugerida': {
                            'etiqueta': 'Revisar margen',
                            'prompt': f'Analicemos el margen y precio de mi oferta «{of.servicio.nombre}» (id {of.id}) para mejorar rentabilidad.',
                        },
                    })

    # Filtrar descartadas, deduplicar por id y ordenar por prioridad
    orden_prio = {'alta': 0, 'media': 1, 'baja': 2}
    vistas: set[str] = set()
    filtradas: list[dict[str, Any]] = []
    for al in alertas:
        aid = al['id']
        if aid in descartadas or aid in vistas:
            continue
        vistas.add(aid)
        filtradas.append(al)

    filtradas.sort(key=lambda a: (orden_prio.get(a.get('prioridad', 'media'), 1), a['id']))
    return filtradas[:MAX_ALERTAS]


def analizar_oportunidades_y_compatibilidad(
    taller,
    user=None,
    *,
    marca: str = '',
    modelo: str = '',
    enfoque: str = 'todo',
) -> dict[str, Any]:
    """Herramienta del agente: analiza oportunidades del taller y compatibilidad de repuestos."""
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal

    alertas = generar_alertas_proactivas(taller, incluir_descartadas=False, enfoque=enfoque)
    desde_demanda = timezone.now() - timedelta(days=DIAS_VENTANA_DEMANDA)
    cots_recientes = list(
        CotizacionCanal.objects.filter(taller=taller, creado_en__gte=desde_demanda)
        .select_related('conciliacion')[:200]
    )
    resumen_metricas = calcular_metricas_cotizaciones(cots_recientes)
    compat_consulta = (
        buscar_compatibilidad_modelo(marca, modelo)
        if (marca or '').strip() and (modelo or '').strip()
        else []
    )

    bloques_ui: list[dict[str, Any]] = []
    if alertas:
        bloques_ui.append({
            'tipo': 'resumen_kpis',
            'titulo': 'Oportunidades y alertas del taller',
            'items': [
                {'etiqueta': 'Alertas activas', 'valor': str(len(alertas))},
                {
                    'etiqueta': 'Prioridad alta',
                    'valor': str(sum(1 for a in alertas if a.get('prioridad') == 'alta')),
                },
                {
                    'etiqueta': 'Repuestos compartidos',
                    'valor': str(sum(1 for a in alertas if a.get('categoria') == 'repuestos_compartidos')),
                },
            ],
        })

    if compat_consulta:
        resumen_ejecutivo = (
            f'Encontré {len(compat_consulta)} plataforma(s) compatible(s) para {marca} {modelo} '
            f'y {len(alertas)} alerta(s) proactiva(s) fundamentadas en los datos reales del taller.'
        )
    elif alertas:
        resumen_ejecutivo = (
            f'Detecté {len(alertas)} oportunidad(es) y alerta(s) fundamentadas en la operación real del taller.'
        )
    else:
        resumen_ejecutivo = (
            'Tu operación actual no presenta alertas críticas ni brechas urgentes de catálogo o seguimiento.'
        )

    return {
        'ok': True,
        'total_alertas': len(alertas),
        'alertas': alertas,
        'resumen_metricas': resumen_metricas,
        'compatibilidad_consultada': compat_consulta,
        'resumen_ejecutivo': resumen_ejecutivo,
        'bloques_ui': bloques_ui,
    }
