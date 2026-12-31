from unittest.mock import patch

from rest_framework.test import APIClient, APITestCase

from mecanimovilapp.apps.ordenes.models import CotizacionCanal
from mecanimovilapp.apps.usuarios.models import MiembroTaller, Taller, Usuario


class FichaEdicionV7Tests(APITestCase):
    def setUp(self):
        self.dueno = Usuario.objects.create_user(username='dueno_fe', email='dueno.fe@example.com', password='x', es_mecanico=True)
        self.taller = Taller.objects.create(usuario=self.dueno, nombre='Taller Ficha', onboarding_completado=True)
        self.mec = Usuario.objects.create_user(username='mec_fe', email='mec.fe@example.com', password='x', es_mecanico=True)
        MiembroTaller.objects.create(taller=self.taller, usuario=self.mec, rol='mecanico', activo=True)
        self.cot = CotizacionCanal.objects.create(
            taller=self.taller,
            estado='borrador',
            servicio_nombre='Cambio de aceite y filtro',
            vehiculo_patente='JKRT42',
            vehiculo_marca='Toyota',
            vehiculo_modelo='Yaris',
            vehiculo_anio=2019,
            cliente_nombre='Camila Rojas',
            mano_obra_clp=22000,
            costo_repuestos_clp=45000,
            total_clp=67000,
            metadata={'servicios_lineas': [{'id': 'mo-1', 'nombre': 'Cambio de aceite y filtro', 'monto_clp': 22000}]},
            repuestos=[
                {'id': 'r1', 'nombre': 'Aceite sintético 5W-30', 'cantidad': 4, 'precio_unitario_clp': 9000},
                {'id': 'r2', 'nombre': 'Filtro de aceite', 'cantidad': 1, 'precio_unitario_clp': 9000},
                {'id': 'r3', 'nombre': 'Filtro de aire', 'cantidad': 1, 'precio_unitario_clp': 12000, 'origen': 'sugerencia', 'estado_sugerencia': 'pendiente'},
            ],
        )

    def cliente(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def url(self, sufijo=''):
        return f'/api/ordenes/cotizaciones-canal/{self.cot.id}/edicion-v7/{sufijo}'

    def test_lectura_excluye_sugerencias_y_cuadra(self):
        r = self.cliente(self.dueno).get(self.url())
        self.assertEqual(r.status_code, 200)
        self.assertEqual([i['nombre'] for i in r.data['repuestos']], ['Aceite sintético 5W-30', 'Filtro de aceite'])
        self.assertEqual(r.data['calculo']['subtotal_con_iva'], 67000)
        self.assertEqual(r.data['calculo']['neto'] + r.data['calculo']['iva'], 67000)

    def test_descuento_monto_mano_de_obra_ejemplo_diseno(self):
        c = self.cliente(self.dueno)
        r = c.patch(self.url(), {
            'mano_obra': [{'id': 'mo-1', 'nombre': 'Cambio de aceite y filtro', 'cantidad': 1, 'precio_unitario_con_iva': 36000}],
            'repuestos': [
                {'id': 'r1', 'nombre': 'Aceite', 'cantidad': 1, 'precio_unitario_con_iva': 89000},
            ],
            'descuento': {'tipo': 'monto', 'valor': 6000, 'base': 'mano_obra'},
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['calculo']['subtotal_con_iva'], 125000)
        self.assertEqual(r.data['calculo']['total_con_iva'], 119000)
        self.assertEqual(r.data['calculo']['neto'], 100000)
        self.assertEqual(r.data['calculo']['iva'], 19000)
        self.cot.refresh_from_db()
        self.assertEqual(int(self.cot.total_clp), 119000)
        self.assertEqual(int(self.cot.descuento_clp), 6000)
        ocultos = [x for x in self.cot.repuestos if x.get('origen') == 'sugerencia']
        self.assertEqual(len(ocultos), 1)

    def test_porcentaje_redondeo_y_calculo_en_vivo_igual_al_guardado(self):
        c = self.cliente(self.dueno)
        cuerpo = {
            'mano_obra': [{'nombre': 'Diagnóstico', 'cantidad': 1, 'precio_unitario_con_iva': 11990}],
            'repuestos': [],
            'descuento': {'tipo': 'porcentaje', 'valor': 15, 'base': 'total'},
        }
        vivo = c.post(self.url('calcular/'), cuerpo, format='json')
        self.assertEqual(vivo.status_code, 200, vivo.data)
        self.assertEqual(vivo.data['descuento_con_iva'], 1799)
        guardado = c.patch(self.url(), cuerpo, format='json')
        self.assertEqual(guardado.data['calculo'], vivo.data)
        self.assertEqual(vivo.data['neto'] + vivo.data['iva'], vivo.data['total_con_iva'])

    def test_rechaza_montos_en_blanco_cero_decimales_y_repetidos(self):
        c = self.cliente(self.dueno)
        casos = [
            {'repuestos': [{'nombre': 'Filtro', 'cantidad': 1, 'precio_unitario_con_iva': ''}]},
            {'repuestos': [{'nombre': 'Filtro', 'cantidad': 1, 'precio_unitario_con_iva': 0}]},
            {'repuestos': [{'nombre': 'Filtro', 'cantidad': 1, 'precio_unitario_con_iva': '1500.5'}]},
            {'repuestos': [{'nombre': 'Filtro', 'cantidad': 1, 'precio_unitario_con_iva': 1000}, {'nombre': 'filtro', 'cantidad': 1, 'precio_unitario_con_iva': 1000}]},
            {'descuento': {'tipo': 'monto', 'valor': '', 'base': 'total'}},
            {'mano_obra': [], 'repuestos': []},
        ]
        for caso in casos:
            r = c.patch(self.url(), caso, format='json')
            self.assertEqual(r.status_code, 400, caso)
        self.cot.refresh_from_db()
        self.assertEqual(int(self.cot.total_clp), 67000)

    def test_no_edita_cotizacion_enviada(self):
        self.cot.estado = 'enviada'
        self.cot.save()
        r = self.cliente(self.dueno).patch(self.url(), {'comentario': 'x'}, format='json')
        self.assertEqual(r.status_code, 409)

    def test_permisos_y_otro_taller(self):
        self.assertEqual(self.cliente(self.mec).get(self.url()).status_code, 403)
        self.assertEqual(APIClient().get(self.url()).status_code, 401)
        otro = Usuario.objects.create_user(username='otro_fe', email='otro.fe@example.com', password='x', es_mecanico=True)
        Taller.objects.create(usuario=otro, nombre='Otro', onboarding_completado=True)
        self.assertEqual(self.cliente(otro).get(self.url()).status_code, 404)
        self.assertEqual(self.cliente(self.mec).get('/api/ordenes/ficha-vehiculo-v7/?patente=JKRT42').status_code, 403)

    def test_ficha_e_historial(self):
        CotizacionCanal.objects.create(taller=self.taller, estado='aceptada', servicio_nombre='Aceite y pastillas', vehiculo_patente='JK-RT-42', total_clp=135900)
        r = self.cliente(self.dueno).get('/api/ordenes/ficha-vehiculo-v7/?patente=jkrt42')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['modelo'], 'Yaris')
        self.assertEqual(len(r.data['historial']), 2)
        self.assertEqual(r.data['cliente']['nombre'], 'Camila Rojas')
        d = self.cliente(self.dueno).get(f'/api/ordenes/ficha-vehiculo-v7/cotizacion/{self.cot.id}/')
        self.assertEqual(d.status_code, 200)
        self.assertEqual(d.data['calculo']['total_con_iva'], 67000)

    def test_kilometraje(self):
        url = '/api/ordenes/ficha-vehiculo-v7/kilometraje/?patente=JKRT42'
        self.assertEqual(self.cliente(self.mec).patch(url, {'kilometraje': 73020}, format='json').status_code, 403)
        self.assertEqual(self.cliente(self.dueno).patch(url, {'kilometraje': ''}, format='json').status_code, 400)
        self.assertEqual(self.cliente(self.dueno).patch(url, {'kilometraje': '73.5'}, format='json').status_code, 400)
        # Sin registro en Vehiculo no se puede guardar (409), y la ficha lo indica.
        self.assertFalse(self.cliente(self.dueno).get('/api/ordenes/ficha-vehiculo-v7/?patente=JKRT42').data['kilometraje_editable'])
        self.assertEqual(self.cliente(self.dueno).patch(url, {'kilometraje': 73020}, format='json').status_code, 409)
        self.assertEqual(self.cliente(self.dueno).patch('/api/ordenes/ficha-vehiculo-v7/kilometraje/?patente=ZZZZ99', {'kilometraje': 10}, format='json').status_code, 404)

    def test_kilometraje_se_guarda_en_vehiculo(self):
        from mecanimovilapp.apps.vehiculos.models import Cliente, MarcaVehiculo, Modelo, Vehiculo
        marca = MarcaVehiculo.objects.create(nombre='Toyota FE')
        modelo = Modelo.objects.create(marca=marca, nombre='Yaris FE')
        veh = Vehiculo.objects.create(marca=marca, modelo=modelo, patente='JKRT42', kilometraje=60000, cliente=Cliente.objects.create(usuario=self.dueno))
        r = self.cliente(self.dueno).patch('/api/ordenes/ficha-vehiculo-v7/kilometraje/?patente=JKRT42', {'kilometraje': 73020}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        veh.refresh_from_db()
        self.assertEqual(veh.kilometraje, 73020)
        f = self.cliente(self.dueno).get('/api/ordenes/ficha-vehiculo-v7/?patente=JKRT42')
        self.assertEqual(f.data['kilometraje'], 73020)
        self.assertTrue(f.data['kilometraje_editable'])

    def test_iva_solo_mano_de_obra_calculo_y_guardado(self):
        from mecanimovilapp.apps.servicios.calculo_precios_v7 import calcular_total
        from mecanimovilapp.apps.ordenes.services.cotizacion_publica import serializar_cotizacion_publica
        from mecanimovilapp.apps.ordenes.services.cotizacion_pdf import generar_pdf_desde_payload

        # Por defecto preserva 'todo'
        r_def = self.cliente(self.dueno).get(self.url())
        self.assertEqual(r_def.data['iva_modo'], 'todo')
        self.assertEqual(r_def.data['calculo']['repuestos_exentos'], 0)

        # Exacto y redondeo en solo_mano_obra
        r1 = calcular_total(55000, 80900, 'ninguno', 0, 'total', iva_modo='solo_mano_obra')
        self.assertEqual(r1['total_con_iva'], 135900)
        self.assertEqual(r1['neto'], 46218)
        self.assertEqual(r1['iva'], 8782)
        self.assertEqual(r1['repuestos_exentos'], 80900)
        self.assertEqual(r1['neto'] + r1['iva'] + r1['repuestos_exentos'], r1['total_con_iva'])

        # Descuento sobre mano de obra: solo baja la base afecta a IVA
        r2 = calcular_total(55000, 80900, 'monto', 10000, 'mano_obra', iva_modo='solo_mano_obra')
        self.assertEqual(r2['total_con_iva'], 125900)
        self.assertEqual(r2['neto'], 37815)
        self.assertEqual(r2['iva'], 7185)
        self.assertEqual(r2['repuestos_exentos'], 80900)
        self.assertEqual(r2['neto'] + r2['iva'] + r2['repuestos_exentos'], r2['total_con_iva'])

        # Descuento porcentual sobre el total: se reparte proporcionalmente y cuadra al peso
        r3 = calcular_total(55000, 80900, 'porcentaje', 10, 'total', iva_modo='solo_mano_obra')
        self.assertEqual(r3['descuento_con_iva'], 13590)
        self.assertEqual(r3['total_con_iva'], 122310)
        self.assertEqual(r3['repuestos_exentos'], 72810)
        self.assertEqual(r3['neto'], 41597)
        self.assertEqual(r3['iva'], 7903)
        self.assertEqual(r3['neto'] + r3['iva'] + r3['repuestos_exentos'], r3['total_con_iva'])

        # Redondeos varios: invariante neto + iva + repuestos_exentos == total
        for mo, rep, pct in [(11990, 7777, 15), (33333, 19999, 7), (0, 50000, 0), (19000, 0, 100)]:
            rc = calcular_total(mo, rep, 'porcentaje' if pct else 'ninguno', pct, 'total', iva_modo='solo_mano_obra')
            self.assertEqual(rc['neto'] + rc['iva'] + rc['repuestos_exentos'], rc['total_con_iva'])

        # Endpoint en vivo + guardado + rechazo de modo inválido
        c = self.cliente(self.dueno)
        self.assertEqual(c.post(self.url('calcular/'), {'iva_modo': 'otro'}, format='json').status_code, 400)
        cuerpo = {
            'mano_obra': [{'id': 'mo-1', 'nombre': 'Cambio de aceite', 'cantidad': 1, 'precio_unitario_con_iva': 55000}],
            'repuestos': [{'id': 'r1', 'nombre': 'Aceite', 'cantidad': 1, 'precio_unitario_con_iva': 80900}],
            'descuento': {'tipo': 'ninguno', 'valor': 0, 'base': 'mano_obra'},
            'iva_modo': 'solo_mano_obra',
        }
        vivo = c.post(self.url('calcular/'), cuerpo, format='json')
        self.assertEqual(vivo.status_code, 200, vivo.data)
        self.assertEqual(vivo.data['iva_modo'], 'solo_mano_obra')
        self.assertEqual(vivo.data['neto'] + vivo.data['iva'] + vivo.data['repuestos_exentos'], 135900)

        guardado = c.patch(self.url(), cuerpo, format='json')
        self.assertEqual(guardado.status_code, 200, guardado.data)
        self.assertEqual(guardado.data['iva_modo'], 'solo_mano_obra')
        self.assertEqual(guardado.data['calculo'], vivo.data)
        self.cot.refresh_from_db()
        self.assertEqual(self.cot.iva_modo, 'solo_mano_obra')

        # Payload público y PDF reflejan el modo sin errores
        pub = serializar_cotizacion_publica(self.cot)
        self.assertEqual(pub['iva_modo'], 'solo_mano_obra')
        self.assertEqual(pub['neto'], 46218)
        self.assertEqual(pub['iva'], 8782)
        self.assertEqual(pub['repuestos_exentos'], 80900)
        pdf_bytes = generar_pdf_desde_payload(pub)
        self.assertTrue(pdf_bytes.startswith(b'%PDF'))
