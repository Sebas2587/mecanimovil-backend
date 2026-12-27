"""Herramientas tipadas (Gemini Function Calling nativo) del Agente del taller v2.

Separación estricta:
- LECTURAS AUTÓNOMAS: se ejecutan solas sin pedir permiso y devuelven datos reales del taller.
- ACCIONES CON EFECTO: nunca escriben ni envían nada directamente; devuelven una propuesta
  validada con detalle de permiso y token de confirmación. Solo se ejecutan tras aprobación explícita.
"""
from __future__ import annotations

import logging
import re
import time
import unicodedata
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from mecanimovilapp.apps.usuarios.services.taller_contexto import usuario_puede

logger = logging.getLogger(__name__)

_MAX_REPUESTOS = 8
_PRECIO_MIN = 500
_PRECIO_MAX = 20_000_000
_SEGUNDOS_BUSQUEDA = 45
_MARCA_REGLAS_INICIO = '[REGLAS_OPERATIVAS_TALLER]'
_MARCA_REGLAS_FIN = '[/REGLAS_OPERATIVAS_TALLER]'

_ESTADOS_ORDEN_ABIERTOS = {
    'pendiente',
    'pago_validado',
    'confirmado',
    'pendiente_aceptacion_proveedor',
    'aceptada_por_proveedor',
    'checklist_en_progreso',
    'checklist_completado',
    'en_proceso',
    'pendiente_firma_cliente',
    'solicitud_cancelacion',
}

_ESTADOS_COTIZACION_ABIERTOS = {'borrador', 'enviada'}

HERRAMIENTAS_LECTURA = {
    'buscar_clientes': 'Busqué clientes del taller',
    'servicios_pendientes_cliente': 'Revisé órdenes, citas y cotizaciones del cliente',
    'listar_y_clasificar_servicios': 'Consulté y clasifiqué los servicios del taller',
    'buscar_catalogo_servicios': 'Busqué en el catálogo de servicios',
    'buscar_vehiculo': 'Busqué marca y modelo de vehículo',
    'buscar_precios_mercado': 'Consulté precios de repuestos y referencias',
    'consultar_operacion_taller': 'Revisé la operación del taller',
    'leer_memoria_taller': 'Leí las reglas y memoria del taller',
    'guardar_regla_taller': 'Guardé una regla operativa del taller',
}

HERRAMIENTAS_PROPUESTA = {
    'proponer_servicio': 'Preparé permiso para cambiar un servicio',
    'proponer_enviar_mensaje_cliente': 'Preparé permiso para escribirle a un cliente',
    'proponer_gestionar_caso': 'Preparé permiso para gestionar un caso del taller',
    'preparar_borrador_cotizacion': 'Armé un borrador de cotización',
}

FUNCTION_DECLARATIONS: list[dict[str, Any]] = [
    {
        'name': 'buscar_clientes',
        'description': (
            'Busca clientes del taller por nombre, teléfono, correo o patente en órdenes, '
            'citas personales, cotizaciones y chats (WhatsApp, Instagram, Messenger, App).'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'query': {
                    'type': 'STRING',
                    'description': 'Nombre, apellido, teléfono, correo o patente a buscar.',
                },
            },
            'required': ['query'],
        },
    },
    {
        'name': 'servicios_pendientes_cliente',
        'description': (
            'Obtiene TODAS las órdenes, citas personales y cotizaciones de un cliente '
            '(pendientes, en curso y recientes), con estado, servicio, vehículo, fecha y monto.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'cliente_query': {'type': 'STRING', 'description': 'Nombre o correo del cliente.'},
                'telefono': {'type': 'STRING', 'description': 'Teléfono del cliente (opcional).'},
                'patente': {'type': 'STRING', 'description': 'Patente del vehículo (opcional).'},
            },
        },
    },
    {
        'name': 'listar_y_clasificar_servicios',
        'description': (
            'Lista los servicios (OfertaServicio) configurados del taller con su categoría, '
            'estado (en línea / pausado), marca, modelo, mano de obra, repuestos y precio publicado, '
            'más un resumen clasificado por categoría y conteos exactos.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'solo_activos': {'type': 'BOOLEAN', 'description': 'True para listar solo servicios en línea.'},
                'categoria': {'type': 'STRING', 'description': 'Filtro opcional por nombre de categoría.'},
                'busqueda': {'type': 'STRING', 'description': 'Filtro opcional por nombre de servicio, marca o modelo.'},
            },
        },
    },
    {
        'name': 'buscar_catalogo_servicios',
        'description': 'Busca servicios y categorías disponibles en el catálogo global para crear ofertas.',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'query': {'type': 'STRING', 'description': 'Texto a buscar (ej. pastillas de freno, cambio de aceite).'},
                'categoria': {'type': 'STRING', 'description': 'Nombre opcional de categoría para filtrar.'},
            },
            'required': ['query'],
        },
    },
    {
        'name': 'buscar_vehiculo',
        'description': 'Busca IDs reales de MarcaVehiculo y Modelo para asociar a un servicio.',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'marca': {'type': 'STRING', 'description': 'Nombre de la marca (ej. Toyota, Suzuki).'},
                'modelo': {'type': 'STRING', 'description': 'Nombre del modelo opcional (ej. Yaris, Swift).'},
            },
        },
    },
    {
        'name': 'buscar_precios_mercado',
        'description': (
            'Consulta precios históricos del taller y precios reales en internet para repuestos '
            'de un vehículo de referencia. Nunca inventa precios si la búsqueda no está disponible.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'repuestos': {'type': 'ARRAY', 'items': {'type': 'STRING'}, 'description': 'Nombres de repuestos.'},
                'marca': {'type': 'STRING', 'description': 'Marca del vehículo de referencia.'},
                'modelo': {'type': 'STRING', 'description': 'Modelo del vehículo de referencia.'},
                'anio': {'type': 'INTEGER', 'description': 'Año del vehículo (opcional).'},
                'servicio': {'type': 'STRING', 'description': 'Nombre del servicio (opcional).'},
            },
            'required': ['repuestos', 'marca', 'modelo'],
        },
    },
    {
        'name': 'consultar_operacion_taller',
        'description': (
            'Consulta la operación real del taller: agenda de un día, casos pendientes, '
            'clientes esperando respuesta, o resumen semanal/mensual.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'consulta': {
                    'type': 'STRING',
                    'enum': ['agenda', 'pendientes', 'clientes_esperando', 'resumen_semana', 'resumen_mes'],
                    'description': 'Tipo de consulta operativa.',
                },
                'fecha': {'type': 'STRING', 'description': 'Fecha opcional YYYY-MM-DD (solo para agenda).'},
            },
            'required': ['consulta'],
        },
    },
    {
        'name': 'leer_memoria_taller',
        'description': 'Lee las reglas operativas y correcciones guardadas para este taller.',
        'parameters': {'type': 'OBJECT', 'properties': {}},
    },
    {
        'name': 'guardar_regla_taller',
        'description': 'Guarda una regla operativa o preferencia del taller para recordarla entre sesiones.',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'regla': {'type': 'STRING', 'description': 'Texto claro y conciso de la regla a recordar.'},
            },
            'required': ['regla'],
        },
    },
    {
        'name': 'proponer_servicio',
        'description': (
            'Prepara una propuesta con permiso explícito para CREAR, MODIFICAR, PUBLICAR (poner en línea) '
            'o PAUSAR un servicio del taller. NO guarda nada hasta que el dueño confirme.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'accion': {'type': 'STRING', 'enum': ['crear', 'modificar', 'publicar', 'pausar']},
                'oferta_id': {'type': 'INTEGER', 'description': 'ID de OfertaServicio (modificar/publicar/pausar).'},
                'servicio_id': {'type': 'INTEGER', 'description': 'ID de Servicio del catálogo (crear).'},
                'marca_id': {'type': 'INTEGER', 'description': 'ID de MarcaVehiculo (opcional).'},
                'modelo_id': {'type': 'INTEGER', 'description': 'ID de Modelo (opcional).'},
                'con_repuestos': {'type': 'BOOLEAN', 'description': 'True si incluye repuestos.'},
                'mano_obra_clp': {'type': 'INTEGER', 'description': 'Valor mano de obra sin IVA en CLP.'},
                'repuestos': {
                    'type': 'ARRAY',
                    'items': {
                        'type': 'OBJECT',
                        'properties': {
                            'nombre': {'type': 'STRING'},
                            'precio_clp': {'type': 'INTEGER'},
                            'cantidad': {'type': 'INTEGER'},
                        },
                        'required': ['nombre', 'precio_clp'],
                    },
                },
                'disponible': {'type': 'BOOLEAN', 'description': 'True para dejar en línea, false para pausado.'},
            },
            'required': ['accion'],
        },
    },
    {
        'name': 'proponer_enviar_mensaje_cliente',
        'description': (
            'Prepara una propuesta con permiso explícito para enviar un mensaje real a un cliente. '
            'Verifica si existe canal conectado (WhatsApp/Instagram/Messenger/App) para envío automático '
            'desde el servidor tras aprobación, o indica honestamente si se usará abrir WhatsApp manual.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'cliente_nombre': {'type': 'STRING', 'description': 'Nombre del cliente destinatario.'},
                'mensaje': {'type': 'STRING', 'description': 'Texto exacto del mensaje a enviar.'},
                'telefono': {'type': 'STRING', 'description': 'Teléfono del cliente (opcional).'},
                'conversacion_id': {'type': 'INTEGER', 'description': 'ID de Conversation si se conoce.'},
                'caso_id': {'type': 'STRING', 'description': 'ID de caso (ej. cita:12, orden:5, cotizacion:8).'},
            },
            'required': ['cliente_nombre', 'mensaje'],
        },
    },
    {
        'name': 'proponer_gestionar_caso',
        'description': (
            'Prepara una propuesta con permiso explícito para gestionar un caso del taller: '
            'agendar cita, marcar cotización aceptada, enviar cotización o anotar cobro.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'accion': {'type': 'STRING', 'enum': ['agendar', 'marcar_aceptada', 'enviar_cotizacion', 'anotar_cobro']},
                'caso_id': {'type': 'STRING', 'description': 'Identificador del caso (ej. cita:10, orden:5, cotizacion:8).'},
                'fecha': {'type': 'STRING', 'description': 'Fecha YYYY-MM-DD (para agendar).'},
                'hora': {'type': 'STRING', 'description': 'Hora HH:MM (para agendar).'},
                'monto_clp': {'type': 'INTEGER', 'description': 'Monto en CLP (para anotar_cobro).'},
                'medio_pago': {'type': 'STRING', 'enum': ['efectivo', 'transferencia', 'debito', 'credito', 'mercadopago']},
            },
            'required': ['accion', 'caso_id'],
        },
    },
    {
        'name': 'preparar_borrador_cotizacion',
        'description': 'Arma un borrador de cotización real en el sistema (no la envía al cliente).',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'pedido': {'type': 'STRING', 'description': 'Descripción del pedido de cotización.'},
            },
            'required': ['pedido'],
        },
    },
]


def plano(texto: str) -> str:
    base = unicodedata.normalize('NFD', (texto or '').lower())
    return ''.join(c for c in base if unicodedata.category(c) != 'Mn').strip()


def clp(valor) -> str:
    return '$' + f'{int(valor or 0):,}'.replace(',', '.')


def entero(valor) -> int:
    try:
        return int(round(float(valor)))
    except (TypeError, ValueError):
        return 0


def digitos_telefono(valor: str) -> str:
    return ''.join(c for c in (valor or '') if c.isdigit())


def montos_en(texto: str) -> set[int]:
    """Montos escritos por una persona: 18.000, 18000, 18 mil, 18 lucas, 18k."""
    hallados: set[int] = set()
    for numero, sufijo in re.findall(r'(\d{1,3}(?:\.\d{3})+|\d+)\s*(mil|lucas|luca|k)?\b', plano(texto)):
        valor = int(numero.replace('.', ''))
        if sufijo:
            valor *= 1000
        if valor >= _PRECIO_MIN:
            hallados.add(valor)
    return hallados


def cifras_de(valor, destino: set[int]) -> None:
    if isinstance(valor, bool) or valor is None:
        return
    if isinstance(valor, (int, float, Decimal)):
        numero = entero(valor)
        if _PRECIO_MIN <= numero <= _PRECIO_MAX:
            destino.add(numero)
    elif isinstance(valor, dict):
        for clave, sub in valor.items():
            if not str(clave).endswith('_id') and clave != 'id':
                cifras_de(sub, destino)
    elif isinstance(valor, list):
        for sub in valor:
            cifras_de(sub, destino)


def _nombre_usuario(persona) -> str:
    if persona is None:
        return ''
    first = getattr(persona, 'first_name', '') or ''
    last = getattr(persona, 'last_name', '') or ''
    full = f'{first} {last}'.strip()
    return full or (getattr(persona, 'username', '') or '').strip()


def _telefono_coincide(tel_a: str, tel_b: str) -> bool:
    da = digitos_telefono(tel_a)
    db = digitos_telefono(tel_b)
    if not da or not db:
        return False
    return da[-8:] == db[-8:] if len(da) >= 8 and len(db) >= 8 else (da in db or db in da)


# ------------------------------------------------------------------ memoria operativa del taller


def leer_reglas_taller(taller) -> list[str]:
    from mecanimovilapp.apps.agente_ia.models import TallerAgenteConfig

    cfg = TallerAgenteConfig.objects.filter(taller=taller).first()
    raw = (getattr(cfg, 'instrucciones_personalizadas', '') or '') if cfg else ''
    if _MARCA_REGLAS_INICIO not in raw:
        return []
    bloque = raw.split(_MARCA_REGLAS_INICIO, 1)[1]
    if _MARCA_REGLAS_FIN in bloque:
        bloque = bloque.split(_MARCA_REGLAS_FIN, 1)[0]
    return [line.lstrip('-• ').strip() for line in bloque.splitlines() if line.strip()]


def guardar_regla_operativa(taller, regla: str) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.models import TallerAgenteConfig

    limpia = re.sub(r'\s+', ' ', (regla or '').strip())[:300]
    if not limpia:
        return {'error': 'La regla está vacía.'}
    cfg, _ = TallerAgenteConfig.objects.get_or_create(taller=taller)
    reglas = leer_reglas_taller(taller)
    if plano(limpia) not in {plano(r) for r in reglas}:
        reglas.append(limpia)
    reglas = reglas[-25:]
    bloque = _MARCA_REGLAS_INICIO + '\n' + '\n'.join(f'- {r}' for r in reglas) + '\n' + _MARCA_REGLAS_FIN
    raw = cfg.instrucciones_personalizadas or ''
    if _MARCA_REGLAS_INICIO in raw and _MARCA_REGLAS_FIN in raw:
        antes = raw.split(_MARCA_REGLAS_INICIO, 1)[0].rstrip()
        despues = raw.split(_MARCA_REGLAS_FIN, 1)[1].lstrip()
        partes = [p for p in (antes, bloque, despues) if p]
        cfg.instrucciones_personalizadas = '\n\n'.join(partes)
    else:
        cfg.instrucciones_personalizadas = (raw.rstrip() + '\n\n' + bloque).strip() if raw.strip() else bloque
    cfg.save(update_fields=['instrucciones_personalizadas'])
    return {'guardada': True, 'regla': limpia, 'total_reglas': len(reglas)}


def leer_memoria_taller(taller) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_caso import correcciones_para_prompt

    return {
        'reglas_taller': leer_reglas_taller(taller),
        'correcciones_recientes': correcciones_para_prompt(taller)[:15],
    }


# ------------------------------------------------------------------ lecturas autónomas


def buscar_clientes(taller, user, query: str) -> dict[str, Any]:
    from mecanimovilapp.apps.chat.models import Conversation
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal, SolicitudServicio

    q = (query or '').strip()
    if not q:
        return {'error': 'Indica un nombre, teléfono, correo o patente para buscar.'}
    q_plano = plano(q)
    q_digits = digitos_telefono(q)
    clientes: dict[str, dict[str, Any]] = {}

    def _registrar(*, nombre: str, telefono: str = '', correo: str = '', patente: str = '',
                   conversacion_id: int | None = None, canal: str = '', fuente: str = ''):
        nom = (nombre or '').strip()
        tel = (telefono or '').strip()
        cor = (correo or '').strip()
        pat = (patente or '').strip().upper()
        clave = digitos_telefono(tel)[-8:] if len(digitos_telefono(tel)) >= 8 else (plano(nom) or plano(cor) or pat)
        if not clave:
            return
        entry = clientes.setdefault(clave, {
            'nombre': nom or tel or pat,
            'telefono': tel,
            'correo': cor,
            'patentes': [],
            'conversacion_id': conversacion_id,
            'canal': canal,
            'fuentes': [],
        })
        if nom and (not entry['nombre'] or entry['nombre'] == entry['telefono']):
            entry['nombre'] = nom
        if tel and not entry['telefono']:
            entry['telefono'] = tel
        if cor and not entry['correo']:
            entry['correo'] = cor
        if pat and pat not in entry['patentes']:
            entry['patentes'].append(pat)
        if conversacion_id and not entry['conversacion_id']:
            entry['conversacion_id'] = conversacion_id
            entry['canal'] = canal
        if fuente and fuente not in entry['fuentes']:
            entry['fuentes'].append(fuente)

    def _calza(*campos: str) -> bool:
        combinado = plano(' '.join(c for c in campos if c))
        if q_plano and q_plano in combinado:
            return True
        if q_digits and len(q_digits) >= 4:
            for c in campos:
                if q_digits in digitos_telefono(c):
                    return True
        return False

    ordenes = (
        SolicitudServicio.objects.filter(taller=taller)
        .select_related('cliente', 'cliente__usuario', 'vehiculo')
        .order_by('-fecha_hora_solicitud')[:250]
    )
    for o in ordenes:
        cli = getattr(o, 'cliente', None)
        u_cli = getattr(cli, 'usuario', None) if cli else None
        nom = _nombre_usuario(u_cli) or _nombre_usuario(cli)
        tel = (getattr(cli, 'telefono', '') or getattr(u_cli, 'telefono', '') or '').strip()
        cor = (getattr(u_cli, 'email', '') or getattr(cli, 'email', '') or '').strip()
        pat = (getattr(getattr(o, 'vehiculo', None), 'patente', '') or '').strip()
        if _calza(nom, tel, cor, pat):
            _registrar(nombre=nom, telefono=tel, correo=cor, patente=pat, fuente='orden')

    citas = (
        CitaAgendaPersonal.objects.filter(taller=taller)
        .select_related('detalle', 'conversation_origen')
        .order_by('-fecha_servicio', '-id')[:250]
    )
    for c in citas:
        det = getattr(c, 'detalle', None)
        if not det:
            continue
        nom = (getattr(det, 'cliente_nombre', '') or '').strip()
        tel = (getattr(det, 'cliente_telefono', '') or '').strip()
        pat = (getattr(det, 'vehiculo_patente', '') or '').strip()
        conv = getattr(c, 'conversation_origen', None)
        if _calza(nom, tel, pat):
            _registrar(
                nombre=nom,
                telefono=tel,
                patente=pat,
                conversacion_id=conv.id if conv else None,
                canal=conv.source_channel if conv else '',
                fuente='cita',
            )

    cots = (
        CotizacionCanal.objects.filter(taller=taller)
        .select_related('conversation')
        .order_by('-id')[:250]
    )
    for cot in cots:
        nom = (cot.cliente_nombre or '').strip()
        tel = (cot.cliente_telefono or '').strip()
        pat = (cot.vehiculo_patente or '').strip()
        conv = getattr(cot, 'conversation', None)
        if _calza(nom, tel, pat):
            _registrar(
                nombre=nom,
                telefono=tel,
                patente=pat,
                conversacion_id=conv.id if conv else None,
                canal=conv.source_channel if conv else '',
                fuente='cotizacion',
            )

    taller_user = getattr(taller, 'usuario', None) or user
    if taller_user is not None:
        convs = (
            Conversation.objects.filter(
                Q(external_contact__connection__usuario=taller_user) | Q(participants=taller_user)
            )
            .select_related('external_contact', 'external_contact__connection')
            .distinct()
            .order_by('-updated_at')[:200]
        )
        for conv in convs:
            ext = getattr(conv, 'external_contact', None)
            if ext is not None:
                nom = (ext.display_name or '').strip()
                tel = ext.telefono_efectivo()
                if _calza(nom, tel, ext.external_id or ''):
                    _registrar(
                        nombre=nom or tel,
                        telefono=tel,
                        conversacion_id=conv.id,
                        canal=conv.source_channel,
                        fuente='chat_' + conv.source_channel.lower(),
                    )
            else:
                for p in conv.participants.exclude(id=taller_user.id):
                    nom = _nombre_usuario(p)
                    cor = (getattr(p, 'email', '') or '').strip()
                    tel = (getattr(p, 'telefono', '') or '').strip()
                    if _calza(nom, tel, cor):
                        _registrar(
                            nombre=nom,
                            telefono=tel,
                            correo=cor,
                            conversacion_id=conv.id,
                            canal=conv.source_channel,
                            fuente='chat_app',
                        )

    lista = list(clientes.values())[:25]
    return {'query': q, 'total': len(lista), 'clientes': lista}


def servicios_pendientes_cliente(
    taller,
    *,
    cliente_query: str = '',
    telefono: str = '',
    patente: str = '',
) -> dict[str, Any]:
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal, SolicitudServicio

    q_nom = plano(cliente_query)
    q_tel = digitos_telefono(telefono)
    q_pat = plano(patente)
    if not (q_nom or q_tel or q_pat):
        return {'error': 'Indica cliente_query, telefono o patente para consultar sus servicios.'}

    def _coincide(*, nom: str = '', tel: str = '', cor: str = '', pat: str = '') -> bool:
        if q_pat and q_pat in plano(pat):
            return True
        if q_tel and _telefono_coincide(q_tel, tel):
            return True
        if q_nom and (q_nom in plano(nom) or q_nom in plano(cor)):
            return True
        return False

    pendientes: list[dict[str, Any]] = []
    recientes: list[dict[str, Any]] = []

    ordenes = (
        SolicitudServicio.objects.filter(taller=taller)
        .select_related('cliente', 'cliente__usuario', 'vehiculo', 'vehiculo__marca', 'vehiculo__modelo')
        .prefetch_related('lineas__servicio')
        .order_by('-fecha_servicio', '-id')[:250]
    )
    for o in ordenes:
        cli = getattr(o, 'cliente', None)
        u_cli = getattr(cli, 'usuario', None) if cli else None
        nom = _nombre_usuario(u_cli) or _nombre_usuario(cli)
        tel = (getattr(cli, 'telefono', '') or getattr(u_cli, 'telefono', '') or '').strip()
        cor = (getattr(u_cli, 'email', '') or '').strip()
        veh = getattr(o, 'vehiculo', None)
        pat = (getattr(veh, 'patente', '') or '').strip()
        if not _coincide(nom=nom, tel=tel, cor=cor, pat=pat):
            continue
        servicios_linea = [
            getattr(getattr(l, 'servicio', None), 'nombre', '')
            for l in o.lineas.all()
            if getattr(l, 'servicio', None)
        ]
        veh_txt = ' '.join(
            x for x in [
                getattr(getattr(veh, 'marca', None), 'nombre', '') if veh else '',
                getattr(getattr(veh, 'modelo', None), 'nombre', '') if veh else '',
                str(getattr(veh, 'year', '') or '') if veh else '',
                pat,
            ] if x
        )
        item = {
            'caso_id': f'orden:{o.id}',
            'tipo': 'orden',
            'cliente': nom,
            'telefono': tel,
            'servicio': ', '.join(servicios_linea) or 'Orden de servicio',
            'vehiculo': veh_txt,
            'patente': pat,
            'fecha': o.fecha_servicio.isoformat() if o.fecha_servicio else '',
            'hora': o.hora_servicio.strftime('%H:%M') if o.hora_servicio else '',
            'estado': o.estado,
            'cobro_estado': getattr(o, 'cobro_estado', '') or 'pendiente',
            'total_clp': entero(o.total),
        }
        if o.estado in _ESTADOS_ORDEN_ABIERTOS:
            pendientes.append(item)
        else:
            recientes.append(item)

    citas = (
        CitaAgendaPersonal.objects.filter(taller=taller)
        .select_related('detalle', 'detalle__oferta_servicio__servicio', 'cotizacion_canal_origen')
        .order_by('-fecha_servicio', '-id')[:250]
    )
    for c in citas:
        det = getattr(c, 'detalle', None)
        nom = (getattr(det, 'cliente_nombre', '') or '').strip() if det else ''
        tel = (getattr(det, 'cliente_telefono', '') or '').strip() if det else ''
        pat = (getattr(det, 'vehiculo_patente', '') or '').strip() if det else ''
        if not _coincide(nom=nom, tel=tel, pat=pat):
            continue
        serv = (getattr(det, 'servicio_nombre', '') or '').strip() if det else ''
        if not serv and det and getattr(det, 'oferta_servicio', None):
            serv = getattr(getattr(det.oferta_servicio, 'servicio', None), 'nombre', '') or ''
        veh_txt = ' '.join(
            x for x in [
                (getattr(det, 'vehiculo_marca', '') or '').strip() if det else '',
                (getattr(det, 'vehiculo_modelo', '') or '').strip() if det else '',
                str(getattr(det, 'vehiculo_anio', '') or '') if det else '',
                pat,
            ] if x
        )
        total = entero(getattr(det, 'precio_referencia', 0) if det else 0)
        if not total and getattr(c, 'cotizacion_canal_origen', None):
            total = entero(c.cotizacion_canal_origen.total_clp)
        estado_txt = 'por_confirmar' if (c.estado == 'activa' and c.horario_por_confirmar) else c.estado
        item = {
            'caso_id': f'cita:{c.id}',
            'tipo': 'cita',
            'cliente': nom,
            'telefono': tel,
            'servicio': serv or 'Cita en taller',
            'vehiculo': veh_txt,
            'patente': pat,
            'fecha': c.fecha_servicio.isoformat() if c.fecha_servicio else '',
            'hora': c.hora_servicio.strftime('%H:%M') if c.hora_servicio else '',
            'estado': estado_txt,
            'cobro_estado': c.cobro_estado or 'pendiente',
            'total_clp': total,
            'conversacion_id': c.conversation_origen_id,
        }
        if c.estado == 'activa':
            pendientes.append(item)
        else:
            recientes.append(item)

    cots = (
        CotizacionCanal.objects.filter(taller=taller)
        .select_related('conversation')
        .order_by('-id')[:250]
    )
    for cot in cots:
        nom = (cot.cliente_nombre or '').strip()
        tel = (cot.cliente_telefono or '').strip()
        pat = (cot.vehiculo_patente or '').strip()
        if not _coincide(nom=nom, tel=tel, pat=pat):
            continue
        veh_txt = ' '.join(
            x for x in [
                (cot.vehiculo_marca or '').strip(),
                (cot.vehiculo_modelo or '').strip(),
                str(cot.vehiculo_anio or ''),
                pat,
            ] if x
        )
        item = {
            'caso_id': f'cotizacion:{cot.id}',
            'tipo': 'cotizacion',
            'cliente': nom,
            'telefono': tel,
            'servicio': (cot.servicio_nombre or '').strip() or 'Cotización',
            'vehiculo': veh_txt,
            'patente': pat,
            'fecha': cot.creado_en.date().isoformat() if getattr(cot, 'creado_en', None) else '',
            'hora': '',
            'estado': cot.estado,
            'total_clp': entero(cot.total_clp),
            'folio': cot.numero_publico or '',
            'conversacion_id': cot.conversation_id,
        }
        if cot.estado in _ESTADOS_COTIZACION_ABIERTOS:
            pendientes.append(item)
        else:
            recientes.append(item)

    return {
        'filtro': {'cliente_query': cliente_query, 'telefono': telefono, 'patente': patente},
        'total_pendientes_y_en_curso': len(pendientes),
        'total_recientes_o_cerrados': len(recientes),
        'pendientes_y_en_curso': pendientes[:30],
        'recientes_o_cerrados': recientes[:15],
    }


def listar_y_clasificar_servicios(
    taller,
    *,
    solo_activos: bool = False,
    categoria: str = '',
    busqueda: str = '',
) -> dict[str, Any]:
    from mecanimovilapp.apps.servicios.models import OfertaServicio

    qs = (
        OfertaServicio.objects.filter(taller=taller)
        .select_related('servicio', 'marca_vehiculo_seleccionada', 'modelo_vehiculo_seleccionado')
        .prefetch_related('servicio__categorias')
        .order_by('servicio__nombre', 'id')
    )
    if solo_activos:
        qs = qs.filter(disponible=True)

    cat_filtro = plano(categoria)
    busq_filtro = plano(busqueda)

    ofertas: list[dict[str, Any]] = []
    por_categoria: dict[str, dict[str, int]] = {}
    en_linea = 0
    pausados = 0

    for oferta in qs[:250]:
        servicio = oferta.servicio
        cats = [c.nombre for c in servicio.categorias.all()] if servicio else []
        if not cats:
            cats = ['Sin categoría']
        marca = getattr(oferta.marca_vehiculo_seleccionada, 'nombre', '') or 'Todas las marcas'
        modelo = getattr(oferta.modelo_vehiculo_seleccionado, 'nombre', '') or 'Todos los modelos'
        nombre = getattr(servicio, 'nombre', '') or ''

        if cat_filtro and not any(cat_filtro in plano(c) for c in cats):
            continue
        if busq_filtro and busq_filtro not in plano(f'{nombre} {marca} {modelo} ' + ' '.join(cats)):
            continue

        activo = bool(oferta.disponible)
        if activo:
            en_linea += 1
        else:
            pausados += 1

        for c_nom in cats:
            bucket = por_categoria.setdefault(c_nom, {'total': 0, 'en_linea': 0, 'pausados': 0})
            bucket['total'] += 1
            if activo:
                bucket['en_linea'] += 1
            else:
                bucket['pausados'] += 1

        if len(ofertas) < 60:
            ofertas.append({
                'oferta_id': oferta.id,
                'servicio_id': oferta.servicio_id,
                'nombre': nombre,
                'categorias': cats,
                'marca': marca,
                'modelo': modelo,
                'disponible': activo,
                'estado': 'en_linea' if activo else 'pausado',
                'con_repuestos': oferta.tipo_servicio == 'con_repuestos',
                'mano_obra_clp': entero(oferta.costo_mano_de_obra_sin_iva),
                'repuestos_clp': entero(oferta.costo_repuestos_sin_iva),
                'repuestos': oferta.repuestos_seleccionados or [],
                'precio_publicado_clp': entero(oferta.precio_publicado_cliente),
            })

    resumen_categorias = [
        {'categoria': k, **v}
        for k, v in sorted(por_categoria.items(), key=lambda kv: (-kv[1]['total'], kv[0]))
    ]
    return {
        'total': en_linea + pausados,
        'en_linea': en_linea,
        'pausados': pausados,
        'resumen_por_categoria': resumen_categorias,
        'ofertas': ofertas,
    }


def buscar_catalogo_servicios(query: str, categoria: str = '') -> dict[str, Any]:
    from mecanimovilapp.apps.servicios.models import CategoriaServicio, Servicio

    palabras = [p for p in re.findall(r'[a-z0-9]+', plano(query)) if len(p) > 2]
    cat_filtro = plano(categoria)
    if not palabras and not cat_filtro:
        cats = list(CategoriaServicio.objects.values_list('nombre', flat=True).order_by('orden', 'nombre')[:30])
        return {'categorias_disponibles': cats, 'servicios': []}

    qs = Servicio.objects.prefetch_related('categorias').all()
    puntuados = []
    for s in qs:
        cats = [c.nombre for c in s.categorias.all()]
        if cat_filtro and not any(cat_filtro in plano(c) for c in cats):
            continue
        nombre_p = plano(s.nombre)
        puntos = sum(1 for p in palabras if p in nombre_p) if palabras else 1
        if puntos:
            puntuados.append((-puntos, len(nombre_p), s, cats))
    puntuados.sort(key=lambda x: (x[0], x[1], x[2].id))
    return {
        'servicios': [
            {
                'servicio_id': s.id,
                'nombre': s.nombre,
                'categorias': cats or ['Sin categoría'],
                'requiere_repuestos': bool(s.requiere_repuestos),
            }
            for _, _, s, cats in puntuados[:12]
        ],
    }


def buscar_vehiculo(marca: str = '', modelo: str = '') -> dict[str, Any]:
    from mecanimovilapp.apps.vehiculos.models import MarcaVehiculo, Modelo

    m_nom = (marca or '').strip()
    mod_nom = (modelo or '').strip()
    if not m_nom:
        marcas = list(MarcaVehiculo.objects.order_by('nombre').values('id', 'nombre')[:30])
        return {'marcas': [{'marca_id': m['id'], 'nombre': m['nombre']} for m in marcas]}
    obj = (
        MarcaVehiculo.objects.filter(nombre__iexact=m_nom).first()
        or MarcaVehiculo.objects.filter(nombre__icontains=m_nom).first()
    )
    if obj is None:
        return {'error': f'No encontré la marca "{m_nom}".'}
    modelos_qs = Modelo.objects.filter(marca=obj)
    if mod_nom:
        modelos_qs = modelos_qs.filter(nombre__icontains=mod_nom)
    return {
        'marca_id': obj.id,
        'marca': obj.nombre,
        'modelos': [{'modelo_id': m.id, 'nombre': m.nombre} for m in modelos_qs.order_by('nombre')[:30]],
    }


def buscar_precios_mercado(
    taller,
    *,
    repuestos: list[str],
    marca: str,
    modelo: str,
    anio: Any = None,
    servicio: str = '',
    ya_busco_web: bool = False,
) -> tuple[dict[str, Any], bool]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_tareas import _precios_de_mercado
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion import busqueda_web_repuestos as web

    nombres = [str(n).strip()[:120] for n in (repuestos or []) if str(n).strip()][:_MAX_REPUESTOS]
    marca = (marca or '').strip()
    modelo = (modelo or '').strip()
    servicio = (servicio or '').strip()
    if not nombres:
        return {'error': 'Faltan los nombres de los repuestos.'}, ya_busco_web
    if not marca or not modelo:
        return {'error': 'Para buscar precios necesito marca y modelo de un auto de referencia.'}, ya_busco_web

    mano, del_taller = _precios_de_mercado(taller, servicio, [n.lower() for n in nombres])
    salida: dict[str, Any] = {
        'cotizaciones_anteriores_del_taller': {'mano_obra_clp': mano or None, 'repuestos': del_taller},
    }
    if ya_busco_web:
        return {**salida, 'internet': 'Ya se consultó internet en este turno.'}, True
    if not (web.tavily_habilitada() or web.busqueda_web_habilitada()):
        return {**salida, 'internet': 'La búsqueda de precios en internet no está disponible en este servidor.'}, False

    limite = time.monotonic() + _SEGUNDOS_BUSQUEDA
    try:
        hallados = web.buscar_repuestos_web(
            nombres,
            vehiculo={'marca': marca, 'modelo': modelo, 'anio': anio or ''},
            servicio_nombre=servicio,
            deberia_cancelar=lambda: time.monotonic() > limite,
        )
    except web.BusquedaWebCancelada:
        return {**salida, 'internet': 'La búsqueda tardó demasiado y no alcanzó a traer precios.'}, True
    except Exception:
        logger.exception('Agente del taller v2: búsqueda de precios falló')
        return {**salida, 'internet': 'La búsqueda de precios falló.'}, True

    salida['internet'] = [
        {
            'repuesto': hit.get('nombre_buscado') or clave,
            'precio_clp': entero(hit.get('precio_clp')),
            'tienda': hit.get('tienda') or '',
            'url': hit.get('url') or '',
        }
        for clave, hit in (hallados or {}).items()
        if entero(hit.get('precio_clp')) > 0
    ] or 'Sin resultados con precio.'
    return salida, True


def consultar_operacion_taller(taller, user, consulta: str, fecha: str = '') -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_caso import agenda_del_dia, casos_abiertos
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_tareas import (
        clientes_esperando,
        resumen_actividad,
        resumen_cotizaciones,
    )

    tipo = plano(consulta)
    if tipo == 'agenda':
        dia = timezone.localdate()
        if fecha:
            try:
                dia = date.fromisoformat(fecha.strip())
            except ValueError:
                return {'error': f'Fecha inválida "{fecha}". Usa formato YYYY-MM-DD.'}
        return {'fecha': dia.isoformat(), 'agenda': agenda_del_dia(taller, dia)}

    if tipo == 'pendientes':
        campos = ('id', 'tipo', 'cliente', 'telefono', 'servicio', 'fecha', 'hora', 'estado_doc', 'folio', 'total_clp')
        lista = [{k: c.get(k) for k in campos} for c in casos_abiertos(taller)[:35]]
        return {'total': len(lista), 'pendientes': lista}

    if tipo == 'clientes_esperando':
        lista = clientes_esperando(taller, user)
        return {'total': len(lista), 'clientes': lista[:25]}

    if tipo in ('resumen_semana', 'resumen_mes'):
        periodo = 'este mes' if tipo == 'resumen_mes' else 'esta semana'
        return {
            'periodo': periodo,
            'actividad': resumen_actividad(taller),
            'cotizaciones': resumen_cotizaciones(taller, periodo),
        }

    return {'error': f'Consulta operativa desconocida: {consulta}'}


# ------------------------------------------------------------------ propuestas con permiso


def _antes_str(oferta, campo: str, nuevo: int) -> str:
    if oferta is None:
        return ''
    anterior = entero(getattr(oferta, campo, 0))
    return f'Antes {clp(anterior)}' if anterior != nuevo else 'Sin cambio'


def _error_serializer(errores) -> str:
    if isinstance(errores, dict):
        for v in errores.values():
            texto = _error_serializer(v)
            if texto:
                return texto
    if isinstance(errores, list) and errores:
        return _error_serializer(errores[0])
    return str(errores or 'Datos inválidos.')


def _precio_respaldado(valor: int, cifras_permitidas: set[int]) -> bool:
    if valor in cifras_permitidas:
        return True
    return any(abs(valor - c) <= 50 for c in cifras_permitidas)


def proponer_servicio(
    taller,
    user,
    args: dict[str, Any],
    *,
    cifras_permitidas: set[int],
) -> dict[str, Any] | tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    from mecanimovilapp.apps.servicios.models import OfertaServicio, Servicio
    from mecanimovilapp.apps.servicios.serializers import OfertaServicioProveedorSerializer
    from mecanimovilapp.apps.vehiculos.models import MarcaVehiculo, Modelo

    if not usuario_puede(user, 'servicios.gestionar'):
        return {'error': 'Este usuario no tiene permiso para gestionar servicios.'}

    accion = plano(str(args.get('accion') or 'crear'))
    oferta_id = args.get('oferta_id')
    oferta = None
    if oferta_id is not None:
        oferta = (
            OfertaServicio.objects.filter(taller=taller, id=entero(oferta_id))
            .select_related('servicio', 'marca_vehiculo_seleccionada', 'modelo_vehiculo_seleccionado')
            .first()
        )
        if oferta is None:
            return {'error': 'No encontré esa oferta en este taller.'}

    if accion in ('publicar', 'pausar'):
        if oferta is None:
            return {'error': f'Para {accion} necesito el oferta_id del servicio.'}
        nuevo_estado = accion == 'publicar'
        verbo = 'Poner en línea' if nuevo_estado else 'Pausar'
        vehiculo = ' '.join(
            x for x in [
                getattr(oferta.marca_vehiculo_seleccionada, 'nombre', ''),
                getattr(oferta.modelo_vehiculo_seleccionado, 'nombre', ''),
            ] if x
        ) or 'Todas las marcas'
        filas = [
            {'id': 'servicio', 'titulo': oferta.servicio.nombre, 'detalle': vehiculo, 'meta': clp(oferta.precio_publicado_cliente)},
            {
                'id': 'estado',
                'titulo': 'Estado en línea',
                'detalle': 'Antes: ' + ('En línea' if oferta.disponible else 'Pausado'),
                'meta': 'En línea' if nuevo_estado else 'Pausado',
            },
        ]
        propuesta = {
            'accion': 'servicio_estado',
            'oferta_id': oferta.id,
            'disponible': nuevo_estado,
            'nombre': oferta.servicio.nombre,
        }
        resumen = f'{verbo} «{oferta.servicio.nombre}» ({vehiculo}). No he cambiado nada: confirma para aplicarlo.'
        confirmacion = {'etiqueta': f'Sí, {verbo.lower()}', 'tipo': 'accion'}
        permiso = {
            'tipo': 'servicio',
            'titulo': f'Permiso requerido: {verbo.lower()} servicio',
            'accion_etiqueta': confirmacion['etiqueta'],
            'resumen': resumen,
            'envio_automatico': True,
            'canal': 'Catálogo del taller',
            'detalles': filas,
        }
        return propuesta, resumen, filas, confirmacion, permiso

    if accion == 'modificar' and oferta is None:
        return {'error': 'Para modificar un servicio necesito su oferta_id.'}

    servicio = oferta.servicio if oferta else Servicio.objects.filter(id=entero(args.get('servicio_id'))).first()
    if servicio is None:
        return {'error': 'Falta un servicio_id válido del catálogo. Usa buscar_catalogo_servicios primero.'}

    marca_id = args.get('marca_id') if 'marca_id' in args else (oferta.marca_vehiculo_seleccionada_id if oferta else None)
    modelo_id = args.get('modelo_id') if 'modelo_id' in args else (oferta.modelo_vehiculo_seleccionado_id if oferta else None)
    marca = MarcaVehiculo.objects.filter(id=entero(marca_id)).first() if marca_id else None
    modelo = Modelo.objects.filter(id=entero(modelo_id)).first() if modelo_id else None
    if marca_id and marca is None:
        return {'error': 'marca_id no existe.'}
    if modelo_id and modelo is None:
        return {'error': 'modelo_id no existe.'}
    if modelo and marca and modelo.marca_id != marca.id:
        return {'error': 'Ese modelo no corresponde a esa marca.'}

    duplicada = (
        OfertaServicio.objects.filter(
            taller=taller,
            servicio=servicio,
            marca_vehiculo_seleccionada=marca,
            modelo_vehiculo_seleccionado=modelo,
        )
        .exclude(id=oferta.id if oferta else 0)
        .first()
    )
    if duplicada is not None:
        return {
            'error': f'Ya existe ese servicio (oferta_id={duplicada.id}). Pregunta si quiere modificarlo.',
            'oferta_existente_id': duplicada.id,
        }

    con_repuestos = args.get('con_repuestos')
    if con_repuestos is None:
        con_repuestos = (oferta.tipo_servicio == 'con_repuestos') if oferta else bool(servicio.requiere_repuestos)
    con_repuestos = bool(con_repuestos)

    mano_dada = args.get('mano_obra_clp') is not None
    mano = entero(args.get('mano_obra_clp')) if mano_dada else (entero(oferta.costo_mano_de_obra_sin_iva) if oferta else 0)
    if mano < _PRECIO_MIN or mano > _PRECIO_MAX:
        return {'error': 'Falta el valor de mano de obra en pesos chilenos. Pregúntalo al dueño.'}
    if mano_dada and not _precio_respaldado(mano, cifras_permitidas):
        return {
            'error': (
                f'La mano de obra {clp(mano)} no aparece en lo que dijo el dueño ni en los precios '
                'consultados. Pregunta el valor antes de proponer.'
            ),
        }

    repuestos_arg = args.get('repuestos') if isinstance(args.get('repuestos'), list) else None
    lineas: list[dict[str, Any]] = []
    if con_repuestos:
        fuente = repuestos_arg if repuestos_arg is not None else (oferta.repuestos_seleccionados if oferta else [])
        for r in fuente[:_MAX_REPUESTOS]:
            if not isinstance(r, dict):
                continue
            nombre_r = str(r.get('nombre') or '').strip()[:120]
            precio_r = entero(r.get('precio_clp', r.get('precio')))
            cantidad_r = max(1, min(20, entero(r.get('cantidad', 1)) or 1))
            if not nombre_r or precio_r < _PRECIO_MIN or precio_r > _PRECIO_MAX:
                return {'error': 'Cada repuesto necesita nombre y precio válido en CLP.'}
            if repuestos_arg is not None and not _precio_respaldado(precio_r, cifras_permitidas):
                return {
                    'error': (
                        f'El precio {clp(precio_r)} de «{nombre_r}» no salió de una consulta ni lo '
                        'indicó el dueño. Búscalo o pregúntalo antes de proponer.'
                    ),
                }
            lineas.append({'nombre': nombre_r, 'precio': precio_r, 'cantidad': cantidad_r})
        if not lineas:
            return {'error': 'Falta indicar qué repuestos incluye y sus precios (o si es sin repuestos).'}

    datos: dict[str, Any] = {
        'servicio': servicio.id,
        'tipo_servicio': 'con_repuestos' if con_repuestos else 'sin_repuestos',
        'costo_mano_de_obra_sin_iva': mano,
        'marca_vehiculo_seleccionada': marca.id if marca else None,
        'modelo_vehiculo_seleccionado': modelo.id if modelo else None,
    }
    if con_repuestos:
        datos['repuestos_seleccionados'] = lineas
        datos['costo_repuestos_sin_iva'] = sum(l['precio'] * l['cantidad'] for l in lineas)
    else:
        datos['repuestos_seleccionados'] = []
        datos['costo_repuestos_sin_iva'] = 0
    if isinstance(args.get('disponible'), bool):
        datos['disponible'] = args['disponible']

    serializer = OfertaServicioProveedorSerializer(
        instance=oferta,
        data=datos,
        partial=oferta is not None,
        context={'request': SimpleNamespace(user=user)},
    )
    if not serializer.is_valid():
        return {'error': _error_serializer(serializer.errors)}

    total_repuestos = datos['costo_repuestos_sin_iva']
    vehiculo = ' '.join(x for x in [getattr(marca, 'nombre', ''), getattr(modelo, 'nombre', '')] if x) or 'Todas las marcas'
    filas = [
        {'id': 'servicio', 'titulo': servicio.nombre, 'detalle': vehiculo, 'meta': ''},
        {'id': 'mano_obra', 'titulo': 'Mano de obra', 'detalle': _antes_str(oferta, 'costo_mano_de_obra_sin_iva', mano), 'meta': clp(mano)},
        {'id': 'repuestos', 'titulo': 'Repuestos', 'detalle': _antes_str(oferta, 'costo_repuestos_sin_iva', total_repuestos), 'meta': clp(total_repuestos)},
    ]
    for i, l in enumerate(lineas):
        filas.append({'id': f'repuesto:{i}', 'titulo': l['nombre'], 'detalle': f"{l['cantidad']} unidad(es)", 'meta': clp(l['precio'])})
    if 'disponible' in datos:
        filas.append({'id': 'estado', 'titulo': 'Estado', 'detalle': 'En línea' if datos['disponible'] else 'Pausado', 'meta': ''})

    verbo = 'Modificar' if oferta else 'Crear'
    propuesta = {
        'accion': 'servicio',
        'oferta_id': oferta.id if oferta else None,
        'datos': datos,
        'nombre': servicio.nombre,
    }
    resumen = f'{verbo} «{servicio.nombre}» ({vehiculo}). Total sin IVA {clp(mano + total_repuestos)}. No he guardado nada: confirma para aplicarlo.'
    confirmacion = {'etiqueta': 'Sí, guardar cambios' if oferta else 'Sí, crear servicio', 'tipo': 'accion'}
    permiso = {
        'tipo': 'servicio',
        'titulo': f'Permiso requerido: {verbo.lower()} servicio',
        'accion_etiqueta': confirmacion['etiqueta'],
        'resumen': resumen,
        'envio_automatico': True,
        'canal': 'Catálogo del taller',
        'detalles': filas,
    }
    return propuesta, resumen, filas, confirmacion, permiso


def _resolver_conversacion_cliente(
    taller,
    user,
    *,
    conversacion_id: int | None = None,
    caso_id: str = '',
    telefono: str = '',
    cliente_nombre: str = '',
):
    from mecanimovilapp.apps.chat.models import Conversation
    from mecanimovilapp.apps.ordenes.models import CitaAgendaPersonal, CotizacionCanal

    taller_user = getattr(taller, 'usuario', None) or user
    base_qs = (
        Conversation.objects.filter(
            Q(external_contact__connection__usuario=taller_user) | Q(participants=taller_user)
        )
        .select_related('external_contact', 'external_contact__connection')
        .distinct()
    )

    if conversacion_id:
        conv = base_qs.filter(id=entero(conversacion_id)).first()
        if conv is not None:
            return conv

    if caso_id and ':' in caso_id:
        tipo, raw_id = caso_id.split(':', 1)
        doc_id = entero(raw_id)
        if tipo == 'cita' and doc_id:
            cita = CitaAgendaPersonal.objects.filter(taller=taller, id=doc_id).select_related('conversation_origen').first()
            if cita and cita.conversation_origen_id:
                return base_qs.filter(id=cita.conversation_origen_id).first()
        elif tipo == 'cotizacion' and doc_id:
            cot = CotizacionCanal.objects.filter(taller=taller, id=doc_id).select_related('conversation').first()
            if cot and cot.conversation_id:
                return base_qs.filter(id=cot.conversation_id).first()

    tel_q = digitos_telefono(telefono)
    nom_q = plano(cliente_nombre)
    for conv in base_qs.order_by('-updated_at')[:150]:
        ext = getattr(conv, 'external_contact', None)
        if ext is not None:
            if tel_q and _telefono_coincide(tel_q, ext.telefono_efectivo()):
                return conv
            if nom_q and nom_q in plano(ext.display_name or ''):
                return conv
        else:
            for p in conv.participants.exclude(id=taller_user.id):
                if tel_q and _telefono_coincide(tel_q, getattr(p, 'telefono', '') or ''):
                    return conv
                if nom_q and nom_q in plano(_nombre_usuario(p)):
                    return conv
    return None


def _estado_envio_conversacion(conversation) -> tuple[bool, str, str]:
    """Devuelve (envio_automatico, canal_label, motivo_si_bloqueado)."""
    if conversation is None:
        return False, 'WhatsApp manual', 'No encontré un chat conectado para este cliente en el taller.'
    if conversation.source_channel == 'APP':
        return True, 'Chat de la app', ''
    from mecanimovilapp.apps.omnichannel.services.outbound_guard import (
        OutboundBlockedError,
        validate_omnichannel_outbound,
    )
    canal_label = {
        'WHATSAPP': 'WhatsApp conectado del taller',
        'MESSENGER': 'Messenger conectado del taller',
        'INSTAGRAM': 'Instagram conectado del taller',
    }.get(conversation.source_channel, conversation.source_channel)
    try:
        validate_omnichannel_outbound(conversation)
        return True, canal_label, ''
    except OutboundBlockedError as exc:
        return False, f'{canal_label} (manual)', exc.message


def proponer_enviar_mensaje_cliente(
    taller,
    user,
    args: dict[str, Any],
) -> dict[str, Any] | tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_caso import casos_abiertos

    mensaje = str(args.get('mensaje') or '').strip()[:1200]
    if not mensaje:
        return {'error': 'Falta el texto del mensaje para el cliente.'}

    cliente_nombre = str(args.get('cliente_nombre') or '').strip()[:200]
    telefono = str(args.get('telefono') or '').strip()[:30]
    caso_id = str(args.get('caso_id') or '').strip()
    conversacion_id = args.get('conversacion_id')

    if caso_id and (not cliente_nombre or not telefono):
        caso = next((c for c in casos_abiertos(taller) if c.get('id') == caso_id), None)
        if caso:
            cliente_nombre = cliente_nombre or (caso.get('cliente') or '')
            telefono = telefono or (caso.get('telefono') or '')

    conv = _resolver_conversacion_cliente(
        taller,
        user,
        conversacion_id=entero(conversacion_id) if conversacion_id else None,
        caso_id=caso_id,
        telefono=telefono,
        cliente_nombre=cliente_nombre,
    )
    if conv is not None and not telefono and getattr(conv, 'external_contact', None):
        telefono = conv.external_contact.telefono_efectivo()
    if conv is not None and not cliente_nombre and getattr(conv, 'external_contact', None):
        cliente_nombre = (conv.external_contact.display_name or '').strip()

    envio_auto, canal_label, motivo_canal = _estado_envio_conversacion(conv)
    if not envio_auto and not telefono:
        return {
            'error': (
                f'No hay un chat conectado activo para {cliente_nombre or "ese cliente"} '
                f'({motivo_canal}) y tampoco tengo su teléfono para abrir WhatsApp. '
                'Pide el teléfono o busca otro contacto.'
            ),
        }

    dest = cliente_nombre or telefono or 'Cliente'
    filas = [
        {'id': 'destinatario', 'titulo': 'Destinatario', 'detalle': telefono or 'Chat interno', 'meta': dest},
        {'id': 'canal', 'titulo': 'Canal de envío', 'detalle': motivo_canal if not envio_auto else 'Envío automático al aprobar', 'meta': canal_label},
        {'id': 'mensaje', 'titulo': 'Mensaje', 'detalle': mensaje, 'meta': ''},
    ]
    propuesta = {
        'accion': 'mensaje',
        'caso_id': caso_id,
        'conversacion_id': conv.id if conv else None,
        'envio_automatico': envio_auto,
        'canal_label': canal_label,
        'motivo_canal': motivo_canal,
        'destinatario': dest,
        'telefono': telefono,
        'texto': mensaje,
    }
    if envio_auto:
        resumen = f'Voy a enviar este mensaje a {dest} por {canal_label}. No he enviado nada todavía: confirma para enviarlo.'
        etiqueta = f'Sí, enviar por {conv.source_channel.title() if conv else "chat"}'
    else:
        resumen = (
            f'No puedo enviarlo automáticamente ({motivo_canal}). '
            f'Si confirmas, dejo el aviso anotado y te abro WhatsApp listo para enviárselo a {dest}.'
        )
        etiqueta = 'Sí, preparar WhatsApp'
    confirmacion = {'etiqueta': etiqueta, 'tipo': 'accion'}
    permiso = {
        'tipo': 'mensaje',
        'titulo': f'Permiso requerido: enviar mensaje a {dest}',
        'accion_etiqueta': etiqueta,
        'resumen': resumen,
        'envio_automatico': envio_auto,
        'canal': canal_label,
        'detalles': filas,
    }
    return propuesta, resumen, filas, confirmacion, permiso


def proponer_gestionar_caso(
    taller,
    args: dict[str, Any],
) -> dict[str, Any] | tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_caso import _caso_por_id

    accion = plano(str(args.get('accion') or ''))
    caso_id = str(args.get('caso_id') or '').strip()
    caso = _caso_por_id(taller, caso_id)
    if caso is None:
        return {'error': f'No encontré el caso "{caso_id}" en este taller.'}

    cliente = caso.get('cliente') or 'Cliente'
    servicio = caso.get('servicio') or 'Servicio'

    if accion == 'agendar':
        if caso.get('tipo') != 'cita':
            return {'error': 'Solo se puede agendar/reagendar un caso de tipo cita (cita:<id>).'}
        fecha_str = str(args.get('fecha') or '').strip()
        hora_str = str(args.get('hora') or '').strip()
        try:
            date.fromisoformat(fecha_str)
            datetime.strptime(hora_str, '%H:%M')
        except ValueError:
            return {'error': 'Indica fecha (YYYY-MM-DD) y hora (HH:MM) válidas para agendar.'}
        pendiente = {
            'tipo': 'agendar',
            'cita_id': caso['documento_id'],
            'fecha': fecha_str,
            'hora': hora_str,
            'duracion_minutos': caso.get('duracion_minutos') or 60,
        }
        filas = [
            {'id': 'caso', 'titulo': servicio, 'detalle': cliente, 'meta': caso_id},
            {'id': 'horario', 'titulo': 'Nuevo horario', 'detalle': fecha_str, 'meta': hora_str},
        ]
        resumen = f'Agendar «{servicio}» de {cliente} para el {fecha_str} a las {hora_str}. Confirma para guardar.'
        etiqueta = 'Sí, agendar cita'

    elif accion == 'enviar_cotizacion':
        cot_id = caso['documento_id'] if caso.get('tipo') == 'cotizacion' else caso.get('cotizacion_id')
        if not cot_id:
            return {'error': 'Ese caso no tiene una cotización asociada para enviar.'}
        pendiente = {'tipo': 'enviar', 'cotizacion_id': cot_id}
        filas = [{'id': 'caso', 'titulo': servicio, 'detalle': cliente, 'meta': clp(caso.get('total_clp'))}]
        resumen = f'Enviar la cotización de «{servicio}» a {cliente} por {clp(caso.get("total_clp"))}. Confirma para enviarla.'
        etiqueta = 'Sí, enviar cotización'

    elif accion == 'marcar_aceptada':
        cot_id = caso['documento_id'] if caso.get('tipo') == 'cotizacion' else caso.get('cotizacion_id')
        if not cot_id:
            return {'error': 'Ese caso no tiene una cotización asociada para marcar como aceptada.'}
        pendiente = {'tipo': 'aceptar', 'cotizacion_id': cot_id}
        filas = [{'id': 'caso', 'titulo': servicio, 'detalle': cliente, 'meta': clp(caso.get('total_clp'))}]
        resumen = f'Marcar aceptada la cotización de «{servicio}» ({cliente}). Confirma para registrarlo.'
        etiqueta = 'Sí, marcar aceptada'

    elif accion == 'anotar_cobro':
        monto = entero(args.get('monto_clp') or caso.get('total_clp'))
        medio = plano(str(args.get('medio_pago') or 'efectivo'))
        if monto <= 0:
            return {'error': 'Indica el monto en CLP para anotar el cobro.'}
        pendiente = {
            'tipo': 'cobro',
            'caso_id': caso_id,
            'tipo_doc': caso.get('tipo'),
            'documento_id': caso.get('documento_id'),
            'monto_clp': monto,
            'medio': medio,
        }
        filas = [
            {'id': 'caso', 'titulo': servicio, 'detalle': cliente, 'meta': clp(monto)},
            {'id': 'medio', 'titulo': 'Medio de pago', 'detalle': medio.title(), 'meta': ''},
        ]
        resumen = f'Anotar cobro de {clp(monto)} ({medio}) para «{servicio}» ({cliente}). Confirma para guardarlo.'
        etiqueta = 'Sí, anotar cobro'

    else:
        return {'error': f'Acción de caso no soportada: {accion}'}

    propuesta = {'accion': 'caso', 'pendiente': pendiente}
    confirmacion = {'etiqueta': etiqueta, 'tipo': 'accion'}
    permiso = {
        'tipo': 'caso',
        'titulo': f'Permiso requerido: {etiqueta.replace("Sí, ", "")}',
        'accion_etiqueta': etiqueta,
        'resumen': resumen,
        'envio_automatico': True,
        'canal': 'Operación del taller',
        'detalles': filas,
    }
    return propuesta, resumen, filas, confirmacion, permiso


# ------------------------------------------------------------------ ejecución tras permiso


def ejecutar_propuesta(taller, hilo, propuesta: dict[str, Any], user) -> dict[str, Any]:
    accion = propuesta.get('accion')

    if accion == 'servicio_estado':
        return _ejecutar_servicio_estado(taller, propuesta, user)
    if accion == 'servicio':
        return _ejecutar_servicio(taller, propuesta, user)
    if accion == 'mensaje':
        return _ejecutar_mensaje(taller, hilo, propuesta, user)
    if accion == 'caso':
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_caso import _confirmar, _leer_correcciones
        return _confirmar(taller, hilo, propuesta.get('pendiente') or {}, user, _leer_correcciones(taller))

    return {'titulo': 'Sin cambios', 'resumen': 'No reconocí la acción pendiente. No cambié nada.'}


def _ejecutar_servicio_estado(taller, propuesta: dict[str, Any], user) -> dict[str, Any]:
    from mecanimovilapp.apps.servicios.models import OfertaServicio

    if not usuario_puede(user, 'servicios.gestionar'):
        return {'titulo': 'Sin permiso', 'resumen': 'No tienes permiso para gestionar servicios.'}
    oferta = OfertaServicio.objects.filter(taller=taller, id=propuesta.get('oferta_id')).first()
    if oferta is None:
        return {'titulo': 'No se pudo aplicar', 'resumen': 'Ese servicio ya no existe en el taller.'}
    nuevo = bool(propuesta.get('disponible'))
    oferta.disponible = nuevo
    oferta.save(update_fields=['disponible'])
    estado_txt = 'en línea' if nuevo else 'pausado'
    return {
        'haciendo': 'Actualicé el estado del servicio',
        'titulo': 'Servicio en línea' if nuevo else 'Servicio pausado',
        'resumen': f"Listo: «{propuesta.get('nombre') or oferta.servicio.nombre}» quedó {estado_txt}.",
        'filas': [{
            'id': f'oferta:{oferta.id}',
            'titulo': oferta.servicio.nombre,
            'detalle': f'Estado verificado: {estado_txt}',
            'meta': clp(oferta.precio_publicado_cliente),
        }],
    }


def _ejecutar_servicio(taller, propuesta: dict[str, Any], user) -> dict[str, Any]:
    from mecanimovilapp.apps.servicios.models import OfertaServicio
    from mecanimovilapp.apps.servicios.serializers import OfertaServicioProveedorSerializer

    if not usuario_puede(user, 'servicios.gestionar'):
        return {'titulo': 'Sin permiso', 'resumen': 'No tienes permiso para gestionar servicios.'}
    oferta = (
        OfertaServicio.objects.filter(taller=taller, id=propuesta.get('oferta_id')).first()
        if propuesta.get('oferta_id') else None
    )
    if propuesta.get('oferta_id') and oferta is None:
        return {'titulo': 'No se pudo guardar', 'resumen': 'Ese servicio ya no existe en el taller.'}
    serializer = OfertaServicioProveedorSerializer(
        instance=oferta,
        data=propuesta.get('datos') or {},
        partial=oferta is not None,
        context={'request': SimpleNamespace(user=user)},
    )
    if not serializer.is_valid():
        return {'titulo': 'No se pudo guardar', 'resumen': _error_serializer(serializer.errors)}
    with transaction.atomic():
        guardada = serializer.save() if oferta is not None else serializer.save(taller=taller)
    verbo = 'Actualicé' if oferta is not None else 'Creé'
    estado_txt = 'en línea' if guardada.disponible else 'pausado'
    return {
        'haciendo': 'Guardé el servicio en el taller',
        'titulo': 'Servicio actualizado' if oferta is not None else 'Servicio creado',
        'resumen': (
            f"{verbo} «{propuesta.get('nombre') or guardada.servicio.nombre}» ({estado_txt}). "
            f'Precio publicado: {clp(guardada.precio_publicado_cliente)}.'
        ),
        'filas': [{
            'id': f'oferta:{guardada.id}',
            'titulo': guardada.servicio.nombre,
            'detalle': f'Mano de obra {clp(guardada.costo_mano_de_obra_sin_iva)} · Repuestos {clp(guardada.costo_repuestos_sin_iva)} · {estado_txt}',
            'meta': clp(guardada.precio_publicado_cliente),
        }],
    }


def _ejecutar_mensaje(taller, hilo, propuesta: dict[str, Any], user) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.models import AgenteDuenoAvisoCliente
    from mecanimovilapp.apps.chat.models import Conversation, Message

    dest = propuesta.get('destinatario') or 'el cliente'
    telefono = propuesta.get('telefono') or ''
    texto = propuesta.get('texto') or ''
    caso_id = propuesta.get('caso_id') or ''
    conv_id = propuesta.get('conversacion_id')

    AgenteDuenoAvisoCliente.objects.create(
        taller=taller,
        caso_id=caso_id,
        destinatario=dest,
        telefono=telefono,
        texto=texto,
    )

    conv = (
        Conversation.objects.select_related('external_contact', 'external_contact__connection').filter(id=conv_id).first()
        if conv_id else None
    )
    envio_auto, canal_label, motivo = _estado_envio_conversacion(conv)

    if conv is not None and envio_auto:
        message = Message.objects.create(
            conversation=conv,
            sender=user,
            content=texto,
            direction='outbound',
            channel_metadata={'enviado_por_agente_dueno': True},
        )
        conv.updated_at = timezone.now()
        conv.save(update_fields=['updated_at'])

        if conv.source_channel != 'APP':
            try:
                from mecanimovilapp.apps.omnichannel.tasks import send_meta_message
                send_meta_message.delay(message.id)
            except Exception:
                logger.exception('Agente v2: error encolando send_meta_message para msg=%s', message.id)
                return {
                    'titulo': 'Mensaje guardado con aviso',
                    'resumen': (
                        f'Guardé el mensaje para {dest}, pero falló el envío automático por {canal_label}. '
                        'Puedes enviarlo directo por WhatsApp.'
                    ),
                    'abrir_whatsapp': {'telefono': telefono, 'texto': texto} if telefono else None,
                }
        return {
            'haciendo': f'Envié el mensaje por {canal_label}',
            'titulo': 'Mensaje enviado',
            'resumen': f'Listo: envié el mensaje a {dest} por {canal_label}.',
            'filas': [{'id': f'msg:{message.id}', 'titulo': dest, 'detalle': texto, 'meta': canal_label}],
        }

    return {
        'haciendo': 'Dejé listo el mensaje para WhatsApp',
        'titulo': 'Listo para enviar por WhatsApp',
        'resumen': (
            f'Anoté el mensaje para {dest}. Como {motivo.lower() if motivo else "no hay canal conectado"}, '
            'abre WhatsApp con el botón para enviarlo.'
        ),
        'abrir_whatsapp': {'telefono': telefono, 'texto': texto} if telefono else None,
        'filas': [{'id': 'mensaje', 'titulo': dest, 'detalle': texto, 'meta': telefono or 'WhatsApp'}],
    }
