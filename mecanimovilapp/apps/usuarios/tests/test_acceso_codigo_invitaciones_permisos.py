"""
Tests para:
1. Ingreso con código por correo (OTP): expiración, intentos, reutilización, invalidación, rate limit, anti-enumeración, estados de usuario/miembro.
2. Invitaciones al equipo: permisos, reenvío, revocación, aceptación (cuenta nueva y existente), duplicados, otro taller, token de un solo uso.
3. Cumplimiento de permisos nuevos: cotizaciones, cobros (y costos internos solo para dueño y finanzas), agenda.
"""
from __future__ import annotations

import re
from datetime import date, time, timedelta
from urllib.parse import parse_qs, urlparse

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from mecanimovilapp.apps.ordenes.models import (
    CitaAgendaPersonal,
    CitaAgendaPersonalDetalle,
    CotizacionCanal,
)
from mecanimovilapp.apps.servicios.models import CategoriaServicio
from mecanimovilapp.apps.usuarios.services.acceso_codigo import limpiar_rate_limit_fallback
from mecanimovilapp.apps.usuarios.models import (
    CodigoAccesoEmail,
    InvitacionMiembroTaller,
    MiembroTaller,
    PERMISOS_SUPERVISOR_KEYS,
    Taller,
    Usuario,
    default_permisos_supervisor,
)


def _extraer_codigo_de_correo(body: str) -> str:
    m = re.search(r'\b(\d{6})\b', body)
    assert m is not None, f'No se encontró código de 6 dígitos en: {body}'
    return m.group(1)


def _extraer_token_de_correo(body: str) -> str:
    m = re.search(r'token=([A-Za-z0-9_\-]+)', body)
    assert m is not None, f'No se encontró token de invitación en: {body}'
    return m.group(1)


@override_settings(SECURE_SSL_REDIRECT=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class AccesoCodigoEmailTests(APITestCase):
    def setUp(self):
        cache.clear()
        limpiar_rate_limit_fallback()
        mail.outbox.clear()
        self.owner = Usuario.objects.create_user(
            username='dueno_otp',
            email='dueno.otp@example.com',
            password='Password123!',
            first_name='Sebastián',
            es_mecanico=True,
        )
        self.taller = Taller.objects.create(
            usuario=self.owner,
            nombre='Taller OTP Test',
            telefono='+56911111111',
        )
        self.cat = CategoriaServicio.objects.create(nombre='Frenos OTP')

        self.mec_user = Usuario.objects.create_user(
            username='mec_otp',
            email='mec.otp@example.com',
            password='Password123!',
            first_name='Nicolás',
            es_mecanico=True,
        )
        self.mec = MiembroTaller.objects.create(
            taller=self.taller,
            usuario=self.mec_user,
            rol='mecanico',
            nombre='Nicolás',
            activo=True,
        )
        self.mec.especialidades.add(self.cat)

        self.client_user = Usuario.objects.create_user(
            username='cliente_otp',
            email='cliente.otp@example.com',
            password='Password123!',
            es_mecanico=False,
        )
        self.api = APIClient()

    def test_flujo_completo_codigo_hash_y_un_solo_uso(self):
        resp = APIClient().post(
            '/api/usuarios/login-codigo/solicitar/',
            {'email': 'DUENO.OTP@example.com'},
            format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        codigo = _extraer_codigo_de_correo(mail.outbox[0].body)

        # El código no debe guardarse en texto plano en la BD
        reg = CodigoAccesoEmail.objects.get(email='dueno.otp@example.com')
        self.assertNotIn(codigo, reg.codigo_hash)

        # Verificar código correcto entrega token y user con rol_taller='mandante'
        ver = APIClient().post(
            '/api/usuarios/login-codigo/verificar/',
            {'email': 'dueno.otp@example.com', 'codigo': codigo},
            format='json',
        )
        self.assertEqual(ver.status_code, 200, ver.data)
        self.assertIn('token', ver.data)
        self.assertEqual(ver.data['user']['email'], 'dueno.otp@example.com')
        self.assertEqual(ver.data['user']['rol_taller'], 'mandante')
        self.assertEqual(ver.data['user']['taller_id'], self.taller.id)

        # Reutilización del mismo código debe fallar
        reuso = APIClient().post(
            '/api/usuarios/login-codigo/verificar/',
            {'email': 'dueno.otp@example.com', 'codigo': codigo},
            format='json',
        )
        self.assertEqual(reuso.status_code, 400)

    def test_anti_enumeracion_cuenta_inexistente_y_no_proveedor(self):
        r_existe = APIClient().post(
            '/api/usuarios/login-codigo/solicitar/',
            {'email': 'dueno.otp@example.com'},
            format='json',
        )
        r_no_existe = APIClient().post(
            '/api/usuarios/login-codigo/solicitar/',
            {'email': 'noexiste@example.com'},
            format='json',
        )
        r_cliente = APIClient().post(
            '/api/usuarios/login-codigo/solicitar/',
            {'email': 'cliente.otp@example.com'},
            format='json',
        )
        self.assertEqual(r_existe.status_code, 200)
        self.assertEqual(r_no_existe.status_code, 200)
        self.assertEqual(r_cliente.status_code, 200)
        self.assertEqual(r_existe.data, r_no_existe.data)
        self.assertEqual(r_existe.data, r_cliente.data)
        # Solo se envió correo al proveedor válido
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['dueno.otp@example.com'])

    def test_nuevo_codigo_invalida_anterior(self):
        APIClient().post('/api/usuarios/login-codigo/solicitar/', {'email': 'dueno.otp@example.com'}, format='json')
        codigo1 = _extraer_codigo_de_correo(mail.outbox[0].body)

        APIClient().post('/api/usuarios/login-codigo/solicitar/', {'email': 'dueno.otp@example.com'}, format='json')
        codigo2 = _extraer_codigo_de_correo(mail.outbox[1].body)

        r1 = APIClient().post(
            '/api/usuarios/login-codigo/verificar/',
            {'email': 'dueno.otp@example.com', 'codigo': codigo1},
            format='json',
        )
        self.assertEqual(r1.status_code, 400)

        r2 = APIClient().post(
            '/api/usuarios/login-codigo/verificar/',
            {'email': 'dueno.otp@example.com', 'codigo': codigo2},
            format='json',
        )
        self.assertEqual(r2.status_code, 200)

    def test_expiracion_y_limite_intentos(self):
        APIClient().post('/api/usuarios/login-codigo/solicitar/', {'email': 'dueno.otp@example.com'}, format='json')
        codigo = _extraer_codigo_de_correo(mail.outbox[0].body)
        reg = CodigoAccesoEmail.objects.get(email='dueno.otp@example.com')

        # Expirado
        reg.expira_en = timezone.now() - timedelta(seconds=1)
        reg.save(update_fields=['expira_en'])
        r_exp = APIClient().post(
            '/api/usuarios/login-codigo/verificar/',
            {'email': 'dueno.otp@example.com', 'codigo': codigo},
            format='json',
        )
        self.assertEqual(r_exp.status_code, 400)

        # Límite de intentos (5 fallos bloquean el código)
        mail.outbox.clear()
        APIClient().post('/api/usuarios/login-codigo/solicitar/', {'email': 'dueno.otp@example.com'}, format='json')
        codigo_ok = _extraer_codigo_de_correo(mail.outbox[0].body)
        codigo_malo = '000000' if codigo_ok != '000000' else '999999'

        for _ in range(5):
            r_bad = APIClient().post(
                '/api/usuarios/login-codigo/verificar/',
                {'email': 'dueno.otp@example.com', 'codigo': codigo_malo},
                format='json',
            )
            self.assertEqual(r_bad.status_code, 400)

        # Incluso el código correcto ahora falla porque se agotaron los intentos
        r_blocked = APIClient().post(
            '/api/usuarios/login-codigo/verificar/',
            {'email': 'dueno.otp@example.com', 'codigo': codigo_ok},
            format='json',
        )
        self.assertEqual(r_blocked.status_code, 400)

    def test_rate_limit_correo_e_ip(self):
        # 5 solicitudes permitidas por correo, 6ta devuelve 429
        for i in range(5):
            r = APIClient().post(
                '/api/usuarios/login-codigo/solicitar/',
                {'email': 'dueno.otp@example.com'},
                format='json',
                REMOTE_ADDR='10.0.0.1',
            )
            self.assertEqual(r.status_code, 200, f'fallo en solicitud {i}')
        r6 = APIClient().post(
            '/api/usuarios/login-codigo/solicitar/',
            {'email': 'dueno.otp@example.com'},
            format='json',
            REMOTE_ADDR='10.0.0.1',
        )
        self.assertEqual(r6.status_code, 429)

        # Rate limit por IP (20 solicitudes con correos distintos, 21ra devuelve 429)
        cache.clear()
        limpiar_rate_limit_fallback()
        for i in range(20):
            r = APIClient().post(
                '/api/usuarios/login-codigo/solicitar/',
                {'email': f'user{i}@example.com'},
                format='json',
                REMOTE_ADDR='10.0.0.99',
            )
            self.assertEqual(r.status_code, 200)
        r21 = APIClient().post(
            '/api/usuarios/login-codigo/solicitar/',
            {'email': 'user20@example.com'},
            format='json',
            REMOTE_ADDR='10.0.0.99',
        )
        self.assertEqual(r21.status_code, 429)

    def test_respeta_usuario_inactivo_y_mecanico_deshabilitado(self):
        # Solicitar código para mecánico activo
        APIClient().post('/api/usuarios/login-codigo/solicitar/', {'email': 'mec.otp@example.com'}, format='json')
        codigo_mec = _extraer_codigo_de_correo(mail.outbox[0].body)

        # Deshabilitar mecánico antes de verificar
        self.mec.activo = False
        self.mec.save(update_fields=['activo'])
        r_mec = APIClient().post(
            '/api/usuarios/login-codigo/verificar/',
            {'email': 'mec.otp@example.com', 'codigo': codigo_mec},
            format='json',
        )
        self.assertEqual(r_mec.status_code, 403)

        # Usuario inactivo tampoco puede entrar
        mail.outbox.clear()
        APIClient().post('/api/usuarios/login-codigo/solicitar/', {'email': 'dueno.otp@example.com'}, format='json')
        codigo_owner = _extraer_codigo_de_correo(mail.outbox[0].body)
        self.owner.is_active = False
        self.owner.save(update_fields=['is_active'])
        r_inact = APIClient().post(
            '/api/usuarios/login-codigo/verificar/',
            {'email': 'dueno.otp@example.com', 'codigo': codigo_owner},
            format='json',
        )
        self.assertEqual(r_inact.status_code, 403)

    def test_login_contrasena_sigue_intacto(self):
        r = APIClient().post(
            '/api/usuarios/login-proveedor/',
            {'username': 'dueno.otp@example.com', 'password': 'Password123!'},
            format='json',
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn('token', r.data)


@override_settings(SECURE_SSL_REDIRECT=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class InvitacionesEquipoTests(APITestCase):
    def setUp(self):
        mail.outbox.clear()
        self.owner = Usuario.objects.create_user(
            username='dueno_inv',
            email='dueno.inv@example.com',
            password='Password123!',
            first_name='Sebastián',
            es_mecanico=True,
        )
        self.taller = Taller.objects.create(
            usuario=self.owner,
            nombre='Taller Los Álamos',
            telefono='+56987654321',
        )
        self.cat = CategoriaServicio.objects.create(nombre='Motor Inv')

        # Otro taller
        self.owner2 = Usuario.objects.create_user(
            username='dueno_otro',
            email='otro.taller@example.com',
            password='Password123!',
            es_mecanico=True,
        )
        self.taller2 = Taller.objects.create(
            usuario=self.owner2,
            nombre='Otro Taller',
            telefono='+56922222222',
        )

        # Supervisor con permiso 'mecanicos'
        self.sup_user = Usuario.objects.create_user(
            username='sup_inv',
            email='sup.inv@example.com',
            password='Password123!',
            es_mecanico=True,
        )
        self.sup = MiembroTaller.objects.create(
            taller=self.taller,
            usuario=self.sup_user,
            rol='supervisor',
            nombre='Sup Inv',
            activo=True,
            permisos=default_permisos_supervisor(),
        )

        # Mecánico
        self.mec_user = Usuario.objects.create_user(
            username='mec_inv',
            email='mec.inv@example.com',
            password='Password123!',
            es_mecanico=True,
        )
        self.mec = MiembroTaller.objects.create(
            taller=self.taller,
            usuario=self.mec_user,
            rol='mecanico',
            nombre='Mec Inv',
            activo=True,
        )
        self.mec.especialidades.add(self.cat)

        self.c_owner = APIClient()
        self.c_owner.force_authenticate(user=self.owner)
        self.c_sup = APIClient()
        self.c_sup.force_authenticate(user=self.sup_user)
        self.c_mec = APIClient()
        self.c_mec.force_authenticate(user=self.mec_user)
        self.c_owner2 = APIClient()
        self.c_owner2.force_authenticate(user=self.owner2)
        self.c_anon = APIClient()

    def test_permisos_invitar_y_aceptar_nueva_cuenta(self):
        # Mecánico no puede listar ni invitar
        self.assertEqual(self.c_mec.get('/api/usuarios/taller/invitaciones/').status_code, 403)
        self.assertEqual(
            self.c_mec.post('/api/usuarios/taller/invitaciones/', {'email': 'nuevo@example.com'}, format='json').status_code,
            403,
        )

        # Supervisor sin permiso mecanicos no puede invitar
        self.sup.permisos['mecanicos'] = False
        self.sup.save(update_fields=['permisos'])
        self.assertEqual(
            self.c_sup.post('/api/usuarios/taller/invitaciones/', {'email': 'nuevo@example.com'}, format='json').status_code,
            403,
        )
        # Restaurar permiso mecanicos
        self.sup.permisos['mecanicos'] = True
        self.sup.save(update_fields=['permisos'])

        # Supervisor NO puede invitar a otro supervisor
        r_sup_sup = self.c_sup.post(
            '/api/usuarios/taller/invitaciones/',
            {'email': 'otrosup@example.com', 'rol': 'supervisor'},
            format='json',
        )
        self.assertEqual(r_sup_sup.status_code, 403)

        # Supervisor SÍ puede invitar mecánico
        r_create = self.c_sup.post(
            '/api/usuarios/taller/invitaciones/',
            {'email': 'matias@example.com', 'nombre': 'Matías Soto', 'rol': 'mecanico', 'especialidades': [self.cat.id]},
            format='json',
        )
        self.assertEqual(r_create.status_code, 201, r_create.data)
        self.assertEqual(len(mail.outbox), 1)
        token = _extraer_token_de_correo(mail.outbox[0].body)

        # Token no está en texto plano en BD
        inv = InvitacionMiembroTaller.objects.get(email='matias@example.com')
        self.assertNotEqual(inv.token_hash, token)

        # Validar invitación
        r_val = self.c_anon.post('/api/usuarios/invitaciones/validar/', {'token': token}, format='json')
        self.assertEqual(r_val.status_code, 200)
        self.assertEqual(r_val.data['taller_nombre'], 'Taller Los Álamos')
        self.assertTrue(r_val.data['requiere_crear_cuenta'])

        # Aceptar invitación crea Usuario y MiembroTaller
        r_acc = self.c_anon.post(
            '/api/usuarios/invitaciones/aceptar/',
            {'token': token, 'nombre': 'Matías Soto'},
            format='json',
        )
        self.assertEqual(r_acc.status_code, 200, r_acc.data)
        self.assertIn('token', r_acc.data)
        self.assertEqual(r_acc.data['user']['rol_taller'], 'mecanico')
        self.assertEqual(r_acc.data['user']['taller_id'], self.taller.id)
        self.assertTrue(MiembroTaller.objects.filter(taller=self.taller, usuario__email='matias@example.com', rol='mecanico').exists())

        # Un solo uso: re-aceptar falla
        r_again = self.c_anon.post('/api/usuarios/invitaciones/aceptar/', {'token': token}, format='json')
        self.assertEqual(r_again.status_code, 400)

    def test_aceptar_vincula_cuenta_existente_y_evita_duplicados_y_otro_taller(self):
        # Cuenta existente sin taller
        existente = Usuario.objects.create_user(
            username='existing_mec',
            email='existente@example.com',
            password='Password123!',
            first_name='Andrés',
        )
        r1 = self.c_owner.post(
            '/api/usuarios/taller/invitaciones/',
            {'email': 'existente@example.com', 'rol': 'mecanico'},
            format='json',
        )
        self.assertEqual(r1.status_code, 201)

        # Duplicado pendiente -> 400
        r_dup = self.c_owner.post(
            '/api/usuarios/taller/invitaciones/',
            {'email': 'existente@example.com', 'rol': 'mecanico'},
            format='json',
        )
        self.assertEqual(r_dup.status_code, 400)

        # Invitar a correo de otro taller -> 400
        r_otro = self.c_owner.post(
            '/api/usuarios/taller/invitaciones/',
            {'email': 'otro.taller@example.com', 'rol': 'mecanico'},
            format='json',
        )
        self.assertEqual(r_otro.status_code, 400)

        # Otro taller no puede reenviar ni revocar nuestra invitación -> 404
        inv_id = r1.data['id']
        self.assertEqual(self.c_owner2.post(f'/api/usuarios/taller/invitaciones/{inv_id}/reenviar/').status_code, 404)
        self.assertEqual(self.c_owner2.post(f'/api/usuarios/taller/invitaciones/{inv_id}/revocar/').status_code, 404)

        # Aceptar vincula cuenta existente, solo con la sesión de esa misma cuenta
        token = _extraer_token_de_correo(mail.outbox[0].body)
        r_sin_sesion = self.c_anon.post('/api/usuarios/invitaciones/aceptar/', {'token': token}, format='json')
        self.assertEqual(r_sin_sesion.status_code, 403, r_sin_sesion.data)
        self.assertNotIn('token', r_sin_sesion.data)
        c_otro = APIClient()
        c_otro.force_authenticate(user=self.owner)
        r_otro_usuario = c_otro.post('/api/usuarios/invitaciones/aceptar/', {'token': token}, format='json')
        self.assertEqual(r_otro_usuario.status_code, 403, r_otro_usuario.data)
        self.assertFalse(MiembroTaller.objects.filter(taller=self.taller, usuario=existente).exists())
        c_existente = APIClient()
        c_existente.force_authenticate(user=existente)
        r_acc = c_existente.post('/api/usuarios/invitaciones/aceptar/', {'token': token}, format='json')
        self.assertEqual(r_acc.status_code, 200, r_acc.data)
        self.assertEqual(r_acc.data['user']['id'], existente.id)
        self.assertTrue(MiembroTaller.objects.filter(taller=self.taller, usuario=existente).exists())

        # Ya es miembro -> volver a invitar da 400
        r_ya = self.c_owner.post(
            '/api/usuarios/taller/invitaciones/',
            {'email': 'existente@example.com', 'rol': 'mecanico'},
            format='json',
        )
        self.assertEqual(r_ya.status_code, 400)

    def test_reenviar_y_revocar_invitacion(self):
        r = self.c_owner.post(
            '/api/usuarios/taller/invitaciones/',
            {'email': 'felipe@example.com', 'nombre': 'Felipe Torres', 'rol': 'mecanico'},
            format='json',
        )
        self.assertEqual(r.status_code, 201)
        inv_id = r.data['id']
        token1 = _extraer_token_de_correo(mail.outbox[0].body)

        # Reenviar rota token
        r_reenv = self.c_owner.post(f'/api/usuarios/taller/invitaciones/{inv_id}/reenviar/')
        self.assertEqual(r_reenv.status_code, 200)
        self.assertEqual(r_reenv.data['reenvios'], 1)
        token2 = _extraer_token_de_correo(mail.outbox[1].body)
        self.assertNotEqual(token1, token2)

        # Token anterior ya no sirve; token nuevo sí
        self.assertEqual(self.c_anon.post('/api/usuarios/invitaciones/validar/', {'token': token1}, format='json').status_code, 400)
        self.assertEqual(self.c_anon.post('/api/usuarios/invitaciones/validar/', {'token': token2}, format='json').status_code, 200)

        # Revocar invalida el token nuevo
        r_rev = self.c_owner.post(f'/api/usuarios/taller/invitaciones/{inv_id}/revocar/')
        self.assertEqual(r_rev.status_code, 200)
        self.assertEqual(r_rev.data['estado'], 'revocada')
        self.assertEqual(self.c_anon.post('/api/usuarios/invitaciones/validar/', {'token': token2}, format='json').status_code, 400)


@override_settings(SECURE_SSL_REDIRECT=False)
class PermisosNuevosSupervisorTests(APITestCase):
    def setUp(self):
        self.owner = Usuario.objects.create_user(
            username='dueno_perm',
            email='dueno.perm@example.com',
            password='Password123!',
            es_mecanico=True,
        )
        self.taller = Taller.objects.create(
            usuario=self.owner,
            nombre='Taller Permisos',
            telefono='+56933333333',
        )
        self.sup_user = Usuario.objects.create_user(
            username='sup_perm',
            email='sup.perm@example.com',
            password='Password123!',
            es_mecanico=True,
        )
        self.sup = MiembroTaller.objects.create(
            taller=self.taller,
            usuario=self.sup_user,
            rol='supervisor',
            nombre='Supervisor Perm',
            activo=True,
            permisos=default_permisos_supervisor(),
        )
        self.mec_user = Usuario.objects.create_user(
            username='mec_perm',
            email='mec.perm@example.com',
            password='Password123!',
            es_mecanico=True,
        )
        self.cat = CategoriaServicio.objects.create(nombre='Frenos Perm')
        self.mec = MiembroTaller.objects.create(
            taller=self.taller,
            usuario=self.mec_user,
            rol='mecanico',
            nombre='Mec Perm',
            activo=True,
        )
        self.mec.especialidades.add(self.cat)

        self.cot = CotizacionCanal.objects.create(
            es_libre=True,
            taller=self.taller,
            creado_por=self.owner,
            estado='aceptada',
            cliente_nombre='Cliente Perm',
            servicio_nombre='Cambio de aceite',
            mano_obra_clp=50000,
            costo_repuestos_clp=0,
            total_clp=50000,
            token='tok-perm-50000',
        )
        self.cita = CitaAgendaPersonal.objects.create(
            taller=self.taller,
            cotizacion_canal_origen=self.cot,
            creado_por=self.owner,
            fecha_servicio=date(2026, 3, 10),
            hora_servicio=time(10, 0),
            tipo_servicio='taller',
            estado='activa',
        )
        CitaAgendaPersonalDetalle.objects.create(
            cita=self.cita,
            cliente_nombre='Cliente Perm',
            vehiculo_marca='Toyota',
            vehiculo_modelo='Corolla',
            vehiculo_patente='ABCD12',
            servicio_nombre='Cambio de aceite',
        )

        self.c_owner = APIClient()
        self.c_owner.force_authenticate(user=self.owner)
        self.c_sup = APIClient()
        self.c_sup.force_authenticate(user=self.sup_user)
        self.c_mec = APIClient()
        self.c_mec.force_authenticate(user=self.mec_user)

    def test_permiso_cotizaciones_y_pipeline(self):
        self.assertIn('cotizaciones', PERMISOS_SUPERVISOR_KEYS)
        self.assertIn('cobros', PERMISOS_SUPERVISOR_KEYS)

        # Con cotizaciones=True el supervisor puede ver cotizaciones y pipeline
        self.assertEqual(self.c_sup.get('/api/ordenes/cotizaciones-canal/').status_code, 200)
        self.assertEqual(self.c_sup.get('/api/ordenes/pipeline-comercial/').status_code, 200)

        # Sin cotizaciones -> 403
        self.sup.permisos['cotizaciones'] = False
        self.sup.save(update_fields=['permisos'])
        self.assertEqual(self.c_sup.get('/api/ordenes/cotizaciones-canal/').status_code, 403)
        self.assertEqual(self.c_sup.get('/api/ordenes/cotizaciones-canal-plantillas/').status_code, 403)
        self.assertEqual(self.c_sup.get('/api/ordenes/pipeline-comercial/').status_code, 403)

        # Mecánico -> 403 en cotizaciones; el pipeline conserva el acceso previo del mecánico
        self.assertEqual(self.c_mec.get('/api/ordenes/cotizaciones-canal/').status_code, 403)
        self.assertNotEqual(self.c_mec.get('/api/ordenes/pipeline-comercial/').status_code, 403)

    def test_permiso_cobros_y_restriccion_costos(self):
        # Con cobros=True supervisor puede ver caja (sin costos) y registrar cobro
        r_caja = self.c_sup.get('/api/ordenes/caja/', {'desde': '2026-03-01', 'hasta': '2026-03-31'})
        self.assertEqual(r_caja.status_code, 200)

        r_cobro = self.c_sup.post(
            '/api/ordenes/caja/cobros/',
            {
                'ancla_tipo': 'cita',
                'ancla_id': str(self.cita.id),
                'tipo': 'entrada',
                'monto_clp': 20000,
                'fecha_efectiva': '2026-03-10',
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY='sup-cobro-1',
        )
        self.assertEqual(r_cobro.status_code, 201, r_cobro.data)

        # Cobros no da acceso a costos internos
        self.sup.permisos['finanzas'] = False
        self.sup.save(update_fields=['permisos'])
        r_costo_sup = self.c_sup.post(
            '/api/ordenes/caja/costos/',
            {
                'ancla_tipo': 'cita',
                'ancla_id': str(self.cita.id),
                'componente': 'repuestos',
                'tipo': 'registrado',
                'monto_clp': 10000,
            },
            format='json',
        )
        self.assertEqual(r_costo_sup.status_code, 403)

        r_costo_owner = self.c_owner.post(
            '/api/ordenes/caja/costos/',
            {
                'ancla_tipo': 'cita',
                'ancla_id': str(self.cita.id),
                'componente': 'repuestos',
                'tipo': 'registrado',
                'monto_clp': 10000,
            },
            format='json',
        )
        self.assertEqual(r_costo_owner.status_code, 201)

        # Sin cobros ni finanzas el supervisor recibe 403 en caja; registrar cobros exige cobros
        self.sup.permisos['cobros'] = False
        self.sup.save(update_fields=['permisos'])
        self.assertEqual(
            self.c_sup.get('/api/ordenes/caja/', {'desde': '2026-03-01', 'hasta': '2026-03-31'}).status_code,
            403,
        )
        self.assertEqual(
            self.c_sup.post(
                '/api/ordenes/caja/cobros/',
                {
                    'ancla_tipo': 'cita',
                    'ancla_id': str(self.cita.id),
                    'tipo': 'entrada',
                    'monto_clp': 10000,
                    'fecha_efectiva': '2026-03-10',
                },
                format='json',
                HTTP_IDEMPOTENCY_KEY='sup-cobro-2',
            ).status_code,
            403,
        )

    def test_permiso_agenda_supervisor(self):
        # El permiso agenda no se exigía antes en el backend: un supervisor con agenda=False
        # conserva el acceso que ya tenía a la agenda personal.
        self.sup.permisos['agenda'] = False
        self.sup.save(update_fields=['permisos'])
        r_patch = self.c_sup.patch(
            f'/api/ordenes/citas-agenda-personal/{self.cita.id}/',
            {'notas': 'Supervisor sin agenda explícita'},
            format='json',
        )
        self.assertNotEqual(r_patch.status_code, 403, r_patch.data)
        r_asig = self.c_sup.post(
            f'/api/ordenes/citas-agenda-personal/{self.cita.id}/asignar-mecanico/',
            {'miembro_taller_id': self.mec.id},
            format='json',
        )
        self.assertNotEqual(r_asig.status_code, 403)

    def test_ip_no_se_puede_falsificar_con_x_forwarded_for(self):
        from mecanimovilapp.apps.usuarios.services.acceso_codigo import obtener_ip_cliente
        from django.test import RequestFactory
        rf = RequestFactory()
        req = rf.post('/', HTTP_X_FORWARDED_FOR='1.2.3.4, 10.0.0.7', REMOTE_ADDR='10.0.0.1')
        self.assertEqual(obtener_ip_cliente(req), '10.0.0.7')
        req = rf.post('/', HTTP_X_FORWARDED_FOR='no-es-ip', REMOTE_ADDR='10.0.0.1')
        self.assertEqual(obtener_ip_cliente(req), '10.0.0.1')

        cache.clear()
        limpiar_rate_limit_fallback()
        for i in range(20):
            r = APIClient().post(
                '/api/usuarios/login-codigo/solicitar/',
                {'email': f'spoof{i}@example.com'},
                format='json',
                REMOTE_ADDR='10.0.0.50',
                HTTP_X_FORWARDED_FOR=f'6.6.6.{i}, 10.0.0.50',
            )
            self.assertEqual(r.status_code, 200)
        r21 = APIClient().post(
            '/api/usuarios/login-codigo/solicitar/',
            {'email': 'spoof21@example.com'},
            format='json',
            REMOTE_ADDR='10.0.0.50',
            HTTP_X_FORWARDED_FOR='8.8.8.8, 10.0.0.50',
        )
        self.assertEqual(r21.status_code, 429)

    def test_limite_de_verificaciones_por_correo(self):
        cache.clear()
        limpiar_rate_limit_fallback()
        codigos = []
        for i in range(11):
            r = APIClient().post(
                '/api/usuarios/login-codigo/verificar/',
                {'email': 'limite.ver@example.com', 'codigo': '000000'},
                format='json',
                REMOTE_ADDR=f'10.1.0.{i}',
            )
            codigos.append(r.status_code)
        self.assertEqual(codigos[-1], 429, codigos)


@override_settings(SECURE_SSL_REDIRECT=False)
class CostosInternosCajaTests(APITestCase):
    setUp = PermisosNuevosSupervisorTests.setUp

    def _preparar(self):
        from mecanimovilapp.apps.ordenes.models_caja import CostoTaller
        from mecanimovilapp.apps.ordenes.services.caja_taller import registrar_costo

        self.cot.repuestos = [{
            'id': 'filtro',
            'nombre': 'Filtro',
            'cantidad': 1,
            'precio_unitario_clp': 8000,
            'costo_unitario_clp': 4321,
        }]
        self.cot.save(update_fields=['repuestos'])
        self.cita.miembro_taller = self.mec
        self.cita.save(update_fields=['miembro_taller'])
        cobro = self.c_owner.post(
            '/api/ordenes/caja/cobros/',
            {
                'ancla_tipo': 'cita',
                'ancla_id': str(self.cita.id),
                'tipo': 'entrada',
                'monto_clp': 20000,
                'fecha_efectiva': '2026-03-10',
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY='costos-cobro-inicial',
        )
        self.assertEqual(cobro.status_code, 201, cobro.data)
        registrar_costo(
            taller=self.taller,
            usuario=self.owner,
            ancla_tipo='cita',
            ancla_id=str(self.cita.id),
            componente='repuestos',
            tipo='registrado',
            monto_clp=7654,
        )
        return CostoTaller

    def _verificar(self, user, client, permitido):
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_crud import (
            consultar_entidad_taller,
            ejecutar_accion_taller,
        )
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_operacion import consultar_caja_taller

        CostoTaller = self._preparar()
        params = {'desde': '2026-03-01', 'hasta': '2026-03-31'}

        def comprobar_lectura():
            vista = client.get('/api/ordenes/caja/', params)
            self.assertEqual(vista.status_code, 200, vista.data)
            casos = vista.data['casos']['results']
            self.assertEqual(len(casos), 1, vista.data)
            caso = casos[0]
            self.assertEqual(caso['repuestos_cobrados_clp'], 8000)
            if permitido:
                self.assertEqual(
                    caso['costo_registrado_clp'],
                    CostoTaller.objects.get(taller=self.taller, vigente=True, tipo='registrado').monto_clp,
                )
                self.assertIn('costo_estimado_clp', caso)
                self.assertIn('margen_real_clp', caso)
                self.assertEqual(caso['repuestos_costo_clp'], 4321)
                self.assertEqual(caso['repuestos_margen_clp'], 3679)
                self.assertEqual(vista.data['resumen']['repuestos_costo_clp'], 4321)
            else:
                for campo in (
                    'costo_registrado_clp', 'costo_estimado_clp', 'resultado_caja_clp',
                    'margen_real_clp', 'margen_contratado_clp', 'margen_estimado_clp',
                    'margen_faltantes',
                ):
                    self.assertNotIn(campo, caso)
                for fila in (caso, vista.data['resumen']):
                    self.assertIsNone(fila['repuestos_costo_clp'])
                    self.assertIsNone(fila['repuestos_margen_clp'])

        comprobar_lectura()
        registro = client.post(
            '/api/ordenes/caja/costos/',
            {
                'ancla_tipo': 'cita',
                'ancla_id': str(self.cita.id),
                'componente': 'repuestos',
                'tipo': 'registrado',
                'monto_clp': 9000,
            },
            format='json',
        )
        self.assertEqual(registro.status_code, 201 if permitido else 403, registro.data)
        vigente = CostoTaller.objects.get(taller=self.taller, vigente=True)
        self.assertEqual(vigente.monto_clp, 9000 if permitido else 7654)
        if permitido:
            self.assertEqual(vigente.creado_por_id, user.pk)
        comprobar_lectura()

        agente = consultar_entidad_taller(self.taller, entidad='costos_caja', user=user)
        caja_agente = consultar_caja_taller(
            self.taller, user, desde='2026-03-01', hasta='2026-03-31',
        )['caja']
        if permitido:
            self.assertEqual([c['monto_clp'] for c in agente['registros']], [9000])
            self.assertEqual(caja_agente['repuestos_costo_clp'], 4321)
        else:
            self.assertEqual(agente['error'], 'sin_permiso')
            self.assertNotIn('registros', agente)
            self.assertNotIn('repuestos_costo_clp', caja_agente)
            self.assertNotIn('repuestos_margen_clp', caja_agente)

        accion = ejecutar_accion_taller(
            self.taller,
            None,
            {
                'entidad': 'costos_caja',
                'subaccion': 'crear',
                'datos': {
                    'ancla_tipo': 'cita',
                    'ancla_id': str(self.cita.id),
                    'componente': 'repuestos',
                    'tipo': 'estimado',
                    'monto_clp': 6000,
                },
            },
            user,
        )
        self.assertEqual(
            CostoTaller.objects.filter(taller=self.taller, tipo='estimado').exists(),
            permitido,
            accion,
        )
        if not permitido:
            self.assertEqual(accion['error'], 'sin_permiso')

    def test_dueno_ve_y_registra_costos(self):
        self._verificar(self.owner, self.c_owner, True)

    def test_supervisor_con_finanzas_ve_y_registra_costos(self):
        # Finanzas basta: no necesita además el permiso de cobros.
        self.sup.permisos.update({'finanzas': True, 'cobros': False})
        self.sup.save(update_fields=['permisos'])
        self._verificar(self.sup_user, self.c_sup, True)
        cobro = self.c_sup.post(
            '/api/ordenes/caja/cobros/',
            {
                'ancla_tipo': 'cita',
                'ancla_id': str(self.cita.id),
                'tipo': 'entrada',
                'monto_clp': 1000,
                'fecha_efectiva': '2026-03-10',
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY='finanzas-sin-cobros',
        )
        self.assertEqual(cobro.status_code, 403)

    def test_supervisor_sin_finanzas_no_ve_ni_registra_costos(self):
        self.sup.permisos.update({'finanzas': False, 'cobros': True})
        self.sup.save(update_fields=['permisos'])
        self._verificar(self.sup_user, self.c_sup, False)

    def test_mecanico_no_ve_ni_registra_costos(self):
        # Ni siquiera con finanzas marcado manualmente.
        self.mec.permisos = {'finanzas': True, 'cobros': True}
        self.mec.save(update_fields=['permisos'])
        self._verificar(self.mec_user, self.c_mec, False)
