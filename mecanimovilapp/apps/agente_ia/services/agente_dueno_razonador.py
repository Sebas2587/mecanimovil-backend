"""Agente del taller autónomo v2 (ReAct + Gemini Function Calling nativo).

El modelo recibe herramientas tipadas reales, razona paso a paso en hasta 10 iteraciones,
encadena lecturas autónomas (clientes, servicios pendientes, clasificación de servicios,
catálogo, vehículos, precios reales, agenda, memoria del taller) y, cuando necesita ejecutar
una acción con efecto (crear/modificar/publicar/pausar servicio, enviar mensaje real a un
cliente o gestionar un caso), devuelve una propuesta estructurada de permiso con token.
Nada se escribe ni se envía sin confirmación explícita del dueño.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from typing import Any

from django.utils import timezone

from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import bloques_desde_lectura
from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import (
    FUNCTION_DECLARATIONS,
    HERRAMIENTAS_LECTURA,
    HERRAMIENTAS_PROPUESTA,
    analizar_oportunidades_y_compatibilidad,
    conciliar_cotizacion_taller,
    buscar_catalogo_servicios,
    buscar_clientes,
    buscar_precios_mercado,
    buscar_vehiculo,
    cifras_de,
    consultar_caja_taller,
    consultar_patente_vehiculo,
    cotizar_servicio_con_repuestos,
    consultar_entidad_taller,
    consultar_operacion_taller,
    ejecutar_propuesta,
    entero,
    guardar_regla_operativa,
    leer_memoria_taller,
    leer_reglas_taller,
    listar_cotizaciones_taller,
    listar_y_clasificar_servicios,
    montos_en,
    plano,
    proponer_cita,
    proponer_enviar_cotizacion_cliente,
    proponer_enviar_mensaje_cliente,
    proponer_estado_orden,
    proponer_gestionar_caso,
    proponer_accion_taller,
    proponer_cliente,
    proponer_cotizacion,
    proponer_orden,
    proponer_servicio,
    proponer_vehiculo,
    servicios_pendientes_cliente,
)

logger = logging.getLogger(__name__)

MOTOR = 'razonamiento_v2'
PROPUESTA = 'propuesta_agente'
_MAX_PASOS = 12
_MAX_HISTORIAL = 24

_SI = re.compile(r'^(si|sip|confirmo|confirmar|dale|de acuerdo|adelante|hazlo|apruebo|aprobar)([ ,]+(confirmo|guardalo|crealo|envialo|por favor|dale))?[ .!]*$')
_NO = re.compile(r'^(no|cancelar|cancela|no lo guardes|no lo envies|olvidalo|rechazar)[ .!]*$')
_DICE_HECHO = re.compile(
    r'\b(he (creado|guardado|enviado|actualizado|publicado|pausado|agendado|cancelado|eliminado)'
    r'|ya (cree|guarde|envie|actualice|publique|pause|agende|cancele|elimine)'
    r'|^(listo[,! ]+)?(cree|guarde|envie|actualice|publique|pause|agende|cancele|elimine)\b)'
)


def _turno(**datos) -> dict[str, Any]:
    base: dict[str, Any] = {
        'haciendo': '',
        'titulo': 'Agente del taller',
        'resumen': '',
        'filas': [],
        'confirmacion': None,
        'permiso': None,
        'abrir_whatsapp': None,
        'link_publico': None,
        'pdf_url': None,
        'documento_url': None,
        'ancla': 'keep',
        'accion_pendiente': {},
        'pasos': [],
        'bloques_ui': [],
        'comprobante': None,
    }
    base.update(datos)
    return base


class _SesionV2:
    def __init__(self, taller, hilo, user, texto: str, previos: list[dict[str, Any]], progreso=None, *, es_reanudacion: bool = False):
        self.taller = taller
        self.hilo = hilo
        self.user = user
        self.texto = texto
        self.previos = previos
        self.progreso = progreso
        self.es_reanudacion = bool(es_reanudacion)
        self.pasos: list[dict[str, Any]] = []
        self.bloques_ui: list[dict[str, Any]] = []
        self._propuestas_lote: list[tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]] = []
        memoria = hilo.ultima_tarjeta if isinstance(hilo.ultima_tarjeta, dict) else {}
        memoria = memoria.get('memoria') or {}
        self.cifras: set[int] = {entero(c) for c in (memoria.get('cifras') or []) if entero(c) > 0}
        self.ya_busco_web = False

    def cifras_permitidas(self) -> set[int]:
        permitidas = set(self.cifras)
        permitidas.update(montos_en(self.texto))
        for msg in self.previos:
            if msg.get('rol') == 'dueno':
                permitidas.update(montos_en(str(msg.get('texto') or '')))
        return permitidas

    def ejecutar_herramienta(self, nombre: str, args: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Ejecuta una herramienta. Devuelve (resultado_para_llm, turno_final_si_hay_permiso)."""
        if self.progreso is not None:
            etiquetas_vivas = {
                'consultar_patente_vehiculo': ('Consultando patente y ficha del vehículo', 'Agente de Captura'),
                'buscar_clientes': ('Buscando historial del cliente en el taller', 'Agente de Captura'),
                'servicios_pendientes_cliente': ('Revisando servicios pendientes del cliente', 'Agente de Seguimiento'),
                'listar_y_clasificar_servicios': ('Revisando ofertas y servicios configurados del taller', 'Agente de Taller'),
                'buscar_catalogo_servicios': ('Buscando en catálogo de servicios', 'Agente de Taller'),
                'buscar_vehiculo': ('Verificando compatibilidad de marca y modelo', 'Agente de Captura'),
                'listar_cotizaciones_taller': ('Revisando cotizaciones previas del taller', 'Agente de Cotizaciones'),
                'cotizar_servicio_con_repuestos': ('Cotizando mano de obra y repuestos reales', 'Agente de Cotizaciones'),
                'buscar_precios_mercado': ('Consultando precios de referencia en tiendas', 'Agente de Cotizaciones'),
                'consultar_operacion_taller': ('Consultando agenda y operación del taller', 'Agente de Taller'),
                'consultar_caja_taller': ('Consultando ingresos, costos y caja del taller', 'Agente de Taller'),
                'consultar_entidad_taller': ('Consultando registros del taller en BD', 'Agente de Taller'),
                'analizar_oportunidades_y_compatibilidad': ('Analizando oportunidades y compatibilidad', 'Agente de Taller'),
                'conciliar_cotizacion_taller': ('Conciliando cotización y verificando en BD', 'Agente de Seguimiento'),
                'leer_memoria_taller': ('Consultando memoria y reglas del taller', 'Agente de Taller'),
                'guardar_regla_taller': ('Guardando regla operativa del taller', 'Agente de Taller'),
                'preparar_borrador_cotizacion': ('Preparando borrador de cotización', 'Agente de Cotizaciones'),
                'proponer_cotizacion': ('Armando y verificando la cotización', 'Agente de Cotizaciones'),
                'proponer_servicio': ('Preparando propuesta de servicio para tu aprobación', 'Agente de Taller'),
                'proponer_cita': ('Preparando propuesta de cita para tu aprobación', 'Agente de Taller'),
                'proponer_estado_orden': ('Preparando cambio de estado de orden', 'Agente de Taller'),
                'proponer_enviar_mensaje_cliente': ('Preparando mensaje para el cliente', 'Agente de Envío'),
                'proponer_enviar_cotizacion_cliente': ('Preparando envío de cotización al cliente', 'Agente de Envío'),
                'proponer_cliente': ('Preparando registro de cliente para aprobar', 'Agente de Taller'),
                'proponer_vehiculo': ('Preparando registro de vehículo para aprobar', 'Agente de Taller'),
                'proponer_orden': ('Preparando orden de trabajo para aprobar', 'Agente de Taller'),
                'proponer_accion_taller': ('Preparando cambio en el taller para aprobar', 'Agente de Taller'),
                'proponer_gestionar_caso': ('Preparando gestión del caso para aprobar', 'Agente de Seguimiento'),
            }
            etiqueta_tool, agente_tool = etiquetas_vivas.get(
                nombre,
                (f'Ejecutando {nombre.replace("_", " ")}', 'Agente del taller'),
            )
            self.progreso.avanzar(
                f'tool:{nombre}',
                etiqueta_tool,
                agente=agente_tool,
                herramienta=nombre,
            )
        if nombre == 'consultar_patente_vehiculo':
            res = consultar_patente_vehiculo(self.taller, self.user, str(args.get('patente') or ''))
            return self._registrar_lectura(nombre, res), None

        if nombre == 'analizar_oportunidades_y_compatibilidad':
            res = analizar_oportunidades_y_compatibilidad(
                self.taller,
                self.user,
                marca=str(args.get('marca') or ''),
                modelo=str(args.get('modelo') or ''),
                enfoque=str(args.get('enfoque') or 'todo'),
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'conciliar_cotizacion_taller':
            res = conciliar_cotizacion_taller(
                self.taller,
                self.user,
                accion=str(args.get('accion') or ''),
                cotizacion_id=args.get('cotizacion_id'),
                patente=str(args.get('patente') or ''),
                cliente=str(args.get('cliente') or ''),
                telefono=str(args.get('telefono') or ''),
                monto_real_clp=args.get('monto_real_clp'),
                fecha_cita=str(args.get('fecha_cita') or ''),
                hora_cita=str(args.get('hora_cita') or ''),
                motivo=str(args.get('motivo') or ''),
                dias_posponer=args.get('dias_posponer', 5),
                hilo=self.hilo,
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'cotizar_servicio_con_repuestos':
            res, self.ya_busco_web = cotizar_servicio_con_repuestos(
                self.taller,
                self.user,
                servicio_nombre=str(args.get('servicio_nombre') or ''),
                marca=str(args.get('marca') or ''),
                modelo=str(args.get('modelo') or ''),
                anio=args.get('anio'),
                patente=str(args.get('patente') or ''),
                cilindraje=str(args.get('cilindraje') or ''),
                tipo_motor=str(args.get('tipo_motor') or ''),
                con_repuestos=bool(args.get('con_repuestos', True)),
                repuestos_solicitados=args.get('repuestos_solicitados') if isinstance(args.get('repuestos_solicitados'), list) else None,
                cliente_nombre=str(args.get('cliente_nombre') or ''),
                cliente_telefono=str(args.get('cliente_telefono') or ''),
                ya_busco_web=self.ya_busco_web,
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'buscar_clientes':
            res = buscar_clientes(self.taller, self.user, str(args.get('query') or ''))
            return self._registrar_lectura(nombre, res), None

        if nombre == 'servicios_pendientes_cliente':
            res = servicios_pendientes_cliente(
                self.taller,
                cliente_query=str(args.get('cliente_query') or ''),
                telefono=str(args.get('telefono') or ''),
                patente=str(args.get('patente') or ''),
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'listar_y_clasificar_servicios':
            res = listar_y_clasificar_servicios(
                self.taller,
                solo_activos=bool(args.get('solo_activos', False)),
                categoria=str(args.get('categoria') or ''),
                busqueda=str(args.get('busqueda') or ''),
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'buscar_catalogo_servicios':
            res = buscar_catalogo_servicios(
                str(args.get('query') or ''),
                categoria=str(args.get('categoria') or ''),
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'buscar_vehiculo':
            res = buscar_vehiculo(
                marca=str(args.get('marca') or ''),
                modelo=str(args.get('modelo') or ''),
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'buscar_precios_mercado':
            res, self.ya_busco_web = buscar_precios_mercado(
                self.taller,
                repuestos=args.get('repuestos') or [],
                marca=str(args.get('marca') or ''),
                modelo=str(args.get('modelo') or ''),
                anio=args.get('anio'),
                servicio=str(args.get('servicio') or ''),
                ya_busco_web=self.ya_busco_web,
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'consultar_operacion_taller':
            res = consultar_operacion_taller(
                self.taller,
                self.user,
                str(args.get('consulta') or ''),
                fecha=str(args.get('fecha') or ''),
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'consultar_caja_taller':
            res = consultar_caja_taller(
                self.taller,
                self.user,
                periodo=str(args.get('periodo') or 'mes'),
                desde=str(args.get('desde') or ''),
                hasta=str(args.get('hasta') or ''),
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'listar_cotizaciones_taller':
            res = listar_cotizaciones_taller(
                self.taller,
                estado=str(args.get('estado') or ''),
                busqueda=str(args.get('busqueda') or ''),
                limite=entero(args.get('limite')) or 25,
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'consultar_entidad_taller':
            res = consultar_entidad_taller(
                self.taller,
                user=self.user,
                entidad=str(args.get('entidad') or 'catalogo'),
                busqueda=str(args.get('busqueda') or ''),
                limite=entero(args.get('limite')) or 25,
            )
            return self._registrar_lectura(nombre, res), None

        if nombre == 'leer_memoria_taller':
            res = leer_memoria_taller(self.taller)
            return self._registrar_lectura(nombre, res), None

        if nombre == 'guardar_regla_taller':
            res = guardar_regla_operativa(self.taller, str(args.get('regla') or ''))
            return self._registrar_lectura(nombre, res), None

        if nombre == 'preparar_borrador_cotizacion':
            turno = _preparar_cotizacion(self, str(args.get('pedido') or self.texto))
            if turno is not None:
                return None, turno
            return {'error': 'Faltan datos para armar el borrador de cotización (vehículo o servicio).'}, None

        if nombre == 'proponer_servicio':
            res = proponer_servicio(self.taller, self.user, args, cifras_permitidas=self.cifras_permitidas())
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_cita':
            res = proponer_cita(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_estado_orden':
            res = proponer_estado_orden(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_enviar_mensaje_cliente':
            res = proponer_enviar_mensaje_cliente(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_enviar_cotizacion_cliente':
            res = proponer_enviar_cotizacion_cliente(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_cotizacion':
            res = proponer_cotizacion(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_cliente':
            res = proponer_cliente(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_vehiculo':
            res = proponer_vehiculo(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_orden':
            res = proponer_orden(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_accion_taller':
            res = proponer_accion_taller(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_gestionar_caso':
            res = proponer_gestionar_caso(self.taller, args)
            return self._procesar_propuesta(nombre, res)

        return {'error': f'Herramienta desconocida: {nombre}'}, None

    def _registrar_lectura(self, nombre: str, resultado: dict[str, Any]) -> dict[str, Any]:
        etiqueta = HERRAMIENTAS_LECTURA.get(nombre, f'Consulté {nombre}')
        self.pasos.append({'texto': etiqueta, 'estado': 'hecho', 'herramienta': nombre})
        cifras_de(resultado, self.cifras)
        nuevos_bloques = bloques_desde_lectura(nombre, resultado)
        if nuevos_bloques:
            # Reemplaza bloque previo del mismo tipo para mantener la vista fresca y ordenada.
            tipos_nuevos = {b.get('tipo') for b in nuevos_bloques if isinstance(b, dict)}
            self.bloques_ui = [b for b in self.bloques_ui if b.get('tipo') not in tipos_nuevos] + nuevos_bloques
        return resultado

    def _procesar_propuesta(
        self,
        nombre: str,
        resultado: dict[str, Any] | tuple,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if isinstance(resultado, dict):
            return resultado, None
        propuesta, resumen, filas, confirmacion, permiso = resultado
        etiqueta = HERRAMIENTAS_PROPUESTA.get(nombre, f'Preparé permiso ({nombre})')
        self.pasos.append({'texto': etiqueta, 'estado': 'hecho', 'herramienta': nombre})
        token = secrets.token_urlsafe(12)
        permiso_con_token = {**permiso, 'token': token}
        confirmacion_con_token = {**confirmacion, 'token': token}
        bloques = list(self.bloques_ui)
        cotizacion_card = None
        if nombre == 'proponer_cotizacion' and propuesta.get('accion') == 'cotizacion_crear':
            from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import bloque_cotizacion_desde_propuesta
            cotizacion_card = bloque_cotizacion_desde_propuesta(propuesta.get('datos') or {}, expandido_por_defecto=True)
            bloques = [b for b in bloques if not (isinstance(b, dict) and b.get('tipo') == 'cotizacion_desglose')]
            bloques.append(cotizacion_card)
        turno = _turno(
            haciendo='Esperando tu permiso',
            titulo=permiso.get('titulo') or 'Permiso requerido',
            resumen=resumen,
            filas=filas,
            pasos=list(self.pasos),
            bloques_ui=bloques,
            cotizacion=cotizacion_card,
            confirmacion=confirmacion_con_token,
            permiso=permiso_con_token,
            token=token,
            accion_pendiente={**propuesta, 'tipo': PROPUESTA, 'token': token},
        )
        return None, turno


def _system_instruction(taller) -> str:
    reglas = leer_reglas_taller(taller)
    bloque_reglas = (
        '\nReglas operativas guardadas de este taller:\n' + '\n'.join(f'- {r}' for r in reglas)
        if reglas else ''
    )
    hoy = timezone.localdate().isoformat()
    return (
        f'Eres el Agente autónomo operativo del taller «{taller.nombre}» (Chile, CLP, español natural, directo y resolutivo).\n'
        f'Fecha de hoy: {hoy}.{bloque_reglas}\n\n'
        'Cómo trabajas (mentalidad 100% resolutiva de principio a fin):\n'
        '0. BUCLE AGÉNTICO CONTINUO Y COBERTURA TOTAL: funcionas en un bucle continuo de razonar → usar herramientas → evaluar si cumpliste la meta → ejecutar siguientes pasos → verificar en BD. '
        'Puedes resolver CUALQUIER tarea del taller en la app: servicios, cotizaciones (crear/editar/anular/eliminar), clientes/contactos (crear/editar/eliminar), vehículos (editar/eliminar), citas (crear/reagendar/cancelar/eliminar), órdenes (editar/cambiar estado/cancelar/eliminar), caja/cobros/costos, equipo, proveedores de repuestos, datos del taller y configuración. '
        'Si una tarea involucra una entidad menos común, llama primero consultar_entidad_taller(entidad="catalogo") para descubrir sus campos y luego proponer_accion_taller. '
        'Si una meta requiere varias mutaciones (ej. eliminar varias cotizaciones o editar y agendar), propón todas juntas en el mismo turno o encadena pasos hasta completar la meta.\n'
        '0b. FORMATO LIMPIO SIN MARKDOWN CRUDO: cuando consultes datos del taller (servicios, cotizaciones, clientes, agenda, caja), la interfaz YA renderiza automáticamente cards estructuradas ordenadas con todos los detalles. '
        'Por eso NO escribas encabezados Markdown (###), separadores (---), asteriscos (** o *   ) ni listas largas repetitivas en tu texto: entrega un resumen breve, claro y natural (2-4 líneas) y pregunta si quiere modificar, eliminar o agregar algo.\n'
        '1. ACTÚA E INVESTIGA PRIMERO: ante cualquier pedido del dueño, consulta tú mismo los datos reales '
        'encadenando herramientas (clientes, servicios, catálogo, vehículos, agenda, caja, memoria) antes de responder. '
        'No hagas preguntas innecesarias ni enumeres limitaciones cuando puedes resolver el pedido con tus herramientas.\n'
        '2. PROPONER LISTO PARA APROBAR EN 1 TOQUE: para cualquier acción con efecto (crear/modificar/publicar/pausar/eliminar servicios, '
        'agendar/reagendar/cancelar citas, cambiar estado de órdenes, enviar mensajes o cotizaciones completas con link y PDF), '
        'arma la propuesta completa con valores por defecto razonables y llama de inmediato a la herramienta proponer_* correspondiente. '
        'El sistema le mostrará al dueño una tarjeta de permiso con todos los detalles para aprobar con un toque.\n'
        '3. SERVICIOS SIN FRICCIÓN: si el dueño pide por ejemplo "crea cambio de aceite a $45.000 y ponlo en línea", '
        'busca en el catálogo (o pasa servicio_nombre directamente), usa el monto como mano de obra sin repuestos si no desglosó repuestos, '
        'aplica a todas las marcas si no indicó un auto específico y pon disponible=True si pidió dejarlo en línea. '
        'Llama proponer_servicio de una vez en lugar de interrogarlo.\n'
        '4. CITAS, ÓRDENES Y CAJA: usa proponer_cita para crear, reagendar o cancelar citas; proponer_estado_orden para cambiar estado '
        'o asignar mecánico; y consultar_caja_taller para ingresos, cobros, margen y servicios más vendidos con cifras 100% reales.\n'
        '5. MENSAJES, COTIZACIONES, LINKS Y PDFS: nunca pidas conectar un canal ni te detengas por integraciones. '
        'Busca al cliente primero; si falta cotización o pidió enviarla completa, pásala en proponer_enviar_cotizacion_cliente o '
        'proponer_enviar_mensaje_cliente para emitir link público y PDF reales y entregar automáticamente o abrir WhatsApp en 1 toque.\n'
        '6. DATOS REALES Y RESPUESTAS CLARAS: nunca inventes cifras, clientes ni resultados. Entrega respuestas concisas, '
        'claras y bien organizadas para móvil. Si el dueño te da una regla permanente del taller, guárdala con guardar_regla_taller.'
    )


def _construir_contents(previos: list[dict[str, Any]], texto_actual: str) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    for msg in previos[-_MAX_HISTORIAL:]:
        txt = str(msg.get('texto') or '').strip()
        if not txt:
            continue
        role = 'user' if msg.get('rol') == 'dueno' else 'model'
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].append({"text": txt})
        else:
            contents.append({"role": role, "parts": [{"text": txt}]})
    if contents and contents[-1]["role"] == "user":
        contents[-1]["parts"].append({"text": texto_actual})
    else:
        contents.append({"role": "user", "parts": [{"text": texto_actual}]})
    return contents


def _razonar(sesion: _SesionV2) -> tuple[dict[str, Any] | None, str | None]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_orquestador import orquestar_turno_dueno
    return orquestar_turno_dueno(sesion)


def _razonar_legacy_monolitico(sesion: _SesionV2) -> tuple[dict[str, Any] | None, str | None]:
    from mecanimovilapp.apps.agente_ia.services.orquestador import _llamar_gemini_con_herramientas

    system_inst = _system_instruction(sesion.taller)
    contents = _construir_contents(sesion.previos, sesion.texto)

    for indice in range(_MAX_PASOS):
        decision, error = _llamar_gemini_con_herramientas(
            contents=contents,
            function_declarations=FUNCTION_DECLARATIONS,
            system_instruction=system_inst,
        )
        if not isinstance(decision, dict):
            return None, error or 'El agente no respondió.'

        function_calls = decision.get('function_calls') or []
        model_parts = decision.get('model_parts') or []

        if function_calls:
            if model_parts:
                contents.append({'role': 'model', 'parts': model_parts})
            response_parts: list[dict[str, Any]] = []
            turnos_permiso: list[dict[str, Any]] = []
            for fc in function_calls:
                nombre = str(fc.get('name') or '').strip()
                args = fc.get('args') if isinstance(fc.get('args'), dict) else {}
                try:
                    resultado_llm, turno_permiso = sesion.ejecutar_herramienta(nombre, args)
                except Exception:
                    logger.exception('Agente del taller v2: falló herramienta %s', nombre)
                    resultado_llm, turno_permiso = {'error': f'La herramienta {nombre} falló.'}, None

                if turno_permiso is not None:
                    turnos_permiso.append(turno_permiso)
                    continue

                payload_res = resultado_llm if isinstance(resultado_llm, dict) else {"resultado": resultado_llm}
                # Acotamos respuestas gigantes para no saturar el contexto de Gemini.
                serializado = json.dumps(payload_res, ensure_ascii=False, default=str)
                if len(serializado) > 16000:
                    payload_res = {"resultado_truncado": serializado[:16000]}
                response_parts.append({
                    'functionResponse': {
                        'name': nombre,
                        'response': {'result': payload_res},
                    },
                })
            if turnos_permiso:
                if len(turnos_permiso) == 1:
                    t0 = turnos_permiso[0]
                    if sesion.bloques_ui and not t0.get('bloques_ui'):
                        t0['bloques_ui'] = list(sesion.bloques_ui)
                    return t0, None
                # Lote de múltiples propuestas en un solo permiso unificado
                token = secrets.token_urlsafe(12)
                sub_acciones = [t['accion_pendiente'] for t in turnos_permiso if isinstance(t.get('accion_pendiente'), dict)]
                detalles_lote: list[dict[str, Any]] = []
                resumenes_lote: list[str] = []
                for t in turnos_permiso:
                    if t.get('resumen'):
                        resumenes_lote.append(str(t['resumen']))
                    detalles_lote.extend(t.get('filas') or [])
                resumen_lote = f'Preparé {len(sub_acciones)} acciones para ejecutar en secuencia y verificar en BD.'
                permiso_lote = {
                    'tipo': 'caso',
                    'titulo': f'Permiso requerido: {len(sub_acciones)} acciones en el taller',
                    'accion_etiqueta': f'Aprobar {len(sub_acciones)} acciones',
                    'resumen': resumen_lote,
                    'canal': 'Gestión del taller',
                    'envio_automatico': False,
                    'detalles': detalles_lote[:20],
                    'token': token,
                }
                return _turno(
                    haciendo='Esperando tu permiso',
                    titulo=permiso_lote['titulo'],
                    resumen=resumen_lote,
                    filas=detalles_lote[:20],
                    pasos=list(sesion.pasos),
                    bloques_ui=list(sesion.bloques_ui),
                    confirmacion={'etiqueta': permiso_lote['accion_etiqueta'], 'tipo': 'accion', 'token': token},
                    permiso=permiso_lote,
                    token=token,
                    accion_pendiente={'accion': 'lote', 'acciones': sub_acciones, 'tipo': PROPUESTA, 'token': token},
                ), None
            contents.append({'role': 'user', 'parts': response_parts})
            continue

        texto_respuesta = str(decision.get('text') or '').strip()
        if not texto_respuesta:
            contents.append({
                'role': 'user',
                'parts': [{'text': 'Entrega una respuesta clara al dueño con los datos encontrados.'}],
            })
            continue

        if _DICE_HECHO.search(plano(texto_respuesta)) and indice < _MAX_PASOS - 1:
            if model_parts:
                contents.append({'role': 'model', 'parts': model_parts})
            contents.append({
                'role': 'user',
                'parts': [{
                    'text': (
                        'ATENCIÓN: No se ejecutó ninguna escritura ni envío todavía. '
                        'Si quieres aplicar un cambio o enviar un mensaje, llama la herramienta proponer_* '
                        'correspondiente para pedir permiso al dueño; si no, responde sin afirmar que ya quedó hecho.'
                    ),
                }],
            })
            continue

        return _turno(
            titulo='Agente del taller',
            resumen=texto_respuesta[:4000],
            filas=[],
            pasos=list(sesion.pasos),
            bloques_ui=list(sesion.bloques_ui),
        ), None

    return _turno(
        resumen='Necesité demasiados pasos para cerrar este pedido. Dímelo de forma más directa y lo resuelvo al tiro.',
        pasos=list(sesion.pasos),
    ), None


def _preparar_cotizacion(sesion: _SesionV2, pedido: str) -> dict[str, Any] | None:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_caso import _leer_correcciones
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_cotizacion import intentar_cotizacion_desde_chat

    turno = intentar_cotizacion_desde_chat(
        sesion.taller, sesion.hilo, pedido, sesion.user, _leer_correcciones(sesion.taller),
    )
    if turno is None:
        return None
    turno['pasos'] = list(sesion.pasos) + list(turno.get('pasos') or [])
    pendiente = turno.get('accion_pendiente') or {}
    if turno.get('confirmacion') and pendiente.get('tipo'):
        token = secrets.token_urlsafe(12)
        turno['token'] = token
        turno['accion_pendiente'] = {'accion': 'caso', 'pendiente': pendiente, 'tipo': PROPUESTA, 'token': token}
        turno['permiso'] = {
            'tipo': 'caso',
            'titulo': 'Permiso requerido: confirmar cotización',
            'accion_etiqueta': turno['confirmacion'].get('etiqueta', 'Confirmar'),
            'resumen': turno.get('resumen') or '',
            'envio_automatico': True,
            'canal': 'Cotizaciones del taller',
            'detalles': turno.get('filas') or [],
            'token': token,
        }
    return turno


def responder_razonando(
    taller,
    texto: str,
    *,
    hilo_id=None,
    user=None,
    confirmar: str | None = None,
    run_id: str | None = None,
    tarea_existente=None,
    en_segundo_plano: bool = False,
) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.models import AgenteDuenoMensaje as Mensaje, AgenteDuenoTarea
    from mecanimovilapp.apps.agente_ia.services.agente_dueno import _cerrar_turno, _hilo
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_progreso import ProgresoEjecucion

    hilo, _ = _hilo(taller, hilo_id, texto)
    previos = list(hilo.mensajes.order_by('-creado_en').values('rol', 'texto')[:_MAX_HISTORIAL])
    previos.reverse()

    # Detectar si hay una tarea pausada esperando respuesta en este mismo hilo para reanudarla
    tarea_pausada = tarea_existente
    es_reanudacion = False
    texto_para_agente = texto
    if tarea_pausada is None and not confirmar:
        cand = (
            AgenteDuenoTarea.objects.filter(
                taller=taller,
                hilo=hilo,
                estado=AgenteDuenoTarea.ESTADO_ESPERANDO_RESPUESTA,
            )
            .order_by('-actualizado_en')
            .first()
        )
        if cand is not None:
            tarea_pausada = cand
            es_reanudacion = True
            ctx = cand.contexto_reanudacion if isinstance(cand.contexto_reanudacion, dict) else {}
            pedido_base = str(ctx.get('pedido_original') or cand.pedido_original or '').strip()
            if pedido_base and plano(pedido_base) not in plano(texto) and not _NO.match(plano(texto)):
                texto_para_agente = f'{pedido_base}. Respuesta del dueño: {texto}'

    progreso = ProgresoEjecucion(
        taller.id,
        run_id,
        hilo=hilo,
        pedido_original=texto,
        en_segundo_plano=en_segundo_plano,
        tarea_existente=tarea_pausada,
    )
    progreso.vincular_hilo(hilo)
    if es_reanudacion:
        progreso.avanzar('reanudacion', 'Retomando tarea con tu respuesta', porcentaje=22)
    else:
        progreso.avanzar('inicio', 'Analizando tu solicitud', porcentaje=12)

    Mensaje.objects.create(hilo=hilo, rol=Mensaje.ROL_DUENO, texto=texto)
    pendiente = hilo.accion_pendiente if isinstance(hilo.accion_pendiente, dict) else {}
    vigente = pendiente if pendiente.get('tipo') == PROPUESTA and pendiente.get('token') else None
    p_texto = plano(texto)

    sesion: _SesionV2 | None = None
    estado_final = AgenteDuenoTarea.ESTADO_COMPLETADA
    motivo_cierre = 'Tarea completada con éxito.'
    verificado_en_bd = False
    evidencia_verificacion = ''

    if confirmar or (vigente and _SI.match(p_texto)):
        if vigente and (not confirmar or secrets.compare_digest(str(confirmar), str(vigente.get('token')))):
            progreso.establecer_plan(
                [
                    {'id': 'plan_confirmar', 'titulo': 'Aplicar cambio aprobado en base de datos', 'agente': 'taller', 'agente_nombre': 'Agente de Taller', 'estado': 'en_curso'},
                    {'id': 'plan_verificar', 'titulo': 'Verificar registro guardado en BD', 'agente': 'evaluador', 'agente_nombre': 'Evaluador', 'estado': 'pendiente'},
                ],
                titulo='Ejecución y verificación en BD',
            )
            progreso.avanzar('guardar_bd', 'Guardando y verificando en base de datos', porcentaje=75, agente='Agente de Taller', paso_plan_id='plan_confirmar')
            # Se consume antes de ejecutar: un doble toque no repite la acción.
            hilo.accion_pendiente = {}
            hilo.save(update_fields=['accion_pendiente'])
            turno = _turno(**ejecutar_propuesta(taller, hilo, vigente, user))
            turno['accion_pendiente'] = {}
            comp = turno.get('comprobante') if isinstance(turno.get('comprobante'), dict) else {}
            cot_card = turno.get('cotizacion') if isinstance(turno.get('cotizacion'), dict) else {}
            verificado_en_bd = bool(comp.get('verificado_en_bd') or cot_card.get('verificado_en_bd'))
            evidencia_verificacion = str(comp.get('evidencia') or ('Verificado en BD' if verificado_en_bd else ''))
            if str(turno.get('titulo') or '').lower().startswith('no pude'):
                estado_final = AgenteDuenoTarea.ESTADO_FALLIDA
                motivo_cierre = str(turno.get('resumen') or 'No se pudo aplicar el cambio en BD.')
            else:
                estado_final = AgenteDuenoTarea.ESTADO_COMPLETADA
                motivo_cierre = 'Cambio guardado y verificado en BD.' if verificado_en_bd else 'Acción ejecutada.'
        else:
            turno = _turno(
                resumen='Esa propuesta ya no está vigente. Pídemela de nuevo.',
                accion_pendiente=pendiente,
            )
            estado_final = AgenteDuenoTarea.ESTADO_FALLIDA
            motivo_cierre = 'La propuesta ya había vencido o fue consumida.'
    elif vigente and _NO.match(p_texto):
        turno = _turno(titulo='Sin cambios', resumen='Cancelado. No guardé ni envié nada.', accion_pendiente={})
        estado_final = AgenteDuenoTarea.ESTADO_CANCELADA
        motivo_cierre = 'Cancelada por el dueño sin aplicar cambios.'
    else:
        sesion = _SesionV2(
            taller,
            hilo,
            user,
            texto_para_agente,
            previos,
            progreso=progreso,
            es_reanudacion=es_reanudacion,
        )
        turno, error = _razonar(sesion)
        if turno is None:
            motivo_err = str(error or 'error de conexión')
            progreso.cerrar(
                AgenteDuenoTarea.ESTADO_FALLIDA,
                etiqueta='No se pudo completar',
                motivo=motivo_err,
                resumen=f'No pude completar el razonamiento ahora ({motivo_err}).',
            )
            logger.warning('Agente del taller v2 sin turno para taller=%s error=%s', taller.id, error)
            err_payload = {
                'ok': False,
                'motor': MOTOR,
                'hilo_id': hilo.id,
                'error': error,
                'haciendo': '',
                'titulo': 'Agente del taller',
                'resumen': f'No pude completar el razonamiento ahora ({motivo_err}). Intenta otra vez.',
                'filas': [],
                'memoria_ids': [],
                'confirmacion': None,
                'permiso': None,
                'abrir_whatsapp': None,
                'pasos': list(sesion.pasos),
                'pasos_razonamiento': progreso.exportar_pasos(),
                'tarea': progreso.exportar_tarea(),
            }
            progreso.cerrar(
                AgenteDuenoTarea.ESTADO_FALLIDA,
                etiqueta='No se pudo completar',
                motivo=motivo_err,
                resumen=err_payload['resumen'],
                respuesta_payload=err_payload,
            )
            return err_payload

        estado_final = str(turno.get('estado_tarea') or AgenteDuenoTarea.ESTADO_COMPLETADA)
        motivo_cierre = str(turno.get('motivo_cierre') or 'Tarea completada con éxito.')
        comp = turno.get('comprobante') if isinstance(turno.get('comprobante'), dict) else {}
        cot_card = turno.get('cotizacion') if isinstance(turno.get('cotizacion'), dict) else {}
        verificado_en_bd = bool(comp.get('verificado_en_bd') or cot_card.get('verificado_en_bd'))
        evidencia_verificacion = str(comp.get('evidencia') or ('Verificado en BD' if verificado_en_bd else ''))

    if not turno.get('pasos_razonamiento'):
        turno['pasos_razonamiento'] = progreso.exportar_pasos()
    if not turno.get('traza_fases'):
        orq_card = turno.get('orquestacion') if isinstance(turno.get('orquestacion'), dict) else {}
        turno['traza_fases'] = list(orq_card.get('fases_completadas') or [])

    # Actualizar estado de la tarea antes de exportar su resumen al turno
    if estado_final == AgenteDuenoTarea.ESTADO_ESPERANDO_RESPUESTA:
        progreso.pausar_esperando_respuesta(
            motivo_cierre,
            preguntas=turno.get('preguntas_aclaratorias') or [],
            contexto=turno.get('contexto_reanudacion') or {'pedido_original': texto_para_agente},
        )
    else:
        progreso.cerrar(
            estado_final,
            etiqueta=AgenteDuenoTarea.ETIQUETAS_ESTADO.get(estado_final, 'Respuesta lista'),
            motivo=motivo_cierre,
            resumen=str(turno.get('resumen') or '')[:500],
            verificado_en_bd=verificado_en_bd,
            evidencia=evidencia_verificacion,
        )
    turno['tarea'] = progreso.exportar_tarea()

    memoria = (hilo.ultima_tarjeta or {}).get('memoria') if isinstance(hilo.ultima_tarjeta, dict) else None
    respuesta = _cerrar_turno(hilo, Mensaje, turno)
    if sesion is not None:
        memoria = {'cifras': sorted(c for c in sesion.cifras if c > 0)[-300:]}
    if memoria:
        hilo.ultima_tarjeta = {**(hilo.ultima_tarjeta or {}), 'memoria': memoria}
        hilo.save(update_fields=['ultima_tarjeta'])
    respuesta['motor'] = MOTOR
    respuesta['opciones'] = turno.get('opciones') or []
    respuesta['permiso'] = turno.get('permiso')
    respuesta['tarea'] = turno['tarea']
    if respuesta.get('confirmacion') and turno.get('token'):
        respuesta['confirmacion']['token'] = turno['token']

    # Persistir payload completo en la tarea para recuperación automática tras recargar / 2do plano
    progreso.respuesta_payload = dict(respuesta)
    progreso._persistir(finalizar=estado_final != AgenteDuenoTarea.ESTADO_ESPERANDO_RESPUESTA)
    return respuesta
