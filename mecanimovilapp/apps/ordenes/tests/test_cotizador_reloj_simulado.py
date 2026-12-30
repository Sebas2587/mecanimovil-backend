"""Medición con reloj simulado (sin red): peor caso síncrono y segundo plano."""
from unittest.mock import patch
from django.test import SimpleTestCase
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion import generador as gen


class Reloj:
    def __init__(self):
        self.t = 0.0
    def __call__(self):
        return self.t


class MedicionRelojSimuladoTests(SimpleTestCase):
    def test_sincrono_peor_caso(self):
        reloj = Reloj()
        llamadas = {'modelo': 0}

        def gemini(*a, **k):
            llamadas['modelo'] += 1
            # peor caso: la llamada consume su timeout completo (45 s) y falla
            reloj.t += 45.0
            return None, {'tokens_entrada': 0, 'tokens_salida': 0, 'modelo': 'x'}, 'timeout'

        def extraccion(*a, **k):
            reloj.t += 15.0  # timeout de lectura existente de la extracción
            raise RuntimeError('timeout extraccion')

        with patch.object(gen.time, 'monotonic', reloj), patch.object(gen, 'asistente_cotizacion_habilitado', return_value=True), patch.object(gen, '_llamar_gemini', side_effect=gemini), patch(
            'mecanimovilapp.apps.agente_ia.services.extraccion_pedido_llm.extraer_pedido_con_llm', side_effect=extraccion,
        ):
            res = gen.generar_cotizacion_ia(
                servicio_nombre='Cambio de pastillas delanteras, cambio de kit de embrague',
                vehiculo={'marca': 'FIAT', 'modelo': 'BRAVO SPORT TJET', 'anio': 2010, 'cilindraje': '1.4'},
                taller=None,
                enriquecer_marketplace=True,
                enriquecer_ml=False,
                usar_web=True,
            )
        print('SYNC_PEOR_CASO_S', reloj.t, 'llamadas_modelo', llamadas['modelo'], 'disponible', res.get('disponible'))
        self.assertLessEqual(reloj.t, 90.0)

    def test_sincrono_con_reintento_mano_obra(self):
        reloj = Reloj()
        llamadas = {'modelo': 0}
        resp = {
            'servicio_nombre': 'Cambio de pastillas delanteras',
            'mano_obra_clp': 35000,
            'servicios_lineas': [{'nombre': 'Cambio de pastillas delanteras', 'monto_clp': 35000}],
            'repuestos': [{'nombre': 'Kit de embrague', 'cantidad': 1, 'precio_unitario_clp': 0}],
        }

        def gemini(*a, **k):
            llamadas['modelo'] += 1
            reloj.t += 45.0
            if llamadas['modelo'] == 1:
                return resp, {'tokens_entrada': 0, 'tokens_salida': 0, 'modelo': 'x'}, None
            return None, {'tokens_entrada': 0, 'tokens_salida': 0, 'modelo': 'x'}, 'timeout'

        with patch.object(gen.time, 'monotonic', reloj), patch.object(gen, 'asistente_cotizacion_habilitado', return_value=True), patch.object(gen, '_llamar_gemini', side_effect=gemini), patch(
            'mecanimovilapp.apps.agente_ia.services.extraccion_pedido_llm.extraer_pedido_con_llm', side_effect=RuntimeError('x'),
        ):
            res = gen.generar_cotizacion_ia(
                servicio_nombre='Cambio de pastillas delanteras, cambio de kit de embrague',
                vehiculo={'marca': 'FIAT', 'modelo': 'BRAVO SPORT TJET', 'anio': 2010, 'cilindraje': '1.4'},
                taller=None, enriquecer_marketplace=True, enriquecer_ml=False, usar_web=True,
            )
        print('SYNC_CON_MO_S', reloj.t, 'llamadas_modelo', llamadas['modelo'])
        self.assertLessEqual(reloj.t, 90.0)

    def test_segundo_plano_peor_caso(self):
        reloj = Reloj()
        busquedas = {'n': 0}
        modelos = {'n': 0}

        def buscar(nombres, **kw):
            busquedas['n'] += 1
            reloj.t += 45.0
            return {}

        def mo(contenido, **kw):
            modelos['n'] += 1
            reloj.t += 45.0
            return contenido, 1

        contenido = {
            'repuestos': [
                {'id': 'r2', 'nombre': 'Kit de embrague', 'cantidad': 1, 'precio_unitario_clp': 180000, 'url_producto': '', 'marca_repuesto': 'Valeo', 'codigo_parte': 'ABC123'},
                {'id': 's1', 'nombre': 'Retén trasero de cigüeñal', 'cantidad': 1, 'precio_unitario_clp': 0, 'origen': 'sugerencia', 'estado_sugerencia': 'pendiente'},
            ],
            'servicios_lineas': [
                {'id': 'mo-2', 'nombre': 'Cambio de embrague', 'monto_clp': None, 'precio_pendiente': True},
            ],
        }
        ctx = {'marca': 'FIAT', 'modelo': 'BRAVO SPORT TJET', 'anio': 2010, 'cilindraje': '1.4'}
        with patch.object(gen.time, 'monotonic', reloj), patch.object(gen, '_completar_mano_obra_faltante', side_effect=mo):
            nuevo, informe = gen.completar_cotizacion_en_segundo_plano(
                contenido, ctx=ctx, servicio_nombre='embrague', taller=None, buscar_fn=buscar,
            )
        print('BG_PEOR_CASO_S', reloj.t, 'busquedas', busquedas['n'], 'modelo', modelos['n'], informe['motivo_fin'], informe['estrategias_intentadas'])
        self.assertIn(informe['motivo_fin'], ('presupuesto', 'estrategias_agotadas'))
