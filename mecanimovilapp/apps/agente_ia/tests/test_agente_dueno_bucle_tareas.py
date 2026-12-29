"""Tests del ciclo de tareas completo (agentic loop) del Agente del taller."""
from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from mecanimovilapp.apps.agente_ia.models import AgenteDuenoTarea
from mecanimovilapp.apps.agente_ia.services.agente_dueno_razonador import responder_razonando
from mecanimovilapp.apps.usuarios.models import MiembroTaller, Notificacion, Taller

User = get_user_model()


def _fc(nombre: str, **args) -> dict:
    return {
        'function_calls': [{'name': nombre, 'args': args}],
        'model_parts': [{'functionCall': {'name': nombre, 'args': args}}],
        'text': '',
    }


def _texto(txt: str) -> dict:
    return {
        'function_calls': [],
        'model_parts': [{'text': txt}],
        'text': txt,
    }


@override_settings(SECURE_SSL_REDIRECT=False)
class AgenteDuenoBucleTareasTests(TestCase):
    def setUp(self):
        cache.clear()
        self.dueno = User.objects.create_user(
            username='dueno_bucle',
            email='dueno_bucle@test.cl',
            password='x',
            first_name='Sebastián',
            last_name='Márquez',
        )
        self.taller = Taller.objects.create(
            usuario=self.dueno,
            nombre='Taller Bucle Test',
            telefono='+56911112222',
            activo=True,
            verificado=True,
        )
        self.otro_dueno = User.objects.create_user(
            username='otro_dueno_bucle',
            email='otro_bucle@test.cl',
            password='x',
        )
        self.otro_taller = Taller.objects.create(
            usuario=self.otro_dueno,
            nombre='Otro Taller Ajeno',
            telefono='+56933334444',
            activo=True,
            verificado=True,
        )
        self.mecanico_user = User.objects.create_user(
            username='mecanico_bucle',
            email='mec_bucle@test.cl',
            password='x',
        )
        MiembroTaller.objects.create(
            taller=self.taller,
            usuario=self.mecanico_user,
            nombre='Mecánico Equipo',
            rol='mecanico',
            activo=True,
        )

    def _decir(self, texto: str, respuestas_llm: list[dict], *, hilo=None, confirmar=None, run_id=None):
        it = iter(respuestas_llm)

        def fake_gemini(**_kwargs):
            return next(it), None

        with patch(
            'mecanimovilapp.apps.agente_ia.services.orquestador._llamar_gemini_con_herramientas',
            side_effect=fake_gemini,
        ):
            return responder_razonando(
                self.taller,
                texto,
                hilo_id=hilo,
                user=self.dueno,
                confirmar=confirmar,
                run_id=run_id,
            )

    def test_tarea_exitosa_persiste_plan_y_se_recupera_sin_cache(self):
        """Una tarea general crea plan, registra pasos vivos, cierra en completada y sobrevive sin caché."""
        run_id = 'run-bucle-exito-01'
        resp = self._decir(
            '¿Qué servicios tengo configurados en el taller?',
            [
                _fc('listar_y_clasificar_servicios'),
                _texto('Revisé tu catálogo del taller y actualmente tienes los servicios al día.'),
            ],
            run_id=run_id,
        )
        self.assertTrue(resp['ok'])
        tarea_resp = resp.get('tarea')
        self.assertIsNotNone(tarea_resp)
        self.assertEqual(tarea_resp['estado'], 'completada')
        self.assertEqual(tarea_resp['estado_etiqueta'], 'Completada con éxito')
        self.assertTrue(len(tarea_resp['plan']) >= 2)
        self.assertEqual(tarea_resp['porcentaje'], 100)

        # Limpiar caché para verificar recuperación persistida en BD al volver a la pantalla
        cache.clear()
        client = APIClient(HTTP_X_FORWARDED_PROTO='https')
        client.force_authenticate(user=self.dueno)
        r_prog = client.get(f'/api/agente-ia/dueno/progreso/?run_id={run_id}')
        self.assertEqual(r_prog.status_code, 200)
        self.assertEqual(r_prog.data['estado'], 'completada')
        self.assertEqual(r_prog.data['run_id'], run_id)
        self.assertIsNotNone(r_prog.data.get('respuesta'))

    def test_tarea_parcial_cuando_una_herramienta_falla_y_otra_responde(self):
        """Si una herramienta falla y otra logra avanzar, la tarea cierra explícitamente como parcial."""
        resp = self._decir(
            'Revisa mi caja del mes y también la herramienta inexistente',
            [
                _fc('herramienta_que_no_existe'),
                _fc('consultar_caja_taller', periodo='mes'),
                _texto('Consulté la caja del mes, pero la otra consulta no está disponible.'),
            ],
            run_id='run-bucle-parcial-01',
        )
        self.assertTrue(resp['ok'])
        self.assertEqual(resp['tarea']['estado'], 'parcial')
        self.assertEqual(resp['tarea']['estado_etiqueta'], 'Completada parcialmente')
        self.assertGreaterEqual(resp['tarea']['reintentos'], 1)
        self.assertTrue(bool(resp['tarea']['motivo_cierre']))

    def test_tarea_fallida_con_motivo_cuando_llm_no_responde(self):
        """Si el motor falla, cierra en estado fallida con motivo claro y persiste en BD."""
        with patch(
            'mecanimovilapp.apps.agente_ia.services.orquestador._llamar_gemini_con_herramientas',
            return_value=(None, 'Timeout de red simulado'),
        ):
            resp = responder_razonando(
                self.taller,
                'Muéstrame la agenda de hoy',
                user=self.dueno,
                run_id='run-bucle-fallo-01',
            )
        self.assertFalse(resp['ok'])
        self.assertEqual(resp['tarea']['estado'], 'fallida')
        self.assertIn('Timeout de red simulado', resp['tarea']['motivo_cierre'])
        tarea_bd = AgenteDuenoTarea.objects.get(taller=self.taller, run_id='run-bucle-fallo-01')
        self.assertEqual(tarea_bd.estado, AgenteDuenoTarea.ESTADO_FALLIDA)

    def test_reintento_en_bucle_respeta_limite_y_cierra_fallida(self):
        """Ante fallos repetidos de la misma herramienta, corta al límite de reintentos sin loop infinito."""
        resp = self._decir(
            'Ejecuta algo que falla repetidamente',
            [
                _fc('herramienta_rota'),
                _fc('herramienta_rota'),
                _fc('herramienta_rota'),
                _texto('Intenté ejecutar la consulta varias veces pero falló y alcancé el límite de reintentos.'),
            ],
            run_id='run-bucle-limite-01',
        )
        self.assertEqual(resp['tarea']['estado'], 'fallida')
        self.assertGreaterEqual(resp['tarea']['reintentos'], 2)
        tarea_bd = AgenteDuenoTarea.objects.get(taller=self.taller, run_id='run-bucle-limite-01')
        self.assertEqual(tarea_bd.estado, AgenteDuenoTarea.ESTADO_FALLIDA)

    def test_pregunta_proactiva_general_pausa_y_reanuda_en_mismo_hilo(self):
        """Para crear servicio sin datos, pregunta proactivamente (esperando_respuesta) y reanuda al responder."""
        # Turno 1: pide crear servicio sin nombre ni precio -> pausa en esperando_respuesta
        r1 = self._decir('Quiero crear un servicio', [], run_id='run-pausa-01')
        self.assertTrue(r1['ok'])
        self.assertEqual(r1['tarea']['estado'], 'esperando_respuesta')
        self.assertTrue(len(r1.get('preguntas_aclaratorias') or []) >= 1)
        hilo_id = r1['hilo_id']
        tarea_id = r1['tarea']['id']

        tarea_pausada = AgenteDuenoTarea.objects.get(pk=tarea_id)
        self.assertEqual(tarea_pausada.estado, AgenteDuenoTarea.ESTADO_ESPERANDO_RESPUESTA)

        # Turno 2: el dueño responde en el mismo hilo -> reanuda la misma tarea
        r2 = self._decir(
            'Cambio de aceite y filtro a $35.000 solo mano de obra',
            [
                _fc('listar_y_clasificar_servicios'),
                _texto('Perfecto, ya tengo los datos de Cambio de aceite y filtro a $35.000.'),
            ],
            hilo=hilo_id,
        )
        self.assertTrue(r2['ok'])
        self.assertEqual(r2['tarea']['id'], tarea_id)
        self.assertEqual(r2['tarea']['estado'], 'completada')
        tarea_pausada.refresh_from_db()
        self.assertEqual(tarea_pausada.estado, AgenteDuenoTarea.ESTADO_COMPLETADA)

    def test_aislamiento_tenant_y_403_mecanico_en_endpoints_tareas(self):
        """GET dueno/tareas, detalle y progreso aíslan tenant y devuelven 403 a mecánicos."""
        tarea = AgenteDuenoTarea.objects.create(
            taller=self.taller,
            run_id='run-tenant-01',
            estado=AgenteDuenoTarea.ESTADO_COMPLETADA,
            titulo='Tarea taller A',
            resultado_resumen='Listo',
            porcentaje=100,
        )

        # Dueño de su taller sí ve sus tareas
        cli_dueno = APIClient(HTTP_X_FORWARDED_PROTO='https')
        cli_dueno.force_authenticate(user=self.dueno)
        r_list = cli_dueno.get('/api/agente-ia/dueno/tareas/')
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.data['tareas']), 1)
        self.assertEqual(r_list.data['tareas'][0]['id'], tarea.id)

        r_det = cli_dueno.get(f'/api/agente-ia/dueno/tareas/{tarea.id}/')
        self.assertEqual(r_det.status_code, 200)
        self.assertEqual(r_det.data['run_id'], 'run-tenant-01')

        # Otro taller NO ve las tareas del taller A
        cli_otro = APIClient(HTTP_X_FORWARDED_PROTO='https')
        cli_otro.force_authenticate(user=self.otro_dueno)
        r_otro_list = cli_otro.get('/api/agente-ia/dueno/tareas/')
        self.assertEqual(r_otro_list.status_code, 200)
        self.assertEqual(len(r_otro_list.data['tareas']), 0)

        r_otro_det = cli_otro.get(f'/api/agente-ia/dueno/tareas/{tarea.id}/')
        self.assertEqual(r_otro_det.status_code, 404)

        # Mecánico de equipo recibe 403 en todos los endpoints del agente
        cli_mec = APIClient(HTTP_X_FORWARDED_PROTO='https')
        cli_mec.force_authenticate(user=self.mecanico_user)
        self.assertEqual(cli_mec.get('/api/agente-ia/dueno/tareas/').status_code, 403)
        self.assertEqual(cli_mec.get(f'/api/agente-ia/dueno/tareas/{tarea.id}/').status_code, 403)
        self.assertEqual(cli_mec.get('/api/agente-ia/dueno/progreso/?run_id=run-tenant-01').status_code, 403)
        self.assertEqual(cli_mec.post('/api/agente-ia/dueno/', {'texto': 'Hola'}, format='json').status_code, 403)

    def test_modo_segundo_plano_crea_tarea_y_notifica_al_terminar(self):
        """async_mode=True responde 202, encola Celery y al ejecutarse guarda resultado y notificación interna."""
        cli_dueno = APIClient(HTTP_X_FORWARDED_PROTO='https')
        cli_dueno.force_authenticate(user=self.dueno)

        with patch('mecanimovilapp.apps.agente_ia.tasks.ejecutar_tarea_agente_dueno_task.delay') as mock_delay:
            r = cli_dueno.post(
                '/api/agente-ia/dueno/',
                {'texto': '¿Qué servicios tengo?', 'async_mode': True, 'run_id': 'run-async-01'},
                format='json',
            )
        self.assertEqual(r.status_code, 202)
        self.assertTrue(r.data['en_segundo_plano'])
        self.assertEqual(r.data['tarea']['estado'], 'en_curso')
        mock_delay.assert_called_once()

        # Simular ejecución de la tarea en segundo plano
        tarea = AgenteDuenoTarea.objects.get(pk=r.data['tarea_id'])
        with patch(
            'mecanimovilapp.apps.agente_ia.services.orquestador._llamar_gemini_con_herramientas',
            side_effect=[(_fc('listar_y_clasificar_servicios'), None), (_texto('Catálogo verificado.'), None)],
        ), patch('mecanimovilapp.apps.usuarios.tasks.send_expo_push_notification.delay') as mock_push:
            res_bg = responder_razonando(
                self.taller,
                '¿Qué servicios tengo?',
                hilo_id=tarea.hilo_id,
                user=self.dueno,
                run_id=tarea.run_id,
                tarea_existente=tarea,
                en_segundo_plano=True,
            )
        self.assertTrue(res_bg['ok'])
        tarea.refresh_from_db()
        self.assertEqual(tarea.estado, AgenteDuenoTarea.ESTADO_COMPLETADA)
        self.assertIsNotNone(tarea.notificado_en)
        self.assertTrue(
            Notificacion.objects.filter(usuario=self.dueno, titulo__icontains='Completada').exists()
        )
        mock_push.assert_called_once()
