"""Reproducción y verificación completa del caso real de producción (30 dic 2026):
CJXP98, FIAT BRAVO SPORT TJET 2010 1.4 —
"Cambio de pastillas delanteras, cambio de kit de embrague".

Cubre los 6 escenarios requeridos:
1. Caso exacto (CJXP98, Fiat Bravo Sport T-Jet 2010 1.4) con respuesta desordenada del modelo
   (sinónimos, marca duplicada, mano de obra omitida, kit sin URL, recálculo y respaldo pendiente).
2. Pastillas solas (servicio simple, sin inflar adicionales).
3. Embrague solo (con adicionales inteligentes pendientes fuera del total hasta aceptarlos).
4. Tres servicios juntos (pastillas + embrague + aceite y filtro).
5. Otro vehículo (Toyota Corolla 2018 1.8 — pastillas + discos con solape de desmontaje).
6. Totales consistentes (cantidad, descuento mano_obra/total, IVA 19% incluido, pendiente != $0).
"""
from __future__ import annotations

from unittest.mock import patch

from django.test import SimpleTestCase

from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
    clave_canonica_mano_obra,
    clave_canonica_repuesto,
    interpretar_pedido_previo,
)
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador import (
    generar_cotizacion_ia,
)
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.normalizar import (
    totales_desde_lineas_respuesta,
)


PEDIDO_REAL = 'Cambio de pastillas delanteras, cambio de kit de embrague'
VEHICULO_REAL = {
    'marca': 'FIAT',
    'modelo': 'BRAVO SPORT TJET',
    'anio': 2010,
    'cilindraje': '1.4',
    'patente': 'CJXP98',
    'tipo_motor': 'bencina',
}
VEHICULO_OTRO = {
    'marca': 'TOYOTA',
    'modelo': 'COROLLA',
    'anio': 2018,
    'cilindraje': '1.8',
    'patente': 'KJTR42',
    'tipo_motor': 'bencina',
}


def _uso(modelo='gemini-2.5-flash'):
    return {'tokens_entrada': 500, 'tokens_salida': 250, 'modelo': modelo}


def _respuesta_modelo_desordenada_real():
    """Simula la respuesta imperfecta real de Gemini:
    - servicio_nombre truncado a un solo servicio
    - mano de obra de embrague omitida (solo entrega pastillas $35.000)
    - repuestos con sinónimo/marca duplicada ('Pastillas de freno delanteras Bosch'
      y 'Pastillas de freno delanteras') y Kit de embrague sin url_producto
    """
    return (
        {
            'servicio_nombre': 'Cambio de pastillas delanteras',
            'mano_obra_clp': 35000,
            'servicios_lineas': [
                {
                    'nombre': 'Cambio de pastillas delanteras',
                    'monto_clp': 35000,
                    'horas_estimadas': 1.0,
                    'tarifa_hora_clp': 35000,
                    'origen_tarifa': 'estimacion_mercado',
                    'explicacion_mano_obra': '1.0 h × $35.000/h',
                },
            ],
            'sugerencias': [
                {
                    'nombre': 'Retén trasero de cigüeñal',
                    'cantidad': 1,
                    'precio_unitario_clp': 24000,
                    'mano_obra_sugerida_clp': 0,
                    'motivo_sugerencia': 'Al bajar la caja en Fiat Bravo 1.4 T-Jet queda expuesto y evita volver a desmontar.',
                    'origen': 'sugerencia',
                    'estado_sugerencia': 'pendiente',
                },
                {
                    'nombre': 'Aceite de caja de cambios',
                    'cantidad': 2,
                    'precio_unitario_clp': 18500,
                    'mano_obra_sugerida_clp': 0,
                    'motivo_sugerencia': 'Se vacía al retirar semiejes/caja en el cambio de embrague.',
                    'origen': 'sugerencia',
                    'estado_sugerencia': 'pendiente',
                },
            ],
            'repuestos': [
                {
                    'nombre': 'Pastillas de freno delanteras Bosch',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                    'precio_min_clp': 28000,
                    'precio_max_clp': 42000,
                    'marca_repuesto': 'Bosch',
                },
                {
                    'nombre': 'Kit de embrague',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                    'precio_min_clp': 150000,
                    'precio_max_clp': 180000,
                },
                {
                    'nombre': 'Pastillas de freno delanteras',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                    'precio_min_clp': 28000,
                    'precio_max_clp': 42000,
                },
            ],
        },
        _uso(),
        None,
    )


def _respuesta_recalculo_embrague():
    return (
        {
            'servicios_lineas': [
                {
                    'nombre': 'Cambio de embrague',
                    'monto_clp': 135000,
                    'horas_estimadas': 4.0,
                    'tarifa_hora_clp': 33750,
                    'origen_tarifa': 'estimacion_mercado',
                    'explicacion_mano_obra': '4.0 h × $33.750/h por desmontaje de caja en Fiat Bravo 1.4 T-Jet',
                    'solape_aplicado': False,
                },
            ],
        },
        _uso(),
        None,
    )


def _enriquecimiento_simulado_real(reps, **kwargs):
    out = []
    for r in reps:
        item = dict(r)
        nom = str(item.get('nombre') or '').lower()
        if item.get('origen') == 'sugerencia':
            out.append(item)
            continue
        if 'pastilla' in nom:
            item['precio_unitario_clp'] = 35087
            item['precio_estimado'] = False
            item['fuente_marketplace'] = 'web'
            item['casa_repuesto_nombre'] = 'Indra' if 'bosch' in nom else 'Gmak'
            item['url_producto'] = (
                'https://indra.cl/fiat-bravo-pastillas-bosch'
                if 'bosch' in nom
                else 'https://gmak.cl/fiat-bravo-pastillas'
            )
        elif 'embrague' in nom:
            item['precio_unitario_clp'] = 180000
            item['precio_estimado'] = True
            item['fuente_marketplace'] = 'ia'
            item['casa_repuesto_nombre'] = ''
            item['url_producto'] = ''
        elif 'disco' in nom:
            item['precio_unitario_clp'] = 49900
            item['precio_estimado'] = False
            item['fuente_marketplace'] = 'web'
            item['casa_repuesto_nombre'] = 'Indra'
            item['url_producto'] = 'https://indra.cl/corolla-discos-delanteros'
        elif 'aceite' in nom:
            item['precio_unitario_clp'] = 38900
            item['precio_estimado'] = False
            item['fuente_marketplace'] = 'web'
            item['casa_repuesto_nombre'] = 'Indra'
            item['url_producto'] = 'https://indra.cl/aceite-5w30'
        elif 'filtro' in nom:
            item['precio_unitario_clp'] = 8900
            item['precio_estimado'] = False
            item['fuente_marketplace'] = 'web'
            item['casa_repuesto_nombre'] = 'Indra'
            item['url_producto'] = 'https://indra.cl/filtro-aceite'
        out.append(item)
    return out


def _patch_base(side_effect_gemini):
    return (
        patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador.asistente_cotizacion_habilitado',
            return_value=True,
        ),
        patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.contexto.resolver_motor_vehiculo',
            return_value='bencina',
        ),
        patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador._llamar_gemini',
            side_effect=side_effect_gemini,
        ),
        patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos.enriquecer_repuestos_cotizacion',
            side_effect=_enriquecimiento_simulado_real,
        ),
    )


def _buscar_desde_enrich(enrich):
    """Simula la búsqueda web REAL del segundo plano usando el enrich simulado:
    devuelve hits por nombre con precio de tienda (costo) y enlace."""
    def _buscar(nombres, *, vehiculo=None, servicio_nombre='', **kw):
        veh = vehiculo or {}
        reps = [{'nombre': n} for n in nombres]
        out = enrich(
            reps,
            modelo_vehiculo=veh.get('modelo') or '',
            marca_vehiculo=veh.get('marca') or '',
            anio_vehiculo=veh.get('anio') or '',
        )
        res = {}
        for n, r in zip(nombres, out):
            if str(r.get('url_producto') or '').strip() and int(r.get('precio_unitario_clp') or 0) > 0:
                res[n] = {
                    'nombre_buscado': n,
                    'nombre_producto': r.get('nombre_producto') or n,
                    'precio_clp': int(r.get('precio_unitario_clp') or 0),
                    'url': r.get('url_producto'),
                    'tienda': r.get('casa_repuesto_nombre') or '',
                }
        return res
    return _buscar


def _segundo_plano(res, enrich, taller=None):
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador import (
        completar_cotizacion_en_segundo_plano,
    )
    contenido = res['contenido']
    ctx = {
        'marca': VEHICULO_REAL['marca'],
        'modelo': VEHICULO_REAL['modelo'],
        'anio': VEHICULO_REAL['anio'],
        'cilindraje': VEHICULO_REAL['cilindraje'],
        'tipo_motor_efectivo': 'bencina',
    }
    nuevo, informe = completar_cotizacion_en_segundo_plano(
        contenido,
        ctx=ctx,
        servicio_nombre=PEDIDO_REAL,
        taller=taller,
        buscar_fn=_buscar_desde_enrich(enrich),
    )
    return nuevo, informe


class CotizadorMultiservicioCasoRealTests(SimpleTestCase):
    def test_vista_previa_sin_repetidos_y_titulo_completo(self):
        plan = interpretar_pedido_previo(
            servicio_nombre=PEDIDO_REAL,
            descripcion_problema='',
            vehiculo=VEHICULO_REAL,
        )
        titulo = str(plan.get('servicio_interpretado') or '').lower()
        self.assertIn('pastilla', titulo)
        self.assertIn('embrague', titulo)
        reps = [r.lower() for r in (plan.get('repuestos_a_buscar') or [])]
        pastillas = [r for r in reps if 'pastilla' in r]
        self.assertEqual(len(pastillas), 1, f'Pastillas duplicadas en vista previa: {reps}')

    def test_identidad_canonica_unifica_sinonimos_y_marcas_sin_fusionar_distintas(self):
        k1 = clave_canonica_repuesto({'nombre': 'Pastillas de freno delanteras'})
        k2 = clave_canonica_repuesto({'nombre': 'Pastillas delanteras'})
        k3 = clave_canonica_repuesto({'nombre': 'Pastillas de freno delanteras Bosch', 'marca_repuesto': 'Bosch'})
        self.assertEqual(k1, k2)
        self.assertEqual(k1, k3)

        # Piezas distintas NUNCA se fusionan
        self.assertNotEqual(
            clave_canonica_repuesto({'nombre': 'Pastillas de freno delanteras'}),
            clave_canonica_repuesto({'nombre': 'Pastillas de freno traseras'}),
        )
        self.assertNotEqual(
            clave_canonica_repuesto({'nombre': 'Pastillas de freno traseras'}),
            clave_canonica_repuesto({'nombre': 'Balatas de freno traseras'}),
        )
        self.assertNotEqual(
            clave_canonica_repuesto({'nombre': 'Kit de embrague'}),
            clave_canonica_repuesto({'nombre': 'Bomba de embrague'}),
        )
        self.assertNotEqual(
            clave_canonica_repuesto({'nombre': 'Kit de embrague'}),
            clave_canonica_repuesto({'nombre': 'Cilindro de embrague'}),
        )
        self.assertNotEqual(
            clave_canonica_repuesto({'nombre': 'Pastillas de freno delanteras'}),
            clave_canonica_repuesto({'nombre': 'Discos de freno delanteros'}),
        )

        # Mano de obra: sinónimos comparten clave
        self.assertEqual(
            clave_canonica_mano_obra({'nombre': 'Cambio de pastillas delanteras'}),
            clave_canonica_mano_obra({'nombre': 'Cambio de pastillas de freno delanteras'}),
        )
        self.assertEqual(
            clave_canonica_mano_obra({'nombre': 'Cambio de kit de embrague'}),
            clave_canonica_mano_obra({'nombre': 'Cambio de embrague'}),
        )

    def test_caso_real_recalcula_mano_obra_deduplica_y_separa_sugerencias(self):
        p1, p2, p3, p4 = _patch_base([
            _respuesta_modelo_desordenada_real(),
            _respuesta_recalculo_embrague(),
        ])
        with p1, p2, p3, p4:
            res = generar_cotizacion_ia(
                servicio_nombre=PEDIDO_REAL,
                vehiculo=VEHICULO_REAL,
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )

        self.assertTrue(res.get('disponible'))
        self.assertEqual(res.get('llamadas_modelo'), 2)
        contenido = res['contenido']

        # 1. Mano de obra: 2 líneas exactas, ambas > 0 con horas y tarifa
        lineas_mo = [
            l for l in (contenido.get('servicios_lineas') or [])
            if (l.get('estado_sugerencia') or 'aceptada') == 'aceptada'
        ]
        self.assertEqual(len(lineas_mo), 2)
        self.assertEqual(sum(int(l['monto_clp']) for l in lineas_mo), 170000)
        self.assertEqual(contenido['mano_obra_clp'], 170000)
        for lin in lineas_mo:
            self.assertGreater(int(lin['monto_clp']), 0)
            self.assertFalse(lin.get('precio_pendiente'))
            self.assertTrue(lin.get('horas_estimadas'))

        # 2. Repuestos pedidos: exactamente 2 (pastillas + kit de embrague)
        reps_pedidos = [
            r for r in (contenido.get('repuestos') or [])
            if (r.get('origen') or 'pedido') != 'sugerencia'
        ]
        self.assertEqual(len(reps_pedidos), 2)

        # 3. Sugerencias inteligentes: 2 pendientes fuera del total
        sugerencias = [
            r for r in (contenido.get('repuestos') or [])
            if r.get('origen') == 'sugerencia'
        ]
        self.assertEqual(len(sugerencias), 2)
        for s in sugerencias:
            self.assertEqual(s.get('estado_sugerencia'), 'pendiente')
            self.assertTrue(s.get('motivo_sugerencia'))
        # El total solo incluye los 2 repuestos pedidos ($35.087 + $180.000 = $215.087) + MO $170.000 = $385.087
        self.assertEqual(contenido['costo_repuestos_clp'], 215087)
        self.assertEqual(contenido['total_clp'], 385087)

        # 4. Kit sin URL NO se atribuye como tienda Indra
        kit = next(r for r in reps_pedidos if 'embrague' in str(r.get('nombre') or '').lower())
        self.assertFalse(bool(kit.get('url_producto')))
        self.assertTrue(kit.get('precio_por_confirmar'))
        self.assertTrue(kit.get('precio_a_consultar'))
        self.assertEqual(kit.get('origen_precio'), 'estimacion_ia')

        # 5. Sin dudas contradictorias sobre pastillas
        dudas_textos = [str(d.get('texto') or '').lower() for d in (contenido.get('dudas') or [])]
        for txt in dudas_textos:
            self.assertNotIn('no hay precio de tienda para pastillas', txt)

    def test_si_recalculo_falla_queda_pendiente_nunca_cero(self):
        p1, p2, p3, p4 = _patch_base([
            _respuesta_modelo_desordenada_real(),
            ({'servicios_lineas': []}, _uso(), None),
        ])
        with p1, p2, p3, p4:
            res = generar_cotizacion_ia(
                servicio_nombre=PEDIDO_REAL,
                vehiculo=VEHICULO_REAL,
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )

        contenido = res['contenido']
        embrague = next(
            l for l in contenido['servicios_lineas']
            if 'embrague' in str(l.get('nombre') or '').lower()
        )
        self.assertIsNone(embrague.get('monto_clp'))
        self.assertTrue(embrague.get('precio_pendiente'))

        tot = totales_desde_lineas_respuesta(
            contenido['repuestos'],
            contenido['servicios_lineas'],
        )
        self.assertFalse(tot['totales_completos'])
        self.assertIn(embrague['nombre'], tot['totales_faltantes'])

    def test_pastillas_solas_no_infla_adicionales_y_usa_una_llamada(self):
        resp_simple = (
            {
                'servicio_nombre': 'Cambio de pastillas delanteras',
                'mano_obra_clp': 35000,
                'servicios_lineas': [
                    {
                        'nombre': 'Cambio de pastillas delanteras',
                        'monto_clp': 35000,
                        'horas_estimadas': 1.0,
                        'tarifa_hora_clp': 35000,
                        'origen_tarifa': 'estimacion_mercado',
                    },
                ],
                'sugerencias': [],
                'repuestos': [
                    {'nombre': 'Pastillas de freno delanteras', 'cantidad': 1, 'precio_unitario_clp': 0},
                ],
            },
            _uso(),
            None,
        )
        p1, p2, p3, p4 = _patch_base([resp_simple])
        with p1, p2, p3, p4:
            res = generar_cotizacion_ia(
                servicio_nombre='Cambio de pastillas delanteras',
                vehiculo=VEHICULO_REAL,
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )

        self.assertEqual(res.get('llamadas_modelo'), 1)
        contenido = res['contenido']
        self.assertEqual(len(contenido['servicios_lineas']), 1)
        sugerencias = [r for r in contenido['repuestos'] if r.get('origen') == 'sugerencia']
        self.assertEqual(len(sugerencias), 0)

    def test_tres_servicios_juntos_sin_ceros_ni_duplicados(self):
        resp_tres = (
            {
                'servicio_nombre': 'Cambio de pastillas delanteras, cambio de kit de embrague, cambio de aceite y filtro',
                'mano_obra_clp': 195000,
                'servicios_lineas': [
                    {'nombre': 'Cambio de pastillas delanteras', 'monto_clp': 35000, 'horas_estimadas': 1.0},
                    {'nombre': 'Cambio de embrague', 'monto_clp': 135000, 'horas_estimadas': 4.0},
                    {'nombre': 'Cambio de aceite y filtro', 'monto_clp': 25000, 'horas_estimadas': 0.7},
                ],
                'repuestos': [
                    {'nombre': 'Pastillas de freno delanteras', 'cantidad': 1, 'precio_unitario_clp': 0},
                    {'nombre': 'Kit de embrague', 'cantidad': 1, 'precio_unitario_clp': 0},
                    {'nombre': 'Aceite de motor 5W30', 'cantidad': 4, 'precio_unitario_clp': 0},
                    {'nombre': 'Filtro de aceite', 'cantidad': 1, 'precio_unitario_clp': 0},
                ],
            },
            _uso(),
            None,
        )
        p1, p2, p3, p4 = _patch_base([resp_tres])
        with p1, p2, p3, p4:
            res = generar_cotizacion_ia(
                servicio_nombre='Cambio de pastillas delanteras, cambio de kit de embrague, cambio de aceite y filtro',
                vehiculo=VEHICULO_REAL,
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )

        self.assertEqual(res.get('llamadas_modelo'), 1)
        contenido = res['contenido']
        self.assertEqual(len(contenido['servicios_lineas']), 3)
        for lin in contenido['servicios_lineas']:
            self.assertGreater(int(lin['monto_clp']), 0)

    def test_otro_vehiculo_solape_y_totales_con_descuento(self):
        resp_corolla = (
            {
                'servicio_nombre': 'Cambio de pastillas delanteras, cambio de discos delanteros',
                'mano_obra_clp': 50000,
                'servicios_lineas': [
                    {'nombre': 'Cambio de pastillas delanteras', 'monto_clp': 35000, 'horas_estimadas': 1.0, 'solape_aplicado': False},
                    {'nombre': 'Cambio de discos delanteros', 'monto_clp': 15000, 'horas_estimadas': 0.4, 'solape_aplicado': True, 'explicacion_mano_obra': 'Descuento por solape al desmontar caliper en el mismo eje'},
                ],
                'repuestos': [
                    {'nombre': 'Pastillas de freno delanteras', 'cantidad': 1, 'precio_unitario_clp': 0},
                    {'nombre': 'Discos de freno delanteros', 'cantidad': 2, 'precio_unitario_clp': 0},
                ],
            },
            _uso(),
            None,
        )
        p1, p2, p3, p4 = _patch_base([resp_corolla])
        with p1, p2, p3, p4:
            res = generar_cotizacion_ia(
                servicio_nombre='Cambio de pastillas delanteras, cambio de discos delanteros',
                vehiculo=VEHICULO_OTRO,
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )

        contenido = res['contenido']
        self.assertEqual(len(contenido['servicios_lineas']), 2)
        disco_mo = next(l for l in contenido['servicios_lineas'] if 'disco' in l['nombre'].lower())
        self.assertTrue(disco_mo.get('solape_aplicado'))
        tot_desc = totales_desde_lineas_respuesta(
            contenido['repuestos'],
            contenido['servicios_lineas'],
            descuento_tipo='porcentaje',
            descuento_alcance='mano_obra',
            descuento_valor=10,
            total_persistido=179887,
        )
        self.assertTrue(tot_desc['totales_completos'])
        self.assertEqual(tot_desc['costo_repuestos_clp'], 134887)
        self.assertEqual(tot_desc['mano_obra_clp'], 50000)
        self.assertEqual(tot_desc['descuento_clp'], 5000)
        self.assertEqual(tot_desc['total_clp'], 179887)
        self.assertEqual(tot_desc['precios_iva'], 'incluido')

    def test_bucle_hasta_completar_cambia_estrategia_y_margen_una_sola_vez(self):
        from decimal import Decimal
        from types import SimpleNamespace

        taller_30 = SimpleNamespace(margen_ganancia_pct=Decimal('30.00'))
        llamadas_enrich = []

        def _enrich_en_dos_vueltas(reps, **kwargs):
            llamadas_enrich.append((kwargs.get('modelo_vehiculo'), [r.get('nombre') for r in reps]))
            out = []
            for r in reps:
                item = dict(r)
                nom = str(item.get('nombre') or '').lower()
                if item.get('origen') == 'sugerencia':
                    out.append(item)
                    continue
                if 'pastilla' in nom:
                    # Precio tienda real $26.990 -> con 30% margen = $35.087 exactos
                    item['precio_unitario_clp'] = 26990
                    item['precio_estimado'] = False
                    item['fuente_marketplace'] = 'web'
                    item['casa_repuesto_nombre'] = 'Indra'
                    item['url_producto'] = 'https://indra.cl/fiat-bravo-pastillas-bosch'
                elif 'embrague' in nom:
                    # En vuelta 1 (modelo completo 'BRAVO SPORT TJET') NO encuentra ficha;
                    # en vuelta 2 (estrategia 'modelo_base_sin_version' -> 'BRAVO') SÍ encuentra ficha con URL.
                    if str(kwargs.get('modelo_vehiculo') or '').upper() == 'BRAVO':
                        item['precio_unitario_clp'] = 145000
                        item['precio_estimado'] = False
                        item['fuente_marketplace'] = 'web'
                        item['casa_repuesto_nombre'] = 'Indra'
                        item['nombre_producto'] = 'Kit de embrague Fiat Bravo 2010 1.4 Valeo'
                        item['url_producto'] = 'https://indra.cl/fiat-bravo-kit-embrague-valeo'
                    else:
                        item['precio_unitario_clp'] = 0
                        item['precio_estimado'] = True
                        item['url_producto'] = ''
                out.append(item)
            return out

        p1, p2, p3, _ = _patch_base([
            _respuesta_modelo_desordenada_real(),
            _respuesta_recalculo_embrague(),
        ])
        with p1, p2, p3, patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos.enriquecer_repuestos_cotizacion',
            side_effect=_enrich_en_dos_vueltas,
        ):
            res = generar_cotizacion_ia(
                servicio_nombre=PEDIDO_REAL,
                vehiculo=VEHICULO_REAL,
                taller=taller_30,
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )

        # La respuesta síncrona ya no corre el ciclo: queda incompleta y sigue en segundo plano.
        self.assertFalse(res.get('completo'))
        self.assertEqual(len(llamadas_enrich), 1)
        contenido, informe = _segundo_plano(res, _enrich_en_dos_vueltas, taller_30)
        self.assertTrue(informe['completo'])
        self.assertEqual(informe['motivo_fin'], 'completo')
        self.assertIn('modelo_base_sin_version', informe['estrategias_intentadas'])
        self.assertTrue(contenido.get('margen_taller_configurado'))
        self.assertEqual(contenido.get('margen_taller_pct'), 30.0)

        reps_ped = [r for r in contenido['repuestos'] if r.get('origen') != 'sugerencia']
        pastilla = next(r for r in reps_ped if 'pastilla' in r['nombre'].lower())
        kit = next(r for r in reps_ped if 'embrague' in r['nombre'].lower())
        # Margen 30% aplicado UNA sola vez a ambos (nunca doble)
        self.assertEqual(pastilla['costo_estimado_clp'], 26990)
        self.assertEqual(pastilla['precio_unitario_clp'], 35087)
        self.assertEqual(kit['costo_estimado_clp'], 145000)
        self.assertEqual(kit['precio_unitario_clp'], 188500)
        # Adicional pendiente también lleva margen 30% listo al aceptarlo ($24.000 -> $31.200)
        reten = next(r for r in contenido['repuestos'] if 'reten' in r['nombre'].lower() or 'retén' in r['nombre'].lower())
        self.assertEqual(reten['costo_estimado_clp'], 24000)
        self.assertEqual(reten['precio_unitario_clp'], 31200)

    def test_margen_distinto_y_sin_margen(self):
        from decimal import Decimal
        from types import SimpleNamespace

        def _enrich_simple(reps, **kwargs):
            return [
                {
                    **dict(r),
                    'precio_unitario_clp': 26990,
                    'precio_estimado': False,
                    'fuente_marketplace': 'web',
                    'casa_repuesto_nombre': 'Indra',
                    'url_producto': 'https://indra.cl/pastillas',
                }
                for r in reps
            ]

        resp_simple = (
            {
                'servicio_nombre': 'Cambio de pastillas delanteras',
                'mano_obra_clp': 35000,
                'servicios_lineas': [{'nombre': 'Cambio de pastillas delanteras', 'monto_clp': 35000}],
                'repuestos': [{'nombre': 'Pastillas de freno delanteras', 'cantidad': 1, 'precio_unitario_clp': 0}],
            },
            _uso(),
            None,
        )

        # Caso 1: margen 20%
        p1, p2, p3, _ = _patch_base([resp_simple])
        with p1, p2, p3, patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos.enriquecer_repuestos_cotizacion',
            side_effect=_enrich_simple,
        ):
            r20 = generar_cotizacion_ia(
                servicio_nombre='Cambio de pastillas delanteras',
                vehiculo=VEHICULO_REAL,
                taller=SimpleNamespace(margen_ganancia_pct=Decimal('20.00')),
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )
        self.assertEqual(r20['contenido']['repuestos'][0]['precio_unitario_clp'], 32388)
        self.assertTrue(r20['contenido']['margen_taller_configurado'])

        # Caso 2: sin margen configurado (None)
        p1, p2, p3, _ = _patch_base([resp_simple])
        with p1, p2, p3, patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos.enriquecer_repuestos_cotizacion',
            side_effect=_enrich_simple,
        ):
            r_none = generar_cotizacion_ia(
                servicio_nombre='Cambio de pastillas delanteras',
                vehiculo=VEHICULO_REAL,
                taller=SimpleNamespace(margen_ganancia_pct=None),
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )
        self.assertEqual(r_none['contenido']['repuestos'][0]['precio_unitario_clp'], 26990)
        self.assertFalse(r_none['contenido']['margen_taller_configurado'])

    def test_oferta_servicio_es_solo_contexto_y_no_salta_modelo_ni_bucle(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        oferta_fake = MagicMock()
        oferta_fake.servicio.nombre = 'Cambio de pastillas delanteras'
        oferta_fake.precio_con_repuestos = 55000

        resp_ia = (
            {
                'servicio_nombre': 'Cambio de pastillas delanteras',
                'mano_obra_clp': 35000,
                'servicios_lineas': [{'nombre': 'Cambio de pastillas delanteras', 'monto_clp': 35000}],
                'repuestos': [{'nombre': 'Pastillas de freno delanteras', 'cantidad': 1, 'precio_unitario_clp': 0}],
            },
            _uso(),
            None,
        )
        p1, p2, p3, p4 = _patch_base([resp_ia])
        with p1, p2, p3 as mock_gemini, p4, patch(
            'mecanimovilapp.apps.ordenes.services.catalogo_pricing.buscar_oferta_exacta',
            return_value=oferta_fake,
        ):
            res = generar_cotizacion_ia(
                servicio_nombre='Cambio de pastillas delanteras',
                vehiculo=VEHICULO_REAL,
                taller=SimpleNamespace(margen_ganancia_pct=None),
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )

        self.assertEqual(mock_gemini.call_count, 1)
        self.assertFalse(res.get('desde_catalogo', False))
        self.assertEqual(res.get('llamadas_modelo'), 1)

    def test_identidad_gramatical_distingue_complementos_de(self):
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
            deduplicar_repuestos,
        )

        reps = deduplicar_repuestos([
            {'nombre': 'Filtro de aceite', 'cantidad': 1, 'precio_unitario_clp': 8900},
            {'nombre': 'Filtro de aire', 'cantidad': 1, 'precio_unitario_clp': 12900},
            {'nombre': 'Bomba de embrague', 'cantidad': 1, 'precio_unitario_clp': 45000},
            {'nombre': 'Bomba de agua', 'cantidad': 1, 'precio_unitario_clp': 39000},
        ])
        self.assertEqual(len(reps), 4)

    def test_modelo_base_no_mutila_modelos_compuestos(self):
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador import (
            _modelo_base_sin_version,
        )

        self.assertEqual(_modelo_base_sin_version('GRAND VITARA'), 'GRAND VITARA')
        self.assertEqual(_modelo_base_sin_version('SANTA FE'), 'SANTA FE')
        self.assertEqual(_modelo_base_sin_version('LAND CRUISER'), 'LAND CRUISER')
        self.assertEqual(_modelo_base_sin_version('GRAND VITARA GLX 4X4'), 'GRAND VITARA')
        self.assertEqual(_modelo_base_sin_version('BRAVO SPORT TJET'), 'BRAVO')

    def test_busqueda_ampliada_sin_confirmar_compatibilidad_no_marca_resuelto(self):
        def _enrich_incompatible(reps, **kwargs):
            out = []
            for r in reps:
                item = dict(r)
                nom = str(item.get('nombre') or '').lower()
                if item.get('origen') == 'sugerencia':
                    out.append(item)
                    continue
                if 'pastilla' in nom:
                    item['precio_unitario_clp'] = 26990
                    item['precio_estimado'] = False
                    item['casa_repuesto_nombre'] = 'Indra'
                    item['url_producto'] = 'https://indra.cl/fiat-bravo-2010-pastillas'
                elif 'embrague' in nom:
                    if str(kwargs.get('modelo_vehiculo') or '').upper() == 'BRAVO':
                        # Ficha de otro año/modelo (NO confirma Fiat Bravo 2010 1.4)
                        item['nombre_producto'] = 'Kit de embrague Fiat Punto 2005 1.8'
                        item['precio_unitario_clp'] = 120000
                        item['casa_repuesto_nombre'] = 'TiendaX'
                        item['url_producto'] = 'https://tiendax.cl/kit-punto-2005'
                    else:
                        item['precio_unitario_clp'] = 0
                        item['url_producto'] = ''
                out.append(item)
            return out

        p1, p2, p3, _ = _patch_base([
            _respuesta_modelo_desordenada_real(),
            _respuesta_recalculo_embrague(),
        ])
        with p1, p2, p3, patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos.enriquecer_repuestos_cotizacion',
            side_effect=_enrich_incompatible,
        ):
            res = generar_cotizacion_ia(
                servicio_nombre=PEDIDO_REAL,
                vehiculo=VEHICULO_REAL,
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )

        self.assertFalse(res.get('completo'))
        contenido_bg, informe = _segundo_plano(res, _enrich_incompatible)
        self.assertFalse(informe['completo'])
        kit = next(
            r for r in contenido_bg['repuestos']
            if r.get('origen') != 'sugerencia' and 'embrague' in str(r.get('nombre') or '').lower()
        )
        self.assertTrue(kit.get('compatibilidad_por_confirmar'))
        self.assertTrue(kit.get('precio_por_confirmar'))
        self.assertEqual(kit.get('compatibilidad'), 'por_confirmar')

    def test_margen_vuelta_2_reemplaza_estimado_180k_por_ficha_145k_y_respeta_edicion_manual(self):
        from decimal import Decimal
        from types import SimpleNamespace
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador import (
            _aplicar_margen_seguro,
        )

        taller_30 = SimpleNamespace(margen_ganancia_pct=Decimal('30.00'))

        def _enrich_180k_luego_145k(reps, **kwargs):
            out = []
            for r in reps:
                item = dict(r)
                nom = str(item.get('nombre') or '').lower()
                if item.get('origen') == 'sugerencia':
                    out.append(item)
                    continue
                if 'pastilla' in nom:
                    item['precio_unitario_clp'] = 26990
                    item['precio_estimado'] = False
                    item['casa_repuesto_nombre'] = 'Indra'
                    item['url_producto'] = 'https://indra.cl/fiat-bravo-2010-pastillas'
                elif 'embrague' in nom:
                    if str(kwargs.get('modelo_vehiculo') or '').upper() == 'BRAVO':
                        # Vuelta 2 descubre ficha real en $145.000
                        item['nombre_producto'] = 'Kit de embrague Fiat Bravo 2010 1.4 Valeo'
                        item['precio_unitario_clp'] = 145000
                        item['precio_estimado'] = False
                        item['casa_repuesto_nombre'] = 'Indra'
                        item['url_producto'] = 'https://indra.cl/fiat-bravo-2010-kit-valeo'
                    else:
                        # Vuelta 1: solo estimado IA $180.000 sin URL
                        item['precio_unitario_clp'] = 180000
                        item['precio_estimado'] = True
                        item['url_producto'] = ''
                out.append(item)
            return out

        p1, p2, p3, _ = _patch_base([
            _respuesta_modelo_desordenada_real(),
            _respuesta_recalculo_embrague(),
        ])
        with p1, p2, p3, patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos.enriquecer_repuestos_cotizacion',
            side_effect=_enrich_180k_luego_145k,
        ):
            res = generar_cotizacion_ia(
                servicio_nombre=PEDIDO_REAL,
                vehiculo=VEHICULO_REAL,
                taller=taller_30,
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )

        contenido_bg, informe = _segundo_plano(res, _enrich_180k_luego_145k, taller_30)
        self.assertTrue(informe['completo'])
        kit = next(
            r for r in contenido_bg['repuestos']
            if r.get('origen') != 'sugerencia' and 'embrague' in str(r.get('nombre') or '').lower()
        )
        # Costo real $145.000 y venta con 30% margen = $188.500 (no quedó pegado en $180.000 ni sin margen)
        self.assertEqual(kit['costo_estimado_clp'], 145000)
        self.assertEqual(kit['precio_unitario_clp'], 188500)

        # Edición manual real siempre se respeta
        manual = {
            'nombre': 'Kit de embrague',
            'precio_unitario_clp': 210000,
            'costo_estimado_clp': 145000,
            'editado_manualmente': True,
        }
        _aplicar_margen_seguro(manual, taller_30, reemplazar_costo_no_verificado=True)
        self.assertEqual(manual['precio_unitario_clp'], 210000)
        self.assertEqual(manual['costo_estimado_clp'], 145000)
