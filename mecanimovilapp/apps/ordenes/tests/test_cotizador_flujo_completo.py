"""Tests completos del flujo del cotizador: orden, deduplicación, sin precio, explicación, plan y dictado."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from mecanimovilapp.apps.ordenes.serializers_cotizacion_canal import (
    GenerarCotizacionIaSerializer,
)
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
    construir_explicacion_cotizacion,
    deduplicar_mano_obra_lineas,
    deduplicar_repuestos,
    interpretar_pedido_previo,
    transcribir_audio_cotizacion,
)
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.normalizar import (
    normalizar_cotizacion_ia,
)
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
    aplicar_pedido_y_sugerencias,
)
from mecanimovilapp.apps.ordenes.services.cotizacion_canal import (
    aplicar_edicion_cotizacion,
)


class CotizadorFlujoCompletoTests(SimpleTestCase):
    def test_generar_ia_permite_cotizar_sin_datos_de_cliente(self):
        for servicio in ('pastillas de frenos delanteras', 'Cambio de embrague'):
            ser = GenerarCotizacionIaSerializer(data={
                'servicio_nombre': servicio,
                'descripcion_problema': servicio,
                'vehiculo': {
                    'patente': 'CJXP98',
                    'marca': 'Fiat',
                    'modelo': 'Bravo Sport T-Jet',
                    'anio': 2010,
                    'cilindraje': '1.4',
                },
            })
            self.assertTrue(ser.is_valid(), f'Debería permitir cotizar sin cliente ({servicio}): {ser.errors}')

    def test_sin_duplicados_pastillas_de_frenos_delanteras(self):
        crudo = {
            'servicio_nombre': 'Cambio de pastillas de freno delanteras',
            'mano_obra_clp': 35000,
            'servicios_lineas': [
                {'nombre': 'Cambio de pastillas de freno delanteras', 'monto_clp': 35000},
                {'nombre': 'Cambio pastillas de frenos delanteras', 'monto_clp': 0},
            ],
            'repuestos': [
                {
                    'nombre': 'Pastillas de freno delanteras',
                    'cantidad': 1,
                    'precio_unitario_clp': 38990,
                    'casa_repuesto_nombre': 'Autoplanet',
                    'url_producto': 'https://www.autoplanet.cl/pastillas-fiat-bravo',
                },
                {
                    'nombre': 'Juego de pastillas de frenos delanteras',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                },
            ],
        }
        norm = normalizar_cotizacion_ia(crudo, {
            'marca': 'Fiat',
            'modelo': 'Bravo Sport T-Jet',
            'anio': 2010,
            'cilindraje': '1.4',
            'servicio_nombre': 'pastillas de frenos delanteras',
        })
        final = aplicar_pedido_y_sugerencias(
            norm,
            servicio_nombre='pastillas de frenos delanteras',
            vehiculo={'marca': 'Fiat', 'modelo': 'Bravo Sport T-Jet', 'anio': 2010},
        )
        reps = [r for r in final['repuestos'] if r.get('origen') != 'sugerencia']
        self.assertEqual(len(reps), 1, f'No debe duplicar pastillas ni agregar línea en $0: {reps}')
        self.assertEqual(reps[0]['precio_unitario_clp'], 38990)
        self.assertEqual(len(final.get('servicios_lineas') or []), 1)

    def test_no_mezcla_piezas_distintas_ni_ejes(self):
        reps = deduplicar_repuestos([
            {'nombre': 'Pastillas de freno delanteras', 'cantidad': 1, 'precio_unitario_clp': 35000},
            {'nombre': 'Pastillas de freno traseras', 'cantidad': 1, 'precio_unitario_clp': 31000},
            {'nombre': 'Balatas de freno traseras', 'cantidad': 1, 'precio_unitario_clp': 29000},
            {'nombre': 'Kit de embrague', 'cantidad': 1, 'precio_unitario_clp': 145000},
            {'nombre': 'Bomba de embrague', 'cantidad': 1, 'precio_unitario_clp': 42000},
            {'nombre': 'Cilindro de embrague', 'cantidad': 1, 'precio_unitario_clp': 38000},
        ])
        self.assertEqual(len(reps), 6)

    def test_deduplica_conservando_precio_y_tienda_y_marca_sin_precio_claro(self):
        reps = deduplicar_repuestos([
            {'nombre': 'Kit embrague', 'cantidad': 1, 'precio_unitario_clp': 0},
            {
                'nombre': 'Kit de embrague',
                'cantidad': 1,
                'precio_unitario_clp': 168990,
                'casa_repuesto_nombre': 'Mundo Repuestos',
                'url_producto': 'https://www.mundorepuestos.cl/kit-embrague-fiat-bravo',
            },
            {'nombre': 'Retén trasero de cigüeñal', 'cantidad': 1, 'precio_unitario_clp': 0},
        ])
        self.assertEqual(len(reps), 2)
        self.assertEqual(reps[0]['precio_unitario_clp'], 168990)
        self.assertEqual(reps[0]['casa_repuesto_nombre'], 'Mundo Repuestos')
        self.assertEqual(reps[1]['precio_unitario_clp'], 0)
        self.assertEqual(reps[1]['certeza'], 'sin_precio')
        self.assertTrue(bool(reps[1]['motivo_sin_precio']))

    def test_interpretar_pedido_previo_fiat_bravo(self):
        veh = {'marca': 'Fiat', 'modelo': 'Bravo Sport T-Jet', 'anio': 2010, 'cilindraje': '1.4'}
        plan_frenos = interpretar_pedido_previo(
            servicio_nombre='pastillas de frenos delanteras',
            vehiculo=veh,
        )
        self.assertTrue(plan_frenos['servicio_interpretado'])
        self.assertTrue(len(plan_frenos['repuestos_a_buscar']) >= 1)
        self.assertTrue(len(plan_frenos['mano_obra_prevista']) >= 1)

        plan_emb = interpretar_pedido_previo(
            servicio_nombre='Cambio de embrague',
            vehiculo=veh,
        )
        self.assertTrue(plan_emb['servicio_interpretado'])
        self.assertTrue(any('embrague' in r.lower() for r in plan_emb['repuestos_a_buscar']))

    def test_construir_explicacion_cotizacion(self):
        cot = SimpleNamespace(
            servicio_nombre='Cambio de pastillas de freno delanteras',
            mano_obra_clp=35000,
            duracion_minutos_estimada=90,
            modalidad='taller',
            metadata={},
            repuestos=[
                {
                    'nombre': 'Pastillas de freno delanteras',
                    'precio_unitario_clp': 38990,
                    'casa_repuesto_nombre': 'Autoplanet',
                    'url_producto': 'https://www.autoplanet.cl/pastillas-fiat-bravo',
                    'origen': 'pedido',
                    'estado_sugerencia': 'aceptada',
                },
                {
                    'nombre': 'Sensor de desgaste',
                    'precio_unitario_clp': 0,
                    'origen': 'pedido',
                    'estado_sugerencia': 'aceptada',
                },
            ],
        )
        exp = construir_explicacion_cotizacion(cot)
        self.assertIn('Autoplanet', exp['resumen'])
        self.assertIn('ingresar a mano', exp['resumen'])
        self.assertIn('1.5 h', exp['mano_obra_detalle'])
        self.assertEqual(exp['origen_precios']['con_tienda'], 1)
        self.assertEqual(exp['origen_precios']['sin_precio'], 1)

    def test_modalidad_domicilio_recalcula_recargo_reversible(self):
        taller = SimpleNamespace(recargo_domicilio_clp=15000)
        cot = SimpleNamespace(
            taller=taller,
            servicio_nombre='Cambio de pastillas',
            descripcion_problema='',
            modalidad='taller',
            direccion_servicio='',
            cliente_nombre='',
            cliente_telefono='',
            notas_internas='',
            politicas_cotizacion='',
            dias_validez=7,
            repuestos=[
                {'id': 'r1', 'nombre': 'Pastillas de freno delanteras', 'cantidad': 1, 'precio_unitario_clp': 38990, 'origen': 'pedido', 'estado_sugerencia': 'aceptada'},
            ],
            mano_obra_clp=35000,
            costo_repuestos_clp=38990,
            descuento_tipo="",
            descuento_alcance="mano_obra",
            descuento_valor=0,
            descuento_clp=0,
            total_clp=73990,
            duracion_minutos_estimada=60,
            es_cotizacion_adicional=False,
            metadata={},
        )
        aplicar_edicion_cotizacion(cot, {'modalidad': 'domicilio', 'direccion_servicio': 'Av. Vicuña Mackenna 7110'})
        self.assertEqual(cot.mano_obra_clp, 50000)
        self.assertEqual(cot.total_clp, 88990)
        self.assertEqual(cot.metadata['recargo_domicilio_aplicado_clp'], 15000)

        aplicar_edicion_cotizacion(cot, {'modalidad': 'taller'})
        self.assertEqual(cot.mano_obra_clp, 35000)
        self.assertEqual(cot.total_clp, 73990)
        self.assertEqual(cot.metadata['recargo_domicilio_aplicado_clp'], 0)

    @override_settings(GEMINI_API_KEY='test-key', AGENTE_IA_MULTIMODAL_MODEL='gemini-2.5-flash')
    @patch('mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan.requests.post')
    def test_transcribir_audio_cotizacion_ok(self, mock_post):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {'candidates': [{'content': {'parts': [{'text': 'Cambio de embrague Fiat Bravo'}]}}]}
        mock_post.return_value = resp
        out = transcribir_audio_cotizacion(b'RIFFfakeaudio', 'audio/mp4')
        self.assertTrue(out['disponible'])
        self.assertEqual(out['texto'], 'Cambio de embrague Fiat Bravo')

    @override_settings(GEMINI_API_KEY='')
    def test_transcribir_audio_sin_api_key_devuelve_error_claro(self):
        out = transcribir_audio_cotizacion(b'RIFFfakeaudio', 'audio/webm')
        self.assertFalse(out['disponible'])
        self.assertTrue(bool(out['error']))
