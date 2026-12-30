"""
Endpoints de ingreso con código por correo (OTP) e invitaciones del equipo del taller.
"""
from __future__ import annotations

from django.core.validators import validate_email
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from .models import InvitacionMiembroTaller
from .serializers import CrearInvitacionMiembroSerializer, InvitacionMiembroTallerSerializer
from .services.acceso_codigo import (
    RateLimitExceeded,
    obtener_ip_cliente,
    solicitar_codigo_acceso,
    verificar_codigo_acceso,
)
from .services.invitaciones_equipo import (
    aceptar_invitacion,
    crear_invitacion,
    reenviar_invitacion,
    revocar_invitacion,
    validar_token_invitacion,
    verificar_permiso_invitar,
)
from .services.taller_contexto import resolver_contexto_taller


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def solicitar_codigo_proveedor(request):
    """
    POST /api/usuarios/login-codigo/solicitar/
    Body: { "email": "persona@example.com" }
    Siempre responde 200 con el mismo mensaje exista o no la cuenta (anti-enumeración).
    """
    email = (request.data.get('email') or '').strip()
    if not email:
        return Response({'email': ['Ingresa tu correo electrónico.']}, status=status.HTTP_400_BAD_REQUEST)
    try:
        validate_email(email)
    except DjangoValidationError:
        return Response({'email': ['Ingresa un correo electrónico válido.']}, status=status.HTTP_400_BAD_REQUEST)

    ip = obtener_ip_cliente(request)
    try:
        data = solicitar_codigo_acceso(email, ip_address=ip)
    except RateLimitExceeded as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
    return Response(data, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def verificar_codigo_proveedor(request):
    """
    POST /api/usuarios/login-codigo/verificar/
    Body: { "email": "persona@example.com", "codigo": "123456" }
    Devuelve el mismo payload de token y user que login_proveedor.
    """
    email = (request.data.get('email') or '').strip()
    codigo = (request.data.get('codigo') or '').strip()
    code, payload = verificar_codigo_acceso(email, codigo, request=request)
    return Response(payload, status=code)


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def validar_invitacion_equipo(request):
    """
    POST /api/usuarios/invitaciones/validar/
    Body: { "token": "..." }
    """
    token = request.data.get('token') or ''
    data = validar_token_invitacion(token)
    return Response(data, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def aceptar_invitacion_equipo(request):
    """
    POST /api/usuarios/invitaciones/aceptar/
    Body: { "token": "...", "nombre": "...", "password": "..." (opcional) }
    """
    token = request.data.get('token') or ''
    nombre = request.data.get('nombre') or ''
    password = request.data.get('password') or ''
    payload = aceptar_invitacion(
        raw_token=token,
        nombre=nombre,
        password=password,
        request=request,
    )
    return Response(payload, status=status.HTTP_200_OK)


class InvitacionMiembroTallerViewSet(viewsets.GenericViewSet):
    """
    Gestión de invitaciones por correo del equipo del taller.
    - GET /api/usuarios/taller/invitaciones/
    - POST /api/usuarios/taller/invitaciones/
    - POST /api/usuarios/taller/invitaciones/{id}/reenviar/
    - POST /api/usuarios/taller/invitaciones/{id}/revocar/
    """
    serializer_class = InvitacionMiembroTallerSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        taller, miembro, rol = resolver_contexto_taller(self.request.user)
        if taller is None or rol == 'mecanico':
            return InvitacionMiembroTaller.objects.none()
        if rol == 'supervisor' and not (miembro and miembro.tiene_permiso('mecanicos')):
            return InvitacionMiembroTaller.objects.none()
        qs = (
            InvitacionMiembroTaller.objects
            .filter(taller=taller)
            .select_related('invitado_por')
            .prefetch_related('especialidades')
        )
        if rol == 'supervisor':
            qs = qs.filter(rol='mecanico')
        estado = self.request.query_params.get('estado')
        if estado:
            qs = qs.filter(estado=estado)
        return qs

    def list(self, request):
        verificar_permiso_invitar(request.user, rol_objetivo='mecanico')
        qs = self.get_queryset()
        ser = self.get_serializer(qs, many=True)
        return Response(ser.data)

    def create(self, request):
        ser = CrearInvitacionMiembroSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        inv, _raw_token, correo_enviado = crear_invitacion(
            actor=request.user,
            email_raw=data['email'],
            nombre=data.get('nombre', ''),
            rol=data.get('rol', 'mecanico'),
            permisos=data.get('permisos'),
            especialidades=data.get('especialidades'),
            modalidad_tecnico=data.get('modalidad_tecnico', 'en_taller'),
        )
        out = self.get_serializer(inv).data
        out['correo_enviado'] = correo_enviado
        return Response(out, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='reenviar')
    def reenviar(self, request, pk=None):
        verificar_permiso_invitar(request.user, rol_objetivo='mecanico')
        inv = self.get_object()
        inv, _raw_token, correo_enviado = reenviar_invitacion(inv, request.user)
        out = self.get_serializer(inv).data
        out['correo_enviado'] = correo_enviado
        return Response(out, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='revocar')
    def revocar(self, request, pk=None):
        verificar_permiso_invitar(request.user, rol_objetivo='mecanico')
        inv = self.get_object()
        inv = revocar_invitacion(inv, request.user)
        return Response(self.get_serializer(inv).data, status=status.HTTP_200_OK)
