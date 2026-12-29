"""Tareas Celery del agente IA."""
from __future__ import annotations

import logging

from celery import shared_task
from django.utils import timezone

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    name='agente_ia.procesar_mensaje_entrante',
    queue='default',
    max_retries=2,
    default_retry_delay=12,
)
def procesar_mensaje_entrante_task(self, message_id: int) -> dict:
    from mecanimovilapp.apps.agente_ia.services.orquestador import procesar_mensaje_entrante_ia

    try:
        result = procesar_mensaje_entrante_ia(message_id)
    except Exception:
        logger.exception('Error procesando mensaje agente IA %s', message_id)
        return {'ok': False, 'error': 'internal'}

    err = str((result or {}).get('error') or '')
    reintenta = (result or {}).get('ok') is False and any(
        token in err.lower()
        for token in (
            '429', '503', 'saturad', 'quota', 'conexión', 'conexion', 'timed out', 'timeout',
        )
    )
    if reintenta and self.request.retries < (self.max_retries or 0):
        logger.warning(
            'Reintenta agente IA msg=%s error=%s retry=%s',
            message_id,
            err,
            self.request.retries,
        )
        raise self.retry(countdown=8)
    return result


@shared_task(name='agente_ia.procesar_documento_conocimiento', queue='default')
def procesar_documento_conocimiento_task(documento_id: int) -> None:
    from mecanimovilapp.apps.agente_ia.services.rag import procesar_documento_conocimiento

    procesar_documento_conocimiento(documento_id)


@shared_task(name='agente_ia.sincronizar_chunk_servicio', queue='default')
def sincronizar_chunk_servicio_task(oferta_servicio_id: int) -> None:
    from mecanimovilapp.apps.agente_ia.services.rag import sincronizar_chunk_oferta_servicio

    sincronizar_chunk_oferta_servicio(oferta_servicio_id)


@shared_task(name='agente_ia.sincronizar_chunk_historico', queue='default')
def sincronizar_chunk_historico_task(solicitud_id: int) -> None:
    from mecanimovilapp.apps.agente_ia.services.rag import sincronizar_chunk_historico_solicitud

    sincronizar_chunk_historico_solicitud(solicitud_id)


@shared_task(name='agente_ia.aprender_conversacion_exitosa', queue='default')
def aprender_conversacion_exitosa_task(cotizacion_id: int) -> dict:
    from mecanimovilapp.apps.agente_ia.services.rag import sincronizar_chunk_conversacion_exitosa

    try:
        sincronizar_chunk_conversacion_exitosa(cotizacion_id)
        return {'ok': True, 'cotizacion_id': cotizacion_id}
    except Exception:
        logger.exception('Error aprendiendo conversación exitosa cotización %s', cotizacion_id)
        return {'ok': False, 'error': 'internal', 'cotizacion_id': cotizacion_id}


@shared_task(name='agente_ia.sincronizar_instrucciones', queue='default')
def sincronizar_instrucciones_task(taller_id: int) -> None:
    from mecanimovilapp.apps.agente_ia.services.rag import sincronizar_instrucciones_taller

    sincronizar_instrucciones_taller(taller_id)


@shared_task(name='agente_ia.backfill_embeddings_faltantes', queue='default')
def backfill_embeddings_faltantes_task(taller_id: int | None = None, limite: int = 200) -> dict:
    from mecanimovilapp.apps.agente_ia.services.rag import backfill_embeddings_faltantes

    try:
        n = backfill_embeddings_faltantes(taller_id=taller_id, limite=limite)
        return {'ok': True, 'actualizados': n, 'taller_id': taller_id}
    except Exception:
        logger.exception('Error backfill embeddings taller=%s', taller_id)
        return {'ok': False, 'error': 'internal'}


@shared_task(name='agente_ia.iniciar_agendamiento', queue='default')
def iniciar_agendamiento_task(cotizacion_id: int) -> dict:
    from mecanimovilapp.apps.agente_ia.models import AgenteConversacionSesion
    from mecanimovilapp.apps.agente_ia.services.agendamiento_conversacional import iniciar_agendamiento
    from mecanimovilapp.apps.agente_ia.services.taller_resolver import resolver_taller_desde_conversation
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal

    try:
        cotizacion = (
            CotizacionCanal.objects.select_related('conversation', 'taller', 'creado_por')
            .filter(pk=cotizacion_id)
            .first()
        )
        if cotizacion is None or not cotizacion.conversation_id:
            return {'ok': False, 'reason': 'sin_conversacion'}

        cita = cotizacion.citas_generadas.order_by('-id').first()
        if cita is None:
            return {'ok': False, 'reason': 'sin_cita'}

        conversation = cotizacion.conversation
        taller, proveedor_user_id = resolver_taller_desde_conversation(conversation)
        if not taller or not proveedor_user_id:
            return {'ok': False, 'reason': 'sin_taller'}

        sesion = AgenteConversacionSesion.objects.filter(conversation=conversation).first()
        if sesion is None:
            return {'ok': False, 'reason': 'sin_sesion'}
        if not sesion.habilitado_en_chat or sesion.pausado_por_taller:
            return {'ok': False, 'reason': 'agente_off'}
        return iniciar_agendamiento(
            cita=cita,
            conversation=conversation,
            taller=taller,
            proveedor_user_id=proveedor_user_id,
            sesion=sesion,
        )
    except Exception:
        logger.exception('Error iniciando agendamiento IA cotización %s', cotizacion_id)
        return {'ok': False, 'error': 'internal'}


@shared_task(name='agente_ia.reaccionar_rechazo', queue='default')
def reaccionar_rechazo_task(cotizacion_id: int) -> dict:
    from mecanimovilapp.apps.agente_ia.models import AgenteConversacionSesion
    from mecanimovilapp.apps.agente_ia.services.agendamiento_conversacional import (
        reaccionar_rechazo_cotizacion,
    )
    from mecanimovilapp.apps.agente_ia.services.taller_resolver import resolver_taller_desde_conversation
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal

    try:
        cotizacion = (
            CotizacionCanal.objects.select_related('conversation', 'taller')
            .filter(pk=cotizacion_id)
            .first()
        )
        if cotizacion is None or not cotizacion.conversation_id:
            return {'ok': False, 'reason': 'sin_conversacion'}

        conversation = cotizacion.conversation
        taller, proveedor_user_id = resolver_taller_desde_conversation(conversation)
        if not taller or not proveedor_user_id:
            return {'ok': False, 'reason': 'sin_taller'}

        sesion = AgenteConversacionSesion.objects.filter(conversation=conversation).first()
        return reaccionar_rechazo_cotizacion(
            cotizacion=cotizacion,
            conversation=conversation,
            taller=taller,
            proveedor_user_id=proveedor_user_id,
            sesion=sesion,
        )
    except Exception:
        logger.exception('Error reaccionando rechazo IA cotización %s', cotizacion_id)
        return {'ok': False, 'error': 'internal'}


@shared_task(name='agente_ia.aprendizaje_diario_taller', queue='default')
def aprendizaje_diario_taller_task(taller_id: int) -> dict:
    from datetime import timedelta

    from mecanimovilapp.apps.agente_ia.services.aprendizaje_diario import (
        ejecutar_aprendizaje_diario_taller,
    )

    try:
        ayer = timezone.localdate() - timedelta(days=1)
        return ejecutar_aprendizaje_diario_taller(taller_id, fecha=ayer)
    except Exception:
        logger.exception('Error aprendizaje diario taller=%s', taller_id)
        return {'ok': False, 'error': 'internal', 'taller_id': taller_id}


@shared_task(name='agente_ia.aprendizaje_diario_talleres', queue='default')
def aprendizaje_diario_talleres_task() -> dict:
    from mecanimovilapp.apps.agente_ia.models import TallerAgenteConfig

    taller_ids = list(
        TallerAgenteConfig.objects.filter(habilitado=True).values_list('taller_id', flat=True)
    )
    encolados = 0
    for tid in taller_ids:
        aprendizaje_diario_taller_task.delay(tid)
        encolados += 1
    return {'ok': True, 'talleres': encolados}


@shared_task(name='agente_ia.retomar_tras_vitrina', queue='default')
def retomar_tras_vitrina_task(vitrina_id: int) -> dict:
    from mecanimovilapp.apps.agente_ia.models import AgenteConversacionSesion
    from mecanimovilapp.apps.agente_ia.services.orquestador import enviar_respuestas_agente
    from mecanimovilapp.apps.agente_ia.services.resumen_alcance import (
        construir_resumen_alcance,
        marcar_resumen_enviado,
    )
    from mecanimovilapp.apps.agente_ia.services.taller_resolver import (
        resolver_taller_desde_conversation,
    )
    from mecanimovilapp.apps.ordenes.models import VitrinaRepuestos
    from mecanimovilapp.apps.ordenes.services.vitrina_repuestos import (
        aplicar_seleccion_a_cotizacion,
    )

    vit = VitrinaRepuestos.objects.select_related('cotizacion', 'conversation').filter(pk=vitrina_id).first()
    if vit is None or not vit.conversation_id:
        return {'ok': False, 'reason': 'missing'}
    if vit.cotizacion_id:
        aplicar_seleccion_a_cotizacion(vit, vit.cotizacion)
    conversation = vit.conversation
    taller, proveedor_user_id = resolver_taller_desde_conversation(conversation)
    if not taller or not proveedor_user_id:
        return {'ok': False, 'reason': 'sin_taller'}
    sesion = AgenteConversacionSesion.objects.filter(conversation=conversation).first()
    datos = dict(getattr(sesion, 'datos_capturados', None) or {})
    if not datos.get('resumen_alcance_enviado'):
        textos = construir_resumen_alcance(datos)
        enviar_respuestas_agente(
            conversation=conversation,
            proveedor_user_id=proveedor_user_id,
            textos=textos,
        )
        if sesion is not None:
            marcar_resumen_enviado(sesion)
    return {'ok': True, 'vitrina_id': vitrina_id}


@shared_task(name='agente_ia.revisar_seguimiento_proactivo', queue='default')
def revisar_seguimiento_proactivo_task() -> dict:
    from mecanimovilapp.apps.agente_ia.services.seguimiento_proactivo import (
        revisar_seguimiento_proactivo,
    )

    try:
        return revisar_seguimiento_proactivo()
    except Exception:
        logger.exception('Error en revisión de seguimiento proactivo del agente IA')
        return {'ok': False, 'error': 'internal'}


@shared_task(name='agente_ia.recordatorio_consulta_repuesto', queue='default')
def recordatorio_consulta_repuesto_task(consulta_id: int) -> dict:
    from mecanimovilapp.apps.ordenes.services.consulta_casas import recordar_consulta

    try:
        return recordar_consulta(consulta_id)
    except Exception:
        logger.exception('Recordatorio consulta repuesto %s', consulta_id)
        return {'ok': False}


@shared_task(name='agente_ia.cierre_consulta_repuesto', queue='default')
def cierre_consulta_repuesto_task(consulta_id: int) -> dict:
    from mecanimovilapp.apps.ordenes.services.consulta_casas import cerrar_por_silencio

    try:
        return cerrar_por_silencio(consulta_id)
    except Exception:
        logger.exception('Cierre consulta repuesto %s', consulta_id)
        return {'ok': False}


@shared_task(name='agente_ia.expirar_cotizaciones_estancadas', queue='default')
def expirar_cotizaciones_estancadas_task() -> dict:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_conciliacion import expirar_cotizaciones_estancadas

    try:
        return expirar_cotizaciones_estancadas()
    except Exception:
        logger.exception('Error expirando cotizaciones estancadas')
        return {'ok': False, 'error': 'internal'}


@shared_task(
    bind=True,
    name='agente_ia.ejecutar_tarea_agente_dueno',
    queue='default',
    max_retries=1,
    default_retry_delay=5,
)
def ejecutar_tarea_agente_dueno_task(
    self,
    tarea_id: int,
    taller_id: int,
    texto: str,
    *,
    hilo_id: int | None = None,
    user_id: int | None = None,
    confirmar: str | None = None,
) -> dict:
    from django.contrib.auth import get_user_model
    from mecanimovilapp.apps.agente_ia.models import AgenteDuenoTarea
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_razonador import responder_razonando
    from mecanimovilapp.apps.usuarios.models import Taller

    taller = Taller.objects.filter(pk=taller_id).first()
    tarea = AgenteDuenoTarea.objects.filter(pk=tarea_id, taller_id=taller_id).first()
    if taller is None or tarea is None:
        return {'ok': False, 'error': 'Tarea o taller no encontrado'}

    User = get_user_model()
    user = User.objects.filter(pk=user_id).first() if user_id else None
    try:
        return responder_razonando(
            taller,
            texto,
            hilo_id=hilo_id or tarea.hilo_id,
            user=user,
            confirmar=confirmar,
            run_id=tarea.run_id,
            tarea_existente=tarea,
            en_segundo_plano=True,
        )
    except Exception as exc:
        logger.exception('Error ejecutando tarea en segundo plano agente_dueno=%s', tarea_id)
        tarea.estado = AgenteDuenoTarea.ESTADO_FALLIDA
        tarea.motivo_cierre = f'Error inesperado en segundo plano: {exc}'[:500]
        tarea.finalizado_en = timezone.now()
        tarea.save(update_fields=['estado', 'motivo_cierre', 'finalizado_en', 'actualizado_en'])
        return {'ok': False, 'error': str(exc), 'tarea_id': tarea_id}
