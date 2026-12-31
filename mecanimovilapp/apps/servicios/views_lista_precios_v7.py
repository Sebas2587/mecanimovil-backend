"""Lista de precios v7 del taller, sobre OfertaServicio.

Los montos entran y salen con IVA incluido; se guardan netos en
costo_mano_de_obra_sin_iva y costo_repuestos_sin_iva. Solo administrador
(mandante) o supervisor con permiso «servicios».
"""
from decimal import Decimal

from django.db import transaction
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from mecanimovilapp.apps.usuarios.services.taller_contexto import resolver_contexto_taller
from .calculo_precios_v7 import calcular_total, con_iva_desde_neto, neto_desde_con_iva
from .models import CategoriaServicio, OfertaServicio, Servicio


def _acceso(request):
    taller, miembro, rol = resolver_contexto_taller(request.user)
    if taller is None:
        return None, Response({'detail': 'Tu cuenta no pertenece a un taller.'}, status=status.HTTP_403_FORBIDDEN)
    if rol == 'mandante':
        return taller, None
    if rol == 'supervisor' and miembro is not None and miembro.tiene_permiso('servicios'):
        return taller, None
    return None, Response({'detail': 'Solo el administrador puede ver y editar la lista de precios.'}, status=status.HTTP_403_FORBIDDEN)


def _entero(valor, nombre, minimo=0):
    if valor in (None, ''):
        return None
    try:
        numero = Decimal(str(valor))
    except Exception:
        raise ValueError(f'{nombre} debe ser un monto entero en pesos')
    if numero != numero.to_integral_value():
        raise ValueError(f'{nombre} debe ser un monto entero en pesos')
    numero = int(numero)
    if numero < minimo:
        raise ValueError(f'{nombre} debe ser mayor que cero' if minimo == 1 else f'{nombre} no puede ser negativo')
    return numero


def _repuestos_con_iva(oferta):
    salida = []
    for rep in oferta.repuestos_seleccionados or []:
        if not isinstance(rep, dict):
            continue
        precio = rep.get('precio_con_iva')
        if precio is None and rep.get('precio_sin_iva') is not None:
            precio = con_iva_desde_neto(rep.get('precio_sin_iva'))
        if precio is None and rep.get('precio') is not None:
            precio = con_iva_desde_neto(rep.get('precio'))
        cantidad = int(rep.get('cantidad') or 1)
        salida.append({
            'nombre': rep.get('nombre') or '',
            'cantidad': cantidad,
            'unidad': rep.get('unidad') or '',
            'precio_con_iva': int(precio or 0),
        })
    return salida


def serializar(oferta):
    mano = con_iva_desde_neto(oferta.costo_mano_de_obra_sin_iva or 0)
    repuestos = _repuestos_con_iva(oferta)
    if repuestos:
        total_repuestos = sum(r['precio_con_iva'] * r['cantidad'] for r in repuestos)
    else:
        total_repuestos = con_iva_desde_neto(oferta.costo_repuestos_sin_iva or 0)
    calculo = calcular_total(mano, total_repuestos)
    categoria = ''
    primera = oferta.servicio.categorias.first() if oferta.servicio_id else None
    if primera is not None:
        categoria = primera.nombre
    minutos = oferta.duracion_minima_minutos
    return {
        'id': oferta.id,
        'servicio': oferta.servicio.nombre if oferta.servicio_id else '',
        'categoria': categoria,
        'duracion_minutos': minutos,
        'mano_obra_con_iva': mano,
        'repuestos': repuestos,
        'repuestos_con_iva': total_repuestos,
        'total_con_iva': calculo['total_con_iva'],
        'neto': calculo['neto'],
        'iva': calculo['iva'],
        'activo': bool(oferta.disponible),
    }


def _aplicar(oferta, data, creando=False):
    if 'mano_obra_con_iva' in data or creando:
        mano = _entero(data.get('mano_obra_con_iva'), 'La mano de obra', minimo=0 if not creando else 1)
        if mano is None:
            raise ValueError('Falta la mano de obra')
        oferta.costo_mano_de_obra_sin_iva = neto_desde_con_iva(mano)
    if 'repuestos' in data:
        reps = data.get('repuestos') or []
        if not isinstance(reps, list):
            raise ValueError('Los repuestos deben ser una lista')
        guardados = []
        total = Decimal('0')
        for rep in reps:
            if not isinstance(rep, dict) or not str(rep.get('nombre') or '').strip():
                raise ValueError('Cada repuesto necesita un nombre')
            precio = _entero(rep.get('precio_con_iva'), 'El precio del repuesto', minimo=1)
            if precio is None:
                raise ValueError('Falta el precio de un repuesto')
            cantidad = int(rep.get('cantidad') or 1)
            if cantidad < 1:
                raise ValueError('La cantidad debe ser al menos 1')
            neto = neto_desde_con_iva(precio)
            total += neto * cantidad
            guardados.append({
                'nombre': str(rep.get('nombre')).strip()[:255],
                'cantidad': cantidad,
                'unidad': str(rep.get('unidad') or '')[:40],
                'precio_sin_iva': str(neto),
                'precio_con_iva': precio,
            })
        oferta.repuestos_seleccionados = guardados
        oferta.costo_repuestos_sin_iva = total
        oferta.tipo_servicio = 'con_repuestos' if guardados else 'sin_repuestos'
    if 'duracion_minutos' in data:
        oferta.duracion_minima_minutos = _entero(data.get('duracion_minutos'), 'El tiempo estimado')
    if 'activo' in data:
        oferta.disponible = bool(data.get('activo'))
    if 'servicio' in data and str(data.get('servicio') or '').strip():
        nombre = str(data.get('servicio')).strip()[:255]
        if oferta.servicio_id and oferta.servicio.nombre != nombre:
            servicio = Servicio.objects.filter(nombre__iexact=nombre).first()
            if servicio is None:
                servicio = Servicio.objects.create(nombre=nombre)
            oferta.servicio = servicio


def _categoria(oferta, nombre):
    nombre = str(nombre or '').strip()
    if not nombre or not oferta.servicio_id:
        return
    cat = CategoriaServicio.objects.filter(nombre__iexact=nombre).first()
    if cat is not None:
        oferta.servicio.categorias.add(cat)


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def lista_precios(request):
    taller, error = _acceso(request)
    if error:
        return error
    if request.method == 'GET':
        ofertas = (
            OfertaServicio.objects.filter(taller=taller, tipo_proveedor='taller')
            .select_related('servicio')
            .prefetch_related('servicio__categorias')
            .order_by('servicio__nombre', 'id')
        )
        q = (request.query_params.get('q') or '').strip()
        if q:
            ofertas = ofertas.filter(servicio__nombre__icontains=q)
        return Response({'servicios': [serializar(o) for o in ofertas], 'iva_porcentaje': 19})

    nombre = str(request.data.get('servicio') or '').strip()
    if not nombre:
        return Response({'servicio': ['Escribe el nombre del servicio.']}, status=status.HTTP_400_BAD_REQUEST)
    try:
        with transaction.atomic():
            servicio = Servicio.objects.filter(nombre__iexact=nombre).first()
            if servicio is None:
                servicio = Servicio.objects.create(nombre=nombre)
            oferta = OfertaServicio(
                tipo_proveedor='taller',
                taller=taller,
                servicio=servicio,
                precio_con_repuestos=0,
                precio_sin_repuestos=0,
                disponible=bool(request.data.get('activo', True)),
            )
            _aplicar(oferta, request.data, creando=True)
            oferta.save()
            _categoria(oferta, request.data.get('categoria'))
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(serializar(oferta), status=status.HTTP_201_CREATED)


@api_view(['GET', 'PATCH'])
@permission_classes([permissions.IsAuthenticated])
def detalle_precio(request, oferta_id):
    taller, error = _acceso(request)
    if error:
        return error
    oferta = OfertaServicio.objects.filter(pk=oferta_id, taller=taller, tipo_proveedor='taller').select_related('servicio').first()
    if oferta is None:
        return Response({'detail': 'No encontramos ese servicio en tu lista.'}, status=status.HTTP_404_NOT_FOUND)
    if request.method == 'PATCH':
        try:
            with transaction.atomic():
                _aplicar(oferta, request.data)
                oferta.save()
                if 'categoria' in request.data:
                    _categoria(oferta, request.data.get('categoria'))
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(serializar(oferta))


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def calcular(request):
    taller, error = _acceso(request)
    if error:
        return error
    try:
        resultado = calcular_total(
            request.data.get('mano_obra_con_iva') or 0,
            request.data.get('repuestos_con_iva') or 0,
            request.data.get('descuento_tipo') or 'ninguno',
            request.data.get('descuento_valor') or 0,
            request.data.get('descuento_base') or 'total',
        )
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(resultado)
