"""Transparencia entre cotización, taller y cliente por el recorrido real."""
import copy
import json
import shutil
import subprocess

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mecanimovilapp.apps.ordenes.tests import test_requerimiento_vehiculo_flujo as flujo

from mecanimovilapp.apps.ordenes.services.cotizacion_publica import (
    META_DOCUMENTO_EMITIDO,
    META_EMISION_PENDIENTE,
    preparar_emision_publica,
    serializar_cotizacion_publica,
)

INTERNO = 'Indra (especialista Fiat): consulta disponibilidad y precio. Referencia: Tienda A $15.600.'


class TransparenciaFlujoTests(TestCase):
    setUp = flujo.RecorridoRequerimientoTests.setUp
    _cot = flujo.RecorridoRequerimientoTests._cot
    _correr = flujo.RecorridoRequerimientoTests._correr

    def _flujo(self, filtro='Filtro de aceite Fiat Bravo 1.4', req=None, iguales=False, indra=False, guardado=False):
        reps = [
            {'id': 'rep-aceite', 'nombre': 'Aceite de motor', 'cantidad': 4, 'precio_unitario_clp': 0, 'certeza': 'sin_precio'},
            {'id': 'rep-filtro', 'nombre': 'Filtro de aceite', 'cantidad': 1, 'precio_unitario_clp': 0, 'certeza': 'sin_precio'},
        ]
        cot = self._cot(reps)
        t1 = 'Aceite motor sintético 5W-40 1 L'
        t4 = 'Aceite motor sintético 5W-40 4 L'
        u1, u4, uf = flujo.URL_1L, flujo.URL_4L, flujo.URL_FILTRO
        tienda = 'Tienda A'
        if indra:
            u1 = 'https://indra.cl/producto/aceite-5w40-1l'
            u4 = 'https://indra.cl/producto/aceite-5w40-4l'
            uf = 'https://indra.cl/producto/filtro'
            tienda = 'Indra'
        if iguales:
            aceite = {'nombre_buscado': 'Aceite de motor', 'nombre_producto': t4, 'precio_clp': 40000,
                      'url': u4, 'tienda': tienda}
        else:
            aceite = {'nombre_buscado': 'Aceite de motor', 'nombre_producto': t1, 'precio_clp': 12000,
                      'url': u1, 'tienda': tienda,
                      'alternativas_busqueda': [{'nombre_producto': t4, 'precio_unitario_clp': 40000,
                                                 'url': u4, 'tienda': tienda}]}
        hits = {
            'aceite de motor': aceite,
            'filtro de aceite': {'nombre_buscado': 'Filtro de aceite', 'nombre_producto': filtro,
                                 'precio_clp': 10990, 'url': uf, 'tienda': tienda},
        }
        paginas = {
            u1: flujo.ficha(t1, '12000'),
            u4: flujo.ficha(t4, '40000'),
            uf: flujo.ficha(filtro, '10990'),
            flujo.URL_REQ: req or flujo.REQ_OK,
        }
        if guardado:
            # Ficha ya enlazada en la cotización; la tarea vuelve a leerla y verificarla.
            actual = copy.deepcopy(cot.repuestos)
            actual[1].update({
                'nombre_producto': filtro, 'url_producto': uf, 'proveedor_nombre': tienda,
                'fuente_marketplace': 'web', 'precio_unitario_clp': 10990,
                'precio_tienda_clp': 10990, 'costo_estimado_clp': 10990, 'certeza': 'referencial',
            })
            cot.repuestos = actual
            cot.save(update_fields=['repuestos'])
            hits.pop('filtro de aceite')
        _, busquedas = self._correr(cot, hits, paginas, [{'url': flujo.URL_REQ, 'title': 'Fiat Bravo 1.4 T-Jet'}])
        self.assertEqual(len(busquedas), 1)
        return cot

    def _taller(self, cot):
        c = APIClient()
        c.force_authenticate(self.user)
        r = c.get(f'/api/ordenes/cotizaciones-canal/{cot.id}/')
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        if 'cotizacion' in data and isinstance(data['cotizacion'], dict):
            data = data['cotizacion']
        return data

    def _publicar(self, cot):
        cot.refresh_from_db()
        cot.estado = 'enviada'
        cot.token = f'tok-transp-{cot.pk}'
        cot.enviada_en = timezone.now()
        cot.save()
        preparar_emision_publica(cot)
        cot.refresh_from_db()

    def _publico(self, cot):
        c = APIClient()
        r = c.get(f'/api/ordenes/cotizaciones-publicas/{cot.token}/')
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        if 'cotizacion' in data and isinstance(data['cotizacion'], dict):
            data = data['cotizacion']
        pdf = c.get(f'/api/ordenes/cotizaciones-publicas/{cot.token}/pdf/')
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(shutil.which('pdftotext'))
        texto = subprocess.run(['pdftotext', '-layout', '-', '-'], input=pdf.content,
                               capture_output=True, check=True).stdout.decode('utf-8')
        return data, ' '.join(texto.split())

    def _marcar_vieja(self, cot):
        cot.refresh_from_db()
        reps = copy.deepcopy(cot.repuestos)
        for r in reps:
            for k in ('tienda_ficha', 'tienda_ficha_url'):
                r.pop(k, None)
            r['casa_repuesto_nombre'] = 'Indra'
            r['comentario'] = INTERNO
            r['motivo_seleccion'] = INTERNO
            for e in r.get('envases') or []:
                e.pop('url', None)
        cot.repuestos = reps
        cot.save(update_fields=['repuestos'])

    def test_tienda_mostrada_es_la_de_la_ficha_enlazada(self):
        cot = self._flujo()
        data = self._taller(cot)
        for r in data['repuestos']:
            self.assertEqual(r['tienda_ficha'], 'Tienda A')
            self.assertEqual(r['casa_repuesto_nombre'], 'Tienda A')
            self.assertEqual(r['proveedor_nombre'], 'Tienda A')
            self.assertNotEqual(r.get('casa_sugerida'), 'Indra')
        self.assertNotIn('Indra', data['explicacion_cotizacion']['resumen'])

        self._marcar_vieja(cot)
        # Sin nombre guardado del producto: se usa el dominio.
        reps = copy.deepcopy(cot.repuestos)
        f = next(r for r in reps if r['id'] == 'rep-filtro')
        f.update({'proveedor_nombre': 'Indra', 'referencia_tienda': '', 'tienda_ml': '',
                  'opciones': [], 'fuentes_detalle': [], 'alternativas_busqueda': []})
        cot.repuestos = reps
        cot.save(update_fields=['repuestos'])
        antes = copy.deepcopy(cot.repuestos)
        data = self._taller(cot)
        por_id = {r['id']: r for r in data['repuestos']}
        self.assertEqual(por_id['rep-aceite']['casa_repuesto_nombre'], 'Tienda A')
        self.assertEqual(por_id['rep-filtro']['casa_repuesto_nombre'], 'tienda-a.example')
        self.assertFalse(por_id['rep-aceite'].get('casa_sugerida'))
        self.assertNotIn('Indra', data['explicacion_cotizacion']['resumen'])
        cot.refresh_from_db()
        self.assertEqual(cot.repuestos, antes)

    def test_casa_especialista_aparece_si_el_producto_es_de_ahi(self):
        cot = self._flujo(indra=True)
        data = self._taller(cot)
        self.assertEqual(len(data['repuestos']), 2)
        for r in data['repuestos']:
            self.assertTrue(r['url_producto'].startswith('https://indra.cl/'))
            self.assertEqual(r['casa_repuesto_nombre'], 'Indra')

    def test_comentario_interno_no_llega_al_cliente_y_se_conserva_el_manual(self):
        cot = self._flujo()
        self._marcar_vieja(cot)
        manual = 'Incluye revisión de niveles antes de entregar el auto.'
        reps = copy.deepcopy(cot.repuestos)
        next(r for r in reps if r['id'] == 'rep-filtro')['comentario'] = manual
        cot.repuestos = reps
        cot.save(update_fields=['repuestos'])

        borrador = serializar_cotizacion_publica(cot, live=True)
        self.assertNotIn('consulta disponibilidad', json.dumps(borrador, ensure_ascii=False))
        taller = self._taller(cot)
        t = {r['id']: r for r in taller['repuestos']}
        self.assertEqual(t['rep-aceite']['comentario'], '')
        self.assertEqual(t['rep-filtro']['comentario'], manual)
        self.assertNotIn('consulta disponibilidad', json.dumps(taller['repuestos'], ensure_ascii=False))

        self._publicar(cot)
        antes = copy.deepcopy(cot.repuestos)
        pub, texto = self._publico(cot)
        p = {r['id']: r for r in pub['repuestos']}
        self.assertEqual(p['rep-aceite'].get('comentario') or '', '')
        self.assertEqual(p['rep-filtro']['comentario'], manual)
        self.assertNotIn('consulta disponibilidad', texto)
        self.assertNotIn('15.600', texto)
        self.assertIn(manual, texto)
        cot.refresh_from_db()
        self.assertEqual(cot.repuestos, antes)

        # Documento emitido anteriormente, con el comentario interno guardado.
        snap = copy.deepcopy(serializar_cotizacion_publica(cot, live=True))
        next(r for r in snap['repuestos'] if r['id'] == 'rep-aceite')['comentario'] = INTERNO
        meta = dict(cot.metadata or {})
        meta[META_DOCUMENTO_EMITIDO] = snap
        meta[META_EMISION_PENDIENTE] = True
        cot.metadata = meta
        cot.save(update_fields=['metadata'])
        pub, texto = self._publico(cot)
        self.assertNotIn('consulta disponibilidad', json.dumps(pub, ensure_ascii=False))
        self.assertNotIn('consulta disponibilidad', texto)
        self.assertIn(manual, texto)
        cot.refresh_from_db()
        self.assertEqual(cot.metadata[META_DOCUMENTO_EMITIDO], snap)

    def test_cada_envase_tiene_su_enlace_y_el_pdf_describe_la_combinacion(self):
        cot = self._flujo()
        for vieja in (False, True):
            if vieja:
                self._marcar_vieja(cot)
            a = {r['id']: r for r in self._taller(cot)['repuestos']}['rep-aceite']
            self.assertEqual(
                {(e['litros'], e['precio_tienda_clp'], e.get('url')) for e in a['envases']},
                {(1, 12000, flujo.URL_1L), (4, 40000, flujo.URL_4L)},
            )
        c = APIClient()
        c.force_authenticate(self.user)
        r = c.post(f'/api/ordenes/cotizaciones-canal/{cot.id}/definir-litros-requeridos/',
                   {'repuesto_id': 'rep-aceite', 'litros': 5}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        cot.refresh_from_db()
        a = next(x for x in cot.repuestos if x['id'] == 'rep-aceite')
        self.assertEqual({e.get('url') for e in a['envases']}, {flujo.URL_1L, flujo.URL_4L})

        self._publicar(cot)
        pub, texto = self._publico(cot)
        self.assertIn('5 L (1 × 4 L + 1 × 1 L)', texto)
        self.assertIn('$67.600', texto)
        self.assertNotIn('33.800', texto)
        self.assertNotIn('40.000', texto)
        self.assertNotIn('12.000', texto)
        self.assertNotIn('margen', texto.lower())
        p = next(x for x in pub['repuestos'] if x['id'] == 'rep-aceite')
        self.assertNotIn('envases', p)
        self.assertNotIn('precio_tienda_clp', p)
        suma = sum(int(x['cantidad']) * int(x['precio_unitario_clp']) for x in pub['repuestos'])
        self.assertEqual(suma, 67600 + 14287)
        self.assertEqual(int(pub['total_clp']), suma + 25000)

    def test_envases_iguales_conservan_su_precio_unitario(self):
        req = flujo.REQ_OK.replace('5 litros', '8 litros')
        cot = self._flujo(req=req, iguales=True)
        a = {r['id']: r for r in self._taller(cot)['repuestos']}['rep-aceite']
        self.assertEqual(a['cantidad'], 2)
        self.assertEqual([e.get('url') for e in a['envases']], [flujo.URL_4L, flujo.URL_4L])
        self._publicar(cot)
        pub, texto = self._publico(cot)
        self.assertIn('8 L (2 × 4 L)', texto)
        self.assertIn('$52.000', texto)
        self.assertIn('$104.000', texto)
        p = next(x for x in pub['repuestos'] if x['id'] == 'rep-aceite')
        self.assertFalse(p['envases_mixtos'])
        self.assertEqual(p['precio_unitario_clp'] * p['cantidad'], 104000)

    def test_filtro_reutiliza_la_ficha_verificada_sin_otra_busqueda(self):
        cot = self._flujo()
        a = {r['id']: r for r in self._taller(cot)['repuestos']}
        f = a['rep-filtro']
        self.assertEqual(f['compatibilidad_producto'], 'cumple')
        self.assertFalse(f['precio_por_confirmar'])
        self.assertEqual(f['requerimiento_vehiculo']['fuentes'][0]['url'], flujo.URL_FILTRO)
        self.assertIn('Fiat Bravo 1.4', f['requerimiento_vehiculo']['fuentes'][0]['cita'])

    def test_filtro_generico_u_otro_motor_sigue_por_confirmar(self):
        for titulo in ('Filtro de aceite universal', 'Filtro de aceite Fiat Bravo 1.6',
                       'Filtro de aceite Fiat Bravo 2014-2018'):
            cot = self._flujo(filtro=titulo, guardado=True)
            f = next(r for r in cot.repuestos if r['id'] == 'rep-filtro')
            self.assertTrue(f.get('precio_por_confirmar'), titulo)
            self.assertEqual(f.get('compatibilidad_producto'), 'sin_comprobar', titulo)

    def test_filtro_por_anio_y_referencia_en_pagina_de_requerimientos(self):
        cot = self._flujo(filtro='Filtro de aceite Fiat Bravo 2007-2014')
        f = next(r for r in cot.repuestos if r['id'] == 'rep-filtro')
        self.assertEqual(f['compatibilidad_producto'], 'cumple')

        req = flujo.REQ_OK.replace('</body>', '<p>Filtro de aceite: código 71736196.</p></body></html>')
        cot = self._flujo(filtro='Filtro de aceite 71736196', req=req, guardado=True)
        f = next(r for r in cot.repuestos if r['id'] == 'rep-filtro')
        self.assertEqual(f['requerimiento_vehiculo']['fuentes'][0]['url'], flujo.URL_REQ)
        self.assertEqual(f['referencia_requerida'], ['71736196'])
        self.assertEqual(f['compatibilidad_producto'], 'cumple')
        self.assertFalse(f['precio_por_confirmar'])

    def test_aprobacion_del_taller_distingue_verificados_y_excluye_lineas_no_cobradas(self):
        cot = self._flujo(filtro='Filtro de aceite universal')
        reps = copy.deepcopy(cot.repuestos)
        reps.append({'id': 'rep-sug', 'nombre': 'Limpiaparabrisas', 'cantidad': 1, 'precio_unitario_clp': 5000,
                     'certeza': 'referencial', 'origen': 'sugerencia', 'estado_sugerencia': 'pendiente'})
        cot.repuestos = reps
        cot.save(update_fields=['repuestos'])
        data = self._taller(cot)
        pend = {p['id']: p for p in data['lineas_pendientes_precio']}
        self.assertEqual(set(pend), {'rep-aceite', 'rep-filtro'})
        self.assertTrue(pend['rep-aceite']['verificado_en_ficha'])
        self.assertFalse(pend['rep-filtro']['verificado_en_ficha'])
        self.assertFalse(data['puede_enviar_firme'])

        c = APIClient()
        c.force_authenticate(self.user)
        r = c.post(f'/api/ordenes/cotizaciones-canal/{cot.id}/asumir-precio-repuesto/',
                   {'repuesto_id': ['rep-aceite'], 'modo': 'techo'}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        data = self._taller(cot)
        self.assertEqual([p['id'] for p in data['lineas_pendientes_precio']], ['rep-filtro'])
