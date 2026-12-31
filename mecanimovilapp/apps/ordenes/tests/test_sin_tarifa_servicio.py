"""Tarifa de servicio del 3% eliminada el 31-12-2026."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from rest_framework.test import APIClient

from mecanimovilapp.apps.ordenes.models import ConfiguracionPrecio
from mecanimovilapp.apps.pagos.models import LiquidacionProveedor, Pago

User = get_user_model()


class SinTarifaServicioTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='sin_tarifa@test.com', email='sin_tarifa@test.com', password='testpass123',
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        ConfiguracionPrecio.objects.all().delete()

    def antigua(self):
        config = ConfiguracionPrecio.objects.create(iva_porcentaje=19, activo=True)
        ConfiguracionPrecio.objects.filter(pk=config.pk).update(tarifa_servicio_porcentaje=Decimal('3'))
        config.refresh_from_db()
        return config

    def calcular(self, subtotal=100000):
        return self.client.post('/api/ordenes/calcular_precio/', {'subtotal': subtotal}, format='json')

    def assert_sin_tarifa(self, response, subtotal=100000, iva=19000, total=119000):
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response.data, {
            'subtotal': subtotal,
            'tarifa_servicio': 0,
            'iva': iva,
            'total': total,
            'iva_porcentaje': 19,
            'tarifa_porcentaje': 0,
        })

    def test_configuracion_nueva_sin_tarifa(self):
        response = self.client.get('/api/ordenes/configuracion_precio/')
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response.data, {
            'iva_porcentaje': 19.0, 'tarifa_servicio_porcentaje': 0.0, 'activo': True,
        })
        self.assertEqual(ConfiguracionPrecio.objects.get().tarifa_servicio_porcentaje, Decimal('0'))
        self.assert_sin_tarifa(self.calcular())

    def test_calculo_crea_configuracion_nueva_sin_tarifa(self):
        self.assert_sin_tarifa(self.calcular())
        self.assertEqual(ConfiguracionPrecio.objects.get().tarifa_servicio_porcentaje, Decimal('0'))

    def test_configuracion_antigua_devuelve_cero_sin_modificar_la_base(self):
        config = self.antigua()
        response = self.client.get('/api/ordenes/configuracion_precio/')
        self.assertEqual(response.data['tarifa_servicio_porcentaje'], 0)
        self.assert_sin_tarifa(self.calcular())
        config.refresh_from_db()
        self.assertEqual(config.tarifa_servicio_porcentaje, Decimal('3'))

    def test_configuracion_antigua_guardada_queda_en_cero(self):
        config = self.antigua()
        config.save(update_fields=['activo'])
        config.refresh_from_db()
        self.assertEqual(config.tarifa_servicio_porcentaje, Decimal('0'))
        self.assertEqual(config.iva_porcentaje, Decimal('19'))

    def test_pagos_y_liquidaciones_registrados_no_cambian(self):
        pago = Pago.objects.create(
            usuario=self.user,
            transaction_amount=Decimal('122570'),
            status='approved',
            description='Pago anterior',
            payer_email='cliente@test.com',
        )
        liq = LiquidacionProveedor.objects.create(
            usuario=self.user,
            content_type=ContentType.objects.get_for_model(User),
            object_id=self.user.pk,
            pago=pago,
            monto_cobrado_cliente=Decimal('122570'),
            comision_plataforma=Decimal('29172'),
            monto_neto_proveedor=Decimal('93398'),
        )
        pago_antes = Pago.objects.values().get(pk=pago.pk)
        liq_antes = LiquidacionProveedor.objects.values().get(pk=liq.pk)
        config = self.antigua()
        config.save()
        self.assert_sin_tarifa(self.calcular())
        self.assertEqual(Pago.objects.values().get(pk=pago.pk), pago_antes)
        self.assertEqual(LiquidacionProveedor.objects.values().get(pk=liq.pk), liq_antes)
