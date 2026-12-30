"""Segundo plano, edición manual concurrente y presupuesto síncrono (datos simulados)."""
from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from mecanimovilapp.apps.ordenes.models import CotizacionCanal
from mecanimovilapp.apps.usuarios.models import Taller
from mecanimovilapp.apps.ordenes.services.asistente_cotizacion import generador as gen

User = get_user_model()


def _cot_base(taller, user, **kw):
    reps = kw.pop('repuestos')
    meta = kw.pop('metadata')
    return CotizacionCanal.objects.create(
        taller=taller, creado_por=user, estado='borrador', modalidad='taller',
        vehiculo_marca='FIAT', vehiculo_modelo='BRAVO SPORT TJET', vehiculo_anio=2010,
        vehiculo_cilindraje='1.4', servicio_nombre='Cambio de pastillas delanteras, cambio de kit de embrague',
        repuestos=reps, mano_obra_clp=kw.pop('mano_obra_clp', 35000), total_clp=0, metadata=meta,
    )


class SegundoPlanoTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='u_bg', email='bg@test.com', password='x')
        self.taller = Taller.objects.create(
            usuario=self.user, nombre='Taller BG', telefono='+56911111111',
            estado_verificacion='aprobado', margen_ganancia_pct=Decimal('30.00'),
        )

    def _cot(self):
        return _cot_base(
            self.taller, self.user,
            repuestos=[
                {'id': 'r1', 'nombre': 'Pastillas de freno delanteras Bosch', 'cantidad': 1,
                 'precio_unitario_clp': 35087, 'costo_estimado_clp': 26990,
                 'url_producto': 'https://indra.cl/p', 'fuente_marketplace': 'web'},
                {'id': 'r2', 'nombre': 'Kit de embrague', 'cantidad': 1,
                 'precio_unitario_clp': 180000, 'precio_estimado': True, 'url_producto': ''},
            ],
            metadata={
                'busqueda_web_estado': 'ok',
                'completitud': {'completo': False},
                'servicios_lineas': [
                    {'id': 'mo-1', 'nombre': 'Cambio de pastillas delanteras', 'monto_clp': 35000},
                    {'id': 'mo-2', 'nombre': 'Cambio de embrague', 'monto_clp': None, 'precio_pendiente': True},
                ],
            },
        )

    def _run_task(self, cot, buscar):
        from mecanimovilapp.apps.ordenes import tasks
        with patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos.busqueda_web_habilitada',
            return_value=True,
        ), patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos.buscar_repuestos_web',
            return_value={},
        ), patch.object(gen, 'buscar_repuestos_web', buscar, create=True), patch(
            'mecanimovilapp.apps.ordenes.services.asistente_cotizacion.busqueda_web_repuestos.buscar_repuestos_web',
            side_effect=buscar,
        ), patch.object(gen, '_completar_mano_obra_faltante', side_effect=lambda c, **k: (
            {**c, 'servicios_lineas': [
                {**l, 'monto_clp': 135000, 'precio_pendiente': False} if l.get('id') == 'mo-2' else l
                for l in c.get('servicios_lineas') or []
            ]}, 1,
        )):
            return tasks.buscar_precios_web_cotizacion_task(cot.id)

    def test_tarea_reintenta_mano_obra_aunque_no_falten_repuestos_y_completa_kit(self):
        cot = self._cot()
        llamadas = []

        def buscar(nombres, **kw):
            llamadas.append((list(nombres), dict(kw.get('vehiculo') or {})))
            return {'Kit de embrague': {
                'nombre_buscado': 'Kit de embrague',
                'nombre_producto': 'Kit de embrague Fiat Bravo 2010 1.4 Valeo',
                'precio_clp': 145000, 'url': 'https://indra.cl/kit', 'tienda': 'Indra',
            }}

        self._run_task(cot, buscar)
        cot.refresh_from_db()
        mo = {l['id']: l for l in cot.metadata['servicios_lineas']}
        self.assertEqual(mo['mo-2']['monto_clp'], 135000)
        self.assertEqual(cot.mano_obra_clp, 170000)
        kit = next(r for r in cot.repuestos if r['id'] == 'r2')
        self.assertEqual(kit['costo_estimado_clp'], 145000)
        self.assertEqual(kit['precio_unitario_clp'], 188500)
        self.assertEqual(cot.total_clp, 170000 + 35087 + 188500)
        self.assertTrue(cot.metadata['completitud_segundo_plano']['terminado'])
        self.assertGreaterEqual(len(llamadas), 1)

    def test_no_se_relanza_si_ya_termino(self):
        cot = self._cot()
        llamadas = []

        def buscar(nombres, **kw):
            llamadas.append(nombres)
            return {}

        self._run_task(cot, buscar)
        cot.refresh_from_db()
        info1 = dict(cot.metadata['completitud_segundo_plano'])
        n1 = len(llamadas)
        self._run_task(cot, buscar)
        cot.refresh_from_db()
        info2 = dict(cot.metadata['completitud_segundo_plano'])
        # El ciclo de completitud no vuelve a buscar: mismas estrategias y mismas
        # llamadas de completitud. (La búsqueda base de la tarea, si alguien la
        # vuelve a encolar, es el comportamiento previo de main.)
        self.assertEqual(info2['estrategias_intentadas'], info1['estrategias_intentadas'])
        self.assertEqual(info2['llamadas_busqueda'], info1['llamadas_busqueda'])
        self.assertLessEqual(len(llamadas) - n1, 1)

    def test_edicion_manual_durante_la_tarea_no_se_pisa(self):
        cot = self._cot()

        def buscar(nombres, **kw):
            # Mientras corre la búsqueda, el taller edita el kit, la mano de obra,
            # y borra las pastillas.
            c = CotizacionCanal.objects.get(pk=cot.id)
            reps = [dict(r) for r in c.repuestos if r['id'] != 'r1']
            for r in reps:
                if r['id'] == 'r2':
                    r['precio_unitario_clp'] = 210000
                    r['certeza'] = 'asumido'
                    r['editado_por_taller'] = True
            c.repuestos = reps
            meta = dict(c.metadata)
            meta['servicios_lineas'] = [
                {'id': 'mo-1', 'nombre': 'Cambio de pastillas delanteras', 'monto_clp': 40000, 'editado_por_taller': True},
                {'id': 'mo-2', 'nombre': 'Cambio de embrague', 'monto_clp': None, 'precio_pendiente': True},
            ]
            c.metadata = meta
            c.save()
            return {'Kit de embrague': {
                'nombre_buscado': 'Kit de embrague',
                'nombre_producto': 'Kit de embrague Fiat Bravo 2010 1.4 Valeo',
                'precio_clp': 145000, 'url': 'https://indra.cl/kit', 'tienda': 'Indra',
            }}

        self._run_task(cot, buscar)
        cot.refresh_from_db()
        ids = [r['id'] for r in cot.repuestos]
        self.assertNotIn('r1', ids)
        kit = next(r for r in cot.repuestos if r['id'] == 'r2')
        self.assertEqual(kit['precio_unitario_clp'], 210000)
        mo = {l['id']: l for l in cot.metadata['servicios_lineas']}
        self.assertEqual(mo['mo-1']['monto_clp'], 40000)

    def test_aceptar_o_descartar_adicional_durante_la_tarea_se_respeta(self):
        cot = self._cot()
        reps = list(cot.repuestos) + [{
            'id': 's1', 'nombre': 'Retén trasero de cigüeñal', 'cantidad': 1,
            'precio_unitario_clp': 31200, 'origen': 'sugerencia', 'estado_sugerencia': 'pendiente',
        }]
        cot.repuestos = reps
        cot.save()

        def buscar(nombres, **kw):
            c = CotizacionCanal.objects.get(pk=cot.id)
            rr = [dict(r) for r in c.repuestos]
            for r in rr:
                if r['id'] == 's1':
                    r['estado_sugerencia'] = 'descartada'
            c.repuestos = rr
            c.save()
            return {}

        self._run_task(cot, buscar)
        cot.refresh_from_db()
        s1 = next(r for r in cot.repuestos if r['id'] == 's1')
        self.assertEqual(s1['estado_sugerencia'], 'descartada')


class PresupuestoSincronoTests(TestCase):
    def test_reintento_mano_obra_respeta_presupuesto_compartido(self):
        with patch.object(gen.time, 'monotonic', return_value=100.0):
            self.assertTrue(gen._queda_presupuesto_para_mano_obra(60.0))   # 40 s usados + 45 <= 90
            self.assertFalse(gen._queda_presupuesto_para_mano_obra(50.0))  # 50 s usados + 45 > 90
