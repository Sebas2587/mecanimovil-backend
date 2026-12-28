"""Tests de los 4 pilares del Agente del taller:
1. Bucle continuo y ejecución en lote con verificación post-BD.
2. CRUD completo (cotizaciones, clientes, citas, órdenes + herramientas universales componibles) y aislamiento multi-taller.
3. Bloques UI estructurados (cards sin Markdown crudo) + comprobante verificado en BD.
4. Endpoints REST de historial de conversaciones y bitácora de acciones (403 para mecánicos).
"""
from __future__ import annotations

import json
from datetime import date, time
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from mecanimovilapp.apps.agente_ia.models import AgenteDuenoAccionLog, AgenteDuenoHilo
from mecanimovilapp.apps.agente_ia.services.agente_dueno_razonador import responder_razonando
from mecanimovilapp.apps.ordenes.models import (
    CitaAgendaPersonal,
    CitaAgendaPersonalDetalle,
    CotizacionCanal,
    ProveedorRepuestos,
    SolicitudServicio,
)
from mecanimovilapp.apps.servicios.models import CategoriaServicio, OfertaServicio, Servicio
from mecanimovilapp.apps.usuarios.models import Cliente, MiembroTaller, Taller, Usuario
from mecanimovilapp.apps.vehiculos.models import MarcaVehiculo, Modelo, Vehiculo


def _fc(_tool: str, /, **args) -> dict:
    return {
        'function_calls': [{'name': _tool, 'args': args}],
        'model_parts': [{'functionCall': {'name': _tool, 'args': args}}],
        'text': '',
    }


def _fc_multi(calls: list[tuple[str, dict]]) -> dict:
    return {
        'function_calls': [{'name': n, 'args': a} for n, a in calls],
        'model_parts': [{'functionCall': {'name': n, 'args': a}} for n, a in calls],
        'text': '',
    }


def _dice(texto: str) -> dict:
    return {'function_calls': [], 'model_parts': [{'text': texto}], 'text': texto}


class AgenteBucleCrudHistorialTests(TestCase):
    def setUp(self):
        self.dueno = Usuario.objects.create_user(
            username='dueno_bucle', email='dueno_bucle@test.cl', password='x', first_name='Sebastián',
        )
        self.taller = Taller.objects.create(usuario=self.dueno, nombre='MecaniMovil Taller', telefono='+56900001111', activo=True)
        MiembroTaller.objects.create(taller=self.taller, usuario=self.dueno, rol='mandante', nombre='Sebastián', activo=True)

        self.mecanico_user = Usuario.objects.create_user(
            username='mec_bucle', email='mec_bucle@test.cl', password='x', first_name='Pedro', es_mecanico=True,
        )
        MiembroTaller.objects.create(taller=self.taller, usuario=self.mecanico_user, rol='mecanico', nombre='Pedro', activo=True)

        # Otro taller para probar aislamiento estricto
        self.otro_dueno = Usuario.objects.create_user(username='otro_dueno', email='otro@test.cl', password='x')
        self.otro_taller = Taller.objects.create(usuario=self.otro_dueno, nombre='Otro Taller', activo=True)

        self.cat_mant = CategoriaServicio.objects.create(nombre='Mantención')
        self.serv_aceite = Servicio.objects.create(nombre='Cambio aceite motor')
        self.serv_aceite.categorias.add(self.cat_mant)
        self.oferta = OfertaServicio.objects.create(
            taller=self.taller,
            tipo_proveedor='taller',
            servicio=self.serv_aceite,
            tipo_servicio='con_repuestos',
            costo_mano_de_obra_sin_iva=Decimal('40000'),
            costo_repuestos_sin_iva=Decimal('44500'),
            disponible=True,
        )

    def _decir(self, texto: str, turnos_gemini: list[dict], *, hilo=None, confirmar=None):
        it = iter(turnos_gemini)
        def fake_gemini(**kwargs):
            return next(it), None
        with patch('mecanimovilapp.apps.agente_ia.services.orquestador._llamar_gemini_con_herramientas', side_effect=fake_gemini):
            return responder_razonando(self.taller, texto, hilo_id=hilo, user=self.dueno, confirmar=confirmar)

    def test_bloques_ui_servicios_agrupados_en_cards_y_persistidos(self):
        resp = self._decir(
            'Muéstrame mis servicios activos',
            [
                _fc('listar_y_clasificar_servicios', solo_activos=True),
                _dice('Aquí tienes tus servicios activos ordenados por categoría.'),
            ],
        )
        bloques = resp.get('bloques_ui') or []
        self.assertEqual(len(bloques), 1)
        b0 = bloques[0]
        self.assertEqual(b0['tipo'], 'servicios_agrupados')
        self.assertEqual(b0['total'], 1)
        self.assertEqual(b0['categorias'][0]['nombre'], 'Mantención')
        self.assertEqual(b0['categorias'][0]['items'][0]['nombre'], 'Cambio aceite motor')
        self.assertIn('$', b0['categorias'][0]['items'][0]['precio_clp'])

        # Verificar persistencia en GET /dueno/hilos/<id>/
        client = APIClient()
        client.force_authenticate(user=self.dueno)
        r = client.get(f'/api/agente-ia/dueno/hilos/{resp["hilo_id"]}/', secure=True)
        self.assertEqual(r.status_code, 200)
        msg_agente = [m for m in r.data['mensajes'] if m['rol'] == 'agente'][-1]
        self.assertEqual(msg_agente['vista']['bloques_ui'][0]['tipo'], 'servicios_agrupados')

    def test_crud_cotizacion_eliminar_verificado_en_bd_y_bitacora(self):
        cot = CotizacionCanal.objects.create(
            taller=self.taller,
            cliente_nombre='Carlos Pérez',
            cliente_telefono='+56988887777',
            servicio_nombre='Cambio de frenos',
            mano_obra_clp=Decimal('50000'),
            costo_repuestos_clp=Decimal('35000'),
            estado='borrador',
        )
        prop = self._decir(
            f'Elimina la cotización #{cot.id}',
            [
                _fc('listar_cotizaciones_taller', busqueda='Carlos'),
                _fc('proponer_cotizacion', accion='eliminar', cotizacion_id=cot.id),
            ],
        )
        self.assertIsNotNone(prop['permiso'])
        token = prop['confirmacion']['token']

        hecho = self._decir('Sí, elimínala', [], hilo=prop['hilo_id'], confirmar=token)
        self.assertFalse(CotizacionCanal.objects.filter(id=cot.id).exists())
        self.assertIsNotNone(hecho.get('comprobante'))
        self.assertTrue(hecho['comprobante']['verificado_en_bd'])
        self.assertEqual(hecho['comprobante']['entidad'], 'cotizacion')
        self.assertEqual(hecho['comprobante']['tipo_accion'], 'eliminar')
        self.assertTrue(AgenteDuenoAccionLog.objects.filter(taller=self.taller, entidad='cotizacion', entidad_id=str(cot.id)).exists())

    def test_aislamiento_multi_taller_no_permite_eliminar_cotizacion_ajena(self):
        cot_ajena = CotizacionCanal.objects.create(
            taller=self.otro_taller,
            cliente_nombre='Ajeno',
            servicio_nombre='Embrague',
            mano_obra_clp=Decimal('100000'),
            estado='borrador',
        )
        resp = self._decir(
            f'Elimina la cotización #{cot_ajena.id}',
            [
                _fc('proponer_cotizacion', accion='eliminar', cotizacion_id=cot_ajena.id),
                _dice('No encontré esa cotización en tu taller.'),
            ],
        )
        self.assertIsNone(resp.get('permiso'))
        self.assertTrue(CotizacionCanal.objects.filter(id=cot_ajena.id).exists())

    def test_bucle_lote_dos_mutaciones_en_un_permiso_y_verificacion_bd(self):
        c1 = CotizacionCanal.objects.create(taller=self.taller, cliente_nombre='Ana', servicio_nombre='Alineación', mano_obra_clp=Decimal('25000'))
        c2 = CotizacionCanal.objects.create(taller=self.taller, cliente_nombre='Luis', servicio_nombre='Balanceo', mano_obra_clp=Decimal('20000'))

        prop = self._decir(
            f'Elimina las cotizaciones #{c1.id} y #{c2.id}',
            [
                _fc_multi([
                    ('proponer_cotizacion', {'accion': 'eliminar', 'cotizacion_id': c1.id}),
                    ('proponer_cotizacion', {'accion': 'eliminar', 'cotizacion_id': c2.id}),
                ]),
            ],
        )
        self.assertIsNotNone(prop['permiso'])
        self.assertIn('2 acciones', prop['permiso']['titulo'])
        hecho = self._decir('Confirmo', [], hilo=prop['hilo_id'], confirmar=prop['confirmacion']['token'])
        self.assertFalse(CotizacionCanal.objects.filter(id__in=[c1.id, c2.id]).exists())
        self.assertEqual(len(hecho['bloques_ui']), 2)
        self.assertTrue(all(b['verificado_en_bd'] for b in hecho['bloques_ui']))

    def test_crud_cliente_y_cita_eliminar_verificado(self):
        cita = CitaAgendaPersonal.objects.create(
            taller=self.taller,
            fecha_servicio=date(2026, 12, 29),
            hora_servicio=time(10, 0),
            estado='activa',
            creado_por=self.dueno,
        )
        CitaAgendaPersonalDetalle.objects.create(cita=cita, cliente_nombre='Mario Gómez', cliente_telefono='+56977776666', servicio_nombre='Scanner')

        prop_cita = self._decir(
            'Elimina la cita de Mario Gómez',
            [_fc('proponer_cita', accion='eliminar', cita_id=cita.id)],
        )
        hecho_cita = self._decir('Sí', [], hilo=prop_cita['hilo_id'], confirmar=prop_cita['confirmacion']['token'])
        self.assertFalse(CitaAgendaPersonal.objects.filter(id=cita.id).exists())
        self.assertTrue(hecho_cita['comprobante']['verificado_en_bd'])

        # Cliente crear y luego eliminar
        prop_cli = self._decir(
            'Registra al cliente Diego Soto +56955554444',
            [_fc('proponer_cliente', accion='crear', nombre='Diego Soto', telefono='+56955554444')],
        )
        hecho_cli = self._decir('Sí', [], hilo=prop_cli['hilo_id'], confirmar=prop_cli['confirmacion']['token'])
        self.assertTrue(hecho_cli['comprobante']['verificado_en_bd'])

        prop_del = self._decir(
            'Elimina al cliente Diego Soto',
            [_fc('proponer_cliente', accion='eliminar', busqueda='Diego Soto')],
        )
        hecho_del = self._decir('Sí', [], hilo=prop_del['hilo_id'], confirmar=prop_del['confirmacion']['token'])
        self.assertTrue(hecho_del['comprobante']['verificado_en_bd'])

    def test_herramientas_universales_componibles_cualquier_tarea_del_taller(self):
        prop = self._decir(
            'Actualiza el teléfono del taller a +56911223344 y crea el proveedor AutoParts Sur',
            [
                _fc('consultar_entidad_taller', entidad='catalogo'),
                _fc_multi([
                    ('proponer_accion_taller', {'entidad': 'taller', 'accion': 'editar', 'datos_json': json.dumps({'telefono': '+56911223344'})}),
                    ('proponer_accion_taller', {'entidad': 'proveedores_repuestos', 'accion': 'crear', 'datos_json': json.dumps({'nombre': 'AutoParts Sur', 'comuna': 'La Florida'})}),
                ]),
            ],
        )
        hecho = self._decir('Dale', [], hilo=prop['hilo_id'], confirmar=prop['confirmacion']['token'])
        self.taller.refresh_from_db()
        self.assertEqual(self.taller.telefono, '+56911223344')
        self.assertTrue(ProveedorRepuestos.objects.filter(taller=self.taller, nombre='AutoParts Sur').exists())
        self.assertEqual(len(hecho['bloques_ui']), 2)

    def test_endpoints_historial_nueva_conversacion_acciones_y_403_mecanico(self):
        client_dueno = APIClient()
        client_dueno.force_authenticate(user=self.dueno)

        # Crear nueva conversación vía POST
        r_new = client_dueno.post('/api/agente-ia/dueno/hilos/', {'titulo': 'Revisión mensual'}, format='json', secure=True)
        self.assertEqual(r_new.status_code, 201)
        hilo_id = r_new.data['id']

        # Listar conversaciones
        r_list = client_dueno.get('/api/agente-ia/dueno/hilos/', secure=True)
        self.assertEqual(r_list.status_code, 200)
        self.assertTrue(any(h['id'] == hilo_id and 'cantidad_mensajes' in h for h in r_list.data))

        # Listar bitácora de acciones
        r_acc = client_dueno.get('/api/agente-ia/dueno/acciones/', secure=True)
        self.assertEqual(r_acc.status_code, 200)
        self.assertIsInstance(r_acc.data, list)

        # Mecánico recibe 403 en todos los endpoints
        client_mec = APIClient()
        client_mec.force_authenticate(user=self.mecanico_user)
        self.assertEqual(client_mec.get('/api/agente-ia/dueno/hilos/', secure=True).status_code, 403)
        self.assertEqual(client_mec.post('/api/agente-ia/dueno/hilos/', {}, format='json', secure=True).status_code, 403)