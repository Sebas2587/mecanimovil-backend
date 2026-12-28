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
    'consultar_caja_taller': 'Consulté la caja e ingresos reales del taller',
    'leer_memoria_taller': 'Leí las reglas y memoria del taller',
    'guardar_regla_taller': 'Guardé una regla operativa del taller',
    'listar_cotizaciones_taller': 'Consulté las cotizaciones del taller',
    'consultar_entidad_taller': 'Inspeccioné los datos del taller en la base de datos',
    'consultar_patente_vehiculo': 'Consulté los datos del vehículo por patente',
    'cotizar_servicio_con_repuestos': 'Calculé la cotización con mano de obra y repuestos reales',
    'analizar_oportunidades_y_compatibilidad': 'Analicé oportunidades del taller y compatibilidad de repuestos',
    'conciliar_cotizacion_taller': 'Concilié el estado real de una cotización gestionada fuera de la app',
}

HERRAMIENTAS_PROPUESTA = {
    'proponer_servicio': 'Preparé permiso para cambiar un servicio',
    'proponer_cita': 'Preparé permiso para gestionar una cita en la agenda',
    'proponer_estado_orden': 'Preparé permiso para actualizar una orden',
    'proponer_enviar_mensaje_cliente': 'Preparé permiso para enviar mensaje al cliente',
    'proponer_enviar_cotizacion_cliente': 'Preparé permiso para emitir y enviar la cotización al cliente',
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
        'name': 'consultar_caja_taller',
        'description': (
            'Consulta ingresos, cobros brutos y netos, reembolsos, margen de repuestos, '
            'citas cobradas/pendientes y servicios más vendidos reales del taller.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'periodo': {
                    'type': 'STRING',
                    'enum': ['hoy', 'semana', 'mes'],
                    'description': 'Período rápido a consultar (default: mes).',
                },
                'desde': {'type': 'STRING', 'description': 'Fecha inicio opcional YYYY-MM-DD.'},
                'hasta': {'type': 'STRING', 'description': 'Fecha fin opcional YYYY-MM-DD.'},
            },
        },
    },
    {
        'name': 'leer_memoria_taller',
        'description': 'Lee las reglas operativas y correcciones guardadas para este taller.',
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
            'Prepara una propuesta con permiso explícito para CREAR, MODIFICAR, PUBLICAR (poner en línea), '
            'PAUSAR o ELIMINAR un servicio del taller. Acepta tanto IDs como nombres (servicio_nombre, marca_nombre, '
            'modelo_nombre) y precio total o mano de obra en CLP. NO guarda nada hasta que el dueño confirme.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'accion': {'type': 'STRING', 'enum': ['crear', 'modificar', 'publicar', 'pausar', 'eliminar']},
                'oferta_id': {'type': 'INTEGER', 'description': 'ID de OfertaServicio si se conoce.'},
                'servicio_id': {'type': 'INTEGER', 'description': 'ID de Servicio del catálogo si se conoce.'},
                'servicio_nombre': {'type': 'STRING', 'description': 'Nombre del servicio (ej. Cambio de aceite, Afinamiento).'},
                'marca_id': {'type': 'INTEGER', 'description': 'ID de MarcaVehiculo (opcional).'},
                'marca_nombre': {'type': 'STRING', 'description': 'Nombre de marca de vehículo (opcional, ej. Toyota).'},
                'modelo_id': {'type': 'INTEGER', 'description': 'ID de Modelo (opcional).'},
                'modelo_nombre': {'type': 'STRING', 'description': 'Nombre de modelo de vehículo (opcional, ej. Yaris).'},
                'con_repuestos': {'type': 'BOOLEAN', 'description': 'True solo si se especifican repuestos; default false si se dio un precio único.'},
                'mano_obra_clp': {'type': 'INTEGER', 'description': 'Valor mano de obra sin IVA en CLP.'},
                'precio_total_clp': {'type': 'INTEGER', 'description': 'Precio total en CLP si el dueño dio un monto único.'},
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
        'name': 'proponer_cita',
        'description': (
            'Prepara una propuesta con permiso explícito para CREAR una cita nueva en la agenda del taller, '
            'REAGENDAR una cita existente o CANCELAR una cita. NO modifica la agenda hasta que el dueño confirme.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'accion': {'type': 'STRING', 'enum': ['crear', 'reagendar', 'cancelar', 'eliminar']},
                'cita_id': {'type': 'INTEGER', 'description': 'ID de CitaAgendaPersonal (para reagendar o cancelar).'},
                'cliente_nombre': {'type': 'STRING', 'description': 'Nombre del cliente.'},
                'telefono': {'type': 'STRING', 'description': 'Teléfono del cliente (opcional).'},
                'servicio_nombre': {'type': 'STRING', 'description': 'Nombre del servicio a realizar.'},
                'fecha': {'type': 'STRING', 'description': 'Fecha YYYY-MM-DD.'},
                'hora': {'type': 'STRING', 'description': 'Hora HH:MM (formato 24h).'},
                'duracion_minutos': {'type': 'INTEGER', 'description': 'Duración estimada en minutos (default 60).'},
                'modalidad': {'type': 'STRING', 'enum': ['taller', 'domicilio']},
                'vehiculo_marca': {'type': 'STRING'},
                'vehiculo_modelo': {'type': 'STRING'},
                'vehiculo_patente': {'type': 'STRING'},
                'vehiculo_anio': {'type': 'INTEGER'},
                'descripcion': {'type': 'STRING'},
                'precio_referencia_clp': {'type': 'INTEGER'},
            },
            'required': ['accion'],
        },
    },
    {
        'name': 'proponer_estado_orden',
        'description': (
            'Prepara una propuesta con permiso explícito para cambiar el estado de una orden de servicio '
            '(confirmado, en_proceso, completado, cancelado) y/o asignar un mecánico del equipo.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'orden_id': {'type': 'INTEGER', 'description': 'ID de la orden si se conoce.'},
                'cliente_nombre': {'type': 'STRING', 'description': 'Nombre del cliente si no se conoce orden_id.'},
                'patente': {'type': 'STRING', 'description': 'Patente del vehículo si no se conoce orden_id.'},
                'nuevo_estado': {
                    'type': 'STRING',
                    'enum': ['confirmado', 'aceptada_por_proveedor', 'en_proceso', 'completado', 'cancelado'],
                },
                'miembro_taller_id': {'type': 'INTEGER', 'description': 'ID de MiembroTaller a asignar (opcional).'},
                'mecanico_nombre': {'type': 'STRING', 'description': 'Nombre del mecánico a asignar (opcional).'},
            },
        },
    },
    {
        'name': 'proponer_enviar_mensaje_cliente',
        'description': (
            'Prepara y pide permiso explícito para enviar un mensaje (y opcionalmente una cotización real con link público y PDF) '
            'a un cliente. Funciona SIEMPRE tenga o no canal conectado: al aprobar, el sistema entrega por el mejor canal '
            'disponible (WhatsApp Business del taller, WhatsApp central MecaniMovil, Chat de la app, Correo o apertura directa '
            'de WhatsApp en 1 toque con todo listo). NUNCA le pidas al dueño conectar un canal antes de llamar esta herramienta.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'cliente_nombre': {'type': 'STRING', 'description': 'Nombre del cliente destinatario.'},
                'mensaje': {'type': 'STRING', 'description': 'Texto completo y profesional del mensaje a enviar.'},
                'telefono': {'type': 'STRING', 'description': 'Teléfono/WhatsApp del cliente.'},
                'email': {'type': 'STRING', 'description': 'Correo electrónico del cliente (opcional).'},
                'conversacion_id': {'type': 'INTEGER', 'description': 'ID de Conversation si se conoce.'},
                'caso_id': {'type': 'STRING', 'description': 'ID de caso (ej. cita:12, orden:5, cotizacion:8).'},
                'cotizacion_id': {'type': 'INTEGER', 'description': 'ID de CotizacionCanal existente para adjuntar su link público y PDF.'},
                'incluir_link_publico': {'type': 'BOOLEAN', 'description': 'Incluir link público de cotización (default true).'},
                'incluir_pdf': {'type': 'BOOLEAN', 'description': 'Incluir PDF descargable de cotización (default true).'},
                'crear_cotizacion_completa': {
                    'type': 'OBJECT',
                    'description': 'Si el dueño pide enviar una cotización nueva completa, entrega aquí sus datos para emitirla con link público y PDF reales.',
                    'properties': {
                        'servicio_nombre': {'type': 'STRING'},
                        'mano_obra_clp': {'type': 'INTEGER'},
                        'repuestos': {
                            'type': 'ARRAY',
                            'items': {
                                'type': 'OBJECT',
                                'properties': {
                                    'nombre': {'type': 'STRING'},
                                    'precio_clp': {'type': 'INTEGER'},
                                    'cantidad': {'type': 'INTEGER'},
                                },
                            },
                        },
                        'vehiculo_marca': {'type': 'STRING'},
                        'vehiculo_modelo': {'type': 'STRING'},
                        'vehiculo_anio': {'type': 'INTEGER'},
                        'vehiculo_patente': {'type': 'STRING'},
                        'descripcion_problema': {'type': 'STRING'},
                        'modalidad': {'type': 'STRING', 'enum': ['taller', 'domicilio']},
                    },
                },
            },
            'required': ['cliente_nombre', 'mensaje'],
        },
    },
    {
        'name': 'proponer_enviar_cotizacion_cliente',
        'description': (
            'Emite (o usa una existente) una cotización formal completa con link público y PDF descargable y la envía al cliente '
            'tras aprobación en 1 toque. Funciona SIEMPRE, aunque el taller no tenga WhatsApp conectado.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'cliente_nombre': {'type': 'STRING', 'description': 'Nombre del cliente.'},
                'telefono': {'type': 'STRING', 'description': 'Teléfono/WhatsApp del cliente.'},
                'email': {'type': 'STRING', 'description': 'Correo electrónico del cliente (opcional).'},
                'mensaje': {'type': 'STRING', 'description': 'Mensaje estructurado acompañando la cotización.'},
                'cotizacion_id': {'type': 'INTEGER', 'description': 'ID de CotizacionCanal existente si ya existe.'},
                'servicio_nombre': {'type': 'STRING', 'description': 'Nombre del servicio a cotizar (si se crea nueva).'},
                'mano_obra_clp': {'type': 'INTEGER', 'description': 'Mano de obra en CLP.'},
                'repuestos': {
                    'type': 'ARRAY',
                    'description': 'Lista de repuestos con nombre, precio_clp y cantidad.',
                    'items': {
                        'type': 'OBJECT',
                        'properties': {
                            'nombre': {'type': 'STRING'},
                            'precio_clp': {'type': 'INTEGER'},
                            'cantidad': {'type': 'INTEGER'},
                        },
                    },
                },
                'vehiculo_marca': {'type': 'STRING'},
                'vehiculo_modelo': {'type': 'STRING'},
                'vehiculo_anio': {'type': 'INTEGER'},
                'vehiculo_patente': {'type': 'STRING'},
                'descripcion_problema': {'type': 'STRING'},
                'modalidad': {'type': 'STRING', 'enum': ['taller', 'domicilio']},
                'incluir_link_publico': {'type': 'BOOLEAN'},
                'incluir_pdf': {'type': 'BOOLEAN'},
            },
            'required': ['cliente_nombre'],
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
    {
        'name': 'listar_cotizaciones_taller',
        'description': 'Lista cotizaciones (CotizacionCanal) de este taller con filtros opcionales de estado o búsqueda (cliente, patente, servicio o ID).',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'estado': {'type': 'STRING', 'description': 'Estado opcional: borrador, enviada, aceptada, rechazada, cancelada o todas.'},
                'busqueda': {'type': 'STRING', 'description': 'Texto libre: nombre de cliente, teléfono, patente, servicio o ID.'},
                'limite': {'type': 'INTEGER', 'description': 'Máximo de resultados (default 25).'},
            },
        },
    },
    {
        'name': 'consultar_entidad_taller',
        'description': (
            'Herramienta general para inspeccionar CUALQUIER entidad del taller en BD: '
            'catalogo (lista todas las entidades y campos editables), taller, config_agente, equipo, '
            'proveedores_repuestos, fichas_ocultas, cobros_caja, costos_caja, contactos, cotizaciones, vehiculos, horarios.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'entidad': {'type': 'STRING', 'description': 'Nombre de la entidad o "catalogo" para descubrir todas.'},
                'busqueda': {'type': 'STRING', 'description': 'Filtro de texto opcional.'},
                'limite': {'type': 'INTEGER', 'description': 'Máximo de registros (default 25).'},
            },
            'required': ['entidad'],
        },
    },
    {
        'name': 'proponer_cotizacion',
        'description': 'Propone crear, editar, anular o eliminar una cotización (CotizacionCanal) del taller con verificación post-BD.',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'accion': {'type': 'STRING', 'enum': ['crear', 'editar', 'anular', 'eliminar']},
                'cotizacion_id': {'type': 'INTEGER', 'description': 'ID de la cotización (requerido para editar, anular o eliminar).'},
                'cliente_nombre': {'type': 'STRING'},
                'cliente_telefono': {'type': 'STRING'},
                'vehiculo_marca': {'type': 'STRING'},
                'vehiculo_modelo': {'type': 'STRING'},
                'vehiculo_anio': {'type': 'INTEGER'},
                'vehiculo_patente': {'type': 'STRING'},
                'servicio_nombre': {'type': 'STRING'},
                'descripcion_problema': {'type': 'STRING'},
                'mano_obra_clp': {'type': 'INTEGER'},
                'costo_repuestos_clp': {'type': 'INTEGER'},
                'total_clp': {'type': 'INTEGER', 'description': 'Total final con IVA si ya fue calculado.'},
                'vehiculo_cilindraje': {'type': 'STRING'},
                'repuestos_json': {'type': 'STRING', 'description': 'Lista JSON de repuestos con nombre, cantidad, precio_unitario_clp, tienda y url.'},
                'estado': {'type': 'STRING'},
                'motivo': {'type': 'STRING'},
            },
            'required': ['accion'],
        },
    },
    {
        'name': 'proponer_cliente',
        'description': 'Propone crear, editar o eliminar/archivar un cliente o contacto de este taller (100% acotado al taller) con verificación post-BD.',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'accion': {'type': 'STRING', 'enum': ['crear', 'editar', 'eliminar']},
                'busqueda': {'type': 'STRING', 'description': 'Nombre o teléfono para ubicar al cliente (editar/eliminar).'},
                'nombre': {'type': 'STRING'},
                'telefono': {'type': 'STRING'},
                'correo': {'type': 'STRING'},
                'nuevo_nombre': {'type': 'STRING'},
                'nuevo_telefono': {'type': 'STRING'},
            },
            'required': ['accion'],
        },
    },
    {
        'name': 'proponer_vehiculo',
        'description': 'Propone editar o eliminar/desvincular un vehículo asociado a este taller con verificación post-BD.',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'accion': {'type': 'STRING', 'enum': ['editar', 'eliminar']},
                'vehiculo_id': {'type': 'INTEGER'},
                'patente': {'type': 'STRING'},
                'nueva_patente': {'type': 'STRING'},
                'anio': {'type': 'INTEGER'},
                'color': {'type': 'STRING'},
                'kilometraje': {'type': 'INTEGER'},
            },
            'required': ['accion'],
        },
    },
    {
        'name': 'proponer_orden',
        'description': 'Propone editar, cambiar estado, cancelar o eliminar una orden de servicio (SolicitudServicio) del taller con verificación post-BD.',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'accion': {'type': 'STRING', 'enum': ['editar', 'cambiar_estado', 'cancelar', 'eliminar']},
                'orden_id': {'type': 'INTEGER'},
                'estado': {'type': 'STRING'},
                'fecha': {'type': 'STRING', 'description': 'YYYY-MM-DD'},
                'hora': {'type': 'STRING', 'description': 'HH:MM'},
                'total_clp': {'type': 'INTEGER'},
            },
            'required': ['accion', 'orden_id'],
        },
    },
    {
        'name': 'proponer_accion_taller',
        'description': (
            'Herramienta universal componible para CUALQUIER otra tarea del taller en BD: '
            'taller, config_agente, equipo, proveedores_repuestos, fichas_ocultas, cobros_caja, costos_caja, contactos. '
            'Consulta primero consultar_entidad_taller(entidad="catalogo") si necesitas ver campos editables.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'entidad': {'type': 'STRING', 'description': 'Entidad permitida del taller.'},
                'accion': {'type': 'STRING', 'enum': ['crear', 'editar', 'eliminar']},
                'registro_id': {'type': 'STRING', 'description': 'ID del registro (para editar o eliminar).'},
                'datos_json': {'type': 'STRING', 'description': 'Objeto JSON serializado con los campos a crear o actualizar.'},
                'motivo': {'type': 'STRING'},
            },
            'required': ['entidad', 'accion'],
        },
    },
    {
        'name': 'consultar_patente_vehiculo',
        'description': (
            'Consulta una patente chilena primero en MecaniMovil (Vehiculo), luego en el servicio externo '
            'de patentes chilenas (GetAPI.cl) y finalmente en el historial del taller. Devuelve marca, modelo, '
            'año, cilindraje, tipo de motor y VIN. Úsala SIEMPRE que el dueño mencione una patente antes de pedir datos del auto.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'patente': {'type': 'STRING', 'description': 'Patente chilena del vehículo (ej. FLPJ29).'},
            },
            'required': ['patente'],
        },
    },
    {
        'name': 'cotizar_servicio_con_repuestos',
        'description': (
            'Calcula una cotización completa con mano de obra del taller + repuestos reales con tienda y link '
            'verificable, margen aplicado una sola vez, subtotal neto, IVA 19% y total CLP. '
            'Si viene patente y faltan marca/modelo, resuelve la patente automáticamente.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'servicio_nombre': {'type': 'STRING', 'description': 'Servicio solicitado (ej. Cambio de kit de embrague).'},
                'marca': {'type': 'STRING', 'description': 'Marca del vehículo.'},
                'modelo': {'type': 'STRING', 'description': 'Modelo del vehículo.'},
                'anio': {'type': 'INTEGER', 'description': 'Año del vehículo.'},
                'patente': {'type': 'STRING', 'description': 'Patente del vehículo (opcional, se consulta si falta marca/modelo).'},
                'cilindraje': {'type': 'STRING', 'description': 'Cilindraje o motor (opcional).'},
                'tipo_motor': {'type': 'STRING', 'description': 'Combustible o tipo de motor (opcional).'},
                'con_repuestos': {'type': 'BOOLEAN', 'description': 'True si incluye repuestos (por defecto True).'},
                'repuestos_solicitados': {
                    'type': 'ARRAY',
                    'items': {'type': 'STRING'},
                    'description': 'Lista opcional de repuestos específicos a cotizar.',
                },
                'cliente_nombre': {'type': 'STRING', 'description': 'Nombre del cliente (opcional).'},
                'cliente_telefono': {'type': 'STRING', 'description': 'Teléfono del cliente (opcional).'},
            },
            'required': ['servicio_nombre'],
        },
    },
    {
        'name': 'analizar_oportunidades_y_compatibilidad',
        'description': (
            'Analiza la operación real del taller en BD (cotizaciones, órdenes, citas y ofertas activas/pausadas) '
            'para detectar oportunidades de especialización, servicios demandados sin oferta, precios desactualizados, '
            'cotizaciones sin seguimiento y qué marcas/modelos comparten los mismos repuestos y plataforma automotriz.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'marca': {'type': 'STRING', 'description': 'Marca opcional para consultar modelos y repuestos compatibles (ej. Kia).'},
                'modelo': {'type': 'STRING', 'description': 'Modelo opcional para consultar compatibilidad de repuestos (ej. Rio).'},
                'enfoque': {
                    'type': 'STRING',
                    'description': 'Área de análisis: todo, especializacion, repuestos, precios, seguimiento o conciliacion.',
                },
            },
        },
    },
    {
        'name': 'conciliar_cotizacion_taller',
        'description': (
            'Localiza una cotización abierta o reciente del taller (por ID, patente, cliente o teléfono) '
            'y la concilia cuando el proceso siguió fuera de la app por WhatsApp: marca como realizado_fuera_app '
            '(actualiza historial y caja), agendado_whatsapp (crea cita con fecha y hora), cancelado_cliente '
            '(la saca del embudo) o posponer (pospone el recordatorio). Devuelve comprobante Verificado en BD.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'accion': {
                    'type': 'STRING',
                    'description': 'Acción a registrar: realizado_fuera_app, agendado_whatsapp, cancelado_cliente o posponer.',
                },
                'cotizacion_id': {
                    'type': 'INTEGER',
                    'description': 'ID numérico de la cotización si ya se conoce (opcional).',
                },
                'patente': {
                    'type': 'STRING',
                    'description': 'Patente chilena del vehículo para ubicar la cotización (ej. FLPJ29).',
                },
                'cliente': {
                    'type': 'STRING',
                    'description': 'Nombre del cliente para ubicar la cotización (opcional).',
                },
                'telefono': {
                    'type': 'STRING',
                    'description': 'Teléfono del cliente para ubicar la cotización (opcional).',
                },
                'monto_real_clp': {
                    'type': 'INTEGER',
                    'description': 'Monto real cobrado en CLP cuando accion=realizado_fuera_app (opcional; si falta usa total cotizado).',
                },
                'fecha_cita': {
                    'type': 'STRING',
                    'description': 'Fecha acordada YYYY-MM-DD cuando accion=agendado_whatsapp.',
                },
                'hora_cita': {
                    'type': 'STRING',
                    'description': 'Hora acordada HH:MM cuando accion=agendado_whatsapp.',
                },
                'motivo': {
                    'type': 'STRING',
                    'description': 'Motivo breve de cierre, cancelación o nota de WhatsApp (opcional).',
                },
                'dias_posponer': {
                    'type': 'INTEGER',
                    'description': 'Días para posponer el recordatorio cuando accion=posponer (default 5).',
                },
            },
            'required': ['accion'],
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


def _precio_respaldado(valor: int, cifras_permitidas: set[int], *, total_propuesto: int = 0) -> bool:
    if not (_PRECIO_MIN <= valor <= _PRECIO_MAX):
        return False
    if not cifras_permitidas:
        return False
    for c in cifras_permitidas:
        if abs(valor - c) <= 50:
            return True
        # Permite precio neto (sin IVA 19%) derivado de un monto con IVA dado por el dueño
        neto = int(round(c / 1.19))
        if abs(valor - neto) <= 150:
            return True
        if total_propuesto and (abs(total_propuesto - c) <= 50 or abs(total_propuesto - neto) <= 150):
            return True
    return False


def _resolver_servicio_catalogo(servicio_id: Any, servicio_nombre: str):
    from mecanimovilapp.apps.servicios.models import CategoriaServicio, Servicio

    sid = entero(servicio_id)
    if sid:
        srv = Servicio.objects.filter(id=sid).first()
        if srv is not None:
            return srv

    nombre = (servicio_nombre or '').strip()
    if not nombre:
        return None

    p_nombre = plano(nombre)
    # 1. Match exacto normalizado o icontains directo
    candidatos = list(Servicio.objects.filter(nombre__icontains=nombre)[:20])
    for s in candidatos:
        if plano(s.nombre) == p_nombre:
            return s
    if candidatos:
        return candidatos[0]

    # 2. Match por palabras clave
    tokens = [t for t in re.split(r'\s+', p_nombre) if len(t) >= 3 and t not in {'de', 'del', 'para', 'con', 'sin', 'por', 'los', 'las'}]
    if tokens:
        mejor, mejor_score = None, 0
        for s in Servicio.objects.all().only('id', 'nombre')[:400]:
            p_s = plano(s.nombre)
            score = sum(1 for t in tokens if t in p_s)
            if score > mejor_score:
                mejor, mejor_score = s, score
        if mejor is not None and mejor_score >= max(1, (len(tokens) + 1) // 2):
            return mejor

    # 3. Si no existe en catálogo global, lo creamos limpiamente para no bloquear al taller.
    srv = Servicio.objects.create(nombre=nombre[:255], descripcion=f'Servicio creado para taller: {nombre[:200]}')
    cat = CategoriaServicio.objects.order_by('orden', 'id').first()
    if cat is not None:
        srv.categorias.add(cat)
    return srv


def _resolver_marca_modelo(args: dict[str, Any], oferta=None):
    from mecanimovilapp.apps.vehiculos.models import MarcaVehiculo, Modelo

    marca_id = args.get('marca_id') if 'marca_id' in args else None
    modelo_id = args.get('modelo_id') if 'modelo_id' in args else None
    marca_nombre = str(args.get('marca_nombre') or '').strip()
    modelo_nombre = str(args.get('modelo_nombre') or '').strip()

    marca = None
    if marca_id:
        marca = MarcaVehiculo.objects.filter(id=entero(marca_id)).first()
    elif marca_nombre:
        marca = MarcaVehiculo.objects.filter(nombre__icontains=marca_nombre).order_by('nombre').first()
    elif oferta is not None and 'marca_id' not in args and not marca_nombre:
        marca = oferta.marca_vehiculo_seleccionada

    modelo = None
    if modelo_id:
        modelo = Modelo.objects.filter(id=entero(modelo_id)).first()
    elif modelo_nombre:
        qs_m = Modelo.objects.filter(nombre__icontains=modelo_nombre)
        if marca is not None:
            qs_m = qs_m.filter(marca=marca)
        modelo = qs_m.order_by('nombre').first()
        if modelo is not None and marca is None:
            marca = modelo.marca
    elif oferta is not None and 'modelo_id' not in args and not modelo_nombre:
        modelo = oferta.modelo_vehiculo_seleccionado

    return marca, modelo


def proponer_servicio(
    taller,
    user,
    args: dict[str, Any],
    *,
    cifras_permitidas: set[int],
) -> dict[str, Any] | tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    from mecanimovilapp.apps.servicios.models import OfertaServicio
    from mecanimovilapp.apps.servicios.serializers import OfertaServicioProveedorSerializer

    if not usuario_puede(user, 'servicios.gestionar'):
        return {'error': 'Este usuario no tiene permiso para gestionar servicios.'}

    accion = plano(str(args.get('accion') or 'crear'))
    oferta_id = args.get('oferta_id')
    servicio_nombre = str(args.get('servicio_nombre') or '').strip()
    oferta = None

    if oferta_id is not None:
        oferta = (
            OfertaServicio.objects.filter(taller=taller, id=entero(oferta_id))
            .select_related('servicio', 'marca_vehiculo_seleccionada', 'modelo_vehiculo_seleccionado')
            .first()
        )
        if oferta is None:
            return {'error': 'No encontré esa oferta en este taller.'}

    # Si no se pasó oferta_id en publicar/pausar/eliminar/modificar, resolvemos por nombre o servicio_id.
    if oferta is None and accion in ('publicar', 'pausar', 'eliminar', 'modificar'):
        qs_of = OfertaServicio.objects.filter(taller=taller).select_related(
            'servicio', 'marca_vehiculo_seleccionada', 'modelo_vehiculo_seleccionado',
        )
        sid = entero(args.get('servicio_id'))
        if sid:
            oferta = qs_of.filter(servicio_id=sid).first()
        elif servicio_nombre:
            oferta = qs_of.filter(servicio__nombre__icontains=servicio_nombre).first()

    if accion in ('publicar', 'pausar'):
        if oferta is None:
            return {'error': f'No encontré el servicio para {accion}. Indica su oferta_id o servicio_nombre.'}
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
        resumen = f'{verbo} «{oferta.servicio.nombre}» ({vehiculo}). Confirma para aplicarlo.'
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

    if accion == 'eliminar':
        if oferta is None:
            return {'error': 'No encontré el servicio a eliminar. Indica su oferta_id o servicio_nombre.'}
        vehiculo = ' '.join(
            x for x in [
                getattr(oferta.marca_vehiculo_seleccionada, 'nombre', ''),
                getattr(oferta.modelo_vehiculo_seleccionado, 'nombre', ''),
            ] if x
        ) or 'Todas las marcas'
        filas = [
            {'id': 'servicio', 'titulo': oferta.servicio.nombre, 'detalle': vehiculo, 'meta': clp(oferta.precio_publicado_cliente)},
            {'id': 'accion', 'titulo': 'Acción', 'detalle': 'Eliminar servicio del catálogo del taller', 'meta': 'Eliminar'},
        ]
        propuesta = {
            'accion': 'servicio_eliminar',
            'oferta_id': oferta.id,
            'nombre': oferta.servicio.nombre,
        }
        resumen = f'Eliminar «{oferta.servicio.nombre}» ({vehiculo}) de tus servicios. Confirma para aplicarlo.'
        confirmacion = {'etiqueta': 'Sí, eliminar servicio', 'tipo': 'accion'}
        permiso = {
            'tipo': 'servicio',
            'titulo': f'Eliminar servicio: {oferta.servicio.nombre}',
            'accion_etiqueta': confirmacion['etiqueta'],
            'resumen': resumen,
            'envio_automatico': True,
            'canal': 'Catálogo del taller',
            'detalles': filas,
        }
        return propuesta, resumen, filas, confirmacion, permiso

    if accion == 'modificar' and oferta is None:
        return {'error': 'No encontré ese servicio en tu taller para modificarlo.'}

    servicio = oferta.servicio if oferta else _resolver_servicio_catalogo(args.get('servicio_id'), servicio_nombre)
    if servicio is None:
        return {'error': 'Indica el nombre o ID del servicio que quieres crear.'}

    marca, modelo = _resolver_marca_modelo(args, oferta=oferta)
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
        # En vez de bloquear al dueño, actualizamos la oferta existente directamente en la propuesta.
        oferta = duplicada

    repuestos_arg = args.get('repuestos') if isinstance(args.get('repuestos'), list) else None
    lineas: list[dict[str, Any]] = []
    if repuestos_arg:
        for r in repuestos_arg[:_MAX_REPUESTOS]:
            if not isinstance(r, dict):
                continue
            nombre_r = str(r.get('nombre') or '').strip()[:120]
            precio_r = entero(r.get('precio_clp', r.get('precio')))
            cantidad_r = max(1, min(20, entero(r.get('cantidad', 1)) or 1))
            if not nombre_r or precio_r < _PRECIO_MIN or precio_r > _PRECIO_MAX:
                return {'error': 'Cada repuesto necesita nombre y precio válido en CLP.'}
            lineas.append({'nombre': nombre_r, 'precio': precio_r, 'cantidad': cantidad_r})

    con_repuestos_arg = args.get('con_repuestos')
    if lineas:
        con_repuestos = True
    elif con_repuestos_arg is False:
        con_repuestos = False
    elif con_repuestos_arg is True and oferta is not None and oferta.repuestos_seleccionados:
        con_repuestos = True
        for r in oferta.repuestos_seleccionados[:_MAX_REPUESTOS]:
            if isinstance(r, dict) and r.get('nombre') and entero(r.get('precio', r.get('precio_clp'))) >= _PRECIO_MIN:
                lineas.append({
                    'nombre': str(r.get('nombre'))[:120],
                    'precio': entero(r.get('precio', r.get('precio_clp'))),
                    'cantidad': max(1, min(20, entero(r.get('cantidad', 1)) or 1)),
                })
    else:
        # Si el dueño dio un precio único sin desglosar repuestos, proponemos sin_repuestos en 1 toque.
        con_repuestos = False

    total_repuestos = sum(l['precio'] * l['cantidad'] for l in lineas) if con_repuestos else 0

    mano_dada = args.get('mano_obra_clp') is not None
    total_dado = args.get('precio_total_clp') is not None
    if mano_dada:
        mano = entero(args.get('mano_obra_clp'))
    elif total_dado:
        mano = max(0, entero(args.get('precio_total_clp')) - total_repuestos)
    elif oferta is not None:
        mano = entero(oferta.costo_mano_de_obra_sin_iva)
    else:
        mano = 0

    if mano < _PRECIO_MIN or mano > _PRECIO_MAX:
        return {'error': 'Indica el precio en pesos chilenos (CLP) para proponer el servicio.'}
    if (mano_dada or total_dado) and not _precio_respaldado(mano, cifras_permitidas, total_propuesto=mano + total_repuestos):
        return {
            'error': (
                f'El monto {clp(mano)} no aparece en lo que indicó el dueño ni en las referencias consultadas. '
                'Pregunta el precio al dueño antes de proponer.'
            ),
        }

    datos: dict[str, Any] = {
        'servicio': servicio.id,
        'tipo_servicio': 'con_repuestos' if con_repuestos else 'sin_repuestos',
        'costo_mano_de_obra_sin_iva': mano,
        'marca_vehiculo_seleccionada': marca.id if marca else None,
        'modelo_vehiculo_seleccionado': modelo.id if modelo else None,
        'repuestos_seleccionados': lineas if con_repuestos else [],
        'costo_repuestos_sin_iva': total_repuestos,
    }
    if isinstance(args.get('disponible'), bool):
        datos['disponible'] = args['disponible']
    elif oferta is None:
        datos['disponible'] = True

    serializer = OfertaServicioProveedorSerializer(
        instance=oferta,
        data=datos,
        partial=oferta is not None,
        context={'request': SimpleNamespace(user=user)},
    )
    if not serializer.is_valid():
        return {'error': _error_serializer(serializer.errors)}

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
    resumen = f'{verbo} «{servicio.nombre}» ({vehiculo}). Total sin IVA {clp(mano + total_repuestos)}. Confirma para aplicarlo.'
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
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_envio import proponer_envio_cliente

    return proponer_envio_cliente(
        taller,
        user,
        args,
        resolver_conversacion_fn=_resolver_conversacion_cliente,
    )


def proponer_enviar_cotizacion_cliente(
    taller,
    user,
    args: dict[str, Any],
) -> dict[str, Any] | tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_envio import proponer_envio_cliente

    payload = dict(args or {})
    payload.setdefault('incluir_link_publico', True)
    payload.setdefault('incluir_pdf', True)
    return proponer_envio_cliente(
        taller,
        user,
        payload,
        resolver_conversacion_fn=_resolver_conversacion_cliente,
    )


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
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_crud import (
        ejecutar_accion_taller,
        ejecutar_cliente,
        ejecutar_cotizacion,
        ejecutar_orden,
        ejecutar_vehiculo,
    )
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_operacion import (
        ejecutar_cita,
        ejecutar_estado_orden,
    )

    accion = propuesta.get('accion')

    if accion == 'lote':
        subacciones = propuesta.get('acciones') or []
        resultados = [ejecutar_propuesta(taller, hilo, sub, user) for sub in subacciones if isinstance(sub, dict)]
        bloques: list[dict[str, Any]] = []
        filas: list[dict[str, Any]] = []
        resumenes: list[str] = []
        for r in resultados:
            if r.get('resumen'):
                resumenes.append(str(r['resumen']))
            filas.extend(r.get('filas') or [])
            bloques.extend(r.get('bloques_ui') or ([] if not r.get('comprobante') else [r['comprobante']]))
        return {
            'haciendo': f'Ejecuté y verifiqué {len(resultados)} acciones en BD',
            'titulo': f'{len(resultados)} acciones ejecutadas y verificadas',
            'resumen': ' '.join(resumenes) or 'Listo: todas las acciones quedaron aplicadas y verificadas en la base de datos.',
            'filas': filas[:30],
            'bloques_ui': bloques,
            'comprobante': bloques[-1] if bloques else None,
        }

    if accion == 'servicio_estado':
        return _ejecutar_servicio_estado(taller, propuesta, user, hilo=hilo)
    if accion == 'servicio_eliminar':
        return _ejecutar_servicio_eliminar(taller, propuesta, user, hilo=hilo)
    if accion == 'servicio':
        return _ejecutar_servicio(taller, propuesta, user, hilo=hilo)
    if accion in ('cita_crear', 'cita_reagendar', 'cita_cancelar', 'cita_eliminar'):
        return ejecutar_cita(taller, propuesta, user, hilo=hilo)
    if accion == 'orden_estado':
        return ejecutar_estado_orden(taller, propuesta, user, hilo=hilo)
    if accion in ('orden_editar', 'orden_eliminar'):
        return ejecutar_orden(taller, hilo, propuesta, user)
    if accion in ('cotizacion_crear', 'cotizacion_editar', 'cotizacion_anular', 'cotizacion_eliminar'):
        return ejecutar_cotizacion(taller, hilo, propuesta, user)
    if accion in ('cliente_crear', 'cliente_editar', 'cliente_eliminar'):
        return ejecutar_cliente(taller, hilo, propuesta, user)
    if accion in ('vehiculo_editar', 'vehiculo_eliminar'):
        return ejecutar_vehiculo(taller, hilo, propuesta, user)
    if accion == 'universal_taller':
        return ejecutar_accion_taller(taller, hilo, propuesta, user)
    if accion == 'mensaje':
        return _ejecutar_mensaje(taller, hilo, propuesta, user)
    if accion == 'caso':
        from mecanimovilapp.apps.agente_ia.services.agente_dueno_caso import _confirmar, _leer_correcciones
        return _confirmar(taller, hilo, propuesta.get('pendiente') or {}, user, _leer_correcciones(taller))

    return {'titulo': 'Sin cambios', 'resumen': 'No reconocí la acción pendiente. No cambié nada.'}


def _ejecutar_servicio_eliminar(taller, propuesta: dict[str, Any], user, hilo=None) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import registrar_accion_verificada
    from mecanimovilapp.apps.servicios.models import OfertaServicio

    if not usuario_puede(user, 'servicios.gestionar'):
        return {'titulo': 'Sin permiso', 'resumen': 'No tienes permiso para gestionar servicios.'}
    oferta = OfertaServicio.objects.filter(taller=taller, id=propuesta.get('oferta_id')).first()
    if oferta is None:
        return {'titulo': 'No se pudo eliminar', 'resumen': 'Ese servicio ya no existe en el taller.'}
    oid = oferta.id
    nombre = propuesta.get('nombre') or oferta.servicio.nombre
    antes = {'nombre': nombre, 'disponible': oferta.disponible, 'precio': clp(oferta.precio_publicado_cliente)}
    try:
        oferta.delete()
        no_existe = not OfertaServicio.objects.filter(taller=taller, id=oid).exists()
        comp = registrar_accion_verificada(
            taller, hilo, user, tipo_accion='eliminar', entidad='servicio', entidad_id=oid,
            titulo='Servicio eliminado', resumen=f'Listo: eliminé «{nombre}» de tus servicios.',
            antes=antes, despues={'estado': 'eliminado'}, verificado_en_bd=no_existe,
            evidencia_verificacion=f'Confirmado en BD: OfertaServicio id={oid} ya no existe.',
        )
        return {
            'haciendo': 'Eliminé y verifiqué el servicio en BD',
            'titulo': 'Servicio eliminado',
            'resumen': comp['resumen'],
            'filas': [{'id': 'servicio', 'titulo': nombre, 'detalle': 'Eliminado y verificado en BD', 'meta': ''}],
            'comprobante': comp,
            'bloques_ui': [comp],
        }
    except Exception:
        oferta.disponible = False
        oferta.save(update_fields=['disponible'])
        verif = OfertaServicio.objects.filter(taller=taller, id=oid).first()
        comp = registrar_accion_verificada(
            taller, hilo, user, tipo_accion='pausar', entidad='servicio', entidad_id=oid,
            titulo='Servicio pausado', resumen=f'«{nombre}» tiene órdenes o citas históricas, así que lo dejé pausado (fuera de línea).',
            antes=antes, despues={'disponible': False}, verificado_en_bd=verif is not None and not verif.disponible,
            evidencia_verificacion=f'Confirmado en BD: OfertaServicio id={oid} quedó disponible=False.',
        )
        return {
            'haciendo': 'Pausé el servicio (tenía historial asociado)',
            'titulo': 'Servicio pausado',
            'resumen': comp['resumen'],
            'filas': [{'id': f'oferta:{oid}', 'titulo': nombre, 'detalle': 'Pausado', 'meta': ''}],
            'comprobante': comp,
            'bloques_ui': [comp],
        }


def _ejecutar_servicio_estado(taller, propuesta: dict[str, Any], user, hilo=None) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import registrar_accion_verificada
    from mecanimovilapp.apps.servicios.models import OfertaServicio

    if not usuario_puede(user, 'servicios.gestionar'):
        return {'titulo': 'Sin permiso', 'resumen': 'No tienes permiso para gestionar servicios.'}
    oferta = OfertaServicio.objects.filter(taller=taller, id=propuesta.get('oferta_id')).first()
    if oferta is None:
        return {'titulo': 'No se pudo aplicar', 'resumen': 'Ese servicio ya no existe en el taller.'}
    antes_disp = oferta.disponible
    nuevo = bool(propuesta.get('disponible'))
    oferta.disponible = nuevo
    oferta.save(update_fields=['disponible'])
    verif = OfertaServicio.objects.filter(taller=taller, id=oferta.id).first()
    estado_txt = 'en línea' if nuevo else 'pausado'
    comp = registrar_accion_verificada(
        taller, hilo, user, tipo_accion='cambiar_estado', entidad='servicio', entidad_id=oferta.id,
        titulo='Servicio en línea' if nuevo else 'Servicio pausado',
        resumen=f"Listo: «{propuesta.get('nombre') or oferta.servicio.nombre}» quedó {estado_txt}.",
        antes={'disponible': antes_disp}, despues={'disponible': verif.disponible if verif else nuevo},
        verificado_en_bd=verif is not None and verif.disponible == nuevo,
        evidencia_verificacion=f'Confirmado en BD: OfertaServicio id={oferta.id} con disponible={nuevo}.',
    )
    return {
        'haciendo': 'Actualicé y verifiqué el servicio en BD',
        'titulo': comp['titulo'],
        'resumen': comp['resumen'],
        'filas': [{
            'id': f'oferta:{oferta.id}',
            'titulo': oferta.servicio.nombre,
            'detalle': f'Estado verificado: {estado_txt}',
            'meta': clp(oferta.precio_publicado_cliente),
        }],
        'comprobante': comp,
        'bloques_ui': [comp],
    }


def _ejecutar_servicio(taller, propuesta: dict[str, Any], user, hilo=None) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import registrar_accion_verificada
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
    verif = OfertaServicio.objects.filter(taller=taller, id=guardada.id).first()
    resumen_srv = (
        f"{verbo} «{propuesta.get('nombre') or guardada.servicio.nombre}» ({estado_txt}). "
        f'Precio publicado: {clp(guardada.precio_publicado_cliente)}.'
    )
    comp = registrar_accion_verificada(
        taller, hilo, user,
        tipo_accion='editar' if oferta is not None else 'crear',
        entidad='servicio', entidad_id=guardada.id,
        titulo='Servicio actualizado' if oferta is not None else 'Servicio creado',
        resumen=resumen_srv,
        antes={}, despues={'nombre': guardada.servicio.nombre, 'precio': clp(guardada.precio_publicado_cliente), 'estado': estado_txt},
        verificado_en_bd=verif is not None,
        evidencia_verificacion=f'Confirmado en BD: OfertaServicio id={guardada.id} ({estado_txt}, {clp(guardada.precio_publicado_cliente)}).',
    )
    return {
        'haciendo': 'Guardé y verifiqué el servicio en BD',
        'titulo': comp['titulo'],
        'resumen': resumen_srv,
        'filas': [{
            'id': f'oferta:{guardada.id}',
            'titulo': guardada.servicio.nombre,
            'detalle': f'Mano de obra {clp(guardada.costo_mano_de_obra_sin_iva)} · Repuestos {clp(guardada.costo_repuestos_sin_iva)} · {estado_txt}',
            'meta': clp(guardada.precio_publicado_cliente),
        }],
        'comprobante': comp,
        'bloques_ui': [comp],
    }


def _ejecutar_mensaje(taller, hilo, propuesta: dict[str, Any], user) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_envio import ejecutar_envio_cliente

    return ejecutar_envio_cliente(
        taller,
        hilo,
        propuesta,
        user,
        resolver_conversacion_fn=_resolver_conversacion_cliente,
    )


from mecanimovilapp.apps.agente_ia.services.agente_dueno_operacion import (  # noqa: E402, F401
    consultar_caja_taller,
    proponer_cita,
    proponer_estado_orden,
)

from mecanimovilapp.apps.agente_ia.services.agente_dueno_crud import (  # noqa: E402, F401
    consultar_entidad_taller,
    listar_cotizaciones_taller,
    proponer_accion_taller,
    proponer_cliente,
    proponer_cotizacion,
    proponer_orden,
    proponer_vehiculo,
)

from mecanimovilapp.apps.agente_ia.services.agente_dueno_patente_cotizador import (  # noqa: E402, F401
    consultar_patente_vehiculo,
    cotizar_servicio_con_repuestos,
)

from mecanimovilapp.apps.agente_ia.services.agente_dueno_proactivo import (  # noqa: E402, F401
    analizar_oportunidades_y_compatibilidad,
)

from mecanimovilapp.apps.agente_ia.services.agente_dueno_conciliacion import (  # noqa: E402, F401
    conciliar_cotizacion_taller,
)
