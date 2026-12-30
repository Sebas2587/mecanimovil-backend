"""Recorrido completo: requerimiento del vehículo con fuente, compatibilidad, envases y tienda alternativa."""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch
import json as _json_mod


def _json_txt(x):
    return _json_mod.dumps(x, ensure_ascii=False)

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from mecanimovilapp.apps.ordenes.models import CotizacionCanal
from mecanimovilapp.apps.usuarios.models import Taller
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion import requerimiento_vehiculo as rv

User = get_user_model()
BW = 'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos.'

URL_REQ = 'https://fichas-vehiculo.example/bravo-14-tjet'
URL_REQ2 = 'https://manual-vehiculo.example/bravo'
URL_4L = 'https://tienda-a.example/producto/aceite-5w40-4l'
URL_1L = 'https://tienda-a.example/producto/aceite-5w40-1l'
URL_INDRA = 'https://tienda-bloqueada.example/producto/aceite'
URL_FILTRO = 'https://tienda-a.example/producto/filtro'


def ficha(titulo, precio):
    return (
        '<html><head><title>' + titulo + '</title>'
        '<script type="application/ld+json">{"@type":"Product","name":"' + titulo + '","offers":{"@type":"Offer","price":"' + precio + '","priceCurrency":"CLP"}}<\/script>'
        '</head><body><h1>' + titulo + '</h1><p class="price"><span class="woocommerce-Price-amount">$' + precio + '</span></p></body></html>'
    )


REQ_OK = '<html><head><title>Fiat Bravo 1.4 T-Jet</title></head><body><p>Fiat Bravo 1.4 T-Jet. Capacidad de aceite con filtro: 5 litros. Viscosidad 5W-40.</p></body></html>'
REQ_OTRO = '<html><head><title>Fiat Bravo 1.4 T-Jet manual</title></head><body><p>Fiat Bravo 1.4 T-Jet. Capacidad de aceite con filtro: 4,2 litros. Viscosidad 5W-40.</p></body></html>'
REQ_SIN_VEHICULO = '<html><body><p>Guía general de lubricantes. Capacidad 4 litros.</p></body></html>'


class RecorridoRequerimientoTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='u_req', email='req@test.com', password='x')
        self.taller = Taller.objects.create(
            usuario=self.user, nombre='Taller Req', telefono='+56911111111',
            estado_verificacion='aprobado', margen_ganancia_pct=Decimal('30.00'),
        )

    def _cot(self, reps):
        return CotizacionCanal.objects.create(
            taller=self.taller, creado_por=self.user, estado='borrador', modalidad='taller',
            vehiculo_marca='FIAT', vehiculo_modelo='BRAVO SPORT TJET', vehiculo_anio=2010,
            vehiculo_cilindraje='1.4', tipo_motor='T-Jet', servicio_nombre='Cambio de aceite, motor y filtro de aceite',
            repuestos=reps, mano_obra_clp=25000, total_clp=0,
            metadata={'busqueda_web_estado': 'pendiente'},
        )

    def _correr(self, cot, hits, paginas, req_resultados):
        from mecanimovilapp.apps.ordenes.tasks import buscar_precios_web_cotizacion_task

        def leer(urls):
            return {u: paginas[u] for u in urls if u in paginas}

        busquedas_req = []
        consultas = []

        def buscar_req(q, **kw):
            if 'capacidad litros' in q or 'referencia compatible' in q:
                busquedas_req.append(q)
                return req_resultados
            consultas.append(q)
            return resultados_tavily

        with patch(BW + 'busqueda_web_habilitada', return_value=True), patch(
            BW + 'buscar_repuestos_web', return_value=hits,
        ), patch(BW + '_leer_html_fichas', side_effect=leer), patch(
            BW + '_tavily_buscar_uno', side_effect=buscar_req,
        ), patch(BW + 'cuota_diaria_disponible', return_value=True):
            buscar_precios_web_cotizacion_task(cot.id)
        cot.refresh_from_db()
        return {r['id']: r for r in cot.repuestos}, busquedas_req

    def _aceite(self, **kw):
        base = {'id': 'rep-aceite', 'nombre': 'Aceite de motor', 'cantidad': 4, 'precio_unitario_clp': 0, 'certeza': 'sin_precio'}
        base.update(kw)
        return base

    def _hit_aceite(self, url=URL_4L, titulo='Aceite motor sintético 5W-40 4 L', precio=40000, alts=None):
        h = {'nombre_buscado': 'Aceite de motor', 'nombre_producto': titulo, 'precio_clp': precio,
             'url': url, 'tienda': 'Tienda A'}
        if alts is not None:
            h['alternativas_busqueda'] = alts
        return {'aceite de motor': h}

    def test_litros_desde_fuente_citada_y_5l_con_4l_mas_1l_de_alternativas_del_flujo(self):
        cot = self._cot([self._aceite()])
        hits = self._hit_aceite(alts=[{'nombre_producto': 'Aceite motor sintético 5W-40 1 L', 'precio_unitario_clp': 11000, 'url': URL_1L, 'tienda': 'Tienda A'}])
        lineas, busq = self._correr(
            cot, hits,
            {URL_4L: ficha('Aceite motor sintético 5W-40 4 L', '40000'), URL_1L: ficha('Aceite motor sintético 5W-40 1 L', '12000'), URL_REQ: REQ_OK},
            [{'url': URL_REQ, 'title': 'Fiat Bravo 1.4 T-Jet'}],
        )
        a = lineas['rep-aceite']
        self.assertEqual(len(busq), 1)
        self.assertEqual(a['litros_requeridos'], 5)
        self.assertEqual(a['litros_requeridos_origen'], 'fuente_web')
        self.assertEqual(a['requerimiento_vehiculo']['fuentes'][0]['url'], URL_REQ)
        self.assertEqual(sorted(e['litros'] for e in a['envases']), [1, 4])
        self.assertEqual(a['cantidad'], 2)
        self.assertEqual(a['precio_unitario_clp'] * a['cantidad'], 67600)

    def test_fuentes_contradictorias_quedan_por_confirmar(self):
        cot = self._cot([self._aceite()])
        lineas, _ = self._correr(
            cot, self._hit_aceite(),
            {URL_4L: ficha('Aceite motor sintético 5W-40 4 L', '40000'), URL_REQ: REQ_OK, URL_REQ2: REQ_OTRO},
            [{'url': URL_REQ, 'title': 'Fiat Bravo'}, {'url': URL_REQ2, 'title': 'Fiat Bravo'}],
        )
        a = lineas['rep-aceite']
        self.assertTrue(a['precio_por_confirmar'])
        self.assertIn('contradicen', ' '.join(a['motivos_por_confirmar']))
        self.assertEqual(a['requerimiento_vehiculo']['litros_encontrados'], [4.2, 5.0])

    def test_sin_fuente_queda_por_confirmar(self):
        cot = self._cot([self._aceite()])
        lineas, _ = self._correr(
            cot, self._hit_aceite(),
            {URL_4L: ficha('Aceite motor sintético 5W-40 4 L', '40000'), URL_REQ: REQ_SIN_VEHICULO},
            [{'url': URL_REQ, 'title': 'Guía'}],
        )
        a = lineas['rep-aceite']
        self.assertEqual(a['cantidad'], 1)
        self.assertTrue(a['precio_por_confirmar'])
        self.assertEqual(a['requerimiento_vehiculo']['estado'], 'sin_fuente')

    def test_producto_que_no_cumple_especificacion_se_descarta(self):
        cot = self._cot([self._aceite()])
        hits = self._hit_aceite(titulo='Aceite motor 10W-40 4 L', alts=[
            {'nombre_producto': 'Aceite motor sintético 5W-40 4 L', 'precio_unitario_clp': 41000, 'url': URL_1L, 'tienda': 'Tienda A'},
        ])
        lineas, _ = self._correr(
            cot, hits,
            {URL_4L: ficha('Aceite motor 10W-40 4 L', '30000'), URL_1L: ficha('Aceite motor sintético 5W-40 4 L', '41000'), URL_REQ: REQ_OK},
            [{'url': URL_REQ, 'title': 'Fiat Bravo 1.4'}],
        )
        a = lineas['rep-aceite']
        self.assertEqual(a['url_producto'], URL_1L)
        self.assertEqual(a['compatibilidad_producto'], 'cumple')
        self.assertEqual(a['precio_tienda_clp'], 41000)

    def test_producto_sin_alternativa_que_cumpla_queda_por_confirmar(self):
        cot = self._cot([self._aceite()])
        lineas, _ = self._correr(
            cot, self._hit_aceite(titulo='Aceite motor 10W-40 4 L'),
            {URL_4L: ficha('Aceite motor 10W-40 4 L', '30000'), URL_REQ: REQ_OK},
            [{'url': URL_REQ, 'title': 'Fiat Bravo 1.4'}],
        )
        a = lineas['rep-aceite']
        self.assertEqual(a['compatibilidad_producto'], 'contradice')
        self.assertTrue(a['precio_por_confirmar'])

    def test_ficha_403_usa_tienda_alternativa_verificable(self):
        cot = self._cot([self._aceite()])
        hits = self._hit_aceite(url=URL_INDRA, alts=[
            {'nombre_producto': 'Aceite motor sintético 5W-40 4 L', 'precio_unitario_clp': 40000, 'url': URL_4L, 'tienda': 'Tienda A'},
        ])
        lineas, _ = self._correr(
            cot, hits,
            {URL_4L: ficha('Aceite motor sintético 5W-40 4 L', '40000'), URL_REQ: REQ_OK},
            [{'url': URL_REQ, 'title': 'Fiat Bravo 1.4'}],
        )
        a = lineas['rep-aceite']
        self.assertEqual(a['url_producto'], URL_4L)
        self.assertTrue(a['precio_tienda_verificado'])
        self.assertEqual(a['precio_tienda_clp'], 40000)

    def test_litros_escritos_por_el_taller_no_se_pisan(self):
        cot = self._cot([self._aceite(
            nombre_producto='Aceite motor sintético 5W-40 4 L', url_producto=URL_4L,
            fuente_marketplace='web', precio_unitario_clp=52000, precio_tienda_clp=40000,
            formato_venta_litros=4, cantidad=1,
        )])
        client = APIClient()
        client.force_authenticate(self.user)
        resp = client.post(
            f'/api/ordenes/cotizaciones-canal/{cot.id}/definir-litros-requeridos/',
            {'repuesto_id': 'rep-aceite', 'litros': 5}, format='json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        cot.refresh_from_db()
        a = cot.repuestos[0]
        self.assertEqual(a['litros_requeridos_origen'], 'taller')
        self.assertEqual(a['cantidad'], 2)
        self.assertEqual(a['precio_unitario_clp'], 52000)
        lineas, _ = self._correr(
            cot, {},
            {URL_4L: ficha('Aceite motor sintético 5W-40 4 L', '40000'), URL_REQ: REQ_OTRO},
            [{'url': URL_REQ, 'title': 'Fiat Bravo 1.4'}],
        )
        a = lineas['rep-aceite']
        self.assertEqual(a['litros_requeridos'], 5)
        self.assertEqual(a['litros_requeridos_origen'], 'taller')

    def test_presupuesto_sin_tiempo_no_busca_y_no_repite(self):
        import time
        meta = {}
        llamadas = []
        rep = self._aceite(nombre_producto='Aceite 4 L')
        c = rv.resolver_requerimientos([rep], vehiculo={'marca': 'Fiat', 'modelo': 'Bravo', 'anio': 2010}, metadata=meta,
                                       buscar=lambda q: llamadas.append(q) or [], leer=lambda u: '',
                                       t_inicio=time.monotonic() - 260)
        self.assertEqual(llamadas, [])
        self.assertEqual(c['omitido'], 'sin_tiempo')
        meta2 = {}
        reps = [self._aceite(nombre_producto='Aceite 4 L'), {'id': 'f', 'nombre': 'Filtro de aceite', 'nombre_producto': 'Filtro'}]
        rv.resolver_requerimientos(reps, vehiculo={'marca': 'Fiat', 'modelo': 'Bravo'}, metadata=meta2,
                                   buscar=lambda q: llamadas.append(q) or [], leer=lambda u: '')
        rv.resolver_requerimientos(reps, vehiculo={'marca': 'Fiat', 'modelo': 'Bravo'}, metadata=meta2,
                                   buscar=lambda q: llamadas.append(q) or [], leer=lambda u: '')
        self.assertEqual(len(llamadas), 1)

    def test_repuesto_sin_litros_con_y_sin_margen(self):
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.precio_tienda_verificado import normalizar_linea_tienda
        from mecanimovilapp.apps.ordenes.services.asistente_cotizacion.validar_linea_cotizacion import validar_repuesto

        base = {'id': 'rep-filtro', 'nombre': 'Filtro de aceite', 'cantidad': 1, 'precio_unitario_clp': 10990,
                'costo_estimado_clp': 10990, 'nombre_producto': 'Filtro de aceite', 'url_producto': URL_FILTRO,
                'fuente_marketplace': 'web'}
        html = ficha('Filtro de aceite', '10990')
        sin = normalizar_linea_tienda(dict(base), leer_html=lambda u: html)
        con = normalizar_linea_tienda(dict(base), margen_pct=30, leer_html=lambda u: html)
        con2 = normalizar_linea_tienda(dict(con), margen_pct=30, leer_html=lambda u: html)
        for linea, esperado in ((sin, 10990), (con, 14287), (con2, 14287)):
            api = dict(linea)
            api.update(validar_repuesto(dict(linea)))
            self.assertEqual(api['precio_unitario_clp'], esperado)
            self.assertEqual(api['cantidad'], 1)

    def _correr_con_busqueda_real(self, cot, resultados_tavily, gemini, paginas, req_resultados):
        """La búsqueda de producto corre de verdad (Tavily y modelo simulados por HTTP)."""
        from unittest.mock import MagicMock
        import json as _json
        from mecanimovilapp.apps.ordenes.tasks import buscar_precios_web_cotizacion_task

        def resp(data):
            m = MagicMock()
            m.status_code = 200
            m.json.return_value = data
            return m

        consultas = []

        def fake_post(url, **kw):
            if url.endswith('/extract'):
                return resp({'results': []})
            if 'tavily.com' in url:
                consultas.append(kw.get('json') or {})
                return resp({'results': resultados_tavily})
            return resp({'candidates': [{'content': {'parts': [{'text': _json.dumps({'resultados': gemini})}]}}]})

        def leer(urls):
            return {u: paginas[u] for u in urls if u in paginas}

        busquedas_req = []
        consultas_producto = []

        def buscar_req(q, **kw):
            if 'capacidad litros' in q or 'referencia compatible' in q:
                busquedas_req.append(q)
                return req_resultados
            consultas_producto.append(q)
            return resultados_tavily

        with patch(BW + 'busqueda_web_habilitada', return_value=True), patch(
            BW + 'tavily_habilitada', return_value=True,
        ), patch(BW + 'requests.post', side_effect=fake_post), patch(
            BW + '_leer_html_fichas', side_effect=leer,
        ), patch(BW + '_tavily_buscar_uno', side_effect=buscar_req), patch(
            BW + 'cuota_diaria_disponible', return_value=True,
        ), patch('django.conf.settings.GEMINI_API_KEY', 'simulada'):
            buscar_precios_web_cotizacion_task(cot.id)
        cot.refresh_from_db()
        return {r['id']: r for r in cot.repuestos}, busquedas_req, consultas + consultas_producto

    def test_alternativas_salen_de_la_busqueda_real_y_5l_es_4l_mas_1l(self):
        cot = self._cot([self._aceite()])
        resultados = [
            {'title': 'Aceite motor sintético 5W-40 4 L', 'url': URL_4L, 'content': 'Aceite motor sintético 5W-40 4 L Fiat Bravo $ 40.000'},
            {'title': 'Aceite motor sintético 5W-40 1 L', 'url': URL_1L, 'content': 'Aceite motor sintético 5W-40 1 L Fiat Bravo $ 12.000'},
        ]
        gemini = [{'nombre_buscado': 'Aceite de motor', 'encontrado': True, 'nombre_producto': 'Aceite motor sintético 5W-40 4 L',
                   'precio_clp': 40000, 'tienda': 'Tienda A', 'url': URL_4L, 'compatibilidad': 'alta'}]
        lineas, busq, consultas = self._correr_con_busqueda_real(
            cot, resultados, gemini,
            {URL_4L: ficha('Aceite motor sintético 5W-40 4 L', '40000'), URL_1L: ficha('Aceite motor sintético 5W-40 1 L', '12000'), URL_REQ: REQ_OK},
            [{'url': URL_REQ, 'title': 'Fiat Bravo 1.4 T-Jet'}],
        )
        a = lineas['rep-aceite']
        self.assertEqual(len(busq), 1)
        self.assertTrue(any('5w40' in _json_txt(c).lower().replace('-', '') for c in consultas), consultas)
        self.assertIn(URL_1L, [x.get('url') for x in a.get('alternativas_busqueda') or []])
        self.assertEqual(sorted(e['litros'] for e in a['envases']), [1, 4])
        self.assertEqual(a['precio_unitario_clp'] * a['cantidad'], 67600)

    def test_filtro_sin_litros_en_el_recorrido_completo_con_margen(self):
        filtro = {'id': 'rep-filtro', 'nombre': 'Filtro de aceite', 'cantidad': 1, 'precio_unitario_clp': 0, 'certeza': 'sin_precio'}
        resultados = [{'title': 'Filtro de aceite Fiat Bravo 1.4', 'url': URL_FILTRO, 'content': 'Filtro de aceite Fiat Bravo 1.4 $ 10.990'}]
        gemini = [{'nombre_buscado': 'Filtro de aceite', 'encontrado': True, 'nombre_producto': 'Filtro de aceite Fiat Bravo 1.4',
                   'precio_clp': 10990, 'tienda': 'Tienda A', 'url': URL_FILTRO, 'compatibilidad': 'alta'}]
        cot = self._cot([filtro])
        lineas, _, _ = self._correr_con_busqueda_real(cot, resultados, gemini, {URL_FILTRO: ficha('Filtro de aceite Fiat Bravo 1.4', '10990')}, [])
        f = lineas['rep-filtro']
        self.assertEqual(f['precio_tienda_clp'], 10990)
        self.assertEqual(f['precio_unitario_clp'], 14287)
        self.assertEqual(f['cantidad'], 1)
        self.taller.margen_ganancia_pct = Decimal('0')
        self.taller.save()
        cot2 = self._cot([dict(filtro)])
        lineas2, _, _ = self._correr_con_busqueda_real(cot2, resultados, gemini, {URL_FILTRO: ficha('Filtro de aceite Fiat Bravo 1.4', '10990')}, [])
        self.assertEqual(lineas2['rep-filtro']['precio_unitario_clp'], 10990)
