from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from mecanimovilapp.apps.ordenes.models import CotizacionCanal
from mecanimovilapp.apps.ordenes.serializers_cotizacion_canal import CotizacionCanalSerializer
from mecanimovilapp.apps.ordenes.services.precios_proveedor import (
    aplicar_asumir_lineas,
    aplicar_confirmacion_linea,
    lineas_pendientes_precio,
)
from mecanimovilapp.apps.usuarios.models import Taller

User = get_user_model()


@override_settings(SECURE_SSL_REDIRECT=False, DOCUMENTO_FIRME_GATE_ENABLED=True)
class DesbloqueoCotizacionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='taller_desbloqueo',
            email='taller_desbloqueo@test.cl',
            password='pass123456',
        )
        self.taller = Taller.objects.create(
            usuario=self.user,
            nombre='Taller Desbloqueo Test',
            telefono='912345678',
            estado_verificacion='aprobado',
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_lineas_no_cobrables_no_bloquean_envio_firme(self):
        cot = CotizacionCanal.objects.create(
            taller=self.taller,
            estado='borrador',
            servicio_nombre='Cambio kit de embrague',
            vehiculo_marca='Mazda',
            vehiculo_modelo='CX-5',
            vehiculo_anio=2019,
            mano_obra_clp=80000,
            repuestos=[
                {
                    'id': 'rep-1',
                    'nombre': 'Kit de embrague',
                    'cantidad': 1,
                    'precio_unitario_clp': 186838,
                    'certeza': 'confirmado',
                    'origen': 'pedido',
                },
                {
                    'id': 'sug-1',
                    'nombre': 'Retén trasero de cigüeñal',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                    'certeza': 'sin_precio',
                    'origen': 'sugerencia',
                    'estado_sugerencia': 'pendiente',
                },
                {
                    'id': 'sc-1',
                    'nombre': 'Pieza ambigua',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                    'certeza': 'sin_precio',
                    'identidad': 'sin_clasificar',
                    'origen': 'pedido',
                },
            ],
        )
        self.assertEqual(lineas_pendientes_precio(cot), [])
        data = CotizacionCanalSerializer(cot).data
        self.assertEqual(data['lineas_pendientes_precio'], [])
        self.assertTrue(data['puede_enviar_firme'])

    def test_linea_cobrable_sin_precio_se_desbloquea_con_monto_manual(self):
        cot = CotizacionCanal.objects.create(
            taller=self.taller,
            estado='borrador',
            servicio_nombre='Frenos delanteros',
            vehiculo_marca='Toyota',
            vehiculo_modelo='Yaris',
            vehiculo_anio=2020,
            mano_obra_clp=35000,
            repuestos=[
                {
                    'id': 'rep-sin-tienda',
                    'nombre': 'Pastillas de freno delanteras',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                    'certeza': 'sin_precio',
                    'origen': 'pedido',
                },
                {
                    'id': 'sug-desc',
                    'nombre': 'Líquido de frenos DOT 4',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                    'certeza': 'sin_precio',
                    'origen': 'sugerencia',
                    'estado_sugerencia': 'descartada',
                },
            ],
        )
        pendientes = lineas_pendientes_precio(cot)
        self.assertEqual(len(pendientes), 1)
        self.assertEqual(pendientes[0]['id'], 'rep-sin-tienda')
        self.assertFalse(CotizacionCanalSerializer(cot).data['puede_enviar_firme'])

        # Asumir no toca sugerencias descartadas ni líneas sin referencia (monto 0)
        self.assertEqual(aplicar_asumir_lineas(cot, ['rep-sin-tienda', 'sug-desc'], modo='ficha'), 0)

        # Confirmación con monto manual desbloquea completamente
        aplicar_confirmacion_linea(
            cot,
            repuesto_id='rep-sin-tienda',
            precio_clp=42990,
            guardar_en_mis_precios=False,
        )
        self.assertEqual(lineas_pendientes_precio(cot), [])
        data = CotizacionCanalSerializer(cot).data
        self.assertTrue(data['puede_enviar_firme'])

    def test_endpoint_confirmar_precio_manual_y_enviar_cotizacion(self):
        cot = CotizacionCanal.objects.create(
            taller=self.taller,
            estado='borrador',
            cliente_nombre='Cliente Test',
            servicio_nombre='Cambio pastillas delanteras',
            vehiculo_marca='Mazda',
            vehiculo_modelo='CX-5',
            vehiculo_anio=2020,
            mano_obra_clp=25000,
            repuestos=[
                {
                    'id': 'rep-manual-1',
                    'nombre': 'Pastillas de freno delanteras',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                    'certeza': 'sin_precio',
                    'origen': 'pedido',
                },
                {
                    'id': 'sug-pend-1',
                    'nombre': 'Líquido de frenos DOT 4',
                    'cantidad': 1,
                    'precio_unitario_clp': 0,
                    'certeza': 'sin_precio',
                    'origen': 'sugerencia',
                    'estado_sugerencia': 'pendiente',
                },
            ],
        )
        resp_confirm = self.client.post(
            f'/api/ordenes/cotizaciones-canal/{cot.id}/confirmar-precio-repuesto/',
            {
                'repuesto_id': 'rep-manual-1',
                'precio_clp': 38990,
                'guardar_en_mis_precios': False,
            },
            format='json',
        )
        self.assertEqual(resp_confirm.status_code, 200, resp_confirm.content)
        self.assertTrue(resp_confirm.data['cotizacion']['puede_enviar_firme'])
        self.assertEqual(resp_confirm.data['cotizacion']['lineas_pendientes_precio'], [])

        resp_enviar = self.client.post(
            f'/api/ordenes/cotizaciones-canal/{cot.id}/enviar/',
            {'tipo_documento': 'cotizacion'},
            format='json',
        )
        self.assertEqual(resp_enviar.status_code, 200, resp_enviar.content)
        self.assertEqual(resp_enviar.data['cotizacion']['estado'], 'enviada')
