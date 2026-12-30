"""Tests completos del flujo del cotizador: orden, deduplicación, sin precio, explicación, plan y dictado."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings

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


class DeduplicacionPorDetalleTests(SimpleTestCase):
    """Casos que la clave por palabras podía fusionar o separar mal."""

    @staticmethod
    def _l(nombre, cantidad=1, precio=10000):
        return {'nombre': nombre, 'cantidad': cantidad, 'precio_unitario_clp': precio, 'origen': 'pedido'}

    def _nombres(self, *nombres):
        return sorted((r['nombre'], r['cantidad']) for r in deduplicar_repuestos([self._l(n) for n in nombres]))

    def test_kit_de_embrague_y_embrague_se_fusionan(self):
        out = deduplicar_repuestos([self._l('kit de embrague'), self._l('embrague')])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['nombre'], 'kit de embrague')

    def test_disco_de_freno_y_pastillas_de_freno_quedan_separados(self):
        self.assertEqual(len(deduplicar_repuestos([self._l('disco de freno'), self._l('pastillas de freno')])), 2)

    def test_piezas_distintas_del_embrague_no_se_fusionan(self):
        for otro in ('bomba de embrague', 'cilindro de embrague', 'disco de embrague'):
            with self.subTest(otro=otro):
                self.assertEqual(len(deduplicar_repuestos([self._l('kit de embrague'), self._l(otro)])), 2)
                self.assertEqual(len(deduplicar_repuestos([self._l('embrague'), self._l(otro)])), 2)

    def test_aceite_con_y_sin_viscosidad_se_fusiona_con_nombre_detallado(self):
        out = deduplicar_repuestos([self._l('aceite de motor 5W30'), self._l('aceite de motor')])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['nombre'], 'aceite de motor 5W30')

    def test_viscosidades_distintas_no_se_fusionan(self):
        self.assertEqual(len(deduplicar_repuestos([self._l('aceite de motor 5W30'), self._l('aceite de motor 10W40')])), 2)

    def test_generico_ambiguo_entre_dos_viscosidades_queda_separado(self):
        out = deduplicar_repuestos([
            self._l('aceite de motor'), self._l('aceite de motor 5W30'), self._l('aceite de motor 10W40'),
        ])
        self.assertEqual(len(out), 3)

    def test_pieza_sin_eje_y_misma_pieza_con_eje_se_fusionan(self):
        out = deduplicar_repuestos([self._l('pastillas de freno'), self._l('pastillas de freno delanteras')])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['nombre'], 'pastillas de freno delanteras')

    def test_pieza_sin_eje_ambigua_entre_delantero_y_trasero_queda_separada(self):
        out = deduplicar_repuestos([
            self._l('pastillas de freno'),
            self._l('pastillas de freno delanteras'),
            self._l('pastillas de freno traseras'),
        ])
        self.assertEqual(len(out), 3)

    def test_ejes_opuestos_no_se_fusionan(self):
        self.assertEqual(
            len(deduplicar_repuestos([self._l('pastillas de freno delanteras'), self._l('pastillas de freno traseras')])),
            2,
        )

    def test_cantidad_dos_legitima_no_pierde_unidades(self):
        out = deduplicar_repuestos([self._l('pastillas de freno delanteras', cantidad=2)])
        self.assertEqual(out[0]['cantidad'], 2)
        out = deduplicar_repuestos([
            self._l('pastillas de freno delanteras', cantidad=2),
            self._l('Juego de pastillas de frenos delanteras', cantidad=1),
        ])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['cantidad'], 2)
        out = deduplicar_repuestos([
            self._l('pastillas de freno', cantidad=2),
            self._l('pastillas de freno delanteras', cantidad=1),
        ])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['cantidad'], 2)

    def test_plural_singular_en_explicacion_sin_precio(self):
        def resumen(n):
            cot = SimpleNamespace(
                servicio_nombre='Cambio de embrague', descripcion_problema='', modalidad='taller',
                mano_obra_clp=10000, costo_repuestos_clp=0, total_clp=10000, metadata={},
                mano_obra_lineas=[], vehiculo_marca='Fiat', vehiculo_modelo='Bravo', vehiculo_anio=2010,
                repuestos=[
                    {'id': f'r{i}', 'nombre': f'Pieza {chr(97 + i)}', 'cantidad': 1, 'precio_unitario_clp': 0,
                     'origen': 'pedido', 'estado_sugerencia': 'aceptada'}
                    for i in range(n)
                ],
            )
            return construir_explicacion_cotizacion(cot)['resumen']
        self.assertIn('1 repuesto no tuvo precio', resumen(1))
        self.assertNotIn('repuesto(s)', resumen(1))
        self.assertIn('2 repuestos no tuvieron precio', resumen(2))


class TranscripcionEndpointTests(TestCase):
    url = '/api/ordenes/cotizaciones-canal/transcribir-audio/'

    def setUp(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from mecanimovilapp.apps.usuarios.models import Taller
        User = get_user_model()
        self.user = User.objects.create_user(username='taller_dictado', email='dictado@test.cl', password='pass123456')
        self.taller = Taller.objects.create(
            usuario=self.user, nombre='Taller Dictado Test', telefono='912345678', estado_verificacion='aprobado',
        )
        self.cliente_user = User.objects.create_user(username='cliente_dictado', email='cli@test.cl', password='pass123456')
        self.client = APIClient()

    def _audio(self, contenido=b'RIFFfakeaudio', nombre='dictado.webm'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return SimpleUploadedFile(nombre, contenido, content_type='audio/webm')

    def test_sin_sesion_rechaza(self):
        resp = self.client.post(self.url, {'audio': self._audio()}, format='multipart')
        self.assertIn(resp.status_code, (401, 403))

    def test_usuario_sin_taller_rechaza(self):
        self.client.force_authenticate(user=self.cliente_user)
        resp = self.client.post(self.url, {'audio': self._audio()}, format='multipart')
        self.assertEqual(resp.status_code, 403)

    @patch('mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan.transcribir_audio_cotizacion')
    def test_audio_mayor_a_5mb_rechaza_sin_llamar_al_modelo(self, mock_t):
        self.client.force_authenticate(user=self.user)
        resp = self.client.post(self.url, {'audio': self._audio(b'0' * (5 * 1024 * 1024 + 1))}, format='multipart')
        self.assertEqual(resp.status_code, 400)
        mock_t.assert_not_called()

    @override_settings(GEMINI_API_KEY='test-key')
    @patch('mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan.requests.post')
    def test_taller_transcribe_y_no_guarda_audio(self, mock_post):
        from django.core.files.storage import default_storage
        resp_m = MagicMock(status_code=200)
        resp_m.json.return_value = {'candidates': [{'content': {'parts': [{'text': 'pastillas delanteras'}]}}]}
        mock_post.return_value = resp_m
        self.client.force_authenticate(user=self.user)
        with patch.object(default_storage, 'save') as mock_save:
            resp = self.client.post(self.url, {'audio': self._audio()}, format='multipart')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data['texto'], 'pastillas delanteras')
        mock_save.assert_not_called()

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'throttle-dictado'}})
    def test_limite_de_frecuencia_por_usuario(self):
        from django.conf import settings as dj_settings
        from django.core.cache import cache
        from mecanimovilapp.apps.ordenes.views_cotizacion_canal import TranscripcionCotizacionThrottle
        self.assertIn('transcripcion_cotizacion', dj_settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'])
        cache.clear()
        self.client.force_authenticate(user=self.user)
        with patch.object(TranscripcionCotizacionThrottle, 'get_rate', return_value='2/minute'), \
                patch(
                    'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan.transcribir_audio_cotizacion',
                    return_value={'disponible': True, 'texto': 'ok', 'error': ''},
                ):
            codigos = [
                self.client.post(self.url, {'audio': self._audio()}, format='multipart').status_code
                for _ in range(3)
            ]
        cache.clear()
        self.assertEqual(codigos[:2], [200, 200])
        self.assertEqual(codigos[2], 429)
