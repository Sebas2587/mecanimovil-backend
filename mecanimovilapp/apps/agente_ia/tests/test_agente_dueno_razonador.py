"""Agente con razonamiento: permisos, consultas y confirmación antes de escribir."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from mecanimovilapp.apps.agente_ia.services.agente_dueno_razonador import montos_en, responder_razonando
from mecanimovilapp.apps.servicios.models import OfertaServicio, Servicio
from mecanimovilapp.apps.usuarios.models import MiembroTaller, Taller

User = get_user_model()
MODELO = 'mecanimovilapp.apps.agente_ia.services.orquestador._llamar_gemini_agente'


def _herramienta(nombre, **argumentos):
    return ({'herramienta': nombre, 'argumentos': argumentos}, None)


def _dice(texto):
    return ({'respuesta': texto}, None)


class AgenteRazonadorTests(TestCase):
    def setUp(self):
        self.dueno = User.objects.create_user(username='dueno', password='x')
        self.taller = Taller.objects.create(usuario=self.dueno, nombre='Taller Uno')
        self.mecanico = User.objects.create_user(username='meca', password='x')
        MiembroTaller.objects.create(
            taller=self.taller, usuario=self.mecanico, nombre='Meca', rol='mecanico', activo=True,
        )
        self.servicio = Servicio.objects.create(nombre='Cambio de pastillas de freno')

    def _decir(self, texto, decisiones, hilo=None, user=None, **extra):
        with patch(MODELO, side_effect=decisiones) as modelo:
            respuesta = responder_razonando(self.taller, texto, hilo_id=hilo, user=user or self.dueno, **extra)
        self.modelo = modelo
        return respuesta

    def _proponer(self, texto='Crea pastillas, todas las marcas, sin repuestos, mano de obra 25 mil', **args):
        datos = {
            'servicio_id': self.servicio.id, 'marca_id': None, 'con_repuestos': False,
            'mano_obra_clp': 25000,
        }
        datos.update(args)
        return self._decir(texto, [_herramienta('proponer_servicio', **datos), _dice('Revisemos.')])

    def test_proponer_no_escribe_y_el_boton_de_confirmar_si(self):
        propuesta = self._proponer()
        self.assertEqual(OfertaServicio.objects.count(), 0)
        token = propuesta['confirmacion']['token']
        hecho = self._decir('Sí, crear servicio', [], propuesta['hilo_id'], confirmar=token)
        oferta = OfertaServicio.objects.get(taller=self.taller)
        self.assertEqual(oferta.costo_mano_de_obra_sin_iva, Decimal('25000'))
        self.assertIn('Creé', hecho['resumen'])
        self.modelo.assert_not_called()
        self._decir('Sí', [], propuesta['hilo_id'], confirmar=token)
        self.assertEqual(OfertaServicio.objects.count(), 1)

    def test_si_escrito_confirma_solo_el_turno_siguiente(self):
        propuesta = self._proponer()
        self._decir('¿y cuántos servicios tengo?', [_dice('Ninguno todavía.')], propuesta['hilo_id'])
        self._decir('sí', [_dice('¿A qué te refieres?')], propuesta['hilo_id'])
        self.assertEqual(OfertaServicio.objects.count(), 0)

    def test_no_acepta_precios_inventados_por_el_modelo(self):
        respuesta = self._proponer('Crea pastillas para todas las marcas sin repuestos', mano_obra_clp=31000)
        self.assertIsNone(respuesta['confirmacion'])
        self.assertEqual(OfertaServicio.objects.count(), 0)

    def test_modificar_con_aumento_pedido(self):
        oferta = OfertaServicio.objects.create(
            taller=self.taller, tipo_proveedor='taller', servicio=self.servicio,
            tipo_servicio='sin_repuestos', costo_mano_de_obra_sin_iva=20000, costo_repuestos_sin_iva=0,
        )
        propuesta = self._decir(
            'sube 5 mil la mano de obra',
            [_herramienta('proponer_servicio', oferta_id=oferta.id, mano_obra_clp=25000)],
        )
        oferta.refresh_from_db()
        self.assertEqual(oferta.costo_mano_de_obra_sin_iva, Decimal('20000'))
        self._decir('sí', [], propuesta['hilo_id'])
        oferta.refresh_from_db()
        self.assertEqual(oferta.costo_mano_de_obra_sin_iva, Decimal('25000'))

    def test_consulta_antes_de_responder_y_recuerda_las_cifras(self):
        OfertaServicio.objects.create(
            taller=self.taller, tipo_proveedor='taller', servicio=self.servicio,
            tipo_servicio='sin_repuestos', costo_mano_de_obra_sin_iva=20000, costo_repuestos_sin_iva=0,
        )
        respuesta = self._decir('qué servicios tengo', [_herramienta('listar_servicios'), _dice('Uno.')])
        self.assertIn('Cambio de pastillas', self.modelo.call_args_list[1].args[0])
        self.assertEqual(respuesta['motor'], 'razonamiento')
        self.assertEqual(respuesta['pasos'][0]['texto'], 'Revisé tus servicios')
        otro = Servicio.objects.create(nombre='Alineación')
        propuesta = self._decir(
            'crea alineación a lo mismo que las pastillas, todas las marcas, sin repuestos',
            [_herramienta('proponer_servicio', servicio_id=otro.id, marca_id=None,
                          con_repuestos=False, mano_obra_clp=20000)],
            respuesta['hilo_id'],
        )
        self.assertIsNotNone(propuesta['confirmacion'])

    def test_si_el_modelo_falla_no_cambia_nada(self):
        respuesta = self._decir('crea un servicio a 25000', [(None, 'caído')])
        self.assertFalse(respuesta['ok'])
        self.assertEqual(OfertaServicio.objects.count(), 0)

    def test_montos_escritos(self):
        self.assertEqual(montos_en('25 mil, 18.000 y 30k; 2 discos'), {25000, 18000, 30000})

    def test_mecanico_recibe_403_en_todo_el_agente(self):
        cliente = APIClient()
        cliente.force_authenticate(self.mecanico)
        for metodo, ruta in (
            ('post', 'dueno/'), ('get', 'config/'), ('patch', 'config/'),
            ('get', 'capacidades/'), ('get', 'dueno/hilos/'),
        ):
            respuesta = getattr(cliente, metodo)(f'/api/agente-ia/{ruta}', {'texto': 'hola'}, format='json', secure=True)
            self.assertEqual(respuesta.status_code, 403, ruta)

    def test_dueno_ve_las_capacidades(self):
        cliente = APIClient()
        cliente.force_authenticate(self.dueno)
        respuesta = cliente.get('/api/agente-ia/capacidades/', secure=True)
        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.json()['razonamiento'])
