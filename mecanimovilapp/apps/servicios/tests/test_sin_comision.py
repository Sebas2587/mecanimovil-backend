"""Sin comisión de plataforma (eliminada el 31-12-2026)."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory

from mecanimovilapp.apps.ordenes.models import SolicitudServicio
from mecanimovilapp.apps.pagos.liquidacion_proveedor_service import (
    calcular_montos_liquidacion,
    registrar_liquidacion_desde_pago,
)
from mecanimovilapp.apps.pagos.models import LiquidacionProveedor, Pago
from mecanimovilapp.apps.servicios.models import OfertaServicio, Servicio
from mecanimovilapp.apps.servicios.serializers import OfertaServicioSerializer
from mecanimovilapp.apps.usuarios.models import Cliente, Taller

User = get_user_model()

HIST = {
    'comision_mecanmovil': Decimal('6000.00'),
    'iva_sobre_comision': Decimal('1140.00'),
    'ganancia_neta_proveedor': Decimal('24000.00'),
}


class SinComisionBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='taller_sin_comision@test.com',
            email='taller_sc@test.com',
            password='testpass123',
        )
        cls.taller = Taller.objects.create(
            usuario=cls.user, nombre='Taller Sin Comisión', verificado=True, activo=True,
        )
        cls.servicio = Servicio.objects.create(nombre='Cambio de aceite sin comisión')

    def crear_oferta(self, **extra):
        datos = dict(
            servicio=self.servicio,
            tipo_proveedor='taller',
            taller=self.taller,
            disponible=True,
            precio_sin_repuestos=Decimal('0'),
            precio_con_repuestos=Decimal('0'),
            costo_mano_de_obra_sin_iva=Decimal('25000'),
            costo_repuestos_sin_iva=Decimal('5000'),
        )
        datos.update(extra)
        return OfertaServicio.objects.create(**datos)

    def volver_antigua(self, oferta):
        """Simula una oferta creada cuando existía la comisión del 20% + IVA."""
        OfertaServicio.objects.filter(pk=oferta.pk).update(**HIST)
        oferta.refresh_from_db()
        return oferta


class OfertaSinComisionTests(SinComisionBase):
    def test_oferta_nueva_sin_comision(self):
        oferta = self.crear_oferta()
        oferta.refresh_from_db()
        self.assertEqual(oferta.comision_mecanmovil, Decimal('0'))
        self.assertEqual(oferta.iva_sobre_comision, Decimal('0'))
        self.assertEqual(oferta.ganancia_neta_proveedor, Decimal('30000'))
        # IVA del servicio se mantiene: 30.000 + 19% = 35.700
        self.assertEqual(oferta.precio_publicado_cliente, Decimal('35700'))

    def test_oferta_antigua_no_cambia_sola(self):
        oferta = self.volver_antigua(self.crear_oferta())
        oferta.refresh_from_db()
        for campo, valor in HIST.items():
            self.assertEqual(getattr(oferta, campo), valor)

    def test_oferta_antigua_reguardada_queda_sin_comision(self):
        oferta = self.volver_antigua(self.crear_oferta())
        oferta.disponible = False
        oferta.save()
        oferta.refresh_from_db()
        self._sin_comision(oferta, Decimal('30000'))

        # Editar el precio.
        self.volver_antigua(oferta)
        oferta.costo_mano_de_obra_sin_iva = Decimal('40000')
        oferta.save()
        oferta.refresh_from_db()
        self._sin_comision(oferta, Decimal('45000'))
        self.assertEqual(oferta.precio_publicado_cliente, Decimal('53550'))

    def test_oferta_antigua_guardado_parcial_queda_sin_comision(self):
        oferta = self.volver_antigua(self.crear_oferta())
        oferta.save(update_fields=['disponible'])
        oferta.refresh_from_db()
        self._sin_comision(oferta, Decimal('30000'))

        self.volver_antigua(oferta)
        diferida = OfertaServicio.objects.only('id', 'disponible').get(pk=oferta.pk)
        diferida.disponible = True
        diferida.save()
        oferta.refresh_from_db()
        self._sin_comision(oferta, Decimal('30000'))

    def _sin_comision(self, oferta, ganancia):
        self.assertEqual(oferta.comision_mecanmovil, Decimal('0'))
        self.assertEqual(oferta.iva_sobre_comision, Decimal('0'))
        self.assertEqual(oferta.ganancia_neta_proveedor, ganancia)

    def test_serializador_proveedor_oferta_antigua_no_guardada(self):
        from mecanimovilapp.apps.servicios.serializers import OfertaServicioProveedorSerializer

        oferta = self.volver_antigua(self.crear_oferta())
        antes = OfertaServicio.objects.values().get(pk=oferta.pk)
        data = OfertaServicioProveedorSerializer(oferta).data
        self.assertEqual(Decimal(data['comision_mecanmovil']), Decimal('0'))
        self.assertEqual(Decimal(data['iva_sobre_comision']), Decimal('0'))
        self.assertEqual(Decimal(data['ganancia_neta_proveedor']), Decimal('30000'))
        self.assertEqual(Decimal(data['ganancia_neta_proveedor']), Decimal('30000'))
        desglose = data['desglose_precios']
        self.assertEqual(desglose['comision_mecanmovil_20_porciento'], 0)
        self.assertEqual(desglose['iva_sobre_comision'], 0)
        self.assertEqual(desglose['ganancia_neta_proveedor'], 30000)
        self.assertEqual(desglose['monto_transferido'], 35700)
        self.assertEqual(desglose['iva_19_porciento'], 5700)
        # Leer no modifica la base.
        self.assertEqual(OfertaServicio.objects.values().get(pk=oferta.pk), antes)

    def test_estadisticas_usan_ganancia_vigente_de_oferta_antigua(self):
        from rest_framework.test import force_authenticate
        from mecanimovilapp.apps.servicios.views import ProveedorOfertaServicioViewSet

        self.volver_antigua(self.crear_oferta())
        request = APIRequestFactory().get('/resumen')
        force_authenticate(request, user=self.user)
        response = ProveedorOfertaServicioViewSet.as_view({'get': 'resumen_estadisticas'})(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['ganancia_potencial_total'], 30000)

    def test_serializador_cliente_no_expone_comision(self):
        oferta = self.volver_antigua(self.crear_oferta())
        data = OfertaServicioSerializer(oferta).data
        self.assertEqual(Decimal(data['comision_mecanmovil']), Decimal('0'))
        self.assertEqual(Decimal(data['iva_sobre_comision']), Decimal('0'))

    def test_preview_sin_comision(self):
        from mecanimovilapp.apps.servicios.views import ProveedorOfertaServicioViewSet

        request = APIRequestFactory().get(
            '/preview', {'costo_mano_obra': '25000', 'costo_repuestos': '5000'}
        )
        from rest_framework.test import force_authenticate
        force_authenticate(request, user=self.user)
        response = ProveedorOfertaServicioViewSet.as_view({'get': 'calcular_preview'})(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['comision_mecanmovil_20_porciento'], 0)
        self.assertEqual(response.data['iva_sobre_comision'], 0)
        self.assertEqual(response.data['ganancia_neta_proveedor'], 30000)
        self.assertEqual(response.data['precio_final_cliente'], 35700)
        self.assertEqual(response.data['monto_transferido'], 35700)


class LiquidacionSinComisionTests(SinComisionBase):
    def crear_pago(self, monto='35700'):
        return Pago.objects.create(
            usuario=self.user,
            transaction_amount=Decimal(monto),
            status='approved',
            description='Pago de prueba',
            payer_email='cliente@test.com',
        )

    def crear_liquidacion_directa(self, pago, **montos):
        from django.contrib.contenttypes.models import ContentType
        return LiquidacionProveedor.objects.create(
            usuario=self.user,
            content_type=ContentType.objects.get_for_model(Taller),
            object_id=self.taller.pk,
            pago=pago,
            **montos,
        )

    def test_calculo_nueva_liquidacion(self):
        monto, comision, neto = calcular_montos_liquidacion(Decimal('35700'))
        self.assertEqual((monto, comision, neto), (Decimal('35700'), Decimal('0'), Decimal('35700')))

    def test_liquidacion_nueva_neto_igual_al_cobrado(self):
        from mecanimovilapp.apps.ordenes.models import CarritoAgendamiento, ItemCarritoAgendamiento
        from mecanimovilapp.apps.vehiculos.models import MarcaVehiculo, Modelo, Vehiculo

        oferta = self.crear_oferta()
        usuario_cliente = User.objects.create_user(
            username='cliente_liq@test.com', email='cliente_liq@test.com', password='x',
        )
        cliente = Cliente.objects.create(usuario=usuario_cliente)
        marca = MarcaVehiculo.objects.create(nombre='Marca Liq SC')
        modelo = Modelo.objects.create(nombre='Modelo Liq SC', marca=marca)
        vehiculo = Vehiculo.objects.create(cliente=cliente, marca=marca, modelo=modelo)
        carrito = CarritoAgendamiento.objects.create(cliente=cliente, vehiculo=vehiculo)
        ItemCarritoAgendamiento.objects.create(carrito=carrito, oferta_servicio=oferta)
        pago = self.crear_pago()
        pago.carrito = carrito
        pago.save()

        liq = registrar_liquidacion_desde_pago(pago)
        self.assertIsNotNone(liq)
        self.assertEqual(liq.monto_cobrado_cliente, Decimal('35700'))
        self.assertEqual(liq.comision_plataforma, Decimal('0'))
        self.assertEqual(liq.monto_neto_proveedor, Decimal('35700'))
        self.assertEqual(liq.monto_neto_proveedor, liq.monto_cobrado_cliente)

    def test_liquidacion_antigua_no_cambia(self):
        pago = self.crear_pago()
        antigua = self.crear_liquidacion_directa(
            pago,
            monto_cobrado_cliente=Decimal('35700'),
            comision_plataforma=Decimal('8330'),
            monto_neto_proveedor=Decimal('27370'),
        )
        resultado = registrar_liquidacion_desde_pago(pago)
        self.assertEqual(resultado.pk, antigua.pk)
        antigua.refresh_from_db()
        self.assertEqual(antigua.comision_plataforma, Decimal('8330'))
        self.assertEqual(antigua.monto_neto_proveedor, Decimal('27370'))
        self.assertEqual(antigua.monto_cobrado_cliente, Decimal('35700'))
        antigua.estado = 'pagada'
        antigua.save()
        antigua.refresh_from_db()
        from mecanimovilapp.apps.pagos.serializers import LiquidacionProveedorSerializer
        data = LiquidacionProveedorSerializer(antigua).data
        self.assertEqual(Decimal(str(data['comision_plataforma'])), Decimal('8330'))
        self.assertEqual(Decimal(str(data['monto_neto_proveedor'])), Decimal('27370'))
        self.assertEqual(Decimal(str(data['monto_cobrado_cliente'])), Decimal('35700'))

    def test_reguardar_oferta_antigua_no_cambia_cobros_ni_liquidaciones(self):
        oferta = self.volver_antigua(self.crear_oferta())
        pago = self.crear_pago()
        liq = self.crear_liquidacion_directa(
            pago,
            monto_cobrado_cliente=Decimal('35700'),
            comision_plataforma=Decimal('8330'),
            monto_neto_proveedor=Decimal('27370'),
        )
        usuario_cliente = User.objects.create_user(
            username='cliente_sc@test.com', email='cliente_sc@test.com', password='x',
        )
        solicitud = SolicitudServicio.objects.create(
            cliente=Cliente.objects.create(usuario=usuario_cliente),
            taller=self.taller,
            metodo_pago='efectivo',
            fecha_servicio='2026-12-31',
            hora_servicio='10:00',
            total=Decimal('35700'),
            cobro_monto_clp=Decimal('35700'),
        )
        pago_antes = Pago.objects.values().get(pk=pago.pk)

        oferta.disponible = False
        oferta.costo_mano_de_obra_sin_iva = Decimal('30000')
        oferta.save()

        liq.refresh_from_db()
        solicitud.refresh_from_db()
        self.assertEqual(liq.comision_plataforma, Decimal('8330'))
        self.assertEqual(liq.monto_neto_proveedor, Decimal('27370'))
        self.assertEqual(solicitud.cobro_monto_clp, Decimal('35700'))
        self.assertEqual(solicitud.total, Decimal('35700'))
        self.assertEqual(Pago.objects.values().get(pk=pago.pk), pago_antes)
