"""API REST del agente IA conversacional."""
from __future__ import annotations

from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError

from mecanimovilapp.apps.agente_ia.models import (
    AgenteConversacionSesion,
    TallerAgenteConfig,
    TallerConocimientoDocumento,
)
from mecanimovilapp.apps.agente_ia.serializers import (
    AgenteSesionSerializer,
    TallerAgenteConfigSerializer,
    TallerConocimientoDocumentoSerializer,
)
from mecanimovilapp.apps.agente_ia.services.orquestador import (
    activar_agente_en_conversacion,
    desactivar_agente_en_chats_de_canal,
    pausar_sesion_por_mensaje_taller,
    reactivar_chats_tras_encender_master,
)
from mecanimovilapp.apps.agente_ia.services.aprendizaje_score import calcular_aprendizaje_taller
from mecanimovilapp.apps.agente_ia.services.rag import reindexar_conocimiento_taller
from mecanimovilapp.apps.agente_ia.tasks import procesar_documento_conocimiento_task
from mecanimovilapp.apps.suscripciones.cuotas_services import agente_ia_incluido_en_plan
from mecanimovilapp.apps.usuarios.services.taller_contexto import resolver_contexto_taller


class NoEsMecanicoDeEquipo(BasePermission):
    # El agente y su configuración son del dueño o gerente del taller.

    message = 'Los mecánicos no tienen acceso al agente del taller.'

    def has_permission(self, request, view):
        _, _, rol = resolver_contexto_taller(request.user)
        return rol != 'mecanico'


class AgenteIaViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated, NoEsMecanicoDeEquipo]

    def _taller(self, request):
        taller, _, _ = resolver_contexto_taller(request.user)
        if not taller:
            raise ValidationError({'error': 'No se encontró contexto de taller.'})
        return taller

    @action(detail=False, methods=['get', 'patch'], url_path='config')
    def config(self, request):
        taller = self._taller(request)
        config, _ = TallerAgenteConfig.objects.get_or_create(taller=taller)
        if request.method == 'GET':
            data = TallerAgenteConfigSerializer(config).data
            data['agente_ia_disponible_en_plan'] = agente_ia_incluido_en_plan(request.user)
            return Response(data)

        if request.data.get('habilitado') and not agente_ia_incluido_en_plan(request.user):
            raise ValidationError(
                {
                    'error': 'El Agente IA no está incluido en tu plan actual. '
                    'Sube al Plan Profesional o Premium para activarlo.',
                    'code': 'agente_ia_no_incluido',
                }
            )

        prev_habilitado = bool(config.habilitado)
        prev_canales = list(config.canales_habilitados or [])
        ser = TallerAgenteConfigSerializer(config, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        config.refresh_from_db()

        # Master OFF: no tocar flags por chat. El orquestador ya salta si
        # config.habilitado es False; apagar sesiones deja chats viejos mudos
        # cuando se vuelve a encender (los nuevos sí contestan).
        chats_apagados = 0
        chats_reactivados = 0
        reindex_encolado = False
        if config.habilitado:
            # Canal(es) deshabilitado(s) → apaga solo los chats de esos canales.
            todos = {'WHATSAPP', 'MESSENGER', 'INSTAGRAM', 'APP'}
            prev_set = set(prev_canales) if prev_canales else set(todos)
            new_canales = list(config.canales_habilitados or [])
            new_set = set(new_canales) if new_canales else set(todos)
            for canal in prev_set - new_set:
                chats_apagados += desactivar_agente_en_chats_de_canal(taller.id, canal)

        # Al encender el master, reanima chats que quedaron apagados por un toggle previo.
        if (not prev_habilitado) and config.habilitado:
            chats_reactivados = reactivar_chats_tras_encender_master(taller.id)
            try:
                from mecanimovilapp.apps.agente_ia.models import TallerConocimientoChunk

                ya_indexado = TallerConocimientoChunk.objects.filter(
                    taller_id=taller.id,
                    embedding__isnull=False,
                ).exists()
                if not ya_indexado:
                    reindexar_conocimiento_taller(taller.id)
                    reindex_encolado = True
            except Exception:
                # No bloquear el PATCH si Celery falla; el taller puede reindexar a mano.
                import logging
                logging.getLogger(__name__).exception(
                    'No se pudo encolar reindex al activar agente taller=%s',
                    taller.id,
                )

        data = TallerAgenteConfigSerializer(config).data
        data['reindex_encolado'] = reindex_encolado
        data['agente_ia_disponible_en_plan'] = agente_ia_incluido_en_plan(request.user)
        data['chats_desactivados'] = chats_apagados
        data['chats_reactivados'] = chats_reactivados
        return Response(data)

    @action(detail=False, methods=['get', 'post'], url_path='documentos')
    def documentos(self, request):
        taller = self._taller(request)
        if request.method == 'GET':
            docs = TallerConocimientoDocumento.objects.filter(taller=taller).order_by('-creado_en')
            return Response(
                TallerConocimientoDocumentoSerializer(
                    docs, many=True, context={'request': request}
                ).data
            )

        ser = TallerConocimientoDocumentoSerializer(data=request.data, context={'request': request})
        ser.is_valid(raise_exception=True)
        if not ser.validated_data.get('archivo') and not (ser.validated_data.get('texto_pegado') or '').strip():
            raise ValidationError({'detail': 'Sube un archivo o pega texto.'})
        doc = ser.save(taller=taller, creado_por=request.user)
        procesar_documento_conocimiento_task.delay(doc.id)
        return Response(
            TallerConocimientoDocumentoSerializer(doc, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=['delete'], url_path=r'documentos/(?P<doc_id>[^/.]+)')
    def eliminar_documento(self, request, doc_id=None):
        taller = self._taller(request)
        doc = TallerConocimientoDocumento.objects.filter(pk=doc_id, taller=taller).first()
        if not doc:
            return Response({'error': 'Documento no encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        # Borra chunks indexados y el archivo en Cloudflare R2 / storage.
        from mecanimovilapp.apps.agente_ia.models import TallerConocimientoChunk

        TallerConocimientoChunk.objects.filter(documento=doc).delete()
        if doc.archivo:
            try:
                doc.archivo.delete(save=False)
            except Exception:
                import logging

                logging.getLogger(__name__).exception(
                    'No se pudo borrar archivo R2 del documento %s', doc.id
                )
        doc.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'], url_path='sesion')
    def sesion(self, request):
        """Estado de sesión IA para una conversación. Nunca 400 por falta de contexto."""
        raw_id = (request.query_params.get('conversation_id') or '').strip()
        plan_ok = agente_ia_incluido_en_plan(request.user)
        if not raw_id.isdigit():
            return Response({
                'activa': False,
                'habilitado_en_chat': False,
                'agente_ia_disponible_en_plan': plan_ok,
            })

        taller, _, _ = resolver_contexto_taller(request.user)
        if not taller:
            return Response({
                'activa': False,
                'habilitado_en_chat': False,
                'agente_ia_disponible_en_plan': plan_ok,
            })

        conversation_id = int(raw_id)
        sesion = AgenteConversacionSesion.objects.filter(
            conversation_id=conversation_id,
            taller=taller,
        ).first()

        # Si aún no hay sesión y el plan incluye Agente IA, créala.
        # Activa solo si el master switch del taller está ON (opt-out por chat).
        if not sesion and plan_ok:
            from mecanimovilapp.apps.chat.models import Conversation
            from mecanimovilapp.apps.agente_ia.services.orquestador import (
                _obtener_o_crear_sesion,
            )

            conversation = Conversation.objects.filter(
                pk=conversation_id,
                participants=request.user,
            ).first()
            if conversation:
                sesion = _obtener_o_crear_sesion(conversation, taller.id)

        if not sesion:
            return Response({
                'activa': False,
                'habilitado_en_chat': False,
                'agente_ia_disponible_en_plan': plan_ok,
            })

        # Auto-reanuda si la pausa manual ya expiró, para que el toggle/banner
        # reflejen el estado real sin esperar al próximo mensaje entrante.
        from mecanimovilapp.apps.agente_ia.services.orquestador import _reanudar_si_pausa_expiro

        sesion = _reanudar_si_pausa_expiro(sesion)
        config_taller, _ = TallerAgenteConfig.objects.get_or_create(taller=taller)
        data = AgenteSesionSerializer(sesion).data
        data['activa'] = bool(
            config_taller.habilitado
            and sesion.habilitado_en_chat
            and not sesion.pausado_por_taller
            and sesion.estado not in (
                AgenteConversacionSesion.ESTADO_PAUSADO,
                AgenteConversacionSesion.ESTADO_CERRADO,
            )
        )
        data['agente_ia_disponible_en_plan'] = plan_ok
        return Response(data)

    @action(detail=False, methods=['post'], url_path='activar-chat')
    def activar_chat(self, request):
        """
        Habilita o deshabilita el Agente IA SOLO en esta conversación.
        No afecta otros chats del taller.
        """
        conversation_id = request.data.get('conversation_id')
        if not conversation_id:
            raise ValidationError({'conversation_id': 'Requerido.'})
        raw_activo = request.data.get('activo', True)
        if isinstance(raw_activo, str):
            activo = raw_activo.strip().lower() in ('1', 'true', 'yes', 'si', 'sí')
        else:
            activo = bool(raw_activo)
        if activo and not agente_ia_incluido_en_plan(request.user):
            raise ValidationError(
                {
                    'error': 'El Agente IA no está incluido en tu plan actual. '
                    'Sube al Plan Profesional o Premium para activarlo.',
                    'code': 'agente_ia_no_incluido',
                }
            )
        taller = self._taller(request)
        if activo:
            config_taller, _ = TallerAgenteConfig.objects.get_or_create(taller=taller)
            if not config_taller.habilitado:
                raise ValidationError(
                    {
                        'error': 'Las respuestas automáticas están apagadas a nivel taller. '
                        'Actívalas en Configuración → Agente IA antes de habilitar un chat.',
                        'code': 'taller_agente_off',
                    }
                )
        sesion = activar_agente_en_conversacion(
            conversation_id=int(conversation_id),
            taller_id=taller.id,
            activo=activo,
        )
        data = AgenteSesionSerializer(sesion).data
        data['activa'] = bool(sesion.habilitado_en_chat and not sesion.pausado_por_taller)
        data['agente_ia_disponible_en_plan'] = True
        return Response(data)

    @action(detail=False, methods=['post'], url_path='pausar')
    def pausar(self, request):
        conversation_id = request.data.get('conversation_id')
        if not conversation_id:
            raise ValidationError({'conversation_id': 'Requerido.'})
        taller = self._taller(request)
        updated = AgenteConversacionSesion.objects.filter(
            conversation_id=conversation_id,
            taller=taller,
        ).update(
            pausado_por_taller=True,
            estado=AgenteConversacionSesion.ESTADO_PAUSADO,
        )
        if not updated:
            pausar_sesion_por_mensaje_taller(int(conversation_id))
        return Response({'pausado': True})

    @action(detail=False, methods=['post'], url_path='reanudar')
    def reanudar(self, request):
        conversation_id = request.data.get('conversation_id')
        if not conversation_id:
            raise ValidationError({'conversation_id': 'Requerido.'})
        taller = self._taller(request)
        AgenteConversacionSesion.objects.filter(
            conversation_id=conversation_id,
            taller=taller,
        ).update(
            pausado_por_taller=False,
            pausado_hasta=None,
            habilitado_en_chat=True,
            estado=AgenteConversacionSesion.ESTADO_CAPTURANDO,
        )
        return Response({'reanudado': True})

    @action(detail=False, methods=['get'], url_path='aprendizaje-score')
    def aprendizaje_score(self, request):
        """Score combinado de completitud de config + actividad del agente."""
        taller = self._taller(request)
        return Response(calcular_aprendizaje_taller(taller))

    @action(detail=False, methods=['post'], url_path='reindexar')
    def reindexar(self, request):
        """
        Re-encola la indexación de catálogo, historial, documentos e
        instrucciones del taller autenticado. Úsalo tras cargar servicios o
        si las respuestas de la IA se ven genéricas / sin contexto del taller.
        """
        taller = self._taller(request)
        resumen = reindexar_conocimiento_taller(taller.id)
        return Response({'encolado': True, **resumen})

    @action(detail=False, methods=['get'], url_path='borradores-pendientes')
    def borradores_pendientes(self, request):
        """Cotizaciones en borrador del taller (fuente de verdad para badge Hoy/Mensajes).

        Antes se contaban sesiones en `esperando_revision_taller` aunque la cotización
        ya estuviera enviada → el badge quedaba en "1" para siempre.
        """
        from mecanimovilapp.apps.ordenes.models import CotizacionCanal

        taller = self._taller(request)
        qs = CotizacionCanal.objects.filter(taller=taller, estado='borrador')
        count = qs.count()
        items = [
            {
                'sesion_id': None,
                'conversation_id': c.conversation_id,
                'cotizacion_id': c.id,
                'servicio_nombre': c.servicio_nombre or '',
            }
            for c in qs.order_by('-actualizado_en', '-id')[:20]
        ]
        # Limpia sesiones huérfanas que siguen en "esperando revisión" sin borrador real.
        AgenteConversacionSesion.objects.filter(
            taller=taller,
            estado=AgenteConversacionSesion.ESTADO_ESPERANDO_REVISION,
        ).exclude(
            cotizacion_borrador__estado='borrador',
        ).update(estado=AgenteConversacionSesion.ESTADO_CAPTURANDO)
        return Response({'count': count, 'results': items})

    @action(detail=False, methods=['get'], url_path='actividad-taller')
    def actividad_taller(self, request):
        """Resumen de actividad del agente IA para el hub Hoy del taller."""
        from django.utils import timezone
        from datetime import timedelta
        from mecanimovilapp.apps.ordenes.models import CotizacionCanal

        taller = self._taller(request)
        now = timezone.now()
        cutoff_procesando = now - timedelta(minutes=3)

        estados_activos = [
            AgenteConversacionSesion.ESTADO_CAPTURANDO,
            AgenteConversacionSesion.ESTADO_LISTO_COTIZAR,
            AgenteConversacionSesion.ESTADO_AGENDANDO,
            AgenteConversacionSesion.ESTADO_COORDINACION_TERRENO,
        ]

        sesiones_qs = AgenteConversacionSesion.objects.filter(
            taller=taller,
            habilitado_en_chat=True,
            pausado_por_taller=False,
            estado__in=estados_activos,
        ).select_related('conversation').order_by('-actualizado_en')

        sesiones_activas = list(sesiones_qs[:12])
        procesando_count = sesiones_qs.filter(
            ultima_interaccion_ia__gte=cutoff_procesando,
        ).count()

        esperando_revision_count = CotizacionCanal.objects.filter(
            taller=taller,
            estado='borrador',
        ).count()

        eventos = []
        for sesion in sesiones_activas[:5]:
            conv = sesion.conversation
            contacto = getattr(conv, 'external_contact', None)
            nombre = (
                getattr(contacto, 'display_name', None)
                or getattr(contacto, 'phone_number', None)
                or f'Chat #{conv.id}'
            )
            estado_label = {
                AgenteConversacionSesion.ESTADO_CAPTURANDO: 'Conversando',
                AgenteConversacionSesion.ESTADO_LISTO_COTIZAR: 'Armando cotización',
                AgenteConversacionSesion.ESTADO_AGENDANDO: 'Agendando',
                AgenteConversacionSesion.ESTADO_COORDINACION_TERRENO: 'Coordinando visita',
            }.get(sesion.estado, 'Activo')
            eventos.append({
                'conversation_id': conv.id,
                'estado': sesion.estado,
                'estado_label': estado_label,
                'cliente_nombre': str(nombre)[:80],
                'procesando': bool(
                    sesion.ultima_interaccion_ia
                    and sesion.ultima_interaccion_ia >= cutoff_procesando
                ),
            })

        return Response({
            'sesiones_activas_count': sesiones_qs.count(),
            'procesando_count': procesando_count,
            'esperando_revision_count': esperando_revision_count,
            'eventos_recientes': eventos,
        })

    @action(detail=False, methods=['get'], url_path='capacidades')
    def capacidades(self, request):
        # Permite a la app saber si puede delegarle acciones al agente.
        self._taller(request)
        return Response({'razonamiento': True, 'confirmacion_explicita': True, 'tool_calling_nativo': True, 'multi_agente': True, 'autoaprendizaje': True, 'version': 2})

    @action(detail=False, methods=['post'], url_path='dueno')
    def dueno(self, request):
        """Hilo del dueño. El contexto y la memoria son solo de este taller."""
        taller = self._taller(request)
        texto = (request.data.get('texto') or '').strip()
        if not texto:
            raise ValidationError({'texto': 'Escribe qué necesitas.'})
        historial = request.data.get('historial') or []
        if not isinstance(historial, list):
            historial = []
        if request.data.get('modo') == 'legacy':
            from mecanimovilapp.apps.agente_ia.services.agente_dueno import responder_agente_dueno
            return Response(responder_agente_dueno(
                taller,
                texto,
                historial[:16],
                request.data.get('hilo_id'),
                request.user,
            ))
        if bool(request.data.get('async_mode')):
            from mecanimovilapp.apps.agente_ia.models import AgenteDuenoTarea
            from mecanimovilapp.apps.agente_ia.services.agente_dueno import _hilo
            from mecanimovilapp.apps.agente_ia.services.agente_dueno_progreso import generar_run_id, normalizar_run_id
            from mecanimovilapp.apps.agente_ia.tasks import ejecutar_tarea_agente_dueno_task

            hilo, _ = _hilo(taller, request.data.get('hilo_id'), texto)
            rid = normalizar_run_id(request.data.get('run_id')) or generar_run_id()
            tarea = AgenteDuenoTarea.objects.create(
                taller=taller,
                hilo=hilo,
                run_id=rid,
                estado=AgenteDuenoTarea.ESTADO_EN_CURSO,
                titulo='Tarea en segundo plano',
                pedido_original=texto[:2000],
                fase_actual='Tarea encolada, iniciando plan',
                porcentaje=8,
                en_segundo_plano=True,
            )
            ejecutar_tarea_agente_dueno_task.delay(
                tarea.id,
                taller.id,
                texto,
                hilo_id=hilo.id,
                user_id=request.user.id if getattr(request.user, 'is_authenticated', False) else None,
                confirmar=request.data.get('confirmar'),
            )
            return Response(
                {
                    'ok': True,
                    'en_segundo_plano': True,
                    'run_id': rid,
                    'tarea_id': tarea.id,
                    'hilo_id': hilo.id,
                    'tarea': tarea.serializar_resumen(),
                },
                status=status.HTTP_202_ACCEPTED,
            )

        from mecanimovilapp.apps.agente_ia.services.agente_dueno_razonador import responder_razonando
        return Response(responder_razonando(
            taller,
            texto,
            hilo_id=request.data.get('hilo_id'),
            user=request.user,
            confirmar=request.data.get('confirmar'),
            run_id=request.data.get('run_id'),
        ))

    @action(detail=False, methods=['get'], url_path='dueno/progreso')
    def dueno_progreso(self, request):
        """Estado vivo de razonamiento y fases de una ejecución del Agente del taller."""
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_progreso import obtener_progreso
        taller = self._taller(request)
        run_id = (request.query_params.get('run_id') or '').strip()[:80]
        return Response(obtener_progreso(taller.id, run_id))

    @action(detail=False, methods=['get'], url_path='dueno/tareas')
    def dueno_tareas(self, request):
        """Historial de tareas del Agente del taller (aislado por tenant, 403 a mecánicos)."""
        from mecanimovilapp.apps.agente_ia.models import AgenteDuenoTarea

        taller = self._taller(request)
        qs = AgenteDuenoTarea.objects.filter(taller=taller).order_by('-actualizado_en')
        hilo_id = (request.query_params.get('hilo_id') or '').strip()
        if hilo_id.isdigit():
            qs = qs.filter(hilo_id=int(hilo_id))
        estado_q = (request.query_params.get('estado') or '').strip()
        if estado_q:
            estados = [e.strip() for e in estado_q.split(',') if e.strip()]
            if estados:
                qs = qs.filter(estado__in=estados)
        try:
            limit = max(1, min(50, int(request.query_params.get('limit') or 25)))
        except (TypeError, ValueError):
            limit = 25
        items = [t.serializar_resumen() for t in qs[:limit]]
        activas = qs.filter(
            estado__in=[
                AgenteDuenoTarea.ESTADO_EN_CURSO,
                AgenteDuenoTarea.ESTADO_ESPERANDO_RESPUESTA,
            ]
        ).count()
        return Response({
            'tareas': items,
            'activas_count': activas,
            'total': qs.count(),
        })

    @action(detail=False, methods=['get'], url_path=r'dueno/tareas/(?P<tarea_id>\d+)')
    def dueno_tarea_detalle(self, request, tarea_id=None):
        """Detalle completo de una tarea del Agente del taller (incluye respuesta final)."""
        from mecanimovilapp.apps.agente_ia.models import AgenteDuenoTarea

        taller = self._taller(request)
        tarea = AgenteDuenoTarea.objects.filter(pk=tarea_id, taller=taller).first()
        if tarea is None:
            return Response({'detail': 'Tarea no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(tarea.serializar_detalle())

    @action(detail=False, methods=['get', 'post'], url_path='dueno/hilos')
    def dueno_hilos(self, request):
        from django.db.models import Count
        from mecanimovilapp.apps.agente_ia.models import AgenteDuenoHilo
        taller = self._taller(request)
        if request.method == 'POST':
            titulo = (request.data.get('titulo') or 'Nueva conversación').strip()[:120] or 'Nueva conversación'
            hilo = AgenteDuenoHilo.objects.create(taller=taller, titulo=titulo)
            return Response(
                {
                    'id': hilo.id,
                    'titulo': hilo.titulo,
                    'creado_en': hilo.creado_en.isoformat(),
                    'actualizado_en': hilo.actualizado_en.isoformat(),
                    'cantidad_mensajes': 0,
                    'cantidad_acciones': 0,
                    'ultimo_extracto': '',
                    'mensajes': [],
                },
                status=status.HTTP_201_CREATED,
            )
        hilos = (
            AgenteDuenoHilo.objects.filter(taller=taller)
            .annotate(
                cantidad_mensajes=Count('mensajes', distinct=True),
                cantidad_acciones=Count('acciones_ejecutadas', distinct=True),
            )
            .order_by('-actualizado_en')[:50]
        )
        resultado = []
        for hilo in hilos:
            ultimo = hilo.mensajes.order_by('-creado_en').first()
            resultado.append({
                'id': hilo.id,
                'titulo': hilo.titulo,
                'creado_en': hilo.creado_en.isoformat(),
                'actualizado_en': hilo.actualizado_en.isoformat(),
                'cantidad_mensajes': hilo.cantidad_mensajes,
                'cantidad_acciones': hilo.cantidad_acciones,
                'ultimo_extracto': (ultimo.texto[:140] if ultimo else ''),
            })
        return Response(resultado)

    @action(detail=False, methods=['get'], url_path=r'dueno/hilos/(?P<hilo_id>[^/.]+)')
    def dueno_hilo(self, request, hilo_id=None):
        from mecanimovilapp.apps.agente_ia.models import AgenteDuenoAccionLog, AgenteDuenoHilo
        taller = self._taller(request)
        hilo = AgenteDuenoHilo.objects.filter(taller=taller, id=hilo_id).first()
        if hilo is None:
            raise ValidationError({'hilo_id': 'Esa conversación no es de este taller.'})
        acciones = AgenteDuenoAccionLog.objects.filter(taller=taller, hilo=hilo).order_by('-creado_en')[:50]
        return Response({
            'id': hilo.id,
            'titulo': hilo.titulo,
            'creado_en': hilo.creado_en.isoformat(),
            'actualizado_en': hilo.actualizado_en.isoformat(),
            'mensajes': [
                {
                    'id': mensaje.id,
                    'rol': mensaje.rol,
                    'texto': mensaje.texto,
                    'creado_en': mensaje.creado_en.isoformat(),
                    'vista': mensaje.vista or {},
                }
                for mensaje in hilo.mensajes.all()
            ],
            'acciones': [
                {
                    'id': a.id,
                    'tipo_accion': a.tipo_accion,
                    'entidad': a.entidad,
                    'entidad_id': a.entidad_id,
                    'titulo': a.titulo,
                    'resumen': a.resumen,
                    'antes': a.antes,
                    'despues': a.despues,
                    'verificado_en_bd': a.verificado_en_bd,
                    'evidencia_verificacion': a.evidencia_verificacion,
                    'creado_en': a.creado_en.isoformat(),
                }
                for a in acciones
            ],
        })

    @action(detail=False, methods=['get'], url_path='dueno/acciones')
    def dueno_acciones(self, request):
        from mecanimovilapp.apps.agente_ia.models import AgenteDuenoAccionLog
        taller = self._taller(request)
        qs = AgenteDuenoAccionLog.objects.filter(taller=taller).select_related('hilo').order_by('-creado_en')
        entidad = (request.query_params.get('entidad') or '').strip().lower()
        if entidad:
            qs = qs.filter(entidad=entidad)
        hilo_id = (request.query_params.get('hilo_id') or '').strip()
        if hilo_id.isdigit():
            qs = qs.filter(hilo_id=int(hilo_id))
        return Response([
            {
                'id': a.id,
                'hilo_id': a.hilo_id,
                'hilo_titulo': a.hilo.titulo if a.hilo else '',
                'tipo_accion': a.tipo_accion,
                'entidad': a.entidad,
                'entidad_id': a.entidad_id,
                'titulo': a.titulo,
                'resumen': a.resumen,
                'antes': a.antes,
                'despues': a.despues,
                'verificado_en_bd': a.verificado_en_bd,
                'evidencia_verificacion': a.evidencia_verificacion,
                'creado_en': a.creado_en.isoformat(),
            }
            for a in qs[:100]
        ])


    @action(detail=False, methods=['get'], url_path='dueno/aprendizajes')
    def dueno_aprendizajes(self, request):
        from mecanimovilapp.apps.agente_ia.models import AgenteProcedimientoAprendido
        taller = self._taller(request)
        qs = AgenteProcedimientoAprendido.objects.filter(taller=taller).order_by('-veces_usado', '-actualizado_en')[:100]
        return Response([
            {
                'id': p.id,
                'nombre': p.nombre,
                'intencion_clave': p.intencion_clave,
                'descripcion': p.descripcion,
                'agentes_usados': list(p.agentes_usados or []),
                'herramientas_usadas': list(p.herramientas_usadas or []),
                'pasos_resumen': list(p.pasos_resumen or []),
                'veces_usado': p.veces_usado,
                'exitoso': p.exitoso,
                'creado_en': p.creado_en.isoformat(),
                'actualizado_en': p.actualizado_en.isoformat(),
            }
            for p in qs
        ])

    @action(detail=False, methods=['delete'], url_path=r'dueno/aprendizajes/(?P<aprendizaje_id>[^/.]+)')
    def dueno_aprendizaje_eliminar(self, request, aprendizaje_id=None):
        from mecanimovilapp.apps.agente_ia.models import AgenteProcedimientoAprendido
        taller = self._taller(request)
        proc = AgenteProcedimientoAprendido.objects.filter(taller=taller, id=aprendizaje_id).first()
        if proc is None:
            return Response({'detail': 'Aprendizaje no encontrado en este taller.'}, status=status.HTTP_404_NOT_FOUND)
        proc.delete()
        return Response({'ok': True, 'eliminado_id': int(aprendizaje_id)})

    @action(detail=False, methods=['get'], url_path='dueno/alertas')
    def dueno_alertas(self, request):
        from django.utils import timezone
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_proactivo import generar_alertas_proactivas

        taller = self._taller(request)
        enfoque = str(request.query_params.get('enfoque') or 'todo').strip()
        alertas = generar_alertas_proactivas(taller, incluir_descartadas=False, enfoque=enfoque)
        return Response({
            'total': len(alertas),
            'alertas': alertas,
            'generada_en': timezone.now().isoformat(),
        })

    @action(detail=False, methods=['post'], url_path='dueno/alertas/descartar')
    def dueno_alertas_descartar(self, request):
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_proactivo import descartar_alerta_proactiva

        taller = self._taller(request)
        alerta_id = str(request.data.get('alerta_id') or '').strip()
        if not alerta_id:
            return Response(
                {'detail': 'Debes indicar alerta_id para descartar la alerta.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        resultado = descartar_alerta_proactiva(taller, alerta_id)
        if not resultado.get('ok'):
            return Response(
                {'detail': resultado.get('error') or 'No se pudo descartar la alerta.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(resultado)

    @action(
        detail=False,
        methods=['post'],
        url_path=r'dueno/cotizaciones/(?P<cotizacion_id>\d+)/conciliar',
    )
    def dueno_conciliar_cotizacion(self, request, cotizacion_id=None):
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_conciliacion import conciliar_cotizacion

        taller = self._taller(request)
        accion = str(request.data.get('accion') or '').strip()
        if not accion:
            return Response(
                {'detail': 'Debes indicar la accion de conciliacion.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        resultado = conciliar_cotizacion(
            taller,
            int(cotizacion_id),
            accion=accion,
            usuario=request.user,
            monto_real_clp=request.data.get('monto_real_clp'),
            fecha_cita=str(request.data.get('fecha_cita') or ''),
            hora_cita=str(request.data.get('hora_cita') or ''),
            motivo=str(request.data.get('motivo') or ''),
            dias_posponer=request.data.get('dias_posponer', 5),
        )
        if not resultado.get('ok'):
            code = int(resultado.get('status') or 400)
            return Response(
                {'detail': resultado.get('error') or 'No se pudo conciliar la cotización.'},
                status=code,
            )
        return Response(resultado)
