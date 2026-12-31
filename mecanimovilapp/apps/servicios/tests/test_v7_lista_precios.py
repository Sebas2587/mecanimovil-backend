import re
from decimal import Decimal

from django.core import mail
from unittest.mock import patch
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient, APITestCase

from mecanimovilapp.apps.servicios.calculo_precios_v7 import (
    calcular_total,
    con_iva_desde_neto,
    neto_desde_con_iva,
)
from mecanimovilapp.apps.servicios.models import OfertaServicio
from mecanimovilapp.apps.usuarios.models import MiembroTaller, Taller, Usuario
from mecanimovilapp.apps.usuarios.services.acceso_codigo import limpiar_rate_limit_fallback


class CalculoV7Tests(SimpleTestCase):
    def test_ejemplo_lamina_aceite(self):
        r = calcular_total(23800, 35700 + 11900)
        self.assertEqual(r['total_con_iva'], 71400)
        self.assertEqual(r['neto'], 60000)
        self.assertEqual(r['iva'], 11400)

    def test_descuento_monto_mano_de_obra(self):
        r = calcular_total(36000, 89000, 'monto', 6000, 'mano_obra')
        self.assertEqual(r['subtotal_con_iva'], 125000)
        self.assertEqual(r['descuento_con_iva'], 6000)
        self.assertEqual(r['total_con_iva'], 119000)
        self.assertEqual(r['neto'], 100000)
        self.assertEqual(r['iva'], 19000)

    def test_descuento_porcentaje_sobre_total_redondeo(self):
        r = calcular_total(23800, 11900, 'porcentaje', 10, 'total')
        self.assertEqual(r['descuento_con_iva'], 3570)
        self.assertEqual(r['total_con_iva'], 32130)
        self.assertEqual(r['neto'] + r['iva'], r['total_con_iva'])

    def test_porcentaje_con_redondeo_half_up(self):
        # 11.900 * 15% = 1.785 -> no; usar base que da ,5
        r = calcular_total(11990, 0, 'porcentaje', 15, 'total')
        self.assertEqual(r['descuento_con_iva'], 1799)  # 1798,5 -> 1799
        self.assertEqual(r['neto'] + r['iva'], r['total_con_iva'])

    def test_neto_mas_iva_siempre_cuadra_y_ida_vuelta(self):
        for g in list(range(1, 20000)) + [23800, 71400, 83300, 53550, 999999]:
            neto = neto_desde_con_iva(g)
            self.assertEqual(con_iva_desde_neto(neto), g)
            r = calcular_total(g, 0)
            self.assertEqual(r['neto'] + r['iva'], g)

    def test_descuentos_invalidos(self):
        with self.assertRaises(ValueError):
            calcular_total(10000, 0, 'monto', 20000, 'total')
        with self.assertRaises(ValueError):
            calcular_total(10000, 0, 'porcentaje', 120, 'total')
        with self.assertRaises(ValueError):
            calcular_total(10000, 5000, 'monto', 11000, 'mano_obra')


@override_settings(SECURE_SSL_REDIRECT=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ListaPreciosV7Tests(APITestCase):
    def setUp(self):
        cache.clear()
        p = patch('mecanimovilapp.apps.agente_ia.tasks.sincronizar_chunk_servicio_task.delay')
        p.start(); self.addCleanup(p.stop)
        self.dueno = Usuario.objects.create_user(username='dueno_lp', email='dueno.lp@example.com', password='x', es_mecanico=True)
        self.taller = Taller.objects.create(usuario=self.dueno, nombre='Taller Lista', onboarding_completado=True)
        self.sup_user = Usuario.objects.create_user(username='sup_lp', email='sup.lp@example.com', password='x', es_mecanico=True)
        self.sup = MiembroTaller.objects.create(taller=self.taller, usuario=self.sup_user, rol='supervisor', activo=True, permisos={'servicios': False})
        self.mec_user = Usuario.objects.create_user(username='mec_lp', email='mec.lp@example.com', password='x', es_mecanico=True)
        MiembroTaller.objects.create(taller=self.taller, usuario=self.mec_user, rol='mecanico', activo=True)

    def cliente(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def test_crear_guarda_neto_y_devuelve_con_iva(self):
        r = self.cliente(self.dueno).post('/api/servicios/lista-precios-v7/', {
            'servicio': 'Cambio de aceite y filtro',
            'mano_obra_con_iva': 23800,
            'duracion_minutos': 45,
            'repuestos': [
                {'nombre': 'Aceite sintético 5W-30', 'cantidad': 1, 'precio_con_iva': 35700},
                {'nombre': 'Filtro de aceite', 'cantidad': 1, 'precio_con_iva': 11900},
            ],
        }, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['total_con_iva'], 71400)
        self.assertEqual(r.data['neto'], 60000)
        oferta = OfertaServicio.objects.get(pk=r.data['id'])
        self.assertEqual(oferta.costo_mano_de_obra_sin_iva, Decimal('20000.00'))
        self.assertEqual(oferta.costo_repuestos_sin_iva, Decimal('40000.00'))
        self.assertEqual(int(oferta.precio_publicado_cliente), 71400)
        self.assertEqual(oferta.comision_mecanmovil, Decimal('0'))

    def test_rechaza_montos_con_decimales_y_mano_de_obra_vacia(self):
        c = self.cliente(self.dueno)
        r = c.post('/api/servicios/lista-precios-v7/', {'servicio': 'X', 'mano_obra_con_iva': '1000.5'}, format='json')
        self.assertEqual(r.status_code, 400)
        r = c.post('/api/servicios/lista-precios-v7/', {'servicio': 'X', 'mano_obra_con_iva': 0}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_editar_precio_y_desactivar(self):
        c = self.cliente(self.dueno)
        creado = c.post('/api/servicios/lista-precios-v7/', {'servicio': 'Rotación', 'mano_obra_con_iva': 11900}, format='json').data
        r = c.patch(f"/api/servicios/lista-precios-v7/{creado['id']}/", {'mano_obra_con_iva': 15000, 'activo': False}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['total_con_iva'], 15000)
        self.assertFalse(r.data['activo'])

    def test_permisos_por_rol(self):
        self.assertEqual(self.cliente(self.mec_user).get('/api/servicios/lista-precios-v7/').status_code, 403)
        self.assertEqual(self.cliente(self.sup_user).get('/api/servicios/lista-precios-v7/').status_code, 403)
        self.sup.permisos = {'servicios': True}
        self.sup.save()
        self.assertEqual(self.cliente(self.sup_user).get('/api/servicios/lista-precios-v7/').status_code, 200)
        self.assertEqual(self.cliente(self.dueno).get('/api/servicios/lista-precios-v7/').status_code, 200)
        self.assertEqual(APIClient().get('/api/servicios/lista-precios-v7/').status_code, 401)

    def test_no_ve_lista_de_otro_taller(self):
        otro = Usuario.objects.create_user(username='otro_lp', email='otro.lp@example.com', password='x', es_mecanico=True)
        Taller.objects.create(usuario=otro, nombre='Otro', onboarding_completado=True)
        creado = self.cliente(self.dueno).post('/api/servicios/lista-precios-v7/', {'servicio': 'Rotación', 'mano_obra_con_iva': 11900}, format='json').data
        r = self.cliente(otro).get(f"/api/servicios/lista-precios-v7/{creado['id']}/")
        self.assertEqual(r.status_code, 404)

    def test_calcular_endpoint(self):
        r = self.cliente(self.dueno).post('/api/servicios/lista-precios-v7/calcular/', {
            'mano_obra_con_iva': 36000, 'repuestos_con_iva': 89000,
            'descuento_tipo': 'monto', 'descuento_valor': 6000, 'descuento_base': 'mano_obra',
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['total_con_iva'], 119000)


@override_settings(SECURE_SSL_REDIRECT=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class RegistroTallerV7Tests(APITestCase):
    def setUp(self):
        cache.clear()
        limpiar_rate_limit_fallback()
        mail.outbox.clear()
        p = patch('mecanimovilapp.apps.agente_ia.tasks.sincronizar_chunk_servicio_task.delay')
        p.start(); self.addCleanup(p.stop)

    def _codigo(self):
        return re.search(r'\b(\d{6})\b', mail.outbox[-1].body).group(1)

    def test_registro_completo_en_cuatro_pasos(self):
        c = APIClient()
        r = c.post('/api/usuarios/registro-taller-v7/solicitar-codigo/', {'email': 'nuevo@example.com'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        r = c.post('/api/usuarios/registro-taller-v7/verificar-codigo/', {'email': 'nuevo@example.com', 'codigo': self._codigo()}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['rol_taller'], 'mandante')
        c.credentials(HTTP_AUTHORIZATION=f"Token {r.data['token']}")
        r = c.patch('/api/usuarios/registro-taller-v7/', {'nombre': 'Taller Los Álamos', 'telefono': '9 8765 4321'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['telefono'], '+56987654321')
        r = c.patch('/api/usuarios/registro-taller-v7/', {'calle': 'Av. Vicuña Mackenna 7100', 'comuna': 'La Florida', 'ciudad': 'Santiago'}, format='json')
        self.assertEqual(r.data['direccion']['comuna'], 'La Florida')
        self.assertFalse(r.data['completado'])
        r = c.post('/api/usuarios/registro-taller-v7/completar/', {'servicios': ['aceite', 'escaner']}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['completado'])
        self.assertEqual(r.data['servicios_activos'], 2)
        self.assertEqual(len(r.data['horarios']), 7)
        lista = c.get('/api/servicios/lista-precios-v7/').data['servicios']
        aceite = next(s for s in lista if s['servicio'] == 'Cambio de aceite y filtro')
        self.assertEqual(aceite['total_con_iva'], 23800 + 8925 * 4 + 11900)

    def test_codigo_incorrecto_y_correo_existente(self):
        c = APIClient()
        c.post('/api/usuarios/registro-taller-v7/solicitar-codigo/', {'email': 'otro.nuevo@example.com'}, format='json')
        r = c.post('/api/usuarios/registro-taller-v7/verificar-codigo/', {'email': 'otro.nuevo@example.com', 'codigo': '000000'}, format='json')
        self.assertEqual(r.status_code, 400)
        Usuario.objects.create_user(username='ya', email='ya@example.com', password='x')
        r = c.post('/api/usuarios/registro-taller-v7/solicitar-codigo/', {'email': 'ya@example.com'}, format='json')
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.data['cuenta_existente'])

    def test_mecanico_no_completa_registro(self):
        dueno = Usuario.objects.create_user(username='d_reg', email='d.reg@example.com', password='x', es_mecanico=True)
        taller = Taller.objects.create(usuario=dueno, nombre='T', onboarding_completado=True)
        mec = Usuario.objects.create_user(username='m_reg', email='m.reg@example.com', password='x', es_mecanico=True)
        MiembroTaller.objects.create(taller=taller, usuario=mec, rol='mecanico', activo=True)
        c = APIClient()
        c.force_authenticate(mec)
        self.assertEqual(c.get('/api/usuarios/registro-taller-v7/').status_code, 403)
