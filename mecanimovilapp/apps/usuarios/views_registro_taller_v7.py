"""Registro del taller v7 en 4 pasos, con código de 6 dígitos por correo.

Reutiliza CodigoAccesoEmail y los helpers del ingreso por código. No cambia
login-codigo/*: estos endpoints son nuevos y solo crean cuenta si el correo no
tiene una. Quien registra queda como administrador (dueño del taller).
"""
import re
import secrets
from datetime import timedelta, time

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from .models import (
    CodigoAccesoEmail,
    HorarioProveedor,
    MiembroTaller,
    Taller,
    TallerDireccion,
    Usuario,
)
from .services.acceso_codigo import (
    OTP_MAX_ATTEMPTS,
    OTP_TTL_MINUTES,
    _hash_codigo,
    _verificar_hash,
    construir_payload_login_proveedor,
    enviar_correo_seguro,
    normalizar_email,
    obtener_ip_cliente,
    resolver_perfil_proveedor,
)
from .services.taller_contexto import resolver_contexto_taller

EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

# Precios referenciales con IVA incluido, tomados de la lámina de Diseño.
SERVICIOS_PREARMADOS = [
    {'clave': 'aceite', 'nombre': 'Cambio de aceite y filtro', 'categoria': 'Mantención', 'minutos': 45, 'mano_obra_con_iva': 23800,
     'repuestos': [{'nombre': 'Aceite sintético 5W-30', 'cantidad': 4, 'unidad': 'L', 'precio_con_iva': 8925}, {'nombre': 'Filtro de aceite', 'cantidad': 1, 'unidad': 'unidad', 'precio_con_iva': 11900}]},
    {'clave': 'pastillas', 'nombre': 'Cambio de pastillas delanteras', 'categoria': 'Frenos', 'minutos': 60, 'mano_obra_con_iva': 35700,
     'repuestos': [{'nombre': 'Pastillas de freno delanteras', 'cantidad': 1, 'unidad': 'juego', 'precio_con_iva': 47600}]},
    {'clave': 'escaner', 'nombre': 'Diagnóstico con escáner', 'categoria': 'Diagnóstico', 'minutos': 30, 'mano_obra_con_iva': 23800, 'repuestos': []},
    {'clave': 'bateria', 'nombre': 'Cambio de batería', 'categoria': 'Mantención', 'minutos': 30, 'mano_obra_con_iva': 15000, 'repuestos': []},
    {'clave': 'rotacion', 'nombre': 'Rotación de neumáticos', 'categoria': 'Mantención', 'minutos': 30, 'mano_obra_con_iva': 11900, 'repuestos': []},
    {'clave': 'alineacion', 'nombre': 'Alineación y balanceo', 'categoria': 'Mantención', 'minutos': 60, 'mano_obra_con_iva': 35700, 'repuestos': []},
]

HORARIO_PROPUESTO = [
    {'dias': [0, 1, 2, 3, 4], 'activo': True, 'hora_inicio': '09:00', 'hora_fin': '18:30'},
    {'dias': [5], 'activo': True, 'hora_inicio': '09:00', 'hora_fin': '13:00'},
    {'dias': [6], 'activo': False, 'hora_inicio': '09:00', 'hora_fin': '13:00'},
]


def _cuenta_existente(email):
    return Usuario.objects.filter(email__iexact=email).exists()


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def solicitar_codigo_registro(request):
    email = normalizar_email(request.data.get('email') or '')
    if not email or not EMAIL_RE.match(email):
        return Response({'email': ['Ingresa un correo electrónico válido.']}, status=status.HTTP_400_BAD_REQUEST)
    if _cuenta_existente(email):
        return Response({'cuenta_existente': True, 'detail': 'Este correo ya tiene una cuenta. Ingresa con tu código.'}, status=status.HTTP_409_CONFLICT)
    ttl = getattr(settings, 'OTP_TTL_MINUTES', OTP_TTL_MINUTES)
    codigo = f'{secrets.randbelow(1_000_000):06d}'
    salt = secrets.token_hex(16)
    with transaction.atomic():
        CodigoAccesoEmail.objects.filter(email=email, invalidado=False, usado_en__isnull=True).update(invalidado=True)
        CodigoAccesoEmail.objects.create(
            email=email,
            usuario=None,
            codigo_hash=_hash_codigo(codigo, salt),
            salt=salt,
            max_intentos=OTP_MAX_ATTEMPTS,
            expira_en=timezone.now() + timedelta(minutes=ttl),
            ip_solicitud=obtener_ip_cliente(request) or None,
        )
    enviar_correo_seguro(
        subject='Tu código para registrar tu taller en MecaniMóvil',
        message=(
            f'Tu código de 6 dígitos es: {codigo}\n\n'
            f'Este código vence en {ttl} minutos y es de un solo uso.\n'
            'Si no pediste registrar un taller, puedes ignorar este correo.\n\n'
            'Equipo MecaniMóvil'
        ),
        recipient_list=[email],
    )
    return Response({'cuenta_existente': False, 'expira_en_segundos': ttl * 60})


def _username(email):
    base = re.sub(r'[^a-zA-Z0-9]', '', email.split('@')[0]) or 'taller'
    if len(base) < 3:
        base = f'{base}123'
    base = base[:24]
    candidato = base
    i = 1
    while Usuario.objects.filter(username__iexact=candidato).exists():
        i += 1
        candidato = f'{base}{i}'
    return candidato


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def verificar_codigo_registro(request):
    email = normalizar_email(request.data.get('email') or '')
    codigo = str(request.data.get('codigo') or '').strip()
    if not email or not codigo.isdigit() or len(codigo) != 6:
        return Response({'detail': 'Ingresa un correo válido y un código de 6 dígitos.'}, status=status.HTTP_400_BAD_REQUEST)
    if _cuenta_existente(email):
        return Response({'cuenta_existente': True, 'detail': 'Este correo ya tiene una cuenta. Ingresa con tu código.'}, status=status.HTTP_409_CONFLICT)
    error = {'detail': 'Código inválido o expirado. Solicita uno nuevo.'}
    with transaction.atomic():
        registro = (
            CodigoAccesoEmail.objects.select_for_update()
            .filter(email=email, usuario__isnull=True, invalidado=False, usado_en__isnull=True)
            .order_by('-creado_en')
            .first()
        )
        if registro is None or timezone.now() >= registro.expira_en or registro.intentos >= registro.max_intentos:
            if registro is not None:
                registro.invalidado = True
                registro.save(update_fields=['invalidado'])
            return Response(error, status=status.HTTP_400_BAD_REQUEST)
        if not _verificar_hash(codigo, registro.salt, registro.codigo_hash):
            registro.intentos += 1
            if registro.intentos >= registro.max_intentos:
                registro.invalidado = True
            registro.save(update_fields=['intentos', 'invalidado'])
            return Response(error, status=status.HTTP_400_BAD_REQUEST)
        registro.usado_en = timezone.now()
        registro.invalidado = True
        registro.save(update_fields=['usado_en', 'invalidado'])
        user = Usuario(username=_username(email), email=email, es_mecanico=True)
        user.set_unusable_password()
        user.save()
        taller = Taller.objects.create(usuario=user, nombre='', onboarding_completado=False, onboarding_iniciado=True)
        MiembroTaller.objects.get_or_create(taller=taller, usuario=user, defaults={'rol': 'mandante', 'activo': True})
    perfil = resolver_perfil_proveedor(user)
    payload = construir_payload_login_proveedor(user, perfil, request=request)
    payload['rol_taller'] = 'mandante'
    payload['registro_pendiente'] = True
    return Response(payload, status=status.HTTP_201_CREATED)


def _taller_admin(request):
    taller, miembro, rol = resolver_contexto_taller(request.user)
    if taller is None or rol != 'mandante' or taller.usuario_id != request.user.id:
        return None, Response({'detail': 'Solo el administrador del taller puede completar el registro.'}, status=status.HTTP_403_FORBIDDEN)
    return taller, None


def _hora(valor):
    h, m = str(valor).split(':')
    return time(int(h), int(m))


def estado_registro(taller):
    from mecanimovilapp.apps.servicios.models import OfertaServicio
    direccion = TallerDireccion.objects.filter(taller=taller).first()
    horarios = list(HorarioProveedor.objects.filter(taller=taller, miembro_taller__isnull=True).order_by('dia_semana'))
    return {
        'nombre': taller.nombre or '',
        'telefono': taller.telefono or '',
        'email': taller.usuario.email if taller.usuario_id else '',
        'direccion': None if direccion is None else {
            'calle': direccion.calle, 'numero': direccion.numero, 'comuna': direccion.comuna,
            'ciudad': direccion.ciudad, 'region': direccion.region,
        },
        'horarios': [
            {'dia_semana': h.dia_semana, 'activo': h.activo, 'hora_inicio': h.hora_inicio.strftime('%H:%M'), 'hora_fin': h.hora_fin.strftime('%H:%M')}
            for h in horarios
        ],
        'horario_propuesto': HORARIO_PROPUESTO,
        'servicios_prearmados': SERVICIOS_PREARMADOS,
        'servicios_activos': OfertaServicio.objects.filter(taller=taller, disponible=True).count(),
        'completado': bool(taller.onboarding_completado),
    }


@api_view(['GET', 'PATCH'])
@permission_classes([permissions.IsAuthenticated])
def registro_taller(request):
    taller, error = _taller_admin(request)
    if error:
        return error
    if request.method == 'PATCH':
        data = request.data
        try:
            with transaction.atomic():
                if 'nombre' in data:
                    nombre = str(data.get('nombre') or '').strip()
                    if len(nombre) < 2:
                        raise ValueError('Escribe el nombre del taller.')
                    taller.nombre = nombre[:255]
                if 'telefono' in data:
                    digitos = re.sub(r'\D', '', str(data.get('telefono') or ''))
                    if digitos.startswith('56') and len(digitos) == 11:
                        digitos = digitos[2:]
                    if len(digitos) != 9:
                        raise ValueError('El teléfono debe tener 9 dígitos después de +56.')
                    taller.telefono = f'+56{digitos}'
                taller.save()
                if any(k in data for k in ('calle', 'comuna', 'ciudad')):
                    calle = str(data.get('calle') or '').strip()
                    comuna = str(data.get('comuna') or '').strip()
                    if not calle or not comuna:
                        raise ValueError('Escribe la calle y la comuna.')
                    TallerDireccion.objects.update_or_create(
                        taller=taller,
                        defaults={
                            'calle': calle[:255],
                            'numero': str(data.get('numero') or '').strip()[:20],
                            'comuna': comuna[:100],
                            'ciudad': str(data.get('ciudad') or 'Santiago').strip()[:100],
                            'region': str(data.get('region') or 'Región Metropolitana de Santiago').strip()[:100],
                        },
                    )
                if 'horarios' in data:
                    horarios = data.get('horarios') or []
                    if not isinstance(horarios, list):
                        raise ValueError('Horario inválido.')
                    for h in horarios:
                        dia = int(h.get('dia_semana'))
                        if dia < 0 or dia > 6:
                            raise ValueError('Día inválido.')
                        HorarioProveedor.objects.update_or_create(
                            taller=taller, miembro_taller=None, dia_semana=dia,
                            defaults={
                                'activo': bool(h.get('activo', True)),
                                'hora_inicio': _hora(h.get('hora_inicio') or '09:00'),
                                'hora_fin': _hora(h.get('hora_fin') or '18:30'),
                            },
                        )
        except (ValueError, TypeError, AttributeError) as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(estado_registro(taller))


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def completar_registro_taller(request):
    """Paso 4: activa los servicios prearmados elegidos y marca el registro completo."""
    from mecanimovilapp.apps.servicios.models import CategoriaServicio, OfertaServicio, Servicio
    from mecanimovilapp.apps.servicios.views_lista_precios_v7 import _aplicar

    taller, error = _taller_admin(request)
    if error:
        return error
    if not (taller.nombre or '').strip():
        return Response({'detail': 'Falta el nombre del taller.'}, status=status.HTTP_400_BAD_REQUEST)
    claves = request.data.get('servicios') or []
    if not isinstance(claves, list):
        return Response({'detail': 'Servicios inválidos.'}, status=status.HTTP_400_BAD_REQUEST)
    elegidos = [s for s in SERVICIOS_PREARMADOS if s['clave'] in claves]
    with transaction.atomic():
        for s in elegidos:
            if OfertaServicio.objects.filter(taller=taller, servicio__nombre__iexact=s['nombre']).exists():
                continue
            servicio = Servicio.objects.filter(nombre__iexact=s['nombre']).first() or Servicio.objects.create(nombre=s['nombre'])
            oferta = OfertaServicio(tipo_proveedor='taller', taller=taller, servicio=servicio, precio_con_repuestos=0, precio_sin_repuestos=0)
            _aplicar(oferta, {
                'mano_obra_con_iva': s['mano_obra_con_iva'],
                'repuestos': s['repuestos'],
                'duracion_minutos': s['minutos'],
                'activo': True,
            }, creando=True)
            oferta.save()
            cat = CategoriaServicio.objects.filter(nombre__iexact=s['categoria']).first()
            if cat is not None:
                servicio.categorias.add(cat)
        if not HorarioProveedor.objects.filter(taller=taller, miembro_taller__isnull=True).exists():
            for bloque in HORARIO_PROPUESTO:
                for dia in bloque['dias']:
                    HorarioProveedor.objects.create(
                        taller=taller, dia_semana=dia, activo=bloque['activo'],
                        hora_inicio=_hora(bloque['hora_inicio']), hora_fin=_hora(bloque['hora_fin']),
                    )
        taller.onboarding_completado = True
        taller.save(update_fields=['onboarding_completado'])
    return Response(estado_registro(taller))
