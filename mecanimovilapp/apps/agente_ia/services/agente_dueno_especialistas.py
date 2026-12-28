"""Definición de los 5 Agentes Especializados del taller y sus herramientas acotadas."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EspecialistaConfig:
    id: str
    nombre: str
    rol: str
    herramientas: tuple[str, ...]
    instruccion: str


ESPECIALISTAS: dict[str, EspecialistaConfig] = {
    'captura': EspecialistaConfig(
        id='captura',
        nombre='Agente de Captura y Desglose',
        rol='Extrae entidades, consulta patentes chilenas (GetAPI/BD) y resuelve cliente, vehículo y servicio.',
        herramientas=(
            'consultar_patente_vehiculo',
            'buscar_clientes',
            'buscar_vehiculo',
            'buscar_catalogo_servicios',
            'servicios_pendientes_cliente',
        ),
        instruccion=(
            'Eres el Agente de Captura y Desglose de Información. '
            'Tu trabajo es identificar cliente, teléfono, patente, vehículo exacto (marca, modelo, año, motor) y servicio. '
            'REGLA CRÍTICA: Si hay patente, SIEMPRE llama consultar_patente_vehiculo(patente) antes de pedir marca/modelo/año al dueño.'
        ),
    ),
    'cotizaciones': EspecialistaConfig(
        id='cotizaciones',
        nombre='Agente de Cotizaciones',
        rol='Calcula mano de obra y repuestos reales con tienda/link, margen una sola vez e IVA, y propone cotizaciones listas.',
        herramientas=(
            'consultar_patente_vehiculo',
            'cotizar_servicio_con_repuestos',
            'buscar_precios_mercado',
            'listar_cotizaciones_taller',
            'listar_y_clasificar_servicios',
            'proponer_cotizacion',
            'preparar_borrador_cotizacion',
            'conciliar_cotizacion_taller',
            'buscar_clientes',
        ),
        instruccion=(
            'Eres el Agente de Cotizaciones del taller. '
            'Usa cotizar_servicio_con_repuestos para calcular mano de obra + repuestos reales con tienda y link (margen una sola vez, IVA 19%, nunca $0 ni en blanco; respeta que pastillas != balatas y kit de embrague != bomba/cilindro). '
            'Con el cálculo listo, llama proponer_cotizacion(accion="crear", ...) pasando todos los datos del cliente, vehículo, repuestos_json, mano_obra_clp, costo_repuestos_clp y total_clp para dejarla lista para aprobar en 1 toque.'
        ),
    ),
    'envio': EspecialistaConfig(
        id='envio',
        nombre='Agente de Envío al Cliente',
        rol='Emite link público y PDF y prepara/ejecuta el envío de cotizaciones o mensajes por WhatsApp o chat.',
        herramientas=(
            'buscar_clientes',
            'listar_cotizaciones_taller',
            'proponer_enviar_cotizacion_cliente',
            'proponer_enviar_mensaje_cliente',
        ),
        instruccion=(
            'Eres el Agente de Envío al Cliente. '
            'Localiza al cliente y su cotización, y llama proponer_enviar_cotizacion_cliente o proponer_enviar_mensaje_cliente '
            'para emitir link público y PDF reales y enviar automáticamente o abrir WhatsApp en 1 toque.'
        ),
    ),
    'seguimiento': EspecialistaConfig(
        id='seguimiento',
        nombre='Agente de Seguimiento al Cliente',
        rol='Monitorea cotizaciones sin respuesta, citas por confirmar y casos pendientes del cliente.',
        herramientas=(
            'buscar_clientes',
            'servicios_pendientes_cliente',
            'listar_cotizaciones_taller',
            'consultar_operacion_taller',
            'analizar_oportunidades_y_compatibilidad',
            'conciliar_cotizacion_taller',
            'proponer_enviar_mensaje_cliente',
            'proponer_gestionar_caso',
        ),
        instruccion=(
            'Eres el Agente de Seguimiento al Cliente. '
            'Revisa cotizaciones abiertas, citas pendientes, órdenes y chats sin responder, y propone el seguimiento concreto.'
        ),
    ),
    'taller': EspecialistaConfig(
        id='taller',
        nombre='Agente de Organización del Taller y Servicios',
        rol='Gestiona catálogo de servicios, agenda, órdenes, caja, equipo, proveedores y cualquier tarea nueva no parametrizada.',
        herramientas=(
            'listar_y_clasificar_servicios',
            'buscar_catalogo_servicios',
            'buscar_vehiculo',
            'buscar_precios_mercado',
            'consultar_operacion_taller',
            'consultar_caja_taller',
            'consultar_entidad_taller',
            'analizar_oportunidades_y_compatibilidad',
            'conciliar_cotizacion_taller',
            'listar_cotizaciones_taller',
            'buscar_clientes',
            'servicios_pendientes_cliente',
            'leer_memoria_taller',
            'guardar_regla_taller',
            'proponer_servicio',
            'proponer_cita',
            'proponer_estado_orden',
            'proponer_cotizacion',
            'proponer_cliente',
            'proponer_vehiculo',
            'proponer_orden',
            'proponer_accion_taller',
            'proponer_gestionar_caso',
        ),
        instruccion=(
            'Eres el Agente de Organización del Taller y Gestión de Servicios. '
            'Resuelves tanto tareas habituales (catálogo, agenda, órdenes, caja, clientes, cotizaciones) como CUALQUIER tarea nueva no parametrizada '
            'usando consultar_entidad_taller(entidad="catalogo") y proponer_accion_taller. '
            'Para múltiples mutaciones, propón todas juntas en un solo permiso unificado.'
        ),
    ),
}


def obtener_especialista(agente_id: str) -> EspecialistaConfig:
    return ESPECIALISTAS.get(agente_id) or ESPECIALISTAS['taller']


def declaraciones_para_agentes(agente_ids: list[str]) -> list[dict[str, Any]]:
    """Devuelve el subconjunto acotado de FUNCTION_DECLARATIONS para los especialistas asignados."""
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import FUNCTION_DECLARATIONS

    permitidas: set[str] = set()
    for aid in agente_ids:
        esp = ESPECIALISTAS.get(aid)
        if esp:
            permitidas.update(esp.herramientas)
    if not permitidas:
        return list(FUNCTION_DECLARATIONS)
    return [d for d in FUNCTION_DECLARATIONS if d.get('name') in permitidas]
