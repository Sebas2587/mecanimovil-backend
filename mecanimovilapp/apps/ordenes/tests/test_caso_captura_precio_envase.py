"""Reproduce la captura: envase de 4 L, 4 unidades, precio unitario $279."""
from django.test import SimpleTestCase

from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos import (
    precio_unitario_desde_envase,
)
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.validar_linea_cotizacion import validar_repuesto

try:
    from mecanimovilapp.apps.ordenes.services.asistente_cotizacion import precio_tienda_verificado as ptv
except ImportError:  # main todavía no verifica el precio contra la ficha
    ptv = None


def _ficha(url):
    return (
        '<html><head><title>Aceite motor 4 L</title>'
        '<script type="application/ld+json">{"@type":"Product","name":"Aceite motor 4 L",'
        '"offers":{"@type":"Offer","price":"4464","priceCurrency":"CLP"}}</script>'
        '</head><body><h1>Aceite motor 4 L</h1>'
        '<p class="price"><span class="woocommerce-Price-amount">4464</span></p></body></html>'
    )


class CasoCapturaMainTests(SimpleTestCase):
    def test_precio_del_envase_llega_entero_a_la_pantalla(self):
        titulo = 'Aceite motor 4 L'
        guardado, _ = precio_unitario_desde_envase('Aceite de motor', 4464, titulo)
        rep = {
            'id': 'r1', 'nombre': 'Aceite de motor', 'cantidad': 4,
            'precio_unitario_clp': guardado, 'nombre_producto': titulo,
            'url_producto': 'https://tienda.example/producto/aceite-4l', 'fuente_marketplace': 'web',
        }
        if ptv is not None:
            rep = ptv.normalizar_linea_tienda(
                rep, pedido='Cambio de aceite, motor y filtro de aceite', leer_html=_ficha,
            )
        out = dict(rep)
        out.update(validar_repuesto(dict(rep)))
        # El precio de la ficha es el del envase: no se divide por litros.
        self.assertEqual(out['precio_unitario_clp'], 4464)
        # Sin litros con respaldo no se cobran 4 unidades.
        self.assertNotEqual(out['cantidad'], 4)
