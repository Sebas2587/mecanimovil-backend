from datetime import timedelta

from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from mecanimovilapp.apps.ordenes.models import CotizacionCanal
from mecanimovilapp.apps.usuarios.models import Taller, Usuario

PRIVADOS = ('notas_internas', 'costo_interno', 'margen', 'comision', 'caja', 'precio_compra', 'costo_unitario')


def _claves(obj, salida):
    if isinstance(obj, dict):
        for k, v in obj.items():
            salida.add(str(k))
            _claves(v, salida)
    elif isinstance(obj, list):
        for v in obj:
            _claves(v, salida)
    return salida


class VistaClienteV7Tests(APITestCase):
    def setUp(self):
        self.user = Usuario.objects.create_user(username='dueno_vc', email='dueno.vc@example.com', password='x', es_mecanico=True)
        self.taller = Taller.objects.create(usuario=self.user, nombre='Taller Vista', onboarding_completado=True)
        self.cot = CotizacionCanal.objects.create(
            es_libre=True, taller=self.taller, creado_por=self.user, estado='enviada', modalidad='taller',
            cliente_nombre='Camila Rojas', vehiculo_marca='Toyota', vehiculo_modelo='Yaris', vehiculo_anio=2019,
            vehiculo_patente='JKRT42', servicio_nombre='Cambio de aceite', notas_internas='Nota para el cliente',
            mano_obra_clp=55000, costo_repuestos_clp=80900, total_clp=135900, token='tok-vista-cliente',
            enviada_en=timezone.now(),
            metadata={'servicios_lineas': [
                {'id': 'mo-1', 'nombre': 'Cambio de aceite', 'monto_clp': 20000},
                {'id': 'mo-2', 'nombre': 'Cambio de pastillas delanteras', 'monto_clp': 35000},
            ]},
            repuestos=[
                {'id': 'r1', 'nombre': 'Aceite', 'cantidad': 1, 'precio_unitario_clp': 34000, 'costo_interno': 20000},
                {'id': 'r2', 'nombre': 'Filtro de aceite', 'cantidad': 1, 'precio_unitario_clp': 8000},
                {'id': 'r3', 'nombre': 'Pastillas delanteras', 'cantidad': 1, 'precio_unitario_clp': 38900},
                {'id': 'r4', 'nombre': 'Filtro de aire sugerido', 'cantidad': 1, 'precio_unitario_clp': 15000,
                 'origen': 'sugerencia', 'estado_sugerencia': 'pendiente'},
            ],
        )
        self.api = APIClient()

    def url(self, sufijo=''):
        return '/api/ordenes/cotizaciones-publicas/tok-vista-cliente/' + sufijo

    def test_sin_sesion_no_expone_costos_notas_ni_sugerencias(self):
        r = self.api.get(self.url())
        self.assertEqual(r.status_code, 200, r.data)
        claves = _claves(r.data, set())
        for k in PRIVADOS:
            self.assertNotIn(k, claves)
        nombres = [x.get('nombre') for x in r.data.get('repuestos') or []]
        self.assertNotIn('Filtro de aire sugerido', nombres)
        self.assertEqual(r.data['total_clp'], 135900)
        self.assertEqual(r.data['neto'] + r.data['iva'], 135900)
        self.assertEqual(r.data['neto'], 114202)
        self.assertEqual(r.data['iva'], 21698)

    def test_enlace_invalido_y_vencido(self):
        self.assertEqual(self.api.get('/api/ordenes/cotizaciones-publicas/no-existe/').status_code, 404)
        self.cot.fecha_expiracion_publica = timezone.now() - timedelta(days=1)
        self.cot.save(update_fields=['fecha_expiracion_publica'])
        r = self.api.get(self.url())
        self.assertEqual(r.status_code, 410)
        self.assertNotIn('notas_internas', _claves(r.data, set()))

    def test_aceptar_y_repetir_no_cambia(self):
        r = self.api.post(self.url('aceptar/'))
        self.assertEqual(r.status_code, 200, r.data)
        self.cot.refresh_from_db()
        self.assertEqual(self.cot.estado, 'aceptada')
        self.assertNotIn('notas_internas', _claves(r.data, set()))
        r2 = self.api.post(self.url('aceptar/'))
        self.assertEqual(r2.status_code, 200)
        self.cot.refresh_from_db()
        self.assertEqual(self.cot.estado, 'aceptada')
        self.api.post(self.url('rechazar/'))
        self.cot.refresh_from_db()
        self.assertEqual(self.cot.estado, 'aceptada')

    def test_rechazar(self):
        r = self.api.post(self.url('rechazar/'))
        self.assertEqual(r.status_code, 200, r.data)
        self.cot.refresh_from_db()
        self.assertEqual(self.cot.estado, 'rechazada')
        self.assertEqual(self.api.get(self.url()).data['estado'], 'rechazada')
