"""
Tareas asíncronas de Celery para el sistema de órdenes y solicitudes
Incluye envío de push notifications para recordatorios de pago
"""
try:
    from celery import shared_task
    CELERY_AVAILABLE = True
except ImportError:
    # Celery no está disponible, crear decorador dummy
    def shared_task(*args, **kwargs):
        def decorator(func):
            return func
        return decorator
    CELERY_AVAILABLE = False

import requests
import logging
from django.conf import settings
from django.utils import timezone
from datetime import timedelta
from django.core.management import call_command
from mecanimovilapp.apps.usuarios.models import PushToken

logger = logging.getLogger(__name__)


@shared_task
def enviar_push_notificacion_pago_pendiente(solicitud_id, user_id, mensaje, titulo=None):
    """
    Enviar push notification de recordatorio de pago a un usuario
    
    Args:
        solicitud_id: ID de la solicitud
        user_id: ID del usuario (cliente)
        mensaje: Mensaje de la notificación
        titulo: Título de la notificación (opcional)
    """
    try:
        # Obtener tokens activos del usuario
        tokens = PushToken.objects.filter(
            usuario_id=user_id,
            activo=True
        ).values_list('token', flat=True)
        
        if not tokens:
            logger.warning(f"⚠️ No hay tokens push activos para usuario {user_id}")
            return {'enviados': 0, 'error': 'No hay tokens activos'}
        
        # Preparar mensajes para Expo
        mensajes = [
            {
                'to': token,
                'sound': 'default',
                'title': titulo or '💳 Recordatorio de Pago',
                'body': mensaje,
                'data': {
                    'type': 'recordatorio_pago',
                    'solicitud_id': str(solicitud_id)
                },
                'priority': 'high',
                'badge': 1
            }
            for token in tokens
        ]
        
        # Enviar a Expo Push Notification Service
        response = requests.post(
            'https://exp.host/--/api/v2/push/send',
            json=mensajes,
            headers={
                'Accept': 'application/json',
                'Accept-Encoding': 'gzip, deflate',
                'Content-Type': 'application/json',
            },
            timeout=10
        )
        
        if response.status_code == 200:
            resultado = response.json()
            # Verificar si hay errores en la respuesta
            errores = [r for r in resultado.get('data', []) if r.get('status') == 'error']
            exitosos = [r for r in resultado.get('data', []) if r.get('status') == 'ok']
            
            # Desactivar tokens que dieron error
            if errores:
                for error in errores:
                    token_error = error.get('details', {}).get('expoPushToken')
                    if token_error:
                        PushToken.objects.filter(token=token_error).update(activo=False)
                        logger.warning(f"⚠️ Token inválido desactivado: {token_error[:20]}...")
            
            # Actualizar fecha de última notificación para tokens exitosos
            if exitosos:
                tokens_exitosos = [e.get('details', {}).get('expoPushToken') for e in exitosos if e.get('details', {}).get('expoPushToken')]
                PushToken.objects.filter(token__in=tokens_exitosos).update(
                    ultima_notificacion_enviada=timezone.now()
                )
            
            logger.info(f"✅ Push notifications enviadas para solicitud {solicitud_id}: {len(exitosos)} exitosas, {len(errores)} errores")
            return {
                'enviados': len(exitosos),
                'errores': len(errores),
                'total_tokens': len(tokens)
            }
        else:
            logger.error(f"❌ Error enviando push notifications: {response.status_code} - {response.text}")
            return {
                'enviados': 0,
                'error': f'HTTP {response.status_code}: {response.text[:200]}'
            }
            
    except requests.exceptions.Timeout:
        logger.error(f"❌ Timeout enviando push notifications para solicitud {solicitud_id}")
        return {'enviados': 0, 'error': 'Timeout'}
    except Exception as e:
        logger.error(f"❌ Error en tarea push notification: {e}", exc_info=True)
        return {'enviados': 0, 'error': str(e)}


@shared_task
def verificar_pagos_pendientes():
    """
    Tarea periódica que verifica solicitudes con pagos pendientes
    y envía recordatorios push
    """
    try:
        from .models import SolicitudServicioPublica
        
        ahora = timezone.now()
        ventana_6_horas = ahora + timedelta(hours=6)
        
        # Buscar solicitudes adjudicadas sin pago que venzan en las próximas 6 horas
        # NOTA: SolicitudServicioPublica NO tiene campo 'pago_realizado'
        # El estado del pago se refleja en el campo 'estado':
        # - 'adjudicada' = sin pago
        # - 'pendiente_pago' = procesando pago
        # - 'pagada' = pago completado
        solicitudes_pendientes = SolicitudServicioPublica.objects.filter(
            estado__in=['adjudicada', 'pendiente_pago'],  # Estados sin pago completado
            fecha_limite_pago__gte=ahora,  # Usar fecha_limite_pago en lugar de fecha_preferida
            fecha_limite_pago__lte=ventana_6_horas
        ).select_related('cliente__usuario')
        
        logger.info(f"🔍 Verificando pagos pendientes: {solicitudes_pendientes.count()} solicitudes encontradas")
        
        notificaciones_enviadas = 0
        
        for solicitud in solicitudes_pendientes:
            if solicitud.cliente and solicitud.cliente.usuario:
                # Usar fecha_limite_pago si existe, sino usar fecha_preferida como fallback
                fecha_limite = solicitud.fecha_limite_pago or solicitud.fecha_preferida
                if not fecha_limite:
                    continue  # Saltar si no hay fecha límite
                
                # Calcular tiempo restante
                tiempo_restante = fecha_limite - ahora
                if tiempo_restante.total_seconds() < 0:
                    continue  # Ya expiró
                    
                horas_restantes = int(tiempo_restante.total_seconds() / 3600)
                minutos_restantes = int((tiempo_restante.total_seconds() % 3600) / 60)
                
                # Solo enviar si faltan entre 5.5 y 6 horas (evitar duplicados)
                if 5.5 <= tiempo_restante.total_seconds() / 3600 <= 6:
                    mensaje = (
                        f"Tu solicitud #{solicitud.id} requiere pago antes de "
                        f"{fecha_limite.strftime('%d/%m/%Y a las %H:%M')}. "
                        f"Quedan {horas_restantes}h {minutos_restantes}m"
                    )
                    
                    enviar_push_notificacion_pago_pendiente.delay(
                        solicitud.id,
                        solicitud.cliente.usuario.id,
                        mensaje,
                        titulo='💳 Recordatorio de Pago'
                    )
                    notificaciones_enviadas += 1
        
        logger.info(f"✅ Verificación de pagos completada: {notificaciones_enviadas} notificaciones programadas")
        return {
            'solicitudes_revisadas': solicitudes_pendientes.count(),
            'notificaciones_enviadas': notificaciones_enviadas
        }
        
    except Exception as e:
        logger.error(f"❌ Error en verificar_pagos_pendientes: {e}", exc_info=True)
        return {'error': str(e)}


@shared_task
def enviar_alertas_pago_proximo_task():
    """
    Tarea Celery que ejecuta el comando de management para enviar alertas de pago próximo
    Incluye notificaciones push y WebSocket
    """
    try:
        logger.info("🔄 Ejecutando comando enviar_alertas_pago_proximo...")
        call_command('enviar_alertas_pago_proximo' )
        logger.info("✅ Comando enviar_alertas_pago_proximo ejecutado exitosamente")
        return {'status': 'success'}
    except Exception as e:
        logger.error(f"❌ Error ejecutando enviar_alertas_pago_proximo: {e}", exc_info=True)
        return {'status': 'error', 'error': str(e)}


@shared_task
def enviar_notificacion_cambio_estado(solicitud_id, user_id, estado_anterior, estado_nuevo):
    """
    Push + notificación in-app cuando cambia el estado de una SolicitudServicioPublica.

    Usa send_expo_push_notification (cola 'default', throttle, receipt checking).
    Los mensajes incluyen contexto del proveedor, vehículo y tipo de servicio.
    """
    try:
        from mecanimovilapp.apps.usuarios.models import Notificacion, Usuario
        from mecanimovilapp.apps.usuarios.tasks import send_expo_push_notification

        ESTADOS_CON_PUSH = {
            'adjudicada', 'pendiente_pago', 'pagada',
            'en_ejecucion', 'completada', 'cancelada', 'expirada',
        }
        if estado_nuevo not in ESTADOS_CON_PUSH:
            logger.debug(f"[cambio_estado] Estado {estado_nuevo} no requiere push")
            return {'enviados': 0, 'razon': 'estado_no_notificable'}

        # Obtener contexto rico de la solicitud
        try:
            from mecanimovilapp.apps.ordenes.models import SolicitudServicioPublica
            solicitud = SolicitudServicioPublica.objects.select_related(
                'vehiculo__marca', 'vehiculo__modelo',
                'oferta_seleccionada__proveedor',
            ).get(pk=solicitud_id)

            nombre_vehiculo = ""
            if solicitud.vehiculo:
                v = solicitud.vehiculo
                marca = getattr(v.marca, 'nombre', '') if v.marca else ''
                modelo = getattr(v.modelo, 'nombre', '') if v.modelo else ''
                nombre_vehiculo = f"{marca} {modelo}".strip() or f"Vehículo {v.patente or ''}"

            nombre_proveedor = ""
            try:
                oferta = solicitud.oferta_seleccionada
                if oferta and oferta.proveedor:
                    prov_user = oferta.proveedor
                    # Intentar nombre del taller si existe
                    taller = getattr(prov_user, 'taller', None)
                    if taller and getattr(taller, 'nombre_taller', ''):
                        nombre_proveedor = taller.nombre_taller
                    else:
                        nombre_proveedor = f"{prov_user.first_name} {prov_user.last_name}".strip()
            except Exception:
                pass

        except Exception:
            nombre_vehiculo = ""
            nombre_proveedor = ""

        # Plantillas enriquecidas con contexto
        def _t(titulo, cuerpo):
            return titulo, cuerpo

        ctx_vehiculo = f" para tu {nombre_vehiculo}" if nombre_vehiculo else ""
        ctx_proveedor = f" por {nombre_proveedor}" if nombre_proveedor else ""

        MENSAJES = {
            'adjudicada': _t(
                "✅ ¡Tu solicitud fue aceptada!",
                f"El proveedor{ctx_proveedor} aceptó tu solicitud{ctx_vehiculo}. "
                "Completa el pago para confirmar el servicio.",
            ),
            'pendiente_pago': _t(
                "💳 Pago pendiente",
                f"Tienes un pago pendiente{ctx_vehiculo}. "
                "Completa el pago para agendar el servicio.",
            ),
            'pagada': _t(
                "💳 Pago confirmado",
                f"Tu pago{ctx_vehiculo} fue confirmado. "
                f"El proveedor{ctx_proveedor} recibirá la notificación y coordinará el servicio.",
            ),
            'en_ejecucion': _t(
                "🔧 Servicio en progreso",
                f"El proveedor{ctx_proveedor} comenzó el servicio{ctx_vehiculo}. "
                "Puedes seguir el progreso en la app.",
            ),
            'completada': _t(
                "🎉 ¡Servicio completado!",
                f"El servicio{ctx_vehiculo} fue completado{ctx_proveedor}. "
                "¿Cómo fue tu experiencia? Deja tu reseña en la app.",
            ),
            'cancelada': _t(
                "❌ Solicitud cancelada",
                f"Tu solicitud{ctx_vehiculo} fue cancelada. "
                "Puedes crear una nueva solicitud cuando lo necesites.",
            ),
            'expirada': _t(
                "⏰ Solicitud expirada",
                f"Tu solicitud{ctx_vehiculo} expiró sin recibir ofertas. "
                "Intenta publicarla nuevamente con más detalles.",
            ),
        }

        titulo, cuerpo = MENSAJES[estado_nuevo]

        # In-app notification
        try:
            usuario_obj = Usuario.objects.get(pk=user_id)
            Notificacion.crear_unica(
                usuario=usuario_obj,
                tipo='order_update',
                titulo=titulo,
                mensaje=cuerpo,
                data={
                    'solicitud_id': str(solicitud_id),
                    'estado_anterior': estado_anterior,
                    'estado_nuevo': estado_nuevo,
                },
                ventana_horas=12,
                dedup_key={'solicitud_id': str(solicitud_id), 'estado': estado_nuevo},
            )
        except Exception as e:
            logger.error(f"[cambio_estado] Error in-app notif: {e}")

        # Push Expo via cola 'default' (con throttle y receipt checking)
        send_expo_push_notification.delay(
            user_id, titulo, cuerpo,
            {
                'type': 'cambio_estado',
                'solicitud_id': str(solicitud_id),
                'estado_anterior': estado_anterior,
                'estado_nuevo': estado_nuevo,
            },
        )

        logger.info(
            f"✅ [cambio_estado] Push encolada para solicitud {solicitud_id} "
            f"(usuario {user_id}): {estado_anterior} → {estado_nuevo}"
        )
        return {'enviados': 1}

    except Exception as e:
        logger.error(f"❌ Error en enviar_notificacion_cambio_estado: {e}", exc_info=True)
        return {'enviados': 0, 'error': str(e)}


@shared_task
def recordar_solicitudes_por_vencer_proveedor_task():
    """Tarea periódica: alertas de solicitudes por vencer para proveedores."""
    try:
        from mecanimovilapp.apps.ordenes.services.notificaciones_proveedor import (
            recordar_solicitudes_por_vencer_proveedor,
        )

        result = recordar_solicitudes_por_vencer_proveedor()
        logger.info('✅ recordar_solicitudes_por_vencer_proveedor: %s', result)
        return result
    except Exception as e:
        logger.error('❌ recordar_solicitudes_por_vencer_proveedor: %s', e, exc_info=True)
        return {'error': str(e)}


@shared_task
def revisar_seguimiento_pipeline_comercial_task():
    """Barrido periódico: recordatorios al taller por cotizaciones/agenda estancadas."""
    try:
        from django.db.models import F

        from mecanimovilapp.apps.agente_ia.services.lead_scoring import (
            recalcular_leads_pipeline_periodico,
            umbrales_seguimiento_por_lead,
        )
        from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal
        from mecanimovilapp.apps.ordenes.services.notificaciones_pipeline import (
            HORAS_BORRADOR_LISTO_RECORDATORIO,
            notificar_agenda_pendiente_confirmacion,
            notificar_borrador_listo_sin_enviar,
            notificar_cotizacion_demorada_48h,
            notificar_cotizacion_sin_respuesta_24h,
        )

        now = timezone.now()
        umbral_borrador = now - timedelta(hours=HORAS_BORRADOR_LISTO_RECORDATORIO)
        umbral_agenda = now - timedelta(hours=24)

        stats = {
            'leads_recalculados': recalcular_leads_pipeline_periodico(),
            'borradores': 0,
            'sin_respuesta_24h': 0,
            'demoradas_48h': 0,
            'agenda_pendiente': 0,
        }

        for cot in CotizacionCanal.objects.filter(
            estado='borrador',
            actualizado_en__lte=umbral_borrador,
        ).iterator(chunk_size=100):
            meta = cot.metadata if isinstance(cot.metadata, dict) else {}
            if meta.get('listo_para_enviar'):
                notificar_borrador_listo_sin_enviar(cotizacion=cot)
                stats['borradores'] += 1

        enviadas_qs = (
            CotizacionCanal.objects.filter(estado='enviada')
            .select_related('conversation__lead_calificacion')
            .order_by(F('conversation__lead_calificacion__score').desc(nulls_last=True))
        )
        for cot in enviadas_qs.iterator(chunk_size=100):
            fecha_ref = cot.enviada_en or cot.actualizado_en or cot.creado_en
            if not fecha_ref:
                continue
            horas = max(0, (now - fecha_ref).total_seconds() / 3600)
            lead = None
            if cot.conversation_id:
                lead = getattr(cot.conversation, 'lead_calificacion', None)
            categoria = lead.categoria if lead else None
            horas_sin, horas_dem = umbrales_seguimiento_por_lead(categoria)
            if horas >= horas_dem and horas_dem < 900:
                notificar_cotizacion_demorada_48h(cotizacion=cot)
                stats['demoradas_48h'] += 1
            elif horas >= horas_sin:
                notificar_cotizacion_sin_respuesta_24h(cotizacion=cot)
                stats['sin_respuesta_24h'] += 1

        for cita in (
            CitaAgendaPersonal.objects.filter(
                estado='activa',
                horario_por_confirmar=True,
                fecha_actualizacion__lte=umbral_agenda,
            )
            .select_related('conversation_origen__lead_calificacion')
            .order_by(F('conversation_origen__lead_calificacion__score').desc(nulls_last=True))
            .iterator(chunk_size=100)
        ):
            notificar_agenda_pendiente_confirmacion(cita=cita)
            stats['agenda_pendiente'] += 1

        logger.info('✅ revisar_seguimiento_pipeline_comercial: %s', stats)
        return stats
    except Exception as e:
        logger.error('❌ revisar_seguimiento_pipeline_comercial: %s', e, exc_info=True)
        return {'error': str(e)}


def _soltar_ficha_mercado(rep: dict) -> dict:
    """Saca una ficha web que las compuertas ya rechazaron. La banda de la IA queda."""
    limpio = dict(rep)
    for campo in (
        'proveedor_nombre', 'url_producto', 'nombre_producto',
        'fuente_marketplace', 'fuente_repuesto', 'tienda_ml',
        'referencia_tienda', 'precio_referencia_clp',
    ):
        limpio.pop(campo, None)
    limpio.pop('precio_referencia_mercado', None)
    limpio['precio_unitario_clp'] = 0
    limpio['precio_estimado'] = True
    limpio['certeza'] = 'sin_precio'
    return limpio


def _candidato_de_hit(hit: dict) -> dict:
    return {
        'title': str(hit.get('nombre_producto') or ''),
        'content': '',
        'url': str(hit.get('url') or ''),
        'ficha_leida': True,
        'precio_snippet': int(hit.get('precio_clp') or 0),
    }


def _motivo_hit(hit: dict, rep: dict, cot) -> str:
    """La misma compuerta de la selección y de la caché. '' si el hit se queda."""
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        _RE_PACK,
        _monto_banda_por_unidad,
        _motivo_calidad_pastilla,
        _norm,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        _to_int_clp,
    )

    nombre_linea = str(rep.get('nombre') or '')
    try:
        piso_linea = int(rep.get('precio_min_clp') or 0)
    except (TypeError, ValueError):
        piso_linea = 0
    try:
        techo_linea = int(rep.get('precio_max_clp') or 0)
    except (TypeError, ValueError):
        techo_linea = 0
    piso_linea = _monto_banda_por_unidad(nombre_linea, piso_linea, rep.get('cantidad'))
    techo_linea = _monto_banda_por_unidad(nombre_linea, techo_linea, rep.get('cantidad'))
    plano = nombre_linea.lower().replace('í', 'i').replace('Í', 'i')
    if techo_linea <= 0 and 'bujia' in plano:
        propio = _to_int_clp(rep.get('precio_unitario_clp'))
        if 0 < propio < 22_000:
            techo_linea = propio
    candidato = _candidato_de_hit(hit)
    # El enrich ya partió el juego. El título puede seguir diciendo x4.
    if techo_linea > 0 and 'bujia' in _norm(nombre_linea):
        estante = int(candidato.get('precio_snippet') or 0)
        if 0 < estante <= techo_linea:
            candidato['title'] = _RE_PACK.sub(' ', str(candidato.get('title') or ''))
    return _motivo_calidad_pastilla(
        candidato,
        nombre=nombre_linea,
        modelo=cot.vehiculo_modelo or '',
        tipo_motor=' '.join(
            p for p in (cot.tipo_motor or '', getattr(cot, 'tipo_motor_label', '') or '') if p
        ),
        banda_min=piso_linea,
        banda_max=techo_linea,
        anio=cot.vehiculo_anio or '',
        cilindraje=cot.vehiculo_cilindraje or '',
    )


def _hit_sirve_linea(hit: dict, rep: dict, cot) -> bool:
    return _motivo_hit(hit, rep, cot) == ''


def _pad_web_no_sirve(rep: dict, cot) -> bool:
    """La ficha que el enrich acaba de escribir no pasa la compuerta de la pieza."""
    if not str(rep.get('nombre_producto') or '').strip():
        return False
    return not _hit_sirve_linea(
        {
            'nombre_producto': rep.get('nombre_producto') or '',
            'url': rep.get('url_producto') or '',
            'precio_clp': rep.get('precio_unitario_clp') or 0,
        },
        rep,
        cot,
    )


def _completar_en_segundo_plano_si_corresponde(
    cotizacion_id: int,
    base_reps: list,
    base_mo: list,
    base_mo_total: int,
    t_inicio_tarea: float | None = None,
) -> None:
    """Continúa en la cola existente el ciclo auditar -> completar -> auditar.

    Solo para borradores creados por generar-ia (metadata.completitud presente).
    Termina al completar o agotar estrategias y deja registro para no relanzarse.
    Nunca pisa ediciones, aceptaciones/descartes ni borrados del taller.
    """
    import copy

    from django.db import transaction

    from mecanimovilapp.apps.ordenes.models import CotizacionCanal
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.disparar_busqueda_web import (
        busqueda_fue_cancelada,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador import (
        _auditar_completitud_cotizacion,
        completar_cotizacion_en_segundo_plano,
        fusionar_respetando_taller,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.normalizar import (
        aplicar_totales_cotizacion,
    )

    try:
        cot = CotizacionCanal.objects.filter(pk=cotizacion_id).first()
        if cot is None or cot.estado != 'borrador':
            return
        meta = dict(cot.metadata or {})
        if 'completitud' not in meta:
            return
        if busqueda_fue_cancelada(cotizacion_id) or str(meta.get('busqueda_web_estado') or '') == 'cancelada':
            return
        previo = dict(meta.get('completitud_segundo_plano') or {})
        if previo.get('terminado'):
            return

        reps_inicio = copy.deepcopy(list(cot.repuestos or []))
        mo_inicio = copy.deepcopy(list(meta.get('servicios_lineas') or []))
        contenido = {
            'repuestos': copy.deepcopy(reps_inicio),
            'servicios_lineas': copy.deepcopy(mo_inicio),
        }
        ctx = {
            'marca': cot.vehiculo_marca or '',
            'modelo': cot.vehiculo_modelo or '',
            'anio': cot.vehiculo_anio or '',
            'cilindraje': cot.vehiculo_cilindraje or '',
            'tipo_motor': cot.tipo_motor or '',
            'tipo_motor_efectivo': ' '.join(
                x for x in (cot.tipo_motor or '', getattr(cot, 'tipo_motor_label', '') or '') if x
            ),
        }
        auditoria = _auditar_completitud_cotizacion(contenido)
        if auditoria['completo']:
            informe = {
                'completo': True, 'motivo_fin': 'completo', 'estrategias_intentadas': [],
                'vueltas': 0, 'llamadas_busqueda': 0, 'llamadas_modelo': 0, 'que_falta': [],
            }
            nuevo = contenido
        else:
            nuevo, informe = completar_cotizacion_en_segundo_plano(
                contenido,
                ctx=ctx,
                servicio_nombre=cot.servicio_nombre or '',
                taller=cot.taller,
                estrategias_previas=list(previo.get('estrategias_intentadas') or []),
                cancelada_fn=lambda: busqueda_fue_cancelada(cotizacion_id),
                t_inicio=t_inicio_tarea,
            )
        if informe.get('motivo_fin') == 'cancelada':
            return

        with transaction.atomic():
            cot = CotizacionCanal.objects.select_for_update().get(pk=cotizacion_id)
            meta = dict(cot.metadata or {})
            if str(meta.get('busqueda_web_estado') or '') == 'cancelada':
                return
            reps_final, mo_final, cambio_taller = fusionar_respetando_taller(
                reps_inicio,
                list(nuevo.get('repuestos') or []),
                list(cot.repuestos or []),
                mo_inicio,
                list(nuevo.get('servicios_lineas') or []),
                list(meta.get('servicios_lineas') or []),
            )
            # Mano de obra global editada sin líneas (lump) también se respeta.
            if not mo_inicio and int(cot.mano_obra_clp or 0) != int(base_mo_total or 0) and not mo_final:
                cambio_taller = True
            cot.repuestos = reps_final
            if mo_final:
                meta['servicios_lineas'] = mo_final
                total_mo = 0
                for lin in mo_final:
                    if not isinstance(lin, dict):
                        continue
                    if str(lin.get('origen') or '') == 'sugerencia' and str(lin.get('estado_sugerencia') or '') != 'aceptada':
                        continue
                    total_mo += int(lin.get('monto_clp') or 0)
                cot.mano_obra_clp = total_mo
            aud_final = _auditar_completitud_cotizacion({
                'repuestos': reps_final,
                'servicios_lineas': mo_final,
            })
            try:
                from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
                    depurar_dudas_post_enriquecimiento,
                )
                depurado = depurar_dudas_post_enriquecimiento(
                    {'repuestos': reps_final, 'servicios_lineas': mo_final, 'dudas': meta.get('dudas') or []},
                    pedido=' '.join(x for x in (cot.servicio_nombre or '', cot.descripcion_problema or '') if x),
                )
                previas_conf = {
                    str(d.get('id')): d for d in (meta.get('dudas') or [])
                    if isinstance(d, dict) and d.get('confirmada')
                }
                dudas = []
                for d in depurado.get('dudas') or []:
                    if isinstance(d, dict) and str(d.get('id')) in previas_conf:
                        d = {**d, 'confirmada': True}
                    dudas.append(d)
                # Conserva dudas bloqueantes previas que no genera la depuración.
                ids = {str(d.get('id')) for d in dudas if isinstance(d, dict)}
                for d in meta.get('dudas') or []:
                    if isinstance(d, dict) and d.get('bloqueante') is not False and str(d.get('id')) not in ids:
                        dudas.append(d)
                meta['dudas'] = dudas
                cot.repuestos = depurado.get('repuestos') or reps_final
            except Exception:
                logger.exception('depurar dudas segundo plano cot=%s', cotizacion_id)
            meta['completitud'] = {
                'completo': bool(aud_final['completo']),
                'que_falta': aud_final['que_falta'],
                'estrategias_intentadas': informe.get('estrategias_intentadas') or [],
            }
            meta['completitud_segundo_plano'] = {
                **informe,
                'terminado': True,
                'cambio_del_taller_respetado': bool(cambio_taller),
            }
            if str(meta.get('busqueda_web_estado') or '') == 'pendiente':
                meta['busqueda_web_estado'] = 'ok'
            cot.metadata = meta
            aplicar_totales_cotizacion(cot)
            cot.save()
    except Exception:
        logger.exception('completar en segundo plano cot=%s falló', cotizacion_id)


@shared_task(bind=True, max_retries=1, default_retry_delay=30)
def buscar_precios_web_cotizacion_task(self, cotizacion_id: int):
    """Enriquece cotización con precios/marcas/tiendas vía Gemini URL Context.

    Corre sobre borrador, aceptada o enviada (ítems extra pueden reabrir o
    pasar de aceptada→enviada mientras el worker está en cola). Upsert en
    PrecioRepuestoWeb, re-enriquece líneas y actualiza busqueda_web_estado.
    """
    from datetime import timedelta

    from django.conf import settings
    from django.utils import timezone

    from mecanimovilapp.apps.ordenes.models import CotizacionCanal, PrecioRepuestoWeb
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        buscar_repuestos_web,
        busqueda_web_habilitada,
        clave_cache_repuesto,
        cuota_diaria_disponible,
        litros_envase,
        nombres_sin_cache_vigente,
        urls_rechazadas_de,
        _monto_banda_por_unidad,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.disparar_busqueda_web import (
        construir_progreso_busqueda,
        lineas_progreso_desde_repuestos,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        enriquecer_repuestos_cotizacion,
        linea_necesita_busqueda_web,
        _clave_fuzzy,
        _marca_canonica,
        _nombre_con_marca,
        _to_int_clp,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.normalizar import (
        aplicar_totales_cotizacion,
    )

    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
        BusquedaWebCancelada,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.disparar_busqueda_web import (
        busqueda_fue_cancelada,
    )

    def _abortar_si_cancelada() -> None:
        if busqueda_fue_cancelada(cotizacion_id):
            raise BusquedaWebCancelada()

    def _set_estado(cot: CotizacionCanal, estado: str) -> None:
        _abortar_si_cancelada()
        meta = dict(cot.metadata or {})
        if str(meta.get('busqueda_web_estado') or '') == 'cancelada':
            raise BusquedaWebCancelada()
        meta['busqueda_web_estado'] = estado
        meta['busqueda_web_en'] = timezone.now().isoformat()
        meta.pop('busqueda_web_ids', None)
        cot.metadata = meta
        cot.save(update_fields=['metadata', 'actualizado_en'])

    def _set_progreso(cot: CotizacionCanal, **kwargs) -> None:
        _abortar_si_cancelada()
        meta = dict(cot.metadata or {})
        if str(meta.get('busqueda_web_estado') or '') == 'cancelada':
            raise BusquedaWebCancelada()
        meta['busqueda_web_progreso'] = construir_progreso_busqueda(**kwargs)
        _abortar_si_cancelada()
        cot.metadata = meta
        cot.save(update_fields=['metadata', 'actualizado_en'])

    try:
        if not busqueda_web_habilitada():
            logger.info(
                'buscar_precios_web_cotizacion_task(%s): Tavily no corre, búsqueda web deshabilitada',
                cotizacion_id,
            )
            return {'ok': False, 'reason': 'disabled'}

        cot = CotizacionCanal.objects.filter(pk=cotizacion_id).first()
        if cot is None:
            return {'ok': False, 'reason': 'not_found'}
        if busqueda_fue_cancelada(cotizacion_id) or str(
            (cot.metadata or {}).get('busqueda_web_estado') or '',
        ) == 'cancelada':
            return {'ok': False, 'reason': 'cancelada'}
        if cot.estado not in ('borrador', 'aceptada', 'enviada'):
            return {'ok': False, 'reason': 'estado', 'estado': cot.estado}
        task_id = str(getattr(getattr(self, 'request', None), 'id', '') or '')
        if task_id and str((cot.metadata or {}).get('busqueda_web_task_id') or '') != task_id:
            meta_task = dict(cot.metadata or {})
            meta_task['busqueda_web_task_id'] = task_id
            cot.metadata = meta_task
            cot.save(update_fields=['metadata', 'actualizado_en'])

        reps = list(cot.repuestos or [])
        import copy as _copy
        _base_reps_bg = _copy.deepcopy(reps)
        _base_mo_bg = _copy.deepcopy(list((cot.metadata or {}).get('servicios_lineas') or []))
        _base_mo_total_bg = int(cot.mano_obra_clp or 0)
        import time as _time
        _t_inicio_tarea = _time.monotonic()
        if not isinstance(reps, list) or not reps:
            _set_estado(cot, 'sin_resultados')
            _completar_en_segundo_plano_si_corresponde(
                cotizacion_id, _base_reps_bg, _base_mo_bg, _base_mo_total_bg,
                t_inicio_tarea=_t_inicio_tarea,
            )
            return {'ok': True, 'reason': 'sin_repuestos'}

        max_lineas = max(1, int(getattr(settings, 'BUSQUEDA_WEB_REPUESTOS_MAX_LINEAS', 12) or 12))

        candidatos = [rep for rep in reps if linea_necesita_busqueda_web(rep)]
        solo_ids = [
            str(x).strip()
            for x in (dict(cot.metadata or {}).get('busqueda_web_ids') or [])
            if str(x).strip()
        ]
        if solo_ids:
            wanted = set(solo_ids)
            filtrados = [
                rep for rep in candidatos
                if str(rep.get('id') or '') in wanted
            ]
            if filtrados:
                candidatos = filtrados
        # Prioriza líneas sin precio (ítems que el taller acaba de agregar).
        candidatos.sort(key=lambda r: _to_int_clp(r.get('precio_unitario_clp')) > 0)
        candidatos = candidatos[:max_lineas]

        if not candidatos:
            logger.info(
                'buscar_precios_web_cotizacion_task(%s): sin líneas para Tavily',
                cotizacion_id,
            )
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.resolver_precio import (
                aplicar_techo_ia_en_repuestos,
            )

            reps_techo = aplicar_techo_ia_en_repuestos(reps)
            if reps_techo != reps:
                cot.repuestos = reps_techo
                aplicar_totales_cotizacion(cot)
                cot.save(update_fields=[
                    'repuestos',
                    'costo_repuestos_clp',
                    'mano_obra_clp',
                    'descuento_clp',
                    'total_clp',
                    'actualizado_en',
                ])
            tiene_precio = any(
                _to_int_clp(r.get('precio_unitario_clp')) > 0
                for r in (cot.repuestos or [])
                if isinstance(r, dict)
            )
            _set_estado(cot, 'ok' if tiene_precio else 'sin_resultados')
            _completar_en_segundo_plano_si_corresponde(
                cotizacion_id, _base_reps_bg, _base_mo_bg, _base_mo_total_bg,
                t_inicio_tarea=_t_inicio_tarea,
            )
            return {'ok': True, 'reason': 'nada_que_buscar'}

        _set_progreso(
            cot,
            paso='casas',
            detalle='Revisa catálogo del taller, historial y casas de Chile',
            fuentes=['Catálogo del taller', 'Historial del taller', 'Tiendas .cl'],
            lineas=lineas_progreso_desde_repuestos(candidatos),
        )

        nombres = [str(r.get('nombre') or '').strip() for r in candidatos if str(r.get('nombre') or '').strip()]
        # Requerimiento del vehículo con fuente citada, antes de buscar el producto.
        try:
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.requerimiento_vehiculo import (
                resolver_requerimientos,
            )

            _meta_req = dict(cot.metadata or {})
            _conteo_req = resolver_requerimientos(
                list(cot.repuestos or []),
                vehiculo={
                    'marca': cot.vehiculo_marca or '',
                    'modelo': cot.vehiculo_modelo or '',
                    'anio': cot.vehiculo_anio or '',
                    'motor': ' '.join(x for x in (cot.tipo_motor or '', cot.vehiculo_cilindraje or '') if x),
                    'cilindraje': cot.vehiculo_cilindraje or '',
                },
                metadata=_meta_req,
                pedido=' '.join(x for x in (cot.servicio_nombre or '', cot.descripcion_problema or '') if x),
                t_inicio=_t_inicio_tarea,
            )
            cot.metadata = _meta_req
            logger.info(
                'buscar_precios_web_cotizacion_task(%s): requerimiento vehiculo busquedas=%s lecturas=%s %s',
                cotizacion_id, _conteo_req.get('busquedas'), _conteo_req.get('lecturas'), _conteo_req.get('omitido') or '',
            )
        except Exception:
            logger.exception('requerimiento del vehiculo cot=%s', cotizacion_id)
        especificaciones = {}
        bandas_min: dict[str, int] = {}
        bandas_max: dict[str, int] = {}
        cantidades: dict[str, object] = {}
        for linea in candidatos:
            if not isinstance(linea, dict):
                continue
            nombre_linea = str(linea.get('nombre') or '').strip()
            if not nombre_linea:
                continue
            cantidades[nombre_linea] = linea.get('cantidad')
            try:
                piso_linea = int(linea.get('precio_min_clp') or 0)
            except (TypeError, ValueError):
                piso_linea = 0
            try:
                techo_linea = int(linea.get('precio_max_clp') or 0)
            except (TypeError, ValueError):
                techo_linea = 0
            if piso_linea > 0:
                bandas_min[nombre_linea] = _monto_banda_por_unidad(
                    nombre_linea, piso_linea, linea.get('cantidad'),
                )
            if techo_linea > 0:
                bandas_max[nombre_linea] = _monto_banda_por_unidad(
                    nombre_linea, techo_linea, linea.get('cantidad'),
                )
            extra = str(linea.get('especificacion') or '').strip()
            comentario = str(linea.get('comentario') or '').strip()
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
                nota_de_busqueda,
            )

            # Una nota corta o el párrafo viejo de la búsqueda no es una especificación.
            if comentario and not nota_de_busqueda(comentario):
                extra = f'{extra} {comentario}'.strip()
            if extra:
                especificaciones[nombre_linea] = extra[:200]
            req_txt = str(linea.get('especificacion_requerida') or '').strip()
            if req_txt:
                especificaciones[nombre_linea] = (req_txt + ' ' + especificaciones.get(nombre_linea, '')).strip()[:200]
        faltantes, cache_hits = nombres_sin_cache_vigente(
            nombres,
            marca_vehiculo=cot.vehiculo_marca or '',
            modelo_vehiculo=cot.vehiculo_modelo or '',
            anio=cot.vehiculo_anio or '',
            tipo_motor=cot.tipo_motor or '',
            cilindraje=cot.vehiculo_cilindraje or '',
            bandas_min=bandas_min,
            bandas_max=bandas_max,
        )
        resultados: dict = dict(cache_hits or {})

        # Solo gasta Gemini (y cuota diaria) en líneas sin hit vigente.
        avisos_busqueda: dict = {}
        if faltantes:
            if not cuota_diaria_disponible():
                if resultados:
                    # Hay cache parcial: aplica lo que hay y no marca error duro.
                    logger.info(
                        'buscar_precios_web_cotizacion_task(%s): RPD agotado; usa cache parcial',
                        cotizacion_id,
                    )
                else:
                    _set_estado(cot, 'error')
                    return {'ok': False, 'reason': 'rpd'}
            else:
                def _on_progreso(evento: dict) -> None:
                    _abortar_si_cancelada()
                    try:
                        cot_vivo = CotizacionCanal.objects.filter(pk=cotizacion_id).first()
                        if cot_vivo is None or cot_vivo.estado not in (
                            'borrador', 'aceptada', 'enviada',
                        ):
                            return
                        _set_progreso(
                            cot_vivo,
                            paso=str(evento.get('paso') or 'web'),
                            detalle=str(evento.get('detalle') or 'Consultando tiendas de Chile'),
                            fuentes=list(evento.get('fuentes') or ['Tiendas .cl']),
                            lineas=lineas_progreso_desde_repuestos(
                                candidatos,
                                resultados=resultados,
                                buscando=str(evento.get('nombre_actual') or ''),
                            ),
                        )
                    except BusquedaWebCancelada:
                        raise
                    except Exception:
                        return

                _abortar_si_cancelada()
                logger.info(
                    'buscar_precios_web_cotizacion_task(%s): Tavily lineas=%s solo_ids=%s',
                    cotizacion_id,
                    faltantes,
                    solo_ids,
                )
                nuevos = buscar_repuestos_web(
                    faltantes,
                    vehiculo={
                        'marca': cot.vehiculo_marca or '',
                        'modelo': cot.vehiculo_modelo or '',
                        'anio': cot.vehiculo_anio or '',
                        'cilindraje': cot.vehiculo_cilindraje or '',
                        'tipo_motor': cot.tipo_motor or '',
                        'tipo_motor_label': cot.tipo_motor_label or '',
                    },
                    servicio_nombre=cot.servicio_nombre or '',
                    on_progreso=_on_progreso,
                    deberia_cancelar=lambda: busqueda_fue_cancelada(cotizacion_id),
                    avisos=avisos_busqueda,
                    especificaciones=especificaciones,
                    bandas_min=bandas_min,
                    bandas_max=bandas_max,
                    cantidades=cantidades,
                )
                if nuevos:
                    resultados.update(nuevos)
        else:
            logger.info(
                'buscar_precios_web_cotizacion_task(%s): cache hit completo (%s líneas), sin Gemini',
                cotizacion_id,
                len(nombres),
            )
        rechazadas = urls_rechazadas_de(avisos_busqueda)
        if avisos_busqueda.get('_urls_rechazadas'):
            resultados = {
                clave: hit for clave, hit in (resultados or {}).items()
                if str((hit or {}).get('url') or '') not in urls_rechazadas_de(
                    avisos_busqueda,
                    str((hit or {}).get('nombre_buscado') or ''),
                )
            }

        _abortar_si_cancelada()
        ttl_dias = max(1, int(getattr(settings, 'BUSQUEDA_WEB_REPUESTOS_TTL_DIAS', 14) or 14))
        expira = timezone.now() + timedelta(days=ttl_dias)
        upserts = 0
        for clave_fuzzy, hit in (resultados or {}).items():
            if not isinstance(hit, dict):
                continue
            dominio = str(hit.get('dominio') or '').strip()[:200]
            if not dominio:
                continue
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.calidad_repuesto import (
                detectar_calidad,
            )
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
                nombre_tienda_visible,
            )

            calidad = str(hit.get('calidad') or '').strip().lower()
            if calidad not in ('original', 'oem', 'alternativo'):
                calidad = detectar_calidad(
                    f"{hit.get('nombre_producto') or ''} {hit.get('tienda') or ''} "
                    f"{hit.get('pais_origen') or ''}",
                ) or ''
            clave = clave_cache_repuesto(
                hit.get('nombre_buscado') or hit.get('nombre_producto') or clave_fuzzy,
                marca_vehiculo=cot.vehiculo_marca or '',
                modelo_vehiculo=cot.vehiculo_modelo or '',
                anio=cot.vehiculo_anio or '',
                tipo_motor=cot.tipo_motor or '',
                cilindraje=cot.vehiculo_cilindraje or '',
                calidad=calidad,
            )
            row, _ = PrecioRepuestoWeb.objects.update_or_create(
                clave=clave,
                dominio=dominio,
                defaults={
                    'nombre_producto': str(hit.get('nombre_producto') or '')[:200],
                    'marca_repuesto': str(hit.get('marca_repuesto') or '')[:100],
                    'precio_clp': int(hit.get('precio_clp') or 0),
                    'tienda': (
                        nombre_tienda_visible(str(hit.get('tienda') or ''))
                        or str(hit.get('tienda') or '')
                    )[:200],
                    'url': str(hit.get('url') or '')[:500],
                    'compatibilidad': str(hit.get('compatibilidad') or '')[:20],
                    'confianza': float(hit.get('confianza') or 0.8),
                    'tipo_motor': (cot.tipo_motor or '')[:20],
                    'cilindraje': (cot.vehiculo_cilindraje or '')[:20],
                    'calidad': calidad[:16],
                    'expira_en': expira,
                },
            )
            upserts += 1
            if not row.imagen_url and str(row.imagen_estado or '') in ('', 'pendiente'):
                try:
                    hidratar_imagen_precio_web.delay(row.id)
                except Exception:
                    pass

        cand_ids = {
            str(r.get('id') or '')
            for r in candidatos
            if isinstance(r, dict) and r.get('id')
        }
        reps_enriquecidos = [dict(r) if isinstance(r, dict) else r for r in reps]
        if candidatos:
            enriquecidos_cands = enriquecer_repuestos_cotizacion(
                candidatos,
                marca_vehiculo=cot.vehiculo_marca or '',
                modelo_vehiculo=cot.vehiculo_modelo or '',
                anio_vehiculo=cot.vehiculo_anio or '',
                cilindraje=cot.vehiculo_cilindraje or '',
                tipo_motor=cot.tipo_motor or '',
                taller=cot.taller,
                usar_ml=False,
                usar_web=True,
                urls_rechazadas=rechazadas,
            )
            by_cand = {
                str(r.get('id')): r
                for r in enriquecidos_cands
                if isinstance(r, dict) and r.get('id')
            }
            for i, rep in enumerate(reps_enriquecidos):
                if not isinstance(rep, dict):
                    continue
                rid = str(rep.get('id') or '')
                if rid and rid in by_cand:
                    reps_enriquecidos[i] = by_cand[rid]

        # Cada hit pertenece a la línea que se buscó (id), no a la posición
        # del JSON ni a un nombre que el modelo reescribió.
        id_por_fuzzy = {}
        for rep in candidatos:
            if not isinstance(rep, dict):
                continue
            fid = str(rep.get('id') or '').strip()
            fuzzy = _clave_fuzzy(str(rep.get('nombre') or ''))
            if fid and fuzzy and fuzzy not in id_por_fuzzy:
                id_por_fuzzy[fuzzy] = fid
        for clave, hit in (resultados or {}).items():
            if not isinstance(hit, dict) or str(hit.get('linea_id') or '').strip():
                continue
            buscado = _clave_fuzzy(str(hit.get('nombre_buscado') or '')) or str(clave)
            hit['linea_id'] = id_por_fuzzy.get(buscado) or id_por_fuzzy.get(str(clave)) or ''

        # Si el enrich por cache no matcheó, aplicar el hit de ESA línea.
        if resultados:
            urls_usadas: set[str] = set()
            for i, rep in enumerate(reps_enriquecidos):
                if not isinstance(rep, dict):
                    continue
                rid = str(rep.get('id') or '')
                if cand_ids and rid not in cand_ids:
                    continue
                fuente_linea = str(rep.get('fuente_marketplace') or '')
                url_linea = str(rep.get('url_producto') or '')
                if fuente_linea in ('web', 'ml', 'mercadolibre') and (
                    (url_linea and url_linea in rechazadas)
                    or (
                        str(rep.get('nombre_producto') or '').strip()
                        and _pad_web_no_sirve(rep, cot)
                    )
                ):
                    rep = _soltar_ficha_mercado(rep)
                    reps_enriquecidos[i] = rep
                if str(rep.get('fuente_marketplace') or '') in ('catalogo', 'historial', 'web'):
                    # El enrich ya escribió la ficha. Igual queda en el log
                    # qué candidato se quedó esta línea.
                    if rid:
                        ya = next(
                            (
                                v for v in resultados.values()
                                if isinstance(v, dict) and str(v.get('linea_id') or '') == rid
                            ),
                            None,
                        )
                        if isinstance(ya, dict) and str(ya.get('nombre_producto') or '') == str(
                            rep.get('nombre_producto') or '',
                        ):
                            litros_ya = litros_envase(str(ya.get('nombre_producto') or ''))
                            logger.info(
                                'buscar_precios_web_cotizacion_task(%s): elegido id=%s linea=%s '
                                'producto=%s url=%s precio_estante=%s litros=%s precio_unitario=%s',
                                cotizacion_id,
                                rid,
                                str(rep.get('nombre') or '')[:80],
                                str(ya.get('nombre_producto') or '')[:80],
                                str(ya.get('url') or '')[:180],
                                ya.get('precio_clp') or 0,
                                f'{litros_ya:g}' if litros_ya else 0,
                                rep.get('precio_unitario_clp') or 0,
                            )
                    # El enrich ya escribió la ficha: igual se guardan las
                    # alternativas de la búsqueda para combinar envases.
                    if isinstance(ya, dict) and isinstance(ya.get('alternativas_busqueda'), list) and ya['alternativas_busqueda']:
                        rep = dict(rep)
                        rep['alternativas_busqueda'] = [
                            alt for alt in ya['alternativas_busqueda'] if isinstance(alt, dict)
                        ][:8]
                        reps_enriquecidos[i] = rep
                    continue
                from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
                    _precio_plausible_para_linea,
                )
                from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
                    _producto_es_la_pieza,
                )

                nombre_linea = str(rep.get('nombre') or '')
                q = _clave_fuzzy(nombre_linea)
                hit = None
                if rid:
                    hit = next(
                        (
                            v for v in resultados.values()
                            if isinstance(v, dict) and str(v.get('linea_id') or '') == rid
                        ),
                        None,
                    )
                if hit is None:
                    exacto = resultados.get(q)
                    if isinstance(exacto, dict) and (
                        not rid or not exacto.get('linea_id') or str(exacto.get('linea_id')) == rid
                    ):
                        hit = exacto
                if hit and not _producto_es_la_pieza(
                    nombre_linea,
                    str(hit.get('nombre_producto') or ''),
                    fuente='web',
                ):
                    logger.info(
                        'buscar_precios_web_cotizacion_task(%s): rechazado id=%s linea=%s producto=%s',
                        cotizacion_id,
                        rid,
                        nombre_linea[:80],
                        str(hit.get('nombre_producto') or '')[:80],
                    )
                    hit = None
                if not hit:
                    continue
                motivo_hit = _motivo_hit(hit, rep, cot)
                if str(hit.get('url') or '') in rechazadas or motivo_hit:
                    logger.info(
                        'buscar_precios_web_cotizacion_task(%s): hit rechazado id=%s linea=%s '
                        'producto=%s motivo=%s',
                        cotizacion_id,
                        rid,
                        nombre_linea[:80],
                        str(hit.get('nombre_producto') or '')[:80],
                        motivo_hit or 'url_rechazada',
                    )
                    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
                        _aviso_sin_ficha,
                    )
                    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
                        anotar_busqueda_sin_ficha,
                        nota_de_busqueda,
                    )

                    if not (
                        nota_de_busqueda(rep.get('motivo_seleccion'))
                        or nota_de_busqueda(rep.get('comentario'))
                    ):
                        nota = _aviso_sin_ficha(
                            nombre_linea,
                            [_candidato_de_hit(hit)],
                            cot.vehiculo_modelo or '',
                            False,
                            anio=cot.vehiculo_anio or '',
                            tipo_motor=' '.join(
                                p for p in (
                                    cot.tipo_motor or '',
                                    getattr(cot, 'tipo_motor_label', '') or '',
                                ) if p
                            ),
                            cilindraje=cot.vehiculo_cilindraje or '',
                        )
                        reps_enriquecidos[i] = anotar_busqueda_sin_ficha(
                            dict(rep),
                            nota,
                            marca=cot.vehiculo_marca or '',
                            modelo=cot.vehiculo_modelo or '',
                            anio=cot.vehiculo_anio or '',
                            tipo_motor=' '.join(
                                p for p in (
                                    cot.tipo_motor or '',
                                    getattr(cot, 'tipo_motor_label', '') or '',
                                ) if p
                            ),
                            cilindraje=cot.vehiculo_cilindraje or '',
                        )
                    guardada = reps_enriquecidos[i]
                    if isinstance(guardada, dict) and (
                        guardada.get('referencia_tienda') or guardada.get('precio_referencia_clp')
                    ):
                        guardada = dict(guardada)
                        guardada.pop('referencia_tienda', None)
                        guardada.pop('precio_referencia_clp', None)
                        reps_enriquecidos[i] = guardada
                    continue
                if str(hit.get('url') or '') in urls_usadas:
                    continue
                next_rep = dict(rep)
                marca_hit = _marca_canonica(
                    str(hit.get('marca_repuesto') or ''),
                    str(hit.get('nombre_producto') or ''),
                )
                if marca_hit:
                    next_rep['marca_repuesto'] = marca_hit[:100]
                    next_rep['nombre'] = _nombre_con_marca(
                        str(next_rep.get('nombre') or ''),
                        marca_hit,
                        str(hit.get('nombre_producto') or ''),
                    )
                if hit.get('tienda'):
                    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
                        nombre_tienda_visible,
                    )

                    next_rep['proveedor_nombre'] = (
                        nombre_tienda_visible(str(hit['tienda'])) or str(hit['tienda'])
                    )[:200]
                if hit.get('url'):
                    next_rep['url_producto'] = str(hit['url'])[:500]
                motivo_tienda = str(hit.get('motivo_tienda') or '').strip()
                if motivo_tienda:
                    next_rep['motivo_tienda'] = motivo_tienda[:300]
                    next_rep['motivo_seleccion'] = motivo_tienda[:300]
                if hit.get('nombre_producto'):
                    next_rep['nombre_producto'] = str(hit['nombre_producto'])[:200]
                if isinstance(hit.get('alternativas_busqueda'), list) and hit['alternativas_busqueda']:
                    next_rep['alternativas_busqueda'] = [
                        alt for alt in hit['alternativas_busqueda'] if isinstance(alt, dict)
                    ][:8]
                if isinstance(hit.get('candidatos_envase'), list) and hit['candidatos_envase']:
                    next_rep['candidatos_envase'] = [
                        cand for cand in hit['candidatos_envase'] if isinstance(cand, dict)
                    ]
                cal_hit = str(hit.get('calidad') or '').strip().lower()
                if cal_hit in ('original', 'oem', 'alternativo'):
                    next_rep['calidad'] = cal_hit
                    next_rep['calidad_pendiente'] = False
                if hit.get('pais_origen'):
                    next_rep['pais_origen'] = str(hit['pais_origen'])[:40]
                precio = int(hit.get('precio_clp') or 0)
                from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
                    _monto_banda_por_unidad,
                    monto_por_unidad_citable,
                    precio_unitario_desde_envase,
                )

                try:
                    piso_cita = int(rep.get('precio_min_clp') or 0)
                    techo_cita = int(rep.get('precio_max_clp') or 0)
                except (TypeError, ValueError):
                    piso_cita, techo_cita = 0, 0
                piso_cita = _monto_banda_por_unidad(nombre_linea, piso_cita, rep.get('cantidad'))
                techo_cita = _monto_banda_por_unidad(nombre_linea, techo_cita, rep.get('cantidad'))
                citado = monto_por_unidad_citable(
                    _candidato_de_hit(hit),
                    nombre=nombre_linea,
                    modelo=cot.vehiculo_modelo or '',
                    tipo_motor=' '.join(
                        p for p in (
                            cot.tipo_motor or '',
                            getattr(cot, 'tipo_motor_label', '') or '',
                        ) if p
                    ),
                    banda_min=piso_cita,
                    banda_max=techo_cita,
                    anio=cot.vehiculo_anio or '',
                    cilindraje=cot.vehiculo_cilindraje or '',
                    cantidad=next_rep.get('cantidad'),
                    unitario_linea=int(rep.get('precio_unitario_clp') or 0),
                )
                if precio > 0 and citado <= 0:
                    guardada = dict(reps_enriquecidos[i])
                    guardada.pop('referencia_tienda', None)
                    guardada.pop('precio_referencia_clp', None)
                    reps_enriquecidos[i] = guardada
                    continue
                precio = citado or precio
                unit_envase, nota_envase = precio_unitario_desde_envase(
                    nombre_linea,
                    precio,
                    str(hit.get('nombre_producto') or ''),
                )
                if nota_envase and unit_envase > 0:
                    precio = unit_envase
                url_hit = str(hit.get('url') or '').strip()
                if url_hit:
                    urls_usadas.add(url_hit)
                if precio > 0 and (
                    bool(next_rep.get('precio_estimado', True))
                    or int(next_rep.get('precio_unitario_clp') or 0) <= 0
                ):
                    next_rep['precio_unitario_clp'] = precio
                    next_rep['precio_referencia_mercado'] = True
                    next_rep['precio_estimado'] = True
                estante = int(hit.get('precio_clp') or 0)
                normal = int(hit.get('precio_normal_clp') or 0)
                if normal > estante > 0 and normal < estante * 3:
                    next_rep['precio_normal_clp'] = normal
                    logger.info(
                        'buscar_precios_web_cotizacion_task(%s): oferta id=%s normal=%s cobrado=%s',
                        cotizacion_id,
                        rid,
                        normal,
                        estante,
                    )
                next_rep['fuente_marketplace'] = 'web'
                reps_enriquecidos[i] = next_rep
                litros_hit = litros_envase(str(hit.get('nombre_producto') or ''))
                logger.info(
                    'buscar_precios_web_cotizacion_task(%s): elegido id=%s linea=%s producto=%s '
                    'url=%s precio_estante=%s litros=%s precio_unitario=%s',
                    cotizacion_id,
                    rid,
                    nombre_linea[:80],
                    str(hit.get('nombre_producto') or '')[:80],
                    str(hit.get('url') or '')[:180],
                    hit.get('precio_clp') or 0,
                    f'{litros_hit:g}' if litros_hit else 0,
                    precio,
                )

        if avisos_busqueda:
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
                _clave_fuzzy as _clave_aviso,
                _linea_tiene_ficha_tienda,
                anotar_busqueda_sin_ficha,
            )

            por_clave = {
                _clave_aviso(nombre): nota
                for nombre, nota in avisos_busqueda.items()
                if isinstance(nota, dict) and not str(nombre).startswith('_')
            }
            for i, rep in enumerate(reps_enriquecidos):
                if not isinstance(rep, dict):
                    continue
                if _linea_tiene_ficha_tienda(rep):
                    continue
                nota = por_clave.get(_clave_aviso(str(rep.get('nombre') or '')))
                if not nota:
                    continue
                reps_enriquecidos[i] = anotar_busqueda_sin_ficha(
                    rep,
                    nota,
                    marca=cot.vehiculo_marca or '',
                    modelo=cot.vehiculo_modelo or '',
                    anio=cot.vehiculo_anio or '',
                    tipo_motor=' '.join(
                        p for p in (
                            cot.tipo_motor or '',
                            getattr(cot, 'tipo_motor_label', '') or '',
                        ) if p
                    ),
                    cilindraje=cot.vehiculo_cilindraje or '',
                )
        logger.info(
            'buscar_precios_web_cotizacion_task(%s): tavily hits=%s avisos=%s',
            cotizacion_id,
            sorted(str(k) for k in (resultados or {})),
            {
                str(k)[:80]: str(v.get('motivo') or '')
                for k, v in (avisos_busqueda or {}).items()
                if isinstance(v, dict) and not str(k).startswith('_')
            },
        )

        _abortar_si_cancelada()
        progreso_lineas = [
            r for r in reps_enriquecidos
            if isinstance(r, dict) and (not cand_ids or str(r.get('id') or '') in cand_ids)
        ] or list(candidatos)
        meta = dict(cot.metadata or {})
        meta['busqueda_web_estado'] = 'ok' if (resultados or upserts) else 'sin_resultados'
        meta['busqueda_web_en'] = timezone.now().isoformat()
        meta.pop('busqueda_web_ids', None)
        meta['valores_estimativos'] = any(
            bool(r.get('precio_estimado', True)) for r in reps_enriquecidos
        ) if reps_enriquecidos else True
        meta['busqueda_web_progreso'] = construir_progreso_busqueda(
            paso='listo',
            detalle=(
                'Precios listos. Revisa las líneas sin referencia antes de enviar.'
                if any(
                    _to_int_clp(r.get('precio_unitario_clp')) <= 0
                    for r in progreso_lineas
                )
                else 'Cada pieza quedó con casa y monto de referencia.'
            ),
            fuentes=['Catálogo del taller', 'Historial del taller', 'Tiendas .cl'],
            lineas=lineas_progreso_desde_repuestos(
                progreso_lineas,
                resultados=resultados,
                terminado=True,
            ),
        )

        cot.refresh_from_db(fields=['repuestos'])
        actuales = list(cot.repuestos or [])
        by_id = {
            str(r.get('id')): r
            for r in reps_enriquecidos
            if isinstance(r, dict) and r.get('id')
        }
        merged_save = []
        for i, rep in enumerate(actuales):
            if not isinstance(rep, dict):
                merged_save.append(rep)
                continue
            rid = str(rep.get('id') or '')
            src = by_id.get(rid) if rid else None
            # Sin id no se toma la línea de al lado: un filtro agregado en el
            # medio desplazaba pastillas y les escribía el aceite.
            if src is None and not rid and i < len(reps_enriquecidos):
                otro = reps_enriquecidos[i]
                if isinstance(otro, dict) and not otro.get('id'):
                    src = otro
            # Si el taller cambió esta línea mientras corría la búsqueda, gana el taller.
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador import (
                _firma_linea,
                linea_protegida_por_taller,
            )
            _base_linea = next(
                (b for b in _base_reps_bg if isinstance(b, dict) and rid and str(b.get('id') or '') == rid),
                None,
            )
            if isinstance(src, dict) and (
                linea_protegida_por_taller(rep)
                or (_base_linea is not None and _firma_linea(rep) != _firma_linea(_base_linea))
            ):
                merged_save.append(rep)
                continue
            merged_save.append(src if isinstance(src, dict) else rep)
        cot.repuestos = merged_save
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.resolver_precio import (
            aplicar_techo_ia_en_repuestos,
        )

        cot.repuestos = aplicar_techo_ia_en_repuestos(list(cot.repuestos or []))
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
            aplicar_cantidad_envase,
        )

        cot.repuestos = [
            aplicar_cantidad_envase(
                r,
                marca=cot.vehiculo_marca or '',
                modelo=cot.vehiculo_modelo or '',
                anio=cot.vehiculo_anio,
                motor=cot.vehiculo_cilindraje or '',
            ) if isinstance(r, dict) else r
            for r in (cot.repuestos or [])
        ]

        # Aplicar selección de casa y consolidación DESPUÉS del enriquecimiento web
        try:
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador import (
                _ajustar_rangos_consistentes,
                _aplicar_seleccion_casa_repuestos,
            )
            cot.repuestos = _aplicar_seleccion_casa_repuestos(
                list(cot.repuestos or []),
                taller=cot.taller,
                marca_vehiculo=cot.vehiculo_marca or '',
                modelo_vehiculo=cot.vehiculo_modelo or '',
                anio_vehiculo=cot.vehiculo_anio or '',
                tipo_motor=' '.join(
                    p for p in (
                        cot.tipo_motor or '',
                        getattr(cot, 'tipo_motor_label', '') or '',
                    ) if p
                ),
                cilindraje=cot.vehiculo_cilindraje or '',
            )
            cot.repuestos = _ajustar_rangos_consistentes(list(cot.repuestos or []))
        except Exception as exc:
            logger.warning(
                'buscar_precios_web_cotizacion_task(%s): error en selección casa: %s',
                cotizacion_id,
                exc,
                exc_info=True,
            )
        
        # Segunda pasada: líneas cuyo producto resultó vendido por volumen y aún
        # no tienen requerimiento. Usa la caché; no agrega otra búsqueda si ya hubo una.
        try:
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.requerimiento_vehiculo import (
                resolver_requerimientos,
            )

            _meta_req = dict(cot.metadata or {})
            resolver_requerimientos(
                list(cot.repuestos or []),
                vehiculo={
                    'marca': cot.vehiculo_marca or '',
                    'modelo': cot.vehiculo_modelo or '',
                    'anio': cot.vehiculo_anio or '',
                    'motor': ' '.join(x for x in (cot.tipo_motor or '', cot.vehiculo_cilindraje or '') if x),
                    'cilindraje': cot.vehiculo_cilindraje or '',
                },
                metadata=_meta_req,
                pedido=' '.join(x for x in (cot.servicio_nombre or '', cot.descripcion_problema or '') if x),
                t_inicio=_t_inicio_tarea,
            )
            cot.metadata = _meta_req
        except Exception:
            logger.exception('requerimiento del vehiculo (2) cot=%s', cotizacion_id)

        # Precio de tienda verificado contra la ficha enlazada, envases según los
        # litros con respaldo y margen del taller una sola vez.
        try:
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.precio_tienda_verificado import (
                normalizar_linea_tienda,
            )

            _margen_taller = getattr(cot.taller, 'margen_ganancia_pct', None) if cot.taller_id else None
            _pedido_txt = ' '.join(
                x for x in (cot.servicio_nombre or '', cot.descripcion_problema or '') if x
            )
            cot.repuestos = [
                normalizar_linea_tienda(
                    r, pedido=_pedido_txt, margen_pct=float(_margen_taller) if _margen_taller else None,
                    vehiculo={
                        'marca': cot.vehiculo_marca or '',
                        'modelo': cot.vehiculo_modelo or '',
                        'anio': cot.vehiculo_anio or '',
                        'motor': ' '.join(x for x in (cot.tipo_motor or '', cot.vehiculo_cilindraje or '') if x),
                        'cilindraje': cot.vehiculo_cilindraje or '',
                    },
                    metadata_requerimientos=dict(cot.metadata or {}),
                ) if isinstance(r, dict) else r
                for r in (cot.repuestos or [])
            ]
        except Exception:
            logger.exception('verificar precio de tienda cot=%s', cotizacion_id)

        aplicar_totales_cotizacion(cot)
        _abortar_si_cancelada()
        # La mano de obra vive en metadata.servicios_lineas: si el taller la editó
        # mientras corría la búsqueda, no restaurar la copia leída al inicio.
        _meta_ahora = dict(
            CotizacionCanal.objects.filter(pk=cotizacion_id).values_list('metadata', flat=True).first() or {}
        )
        if 'servicios_lineas' in _meta_ahora:
            meta['servicios_lineas'] = _meta_ahora['servicios_lineas']
        for _k in ('completitud', 'completitud_segundo_plano', 'dudas'):
            if _k in _meta_ahora and _k not in meta:
                meta[_k] = _meta_ahora[_k]
        for _k in ('requerimientos_vehiculo', 'requerimientos_busquedas', 'requerimientos_paginas'):
            _actual_req = cot.metadata or {}
            if isinstance(_actual_req, dict) and _k in _actual_req:
                meta[_k] = _actual_req[_k]
        if _meta_ahora.get('servicios_lineas'):
            _mo = 0
            for _l in _meta_ahora['servicios_lineas']:
                if isinstance(_l, dict) and not (
                    str(_l.get('origen') or '') == 'sugerencia' and str(_l.get('estado_sugerencia') or '') != 'aceptada'
                ):
                    _mo += int(_l.get('monto_clp') or 0)
            if _mo > 0:
                cot.mano_obra_clp = _mo
                aplicar_totales_cotizacion(cot)
        cot.metadata = meta
        cot.save(update_fields=[
            'repuestos',
            'costo_repuestos_clp',
            'mano_obra_clp',
            'descuento_clp',
            'total_clp',
            'metadata',
            'actualizado_en',
        ])
        try:
            from mecanimovilapp.apps.ordenes.services.consulta_casas import (
                consultar_lineas_sin_precio_si_automatico,
            )
            consultar_lineas_sin_precio_si_automatico(cot)
        except Exception:
            logger.exception('consulta automática de casas cot=%s', cotizacion_id)
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
            contexto_nota_cotizacion,
            sanear_notas_linea,
        )

        cot.refresh_from_db(fields=['repuestos', 'metadata'])
        nota_kw = contexto_nota_cotizacion(cot)
        saneados = [
            sanear_notas_linea(r, **nota_kw) if isinstance(r, dict) else r
            for r in (cot.repuestos or [])
        ]
        meta_final = dict(cot.metadata or {})
        progreso = dict(meta_final.get('busqueda_web_progreso') or {})
        if progreso:
            progreso['lineas'] = lineas_progreso_desde_repuestos(
                saneados,
                resultados=resultados,
                terminado=True,
            )
            meta_final['busqueda_web_progreso'] = progreso
        cot.repuestos = saneados
        cot.metadata = meta_final
        cot.save(update_fields=['repuestos', 'metadata', 'actualizado_en'])
        _completar_en_segundo_plano_si_corresponde(
            cotizacion_id, _base_reps_bg, _base_mo_bg, _base_mo_total_bg,
            t_inicio_tarea=_t_inicio_tarea,
        )
        return {
            'ok': True,
            'estado': meta['busqueda_web_estado'],
            'upserts': upserts,
            'hits': len(resultados or {}),
        }
    except BusquedaWebCancelada:
        logger.info('buscar_precios_web_cotizacion_task(%s): el taller canceló la búsqueda', cotizacion_id)
        return {'ok': False, 'reason': 'cancelada'}
    except Exception as exc:
        logger.warning(
            'buscar_precios_web_cotizacion_task(%s) falló: %s',
            cotizacion_id,
            exc,
            exc_info=True,
        )
        try:
            cot = CotizacionCanal.objects.filter(pk=cotizacion_id).first()
            if (
                cot
                and cot.estado == 'borrador'
                and not busqueda_fue_cancelada(cotizacion_id)
                and str((cot.metadata or {}).get('busqueda_web_estado') or '') != 'cancelada'
            ):
                _set_estado(cot, 'error')
        except Exception:
            pass
        return {'ok': False, 'error': str(exc)}


@shared_task
def calibrar_factores_mercado_task():
    """Ajusta FactorMercadoCategoria con compras reales vs precio marketplace."""
    from collections import defaultdict
    from decimal import Decimal

    from mecanimovilapp.apps.ordenes.models import FactorMercadoCategoria, PrecioProveedorTaller

    min_muestras = max(1, int(getattr(settings, 'FACTOR_MERCADO_MIN_MUESTRAS', 8) or 8))
    tope = Decimal(str(getattr(settings, 'FACTOR_MERCADO_MAX', 2.50) or 2.50))
    qs = PrecioProveedorTaller.objects.filter(
        origen='compra',
        precio_clp__gt=0,
        precio_referencia_web_clp__gt=0,
    ).only('categoria', 'precio_clp', 'precio_referencia_web_clp')
    buckets: dict[str, list[float]] = defaultdict(list)
    for row in qs:
        cat = (row.categoria or 'otros').strip() or 'otros'
        ratio = float(row.precio_clp) / float(row.precio_referencia_web_clp)
        if ratio < 0.5 or ratio > 4.0:
            continue
        buckets[cat].append(ratio)
    actualizados = 0
    for cat, ratios in buckets.items():
        if len(ratios) < min_muestras:
            continue
        ratios_sorted = sorted(ratios)
        mid = ratios_sorted[len(ratios_sorted) // 2]
        factor = Decimal(str(round(mid, 2)))
        factor = min(max(factor, Decimal('1.00')), tope)
        FactorMercadoCategoria.objects.update_or_create(
            categoria=cat,
            defaults={'factor': factor, 'muestras': len(ratios)},
        )
        actualizados += 1
    return {'ok': True, 'categorias': actualizados}


@shared_task(name='ordenes.hidratar_imagen_precio_web', max_retries=1)
def hidratar_imagen_precio_web(precio_web_id: int):
    """OpenGraph perezoso: no bloquea el turno del agente."""
    from mecanimovilapp.apps.ordenes.models import PrecioRepuestoWeb
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.imagen_repuesto import (
        ESTADO_ERROR,
        hidratar_precio_web,
    )

    row = PrecioRepuestoWeb.objects.filter(pk=precio_web_id).first()
    if row is None:
        return {'ok': False, 'reason': 'missing'}
    if str(row.imagen_estado or '') == ESTADO_ERROR:
        return {'ok': False, 'reason': 'no_retry_error'}
    estado = hidratar_precio_web(row)
    return {'ok': True, 'estado': estado, 'id': precio_web_id}


@shared_task(name='ordenes.hidratar_imagenes_vitrina', soft_time_limit=20, time_limit=25)
def hidratar_imagenes_vitrina(vitrina_id: int):
    """Best-effort: máx 9 fichas, 20 s. La vitrina se muestra aunque falten fotos."""
    from django.utils import timezone

    from mecanimovilapp.apps.ordenes.models import VitrinaRepuestos
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.imagen_repuesto import (
        hidratar_opciones_en_memoria,
    )

    vit = VitrinaRepuestos.objects.filter(pk=vitrina_id).first()
    if vit is None:
        return {'ok': False, 'reason': 'missing'}
    lineas = list(vit.lineas or [])
    hidratadas = 0
    for lin in lineas:
        if not isinstance(lin, dict):
            continue
        ops = list(lin.get('opciones') or [])
        hidratadas += hidratar_opciones_en_memoria(ops, max_n=3)
        lin['opciones'] = ops
    vit.lineas = lineas
    vit.save(update_fields=['lineas', 'actualizado_en'] if hasattr(vit, 'actualizado_en') else ['lineas'])
    return {'ok': True, 'hidratadas': hidratadas, 'vitrina_id': vitrina_id}


@shared_task(name='ordenes.expirar_vitrinas_vencidas')
def expirar_vitrinas_vencidas():
    from django.utils import timezone

    from mecanimovilapp.apps.ordenes.models import VitrinaRepuestos

    n = VitrinaRepuestos.objects.filter(
        estado__in=['enviada', 'abierta'],
        expira_en__lt=timezone.now(),
    ).update(estado='expirada')
    return {'ok': True, 'expiradas': n}


@shared_task(name='ordenes.registrar_eventos_seleccion')
def registrar_eventos_seleccion_task(cotizacion_id: int):
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal
    from mecanimovilapp.apps.ordenes.services.seleccion_repuesto_aprendizaje import (
        registrar_eventos_seleccion,
    )

    cot = CotizacionCanal.objects.filter(pk=cotizacion_id).first()
    if cot is None:
        return {'ok': False}
    return registrar_eventos_seleccion(cot)
