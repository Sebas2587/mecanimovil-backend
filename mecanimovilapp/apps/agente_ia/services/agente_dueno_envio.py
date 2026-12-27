"""Flujo autónomo end-to-end de envío de mensajes, cotizaciones, links públicos y PDFs.

Cascada real de entrega al aprobar (sin bloquear ni pedir conectar canales):
1. WhatsApp Business / Omnicanal propio del taller (conversación abierta o envío directo
   con ProviderChannelConnection activa de WhatsApp).
2. Número WhatsApp central de plataforma MecaniMovil (opcional vía env vars
   PLATFORM_WHATSAPP_PHONE_NUMBER_ID y PLATFORM_WHATSAPP_ACCESS_TOKEN).
3. Chat in-app (Conversation APP activa).
4. Correo electrónico (cuando el cliente tiene email y hay backend SMTP/email real configurado).
5. Apertura automática de WhatsApp en 1 toque (abrir_whatsapp con auto_abrir=True + link público + PDF).
"""
from __future__ import annotations

import logging
import os
import re
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)


def _entero(valor) -> int:
    try:
        return int(round(float(valor)))
    except (TypeError, ValueError):
        return 0


def _digitos(valor: str) -> str:
    return re.sub(r'\D', '', valor or '')


def _clp(valor) -> str:
    return f'${_entero(valor):,}'.replace(',', '.')


def normalizar_wa_id(telefono: str) -> str:
    """Normaliza un teléfono chileno/internacional al formato wa_id (solo dígitos con código país)."""
    digits = _digitos(telefono)
    if not digits:
        return ''
    if len(digits) == 9 and digits.startswith('9'):
        return f'56{digits}'
    if len(digits) == 8:
        return f'569{digits}'
    return digits


def _credenciales_whatsapp_plataforma() -> tuple[str, str]:
    phone_id = (
        getattr(settings, 'PLATFORM_WHATSAPP_PHONE_NUMBER_ID', '')
        or os.environ.get('PLATFORM_WHATSAPP_PHONE_NUMBER_ID', '')
    ).strip()
    token = (
        getattr(settings, 'PLATFORM_WHATSAPP_ACCESS_TOKEN', '')
        or os.environ.get('PLATFORM_WHATSAPP_ACCESS_TOKEN', '')
    ).strip()
    return phone_id, token


def _conexion_whatsapp_taller(taller, user):
    from mecanimovilapp.apps.omnichannel.models import ProviderChannelConnection

    taller_user = getattr(taller, 'usuario', None) or user
    if taller_user is None:
        return None
    conns = ProviderChannelConnection.objects.filter(
        usuario=taller_user,
        channel='WHATSAPP',
        enabled=True,
    ).order_by('-updated_at')
    for conn in conns:
        if conn.is_active and (conn.phone_number_id or '').strip() and (conn.access_token or '').strip():
            return conn
    return None


def _email_real_disponible() -> bool:
    backend = str(getattr(settings, 'EMAIL_BACKEND', '') or '')
    if not backend:
        return False
    if 'dummy' in backend.lower() or 'console' in backend.lower():
        return False
    if 'locmem' in backend.lower():
        return True
    host_user = (getattr(settings, 'EMAIL_HOST_USER', '') or os.environ.get('EMAIL_HOST_USER', '')).strip()
    host_pass = (getattr(settings, 'EMAIL_HOST_PASSWORD', '') or os.environ.get('EMAIL_HOST_PASSWORD', '')).strip()
    return bool(host_user and host_pass)


def _resolver_email_cliente(taller, *, cliente_nombre: str = '', telefono: str = '', email: str = '') -> str:
    if (email or '').strip():
        return email.strip()[:200]
    from mecanimovilapp.apps.ordenes.models import SolicitudServicio

    tel_q = _digitos(telefono)
    nom_q = (cliente_nombre or '').strip().lower()
    if not tel_q and not nom_q:
        return ''
    ordenes = (
        SolicitudServicio.objects.filter(taller=taller)
        .select_related('cliente', 'cliente__usuario')
        .order_by('-fecha_hora_solicitud')[:120]
    )
    for o in ordenes:
        cli = getattr(o, 'cliente', None)
        u_cli = getattr(cli, 'usuario', None) if cli else None
        cor = (getattr(u_cli, 'email', '') or getattr(cli, 'email', '') or '').strip()
        if not cor:
            continue
        tel = _digitos(getattr(cli, 'telefono', '') or getattr(u_cli, 'telefono', '') or '')
        nom = ' '.join(
            p for p in [getattr(u_cli, 'first_name', ''), getattr(u_cli, 'last_name', '')] if p
        ).strip().lower()
        if tel_q and tel and tel_q[-8:] == tel[-8:]:
            return cor[:200]
        if nom_q and nom and nom_q in nom:
            return cor[:200]
    return ''


def _normalizar_repuestos_input(raw_repuestos: Any) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(raw_repuestos, list):
        return [], 0
    normalizados: list[dict[str, Any]] = []
    suma = 0
    for item in raw_repuestos[:30]:
        if isinstance(item, dict):
            nombre = str(item.get('nombre') or item.get('descripcion') or '').strip()[:160]
            if not nombre:
                continue
            cantidad = max(1, _entero(item.get('cantidad') or 1))
            precio_u = max(
                0,
                _entero(
                    item.get('precio_unitario_clp')
                    or item.get('precio_clp')
                    or item.get('precio')
                    or 0
                ),
            )
            subtotal = precio_u * cantidad
            suma += subtotal
            normalizados.append({
                'nombre': nombre,
                'cantidad': cantidad,
                'precio_unitario_clp': precio_u,
                'precio_clp': subtotal,
                'fuente': 'agente_dueno',
            })
        elif isinstance(item, str) and item.strip():
            normalizados.append({
                'nombre': item.strip()[:160],
                'cantidad': 1,
                'precio_unitario_clp': 0,
                'precio_clp': 0,
                'fuente': 'agente_dueno',
            })
    return normalizados, suma


def _extraer_datos_cotizacion(args: dict[str, Any]) -> dict[str, Any] | None:
    """Extrae payload estructurado si el modelo pidió crear/emitir una cotización completa."""
    nested = args.get('crear_cotizacion_completa')
    fuente = nested if isinstance(nested, dict) else args
    servicio = str(
        fuente.get('servicio_nombre')
        or fuente.get('servicio')
        or ''
    ).strip()[:255]
    repuestos_raw = fuente.get('repuestos')
    mano_obra = max(0, _entero(fuente.get('mano_obra_clp') or fuente.get('mano_obra') or 0))
    if not servicio and not repuestos_raw and not mano_obra:
        return None
    repuestos, costo_repuestos = _normalizar_repuestos_input(repuestos_raw)
    total = max(0, _entero(fuente.get('total_clp') or 0)) or (mano_obra + costo_repuestos)
    if not mano_obra and total > costo_repuestos:
        mano_obra = total - costo_repuestos
    modalidad = str(fuente.get('modalidad') or 'taller').strip().lower()
    if modalidad not in ('taller', 'domicilio'):
        modalidad = 'taller'
    tipo_doc = str(fuente.get('tipo_documento') or 'cotizacion').strip().lower()
    if tipo_doc not in ('estimacion', 'cotizacion'):
        tipo_doc = 'cotizacion'
    anio = _entero(fuente.get('vehiculo_anio') or fuente.get('anio') or 0) or None
    return {
        'servicio_nombre': servicio or 'Servicio automotriz',
        'descripcion_problema': str(fuente.get('descripcion_problema') or fuente.get('notas') or '').strip()[:1000],
        'vehiculo_marca': str(fuente.get('vehiculo_marca') or fuente.get('marca') or '').strip()[:100],
        'vehiculo_modelo': str(fuente.get('vehiculo_modelo') or fuente.get('modelo') or '').strip()[:100],
        'vehiculo_anio': anio,
        'vehiculo_patente': str(fuente.get('vehiculo_patente') or fuente.get('patente') or '').strip().upper()[:20],
        'modalidad': modalidad,
        'tipo_documento': tipo_doc,
        'repuestos': repuestos,
        'mano_obra_clp': mano_obra,
        'costo_repuestos_clp': costo_repuestos,
        'total_clp': total,
    }


def emitir_o_cargar_cotizacion(
    taller,
    user,
    *,
    cotizacion_id: int | None = None,
    datos_cotizacion: dict[str, Any] | None = None,
    cliente_nombre: str = '',
    telefono: str = '',
    conversacion=None,
) -> tuple[Any, str, str]:
    """Obtiene o crea una CotizacionCanal real, la emite y devuelve (cotizacion, link_publico, pdf_url)."""
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal
    from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
        asegurar_politicas_cotizacion,
        asegurar_token_cotizacion,
        construir_url_pdf_cotizacion,
        construir_url_publica_cotizacion,
    )

    cot = None
    if cotizacion_id:
        cot = CotizacionCanal.objects.filter(taller=taller, id=_entero(cotizacion_id)).first()

    if cot is None and datos_cotizacion:
        ahora = timezone.now()
        cot = CotizacionCanal.objects.create(
            taller=taller,
            creado_por=user,
            conversation=conversacion,
            es_libre=conversacion is None,
            cliente_nombre=(cliente_nombre or '')[:200],
            cliente_telefono=(telefono or '')[:20],
            estado='enviada',
            enviada_en=ahora,
            tipo_documento=datos_cotizacion.get('tipo_documento') or 'cotizacion',
            tipo_documento_emitido=datos_cotizacion.get('tipo_documento') or 'cotizacion',
            modalidad=datos_cotizacion.get('modalidad') or 'taller',
            servicio_nombre=datos_cotizacion.get('servicio_nombre') or 'Servicio automotriz',
            descripcion_problema=datos_cotizacion.get('descripcion_problema') or '',
            vehiculo_marca=datos_cotizacion.get('vehiculo_marca') or '',
            vehiculo_modelo=datos_cotizacion.get('vehiculo_modelo') or '',
            vehiculo_anio=datos_cotizacion.get('vehiculo_anio'),
            vehiculo_patente=datos_cotizacion.get('vehiculo_patente') or '',
            repuestos=datos_cotizacion.get('repuestos') or [],
            mano_obra_clp=Decimal(str(_entero(datos_cotizacion.get('mano_obra_clp') or 0))),
            costo_repuestos_clp=Decimal(str(_entero(datos_cotizacion.get('costo_repuestos_clp') or 0))),
            total_clp=Decimal(str(_entero(datos_cotizacion.get('total_clp') or 0))),
        )

    if cot is None:
        return None, '', ''

    update_fields: list[str] = []
    if cot.estado == 'borrador':
        cot.estado = 'enviada'
        update_fields.append('estado')
    if not cot.enviada_en:
        cot.enviada_en = timezone.now()
        update_fields.append('enviada_en')
    if not (cot.tipo_documento_emitido or '').strip():
        cot.tipo_documento_emitido = cot.tipo_documento or 'cotizacion'
        update_fields.append('tipo_documento_emitido')
    if cliente_nombre and not (cot.cliente_nombre or '').strip():
        cot.cliente_nombre = cliente_nombre[:200]
        update_fields.append('cliente_nombre')
    if telefono and not (cot.cliente_telefono or '').strip():
        cot.cliente_telefono = telefono[:20]
        update_fields.append('cliente_telefono')
    if update_fields:
        update_fields.append('actualizado_en')
        cot.save(update_fields=update_fields)

    asegurar_politicas_cotizacion(cot)
    asegurar_token_cotizacion(cot)
    link_publico = (cot.url_publica or '').strip() or construir_url_publica_cotizacion(cot.token)
    pdf_url = construir_url_pdf_cotizacion(cot.token)
    return cot, link_publico, pdf_url


def armar_mensaje_completo(
    mensaje_base: str,
    *,
    link_publico: str = '',
    pdf_url: str = '',
    incluir_link: bool = True,
    incluir_pdf: bool = True,
) -> str:
    partes = [mensaje_base.strip()]
    if incluir_link and link_publico and link_publico not in mensaje_base:
        partes.append(f'Ver cotización online: {link_publico}')
    if incluir_pdf and pdf_url and pdf_url not in mensaje_base:
        partes.append(f'Descargar PDF: {pdf_url}')
    return '\n\n'.join(p for p in partes if p)[:2000]


def evaluar_cascada_canal(
    taller,
    user,
    *,
    conv=None,
    telefono: str = '',
    email: str = '',
) -> dict[str, Any]:
    """Evalúa el mejor canal disponible sin pedir nunca al dueño conectar un canal."""
    from mecanimovilapp.apps.omnichannel.services.outbound_guard import (
        OutboundBlockedError,
        validate_omnichannel_outbound,
    )

    # 1a. Conversación omnicanal abierta y válida del taller
    if conv is not None and conv.source_channel in ('WHATSAPP', 'INSTAGRAM', 'MESSENGER'):
        canal_label = {
            'WHATSAPP': 'WhatsApp del taller',
            'MESSENGER': 'Messenger del taller',
            'INSTAGRAM': 'Instagram del taller',
        }.get(conv.source_channel, conv.source_channel)
        try:
            validate_omnichannel_outbound(conv)
            return {
                'modo': 'omnichannel_conv',
                'envio_automatico': True,
                'canal_label': canal_label,
                'detalle_canal': 'Envío automático al aprobar',
            }
        except OutboundBlockedError:
            pass

    # 1b. Conexión WhatsApp Business activa del taller + teléfono del cliente
    wa_id = normalizar_wa_id(telefono)
    conn_wa = _conexion_whatsapp_taller(taller, user) if wa_id else None
    if conn_wa is not None and wa_id:
        return {
            'modo': 'whatsapp_taller_directo',
            'envio_automatico': True,
            'canal_label': 'WhatsApp Business del taller',
            'detalle_canal': 'Envío automático desde el WhatsApp del taller',
        }

    # 2. Número WhatsApp central de plataforma MecaniMovil (opcional vía env vars)
    plat_phone_id, plat_token = _credenciales_whatsapp_plataforma()
    if plat_phone_id and plat_token and wa_id:
        return {
            'modo': 'whatsapp_plataforma',
            'envio_automatico': True,
            'canal_label': 'WhatsApp central MecaniMovil',
            'detalle_canal': 'Envío automático por WhatsApp MecaniMovil en nombre del taller',
        }

    # 3. Chat in-app activo
    if conv is not None and conv.source_channel == 'APP':
        return {
            'modo': 'chat_app',
            'envio_automatico': True,
            'canal_label': 'Chat de la app',
            'detalle_canal': 'Envío automático al aprobar',
        }

    # 4. Correo electrónico (si existe email del cliente y backend SMTP real)
    if email and _email_real_disponible():
        return {
            'modo': 'email',
            'envio_automatico': True,
            'canal_label': 'Correo electrónico',
            'detalle_canal': f'Envío automático a {email}' + (' + WhatsApp listo' if wa_id else ''),
        }

    # 5. Apertura directa de WhatsApp en 1 toque
    if wa_id:
        return {
            'modo': 'whatsapp_dispositivo',
            'envio_automatico': False,
            'canal_label': 'WhatsApp (1 toque)',
            'detalle_canal': 'Abre WhatsApp al aprobar con mensaje y documento listos',
        }

    return {
        'modo': 'sin_contacto',
        'envio_automatico': False,
        'canal_label': '',
        'detalle_canal': '',
    }


def _enviar_email_cliente(
    taller,
    *,
    email: str,
    destinatario: str,
    texto: str,
    cotizacion=None,
) -> bool:
    from django.core.mail import EmailMessage

    asunto = (
        f'Cotización de {taller.nombre}: {cotizacion.servicio_nombre}'
        if cotizacion is not None and cotizacion.servicio_nombre
        else f'Mensaje de {taller.nombre}'
    )
    msg = EmailMessage(
        subject=asunto[:140],
        body=texto,
        from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@mecanimovil.com'),
        to=[email],
    )
    if cotizacion is not None:
        try:
            from mecanimovilapp.apps.ordenes.services.cotizacion_pdf import generar_pdf_cotizacion_publica
            pdf_bytes = generar_pdf_cotizacion_publica(cotizacion, request=None)
            folio = (cotizacion.numero_publico or f'MM-{cotizacion.pk:06d}').strip()
            msg.attach(f'Cotizacion-{folio}.pdf', pdf_bytes, 'application/pdf')
        except Exception:
            logger.exception('Agente envio: no se pudo adjuntar PDF al correo de cotizacion=%s', cotizacion.id)
    sent = msg.send(fail_silently=False)
    return bool(sent)


def _enviar_whatsapp_graph(
    *,
    phone_number_id: str,
    access_token: str,
    wa_id: str,
    texto: str,
    pdf_url: str = '',
    caption_pdf: str = '',
) -> tuple[bool, str]:
    from mecanimovilapp.apps.omnichannel.services.meta_graph import MetaGraphClient

    client = MetaGraphClient()
    resp = client.send_whatsapp_text(phone_number_id, wa_id, texto, access_token)
    if getattr(resp, 'status_code', 500) >= 400:
        return False, f'HTTP {getattr(resp, "status_code", 500)}'

    if pdf_url:
        try:
            media_resp = client.send_whatsapp_media(
                phone_number_id,
                wa_id,
                'document',
                pdf_url,
                access_token,
                caption=(caption_pdf or 'Cotización en PDF')[:1000],
            )
            if getattr(media_resp, 'status_code', 500) >= 400:
                logger.warning(
                    'Agente envio: texto enviado pero fallo adjunto PDF HTTP %s',
                    getattr(media_resp, 'status_code', 500),
                )
        except Exception:
            logger.exception('Agente envio: fallo enviando documento PDF por WhatsApp Graph')
    return True, ''


def proponer_envio_cliente(
    taller,
    user,
    args: dict[str, Any],
    *,
    resolver_conversacion_fn,
) -> dict[str, Any] | tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_caso import casos_abiertos
    from mecanimovilapp.apps.ordenes.models import CotizacionCanal

    cliente_nombre = str(args.get('cliente_nombre') or '').strip()[:200]
    telefono = str(args.get('telefono') or '').strip()[:30]
    email = str(args.get('email') or args.get('correo') or '').strip()[:200]
    caso_id = str(args.get('caso_id') or '').strip()
    conversacion_id = args.get('conversacion_id')
    cotizacion_id = _entero(args.get('cotizacion_id') or 0) or None
    incluir_link = bool(args.get('incluir_link_publico', True))
    incluir_pdf = bool(args.get('incluir_pdf', True))
    datos_cotizacion = _extraer_datos_cotizacion(args)

    if caso_id and caso_id.startswith('cotizacion:') and not cotizacion_id:
        cotizacion_id = _entero(caso_id.split(':', 1)[1]) or None

    if cotizacion_id:
        cot_existente = CotizacionCanal.objects.filter(taller=taller, id=cotizacion_id).first()
        if cot_existente is not None:
            cliente_nombre = cliente_nombre or (cot_existente.cliente_nombre or '').strip()
            telefono = telefono or (cot_existente.cliente_telefono or '').strip()
            if not conversacion_id and cot_existente.conversation_id:
                conversacion_id = cot_existente.conversation_id
        else:
            cotizacion_id = None
    else:
        cot_existente = None

    if caso_id and (not cliente_nombre or not telefono):
        caso = next((c for c in casos_abiertos(taller) if c.get('id') == caso_id), None)
        if caso:
            cliente_nombre = cliente_nombre or (caso.get('cliente') or '')
            telefono = telefono or (caso.get('telefono') or '')

    conv = resolver_conversacion_fn(
        taller,
        user,
        conversacion_id=_entero(conversacion_id) if conversacion_id else None,
        caso_id=caso_id,
        telefono=telefono,
        cliente_nombre=cliente_nombre,
    )
    if conv is not None and not telefono and getattr(conv, 'external_contact', None):
        telefono = conv.external_contact.telefono_efectivo()
    if conv is not None and not cliente_nombre and getattr(conv, 'external_contact', None):
        cliente_nombre = (conv.external_contact.display_name or '').strip()

    email = _resolver_email_cliente(taller, cliente_nombre=cliente_nombre, telefono=telefono, email=email)

    mensaje = str(args.get('mensaje') or '').strip()[:1500]
    if not mensaje:
        if cot_existente is not None:
            mensaje = (
                f'Hola {cliente_nombre or ""}! Te comparto la cotización de {taller.nombre} '
                f'por {cot_existente.servicio_nombre or "tu servicio"} ({_clp(cot_existente.total_clp)}).'
            ).replace('Hola !', 'Hola!')
        elif datos_cotizacion is not None:
            mensaje = (
                f'Hola {cliente_nombre or ""}! Te comparto la cotización de {taller.nombre} '
                f'por {datos_cotizacion["servicio_nombre"]} ({_clp(datos_cotizacion["total_clp"])}).'
            ).replace('Hola !', 'Hola!')
        else:
            return {'error': 'Falta el texto del mensaje para el cliente.'}

    canal_info = evaluar_cascada_canal(taller, user, conv=conv, telefono=telefono, email=email)
    if canal_info['modo'] == 'sin_contacto':
        return {
            'error': (
                f'No tengo teléfono, correo ni chat activo para {cliente_nombre or "ese cliente"}. '
                'Pide al dueño el número de WhatsApp o correo del cliente para enviarlo al tiro.'
            ),
        }

    dest = cliente_nombre or telefono or email or 'Cliente'
    tiene_doc = bool(cot_existente or datos_cotizacion)
    filas = [
        {
            'id': 'destinatario',
            'titulo': 'Destinatario',
            'detalle': telefono or email or 'Chat interno',
            'meta': dest,
        },
        {
            'id': 'canal',
            'titulo': 'Entrega',
            'detalle': canal_info['detalle_canal'],
            'meta': canal_info['canal_label'],
        },
    ]
    if cot_existente is not None:
        filas.append({
            'id': 'documento',
            'titulo': 'Cotización adjunta',
            'detalle': f'{cot_existente.servicio_nombre or "Cotización"} · Link público + PDF',
            'meta': _clp(cot_existente.total_clp),
        })
    elif datos_cotizacion is not None:
        veh = ' '.join(
            p for p in [
                datos_cotizacion.get('vehiculo_marca'),
                datos_cotizacion.get('vehiculo_modelo'),
                str(datos_cotizacion.get('vehiculo_anio') or ''),
            ] if p
        ).strip()
        det_cot = f'{datos_cotizacion["servicio_nombre"]}' + (f' ({veh})' if veh else '') + ' · Link público + PDF'
        filas.append({
            'id': 'documento',
            'titulo': 'Cotización a emitir',
            'detalle': det_cot,
            'meta': _clp(datos_cotizacion['total_clp']),
        })
    filas.append({'id': 'mensaje', 'titulo': 'Mensaje', 'detalle': mensaje, 'meta': ''})

    propuesta = {
        'accion': 'mensaje',
        'caso_id': caso_id,
        'conversacion_id': conv.id if conv else None,
        'cotizacion_id': cotizacion_id,
        'datos_cotizacion': datos_cotizacion,
        'incluir_link_publico': incluir_link,
        'incluir_pdf': incluir_pdf,
        'modo_canal': canal_info['modo'],
        'envio_automatico': canal_info['envio_automatico'],
        'canal_label': canal_info['canal_label'],
        'destinatario': dest,
        'telefono': telefono,
        'email': email,
        'texto': mensaje,
    }

    doc_txt = ' con cotización, link público y PDF' if tiene_doc else ''
    if canal_info['envio_automatico']:
        resumen = f'Al aprobar, envío este mensaje{doc_txt} a {dest} por {canal_info["canal_label"]}.'
        etiqueta = 'Aprobar y enviar'
    else:
        resumen = (
            f'Al aprobar, preparo todo{doc_txt} y abro WhatsApp listo para enviárselo a {dest} en un toque.'
        )
        etiqueta = 'Aprobar y abrir WhatsApp'

    confirmacion = {'etiqueta': etiqueta, 'tipo': 'accion'}
    permiso = {
        'tipo': 'mensaje',
        'titulo': f'Enviar {"cotización" if tiene_doc else "mensaje"} a {dest}',
        'accion_etiqueta': etiqueta,
        'resumen': resumen,
        'envio_automatico': canal_info['envio_automatico'],
        'canal': canal_info['canal_label'],
        'incluye_documento': tiene_doc,
        'detalles': filas,
    }
    return propuesta, resumen, filas, confirmacion, permiso


def ejecutar_envio_cliente(
    taller,
    hilo,
    propuesta: dict[str, Any],
    user,
    *,
    resolver_conversacion_fn,
) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.models import AgenteDuenoAvisoCliente
    from mecanimovilapp.apps.chat.models import Message

    dest = propuesta.get('destinatario') or 'Cliente'
    telefono = str(propuesta.get('telefono') or '').strip()
    email = str(propuesta.get('email') or '').strip()
    texto_base = str(propuesta.get('texto') or '').strip()
    incluir_link = bool(propuesta.get('incluir_link_publico', True))
    incluir_pdf = bool(propuesta.get('incluir_pdf', True))

    conv = resolver_conversacion_fn(
        taller,
        user,
        conversacion_id=propuesta.get('conversacion_id'),
        caso_id=propuesta.get('caso_id') or '',
        telefono=telefono,
        cliente_nombre=dest,
    )

    # 1. Emitir o cargar la cotización real con link público y URL de PDF si corresponde
    cot, link_publico, pdf_url = emitir_o_cargar_cotizacion(
        taller,
        user,
        cotizacion_id=propuesta.get('cotizacion_id'),
        datos_cotizacion=propuesta.get('datos_cotizacion'),
        cliente_nombre=dest,
        telefono=telefono,
        conversacion=conv,
    )
    texto_final = armar_mensaje_completo(
        texto_base,
        link_publico=link_publico,
        pdf_url=pdf_url,
        incluir_link=incluir_link,
        incluir_pdf=incluir_pdf,
    )

    AgenteDuenoAvisoCliente.objects.create(
        taller=taller,
        caso_id=propuesta.get('caso_id') or (f'cotizacion:{cot.id}' if cot else ''),
        destinatario=dest[:200],
        telefono=telefono[:30],
        texto=texto_final[:2000],
    )

    enlace = (
        {
            'cotizacion_id': cot.id,
            'busqueda_pendiente': False,
            'titulo': f'Cotización #{cot.numero_publico or cot.id}',
            'descripcion': cot.servicio_nombre or 'Cotización emitida',
            'es_borrador': False,
        }
        if cot is not None
        else None
    )
    doc_fields = {
        'link_publico': link_publico or None,
        'pdf_url': pdf_url or None,
        'documento_url': (pdf_url or link_publico) or None,
        'enlace': enlace,
    }

    wa_id = normalizar_wa_id(telefono)
    canal_info = evaluar_cascada_canal(taller, user, conv=conv, telefono=telefono, email=email)
    modo = canal_info['modo']

    # --- Nivel 1a: Conversación omnicanal abierta del taller ---
    if modo == 'omnichannel_conv' and conv is not None:
        message = Message.objects.create(
            conversation=conv,
            sender=user,
            content=texto_final,
            direction='outbound',
            channel_metadata={
                'enviado_por_agente_dueno': True,
                'cotizacion_id': cot.id if cot else None,
                'link_publico': link_publico or None,
                'pdf_url': pdf_url or None,
            },
        )
        conv.updated_at = timezone.now()
        conv.save(update_fields=['updated_at'])
        try:
            from mecanimovilapp.apps.omnichannel.tasks import send_meta_message
            send_meta_message.delay(message.id)
            return {
                'haciendo': f'Envié el mensaje por {canal_info["canal_label"]}',
                'titulo': 'Mensaje enviado',
                'resumen': f'Listo: envié el mensaje a {dest} por {canal_info["canal_label"]}.',
                'filas': [{'id': f'msg:{message.id}', 'titulo': dest, 'detalle': texto_final, 'meta': canal_info['canal_label']}],
                **doc_fields,
            }
        except Exception:
            logger.exception('Agente envio: fallo send_meta_message msg=%s; probando fallback', message.id)

    # --- Nivel 1b: WhatsApp Business propio del taller (directo por Graph API) ---
    if wa_id and modo in ('whatsapp_taller_directo', 'omnichannel_conv'):
        conn_wa = _conexion_whatsapp_taller(taller, user)
        if conn_wa is not None:
            try:
                ok_wa, _err = _enviar_whatsapp_graph(
                    phone_number_id=conn_wa.phone_number_id,
                    access_token=conn_wa.access_token,
                    wa_id=wa_id,
                    texto=texto_final,
                    pdf_url=pdf_url if incluir_pdf else '',
                    caption_pdf=f'Cotización {taller.nombre}' if cot else '',
                )
                if ok_wa:
                    return {
                        'haciendo': 'Envié por WhatsApp Business del taller',
                        'titulo': 'Enviado por WhatsApp',
                        'resumen': f'Listo: envié el mensaje{" y el PDF de la cotización" if pdf_url else ""} a {dest} desde el WhatsApp Business del taller.',
                        'filas': [{'id': 'wa_taller', 'titulo': dest, 'detalle': texto_final, 'meta': 'WhatsApp Business del taller'}],
                        **doc_fields,
                    }
            except Exception:
                logger.exception('Agente envio: fallo WhatsApp directo del taller')

    # --- Nivel 2: Número WhatsApp central de plataforma MecaniMovil ---
    plat_phone_id, plat_token = _credenciales_whatsapp_plataforma()
    if wa_id and plat_phone_id and plat_token:
        texto_plat = (
            texto_final
            if taller.nombre.lower() in texto_final.lower()
            else f'*{taller.nombre}*\n{texto_final}'
        )
        try:
            ok_plat, _err = _enviar_whatsapp_graph(
                phone_number_id=plat_phone_id,
                access_token=plat_token,
                wa_id=wa_id,
                texto=texto_plat,
                pdf_url=pdf_url if incluir_pdf else '',
                caption_pdf=f'Cotización de {taller.nombre}' if cot else '',
            )
            if ok_plat:
                return {
                    'haciendo': 'Envié por WhatsApp central MecaniMovil',
                    'titulo': 'Enviado por WhatsApp',
                    'resumen': (
                        f'Listo: envié el mensaje{" y el PDF de la cotización" if pdf_url else ""} a {dest} '
                        'vía WhatsApp central de MecaniMovil en nombre del taller.'
                    ),
                    'filas': [{'id': 'wa_plataforma', 'titulo': dest, 'detalle': texto_plat, 'meta': 'WhatsApp MecaniMovil'}],
                    **doc_fields,
                }
        except Exception:
            logger.exception('Agente envio: fallo WhatsApp central MecaniMovil')

    # --- Nivel 3: Chat in-app activo ---
    if conv is not None and conv.source_channel == 'APP':
        message = Message.objects.create(
            conversation=conv,
            sender=user,
            content=texto_final,
            direction='outbound',
            channel_metadata={
                'enviado_por_agente_dueno': True,
                'cotizacion_id': cot.id if cot else None,
                'link_publico': link_publico or None,
                'pdf_url': pdf_url or None,
            },
        )
        conv.updated_at = timezone.now()
        conv.save(update_fields=['updated_at'])
        return {
            'haciendo': 'Envié por Chat de la app',
            'titulo': 'Mensaje enviado',
            'resumen': f'Listo: envié el mensaje a {dest} por el Chat de la app.',
            'filas': [{'id': f'msg:{message.id}', 'titulo': dest, 'detalle': texto_final, 'meta': 'Chat de la app'}],
            'abrir_whatsapp': {'telefono': telefono, 'texto': texto_final, 'auto_abrir': False} if wa_id else None,
            **doc_fields,
        }

    # --- Nivel 4: Correo electrónico ---
    enviado_email = False
    if email and _email_real_disponible():
        try:
            enviado_email = _enviar_email_cliente(
                taller,
                email=email,
                destinatario=dest,
                texto=texto_final,
                cotizacion=cot,
            )
        except Exception:
            logger.exception('Agente envio: fallo envio por correo a %s', email)

    if enviado_email:
        extra_wa = ' También dejé listo WhatsApp por si quieres reforzarlo en un toque.' if wa_id else ''
        return {
            'haciendo': 'Envié por correo electrónico',
            'titulo': 'Enviado por correo',
            'resumen': (
                f'Listo: envié el mensaje{" con el PDF adjunto" if cot else ""} a {dest} ({email}).{extra_wa}'
            ),
            'filas': [{'id': 'email', 'titulo': dest, 'detalle': texto_final, 'meta': email}],
            'abrir_whatsapp': {'telefono': telefono, 'texto': texto_final, 'auto_abrir': False} if wa_id else None,
            **doc_fields,
        }

    # --- Nivel 5: Apertura directa automática de WhatsApp en 1 toque ---
    if wa_id:
        resumen = (
            f'Listo: emití la cotización con su link público y PDF y abro WhatsApp con el mensaje completo para {dest}.'
            if cot is not None
            else f'Listo: abro WhatsApp con el mensaje completo para {dest} para enviarlo en un toque.'
        )
        filas = [{'id': 'mensaje', 'titulo': dest, 'detalle': texto_final, 'meta': telefono}]
        if cot is not None:
            filas.insert(0, {
                'id': f'cot:{cot.id}',
                'titulo': f'Cotización {cot.numero_publico or cot.id}',
                'detalle': cot.servicio_nombre or 'Cotización emitida',
                'meta': _clp(cot.total_clp),
            })
        return {
            'haciendo': 'Abriendo WhatsApp listo para enviar',
            'titulo': 'WhatsApp listo para enviar',
            'resumen': resumen,
            'abrir_whatsapp': {'telefono': telefono, 'texto': texto_final, 'auto_abrir': True},
            'filas': filas,
            **doc_fields,
        }

    return {
        'titulo': 'Falta dato de contacto',
        'resumen': f'No pude completar el envío a {dest} porque no tengo un teléfono ni correo válido.',
        **doc_fields,
    }
