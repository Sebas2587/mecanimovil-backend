"""Cálculo compartido v7: precios con IVA 19% incluido, netos y descuentos.

Reglas:
- Pesos enteros (CLP). El taller ingresa y ve montos con IVA incluido.
- Se guarda sin IVA (OfertaServicio.costo_*_sin_iva, 2 decimales) para que al
  volver a aplicar IVA se recupere exactamente el monto ingresado.
- Descuento por monto o porcentaje, sobre la mano de obra o sobre el total.
- Modos de IVA (iva_modo):
  - 'todo' (por defecto): el IVA 19% se desglosa sobre el total ya descontado;
    neto + IVA = total y repuestos_exentos = 0.
  - 'solo_mano_obra': el IVA 19% aplica solo sobre la mano de obra neta
    (después de su descuento). En este modo el monto ingresado en repuestos es
    el precio final que paga el cliente, sin desglose de IVA (repuestos
    exentos). Si el descuento se aplica sobre el total, se distribuye de forma
    proporcional entre mano de obra y repuestos para preservar que
    neto + IVA + repuestos_exentos == total.
"""
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

IVA = Decimal('0.19')
TIPOS_DESCUENTO = ('ninguno', 'porcentaje', 'monto')
BASES_DESCUENTO = ('mano_obra', 'total')
MODOS_IVA = ('todo', 'solo_mano_obra')


def _dec(valor) -> Decimal:
    try:
        return Decimal(str(valor if valor is not None else 0))
    except (InvalidOperation, ValueError):
        raise ValueError('Monto inválido')


def clp(valor) -> int:
    return int(_dec(valor).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def neto_desde_con_iva(monto_con_iva) -> Decimal:
    """Neto con 2 decimales tal que round(neto * 1,19) == monto ingresado."""
    monto = _dec(monto_con_iva)
    if monto < 0:
        raise ValueError('El monto no puede ser negativo')
    return (monto / (Decimal('1') + IVA)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def con_iva_desde_neto(neto) -> int:
    return clp(_dec(neto) * (Decimal('1') + IVA))


def calcular_total(
    mano_obra_con_iva,
    repuestos_con_iva=0,
    descuento_tipo='ninguno',
    descuento_valor=0,
    descuento_base='total',
    iva_modo='todo',
) -> dict:
    mano = clp(mano_obra_con_iva)
    repuestos = clp(repuestos_con_iva)
    if mano < 0 or repuestos < 0:
        raise ValueError('Los montos no pueden ser negativos')
    tipo = descuento_tipo or 'ninguno'
    base = descuento_base or 'total'
    modo = iva_modo or 'todo'
    if tipo not in TIPOS_DESCUENTO:
        raise ValueError('Tipo de descuento inválido')
    if base not in BASES_DESCUENTO:
        raise ValueError('Base de descuento inválida')
    if modo not in MODOS_IVA:
        raise ValueError('Modo de IVA inválido')
    subtotal = mano + repuestos
    valor = _dec(descuento_valor)
    if valor < 0:
        raise ValueError('El descuento no puede ser negativo')
    base_monto = mano if base == 'mano_obra' else subtotal
    if tipo == 'ninguno' or valor == 0:
        descuento = 0
    elif tipo == 'porcentaje':
        if valor > 100:
            raise ValueError('El porcentaje no puede superar 100')
        descuento = clp(Decimal(base_monto) * valor / Decimal('100'))
    else:
        descuento = clp(valor)
    if descuento > base_monto:
        raise ValueError('El descuento no puede superar el monto al que se aplica')
    total = subtotal - descuento
    if modo == 'solo_mano_obra':
        if descuento == 0 or subtotal == 0:
            desc_mano = 0
            desc_rep = 0
        elif base == 'mano_obra':
            desc_mano = descuento
            desc_rep = 0
        else:
            desc_mano = min(descuento, mano, clp(Decimal(descuento) * Decimal(mano) / Decimal(subtotal)))
            desc_rep = descuento - desc_mano
            if desc_rep > repuestos:
                desc_rep = repuestos
                desc_mano = descuento - desc_rep
        mano_descontada = mano - desc_mano
        repuestos_exentos = repuestos - desc_rep
        neto = clp(Decimal(mano_descontada) / (Decimal('1') + IVA))
        iva = mano_descontada - neto
    else:
        repuestos_exentos = 0
        neto = clp(Decimal(total) / (Decimal('1') + IVA))
        iva = total - neto
    return {
        'mano_obra_con_iva': mano,
        'repuestos_con_iva': repuestos,
        'subtotal_con_iva': subtotal,
        'descuento_tipo': tipo,
        'descuento_valor': str(valor),
        'descuento_base': base,
        'descuento_con_iva': descuento,
        'total_con_iva': total,
        'neto': neto,
        'iva': iva,
        'repuestos_exentos': repuestos_exentos,
        'iva_modo': modo,
        'iva_porcentaje': 19,
    }
