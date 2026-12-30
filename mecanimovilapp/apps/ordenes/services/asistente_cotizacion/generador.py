"""Generador de cotización IA vía Gemini."""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import requests
from django.conf import settings

from .contexto import armar_contexto_cotizacion
from .normalizar import normalizar_cotizacion_ia

logger = logging.getLogger(__name__)

_JSON_FENCE = re.compile(r'```(?:json)?\s*([\s\S]*?)\s*```', re.IGNORECASE)

MSG_GEMINI_TIMEOUT = (
    'Gemini tardó demasiado en armar la cotización. Espera unos segundos e intenta de nuevo.'
)
MSG_GEMINI_CONEXION = 'Error de conexión con Gemini. Intenta de nuevo.'
MSG_GEMINI_CUOTA = 'Gemini alcanzó el límite de consultas. Espera unos minutos.'
MSG_GEMINI_SATURADO = 'Gemini está saturado en este momento. Espera unos segundos e intenta de nuevo.'
MSG_GEMINI_FORMATO = 'Gemini respondió en un formato inesperado.'
MSG_GEMINI_GENERICO = 'No se pudo generar la cotización en este momento.'
MSG_GEMINI_TOKENS = (
    'Gemini cortó la respuesta por límite de salida. Intenta con un servicio más específico.'
)


def asistente_cotizacion_habilitado() -> bool:
    return bool(getattr(settings, 'ASISTENTE_COTIZACION_IA_ENABLED', False)) or bool(
        getattr(settings, 'AGENTE_IA_CHAT_ENABLED', False)
    )


def _parse_json(text: str) -> dict[str, Any] | None:
    if not text or not str(text).strip():
        return None
    raw = str(text).strip()
    fence = _JSON_FENCE.search(raw)
    if fence:
        raw = fence.group(1).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find('{')
        end = raw.rfind('}')
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def timeout_http_gemini(read_s: int) -> tuple[int, int]:
    """Connect corto, read largo: la generación JSON no es un hang de red."""
    return (8, max(10, int(read_s or 10)))


def generation_config_gemini(
    *,
    temperature: float,
    max_output: int,
    response_json: bool = False,
    thinking: bool = True,
) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        'temperature': temperature,
        'maxOutputTokens': max_output,
    }
    if response_json:
        cfg['responseMimeType'] = 'application/json'
    # Gemini 3.x piensa por defecto; sin "minimal" una cotización JSON
    # supera el timeout de 15s y el cliente ve "Error de conexión".
    if thinking:
        cfg['thinkingConfig'] = {'thinkingLevel': 'minimal'}
    return cfg


def texto_candidato_gemini(body: dict[str, Any] | None) -> str | None:
    """Junta el texto útil y omite partes `thought` (Gemini 3)."""
    if not isinstance(body, dict):
        return None
    cands = body.get('candidates') or []
    if not cands or not isinstance(cands[0], dict):
        return None
    parts = (cands[0].get('content') or {}).get('parts') or []
    textos: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get('thought') is True:
            continue
        text = part.get('text')
        if isinstance(text, str) and text.strip():
            textos.append(text)
    if textos:
        return ''.join(textos)
    return None


def finish_reason_gemini(body: dict[str, Any] | None) -> str:
    if not isinstance(body, dict):
        return ''
    cands = body.get('candidates') or []
    if not cands or not isinstance(cands[0], dict):
        return ''
    return str(cands[0].get('finishReason') or cands[0].get('finish_reason') or '')


def _modelo_gemini_primario() -> str:
    return (
        getattr(settings, 'ASISTENTE_COTIZACION_GEMINI_MODEL', '')
        or getattr(settings, 'ASISTENTE_DIAGNOSTICO_GEMINI_MODEL', '')
        or getattr(settings, 'GEMINI_MODEL', 'gemini-3.1-flash-lite')
        or 'gemini-3.1-flash-lite'
    ).strip()


def modelos_gemini_cotizacion(primario: str | None = None) -> list[str]:
    """Modelo principal + respaldos si Google responde 503 high demand."""
    primario = (primario or _modelo_gemini_primario()).strip()
    raw = getattr(settings, 'ASISTENTE_COTIZACION_GEMINI_FALLBACKS', None)
    if raw is None:
        extra = (
            getattr(settings, 'AGENTE_IA_MULTIMODAL_MODEL', '') or 'gemini-2.5-flash'
        ).strip()
        extras = [p for p in (extra, 'gemini-2.5-flash-lite') if p]
    elif isinstance(raw, (list, tuple)):
        extras = [str(x).strip() for x in raw if str(x).strip()]
    else:
        extras = [p.strip() for p in str(raw).replace(';', ',').split(',') if p.strip()]
    seen: set[str] = set()
    out: list[str] = []
    for nombre in [primario, *extras]:
        if nombre and nombre not in seen:
            seen.add(nombre)
            out.append(nombre)
    return out or [primario or 'gemini-3.1-flash-lite']


def _modelo_admite_thinking_level(model: str) -> bool:
    return 'gemini-3' in (model or '').lower()


def _url_generate_content(model: str, api_key: str) -> str:
    return (
        f'https://generativelanguage.googleapis.com/v1beta/models/{model}:'
        f'generateContent?key={api_key}'
    )


def _backoff_503_s(intento: int) -> float:
    """Picos 503 de Google duran más que 2s; el cliente de cotización espera 90s."""
    return min(12.0, max(3.0, 3.0 * (2 ** intento)))


def _llamar_gemini(prompt: str) -> tuple[dict[str, Any] | None, dict[str, int | str], str | None]:
    api_key = (getattr(settings, 'GEMINI_API_KEY', '') or '').strip()
    modelos = modelos_gemini_cotizacion()
    model = modelos[0]
    uso_vacio: dict[str, int | str] = {
        'tokens_entrada': 0,
        'tokens_salida': 0,
        'tokens_total': 0,
        'modelo': model,
    }
    if not api_key:
        return None, uso_vacio, 'El asistente IA no está configurado en el servidor (falta GEMINI_API_KEY).'

    timeout = int(getattr(settings, 'ASISTENTE_COTIZACION_IA_TIMEOUT', 45) or 45)
    max_retries = max(0, min(int(getattr(settings, 'GEMINI_RETRY_MAX', 2) or 2), 4))
    try:
        retries_503 = int(getattr(settings, 'GEMINI_503_RETRY_MAX', 0))
    except (TypeError, ValueError):
        retries_503 = 0
    retries_503 = max(0, min(retries_503, 6))
    ultimo_error = MSG_GEMINI_GENERICO

    for mi, modelo_actual in enumerate(modelos):
        uso_vacio['modelo'] = modelo_actual
        url = _url_generate_content(modelo_actual, api_key)
        usar_thinking = _modelo_admite_thinking_level(modelo_actual)
        intentos_modelo = retries_503 if mi == 0 else max(0, min(max_retries, 2))
        timeout_modelo = timeout if mi == 0 else min(22, timeout)
        logger.info(
            'Gemini cotización POST model=%s prompt_chars=%s timeout_read=%ss intento_modelo=%s/%s',
            modelo_actual,
            len(prompt or ''),
            timeout_modelo,
            mi + 1,
            len(modelos),
        )
        for intento in range(intentos_modelo + 1):
            payload = {
                'contents': [{'parts': [{'text': prompt}]}],
                'generationConfig': generation_config_gemini(
                    temperature=0.3,
                    max_output=4096,
                    response_json=True,
                    thinking=usar_thinking,
                ),
            }
            try:
                resp = requests.post(url, json=payload, timeout=timeout_http_gemini(timeout_modelo))
            except requests.ConnectTimeout as exc:
                if intento < intentos_modelo:
                    logger.warning(
                        'Gemini cotización connect timeout model=%s intento %s/%s (%s); reintenta',
                        modelo_actual,
                        intento + 1,
                        intentos_modelo + 1,
                        exc,
                    )
                    time.sleep(min(4, max(1, 2 ** intento)))
                    continue
                ultimo_error = MSG_GEMINI_CONEXION
                break
            except (requests.ReadTimeout, requests.Timeout) as exc:
                logger.warning(
                    'Gemini cotización read timeout (%ss) model=%s intento %s/%s: %s',
                    timeout_modelo,
                    modelo_actual,
                    intento + 1,
                    intentos_modelo + 1,
                    exc,
                )
                ultimo_error = MSG_GEMINI_TIMEOUT
                break
            except requests.RequestException as exc:
                if intento < intentos_modelo:
                    logger.warning(
                        'Gemini cotización red model=%s intento %s/%s falló (%s); reintenta',
                        modelo_actual,
                        intento + 1,
                        intentos_modelo + 1,
                        exc,
                    )
                    time.sleep(min(4, max(1, 2 ** intento)))
                    continue
                ultimo_error = MSG_GEMINI_CONEXION
                break

            if resp.status_code == 200:
                try:
                    body = resp.json()
                except ValueError:
                    return None, uso_vacio, MSG_GEMINI_FORMATO
                text = texto_candidato_gemini(body)
                if not text:
                    reason = finish_reason_gemini(body)
                    logger.warning(
                        'Gemini cotización sin texto model=%s finish=%s body=%s',
                        modelo_actual,
                        reason,
                        str(body)[:400],
                    )
                    if 'MAX_TOKEN' in reason.upper():
                        return None, uso_vacio, MSG_GEMINI_TOKENS
                    return None, uso_vacio, MSG_GEMINI_FORMATO

                meta = body.get('usageMetadata') or {}
                uso = {
                    'tokens_entrada': int(meta.get('promptTokenCount') or 0),
                    'tokens_salida': int(meta.get('candidatesTokenCount') or 0),
                    'tokens_total': int(meta.get('totalTokenCount') or 0),
                    'modelo': modelo_actual,
                }
                parsed = _parse_json(text)
                if parsed is None:
                    logger.warning('Gemini cotización JSON inválido chars=%s', len(text))
                    return None, uso, MSG_GEMINI_FORMATO
                logger.info(
                    'Gemini cotización ok model=%s tokens_in=%s tokens_out=%s',
                    modelo_actual,
                    uso['tokens_entrada'],
                    uso['tokens_salida'],
                )
                return parsed, uso, None

            logger.warning(
                'Gemini cotización HTTP %s model=%s body=%s',
                resp.status_code,
                modelo_actual,
                (resp.text or '')[:400],
            )
            if resp.status_code == 400 and usar_thinking:
                usar_thinking = False
                continue
            if resp.status_code == 429 and intento < intentos_modelo:
                espera = min(10, max(2, 2 ** intento))
                logger.warning(
                    'Gemini cotización HTTP 429 model=%s; espera %.0fs y reintenta',
                    modelo_actual,
                    espera,
                )
                time.sleep(espera)
                continue
            if resp.status_code == 429:
                ultimo_error = MSG_GEMINI_CUOTA
                break
            if resp.status_code == 503:
                ultimo_error = MSG_GEMINI_SATURADO
                # High demand de Google (UNAVAILABLE), no es la cuota de la API key.
                # Reintentar flash-lite 3–12s deja la búsqueda de repuestos pegada;
                # 2.5-flash está en otro pool y responde ya.
                if mi < len(modelos) - 1:
                    logger.warning(
                        'Gemini cotización HTTP 503 model=%s (Google saturado, no es la cuota); '
                        'pasa a %s sin esperar',
                        modelo_actual,
                        modelos[mi + 1],
                    )
                    break
                if intento < intentos_modelo:
                    espera = _backoff_503_s(intento)
                    logger.warning(
                        'Gemini cotización HTTP 503 model=%s; espera %.0fs y reintenta',
                        modelo_actual,
                        espera,
                    )
                    time.sleep(espera)
                    continue
                break
            return None, uso_vacio, MSG_GEMINI_GENERICO
        if ultimo_error in (
            MSG_GEMINI_SATURADO,
            MSG_GEMINI_CUOTA,
            MSG_GEMINI_CONEXION,
            MSG_GEMINI_TIMEOUT,
        ) and mi < len(modelos) - 1:
            logger.warning(
                'Gemini cotización %s en %s; prueba respaldo %s',
                ultimo_error,
                modelo_actual,
                modelos[mi + 1],
            )
            continue
        return None, uso_vacio, ultimo_error

    return None, uso_vacio, ultimo_error


def _construir_prompt(ctx: dict[str, Any], pedido_extraido=None) -> str:
    efectivo = ctx.get('tipo_motor_efectivo_label') or 'No especificado'
    motor_bloque = (
        f"- Motor del vehículo (patente/modelo): {efectivo}\n"
        f"- Aviso motor: {ctx.get('aviso_motor') or ctx.get('tipo_motor_conflicto_detalle') or 'Ninguno'}"
    )
    chat = ctx.get('chat_reciente') or 'Sin mensajes previos.'
    rag = (ctx.get('contexto_rag') or '').strip()
    rag_bloque = (
        '\nConocimiento del taller (SOLO para precios/piezas del SERVICIO SOLICITADO '
        'y ESTE vehículo; no agregues otros servicios ni copies precios de otro marca/modelo):\n'
        f'{rag}\n'
        if rag
        else ''
    )
    pedido = (ctx.get('servicio_nombre') or '').strip() or 'Servicio mecánico'
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.separar_pedido_taller import (
        bloque_para_prompt,
    )

    bloque_lectura = bloque_para_prompt(
        pedido,
        str(ctx.get('descripcion_problema') or ''),
    )
    
    # Enriquecer con extracción estructurada si está disponible
    bloque_partes_requeridas = ""
    if pedido_extraido and pedido_extraido.servicios:
        partes_explicitas = []
        for servicio in pedido_extraido.servicios:
            partes_explicitas.append(f"- Servicio: {servicio.nombre}")
        for repuesto in pedido_extraido.repuestos_mencionados:
            partes_explicitas.append(f"- Repuesto mencionado: {repuesto.nombre}" + 
                                   (f" ({repuesto.especificacion})" if repuesto.especificacion else ""))
        if partes_explicitas:
            bloque_partes_requeridas = (
                "\nPARTES REQUERIDAS EXTRAÍDAS (DEBES incluir TODAS estas en tu respuesta):\n" +
                "\n".join(partes_explicitas) +
                "\n"
            )
    
    return f"""Eres un asesor de taller mecánico en Chile. Genera una cotización referencial en pesos chilenos (CLP enteros, sin decimales).

Vehículo:
- Marca: {ctx.get('marca', '')}
- Modelo: {ctx.get('modelo', '')}
- Año: {ctx.get('anio', '')}
- Patente: {ctx.get('patente', '')}
- Cilindraje: {ctx.get('cilindraje', '')}
{motor_bloque}

Servicio solicitado (ÚNICA fuente de líneas a cotizar): {pedido}
Descripción del problema: {ctx.get('descripcion_problema', '')}

{bloque_lectura}
{bloque_partes_requeridas}
Contexto del chat reciente (NO son líneas de cotización; ignora servicios de otro auto o solo mencionados):
{chat}
{rag_bloque}
REGLAS:
0. ALCANCE (CRÍTICO): cotiza SOLO el servicio pedido para ESTE vehículo ({ctx.get('marca', '')} {ctx.get('modelo', '')}). PROHIBIDO agregar servicios no solicitados (frenos si solo pidió aceite, distribución si solo pidió embrague, diagnóstico no pedido, otro auto). El campo servicio_nombre de salida DEBE ser exactamente "{pedido}".
0b. LEE EL PEDIDO: cotiza cada ítem que pidieron, con su repuesto y su faena. Si piden kit de embrague, bomba de embrague y líquido de frenos, van los tres. No los reemplaces por una lista fija (rodamiento, retén, aceite de caja). Un complementario que el taller no pidió va en repuestos con "origen":"sugerencia", "estado_sugerencia":"pendiente" y "motivo_sugerencia" en una frase. No lo presentes como pedido. Si no sabes compatibilidad o qué incluye el kit, dilo en advertencias y deja el precio en 0. NUNCA agregues volante bimasa salvo que lo pidan. La piola solo si la nombran.
0c. PRECIOS POR VEHÍCULO (CRÍTICO): NUNCA copies mano de obra ni precios de piezas de otro marca/modelo (Toyota ≠ BAIC; Yaris ≠ Yaris Cross) aunque el servicio se llame igual. Si el bloque de historial no es de este marca+modelo exacto, ignóralo.
1. Analiza el SERVICIO pedido + el VEHÍCULO concreto ({ctx.get('marca', '')} {ctx.get('modelo', '')} {ctx.get('anio', '')}, motor {efectivo}). Cada marca/modelo/año tiene piezas y cantidades distintas: no copies listas genéricas de otro auto.
2. Precios en CLP enteros: son ESTIMADOS de mercado Chile (taller) para que el proveedor los revise. NO digas que vienen de un catálogo o tienda.
3. CRÍTICO — IVA INCLUIDO: mano_obra_clp es precio FINAL al cliente con IVA 19% ya incluido. NO cotices neto ni agregues línea de IVA.
4. El motor efectivo es {efectivo}. No mezcles repuestos diésel/bencina/híbrido.
5. Separa faena y pieza. El taller escribe "cambio de bujías" para la mano de obra; el repuesto se llama "Bujías", nunca "cambio de bujías". Revisión, diagnóstico, inspección, scanner, alineación y limpieza son solo mano de obra: no crees un repuesto con ese nombre ni con el objeto de esa faena (limpiar el cuerpo de aceleración no agrega la pieza "cuerpo de aceleración").
5b. servicios_lineas.nombre es la faena tal como la pidió el taller. repuestos.nombre es la pieza.
5c. MANO DE OBRA POR SERVICIO (OBLIGATORIO): entrega UNA línea en servicios_lineas por CADA servicio pedido, SIEMPRE con monto_clp > 0 (IVA 19% incluido), horas_estimadas (>0), tarifa_hora_clp (>0), origen_tarifa ("tarifa_taller" si el contexto trae tarifa del taller o "estimacion_mercado") y explicacion_mano_obra breve. Si dos servicios comparten desmontaje (solape), descuenta el tiempo repetido y marca solape_aplicado: true en el servicio con descuento. NUNCA dejes un servicio pedido en monto_clp: 0.
5d. ADICIONALES INTELIGENTES (sugerencias): evalúa la envergadura real del trabajo para ESTE vehículo. Si el trabajo es simple/rutinario (p. ej. solo pastillas, solo aceite, solo plumillas), devuelve "sugerencias": [] sin inflar la cotización. Si el trabajo es de alta envergadura o desmontaje mayor (p. ej. bajar caja, embrague, distribución, culata, suspensión mayor), sugiere en "sugerencias" los componentes adicionales técnicamente pertinentes para ESTE auto con motivo_sugerencia, precio_unitario_clp (o 0 si requiere búsqueda) y mano_obra_sugerida_clp (0 si se cambia aprovechando el mismo desmontaje). Cada sugerencia queda pendiente fuera del total hasta que el taller la acepte.
5c. TRABAJOS QUE VAN JUNTOS: "cambio de A y B" (bujías y bobinas, pastillas y discos) es UNA línea de mano de obra y UN monto, porque se hacen en el mismo trabajo. Las piezas sí van separadas en repuestos. "y también", "también" y "además" abren otro servicio, que es mano de obra: no lo conviertas en repuesto. El detalle del problema puede sumar otro servicio; un síntoma ("hace ruido") no es una línea.
5d. PARTES IMPLÍCITAS (CRÍTICO): Si el servicio menciona EXPLÍCITAMENTE que incluye una parte, DEBES incluirla como repuesto separado:
   - "cambio de aceite CON FILTRO" → repuestos: "Aceite de motor" + "Filtro de aceite"
   - "pastillas Y discos" → repuestos: "Pastillas de freno" + "Discos de freno"
   - "cambio de correa de distribución con bomba de agua" → repuestos: "Correa de distribución" + "Bomba de agua"
   Las palabras "con", "incluye", "y", "más" indican parte adicional que DEBE estar en repuestos[] como línea separada.
5e. CANTIDADES REALISTAS POR CAPACIDAD:
   - Aceite de motor: cantidad en LITROS de la capacidad de ESTE motor con filtro. Fiat Bravo 1.4 T-Jet: 4 litros (el cárter lleva unos 3,5 L; se cotizan 4 para no quedar corto). Un bidón de 4 L o de 1 L NO fija la cantidad. Si no conoces la capacidad, estima por el motor y deja el envase fuera.
   - Líquido refrigerante: ~5-7 litros típico (depende del vehículo)
   - Aceite de caja: cantidad según capacidad de transmisión (ej. 2-3 litros manual, 4-6 litros automática)
6. REPUESTOS POR VEHÍCULO (CRÍTICO): SOLO piezas compatibles con marca/modelo/año/cilindrada/motor. Nombra la pieza con precisión (posición: delantero/trasero, lado).
6c. TRABAJO DE EMBRAGUE: cada faena pedida es su propia línea de mano de obra (cambio de kit, cambio de bomba, cambio de líquido). El kit es disco + prensa + rodamiento de empuje en un solo precio; disco, prensa o collarín sueltos no se suman aparte. El piloto, el aceite de caja y el retén de cigüeñal solo van si los pidieron o como sugerencia pendiente con motivo. No copies el precio del kit a otra pieza.
6b. ESPECIFICACIÓN ANTES DE PRECIO (CRÍTICO): si la pieza tiene variantes que cambian el precio (bujía cobre/platino/iridio; pastilla orgánica/semi-metálica/cerámica; aceite mineral/sintético + viscosidad; batería convencional/EFB/AGM; amortiguador hidráulico/gas), declara "especificacion" con UNA sola variante para ESTE vehículo (ej. "Iridio", "Cerámica", "5W30 sintético"). PROHIBIDO ofrecer dos ("cerámica o semi-metálica"), separar con "/" o describir medidas en vez de la variante. Si no puedes determinarla con certeza, deja especificacion="" y precio_unitario_clp=0. PROHIBIDO inventar un monto para una variante que no sabes.
7. Volante bimasa: inclúyelo SOLO si el SERVICIO SOLICITADO es de embrague/clutch (no porque el chat mencionó vibración u otro auto).
8. marca_repuesto, fuente_marketplace y tienda_ml: SIEMPRE "". NUNCA inventes marca (ni "GENÉRICO", ni Bosch/Mann "por costumbre"), ni tienda, ni "catálogo". El backend solo completa marca/proveedor si hay match real del taller o listing verificable.
9. PRECIO DE REPUESTO: NO inventes un precio puntual. Pon precio_unitario_clp=0 (el backend elige el techo o deja la línea sin precio). SIEMPRE entrega precio_min_clp y precio_max_clp mayores a cero: es el rango en que esa pieza se mueve en Chile y es lo único que orienta al taller si no hay referencia web.
10. En advertencias incluye siempre que los precios de repuesto son estimados y deben confirmarse en taller antes de enviar al cliente.
11. duracion_minutos_estimada razonable para el servicio en este vehículo.

Responde SOLO JSON válido en español:
{{
  "servicio_nombre": "...",
  "descripcion_resumen": "...",
  "tipo_motor_efectivo": "GASOLINA|DIESEL|ELECTRICO|HIBRIDO",
  "tipo_motor_label": "...",
  "duracion_minutos_estimada": 90,
  "mano_obra_clp": 45000,
  "servicios_lineas": [
    {{
      "nombre": "Cambio de bujías",
      "monto_clp": 25000,
      "horas_estimadas": 0.8,
      "tarifa_hora_clp": 31250,
      "origen_tarifa": "estimacion_mercado",
      "explicacion_mano_obra": "0.8 h × $31.250/h según acceso del motor",
      "solape_aplicado": false
    }}
  ],
  "sugerencias": [
    {{
      "nombre": "Componente adicional solo si la envergadura del trabajo y el vehículo lo justifican",
      "cantidad": 1,
      "precio_unitario_clp": 0,
      "mano_obra_sugerida_clp": 0,
      "motivo_sugerencia": "Motivo técnico concreto para este vehículo y desmontaje",
      "origen": "sugerencia",
      "estado_sugerencia": "pendiente"
    }}
  ],
  "repuestos": [
    {{
      "nombre": "...",
      "cantidad": 1,
      "precio_unitario_clp": 0,
      "precio_min_clp": 40000,
      "precio_max_clp": 75000,
      "especificacion": "",
      "marca_repuesto": "",
      "fuente_marketplace": "",
      "tienda_ml": "",
      "comentario": "..."
    }}
  ],
  "advertencias": ["Precios referenciales con IVA incluido, sujetos a confirmación en taller"]
}}"""


def _ajustar_rangos_consistentes(repuestos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Asegura que precio_min_clp y precio_max_clp contengan el precio_unitario_clp.
    
    Regla: Si precio_unitario_clp está fuera del rango [min, max], ajustar el rango
    para que lo contenga, manteniendo cierta amplitud.
    
    Esto previene inconsistencias UI donde se muestra "$8K–$15K" pero precio línea es $31K.
    """
    for rep in repuestos:
        precio_unit = rep.get('precio_unitario_clp', 0)
        precio_min = rep.get('precio_min_clp', 0)
        precio_max = rep.get('precio_max_clp', 0)
        cantidad = rep.get('cantidad', 1)
        
        # Si no hay precio unitario, mantener el rango de Gemini
        if precio_unit <= 0:
            continue

        # La banda es de la IA o de la config. Un hit de tienda no la reescribe:
        # $11.920 pasaba a $9.536–$14.304 (±20% del precio elegido).
        # precio_referencia_mercado también lo pone un unitario de la IA sin ficha;
        # ese rango sí se abre para cubrir cantidad × unitario.
        fuente = str(rep.get('fuente_marketplace') or '').strip().lower()
        if fuente in ('web', 'ml', 'mercadolibre'):
            continue
        
        # Precio total de la línea
        precio_total = precio_unit * cantidad
        
        # Si el rango no contiene el precio, ajustarlo
        if precio_total < precio_min or precio_total > precio_max:
            # Ajustar con margen ±20% del precio real
            margen = int(precio_total * 0.2)
            nuevo_min = max(1000, precio_total - margen)  # Mínimo $1.000
            nuevo_max = precio_total + margen
            
            rep['precio_min_clp'] = nuevo_min
            rep['precio_max_clp'] = nuevo_max
            
            logger.info(
                'generador[rango_ajustado] rep=%s precio_line=%d rango_orig=[%d,%d] rango_nuevo=[%d,%d]',
                rep.get('nombre', '')[:30],
                precio_total,
                precio_min,
                precio_max,
                nuevo_min,
                nuevo_max,
            )
        # Si el precio está dentro del rango pero muy cerca de los extremos, verificar amplitud
        elif precio_min > 0 and precio_max > 0:
            amplitud = precio_max - precio_min
            # Si el rango es muy estrecho (< 10% del precio), ampliarlo
            if amplitud < precio_total * 0.1:
                margen = int(precio_total * 0.15)
                rep['precio_min_clp'] = max(1000, precio_total - margen)
                rep['precio_max_clp'] = precio_total + margen
    
    return repuestos


def _aplicar_config_taller_por_modelo(
    contenido: dict[str, Any],
    *,
    taller,
    servicio_nombre: str,
    marca: str,
    modelo: str,
    tipo_motor: str = '',
) -> dict[str, Any]:
    """
    Aplica configuración de servicio del taller específica por modelo/motor cuando existe.
    
    Si existe OfertaServicio para marca/modelo/motor:
    - Usa precio mano de obra de la oferta
    - Usa precios de repuestos de la oferta
    - Actualiza motivo_seleccion para indicar "Precio del taller para este vehículo"
    
    Fallback: mantiene valores de Gemini/catálogo general.
    """
    if not servicio_nombre:
        return contenido
    
    try:
        from mecanimovilapp.apps.ordenes.services.catalogo_pricing import (
            buscar_oferta_exacta,
            precio_publico_oferta,
        )
        
        oferta = buscar_oferta_exacta(
            taller=taller,
            servicio_nombre=servicio_nombre,
            marca=marca,
            modelo=modelo,
            tipo_motor=tipo_motor,
        )
        
        if not oferta:
            return contenido
        
        # Aplicar precio de mano de obra (sin repuestos = solo mano de obra)
        precio_mo, _ = precio_publico_oferta(oferta, con_repuestos=False)
        # Si precio_sin_repuestos está vacío pero hay costo_mano_de_obra_sin_iva
        if precio_mo <= 0 and int(oferta.costo_mano_de_obra_sin_iva or 0) > 0:
            precio_mo = int(round(int(oferta.costo_mano_de_obra_sin_iva) * 1.19))
        
        if precio_mo > 0:
            contenido['mano_obra_clp'] = precio_mo
            contenido['precio_desde_catalogo'] = True
            logger.info(
                'generar_cotizacion_ia: config_taller_aplicada marca=%s modelo=%s motor=%s mano_obra=%d',
                marca, modelo, tipo_motor, precio_mo
            )
        
        # Aplicar precios de repuestos del catálogo
        repuestos_oferta = oferta.repuestos_seleccionados or []
        if repuestos_oferta and contenido.get('repuestos'):
            repuestos_nuevos = []
            for rep in contenido['repuestos']:
                # Buscar match en repuestos de la oferta
                nombre_rep = (rep.get('nombre') or '').lower()
                match_oferta = None
                for rep_oferta in repuestos_oferta:
                    if not isinstance(rep_oferta, dict):
                        continue
                    nombre_oferta = (rep_oferta.get('nombre') or rep_oferta.get('repuesto') or '').lower()
                    if nombre_oferta and nombre_oferta in nombre_rep or nombre_rep in nombre_oferta:
                        match_oferta = rep_oferta
                        break
                
                if match_oferta:
                    # Aplicar precio del catálogo
                    precio_cat = match_oferta.get('precio_unitario_clp') or match_oferta.get('precio')
                    if precio_cat and precio_cat > 0:
                        rep['precio_unitario_clp'] = int(precio_cat)
                        rep['precio_desde_catalogo'] = True
                        rep['fuente_marketplace'] = 'catalogo'
                        rep['proveedor_nombre'] = 'Catálogo del taller'
                        # Marcar que viene de config específica
                        rep['_config_modelo'] = True
                
                repuestos_nuevos.append(rep)
            
            contenido['repuestos'] = repuestos_nuevos
        
        return contenido
        
    except Exception as exc:
        logger.warning('_aplicar_config_taller_por_modelo falló: %s', exc, exc_info=True)
        return contenido


def _nota_de_linea_con_tienda(
    rep: dict[str, Any],
    motivo_interno: str,
    *,
    marca_vehiculo: str,
    modelo_vehiculo: str,
    anio_vehiculo: Any,
    tipo_motor: str,
    cilindraje: Any,
) -> str:
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        nota_de_busqueda,
        nota_visible_con_tienda,
    )

    nota = nota_visible_con_tienda(
        rep,
        motivo_interno,
        marca=marca_vehiculo,
        modelo=modelo_vehiculo,
        anio=anio_vehiculo,
        tipo_motor=tipo_motor,
        cilindraje=cilindraje,
    )
    if not str(rep.get('comentario') or '').strip() or nota_de_busqueda(rep.get('comentario')):
        rep['comentario'] = nota
    return nota


def _notar_linea_sin_tienda(
    rep: dict[str, Any],
    *,
    marca_vehiculo: str,
    modelo_vehiculo: str,
    anio_vehiculo: Any,
    tipo_motor: str,
    cilindraje: Any,
) -> None:
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        nota_de_busqueda,
        nota_visible_sin_tienda,
    )

    rep['casa_repuesto_nombre'] = ''
    if str(rep.get('proveedor_nombre') or '').strip().lower() == 'estimado':
        rep['proveedor_nombre'] = ''
    rep['motivo_seleccion'] = nota_visible_sin_tienda(
        rep,
        marca=marca_vehiculo,
        modelo=modelo_vehiculo,
        anio=anio_vehiculo,
        tipo_motor=tipo_motor,
        cilindraje=cilindraje,
    )
    if (
        not str(rep.get('comentario') or '').strip()
        or nota_de_busqueda(rep.get('comentario'))
    ):
        rep['comentario'] = rep['motivo_seleccion']


def _casa_es_tienda(rep: dict[str, Any], casa: str) -> bool:
    """Una fuente 'estimado' no es una casa. No se le inventa el nombre Estimado."""
    from mecanimovilapp.apps.ordenes.casas_especialistas import es_etiqueta_historial

    nombre = str(casa or '').strip()
    if not nombre or nombre.lower() == 'estimado' or es_etiqueta_historial(nombre):
        return False
    fuente = str(
        rep.get('fuente_marketplace') or rep.get('fuente_repuesto') or ''
    ).strip().lower()
    if fuente == 'estimado' and not str(rep.get('url_producto') or '').strip():
        return False
    return True


def _aplicar_seleccion_casa_repuestos(
    repuestos: list[dict[str, Any]],
    *,
    taller=None,
    marca_vehiculo: str = '',
    modelo_vehiculo: str = '',
    anio_vehiculo: Any = None,
    tipo_motor: str = '',
    cilindraje: Any = None,
) -> list[dict[str, Any]]:
    """
    Aplica selección inteligente de casa para cada repuesto.
    
    Para cada repuesto:
    1. Recolecta opciones de casas disponibles (del enriquecimiento previo)
    2. Aplica seleccion_casa_repuestos para elegir la mejor
    3. Evalúa consolidación (una casa con todos los repuestos dentro del 110%)
    4. Agrega: casa_repuesto_nombre, motivo_seleccion, alternativas_descartadas, consolidacion_aplicada
    """
    if not repuestos:
        return []
    
    try:
        from mecanimovilapp.apps.ordenes.services.seleccion_casa_repuestos import (
            OpcionCasa,
            ResultadoSeleccion,
            consolidar_si_posible,
            seleccionar_casa_optima,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
            nombre_tienda_visible,
        )
    except ImportError as exc:
        logger.warning('No se pudo importar seleccion_casa_repuestos: %s, omitiendo selección', exc)
        return repuestos
    
    # PASO 1: Para cada repuesto, recolectar opciones de casas disponibles
    todas_las_opciones = {}  # {repuesto_id: [OpcionCasa, ...]}
    
    for idx, rep in enumerate(repuestos):
        rep_id = rep.get('id') or f'rep-{idx}'
        opciones_casa = []
        
        fuente = rep.get('fuente_marketplace', '') or rep.get('fuente_repuesto', '')
        proveedor_nombre = rep.get('proveedor_nombre', '')
        
        # Opción 1: Catálogo/historial del taller (proveedor_nombre + fuente catalogo/historial)
        if proveedor_nombre and fuente in ('catalogo', 'historial'):
            opciones_casa.append(OpcionCasa(
                casa=proveedor_nombre,
                proveedor_id=rep.get('proveedor_id', 0),
                precio_clp=rep.get('precio_unitario_clp', 0) * rep.get('cantidad', 1),
                stock_disponible=True,
                compatibilidad_score=1.0,
            ))
        # Opción 2: Búsqueda web (proveedor_nombre + fuente web)
        elif proveedor_nombre and fuente == 'web':
            opciones_casa.append(OpcionCasa(
                casa=proveedor_nombre,
                proveedor_id=0,
                precio_clp=rep.get('precio_unitario_clp', 0) * rep.get('cantidad', 1),
                stock_disponible=rep.get('url_producto', '') != '',  # Tiene URL = verificado
                compatibilidad_score=0.8,
            ))
        # Opción 3: MercadoLibre u otras fuentes
        elif fuente and fuente not in ('catalogo', 'historial', 'web'):
            opciones_casa.append(OpcionCasa(
                casa=rep.get('tienda_ml', '') or proveedor_nombre or fuente.title(),
                proveedor_id=0,
                precio_clp=rep.get('precio_unitario_clp', 0) * rep.get('cantidad', 1),
                stock_disponible=not rep.get('precio_estimado', True),
                compatibilidad_score=0.7,
            ))
        # Fallback: Si tiene proveedor_nombre sin fuente clara, asumirlo como web/alternativo
        elif proveedor_nombre:
            opciones_casa.append(OpcionCasa(
                casa=proveedor_nombre,
                proveedor_id=0,
                precio_clp=rep.get('precio_unitario_clp', 0) * rep.get('cantidad', 1),
                stock_disponible=rep.get('url_producto', '') != '',
                compatibilidad_score=0.6,
            ))
        
        if opciones_casa:
            todas_las_opciones[rep_id] = opciones_casa
    
    # PASO 2: Intentar consolidación global (una casa con todos los repuestos dentro del 110%)
    # CRÍTICO: Solo consolidar si TODOS los repuestos tienen opciones disponibles
    resultados_consolidados = None
    if len(todas_las_opciones) >= 2 and len(todas_las_opciones) == len(repuestos):
        try:
            resultados_consolidados = consolidar_si_posible(repuestos, todas_las_opciones)
            if resultados_consolidados:
                casas = {
                    (r.casa_elegida or '').strip().lower()
                    for r in resultados_consolidados.values()
                }
                cubre_todos = (
                    len(resultados_consolidados) == len(repuestos)
                    and len(casas) == 1
                    and '' not in casas
                )
                if not cubre_todos:
                    logger.info(
                        'ordenes[seleccion_casa] consolidacion_descartada casas=%s cubiertos=%d total=%d',
                        sorted(casas),
                        len(resultados_consolidados),
                        len(repuestos),
                    )
                    resultados_consolidados = None
                else:
                    logger.info(
                        'ordenes[seleccion_casa] consolidacion_valida casa=%s repuestos=%d',
                        next(iter(resultados_consolidados.values())).casa_elegida,
                        len(resultados_consolidados),
                    )
        except Exception as exc:
            logger.warning('consolidar_si_posible falló: %s', exc, exc_info=True)
    elif len(todas_las_opciones) < len(repuestos):
        logger.info(
            'ordenes[seleccion_casa] consolidacion_omitida repuestos=%d con_opciones=%d',
            len(repuestos), len(todas_las_opciones)
        )
    
    # PASO 3: Aplicar selección a cada repuesto
    repuestos_finales = []
    for idx, rep in enumerate(repuestos):
        rep_id = rep.get('id') or f'rep-{idx}'
        
        # Si viene de config del taller por modelo, priorizar ese origen
        if rep.get('_config_modelo'):
            rep['casa_repuesto_nombre'] = 'Catálogo del taller'
            rep['motivo_seleccion'] = f'Precio del taller para {marca_vehiculo} {modelo_vehiculo} (configuración específica)'
            rep['alternativas_descartadas'] = []
            rep['consolidacion_aplicada'] = False
            rep.pop('_config_modelo', None)
        # Si hay consolidación, usar resultado consolidado y ACTUALIZAR proveedor_nombre
        elif resultados_consolidados and rep_id in resultados_consolidados:
            resultado = resultados_consolidados[rep_id]
            casa = str(resultado.casa_elegida or '').strip()
            if _casa_es_tienda(rep, casa):
                visible = nombre_tienda_visible(casa) or casa
                rep['casa_repuesto_nombre'] = visible
                rep['proveedor_nombre'] = visible
                rep['motivo_seleccion'] = _nota_de_linea_con_tienda(
                    rep,
                    resultado.motivo_seleccion,
                    marca_vehiculo=marca_vehiculo,
                    modelo_vehiculo=modelo_vehiculo,
                    anio_vehiculo=anio_vehiculo,
                    tipo_motor=tipo_motor,
                    cilindraje=cilindraje,
                )
            else:
                _notar_linea_sin_tienda(
                    rep,
                    marca_vehiculo=marca_vehiculo,
                    modelo_vehiculo=modelo_vehiculo,
                    anio_vehiculo=anio_vehiculo,
                    tipo_motor=tipo_motor,
                    cilindraje=cilindraje,
                )
            rep['alternativas_descartadas'] = resultado.alternativas_descartadas
            rep['consolidacion_aplicada'] = True
            try:
                cantidad = int(rep.get('cantidad') or 1)
            except (TypeError, ValueError):
                cantidad = 1
            cantidad = max(cantidad, 1)
            if resultado.precio_final_clp > 0:
                rep['precio_unitario_clp'] = resultado.precio_final_clp // cantidad
        # Si no hay consolidación pero hay opciones, seleccionar óptima individual
        elif rep_id in todas_las_opciones:
            opciones = todas_las_opciones[rep_id]
            resultado = seleccionar_casa_optima(opciones)
            casa = str(resultado.casa_elegida or '').strip()
            if _casa_es_tienda(rep, casa):
                visible = nombre_tienda_visible(casa) or casa
                rep['casa_repuesto_nombre'] = visible
                rep['proveedor_nombre'] = visible
                rep['motivo_seleccion'] = _nota_de_linea_con_tienda(
                    rep,
                    resultado.motivo_seleccion,
                    marca_vehiculo=marca_vehiculo,
                    modelo_vehiculo=modelo_vehiculo,
                    anio_vehiculo=anio_vehiculo,
                    tipo_motor=tipo_motor,
                    cilindraje=cilindraje,
                )
            else:
                _notar_linea_sin_tienda(
                    rep,
                    marca_vehiculo=marca_vehiculo,
                    modelo_vehiculo=modelo_vehiculo,
                    anio_vehiculo=anio_vehiculo,
                    tipo_motor=tipo_motor,
                    cilindraje=cilindraje,
                )
            rep['alternativas_descartadas'] = resultado.alternativas_descartadas
            rep['consolidacion_aplicada'] = False
        # Sin casa: la nota corta. El detalle de títulos y consultas queda en el log.
        else:
            _notar_linea_sin_tienda(
                rep,
                marca_vehiculo=marca_vehiculo,
                modelo_vehiculo=modelo_vehiculo,
                anio_vehiculo=anio_vehiculo,
                tipo_motor=tipo_motor,
                cilindraje=cilindraje,
            )
            rep['alternativas_descartadas'] = []
            rep['consolidacion_aplicada'] = False

        if str(rep.get('motivo_tienda') or '').strip():
            rep['motivo_seleccion'] = str(rep['motivo_tienda']).strip()
        repuestos_finales.append(rep)

    _aplicar_prioridad_de_taller(
        repuestos_finales,
        marca=marca_vehiculo,
        taller=taller,
        modelo=modelo_vehiculo,
        anio=anio_vehiculo,
        tipo_motor=tipo_motor,
        cilindraje=cilindraje,
    )
    return repuestos_finales


def _lugar_del_taller(taller) -> str:
    """Calle, número, comuna y ciudad configurados. Vacío si no hay dirección."""
    if taller is None:
        return ''
    partes: list[str] = []
    try:
        direccion = taller.direccion_fisica
    except Exception:
        direccion = None
    if direccion is not None:
        partes.extend(
            str(getattr(direccion, campo, '') or '')
            for campo in ('calle', 'numero', 'comuna', 'ciudad', 'detalles_adicionales')
        )
    usuario = getattr(taller, 'usuario', None)
    if usuario is not None:
        partes.append(str(getattr(usuario, 'direccion', '') or ''))
        try:
            extras = usuario.direcciones.all()
        except Exception:
            extras = []
        for extra in extras:
            partes.append(str(getattr(extra, 'direccion', '') or ''))
            partes.append(str(getattr(extra, 'detalles', '') or ''))
    return ' '.join(p.strip() for p in partes if p and str(p).strip())


def _aplicar_prioridad_de_taller(
    repuestos: list[dict[str, Any]],
    *,
    marca: str,
    taller,
    modelo: str = '',
    anio: Any = None,
    tipo_motor: str = '',
    cilindraje: Any = None,
) -> None:
    """Especialista de la marca, y la tienda solo en línea al final.

    No pisa una ficha de casa física. No inventa el precio: si no hay ficha
    de la especialista, la línea queda a consultar y el monto anterior queda
    como referencia de la otra tienda.
    """
    from mecanimovilapp.apps.ordenes.casas_especialistas import (
        es_etiqueta_historial,
        es_fisica,
        es_solo_en_linea,
        especialista_de_la_ficha,
        especialistas_de_marca,
        nota_consulta_especialista,
        nota_especialista,
        nota_solo_en_linea,
        sucursal_para,
        texto_sucursal,
    )
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        _es_nota_mecanico,
        nombre_tienda_visible,
        recortar_nota,
    )

    marca = str(marca or '').strip()
    if not marca or not repuestos:
        return
    lugar = _lugar_del_taller(taller)
    especialistas = especialistas_de_marca(marca)
    perfil_marca = especialistas[0] if especialistas else None

    for rep in repuestos:
        if not isinstance(rep, dict) or rep.get('_config_modelo'):
            continue
        fuente = str(rep.get('fuente_marketplace') or rep.get('fuente_repuesto') or '').strip().lower()
        if fuente in ('catalogo', 'proveedor'):
            continue
        # El historial cotiza un monto. La casa donde se compra es la especialista.
        if fuente == 'historial' or es_etiqueta_historial(
            str(rep.get('casa_repuesto_nombre') or ''),
        ) or es_etiqueta_historial(str(rep.get('proveedor_nombre') or '')):
            try:
                precio_hist = int(rep.get('precio_unitario_clp') or 0)
            except (TypeError, ValueError):
                precio_hist = 0
            rep['casa_repuesto_nombre'] = ''
            rep['proveedor_nombre'] = ''
            rep.pop('casa_sucursal', None)
            if precio_hist > 0:
                rep['referencia_tienda'] = 'historial del taller'
                rep['precio_referencia_clp'] = precio_hist
            for detalle in rep.get('fuentes_detalle') or []:
                if isinstance(detalle, dict) and (
                    str(detalle.get('fuente') or '') == 'historial'
                    or es_etiqueta_historial(str(detalle.get('tienda') or ''))
                ):
                    detalle['tienda'] = ''
        casa = str(rep.get('casa_repuesto_nombre') or rep.get('proveedor_nombre') or '').strip()
        url = str(rep.get('url_producto') or '').strip()
        perfil = especialista_de_la_ficha('', url, marca)
        if perfil:
            sucursal = sucursal_para(perfil, marca, lugar)
            rep['casa_repuesto_nombre'] = perfil['nombre']
            if not es_etiqueta_historial(str(rep.get('proveedor_nombre') or '')):
                rep['proveedor_nombre'] = perfil['nombre']
            rep['casa_sucursal'] = texto_sucursal(sucursal)
            rep['casa_telefono'] = str(perfil.get('telefono') or '')
            rep['precio_a_consultar'] = False
            rep['_perfil_especialista'] = perfil['nombre']
            continue
        if es_fisica('', url):
            from mecanimovilapp.apps.ordenes.casas_especialistas import perfil_de

            perfil_fisico = perfil_de(casa, url)
            if perfil_fisico:
                sucursal = sucursal_para(perfil_fisico, marca, lugar)
                rep['casa_sucursal'] = texto_sucursal(sucursal)
                rep['casa_telefono'] = str(perfil_fisico.get('telefono') or '')
            continue
        # Sin ficha de una casa física: la especialista de la marca, a consultar.
        # El monto que ya había queda como referencia de la otra tienda.
        if perfil_marca:
            sucursal = sucursal_para(perfil_marca, marca, lugar)
            visible_ref = nombre_tienda_visible(casa) or casa
            try:
                precio = int(rep.get('precio_unitario_clp') or 0)
            except (TypeError, ValueError):
                precio = 0
            es_ref_historial = es_etiqueta_historial(str(rep.get('referencia_tienda') or ''))
            rep['casa_repuesto_nombre'] = perfil_marca['nombre']
            rep['tienda_sugerida_consulta'] = perfil_marca['nombre']
            rep['precio_a_consultar'] = True
            if not url:
                rep['precio_por_confirmar'] = True
                if not str(rep.get('origen_precio') or '').strip():
                    rep['origen_precio'] = (
                        'historial_taller'
                        if es_ref_historial
                        else ('estimacion_ia' if fuente in ('', 'ia') else 'referencia_sin_enlace')
                    )
            rep['casa_sucursal'] = texto_sucursal(sucursal)
            rep['casa_telefono'] = str(perfil_marca.get('telefono') or '')
            if es_etiqueta_historial(str(rep.get('referencia_tienda') or '')):
                rep['proveedor_nombre'] = perfil_marca['nombre']
                for detalle in rep.get('fuentes_detalle') or []:
                    if isinstance(detalle, dict) and not str(detalle.get('tienda') or '').strip():
                        detalle['tienda'] = perfil_marca['nombre']
            if visible_ref and precio > 0 and not es_fisica('', url):
                from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
                    _monto_banda_por_unidad,
                    monto_por_unidad_citable,
                )

                try:
                    piso_ref = int(rep.get('precio_min_clp') or 0)
                    techo_ref = int(rep.get('precio_max_clp') or 0)
                except (TypeError, ValueError):
                    piso_ref, techo_ref = 0, 0
                piso_ref = _monto_banda_por_unidad(str(rep.get('nombre') or ''), piso_ref, rep.get('cantidad'))
                techo_ref = _monto_banda_por_unidad(str(rep.get('nombre') or ''), techo_ref, rep.get('cantidad'))
                citado = monto_por_unidad_citable(
                    {
                        'title': str(rep.get('nombre_producto') or ''),
                        'content': '',
                        'url': url,
                        'ficha_leida': bool(str(rep.get('nombre_producto') or '').strip() or url),
                        'precio_snippet': precio,
                    },
                    nombre=str(rep.get('nombre') or ''),
                    modelo=modelo,
                    tipo_motor=tipo_motor,
                    banda_min=piso_ref,
                    banda_max=techo_ref,
                    anio=anio,
                    cilindraje=cilindraje,
                    cantidad=rep.get('cantidad'),
                    unitario_linea=precio,
                )
                if citado > 0:
                    rep['referencia_tienda'] = visible_ref
                    rep['precio_referencia_clp'] = citado
                else:
                    rep.pop('referencia_tienda', None)
                    rep.pop('precio_referencia_clp', None)
            rep['_perfil_especialista'] = perfil_marca['nombre']
            rep['_a_consultar'] = True
            continue
        if casa and es_solo_en_linea(casa, url):
            rep['_solo_en_linea'] = nombre_tienda_visible(casa) or casa

    verificados = [
        rep for rep in repuestos
        if isinstance(rep, dict)
        and rep.get('_perfil_especialista')
        and not rep.get('_a_consultar')
    ]
    cubre_todo = (
        len(repuestos) >= 2
        and len(verificados) == len(repuestos)
        and len({str(rep.get('_perfil_especialista') or '') for rep in verificados}) == 1
    )
    for rep in repuestos:
        if not isinstance(rep, dict):
            continue
        perfil_nombre = str(rep.pop('_perfil_especialista', '') or '')
        a_consultar = bool(rep.pop('_a_consultar', False))
        solo = str(rep.pop('_solo_en_linea', '') or '')
        if perfil_nombre:
            if a_consultar:
                from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
                    _referencia_consulta,
                )

                ref_tienda, ref_precio = _referencia_consulta(
                    rep,
                    modelo=modelo,
                    anio=anio,
                    tipo_motor=tipo_motor,
                    cilindraje=cilindraje,
                )
                if ref_tienda and ref_precio > 0:
                    rep['referencia_tienda'] = ref_tienda
                    rep['precio_referencia_clp'] = ref_precio
                else:
                    rep.pop('referencia_tienda', None)
                    rep.pop('precio_referencia_clp', None)
                nota = recortar_nota(nota_consulta_especialista(
                    perfil_nombre,
                    marca,
                    tienda=ref_tienda,
                    precio=ref_precio,
                ))
            elif cubre_todo:
                nota = recortar_nota(nota_especialista(
                    perfil_nombre, marca, cubre_todo=True, a_consultar=False,
                ))
            else:
                nota = recortar_nota(nota_especialista(
                    perfil_nombre, marca, cubre_todo=False, a_consultar=False,
                ))
        elif solo:
            nota = recortar_nota(nota_solo_en_linea(solo))
        else:
            continue
        rep['motivo_seleccion'] = nota
        comentario = str(rep.get('comentario') or '')
        if not comentario.strip() or _es_nota_mecanico(comentario):
            rep['comentario'] = nota


def _tarifa_hora_taller(taller) -> int:
    if taller is None:
        return 0
    for attr in ('tarifa_hora_clp', 'valor_hora_clp', 'valor_hora_mano_obra_clp'):
        try:
            v = int(getattr(taller, attr, 0) or 0)
            if v > 0:
                return v
        except (TypeError, ValueError):
            continue
    return 0


# Objetivo: 75 s o menos, con margen bajo el bloqueo de la vista generar-ia
# (cache timeout=90) y el timeout de 90 s de la app. Incluye la extracción.
PRESUPUESTO_SINCRONO_TOTAL_S = 75.0


def _queda_presupuesto_para_mano_obra(inicio: float) -> bool:
    """El reintento de mano de obra solo corre si cabe dentro del presupuesto
    total compartido: lo ya usado + su propio timeout máximo (ASISTENTE_COTIZACION_IA_TIMEOUT)."""
    try:
        timeout_mo = float(getattr(settings, 'ASISTENTE_COTIZACION_IA_TIMEOUT', 45) or 45)
    except (TypeError, ValueError):
        timeout_mo = 45.0
    return (time.monotonic() - inicio) + timeout_mo <= PRESUPUESTO_SINCRONO_TOTAL_S


def _completar_mano_obra_faltante(
    contenido: dict[str, Any],
    *,
    ctx: dict[str, Any],
    taller=None,
    permitir_llamada: bool = True,
) -> tuple[dict[str, Any], int]:
    """Si algún servicio pedido quedó sin precio de mano de obra (<= 0),
    recalcula SOLO los faltantes en UNA llamada agrupada al modelo.
    Si aún así no se puede calcular, queda marcado como precio_pendiente=True
    (nunca $0 silencioso). Retorna (contenido_actualizado, llamadas_extra).
    """
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
        clave_canonica_mano_obra,
        deduplicar_mano_obra_lineas,
    )

    lineas = deduplicar_mano_obra_lineas(list(contenido.get('servicios_lineas') or []))
    faltantes = [
        lin for lin in lineas
        if str(lin.get('origen') or 'pedido') != 'sugerencia'
        and (int(lin.get('monto_clp') or 0) <= 0 or bool(lin.get('mano_obra_faltante_modelo')))
    ]
    llamadas_extra = 0
    if faltantes and permitir_llamada:
        tarifa_taller = _tarifa_hora_taller(taller)
        ya_cotizados = [
            f"- {lin.get('nombre')}: ${int(lin.get('monto_clp') or 0):,} CLP"
            for lin in lineas
            if int(lin.get('monto_clp') or 0) > 0
        ]
        lista_faltantes = '\n'.join(f"- {lin.get('nombre')}" for lin in faltantes)
        tarifa_txt = (
            f"Tarifa del taller: ${tarifa_taller:,} CLP/hora (IVA incluido)."
            if tarifa_taller > 0
            else "Usa tarifa de mercado de taller en Chile (IVA 19% incluido)."
        )
        prompt_rec = (
            f"Calcula SOLO la mano de obra (en CLP enteros, IVA 19% incluido) para los "
            f"siguientes servicios faltantes en un {ctx.get('marca', '')} {ctx.get('modelo', '')} "
            f"{ctx.get('anio', '')} {ctx.get('cilindraje', '')} (motor {ctx.get('tipo_motor_efectivo', '')}).\n"
            f"{tarifa_txt}\n"
            f"Servicios ya cotizados en la misma orden (considera solape de desmontaje para no cobrar dos veces):\n"
            f"{chr(10).join(ya_cotizados) or 'Ninguno'}\n"
            f"Servicios faltantes a calcular:\n{lista_faltantes}\n"
            f"Responde SOLO JSON estricto: "
            f'{{"servicios_lineas":[{{"nombre":"...","monto_clp":120000,"horas_estimadas":3.5,'
            f'"tarifa_hora_clp":34286,"origen_tarifa":"estimacion_mercado",'
            f'"explicacion_mano_obra":"...","solape_aplicado":false}}]}}'
        )
        llamadas_extra = 1
        try:
            res_rec, _uso_rec, _err_rec = _llamar_gemini(prompt_rec)
        except Exception as exc:
            logger.warning('_completar_mano_obra_faltante falló: %s', exc)
            res_rec = None
        if isinstance(res_rec, dict) and isinstance(res_rec.get('servicios_lineas'), list):
            por_clave: dict[str, dict[str, Any]] = {}
            for item in res_rec['servicios_lineas']:
                if not isinstance(item, dict):
                    continue
                ck = clave_canonica_mano_obra(item)
                if ck and int(item.get('monto_clp') or 0) > 0:
                    por_clave[ck] = item
            for lin in faltantes:
                ck = clave_canonica_mano_obra(lin)
                match = por_clave.get(ck)
                if not match and len(faltantes) == 1 and len(por_clave) == 1:
                    match = next(iter(por_clave.values()))
                if match and int(match.get('monto_clp') or 0) > 0:
                    lin['monto_clp'] = int(match['monto_clp'])
                    lin['precio_pendiente'] = False
                    lin.pop('mano_obra_faltante_modelo', None)
                    for k_m in (
                        'horas_estimadas', 'tarifa_hora_clp',
                        'origen_tarifa', 'explicacion_mano_obra', 'solape_aplicado',
                    ):
                        if match.get(k_m) not in (None, ''):
                            lin[k_m] = match[k_m]
                elif lin.get('mano_obra_faltante_modelo'):
                    lin['monto_clp'] = 0

    # Cualquier servicio que siga sin precio queda explícitamente pendiente (nunca $0 silencioso)
    mo_total = 0
    for lin in lineas:
        if str(lin.get('origen') or 'pedido') == 'sugerencia' and str(lin.get('estado_sugerencia') or '') != 'aceptada':
            continue
        monto = int(lin.get('monto_clp') or 0)
        if monto <= 0 or lin.get('mano_obra_faltante_modelo'):
            lin['monto_clp'] = None
            lin['precio_pendiente'] = True
            lin['estado_precio'] = 'pendiente'
            lin.pop('mano_obra_faltante_modelo', None)
        else:
            lin['precio_pendiente'] = False
            lin['estado_precio'] = 'confirmado'
            mo_total += monto

    out = dict(contenido)
    out['servicios_lineas'] = lineas
    out['mano_obra_clp'] = mo_total
    return out, llamadas_extra


def _margen_taller_pct(taller) -> float | None:
    if taller is None:
        return None
    from decimal import Decimal
    raw = getattr(taller, 'margen_ganancia_pct', None)
    if not isinstance(raw, (Decimal, int, float)):
        return None
    try:
        val = float(raw)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def _presupuesto_tiempo_bucle_s() -> float:
    """Usa el límite real existente en settings (BUSQUEDA_WEB_REPUESTOS_TIMEOUT, default 45s)."""
    try:
        return float(getattr(settings, 'BUSQUEDA_WEB_REPUESTOS_TIMEOUT', 45) or 45)
    except (TypeError, ValueError):
        return 45.0


def _modelo_base_sin_version(modelo: str) -> str:
    """Recorta solo sufijos de versión/acabado sin mutilar modelos compuestos de dos palabras
    (p. ej. GRAND VITARA, SANTA FE, LAND CRUISER se conservan intactos;
    BRAVO SPORT TJET -> BRAVO, GRAND VITARA GLX 4X4 -> GRAND VITARA).
    """
    palabras = [p for p in str(modelo or '').strip().split() if p]
    if len(palabras) <= 2:
        # Si la 2da palabra es puramente cilindraje/motor (p. ej. "COROLLA 1.8"), quitarla;
        # si son dos palabras alfabéticas (GRAND VITARA, SANTA FE, LAND CRUISER), conservar ambas.
        if len(palabras) == 2 and any(ch.isdigit() for ch in palabras[1]):
            return palabras[0]
        return ' '.join(palabras)
    # 3+ palabras: quitar tokens numéricos/versión al final; si quedan >=3 y la 1ra es un nombre propio
    # seguido de calificadores de versión (SPORT, TJET, GLX, LIMITED, etc.), reducir progresivamente.
    sin_num = [p for p in palabras if not any(ch.isdigit() for ch in p)]
    if not sin_num:
        return palabras[0]
    if len(sin_num) == 2:
        return ' '.join(sin_num)
    # Si la primera palabra es un prefijo compuesto común (GRAND, SANTA, LAND, RANGE, etc.)
    # conservamos las dos primeras; de lo contrario, la primera si las siguientes son versión/acabado.
    primera = sin_num[0].upper()
    if primera in ('GRAND', 'SANTA', 'LAND', 'RANGE', 'NEW', 'ALL', 'CROSS', 'MONTE', 'SAN'):
        return ' '.join(sin_num[:2])
    return sin_num[0]


def _ficha_confirma_compatibilidad(rep: dict[str, Any], ctx: dict[str, Any]) -> bool:
    """Para resultados de estrategias ampliadas (p. ej. sin año o modelo recortado),
    verifica que la ficha devuelta confirme marca, modelo, año (o rango que lo cubra)
    y cilindraje cuando se mencionen. Si no lo confirma, NO se marca como resuelto.
    """
    if str(rep.get('compatibilidad') or '').lower() == 'confirmada':
        return True
    texto = ' '.join(
        str(rep.get(k) or '')
        for k in ('nombre_producto', 'nombre', 'comentario', 'motivo_seleccion', 'url_producto')
    ).lower()
    if not texto.strip():
        return False
    marca = str(ctx.get('marca') or '').strip().lower()
    modelo_base = _modelo_base_sin_version(str(ctx.get('modelo') or '')).strip().lower()
    if marca and marca not in texto:
        return False
    if modelo_base:
        for tok in modelo_base.split():
            if len(tok) >= 3 and tok not in texto:
                return False
    anio_raw = str(ctx.get('anio') or '').strip()
    if anio_raw.isdigit():
        anio_int = int(anio_raw)
        # Buscar coincidencia exacta del año o rango YYYY-YYYY que lo cubra
        if anio_raw not in texto:
            rangos = re.findall(r'(19\d{2}|20\d{2})\s*[-/a]\s*(19\d{2}|20\d{2})', texto)
            cubre = any(int(a) <= anio_int <= int(b) for a, b in rangos)
            if not cubre:
                return False
    cil = str(ctx.get('cilindraje') or '').strip().lower()
    if cil:
        # Si la ficha nombra otro cilindraje explícito distinto, rechazar
        cils_en_ficha = re.findall(r'\b([1-6]\.[0-9])\b', texto)
        if cils_en_ficha and cil not in cils_en_ficha:
            return False
    return True


def _auditar_completitud_cotizacion(contenido: dict[str, Any]) -> dict[str, Any]:
    """Audita la cotización completa:
    - Cada servicio pedido tiene mano de obra > 0 (no pendiente).
    - Cada repuesto pedido tiene precio > 0, tienda, enlace verificable y compatibilidad confirmada.
    - Adicionales pendientes sin precio/ficha se reportan para intentar cotizarlos.
    """
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
        linea_cuenta_en_total,
    )

    servicios_faltantes: list[dict[str, Any]] = []
    for lin in (contenido.get('servicios_lineas') or []):
        if not isinstance(lin, dict):
            continue
        if str(lin.get('origen') or 'pedido') == 'sugerencia' and str(lin.get('estado_sugerencia') or '') != 'aceptada':
            continue
        if lin.get('precio_pendiente') or int(lin.get('monto_clp') or 0) <= 0:
            servicios_faltantes.append(lin)

    repuestos_sin_ficha: list[dict[str, Any]] = []
    adicionales_sin_precio: list[dict[str, Any]] = []
    for rep in (contenido.get('repuestos') or []):
        if not isinstance(rep, dict):
            continue
        precio = int(rep.get('precio_unitario_clp') or 0)
        url = str(rep.get('url_producto') or '').strip()
        incompat = bool(rep.get('compatibilidad_por_confirmar'))
        if linea_cuenta_en_total(rep):
            if precio <= 0 or not url or incompat:
                repuestos_sin_ficha.append(rep)
        elif str(rep.get('origen') or '') == 'sugerencia' and str(rep.get('estado_sugerencia') or '') == 'pendiente':
            if precio <= 0:
                adicionales_sin_precio.append(rep)

    que_falta: list[str] = []
    for lin in servicios_faltantes:
        que_falta.append(f"Mano de obra pendiente: {lin.get('nombre') or 'Servicio'}")
    for rep in repuestos_sin_ficha:
        motivo = 'compatibilidad por confirmar' if rep.get('compatibilidad_por_confirmar') else 'ficha/precio verificable pendiente'
        que_falta.append(f"{rep.get('nombre') or 'Repuesto'}: {motivo}")
    for sug in adicionales_sin_precio:
        que_falta.append(f"Adicional sugerido sin precio: {sug.get('nombre') or 'Adicional'}")

    return {
        'completo': not servicios_faltantes and not repuestos_sin_ficha and not adicionales_sin_precio,
        'servicios_faltantes': servicios_faltantes,
        'repuestos_sin_ficha': repuestos_sin_ficha,
        'adicionales_sin_precio': adicionales_sin_precio,
        'que_falta': que_falta,
    }


def _construir_estrategias_caso(
    faltantes: list[dict[str, Any]],
    ctx: dict[str, Any],
) -> list[tuple[str, dict[str, Any], bool]]:
    """Construye estrategias derivadas del caso concreto (código de pieza, términos
    alternativos, modelo sin versión, equivalente con verificación de compatibilidad).
    Retorna lista de (nombre_estrategia, params_override, requiere_validar_compatibilidad).
    """
    marca = str(ctx.get('marca') or '')
    modelo = str(ctx.get('modelo') or '')
    anio = ctx.get('anio') or ''
    cilindraje = str(ctx.get('cilindraje') or '')
    modelo_base = _modelo_base_sin_version(modelo)

    estrategias: list[tuple[str, dict[str, Any], bool]] = []
    tiene_codigo = any(str(r.get('codigo_parte') or '').strip() for r in faltantes)
    if tiene_codigo:
        estrategias.append((
            'codigo_parte_oem',
            {'marca_vehiculo': marca, 'modelo_vehiculo': modelo, 'anio_vehiculo': anio, 'cilindraje': cilindraje},
            False,
        ))
    tiene_marca_en_nombre = any(str(r.get('marca_repuesto') or '').strip() for r in faltantes)
    if tiene_marca_en_nombre:
        estrategias.append((
            'terminos_sin_marca_comercial',
            {'marca_vehiculo': marca, 'modelo_vehiculo': modelo, 'anio_vehiculo': anio, 'cilindraje': cilindraje},
            False,
        ))
    if modelo_base and modelo_base.lower() != modelo.strip().lower():
        estrategias.append((
            'modelo_base_sin_version',
            {'marca_vehiculo': marca, 'modelo_vehiculo': modelo_base, 'anio_vehiculo': anio, 'cilindraje': cilindraje},
            True,
        ))
    if anio or cilindraje:
        estrategias.append((
            'equivalente_compatible_verificado',
            {'marca_vehiculo': marca, 'modelo_vehiculo': modelo_base or modelo, 'anio_vehiculo': '', 'cilindraje': cilindraje},
            True,
        ))
    return estrategias


def _aplicar_margen_seguro(rep: dict[str, Any], taller, *, reemplazar_costo_no_verificado: bool = False) -> None:
    """Aplica el margen configurado por el taller una sola vez, respetando siempre
    ediciones manuales reales, pero evitando que un estimado previo sin URL congele
    un costo falso cuando una vuelta posterior descubre la ficha real de tienda.
    """
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        aplicar_margen_taller,
    )

    if not isinstance(rep, dict):
        return
    if rep.get('editado_manualmente') or rep.get('costo_registrado_clp'):
        return
    if reemplazar_costo_no_verificado and rep.get('_costo_sin_url'):
        rep.pop('costo_estimado_clp', None)
        rep.pop('_costo_sin_url', None)
    precio = int(rep.get('precio_unitario_clp') or 0)
    if precio <= 0:
        return
    aplicar_margen_taller(rep, taller)
    if not str(rep.get('url_producto') or '').strip() and rep.get('costo_estimado_clp'):
        rep['_costo_sin_url'] = True


def _bucle_completar_cotizacion(
    contenido: dict[str, Any],
    *,
    ctx: dict[str, Any],
    servicio_nombre: str,
    taller=None,
    enriquecer_fn,
    usar_ml: bool,
    usar_web: bool,
    t_inicio: float,
) -> tuple[dict[str, Any], int, list[str], int]:
    """Ciclo auditar -> completar solo lo que falta -> auditar, cubriendo mano de obra,
    repuestos pedidos y adicionales sugeridos sin precio.
    Termina al estar completo, al agotarse estrategias nuevas o al alcanzar el presupuesto
    real existente (BUSQUEDA_WEB_REPUESTOS_TIMEOUT).
    """
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
        deduplicar_mano_obra_lineas,
        deduplicar_repuestos,
    )

    max_segundos = _presupuesto_tiempo_bucle_s()
    estrategias_intentadas = ['busqueda_exacta_vehiculo']
    vueltas = 1
    llamadas_mo_extra = 0
    tipo_motor = str(ctx.get('tipo_motor_efectivo') or '')

    reps = list(contenido.get('repuestos') or [])
    # Vuelta 1: aplicar margen SOLO a ítems ya resueltos con ficha/URL (o sugerencias con precio),
    # sin congelar costo definitivo sobre un estimado IA sin enlace que podría reemplazarse en vuelta 2.
    for rep in reps:
        if isinstance(rep, dict) and int(rep.get('precio_unitario_clp') or 0) > 0:
            if str(rep.get('url_producto') or '').strip() or str(rep.get('origen') or '') == 'sugerencia':
                _aplicar_margen_seguro(rep, taller)
            else:
                rep['_costo_sin_url'] = True
    contenido = {**contenido, 'repuestos': reps}

    auditoria = _auditar_completitud_cotizacion(contenido)
    if auditoria['completo']:
        return contenido, vueltas, estrategias_intentadas, llamadas_mo_extra

    # Estrategias derivadas del caso para repuestos y adicionales faltantes
    faltantes_iniciales = auditoria['repuestos_sin_ficha'] + auditoria['adicionales_sin_precio']
    estrategias_pendientes = _construir_estrategias_caso(faltantes_iniciales, ctx)
    reintentos_mo_hechos = 0

    for nombre_est, params_est, validar_compat in estrategias_pendientes:
        if (time.monotonic() - t_inicio) >= max_segundos:
            break
        auditoria = _auditar_completitud_cotizacion(contenido)
        if auditoria['completo']:
            break

        # 1) Recuperar mano de obra faltante si aún queda alguna pendiente (máx 1 reintento extra en bucle)
        if auditoria['servicios_faltantes'] and reintentos_mo_hechos < 1:
            contenido, extra_mo = _completar_mano_obra_faltante(contenido, ctx=ctx, taller=taller)
            llamadas_mo_extra += extra_mo
            reintentos_mo_hechos += 1

        # 2) Buscar SOLO repuestos pedidos sin ficha/compatibilidad y adicionales sin precio
        reps = list(contenido.get('repuestos') or [])
        indices_faltantes: list[int] = []
        for i, r in enumerate(reps):
            if not isinstance(r, dict):
                continue
            es_pedido = str(r.get('origen') or 'pedido') != 'sugerencia' or str(r.get('estado_sugerencia') or '') == 'aceptada'
            es_sug_pend = str(r.get('origen') or '') == 'sugerencia' and str(r.get('estado_sugerencia') or '') == 'pendiente'
            precio = int(r.get('precio_unitario_clp') or 0)
            url = str(r.get('url_producto') or '').strip()
            incompat = bool(r.get('compatibilidad_por_confirmar'))
            if es_pedido and (precio <= 0 or not url or incompat):
                indices_faltantes.append(i)
            elif es_sug_pend and precio <= 0:
                indices_faltantes.append(i)

        if not indices_faltantes:
            break

        vueltas += 1
        estrategias_intentadas.append(nombre_est)
        sub_faltantes: list[dict[str, Any]] = []
        for idx_f in indices_faltantes:
            copia = dict(reps[idx_f])
            # Limpiar costo/precio no verificado para que la búsqueda devuelva el costo real de tienda
            if not str(copia.get('url_producto') or '').strip() and not copia.get('editado_manualmente') and not copia.get('costo_registrado_clp'):
                copia.pop('costo_estimado_clp', None)
                copia['precio_unitario_clp'] = 0
            if nombre_est == 'terminos_sin_marca_comercial' and copia.get('marca_repuesto'):
                m_str = str(copia['marca_repuesto']).strip()
                copia['nombre'] = re.sub(re.escape(m_str), '', str(copia.get('nombre') or ''), flags=re.IGNORECASE).strip()
            sub_faltantes.append(copia)

        try:
            enriquecidos_sub = enriquecer_fn(
                sub_faltantes,
                marca_vehiculo=params_est['marca_vehiculo'],
                modelo_vehiculo=params_est['modelo_vehiculo'],
                anio_vehiculo=params_est['anio_vehiculo'],
                cilindraje=params_est['cilindraje'],
                tipo_motor=tipo_motor,
                servicio_nombre=servicio_nombre,
                taller=taller,
                usar_ml=usar_ml,
                usar_web=usar_web,
            )
        except Exception as exc:
            logger.warning('bucle_completar_cotizacion estrategia=%s falló: %s', nombre_est, exc)
            continue

        for idx_orig, nuevo in zip(indices_faltantes, enriquecidos_sub or []):
            if not isinstance(nuevo, dict):
                continue
            nuevo_url = str(nuevo.get('url_producto') or '').strip()
            nuevo_precio = int(nuevo.get('precio_unitario_clp') or 0)
            if nuevo_url and nuevo_precio > 0:
                if validar_compat and not _ficha_confirma_compatibilidad(nuevo, ctx):
                    nuevo['compatibilidad'] = 'por_confirmar'
                    nuevo['compatibilidad_por_confirmar'] = True
                    nuevo['precio_por_confirmar'] = True
                    nuevo['motivo_compatibilidad'] = (
                        f'Resultado de búsqueda ampliada ({nombre_est}) sin confirmación explícita '
                        f'de vehículo/año/motor en la ficha; confirmar compatibilidad.'
                    )
                else:
                    nuevo['compatibilidad'] = 'confirmada'
                    nuevo['compatibilidad_por_confirmar'] = False
                _aplicar_margen_seguro(nuevo, taller, reemplazar_costo_no_verificado=True)
                reps[idx_orig] = nuevo

        contenido = {
            **contenido,
            'repuestos': deduplicar_repuestos(reps),
            'servicios_lineas': deduplicar_mano_obra_lineas(list(contenido.get('servicios_lineas') or [])),
        }
        # Re-auditar al cierre de cada vuelta
        auditoria = _auditar_completitud_cotizacion(contenido)
        if auditoria['completo']:
            break

    # Limpiar bandera interna temporal antes de retornar
    for rep in contenido.get('repuestos') or []:
        if isinstance(rep, dict):
            rep.pop('_costo_sin_url', None)

    return contenido, vueltas, estrategias_intentadas, llamadas_mo_extra


def generar_cotizacion_ia(
    *,
    conversation=None,
    servicio_nombre: str = '',
    descripcion_problema: str = '',
    modalidad: str = 'taller',
    vehiculo: dict[str, Any] | None = None,
    contexto_rag_extra: str = '',
    taller=None,
    enriquecer_marketplace: bool = True,
    enriquecer_ml: bool = True,
    usar_web: bool = True,
) -> dict[str, Any]:
    if not asistente_cotizacion_habilitado():
        return {
            'disponible': False,
            'contenido': None,
            'error': 'El asistente de cotización IA no está habilitado.',
            'latencia_ms': 0,
        }

    inicio_total_sincrono = time.monotonic()
    ctx = armar_contexto_cotizacion(
        conversation=conversation,
        servicio_nombre=servicio_nombre,
        descripcion_problema=descripcion_problema,
        modalidad=modalidad,
        vehiculo=vehiculo,
    )
    if contexto_rag_extra:
        ctx['contexto_rag'] = contexto_rag_extra

    # PASO 1: Extracción estructurada del pedido con LLM (partes implícitas, alcance)
    pedido_extraido = None
    if taller is not None:
        try:
            from mecanimovilapp.apps.agente_ia.services.extraccion_pedido_llm import (
                extraer_pedido_con_llm,
            )

            texto_completo = f"{servicio_nombre}. {descripcion_problema}".strip()
            pedido_extraido = extraer_pedido_con_llm(
                texto_cliente=texto_completo,
                vehiculo_context={
                    'marca': ctx.get('marca', ''),
                    'modelo': ctx.get('modelo', ''),
                    'anio': ctx.get('anio', ''),
                    'patente': ctx.get('patente', ''),
                },
                taller=taller,
            )
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.comprension_pedido import (
                comprension_desde_pedido,
            )

            # La misma llamada. Su salida se valida con ComprensionSchema.
            ctx['comprension_llm'] = comprension_desde_pedido(pedido_extraido)
            logger.info(
                'generar_cotizacion_ia: extraccion_llm servicios=%d repuestos_mencionados=%d',
                len(pedido_extraido.servicios),
                len(pedido_extraido.repuestos_mencionados),
            )
        except Exception as exc:
            logger.warning('extraccion_pedido_llm falló: %s', exc, exc_info=True)

    # OfertaServicio del taller es SOLO contexto orientativo (inyectado abajo en contexto_rag);
    # nunca salta Gemini, la búsqueda web ni el bucle de completitud.

    # Inyecta tarifas publicadas + historial enviado (marca/modelo) para orientar a Gemini.
    if taller is not None:
        try:
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.aplicar_catalogo import (
                construir_bloque_catalogo_prompt,
            )
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.aprendizaje_cotizacion import (
                construir_bloque_historial_prompt,
            )

            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.separar_pedido_taller import (
                texto_pedido_taller,
            )

            servicio_ctx = texto_pedido_taller(
                servicio_nombre or str(ctx.get('servicio_nombre') or ''),
                descripcion_problema or str(ctx.get('descripcion_problema') or ''),
            )
            marca_ctx = str(ctx.get('marca') or '')
            modelo_ctx = str(ctx.get('modelo') or '')
            bloques: list[str] = []
            bloque_cat = construir_bloque_catalogo_prompt(
                taller=taller,
                servicio_nombre=servicio_ctx,
                marca=marca_ctx,
                modelo=modelo_ctx,
                tipo_motor=str(ctx.get('tipo_motor_efectivo') or ''),
            )
            if bloque_cat:
                bloques.append(bloque_cat)
            bloque_hist = construir_bloque_historial_prompt(
                taller=taller,
                servicio_nombre=servicio_ctx,
                marca=marca_ctx,
                modelo=modelo_ctx,
            )
            if bloque_hist:
                bloques.append(bloque_hist)
            if bloques:
                prev = (ctx.get('contexto_rag') or '').strip()
                extra = '\n\n'.join(bloques)
                ctx['contexto_rag'] = f'{prev}\n\n{extra}'.strip() if prev else extra
        except Exception as exc:
            logger.info('No se pudo inyectar catálogo/historial en prompt cotización: %s', exc)

    prompt = _construir_prompt(ctx, pedido_extraido=pedido_extraido)
    inicio = time.monotonic()
    crudo, uso, error = _llamar_gemini(prompt)
    latencia_ms = int((time.monotonic() - inicio) * 1000)

    if not crudo:
        try:
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.respaldo_cotizacion import (
                contenido_respaldo_sin_gemini,
            )

            contenido = contenido_respaldo_sin_gemini(
                ctx=ctx,
                servicio_nombre=servicio_nombre,
                descripcion_problema=descripcion_problema,
                taller=taller,
            )
        except Exception as exc:
            logger.warning('respaldo_sin_gemini falló: %s', exc, exc_info=True)
            return {
                'disponible': False,
                'contenido': None,
                'error': error or 'No se pudo generar la cotización.',
                'latencia_ms': latencia_ms,
                'tokens_entrada': int(uso.get('tokens_entrada') or 0),
                'tokens_salida': int(uso.get('tokens_salida') or 0),
                'modelo': str(uso.get('modelo') or ''),
            }
        logger.warning(
            'Gemini no entregó cotización (%s); se abre borrador de respaldo marca=%s modelo=%s',
            error,
            ctx.get('marca'),
            ctx.get('modelo'),
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.completar_pedido import (
            completar_pedido_con_faena,
        )

        contenido = completar_pedido_con_faena(
            {**(contenido or {}), 'comprension_llm': ctx.get('comprension_llm')}
            if isinstance(contenido, dict)
            else contenido,
            servicio_nombre=servicio_nombre,
            vehiculo=ctx,
        )
        adv = list(contenido.get('advertencias') or [])
        return {
            'disponible': True,
            'contenido': contenido,
            'contenido_ia': {'origen': 'respaldo', 'motivo': error or 'gemini_unavailable'},
            'contexto': {
                'vehiculo_marca': ctx.get('marca', ''),
                'vehiculo_modelo': ctx.get('modelo', ''),
                'vehiculo_anio': ctx.get('anio', ''),
                'vehiculo_patente': ctx.get('patente', ''),
                'vehiculo_cilindraje': ctx.get('cilindraje', ''),
                'tipo_motor': ctx.get('tipo_motor_efectivo', ''),
                'tipo_motor_label': ctx.get('tipo_motor_efectivo_label', ''),
                'aviso_motor': ctx.get('tipo_motor_conflicto_detalle', ''),
            },
            'error': None,
            'aviso_respaldo': adv[0] if adv else None,
            'respaldo_sin_gemini': True,
            'latencia_ms': latencia_ms,
            'tokens_entrada': int(uso.get('tokens_entrada') or 0),
            'tokens_salida': int(uso.get('tokens_salida') or 0),
            'modelo': 'respaldo',
            'valores_estimativos': bool(contenido.get('valores_estimativos', True)),
        }

    if taller is not None:
        ctx = {**ctx, 'taller': taller}
    contenido = normalizar_cotizacion_ia(crudo, ctx)
    if ctx.get('comprension_llm'):
        contenido['comprension_llm'] = ctx['comprension_llm']
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.completar_pedido import (
        completar_pedido_con_faena,
    )

    contenido = completar_pedido_con_faena(
        contenido,
        servicio_nombre=servicio_nombre or str(contenido.get('servicio_nombre') or ''),
        vehiculo=ctx,
    )
    llamadas_mo_extra = 0
    if _queda_presupuesto_para_mano_obra(inicio_total_sincrono):
        contenido, llamadas_mo_extra = _completar_mano_obra_faltante(
            contenido,
            ctx=ctx,
            taller=taller,
        )
    else:
        contenido, _ = _completar_mano_obra_faltante(
            contenido,
            ctx=ctx,
            taller=taller,
            permitir_llamada=False,
        )
    vueltas_completitud = 1
    estrategias_intentadas: list[str] = []
    t_bucle_inicio = time.monotonic()
    if enriquecer_marketplace:
        try:
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
                enriquecer_repuestos_cotizacion,
            )
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.normalizar import (
                recalcular_totales,
            )

            reps = enriquecer_repuestos_cotizacion(
                list(contenido.get('repuestos') or []),
                marca_vehiculo=str(ctx.get('marca') or ''),
                modelo_vehiculo=str(ctx.get('modelo') or ''),
                anio_vehiculo=ctx.get('anio') or '',
                cilindraje=str(ctx.get('cilindraje') or ''),
                tipo_motor=str(ctx.get('tipo_motor_efectivo') or ''),
                servicio_nombre=servicio_nombre or str(contenido.get('servicio_nombre') or ''),
                taller=taller,
                usar_ml=enriquecer_ml,
                usar_web=usar_web,
            )
            contenido['repuestos'] = reps
            # El ciclo auditar -> completar -> auditar NO corre en la respuesta
            # síncrona (podría superar el límite de 90 s de la app): lo ejecuta
            # buscar_precios_web_cotizacion_task en segundo plano.
            vueltas_completitud = 1
            estrategias_intentadas = ['busqueda_exacta_vehiculo']
            # Margen del taller una sola vez sobre lo ya resuelto con ficha (o
            # adicional con precio). Un estimado sin enlace no congela costo.
            _reps_m = list(contenido.get('repuestos') or [])
            for _rep_m in _reps_m:
                if isinstance(_rep_m, dict) and int(_rep_m.get('precio_unitario_clp') or 0) > 0:
                    if str(_rep_m.get('url_producto') or '').strip() or str(_rep_m.get('origen') or '') == 'sugerencia':
                        _aplicar_margen_seguro(_rep_m, taller)
            contenido['repuestos'] = _reps_m
            reps = list(contenido.get('repuestos') or [])
            
            # PASO 2: Aplicar selección inteligente de casas a cada repuesto
            reps = _aplicar_seleccion_casa_repuestos(
                reps,
                taller=taller,
                marca_vehiculo=str(ctx.get('marca') or ''),
                modelo_vehiculo=str(ctx.get('modelo') or ''),
                anio_vehiculo=ctx.get('anio') or '',
                tipo_motor=str(ctx.get('tipo_motor_efectivo') or ''),
                cilindraje=str(ctx.get('cilindraje') or ''),
            )
            
            # PASO 3: Deduplicar tras enriquecimiento y ajustar rangos
            from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
                deduplicar_repuestos,
            )
            reps = deduplicar_repuestos(reps)
            reps = _ajustar_rangos_consistentes(reps)
            
            costo_rep, mo, total = recalcular_totales(reps, int(contenido.get('mano_obra_clp') or 0))
            contenido['repuestos'] = reps
            contenido['costo_repuestos_clp'] = costo_rep
            contenido['mano_obra_clp'] = mo
            contenido['total_clp'] = total
            contenido['valores_estimativos'] = any(
                bool(r.get('precio_estimado', True)) for r in reps
            ) if reps else True
        except Exception as exc:
            logger.warning(
                'enriquecer_repuestos_cotizacion falló; se entrega cotización IA sin enrich: %s',
                exc,
                exc_info=True,
            )
            contenido['valores_estimativos'] = True
    
    # CRÍTICO: Ajustar rangos para cubrir line totals después del enriquecimiento
    try:
        reps = _ajustar_rangos_consistentes(list(contenido.get('repuestos') or []))
        contenido['repuestos'] = reps
    except Exception as exc:
        logger.warning('_ajustar_rangos_consistentes falló: %s', exc, exc_info=True)

    # OfertaServicio ya fue entregado solo como contexto en el prompt; no sobrescribe la cotización.

    # Depurar dudas y especificaciones pendientes DESPUÉS del enriquecimiento y deduplicación final
    try:
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
            deduplicar_mano_obra_lineas,
            deduplicar_repuestos,
        )
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
            depurar_dudas_post_enriquecimiento,
        )
        contenido['repuestos'] = deduplicar_repuestos(list(contenido.get('repuestos') or []))
        contenido['servicios_lineas'] = deduplicar_mano_obra_lineas(list(contenido.get('servicios_lineas') or []))
        contenido = depurar_dudas_post_enriquecimiento(
            contenido,
            pedido=servicio_nombre or str(contenido.get('servicio_nombre') or ''),
        )
    except Exception as exc:
        logger.warning('depurar_dudas_post_enriquecimiento falló: %s', exc, exc_info=True)

    auditoria = _auditar_completitud_cotizacion(contenido)
    margen_pct = _margen_taller_pct(taller)
    contenido['completitud'] = {
        'completo': auditoria['completo'],
        'vueltas': vueltas_completitud,
        'estrategias_intentadas': estrategias_intentadas,
        'que_falta': auditoria['que_falta'],
    }
    contenido['margen_taller_pct'] = margen_pct
    contenido['margen_taller_configurado'] = margen_pct is not None

    if 'valores_estimativos' not in contenido:
        contenido['valores_estimativos'] = True

    adv = list(contenido.get('advertencias') or [])
    if contenido.get('valores_estimativos') and not contenido.get('precio_desde_catalogo'):
        aviso = (
            'Precios de repuestos estimados: revisa marca, proveedor y montos antes de enviar al cliente.'
        )
        if aviso not in adv:
            adv.append(aviso)
        contenido['advertencias'] = adv
    else:
        contenido['advertencias'] = adv

    return {
        'disponible': True,
        'contenido': contenido,
        'contenido_ia': crudo,
        'contexto': {
            'vehiculo_marca': ctx.get('marca', ''),
            'vehiculo_modelo': ctx.get('modelo', ''),
            'vehiculo_anio': ctx.get('anio', ''),
            'vehiculo_patente': ctx.get('patente', ''),
            'vehiculo_cilindraje': ctx.get('cilindraje', ''),
            'tipo_motor': ctx.get('tipo_motor_efectivo', ''),
            'tipo_motor_label': ctx.get('tipo_motor_efectivo_label', ''),
            'aviso_motor': ctx.get('tipo_motor_conflicto_detalle', ''),
        },
        'error': None,
        'latencia_ms': latencia_ms,
        'tokens_entrada': int(uso.get('tokens_entrada') or 0),
        'tokens_salida': int(uso.get('tokens_salida') or 0),
        'modelo': str(uso.get('modelo') or ''),
        'llamadas_modelo': 1 + int(llamadas_mo_extra or 0),
        'vueltas_completitud': vueltas_completitud,
        'estrategias_intentadas': estrategias_intentadas,
        'completo': auditoria['completo'],
        'valores_estimativos': bool(contenido.get('valores_estimativos')),
    }


# ---------------------------------------------------------------------------
# Segundo plano: ciclo auditar -> completar -> auditar sobre la cotización guardada.
# Lo ejecuta buscar_precios_web_cotizacion_task (cola existente), nunca la
# respuesta síncrona de generar-ia.
# ---------------------------------------------------------------------------

def linea_protegida_por_taller(rep: dict[str, Any]) -> bool:
    """True si el taller fijó el precio: no se reemplaza en segundo plano."""
    if not isinstance(rep, dict):
        return False
    if rep.get('editado_por_taller') or rep.get('editado_manualmente') or rep.get('costo_registrado_clp'):
        return True
    return str(rep.get('certeza') or '').strip().lower() == 'confirmado'


def _firma_linea(rep: Any) -> tuple:
    if not isinstance(rep, dict):
        return (rep,)
    return (
        int(rep.get('precio_unitario_clp') or 0),
        str(rep.get('nombre') or ''),
        str(rep.get('cantidad') or ''),
        str(rep.get('estado_sugerencia') or ''),
        str(rep.get('certeza') or ''),
    )


def _firma_mo(lin: Any) -> tuple:
    if not isinstance(lin, dict):
        return (lin,)
    return (str(lin.get('nombre') or ''), lin.get('monto_clp'), str(lin.get('estado_sugerencia') or ''))


def fusionar_respetando_taller(
    base_reps: list,
    nuevas_reps: list,
    actuales_reps: list,
    base_mo: list,
    nuevas_mo: list,
    actuales_mo: list,
) -> tuple[list, list, bool]:
    """Aplica el resultado del trabajo en segundo plano SIN pisar lo que el taller
    cambió mientras corría.

    - base_*: estado al empezar el trabajo en segundo plano.
    - nuevas_*: resultado calculado por el trabajo.
    - actuales_*: estado guardado AHORA (puede incluir ediciones del taller).

    Una línea que el taller borró sigue borrada; una que agregó se conserva; una
    cuyo precio, nombre, cantidad, certeza o estado de sugerencia cambió respecto
    de la base se conserva tal cual. Igual para mano de obra.
    """
    base_by = {str(r.get('id')): r for r in base_reps if isinstance(r, dict) and r.get('id')}
    nueva_by = {str(r.get('id')): r for r in nuevas_reps if isinstance(r, dict) and r.get('id')}
    out: list = []
    hubo_cambio_taller = False
    for act in actuales_reps:
        if not isinstance(act, dict):
            out.append(act)
            continue
        rid = str(act.get('id') or '')
        base = base_by.get(rid) if rid else None
        if base is None:
            # Línea agregada por el taller durante el trabajo.
            out.append(act)
            continue
        if _firma_linea(act) != _firma_linea(base) or linea_protegida_por_taller(act):
            if _firma_linea(act) != _firma_linea(base):
                hubo_cambio_taller = True
            out.append(act)
            continue
        nueva = nueva_by.get(rid)
        out.append(nueva if isinstance(nueva, dict) else act)
    ids_actuales = {str(r.get('id')) for r in actuales_reps if isinstance(r, dict) and r.get('id')}
    if any(rid not in ids_actuales for rid in base_by):
        hubo_cambio_taller = True

    base_mo_by = {str(l.get('id')): l for l in base_mo if isinstance(l, dict) and l.get('id')}
    nueva_mo_by = {str(l.get('id')): l for l in nuevas_mo if isinstance(l, dict) and l.get('id')}
    out_mo: list = []
    if not base_mo_by:
        # Sin ids no se puede emparejar con seguridad: si cambió algo, gana el taller.
        if [_firma_mo(l) for l in actuales_mo] != [_firma_mo(l) for l in base_mo]:
            out_mo = list(actuales_mo)
            hubo_cambio_taller = True
        else:
            out_mo = list(nuevas_mo)
    else:
        for act in actuales_mo:
            if not isinstance(act, dict):
                out_mo.append(act)
                continue
            lid = str(act.get('id') or '')
            base = base_mo_by.get(lid)
            if base is None or _firma_mo(act) != _firma_mo(base) or act.get('editado_por_taller'):
                if base is None or _firma_mo(act) != _firma_mo(base):
                    hubo_cambio_taller = True
                out_mo.append(act)
                continue
            nueva = nueva_mo_by.get(lid)
            out_mo.append(nueva if isinstance(nueva, dict) else act)
    return out, out_mo, hubo_cambio_taller


def _hit_para_linea(resultados: dict, rep: dict[str, Any]) -> dict[str, Any] | None:
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.enriquecer_repuestos import (
        _clave_fuzzy,
        _producto_es_la_pieza,
    )

    rid = str(rep.get('id') or '')
    nombre = str(rep.get('nombre') or '')
    hit = None
    if rid:
        hit = next(
            (v for v in (resultados or {}).values()
             if isinstance(v, dict) and str(v.get('linea_id') or '') == rid),
            None,
        )
    if hit is None:
        q = _clave_fuzzy(nombre)
        cand = (resultados or {}).get(q)
        if isinstance(cand, dict):
            hit = cand
    if hit is None:
        nq = _clave_fuzzy(nombre)
        for k, v in (resultados or {}).items():
            if not isinstance(v, dict):
                continue
            if _clave_fuzzy(str(v.get('nombre_buscado') or '')) == nq or str(k) == nq:
                hit = v
                break
    if not isinstance(hit, dict):
        return None
    if not _producto_es_la_pieza(nombre, str(hit.get('nombre_producto') or ''), fuente='web'):
        return None
    if int(hit.get('precio_clp') or 0) <= 0 or not str(hit.get('url') or '').strip():
        return None
    return hit



# Continuaciones acotadas del ciclo en segundo plano cuando se corta por
# presupuesto y quedan estrategias sin probar. Cada continuación abre otra
# ventana igual al presupuesto existente de búsqueda.
MAX_CONTINUACIONES_SEGUNDO_PLANO = 3


def _limite_blando_celery_s() -> float:
    """Soft time limit global existente de Celery (celery.py: 300 s)."""
    try:
        from mecanimovilapp.celery import app as celery_app

        val = celery_app.conf.task_soft_time_limit
        return float(val) if val else 300.0
    except Exception:
        return 300.0


def _cabe_continuacion(t_total_inicio: float) -> bool:
    """Una continuación solo empieza si cabe otra ventana de búsqueda más el
    timeout de una búsqueda dentro del soft limit existente de Celery.

    t_total_inicio es el inicio de la tarea Celery cuando la llama la tarea,
    así el tiempo de la búsqueda base previa también cuenta."""
    ventana = _presupuesto_tiempo_bucle_s()
    return (time.monotonic() - t_total_inicio) + 2 * ventana <= _limite_blando_celery_s()


def _cabe_busqueda_en_tarea(t_total_inicio: float) -> bool:
    """Una estrategia de búsqueda solo empieza si su ventana cabe en lo que
    queda del soft limit existente de Celery, contado desde el inicio de la tarea."""
    ventana = _presupuesto_tiempo_bucle_s()
    return (time.monotonic() - t_total_inicio) + ventana <= _limite_blando_celery_s()


def _quedan_estrategias_sin_probar(contenido, ctx, intentadas) -> bool:
    aud = _auditar_completitud_cotizacion(contenido)
    faltantes = [
        r for r in aud['repuestos_sin_ficha'] + aud['adicionales_sin_precio']
        if not linea_protegida_por_taller(r)
    ]
    if not faltantes:
        return False
    return any(e[0] not in intentadas for e in _construir_estrategias_caso(faltantes, ctx))


def completar_cotizacion_en_segundo_plano(
    contenido: dict[str, Any],
    *,
    ctx: dict[str, Any],
    servicio_nombre: str,
    taller=None,
    buscar_fn=None,
    estrategias_previas: list[str] | None = None,
    cancelada_fn=None,
    t_inicio: float | None = None,
    presupuesto_s: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ciclo auditar -> completar solo lo que falta -> auditar, en segundo plano.

    Cubre mano de obra pendiente (aunque no falte ningún repuesto), repuestos
    pedidos sin ficha y adicionales sugeridos pendientes sin precio. Cada
    estrategia sale del caso y hace una búsqueda web REAL con esos parámetros.
    Un resultado de búsqueda ampliada solo se acepta si la ficha confirma
    vehículo, año y motor; si no, queda «por confirmar compatibilidad».
    Termina al completar, al agotar estrategias nuevas, al agotar el presupuesto
    existente o si el taller canceló. Devuelve (contenido, informe).
    """
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.explicacion_y_plan import (
        deduplicar_mano_obra_lineas,
        deduplicar_repuestos,
    )

    if buscar_fn is None:
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
            buscar_repuestos_web,
        )
        buscar_fn = buscar_repuestos_web

    t0 = time.monotonic() if t_inicio is None else t_inicio
    limite = _presupuesto_tiempo_bucle_s() if presupuesto_s is None else float(presupuesto_s)
    t_busqueda = t0
    t_total_inicio = t0
    continuaciones = 0
    previas = [str(e) for e in (estrategias_previas or [])]
    intentadas: list[str] = []
    llamadas_busqueda = 0
    llamadas_modelo = 0
    vueltas = 0
    motivo_fin = ''
    tipo_motor = str(ctx.get('tipo_motor_efectivo') or ctx.get('tipo_motor') or '')

    reps = [dict(r) if isinstance(r, dict) else r for r in (contenido.get('repuestos') or [])]
    margen_pct = _margen_taller_pct(taller)
    for rep in reps:
        if not isinstance(rep, dict) or linea_protegida_por_taller(rep):
            continue
        url = str(rep.get('url_producto') or '').strip()
        costo = int(rep.get('costo_estimado_clp') or 0)
        precio = int(rep.get('precio_unitario_clp') or 0)
        if not url:
            # Estimado sin enlace: su costo congelado no debe bloquear el margen
            # cuando aparezca la ficha real.
            if costo:
                rep['_costo_sin_url'] = True
            continue
        if precio <= 0 or not margen_pct:
            continue
        venta = round(costo * (1 + margen_pct / 100)) if costo else 0
        if costo and abs(precio - venta) <= 1:
            continue  # margen ya aplicado una vez
        if costo and abs(precio - costo) > 1:
            # La búsqueda guardó el precio de tienda pero dejó el costo estimado viejo.
            rep['costo_estimado_clp'] = precio
        _aplicar_margen_seguro(rep, taller)
    contenido = {**contenido, 'repuestos': reps}

    def _faltantes_busqueda(aud: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for r in aud['repuestos_sin_ficha'] + aud['adicionales_sin_precio']:
            if not linea_protegida_por_taller(r):
                out.append(r)
        return out

    while True:
        auditoria = _auditar_completitud_cotizacion(contenido)
        if auditoria['completo']:
            motivo_fin = 'completo'
            break
        if callable(cancelada_fn) and cancelada_fn():
            motivo_fin = 'cancelada'
            break
        hizo_algo = False
        vueltas += 1

        mo_pend = [
            l for l in auditoria['servicios_faltantes']
            if isinstance(l, dict) and not l.get('editado_por_taller')
        ]

        # 2) Mano de obra pendiente: un reintento agrupado por ejecución.
        if mo_pend and 'mano_obra_reintento' not in previas and 'mano_obra_reintento' not in intentadas:
            intentadas.append('mano_obra_reintento')
            contenido, extra = _completar_mano_obra_faltante(contenido, ctx=ctx, taller=taller)
            llamadas_modelo += extra
            hizo_algo = True
            # El tiempo de la mano de obra no consume la ventana de búsqueda.
            t_busqueda = time.monotonic()
            auditoria = _auditar_completitud_cotizacion(contenido)
            if auditoria['completo']:
                motivo_fin = 'completo'
                break

        # Presupuesto de búsqueda: se revisa DESPUÉS del reintento de mano de obra,
        # así una búsqueda lenta nunca deja la mano de obra sin su reintento.
        if (time.monotonic() - t_busqueda) >= limite:
            motivo_fin = 'presupuesto'
            if continuaciones < MAX_CONTINUACIONES_SEGUNDO_PLANO and _quedan_estrategias_sin_probar(
                contenido, ctx, previas + intentadas,
            ) and _cabe_continuacion(t_total_inicio):
                continuaciones += 1
                t_busqueda = time.monotonic()
                continue
            break

        # 1) Siguiente estrategia nueva derivada del caso.
        faltantes = _faltantes_busqueda(auditoria)
        faltan_ahora = bool(faltantes)
        if not faltantes:
            if 'mano_obra_reintento' in previas or 'mano_obra_reintento' in intentadas or not mo_pend:
                motivo_fin = 'estrategias_agotadas'
                break
        estrategias = _construir_estrategias_caso(faltantes, ctx)
        siguiente = None
        for est in estrategias:
            if est[0] not in previas and est[0] not in intentadas:
                siguiente = est
                break
        if siguiente is None:
            if mo_pend and 'mano_obra_reintento' not in previas and 'mano_obra_reintento' not in intentadas:
                faltan_ahora = False
                faltantes = []
                # cae al reintento de mano de obra
            else:
                motivo_fin = 'estrategias_agotadas'
                break
        if siguiente is not None and not _cabe_busqueda_en_tarea(t_total_inicio):
            # No queda tiempo en la tarea para otra búsqueda; la mano de obra ya tuvo su reintento.
            motivo_fin = 'presupuesto'
            break
        if siguiente is not None:
            nombre_est, params_est, validar_compat = siguiente
            intentadas.append(nombre_est)

            nombres: list[str] = []
            ids_faltantes = []
            for r in faltantes:
                nom = str(r.get('nombre') or '').strip()
                if nombre_est == 'terminos_sin_marca_comercial' and r.get('marca_repuesto'):
                    nom = re.sub(re.escape(str(r['marca_repuesto']).strip()), '', nom, flags=re.IGNORECASE).strip() or nom
                if nombre_est == 'codigo_parte_oem' and str(r.get('codigo_parte') or '').strip():
                    nom = f"{nom} {str(r.get('codigo_parte')).strip()}".strip()
                if nom and nom not in nombres:
                    nombres.append(nom)
                ids_faltantes.append((r, nom))
            if not nombres:
                continue
            try:
                llamadas_busqueda += 1
                resultados = buscar_fn(
                    nombres,
                    vehiculo={
                        'marca': params_est['marca_vehiculo'],
                        'modelo': params_est['modelo_vehiculo'],
                        'anio': params_est['anio_vehiculo'],
                        'cilindraje': params_est['cilindraje'],
                        'tipo_motor': tipo_motor,
                    },
                    servicio_nombre=servicio_nombre,
                ) or {}
            except Exception as exc:
                logger.warning('completar_segundo_plano estrategia=%s falló: %s', nombre_est, exc)
                continue

            reps = list(contenido.get('repuestos') or [])
            for orig, nom_buscado in ids_faltantes:
                idx = next((i for i, r in enumerate(reps) if r is orig or (
                    isinstance(r, dict) and orig.get('id') and str(r.get('id')) == str(orig.get('id'))
                )), None)
                if idx is None:
                    continue
                actual = reps[idx]
                if linea_protegida_por_taller(actual):
                    continue
                hit = _hit_para_linea(resultados, {**actual, 'nombre': nom_buscado})
                if hit is None and nom_buscado != str(actual.get('nombre') or ''):
                    hit = _hit_para_linea(resultados, actual)
                if hit is None:
                    continue
                nuevo = dict(actual)
                nuevo['url_producto'] = str(hit.get('url') or '')
                nuevo['nombre_producto'] = str(hit.get('nombre_producto') or '')
                nuevo['precio_unitario_clp'] = int(hit.get('precio_clp') or 0)
                nuevo['fuente_marketplace'] = 'web'
                nuevo['precio_estimado'] = False
                if hit.get('tienda'):
                    nuevo['casa_repuesto_nombre'] = str(hit.get('tienda'))
                if hit.get('marca_repuesto'):
                    nuevo['marca_repuesto'] = str(hit.get('marca_repuesto'))
                if hit.get('compatibilidad'):
                    nuevo['compatibilidad'] = str(hit.get('compatibilidad'))
                if validar_compat and not _ficha_confirma_compatibilidad(nuevo, ctx):
                    nuevo['compatibilidad'] = 'por_confirmar'
                    nuevo['compatibilidad_por_confirmar'] = True
                    nuevo['precio_por_confirmar'] = True
                    nuevo['motivo_compatibilidad'] = (
                        f'Resultado de búsqueda ampliada ({nombre_est}) sin confirmación explícita '
                        f'de vehículo/año/motor en la ficha; confirmar compatibilidad.'
                    )
                else:
                    nuevo['compatibilidad_por_confirmar'] = False
                    nuevo.pop('motivo_compatibilidad', None)
                    nuevo['precio_por_confirmar'] = False
                _aplicar_margen_seguro(nuevo, taller, reemplazar_costo_no_verificado=True)
                reps[idx] = nuevo
            contenido = {
                **contenido,
                'repuestos': deduplicar_repuestos(reps),
                'servicios_lineas': deduplicar_mano_obra_lineas(list(contenido.get('servicios_lineas') or [])),
            }


    for rep in contenido.get('repuestos') or []:
        if isinstance(rep, dict):
            rep.pop('_costo_sin_url', None)
    auditoria = _auditar_completitud_cotizacion(contenido)
    informe = {
        'completo': bool(auditoria['completo']),
        'motivo_fin': motivo_fin or 'estrategias_agotadas',
        'estrategias_intentadas': previas + [e for e in intentadas if e not in previas],
        'vueltas': vueltas,
        'continuaciones': continuaciones,
        'llamadas_busqueda': llamadas_busqueda,
        'llamadas_modelo': llamadas_modelo,
        'que_falta': auditoria['que_falta'],
    }
    return contenido, informe
