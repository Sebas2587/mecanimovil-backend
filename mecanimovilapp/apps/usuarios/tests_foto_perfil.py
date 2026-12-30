from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from mecanimovilapp.apps.usuarios.models import MecanicoDomicilio, MiembroTaller, Taller
from mecanimovilapp.apps.usuarios.services.account_deletion import eliminar_cuenta_usuario

User = get_user_model()
UPLOAD = '/api/usuarios/actualizar-foto-perfil/'
ESTADO = '/api/usuarios/estado-proveedor/'
PROFILE = '/api/usuarios/profile/'


def imagen_bytes(color):
    buf = BytesIO()
    Image.new('RGB', (4, 4), color).save(buf, format='PNG')
    return buf.getvalue()


@override_settings(SECURE_SSL_REDIRECT=False)
class ActualizarFotoPerfilTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings = override_settings(
            MEDIA_ROOT=self.tmp.name,
            MEDIA_URL='/media/',
            CPANEL_MEDIA_URL='',
            STORAGES={
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            },
        )
        settings.enable()
        self.addCleanup(settings.disable)
        self.client = APIClient()

    def usuario(self, nombre):
        return User.objects.create_user(username=nombre, email=f'{nombre}@test.com', password='x')

    def subir(self, usuario):
        self.client.force_authenticate(user=usuario)
        archivo = SimpleUploadedFile('nueva.png', imagen_bytes('red'), content_type='image/png')
        return self.client.post(UPLOAD, {'foto_perfil': archivo}, format='multipart')

    def previa(self, ruta):
        return default_storage.save(ruta, ContentFile(imagen_bytes('blue')))

    def contenido(self, campo):
        with default_storage.open(campo.name, 'rb') as f:
            return f.read()

    def assert_foto_propietario(self, usuario, proveedor):
        anterior = self.previa('proveedores/anterior.png')
        personal = self.previa('perfiles/anterior.png')
        type(proveedor).objects.filter(pk=proveedor.pk).update(foto_perfil=anterior)
        User.objects.filter(pk=usuario.pk).update(foto_perfil=personal)

        resp = self.subir(usuario)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data['message'], 'Foto de perfil actualizada exitosamente')
        proveedor.refresh_from_db()
        usuario.refresh_from_db()
        self.assertTrue(proveedor.foto_perfil.name.startswith('proveedores/'))
        self.assertNotEqual(proveedor.foto_perfil.name, anterior)
        self.assertEqual(self.contenido(proveedor.foto_perfil), imagen_bytes('red'))
        self.assertEqual(usuario.foto_perfil.name, proveedor.foto_perfil.name)

        estado = self.client.get(ESTADO)
        self.assertEqual(estado.status_code, 200, estado.content)
        self.assertEqual(estado.data['datos_proveedor']['foto_perfil'], resp.data['foto_perfil'])
        perfil = self.client.get(PROFILE)
        self.assertEqual(perfil.status_code, 200, perfil.content)
        self.assertEqual(perfil.data['foto_perfil_url'], resp.data['foto_perfil_url'])
        self.assertTrue(default_storage.exists(anterior))
        self.assertTrue(default_storage.exists(personal))

    def test_taller_con_foto_previa_ve_la_nueva(self):
        dueno = self.usuario('dueno')
        taller = Taller.objects.create(usuario=dueno, nombre='Taller', estado_verificacion='aprobado')
        self.assert_foto_propietario(dueno, taller)

    def test_mecanico_independiente_ve_la_nueva(self):
        dueno = self.usuario('independiente')
        mecanico = MecanicoDomicilio.objects.create(
            usuario=dueno, nombre='Independiente', estado_verificacion='aprobado',
        )
        self.assert_foto_propietario(dueno, mecanico)

    def test_integrantes_del_equipo_no_pisan_foto_del_taller(self):
        dueno = self.usuario('dueno_equipo')
        anterior = self.previa('proveedores/taller.png')
        taller = Taller.objects.create(usuario=dueno, nombre='Taller', foto_perfil=anterior)

        for rol in ('mecanico', 'supervisor'):
            with self.subTest(rol=rol):
                integrante = self.usuario(f'equipo_{rol}')
                foto_equipo = self.previa(f'equipo/mecanicos/{rol}.png')
                miembro = MiembroTaller.objects.create(
                    taller=taller, usuario=integrante, rol=rol, nombre=rol,
                    activo=True, foto=foto_equipo,
                )

                resp = self.subir(integrante)

                self.assertEqual(resp.status_code, 200, resp.content)
                integrante.refresh_from_db()
                taller.refresh_from_db()
                miembro.refresh_from_db()
                self.assertTrue(integrante.foto_perfil.name.startswith('perfiles/'))
                self.assertEqual(self.contenido(integrante.foto_perfil), imagen_bytes('red'))
                self.assertEqual(taller.foto_perfil.name, anterior)
                self.assertEqual(miembro.foto.name, foto_equipo)
                estado = self.client.get(ESTADO)
                self.assertEqual(estado.status_code, 200, estado.content)
                self.assertIn(anterior, estado.data['datos_proveedor']['foto_perfil'])
                perfil = self.client.get(PROFILE)
                self.assertEqual(perfil.data['foto_perfil_url'], resp.data['foto_perfil_url'])

    def test_usuario_sin_proveedor(self):
        usuario = self.usuario('cliente')

        resp = self.subir(usuario)

        self.assertEqual(resp.status_code, 200, resp.content)
        usuario.refresh_from_db()
        self.assertTrue(usuario.foto_perfil.name.startswith('perfiles/'))
        self.assertEqual(self.contenido(usuario.foto_perfil), imagen_bytes('red'))
        perfil = self.client.get(PROFILE)
        self.assertEqual(perfil.status_code, 200, perfil.content)
        self.assertEqual(perfil.data['foto_perfil_url'], resp.data['foto_perfil_url'])
        self.assertFalse(Taller.objects.exists())
        self.assertFalse(MecanicoDomicilio.objects.exists())

    def test_fallo_al_guardar_usuario_revierte_foto_del_taller(self):
        dueno = self.usuario('rollback')
        anterior = self.previa('proveedores/anterior.png')
        taller = Taller.objects.create(usuario=dueno, nombre='Taller', foto_perfil=anterior)

        with patch.object(User, 'save', side_effect=RuntimeError('fallo')):
            resp = self.subir(dueno)

        self.assertEqual(resp.status_code, 500)
        taller.refresh_from_db()
        self.assertEqual(taller.foto_perfil.name, anterior)
        self.assertTrue(default_storage.exists(anterior))

    def test_eliminar_cuenta_retira_foto_compartida_del_propio_proveedor(self):
        usuario = self.usuario('baja')
        mecanico = MecanicoDomicilio.objects.create(usuario=usuario, nombre='Independiente')
        resp = self.subir(usuario)
        self.assertEqual(resp.status_code, 200, resp.content)
        mecanico.refresh_from_db()
        nombre = mecanico.foto_perfil.name

        eliminar_cuenta_usuario(User.objects.get(pk=usuario.pk), password='x')

        usuario.refresh_from_db()
        mecanico.refresh_from_db()
        self.assertFalse(usuario.foto_perfil)
        self.assertFalse(mecanico.foto_perfil)
        self.assertFalse(default_storage.exists(nombre))

    def test_eliminar_cuenta_conserva_foto_usada_por_otro_proveedor(self):
        usuario = self.usuario('baja_compartida')
        otro = self.usuario('otro_proveedor')
        nombre = self.previa('proveedores/compartida.png')
        User.objects.filter(pk=usuario.pk).update(foto_perfil=nombre)
        taller = Taller.objects.create(usuario=otro, nombre='Otro', foto_perfil=nombre)

        eliminar_cuenta_usuario(User.objects.get(pk=usuario.pk), password='x')

        taller.refresh_from_db()
        self.assertEqual(taller.foto_perfil.name, nombre)
        self.assertTrue(default_storage.exists(nombre))
