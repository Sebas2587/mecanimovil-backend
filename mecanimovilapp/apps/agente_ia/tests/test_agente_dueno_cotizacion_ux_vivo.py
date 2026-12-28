"""Tests de UX viva de cotizaciones del Agente del taller (5 requisitos de producción)."""
from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from mecanimovilapp.apps.agente_ia.services.agente_dueno_crud import (
    ejecutar_cotizacion,
    proponer_cotizacion,
)
from mecanimovilapp.apps.agente_ia.services.agente_dueno_orquestador import (
    detectar_datos_faltantes_cotizacion,
)
from mecanimovilapp.apps.agente_ia.services.agente_dueno_progreso import (
    ProgresoEjecucion,
    obtener_progreso,
)
from mecanimovilapp.apps.agente_ia.services.agente_dueno_razonador import responder_razonando
from mecanimovilapp.apps.agente_ia.models import AgenteDuenoHilo
from mecanimovilapp.apps.ordenes.models import CotizacionCanal
from mecanimovilapp.apps.usuarios.models import MiembroTaller, Taller

User = get_user_model()


class AgenteDuenoCotizacionUxVivoTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username='owner_ux',
            email='owner_ux@mecanimovil.cl',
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
            username='mec_ux',
            email='mec_ux@mecanimovil.cl',
            password='pass',
            es_mecanico=True,
        )
        MiembroTaller.objects.create(
            taller=self.taller,
            usuario=self.mecanico_user,
            nombre='Mecánico Equipo',
            rol='mecanico',
            activo=True,
        )

        self.otro_owner = User.objects.create_user(
            username='otro_owner_ux',
            email='otro_ux@mecanimovil.cl',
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

    def test_crear_cotizacion_devuelve_card_completa_y_persiste_sin_rebusqueda(self):
        """
        Requisitos #2, #3 y #5:
        - En el mismo turno de creación, devuelve la tarjeta cotizacion_desglose completa (expandido_por_defecto=True)
          sin requerir otro mensaje del usuario.
        - Persiste en CotizacionCanal con metadata origen='agente_ia', creada_por_agente_dueno=True y
          busqueda_web_estado='ok', repuestos normalizados con precio_unitario_clp exacto y total 100% consistente.
        """
        hilo = AgenteDuenoHilo.objects.create(taller=self.taller, titulo='Cotización Yaris')
        propuesta, _resumen, _filas, _conf, _perm = proponer_cotizacion(
            self.taller,
            self.owner,
            {
                'accion': 'crear',
                'cliente_nombre': 'Carlos Pérez',
                'cliente_telefono': '+56987654321',
                'vehiculo_marca': 'Toyota',
                'vehiculo_modelo': 'Yaris',
                'vehiculo_anio': 2019,
                'vehiculo_patente': 'ABCD12',
                'servicio_nombre': 'Cambio de pastillas de freno delanteras',
                'mano_obra_clp': 45000,
                'costo_repuestos_clp': 38000,
                'repuestos': [
                    {
                        'nombre': 'Juego pastillas de freno delanteras Bosch',
                        'cantidad': 1,
                        'precio_clp': 38000,
                        'tienda': 'AutoPlanet',
                        'url': 'https://www.autoplanet.cl/producto/pastillas-yaris',
                    },
                ],
            },
        )

        resultado = ejecutar_cotizacion(self.taller, hilo, propuesta, self.owner)

        # Card completa en el mismo turno
        self.assertIsNotNone(resultado.get('cotizacion'))
        card = resultado['cotizacion']
        self.assertEqual(card['tipo'], 'cotizacion_desglose')
        self.assertTrue(card['verificado_en_bd'])
        self.assertTrue(card['expandido_por_defecto'])
        self.assertEqual(card['mano_obra_clp'], 45000)
        self.assertEqual(card['costo_repuestos_clp'], 38000)
        self.assertEqual(card['subtotal_neto_clp'], 83000)
        self.assertEqual(card['iva_clp'], 15770)
        self.assertEqual(card['total_clp'], 98770)
        self.assertEqual(len(card['repuestos']), 1)
        self.assertEqual(card['repuestos'][0]['precio_unitario_clp'], 38000)
        self.assertEqual(card['repuestos'][0]['tienda'], 'AutoPlanet')
        self.assertIn('solo_taller', card)
        self.assertEqual(card['solo_taller']['margen_estimado_clp'], 45000)

        # Debe venir en bloques_ui junto con el comprobante
        tipos = [b.get('tipo') for b in (resultado.get('bloques_ui') or [])]
        self.assertIn('cotizacion_desglose', tipos)
        self.assertIn('comprobante', tipos)

        # Enlace indica explícitamente que NO hay búsqueda pendiente
        self.assertFalse(resultado['enlace']['busqueda_pendiente'])

        # Verificación estricta en BD (#5: al abrirla no debe re-buscar ni cambiar precios)
        cot = CotizacionCanal.objects.get(id=card['cotizacion_id'], taller=self.taller)
        self.assertEqual(int(cot.mano_obra_clp), 45000)
        self.assertEqual(int(cot.costo_repuestos_clp), 38000)
        self.assertEqual(int(cot.total_clp), 98770)
        self.assertEqual(cot.metadata.get('origen'), 'agente_ia')
        self.assertTrue(cot.metadata.get('creada_por_agente_dueno'))
        self.assertEqual(cot.metadata.get('busqueda_web_estado'), 'ok')
        self.assertEqual(len(cot.metadata.get('servicios_lineas') or []), 1)
        self.assertEqual(cot.metadata['servicios_lineas'][0]['monto_clp'], 45000)
        self.assertEqual(len(cot.repuestos), 1)
        self.assertEqual(cot.repuestos[0]['precio_unitario_clp'], 38000)
        self.assertEqual(cot.repuestos[0]['subtotal_clp'], 38000)
        self.assertEqual(cot.repuestos[0]['certeza'], 'confirmado')

    def test_progreso_vivo_protegido_por_tenant_y_rol(self):
        """Requisito #1: endpoint de progreso vivo devuelve fases reales, aísla tenant y da 403 a mecánico."""
        run_id = 'run-test-cotiz-01'
        prog = ProgresoEjecucion(self.taller.id, run_id)
        prog.avanzar('fase_1', 'Analizando solicitud', porcentaje=20)
        prog.avanzar('tool:cotizar', 'Cotizando repuestos y mano de obra', porcentaje=65)

        # Dueño ve el progreso real
        res_owner = self.client_owner.get(f'/api/agente-ia/dueno/progreso/?run_id={run_id}', secure=True)
        self.assertEqual(res_owner.status_code, 200)
        self.assertEqual(res_owner.data['estado'], 'en_curso')
        self.assertEqual(res_owner.data['fase_actual'], 'Cotizando repuestos y mano de obra')
        self.assertEqual(len(res_owner.data['pasos']), 2)
        self.assertEqual(res_owner.data['pasos'][0]['estado'], 'hecho')
        self.assertEqual(res_owner.data['pasos'][1]['estado'], 'ahora')

        # Otro taller NO puede ver el progreso de este run_id
        res_otro = self.client_otro.get(f'/api/agente-ia/dueno/progreso/?run_id={run_id}', secure=True)
        self.assertEqual(res_otro.status_code, 200)
        self.assertEqual(res_otro.data['estado'], 'pendiente')
        self.assertEqual(res_otro.data['pasos'], [])

        # Mecánico de equipo recibe 403 Forbidden
        res_mec = self.client_mec.get(f'/api/agente-ia/dueno/progreso/?run_id={run_id}', secure=True)
        self.assertEqual(res_mec.status_code, 403)

        prog.completar('Cotización lista')
        snap = obtener_progreso(self.taller.id, run_id)
        self.assertEqual(snap['estado'], 'completado')
        self.assertEqual(snap['porcentaje'], 100)

    def test_preguntas_aclaratorias_datos_faltantes_y_ambiguedades(self):
        """Requisito #4: hace 1-3 preguntas concretas cuando faltan datos críticos y NO estorba cuando ya están."""
        # Caso A: Faltan vehículo + frenos ambiguo (pastillas != balatas)
        q_frenos = detectar_datos_faltantes_cotizacion(
            'Hazme una cotización de frenos',
            {'patente': '', 'servicio': 'frenos', 'con_repuestos': False},
            None,
            [],
        )
        self.assertGreaterEqual(len(q_frenos), 2)
        self.assertLessEqual(len(q_frenos), 3)
        ids = [q['id'] for q in q_frenos]
        self.assertIn('vehiculo', ids)
        self.assertIn('alcance_frenos', ids)

        # Caso B: Embrague ambiguo (kit != bomba/cilindro) con patente ya resuelta
        q_emb = detectar_datos_faltantes_cotizacion(
            'Cotiza embrague para patente ABCD12',
            {'patente': 'ABCD12', 'servicio': 'embrague', 'con_repuestos': False},
            {'encontrado': True, 'vehiculo': {'marca': 'Suzuki', 'modelo': 'Swift', 'anio': 2020}},
            [],
        )
        self.assertEqual([q['id'] for q in q_emb], ['alcance_embrague'])

        # Caso C: Ya trae vehículo + servicio claro + alcance de repuestos -> NO pregunta nada
        q_completo = detectar_datos_faltantes_cotizacion(
            'Cotiza cambio de pastillas delanteras con repuestos para Toyota Yaris 2019',
            {'patente': '', 'servicio': 'cambio de pastillas delanteras', 'con_repuestos': True},
            None,
            [],
        )
        self.assertEqual(q_completo, [])

        # Caso D: El dueño pide "cotiza igual con lo que tienes" -> NO bloquea
        q_igual = detectar_datos_faltantes_cotizacion(
            'Cotiza frenos igual con lo que tienes',
            {'patente': '', 'servicio': 'frenos', 'con_repuestos': False},
            None,
            [],
        )
        self.assertEqual(q_igual, [])

    @patch('mecanimovilapp.apps.agente_ia.services.agente_dueno_orquestador._ejecutar_bucle_especialistas')
    def test_turno_dueno_devuelve_preguntas_aclaratorias_estructuradas(self, mock_bucle):
        """End-to-end: pedir cotización incompleta devuelve bloque preguntas_aclaratorias y chips sin llamar LLM."""
        resp = responder_razonando(
            self.taller,
            'Hazme una cotización de frenos',
            user=self.owner,
            run_id='run-aclaracion-01',
        )
        mock_bucle.assert_not_called()
        self.assertTrue(resp['ok'])
        self.assertGreaterEqual(len(resp.get('preguntas_aclaratorias') or []), 2)
        self.assertTrue(any(b.get('tipo') == 'preguntas_aclaratorias' for b in (resp.get('bloques_ui') or [])))
        self.assertIn('Cotiza igual con lo que tienes', resp.get('opciones') or [])
        self.assertTrue(len(resp.get('pasos_razonamiento') or []) >= 1)
