"""Orquestador Multi-Agente en 6 Fases con Estado Compartido, Evaluador/Crítico y Autoaprendizaje.

Fases:
1. Recepción y desambiguación (Router)
2. Planificación y descomposición (Planner + consulta de aprendizajes del taller)
3. Asignación y enrutamiento a los 5 Agentes Especializados
4. Ejecución y gestión de estado compartido (blackboard)
5. Validación y autorreflexión (Agente Evaluador / Crítico, máx. 2 ciclos)
6. Síntesis, entrega en cards y Autoaprendizaje (AgenteProcedimientoAprendido)
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from dataclasses import dataclass, field
from typing import Any

from django.utils import timezone

from mecanimovilapp.apps.agente_ia.services.agente_dueno_bloques import (
    bloque_orquestacion,
    bloque_preguntas_aclaratorias,
)
from mecanimovilapp.apps.agente_ia.services.agente_dueno_especialistas import (
    ESPECIALISTAS,
    declaraciones_para_agentes,
    obtener_especialista,
)
from mecanimovilapp.apps.agente_ia.services.agente_dueno_herramientas import (
    leer_reglas_taller,
    plano,
)
from mecanimovilapp.apps.agente_ia.services.contexto_patente import detectar_patente_en_texto

logger = logging.getLogger(__name__)

_TELEFONO_RE = re.compile(r'(?:\+?56\s*9|(?<!\d)9)[\s\-]?\d{4}[\s\-]?\d{4}')
_CLIENTE_RE = re.compile(
    r'(?:para\s+(?:el\s+|la\s+)?cliente|cliente)\s+([a-záéíóúñ]+(?:\s+[a-záéíóúñ]+){0,2})',
    re.IGNORECASE,
)
_SERVICIO_RE = re.compile(
    r'(?:es\s+para|para\s+el\s+servicio\s+de|para\s+un|para\s+una|para)\s+'
    r'((?:cambio|reparacion|mantencion|mantenimiento|revision|diagnostico|alineacion|balanceo|instalacion|rectificacion|ajuste|limpieza)'
    r'[a-z0-9áéíóúñ\s]{2,65}?)(?=\s+(?:par[a]?\s+vehiculo|vehiculo|patente|del\s+auto|con\s+patente|telefono|numero)|[.,;]|$)',
    re.IGNORECASE,
)
_PIDE_DATOS_VEHICULO_RE = re.compile(
    r'(?:confirmes?|indiques?|necesito|dame|pasame|enviame).{0,60}(?:marca.{0,20}modelo|modelo.{0,20}a[nñ]o)',
    re.IGNORECASE,
)
_DICE_HECHO_RE = re.compile(
    r'\b(he (creado|guardado|enviado|actualizado|publicado|pausado|agendado|cancelado|eliminado)'
    r'|ya (cree|guarde|envie|actualice|publique|pause|agende|cancele|elimine)'
    r'|^(listo[,! ]+)?(cree|guarde|envie|actualice|publique|pause|agende|cancele|elimine)\b)'
)
_MARKDOWN_CRUDO_RE = re.compile(r'(^#{1,6}\s+|^\s*---\s*$|\*\*|^\s*\*\s{2,})', re.MULTILINE)

_MAX_PASOS_ESPECIALISTA = 8
_MAX_CICLOS_CRITICO = 2
_MAX_REINTENTOS_HERRAMIENTA = 2


@dataclass
class EstadoOrquestacion:
    """Blackboard compartido entre las 6 fases y todos los especialistas del turno."""

    sesion: Any
    entidades: dict[str, Any] = field(default_factory=dict)
    intencion: str = 'gestion_taller'
    plan: list[dict[str, Any]] = field(default_factory=list)
    agentes_asignados: list[str] = field(default_factory=list)
    vehiculo_resuelto: dict[str, Any] | None = None
    cliente_resuelto: dict[str, Any] | None = None
    cotizacion_calculada: dict[str, Any] | None = None
    procedimientos_previos: list[dict[str, Any]] = field(default_factory=list)
    herramientas_ejecutadas: list[str] = field(default_factory=list)
    errores_herramientas: list[dict[str, Any]] = field(default_factory=list)
    herramientas_exitosas: int = 0
    reintentos_bucle: int = 0
    agentes_participantes: list[dict[str, Any]] = field(default_factory=list)
    fases_completadas: list[str] = field(default_factory=list)
    evaluador_resultado: dict[str, Any] = field(
        default_factory=lambda: {'aprobado': True, 'ciclos': 1, 'observaciones': []},
    )
    aprendizaje_guardado: dict[str, Any] | None = None

    def registrar_agente(self, agente_id: str, resumen: str, estado: str = 'hecho') -> None:
        esp = obtener_especialista(agente_id)
        for item in self.agentes_participantes:
            if item['id'] == esp.id:
                item['resumen'] = resumen[:180]
                item['estado'] = estado
                return
        self.agentes_participantes.append({
            'id': esp.id,
            'nombre': esp.nombre,
            'estado': estado,
            'resumen': resumen[:180],
        })


def _extraer_entidades(texto: str) -> dict[str, Any]:
    raw = (texto or '').strip()
    p = plano(raw)
    patente = detectar_patente_en_texto(raw) or ''
    tel_m = _TELEFONO_RE.search(raw)
    telefono = re.sub(r'[\s\-]', '', tel_m.group(0)) if tel_m else ''

    cliente_nombre = ''
    cli_m = _CLIENTE_RE.search(raw)
    if cli_m:
        cand = re.sub(r'\b(numero|telefono|fono|celular|patente|para|con)\b.*$', '', cli_m.group(1), flags=re.IGNORECASE).strip(' ,.:;')
        if cand:
            cliente_nombre = cand.title()

    servicio = ''
    serv_m = _SERVICIO_RE.search(raw)
    if serv_m:
        servicio = serv_m.group(1).strip(' ,.:;')
    elif re.search(r'kit\s+de\s+embrague|embrague', p):
        servicio = 'Cambio de kit de embrague'

    con_repuestos = bool(re.search(r'\b(con\s+repuestos?|incluy\w*\s+repuestos?|repuestos?)\b', p))
    sin_repuestos = bool(re.search(r'\bsin\s+repuestos?\b', p))
    if sin_repuestos:
        con_repuestos = False

    return {
        'patente': patente,
        'cliente_nombre': cliente_nombre,
        'cliente_telefono': telefono,
        'servicio': servicio,
        'con_repuestos': con_repuestos,
    }


def _clasificar_intencion(texto: str, entidades: dict[str, Any]) -> tuple[str, list[str]]:
    """Router determinístico: detecta intención y qué especialistas participan."""
    p = plano(texto)
    pide_cotizar = bool(re.search(r'\b(cotiz\w*|presupuest\w*)\b', p)) and not bool(
        re.search(r'\b(elimin\w*|borr\w*|anul\w*|list\w*|muestra\w*|ver\s+las|cuantas)\s+(?:la|las|el|los)?\s*cotiz', p)
    )
    pide_enviar = bool(re.search(r'\b(envia\w*|manda\w*|whatsapp|compart\w*)\b', p))
    pide_conciliar = bool(re.search(
        r'\b(concili\w*|vino\s+(ayer|hoy)|pago\s+\$?\d|se\s+hizo|ya\s+(vino|pago|se\s+hizo|cancelo)|no\s+concreto|cancelo\s+por\s+whatsapp|agendo\s+por\s+whatsapp)\b',
        p,
    ))
    pide_seguimiento = pide_conciliar or bool(re.search(r'\b(seguimiento|pendientes?|sin\s+responder|recordatorio|esperando)\b', p))
    tiene_patente = bool(entidades.get('patente'))

    agentes: list[str] = []
    if tiene_patente:
        agentes.append('captura')

    if pide_cotizar:
        if 'captura' not in agentes and (entidades.get('cliente_nombre') or entidades.get('cliente_telefono')):
            agentes.append('captura')
        agentes.append('cotizaciones')
        if pide_enviar:
            agentes.append('envio')
        intencion = 'cotizacion_con_repuestos' if entidades.get('con_repuestos') else 'cotizacion'
        return intencion, agentes

    if pide_enviar and not re.search(r'\b(servicio|oferta|catalogo|agenda|cita|caja|costo|equipo)\b', p):
        if 'captura' not in agentes and entidades.get('cliente_nombre'):
            agentes.append('captura')
        agentes.append('envio')
        return 'envio_cliente', agentes

    if pide_seguimiento:
        agentes.append('seguimiento')
        return 'seguimiento_cliente', agentes

    if tiene_patente and not re.search(r'\b(elimin\w*|borr\w*|edit\w*|crea\w*|agenda\w*)\b', p):
        return 'consulta_patente', agentes

    # Consultas y mutaciones generales del taller (incluyendo tareas no parametrizadas)
    agentes.append('taller')
    return 'gestion_taller', agentes


def fase_1_recepcion_router(estado: EstadoOrquestacion) -> None:
    """Fase 1: Recepción, extracción de entidades y enrutamiento."""
    texto = estado.sesion.texto
    estado.entidades = _extraer_entidades(texto)
    estado.intencion, estado.agentes_asignados = _clasificar_intencion(texto, estado.entidades)
    estado.fases_completadas.append('1. Recepción y desambiguación')


def _consultar_aprendizajes_taller(taller, intencion: str, texto: str) -> list[dict[str, Any]]:
    """Busca procedimientos aprendidos previamente por este taller relevantes al pedido actual."""
    from mecanimovilapp.apps.agente_ia.models import AgenteProcedimientoAprendido

    qs = AgenteProcedimientoAprendido.objects.filter(taller=taller, exitoso=True).order_by('-veces_usado', '-actualizado_en')[:15]
    palabras = {w for w in re.findall(r'[a-z0-9]{4,}', plano(texto))}
    relevantes: list[dict[str, Any]] = []
    for proc in qs:
        score = 0
        if proc.intencion_clave == intencion:
            score += 3
        texto_proc = plano(f'{proc.nombre} {proc.descripcion} {proc.intencion_clave}')
        for w in palabras:
            if w in texto_proc:
                score += 1
        if score >= 2:
            relevantes.append({
                'id': proc.id,
                'nombre': proc.nombre,
                'intencion_clave': proc.intencion_clave,
                'agentes_usados': list(proc.agentes_usados or []),
                'herramientas_usadas': list(proc.herramientas_usadas or []),
                'pasos_resumen': list(proc.pasos_resumen or []),
                'veces_usado': proc.veces_usado,
            })
    return relevantes[:3]


def fase_2_planificacion(estado: EstadoOrquestacion) -> None:
    """Fase 2: Descomposición en subtareas ordenadas + consulta de autoaprendizaje del taller."""
    estado.procedimientos_previos = _consultar_aprendizajes_taller(
        estado.sesion.taller, estado.intencion, estado.sesion.texto,
    )
    plan: list[dict[str, Any]] = []
    ent = estado.entidades
    for aid in estado.agentes_asignados:
        esp = obtener_especialista(aid)
        if aid == 'captura':
            obj = (
                f'Resolver patente {ent["patente"]} (GetAPI/BD) y buscar cliente'
                if ent.get('patente')
                else 'Identificar cliente, vehículo y servicio del pedido'
            )
        elif aid == 'cotizaciones':
            obj = f'Calcular mano de obra y repuestos reales para {ent.get("servicio") or "el servicio"} y proponer cotización'
        elif aid == 'envio':
            obj = 'Preparar emisión de link público/PDF y envío al cliente'
        elif aid == 'seguimiento':
            obj = 'Revisar pendientes y proponer seguimiento al cliente'
        else:
            obj = 'Ejecutar gestión del taller o tarea operativa en base de datos'
        plan.append({'agente': esp.id, 'nombre': esp.nombre, 'objetivo': obj, 'estado': 'pendiente'})
    estado.plan = plan
    estado.fases_completadas.append('2. Planificación y descomposición')


def _ejecutar_captura_deterministica(estado: EstadoOrquestacion) -> None:
    """
    Fase 3/4 (Especialista Captura): cuando el dueño entregó una patente o datos de cliente,
    resuelve inmediatamente la patente vía GetAPI/BD y busca al cliente en el estado compartido
    sin desperdiciar rondas LLM ni permitir que el agente se rinda pidiendo marca/modelo/año.
    """
    ent = estado.entidades
    sesion = estado.sesion
    resumen_partes: list[str] = []

    if ent.get('patente'):
        res_pat, _ = sesion.ejecutar_herramienta('consultar_patente_vehiculo', {'patente': ent['patente']})
        estado.herramientas_ejecutadas.append('consultar_patente_vehiculo')
        if isinstance(res_pat, dict):
            estado.vehiculo_resuelto = res_pat
            if res_pat.get('encontrado'):
                v = res_pat.get('vehiculo') or {}
                desc = ' '.join(x for x in [v.get('marca'), v.get('modelo'), str(v.get('anio') or '')] if x).strip()
                resumen_partes.append(f'Patente {ent["patente"]}: {desc} ({res_pat.get("fuente")})')
            else:
                resumen_partes.append(f'Patente {ent["patente"]} consultada sin resultados ({res_pat.get("error") or "sin datos"})')

    query_cli = ent.get('cliente_telefono') or ent.get('cliente_nombre') or ''
    if query_cli:
        res_cli, _ = sesion.ejecutar_herramienta('buscar_clientes', {'query': query_cli})
        estado.herramientas_ejecutadas.append('buscar_clientes')
        if isinstance(res_cli, dict):
            estado.cliente_resuelto = res_cli
            total_cli = len(res_cli.get('clientes') or [])
            if total_cli:
                resumen_partes.append(f'Cliente encontrado ({total_cli} coincidencia)')
            else:
                resumen_partes.append(f'Cliente nuevo ({ent.get("cliente_nombre") or query_cli})')

    if resumen_partes:
        estado.registrar_agente('captura', ' · '.join(resumen_partes), estado='hecho')
        for p in estado.plan:
            if p['agente'] == 'captura':
                p['estado'] = 'hecho'


def _prompt_orquestado(estado: EstadoOrquestacion, feedback_critico: str = '') -> str:
    taller = estado.sesion.taller
    reglas = leer_reglas_taller(taller)
    bloque_reglas = (
        '\nReglas operativas guardadas de este taller:\n' + '\n'.join(f'- {r}' for r in reglas)
        if reglas else ''
    )
    hoy = timezone.localdate().isoformat()

    roles_txt = '\n'.join(
        f'- {obtener_especialista(aid).nombre}: {obtener_especialista(aid).instruccion}'
        for aid in estado.agentes_asignados
    )

    blackboard: dict[str, Any] = {
        'intencion': estado.intencion,
        'entidades': estado.entidades,
    }
    if estado.vehiculo_resuelto:
        blackboard['vehiculo_resuelto'] = {
            'encontrado': estado.vehiculo_resuelto.get('encontrado'),
            'fuente': estado.vehiculo_resuelto.get('fuente'),
            'vehiculo': estado.vehiculo_resuelto.get('vehiculo'),
            'error': estado.vehiculo_resuelto.get('error'),
        }
    if estado.cliente_resuelto:
        blackboard['clientes_encontrados'] = (estado.cliente_resuelto.get('clientes') or [])[:3]
    if estado.cotizacion_calculada:
        blackboard['cotizacion_calculada'] = {
            'servicio_nombre': estado.cotizacion_calculada.get('servicio_nombre'),
            'mano_obra_clp': estado.cotizacion_calculada.get('mano_obra_clp'),
            'costo_repuestos_clp': estado.cotizacion_calculada.get('costo_repuestos_clp'),
            'total_clp': estado.cotizacion_calculada.get('total_clp'),
            'repuestos': estado.cotizacion_calculada.get('repuestos'),
        }

    bloque_aprendizaje = ''
    if estado.procedimientos_previos:
        lineas_ap = [
            f'- {p["nombre"]} (herramientas: {", ".join(p["herramientas_usadas"])})'
            for p in estado.procedimientos_previos
        ]
        bloque_aprendizaje = '\nProcedimientos aprendidos previamente por este taller (reutilízalos si aplican):\n' + '\n'.join(lineas_ap)

    bloque_critico = f'\nCORRECCIÓN DEL EVALUADOR (OBLIGATORIO RESOLVER): {feedback_critico}' if feedback_critico else ''

    return (
        f'Eres el sistema Multi-Agente del taller «{taller.nombre}» (Chile, CLP, español natural, directo y resolutivo).\n'
        f'Fecha de hoy: {hoy}.{bloque_reglas}\n\n'
        f'Especialistas activos para este turno:\n{roles_txt}\n\n'
        f'Estado compartido (blackboard) ya resuelto:\n{json.dumps(blackboard, ensure_ascii=False)}'
        f'{bloque_aprendizaje}{bloque_critico}\n\n'
        'Reglas obligatorias del sistema multi-agente:\n'
        '1. NUNCA pidas marca, modelo ni año si ya están en vehiculo_resuelto o si hay patente sin consultar con consultar_patente_vehiculo.\n'
        '2. Para cotizaciones con repuestos, usa cotizar_servicio_con_repuestos y luego proponer_cotizacion(accion="crear", ...) con todos los datos completos (cliente, teléfono, marca, modelo, año, patente, repuestos_json, mano_obra_clp, costo_repuestos_clp, total_clp).\n'
        '3. Para tareas nuevas o menos comunes del taller, inspecciona con consultar_entidad_taller y ejecuta con proponer_accion_taller.\n'
        '4. FORMATO LIMPIO SIN MARKDOWN CRUDO: la app ya muestra cards estructuradas ordenadas. NO uses ###, **, --- ni listas con *   . Escribe 2-4 líneas claras y naturales.\n'
        '5. Nunca pidas conectar un canal ni te detengas por integraciones; usa proponer_enviar_cotizacion_cliente o proponer_enviar_mensaje_cliente para emitir link público/PDF o abrir WhatsApp en 1 toque.\n'
        '6. NUNCA afirmes que una escritura o envío ya quedó hecho sin haber llamado a proponer_* para pedir permiso al dueño.'
    )


def _limpiar_markdown_crudo(texto: str) -> str:
    """Elimina Markdown crudo residual (###, **, ---, bullets con *) si el modelo lo coló."""
    if not texto:
        return texto
    limpio = re.sub(r'^#{1,6}\s+', '', texto, flags=re.MULTILINE)
    limpio = re.sub(r'^\s*---\s*$', '', limpio, flags=re.MULTILINE)
    limpio = limpio.replace('**', '')
    limpio = re.sub(r'^\s*\*\s+', '• ', limpio, flags=re.MULTILINE)
    limpio = re.sub(r'\n{3,}', '\n\n', limpio)
    return limpio.strip()


def _construir_contents(previos: list[dict[str, Any]], texto_actual: str) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    for msg in previos[-24:]:
        txt = str(msg.get('texto') or '').strip()
        if not txt:
            continue
        role = 'user' if msg.get('rol') == 'dueno' else 'model'
        if contents and contents[-1]['role'] == role:
            contents[-1]['parts'].append({'text': txt})
        else:
            contents.append({'role': role, 'parts': [{'text': txt}]})
    if contents and contents[-1]['role'] == 'user':
        contents[-1]['parts'].append({'text': texto_actual})
    else:
        contents.append({'role': 'user', 'parts': [{'text': texto_actual}]})
    return contents


def _ejecutar_bucle_especialistas(
    estado: EstadoOrquestacion,
    *,
    feedback_critico: str = '',
) -> tuple[dict[str, Any] | None, str | None]:
    from mecanimovilapp.apps.agente_ia.services.agente_dueno_razonador import PROPUESTA, _turno
    from mecanimovilapp.apps.agente_ia.services.orquestador import _llamar_gemini_con_herramientas

    sesion = estado.sesion
    decls = declaraciones_para_agentes(estado.agentes_asignados)
    system_inst = _prompt_orquestado(estado, feedback_critico=feedback_critico)
    contents = _construir_contents(sesion.previos, sesion.texto)

    progreso = getattr(sesion, 'progreso', None)
    fallos_por_herramienta: dict[str, int] = {}

    for indice in range(_MAX_PASOS_ESPECIALISTA):
        iteracion_num = indice + 1
        if progreso is not None:
            agente_actual = obtener_especialista(estado.agentes_asignados[0]).nombre if estado.agentes_asignados else 'Agente del taller'
            progreso.avanzar(
                f'iter_{iteracion_num}',
                f'Ejecutando paso {iteracion_num} del plan',
                detalle=f'Iteración {iteracion_num}/{_MAX_PASOS_ESPECIALISTA}',
                porcentaje=min(80, 46 + iteracion_num * 5),
                agente=agente_actual,
                iteracion=iteracion_num,
            )

        decision, error = _llamar_gemini_con_herramientas(
            contents=contents,
            function_declarations=decls,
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
            hubo_error_en_iter = False
            for fc in function_calls:
                nombre = str(fc.get('name') or '').strip()
                args = fc.get('args') if isinstance(fc.get('args'), dict) else {}
                if fallos_por_herramienta.get(nombre, 0) >= _MAX_REINTENTOS_HERRAMIENTA:
                    resultado_llm, turno_permiso = {
                        'error': (
                            f'Se alcanzó el límite de {_MAX_REINTENTOS_HERRAMIENTA} reintentos para {nombre}. '
                            'Usa una alternativa o informa con claridad al dueño qué faltó.'
                        ),
                        'limite_reintentos': True,
                    }, None
                else:
                    try:
                        resultado_llm, turno_permiso = sesion.ejecutar_herramienta(nombre, args)
                    except Exception as exc:
                        logger.exception('Orquestador multi-agente: falló herramienta %s', nombre)
                        resultado_llm, turno_permiso = {'error': f'La herramienta {nombre} falló: {exc}'}, None

                estado.herramientas_ejecutadas.append(nombre)
                es_error_tool = isinstance(resultado_llm, dict) and (
                    bool(resultado_llm.get('error')) or resultado_llm.get('ok') is False
                ) and turno_permiso is None
                if es_error_tool:
                    hubo_error_en_iter = True
                    fallos_por_herramienta[nombre] = fallos_por_herramienta.get(nombre, 0) + 1
                    estado.reintentos_bucle += 1
                    msg_err = str(resultado_llm.get('error') or 'Error al ejecutar herramienta')[:180]
                    estado.errores_herramientas.append({
                        'herramienta': nombre,
                        'iteracion': iteracion_num,
                        'error': msg_err,
                    })
                    if progreso is not None:
                        progreso.registrar_reintento(
                            f'{nombre}: {msg_err}',
                            iteracion=iteracion_num,
                            herramienta=nombre,
                        )
                    # Instruir explícitamente al modelo para reintentar o cambiar de enfoque
                    if isinstance(resultado_llm, dict) and not resultado_llm.get('limite_reintentos'):
                        resultado_llm = {
                            **resultado_llm,
                            'instruccion_bucle': (
                                'Revisa el error, corrige los parámetros o prueba otra herramienta alternativa '
                                'para completar la tarea. Si falta un dato del dueño, pídelo con claridad.'
                            ),
                        }
                else:
                    estado.herramientas_exitosas += 1
                # Actualizar blackboard según herramienta ejecutada
                if nombre == 'consultar_patente_vehiculo' and isinstance(resultado_llm, dict):
                    estado.vehiculo_resuelto = resultado_llm
                    estado.registrar_agente('captura', f'Consultó patente {resultado_llm.get("patente")}')
                elif nombre == 'cotizar_servicio_con_repuestos' and isinstance(resultado_llm, dict):
                    estado.cotizacion_calculada = resultado_llm
                    estado.registrar_agente('cotizaciones', f'Calculó cotización ({resultado_llm.get("total_clp")} CLP)')
                elif nombre in ('proponer_cotizacion', 'preparar_borrador_cotizacion'):
                    estado.registrar_agente('cotizaciones', 'Preparó propuesta de cotización lista para aprobar')
                elif nombre in ('proponer_enviar_cotizacion_cliente', 'proponer_enviar_mensaje_cliente'):
                    estado.registrar_agente('envio', 'Preparó envío al cliente')
                elif nombre in ('proponer_servicio', 'proponer_cita', 'proponer_orden', 'proponer_accion_taller', 'consultar_entidad_taller', 'listar_y_clasificar_servicios', 'consultar_caja_taller'):
                    estado.registrar_agente('taller', f'Ejecutó {nombre}')

                if turno_permiso is not None:
                    turnos_permiso.append(turno_permiso)
                    continue
                payload_res = resultado_llm if isinstance(resultado_llm, dict) else {'resultado': resultado_llm}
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
                token = secrets.token_urlsafe(12)
                sub_acciones = [t['accion_pendiente'] for t in turnos_permiso if isinstance(t.get('accion_pendiente'), dict)]
                detalles_lote: list[dict[str, Any]] = []
                for t in turnos_permiso:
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

        if _DICE_HECHO_RE.search(plano(texto_respuesta)) and indice < _MAX_PASOS_ESPECIALISTA - 1:
            if model_parts:
                contents.append({'role': 'model', 'parts': model_parts})
            contents.append({
                'role': 'user',
                'parts': [{
                    'text': (
                        'ATENCIÓN: No se ejecutó ninguna escritura ni envío todavía. '
                        'Llama la herramienta proponer_* correspondiente para pedir permiso al dueño.'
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
        bloques_ui=list(sesion.bloques_ui),
    ), None



_COTIZAR_IGUAL_RE = re.compile(
    r'\b(cotiza\s+igual|con\s+lo\s+que\s+tienes|hazla\s+igual|estima\s+igual|sin\s+preguntar|arma\s+igual|igual\s+nom[aá]s)\b',
    re.IGNORECASE,
)
_VEHICULO_MENCION_RE = re.compile(
    r'\b(19[89]\d|20[0-2]\d)\b|\b(toyota|chevrolet|hyundai|kia|suzuki|nissan|mazda|peugeot|ford|volkswagen|vw|honda|mitsubishi|subaru|chery|mg|jac|renault|fiat|citroen|jeep|bmw|mercedes|audi|volvo|ssangyong|maxus|great\s+wall|haval|changan|byd|opel|seat|skoda|ram|dodge|gmc|isuzu|mahindra)\b',
    re.IGNORECASE,
)
_SOLO_DIAGNOSTICO_RE = re.compile(
    r'\b(diagnostico|escaneo|scanner|alineacion|balanceo|revision\s+general|inspeccion|lavado|regulacion)\b',
    re.IGNORECASE,
)
_ALCANCE_REPUESTOS_RE = re.compile(
    r'\b(con\s+repuestos?|sin\s+repuestos?|solo\s+mano\s+de\s+obra|mano\s+de\s+obra\s+sola|cliente\s+trae|trae\s+(?:los\s+)?repuestos?|incluy\w*\s+repuestos?|repuestos?\s+incluidos?|mas\s+repuestos?|\+\s*repuestos?)\b',
    re.IGNORECASE,
)


def detectar_datos_faltantes_cotizacion(
    texto: str,
    entidades: dict[str, Any],
    vehiculo_resuelto: dict[str, Any] | None = None,
    previos: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    Detecta de 1 a 3 vacíos críticos antes de cotizar para afinar precisión.
    - No estorba si el dueño ya entregó vehículo + servicio claro + alcance de repuestos.
    - Respeta "cotiza igual / con lo que tienes" sin bloquear.
    """
    raw = (texto or '').strip()
    if _COTIZAR_IGUAL_RE.search(plano(raw)):
        return []

    contexto_dueno = ' '.join(
        str(m.get('texto') or '')
        for m in (previos or [])[-4:]
        if isinstance(m, dict) and m.get('rol') == 'dueno'
    )
    combinado = f'{contexto_dueno} {raw}'.strip()
    p_comb = plano(combinado)

    preguntas: list[dict[str, Any]] = []

    # 1. Vehículo sin identificar (sin patente resuelta ni marca/modelo/año)
    veh_ok = bool((vehiculo_resuelto or {}).get('encontrado'))
    tiene_patente = bool(entidades.get('patente') or detectar_patente_en_texto(combinado))
    tiene_vehiculo_texto = bool(_VEHICULO_MENCION_RE.search(combinado))
    if not veh_ok and not tiene_patente and not tiene_vehiculo_texto:
        preguntas.append({
            'id': 'vehiculo',
            'campo': 'vehiculo',
            'pregunta': '¿Cuál es la patente o la marca, modelo, año y motor del vehículo?',
            'opciones': [
                {'etiqueta': 'Cotiza igual con lo que tienes', 'envia': f'{raw}. Cotiza igual con lo que tienes'},
            ],
        })

    # 2. Servicio faltante o con ambigüedad crítica (pastillas != balatas; kit != bomba/cilindro)
    servicio_detectado = str(entidades.get('servicio') or '').strip()
    menciona_frenos = bool(re.search(r'\bfrenos?\b', p_comb))
    especifica_frenos = bool(re.search(r'\b(pastillas?|balatas?|discos?|rectific\w*|liquido|caliper|tambor|delanter\w*|traser\w*)\b', p_comb))
    menciona_embrague = bool(re.search(r'\bembrague\b', p_comb))
    especifica_embrague = bool(re.search(r'\b(kit|bomba|cilindro|bombin|prensa|volante|disco\s+de\s+embrague|rodamiento)\b', p_comb))

    if menciona_frenos and not especifica_frenos:
        preguntas.append({
            'id': 'alcance_frenos',
            'campo': 'servicio',
            'pregunta': 'En frenos, ¿qué trabajo exacto necesitas cotizar? (pastillas y balatas son repuestos distintos)',
            'opciones': [
                {'etiqueta': 'Pastillas delanteras', 'envia': 'Pastillas de freno delanteras con repuestos'},
                {'etiqueta': 'Pastillas traseras', 'envia': 'Pastillas de freno traseras con repuestos'},
                {'etiqueta': 'Balatas traseras', 'envia': 'Cambio de balatas traseras con repuestos'},
                {'etiqueta': 'Revisión de frenos', 'envia': 'Revisión completa de frenos (solo mano de obra)'},
            ],
        })
    elif menciona_embrague and not especifica_embrague:
        preguntas.append({
            'id': 'alcance_embrague',
            'campo': 'servicio',
            'pregunta': 'En embrague, ¿cotizamos kit completo o un componente puntual (bomba / cilindro)?',
            'opciones': [
                {'etiqueta': 'Kit completo de embrague', 'envia': 'Cambio de kit completo de embrague con repuestos'},
                {'etiqueta': 'Bomba de embrague', 'envia': 'Cambio de bomba de embrague con repuestos'},
                {'etiqueta': 'Cilindro / bombín', 'envia': 'Cambio de cilindro esclavo de embrague con repuestos'},
            ],
        })
    elif not servicio_detectado and not re.search(
        r'\b(aceite|filtro|mantencion|mantenimiento|correa|distribucion|amortiguador|bujia|bateria|alternador|arranque|radiador|termostato|suspension|bandeja|rotula|terminal|homocinetica|rodamiento|scanner|diagnostico|alineacion|balanceo|frenos?|pastillas?|balatas?|embrague|afinamiento|aire\s+acondicionado|escape|inyector|turbo|culata|empaquetadura)\b',
        p_comb,
    ):
        preguntas.append({
            'id': 'servicio',
            'campo': 'servicio',
            'pregunta': '¿Qué servicio o síntoma específico quieres cotizar?',
            'opciones': [
                {'etiqueta': 'Mantención / aceite y filtros', 'envia': 'Mantención con cambio de aceite y filtros con repuestos'},
                {'etiqueta': 'Frenos (pastillas)', 'envia': 'Cambio de pastillas de freno delanteras con repuestos'},
                {'etiqueta': 'Diagnóstico / scanner', 'envia': 'Diagnóstico automotriz con scanner (solo mano de obra)'},
            ],
        })

    # 3. Alcance de repuestos (solo si es servicio que usa repuestos y no se indicó)
    es_solo_diag = bool(_SOLO_DIAGNOSTICO_RE.search(p_comb))
    alcance_definido = bool(_ALCANCE_REPUESTOS_RE.search(p_comb))
    if not es_solo_diag and not alcance_definido and not (menciona_frenos and not especifica_frenos) and not (menciona_embrague and not especifica_embrague):
        preguntas.append({
            'id': 'repuestos',
            'campo': 'repuestos',
            'pregunta': '¿La cotización incluye los repuestos del taller o solo mano de obra (el cliente trae los repuestos)?',
            'opciones': [
                {'etiqueta': 'Con repuestos del taller', 'envia': 'Con repuestos del taller'},
                {'etiqueta': 'Solo mano de obra', 'envia': 'Solo mano de obra, el cliente trae los repuestos'},
            ],
        })

    return preguntas[:3]



_CONTINUAR_IGUAL_RE = re.compile(
    r'\b(hazlo\s+igual|cotiz\w*\s+igual|con\s+lo\s+que\s+tienes|sin\s+preguntar|asi\s+nomas|así\s+nomás|adelante\s+igual)\b',
    re.IGNORECASE,
)


def detectar_datos_faltantes_tarea(
    intencion: str,
    texto: str,
    entidades: dict[str, Any],
    *,
    vehiculo_resuelto: dict[str, Any] | None = None,
    previos: list[dict[str, Any]] | None = None,
    es_reanudacion: bool = False,
) -> tuple[list[dict[str, Any]], str, str]:
    """
    Detecta de 1 a 3 datos críticos faltantes para CUALQUIER tipo de tarea antes de ejecutar.
    Devuelve (preguntas, titulo_tarjeta, contexto_tarjeta).
    No bloquea si ya vienen los datos mínimos, si el dueño pide avanzar igual o en reanudaciones
    cuando ya respondió.
    """
    raw = (texto or '').strip()
    p = plano(raw)
    if _CONTINUAR_IGUAL_RE.search(p):
        return [], '', ''

    if intencion in ('cotizacion', 'cotizacion_con_repuestos'):
        # Si el dueño pide enviar una cotización existente o ya indica precio + destinatario, no frenar pidiendo vehículo.
        if re.search(r'\b(su|la|esa|esta)\s+cotiz\w*\b', p) and re.search(r'\b(envia\w*|manda\w*|whatsapp|compart\w*)\b', p):
            return [], '', ''
        if re.search(r'\$\s*\d{2,3}[.\d]*', raw) and (entidades.get('cliente_telefono') or re.search(r'\+?\d{8,}', raw)):
            return [], '', ''
        pregs = detectar_datos_faltantes_cotizacion(raw, entidades, vehiculo_resuelto, previos)
        return (
            pregs,
            'Para afinar tu cotización',
            'Responde tocando una opción o escribiendo el detalle, o pídeme que cotice igual con lo que tengo.',
        )

    # Si es una reanudación donde el dueño ya respondió con datos concretos, no volver a frenar salvo vacío total.
    if es_reanudacion and len(p.split()) >= 2:
        return [], '', ''

    contexto_dueno = ' '.join(
        str(m.get('texto') or '')
        for m in (previos or [])[-3:]
        if isinstance(m, dict) and m.get('rol') == 'dueno'
    )
    combinado = f'{contexto_dueno} {raw}'.strip()
    p_comb = plano(combinado)
    preguntas: list[dict[str, Any]] = []

    # Caso A: Crear un nuevo servicio del taller sin nombre ni precio
    pide_crear_servicio = bool(re.search(r'\b(quiero\s+crear|crea\w*|agrega\w*|nuevo)\s+(?:un\s+)?(servicio|oferta)\b', p))
    if pide_crear_servicio:
        tiene_precio = bool(re.search(r'\$?\s*\d{3,}', combinado))
        tiene_nombre = bool(re.search(
            r'\b(cambio|frenos|pastillas|aceite|embrague|correa|afinamiento|scanner|diagnostico|alineacion|balanceo|mantencion|bateria|amortiguador|suspension|lavado|pulido)\b',
            p_comb,
        ))
        if not tiene_nombre:
            preguntas.append({
                'id': 'nombre_servicio',
                'campo': 'servicio',
                'pregunta': '¿Cómo se llama el servicio que quieres crear?',
                'opciones': [
                    {'etiqueta': 'Cambio de aceite y filtro', 'envia': 'Crear servicio Cambio de aceite y filtro'},
                    {'etiqueta': 'Cambio de pastillas de freno', 'envia': 'Crear servicio Cambio de pastillas de freno'},
                    {'etiqueta': 'Diagnóstico con scanner', 'envia': 'Crear servicio Diagnóstico con scanner'},
                ],
            })
        if not tiene_precio:
            preguntas.append({
                'id': 'precio_servicio',
                'campo': 'precio',
                'pregunta': '¿Cuál es el precio de mano de obra (CLP) y si incluye repuestos?',
                'opciones': [
                    {'etiqueta': '$25.000 solo mano de obra', 'envia': f'{raw} a $25.000 solo mano de obra'},
                    {'etiqueta': '$45.000 solo mano de obra', 'envia': f'{raw} a $45.000 solo mano de obra'},
                    {'etiqueta': 'Cotizar con repuestos', 'envia': f'{raw} con repuestos incluidos'},
                ],
            })
        if preguntas:
            return (
                preguntas[:3],
                'Faltan datos para crear el servicio',
                'Respóndeme estos puntos y dejo el servicio listo para confirmar en tu catálogo.',
            )

    # Caso B: Agendar una cita sin fecha/hora o sin cliente
    pide_agendar = bool(re.search(r'\b(agend\w*|reserv\w*|program\w*)\s+(?:una\s+)?(cita|hora|visita|trabajo)\b', p))
    if pide_agendar:
        tiene_fecha_hora = bool(re.search(
            r'\b(hoy|manana|mañana|lunes|martes|miercoles|jueves|viernes|sabado|\d{1,2}[:h]\d{0,2}|\d{1,2}/\d{1,2}|\d{4}-\d{2}-\d{2}|am|pm|tarde|mañana)\b',
            p_comb,
        ))
        tiene_cliente = bool(entidades.get('cliente_nombre') or entidades.get('cliente_telefono') or entidades.get('patente'))
        if not tiene_cliente:
            preguntas.append({
                'id': 'cliente_cita',
                'campo': 'cliente',
                'pregunta': '¿Para qué cliente o patente agendamos la cita?',
                'opciones': [
                    {'etiqueta': 'Usar último cliente del chat', 'envia': f'{raw} para el último cliente pendiente'},
                ],
            })
        if not tiene_fecha_hora:
            preguntas.append({
                'id': 'fecha_hora_cita',
                'campo': 'fecha_hora',
                'pregunta': '¿Para qué día y hora quieres agendarla?',
                'opciones': [
                    {'etiqueta': 'Hoy 16:00', 'envia': f'{raw} para hoy a las 16:00'},
                    {'etiqueta': 'Mañana 10:00', 'envia': f'{raw} para mañana a las 10:00'},
                    {'etiqueta': 'Mañana 15:00', 'envia': f'{raw} para mañana a las 15:00'},
                ],
            })
        if preguntas:
            return (
                preguntas[:3],
                'Para agendar la cita',
                'Confírmame estos datos y te dejo la cita lista para aprobar.',
            )

    # Caso C: Enviar mensaje / WhatsApp a un cliente sin destinatario claro
    if intencion == 'envio_cliente':
        tiene_dest = bool(
            entidades.get('cliente_nombre')
            or entidades.get('cliente_telefono')
            or entidades.get('patente')
            or re.search(r'#\d+|cotizacion\s+\d+|\+?\d{8,}', p_comb)
            or re.search(r'\ba\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}', combinado)
        )
        if not tiene_dest:
            preguntas.append({
                'id': 'destinatario_envio',
                'campo': 'cliente',
                'pregunta': '¿A qué cliente (nombre, teléfono o patente) quieres enviarle el mensaje?',
                'opciones': [
                    {'etiqueta': 'Ver clientes pendientes', 'envia': 'Muéstrame los clientes pendientes de respuesta'},
                ],
            })
            return (
                preguntas,
                '¿A quién le enviamos el mensaje?',
                'Indícame el cliente o patente y te preparo el envío para tu aprobación.',
            )

    # Caso D: Cambiar estado de una orden sin indicar el estado destino
    pide_estado_orden = bool(re.search(r'\b(cambi\w*|actualiz\w*|pas\w*|marc\w*)\s+(?:el\s+)?estado\s+(?:de\s+)?(?:la\s+)?orden\b', p))
    if pide_estado_orden:
        tiene_destino = bool(re.search(r'\b(diagnostico|reparacion|espera|lista|entregada|completada|cancelada|en\s+proceso)\b', p_comb))
        if not tiene_destino:
            preguntas.append({
                'id': 'estado_orden_destino',
                'campo': 'estado',
                'pregunta': '¿A qué estado quieres pasar la orden?',
                'opciones': [
                    {'etiqueta': 'En reparación', 'envia': f'{raw} a estado en reparación'},
                    {'etiqueta': 'Lista para entrega', 'envia': f'{raw} a estado lista para entrega'},
                    {'etiqueta': 'Entregada', 'envia': f'{raw} a estado entregada'},
                ],
            })
            return (
                preguntas,
                '¿A qué estado pasamos la orden?',
                'Elige el nuevo estado y preparo la actualización verificada en BD.',
            )

    return [], '', ''


def _evaluar_turno_critico(estado: EstadoOrquestacion, turno: dict[str, Any]) -> tuple[bool, list[str], str | None]:
    """
    Fase 5 — Evaluador / Crítico: revisa criterios objetivos de éxito antes de entregar.
    Devuelve (aprobado, observaciones, agente_re_enrutar).
    """
    observaciones: list[str] = []
    resumen = str(turno.get('resumen') or '')
    if turno.get('preguntas_aclaratorias'):
        return True, observaciones, None
    ent = estado.entidades

    # Criterio 1: Dio patente y pidió marca/modelo/año sin consultar patente
    if ent.get('patente') and 'consultar_patente_vehiculo' not in estado.herramientas_ejecutadas:
        if _PIDE_DATOS_VEHICULO_RE.search(resumen):
            observaciones.append('El usuario dio patente pero no se consultó consultar_patente_vehiculo.')
            return False, observaciones, 'captura'

    # Criterio 2: Pidió cotización con repuestos, vehículo ya resuelto, y no se cotizó ni propuso cotización
    if estado.intencion in ('cotizacion_con_repuestos', 'cotizacion'):
        veh_ok = bool((estado.vehiculo_resuelto or {}).get('encontrado'))
        cotizo = (
            'cotizar_servicio_con_repuestos' in estado.herramientas_ejecutadas
            or 'proponer_cotizacion' in estado.herramientas_ejecutadas
            or 'preparar_borrador_cotizacion' in estado.herramientas_ejecutadas
        )
        if veh_ok and not cotizo:
            observaciones.append('El vehículo ya fue resuelto por patente pero no se calculó ni propuso la cotización.')
            return False, observaciones, 'cotizaciones'
        if veh_ok and 'cotizar_servicio_con_repuestos' in estado.herramientas_ejecutadas and not turno.get('permiso'):
            observaciones.append('Se calculó la cotización pero falta proponerla con proponer_cotizacion para aprobar en 1 toque.')
            return False, observaciones, 'cotizaciones'

    # Criterio 3: Precios en $0 en cotización calculada
    if estado.cotizacion_calculada and estado.cotizacion_calculada.get('ok'):
        if int(estado.cotizacion_calculada.get('total_clp') or 0) <= 0:
            observaciones.append('La cotización calculada tiene total $0; debe tener precios válidos.')
            return False, observaciones, 'cotizaciones'

    # Criterio 4: Afirmó que ya ejecutó mutación sin permiso ni comprobante
    if _DICE_HECHO_RE.search(plano(resumen)) and not turno.get('permiso') and not turno.get('comprobante'):
        observaciones.append('La respuesta afirma un cambio en BD sin haber generado propuesta de permiso ni verificación.')
        return False, observaciones, estado.agentes_asignados[-1] if estado.agentes_asignados else 'taller'

    # Criterio 5: Todas las herramientas invocadas fallaron por error técnico/transitorio y no se logró alternativa ni permiso
    if estado.errores_herramientas and estado.herramientas_exitosas == 0 and not turno.get('permiso'):
        ult_err = str(estado.errores_herramientas[-1].get('error') or 'Error de herramienta')
        es_definitivo = bool(re.search(r'no\s+encontr|no\s+existe|no\s+pertenece|sin\s+permiso|403|404|limite\s+de\s+\d+\s+reintentos', plano(ult_err)))
        if not es_definitivo and len(resumen.strip()) < 25:
            observaciones.append(f'Las herramientas ejecutadas fallaron ({ult_err}); reintentar con enfoque alternativo.')
            return False, observaciones, estado.agentes_asignados[-1] if estado.agentes_asignados else 'taller'

    return True, observaciones, None


def _resolver_cotizacion_fallback_desde_blackboard(estado: EstadoOrquestacion) -> dict[str, Any] | None:
    """
    Si el Evaluador detectó que el vehículo ya está resuelto y el dueño pidió cotización
    pero el LLM no llamó cotizar_servicio_con_repuestos / proponer_cotizacion, el especialista
    de Cotizaciones ejecuta el cálculo y arma la propuesta directamente desde el blackboard.
    """
    sesion = estado.sesion
    ent = estado.entidades
    veh = (estado.vehiculo_resuelto or {}).get('vehiculo') or {}
    servicio = ent.get('servicio') or 'Servicio mecánico'

    if not estado.cotizacion_calculada or not estado.cotizacion_calculada.get('ok'):
        res_cot, _ = sesion.ejecutar_herramienta('cotizar_servicio_con_repuestos', {
            'servicio_nombre': servicio,
            'marca': veh.get('marca') or '',
            'modelo': veh.get('modelo') or '',
            'anio': veh.get('anio') or '',
            'patente': ent.get('patente') or veh.get('patente') or '',
            'cilindraje': veh.get('cilindraje') or '',
            'tipo_motor': veh.get('tipo_motor') or '',
            'con_repuestos': bool(ent.get('con_repuestos', True)),
            'cliente_nombre': ent.get('cliente_nombre') or '',
            'cliente_telefono': ent.get('cliente_telefono') or '',
        })
        estado.herramientas_ejecutadas.append('cotizar_servicio_con_repuestos')
        if isinstance(res_cot, dict) and res_cot.get('ok'):
            estado.cotizacion_calculada = res_cot
            estado.registrar_agente('cotizaciones', f'Calculó cotización ({res_cot.get("total_clp")} CLP)')

    cot = estado.cotizacion_calculada
    if not isinstance(cot, dict) or not cot.get('ok'):
        return None

    _, turno_permiso = sesion.ejecutar_herramienta('proponer_cotizacion', {
        'accion': 'crear',
        'cliente_nombre': ent.get('cliente_nombre') or 'Cliente',
        'cliente_telefono': ent.get('cliente_telefono') or '',
        'vehiculo_marca': veh.get('marca') or '',
        'vehiculo_modelo': veh.get('modelo') or '',
        'vehiculo_anio': veh.get('anio') or '',
        'vehiculo_patente': ent.get('patente') or veh.get('patente') or '',
        'vehiculo_cilindraje': veh.get('cilindraje') or '',
        'servicio_nombre': cot.get('servicio_nombre') or servicio,
        'mano_obra_clp': cot.get('mano_obra_clp') or 0,
        'costo_repuestos_clp': cot.get('costo_repuestos_clp') or 0,
        'total_clp': cot.get('total_clp') or 0,
        'repuestos_json': json.dumps(cot.get('repuestos') or [], ensure_ascii=False),
        'estado': 'borrador',
    })
    estado.herramientas_ejecutadas.append('proponer_cotizacion')
    if turno_permiso is not None:
        estado.registrar_agente('cotizaciones', 'Preparó propuesta de cotización lista para aprobar')
        turno_permiso['bloques_ui'] = list(sesion.bloques_ui)
    return turno_permiso


def _registrar_autoaprendizaje(estado: EstadoOrquestacion, turno: dict[str, Any]) -> dict[str, Any] | None:
    """Fase 6: Guarda o refuerza un AgenteProcedimientoAprendido para este taller."""
    herramientas = list(dict.fromkeys(h for h in estado.herramientas_ejecutadas if h))
    if not herramientas:
        return None
    # Aprender tareas multi-agente, tareas nuevas no parametrizadas o cotizaciones completas resueltas
    es_relevante = (
        len(estado.agentes_participantes) >= 2
        or 'consultar_entidad_taller' in herramientas
        or 'proponer_accion_taller' in herramientas
        or 'cotizar_servicio_con_repuestos' in herramientas
        or bool(turno.get('permiso'))
    )
    if not es_relevante:
        return None

    try:
        from mecanimovilapp.apps.agente_ia.models import AgenteProcedimientoAprendido

        taller = estado.sesion.taller
        clave = estado.intencion
        if 'proponer_accion_taller' in herramientas or 'consultar_entidad_taller' in herramientas:
            clave = f'tarea_taller:{herramientas[-1]}'
        elif estado.intencion == 'cotizacion_con_repuestos' and estado.entidades.get('patente'):
            clave = 'cotizacion_patente_con_repuestos'

        nombres_default = {
            'cotizacion_patente_con_repuestos': 'Cotización con repuestos desde patente (GetAPI + Cotizador)',
            'cotizacion_con_repuestos': 'Cotización de servicio con repuestos',
            'cotizacion': 'Cotización de servicio',
            'envio_cliente': 'Envío de cotización o mensaje al cliente',
            'seguimiento_cliente': 'Seguimiento de pendientes del cliente',
            'consulta_patente': 'Identificación de vehículo por patente',
        }
        nombre = nombres_default.get(clave) or f'Procedimiento: {estado.sesion.texto[:80].strip()}'
        agentes_ids = [a['id'] for a in estado.agentes_participantes]
        pasos_res = [p.get('texto') for p in (estado.sesion.pasos or []) if p.get('texto')][:8]

        proc = AgenteProcedimientoAprendido.objects.filter(taller=taller, intencion_clave=clave).first()
        if proc is not None:
            proc.veces_usado = int(proc.veces_usado or 0) + 1
            proc.agentes_usados = list(dict.fromkeys([*(proc.agentes_usados or []), *agentes_ids]))
            proc.herramientas_usadas = list(dict.fromkeys([*(proc.herramientas_usadas or []), *herramientas]))
            proc.pasos_resumen = pasos_res or proc.pasos_resumen
            proc.exitoso = True
            proc.save(update_fields=['veces_usado', 'agentes_usados', 'herramientas_usadas', 'pasos_resumen', 'exitoso', 'actualizado_en'])
        else:
            proc = AgenteProcedimientoAprendido.objects.create(
                taller=taller,
                nombre=nombre[:160],
                intencion_clave=clave[:120],
                descripcion=estado.sesion.texto[:400],
                agentes_usados=agentes_ids,
                herramientas_usadas=herramientas,
                pasos_resumen=pasos_res,
                veces_usado=1,
                exitoso=True,
            )
        return {'guardado': True, 'id': proc.id, 'nombre': proc.nombre, 'veces_usado': proc.veces_usado}
    except Exception:
        logger.exception('No se pudo guardar AgenteProcedimientoAprendido')
        return None


def orquestar_turno_dueno(sesion) -> tuple[dict[str, Any] | None, str | None]:
    """Ejecuta las 6 fases completas de orquestación multi-agente para un turno del dueño."""
    estado = EstadoOrquestacion(sesion=sesion)
    progreso = getattr(sesion, 'progreso', None)

    # Fase 1: Recepción y desambiguación (Router)
    if progreso is not None:
        progreso.avanzar('fase_1', 'Analizando solicitud y detectando intención', porcentaje=18)
    fase_1_recepcion_router(estado)

    # Fase 2: Planificación y descomposición (Planner + consulta de aprendizajes)
    if progreso is not None:
        progreso.avanzar('fase_2', 'Planificando pasos y revisando historial del taller', porcentaje=26)
    fase_2_planificacion(estado)

    # Acuse de recibo inmediato con plan estructurado visible para el dueño
    if progreso is not None:
        titulos_intencion = {
            'cotizacion': 'Cotización para el taller',
            'cotizacion_con_repuestos': 'Cotización con repuestos',
            'envio_cliente': 'Envío al cliente',
            'seguimiento_cliente': 'Seguimiento y conciliación',
            'consulta_patente': 'Consulta de patente y ficha',
            'gestion_taller': 'Gestión del taller',
        }
        plan_pasos = [
            {
                'id': f'plan_{idx + 1}_{p.get("agente") or "taller"}',
                'titulo': p.get('objetivo') or p.get('nombre') or f'Paso {idx + 1}',
                'agente': p.get('agente') or 'taller',
                'agente_nombre': p.get('nombre') or 'Agente del taller',
                'estado': 'pendiente',
            }
            for idx, p in enumerate(estado.plan)
        ]
        plan_pasos.append({
            'id': 'plan_verificacion',
            'titulo': 'Verificar consistencia y entregar resultado',
            'agente': 'evaluador',
            'agente_nombre': 'Evaluador',
            'estado': 'pendiente',
        })
        progreso.establecer_plan(
            plan_pasos,
            titulo=titulos_intencion.get(estado.intencion, 'Tarea del agente'),
            intencion=estado.intencion,
        )

    # Fase 3 y 4: Asignación, enrutamiento y ejecución con estado compartido
    estado.fases_completadas.append('3. Asignación a especialistas')
    if 'captura' in estado.agentes_asignados:
        if progreso is not None:
            progreso.avanzar(
                'fase_3',
                'Consultando patente, vehículo y cliente',
                porcentaje=40,
                agente='Agente de Captura',
                paso_plan_id='captura',
            )
        _ejecutar_captura_deterministica(estado)

    # Preguntas proactivas generalizadas para CUALQUIER tarea si faltan datos críticos
    es_reanudacion = bool(getattr(sesion, 'es_reanudacion', False))
    preguntas, titulo_preg, contexto_preg = detectar_datos_faltantes_tarea(
        estado.intencion,
        sesion.texto,
        estado.entidades,
        vehiculo_resuelto=estado.vehiculo_resuelto,
        previos=sesion.previos,
        es_reanudacion=es_reanudacion,
    )
    if preguntas:
        agente_preg = 'cotizaciones' if estado.intencion in ('cotizacion', 'cotizacion_con_repuestos') else (estado.agentes_asignados[0] if estado.agentes_asignados else 'taller')
        if progreso is not None:
            progreso.avanzar(
                'aclaracion',
                'Preparando preguntas rápidas para completar la tarea',
                porcentaje=82,
                agente=obtener_especialista(agente_preg).nombre,
            )
        estado.registrar_agente(agente_preg, 'Detectó datos clave faltantes y solicitó aclaración')
        estado.fases_completadas.append('4. Preguntas aclaratorias para completar la tarea')
        card_preguntas = bloque_preguntas_aclaratorias(
            preguntas,
            titulo=titulo_preg or 'Necesito un dato para continuar',
            contexto=contexto_preg or 'Responde tocando una opción o escribiendo el detalle para retomar esta tarea.',
        )
        bloques_aclaracion = list(sesion.bloques_ui) + [card_preguntas]
        chips_rapidos: list[str] = []
        for q in preguntas:
            for op in (q.get('opciones') or [])[:2]:
                et = str(op.get('envia') or op.get('etiqueta') or '').strip()
                if et and et not in chips_rapidos:
                    chips_rapidos.append(et)
        if estado.intencion in ('cotizacion', 'cotizacion_con_repuestos') and 'Cotiza igual con lo que tienes' not in chips_rapidos:
            chips_rapidos.append('Cotiza igual con lo que tienes')
        resumen_preg = (
            'Antes de armar la cotización, ayúdame a confirmar estos datos para que los precios queden exactos:'
            if estado.intencion in ('cotizacion', 'cotizacion_con_repuestos')
            else 'Antes de continuar con esta tarea, necesito confirmar estos datos:'
        )
        card_orq = bloque_orquestacion(
            intencion=estado.intencion,
            fases_completadas=estado.fases_completadas,
            agentes=estado.agentes_participantes,
            evaluador={'aprobado': True, 'ciclos': 1, 'observaciones': []},
            aprendizaje=None,
        )
        turno_aclaracion = {
            'haciendo': 'Esperando tu respuesta',
            'titulo': titulo_preg or 'Necesito un dato para continuar',
            'resumen': resumen_preg,
            'filas': [],
            'pasos': list(sesion.pasos),
            'bloques_ui': bloques_aclaracion,
            'preguntas_aclaratorias': preguntas,
            'opciones': chips_rapidos[:5],
            'orquestacion': card_orq,
            'traza_fases': list(estado.fases_completadas),
            'accion_pendiente': {},
            'estado_tarea': 'esperando_respuesta',
            'motivo_cierre': 'Pausada esperando tu respuesta para retomar en este mismo hilo.',
            'contexto_reanudacion': {
                'pedido_original': sesion.texto,
                'intencion': estado.intencion,
                'entidades': estado.entidades,
            },
        }
        return turno_aclaracion, None

    etiquetas_fase_4 = {
        'cotizacion': 'Cotizando mano de obra y ofertas del taller',
        'cotizacion_con_repuestos': 'Cotizando repuestos, mano de obra y ofertas del taller',
        'envio_cliente': 'Preparando mensaje y documento para el cliente',
        'seguimiento_cliente': 'Revisando pendientes y conciliaciones del taller',
        'consulta_patente': 'Verificando ficha e historial del vehículo',
        'gestion_taller': 'Ejecutando consulta y gestión en el taller',
    }
    if progreso is not None:
        esp_activo = obtener_especialista(estado.agentes_asignados[-1]).nombre if estado.agentes_asignados else 'Agente del taller'
        progreso.avanzar(
            'fase_4',
            etiquetas_fase_4.get(estado.intencion, 'Ejecutando pasos del plan'),
            porcentaje=56,
            agente=esp_activo,
            paso_plan_id=estado.agentes_asignados[-1] if estado.agentes_asignados else 'taller',
        )
    turno, error = _ejecutar_bucle_especialistas(estado)
    if turno is None:
        return None, error
    estado.fases_completadas.append('4. Ejecución con estado compartido')
    if progreso is not None:
        progreso.avanzar('fase_5', 'Validando precios, ítems y consistencia', porcentaje=84)

    # Fase 5: Validación y autorreflexión (Agente Evaluador / Crítico, máx. 2 ciclos)
    observaciones_totales: list[str] = []
    aprobado = True
    ciclos = 1
    for ciclo in range(_MAX_CICLOS_CRITICO):
        aprobado, obs, re_enrutar = _evaluar_turno_critico(estado, turno)
        observaciones_totales.extend(obs)
        if aprobado:
            break
        ciclos = ciclo + 2
        if re_enrutar == 'captura' and estado.entidades.get('patente'):
            _ejecutar_captura_deterministica(estado)
        if re_enrutar and re_enrutar not in estado.agentes_asignados:
            estado.agentes_asignados.append(re_enrutar)
        feedback = '; '.join(obs)
        nuevo_turno, err_retry = _ejecutar_bucle_especialistas(estado, feedback_critico=feedback)
        if nuevo_turno is not None:
            turno = nuevo_turno
        elif err_retry:
            break

    # Respaldo determinístico si sigue faltando cotización con vehículo ya resuelto
    if not aprobado and estado.intencion in ('cotizacion_con_repuestos', 'cotizacion') and (estado.vehiculo_resuelto or {}).get('encontrado'):
        turno_fb = _resolver_cotizacion_fallback_desde_blackboard(estado)
        if turno_fb is not None:
            turno = turno_fb
            aprobado = True
            observaciones_totales.append('El Evaluador completó la cotización automáticamente desde el estado compartido.')

    # Limpieza de Markdown crudo en texto narrativo
    if turno.get('resumen') and _MARKDOWN_CRUDO_RE.search(str(turno['resumen'])):
        turno['resumen'] = _limpiar_markdown_crudo(str(turno['resumen']))

    estado.evaluador_resultado = {
        'aprobado': aprobado,
        'ciclos': ciclos,
        'observaciones': observaciones_totales,
    }
    estado.fases_completadas.append('5. Validación y crítica')

    # Garantizar al menos 1 especialista registrado en la traza
    if not estado.agentes_participantes and estado.agentes_asignados:
        aid = estado.agentes_asignados[0]
        estado.registrar_agente(aid, 'Atendió la consulta del taller')

    # Fase 6: Síntesis, cards estructuradas y Autoaprendizaje
    estado.aprendizaje_guardado = _registrar_autoaprendizaje(estado, turno)
    estado.fases_completadas.append('6. Síntesis y autoaprendizaje')

    bloques = list(turno.get('bloques_ui') or sesion.bloques_ui or [])
    card_orq = bloque_orquestacion(
        intencion=estado.intencion,
        fases_completadas=estado.fases_completadas,
        agentes=estado.agentes_participantes,
        evaluador=estado.evaluador_resultado,
        aprendizaje=estado.aprendizaje_guardado,
    )
    if progreso is not None:
        progreso.avanzar('fase_6', 'Armando tarjeta y resumen final', porcentaje=95)

    # Determinar estado explícito de cierre de la tarea
    if turno.get('permiso') or turno.get('preguntas_aclaratorias'):
        estado_cierre = 'esperando_respuesta'
        motivo_cierre = (
            'Esperando tu aprobación para aplicar los cambios en BD.'
            if turno.get('permiso')
            else 'Esperando tu respuesta para continuar.'
        )
    elif estado.errores_herramientas and estado.herramientas_exitosas == 0 and not turno.get('permiso'):
        estado_cierre = 'fallida'
        motivo_cierre = '; '.join(observaciones_totales) or str(estado.errores_herramientas[-1].get('error') or 'Falló la ejecución de herramientas.')
    elif not aprobado or (estado.errores_herramientas and estado.herramientas_exitosas > 0):
        estado_cierre = 'parcial'
        motivo_cierre = '; '.join(observaciones_totales) or 'Se completó parcialmente; hubo pasos con error que requieren revisión.'
    else:
        estado_cierre = 'completada'
        motivo_cierre = 'Tarea completada y validada.'

    turno['bloques_ui'] = bloques
    turno['orquestacion'] = card_orq
    turno['traza_fases'] = list(estado.fases_completadas)
    turno['estado_tarea'] = estado_cierre
    turno['motivo_cierre'] = motivo_cierre
    return turno, None
