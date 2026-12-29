"""Estado vivo y persistido de razonamiento y ciclo de tareas del Agente del taller."""
from __future__ import annotations

import logging
import re
import secrets
from typing import Any

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

_TTL_SEGUNDOS = 600
_RUN_ID_RE = re.compile(r'^[A-Za-z0-9_\-:.]{4,80}$')
_UMBRAL_NOTIFICACION_SEG = 8.0


def _clave_cache(taller_id: int, run_id: str) -> str:
    return f'agente_dueno:progreso:{taller_id}:{run_id}'


def normalizar_run_id(run_id: Any) -> str:
    raw = str(run_id or '').strip()
    if not raw or not _RUN_ID_RE.match(raw):
        return ''
    return raw


def generar_run_id() -> str:
    return f'run-{int(timezone.now().timestamp() * 1000)}-{secrets.token_hex(3)}'


def _etiqueta_estado(estado: str) -> str:
    from mecanimovilapp.apps.agente_ia.models import AgenteDuenoTarea
    return AgenteDuenoTarea.ETIQUETAS_ESTADO.get(estado, estado)


class ProgresoEjecucion:
    """Registra, publica en caché y persiste en BD el ciclo completo de una tarea del agente."""

    def __init__(
        self,
        taller_id: int,
        run_id: str | None = None,
        *,
        hilo=None,
        pedido_original: str = '',
        titulo: str = 'Tarea del agente',
        max_iteraciones: int = 6,
        en_segundo_plano: bool = False,
        tarea_existente=None,
    ):
        self.taller_id = int(taller_id)
        self.run_id = normalizar_run_id(run_id) or generar_run_id()
        self.hilo = hilo
        self.pedido_original = (pedido_original or '').strip()
        self.titulo = (titulo or 'Tarea del agente')[:160]
        self.intencion: str = ''
        self.plan: list[dict[str, Any]] = []
        self.pasos: list[dict[str, Any]] = []
        self.estado: str = 'en_curso'
        self.fase_actual: str = 'Analizando tu solicitud'
        self.detalle_actual: str = ''
        self.agente_activo: str = ''
        self.herramienta_activa: str = ''
        self.porcentaje: int = 10
        self.iteracion_actual: int = 0
        self.max_iteraciones: int = max(1, int(max_iteraciones or 6))
        self.reintentos: int = 0
        self.verificado_en_bd: bool = False
        self.evidencia_verificacion: str = ''
        self.motivo_cierre: str = ''
        self.resultado_resumen: str = ''
        self.preguntas_pendientes: list[dict[str, Any]] = []
        self.contexto_reanudacion: dict[str, Any] = {}
        self.respuesta_payload: dict[str, Any] = {}
        self.en_segundo_plano: bool = bool(en_segundo_plano)
        self._iniciado_en = timezone.now()
        self.tarea = tarea_existente

        if self.tarea is not None:
            self.run_id = self.tarea.run_id or self.run_id
            self.hilo = self.hilo or self.tarea.hilo
            self.pedido_original = self.pedido_original or self.tarea.pedido_original
            self.titulo = self.tarea.titulo or self.titulo
            self.intencion = self.tarea.intencion or self.intencion
            self.plan = list(self.tarea.plan or [])
            self.pasos = list(self.tarea.pasos or [])
            self.iteracion_actual = int(self.tarea.iteracion_actual or 0)
            self.reintentos = int(self.tarea.reintentos or 0)
            self.estado = 'en_curso'
            self.tarea.estado = 'en_curso'
            self.tarea.preguntas_pendientes = []
            self._persistir()
        else:
            self._asegurar_tarea_bd()

    def _asegurar_tarea_bd(self) -> None:
        from mecanimovilapp.apps.agente_ia.models import AgenteDuenoTarea

        if self.tarea is not None:
            return
        try:
            self.tarea = AgenteDuenoTarea.objects.create(
                taller_id=self.taller_id,
                hilo=self.hilo,
                run_id=self.run_id,
                estado=AgenteDuenoTarea.ESTADO_EN_CURSO,
                intencion=self.intencion[:60],
                titulo=self.titulo[:160],
                pedido_original=self.pedido_original[:2000],
                fase_actual=self.fase_actual[:160],
                porcentaje=self.porcentaje,
                max_iteraciones=self.max_iteraciones,
                en_segundo_plano=self.en_segundo_plano,
            )
        except Exception:
            logger.debug('No se pudo crear AgenteDuenoTarea para run_id=%s', self.run_id, exc_info=True)

    def vincular_hilo(self, hilo) -> None:
        self.hilo = hilo
        if self.tarea is not None and hilo is not None and self.tarea.hilo_id != hilo.id:
            self.tarea.hilo = hilo
            try:
                self.tarea.save(update_fields=['hilo', 'actualizado_en'])
            except Exception:
                logger.debug('No se pudo vincular hilo a AgenteDuenoTarea id=%s', self.tarea.id)

    def _construir_payload(self, incluir_respuesta: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'tarea_id': self.tarea.id if self.tarea is not None else None,
            'run_id': self.run_id,
            'hilo_id': self.hilo.id if self.hilo is not None else (self.tarea.hilo_id if self.tarea else None),
            'estado': 'completado' if self.estado == 'completada' else self.estado,
            'estado_tarea': self.estado,
            'estado_etiqueta': _etiqueta_estado(self.estado),
            'titulo': self.titulo,
            'intencion': self.intencion,
            'fase_actual': self.fase_actual,
            'detalle_actual': self.detalle_actual,
            'agente_activo': self.agente_activo,
            'herramienta_activa': self.herramienta_activa,
            'plan': list(self.plan),
            'pasos': list(self.pasos[-15:]),
            'porcentaje': self.porcentaje,
            'iteracion_actual': self.iteracion_actual,
            'max_iteraciones': self.max_iteraciones,
            'reintentos': self.reintentos,
            'verificado_en_bd': self.verificado_en_bd,
            'evidencia_verificacion': self.evidencia_verificacion,
            'motivo_cierre': self.motivo_cierre,
            'resultado_resumen': self.resultado_resumen[:500],
            'preguntas_pendientes': list(self.preguntas_pendientes),
            'en_segundo_plano': self.en_segundo_plano,
            'actualizado_en': timezone.now().isoformat(),
        }
        if incluir_respuesta and self.respuesta_payload:
            payload['respuesta'] = self.respuesta_payload
        return payload

    def _persistir(self, *, finalizar: bool = False) -> None:
        if self.tarea is not None:
            try:
                self.tarea.hilo = self.hilo or self.tarea.hilo
                self.tarea.estado = self.estado
                self.tarea.intencion = self.intencion[:60]
                self.tarea.titulo = self.titulo[:160]
                self.tarea.plan = list(self.plan)
                self.tarea.pasos = list(self.pasos[-20:])
                self.tarea.agente_activo = self.agente_activo[:80]
                self.tarea.herramienta_activa = self.herramienta_activa[:80]
                self.tarea.fase_actual = self.fase_actual[:160]
                self.tarea.detalle_actual = self.detalle_actual[:240]
                self.tarea.porcentaje = max(0, min(100, int(self.porcentaje)))
                self.tarea.iteracion_actual = self.iteracion_actual
                self.tarea.max_iteraciones = self.max_iteraciones
                self.tarea.reintentos = self.reintentos
                self.tarea.verificado_en_bd = bool(self.verificado_en_bd)
                self.tarea.evidencia_verificacion = self.evidencia_verificacion[:255]
                self.tarea.motivo_cierre = self.motivo_cierre[:1000]
                self.tarea.resultado_resumen = self.resultado_resumen[:1000]
                self.tarea.preguntas_pendientes = list(self.preguntas_pendientes)
                self.tarea.contexto_reanudacion = dict(self.contexto_reanudacion or {})
                if self.respuesta_payload:
                    self.tarea.respuesta_payload = self.respuesta_payload
                if finalizar and self.tarea.finalizado_en is None:
                    self.tarea.finalizado_en = timezone.now()
                self.tarea.save()
            except Exception:
                logger.debug('No se pudo persistir AgenteDuenoTarea run_id=%s', self.run_id, exc_info=True)

        if not self.run_id:
            return
        payload = self._construir_payload(incluir_respuesta=finalizar or self.estado != 'en_curso')
        try:
            cache.set(_clave_cache(self.taller_id, self.run_id), payload, _TTL_SEGUNDOS)
        except Exception:
            logger.debug('No se pudo publicar progreso en caché para run_id=%s', self.run_id)

    def establecer_plan(
        self,
        plan: list[dict[str, Any]],
        *,
        titulo: str = '',
        intencion: str = '',
    ) -> None:
        if titulo:
            self.titulo = titulo[:160]
        if intencion:
            self.intencion = intencion[:60]
        normalizado: list[dict[str, Any]] = []
        for idx, item in enumerate(plan or []):
            if not isinstance(item, dict):
                continue
            normalizado.append({
                'id': str(item.get('id') or f'paso_{idx + 1}')[:40],
                'titulo': str(item.get('titulo') or item.get('objetivo') or f'Paso {idx + 1}')[:140],
                'agente': str(item.get('agente') or '')[:40],
                'agente_nombre': str(item.get('agente_nombre') or item.get('nombre') or '')[:80],
                'estado': str(item.get('estado') or 'pendiente')[:20],
                'detalle': str(item.get('detalle') or '')[:200],
            })
        self.plan = normalizado
        self._persistir()

    def marcar_paso_plan(self, paso_id: str, estado: str, *, detalle: str = '') -> None:
        if not paso_id:
            return
        for item in self.plan:
            if item.get('id') == paso_id or item.get('agente') == paso_id:
                item['estado'] = estado
                if detalle:
                    item['detalle'] = detalle[:200]
                break

    def avanzar(
        self,
        fase_id: str,
        etiqueta: str,
        *,
        detalle: str = '',
        porcentaje: int | None = None,
        agente: str = '',
        herramienta: str = '',
        paso_plan_id: str = '',
        iteracion: int | None = None,
    ) -> None:
        for p in self.pasos:
            if p.get('estado') == 'ahora':
                p['estado'] = 'hecho'
        if iteracion is not None:
            self.iteracion_actual = max(self.iteracion_actual, int(iteracion))
        if agente:
            self.agente_activo = agente[:80]
        if herramienta:
            self.herramienta_activa = herramienta[:80]
        if paso_plan_id:
            for item in self.plan:
                if item.get('estado') == 'en_curso' and item.get('id') != paso_plan_id and item.get('agente') != paso_plan_id:
                    item['estado'] = 'hecho'
            self.marcar_paso_plan(paso_plan_id, 'en_curso', detalle=etiqueta)

        existente = next((p for p in self.pasos if p.get('id') == fase_id), None)
        if existente is not None:
            existente['texto'] = etiqueta[:140]
            existente['detalle'] = detalle[:200]
            existente['estado'] = 'ahora'
            if agente:
                existente['agente'] = agente[:80]
            if herramienta:
                existente['herramienta'] = herramienta[:80]
            if self.iteracion_actual:
                existente['iteracion'] = self.iteracion_actual
        else:
            paso_obj: dict[str, Any] = {
                'id': fase_id[:40],
                'texto': etiqueta[:140],
                'detalle': detalle[:200],
                'estado': 'ahora',
            }
            if agente:
                paso_obj['agente'] = agente[:80]
            if herramienta:
                paso_obj['herramienta'] = herramienta[:80]
            if self.iteracion_actual:
                paso_obj['iteracion'] = self.iteracion_actual
            self.pasos.append(paso_obj)

        self.estado = 'en_curso'
        self.fase_actual = etiqueta[:140]
        self.detalle_actual = detalle[:200]
        if porcentaje is not None:
            self.porcentaje = max(5, min(98, int(porcentaje)))
        else:
            self.porcentaje = min(92, max(self.porcentaje + 10, 15))
        self._persistir()

    def registrar_reintento(
        self,
        motivo: str,
        *,
        iteracion: int | None = None,
        herramienta: str = '',
        agente: str = '',
    ) -> None:
        self.reintentos += 1
        if iteracion is not None:
            self.iteracion_actual = max(self.iteracion_actual, int(iteracion))
        etiqueta = f'Reintentando ({self.reintentos}): {motivo[:90]}'
        self.avanzar(
            f'reintento_{self.reintentos}',
            etiqueta,
            detalle=motivo[:200],
            agente=agente or self.agente_activo,
            herramienta=herramienta or self.herramienta_activa,
            iteracion=self.iteracion_actual,
        )

    def pausar_esperando_respuesta(
        self,
        motivo: str,
        *,
        preguntas: list[dict[str, Any]] | None = None,
        contexto: dict[str, Any] | None = None,
        respuesta_payload: dict[str, Any] | None = None,
    ) -> None:
        for p in self.pasos:
            if p.get('estado') == 'ahora':
                p['estado'] = 'hecho'
        self.estado = 'esperando_respuesta'
        self.fase_actual = 'Esperando tu respuesta'
        self.detalle_actual = motivo[:200]
        self.motivo_cierre = motivo[:400]
        self.preguntas_pendientes = list(preguntas or [])
        if contexto:
            self.contexto_reanudacion = dict(contexto)
        if respuesta_payload:
            self.respuesta_payload = dict(respuesta_payload)
        self.porcentaje = max(40, min(85, self.porcentaje))
        self._persistir(finalizar=False)

    def cerrar(
        self,
        estado: str,
        *,
        etiqueta: str = '',
        motivo: str = '',
        resumen: str = '',
        verificado_en_bd: bool = False,
        evidencia: str = '',
        respuesta_payload: dict[str, Any] | None = None,
    ) -> None:
        from mecanimovilapp.apps.agente_ia.models import AgenteDuenoTarea

        estados_validos = {
            AgenteDuenoTarea.ESTADO_COMPLETADA,
            AgenteDuenoTarea.ESTADO_PARCIAL,
            AgenteDuenoTarea.ESTADO_FALLIDA,
            AgenteDuenoTarea.ESTADO_CANCELADA,
            AgenteDuenoTarea.ESTADO_ESPERANDO_RESPUESTA,
        }
        estado_norm = estado if estado in estados_validos else AgenteDuenoTarea.ESTADO_COMPLETADA
        for p in self.pasos:
            if p.get('estado') == 'ahora':
                p['estado'] = 'error' if estado_norm == AgenteDuenoTarea.ESTADO_FALLIDA else 'hecho'
        for item in self.plan:
            if item.get('estado') in ('pendiente', 'en_curso'):
                if estado_norm == AgenteDuenoTarea.ESTADO_COMPLETADA:
                    item['estado'] = 'hecho'
                elif estado_norm == AgenteDuenoTarea.ESTADO_FALLIDA and item.get('estado') == 'en_curso':
                    item['estado'] = 'error'

        self.estado = estado_norm
        self.fase_actual = (etiqueta or _etiqueta_estado(estado_norm))[:160]
        self.detalle_actual = motivo[:200]
        self.motivo_cierre = motivo[:1000]
        self.resultado_resumen = resumen[:1000]
        self.verificado_en_bd = bool(verificado_en_bd)
        self.evidencia_verificacion = evidencia[:255]
        if respuesta_payload is not None:
            self.respuesta_payload = dict(respuesta_payload)
        self.porcentaje = 100 if estado_norm in (
            AgenteDuenoTarea.ESTADO_COMPLETADA,
            AgenteDuenoTarea.ESTADO_CANCELADA,
        ) else (80 if estado_norm == AgenteDuenoTarea.ESTADO_PARCIAL else self.porcentaje)

        es_final = estado_norm != AgenteDuenoTarea.ESTADO_ESPERANDO_RESPUESTA
        self._persistir(finalizar=es_final)

        if es_final and self.tarea is not None:
            duracion = (timezone.now() - self._iniciado_en).total_seconds()
            if self.en_segundo_plano or duracion >= _UMBRAL_NOTIFICACION_SEG:
                self._notificar_cierre()

    def _notificar_cierre(self) -> None:
        if self.tarea is None or self.tarea.notificado_en is not None:
            return
        try:
            from mecanimovilapp.apps.agente_ia.services.notificaciones import notificar_tarea_agente_dueno

            notificar_tarea_agente_dueno(taller_id=self.taller_id, tarea=self.tarea)
            self.tarea.notificado_en = timezone.now()
            self.tarea.save(update_fields=['notificado_en'])
        except Exception:
            logger.debug('No se pudo notificar cierre de tarea=%s', self.tarea.id, exc_info=True)

    def completar(self, etiqueta: str = 'Respuesta lista') -> None:
        """Compatibilidad hacia atrás con PR #57."""
        self.cerrar('completada', etiqueta=etiqueta)

    def exportar_pasos(self) -> list[dict[str, str]]:
        return [
            {
                'id': str(p.get('id') or ''),
                'texto': str(p.get('texto') or ''),
                'detalle': str(p.get('detalle') or ''),
                'agente': str(p.get('agente') or ''),
                'herramienta': str(p.get('herramienta') or ''),
                'estado': str(p.get('estado') or 'hecho') if p.get('estado') != 'ahora' else 'hecho',
            }
            for p in self.pasos
            if p.get('texto')
        ]

    def exportar_tarea(self) -> dict[str, Any]:
        # Tiempo activo de este turno; no incluye la espera de una respuesta del dueño.
        data = self.tarea.serializar_resumen() if self.tarea is not None else self._construir_payload(incluir_respuesta=False)
        data['duracion_segundos'] = round(max(0.0, (timezone.now() - self._iniciado_en).total_seconds()), 1)
        return data


def obtener_progreso(taller_id: int, run_id: str | None) -> dict[str, Any]:
    rid = normalizar_run_id(run_id)
    if not rid:
        return {
            'run_id': '',
            'estado': 'no_encontrado',
            'estado_etiqueta': 'No encontrado',
            'fase_actual': '',
            'detalle_actual': '',
            'plan': [],
            'pasos': [],
            'porcentaje': 0,
        }
    data = cache.get(_clave_cache(int(taller_id), rid))
    if isinstance(data, dict):
        return data

    # Fallback persistido en BD: nunca se pierde si expiró caché o el usuario volvió después.
    from mecanimovilapp.apps.agente_ia.models import AgenteDuenoTarea

    tarea = AgenteDuenoTarea.objects.filter(taller_id=int(taller_id), run_id=rid).order_by('-actualizado_en').first()
    if tarea is not None:
        detalle = tarea.serializar_detalle()
        detalle['tarea_id'] = tarea.id
        return detalle

    return {
        'run_id': rid,
        'estado': 'pendiente',
        'estado_etiqueta': 'Pendiente',
        'fase_actual': 'Iniciando análisis',
        'detalle_actual': '',
        'plan': [],
        'pasos': [],
        'porcentaje': 8,
    }
