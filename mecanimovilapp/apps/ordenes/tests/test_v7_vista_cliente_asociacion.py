import copy

from rest_framework.test import APITestCase

from mecanimovilapp.apps.ordenes.tests import test_v7_vista_cliente as base


class AsociacionRepuestosV7Tests(APITestCase):
    setUp = base.VistaClienteV7Tests.setUp
    url = base.VistaClienteV7Tests.url

    def guardar(self):
        self.cot.save(update_fields=['metadata', 'repuestos'])

    def asociaciones(self):
        r = self.api.get(self.url())
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(set(base.PRIVADOS) & base._claves(r.data, set()))
        return {x['id']: x['servicio_linea_id'] for x in r.data['repuestos']}

    def agregar_independiente(self):
        self.cot.repuestos.append({'id': 'r5', 'nombre': 'Limpiaparabrisas', 'cantidad': 1, 'precio_unitario_clp': 10000})
        self.guardar()

    def test_cotizacion_existente_sin_referencias_agrupa_coincidencia_unica(self):
        self.agregar_independiente()
        self.assertEqual(
            self.asociaciones(),
            {'r1': 'mo-1', 'r2': 'mo-1', 'r3': 'mo-2', 'r5': None},
        )

    def test_referencias_explicitas_grupos_y_metadata_tienen_prioridad(self):
        lineas = self.cot.metadata['servicios_lineas']
        lineas[0]['grupo'] = 'pack-a'
        lineas[0]['repuestos_ids'] = ['r6']
        self.cot.repuestos[0].update({'servicio_origen_id': 'mo-2'})
        self.cot.repuestos[1]['grupo'] = 'pack-a'
        self.cot.repuestos[2]['metadata'] = {'servicio_asociado': 'Cambio de aceite'}
        self.cot.repuestos.extend([
            {'id': 'r5', 'nombre': 'Pieza X', 'cantidad': 1, 'precio_unitario_clp': 1000},
            {'id': 'r6', 'nombre': 'Pieza Y', 'cantidad': 1, 'precio_unitario_clp': 1000},
        ])
        self.cot.metadata['repuestos_por_servicio'] = {'mo-2': ['r5']}
        self.guardar()
        self.assertEqual(
            self.asociaciones(),
            {'r1': 'mo-2', 'r2': 'mo-1', 'r3': 'mo-1', 'r5': 'mo-2', 'r6': 'mo-1'},
        )

    def test_asociacion_ambigua_queda_independiente(self):
        self.cot.metadata['servicios_lineas'][1]['nombre'] = 'Cambio de pastillas delanteras'
        self.cot.metadata['servicios_lineas'].append(
            {'id': 'mo-3', 'nombre': 'Instalación de pastillas delanteras', 'monto_clp': 10000}
        )
        self.guardar()
        self.assertIsNone(self.asociaciones()['r3'])

    def test_calcular_quita_repuestos_del_servicio_rechazado_e_informa(self):
        self.agregar_independiente()
        antes = copy.deepcopy(self.cot.repuestos)
        r = self.api.post(
            self.url('calcular/'),
            {'servicios_ids': ['mo-1'], 'repuestos_ids': ['r1', 'r2', 'r3', 'r5']},
            format='json',
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['repuestos_ids'], ['r1', 'r2', 'r5'])
        self.assertEqual(r.data['calculo']['repuestos_con_iva'], 52000)
        self.assertEqual(r.data['calculo']['total_con_iva'], 72000)
        self.assertEqual(
            r.data['repuestos_quitados'],
            [{'id': 'r3', 'nombre': 'Pastillas delanteras', 'servicio_linea_id': 'mo-2'}],
        )
        self.assertIn('Pastillas delanteras', r.data['aviso_repuestos'])
        self.cot.refresh_from_db()
        self.assertEqual(self.cot.repuestos, antes)

    def test_aceptar_no_guarda_repuestos_de_servicio_rechazado(self):
        self.agregar_independiente()
        r = self.api.post(
            self.url('aceptar/'),
            {'servicios_ids': ['mo-1'], 'repuestos_ids': ['r1', 'r2', 'r3']},
            format='json',
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([x['id'] for x in r.data['repuestos_quitados']], ['r3'])
        self.assertIn('Pastillas delanteras', r.data['aviso_repuestos'])
        self.cot.refresh_from_db()
        self.assertEqual(int(self.cot.total_clp), 62000)
        self.assertEqual(int(self.cot.costo_repuestos_clp), 42000)
        aprobados = {x['id']: x.get('aprobado_cliente') for x in self.cot.repuestos}
        self.assertTrue(aprobados['r1'])
        self.assertFalse(aprobados['r3'])
        self.assertFalse(aprobados['r5'])
        self.assertEqual(
            self.cot.metadata['aprobacion_parcial_v7']['repuestos_quitados'][0]['id'], 'r3'
        )

    def test_seleccion_solo_servicios_aplica_la_misma_regla(self):
        r = self.api.post(self.url('calcular/'), {'servicios_ids': ['mo-2']}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['repuestos_ids'], ['r3'])
        self.assertEqual(r.data['calculo']['total_con_iva'], 73900)

    def test_no_permite_aprobar_solo_repuesto_sin_su_mano_de_obra(self):
        for accion in ('calcular/', 'aceptar/'):
            r = self.api.post(
                self.url(accion),
                {'servicios_ids': [], 'repuestos_ids': ['r3']},
                format='json',
            )
            self.assertEqual(r.status_code, 400, r.data)
        self.cot.refresh_from_db()
        self.assertEqual(self.cot.estado, 'enviada')
        self.assertEqual(int(self.cot.total_clp), 135900)

    def test_repuesto_independiente_se_aprueba_por_separado(self):
        self.agregar_independiente()
        r = self.api.post(
            self.url('aceptar/'),
            {'servicios_ids': [], 'repuestos_ids': ['r5']},
            format='json',
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.cot.refresh_from_db()
        self.assertEqual(int(self.cot.total_clp), 10000)

    def test_ids_publicos_coinciden_si_hay_lineas_anteriores_ocultas(self):
        self.cot.metadata['servicios_lineas'] = [
            {'nombre': 'Sugerencia oculta', 'monto_clp': 5000, 'origen': 'sugerencia', 'estado_sugerencia': 'pendiente'},
            {'nombre': 'Cambio de aceite', 'monto_clp': 20000},
            {'nombre': 'Cambio de pastillas delanteras', 'monto_clp': 35000},
        ]
        for r in self.cot.repuestos:
            r.pop('id', None)
        oculta = self.cot.repuestos.pop(3)
        self.cot.repuestos.insert(0, oculta)
        self.guardar()
        r = self.api.get(self.url())
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([l['id'] for l in r.data['mano_obra_lineas']], ['mo-1', 'mo-2'])
        self.assertEqual(
            {x['id']: x['servicio_linea_id'] for x in r.data['repuestos']},
            {'rep-1': 'mo-1', 'rep-2': 'mo-1', 'rep-3': 'mo-2'},
        )
        self.assertNotIn('Sugerencia oculta', str(r.data))

    def test_seleccion_mal_formada_devuelve_400(self):
        r = self.api.post(self.url('calcular/'), {'servicios_ids': 'mo-1'}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
