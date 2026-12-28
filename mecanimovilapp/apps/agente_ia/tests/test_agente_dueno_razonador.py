"""Pruebas del Agente del taller autónomo v2 (function calling nativo + permisos + bloqueo mecánico)."""
from __future__ import annotations

from datetime import date, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mecanimovilapp.apps.agente_ia.models import AgenteDuenoAvisoCliente
from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import (
    guardar_regla_operativa,
    leer_reglas_taller,
    listar_y_clasificar_servicios,
    montos_en,
)
from mecanimovilapp.apps.agente_ia.services.agente_dueno_razonador import responder_razonando
from mecanimovilapp.apps.agente_ia.services.orquestador import _extraer_turno_herramientas
from mecanimovilapp.apps.chat.models import Conversation, Message
from mecanimovilapp.apps.omnichannel.models import ExternalContact, ProviderChannelConnection
from mecanimovilapp.apps.ordenes.models import (
    CitaAgendaPersonal,
    CitaAgendaPersonalDetalle,
    CotizacionCanal,
)
from mecanimovilapp.apps.servicios.models import CategoriaServicio, OfertaServicio, Servicio
from mecanimovilapp.apps.usuarios.models import MiembroTaller, Taller

User = get_user_model()
MODELO_TOOLS = 'mecanimovilapp.apps.agente_ia.services.orquestador._llamar_gemini_con_herramientas'


def _fc(nombre: str, **args):
    return ({
        'function_calls': [{'name': nombre, 'args': args}],
        'text': '',
        'model_parts': [{'functionCall': {'name': nombre, 'args': args}}],
    }, None)


def _dice(texto: str):
    return ({
        'function_calls': [],
        'text': texto,
        'model_parts': [{'text': texto}],
    }, None)


class AgenteRazonadorV2Tests(TestCase):
    def setUp(self):
        self.dueno = User.objects.create_user(username='dueno_v2', password='x')
        self.taller = Taller.objects.create(usuario=self.dueno, nombre='Taller Pro')
        self.mecanico = User.objects.create_user(username='meca_v2', password='x')
        MiembroTaller.objects.create(
            taller=self.taller, usuario=self.mecanico, nombre='Meca', rol='mecanico', activo=True,
        )
        self.cat_frenos = CategoriaServicio.objects.create(nombre='Frenos')
        self.cat_mant = CategoriaServicio.objects.create(nombre='Mantención')
        self.servicio = Servicio.objects.create(nombre='Cambio de pastillas de freno')
        self.servicio.categorias.add(self.cat_frenos)
        self.serv_aceite = Servicio.objects.create(nombre='Cambio de aceite y filtro')
        self.serv_aceite.categorias.add(self.cat_mant)

    def _decir(self, texto, decisiones, hilo=None, user=None, **extra):
        with patch(MODELO_TOOLS, side_effect=decisiones) as modelo:
            respuesta = responder_razonando(
                self.taller, texto, hilo_id=hilo, user=user or self.dueno, **extra
            )
        self.modelo = modelo
        return respuesta

    def test_extraer_turno_herramientas_filtra_thought_y_extrae_function_call(self):
        body = {
            'candidates': [{
                'content': {
                    'parts': [
                        {'thought': True, 'text': 'razonamiento interno'},
                        {'functionCall': {'name': 'buscar_clientes', 'args': {'query': 'Juan'}}},
                    ],
                },
            }],
        }
        turno = _extraer_turno_herramientas(body)
        self.assertIsNotNone(turno)
        self.assertEqual(turno['function_calls'], [{'name': 'buscar_clientes', 'args': {'query': 'Juan'}}])
        self.assertEqual(turno['text'], '')

    def test_bucle_react_multipaso_buscar_cliente_y_servicios_pendientes(self):
        cita = CitaAgendaPersonal.objects.create(
            taller=self.taller,
            creado_por=self.dueno,
            fecha_servicio=date.today() + timedelta(days=1),
            hora_servicio=time(10, 30),
            estado='activa',
        )
        CitaAgendaPersonalDetalle.objects.create(
            cita=cita,
            cliente_nombre='Carlos Pérez',
            cliente_telefono='+56911112222',
            vehiculo_marca='Toyota',
            vehiculo_modelo='Yaris',
            vehiculo_patente='ABCD12',
            servicio_nombre='Cambio de pastillas de freno',
            precio_referencia=Decimal("45000"),
        )
        CotizacionCanal.objects.create(
            taller=self.taller,
            cliente_nombre='Carlos Pérez',
            cliente_telefono='+56911112222',
            servicio_nombre='Alineación y balanceo',
            estado='enviada',
            total_clp=30000,
        )

        resp = self._decir(
            '¿Qué servicios pendientes tiene Carlos Pérez?',
            [
                _fc('buscar_clientes', query='Carlos Pérez'),
                _fc('servicios_pendientes_cliente', cliente_query='Carlos Pérez', telefono='+56911112222'),
                _dice('Carlos Pérez tiene 2 pendientes: cita de pastillas ($45.000) y cotización enviada de alineación ($30.000).'),
            ],
        )
        self.assertEqual(resp['motor'], 'razonamiento_v2')
        self.assertEqual(len(resp['pasos']), 2)
        self.assertIn('Carlos Pérez', resp['resumen'])
        # Verifica que la 3ª llamada al modelo recibió los functionResponse reales con ambos pendientes
        ultimo_call = self.modelo.call_args_list[-1].kwargs
        ultimo_contents = ultimo_call['contents']
        fr_parts = [
            p["functionResponse"]["response"]["result"]
            for turn in ultimo_contents
            for p in turn.get("parts", [])
            if "functionResponse" in p
        ]
        self.assertEqual(len(fr_parts), 2)
        self.assertEqual(fr_parts[0]['total'], 1)
        self.assertEqual(fr_parts[1]['total_pendientes_y_en_curso'], 2)

    def test_listar_y_clasificar_servicios_por_categoria_y_estado(self):
        OfertaServicio.objects.create(
            taller=self.taller,
            tipo_proveedor='taller',
            servicio=self.servicio,
            tipo_servicio='sin_repuestos',
            costo_mano_de_obra_sin_iva=Decimal("25000"),
            disponible=True,
        )
        OfertaServicio.objects.create(
            taller=self.taller,
            tipo_proveedor='taller',
            servicio=self.serv_aceite,
            tipo_servicio='sin_repuestos',
            costo_mano_de_obra_sin_iva=Decimal("20000"),
            disponible=False,
        )
        res = listar_y_clasificar_servicios(self.taller)
        self.assertEqual(res['total'], 2)
        self.assertEqual(res['en_linea'], 1)
        self.assertEqual(res['pausados'], 1)
        cats = {c['categoria']: c for c in res['resumen_por_categoria']}
        self.assertEqual(cats['Frenos'], {'categoria': 'Frenos', 'total': 1, 'en_linea': 1, 'pausados': 0})
        self.assertEqual(cats['Mantención'], {'categoria': 'Mantención', 'total': 1, 'en_linea': 0, 'pausados': 1})

    def test_proponer_crear_publicar_y_pausar_servicio_con_permiso(self):
        prop = self._decir(
            'Crea pastillas sin repuestos a 25 mil pesos',
            [_fc("proponer_servicio", accion="crear", servicio_id=self.servicio.id, con_repuestos=False, mano_obra_clp=25000)],
        )
        self.assertEqual(OfertaServicio.objects.count(), 0)
        self.assertIsNotNone(prop['permiso'])
        token = prop['confirmacion']['token']

        hecho = self._decir('Sí, crear servicio', [], hilo=prop['hilo_id'], confirmar=token)
        oferta = OfertaServicio.objects.get(taller=self.taller)
        self.assertEqual(oferta.costo_mano_de_obra_sin_iva, Decimal("25000"))
        self.assertTrue(oferta.disponible)
        self.assertIn('Creé', hecho['resumen'])

        # Pausar con permiso
        prop_pausa = self._decir(
            'Pausa ese servicio',
            [_fc("proponer_servicio", accion="pausar", oferta_id=oferta.id)],
            hilo=prop['hilo_id'],
        )
        oferta.refresh_from_db()
        self.assertTrue(oferta.disponible)
        self._decir('Sí', [], hilo=prop['hilo_id'], confirmar=prop_pausa['confirmacion']['token'])
        oferta.refresh_from_db()
        self.assertFalse(oferta.disponible)

        # Publicar (poner en línea) con permiso
        prop_pub = self._decir(
            'Ponlo en línea de nuevo',
            [_fc("proponer_servicio", accion="publicar", oferta_id=oferta.id)],
            hilo=prop['hilo_id'],
        )
        self._decir('Sí', [], hilo=prop['hilo_id'], confirmar=prop_pub['confirmacion']['token'])
        oferta.refresh_from_db()
        self.assertTrue(oferta.disponible)

    def test_no_acepta_precios_inventados_por_el_modelo(self):
        resp = self._decir(
            'Crea cambio de pastillas sin repuestos',
            [
                _fc("proponer_servicio", accion="crear", servicio_id=self.servicio.id, con_repuestos=False, mano_obra_clp=48000),
                _dice("¿Qué valor quieres poner para la mano de obra?"),
            ],
        )
        self.assertIsNone(resp['confirmacion'])
        self.assertEqual(OfertaServicio.objects.count(), 0)
        self.assertIn('mano de obra', resp['resumen'].lower())

    def test_enviar_mensaje_real_por_whatsapp_conectado_tras_permiso(self):
        ct = ContentType.objects.get_for_model(Taller)
        conn = ProviderChannelConnection.objects.create(
            content_type=ct,
            object_id=self.taller.id,
            usuario=self.dueno,
            channel='WHATSAPP',
            enabled=True,
            status='conectada',
            access_token='tok_live',
            phone_number_id='123456',
        )
        ext = ExternalContact.objects.create(
            connection=conn,
            external_id='56988887777',
            display_name='María Soto',
            phone='+56988887777',
        )
        conv = Conversation.objects.create(
            type='OMNICHANNEL',
            source_channel='WHATSAPP',
            external_contact=ext,
        )
        # Ventana de 24h abierta (mensaje inbound reciente)
        Message.objects.create(
            conversation=conv,
            content='Hola, ¿está listo mi auto?',
            direction='inbound',
        )

        prop = self._decir(
            'Escríbele a María Soto que su auto ya está listo para retiro',
            [_fc(
                'proponer_enviar_mensaje_cliente',
                cliente_nombre='María Soto',
                telefono='+56988887777',
                mensaje='Hola María, tu auto ya está listo para retiro en el taller.',
            )],
        )
        self.assertTrue(prop['permiso']['envio_automatico'])
        self.assertEqual(Message.objects.filter(direction='outbound').count(), 0)

        with patch('mecanimovilapp.apps.omnichannel.tasks.send_meta_message.delay') as mock_delay:
            enviado = self._decir('Sí, enviar', [], hilo=prop['hilo_id'], confirmar=prop['confirmacion']['token'])

        outbound = Message.objects.filter(conversation=conv, direction='outbound').first()
        self.assertIsNotNone(outbound)
        self.assertIn('listo para retiro', outbound.content)
        mock_delay.assert_called_once_with(outbound.id)
        self.assertEqual(enviado['titulo'], 'Mensaje enviado')
        self.assertEqual(AgenteDuenoAvisoCliente.objects.count(), 1)

    def test_enviar_mensaje_sin_canal_conectado_ofrece_fallback_honesto(self):
        prop = self._decir(
            'Mándale un mensaje a Pedro (+56977776666) avisando que llegó el repuesto',
            [_fc(
                'proponer_enviar_mensaje_cliente',
                cliente_nombre='Pedro',
                telefono='+56977776666',
                mensaje='Hola Pedro, ya llegó tu repuesto.',
            )],
        )
        self.assertFalse(prop['permiso']['envio_automatico'])
        hecho = self._decir('Sí', [], hilo=prop['hilo_id'], confirmar=prop['confirmacion']['token'])
        self.assertIsNotNone(hecho['abrir_whatsapp'])
        self.assertEqual(hecho['abrir_whatsapp']['telefono'], '+56977776666')

    def test_memoria_taller_se_guarda_y_se_inyecta_en_prompt(self):
        res = guardar_regla_operativa(self.taller, 'No trabajamos domingos ni festivos.')
        self.assertTrue(res['guardada'])
        self.assertIn('No trabajamos domingos ni festivos.', leer_reglas_taller(self.taller))
        self._decir('Hola', [_dice('Hola, ¿en qué te ayudo?')])
        sys_inst = self.modelo.call_args.kwargs['system_instruction']
        self.assertIn('No trabajamos domingos ni festivos.', sys_inst)

    def test_mecanico_recibe_403_y_dueno_ve_capacidades_v2(self):
        api = APIClient()
        api.force_authenticate(user=self.mecanico)
        for metodo, ruta, payload in (
            ('get', '/api/agente-ia/capacidades/', None),
            ('get', '/api/agente-ia/config/', None),
            ('post', '/api/agente-ia/dueno/', {'texto': 'Hola', 'modo': 'razonamiento'}),
        ):
            resp = getattr(api, metodo)(ruta, payload, format='json', secure=True) if payload else getattr(api, metodo)(ruta, secure=True)
            self.assertEqual(resp.status_code, 403, ruta)

        api.force_authenticate(user=self.dueno)
        cap = api.get('/api/agente-ia/capacidades/', secure=True)
        self.assertEqual(cap.status_code, 200)
        self.assertTrue(cap.data['razonamiento'])
        self.assertTrue(cap.data['tool_calling_nativo'])
        self.assertEqual(cap.data['version'], 2)

    def test_montos_escritos(self):
        self.assertEqual(montos_en('mano de obra 25 mil y filtro 12.500 o 8 lucas'), {25000, 12500, 8000})

    def test_envio_sin_canal_conectado_no_pide_conectar_y_devuelve_auto_abrir_con_link_y_pdf(self):
        from mecanimovilapp.apps.ordenes.models import CotizacionCanal

        cot = CotizacionCanal.objects.create(
            taller=self.taller,
            creado_por=self.dueno,
            es_libre=True,
            cliente_nombre='Pedro Rojas',
            cliente_telefono='+56977776666',
            servicio_nombre='Cambio de embrague',
            mano_obra_clp=Decimal('120000'),
            costo_repuestos_clp=Decimal('95000'),
            total_clp=Decimal('215000'),
            estado='borrador',
        )
        prop = self._decir(
            'Envíale a Pedro Rojas su cotización por WhatsApp con el PDF y link',
            [_fc(
                'proponer_enviar_mensaje_cliente',
                cliente_nombre='Pedro Rojas',
                telefono='+56977776666',
                cotizacion_id=cot.id,
                mensaje='Hola Pedro, te comparto tu cotización completa de cambio de embrague.',
            )],
        )
        self.assertIsNotNone(prop['permiso'])
        self.assertFalse(prop['permiso']['envio_automatico'])
        self.assertNotIn('conectar', prop['resumen'].lower())
        self.assertNotIn('no puedo enviarlo', prop['resumen'].lower())
        self.assertEqual(prop['permiso']['accion_etiqueta'], 'Aprobar y abrir WhatsApp')

        hecho = self._decir('Sí', [], hilo=prop['hilo_id'], confirmar=prop['confirmacion']['token'])
        cot.refresh_from_db()
        self.assertEqual(cot.estado, 'enviada')
        self.assertTrue(cot.token)
        self.assertIsNotNone(hecho['abrir_whatsapp'])
        self.assertTrue(hecho['abrir_whatsapp']['auto_abrir'])
        self.assertEqual(hecho['abrir_whatsapp']['telefono'], '+56977776666')
        self.assertIn(cot.token, hecho['link_publico'])
        self.assertIn(f'/api/ordenes/cotizaciones-publicas/{cot.token}/pdf/', hecho['pdf_url'])
        self.assertIn(hecho['link_publico'], hecho['abrir_whatsapp']['texto'])
        self.assertIn(hecho['pdf_url'], hecho['abrir_whatsapp']['texto'])

    def test_envio_por_whatsapp_central_plataforma_cuando_taller_no_tiene_canal(self):
        from unittest.mock import MagicMock

        mock_resp = MagicMock(status_code=200)
        with patch.dict(
            'os.environ',
            {
                'PLATFORM_WHATSAPP_PHONE_NUMBER_ID': '999888777',
                'PLATFORM_WHATSAPP_ACCESS_TOKEN': 'tok_plataforma_test',
            },
        ), patch(
            'mecanimovilapp.apps.omnichannel.services.meta_graph.MetaGraphClient.send_whatsapp_text',
            return_value=mock_resp,
        ) as mock_text, patch(
            'mecanimovilapp.apps.omnichannel.services.meta_graph.MetaGraphClient.send_whatsapp_media',
            return_value=mock_resp,
        ) as mock_media:
            prop = self._decir(
                'Envíale a Carla Díaz la cotización completa de cambio de pastillas por $85.000',
                [_fc(
                    'proponer_enviar_cotizacion_cliente',
                    cliente_nombre='Carla Díaz',
                    telefono='+56966665555',
                    servicio_nombre='Cambio de pastillas delanteras',
                    mano_obra_clp=35000,
                    repuestos=[{'nombre': 'Juego pastillas Brembo', 'precio_clp': 50000, 'cantidad': 1}],
                    vehiculo_marca='Toyota',
                    vehiculo_modelo='Yaris',
                    vehiculo_anio=2020,
                    mensaje='Hola Carla, te envío la cotización completa para tu Toyota Yaris.',
                )],
            )
            self.assertTrue(prop['permiso']['envio_automatico'])
            self.assertEqual(prop['permiso']['canal'], 'WhatsApp central MecaniMovil')

            hecho = self._decir('Aprobar', [], hilo=prop['hilo_id'], confirmar=prop['confirmacion']['token'])

        mock_text.assert_called_once()
        args_text = mock_text.call_args[0]
        self.assertEqual(args_text[0], '999888777')
        self.assertEqual(args_text[1], '56966665555')
        self.assertIn('/cotizacion/', args_text[2])
        mock_media.assert_called_once()
        args_media = mock_media.call_args[0]
        self.assertEqual(args_media[2], 'document')
        self.assertIn('/pdf/', args_media[3])
        self.assertIsNotNone(hecho['link_publico'])
        self.assertIsNotNone(hecho['pdf_url'])
        self.assertIsNone(hecho['abrir_whatsapp'])

    def test_emision_y_envio_cotizacion_completa_end_to_end_sin_canal(self):
        from mecanimovilapp.apps.ordenes.models import CotizacionCanal

        antes = CotizacionCanal.objects.filter(taller=self.taller).count()
        prop = self._decir(
            'Contacta a Luis Pérez (+56955554444) y envíale cotización completa de afinamiento por $90.000',
            [_fc(
                'proponer_enviar_cotizacion_cliente',
                cliente_nombre='Luis Pérez',
                telefono='+56955554444',
                servicio_nombre='Afinamiento completo',
                mano_obra_clp=40000,
                repuestos=[{'nombre': 'Kit bujías y filtros', 'precio_clp': 50000, 'cantidad': 1}],
                vehiculo_marca='Kia',
                vehiculo_modelo='Rio',
                vehiculo_anio=2019,
                vehiculo_patente='BBCD12',
            )],
        )
        self.assertIsNotNone(prop['permiso'])
        self.assertEqual(CotizacionCanal.objects.filter(taller=self.taller).count(), antes)

        hecho = self._decir('Sí', [], hilo=prop['hilo_id'], confirmar=prop['confirmacion']['token'])
        self.assertEqual(CotizacionCanal.objects.filter(taller=self.taller).count(), antes + 1)
        cot = CotizacionCanal.objects.filter(taller=self.taller, cliente_nombre='Luis Pérez').first()
        self.assertIsNotNone(cot)
        self.assertEqual(cot.estado, 'enviada')
        self.assertEqual(int(cot.total_clp), 90000)
        self.assertTrue(cot.token)
        self.assertEqual(hecho['link_publico'], cot.url_publica)
        self.assertIn(cot.token, hecho['pdf_url'])
        self.assertTrue(hecho['abrir_whatsapp']['auto_abrir'])

    def test_prompt_prohibe_pedir_conectar_canal(self):
        self._decir('Envíale un WhatsApp a Juan', [_dice('Buscando a Juan...')])
        sys_inst = self.modelo.call_args.kwargs['system_instruction']
        self.assertIn('nunca pidas conectar un canal', sys_inst.lower())

    def test_endpoint_dueno_sin_modo_usa_motor_v2_por_defecto(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user=self.dueno)
        with patch(MODELO_TOOLS, return_value=_dice('Aquí tienes el resumen del taller.')):
            resp = client.post('/api/agente-ia/dueno/', {'texto': 'Hola, revisa el taller'}, format='json', secure=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['motor'], 'razonamiento_v2')
        self.assertIn('resumen del taller', resp.data['resumen'])

    def test_crear_servicio_por_nombre_y_precio_unico_sin_bloqueos(self):
        from mecanimovilapp.apps.servicios.models import OfertaServicio

        # Incluso si el servicio en catálogo tiene requiere_repuestos=True y solo se da nombre + precio total
        self.serv_aceite.requiere_repuestos = True
        self.serv_aceite.save(update_fields=['requiere_repuestos'])

        prop = self._decir(
            'Crea el servicio de cambio de aceite a $45.000 y ponlo en línea',
            [_fc(
                'proponer_servicio',
                accion='crear',
                servicio_nombre='Cambio de aceite',
                precio_total_clp=45000,
                disponible=True,
            )],
        )
        self.assertIsNotNone(prop['permiso'])
        self.assertEqual(prop['permiso']['tipo'], 'servicio')
        self.assertTrue(prop['confirmacion']['token'])

        hecho = self._decir('Sí, dale', [], hilo=prop['hilo_id'], confirmar=prop['confirmacion']['token'])
        oferta = OfertaServicio.objects.filter(taller=self.taller, servicio=self.serv_aceite).first()
        self.assertIsNotNone(oferta)
        self.assertTrue(oferta.disponible)
        self.assertEqual(int(oferta.costo_mano_de_obra_sin_iva), 45000)
        self.assertIn('en línea', hecho['resumen'].lower())

    def test_proponer_y_crear_reagendar_cancelar_cita_con_permiso(self):
        from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal

        antes = CitaAgendaPersonal.objects.filter(taller=self.taller).count()
        prop = self._decir(
            'Agenda a Carlos Soto (+56977778888) para cambio de aceite el 2026-12-30 a las 10:30',
            [_fc(
                'proponer_cita',
                accion='crear',
                cliente_nombre='Carlos Soto',
                telefono='+56977778888',
                servicio_nombre='Cambio de aceite',
                fecha='2026-12-30',
                hora='10:30',
                vehiculo_marca='Toyota',
                vehiculo_modelo='Corolla',
            )],
        )
        self.assertIsNotNone(prop['permiso'])
        self.assertEqual(CitaAgendaPersonal.objects.filter(taller=self.taller).count(), antes)

        hecho = self._decir('Sí', [], hilo=prop['hilo_id'], confirmar=prop['confirmacion']['token'])
        self.assertEqual(CitaAgendaPersonal.objects.filter(taller=self.taller).count(), antes + 1)
        cita = CitaAgendaPersonal.objects.filter(taller=self.taller, detalle__cliente_nombre='Carlos Soto').first()
        self.assertIsNotNone(cita)
        self.assertEqual(cita.fecha_servicio.isoformat(), '2026-12-30')
        self.assertIn('Carlos Soto', hecho['resumen'])

        # Reagendar la cita creada
        prop_re = self._decir(
            'Reagenda la cita de Carlos Soto para el 2026-12-31 a las 11:00',
            [_fc('proponer_cita', accion='reagendar', cita_id=cita.id, fecha='2026-12-31', hora='11:00')],
            hilo=prop['hilo_id'],
        )
        self._decir('Confirmo', [], hilo=prop['hilo_id'], confirmar=prop_re['confirmacion']['token'])
        cita.refresh_from_db()
        self.assertEqual(cita.fecha_servicio.isoformat(), '2026-12-31')

        # Cancelar la cita
        prop_can = self._decir(
            'Cancela la cita de Carlos Soto',
            [_fc('proponer_cita', accion='cancelar', cita_id=cita.id)],
            hilo=prop['hilo_id'],
        )
        self._decir('Sí', [], hilo=prop['hilo_id'], confirmar=prop_can['confirmacion']['token'])
        cita.refresh_from_db()
        self.assertEqual(cita.estado, 'cancelada')

    def test_consultar_caja_taller_devuelve_cifras_reales(self):
        from datetime import date, time
        from decimal import Decimal
        from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CitaAgendaPersonalDetalle

        hoy = timezone.localdate()
        cita = CitaAgendaPersonal.objects.create(
            taller=self.taller,
            fecha_servicio=hoy,
            hora_servicio=time(9, 0),
            duracion_minutos=60,
            tipo_servicio='taller',
            estado='cerrada',
            cerrada_en=timezone.now(),
            cobro_estado='anotado',
            cobro_monto_clp=Decimal('65000'),
            creado_por=self.dueno,
        )
        CitaAgendaPersonalDetalle.objects.create(
            cita=cita,
            cliente_nombre='Elena Muñoz',
            servicio_nombre='Frenos traseros',
        )

        resp = self._decir(
            '¿Cuánto llevamos vendido este mes en caja?',
            [
                _fc('consultar_caja_taller', periodo='mes'),
                _dice('Este mes llevas 1 cita cobrada por $65.000 en Frenos traseros.'),
            ],
        )
        self.assertIn('$65.000', resp['resumen'])
        self.assertTrue(any('caja' in p['texto'].lower() for p in resp['pasos']))

    def test_function_declarations_cumplen_spec_gemini_v1beta_y_thought_signature(self):
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import FUNCTION_DECLARATIONS
        from mecanimovilapp.apps.agente_ia.services.orquestador import _extraer_turno_herramientas

        tipos_validos = {'STRING', 'NUMBER', 'INTEGER', 'BOOLEAN', 'ARRAY', 'OBJECT'}

        def validar_schema(schema, ruta):
            self.assertIsInstance(schema, dict, ruta)
            self.assertNotIn('additionalProperties', schema, f'{ruta}: additionalProperties no soportado en Gemini v1beta')
            tipo = schema.get('type')
            self.assertIn(tipo, tipos_validos, f'{ruta}: tipo inválido {tipo}')
            if tipo == 'OBJECT':
                props = schema.get('properties')
                self.assertIsInstance(props, dict, f'{ruta}: OBJECT sin properties')
                self.assertGreater(len(props), 0, f'{ruta}: OBJECT con properties vacío provoca HTTP 400 en Gemini v1beta')
                for k, v in props.items():
                    validar_schema(v, f'{ruta}.{k}')
            elif tipo == 'ARRAY':
                self.assertIn('items', schema, f'{ruta}: ARRAY sin items')
                validar_schema(schema['items'], f'{ruta}[]')

        self.assertGreaterEqual(len(FUNCTION_DECLARATIONS), 14)
        for decl in FUNCTION_DECLARATIONS:
            self.assertTrue(decl.get('name'))
            self.assertTrue(decl.get('description'))
            if 'parameters' in decl:
                validar_schema(decl['parameters'], decl['name'])

        # Verifica que _extraer_turno_herramientas preserva thought + thoughtSignature verbatim en model_parts
        body = {
            'candidates': [{
                'content': {
                    'parts': [
                        {'thought': True, 'text': 'Voy a consultar caja', 'thoughtSignature': 'sig_abc_123'},
                        {'functionCall': {'name': 'consultar_caja_taller', 'args': {'periodo': 'mes'}}, 'thoughtSignature': 'sig_fc_456'},
                    ],
                },
            }],
        }
        parsed = _extraer_turno_herramientas(body)
        self.assertIsNotNone(parsed)
        self.assertEqual(len(parsed['function_calls']), 1)
        self.assertEqual(parsed['text'], '')
        self.assertEqual(len(parsed['model_parts']), 2)
        self.assertEqual(parsed['model_parts'][0]['thoughtSignature'], 'sig_abc_123')
        self.assertEqual(parsed['model_parts'][1]['thoughtSignature'], 'sig_fc_456')

