"""Tests end-to-end de la arquitectura multi-agente en 6 fases, caso FLPJ29, Evaluador/Crítico y Autoaprendizaje."""
from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from mecanimovilapp.apps.agente_ia.models import AgenteProcedimientoAprendido
from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import FUNCTION_DECLARATIONS
from mecanimovilapp.apps.agente_ia.services.agente_dueno_razonador import responder_razonando
from mecanimovilapp.apps.ordenes.models import CotizacionCanal
from mecanimovilapp.apps.usuarios.models import MiembroTaller, Taller

User = get_user_model()


class AgenteDuenoMultiAgenteTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username='owner_ma',
            email='owner_ma@mecanimovil.cl',
            password='pass',
            first_name='Sebastián',
            last_name='Márquez',
        )
        self.taller = Taller.objects.create(
            usuario=self.owner,
            nombre='Taller MecaniMovil La Florida',
            telefono='+56911112222',
            activo=True,
        )
        MiembroTaller.objects.create(
            taller=self.taller,
            usuario=self.owner,
            nombre='Sebastián Márquez',
            rol='mandante',
            activo=True,
        )

        self.mecanico_user = User.objects.create_user(
            username='mec_ma',
            email='mec_ma@mecanimovil.cl',
            password='pass',
            es_mecanico=True,
        )
        MiembroTaller.objects.create(
            taller=self.taller,
            usuario=self.mecanico_user,
            nombre='Mecánico Prueba',
            rol='mecanico',
            activo=True,
        )

        self.otro_owner = User.objects.create_user(
            username='otro_owner_ma',
            email='otro_ma@mecanimovil.cl',
            password='pass',
        )
        self.otro_taller = Taller.objects.create(
            usuario=self.otro_owner,
            nombre='Otro Taller',
            telefono='+56999998888',
            activo=True,
        )
        MiembroTaller.objects.create(
            taller=self.otro_taller,
            usuario=self.otro_owner,
            nombre='Otro Dueño',
            rol='mandante',
            activo=True,
        )

        self.client_owner = APIClient()
        self.client_owner.force_authenticate(user=self.owner)
        self.client_mec = APIClient()
        self.client_mec.force_authenticate(user=self.mecanico_user)
        self.client_otro = APIClient()
        self.client_otro.force_authenticate(user=self.otro_owner)

    @patch('mecanimovilapp.apps.vehiculos.services.guest_patente_lookup.fetch_patente_normalized')
    @patch('mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos.tavily_habilitada', return_value=True)
    @patch('mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos.buscar_repuestos_web')
    @patch('mecanimovilapp.apps.agente_ia.services.orquestador._llamar_gemini_con_herramientas')
    def test_flpj29_e2e_getapi_cotizador_repuestos_aprobacion_y_autoaprendizaje(
        self,
        mock_gemini,
        mock_web_repuestos,
        _mock_tavily,
        mock_getapi,
    ):
        """Caso real de producción: FLPJ29 + Sebastián +56975318303 + cambio de kit de embrague con repuestos."""
        mock_getapi.return_value = (
            {
                'patente': 'FLPJ29',
                'marca_nombre': 'Hyundai',
                'modelo_nombre': 'Accent',
                'year': 2018,
                'cilindraje': '1.6',
                'tipo_motor': 'bencina',
                'vin': 'KMHCT41DBJU123456',
                'color': 'Plata',
            },
            200,
            None,
        )
        mock_web_repuestos.return_value = {
            'kit de embrague': {
                'nombre': 'Kit de Embrague Valeo Hyundai Accent 1.6',
                'nombre_buscado': 'kit de embrague',
                'precio_clp': 150000,
                'tienda': 'Autoplanet',
                'url': 'https://www.autoplanet.cl/producto/kit-embrague-accent-16',
            },
        }
        # Gemini llama cotizar_servicio_con_repuestos y luego proponer_cotizacion
        mock_gemini.side_effect = [
            (
                {
                    'function_calls': [
                        {
                            'name': 'cotizar_servicio_con_repuestos',
                            'args': {
                                'servicio_nombre': 'Cambio de kit de embrague',
                                'marca': 'Hyundai',
                                'modelo': 'Accent',
                                'anio': 2018,
                                'patente': 'FLPJ29',
                                'con_repuestos': True,
                                'cliente_nombre': 'Sebastián',
                                'cliente_telefono': '+56975318303',
                            },
                        },
                    ],
                    'model_parts': [{'functionCall': {'name': 'cotizar_servicio_con_repuestos', 'args': {}}}],
                },
                None,
            ),
            (
                {
                    'function_calls': [
                        {
                            'name': 'proponer_cotizacion',
                            'args': {
                                'accion': 'crear',
                                'cliente_nombre': 'Sebastián',
                                'cliente_telefono': '+56975318303',
                                'vehiculo_marca': 'Hyundai',
                                'vehiculo_modelo': 'Accent',
                                'vehiculo_anio': 2018,
                                'vehiculo_patente': 'FLPJ29',
                                'vehiculo_cilindraje': '1.6',
                                'servicio_nombre': 'Cambio de kit de embrague',
                                'mano_obra_clp': 120000,
                                'costo_repuestos_clp': 180000,
                                'total_clp': 357000,
                                'repuestos_json': (
                                    '[{"nombre":"Kit de Embrague Valeo Hyundai Accent 1.6","cantidad":1,'
                                    '"precio_unitario_clp":180000,"tienda":"Autoplanet",'
                                    '"url":"https://www.autoplanet.cl/producto/kit-embrague-accent-16"}]'
                                ),
                            },
                        },
                    ],
                    'model_parts': [{'functionCall': {'name': 'proponer_cotizacion', 'args': {}}}],
                },
                None,
            ),
        ]

        pedido = (
            'necesito que realices una cotizacion con repuestos para el cliente sebastian, '
            'numero de telefono +56975318303. la cotización es para cambio de kit de embrague '
            'par vehículo con patente flpj29'
        )
        resp = responder_razonando(self.taller, pedido, user=self.owner)

        self.assertTrue(resp['ok'])
        mock_getapi.assert_called_once()
        # Nunca debe pedir marca/modelo/año
        self.assertNotIn('confírmes la marca', resp['resumen'].lower())
        # Debe incluir tarjeta de permiso lista para aprobar
        self.assertIsNotNone(resp.get('permiso'))
        token = resp['permiso']['token']
        self.assertTrue(bool(token))

        # Cards estructuradas: vehiculo_resuelto + cotizacion_desglose
        tipos_bloques = [b.get('tipo') for b in (resp.get('bloques_ui') or [])]
        self.assertIn('vehiculo_resuelto', tipos_bloques)
        self.assertIn('cotizacion_desglose', tipos_bloques)

        bloque_veh = next(b for b in resp['bloques_ui'] if b['tipo'] == 'vehiculo_resuelto')
        self.assertEqual(bloque_veh['patente'], 'FLPJ29')
        self.assertEqual(bloque_veh['marca'], 'Hyundai')
        self.assertEqual(bloque_veh['modelo'], 'Accent')
        self.assertEqual(bloque_veh['fuente'], 'GetAPI Chile')

        bloque_cot = next(b for b in resp['bloques_ui'] if b['tipo'] == 'cotizacion_desglose')
        self.assertEqual(bloque_cot['mano_obra_clp'], 120000)
        # 150.000 * 1.20 (margen aplicado UNA sola vez) = 180.000
        self.assertEqual(bloque_cot['costo_repuestos_clp'], 180000)
        self.assertEqual(bloque_cot['subtotal_neto_clp'], 300000)
        self.assertEqual(bloque_cot['iva_clp'], 57000)
        self.assertEqual(bloque_cot['total_clp'], 357000)
        self.assertEqual(bloque_cot['repuestos'][0]['tienda'], 'Autoplanet')
        self.assertTrue(bloque_cot['repuestos'][0]['url'].startswith('https://www.autoplanet.cl/'))

        # Traza de orquestación en 6 fases con especialistas
        orq = resp.get('orquestacion') or {}
        self.assertEqual(len(orq.get('fases_completadas') or []), 6)
        agentes_ids = [a['id'] for a in (orq.get('agentes') or [])]
        self.assertIn('captura', agentes_ids)
        self.assertIn('cotizaciones', agentes_ids)
        self.assertTrue(orq['evaluador']['aprobado'])

        # Autoaprendizaje guardado en BD para este taller
        proc = AgenteProcedimientoAprendido.objects.filter(taller=self.taller).first()
        self.assertIsNotNone(proc)
        self.assertEqual(proc.intencion_clave, 'cotizacion_patente_con_repuestos')
        self.assertEqual(proc.veces_usado, 1)

        # Aprobar propuesta -> crea CotizacionCanal real en BD con repuestos, link público y comprobante verificado
        resp_ok = responder_razonando(
            self.taller,
            'Sí, confirmo',
            hilo_id=resp['hilo_id'],
            user=self.owner,
            confirmar=token,
        )
        self.assertTrue(resp_ok['ok'])
        self.assertIsNotNone(resp_ok.get('comprobante'))
        self.assertTrue(resp_ok['comprobante']['verificado_en_bd'])
        cot_bd = CotizacionCanal.objects.filter(taller=self.taller, vehiculo_patente='FLPJ29').first()
        self.assertIsNotNone(cot_bd)
        self.assertEqual(cot_bd.vehiculo_marca, 'Hyundai')
        self.assertEqual(cot_bd.vehiculo_modelo, 'Accent')
        self.assertEqual(int(cot_bd.total_clp), 357000)
        self.assertEqual(len(cot_bd.repuestos or []), 1)
        self.assertTrue(bool(resp_ok.get('link_publico')))
        self.assertTrue(bool(resp_ok.get('pdf_url')))

    @patch('mecanimovilapp.apps.vehiculos.services.guest_patente_lookup.fetch_patente_normalized')
    @patch('mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos.tavily_habilitada', return_value=False)
    @patch('mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos.busqueda_web_habilitada', return_value=False)
    @patch('mecanimovilapp.apps.agente_ia.services.orquestador._llamar_gemini_con_herramientas')
    def test_evaluador_critico_rechaza_rendicion_y_completa_cotizacion(
        self,
        mock_gemini,
        _mock_web_hab,
        _mock_tavily,
        mock_getapi,
    ):
        """Si el LLM se rinde pidiendo marca/modelo/año pese a que FLPJ29 ya se resolvió, el Evaluador rechaza y completa la cotización."""
        mock_getapi.return_value = (
            {'patente': 'FLPJ29', 'marca_nombre': 'Hyundai', 'modelo_nombre': 'Accent', 'year': 2018},
            200,
            None,
        )
        # LLM se rinde en el turno inicial y en los 2 reintentos
        mock_gemini.return_value = (
            {'text': 'No encontré el vehículo FLPJ29. Confírmame la marca, modelo y año.', 'function_calls': []},
            None,
        )

        resp = responder_razonando(
            self.taller,
            'Cotización con repuestos para cliente Sebastián +56975318303 cambio de kit de embrague patente FLPJ29',
            user=self.owner,
        )
        self.assertTrue(resp['ok'])
        # Evaluador disparó ciclos de corrección y completó la cotización automáticamente
        self.assertGreaterEqual(resp['orquestacion']['evaluador']['ciclos'], 2)
        self.assertIsNotNone(resp.get('permiso'))
        tipos = [b.get('tipo') for b in (resp.get('bloques_ui') or [])]
        self.assertIn('vehiculo_resuelto', tipos)
        self.assertIn('cotizacion_desglose', tipos)

    @patch('mecanimovilapp.apps.agente_ia.services.orquestador._llamar_gemini_con_herramientas')
    def test_evaluador_limpia_markdown_crudo(self, mock_gemini):
        mock_gemini.return_value = (
            {'text': '### Resumen\n---\n**Servicio activo**\n*   Cambio de aceite', 'function_calls': []},
            None,
        )
        resp = responder_razonando(self.taller, '¿Cómo está el taller hoy?', user=self.owner)
        self.assertNotIn('###', resp['resumen'])
        self.assertNotIn('**', resp['resumen'])
        self.assertNotIn('---', resp['resumen'])

    def test_endpoints_aprendizajes_403_mecanico_y_aislamiento_multitaller(self):
        proc = AgenteProcedimientoAprendido.objects.create(
            taller=self.taller,
            nombre='Cotización con patente FLPJ29',
            intencion_clave='cotizacion_patente_con_repuestos',
            agentes_usados=['captura', 'cotizaciones'],
            herramientas_usadas=['consultar_patente_vehiculo', 'cotizar_servicio_con_repuestos'],
            veces_usado=3,
        )

        # Mecánico -> 403 en GET y DELETE
        r_mec_get = self.client_mec.get('/api/agente-ia/dueno/aprendizajes/', secure=True)
        self.assertEqual(r_mec_get.status_code, 403)
        r_mec_del = self.client_mec.delete(f'/api/agente-ia/dueno/aprendizajes/{proc.id}/', secure=True)
        self.assertEqual(r_mec_del.status_code, 403)

        # Otro taller no ve ni puede borrar aprendizajes de este taller
        r_otro_get = self.client_otro.get('/api/agente-ia/dueno/aprendizajes/', secure=True)
        self.assertEqual(r_otro_get.status_code, 200)
        self.assertEqual(len(r_otro_get.data), 0)
        r_otro_del = self.client_otro.delete(f'/api/agente-ia/dueno/aprendizajes/{proc.id}/', secure=True)
        self.assertEqual(r_otro_del.status_code, 404)

        # Dueño ve y puede eliminar
        r_owner_get = self.client_owner.get('/api/agente-ia/dueno/aprendizajes/', secure=True)
        self.assertEqual(r_owner_get.status_code, 200)
        self.assertEqual(len(r_owner_get.data), 1)
        self.assertEqual(r_owner_get.data[0]['veces_usado'], 3)

        r_owner_del = self.client_owner.delete(f'/api/agente-ia/dueno/aprendizajes/{proc.id}/', secure=True)
        self.assertEqual(r_owner_del.status_code, 200)
        self.assertFalse(AgenteProcedimientoAprendido.objects.filter(id=proc.id).exists())

    def test_function_declarations_100_validas_gemini_v1beta(self):
        """Valida que el 100% de FUNCTION_DECLARATIONS cumplan el esquema REST v1beta de Gemini."""
        tipos_validos = {'OBJECT', 'STRING', 'INTEGER', 'NUMBER', 'BOOLEAN', 'ARRAY'}
        prohibidas = {'additionalProperties', 'anyOf', 'oneOf', 'allOf', '$ref', 'default', 'nullable'}

        def validar_schema(schema: dict, ruta: str):
            for k in schema:
                self.assertNotIn(k, prohibidas, f'Clave prohibida {k} en {ruta}')
            t = schema.get('type')
            self.assertIn(t, tipos_validos, f'Tipo inválido {t} en {ruta}')
            if t == 'ARRAY':
                self.assertIn('items', schema, f'ARRAY sin items en {ruta}')
                validar_schema(schema['items'], f'{ruta}.items')
            if t == 'OBJECT':
                props = schema.get('properties') or {}
                for pk, pv in props.items():
                    validar_schema(pv, f'{ruta}.properties.{pk}')
                for req in schema.get('required') or []:
                    self.assertIn(req, props, f'required {req} no existe en properties de {ruta}')

        nombres = [d['name'] for d in FUNCTION_DECLARATIONS]
        self.assertIn('consultar_patente_vehiculo', nombres)
        self.assertIn('cotizar_servicio_con_repuestos', nombres)
        self.assertEqual(len(nombres), len(set(nombres)), 'Hay nombres duplicados en FUNCTION_DECLARATIONS')
        for decl in FUNCTION_DECLARATIONS:
            self.assertTrue(decl.get('name'))
            self.assertTrue(decl.get('description'))