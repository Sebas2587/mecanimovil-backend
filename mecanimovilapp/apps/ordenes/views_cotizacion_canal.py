"""API cotizaciones canal con IA."""
from __future__ import annotations

import logging
from django.db.models import F

logger = logging.getLogger(__name__)
from django.http import HttpResponse
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle


class CotizacionCanalPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = 'page_size'
    max_page_size = 200

from mecanimovilapp.apps.chat.models import Conversation
from mecanimovilapp.apps.ordenes.models import CotizacionCanal, CotizacionCanalPlantilla
from mecanimovilapp.apps.ordenes.permissions import IsProveedor
from mecanimovilapp.apps.ordenes.serializers_cotizacion_canal import (
    CotizacionCanalPlantillaSerializer,
    CotizacionCanalSerializer,
    CotizarItemsIaSerializer,
    CrearCotizacionAdicionalSerializer,
    GenerarCotizacionIaSerializer,
    GuardarPlantillaCotizacionSerializer,
)
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.generador import generar_cotizacion_ia
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.permisos import usuario_puede_cotizar_canal
from mecanimovilapp.apps.ordenes.services.cotizacion_canal import (
    aplicar_edicion_cotizacion,
    crear_mensaje_actualizacion_cotizacion,
    entregar_mensaje_cotizacion_meta,
    enviar_cotizacion_canal,
    snapshot_desde_cotizacion,
)
from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
    enviar_cotizacion_libre,
    resolver_politicas_cotizacion,
    snapshot_dias_validez,
)
from mecanimovilapp.apps.ordenes.services.plantilla_vehiculo import filtrar_plantillas_por_vehiculo
from mecanimovilapp.apps.usuarios.services.taller_contexto import resolver_contexto_taller
from mecanimovilapp.apps.vehiculos.cilindraje_texto import cilindraje_efectivo


class TranscripcionCotizacionThrottle(UserRateThrottle):
    """Límite de dictados por usuario del taller (evita abuso del modelo multimodal)."""
    scope = 'transcripcion_cotizacion'


class CotizacionCanalViewSet(viewsets.ModelViewSet):
    serializer_class = CotizacionCanalSerializer
    permission_classes = [permissions.IsAuthenticated, IsProveedor]
    pagination_class = CotizacionCanalPagination
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def _taller_contexto(self):
        taller, miembro, rol = resolver_contexto_taller(self.request.user)
        if taller is None or rol == 'mecanico':
            raise PermissionDenied('Solo mandante o supervisor pueden gestionar cotizaciones.')
        if rol == 'supervisor' and not (miembro and miembro.tiene_permiso('cotizaciones')):
            raise PermissionDenied('No tienes permiso para gestionar cotizaciones.')
        return taller, rol

    def _get_conversation(self, conversation_id: int) -> Conversation:
        conversation = Conversation.objects.filter(pk=conversation_id).first()
        if conversation is None:
            raise ValidationError({'conversation_id': 'Conversación no encontrada.'})
        if not usuario_puede_cotizar_canal(self.request.user, conversation=conversation):
            raise PermissionDenied('No tienes acceso a esta conversación.')
        return conversation

    def get_queryset(self):
        try:
            taller, _rol = self._taller_contexto()
        except PermissionDenied:
            # Igual que antes: en detalle y acciones sobre un objeto el queryset vacío da 404.
            # En la lista se mantiene el 403 explícito.
            if getattr(self, 'action', None) == 'list':
                raise
            return CotizacionCanal.objects.none()
        qs = CotizacionCanal.objects.filter(taller=taller).select_related(
            'taller',
            'conversation',
            'conversation__external_contact',
            'conversation__external_contact__connection',
            'cotizacion_original',
            'cita_origen',
            'cita_origen__detalle',
        )
        if getattr(self, 'action', None) == 'list':
            from mecanimovilapp.apps.ordenes.services.vista_taller import excluir_ocultos
            qs = excluir_ocultos(qs, taller.id, 'cotizacion')
            q = (
                self.request.query_params.get('q')
                or self.request.query_params.get('search')
                or ''
            ).strip()
            if q:
                from mecanimovilapp.apps.ordenes.services.pipeline_comercial import (
                    _filtrar_cotizaciones_queryset,
                )
                qs = _filtrar_cotizaciones_queryset(qs, q)
        return qs

    def destroy(self, request, *args, **kwargs):
        """Quita la cotización de las listas del taller en un solo paso."""
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
            EliminacionBloqueada,
            eliminar_cotizacion_taller,
        )

        cotizacion = self.get_object()
        try:
            resultado = eliminar_cotizacion_taller(cotizacion)
        except EliminacionBloqueada as exc:
            return Response(
                {'detail': str(exc), 'codigo': exc.codigo},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(resultado)

    def retrieve(self, request, *args, **kwargs):
        """Detalle; reintenta búsqueda web si el borrador quedó pendiente/sin marca."""
        instance = self.get_object()
        if str(request.query_params.get('sin_retry') or '') != '1':
            instance = self._reintentar_busqueda_web_si_corresponde(instance)
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def _reintentar_busqueda_web_si_corresponde(self, cotizacion: CotizacionCanal) -> CotizacionCanal:
        """Reintenta búsqueda web en borradores trabados (worker muerto / validación).

        - `pendiente` o `error`: reintenta con debounce 45s, salvo que siga en gracia.
        - `sin_resultados`: un solo reintento (útil tras deploy de validación más permisiva).
        """
        if cotizacion.estado != 'borrador':
            return cotizacion
        meta = dict(cotizacion.metadata or {})
        estado = str(meta.get('busqueda_web_estado') or '')
        retries = int(meta.get('busqueda_web_retry_count') or 0)
        if estado == 'pendiente':
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.disparar_busqueda_web import (
                busqueda_web_en_curso,
            )

            if busqueda_web_en_curso(meta):
                return cotizacion
        if estado in ('pendiente', 'error'):
            pass
        elif estado in ('sin_resultados', '') and retries < 1:
            # '' = borrador viejo sin disparo; un reintento tras deploy.
            pass
        else:
            return cotizacion

        from django.core.cache import cache

        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.disparar_busqueda_web import (
            disparar_y_refrescar_cotizacion,
            marcar_busqueda_web_pendiente,
        )

        lock_key = f'busqueda_web_retry:{cotizacion.id}'
        if not cache.add(lock_key, '1', timeout=45):
            return cotizacion

        meta['busqueda_web_retry_count'] = retries + 1
        cotizacion.metadata = marcar_busqueda_web_pendiente(meta, repuestos=cotizacion.repuestos)
        if cotizacion.metadata.get('busqueda_web_estado') == 'pendiente':
            cotizacion.save(update_fields=['metadata', 'actualizado_en'])
            cotizacion = disparar_y_refrescar_cotizacion(cotizacion)
        return cotizacion

    @action(detail=False, methods=['post'], url_path='generar-ia')
    def generar_ia(self, request):
        taller, _rol = self._taller_contexto()
        ser = GenerarCotizacionIaSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        conversation_id = data.get('conversation_id')
        conversation = None
        es_libre = conversation_id is None
        if conversation_id is not None:
            conversation = self._get_conversation(conversation_id)

        cliente_nombre = (data.get('cliente_nombre') or '').strip()
        cliente_telefono = (data.get('cliente_telefono') or '').strip()

        plantilla_id = data.get('plantilla_id')
        if plantilla_id:
            plantilla = CotizacionCanalPlantilla.objects.filter(pk=plantilla_id, taller=taller).first()
            if plantilla is None:
                raise ValidationError({'plantilla_id': 'Plantilla no encontrada.'})
            snap = plantilla.snapshot or {}
            CotizacionCanalPlantilla.objects.filter(pk=plantilla.pk).update(
                uso_count=F('uso_count') + 1,
            )
            veh_plant = data.get('vehiculo') or {}
            marca_p = snap.get('vehiculo_marca') or veh_plant.get('marca', '')
            modelo_p = snap.get('vehiculo_modelo') or veh_plant.get('modelo', '')
            cotizacion = CotizacionCanal.objects.create(
                conversation=conversation,
                es_libre=es_libre,
                cliente_nombre=cliente_nombre,
                cliente_telefono=cliente_telefono,
                taller=taller,
                creado_por=request.user,
                estado='borrador',
                modalidad=snap.get('modalidad') or data.get('modalidad') or 'taller',
                direccion_servicio=(
                    data.get('direccion_servicio')
                    or snap.get('direccion_servicio')
                    or ''
                )[:500],
                vehiculo_marca=marca_p,
                vehiculo_modelo=modelo_p,
                vehiculo_anio=snap.get('vehiculo_anio') or veh_plant.get('anio'),
                vehiculo_patente=snap.get('vehiculo_patente') or veh_plant.get('patente', ''),
                vehiculo_cilindraje=cilindraje_efectivo(
                    snap.get('vehiculo_cilindraje') or veh_plant.get('cilindraje', ''),
                    marca_p,
                    modelo_p,
                ),
                tipo_motor=snap.get('tipo_motor', ''),
                tipo_motor_label=snap.get('tipo_motor_label', ''),
                servicio_nombre=snap.get('servicio_nombre') or data.get('servicio_nombre', ''),
                descripcion_problema=snap.get('descripcion_problema') or data.get('descripcion_problema', ''),
                repuestos=snap.get('repuestos') or [],
                mano_obra_clp=snap.get('mano_obra_clp') or 0,
                costo_repuestos_clp=snap.get('costo_repuestos_clp') or 0,
                total_clp=snap.get('total_clp') or 0,
                duracion_minutos_estimada=snap.get('duracion_minutos_estimada'),
                advertencias=snap.get('advertencias') or [],
                notas_internas=snap.get('notas_internas') or '',
                politicas_cotizacion=resolver_politicas_cotizacion(
                    taller=taller,
                    texto=snap.get('politicas_cotizacion'),
                ),
                dias_validez=snapshot_dias_validez(taller, snap.get('dias_validez')),
                descuento_tipo=(
                    snap.get('descuento_tipo')
                    if snap.get('descuento_tipo') in ('monto', 'porcentaje')
                    else ''
                ),
                descuento_alcance=(
                    snap.get('descuento_alcance')
                    if snap.get('descuento_alcance') in ('mano_obra', 'total')
                    else 'mano_obra'
                ),
                descuento_valor=snap.get('descuento_valor') or 0,
                metadata={'origen': 'plantilla', 'plantilla_id': plantilla_id},
            )
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.normalizar import (
                aplicar_totales_cotizacion,
            )

            aplicar_totales_cotizacion(cotizacion)
            cotizacion.save()
            return Response({
                'disponible': True,
                'cotizacion': CotizacionCanalSerializer(cotizacion).data,
                'desde_plantilla': True,
            }, status=status.HTTP_201_CREATED)

        from django.core.cache import cache

        from mecanimovilapp.apps.suscripciones.cuotas_services import (
            CuotaAgotadaError,
            SinSuscripcionError,
            verificar_y_consumir_cuota,
        )
        from mecanimovilapp.apps.suscripciones.models import ConsumoFeatureMensual

        lock_key = f'generar_ia:{taller.id}:{request.user.id}'
        if not cache.add(lock_key, '1', timeout=90):
            return Response({
                'disponible': False,
                'error': (
                    'Ya hay una cotización IA en curso. '
                    'Espera a que termine antes de volver a intentar.'
                ),
            }, status=status.HTTP_200_OK)

        try:
            resultado = generar_cotizacion_ia(
                conversation=conversation,
                servicio_nombre=data.get('servicio_nombre', ''),
                descripcion_problema=data.get('descripcion_problema', ''),
                modalidad=data.get('modalidad', 'taller'),
                vehiculo=data.get('vehiculo') or {},
                taller=taller,
                enriquecer_ml=False,
            )
        except Exception:
            cache.delete(lock_key)
            raise
        if not resultado.get('disponible'):
            cache.delete(lock_key)
            return Response(resultado, status=status.HTTP_200_OK)

        try:
            verificar_y_consumir_cuota(
                request.user,
                ConsumoFeatureMensual.FEATURE_COTIZACION_IA,
            )
        except (CuotaAgotadaError, SinSuscripcionError) as exc:
            cache.delete(lock_key)
            return Response(exc.to_dict(), status=status.HTTP_403_FORBIDDEN)

        contenido = resultado['contenido'] or {}
        ctx = resultado.get('contexto') or {}
        veh = data.get('vehiculo') or {}
        anio_raw = veh.get('anio') or ctx.get('vehiculo_anio')
        try:
            anio_int = int(anio_raw) if anio_raw else None
        except (TypeError, ValueError):
            anio_int = None

        marca = ctx.get('vehiculo_marca') or veh.get('marca', '')
        modelo = ctx.get('vehiculo_modelo') or veh.get('modelo', '')
        cilindraje = cilindraje_efectivo(
            ctx.get('vehiculo_cilindraje') or veh.get('cilindraje', ''),
            marca,
            modelo,
        )

        cotizacion = CotizacionCanal.objects.create(
            conversation=conversation,
            es_libre=es_libre,
            cliente_nombre=cliente_nombre,
            cliente_telefono=cliente_telefono,
            taller=taller,
            creado_por=request.user,
            estado='borrador',
            modalidad=data.get('modalidad', 'taller'),
            direccion_servicio=str(data.get('direccion_servicio') or '')[:500],
            vehiculo_marca=marca,
            vehiculo_modelo=modelo,
            vehiculo_anio=anio_int,
            vehiculo_patente=ctx.get('vehiculo_patente') or veh.get('patente', ''),
            vehiculo_cilindraje=cilindraje,
            vehiculo_vin=str(veh.get('vin') or '')[:50],
            tipo_motor=contenido.get('tipo_motor') or ctx.get('tipo_motor', ''),
            tipo_motor_label=contenido.get('tipo_motor_label') or ctx.get('tipo_motor_label', ''),
            aviso_motor=contenido.get('aviso_motor') or ctx.get('aviso_motor', ''),
            servicio_nombre=(
                (data.get('servicio_nombre') or '').strip()
                or contenido.get('servicio_nombre', '')
            ),
            descripcion_problema=(
                (data.get('descripcion_problema') or '').strip()
                or contenido.get('descripcion_problema', '')
            ),
            repuestos=contenido.get('repuestos') or [],
            mano_obra_clp=contenido.get('mano_obra_clp') or 0,
            costo_repuestos_clp=contenido.get('costo_repuestos_clp') or 0,
            total_clp=contenido.get('total_clp') or 0,
            duracion_minutos_estimada=contenido.get('duracion_minutos_estimada'),
            advertencias=contenido.get('advertencias') or [],
            politicas_cotizacion=resolver_politicas_cotizacion(taller=taller),
            dias_validez=snapshot_dias_validez(taller),
            contenido_ia=resultado.get('contenido_ia') or {},
            tokens_entrada=resultado.get('tokens_entrada') or 0,
            tokens_salida=resultado.get('tokens_salida') or 0,
            modelo_ia=resultado.get('modelo') or '',
            metadata={
                'origen': 'respaldo' if resultado.get('respaldo_sin_gemini') else 'ia',
                'respaldo_sin_gemini': bool(resultado.get('respaldo_sin_gemini')),
                'valores_estimativos': bool(
                    resultado.get('valores_estimativos')
                    or contenido.get('valores_estimativos', True)
                ) and not bool(contenido.get('precio_desde_catalogo')),
                'precio_desde_catalogo': bool(contenido.get('precio_desde_catalogo')),
                'precio_parcial_catalogo': bool(contenido.get('precio_parcial_catalogo')),
                'servicios_lineas': contenido.get('servicios_lineas') or [],
                'servicios': contenido.get('servicios') or [],
            },
        )
        from django.utils import timezone

        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.disparar_busqueda_web import (
            disparar_busqueda_web_cotizacion,
            marcar_busqueda_web_pendiente,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
            linea_necesita_busqueda_web,
        )

        reps = cotizacion.repuestos if isinstance(cotizacion.repuestos, list) else []
        necesita_web = any(
            linea_necesita_busqueda_web(rep) for rep in reps if isinstance(rep, dict)
        )
        meta = dict(cotizacion.metadata or {})
        if necesita_web:
            cotizacion.metadata = marcar_busqueda_web_pendiente(meta, repuestos=reps)
            if cotizacion.metadata.get('busqueda_web_estado') == 'pendiente':
                cotizacion.save(update_fields=['metadata', 'actualizado_en'])
                disparar_busqueda_web_cotizacion(cotizacion.id, sync=False)
        else:
            meta['busqueda_web_estado'] = 'ok'
            meta['busqueda_web_en'] = timezone.now().isoformat()
            cotizacion.metadata = meta
            cotizacion.save(update_fields=['metadata', 'actualizado_en'])
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
            anotar_revision_metadata,
            notificar_revision_al_taller,
        )

        cotizacion.metadata = anotar_revision_metadata(
            cotizacion.metadata,
            cotizacion.repuestos or [],
            (contenido or {}).get('dudas') or [],
        )
        cotizacion.save(update_fields=['metadata', 'actualizado_en'])
        notificar_revision_al_taller(cotizacion, taller_presente=True)
        cache.delete(lock_key)
        return Response({
            **resultado,
            'cotizacion': CotizacionCanalSerializer(cotizacion).data,
        }, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'], url_path='interpretar-pedido')
    def interpretar_pedido(self, request):
        """Interpreta el pedido de servicio y muestra qué se va a cotizar antes de buscar precios."""
        self._taller_contexto()
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
            interpretar_pedido_previo,
        )

        servicio = str(request.data.get('servicio_nombre') or '').strip()
        descripcion = str(request.data.get('descripcion_problema') or '').strip()
        if not servicio and not descripcion:
            raise ValidationError({'servicio_nombre': 'Describe el servicio que necesitas cotizar.'})
        vehiculo = request.data.get('vehiculo') if isinstance(request.data.get('vehiculo'), dict) else {}
        plan = interpretar_pedido_previo(
            servicio_nombre=servicio,
            descripcion_problema=descripcion,
            vehiculo=vehiculo,
        )
        return Response(plan)

    @action(
        detail=False,
        methods=['post'],
        url_path='transcribir-audio',
        throttle_classes=[TranscripcionCotizacionThrottle],
    )
    def transcribir_audio(self, request):
        """Transcribe audio dictado por el taller usando el modelo multimodal ya configurado.

        Requiere sesión de taller, limita tamaño (5 MB) y frecuencia, y no guarda el audio:
        se procesa en memoria y se descarta al terminar la petición.
        """
        self._taller_contexto()
        import base64
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
            MAX_AUDIO_BYTES,
            transcribir_audio_cotizacion,
        )

        error_tamano = ValidationError({'audio': 'El audio supera el máximo permitido (5 MB).'})
        audio_bytes = b''
        mime_type = str(request.data.get('mime_type') or 'audio/webm')
        archivo = request.FILES.get('audio')
        if archivo is not None:
            if (getattr(archivo, 'size', 0) or 0) > MAX_AUDIO_BYTES:
                raise error_tamano
            audio_bytes = archivo.read(MAX_AUDIO_BYTES + 1)
            if len(audio_bytes) > MAX_AUDIO_BYTES:
                raise error_tamano
            if getattr(archivo, 'content_type', None):
                mime_type = archivo.content_type
        elif request.data.get('audio_base64'):
            crudo = str(request.data.get('audio_base64'))
            if len(crudo) > (MAX_AUDIO_BYTES * 4) // 3 + 8:
                raise error_tamano
            try:
                audio_bytes = base64.b64decode(crudo)
            except Exception as exc:
                raise ValidationError({'audio_base64': 'Audio inválido.'}) from exc
            if len(audio_bytes) > MAX_AUDIO_BYTES:
                raise error_tamano
        if not audio_bytes:
            raise ValidationError({'audio': 'Adjunta una grabación de voz.'})

        resultado = transcribir_audio_cotizacion(audio_bytes, mime_type=mime_type)
        code = status.HTTP_200_OK if resultado.get('disponible') else status.HTTP_503_SERVICE_UNAVAILABLE
        return Response(resultado, status=code)

    @action(detail=False, methods=['post'], url_path='crear-borrador')
    def crear_borrador(self, request):
        """Borrador vacío sin IA ni cuota: el taller carga precios a mano."""
        taller, _rol = self._taller_contexto()
        ser = GenerarCotizacionIaSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        if data.get('plantilla_id'):
            raise ValidationError({'plantilla_id': 'Usa generar-ia para aplicar una plantilla.'})

        conversation_id = data.get('conversation_id')
        conversation = None
        es_libre = conversation_id is None
        if conversation_id is not None:
            conversation = self._get_conversation(conversation_id)

        veh = data.get('vehiculo') or {}
        marca = str(veh.get('marca') or '').strip()
        modelo = str(veh.get('modelo') or '').strip()
        anio_raw = veh.get('anio')
        try:
            anio_int = int(anio_raw) if anio_raw else None
        except (TypeError, ValueError):
            anio_int = None

        cotizacion = CotizacionCanal.objects.create(
            conversation=conversation,
            es_libre=es_libre,
            cliente_nombre=(data.get('cliente_nombre') or '').strip(),
            cliente_telefono=(data.get('cliente_telefono') or '').strip(),
            taller=taller,
            creado_por=request.user,
            estado='borrador',
            modalidad=data.get('modalidad') or 'taller',
            direccion_servicio=str(data.get('direccion_servicio') or '')[:500],
            vehiculo_marca=marca,
            vehiculo_modelo=modelo,
            vehiculo_anio=anio_int,
            vehiculo_patente=str(veh.get('patente') or '')[:20],
            vehiculo_cilindraje=cilindraje_efectivo(
                str(veh.get('cilindraje') or ''),
                marca,
                modelo,
            ),
            vehiculo_vin=str(veh.get('vin') or '')[:50],
            tipo_motor=str(veh.get('tipo_motor') or ''),
            tipo_motor_label=str(veh.get('tipo_motor_label') or ''),
            servicio_nombre=(data.get('servicio_nombre') or '').strip(),
            descripcion_problema=(data.get('descripcion_problema') or '').strip(),
            repuestos=[],
            mano_obra_clp=0,
            costo_repuestos_clp=0,
            total_clp=0,
            politicas_cotizacion=resolver_politicas_cotizacion(taller=taller),
            dias_validez=snapshot_dias_validez(taller),
            metadata={'origen': 'manual', 'valores_estimativos': False},
        )
        return Response(
            {'cotizacion': CotizacionCanalSerializer(cotizacion).data},
            status=status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=['post'], url_path='crear-adicional')
    def crear_adicional(self, request):
        """Cotización adicional sobre un trabajo de canal agendado o en ejecución."""
        from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal
        from mecanimovilapp.apps.ordenes.services.cotizacion_adicional import (
            CotizacionAdicionalRechazada,
            crear_cotizacion_adicional_con_ia,
            crear_cotizacion_adicional_desde_catalogo,
        )

        taller, _rol = self._taller_contexto()
        ser = CrearCotizacionAdicionalSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        cita = (
            CitaAgendaPersonal.objects.select_related(
                'cotizacion_canal_origen',
                'checklist_instance',
            )
            .filter(pk=data['cita_id'], taller=taller)
            .first()
        )
        if cita is None:
            raise ValidationError({'cita_id': 'Cita no encontrada.'})

        cot_original = (
            CotizacionCanal.objects.filter(
                pk=data['cotizacion_original_id'],
                taller=taller,
            )
            .select_related('conversation')
            .first()
        )
        if cot_original is None:
            raise ValidationError({'cotizacion_original_id': 'Cotización original no encontrada.'})
        if cita.cotizacion_canal_origen_id and cita.cotizacion_canal_origen_id != cot_original.id:
            raise ValidationError({
                'cotizacion_original_id': 'No coincide con la cotización de origen de la cita.',
            })

        try:
            if data.get('modo') == 'ia':
                cotizacion = crear_cotizacion_adicional_con_ia(
                    cotizacion_original=cot_original,
                    cita=cita,
                    taller=taller,
                    creado_por=request.user,
                    motivo_servicio_adicional=data['motivo_servicio_adicional'],
                    servicio_nombre=data.get('servicio_nombre') or '',
                    descripcion_problema=data.get('descripcion_problema') or '',
                    ejecucion_adicional=data.get('ejecucion_adicional') or 'misma_visita',
                    fecha_propuesta=data.get('fecha_propuesta'),
                    hora_propuesta=data.get('hora_propuesta'),
                )
            else:
                cotizacion = crear_cotizacion_adicional_desde_catalogo(
                    cotizacion_original=cot_original,
                    cita=cita,
                    taller=taller,
                    creado_por=request.user,
                    motivo_servicio_adicional=data['motivo_servicio_adicional'],
                    servicios_catalogo=data.get('servicios_catalogo') or [],
                    ejecucion_adicional=data.get('ejecucion_adicional') or 'misma_visita',
                    fecha_propuesta=data.get('fecha_propuesta'),
                    hora_propuesta=data.get('hora_propuesta'),
                )
        except CotizacionAdicionalRechazada as exc:
            raise ValidationError({'detail': str(exc), 'codigo': exc.codigo}) from exc
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        return Response(
            {'cotizacion': CotizacionCanalSerializer(cotizacion).data},
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=['post'], url_path='cotizar-items')
    def cotizar_items(self, request, pk=None):
        """Agrega ítems (IA o líneas vacías) si la cotización aún se puede editar."""
        from mecanimovilapp.apps.ordenes.services.cotizacion_canal import (
            aplicar_efecto_edicion_aceptada,
            asegurar_cotizacion_editable_para_items,
            cita_activa_de_cotizacion,
        )

        cotizacion = self.get_object()
        try:
            cotizacion = asegurar_cotizacion_editable_para_items(cotizacion)
        except ValueError as exc:
            raise ValidationError({'estado': str(exc)}) from exc
        ser = CotizarItemsIaSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.cotizar_items_faltantes import (
            cotizar_items_faltantes,
        )

        estado_previo = cotizacion.estado
        total_previo = int(cotizacion.total_clp or 0)
        try:
            resultado = cotizar_items_faltantes(
                cotizacion,
                nombres=data.get('nombres') or [],
                repuestos_locales=data.get('repuestos'),
                repuesto_ids=data.get('repuesto_ids') or [],
            )
        except ValueError as exc:
            raise ValidationError({'nombres': str(exc)}) from exc

        cotizacion = resultado['cotizacion']
        modo = None
        if estado_previo == 'aceptada':
            modo = aplicar_efecto_edicion_aceptada(
                cotizacion,
                total_previo=total_previo,
                cita=cita_activa_de_cotizacion(cotizacion),
            )
        payload = {
            'cotizacion': CotizacionCanalSerializer(cotizacion).data,
            'agregados': resultado.get('agregados') or [],
            'busqueda_web': bool(resultado.get('busqueda_web')),
        }
        if modo:
            payload['modo_actualizacion'] = modo
        return Response(payload)

    def _persistir_repuestos_y_totales(self, cotizacion):
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.normalizar import (
            aplicar_totales_cotizacion,
        )

        aplicar_totales_cotizacion(cotizacion)
        cotizacion.save(update_fields=[
            'repuestos',
            'metadata',
            'costo_repuestos_clp',
            'descuento_clp',
            'total_clp',
            'actualizado_en',
        ])

    @action(detail=True, methods=['post'], url_path='confirmar-precio-repuesto')
    def confirmar_precio_repuesto(self, request, pk=None):
        from mecanimovilapp.apps.ordenes.serializers_proveedor_repuestos import (
            ConfirmarPrecioRepuestoSerializer,
        )
        from mecanimovilapp.apps.ordenes.services.precios_proveedor import (
            aplicar_confirmacion_linea,
        )

        cotizacion = self.get_object()
        ser = ConfirmarPrecioRepuestoSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        try:
            aplicar_confirmacion_linea(
                cotizacion,
                repuesto_id=data['repuesto_id'],
                precio_clp=data['precio_clp'],
                proveedor_id=data.get('proveedor_id'),
                proveedor_nombre=data.get('proveedor_nombre') or '',
                especificacion=data.get('especificacion') or '',
                guardar_en_mis_precios=data.get('guardar_en_mis_precios', True),
                usuario=request.user,
            )
        except ValueError as exc:
            raise ValidationError({'repuesto_id': str(exc)}) from exc
        self._persistir_repuestos_y_totales(cotizacion)
        return Response({'cotizacion': CotizacionCanalSerializer(cotizacion).data})

    @action(detail=True, methods=['post'], url_path='asumir-precio-repuesto')
    def asumir_precio_repuesto(self, request, pk=None):
        from mecanimovilapp.apps.ordenes.serializers_proveedor_repuestos import (
            AsumirPrecioRepuestoSerializer,
        )
        from mecanimovilapp.apps.ordenes.services.precios_proveedor import aplicar_asumir_lineas

        cotizacion = self.get_object()
        ser = AsumirPrecioRepuestoSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        ids = ser.validated_data.get('repuesto_id') or []
        aplicar_asumir_lineas(
            cotizacion,
            ids,
            modo=ser.validated_data.get('modo') or 'techo',
        )
        self._persistir_repuestos_y_totales(cotizacion)
        return Response({'cotizacion': CotizacionCanalSerializer(cotizacion).data})

    @action(detail=True, methods=['post'], url_path='definir-especificacion')
    def definir_especificacion(self, request, pk=None):
        from mecanimovilapp.apps.ordenes.serializers_proveedor_repuestos import (
            DefinirEspecificacionSerializer,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.disparar_busqueda_web import (
            disparar_busqueda_web_cotizacion,
            marcar_busqueda_web_pendiente,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
            limpiar_precio_para_nueva_busqueda,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.familias_sensibles import (
            anotar_familia_en_linea,
        )

        cotizacion = self.get_object()
        ser = DefinirEspecificacionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        rid = ser.validated_data['repuesto_id']
        spec = ser.validated_data['especificacion']
        reps = list(cotizacion.repuestos or [])
        found = False
        idx = 0
        for i, r in enumerate(reps):
            if not isinstance(r, dict) or str(r.get('id') or '') != str(rid):
                continue
            linea = limpiar_precio_para_nueva_busqueda(r)
            linea['especificacion'] = spec
            linea['especificacion_pendiente'] = False
            reps[i] = anotar_familia_en_linea(linea)
            found = True
            idx = i
            break
        if not found:
            raise ValidationError({'repuesto_id': 'No se encontró el repuesto en la cotización.'})
        cotizacion.repuestos = reps
        meta = dict(cotizacion.metadata or {})
        meta = marcar_busqueda_web_pendiente(meta, repuestos=[reps[idx]], ids=[str(rid)])
        cotizacion.metadata = meta
        self._persistir_repuestos_y_totales(cotizacion)
        cotizacion.save(update_fields=['metadata', 'actualizado_en'])
        if meta.get('busqueda_web_estado') == 'pendiente':
            disparar_busqueda_web_cotizacion(cotizacion.id, sync=False)
        return Response({'cotizacion': CotizacionCanalSerializer(cotizacion).data})

    @action(detail=True, methods=['get'], url_path='opciones-repuesto')
    def opciones_repuesto(self, request, pk=None):
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.opciones_repuesto import (
            MAX_OPCIONES_TALLER,
            construir_opciones_linea,
        )

        cotizacion = self.get_object()
        rid = str(request.query_params.get('repuesto_id') or '').strip()
        if not rid:
            raise ValidationError({'repuesto_id': 'Indica el repuesto.'})
        linea = next(
            (
                r for r in (cotizacion.repuestos or [])
                if isinstance(r, dict) and str(r.get('id') or '') == rid
            ),
            None,
        )
        if linea is None:
            raise ValidationError({'repuesto_id': 'No se encontró el repuesto en la cotización.'})
        opciones = construir_opciones_linea(
            linea,
            vehiculo={
                'marca': cotizacion.vehiculo_marca or '',
                'modelo': cotizacion.vehiculo_modelo or '',
                'anio': cotizacion.vehiculo_anio or '',
            },
            taller=cotizacion.taller,
            calidad=str(linea.get('calidad') or '') or None,
            max_opciones=MAX_OPCIONES_TALLER,
        )
        return Response({
            'opciones': opciones,
            'calidad_cliente': str(linea.get('calidad') or ''),
            'actualizado_en': cotizacion.actualizado_en,
        })

    @action(detail=True, methods=['post'], url_path='usar-opcion-repuesto')
    def usar_opcion_repuesto(self, request, pk=None):
        from mecanimovilapp.apps.ordenes.serializers_proveedor_repuestos import (
            UsarOpcionRepuestoSerializer,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.opciones_repuesto import (
            aplicar_usar_opcion,
        )

        cotizacion = self.get_object()
        ser = UsarOpcionRepuestoSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        try:
            aplicar_usar_opcion(
                cotizacion,
                repuesto_id=data['repuesto_id'],
                opcion_id=data['opcion_id'],
                guardar_en_mis_precios=data.get('guardar_en_mis_precios', False),
                usuario=request.user,
            )
        except ValueError as exc:
            raise ValidationError({'opcion_id': str(exc)}) from exc
        self._persistir_repuestos_y_totales(cotizacion)
        return Response({'cotizacion': CotizacionCanalSerializer(cotizacion).data})

    @action(detail=True, methods=['post'], url_path='definir-calidad')
    def definir_calidad(self, request, pk=None):
        from mecanimovilapp.apps.ordenes.serializers_proveedor_repuestos import (
            DefinirCalidadSerializer,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.calidad_repuesto import (
            anotar_calidad_en_linea,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.disparar_busqueda_web import (
            disparar_busqueda_web_cotizacion,
            marcar_busqueda_web_pendiente,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
            limpiar_precio_para_nueva_busqueda,
        )

        cotizacion = self.get_object()
        ser = DefinirCalidadSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        rid = ser.validated_data['repuesto_id']
        calidad = ser.validated_data['calidad']
        reps = list(cotizacion.repuestos or [])
        found = False
        idx = 0
        for i, r in enumerate(reps):
            if not isinstance(r, dict) or str(r.get('id') or '') != str(rid):
                continue
            linea = limpiar_precio_para_nueva_busqueda(r)
            linea['calidad'] = calidad
            linea['calidad_pendiente'] = False
            linea.pop('opciones', None)
            reps[i] = anotar_calidad_en_linea(linea)
            found = True
            idx = i
            break
        if not found:
            raise ValidationError({'repuesto_id': 'No se encontró el repuesto en la cotización.'})
        cotizacion.repuestos = reps
        meta = dict(cotizacion.metadata or {})
        meta = marcar_busqueda_web_pendiente(meta, repuestos=[reps[idx]], ids=[str(rid)])
        cotizacion.metadata = meta
        self._persistir_repuestos_y_totales(cotizacion)
        cotizacion.save(update_fields=['metadata', 'actualizado_en'])
        if meta.get('busqueda_web_estado') == 'pendiente':
            disparar_busqueda_web_cotizacion(cotizacion.id, sync=False)
        return Response({'cotizacion': CotizacionCanalSerializer(cotizacion).data})

    @action(detail=True, methods=['post'], url_path='enviar-vitrina')
    def enviar_vitrina(self, request, pk=None):
        from mecanimovilapp.apps.agente_ia.models import AgenteConversacionSesion, TallerAgenteConfig
        from mecanimovilapp.apps.agente_ia.services.orquestador import enviar_respuesta_agente
        from mecanimovilapp.apps.ordenes.services.vitrina_repuestos import (
            crear_vitrina,
            texto_mensaje_vitrina,
            vitrina_habilitada,
        )

        cotizacion = self.get_object()
        config = TallerAgenteConfig.objects.filter(taller=cotizacion.taller).first()
        if not vitrina_habilitada(config):
            raise ValidationError({'vitrina': 'La vitrina no está habilitada para este taller.'})
        ids = request.data.get('repuesto_ids') if isinstance(request.data, dict) else None
        if ids is not None and not isinstance(ids, list):
            raise ValidationError({'repuesto_ids': 'Debe ser una lista.'})
        vit = crear_vitrina(
            taller=cotizacion.taller,
            cotizacion=cotizacion,
            conversation=cotizacion.conversation,
            muestra_bandas=bool(getattr(config, 'vitrina_muestra_bandas', True)),
            repuesto_ids=[str(x) for x in ids] if ids else None,
        )
        if vit is None:
            raise ValidationError({'vitrina': 'No hay suficientes opciones para enviar.'})
        if cotizacion.conversation_id and cotizacion.creado_por_id:
            enviar_respuesta_agente(
                conversation=cotizacion.conversation,
                proveedor_user_id=cotizacion.creado_por_id,
                texto=texto_mensaje_vitrina(vit),
            )
        ses = AgenteConversacionSesion.objects.filter(conversation_id=cotizacion.conversation_id).first()
        if ses is not None:
            ses.vitrina_activa = vit
            ses.estado = AgenteConversacionSesion.ESTADO_ELIGIENDO_REPUESTOS
            ses.save(update_fields=['vitrina_activa', 'estado', 'actualizado_en'])
        return Response({
            'ok': True,
            'token': vit.token,
            'url': f'/repuestos/{vit.token}',
        })

    @action(detail=True, methods=['post'], url_path='registrar-compra-repuestos')
    def registrar_compra_repuestos(self, request, pk=None):
        from mecanimovilapp.apps.ordenes.serializers_proveedor_repuestos import (
            RegistrarCompraRepuestosSerializer,
        )
        from mecanimovilapp.apps.ordenes.services.precios_proveedor import (
            get_or_create_proveedor,
            upsert_precio_proveedor,
        )

        cotizacion = self.get_object()
        ser = RegistrarCompraRepuestosSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        creados = 0
        for item in ser.validated_data.get('items') or []:
            linea = next(
                (
                    r for r in (cotizacion.repuestos or [])
                    if isinstance(r, dict) and str(r.get('id') or '') == str(item['repuesto_id'])
                ),
                None,
            )
            if linea is None:
                continue
            proveedor = None
            if item.get('proveedor_id'):
                from mecanimovilapp.apps.ordenes.models import ProveedorRepuestos

                proveedor = ProveedorRepuestos.objects.filter(
                    pk=item['proveedor_id'], taller=cotizacion.taller,
                ).first()
            elif item.get('proveedor_nombre'):
                proveedor = get_or_create_proveedor(cotizacion.taller, item['proveedor_nombre'])
            upsert_precio_proveedor(
                taller=cotizacion.taller,
                nombre_repuesto=str(linea.get('nombre') or ''),
                precio_clp=item['precio_clp'],
                proveedor=proveedor,
                especificacion=str(linea.get('especificacion') or ''),
                marca_repuesto=str(linea.get('marca_repuesto') or ''),
                codigo_parte=str(linea.get('codigo_parte') or ''),
                categoria=str(linea.get('categoria') or ''),
                origen='compra',
                cotizacion=cotizacion,
                precio_referencia_web_clp=int(linea.get('precio_marketplace_clp') or 0),
                usuario=request.user,
            )
            creados += 1
        meta = dict(cotizacion.metadata or {})
        meta['compra_repuestos_registrada'] = True
        cotizacion.metadata = meta
        cotizacion.save(update_fields=['metadata', 'actualizado_en'])
        return Response({'ok': True, 'creados': creados})

    def partial_update(self, request, *args, **kwargs):
        from mecanimovilapp.apps.ordenes.services.cotizacion_canal import (
            asegurar_cotizacion_editable_para_items,
        )

        cotizacion = self.get_object()
        from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
            asegurar_documento_emitido_antes_de_editar,
            marcar_emision_pendiente,
        )

        # Congelar el documento público ANTES de reabrir enviada → borrador.
        asegurar_documento_emitido_antes_de_editar(cotizacion)
        try:
            cotizacion = asegurar_cotizacion_editable_para_items(cotizacion)
        except ValueError as exc:
            raise ValidationError({'estado': str(exc)}) from exc
        if 'conversation_id' in request.data:
            conv_raw = request.data.get('conversation_id')
            if conv_raw in (None, ''):
                cotizacion.conversation = None
                cotizacion.es_libre = True
            else:
                try:
                    conv_id = int(conv_raw)
                except (TypeError, ValueError) as exc:
                    raise ValidationError({'conversation_id': 'Conversación inválida.'}) from exc
                conv = self._get_conversation(conv_id)
                cotizacion.conversation = conv
                cotizacion.es_libre = False
        aplicar_edicion_cotizacion(cotizacion, request.data)
        marcar_emision_pendiente(cotizacion)
        cotizacion.save()
        return Response(CotizacionCanalSerializer(cotizacion).data)

    @action(detail=True, methods=['post'], url_path='reabrir')
    def reabrir(self, request, pk=None):
        """enviada o aceptada sin horario → borrador, para actualizar y avisarle al cliente."""
        from mecanimovilapp.apps.ordenes.services.cotizacion_canal import (
            reabrir_cotizacion_enviada,
        )

        cotizacion = self.get_object()
        try:
            cotizacion = reabrir_cotizacion_enviada(cotizacion)
        except ValueError as exc:
            raise ValidationError({'estado': str(exc)}) from exc
        return Response(CotizacionCanalSerializer(cotizacion).data)

    @action(detail=True, methods=['get'], url_path='vista-previa')
    def vista_previa(self, request, pk=None):
        """Documento tal como quedará para el cliente (borrador actual, no el snapshot viejo)."""
        from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
            serializar_cotizacion_publica,
        )

        cotizacion = self.get_object()
        return Response(serializar_cotizacion_publica(cotizacion, request, live=True))

    @action(detail=True, methods=['post'])
    def enviar(self, request, pk=None):
        cotizacion = self.get_object()
        from django.conf import settings
        from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
            emision_pendiente,
            persistir_documento_emitido,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.resolver_precio import (
            _to_int_clp,
            marcar_linea_firme_taller,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
            cerrar_dudas_precio_lineas_firmes,
            linea_cuenta_en_total,
        )
        from mecanimovilapp.apps.ordenes.services.consulta_casas import (
            cancelar_consultas_abiertas_cotizacion,
        )
        from mecanimovilapp.apps.ordenes.services.precios_proveedor import (
            lineas_pendientes_precio,
        )

        tipo_doc = str(request.data.get('tipo_documento') or '').strip()
        if tipo_doc not in ('estimacion', 'cotizacion'):
            tipo_doc = 'cotizacion' if not lineas_pendientes_precio(cotizacion) else 'estimacion'

        update_envio_fields = ['tipo_documento', 'tipo_documento_emitido', 'actualizado_en']
        reps_actuales = [
            dict(r) if isinstance(r, dict) else r
            for r in (cotizacion.repuestos or [])
        ]
        cobradas = [
            r for r in reps_actuales if isinstance(r, dict) and linea_cuenta_en_total(r)
        ]
        todas_cobradas_con_precio = all(
            _to_int_clp(r.get('precio_unitario_clp')) > 0 for r in cobradas
        )
        if tipo_doc == 'cotizacion' and todas_cobradas_con_precio:
            for r in reps_actuales:
                if not isinstance(r, dict) or not linea_cuenta_en_total(r):
                    continue
                origen = str(r.get('origen_precio') or '').strip().lower()
                fuente = str(r.get('fuente_marketplace') or '').strip().lower()
                # Solo marcar como firme del taller si NO viene de catálogo/web/historial,
                # o si ya fue aceptada explícitamente por el taller.
                if origen in ('catalogo', 'web', 'mercadolibre', 'historial'):
                    # Precio de catálogo/web/historial: no se promueve a 'taller'
                    # a menos que ya tenga aceptado_por_taller=True.
                    if not r.get('aceptado_por_taller'):
                        continue
                if fuente in ('catalogo', 'web', 'mercadolibre') and origen != 'taller':
                    # Si fuente es catálogo/web y origen no es taller, tampoco promover.
                    if not r.get('aceptado_por_taller'):
                        continue
                marcar_linea_firme_taller(r)
                r['aceptado_por_taller'] = True
            cotizacion.repuestos = reps_actuales
            meta_firme = cerrar_dudas_precio_lineas_firmes(
                getattr(cotizacion, 'metadata', None),
                reps_actuales,
            )
            meta_firme['valores_estimativos'] = False
            cotizacion.metadata = meta_firme
            cancelar_consultas_abiertas_cotizacion(cotizacion.id)
            update_envio_fields.extend(['repuestos', 'metadata'])

        if (
            tipo_doc == 'cotizacion'
            and bool(getattr(settings, 'DOCUMENTO_FIRME_GATE_ENABLED', False))
        ):
            pendientes = lineas_pendientes_precio(cotizacion)
            if pendientes:
                raise ValidationError({
                    'error': 'Faltan precios por confirmar',
                    'lineas_pendientes': pendientes,
                })
        cotizacion.tipo_documento = tipo_doc
        if tipo_doc == 'cotizacion' or not cotizacion.tipo_documento_emitido:
            cotizacion.tipo_documento_emitido = tipo_doc
        cotizacion.save(update_fields=update_envio_fields)

        if cotizacion.estado != 'borrador' and not emision_pendiente(cotizacion):
            raise ValidationError({'estado': 'La cotización ya fue enviada o cerrada.'})
        if cotizacion.estado != 'borrador' and emision_pendiente(cotizacion):
            persistir_documento_emitido(cotizacion)
            cotizacion.save(update_fields=['metadata', 'actualizado_en'])
            message = None
            plan = None
            if cotizacion.conversation_id:
                message = crear_mensaje_actualizacion_cotizacion(cotizacion, request.user)
                plan = entregar_mensaje_cotizacion_meta(cotizacion, message)
            else:
                from mecanimovilapp.apps.omnichannel.services.outbound_guard import (
                    plan_entrega_cotizacion_libre,
                )
                from mecanimovilapp.apps.ordenes.services.cotizacion_canal import (
                    aplicar_plan_entrega_cotizacion,
                )

                plan = plan_entrega_cotizacion_libre()
                aplicar_plan_entrega_cotizacion(cotizacion, plan)
                cotizacion.refresh_from_db()
            serialized = CotizacionCanalSerializer(cotizacion).data
            return Response({
                'cotizacion': serialized,
                'message_id': message.id if message else None,
                'share_url': serialized.get('share_url') or cotizacion.url_publica,
                'entrega_via': getattr(plan, 'via', None),
                'entrega_mensaje': getattr(plan, 'message', None),
            })
        if not cotizacion.servicio_nombre.strip():
            raise ValidationError({'servicio_nombre': 'Indica el nombre del servicio.'})
        if cotizacion.conversation_id is None and not (cotizacion.cliente_nombre or '').strip():
            raise ValidationError({
                'cliente_nombre': 'Indica el nombre del cliente o elige un contacto antes de enviar.',
            })
        if cotizacion.modalidad == 'domicilio' and not (cotizacion.direccion_servicio or '').strip():
            raise ValidationError({
                'direccion_servicio': 'Indica la dirección para servicio a domicilio antes de enviar.',
            })
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.mano_obra_lineas import (
            validar_nombres_mano_obra_para_enviar,
        )
        mo_err = validar_nombres_mano_obra_para_enviar(cotizacion)
        if mo_err:
            raise ValidationError({'mano_obra_lineas': mo_err})

        if cotizacion.conversation_id is None:
            try:
                cotizacion = enviar_cotizacion_libre(cotizacion)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            if cotizacion.conversation_id:
                from mecanimovilapp.apps.agente_ia.services.lead_scoring import (
                    actualizar_calificacion_desde_cotizacion,
                )
                actualizar_calificacion_desde_cotizacion(cotizacion, evento='enviada')
            from mecanimovilapp.apps.omnichannel.services.outbound_guard import (
                plan_entrega_cotizacion_libre,
            )

            serialized = CotizacionCanalSerializer(cotizacion).data
            plan = plan_entrega_cotizacion_libre()
            return Response({
                'cotizacion': serialized,
                'message_id': None,
                'share_url': serialized.get('share_url') or cotizacion.url_publica,
                'entrega_via': serialized.get('entrega_via') or plan.via,
                'entrega_mensaje': plan.message,
            })

        try:
            message = enviar_cotizacion_canal(cotizacion, request.user)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        plan = entregar_mensaje_cotizacion_meta(cotizacion, message)

        from mecanimovilapp.apps.agente_ia.services.lead_scoring import (
            actualizar_calificacion_desde_cotizacion,
        )
        actualizar_calificacion_desde_cotizacion(cotizacion, evento='enviada')

        serialized = CotizacionCanalSerializer(cotizacion).data
        return Response({
            'cotizacion': serialized,
            'message_id': message.id,
            'share_url': serialized.get('share_url') or cotizacion.url_publica,
            'entrega_via': getattr(plan, 'via', None),
            'entrega_mensaje': getattr(plan, 'message', None),
        })

    @action(detail=True, methods=['post'], url_path='sugerencias')
    def decidir_sugerencia_linea(self, request, pk=None):
        """El taller acepta o descarta una sugerencia. Nada se cobra antes."""
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
            decidir_sugerencia,
        )

        cotizacion = self.get_object()
        linea_id = str(request.data.get('linea_id') or '').strip()
        accion = str(request.data.get('accion') or '').strip()
        if not linea_id:
            raise ValidationError({'linea_id': 'Indica la línea.'})
        try:
            cotizacion = decidir_sugerencia(cotizacion, linea_id=linea_id, accion=accion)
        except ValueError as exc:
            raise ValidationError({'accion': str(exc)}) from exc
        return Response({'cotizacion': CotizacionCanalSerializer(cotizacion).data})

    @action(detail=True, methods=['post'], url_path='dudas/confirmar')
    def confirmar_duda_linea(self, request, pk=None):
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
            confirmar_duda,
        )

        cotizacion = self.get_object()
        duda_id = str(request.data.get('duda_id') or request.data.get('id') or '').strip()
        if not duda_id:
            raise ValidationError({'duda_id': 'Indica la duda.'})
        try:
            cotizacion = confirmar_duda(cotizacion, duda_id)
        except ValueError as exc:
            raise ValidationError({'duda_id': str(exc)}) from exc
        return Response({'cotizacion': CotizacionCanalSerializer(cotizacion).data})

    @action(detail=True, methods=['post'], url_path='cancelar-busqueda')
    def cancelar_busqueda(self, request, pk=None):
        """Corta la consulta de precios en tiendas y mata el worker que la está haciendo."""
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.disparar_busqueda_web import (
            cancelar_busqueda_web_cotizacion,
        )

        cotizacion = cancelar_busqueda_web_cotizacion(self.get_object())
        return Response(CotizacionCanalSerializer(cotizacion).data)

    @action(detail=True, methods=['post'])
    def cancelar(self, request, pk=None):
        cotizacion = self.get_object()
        if cotizacion.estado in ('aceptada', 'cancelada'):
            raise ValidationError({'estado': 'No se puede cancelar esta cotización.'})
        cotizacion.estado = 'cancelada'
        cotizacion.save(update_fields=['estado', 'actualizado_en'])
        from mecanimovilapp.apps.agente_ia.services.lead_scoring import (
            actualizar_calificacion_desde_cotizacion,
        )
        from mecanimovilapp.apps.agente_ia.services.sesion_cotizacion import (
            liberar_sesiones_tras_cerrar_borrador,
        )

        liberar_sesiones_tras_cerrar_borrador(cotizacion)
        # Un borrador nunca enviado no es un lead perdido: no baja el score.
        if cotizacion.enviada_en:
            actualizar_calificacion_desde_cotizacion(cotizacion, evento='cancelada')
        return Response(CotizacionCanalSerializer(cotizacion).data)

    @action(detail=True, methods=['post'], url_path='marcar-aceptada')
    def marcar_aceptada(self, request, pk=None):
        """Fallback mandante cuando cliente acepta por teléfono (Messenger/IG)."""
        from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
            aceptar_cotizacion_publica,
            on_cotizacion_respondida,
        )

        cotizacion = self.get_object()
        if cotizacion.estado != 'enviada':
            raise ValidationError({'estado': 'Solo cotizaciones enviadas pueden marcarse como aceptadas.'})
        try:
            cotizacion, cita = aceptar_cotizacion_publica(cotizacion)
        except ValueError as exc:
            raise ValidationError({'estado': str(exc)}) from exc
        on_cotizacion_respondida(
            cotizacion,
            'aceptar',
            conversation=cotizacion.conversation,
            cita_id=cita.id if cita else None,
        )

        data = CotizacionCanalSerializer(cotizacion).data
        if cita is not None:
            data['cita_id'] = cita.id
        data['horario_por_confirmar'] = bool(
            cita and not cotizacion.es_cotizacion_adicional and getattr(cita, 'horario_por_confirmar', False)
        )
        return Response(data)

    @action(detail=True, methods=['post'], url_path='marcar-perdida')
    def marcar_perdida(self, request, pk=None):
        """Cierra el lead comercial desde la bandeja (taller)."""
        cotizacion = self.get_object()
        if cotizacion.estado in ('cancelada', 'rechazada', 'expirada'):
            return Response(CotizacionCanalSerializer(cotizacion).data)
        if cotizacion.estado == 'aceptada':
            from mecanimovilapp.apps.ordenes.services.cita_cotizacion_sync import (
                preparar_cierre_caso_aceptado,
            )
            try:
                resultado = preparar_cierre_caso_aceptado(cotizacion)
            except ValueError as exc:
                raise ValidationError({'estado': str(exc)}) from exc
            cotizacion.refresh_from_db()
            if resultado == 'terminada':
                data = CotizacionCanalSerializer(cotizacion).data
                data['cierre'] = 'terminada'
                return Response(data)
        cotizacion.estado = 'cancelada'
        cotizacion.save(update_fields=['estado', 'actualizado_en'])
        if cotizacion.es_cotizacion_adicional and cotizacion.cita_origen_id:
            from mecanimovilapp.apps.ordenes.services.cotizacion_adicional import (
                actualizar_precio_referencia_visita,
            )
            cita = cotizacion.cita_origen
            if cita is not None:
                actualizar_precio_referencia_visita(cita)
        from mecanimovilapp.apps.agente_ia.services.lead_scoring import (
            actualizar_calificacion_desde_cotizacion,
        )
        actualizar_calificacion_desde_cotizacion(cotizacion, evento='cancelada')
        return Response(CotizacionCanalSerializer(cotizacion).data)

    @action(detail=False, methods=['get'], url_path=r'por-conversacion/(?P<conversation_id>[^/.]+)')
    def por_conversacion(self, request, conversation_id=None):
        taller, _rol = self._taller_contexto()
        conversation = self._get_conversation(int(conversation_id))
        qs = CotizacionCanal.objects.filter(
            taller=taller,
            conversation=conversation,
        ).order_by('-creado_en')[:20]
        return Response(CotizacionCanalSerializer(qs, many=True).data)

    @action(detail=True, methods=['get'], url_path='orden-compra-pdf')
    def orden_compra_pdf(self, request, pk=None):
        """PDF para llevar a la casa de repuestos. Sin mano de obra ni margen."""
        cotizacion = self.get_object()
        from mecanimovilapp.apps.ordenes.services.orden_compra_pdf import generar_pdf_orden_compra

        pdf_bytes = generar_pdf_orden_compra(cotizacion)
        patente = (cotizacion.vehiculo_patente or str(cotizacion.pk)).strip()
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = (
            f'attachment; filename="Orden-compra-{patente}.pdf"'
        )
        return response

    @action(detail=True, methods=['post'], url_path='consultar-casas')
    def consultar_casas(self, request, pk=None):
        from mecanimovilapp.apps.ordenes.services.consulta_casas import abrir_consultas

        cotizacion = self.get_object()
        if cotizacion.estado != 'borrador':
            raise ValidationError({'estado': 'Solo un borrador en espera puede consultar casas.'})
        repuesto_id = str(request.data.get('repuesto_id') or '').strip()
        if not repuesto_id:
            raise ValidationError({'repuesto_id': 'Indica la pieza.'})
        proveedor_id = request.data.get('proveedor_id')
        try:
            proveedor_id = int(proveedor_id) if proveedor_id else None
        except (TypeError, ValueError):
            proveedor_id = None
        solo_restantes = bool(request.data.get('solo_restantes'))
        resultado = abrir_consultas(
            cotizacion,
            repuesto_id,
            origen='manual',
            proveedor_id=proveedor_id,
            solo_restantes=solo_restantes,
        )
        cotizacion.refresh_from_db()
        return Response({
            'resultado': resultado,
            'cotizacion': CotizacionCanalSerializer(cotizacion).data,
        })


class CotizacionCanalPlantillaViewSet(viewsets.ModelViewSet):
    serializer_class = CotizacionCanalPlantillaSerializer
    permission_classes = [permissions.IsAuthenticated, IsProveedor]
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def _taller(self):
        taller, miembro, rol = resolver_contexto_taller(self.request.user)
        if taller is None or rol == 'mecanico':
            raise PermissionDenied('Solo mandante o supervisor pueden gestionar plantillas.')
        if rol == 'supervisor' and not (miembro and miembro.tiene_permiso('cotizaciones')):
            raise PermissionDenied('No tienes permiso para gestionar plantillas de cotización.')
        return taller

    def get_queryset(self):
        try:
            taller = self._taller()
        except PermissionDenied:
            if getattr(self, 'action', None) == 'list':
                raise
            return CotizacionCanalPlantilla.objects.none()
        return CotizacionCanalPlantilla.objects.filter(taller=taller)

    def list(self, request, *args, **kwargs):
        queryset = list(self.filter_queryset(self.get_queryset()))
        marca = (request.query_params.get('marca') or '').strip()
        modelo = (request.query_params.get('modelo') or '').strip()
        cilindraje = (request.query_params.get('cilindraje') or '').strip()
        if marca and modelo:
            queryset = filtrar_plantillas_por_vehiculo(
                queryset,
                marca=marca,
                modelo=modelo,
                cilindraje=cilindraje,
            )
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        taller = self._taller()
        ser = GuardarPlantillaCotizacionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        snapshot = data.get('snapshot')
        cotizacion_id = data.get('cotizacion_id')
        if snapshot is None and cotizacion_id:
            cot = CotizacionCanal.objects.filter(pk=cotizacion_id, taller=taller).first()
            if cot is None:
                raise ValidationError({'cotizacion_id': 'Cotización no encontrada.'})
            snapshot = snapshot_desde_cotizacion(cot)
        if not snapshot:
            raise ValidationError({'snapshot': 'Debes indicar snapshot o cotizacion_id.'})
        plantilla = CotizacionCanalPlantilla.objects.create(
            taller=taller,
            creado_por=request.user,
            titulo=data['titulo'][:255],
            snapshot=snapshot,
        )
        return Response(
            CotizacionCanalPlantillaSerializer(plantilla).data,
            status=status.HTTP_201_CREATED,
        )
