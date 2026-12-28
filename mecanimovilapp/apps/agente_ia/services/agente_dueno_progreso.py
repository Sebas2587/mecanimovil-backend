"""Estado vivo de razonamiento y ejecución del Agente del taller (por run_id y tenant)."""
from __future__ import annotations

import logging
import re
from typing import Any

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

_TTL_SEGUNDOS = 180
_RUN_ID_RE = re.compile(r'^[A-Za-z0-9_\-:.]{4,80}$')


def _clave_cache(taller_id: int, run_id: str) -> str:
    return f'agente_dueno:progreso:{taller_id}:{run_id}'


def normalizar_run_id(run_id: Any) -> str:
    raw = str(run_id or '').strip()
    if not raw or not _RUN_ID_RE.match(raw):
        return ''
    return raw


class ProgresoEjecucion:
    """Registra y publica en caché las fases reales de una ejecución del agente."""

    def __init__(self, taller_id: int, run_id: str | None = None):
        self.taller_id = int(taller_id)
        self.run_id = normalizar_run_id(run_id)
        self.pasos: list[dict[str, str]] = []
        self.estado: str = 'en_curso'
        self.fase_actual: str = 'Analizando tu solicitud'
        self.detalle_actual: str = ''
        self.porcentaje: int = 10

    def _persistir(self) -> None:
        if not self.run_id:
            return
        payload = {
            'run_id': self.run_id,
            'estado': self.estado,
            'fase_actual': self.fase_actual,
            'detalle_actual': self.detalle_actual,
            'pasos': list(self.pasos[-12:]),
            'porcentaje': self.porcentaje,
            'actualizado_en': timezone.now().isoformat(),
        }
        try:
            cache.set(_clave_cache(self.taller_id, self.run_id), payload, _TTL_SEGUNDOS)
        except Exception:
            logger.debug('No se pudo publicar progreso en caché para run_id=%s', self.run_id)

    def avanzar(
        self,
        fase_id: str,
        etiqueta: str,
        *,
        detalle: str = '',
        porcentaje: int | None = None,
    ) -> None:
        for p in self.pasos:
            if p.get('estado') == 'ahora':
                p['estado'] = 'hecho'
        existente = next((p for p in self.pasos if p.get('id') == fase_id), None)
        if existente is not None:
            existente['texto'] = etiqueta[:140]
            existente['detalle'] = detalle[:200]
            existente['estado'] = 'ahora'
        else:
            self.pasos.append({
                'id': fase_id[:40],
                'texto': etiqueta[:140],
                'detalle': detalle[:200],
                'estado': 'ahora',
            })
        self.estado = 'en_curso'
        self.fase_actual = etiqueta[:140]
        self.detalle_actual = detalle[:200]
        if porcentaje is not None:
            self.porcentaje = max(5, min(98, int(porcentaje)))
        else:
            self.porcentaje = min(92, max(self.porcentaje + 14, 15))
        self._persistir()

    def completar(self, etiqueta: str = 'Respuesta lista') -> None:
        for p in self.pasos:
            p['estado'] = 'hecho'
        self.estado = 'completado'
        self.fase_actual = etiqueta[:140]
        self.detalle_actual = ''
        self.porcentaje = 100
        self._persistir()

    def exportar_pasos(self) -> list[dict[str, str]]:
        return [
            {
                'id': str(p.get('id') or ''),
                'texto': str(p.get('texto') or ''),
                'detalle': str(p.get('detalle') or ''),
                'estado': 'hecho',
            }
            for p in self.pasos
            if p.get('texto')
        ]


def obtener_progreso(taller_id: int, run_id: str | None) -> dict[str, Any]:
    rid = normalizar_run_id(run_id)
    if not rid:
        return {
            'run_id': '',
            'estado': 'no_encontrado',
            'fase_actual': '',
            'detalle_actual': '',
            'pasos': [],
            'porcentaje': 0,
        }
    data = cache.get(_clave_cache(int(taller_id), rid))
    if not isinstance(data, dict):
        return {
            'run_id': rid,
            'estado': 'pendiente',
            'fase_actual': 'Iniciando razonamiento del agente',
            'detalle_actual': '',
            'pasos': [],
            'porcentaje': 8,
        }
    return data
