"""
Servicio de invitaciones por correo para integrantes del equipo de un taller.

Extiende el modelo existente MiembroTaller (no crea un sistema paralelo):
- Solo el mandante (dueño) o un supervisor con permiso 'mecanicos' pueden invitar.
- Un supervisor solo puede invitar mecánicos, nunca otro supervisor ni al dueño.
- El token es de alta entropía, se guarda con hash HMAC-SHA256, expira y es de un solo uso.
- Evita duplicados e invitaciones a cuentas que pertenecen a otro taller.
- Al aceptar vincula una cuenta existente o crea una nueva y crea el MiembroTaller.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from mecanimovilapp.apps.usuarios.models import (
    InvitacionMiembroTaller,
    MiembroTaller,
    PERMISOS_SUPERVISOR_KEYS,
    Taller,
    Usuario,
)
from mecanimovilapp.apps.usuarios.services.acceso_codigo import (
    construir_payload_login_proveedor,
    enviar_correo_seguro,
    normalizar_email,
    resolver_perfil_proveedor,
)
from mecanimovilapp.apps.usuarios.services.taller_contexto import resolver_contexto_taller

INVITACION_TTL_DIAS = getattr(settings, 'INVITACION_EQUIPO_TTL_DIAS', 7)


def hash_token_invitacion(raw_token: str) -> str:
    key = (settings.SECRET_KEY or 'mecanimovil').encode('utf-8')
    return hmac.new(key, (raw_token or '').encode('utf-8'), hashlib.sha256).hexdigest()


def generar_enlace_invitacion(raw_token: str) -> str:
    base = getattr(
        settings,
        'APP_PROVEEDORES_INVITE_BASE_URL',
        'mecanimovilappproveedores://aceptar-invitacion',
    )
    sep = '&' if '?' in base else '?'
    return f'{base}{sep}{urlencode({"token": raw_token})}'


def sanear_permisos_invitacion(rol: str, permisos) -> dict:
    if rol != 'supervisor':
        return {}
    if not isinstance(permisos, dict) or not permisos:
        return {clave: True for clave in PERMISOS_SUPERVISOR_KEYS}
    return {clave: bool(permisos.get(clave, False)) for clave in PERMISOS_SUPERVISOR_KEYS}


def verificar_permiso_invitar(user, rol_objetivo: str = 'mecanico'):
    """
    Devuelve (taller, miembro, rol_actor) o lanza PermissionDenied.
    - mandante: puede invitar mecanico o supervisor.
    - supervisor con permiso 'mecanicos': solo puede invitar mecanico.
    - mecanico / otros: prohibido.
    """
    taller, miembro, rol_actor = resolver_contexto_taller(user)
    if taller is None:
        raise PermissionDenied('Debes pertenecer a un taller para gestionar invitaciones.')
    if rol_actor == 'mecanico':
        raise PermissionDenied('Los mecánicos no pueden gestionar invitaciones del equipo.')
    if rol_actor == 'supervisor':
        if not (miembro and miembro.tiene_permiso('mecanicos')):
            raise PermissionDenied('No tienes permiso para gestionar el equipo ni invitaciones.')
        if rol_objetivo != 'mecanico':
            raise PermissionDenied('Solo el dueño del taller puede invitar o gestionar a un supervisor.')
    return taller, miembro, rol_actor


def _validar_email_disponible_para_taller(email: str, taller: Taller, rol: str):
    """Evita duplicados dentro del mismo taller y conflictos con otros talleres."""
    # ¿Ya es dueño de algún taller?
    taller_dueno = Taller.objects.filter(usuario__email__iexact=email).first()
    if taller_dueno is not None:
        if taller_dueno.id == taller.id:
            raise ValidationError({'email': 'Este correo ya pertenece al dueño de este taller.'})
        raise ValidationError({'email': 'Este correo ya pertenece a otro taller.'})

    # ¿Ya es miembro de algún taller?
    miembro_existente = (
        MiembroTaller.objects
        .filter(usuario__email__iexact=email)
        .select_related('taller')
        .first()
    )
    if miembro_existente is not None:
        if miembro_existente.taller_id == taller.id:
            raise ValidationError({'email': 'Esta persona ya forma parte del equipo de este taller.'})
        raise ValidationError({'email': 'Este correo ya pertenece al equipo de otro taller.'})

    # ¿Ya existe invitación pendiente vigente en este taller?
    ahora = timezone.now()
    if InvitacionMiembroTaller.objects.filter(
        taller=taller,
        email__iexact=email,
        estado='pendiente',
        expira_en__gt=ahora,
    ).exists():
        raise ValidationError({'email': 'Ya existe una invitación pendiente para este correo.'})

    # Si es supervisor, verificar unicidad (1 supervisor por taller)
    if rol == 'supervisor':
        if MiembroTaller.objects.filter(taller=taller, rol='supervisor').exists():
            raise ValidationError({'rol': 'El taller ya tiene un supervisor asignado.'})
        if InvitacionMiembroTaller.objects.filter(
            taller=taller,
            rol='supervisor',
            estado='pendiente',
            expira_en__gt=ahora,
        ).exists():
            raise ValidationError({'rol': 'Ya existe una invitación pendiente para supervisor.'})


def _enviar_correo_invitacion(invitacion: InvitacionMiembroTaller, raw_token: str) -> bool:
    enlace = generar_enlace_invitacion(raw_token)
    rol_label = 'Supervisor' if invitacion.rol == 'supervisor' else 'Mecánico'
    saludo = f'Hola {invitacion.nombre},' if invitacion.nombre else 'Hola,'
    return enviar_correo_seguro(
        subject=f'Te invitaron a unirte a {invitacion.taller.nombre} en MecaniMóvil',
        message=(
            f'{saludo}\n\n'
            f'{invitacion.taller.nombre} te invitó a unirte a su equipo como {rol_label}.\n\n'
            f'Abre este enlace desde la app de MecaniMóvil Proveedores para aceptar:\n'
            f'{enlace}\n\n'
            f'Esta invitación vence en {INVITACION_TTL_DIAS} días y es de un solo uso.\n\n'
            'Equipo MecaniMóvil'
        ),
        recipient_list=[invitacion.email],
    )


def crear_invitacion(
    *,
    actor: Usuario,
    email_raw: str,
    nombre: str = '',
    rol: str = 'mecanico',
    permisos=None,
    especialidades=None,
    modalidad_tecnico: str = 'en_taller',
) -> tuple[InvitacionMiembroTaller, str, bool]:
    if rol not in ('mecanico', 'supervisor'):
        raise ValidationError({'rol': 'Rol inválido. Usa mecanico o supervisor.'})

    taller, _miembro, _rol_actor = verificar_permiso_invitar(actor, rol_objetivo=rol)
    email = normalizar_email(email_raw)
    if not email:
        raise ValidationError({'email': 'Ingresa un correo electrónico válido.'})

    _validar_email_disponible_para_taller(email, taller, rol)

    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_token_invitacion(raw_token)
    permisos_saneados = sanear_permisos_invitacion(rol, permisos)
    expira_en = timezone.now() + timedelta(days=INVITACION_TTL_DIAS)

    with transaction.atomic():
        # Marcar como expiradas invitaciones pendientes vencidas previas para el mismo correo+taller
        InvitacionMiembroTaller.objects.filter(
            taller=taller,
            email__iexact=email,
            estado='pendiente',
            expira_en__lte=timezone.now(),
        ).update(estado='expirada')

        invitacion = InvitacionMiembroTaller.objects.create(
            taller=taller,
            invitado_por=actor,
            email=email,
            nombre=(nombre or '').strip(),
            rol=rol,
            permisos=permisos_saneados,
            modalidad_tecnico=modalidad_tecnico or 'en_taller',
            token_hash=token_hash,
            estado='pendiente',
            expira_en=expira_en,
        )
        if especialidades:
            invitacion.especialidades.set(especialidades)

    correo_enviado = _enviar_correo_invitacion(invitacion, raw_token)
    return invitacion, raw_token, correo_enviado


def reenviar_invitacion(invitacion: InvitacionMiembroTaller, actor: Usuario) -> tuple[InvitacionMiembroTaller, str, bool]:
    taller, _miembro, _rol_actor = verificar_permiso_invitar(actor, rol_objetivo=invitacion.rol)
    if invitacion.taller_id != taller.id:
        raise PermissionDenied('No tienes acceso a esta invitación.')
    if invitacion.estado != 'pendiente':
        raise ValidationError({'estado': 'Solo se pueden reenviar invitaciones pendientes.'})

    raw_token = secrets.token_urlsafe(32)
    invitacion.token_hash = hash_token_invitacion(raw_token)
    invitacion.expira_en = timezone.now() + timedelta(days=INVITACION_TTL_DIAS)
    invitacion.reenvios = (invitacion.reenvios or 0) + 1
    invitacion.save(update_fields=['token_hash', 'expira_en', 'reenvios', 'fecha_actualizacion'])

    correo_enviado = _enviar_correo_invitacion(invitacion, raw_token)
    return invitacion, raw_token, correo_enviado


def revocar_invitacion(invitacion: InvitacionMiembroTaller, actor: Usuario) -> InvitacionMiembroTaller:
    taller, _miembro, _rol_actor = verificar_permiso_invitar(actor, rol_objetivo=invitacion.rol)
    if invitacion.taller_id != taller.id:
        raise PermissionDenied('No tienes acceso a esta invitación.')
    if invitacion.estado == 'aceptada':
        raise ValidationError({'estado': 'No se puede revocar una invitación que ya fue aceptada.'})
    if invitacion.estado != 'revocada':
        invitacion.estado = 'revocada'
        invitacion.save(update_fields=['estado', 'fecha_actualizacion'])
    return invitacion


def validar_token_invitacion(raw_token: str) -> dict:
    token = (raw_token or '').strip()
    if not token:
        raise ValidationError({'token': 'Token de invitación requerido.'})

    inv = (
        InvitacionMiembroTaller.objects
        .select_related('taller', 'taller__usuario')
        .filter(token_hash=hash_token_invitacion(token))
        .first()
    )
    if inv is None or inv.estado != 'pendiente':
        raise ValidationError({'token': 'La invitación no es válida o ya fue utilizada.'})

    if inv.esta_expirada:
        inv.estado = 'expirada'
        inv.save(update_fields=['estado', 'fecha_actualizacion'])
        raise ValidationError({'token': 'La invitación expiró. Pide al taller que la reenvíe.'})

    usuario_existente = Usuario.objects.filter(email__iexact=inv.email).exists()
    admin_user = inv.taller.usuario
    admin_nombre = f'{admin_user.first_name} {admin_user.last_name}'.strip() or admin_user.username

    return {
        'valid': True,
        'taller_id': inv.taller_id,
        'taller_nombre': inv.taller.nombre,
        'taller_telefono': inv.taller.telefono or '',
        'administrador_nombre': admin_nombre,
        'email': inv.email,
        'nombre': inv.nombre,
        'rol': inv.rol,
        'rol_display': inv.get_rol_display(),
        'permisos': inv.permisos if inv.rol == 'supervisor' else {},
        'requiere_crear_cuenta': not usuario_existente,
        'expira_en': inv.expira_en.isoformat(),
    }


def _generar_username_unico(email: str) -> str:
    base = (email.split('@')[0] or 'equipo').lower()
    base = ''.join(ch for ch in base if ch.isalnum() or ch in ('_', '.'))[:24] or 'equipo'
    candidato = base
    while Usuario.objects.filter(username=candidato).exists():
        candidato = f'{base}_{secrets.token_hex(3)}'
    return candidato


def aceptar_invitacion(
    *,
    raw_token: str,
    nombre: str = '',
    password: str = '',
    request=None,
) -> dict:
    token = (raw_token or '').strip()
    if not token:
        raise ValidationError({'token': 'Token de invitación requerido.'})

    ahora = timezone.now()
    with transaction.atomic():
        inv = (
            InvitacionMiembroTaller.objects
            .select_for_update(of=('self',))
            .select_related('taller')
            .filter(token_hash=hash_token_invitacion(token))
            .first()
        )
        if inv is None or inv.estado != 'pendiente':
            raise ValidationError({'token': 'La invitación no es válida o ya fue utilizada.'})

        if ahora >= inv.expira_en:
            inv.estado = 'expirada'
            inv.save(update_fields=['estado', 'fecha_actualizacion'])
            raise ValidationError({'token': 'La invitación expiró. Pide al taller que la reenvíe.'})

        # Verificar unicidad de supervisor antes de crear
        if inv.rol == 'supervisor' and MiembroTaller.objects.filter(
            taller=inv.taller, rol='supervisor'
        ).exists():
            raise ValidationError({'rol': 'El taller ya tiene un supervisor asignado.'})

        usuario = Usuario.objects.filter(email__iexact=inv.email).order_by('id').first()
        if usuario is not None:
            # Vincular una cuenta existente exige que quien acepta haya iniciado sesión
            # con esa misma cuenta. Tener el enlace no basta para obtener su sesión.
            actor = getattr(request, 'user', None) if request is not None else None
            if actor is None or not getattr(actor, 'is_authenticated', False):
                raise PermissionDenied(
                    'Este correo ya tiene una cuenta. Inicia sesión con ella y vuelve a abrir la invitación para aceptarla.'
                )
            if actor.pk != usuario.pk or normalizar_email(actor.email) != normalizar_email(inv.email):
                raise PermissionDenied(
                    'Esta invitación es para otro correo. Inicia sesión con la cuenta de ese correo para aceptarla.'
                )
        nombre_final = (nombre or '').strip() or inv.nombre or inv.email.split('@')[0]

        if usuario is not None:
            if usuario.deleted_at is not None or not usuario.is_active:
                raise PermissionDenied('Esta cuenta fue eliminada o está inactiva.')

            taller_dueno = Taller.objects.filter(usuario=usuario).first()
            if taller_dueno is not None:
                if taller_dueno.id == inv.taller_id:
                    raise ValidationError({'email': 'Esta cuenta ya es dueña de este taller.'})
                raise ValidationError({'email': 'Esta cuenta ya pertenece a otro taller.'})

            miembro_previo = MiembroTaller.objects.filter(usuario=usuario).first()
            if miembro_previo is not None:
                if miembro_previo.taller_id == inv.taller_id:
                    raise ValidationError({'email': 'Esta cuenta ya es miembro de este taller.'})
                raise ValidationError({'email': 'Esta cuenta ya pertenece a otro taller.'})

            campos_act = []
            if not usuario.es_mecanico:
                usuario.es_mecanico = True
                campos_act.append('es_mecanico')
            if not usuario.first_name and nombre_final:
                partes = nombre_final.split(' ', 1)
                usuario.first_name = partes[0]
                usuario.last_name = partes[1] if len(partes) > 1 else ''
                campos_act.extend(['first_name', 'last_name'])
            if campos_act:
                usuario.save(update_fields=campos_act)
        else:
            partes = nombre_final.split(' ', 1)
            usuario = Usuario(
                username=_generar_username_unico(inv.email),
                email=inv.email,
                first_name=partes[0] if partes else '',
                last_name=partes[1] if len(partes) > 1 else '',
                es_mecanico=True,
                is_active=True,
            )
            if password:
                usuario.set_password(password)
            else:
                usuario.set_unusable_password()
            usuario.save()

        miembro = MiembroTaller.objects.create(
            taller=inv.taller,
            usuario=usuario,
            rol=inv.rol,
            nombre=nombre_final,
            modalidad_tecnico=inv.modalidad_tecnico or 'en_taller',
            activo=True,
            permisos=sanear_permisos_invitacion(inv.rol, inv.permisos),
        )
        especialidades_ids = list(inv.especialidades.values_list('id', flat=True))
        if especialidades_ids:
            miembro.especialidades.set(especialidades_ids)

        inv.estado = 'aceptada'
        inv.aceptada_en = ahora
        inv.miembro_resultante = miembro
        inv.save(update_fields=['estado', 'aceptada_en', 'miembro_resultante', 'fecha_actualizacion'])

    perfil = resolver_perfil_proveedor(usuario)
    payload = construir_payload_login_proveedor(usuario, perfil, request=request)
    admin_user = inv.taller.usuario
    admin_nombre = f'{admin_user.first_name} {admin_user.last_name}'.strip() or admin_user.username
    payload['taller'] = {
        'id': inv.taller_id,
        'nombre': inv.taller.nombre,
        'telefono': inv.taller.telefono or '',
        'administrador_nombre': admin_nombre,
    }
    payload['miembro_id'] = miembro.id
    return payload
