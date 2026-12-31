from datetime import time, timedelta

from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal
from mecanimovilapp.apps.usuarios.models import HorarioProveedor, Taller, Usuario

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
        cache.clear()
        self.user = Usuario.objects.create_user(username='dueno_vc', email='dueno.vc@example.com', password='x', es_mecanico=True)
        self.taller = Taller.objects.create(usuario=self.user, nombre='Taller Vista', onboarding_completado=True)
        self.cot = CotizacionCanal.objects.create(
            es_libre=True, taller=self.taller, creado_por=self.user, estado='enviada', modalidad='taller',
            cliente_nombre='Camila Rojas', vehiculo_marca='Toyota', vehiculo_modelo='Yaris', vehiculo_anio=2019,
            vehiculo_patente='JKRT42', servicio_nombre='Cambio de aceite y pastillas', notas_internas='Nota para el cliente',
            mano_obra_clp=55000, costo_repuestos_clp=80900, total_clp=135900, token='tok-vista-cliente',
            duracion_minutos_estimada=60,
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

    def url(self, sufijo='', token='tok-vista-cliente'):
        return f'/api/ordenes/cotizaciones-publicas/{token}/{sufijo}'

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
        self.assertEqual(r.data['pago']['modo'], 'taller')
        self.assertEqual(r.data['pago']['etiqueta'], 'Pago en el taller')
        self.assertEqual(r.data['seguimiento']['estado_codigo'], 'por_aprobar')

    def test_iva_solo_mano_obra_en_api_publica(self):
        self.cot.iva_modo = 'solo_mano_obra'
        self.cot.save(update_fields=['iva_modo'])
        r = self.api.get(self.url())
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['iva_modo'], 'solo_mano_obra')
        self.assertEqual(r.data['neto'], 46218)
        self.assertEqual(r.data['iva'], 8782)
        self.assertEqual(r.data['repuestos_exentos'], 80900)
        self.assertEqual(r.data['neto'] + r.data['iva'] + r.data['repuestos_exentos'], 135900)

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
        det = self.api.get(self.url()).data
        self.assertEqual(det['estado'], 'rechazada')
        self.assertEqual(det['seguimiento']['estado_codigo'], 'rechazada')

    def test_aprobacion_parcial_recalcula_y_guarda_para_taller(self):
        # Selección vacía se rechaza con 400
        vacio = self.api.post(self.url('calcular/'), {'servicios_ids': [], 'repuestos_ids': []}, format='json')
        self.assertEqual(vacio.status_code, 400)

        # Solo cambio de aceite ($20.000) + aceite ($34.000) + filtro ($8.000) = $62.000
        calc = self.api.post(self.url('calcular/'), {'servicios_ids': ['mo-1'], 'repuestos_ids': ['r1', 'r2']}, format='json')
        self.assertEqual(calc.status_code, 200, calc.data)
        self.assertTrue(calc.data['es_parcial'])
        self.assertEqual(calc.data['calculo']['total_con_iva'], 62000)
        self.assertEqual(calc.data['calculo']['neto'] + calc.data['calculo']['iva'], 62000)
        self.assertNotIn('costo_interno', _claves(calc.data, set()))

        r = self.api.post(self.url('aceptar/'), {'servicios_ids': ['mo-1'], 'repuestos_ids': ['r1', 'r2']}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.cot.refresh_from_db()
        self.assertEqual(self.cot.estado, 'aceptada')
        self.assertEqual(int(self.cot.total_clp), 62000)
        self.assertEqual(int(self.cot.mano_obra_clp), 20000)
        self.assertEqual(int(self.cot.costo_repuestos_clp), 42000)
        ap = self.cot.metadata['aprobacion_parcial_v7']
        self.assertTrue(ap['parcial'])
        self.assertEqual(ap['servicios_aprobados'], ['Cambio de aceite'])
        self.assertEqual(ap['servicios_rechazados'], ['Cambio de pastillas delanteras'])
        self.assertEqual(ap['repuestos_rechazados'], ['Pastillas delanteras'])

    def test_agenda_disponibilidad_confirmacion_y_sin_doble_reserva(self):
        manana = timezone.localdate() + timedelta(days=1)
        HorarioProveedor.objects.create(
            taller=self.taller,
            dia_semana=manana.weekday(),
            hora_inicio=time(9, 0),
            hora_fin=time(13, 0),
            tiempo_descanso=0,
            activo=True,
        )
        # Antes de aprobar no puede agendar
        r_antes = self.api.post(self.url('agendar/'), {'fecha': manana.isoformat(), 'hora': '10:00'}, format='json')
        self.assertEqual(r_antes.status_code, 409)

        # Aprueba y consulta disponibilidad real
        self.assertEqual(self.api.post(self.url('aceptar/')).status_code, 200)
        disp = self.api.get(self.url('disponibilidad/'))
        self.assertEqual(disp.status_code, 200, disp.data)
        self.assertNotIn('notas_internas', _claves(disp.data, set()))
        dia = next((d for d in disp.data['dias'] if d['fecha'] == manana.isoformat()), None)
        self.assertIsNotNone(dia)
        self.assertIn('10:00', dia['slots'])

        # Confirma 10:00
        ag = self.api.post(self.url('agendar/'), {'fecha': manana.isoformat(), 'hora': '10:00'}, format='json')
        self.assertEqual(ag.status_code, 200, ag.data)
        self.assertTrue(ag.data['agenda']['confirmada'])
        self.assertEqual(ag.data['agenda']['fecha'], manana.isoformat())
        self.assertEqual(ag.data['agenda']['hora'], '10:00')
        self.assertEqual(ag.data['seguimiento']['estado_codigo'], 'agendada')

        # Segunda cotización del mismo taller no puede reservar el mismo horario
        cot2 = CotizacionCanal.objects.create(
            es_libre=True, taller=self.taller, creado_por=self.user, estado='enviada', modalidad='taller',
            cliente_nombre='Pedro', vehiculo_patente='BBCC11', servicio_nombre='Frenos',
            mano_obra_clp=30000, costo_repuestos_clp=0, total_clp=30000, token='tok-vista-2',
            duracion_minutos_estimada=60, enviada_en=timezone.now(),
        )
        self.assertEqual(self.api.post(self.url('aceptar/', token='tok-vista-2')).status_code, 200)
        choque = self.api.post(
            self.url('agendar/', token='tok-vista-2'),
            {'fecha': manana.isoformat(), 'hora': '10:00'},
            format='json',
        )
        self.assertEqual(choque.status_code, 409)
        self.assertEqual(choque.data.get('codigo'), 'horario_ocupado')

    def test_extras_solo_enviados_y_seguimiento_final(self):
        self.assertEqual(self.api.post(self.url('aceptar/')).status_code, 200)
        # Extra en borrador NO debe aparecer al cliente
        CotizacionCanal.objects.create(
            es_libre=True, taller=self.taller, creado_por=self.user, estado='borrador',
            cotizacion_original=self.cot, servicio_nombre='Extra borrador secreto',
            mano_obra_clp=10000, total_clp=10000, token='tok-extra-borrador',
        )
        # Extra enviado SÍ aparece y es aprobable por su token
        extra = CotizacionCanal.objects.create(
            es_libre=True, taller=self.taller, creado_por=self.user, estado='enviada',
            cotizacion_original=self.cot, cita_origen=self.cot.citas_generadas.first(),
            servicio_nombre='Cambio de líquido de frenos', descripcion_problema='Líquido vencido',
            mano_obra_clp=15000, costo_repuestos_clp=9000, total_clp=24000,
            token='tok-extra-enviado', enviada_en=timezone.now(),
        )
        det = self.api.get(self.url()).data
        self.assertEqual([e['titulo'] for e in det['extras']], ['Cambio de líquido de frenos'])
        self.assertTrue(det['extras'][0]['puede_responder'])

        # Cliente aprueba el extra uno a uno
        ap_ex = self.api.post(self.url('aceptar/', token='tok-extra-enviado'))
        self.assertEqual(ap_ex.status_code, 200, ap_ex.data)
        extra.refresh_from_db()
        self.assertEqual(extra.estado, 'aceptada')

        # Al cerrar la cita y anotar cobro, seguimiento pasa a entregado y pagado en el taller
        cita = self.cot.citas_generadas.first()
        cita.estado = 'cerrada'
        cita.cerrada_en = timezone.now()
        cita.cobro_estado = CitaAgendaPersonal.COBRO_ANOTADO
        cita.save(update_fields=['estado', 'cerrada_en', 'cobro_estado'])
        det_fin = self.api.get(self.url()).data
        self.assertEqual(det_fin['seguimiento']['estado_codigo'], 'entregado')
        self.assertEqual(det_fin['pago']['etiqueta'], 'Pagado en el taller')
