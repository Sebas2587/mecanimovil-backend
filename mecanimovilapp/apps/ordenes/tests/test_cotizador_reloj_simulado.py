"""Medición con reloj simulado (sin red): peor caso síncrono y segundo plano."""
import json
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
        self.assertLessEqual(reloj.t, 75.0)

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
        self.assertLessEqual(reloj.t, 75.0)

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



class HuecosRonda4Tests(SimpleTestCase):
    CTX = {'marca': 'MARCA', 'modelo': 'MODELO LARGO VERSION', 'anio': 2015, 'cilindraje': '1.6'}

    def _contenido(self, mo_pendiente=True, rep_falta=True):
        return {
            'repuestos': ([{'id': 'r1', 'nombre': 'Repuesto pedido', 'cantidad': 1, 'precio_unitario_clp': 0, 'url_producto': ''}] if rep_falta else
                          [{'id': 'r1', 'nombre': 'Repuesto pedido', 'cantidad': 1, 'precio_unitario_clp': 5000, 'url_producto': 'https://tienda.cl/x', 'fuente_marketplace': 'web'}]),
            'servicios_lineas': [{'id': 'mo-1', 'nombre': 'Servicio pedido', 'monto_clp': None if mo_pendiente else 20000, 'precio_pendiente': mo_pendiente}],
        }

    def test_solo_falta_mano_obra_tiene_su_reintento(self):
        llamadas = {'mo': 0, 'web': 0}
        def mo(c, **k):
            llamadas['mo'] += 1
            return {**c, 'servicios_lineas': [{**l, 'monto_clp': 30000, 'precio_pendiente': False} for l in c['servicios_lineas']]}, 1
        def buscar(*a, **k):
            llamadas['web'] += 1
            return {}
        with patch.object(gen, '_completar_mano_obra_faltante', side_effect=mo):
            nuevo, inf = gen.completar_cotizacion_en_segundo_plano(self._contenido(True, False), ctx=self.CTX, servicio_nombre='x', buscar_fn=buscar)
        self.assertEqual(llamadas['mo'], 1)
        self.assertEqual(llamadas['web'], 0)
        self.assertTrue(inf['completo'])

    def test_faltan_ambas_con_web_lenta_igual_reintenta_mano_obra(self):
        reloj = Reloj()
        orden = []
        def mo(c, **k):
            orden.append('mo')
            reloj.t += 20.0
            return {**c, 'servicios_lineas': [{**l, 'monto_clp': 30000, 'precio_pendiente': False} for l in c['servicios_lineas']]}, 1
        def buscar(*a, **k):
            orden.append('web')
            reloj.t += 45.0
            return {}
        with patch.object(gen.time, 'monotonic', reloj), patch.object(gen, '_completar_mano_obra_faltante', side_effect=mo):
            nuevo, inf = gen.completar_cotizacion_en_segundo_plano(self._contenido(True, True), ctx=self.CTX, servicio_nombre='x', buscar_fn=buscar)
        print('R4_AMBAS_LENTA_S', reloj.t, orden, inf['motivo_fin'], inf['continuaciones'])
        self.assertEqual(orden[0], 'mo')
        self.assertGreaterEqual(orden.count('web'), 1)
        self.assertEqual(nuevo['servicios_lineas'][0]['monto_clp'], 30000)

    def test_continuacion_acotada_sin_repetir_estrategias(self):
        reloj = Reloj()
        vistos = []
        def buscar(nombres, **kw):
            vistos.append(json.dumps(kw.get('vehiculo'), sort_keys=True) + str(nombres))
            reloj.t += 45.0
            return {}
        contenido = self._contenido(False, True)
        contenido['repuestos'][0]['marca_repuesto'] = 'Marca'
        contenido['repuestos'][0]['codigo_parte'] = 'COD1'
        with patch.object(gen.time, 'monotonic', reloj), patch.object(gen, '_completar_mano_obra_faltante', side_effect=lambda c, **k: (c, 0)):
            nuevo, inf = gen.completar_cotizacion_en_segundo_plano(contenido, ctx=self.CTX, servicio_nombre='x', buscar_fn=buscar)
        print('R4_CONTINUACION', inf['estrategias_intentadas'], inf['continuaciones'], reloj.t)
        self.assertEqual(len(vistos), len(set(vistos)))
        self.assertLessEqual(inf['continuaciones'], gen.MAX_CONTINUACIONES_SEGUNDO_PLANO)
        self.assertEqual(len(inf['estrategias_intentadas']), len(set(inf['estrategias_intentadas'])))

    def test_margen_sincrono_objetivo_75_incluye_extraccion(self):
        self.assertEqual(gen.PRESUPUESTO_SINCRONO_TOTAL_S, 75.0)
        with patch.object(gen.time, 'monotonic', return_value=100.0):
            self.assertFalse(gen._queda_presupuesto_para_mano_obra(69.0))  # 31 + 45 > 75
            self.assertTrue(gen._queda_presupuesto_para_mano_obra(70.0))

    def test_sincrono_con_extraccion_queda_bajo_75(self):
        class Taller:
            id = 1
            pk = 1
            def __getattr__(self, n):
                return None

        for falla in (False, True):
            reloj = Reloj()
            llamadas = {'modelo': 0}
            resp = {
                'servicio_nombre': 'Servicio pedido',
                'mano_obra_clp': 35000,
                'servicios_lineas': [{'nombre': 'Servicio pedido', 'monto_clp': 35000}],
                'repuestos': [{'nombre': 'Repuesto pedido', 'cantidad': 1, 'precio_unitario_clp': 0}],
            }

            def gemini(*a, **k):
                llamadas['modelo'] += 1
                reloj.t += 45.0
                if falla or llamadas['modelo'] > 1:
                    return None, {'tokens_entrada': 0, 'tokens_salida': 0, 'modelo': 'x'}, 'timeout'
                return resp, {'tokens_entrada': 0, 'tokens_salida': 0, 'modelo': 'x'}, None

            def extraccion(*a, **k):
                reloj.t += 23.0  # conexion 8 s + lectura 15 s, timeouts existentes
                raise RuntimeError('timeout extraccion')

            with patch.object(gen.time, 'monotonic', reloj), patch.object(gen, 'asistente_cotizacion_habilitado', return_value=True), patch.object(gen, '_llamar_gemini', side_effect=gemini), patch(
                'mecanimovilapp.apps.agente_ia.services.extraccion_pedido_llm.extraer_pedido_con_llm', side_effect=extraccion,
            ):
                gen.generar_cotizacion_ia(
                    servicio_nombre='Servicio pedido',
                    vehiculo={'marca': 'MARCA', 'modelo': 'MODELO', 'anio': 2015, 'cilindraje': '1.6'},
                    taller=Taller(), enriquecer_marketplace=True, enriquecer_ml=False, usar_web=True,
                )
            print('SYNC_CON_EXTRACCION_S', falla, reloj.t, llamadas['modelo'])
            self.assertLessEqual(reloj.t, 75.0)
            self.assertEqual(llamadas['modelo'], 1)

    def test_tarea_casi_en_su_limite_igual_reintenta_mano_obra(self):
        reloj = Reloj()
        reloj.t = 280.0  # la busqueda base ya consumio casi todo el soft limit de 300 s
        orden = []

        def mo(c, **k):
            orden.append('mo')
            reloj.t += 10.0
            return c, 1

        def buscar(*a, **k):
            orden.append('web')
            reloj.t += 45.0
            return {}

        with patch.object(gen.time, 'monotonic', reloj), patch.object(gen, '_completar_mano_obra_faltante', side_effect=mo):
            nuevo, inf = gen.completar_cotizacion_en_segundo_plano(
                self._contenido(True, True), ctx=self.CTX, servicio_nombre='x', buscar_fn=buscar,
                t_inicio=0.0,
            )
        print('R4_LIMITE_TAREA', orden, inf['motivo_fin'])
        self.assertEqual(orden[0], 'mo')
        self.assertEqual(orden.count('web'), 0)
