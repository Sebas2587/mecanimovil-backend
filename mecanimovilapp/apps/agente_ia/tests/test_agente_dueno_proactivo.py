"""Tests de alertas proactivas fundamentadas, compatibilidad de repuestos y endpoints REST."""
from __future__ import annotations

from datetime import time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mecanimovilapp.apps.agente_ia.models import TallerAgenteConfig
from mecanimovilapp.apps.agente_ia.services.agente_dueno_especialistas import ESPECIALISTAS
from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import FUNCTION_DECLARATIONS
from mecanimovilapp.apps.agente_ia.services.agente_dueno_proactivo import (
    analizar_oportunidades_y_compatibilidad,
    buscar_compatibilidad_modelo,
    generar_alertas_proactivas,
)
from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal
from mecanimovilapp.apps.servicios.models import OfertaServicio, Servicio
from mecanimovilapp.apps.usuarios.models import MiembroTaller, Taller

User = get_user_model()


class AgenteDuenoProactivoTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username='owner_proact',
            email='owner_proact@mecanimovil.cl',
            password='pass',
            first_name='Sebastián',
            last_name='Márquez',
        )
        self.taller = Taller.objects.create(
            usuario=self.owner,
            nombre='Taller MecaniMovil Proactivo',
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
            username='mec_proact',
            email='mec_proact@mecanimovil.cl',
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
            username='otro_proact',
            email='otro_proact@mecanimovil.cl',
            password='pass',
        )
        self.otro_taller = Taller.objects.create(
            usuario=self.otro_owner,
            nombre='Otro Taller Aislado',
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

        self.servicio_embrague = Servicio.objects.create(
            nombre='Cambio de kit de embrague',
            descripcion='Reemplazo completo de embrague',
            precio_referencia=Decimal('250000'),
        )
        self.servicio_frenos = Servicio.objects.create(
            nombre='Cambio de pastillas de freno',
            descripcion='Cambio pastillas delanteras',
            precio_referencia=Decimal('65000'),
        )

    def _poblar_datos_reales(self):
        # 3 cotizaciones reales de Kia Rio para Cambio de kit de embrague (sin oferta activa)
        hace_72h = timezone.now() - timedelta(hours=72)
        for i in range(3):
            cot = CotizacionCanal.objects.create(
                taller=self.taller,
                creado_por=self.owner,
                cliente_nombre=f'Cliente {i + 1}',
                cliente_telefono=f'+5697000000{i}',
                vehiculo_marca='Kia',
                vehiculo_modelo='Rio',
                vehiculo_anio=2019 + i,
                servicio_nombre='Cambio de kit de embrague',
                mano_obra_clp=Decimal('120000'),
                costo_repuestos_clp=Decimal('150000'),
                total_clp=Decimal('321300'),
                estado='enviada',
            )
            if i == 0:
                CotizacionCanal.objects.filter(id=cot.id).update(actualizado_en=hace_72h)

        # Oferta activa con precio desactualizado (>20% bajo promedio cotizado)
        OfertaServicio.objects.create(
            tipo_proveedor='taller',
            taller=self.taller,
            servicio=self.servicio_frenos,
            disponible=True,
            costo_mano_de_obra_sin_iva=Decimal('20000'),
            costo_repuestos_sin_iva=Decimal('20000'),
            precio_publicado_cliente=Decimal('45000'),
            ganancia_neta_proveedor=Decimal('38000'),
        )
        CotizacionCanal.objects.create(
            taller=self.taller,
            creado_por=self.owner,
            cliente_nombre='Cliente Frenos',
            cliente_telefono='+56975551111',
            vehiculo_marca='Peugeot',
            vehiculo_modelo='208',
            servicio_nombre='Cambio de pastillas de freno',
            mano_obra_clp=Decimal('40000'),
            costo_repuestos_clp=Decimal('45000'),
            total_clp=Decimal('101150'),
            estado='aceptada',
        )

        # Cita con horario por confirmar
        CitaAgendaPersonal.objects.create(
            taller=self.taller,
            fecha_servicio=timezone.localdate() + timedelta(days=1),
            hora_servicio=time(10, 0),
            tipo_servicio='Cambio de aceite',
            estado='pendiente',
            horario_por_confirmar=True,
            creado_por=self.owner,
        )

    def test_compatibilidad_repuestos_plataformas_chile(self):
        comp_rio = buscar_compatibilidad_modelo('Kia', 'Rio')
        self.assertTrue(comp_rio)
        self.assertIn('Hyundai Accent', comp_rio[0]['modelos_compatibles'])

        comp_208 = buscar_compatibilidad_modelo('Peugeot', '208')
        self.assertTrue(comp_208)
        self.assertIn('Citroen C3', comp_208[0]['modelos_compatibles'])

    def test_alertas_fundamentadas_en_datos_reales(self):
        self._poblar_datos_reales()
        alertas = generar_alertas_proactivas(self.taller)
        categorias = {a['categoria'] for a in alertas}
        self.assertIn('repuestos_compartidos', categorias)
        self.assertIn('especializacion', categorias)
        self.assertIn('precios', categorias)
        self.assertIn('seguimiento', categorias)

        alerta_compat = next(a for a in alertas if a['categoria'] == 'repuestos_compartidos')
        self.assertIn('Hyundai Accent', alerta_compat['modelos_compatibles'])
        self.assertEqual(alerta_compat['datos_evidencia']['casos_reales'], 3)
        self.assertTrue(alerta_compat['accion_sugerida']['prompt'])

    def test_endpoints_alertas_descarte_persistente_aislamiento_y_403_mecanico(self):
        self._poblar_datos_reales()

        # 1. Dueño obtiene alertas reales
        client_owner = APIClient()
        client_owner.force_authenticate(user=self.owner)
        resp = client_owner.get('/api/agente-ia/dueno/alertas/', secure=True)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertGreaterEqual(data['total'], 3)
        primera_id = data['alertas'][0]['id']

        # 2. Descarte persiste en BD y desaparece en siguiente GET
        resp_desc = client_owner.post(
            '/api/agente-ia/dueno/alertas/descartar/',
            {'alerta_id': primera_id},
            format='json',
            secure=True,
        )
        self.assertEqual(resp_desc.status_code, 200)
        self.assertTrue(resp_desc.json()['ok'])

        cfg = TallerAgenteConfig.objects.get(taller=self.taller)
        self.assertIn(primera_id, cfg.alertas_proactivas_descartadas)

        resp_after = client_owner.get('/api/agente-ia/dueno/alertas/', secure=True)
        self.assertEqual(resp_after.status_code, 200)
        ids_after = [a['id'] for a in resp_after.json()['alertas']]
        self.assertNotIn(primera_id, ids_after)

        # 3. Mecánico bloqueado con 403 en GET y POST
        client_mec = APIClient()
        client_mec.force_authenticate(user=self.mecanico_user)
        self.assertEqual(client_mec.get('/api/agente-ia/dueno/alertas/', secure=True).status_code, 403)
        self.assertEqual(
            client_mec.post('/api/agente-ia/dueno/alertas/descartar/', {'alerta_id': 'x'}, format='json', secure=True).status_code,
            403,
        )

        # 4. Aislamiento multi-taller: otro taller sin datos no ve alertas de self.taller
        client_otro = APIClient()
        client_otro.force_authenticate(user=self.otro_owner)
        resp_otro = client_otro.get('/api/agente-ia/dueno/alertas/', secure=True)
        self.assertEqual(resp_otro.status_code, 200)
        self.assertEqual(resp_otro.json()['total'], 0)

    def test_herramienta_y_esquema_gemini_v1beta(self):
        self._poblar_datos_reales()
        res = analizar_oportunidades_y_compatibilidad(
            self.taller,
            self.owner,
            marca='Kia',
            modelo='Rio',
        )
        self.assertTrue(res['ok'])
        self.assertGreaterEqual(res['total_alertas'], 1)
        self.assertTrue(res['compatibilidad_consultada'])

        # Especialistas taller y seguimiento tienen la herramienta
        self.assertIn('analizar_oportunidades_y_compatibilidad', ESPECIALISTAS['taller'].herramientas)
        self.assertIn('analizar_oportunidades_y_compatibilidad', ESPECIALISTAS['seguimiento'].herramientas)

        # Validación de esquema Gemini v1beta (sin tipos inválidos, todo en mayúsculas)
        decl = next((d for d in FUNCTION_DECLARATIONS if d['name'] == 'analizar_oportunidades_y_compatibilidad'), None)
        self.assertIsNotNone(decl)
        params = decl['parameters']
        self.assertEqual(params['type'], 'OBJECT')
        for prop in params['properties'].values():
            self.assertIn(prop['type'], {'STRING', 'INTEGER', 'NUMBER', 'BOOLEAN', 'ARRAY', 'OBJECT'})
