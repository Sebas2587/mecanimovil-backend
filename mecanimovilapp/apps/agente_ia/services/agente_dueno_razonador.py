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

from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import (
    FUNCTION_DECLARATIONS,
    HERRAMIENTAS_LECTURA,
    HERRAMIENTAS_PROPUESTA,
    buscar_catalogo_servicios,
    buscar_clientes,
    buscar_precios_mercado,
    buscar_vehiculo,
    cifras_de,
    consultar_operacion_taller,
    ejecutar_propuesta,
    entero,
    guardar_regla_operativa,
    leer_memoria_taller,
    leer_reglas_taller,
    listar_y_clasificar_servicios,
    montos_en,
    plano,
    proponer_enviar_cotizacion_cliente,
    proponer_enviar_mensaje_cliente,
    proponer_gestionar_caso,
    proponer_servicio,
    servicios_pendientes_cliente,
)

logger = logging.getLogger(__name__)

MOTOR = 'razonamiento_v2'
PROPUESTA = 'propuesta_agente'
_MAX_PASOS = 10
_MAX_HISTORIAL = 24

_SI = re.compile(r'^(si|sip|confirmo|confirmar|dale|de acuerdo|adelante|hazlo|apruebo|aprobar)([ ,]+(confirmo|guardalo|crealo|envialo|por favor|dale))?[ .!]*$')
_NO = re.compile(r'^(no|cancelar|cancela|no lo guardes|no lo envies|olvidalo|rechazar)[ .!]*$')
_DICE_HECHO = re.compile(
    r'\b(he (creado|guardado|enviado|actualizado|publicado|pausado)|(ya )?(quedo|queda|esta) (creado|guardado|enviado|actualizado|publicado|pausado)'
    r'|(servicio|precio|mensaje) (creado|guardado|enviado|actualizado|publicado|pausado)|^(listo, )?(cree|guarde|envie|actualice|publique|pause)\b)'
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
    }
    base.update(datos)
    return base


class _SesionV2:
    def __init__(self, taller, hilo, user, texto: str, previos: list[dict[str, Any]]):
        self.taller = taller
        self.hilo = hilo
        self.user = user
        self.texto = texto
        self.previos = previos
        self.pasos: list[dict[str, Any]] = []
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

        if nombre == 'proponer_enviar_mensaje_cliente':
            res = proponer_enviar_mensaje_cliente(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_enviar_cotizacion_cliente':
            res = proponer_enviar_cotizacion_cliente(self.taller, self.user, args)
            return self._procesar_propuesta(nombre, res)

        if nombre == 'proponer_gestionar_caso':
            res = proponer_gestionar_caso(self.taller, args)
            return self._procesar_propuesta(nombre, res)

        return {'error': f'Herramienta desconocida: {nombre}'}, None

    def _registrar_lectura(self, nombre: str, resultado: dict[str, Any]) -> dict[str, Any]:
        etiqueta = HERRAMIENTAS_LECTURA.get(nombre, f'Consulté {nombre}')
        self.pasos.append({'texto': etiqueta, 'estado': 'hecho', 'herramienta': nombre})
        cifras_de(resultado, self.cifras)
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
        turno = _turno(
            haciendo='Esperando tu permiso',
            titulo=permiso.get('titulo') or 'Permiso requerido',
            resumen=resumen,
            filas=filas,
            pasos=list(self.pasos),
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
        f'Eres el Agente autónomo del taller «{taller.nombre}» (Chile, CLP, español natural y directo).\n'
        f'Fecha de hoy: {hoy}.{bloque_reglas}\n\n'
        'Principios obligatorios de operación:\n'
        '1. INVESTIGA SOLO ANTES DE RESPONDER: usa las herramientas de lectura libremente y en varios pasos '
        'si hace falta. Ejemplo: si te preguntan por un cliente X, primero busca al cliente y luego consulta '
        'sus servicios pendientes; si te piden clasificar servicios, llama listar_y_clasificar_servicios; '
        'si te piden crear o publicar un servicio, consulta primero listar_y_clasificar_servicios y buscar_catalogo_servicios.\n'
        '2. CERO DATOS INVENTADOS: nunca inventes precios, clientes, estados ni conteos. Si una consulta devuelve '
        'vacío o error, intenta una búsqueda alternativa más amplia o díselo claramente al dueño.\n'
        '3. PERMISO EXPLÍCITO PARA ACCIONES CON EFECTO: nunca digas que creaste, modificaste, publicaste, pausaste '
        'o enviaste algo sin llamar primero a la herramienta proponer_* correspondiente. Al llamar proponer_*, el sistema '
        'le mostrará al dueño una tarjeta de permiso para aprobar con un toque.\n'
        '4. CREAR/MODIFICAR SERVICIOS: antes de llamar proponer_servicio, verifica duplicados y si falta mano de obra, '
        'si lleva repuestos o para qué vehículos aplica, pregúntalo de forma breve y ordenada. Si faltan precios de '
        'repuestos, usa buscar_precios_mercado con marca y modelo de referencia.\n'
        '5. MENSAJES, COTIZACIONES Y DOCUMENTOS A CLIENTES (FLUJO COMPLETO DE PRINCIPIO A FIN): '
        'PROHIBIDO responder "conecta tu canal de WhatsApp", pedir configurar integraciones o detenerte por falta de canal conectado. '
        'Cuando el dueño pida contactar a un cliente o enviarle un mensaje, cotización completa, PDF o link: '
        '(a) busca primero al cliente y sus servicios/cotizaciones pendientes (teléfono, correo, vehículo, órdenes, cotizaciones); '
        '(b) si pidió enviar una cotización completa o documento, usa la cotización existente (cotizacion_id) o pasa los datos completos '
        'en proponer_enviar_cotizacion_cliente / proponer_enviar_mensaje_cliente para que el sistema emita la cotización real con link público y PDF descargable; '
        '(c) redacta un mensaje claro, estructurado y profesional y llama SIEMPRE a proponer_enviar_mensaje_cliente o proponer_enviar_cotizacion_cliente '
        'para que al aprobar en un toque el sistema lo entregue automáticamente por el mejor canal disponible o abra WhatsApp directo con todo listo.\n'
        '6. RESPUESTAS CLARAS Y ORGANIZADAS: entrega resúmenes limpios, con conteos exactos, categorías o listas '
        'fáciles de leer en móvil. Si el dueño te da una regla permanente del taller, guárdala con guardar_regla_taller.'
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
            for fc in function_calls:
                nombre = str(fc.get('name') or '').strip()
                args = fc.get('args') if isinstance(fc.get('args'), dict) else {}
                try:
                    resultado_llm, turno_permiso = sesion.ejecutar_herramienta(nombre, args)
                except Exception:
                    logger.exception('Agente del taller v2: falló herramienta %s', nombre)
                    resultado_llm, turno_permiso = {'error': f'La herramienta {nombre} falló.'}, None

                if turno_permiso is not None:
                    return turno_permiso, None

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


def responder_razonando(taller, texto: str, *, hilo_id=None, user=None, confirmar: str | None = None) -> dict[str, Any]:
    from mecanimovilapp.apps.agente_ia.models import AgenteDuenoMensaje as Mensaje
    from mecanimovilapp.apps.agente_ia.services.agente_dueno import _cerrar_turno, _hilo

    hilo, _ = _hilo(taller, hilo_id, texto)
    previos = list(hilo.mensajes.order_by('-creado_en').values('rol', 'texto')[:_MAX_HISTORIAL])
    previos.reverse()
    Mensaje.objects.create(hilo=hilo, rol=Mensaje.ROL_DUENO, texto=texto)
    pendiente = hilo.accion_pendiente if isinstance(hilo.accion_pendiente, dict) else {}
    vigente = pendiente if pendiente.get('tipo') == PROPUESTA and pendiente.get('token') else None
    p_texto = plano(texto)

    sesion: _SesionV2 | None = None
    if confirmar or (vigente and _SI.match(p_texto)):
        if vigente and (not confirmar or secrets.compare_digest(str(confirmar), str(vigente.get('token')))):
            # Se consume antes de ejecutar: un doble toque no repite la acción.
            hilo.accion_pendiente = {}
            hilo.save(update_fields=['accion_pendiente'])
            turno = _turno(**ejecutar_propuesta(taller, hilo, vigente, user))
            turno['accion_pendiente'] = {}
        else:
            turno = _turno(
                resumen='Esa propuesta ya no está vigente. Pídemela de nuevo.',
                accion_pendiente=pendiente,
            )
    elif vigente and _NO.match(p_texto):
        turno = _turno(titulo='Sin cambios', resumen='Cancelado. No guardé ni envié nada.', accion_pendiente={})
    else:
        sesion = _SesionV2(taller, hilo, user, texto, previos)
        turno, error = _razonar(sesion)
        if turno is None:
            return {
                'ok': False,
                'motor': MOTOR,
                'hilo_id': hilo.id,
                'error': error,
                'haciendo': '',
                'titulo': 'Agente del taller',
                'resumen': 'No pude razonar el pedido ahora. No cambié nada; intenta otra vez.',
                'filas': [],
                'memoria_ids': [],
                'confirmacion': None,
                'permiso': None,
                'abrir_whatsapp': None,
                'pasos': list(sesion.pasos),
            }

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
    if respuesta.get('confirmacion') and turno.get('token'):
        respuesta['confirmacion']['token'] = turno['token']
    return respuesta
