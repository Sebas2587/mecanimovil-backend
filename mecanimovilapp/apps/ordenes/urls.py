from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    SolicitudServicioViewSet, LineaServicioViewSet,
    CarritoAgendamientoViewSet, AgendamientoViewSet,
    ProveedorOrdenesViewSet,
    SolicitudPublicaViewSet, OfertaProveedorViewSet, ChatSolicitudViewSet,
    validar_disponibilidad_taller, validar_disponibilidad_mecanico,
    obtener_configuracion_precio, calcular_precio_detallado
)
from .views_asistente_agendamiento import AsistenteAgendamientoViewSet
from .views_cita_agenda_personal import CitaAgendaPersonalViewSet, ProveedorAgendaViewSet
from .views_guias_reparacion import GuiaReparacionGuardadaViewSet
from . import views_ficha_edicion_v7
from .views_cotizacion_canal import CotizacionCanalViewSet, CotizacionCanalPlantillaViewSet
from .views_proveedor_repuestos import PrecioProveedorTallerViewSet, ProveedorRepuestosViewSet
from .views_cotizacion_publica import (
    CotizacionPublicaAceptarView,
    CotizacionPublicaDetailView,
    CotizacionPublicaPdfView,
    CotizacionPublicaAgendarView,
    CotizacionPublicaCalcularView,
    CotizacionPublicaDisponibilidadView,
    CotizacionPublicaRechazarView,
)
from .views_vitrina_repuestos import (
    VitrinaRepuestosDetailView,
    VitrinaRepuestosSeleccionarView,
)
from .views_pipeline_comercial import PipelineComercialViewSet
from .views_vista_taller import VistaTallerLimpiarView, VistaTallerOcultarView
from .views_caja import CajaCostoView, CajaCobroManualView, CajaPeriodoView

app_name = 'ordenes'

# Router para ViewSets
router = DefaultRouter()
router.register(r'solicitudes', SolicitudServicioViewSet, basename='solicitud')
router.register(r'lineas', LineaServicioViewSet, basename='linea')
router.register(r'carritos', CarritoAgendamientoViewSet, basename='carrito')
router.register(r'agendamiento', AgendamientoViewSet, basename='agendamiento')
router.register(r'proveedor-ordenes', ProveedorOrdenesViewSet, basename='proveedor-ordenes')
router.register(r'solicitudes-publicas', SolicitudPublicaViewSet, basename='solicitud-publica')
router.register(r'ofertas', OfertaProveedorViewSet, basename='oferta')
router.register(r'chat-solicitudes', ChatSolicitudViewSet, basename='chat-solicitud')
router.register(
    r'asistente-agendamiento',
    AsistenteAgendamientoViewSet,
    basename='asistente-agendamiento',
)
router.register(
    r'citas-agenda-personal',
    CitaAgendaPersonalViewSet,
    basename='citas-agenda-personal',
)
router.register(
    r'proveedor-agenda',
    ProveedorAgendaViewSet,
    basename='proveedor-agenda',
)
router.register(
    r'guias-reparacion-guardadas',
    GuiaReparacionGuardadaViewSet,
    basename='guias-reparacion-guardadas',
)
router.register(
    r'cotizaciones-canal-plantillas',
    CotizacionCanalPlantillaViewSet,
    basename='cotizaciones-canal-plantillas',
)
router.register(
    r'cotizaciones-canal',
    CotizacionCanalViewSet,
    basename='cotizaciones-canal',
)
router.register(
    r'pipeline-comercial',
    PipelineComercialViewSet,
    basename='pipeline-comercial',
)
router.register(
    r'proveedores-repuestos',
    ProveedorRepuestosViewSet,
    basename='proveedores-repuestos',
)
router.register(
    r'mis-precios-repuestos',
    PrecioProveedorTallerViewSet,
    basename='mis-precios-repuestos',
)

# RUTAS DE DISPONIBILIDAD ELIMINADAS - REEMPLAZADAS POR ENDPOINTS EN USUARIOS APP
# Los horarios ahora se manejan desde:
# - /api/usuarios/talleres/{id}/horarios_disponibles/
# - /api/usuarios/mecanicos-domicilio/{id}/horarios_disponibles/

urlpatterns = [
    path('ficha-vehiculo-v7/', views_ficha_edicion_v7.ficha_vehiculo_v7, name='ficha-vehiculo-v7'),
    path('ficha-vehiculo-v7/kilometraje/', views_ficha_edicion_v7.kilometraje_ficha_v7, name='ficha-vehiculo-v7-kilometraje'),
    path('ficha-vehiculo-v7/cotizacion/<int:pk>/', views_ficha_edicion_v7.detalle_historial_v7, name='ficha-vehiculo-v7-detalle'),
    path('cotizaciones-canal/<int:pk>/edicion-v7/', views_ficha_edicion_v7.edicion_cotizacion_v7, name='edicion-cotizacion-v7'),
    path('cotizaciones-canal/<int:pk>/edicion-v7/calcular/', views_ficha_edicion_v7.calcular_edicion_v7, name='edicion-cotizacion-v7-calcular'),
    path('caja/', CajaPeriodoView.as_view(), name='caja-periodo'),
    path('caja/cobros/', CajaCobroManualView.as_view(), name='caja-cobro-manual'),
    path('caja/costos/', CajaCostoView.as_view(), name='caja-costo'),
    path('vista-taller/limpiar/', VistaTallerLimpiarView.as_view(), name='vista-taller-limpiar'),
    path('vista-taller/ocultar/', VistaTallerOcultarView.as_view(), name='vista-taller-ocultar'),
    # Incluir rutas del router
    path('', include(router.urls)),
    
    # Endpoints para validación de disponibilidad (DEPRECADOS, mantienen compatibilidad)
    path('validar_disponibilidad/', validar_disponibilidad_taller, name='validar_disponibilidad_taller'),
    path('validar_disponibilidad_mecanico/', validar_disponibilidad_mecanico, name='validar_disponibilidad_mecanico'),
    
    # Endpoints para configuración de precios
    path('configuracion_precio/', obtener_configuracion_precio, name='configuracion_precio'),
    path('calcular_precio/', calcular_precio_detallado, name='calcular_precio'),
    path(
        'cotizaciones-publicas/<str:token>/',
        CotizacionPublicaDetailView.as_view(),
        name='cotizacion-publica-detail',
    ),
    path(
        'cotizaciones-publicas/<str:token>/pdf/',
        CotizacionPublicaPdfView.as_view(),
        name='cotizacion-publica-pdf',
    ),
    path(
        'cotizaciones-publicas/<str:token>/aceptar/',
        CotizacionPublicaAceptarView.as_view(),
        name='cotizacion-publica-aceptar',
    ),
    path(
        'cotizaciones-publicas/<str:token>/rechazar/',
        CotizacionPublicaRechazarView.as_view(),
        name='cotizacion-publica-rechazar',
    ),
    path(
        'cotizaciones-publicas/<str:token>/calcular/',
        CotizacionPublicaCalcularView.as_view(),
        name='cotizacion-publica-calcular',
    ),
    path(
        'cotizaciones-publicas/<str:token>/disponibilidad/',
        CotizacionPublicaDisponibilidadView.as_view(),
        name='cotizacion-publica-disponibilidad',
    ),
    path(
        'cotizaciones-publicas/<str:token>/agendar/',
        CotizacionPublicaAgendarView.as_view(),
        name='cotizacion-publica-agendar',
    ),
    path(
        'vitrinas-repuestos/<str:token>/',
        VitrinaRepuestosDetailView.as_view(),
        name='vitrina-repuestos-detail',
    ),
    path(
        'vitrinas-repuestos/<str:token>/seleccionar/',
        VitrinaRepuestosSeleccionarView.as_view(),
        name='vitrina-repuestos-seleccionar',
    ),
] 