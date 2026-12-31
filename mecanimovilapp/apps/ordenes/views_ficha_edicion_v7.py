"""v7 parte 4: ficha del vehículo e edición manual de la cotización.

- Reutiliza CotizacionCanal, Vehiculo y el cálculo compartido de la parte 3
  (servicios.calculo_precios_v7). No cambia la lógica publicada del cotizador.
- Montos en pesos enteros con IVA incluido, como los ve el taller.
- Solo administrador (mandante) o supervisor con permiso de servicios.
"""
import uuid
from decimal import Decimal

from django.db import transaction
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from mecanimovilapp.apps.ordenes.models import CotizacionCanal
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.mano_obra_lineas import (
    _lineas_crudas,
    monto_linea_mo,
    resolver_mano_obra_lineas,
)
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.revision_sugerencias import (
    linea_cuenta_en_total,
)
from mecanimovilapp.apps.servicios.calculo_precios_v7 import MODOS_IVA, calcular_total
from mecanimovilapp.apps.servicios.views_lista_precios_v7 import _acceso

MAX_ITEMS = 40


def _patente(valor):
    return ''.join(ch for ch in str(valor or '').upper() if ch.isalnum())


def _entero_obligatorio(valor, nombre, minimo=0):
    if valor is None or isinstance(valor, bool) or (isinstance(valor, str) and not valor.strip()):
        raise ValueError(f'Falta {nombre}.')
    try:
        d = Decimal(str(valor))
    except Exception:
        raise ValueError(f'{nombre} inválido.')
    if d != d.to_integral_value():
        raise ValueError(f'{nombre} debe ser un monto entero en pesos.')
    n = int(d)
    if n < minimo:
        raise ValueError(f'{nombre} debe ser mayor que cero.' if minimo > 0 else f'{nombre} no puede ser negativo.')
    return n


def _es_sugerencia_oculta(lin):
    return str(lin.get('origen') or '') == 'sugerencia' and not linea_cuenta_en_total(lin)


def _mano_obra(cot):
    lineas = _lineas_crudas(cot) or resolver_mano_obra_lineas(cot, backfill=False)
    salida = []
    for i, lin in enumerate(lineas):
        if _es_sugerencia_oculta(lin):
            continue
        monto = monto_linea_mo(lin)
        if monto <= 0:
            continue
        cantidad = max(1, int(lin.get('cantidad_v7') or 1))
        unitario = int(lin.get('precio_unitario_v7') or 0) or monto // cantidad
        salida.append({
            'id': str(lin.get('id') or f'mo-{i}'),
            'tipo': 'mano_obra',
            'nombre': str(lin.get('nombre') or 'Mano de obra'),
            'cantidad': cantidad,
            'precio_unitario_con_iva': unitario,
            'subtotal_con_iva': monto,
        })
    if not salida and int(cot.mano_obra_clp or 0) > 0:
        monto = int(cot.mano_obra_clp)
        salida.append({'id': 'mo-total', 'tipo': 'mano_obra', 'nombre': cot.servicio_nombre or 'Mano de obra', 'cantidad': 1, 'precio_unitario_con_iva': monto, 'subtotal_con_iva': monto})
    return salida


def _repuestos(cot):
    salida = []
    for i, rep in enumerate(cot.repuestos or []):
        if not isinstance(rep, dict) or not linea_cuenta_en_total(rep):
            continue
        cantidad = max(1, int(rep.get('cantidad') or 1))
        unitario = int(rep.get('precio_unitario_clp') or 0)
        salida.append({
            'id': str(rep.get('id') or f'rep-{i}'),
            'tipo': 'repuesto',
            'nombre': str(rep.get('nombre') or 'Repuesto'),
            'cantidad': cantidad,
            'unidad': str(rep.get('unidad') or ''),
            'precio_unitario_con_iva': unitario,
            'subtotal_con_iva': cantidad * unitario,
        })
    return salida


def _iva_modo(cot):
    modo = (getattr(cot, 'iva_modo', None) or 'todo').strip()
    return modo if modo in MODOS_IVA else 'todo'


def _iva_modo_entrada(valor):
    modo = str(valor or 'todo').strip()
    if modo not in MODOS_IVA:
        raise ValueError('Modo de IVA inválido.')
    return modo


def _calculo(mano, repuestos, tipo, valor, base, iva_modo='todo'):
    mano_total = sum(i['subtotal_con_iva'] for i in mano)
    rep_total = sum(i['subtotal_con_iva'] for i in repuestos)
    tipo_calc = tipo if tipo in ('monto', 'porcentaje') else 'ninguno'
    r = calcular_total(
        mano_total,
        rep_total,
        tipo_calc,
        valor or 0,
        base if base in ('mano_obra', 'total') else 'mano_obra',
        iva_modo=iva_modo if iva_modo in MODOS_IVA else 'todo',
    )
    return {
        'mano_obra_con_iva': mano_total,
        'repuestos_con_iva': rep_total,
        'subtotal_con_iva': r['subtotal_con_iva'],
        'descuento_con_iva': r['descuento_con_iva'],
        'total_con_iva': r['total_con_iva'],
        'neto': r['neto'],
        'iva': r['iva'],
        'repuestos_exentos': r['repuestos_exentos'],
        'iva_modo': r['iva_modo'],
    }


def _descuento(cot):
    tipo = (cot.descuento_tipo or '').strip()
    valor = Decimal(cot.descuento_valor or 0)
    return {
        'tipo': tipo if tipo in ('monto', 'porcentaje') else 'ninguno',
        'valor': str(int(valor)) if valor == valor.to_integral_value() else str(valor),
        'base': cot.descuento_alcance if cot.descuento_alcance in ('mano_obra', 'total') else 'mano_obra',
    }


def _comentario(cot):
    return ((cot.metadata or {}).get('comentario_taller_v7') or '') if isinstance(cot.metadata, dict) else ''


def _edicion(cot):
    mano = _mano_obra(cot)
    reps = _repuestos(cot)
    d = _descuento(cot)
    modo = _iva_modo(cot)
    return {
        'id': cot.id,
        'numero': cot.numero_publico or str(cot.id),
        'estado': cot.estado,
        'editable': cot.estado == 'borrador',
        'vehiculo': {
            'patente': cot.vehiculo_patente or '',
            'marca': cot.vehiculo_marca or '',
            'modelo': cot.vehiculo_modelo or '',
            'anio': cot.vehiculo_anio,
        },
        'mano_obra': mano,
        'repuestos': reps,
        'descuento': d,
        'iva_modo': modo,
        'comentario': _comentario(cot),
        'calculo': _calculo(mano, reps, d['tipo'], d['valor'], d['base'], modo),
        'total_guardado': int(cot.total_clp or 0),
        'aprobacion_parcial': (cot.metadata or {}).get('aprobacion_parcial_v7') if isinstance(cot.metadata, dict) else None,
    }


def _items_entrada(lista, tipo):
    if not isinstance(lista, list):
        raise ValueError('Ítems inválidos.')
    salida = []
    vistos = set()
    for raw in lista[:MAX_ITEMS]:
        if not isinstance(raw, dict):
            raise ValueError('Ítem inválido.')
        nombre = str(raw.get('nombre') or '').strip()[:200]
        if not nombre:
            raise ValueError('Falta el nombre de un ítem.')
        clave = nombre.lower()
        if clave in vistos:
            raise ValueError(f'«{nombre}» está repetido.')
        vistos.add(clave)
        cantidad = _entero_obligatorio(raw.get('cantidad', 1), f'la cantidad de «{nombre}»', minimo=1)
        precio = _entero_obligatorio(raw.get('precio_unitario_con_iva'), f'el precio de «{nombre}»', minimo=1)
        salida.append({
            'id': str(raw.get('id') or ''),
            'nombre': nombre,
            'cantidad': cantidad,
            'precio_unitario_con_iva': precio,
            'subtotal_con_iva': cantidad * precio,
        })
    return salida


def _descuento_entrada(nd):
    nd = nd or {}
    tipo = str(nd.get('tipo') or 'ninguno')
    if tipo not in ('ninguno', 'monto', 'porcentaje'):
        raise ValueError('Tipo de descuento inválido.')
    base = str(nd.get('base') or 'mano_obra')
    if base not in ('mano_obra', 'total'):
        raise ValueError('Base de descuento inválida.')
    valor = '0' if tipo == 'ninguno' else str(_entero_obligatorio(nd.get('valor'), 'el descuento', minimo=1))
    if tipo == 'porcentaje' and int(valor) > 100:
        raise ValueError('El porcentaje no puede superar 100.')
    return {'tipo': tipo, 'valor': valor, 'base': base}


def _cotizacion(request, pk):
    taller, error = _acceso(request)
    if error:
        return None, error
    cot = CotizacionCanal.objects.filter(pk=pk, taller=taller).first()
    if cot is None:
        return None, Response({'detail': 'Cotización no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
    return cot, None


@api_view(['GET', 'PATCH'])
@permission_classes([permissions.IsAuthenticated])
def edicion_cotizacion_v7(request, pk):
    cot, error = _cotizacion(request, pk)
    if error:
        return error
    if request.method == 'GET':
        return Response(_edicion(cot))
    if cot.estado != 'borrador':
        return Response({'detail': 'Solo se puede editar una cotización en borrador.'}, status=status.HTTP_409_CONFLICT)
    data = request.data or {}
    try:
        mano = _items_entrada(data.get('mano_obra'), 'mano_obra') if 'mano_obra' in data else None
        reps = _items_entrada(data.get('repuestos'), 'repuesto') if 'repuestos' in data else None
        d = _descuento_entrada(data.get('descuento')) if 'descuento' in data else _descuento(cot)
        modo = _iva_modo_entrada(data.get('iva_modo')) if 'iva_modo' in data else _iva_modo(cot)
        mano_final = mano if mano is not None else _mano_obra(cot)
        reps_final = reps if reps is not None else _repuestos(cot)
        if not mano_final and not reps_final:
            raise ValueError('La cotización debe tener al menos un ítem.')
        calc = _calculo(mano_final, reps_final, d['tipo'], d['valor'], d['base'], modo)
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        meta = dict(cot.metadata or {})
        if mano is not None:
            previas = {str(l.get('id') or ''): l for l in _lineas_crudas(cot)}
            nuevas = []
            for it in mano:
                fila = dict(previas.get(it['id']) or {})
                fila.update({
                    'id': it['id'] or f'mo-{uuid.uuid4().hex[:10]}',
                    'nombre': it['nombre'],
                    'monto_clp': it['subtotal_con_iva'],
                    'cantidad_v7': it['cantidad'],
                    'precio_unitario_v7': it['precio_unitario_con_iva'],
                    'editado_por_taller': True,
                })
                nuevas.append(fila)
            ocultas = [l for l in _lineas_crudas(cot) if _es_sugerencia_oculta(l)]
            meta['servicios_lineas'] = nuevas + ocultas
            cot.mano_obra_clp = sum(i['subtotal_con_iva'] for i in mano)
        if reps is not None:
            previos = {str(r.get('id') or ''): r for r in (cot.repuestos or []) if isinstance(r, dict)}
            nuevos = []
            for it in reps:
                fila = dict(previos.get(it['id']) or {})
                fila.update({'nombre': it['nombre'], 'cantidad': it['cantidad'], 'precio_unitario_clp': it['precio_unitario_con_iva']})
                if it['id']:
                    fila['id'] = it['id']
                nuevos.append(fila)
            ocultos = [r for r in (cot.repuestos or []) if isinstance(r, dict) and not linea_cuenta_en_total(r)]
            cot.repuestos = nuevos + ocultos
            cot.costo_repuestos_clp = sum(i['subtotal_con_iva'] for i in reps)
        if 'comentario' in data:
            meta['comentario_taller_v7'] = str(data.get('comentario') or '')[:1000]
        cot.metadata = meta
        cot.descuento_tipo = '' if d['tipo'] == 'ninguno' else d['tipo']
        cot.descuento_alcance = d['base']
        cot.descuento_valor = Decimal(d['valor'])
        cot.descuento_clp = calc['descuento_con_iva']
        cot.iva_modo = modo
        cot.total_clp = calc['total_con_iva']
        cot.save()
    return Response(_edicion(cot))


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def calcular_edicion_v7(request, pk):
    """Recalcula en vivo sin guardar, con el mismo cálculo que usa el guardado."""
    cot, error = _cotizacion(request, pk)
    if error:
        return error
    data = request.data or {}
    try:
        mano = _items_entrada(data.get('mano_obra'), 'mano_obra') if 'mano_obra' in data else _mano_obra(cot)
        reps = _items_entrada(data.get('repuestos'), 'repuesto') if 'repuestos' in data else _repuestos(cot)
        d = _descuento_entrada(data.get('descuento')) if 'descuento' in data else _descuento(cot)
        modo = _iva_modo_entrada(data.get('iva_modo')) if 'iva_modo' in data else _iva_modo(cot)
        calc = _calculo(mano, reps, d['tipo'], d['valor'], d['base'], modo)
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(calc)


def _resumen_cotizacion(cot):
    return {
        'tipo': 'cotizacion',
        'id': cot.id,
        'numero': cot.numero_publico or str(cot.id),
        'fecha': cot.creado_en.isoformat() if cot.creado_en else None,
        'titulo': cot.servicio_nombre or 'Cotización',
        'estado': cot.estado,
        'total_con_iva': int(cot.total_clp or 0),
        'editable': cot.estado == 'borrador',
    }


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def ficha_vehiculo_v7(request):
    from mecanimovilapp.apps.vehiculos.models import Vehiculo

    taller, error = _acceso(request)
    if error:
        return error
    patente = _patente(request.query_params.get('patente'))
    if not patente:
        return Response({'detail': 'Falta la patente.'}, status=status.HTTP_400_BAD_REQUEST)
    cots = [
        c for c in CotizacionCanal.objects.filter(taller=taller).exclude(vehiculo_patente='').order_by('-creado_en')
        if _patente(c.vehiculo_patente) == patente
    ]
    if not cots:
        return Response({'detail': 'Este vehículo no tiene cotizaciones en tu taller.'}, status=status.HTTP_404_NOT_FOUND)
    ultima = cots[0]
    con_modelo = next((c for c in cots if c.vehiculo_modelo or c.vehiculo_marca), ultima)
    veh = Vehiculo.objects.filter(patente__iexact=patente).select_related('marca', 'modelo').first()
    if veh is None:
        veh = next((v for v in Vehiculo.objects.select_related('marca', 'modelo') if _patente(v.patente) == patente), None)
    cliente = None
    ultima = next((c for c in cots if c.cliente_nombre or c.cliente_telefono), ultima)
    if ultima.cliente_nombre or ultima.cliente_telefono:
        cliente = {'nombre': ultima.cliente_nombre or '', 'telefono': ultima.cliente_telefono or ''}
    combustible = ''
    if veh is not None and hasattr(veh, 'get_tipo_motor_display'):
        combustible = veh.get_tipo_motor_display() or ''
    combustible = combustible or con_modelo.tipo_motor_label or ''
    return Response({
        'patente': patente,
        'marca': ((veh.marca.nombre if veh is not None and veh.marca_id else '') or con_modelo.vehiculo_marca or ''),
        'modelo': ((veh.modelo.nombre if veh is not None and veh.modelo_id else '') or con_modelo.vehiculo_modelo or ''),
        'anio': (veh.year if veh is not None else None) or con_modelo.vehiculo_anio,
        'cilindrada': ((veh.cilindraje if veh is not None else '') or con_modelo.vehiculo_cilindraje or ''),
        'motor': (veh.numero_motor if veh is not None else '') or '',
        'combustible': combustible,
        'vin': ((veh.vin if veh is not None else '') or con_modelo.vehiculo_vin or ''),
        'kilometraje': veh.kilometraje if veh is not None else None,
        'kilometraje_editable': veh is not None,
        'cliente': cliente,
        'historial': [_resumen_cotizacion(c) for c in cots],
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def detalle_historial_v7(request, pk):
    cot, error = _cotizacion(request, pk)
    if error:
        return error
    data = _edicion(cot)
    data['fecha'] = cot.creado_en.isoformat() if cot.creado_en else None
    data['titulo'] = cot.servicio_nombre or 'Cotización'
    return Response(data)


@api_view(['PATCH'])
@permission_classes([permissions.IsAuthenticated])
def kilometraje_ficha_v7(request):
    """Actualiza Vehiculo.kilometraje (campo existente, sin migración)."""
    from mecanimovilapp.apps.vehiculos.models import Vehiculo

    taller, error = _acceso(request)
    if error:
        return error
    patente = _patente(request.query_params.get('patente') or (request.data or {}).get('patente'))
    if not patente:
        return Response({'detail': 'Falta la patente.'}, status=status.HTTP_400_BAD_REQUEST)
    tiene = any(
        _patente(c.vehiculo_patente) == patente
        for c in CotizacionCanal.objects.filter(taller=taller).exclude(vehiculo_patente='').only('vehiculo_patente')
    )
    if not tiene:
        return Response({'detail': 'Este vehículo no tiene cotizaciones en tu taller.'}, status=status.HTTP_404_NOT_FOUND)
    try:
        km = _entero_obligatorio((request.data or {}).get('kilometraje'), 'el kilometraje', minimo=1)
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    veh = Vehiculo.objects.filter(patente__iexact=patente).first()
    if veh is None:
        veh = next((v for v in Vehiculo.objects.all() if _patente(v.patente) == patente), None)
    if veh is None:
        return Response({'detail': 'Este vehículo no está registrado; no se puede guardar el kilometraje.'}, status=status.HTTP_409_CONFLICT)
    if km > 2000000:
        return Response({'detail': 'Revisa el kilometraje.'}, status=status.HTTP_400_BAD_REQUEST)
    veh.kilometraje = km
    veh.save(update_fields=['kilometraje'])
    return Response({'kilometraje': veh.kilometraje})
