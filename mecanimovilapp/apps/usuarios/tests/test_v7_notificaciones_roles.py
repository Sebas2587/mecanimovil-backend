"""Diseño v7 (navegación): preferencias de avisos y centro de notificaciones por rol."""
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from mecanimovilapp.apps.usuarios.models import MiembroTaller, Notificacion, PreferenciasNotificacion, Taller, Usuario
from mecanimovilapp.apps.usuarios.services import preferencias_aviso as pa

PREFS = '/api/usuarios/preferencias-notificacion/'
NOTIFS = '/api/usuarios/notificaciones/'


def _cliente(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


class PreferenciasYCentroV7Tests(APITestCase):
    def setUp(self):
        self.owner = Usuario.objects.create_user(
            username='dueno_v7', email='dueno.v7@example.com', password='Password123!', es_mecanico=True,
        )
        self.taller = Taller.objects.create(usuario=self.owner, nombre='Taller Los Álamos', telefono='+56933333333')
        self.sup_user = Usuario.objects.create_user(
            username='sup_v7', email='sup.v7@example.com', password='Password123!', es_mecanico=True,
        )
        MiembroTaller.objects.create(taller=self.taller, usuario=self.sup_user, rol='supervisor', nombre='Sup', activo=True)
        self.mec_user = Usuario.objects.create_user(
            username='mec_v7', email='mec.v7@example.com', password='Password123!', es_mecanico=True,
        )
        MiembroTaller.objects.create(taller=self.taller, usuario=self.mec_user, rol='mecanico', nombre='Mec', activo=True)

    def test_valores_por_defecto_y_rol(self):
        r = _cliente(self.owner).get(PREFS)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['push_operativo'])
        self.assertFalse(r.data['aviso_enlace_abierto'])
        self.assertTrue(r.data['aviso_aprobacion'])
        self.assertEqual(r.data['silencio_desde'], '20:00')
        self.assertEqual(r.data['silencio_hasta'], '08:00')
        self.assertEqual(r.data['rol'], 'mandante')
        self.assertEqual(_cliente(self.mec_user).get(PREFS).data['rol'], 'mecanico')
        self.assertEqual(_cliente(self.sup_user).get(PREFS).data['rol'], 'supervisor')

    def test_pantalla_bloqueada_muestra_detalle_por_defecto(self):
        # Diseño v7, lámina 06: por defecto el push lleva el detalle; solo «Ocultar en
        # pantalla bloqueada» lo vuelve genérico. El sistema decide si lo muestra.
        r = _cliente(self.owner).get(PREFS)
        self.assertFalse(r.data['ocultar_bloqueada'])
        self.assertFalse(r.data['silencio_activo'])
        detalle = ('Camila aprobó una parte', 'Toyota Yaris · JKRT 42. Aprobó el cambio de aceite por $62.000.')
        self.assertEqual(pa.contenido_push_privado(self.owner, *detalle), detalle)
        _cliente(self.owner).patch(PREFS, {'ocultar_bloqueada': True}, format='json')
        self.owner.refresh_from_db()
        titulo, cuerpo = pa.contenido_push_privado(self.owner, *detalle)
        self.assertNotEqual((titulo, cuerpo), detalle)
        self.assertNotIn('JKRT', cuerpo)
        self.assertNotIn('Camila', titulo + cuerpo)
        _cliente(self.owner).patch(PREFS, {'ocultar_bloqueada': False}, format='json')
        self.owner.refresh_from_db()
        self.assertEqual(pa.contenido_push_privado(self.owner, *detalle), detalle)

    def test_anonimo_no_accede(self):
        self.assertIn(APIClient().get(PREFS).status_code, (401, 403))
        self.assertIn(APIClient().get(NOTIFS).status_code, (401, 403))

    def test_patch_guarda_solo_lo_propio(self):
        r = _cliente(self.mec_user).patch(
            PREFS,
            {'aviso_trabajo_asignado': False, 'silencio_activo': True, 'silencio_desde': '21:30', 'ocultar_bloqueada': True},
            format='json',
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(r.data['aviso_trabajo_asignado'])
        self.assertEqual(r.data['silencio_desde'], '21:30')
        self.assertTrue(r.data['ocultar_bloqueada'])
        dueno = PreferenciasNotificacion.objects.filter(usuario=self.owner).first()
        self.assertTrue(dueno is None or dueno.aviso_trabajo_asignado)

    def test_hora_invalida(self):
        r = _cliente(self.owner).patch(PREFS, {'silencio_hasta': '25:99'}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_mecanico_solo_ve_sus_avisos_y_sin_montos(self):
        Notificacion.objects.create(
            usuario=self.mec_user, tipo='order_update', titulo='Nueva orden asignada',
            mensaje='Se te asignó un servicio por $46.500.', data={'type': 'orden_asignada_mecanico', 'orden_id': '1', 'total_clp': 46500},
        )
        Notificacion.objects.create(
            usuario=self.mec_user, tipo='system', titulo='Cliente aceptó cotización',
            mensaje='Aprobó por $62.000.', data={'type': 'agente_ia_cotizacion_aceptada'},
        )
        r = _cliente(self.mec_user).get(NOTIFS)
        self.assertEqual(r.status_code, 200, r.data)
        filas = r.data if isinstance(r.data, list) else r.data['results']
        self.assertEqual(len(filas), 1, filas)
        self.assertNotIn('$', filas[0]['mensaje'])
        self.assertNotIn('total_clp', filas[0]['data'])

    def test_dueno_ve_todos_sus_avisos_con_montos(self):
        Notificacion.objects.create(
            usuario=self.owner, tipo='system', titulo='Cliente aceptó cotización',
            mensaje='Aprobó por $62.000.', data={'type': 'agente_ia_cotizacion_aceptada'},
        )
        r = _cliente(self.owner).get(NOTIFS)
        filas = r.data if isinstance(r.data, list) else r.data['results']
        self.assertEqual(len(filas), 1)
        self.assertIn('$62.000', filas[0]['mensaje'])

    def test_categorias_y_preferencia_por_tipo(self):
        self.assertEqual(pa.categoria_de_aviso({'type': 'agente_ia_cotizacion_aceptada'}), 'aviso_aprobacion')
        self.assertEqual(pa.categoria_de_aviso({'type': 'pipeline_cotizacion_adicional_borrador'}), 'aviso_trabajo_extra')
        self.assertEqual(pa.categoria_de_aviso({'type': 'orden_asignada_mecanico'}), 'aviso_trabajo_asignado')
        self.assertIsNone(pa.categoria_de_aviso({'type': 'creditos_bajos'}))
        PreferenciasNotificacion.objects.create(usuario=self.owner, aviso_aprobacion=False)
        self.owner.refresh_from_db()
        self.assertFalse(pa.push_permitido_por_tipo(self.owner, {'type': 'agente_ia_cotizacion_aceptada'}))
        self.assertTrue(pa.push_permitido_por_tipo(self.owner, {'type': 'creditos_bajos'}))

    def test_horario_de_silencio_cruza_medianoche(self):
        PreferenciasNotificacion.objects.create(usuario=self.owner, silencio_activo=True)
        self.owner.refresh_from_db()
        tz = ZoneInfo('America/Santiago')
        noche = datetime(2026, 12, 30, 23, 0, tzinfo=tz)
        dia = datetime(2026, 12, 30, 12, 0, tzinfo=tz)
        espera = pa.segundos_hasta_fin_silencio(self.owner, noche)
        self.assertGreater(espera, 8 * 3600)
        self.assertLessEqual(espera, 9 * 3600 + 60)
        self.assertEqual(pa.segundos_hasta_fin_silencio(self.owner, dia), 0)

    def test_ocultar_en_pantalla_bloqueada(self):
        self.assertEqual(pa.contenido_push_privado(self.owner, 'T', 'B'), ('T', 'B'))
        PreferenciasNotificacion.objects.create(usuario=self.owner, ocultar_bloqueada=True)
        self.owner.refresh_from_db()
        titulo, cuerpo = pa.contenido_push_privado(self.owner, 'Camila aprobó', 'Aprobó por $62.000')
        self.assertEqual(cuerpo, 'Tienes una actualización en Taller Los Álamos')
        self.assertNotIn('$', cuerpo)
