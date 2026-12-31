"""Vistas públicas de cotización (link compartido, sin autenticación)."""
from __future__ import annotations

from django.http import HttpResponse
from rest_framework import permissions, status, views
from rest_framework.response import Response

from mecanimovilapp.apps.ordenes.models import CotizacionCanal
from mecanimovilapp.apps.ordenes.services.cotizacion_pdf import generar_pdf_cotizacion_publica
from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
    aceptar_cotizacion_publica,
    cotizacion_publica_expirada,
    emision_pendiente,
    marcar_cotizacion_expirada_si_corresponde,
    marcar_visto,
    on_cotizacion_respondida,
    rechazar_cotizacion_publica,
    serializar_cotizacion_publica,
)
from mecanimovilapp.apps.ordenes.throttling import CotizacionPublicaThrottle
from django.db import transaction
from mecanimovilapp.apps.ordenes.services.vista_cliente_v7 import (
    agendar_cotizacion_publica_v7,
    aplicar_aprobacion_parcial,
    disponibilidad_publica_v7,
    enriquecer_publico_v7,
    recalcular_seleccion_publica,
)
from mecanimovilapp.apps.servicios.calculo_precios_v7 import calcular_total

# v7 parte 5: datos que nunca ve el cliente.
_PRIVADOS_V7 = ('notas_internas', 'costo_interno', 'margen', 'comision', 'caja')


def _limpiar_v7(obj):
    """Quita recursivamente las claves privadas (también dentro de repuestos o líneas)."""
    if isinstance(obj, dict):
        return {k: _limpiar_v7(v) for k, v in obj.items() if k not in _PRIVADOS_V7}
    if isinstance(obj, list):
        return [_limpiar_v7(v) for v in obj]
    return obj


def _publico_v7(payload, cotizacion=None):
    """Quita datos privados y agrega neto e IVA con el cálculo compartido v7."""
    if not isinstance(payload, dict):
        return payload
    data = _limpiar_v7(payload)
    try:
        total = int(data.get('total_clp') or 0)
    except (TypeError, ValueError):
        total = 0
    if total > 0 and 'neto' not in data:
        r = calcular_total(total, 0, 'ninguno', 0, 'total')
        data['neto'] = r['neto']
        data['iva'] = r['iva']
    if cotizacion is not None:
        data = _limpiar_v7(enriquecer_publico_v7(cotizacion, data))
    if isinstance(data.get('cotizacion'), dict):
        data['cotizacion'] = _publico_v7(data['cotizacion'], cotizacion)
    return data


_CACHE_PUBLICA = 'private, no-store, no-cache, must-revalidate'
_MSG_EMISION_PENDIENTE = (
    'El taller está actualizando esta cotización. '
    'En breve recibirás la versión nueva.'
)


def _respuesta_publica(payload, status_code=status.HTTP_200_OK):
    resp = Response(payload, status=status_code)
    resp['Cache-Control'] = _CACHE_PUBLICA
    return resp


_TALLER_RELATED = (
    'taller',
    'taller__usuario',
    'taller__direccion_fisica',
    'cotizacion_original',
    'cita_origen',
    'cita_origen__detalle',
    'conversation',
    'conversation__external_contact',
)


class CotizacionPublicaDetailView(views.APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [CotizacionPublicaThrottle]

    def get(self, request, token=None):
        cotizacion = (
            CotizacionCanal.objects.select_related(*_TALLER_RELATED)
            .filter(token=token)
            .first()
        )
        if cotizacion is None:
            return Response({'error': 'Cotización no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        marcar_cotizacion_expirada_si_corresponde(cotizacion)
        if cotizacion_publica_expirada(cotizacion):
            return _respuesta_publica(
                {
                    'error': 'Este enlace de cotización ha expirado',
                    'codigo': 'enlace_expirado',
                    'expirado': True,
                    'cotizacion': _publico_v7(serializar_cotizacion_publica(cotizacion, request), cotizacion),
                },
                status.HTTP_410_GONE,
            )
        marcar_visto(cotizacion)
        return _respuesta_publica(_publico_v7(serializar_cotizacion_publica(cotizacion, request), cotizacion))


class CotizacionPublicaAceptarView(views.APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [CotizacionPublicaThrottle]

    def post(self, request, token=None):
        cotizacion = (
            CotizacionCanal.objects.select_related(
                'taller',
                'taller__usuario',
                'taller__direccion_fisica',
                'creado_por',
                'cotizacion_original',
                'cita_origen',
                'cita_origen__detalle',
            )
            .filter(token=token)
            .first()
        )
        if cotizacion is None:
            return Response({'error': 'Cotización no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        marcar_cotizacion_expirada_si_corresponde(cotizacion)
        if cotizacion_publica_expirada(cotizacion):
            return Response(
                {'error': 'Este enlace de cotización ha expirado', 'codigo': 'enlace_expirado'},
                status=status.HTTP_410_GONE,
            )
        if emision_pendiente(cotizacion):
            return Response(
                {
                    'error': _MSG_EMISION_PENDIENTE,
                    'codigo': 'emision_pendiente',
                    'cotizacion': _publico_v7(serializar_cotizacion_publica(cotizacion, request), cotizacion),
                },
                status=status.HTTP_409_CONFLICT,
            )
        if cotizacion.estado != 'enviada':
            return Response(
                {
                    'message': 'Esta cotización ya fue respondida',
                    'estado': cotizacion.estado,
                    'cotizacion': _publico_v7(serializar_cotizacion_publica(cotizacion, request), cotizacion),
                },
                status=status.HTTP_200_OK,
            )
        body = request.data if isinstance(request.data, dict) else {}
        servicios_ids = body.get('servicios_ids') if 'servicios_ids' in body else None
        repuestos_ids = body.get('repuestos_ids') if 'repuestos_ids' in body else None
        seleccion_aplicada = None
        try:
            with transaction.atomic():
                if servicios_ids is not None or repuestos_ids is not None:
                    seleccion_aplicada = aplicar_aprobacion_parcial(
                        cotizacion,
                        servicios_ids=servicios_ids,
                        repuestos_ids=repuestos_ids,
                    )
                cotizacion, cita = aceptar_cotizacion_publica(cotizacion)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        on_cotizacion_respondida(cotizacion, 'aceptar', cita_id=cita.id if cita else None)
        data = _publico_v7(serializar_cotizacion_publica(cotizacion, request), cotizacion)
        if seleccion_aplicada and seleccion_aplicada.get('repuestos_quitados'):
            data['repuestos_quitados'] = seleccion_aplicada['repuestos_quitados']
            data['aviso_repuestos'] = seleccion_aplicada['aviso_repuestos']
            data['message'] = seleccion_aplicada['aviso_repuestos']
        if cita is not None and not cotizacion.es_cotizacion_adicional:
            data['cita_id'] = cita.id
            data['horario_por_confirmar'] = True
        elif cotizacion.es_cotizacion_adicional:
            data['horario_por_confirmar'] = False
        return Response(data)


class CotizacionPublicaRechazarView(views.APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [CotizacionPublicaThrottle]

    def post(self, request, token=None):
        cotizacion = (
            CotizacionCanal.objects.select_related(
                'taller',
                'taller__usuario',
                'taller__direccion_fisica',
            )
            .filter(token=token)
            .first()
        )
        if cotizacion is None:
            return Response({'error': 'Cotización no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        marcar_cotizacion_expirada_si_corresponde(cotizacion)
        if cotizacion_publica_expirada(cotizacion):
            return Response(
                {'error': 'Este enlace de cotización ha expirado', 'codigo': 'enlace_expirado'},
                status=status.HTTP_410_GONE,
            )
        if emision_pendiente(cotizacion):
            return Response(
                {
                    'error': _MSG_EMISION_PENDIENTE,
                    'codigo': 'emision_pendiente',
                    'cotizacion': _publico_v7(serializar_cotizacion_publica(cotizacion, request), cotizacion),
                },
                status=status.HTTP_409_CONFLICT,
            )
        if cotizacion.estado != 'enviada':
            return Response(
                {
                    'message': 'Esta cotización ya fue respondida',
                    'estado': cotizacion.estado,
                    'cotizacion': _publico_v7(serializar_cotizacion_publica(cotizacion, request), cotizacion),
                },
                status=status.HTTP_200_OK,
            )
        try:
            cotizacion = rechazar_cotizacion_publica(cotizacion)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        on_cotizacion_respondida(cotizacion, 'rechazar')
        return Response(_publico_v7(serializar_cotizacion_publica(cotizacion, request), cotizacion))


class CotizacionPublicaPdfView(views.APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [CotizacionPublicaThrottle]

    def get(self, request, token=None):
        cotizacion = (
            CotizacionCanal.objects.select_related(*_TALLER_RELATED)
            .filter(token=token)
            .first()
        )
        if cotizacion is None:
            return Response({'error': 'Cotización no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        marcar_cotizacion_expirada_si_corresponde(cotizacion)
        pdf_bytes = generar_pdf_cotizacion_publica(cotizacion, request)
        folio = (cotizacion.numero_publico or f'MM-{cotizacion.pk:06d}').strip()
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="Cotizacion-{folio}.pdf"'
        response['Cache-Control'] = _CACHE_PUBLICA
        return response


class CotizacionPublicaCalcularView(views.APIView):
    """Recalcula en vivo una selección parcial del cliente con calcular_total (sin sesión)."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [CotizacionPublicaThrottle]

    def post(self, request, token=None):
        cotizacion = (
            CotizacionCanal.objects.select_related(*_TALLER_RELATED)
            .filter(token=token)
            .first()
        )
        if cotizacion is None:
            return Response({'error': 'Cotización no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        if marcar_cotizacion_expirada_si_corresponde(cotizacion) and cotizacion.estado == 'expirada':
            return Response({'error': 'Este enlace de cotización ha expirado', 'codigo': 'enlace_expirado'}, status=status.HTTP_410_GONE)
        body = request.data if isinstance(request.data, dict) else {}
        servicios_ids = body.get('servicios_ids') if 'servicios_ids' in body else None
        repuestos_ids = body.get('repuestos_ids') if 'repuestos_ids' in body else None
        try:
            res = recalcular_seleccion_publica(cotizacion, servicios_ids=servicios_ids, repuestos_ids=repuestos_ids)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return _respuesta_publica(_limpiar_v7({
            'calculo': res['calculo'],
            'es_parcial': res['es_parcial'],
            'servicios_ids': res['servicios_ids'],
            'repuestos_ids': res['repuestos_ids'],
            'repuestos_quitados': res['repuestos_quitados'],
            'aviso_repuestos': res['aviso_repuestos'],
        }))


class CotizacionPublicaDisponibilidadView(views.APIView):
    """Horarios disponibles reales del taller para agendar desde el enlace público."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [CotizacionPublicaThrottle]

    def get(self, request, token=None):
        cotizacion = (
            CotizacionCanal.objects.select_related(*_TALLER_RELATED)
            .filter(token=token)
            .first()
        )
        if cotizacion is None:
            return Response({'error': 'Cotización no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        if marcar_cotizacion_expirada_si_corresponde(cotizacion) and cotizacion.estado == 'expirada':
            return Response({'error': 'Este enlace de cotización ha expirado', 'codigo': 'enlace_expirado'}, status=status.HTTP_410_GONE)
        return _respuesta_publica(_limpiar_v7(disponibilidad_publica_v7(cotizacion)))


class CotizacionPublicaAgendarView(views.APIView):
    """Confirma día y hora del taller desde el enlace público, sin dobles reservas."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [CotizacionPublicaThrottle]

    def post(self, request, token=None):
        cotizacion = (
            CotizacionCanal.objects.select_related(*_TALLER_RELATED)
            .filter(token=token)
            .first()
        )
        if cotizacion is None:
            return Response({'error': 'Cotización no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        if marcar_cotizacion_expirada_si_corresponde(cotizacion) and cotizacion.estado == 'expirada':
            return Response({'error': 'Este enlace de cotización ha expirado', 'codigo': 'enlace_expirado'}, status=status.HTTP_410_GONE)
        body = request.data if isinstance(request.data, dict) else {}
        try:
            cita = agendar_cotizacion_publica_v7(
                cotizacion,
                fecha_str=body.get('fecha', ''),
                hora_str=body.get('hora', ''),
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except PermissionError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
        except FileExistsError as exc:
            return Response({'error': str(exc), 'codigo': 'horario_ocupado'}, status=status.HTTP_409_CONFLICT)
        data = _publico_v7(serializar_cotizacion_publica(cotizacion, request), cotizacion)
        data['cita_id'] = cita.id
        return _respuesta_publica(data)
