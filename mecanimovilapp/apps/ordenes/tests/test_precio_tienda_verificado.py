"""Precio de tienda verificado contra la ficha y cantidad por formato de venta."""
from unittest.mock import patch
from django.test import SimpleTestCase

from mecanimovilapp.apps.ordenes.services.asistente_cotizacion import precio_tienda_verificado as ptv
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.validar_linea_cotizacion import validar_repuesto


def ficha(titulo, precio, extra='', tachado=None):
    dele = f'<del><span class="woocommerce-Price-amount">{tachado}</span></del>' if tachado else ''
    return f'''<html><head><title>{titulo}</title>
<script type="application/ld+json">{{"@type":"Product","name":"{titulo}","offers":{{"@type":"Offer","price":"{precio}","priceCurrency":"CLP"}}}}</script>
</head><body><h1>{titulo}</h1>{dele}<p class="price"><ins><span class="woocommerce-Price-amount">{precio}</span></ins></p>{extra}</body></html>'''


LISTADO = '''<html><head><title>Aceites</title>
<script type="application/ld+json">{"@type":"ItemList","itemListElement":[{"@type":"Product","name":"Aceite A 1L","offers":{"price":"9990"}},{"@type":"Product","name":"Aceite B 4L","offers":{"price":"39990"}}]}</script>
</head><body><div>$9.990</div><div>$39.990</div></body></html>'''


def linea(**kw):
    base = {
        'id': 'r1', 'nombre': 'Fluido pedido', 'cantidad': 4, 'precio_unitario_clp': 20000,
        'nombre_producto': 'Producto en envase de 4 L', 'url_producto': 'https://tienda.cl/producto/1',
        'fuente_marketplace': 'web',
    }
    base.update(kw)
    return base


class PrecioFichaTests(SimpleTestCase):
    def _norm(self, rep, html, **kw):
        return ptv.normalizar_linea_tienda(rep, leer_html=lambda u: html, **kw)

    def test_oferta_usa_precio_actual_no_tachado(self):
        html = ficha('Producto en envase de 4 L', '35990', tachado='42990')
        out = self._norm(linea(precio_unitario_clp=35990), html)
        self.assertEqual(out['precio_tienda_clp'], 35990)
        self.assertTrue(out['precio_tienda_verificado'])

    def test_precio_normal(self):
        out = self._norm(linea(precio_unitario_clp=42990), ficha('Producto en envase de 4 L', '42990'))
        self.assertEqual(out['precio_tienda_clp'], 42990)

    def test_cuotas_no_son_el_precio(self):
        html = ficha('Producto en envase de 4 L', '42990', extra='<p>6 cuotas de $7.165</p>')
        out = self._norm(linea(precio_unitario_clp=42990), html)
        self.assertEqual(out['precio_tienda_clp'], 42990)

    def test_precio_por_litro_en_la_pagina_no_reemplaza_el_del_envase(self):
        html = ficha('Producto en envase de 4 L', '42990', extra='<p>$10.748 por litro</p>')
        out = self._norm(linea(precio_unitario_clp=42990), html)
        self.assertEqual(out['precio_tienda_clp'], 42990)

    def test_separador_de_miles(self):
        html = ficha('Producto', '10.990').replace('"price":"10.990"', '"price":"10990"')
        out = self._norm(linea(nombre_producto='Producto', precio_unitario_clp=10990), html)
        self.assertEqual(out['precio_tienda_clp'], 10990)

    def test_varios_productos_toma_el_de_la_ficha(self):
        html = ficha('Producto en envase de 4 L', '42990', extra='<div class="relacionados"><span>$5.990</span><span>$99.990</span></div>')
        out = self._norm(linea(precio_unitario_clp=42990), html)
        self.assertEqual(out['precio_tienda_clp'], 42990)

    def test_ficha_sin_precio_queda_por_confirmar(self):
        html = '<html><head><title>Producto</title></head><body><h1>Producto</h1><p>Consultar precio</p></body></html>'
        out = self._norm(linea(), html)
        self.assertFalse(out['precio_tienda_verificado'])
        self.assertTrue(out['precio_por_confirmar'])

    def test_enlace_a_categoria_queda_por_confirmar(self):
        out = self._norm(linea(url_producto='https://tienda.cl/categoria/liquidos'), LISTADO)
        self.assertFalse(out['precio_tienda_verificado'])
        self.assertTrue(out['precio_por_confirmar'])
        self.assertIn('categoría', ' '.join(out['motivos_por_confirmar']))

    def test_precio_guardado_distinto_de_la_ficha_queda_por_confirmar(self):
        out = self._norm(linea(precio_unitario_clp=12345, nombre_producto='Producto'), ficha('Producto', '42990'))
        self.assertEqual(out['precio_tienda_clp'], 42990)
        self.assertTrue(out['precio_por_confirmar'])

    def test_edicion_del_taller_se_respeta(self):
        rep = linea(editado_por_taller=True, precio_unitario_clp=15000)
        out = self._norm(dict(rep), ficha('Producto en envase de 4 L', '42990'))
        self.assertEqual(out, rep)


class CantidadFormatoTests(SimpleTestCase):
    def test_5_litros_con_formatos_de_4_y_1(self):
        combo = ptv.combinacion_envases(5, [
            {'litros': 4, 'precio': 40000},
            {'litros': 1, 'precio': 12000},
        ])
        self.assertEqual(sorted(e['litros'] for e in combo), [1, 4])
        solo4 = ptv.combinacion_envases(5, [{'litros': 4, 'precio': 40000}])
        self.assertEqual(len(solo4), 2)
        solo1 = ptv.combinacion_envases(5, [{'litros': 1, 'precio': 12000}])
        self.assertEqual(len(solo1), 5)

    def test_linea_con_5_litros_respaldados_usa_envases(self):
        rep = linea(litros_requeridos=5, litros_requeridos_origen='taller', candidatos_envase=[
            {'nombre_producto': 'Producto 1 L', 'precio_clp': 12000, 'url': 'https://tienda.cl/producto/2', 'precio_tienda_verificado': True},
        ], precio_unitario_clp=40000)
        out = ptv.normalizar_linea_tienda(rep, leer_html=lambda u: ficha('Producto en envase de 4 L', '40000'))
        self.assertEqual(sorted(e['litros'] for e in out['envases']), [1, 4])
        self.assertEqual(out['cantidad'], 2)
        self.assertEqual(out['litros_requeridos'], 5)

    def test_especificacion_sin_respaldo_queda_por_confirmar(self):
        rep = linea(cantidad=4)  # cantidad estimada por el modelo, sin respaldo
        out = ptv.normalizar_linea_tienda(rep, pedido='Cambio de aceite y filtro', leer_html=lambda u: ficha('Producto en envase de 4 L', '40000'))
        self.assertEqual(out['cantidad'], 1)
        self.assertTrue(out['precio_por_confirmar'])
        self.assertIn('sin respaldo', ' '.join(out['motivos_por_confirmar']))

    def test_litros_escritos_en_el_pedido_son_respaldo(self):
        rep = linea(nombre='Fluido pedido')
        litros, origen = ptv.litros_requeridos_con_respaldo(rep, 'Necesito 5 litros de fluido pedido')
        self.assertEqual((litros, origen), (5.0, 'pedido'))


class CasoCapturaTests(SimpleTestCase):
    """Reproduce el recorrido de la captura: envase de 4 L, 4 unidades, margen no aplicado."""

    def test_precio_de_la_ficha_no_se_divide_y_la_respuesta_no_lo_vuelve_a_dividir(self):
        titulo = 'Producto en envase de 4 L'
        rep = linea(nombre='Aceite de motor', cantidad=4, precio_unitario_clp=4464, nombre_producto=titulo)
        guardado = ptv.normalizar_linea_tienda(rep, leer_html=lambda u: ficha(titulo, '4464').replace('"price":"4464"', '"price":"4464"'))
        self.assertEqual(guardado['precio_tienda_clp'], 4464)
        api = dict(guardado)
        api.update(validar_repuesto(api))
        self.assertEqual(api['precio_unitario_clp'], 4464)
        # Sin litros con respaldo: 1 envase, por confirmar (no 4 unidades a $279).
        self.assertEqual(api['cantidad'], 1)
        self.assertTrue(api['precio_por_confirmar'])

    def test_margen_una_sola_vez(self):
        titulo = 'Producto en envase de 4 L'
        rep = linea(nombre='Aceite de motor', precio_unitario_clp=40000, nombre_producto=titulo)
        uno = ptv.normalizar_linea_tienda(dict(rep), margen_pct=30, leer_html=lambda u: ficha(titulo, '40000'))
        dos = ptv.normalizar_linea_tienda(dict(uno), margen_pct=30, leer_html=lambda u: ficha(titulo, '40000'))
        self.assertEqual(uno['precio_unitario_clp'], 52000)
        self.assertEqual(dos['precio_unitario_clp'], 52000)
        self.assertEqual(dos['costo_estimado_clp'], 40000)
