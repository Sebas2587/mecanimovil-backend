"""Tests de conciliación de cotizaciones estancadas / cerradas fuera de la app (WhatsApp)."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mecanimovilapp.apps.agente_ia.models import (
    AgenteDuenoAccionLog,
    ConciliacionCotizacion,
    TallerAgenteConfig,
)
from mecanimovilapp.apps.agente_ia.services.agente_dueno_conciliacion import (
    conciliar_cotizacion_taller,
    expirar_cotizaciones_estancadas,
)
from mecanimovilapp.apps.agente_ia.services.agente_dueno_especialistas import ESPECIALISTAS
from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import FUNCTION_DECLARATIONS
from mecanimovilapp.apps.agente_ia.services.agente_dueno_proactivo import (
    analizar_oportunidades_y_compatibilidad,
    generar_alertas_proactivas,
)
from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal
from mecanimovilapp.apps.ordenes.models_caja import CobroTaller
from mecanimovilapp.apps.servicios.models import OfertaServicio, Servicio
from mecanimovilapp.apps.usuarios.models import MiembroTaller, Taller

User = get_user_model()


class AgenteDuenoConciliacionTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            username='dueno_concil_a',
            email='dueno_concil_a@test.cl',
            password='x',
        )
        self.taller_a = Taller.objects.create(
            usuario=self.user_a,
            nombre='Taller Concil A',
            telefono='+56911112222',
            activo=True,
        )
        MiembroTaller.objects.create(
            taller=self.taller_a,
            usuario=self.user_a,
            nombre='Dueño A',
            rol='mandante',
            activo=True,
        )
        self.user_b = User.objects.create_user(
            username='dueno_concil_b',
            email='dueno_concil_b@test.cl',
            password='x',
        )
        self.taller_b = Taller.objects.create(
            usuario=self.user_b,
            nombre='Taller Concil B',
            telefono='+56933334444',
            activo=True,
        )
        MiembroTaller.objects.create(
            taller=self.taller_b,
            usuario=self.user_b,
            nombre='Dueño B',
            rol='mandante',
            activo=True,
        )
        self.user_mec = User.objects.create_user(
            username='mec_concil_a',
            email='mec_concil_a@test.cl',
            password='x',
            es_mecanico=True,
        )
        MiembroTaller.objects.create(
            taller=self.taller_a,
            usuario=self.user_mec,
            nombre='Mecánico A',
            rol='mecanico',
            activo=True,
        )
        TallerAgenteConfig.objects.create(
            taller=self.taller_a,
            habilitado=True,
            dias_alerta_conciliacion=3,
            dias_vencimiento_cotizacion=15,
        )

    def _crear_cotizacion(
        self,
        taller,
        *,
        cliente='Juan Pérez',
        telefono='+56944829287',
        marca='Hyundai',
        modelo='Accent',
        patente='FLPJ29',
        servicio='Cambio de embrague',
        total_clp=250000,
        estado='enviada',
        dias_atras=5,
    ):
        cot = CotizacionCanal.objects.create(
            taller=taller,
            creado_por=taller.usuario,
            es_libre=True,
            estado=estado,
            cliente_nombre=cliente,
            cliente_telefono=telefono,
            vehiculo_marca=marca,
            vehiculo_modelo=modelo,
            vehiculo_patente=patente,
            servicio_nombre=servicio,
            mano_obra_clp=Decimal(str(total_clp)),
            total_clp=Decimal(str(total_clp)),
        )
        ts = timezone.now() - timedelta(days=dias_atras)
        CotizacionCanal.objects.filter(pk=cot.pk).update(creado_en=ts, actualizado_en=ts)
        cot.refresh_from_db()
        return cot

    def test_conciliacion_cuatro_acciones_endpoint_y_caja(self):
        client = APIClient()
        client.force_authenticate(user=self.user_a)

        # 1) realizado_fuera_app -> cierra cotización, crea cita cerrada, registra caja y log verificado
        cot1 = self._crear_cotizacion(self.taller_a, cliente='Carlos Soto', patente='FLPJ29', total_clp=250000, dias_atras=5)
        r1 = client.post(
            f'/api/agente-ia/dueno/cotizaciones/{cot1.id}/conciliar/',
            {'accion': 'realizado_fuera_app', 'monto_real_clp': 280000, 'motivo': 'Pagó por transferencia'},
            format='json',
            secure=True,
        )
        self.assertEqual(r1.status_code, 200, r1.data)
        self.assertTrue(r1.data['ok'])
        self.assertEqual(r1.data['estado_conciliacion'], 'realizado_fuera_app')
        self.assertEqual(r1.data['monto_real_clp'], 280000)
        self.assertIn('Verificado en BD', r1.data['evidencia_verificacion'])

        cot1.refresh_from_db()
        self.assertEqual(cot1.estado, 'aceptada')
        concil1 = ConciliacionCotizacion.objects.get(cotizacion=cot1)
        self.assertEqual(concil1.estado, 'realizado_fuera_app')
        self.assertEqual(concil1.monto_real_clp, 280000)
        self.assertIsNotNone(concil1.cita_creada)
        self.assertEqual(concil1.cita_creada.estado, 'cerrada')
        self.assertTrue(CobroTaller.objects.filter(taller=self.taller_a, ancla_id=str(concil1.cita_creada_id), monto_clp=280000).exists())
        self.assertTrue(AgenteDuenoAccionLog.objects.filter(taller=self.taller_a, entidad_id=str(cot1.id), verificado_en_bd=True).exists())

        # 2) agendado_whatsapp -> sin fecha/hora devuelve requiere_fecha_hora; con fecha/hora crea cita activa
        cot2 = self._crear_cotizacion(self.taller_a, cliente='María Rojas', patente='ABCD12', total_clp=120000, dias_atras=4)
        r2_sin = client.post(
            f'/api/agente-ia/dueno/cotizaciones/{cot2.id}/conciliar/',
            {'accion': 'agendado_whatsapp'},
            format='json',
            secure=True,
        )
        self.assertEqual(r2_sin.status_code, 200)
        self.assertTrue(r2_sin.data['requiere_fecha_hora'])
        self.assertFalse(ConciliacionCotizacion.objects.filter(cotizacion=cot2).exists())

        r2_con = client.post(
            f'/api/agente-ia/dueno/cotizaciones/{cot2.id}/conciliar/',
            {'accion': 'agendado_whatsapp', 'fecha_cita': '2026-12-30', 'hora_cita': '10:30'},
            format='json',
            secure=True,
        )
        self.assertEqual(r2_con.status_code, 200, r2_con.data)
        self.assertFalse(r2_con.data['requiere_fecha_hora'])
        self.assertIsNotNone(r2_con.data['cita_id'])
        cita2 = CitaAgendaPersonal.objects.get(pk=r2_con.data['cita_id'])
        self.assertEqual(cita2.estado, 'activa')
        self.assertEqual(cita2.fecha_servicio.isoformat(), '2026-12-30')

        # 3) cancelado_cliente -> cancela y saca del embudo
        cot3 = self._crear_cotizacion(self.taller_a, cliente='Pedro Díaz', patente='WXYZ99', total_clp=90000, dias_atras=6)
        r3 = client.post(
            f'/api/agente-ia/dueno/cotizaciones/{cot3.id}/conciliar/',
            {'accion': 'cancelado_cliente', 'motivo': 'Lo llevó a otro taller'},
            format='json',
            secure=True,
        )
        self.assertEqual(r3.status_code, 200)
        cot3.refresh_from_db()
        self.assertEqual(cot3.estado, 'cancelada')
        self.assertEqual(cot3.conciliacion.estado, 'cancelado_cliente')

        # 4) posponer -> setea pospuesto_hasta y oculta la alerta proactiva
        cot4 = self._crear_cotizacion(self.taller_a, cliente='Luis Vera', patente='KLMN45', total_clp=150000, dias_atras=5)
        r4 = client.post(
            f'/api/agente-ia/dueno/cotizaciones/{cot4.id}/conciliar/',
            {'accion': 'posponer', 'dias_posponer': 7},
            format='json',
            secure=True,
        )
        self.assertEqual(r4.status_code, 200)
        concil4 = ConciliacionCotizacion.objects.get(cotizacion=cot4)
        self.assertEqual(concil4.estado, 'pospuesto')
        self.assertIsNotNone(concil4.pospuesto_hasta)
        alertas_post = generar_alertas_proactivas(self.taller_a)
        self.assertNotIn(f'conciliacion:cotizacion:{cot4.id}', [a['id'] for a in alertas_post])

    def test_auto_vencimiento_idempotente_y_respeta_pospuesto(self):
        cot_vieja = self._crear_cotizacion(self.taller_a, cliente='Zombie 1', patente='ZZBB11', dias_atras=20)
        cot_posp = self._crear_cotizacion(self.taller_a, cliente='Pospuesto', patente='PPSS22', dias_atras=20)
        ConciliacionCotizacion.objects.create(
            taller=self.taller_a,
            cotizacion=cot_posp,
            estado='pospuesto',
            pospuesto_hasta=timezone.now() + timedelta(days=4),
        )
        cot_reciente = self._crear_cotizacion(self.taller_a, cliente='Reciente', patente='RRCC33', dias_atras=5)

        res1 = expirar_cotizaciones_estancadas(taller=self.taller_a)
        self.assertEqual(res1['expiradas'], 1)
        self.assertEqual(res1['cotizacion_ids'], [cot_vieja.id])

        # Idempotente en segunda ejecución
        res2 = expirar_cotizaciones_estancadas(taller=self.taller_a)
        self.assertEqual(res2['expiradas'], 0)

        cot_vieja.refresh_from_db()
        cot_posp.refresh_from_db()
        cot_reciente.refresh_from_db()
        self.assertEqual(cot_vieja.estado, 'expirada')
        self.assertEqual(cot_vieja.conciliacion.estado, 'vencida_sin_cierre')
        self.assertEqual(cot_posp.estado, 'enviada')
        self.assertEqual(cot_reciente.estado, 'enviada')

    def test_motor_proactivo_separa_metricas_y_zombis_no_contaminan(self):
        # Crear 3 cotizaciones zombis (20 días) de un servicio caro: NO deben contaminar especialización ni precios
        for i in range(3):
            self._crear_cotizacion(
                self.taller_a,
                cliente=f'Zombie {i}',
                marca='Peugeot',
                modelo='208',
                patente=f'ZMB00{i}',
                servicio='Reparación caja automática',
                total_clp=950000,
                dias_atras=20,
            )
        # Crear 1 cotización estancada (5 días) que SÍ debe generar alerta de conciliación
        cot_est = self._crear_cotizacion(
            self.taller_a,
            cliente='Ana Gómez',
            marca='Hyundai',
            modelo='Accent',
            patente='ANAG88',
            servicio='Cambio de pastillas',
            total_clp=95000,
            dias_atras=5,
        )
        # Crear 1 cotización ya realizada fuera de app
        cot_ok = self._crear_cotizacion(
            self.taller_a,
            cliente='Diego López',
            marca='Kia',
            modelo='Rio',
            patente='DIEG77',
            servicio='Mantención 40.000 km',
            total_clp=160000,
            estado='aceptada',
            dias_atras=4,
        )
        ConciliacionCotizacion.objects.create(
            taller=self.taller_a,
            cotizacion=cot_ok,
            estado='realizado_fuera_app',
            monto_real_clp=160000,
        )

        # Oferta publicada para el servicio de las zombis: no debe disparar alerta de desfase de precio por zombis
        srv = Servicio.objects.create(nombre='Reparación caja automática', descripcion='Test', precio_referencia=Decimal('400000'))
        OfertaServicio.objects.create(
            tipo_proveedor='taller',
            taller=self.taller_a,
            servicio=srv,
            precio_sin_repuestos=Decimal('400000'),
            disponible=True,
        )

        analisis = analizar_oportunidades_y_compatibilidad(self.taller_a)
        metricas = analisis['resumen_metricas']
        self.assertEqual(metricas['cotizado'], 5)
        self.assertEqual(metricas['realizado'], 1)
        self.assertEqual(metricas['realizado_fuera_app'], 1)
        self.assertEqual(metricas['vencido_sin_cierre'], 3)
        self.assertEqual(metricas['abierto'], 1)

        alertas = analisis['alertas']
        alerta_concil = next((a for a in alertas if a['id'] == f'conciliacion:cotizacion:{cot_est.id}'), None)
        self.assertIsNotNone(alerta_concil)
        self.assertEqual(alerta_concil['categoria'], 'conciliacion')
        ev = alerta_concil['datos_evidencia']
        self.assertEqual(ev['cotizacion_id'], cot_est.id)
        self.assertEqual(ev['cliente'], 'Ana Gómez')
        self.assertEqual(ev['patente'], 'ANAG88')
        self.assertGreaterEqual(ev['dias_sin_movimiento'], 5)
        self.assertEqual(
            ev['acciones_conciliacion'],
            ['realizado_fuera_app', 'agendado_whatsapp', 'cancelado_cliente', 'posponer'],
        )

        # Las zombis NO deben disparar alerta de desfase de precio ni de especialización para Peugeot 208
        desfases = [a for a in alertas if a['id'].startswith('precios:desfase:')]
        self.assertEqual(desfases, [])
        esp_peugeot = [a for a in alertas if 'peugeot' in a['id'].lower()]
        self.assertEqual(esp_peugeot, [])

    def test_permisos_403_mecanico_y_aislamiento_multitaller(self):
        cot_a = self._crear_cotizacion(self.taller_a, cliente='Cliente A', patente='AAAA11', dias_atras=4)

        # Mecánico recibe 403
        cli_mec = APIClient()
        cli_mec.force_authenticate(user=self.user_mec)
        r_mec = cli_mec.post(
            f'/api/agente-ia/dueno/cotizaciones/{cot_a.id}/conciliar/',
            {'accion': 'cancelado_cliente'},
            format='json',
            secure=True,
        )
        self.assertEqual(r_mec.status_code, 403)

        # Otro taller recibe 404 (aislamiento multi-taller)
        cli_b = APIClient()
        cli_b.force_authenticate(user=self.user_b)
        r_b = cli_b.post(
            f'/api/agente-ia/dueno/cotizaciones/{cot_a.id}/conciliar/',
            {'accion': 'cancelado_cliente'},
            format='json',
            secure=True,
        )
        self.assertEqual(r_b.status_code, 404)

    def test_herramienta_conciliar_por_texto_patente_y_esquema_gemini(self):
        cot_pat = self._crear_cotizacion(self.taller_a, cliente='Roberto Núñez', patente='FLPJ29', total_clp=250000, dias_atras=4)
        cot_cli = self._crear_cotizacion(self.taller_a, cliente='Juan Contreras', patente='BBCC44', total_clp=110000, dias_atras=6)

        # Caso: "el del FLPJ29 vino ayer y pagó $280.000"
        res_pat = conciliar_cotizacion_taller(
            self.taller_a,
            self.user_a,
            accion='realizado_fuera_app',
            patente='flpj-29',
            monto_real_clp=280000,
            motivo='Vino ayer por WhatsApp',
        )
        self.assertTrue(res_pat['ok'])
        self.assertEqual(res_pat['cotizacion_id'], cot_pat.id)
        self.assertEqual(res_pat['monto_real_clp'], 280000)
        self.assertIn('Verificado en BD', res_pat['evidencia_verificacion'])

        # Caso: "Juan canceló por WhatsApp"
        res_cli = conciliar_cotizacion_taller(
            self.taller_a,
            self.user_a,
            accion='cancelado_cliente',
            cliente='Juan Contreras',
            motivo='Canceló por WhatsApp',
        )
        self.assertTrue(res_cli['ok'])
        self.assertEqual(res_cli['cotizacion_id'], cot_cli.id)
        cot_cli.refresh_from_db()
        self.assertEqual(cot_cli.estado, 'cancelada')

        # Registro en especialistas y esquema Gemini v1beta
        for esp_id in ('seguimiento', 'cotizaciones', 'taller'):
            self.assertIn('conciliar_cotizacion_taller', ESPECIALISTAS[esp_id].herramientas)

        decl = next((d for d in FUNCTION_DECLARATIONS if d['name'] == 'conciliar_cotizacion_taller'), None)
        self.assertIsNotNone(decl)
        self.assertEqual(decl['parameters']['type'], 'OBJECT')
        self.assertIn('accion', decl['parameters']['required'])
        for prop in decl['parameters']['properties'].values():
            self.assertIn(prop['type'], ('STRING', 'INTEGER', 'BOOLEAN', 'NUMBER', 'ARRAY', 'OBJECT'))
