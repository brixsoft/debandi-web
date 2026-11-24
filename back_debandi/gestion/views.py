from rest_framework import viewsets, filters, status
from rest_framework.decorators import action, api_view, permission_classes, authentication_classes
from rest_framework.response import Response
from rest_framework.exceptions import APIException
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework_simplejwt.tokens import RefreshToken, AccessToken
from rest_framework_simplejwt.exceptions import TokenError
from django_filters.rest_framework import DjangoFilterBackend
from django.db import transaction, connection, models
from django.db.models import Q, Min, Max, Value
from django.db.models.functions import Replace
from datetime import datetime
from django.http import FileResponse, JsonResponse
from django.core.mail import send_mail
from django.conf import settings
from django.utils import timezone
from decimal import Decimal, InvalidOperation
from .services.excel_service import ExcelService
from .services.pdf_service import PDFService
from .services.cuenta_corriente_service import CuentaCorrienteService
from .services.saldos_service import SaldosService
from .services.ventas_service import VentasService
from .services.comprobante_service import ComprobanteService
from .services.recibo_service import ReciboService
from rest_framework.permissions import BasePermission
from .permissions import SimpleJWTAuthentication, APIKeyAuthentication, IsAuthenticatedWithJWTOrAPIKey
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt
import json
import re
import logging
import threading
import time

logger = logging.getLogger(__name__)

from .models import (
    Provincia, Localidad, Zona, Marca, Rubro, SubRubro, Articulo,
    Clientes, Favoritos, CarritoItem, Pedidos, DetallePedido,
    CuentaBancaria, General, Usuario, Vendedor, Registro, Novedades,
    TipoComprobantes, Comprobante, DetalleComprobante
)
from .serializers import (
    ProvinciaSerializer, LocalidadSerializer, LocalidadFrontendSerializer, ZonaSerializer,
    MarcaSerializer, RubroSerializer, SubrubroSerializer, ArticuloSerializer, ArticuloFrontendSerializer, NovedadesSerializer,
    ClientesSerializer, VendedorSerializer, FavoritosSerializer, CarritoItemSerializer,
    PedidosSerializer, PedidosCompletoSerializer, PedidosCreateUpdateSerializer,
    DetallePedidoSerializer, DetallePedidoWriteSerializer,
    CuentaBancariaSerializer, GeneralSerializer, UsuarioSerializer, RegistroSerializer,
    TipoComprobantesSerializer, ComprobanteSerializer
)
from .filters import ArticuloFilterSet, SubrubroFilterSet


class _RequireRealAuth(BasePermission):
    """Igual que IsAuthenticatedWithJWTOrAPIKey pero sin el bypass de
    API_DEBUG_MODE: reg_clavf (contraseña en texto plano) no debe quedar
    visible ni en local con la API abierta para el resto de los endpoints."""
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)


# ================================================================
# PAGINACIÓN
# ================================================================

class StandardPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100  # Reducido de 5000 para evitar cargas masivas accidentales


# ================================================================
# BASE VIEWSET
# ================================================================

class BaseViewSet(viewsets.ModelViewSet):
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    pagination_class = StandardPagination


# ================================================================
# 🔥 MIXIN BULK CREATE (FIX FK)
# ================================================================

class BulkCreateMixin:
    lookup_field_name = None

    def create(self, request, *args, **kwargs):
        data = request.data

        if not isinstance(data, list):
            data = [data]

        resultados = []

        for item in data:
            try:
                if not item.get(self.lookup_field_name):
                    resultados.append({
                        "error": f"Falta campo {self.lookup_field_name}",
                        "data": item
                    })
                    continue

                model = self.queryset.model
                data_item = item.copy()

                # 🔥 FIX CLAVE: convertir FK a *_id
                for field in model._meta.fields:
                    if field.is_relation and field.many_to_one:
                        fk_name = field.name  # ej: pci_codi
                        if fk_name in data_item:
                            data_item[f"{fk_name}_id"] = data_item.pop(fk_name)

                obj, created = model.objects.update_or_create(
                    **{self.lookup_field_name: data_item[self.lookup_field_name]},
                    defaults={k: v for k, v in data_item.items() if v is not None}
                )

                resultados.append({
                    "id": getattr(obj, self.lookup_field_name),
                    "created": created
                })

            except Exception as e:
                resultados.append({
                    "error": str(e),
                    "data": item
                })

        return Response(resultados, status=status.HTTP_200_OK)


# ================================================================
# UBICACIONES
# ================================================================

class ProvinciaViewSet(BulkCreateMixin, BaseViewSet):
    queryset = Provincia.objects.all()
    serializer_class = ProvinciaSerializer
    lookup_field_name = "pci_codi"


class LocalidadViewSet(BulkCreateMixin, BaseViewSet):
    queryset = Localidad.objects.all()
    pagination_class = None
    serializer_class = LocalidadSerializer
    lookup_field_name = "loc_codi"

    @action(detail=False, methods=['get'])
    def frontend(self, request):
        """GET /localidades/frontend/ - Retorna con camelCase"""
        serializer = LocalidadFrontendSerializer(self.get_queryset(), many=True)
        return Response(serializer.data)


class ZonaViewSet(BulkCreateMixin, BaseViewSet):
    queryset = Zona.objects.all()
    serializer_class = ZonaSerializer
    lookup_field_name = "zon_codi"


# ================================================================
# CATÁLOGO
# ================================================================

class MarcaViewSet(BulkCreateMixin, BaseViewSet):
    queryset = Marca.objects.all()
    serializer_class = MarcaSerializer
    lookup_field_name = "mar_codi"
    search_fields = ['mar_nomb']
    ordering = ['mar_nomb']
    permission_classes = [AllowAny]  # ✅ Público: marcas visibles sin API Key
    authentication_classes = []
    


class RubroViewSet(BulkCreateMixin, BaseViewSet):
    queryset = Rubro.objects.all()
    serializer_class = RubroSerializer
    lookup_field_name = "rub_codi"
    search_fields = ['rub_nomb']
    ordering = ['rub_nomb']
    permission_classes = [AllowAny]  # ✅ Público: rubros visibles sin API Key
    authentication_classes = []


class SubrubroViewSet(BulkCreateMixin, BaseViewSet):
    queryset = SubRubro.objects.all()
    serializer_class = SubrubroSerializer
    lookup_field_name = "sru_codi"
    filterset_class = SubrubroFilterSet  # ✅ Usar FilterSet personalizado
    search_fields = ['sru_nomb', 'rub_codi__rub_nomb']
    ordering = ['rub_codi', 'sru_nomb']
    authentication_classes = []

    @action(detail=False, methods=['get'])
    def por_rubro(self, request):
        """GET /subrubros/por_rubro/?rub_codi=1 - Retorna subrubros de un rubro"""
        rub_codi = request.query_params.get('rub_codi')
        if not rub_codi:
            return Response([], status=status.HTTP_200_OK)
        
        try:
            rub_codi = int(rub_codi)
        except (ValueError, TypeError):
            return Response([], status=status.HTTP_200_OK)
        
        subrubros = SubRubro.objects.filter(rub_codi_id=rub_codi)
        serializer = self.get_serializer(subrubros, many=True)
        return Response(serializer.data)


class ArticuloViewSet(BulkCreateMixin, BaseViewSet):
    queryset = Articulo.objects.all()
    serializer_class = ArticuloSerializer
    permission_classes = [AllowAny]  # ✅ Público: productos visibles sin API Key
    lookup_field_name = "art_codi"
    filterset_class = ArticuloFilterSet  # ✅ Usar FilterSet personalizado
    search_fields = ['art_nomb', 'art_codi', 'art_cn', 'art_palac', 'mar_codi__mar_nomb']
    ordering_fields = ['art_nomb', 'art_pnet', 'art_fchc']
    ordering = ['art_nomb']
    authentication_classes = []

    def _access_token(self):
        """
        AccessToken válido del header Authorization, o None si no hay / es inválido.
        No se usa SimpleJWTAuthentication porque el JWT del cliente lleva
        user_id=cli_codi (no un User de Django) y esa clase responde 401 al no
        encontrar el usuario.
        """
        auth_header = self.request.META.get('HTTP_AUTHORIZATION', '')
        if not auth_header.startswith('Bearer '):
            return None
        try:
            return AccessToken(auth_header[7:].strip())
        except TokenError:
            return None

    def _incluir_precios_export(self):
        """
        Para exportar-pdf / exportar-excel: sin token (público) → sin precios
        (ni neto ni final); token válido → con precios. Si manda un token pero
        es inválido/vencido devuelve None y la vista responde 401 para que el
        frontend lo renueve y reintente, en vez de bajarle el catálogo sin
        precios a un cliente logueado.
        """
        if not self.request.META.get('HTTP_AUTHORIZATION', '').startswith('Bearer '):
            return False
        if self._access_token() is None:
            return None
        return True

    def _incluir_ocultos(self):
        """
        True si la request pide ?incluir_ocultos=1 y viene de un vendedor activo
        (JWT con claim 'vendedor_suplantante'). Lo usa el Panel de Vendedor para ver
        y exportar también los artículos con art_visw=False. El vendedor navegando la
        tienda como cliente no manda el parámetro, así que ahí siguen ocultos.
        """
        if self.request.query_params.get('incluir_ocultos') not in ('1', 'true'):
            return False
        token = self._access_token()
        if token is None:
            return False
        ven_codi = token.get('vendedor_suplantante')
        if not ven_codi:
            return False
        return Vendedor.objects.filter(ven_codi=ven_codi, ven_actv=1).exists()

    def get_queryset(self):
        """
        Oculta artículos con art_visw=False/NULL (S/N-vacío desde el importador) en
        todas las lecturas públicas del catálogo. retrieve/update/partial_update/destroy
        quedan sin filtrar para no bloquear la gestión interna (Django admin) de artículos ocultos.
        El Panel de Vendedor ve todos (ver _incluir_ocultos).
        """
        queryset = super().get_queryset()
        if self.action not in ('retrieve', 'update', 'partial_update', 'destroy') and not self._incluir_ocultos():
            queryset = queryset.filter(art_visw=True)
        return queryset

    @action(detail=False, methods=['get'])
    def carrusel(self, request):
        """GET /articulos/carrusel/ - Solo artículos marcados para carrusel (art_carru=True)"""
        queryset = self.get_queryset().filter(art_carru=True)
        serializer = self.get_serializer(queryset, many=True, context={'request': request})
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def frontend(self, request):
        """GET /articulos/frontend/ - Retorna con camelCase"""
        queryset = self.filter_queryset(self.get_queryset())
        serializer = ArticuloFrontendSerializer(queryset, many=True, context={'request': request})
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def activos(self, request):
        """GET /articulos/activos/ - Solo artículos activos y visibles"""
        queryset = self.get_queryset().filter(art_acti=True, art_visw=True)
        serializer = self.get_serializer(queryset, many=True, context={'request': request})
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def precios(self, request):
        """GET /articulos/precios/ - Retorna min y max de precios globales del catálogo"""
        queryset = self.get_queryset()
        precios = queryset.aggregate(
            min_price=Min('art_pfin'),
            max_price=Max('art_pfin')
        )
        return Response({
            'min_price': float(precios['min_price'] or 0),
            'max_price': float(precios['max_price'] or 0)
        })

    @action(
        detail=False, methods=['get'], url_path='exportar-excel',
        permission_classes=[AllowAny],
    )
    def exportar_excel(self, request):
        """GET /articulos/exportar-excel/ - Exporta todos los artículos a Excel.
        al publico sin iniciar sesion no incluye precios"""
        incluir_precios = self._incluir_precios_export()
        if incluir_precios is None:
            return Response({'detail': 'Token inválido o vencido'}, status=status.HTTP_401_UNAUTHORIZED)
        try:
            excel_file = ExcelService.generar_excel(
                incluir_precios=incluir_precios, incluir_ocultos=self._incluir_ocultos()
            )

            # Crear respuesta con descarga
            response = FileResponse(
                excel_file,
                as_attachment=True,
                filename=f"articulos_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            return response
        except Exception as e:
            return Response(
                {'error': f'Error al generar Excel: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(
        detail=False, methods=['get'], url_path='exportar-pdf',
        permission_classes=[AllowAny],
    )
    def exportar_pdf(self, request):
        """GET /articulos/exportar-pdf/ - Exporta todos los artículos a PDF.
        al publico sin iniciar sesion no incluye precios"""
        incluir_precios = self._incluir_precios_export()
        if incluir_precios is None:
            return Response({'detail': 'Token inválido o vencido'}, status=status.HTTP_401_UNAUTHORIZED)
        try:
            pdf_file = PDFService.generar_pdf(
                incluir_precios=incluir_precios, incluir_ocultos=self._incluir_ocultos()
            )

            # Crear respuesta con descarga
            response = FileResponse(
                pdf_file,
                as_attachment=True,
                filename=f"articulos_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf",
                content_type='application/pdf'
            )
            return response
        except Exception as e:
            return Response(
                {'error': f'Error al generar PDF: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


# ================================================================
# NOVEDADES
# ================================================================

class NovedadesViewSet(BaseViewSet):
    """
    ViewSet para gestionar novedades y secciones especiales.
    - GET /novedades/ - Listar todas las novedades
    - POST /novedades/ - Crear nueva novedad
    - GET /novedades/{id}/ - Obtener una novedad específica
    - PUT /novedades/{id}/ - Actualizar una novedad
    - DELETE /novedades/{id}/ - Eliminar una novedad
    - GET /novedades/publicadas/ - Listar novedades activas (para frontend)
    """
    serializer_class = NovedadesSerializer
    permission_classes = [AllowAny]
    search_fields = ['nov_nomb', 'nov_codi']
    ordering_fields = ['nov_codi', 'nov_nomb', 'nov_fechi']
    filterset_fields = ['nov_bann', 'nov_prodr', 'nov_cate', 'nov_acti']
    
    def get_queryset(self):
        """Override queryset para filtrar por estado"""
        # Obtener todas para admin
        return Novedades.objects.all().order_by('-nov_fechi')
    
    @action(detail=False, methods=['get'], permission_classes=[AllowAny], url_path='publicadas')
    def publicadas(self, request):
        """Retorna solo las novedades ACTIVAS (nov_acti=True, nov_bann=False) sin banners"""
        novedades = Novedades.objects.filter(nov_acti=True, nov_bann=False).order_by('-nov_fechi')
        serializer = self.get_serializer(novedades, many=True)
        return Response(serializer.data)
    
    def create(self, request, *args, **kwargs):
        """Override create para devolver serializer correcto con nov_img_url"""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)
    
    def update(self, request, *args, **kwargs):
        """Override update para devolver serializer correcto con nov_img_url"""
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(serializer.data)


# ================================================================
# PERSONAS
# ================================================================

class RegistroViewSet(BulkCreateMixin, BaseViewSet):
    """
    ViewSet para gestionar registros de nuevos clientes.
    - GET /registros/ - Listar todos los registros
    - POST /registros/ - Crear nuevo registro
    - GET /registros/{id}/ - Obtener un registro
    - PATCH /registros/{id}/ - Actualizar registro (incluido cambiar reg_clie)
    - DELETE /registros/{id}/ - Eliminar registro
    
    Nota: Registro y Clientes son tablas separadas sin relación automática.
    """
    queryset = Registro.objects.all()
    serializer_class = RegistroSerializer
    lookup_field_name = "reg_codi"
    filterset_fields = ['reg_clie', 'reg_exp']
    search_fields = ['reg_nomb', 'reg_doc', 'reg_direE', 'reg_cuit', 'reg_emai', 'reg_celu']
    ordering = ['reg_codi'] #['-reg_fchc']
    # Sin SessionAuthentication: una sesión de admin logueada en el navegador
    # no debe alcanzar para ver reg_clavf (contraseña en texto plano) desde
    # el Browsable API. Solo JWT o API Key (los que usan el front y los
    # scripts de export) autentican acá.
    authentication_classes = [SimpleJWTAuthentication, APIKeyAuthentication]

    def get_permissions(self):
        """create (auto-registro) es público; el resto (listar/exportar a
        GeneXus, incluye reg_clavf en texto plano) requiere JWT o API Key
        real, incluso con API_DEBUG_MODE=True."""
        if self.action == 'create':
            return [AllowAny()]
        return [_RequireRealAuth()]

    def get_authenticators(self):
        """En 'create' no hay que autenticar nada: es un endpoint público y,
        si el navegador manda un JWT viejo/inválido (p.ej. de un cliente cuyo
        cli_codi no coincide con ningún usuario real de Django), DRF corre la
        autenticación antes que los permisos y devuelve 401 'Usuario no
        encontrado' aunque la acción sea AllowAny.

        OJO: DRF arma esta lista de autenticadores ANTES de fijar
        `self.action` (lo hace recién después, en
        ViewSetMixin.initialize_request), así que acá no podemos confiar en
        `self.action` todavía y hay que resolver la acción a mano a partir
        del método HTTP, igual que hace DRF internamente."""
        action = getattr(self, 'action', None)
        if action is None and getattr(self, 'request', None) is not None:
            action = getattr(self, 'action_map', {}).get(self.request.method.lower())
        if action == 'create':
            return []
        return super().get_authenticators()

    def create(self, request, *args, **kwargs):
        """POST /registros/ - Crear nuevo registro"""
        data = request.data.copy() if hasattr(request, 'data') else request.POST.copy()
        
        # Validar campos requeridos
        required_fields = ['reg_nomb', 'reg_direE', 'reg_civa', 'reg_cuit', 'reg_emai', 'reg_celu', 'reg_clav']
        for field in required_fields:
            if not data.get(field):
                return Response(
                    {'error': f'{field} es requerido'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        
        # Verificar email único en Registros
        if Registro.objects.filter(reg_emai=data.get('reg_emai')).exists():
            return Response(
                {'error': 'El email ya está registrado en el sistema, espere a que lo aprueben.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Verificar que el email no exista en Clientes (evitar duplicados)
        if Clientes.objects.filter(cli_emai=data.get('reg_emai')).exists():
            return Response(
                {'error': 'El email ya existe como cliente en el sistema'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)

        # reg_codi es AutoField: lo asigna la base de datos, incremental y
        # nunca se repite aunque se borren registros (igual que ped_codi).
        registro = serializer.save()
        
        # Re-serializar para obtener los datos exactos guardados
        response_serializer = self.get_serializer(registro)
        
        # ================================================================
        # ENVIAR NOTIFICACIÓN POR EMAIL (en thread separado)
        # ================================================================
        
        def send_registration_email():
            """Enviar email de notificación de registro en background"""
            try:
                # Construir el cuerpo del email
                fecha_registro = registro.reg_fchc.strftime('%d/%m/%Y %H:%M') if registro.reg_fchc else 'N/A'
                
                email_body = f"""
Nuevo registro web pendiente de aprobación

ID Registro: {registro.reg_codi}

Nombre: {registro.reg_nomb}

Dirección de Entrega: {registro.reg_direE}
CUIT: {registro.reg_cuit}
Email: {registro.reg_emai}
Teléfono: {registro.reg_celu}
Fecha de Registro: {fecha_registro}

Este registro está pendiente de aprobación.
Revisa en el sistema para procesar esta solicitud.

Saludos,
Sistema Ferreterera Debandi
                """
                
                # Enviar el correo con fail_silently=True para no lanzar excepciones
                send_mail(
                    subject='Nuevo Registro WEB',
                    message=email_body,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=['soporte@ferreteradebandi.online'],
                    fail_silently=True,  # No lanza excepciones si falla
                )
                
                logger.info(f"✓ Email de notificación enviado para registro {registro.reg_codi}")
            
            except Exception as e:
                # Capturar cualquier error no previsto
                logger.error(
                    f"✗ Error enviando email para registro {registro.reg_codi}: {str(e)}",
                    exc_info=True
                )
        
        # Iniciar thread para enviar email sin bloquear respuesta
        email_thread = threading.Thread(target=send_registration_email, daemon=True)
        email_thread.start()
        
        # Responder inmediatamente con HTTP 201 (registro ya guardado)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)

    # La aprobación de un Registro (transición reg_clie False -> True: enviar
    # el correo de aprobación, sin borrar el Registro ni crear el Cliente,
    # que lo da de alta GeneXus) se maneja centralizada en signals.py, disparada por
    # Model.save() sin importar el origen (API, admin de Django, shell,
    # scripts).

    @action(detail=False, methods=['post'])
    def marcar_exportados(self, request):
        """
        POST /registros/marcar_exportados/
        Body: {"reg_codis": [1, 2, 3]}
        """
        from django.utils import timezone

        reg_codis = request.data.get('reg_codis', [])

        if not reg_codis or not isinstance(reg_codis, list):
            return Response(
                {'error': 'Se requiere lista de reg_codis'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            reg_codis = [int(x) for x in reg_codis]
        except (ValueError, TypeError):
            return Response(
                {'error': 'reg_codis debe contener solo enteros'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Se guarda registro por registro (en vez de un bulk .update()) para
        # que se disparen los signals de pre_save/post_save de Registro
        # (ver signals.py), igual que hace el admin de Django: envía el
        # correo de aprobación (el Cliente lo crea GeneXus) al pasar
        # reg_clie de False a True (el Registro no se borra).
        registros = list(Registro.objects.filter(reg_codi__in=reg_codis, reg_clie=False))

        updated_count = 0
        for registro in registros:
            registro.reg_clie = True
            registro.save()
            updated_count += 1

        return Response({
            'success': True,
            'message': f'{updated_count} registros marcados como exportados',
            'updated_count': updated_count,
            'timestamp': timezone.now().isoformat()
        }, status=status.HTTP_200_OK)


class ClientesViewSet(BulkCreateMixin, BaseViewSet):
    """Clientes compradores"""
    queryset = Clientes.objects.all()
    serializer_class = ClientesSerializer
    lookup_field_name = "cli_codi"
    # 'ven_codi' se filtra a mano en get_queryset (para poder aplicar la
    # excepción de Vendedor Gerente sin cartera asignada); si quedara en
    # filterset_fields, DjangoFilterBackend volvería a filtrar por el
    # ven_codi crudo del query param después de get_queryset, pisando el
    # bypass calculado ahí.
    # 'cli_acti' también se filtra a mano (ver get_queryset): al ser
    # nullable, el filtro automático de DjangoFilterBackend con cli_acti=false
    # no matchea los registros con cli_acti=NULL, que la UI también
    # considera "Inhabilitado".
    filterset_fields = ['loc_codi', 'zon_codi']
    # La búsqueda (?search=) se resuelve a mano en get_queryset: por nombre,
    # email o CUIT, este último ignorando guiones/espacios para que
    # "30-71699661-8" y "30716996618" matcheen igual sin importar cómo esté
    # guardado. Sin search_fields, SearchFilter no vuelve a filtrar encima.
    search_fields = []
    ordering = ['cli_nomb']
    permission_classes = [AllowAny]
    authentication_classes = []

    def _filtrar_por_vendedor(self, queryset):
        # Si hay un parámetro ven_codi (vendedor), filtrar por ese vendedor,
        # salvo que sea un Vendedor Gerente (ven_gere=True): en ese caso ve
        # TODOS los clientes, tenga o no cartera propia asignada.
        ven_codi = self.request.query_params.get('ven_codi')
        if ven_codi:
            try:
                ven_codi_int = int(ven_codi)
                es_gerente = Vendedor.objects.filter(
                    ven_codi=ven_codi_int, ven_gere=True
                ).exists()
                if not es_gerente:
                    queryset = queryset.filter(ven_codi_id=ven_codi_int)
            except (ValueError, TypeError):
                pass
        return queryset

    def get_queryset(self):
        """
        Filtrar clientes por vendedor si es un vendedor logueado
        """
        queryset = self._filtrar_por_vendedor(super().get_queryset())

        # Filtrar por estado de cuenta (habilitado/inhabilitado). cli_acti
        # es nullable, y la UI trata NULL igual que False ("Inhabilitado"),
        # por eso cli_acti=false debe incluir también los NULL.
        cli_acti = self.request.query_params.get('cli_acti')
        if cli_acti is not None:
            cli_acti_lower = cli_acti.strip().lower()
            if cli_acti_lower in ('true', '1'):
                queryset = queryset.filter(cli_acti=True)
            elif cli_acti_lower in ('false', '0'):
                queryset = queryset.filter(
                    Q(cli_acti=False) | Q(cli_acti__isnull=True)
                )

        # Búsqueda por nombre, CUIT o email (cada palabra debe matchear en
        # alguno de los tres campos, igual que SearchFilter).
        search = (self.request.query_params.get('search') or '').strip()
        if search:
            queryset = queryset.annotate(
                cuit_digits=Replace(
                    Replace('cli_cuit', Value('-'), Value('')),
                    Value(' '), Value('')
                )
            )
            for term in search.split():
                cond = Q(cli_nomb__icontains=term) | Q(cli_emai__icontains=term)
                cuit_term = re.sub(r'[\s-]', '', term)
                if cuit_term:
                    cond |= Q(cuit_digits__icontains=cuit_term)
                queryset = queryset.filter(cond)

        # Filtros de pedidos web (panel vendedor): para ver qué clientes de la
        # cartera/zona pidieron (compradores) o no pidieron (no compradores).
        #   ped_modo=con|sin     -> compradores / no compradores (default: con)
        #   ped_pend=true        -> solo pedidos pendientes (ped_exp=False)
        #   ped_desde / ped_hasta=AAAA-MM-DD -> pedidos de ese rango
        # Las condiciones se aplican sobre el MISMO pedido (pendiente y dentro
        # del rango). Con subconsulta (cli_codi__in) para no duplicar clientes.
        # cli_codi__isnull=False: un NULL en la subconsulta haría que el NOT IN
        # de "sin" no devuelva ningún cliente.
        pedidos = Pedidos.objects.filter(cli_codi__isnull=False)
        ped_modo = (self.request.query_params.get('ped_modo') or '').strip().lower()
        hay_filtro_pedidos = ped_modo in ('con', 'sin')
        ped_pend = (self.request.query_params.get('ped_pend') or '').strip().lower()
        if ped_pend in ('true', '1'):
            pedidos = pedidos.filter(ped_exp=False)
            hay_filtro_pedidos = True
        for param, lookup in (('ped_desde', 'ped_fech__gte'), ('ped_hasta', 'ped_fech__lte')):
            valor = (self.request.query_params.get(param) or '').strip()
            if valor:
                try:
                    pedidos = pedidos.filter(**{lookup: datetime.strptime(valor, '%Y-%m-%d').date()})
                    hay_filtro_pedidos = True
                except ValueError:
                    pass
        if ped_modo == 'sin':
            queryset = queryset.exclude(cli_codi__in=pedidos.values('cli_codi'))
        elif hay_filtro_pedidos:
            queryset = queryset.filter(cli_codi__in=pedidos.values('cli_codi'))

        return queryset

    def list(self, request, *args, **kwargs):
        """
        Listado usado por el panel vendedor/clientes (ver VendedorContext.
        getClientes) para cargar/buscar/filtrar/paginar su cartera. Si el
        vendedor de la sesión fue dado de baja (ven_actv=0) mientras
        navegaba ese panel, cortamos acá con el mismo código VENDEDOR_INACTIVO
        que ya usan carrito_manage/crear_pedido_desde_carrito, para que
        ApiService fuerce el logout+refresh apenas el vendedor busque,
        filtre, cambie de página o vuelva a entrar a la sección.
        """
        vendedor_error = _vendedor_suplantante_bloqueado(request, as_drf=True)
        if vendedor_error:
            return vendedor_error
        return super().list(request, *args, **kwargs)

    @action(detail=False, methods=['get'], url_path='filtros')
    def filtros(self, request):
        """
        GET /clientes/filtros/?ven_codi=X
        Opciones para los filtros de Zona y Localidad del panel vendedor
        (independientes entre sí): solo las zonas/localidades que tienen
        clientes en la cartera del vendedor (o de todos, si es Gerente).
        """
        vendedor_error = _vendedor_suplantante_bloqueado(request, as_drf=True)
        if vendedor_error:
            return vendedor_error

        cartera = self._filtrar_por_vendedor(Clientes.objects.all())

        zonas = (
            cartera.filter(zon_codi__isnull=False)
            .values('zon_codi', 'zon_codi__zon_nomb')
            .distinct()
            .order_by('zon_codi__zon_nomb')
        )

        localidades = (
            cartera.filter(loc_codi__isnull=False)
            .values('loc_codi', 'loc_codi__loc_nomb')
            .distinct()
            .order_by('loc_codi__loc_nomb')
        )

        return Response({
            'zonas': [
                {'zon_codi': z['zon_codi'], 'zon_nomb': z['zon_codi__zon_nomb']}
                for z in zonas
            ],
            'localidades': [
                {'loc_codi': l['loc_codi'], 'loc_nomb': l['loc_codi__loc_nomb']}
                for l in localidades
            ],
        })

    # El envío del correo de activación (transición cli_acti False -> True)
    # se maneja centralizado en signals.py, disparado por Model.save() sin
    # importar el origen (API, admin de Django, shell, scripts).


class VendedorViewSet(BulkCreateMixin, BaseViewSet):
    queryset = Vendedor.objects.all()
    serializer_class = VendedorSerializer
    lookup_field_name = "ven_codi"
    filterset_fields = ['ven_actv', 'loc_codi']
    search_fields = ['ven_nomb', 'ven_doc', 'ven_emai']
    ordering = ['ven_nomb']


# ================================================================
# FAVORITOS Y CARRITO
# ================================================================

class FavoritosViewSet(BaseViewSet):
    queryset = Favoritos.objects.all()
    serializer_class = FavoritosSerializer
    filterset_fields = ['cli_codi']
    ordering = ['-fav_fecha']
    permission_classes = [AllowAny]  # ✅ permissions.py maneja la autenticación
    authentication_classes = []

    def get_queryset(self):
        """
        Filtrar favoritos por cliente
        Si se proporciona cli_codi en query params, usarlo
        Si no, retornar todos (para admin)
        """
        queryset = Favoritos.objects.all()
        cli_codi = self.request.query_params.get('cli_codi')
        
        if cli_codi:
            try:
                cli_codi = int(cli_codi)
                queryset = queryset.filter(cli_codi_id=cli_codi)
            except (ValueError, TypeError):
                pass
        
        return queryset.order_by('-fav_fecha')

    def create(self, request, *args, **kwargs):
        """
        POST /favoritos/ - Crear favorito para un cliente específico
        Requiere art_codi y cli_codi en el request
        """
        data = request.data.copy() if hasattr(request, 'data') else request.POST.copy()
        
        # Validar que se proporcione art_codi
        if 'art_codi' not in data or not data.get('art_codi'):
            return Response(
                {'error': 'art_codi es requerido'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Si no hay cli_codi, usar el primer cliente disponible (solo para compatibilidad)
        if 'cli_codi' not in data or not data.get('cli_codi'):
            cliente = Clientes.objects.first()
            if not cliente:
                return Response(
                    {'error': 'No hay clientes disponibles. Debe proporcionar cli_codi'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            data['cli_codi'] = cliente.cli_codi
        
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    @action(detail=False, methods=['get'])
    def cliente(self, request):
        """GET /favoritos/cliente/?cli_codi=1 - Favoritos de un cliente específico"""
        cli_codi = request.query_params.get('cli_codi')
        if not cli_codi:
            return Response([], status=status.HTTP_200_OK)
        
        try:
            cli_codi = int(cli_codi)
            favoritos = Favoritos.objects.filter(cli_codi_id=cli_codi).order_by('-fav_fecha')
            serializer = self.get_serializer(favoritos, many=True, context={'request': request})
            return Response(serializer.data)
        except (ValueError, TypeError):
            return Response([], status=status.HTTP_200_OK)


class CarritoItemViewSet(BaseViewSet):
    queryset = CarritoItem.objects.all()
    serializer_class = CarritoItemSerializer
    filterset_fields = ['cli_codi']
    ordering = ['-carr_fmod']
    pagination_class = None  # El frontend lee el carrito completo; paginado a 20 se perdían items
    permission_classes = [AllowAny]  # ✅ permissions.py maneja la autenticación
    authentication_classes = []

    def get_queryset(self):
        # Con JWT, cada uno ve solo su carrito: el cliente el suyo (ven_codi NULL)
        # y el vendedor el que arma para ese cliente. Sin JWT (admin/API Key) se ve todo.
        qs = super().get_queryset()
        hay_token, ven_codi = _carrito_token(self.request)
        if hay_token:
            qs = qs.filter(ven_codi_id=ven_codi)
        return qs

    @action(detail=False, methods=['get'])
    def cliente(self, request):
        """
        GET /carrito/cliente/?cli_codi=1 - Carrito de un cliente
        GET /carrito/cliente/?cli_codi=1&origen=cliente - El vendedor ve el
        carrito propio del cliente (solo lectura, lo usa para pedir por él).
        """
        cli_codi = request.query_params.get('cli_codi')
        if not cli_codi:
            return Response([], status=status.HTTP_200_OK)

        try:
            cli_codi = int(cli_codi)
        except (ValueError, TypeError):
            return Response([], status=status.HTTP_200_OK)

        del_cliente = _pide_carrito_del_cliente(request.query_params.get('origen'))
        if del_cliente:
            vendedor_error = _vendedor_suplantante_bloqueado(request, as_drf=True)
            if vendedor_error:
                return vendedor_error
        carrito = _carrito_items(request, cli_codi, del_cliente=del_cliente)
        serializer = self.get_serializer(carrito, many=True, context={'request': request})
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def total(self, request):
        """GET /carrito/total/?cli_codi=1 - Calcular total exacto del carrito"""
        from decimal import Decimal
        
        cli_codi = request.query_params.get('cli_codi')
        if not cli_codi:
            return Response({'total': '0.00'}, status=status.HTTP_200_OK)
        
        try:
            cli_codi = int(cli_codi)
            carrito = _carrito_items(request, cli_codi)
            
            # ✅ Usar Decimal para precisión (como en el backend)
            total = Decimal('0.00')
            for item in carrito:
                cantidad = Decimal(str(item.carr_cant))
                precio = Decimal(str(item.carr_pfin)) if item.carr_pfin else Decimal('0.00')
                total += cantidad * precio
            
            return Response({'total': str(total)}, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({'error': str(e)}, status=400)


# ================================================================
# PEDIDOS
# ================================================================

def _origen_pedido(request):
    """
    Determina si quien hace la request es un cliente o un vendedor (modo supervisor),
    leyendo el JWT del header Authorization sin exigir autenticación (los endpoints de
    pedidos siguen siendo AllowAny). Devuelve 'vendedor', 'cliente' o None si no se puede
    determinar (sin token, token inválido, o request hecha con API Key/admin).
    """
    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    if not auth_header.startswith('Bearer '):
        return None
    try:
        token = AccessToken(auth_header[7:].strip())
    except TokenError:
        # Token ausente, corrupto o vencido: el frontend debería haberlo
        # renovado con el refresh token antes de llegar acá (ver ApiService).
        return None
    if token.get('vendedor_suplantante'):
        return 'V'
    if token.get('user_type') == 'cliente':
        return 'C'
    return None


def _carrito_token(request):
    """
    Devuelve (hay_token, ven_codi) leyendo el JWT del header Authorization.
    ven_codi es el vendedor suplantante (None si es el cliente logueado directo).
    Se usa para que el carrito del cliente y el que arma un vendedor para ese
    mismo cliente sean independientes (ver CarritoItem.ven_codi).
    """
    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    if not auth_header.startswith('Bearer '):
        return False, None
    try:
        token = AccessToken(auth_header[7:].strip())
    except TokenError:
        return False, None
    return True, token.get('vendedor_suplantante')


def _carrito_items(request, cli_codi, del_cliente=False):
    """
    Items del carrito de cli_codi que pertenecen a quien hace la request.
    Con del_cliente=True, un vendedor suplantante lee el carrito propio del
    cliente (ven_codi NULL) en lugar del suyo; para un cliente no cambia nada.
    """
    _, ven_codi = _carrito_token(request)
    if del_cliente:
        ven_codi = None
    return CarritoItem.objects.filter(cli_codi_id=cli_codi, ven_codi_id=ven_codi)


def _pide_carrito_del_cliente(valor):
    """True si el parámetro origen pide el carrito propio del cliente."""
    return str(valor or '').strip().lower() == 'cliente'


def _vendedor_suplantante_bloqueado(request, as_drf=False):
    """
    Si la request viene de un vendedor suplantando a un cliente (JWT con
    claim 'vendedor_suplantante', ver vendedor_login), verifica que ese
    vendedor siga activo (ven_actv=1). Devuelve una respuesta de error si
    el vendedor fue desactivado o borrado, o None si está todo bien
    (incluye el caso de que no haya vendedor suplantante, p.ej. cliente
    logueado directo).
    """
    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    if not auth_header.startswith('Bearer '):
        return None
    try:
        token = AccessToken(auth_header[7:].strip())
    except TokenError:
        return None

    ven_codi = token.get('vendedor_suplantante')
    if not ven_codi:
        return None

    vendedor = Vendedor.objects.filter(ven_codi=ven_codi).first()
    if vendedor is None or vendedor.ven_actv != 1:
        payload = {
            'success': False,
            'detail': 'El vendedor de esta sesión está dado de baja. Volvé a iniciar sesión.',
            'code': 'VENDEDOR_INACTIVO'
        }
        if as_drf:
            return Response(payload, status=status.HTTP_403_FORBIDDEN)
        return JsonResponse(payload, status=403)

    return None


class DetallePedidoViewSet(BaseViewSet):
    queryset = DetallePedido.objects.all()
    serializer_class = DetallePedidoSerializer
    filterset_fields = ['ped_codi']
    ordering = ['ped_codi', 'dpe_codi']


class PedidosViewSet(BaseViewSet):
    queryset = Pedidos.objects.all()
    serializer_class = PedidosSerializer
    filterset_fields = ['ped_exp', 'ped_fpag']
    ordering_fields = ['ped_codi', 'ped_fech']
    ordering = ['-ped_codi']
    permission_classes = [AllowAny]  # ✅ permissions.py maneja la autenticación
    authentication_classes = []

    def get_queryset(self):
        """
        Filtrar pedidos por cliente y optimizar queries con select_related y prefetch_related
        """
        queryset = super().get_queryset().select_related(
            'cli_codi__loc_codi'
        ).prefetch_related(
            'detalles__art_codi'
        )
        cli_codi = self.request.query_params.get('cli_codi')
        
        # Si se proporciona cli_codi, filtrar por ese cliente
        if cli_codi:
            try:
                cli_codi = int(cli_codi)
                queryset = queryset.filter(cli_codi_id=cli_codi)
            except (ValueError, TypeError):
                pass
        
        return queryset

    def get_serializer_class(self):
        if self.action in ['create', 'update', 'partial_update']:
            return PedidosCreateUpdateSerializer
        # list y retrieve retornan serializer con detalles
        if self.action in ['list', 'retrieve']:
            return PedidosCompletoSerializer
        return PedidosSerializer

    def perform_create(self, serializer):
        """Registrar quién creó el pedido (cliente o vendedor) y cuándo"""
        from django.utils import timezone
        serializer.save(ped_crea=_origen_pedido(self.request), ped_fechCr=timezone.now())

    def _marcar_edicion(self, pedido, request):
        """Registrar quién hizo la última edición del pedido (cliente o vendedor) y cuándo"""
        from django.utils import timezone
        pedido.ped_edit = _origen_pedido(request)
        pedido.ped_fechEd = timezone.now()
        pedido.save(update_fields=['ped_edit', 'ped_fechEd'])

    def update(self, request, *args, **kwargs):
        """
        Permitir edición solo si el pedido está pendiente (ped_exp = False)
        """
        pedido = self.get_object()
        if not pedido.puede_modificarse():
            return Response(
                {'detail': 'No se puede editar un pedido que ya ha sido procesado.'},
                status=status.HTTP_403_FORBIDDEN
            )
        self._marcar_edicion(pedido, request)
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        """
        Permitir edición parcial solo si el pedido está pendiente (ped_exp = False)
        """
        pedido = self.get_object()
        if not pedido.puede_modificarse():
            return Response(
                {'detail': 'No se puede editar un pedido que ya ha sido procesado.'},
                status=status.HTTP_403_FORBIDDEN
            )
        self._marcar_edicion(pedido, request)
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        """
        Permitir eliminar solo si el pedido está pendiente (ped_exp = False);
        uno procesado ya fue exportado a GeneXus y borrarlo acá no lo anula allá
        """
        pedido = self.get_object()
        if not pedido.puede_modificarse():
            return Response(
                {'detail': 'No se puede eliminar un pedido que ya ha sido procesado.'},
                status=status.HTTP_403_FORBIDDEN
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=False, methods=['get'])
    def cliente(self, request):
        """GET /pedidos/cliente/?cli_codi=1 - Pedidos de un cliente"""
        cli_codi = request.query_params.get('cli_codi')
        if not cli_codi:
            return Response([], status=status.HTTP_200_OK)
        
        try:
            cli_codi = int(cli_codi)
            pedidos = Pedidos.objects.filter(cli_codi_id=cli_codi).select_related(
                'cli_codi__loc_codi'
            ).prefetch_related('detalles__art_codi')
            serializer = self.get_serializer(pedidos, many=True, context={'request': request})
            return Response(serializer.data)
        except Exception as e:
            return Response({'error': str(e)}, status=400)

    @action(detail=False, methods=['post'])
    def marcar_exportados(self, request):
        """
        POST /pedidos/marcar_exportados/
        Body: {"ped_codis": [1, 2, 3]}
        """
        from django.utils import timezone
        
        ped_codis = request.data.get('ped_codis', [])
        
        if not ped_codis or not isinstance(ped_codis, list):
            return Response(
                {'error': 'Se requiere lista de ped_codis'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            ped_codis = [int(x) for x in ped_codis]
        except (ValueError, TypeError):
            return Response(
                {'error': 'ped_codis debe contener solo enteros'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        pedidos_a_procesar = Pedidos.objects.filter(ped_codi__in=ped_codis, ped_exp=False)
        updated_count = 0
        for pedido in pedidos_a_procesar:
            pedido.marcar_como_procesado()
            updated_count += 1

        return Response({
            'success': True,
            'message': f'{updated_count} pedidos marcados como exportados',
            'updated_count': updated_count,
            'timestamp': timezone.now().isoformat()
        }, status=status.HTTP_200_OK)


# ================================================================
# PEDIDOS - VISTA SEPARADA PARA CREAR DESDE CARRITO
# ================================================================

@csrf_exempt
@api_view(['POST'])
@authentication_classes([])  # ✅ Desactiva autenticación global (SimpleJWT, APIKey, Session)
@permission_classes([AllowAny])  # ✅ Permite acceso público sin restricción
def crear_pedido_desde_carrito(request):
    """
    POST /api/pedidos-crear-desde-carrito/
    Crea un pedido con los items del carrito del cliente
    Body: {
        "cli_codi": 1,
        "ped_fpag": "CDO"  (opcional, default es "CDO")
        "ped_obse": "..."  (opcional, observaciones del pedido)
    }
    """
    from django.utils import timezone
    from decimal import Decimal
    
    try:
        cli_codi = request.data.get('cli_codi')
        ped_fpag = request.data.get('ped_fpag', 'CDO')
        ped_obse = request.data.get('ped_obse')
        
        if not cli_codi:
            return Response(
                {'success': False, 'detail': 'cli_codi es requerido'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Verificar que existe el cliente
        try:
            cliente = Clientes.objects.get(cli_codi=cli_codi)
        except Clientes.DoesNotExist:
            return Response(
                {'success': False, 'detail': 'Cliente no encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )

        if not cliente.cli_acti:
            return Response(
                {
                    'success': False,
                    'detail': 'Tu cuenta está dada de baja. Volvé a iniciar sesión.',
                    'code': 'CLIENTE_INACTIVO'
                },
                status=status.HTTP_403_FORBIDDEN
            )

        vendedor_error = _vendedor_suplantante_bloqueado(request, as_drf=True)
        if vendedor_error:
            return vendedor_error

        # Sin un JWT válido no se sabe si el pedido lo hace el cliente o un
        # vendedor (ped_crea quedaría vacío) ni de quién es el carrito. Pasa
        # cuando la sesión quedó abierta días/semanas y el token ya no se pudo
        # renovar: el frontend reintenta renovándolo y, si no puede, cierra la
        # sesión y pide volver a iniciarla.
        ped_crea = _origen_pedido(request)
        if ped_crea is None:
            return Response(
                {
                    'success': False,
                    'detail': 'Tu sesión venció. Volvé a iniciar sesión.',
                    'code': 'SESION_VENCIDA'
                },
                status=status.HTTP_401_UNAUTHORIZED
            )

        # origen="cliente": el vendedor pide con el carrito propio del cliente
        # (no con el suyo). Manda items_esperados = lo que tiene en pantalla, para
        # no pedir algo distinto si el cliente lo modificó mientras tanto.
        del_cliente = _pide_carrito_del_cliente(request.data.get('origen'))
        items_esperados = request.data.get('items_esperados')

        with transaction.atomic():
            # ✅ IMPORTANTE: Obtener items DIRECTAMENTE del carrito de la BD.
            # select_for_update: si el cliente edita su carrito en este instante,
            # espera a que el pedido termine (y viceversa).
            carrito_items = list(
                _carrito_items(request, cli_codi, del_cliente=del_cliente)
                .select_related('art_codi')
                .select_for_update()
            )

            if not carrito_items:
                return Response(
                    {
                        'success': False,
                        'detail': 'El carrito está vacío',
                        'code': 'CARRITO_MODIFICADO' if del_cliente else None
                    },
                    status=status.HTTP_409_CONFLICT if del_cliente else status.HTTP_400_BAD_REQUEST
                )

            if del_cliente and items_esperados is not None:
                try:
                    esperado = {int(i['carr_codi']): int(i['carr_cant']) for i in items_esperados}
                except (TypeError, ValueError, KeyError):
                    return Response(
                        {'success': False, 'detail': 'items_esperados inválido'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                actual = {item.carr_codi: item.carr_cant for item in carrito_items}
                if esperado != actual:
                    return Response(
                        {
                            'success': False,
                            'detail': 'El cliente modificó su carrito. Revisá los cambios antes de confirmar o sincroniza nuevamente.',
                            'code': 'CARRITO_MODIFICADO'
                        },
                        status=status.HTTP_409_CONFLICT
                    )

            # Calcular total del pedido usando los datos del carrito
            ped_tota = Decimal('0')
            for carrito_item in carrito_items:
                cant = carrito_item.carr_cant  # ← Cantidad del carrito
                pfin = Decimal(str(carrito_item.carr_pfin)) if carrito_item.carr_pfin else Decimal(str(carrito_item.art_codi.art_pfin))
                ped_tota += Decimal(str(cant)) * pfin

            # Crear el pedido
            ahora = timezone.now()
            pedido = Pedidos.objects.create(
                cli_codi=cliente,
                ped_tota=ped_tota,
                ped_fech=ahora.date(),  # ✅ .date() para DateField (no datetime)
                ped_hora=ahora.time(),  # ✅ .time() para TimeField (solo hora)
                ped_fpag=ped_fpag,
                ped_obse=ped_obse,
                ped_crea=ped_crea,
                ped_fechCr=ahora
            )

            # Crear detalles del pedido desde los items del carrito
            for carrito_item in carrito_items:
                DetallePedido.objects.create(
                    ped_codi=pedido,
                    art_codi=carrito_item.art_codi,
                    dpe_cant=carrito_item.carr_cant  # ← Cantidad correcta del carrito
                )

            # Limpiar el carrito usado (el del cliente si origen="cliente")
            CarritoItem.objects.filter(carr_codi__in=[i.carr_codi for i in carrito_items]).delete()
        
        # Retornar el pedido creado
        serializer = PedidosSerializer(pedido, context={'request': request})
        return Response({
            'success': True,
            'ped_codi': pedido.ped_codi,
            'pedido': serializer.data
        }, status=status.HTTP_201_CREATED)
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response(
            {'success': False, 'detail': str(e)},
            status=status.HTTP_400_BAD_REQUEST
        )


# ================================================================
# CONFIGURACIÓN
# ================================================================

class CuentaBancariaViewSet(BulkCreateMixin, BaseViewSet):
    queryset = CuentaBancaria.objects.all()
    serializer_class = CuentaBancariaSerializer
    lookup_field_name = "bco_codi"
    filterset_fields = ['bco_acti']
    search_fields = ['bco_nomb', 'bco_ali']
    ordering = ['-bco_acti', 'bco_nomb']


class GeneralViewSet(BaseViewSet):
    queryset = General.objects.all()
    serializer_class = GeneralSerializer
    pagination_class = None

    def get_serializer_context(self):
        """Pasar request al contexto del serializer"""
        context = super().get_serializer_context()
        context['request'] = self.request
        return context


class UsuarioViewSet(BaseViewSet):
    queryset = Usuario.objects.all()
    serializer_class = UsuarioSerializer
    search_fields = ['usu_nomb']
    ordering = ['usu_nomb']


# ================================================================
# CUENTA CORRIENTE (solo lectura: los comprobantes los carga importar_datos)
# ================================================================

class TipoComprobantesViewSet(viewsets.ReadOnlyModelViewSet):
    """GET /tipos-comprobante/ - Tipos de comprobante (FACT A, N.CR B, RECI X...)"""
    queryset = TipoComprobantes.objects.all()
    serializer_class = TipoComprobantesSerializer
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['com_codi', 'com_nomb']
    ordering = ['com_codi']
    pagination_class = None


def _ctacte_acceso(request):
    """
    Quién pide la cuenta corriente / comprobantes, leyendo el JWT.
    Devuelve (error_response, cli_codi_restringido):
    - vendedor activo (claim 'vendedor_suplantante') -> (None, None): ve cualquier cliente
    - cliente logueado solo -> (None, user_id): ve únicamente lo suyo
    - sin token / inválido / vendedor inactivo -> (JsonResponse 401/403, None)
    """
    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    if not auth_header.startswith('Bearer '):
        return JsonResponse({'success': False, 'detail': 'Token requerido'}, status=401), None
    try:
        token = AccessToken(auth_header[7:].strip())
    except TokenError:
        return JsonResponse({'success': False, 'detail': 'Token inválido o vencido'}, status=401), None
    ven_codi = token.get('vendedor_suplantante')
    if ven_codi:
        if Vendedor.objects.filter(ven_codi=ven_codi, ven_actv=1).exists():
            return None, None
        return JsonResponse({'success': False, 'detail': 'Vendedor inactivo'}, status=403), None
    try:
        return None, int(token.get('user_id'))
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'detail': 'Token sin cliente'}, status=403), None


class ComprobanteViewSet(viewsets.ReadOnlyModelViewSet):
    """
    GET /comprobantes/?cli_codi=277&cpb_tipo=V&desde=2026-09-01&hasta=2026-09-30
    Comprobantes con sus renglones. Filtros: cli_codi, cpb_tipo, com_codi,
    cpb_cvta, cpb_band y rango de fechas desde/hasta (AAAA-MM-DD).
    """
    serializer_class = ComprobanteSerializer
    # No se usa SimpleJWTAuthentication: el JWT del cliente lleva user_id=cli_codi
    # (no un User de Django) y responde "Usuario no encontrado". El Bearer se
    # valida a mano con _ctacte_acceso; la API Key sigue por su clase.
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [AllowAny]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['cli_codi', 'cpb_tipo', 'com_codi', 'cpb_cvta', 'cpb_band']
    search_fields = ['cpb_conc']
    ordering_fields = ['cpb_fech', 'cpb_nume', 'cpb_tota']
    ordering = ['-cpb_fech', '-cpb_codi']
    pagination_class = StandardPagination

    def get_queryset(self):
        # prefetch y no select_related: com_codi / cli_codi no tienen db_constraint
        # y el INNER JOIN ocultaría los comprobantes cuyo tipo o cliente no llegó
        queryset = Comprobante.objects.prefetch_related('com_codi', 'cli_codi', 'detalles')
        # Con JWT: el cliente logueado solo ve sus comprobantes (el vendedor, todos).
        # Con API Key: acceso completo (lo autentica APIKeyAuthentication).
        if self.request.META.get('HTTP_AUTHORIZATION', '').startswith('Bearer '):
            error, cli_restringido = _ctacte_acceso(self.request)
            if error is not None:
                # 401 para que el frontend renueve el token y reintente
                exc = APIException(json.loads(error.content).get('detail'))
                exc.status_code = error.status_code
                raise exc
            if cli_restringido is not None:
                queryset = queryset.filter(cli_codi=cli_restringido)
        elif not getattr(self.request.user, 'is_authenticated', False):
            return queryset.none()
        for param, lookup in (('desde', 'cpb_fech__gte'), ('hasta', 'cpb_fech__lte')):
            valor = self.request.query_params.get(param)
            if valor:
                try:
                    queryset = queryset.filter(**{lookup: datetime.strptime(valor, '%Y-%m-%d').date()})
                except ValueError:
                    pass
        return queryset


# ================================================================
# VENDEDOR LOGIN (SIN CSRF)
# ================================================================

@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def vendedor_login(request):
    """
    POST /api/vendedores-login/
    
    Login para vendedores - Genera JWT del CLIENTE asignado (Modo Supervisor).
    
    Body:
    {
        "username": "vendedor1",
        "password": "password123"
    }
    
    Response (200):
    {
        "success": true,
        "access": "eyJhbGc...",
        "refresh": "eyJhbGc...",
        "message": "Vendedor ... autenticado como cliente ...",
        "vendedor": { ... },
        "cliente_activo": { ... }
    }
    
    IMPORTANTE:
    - El JWT generado usa cli_codi (del cliente), no ven_codi
    - Esto permite que el vendedor vea datos del cliente automáticamente
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        try:
            data = json.loads(request.body)
        except:
            return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)
        
        username = data.get('username')
        password = data.get('password')

        if not username or not password:
            return JsonResponse(
                {'success': False, 'detail': 'Usuario y contraseña requeridos'}, 
                status=400
            )

        # Buscar vendedor por username
        try:
            vendedor = Vendedor.objects.get(ven_usua=username, ven_actv=1)
        except Vendedor.DoesNotExist:
            return JsonResponse(
                {'success': False, 'detail': 'Usuario o contraseña incorrectos'}, 
                status=401
            )

        # Verificar que tenga contraseña configurada
        if not vendedor.ven_clav:
            return JsonResponse(
                {'success': False, 'detail': 'Vendedor sin contraseña configurada'}, 
                status=401
            )

        # Verificar contraseña
        if not vendedor.check_password(password):
            return JsonResponse(
                {'success': False, 'detail': 'Usuario o contraseña incorrectos'}, 
                status=401
            )

        #  MODO SUPERVISOR: Obtener cliente asignado
        # Si es Vendedor Gerente (ven_gere=True), puede ver TODOS los
        # clientes sin importar si tiene o no cartera propia asignada, así
        # que se usa cualquier cliente del sistema para inicializar el JWT.
        ve_todos_clientes = bool(vendedor.ven_gere)
        clientes_asignados = (
            Clientes.objects.all()
            if ve_todos_clientes
            else Clientes.objects.filter(ven_codi=vendedor)
        )

        if not clientes_asignados.exists():
            return JsonResponse(
                {'success': False, 'detail': 'Vendedor sin clientes asignados'},
                status=403
            )

        cliente = clientes_asignados.first()
        
        #  Generar JWT CON EL CLI_CODI (no con ven_codi)
        refresh = RefreshToken()
        refresh['user_id'] = cliente.cli_codi  # ← CLI_CODI, no VEN_CODI
        refresh['user_type'] = 'cliente'  # ← Como cliente, no vendedor
        refresh['vendedor_suplantante'] = vendedor.ven_codi  # Marcar suplantación
        
        # Retornar datos del vendedor + cliente + JWT tokens
        return JsonResponse({
            "success": True,
            "access": str(refresh.access_token),
            "refresh": str(refresh),
            "message": f"Vendedor {vendedor.ven_nomb} autenticado como cliente {cliente.cli_nomb}",
            "vendedor": {
                "ven_codi": vendedor.ven_codi,
                "ven_nomb": vendedor.ven_nomb,
                "ven_usua": vendedor.ven_usua,
                "ven_emai": vendedor.ven_emai,
                "ven_tele": vendedor.ven_tele,
                "ven_dom": vendedor.ven_dom,
                "ven_cuit": vendedor.ven_cuit,
                "ven_actv": vendedor.ven_actv,
                "ven_gere": bool(vendedor.ven_gere),
                "ve_todos_clientes": ve_todos_clientes,
                "loc_codi": vendedor.loc_codi_id,
            },
            "cliente_activo": {
                "cli_codi": cliente.cli_codi,
                "cli_nomb": cliente.cli_nomb,
                "cli_emai": cliente.cli_emai,
                "cli_ndoc": cliente.cli_ndoc,
                "cli_celu": cliente.cli_celu,
                "cli_tele": cliente.cli_tele,
                "cli_dire": cliente.cli_dire,
                "loc_codi": cliente.loc_codi_id,
                "ven_gere": bool(vendedor.ven_gere),
            }
        }, status=200)
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'detail': str(e)
        }, status=500)


# ================================================================
# VENDEDOR IMPERSONATION (Suplantación de clientes)
# ================================================================

@require_http_methods(['POST', 'OPTIONS'])
def vendedor_impersonate(request):
    """
    POST /vendedor/impersonate/
    Permite que un vendedor suplante a uno de sus clientes
    Body: { "cli_codi": <cliente_id> }
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        try:
            data = json.loads(request.body)
        except:
            return JsonResponse({'success': False, 'error': 'JSON inválido'}, status=400)
        
        cli_codi = data.get('cli_codi')
        
        if not cli_codi:
            return JsonResponse(
                {'success': False, 'error': 'cli_codi requerido'}, 
                status=400
            )

        # Obtener cliente
        try:
            cliente = Clientes.objects.get(cli_codi=cli_codi)
        except Clientes.DoesNotExist:
            return JsonResponse(
                {'success': False, 'error': 'Cliente no encontrado'}, 
                status=404
            )

        # Guardar ven_codi actual en sesión (para poder restaurarlo después)
        # La impersonación se maneja totalmente en el frontend con eventos
        
        # Serializar cliente para enviar al frontend
        cliente_data = ClientesSerializer(cliente).data
        
        return JsonResponse({
            "success": True,
            "cliente": cliente_data,
            "impersonation": {
                "isImpersonating": True,
                "vendedor": {
                    "ven_codi": cliente.ven_codi_id,
                    "ven_nomb": cliente.ven_codi.ven_nomb if cliente.ven_codi else None
                }
            }
        }, status=200)
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)


@require_http_methods(['POST', 'OPTIONS'])
def vendedor_stop_impersonation(request):
    """
    POST /vendedor/stop-impersonation/
    Detiene la suplantación de un cliente y restaura la sesión del vendedor
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        # Por ahora, esta función simplemente confirma que se detuvo la impersonación
        # La restauración de la sesión se maneja desde el frontend/localStorage
        
        return JsonResponse({
            "success": True,
            "message": "Impersonation stopped",
            "vendedor": None  # El frontend restaurará la sesión del vendedor desde localStorage
        }, status=200)
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)


@require_http_methods(['GET', 'OPTIONS'])
def vendedor_check_impersonation(request):
    """
    GET /vendedor/check-impersonation/
    Verifica si hay una impersonación activa
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        # Por ahora, devolvemos que no hay impersonación
        # La impersonación se maneja completamente desde el frontend/localStorage
        
        return JsonResponse({
            "isImpersonating": False,
            "vendedor": None
        }, status=200)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)


# ================================================================
# CUENTA CORRIENTE
# ================================================================

@require_http_methods(['GET', 'OPTIONS'])
def cuenta_corriente_pdf(request):
    """
    GET /cuenta-corriente/pdf/?cli_codi=12,34&desde=2026-09-01&hasta=2026-09-30
    Extracto de cuenta corriente en PDF, un cliente por página (como &MSelec en Clieext).
    cli_codi acepta lista separada por comas o el parámetro repetido.
    Lo exporta cualquier vendedor activo (JWT con 'vendedor_suplantante'), de
    cualquier cliente; no depende de ven_gere. El cliente logueado solo, únicamente la suya.
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})

    # Vendedor activo: cualquier cliente. Cliente logueado: solo su propia cuenta.
    error, cli_restringido = _ctacte_acceso(request)
    if error is not None:
        return error

    try:
        desde = datetime.strptime(request.GET.get('desde', ''), '%Y-%m-%d').date()
        hasta = datetime.strptime(request.GET.get('hasta', ''), '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'success': False, 'detail': 'desde y hasta son requeridos (AAAA-MM-DD)'}, status=400)
    if desde > hasta:
        return JsonResponse({'success': False, 'detail': 'desde no puede ser mayor que hasta'}, status=400)

    try:
        codigos = [int(c) for valor in request.GET.getlist('cli_codi') for c in valor.split(',') if c.strip()] #ver bien dsp esto que me da mal 
    except ValueError:
        return JsonResponse({'success': False, 'detail': 'cli_codi inválido'}, status=400)
    if not codigos:
        return JsonResponse({'success': False, 'detail': 'cli_codi requerido'}, status=400)
    if cli_restringido is not None and set(codigos) != {cli_restringido}:
        return JsonResponse({'success': False, 'detail': 'No tiene acceso a esta cuenta corriente'}, status=403)

    por_codigo = Clientes.objects.select_related('loc_codi', 'zon_codi').in_bulk(codigos)
    clientes = [por_codigo[c] for c in dict.fromkeys(codigos) if c in por_codigo]  # orden pedido, sin repetidos
    if not clientes:
        return JsonResponse({'success': False, 'detail': 'Cliente no encontrado'}, status=404)

    try:
        pdf_file = CuentaCorrienteService.generar_pdf(clientes, desde, hasta)
    except Exception as e:
        logger.exception('Error al generar extracto de cuenta corriente')
        return JsonResponse({'success': False, 'detail': f'Error al generar PDF: {e}'}, status=500)

    nombre = f"cuenta_corriente_{clientes[0].cli_codi if len(clientes) == 1 else 'varios'}_{desde:%Y%m%d}_{hasta:%Y%m%d}.pdf"
    return FileResponse(pdf_file, as_attachment=True, filename=nombre, content_type='application/pdf')


@require_http_methods(['GET', 'OPTIONS'])
def cuenta_corriente_extracto(request):
    """
    GET /cuenta-corriente/?cli_codi=12&desde=2026-09-01&hasta=2026-09-30
    Extracto de cuenta corriente en JSON (mismos cálculos que el PDF), para la
    grilla del panel de vendedores. Cada renglón trae cpb_codi para pedir el
    detalle de la operación a /comprobantes/<cpb_codi>/.
    Mismos permisos que cuenta_corriente_pdf: vendedor activo o el propio cliente.
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})

    # Vendedor activo: cualquier cliente. Cliente logueado: solo su propia cuenta.
    error, cli_restringido = _ctacte_acceso(request)
    if error is not None:
        return error

    try:
        desde = datetime.strptime(request.GET.get('desde', ''), '%Y-%m-%d').date()
        hasta = datetime.strptime(request.GET.get('hasta', ''), '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'success': False, 'detail': 'desde y hasta son requeridos (AAAA-MM-DD)'}, status=400)
    if desde > hasta:
        return JsonResponse({'success': False, 'detail': 'desde no puede ser mayor que hasta'}, status=400)

    try:
        cli_codi = int(request.GET.get('cli_codi', ''))
    except ValueError:
        return JsonResponse({'success': False, 'detail': 'cli_codi requerido'}, status=400)
    if cli_restringido is not None and cli_codi != cli_restringido:
        return JsonResponse({'success': False, 'detail': 'No tiene acceso a esta cuenta corriente'}, status=403)
    cliente = Clientes.objects.select_related('loc_codi').filter(cli_codi=cli_codi).first()
    if cliente is None:
        return JsonResponse({'success': False, 'detail': 'Cliente no encontrado'}, status=404)

    try:
        extracto = CuentaCorrienteService.armar_extracto(cliente, desde, hasta)
    except Exception as e:
        logger.exception('Error al armar el extracto de cuenta corriente')
        return JsonResponse({'success': False, 'detail': f'Error al armar el extracto: {e}'}, status=500)

    def num(valor):
        return float(valor) if valor is not None else None

    # Los renglones de detalle de un recibo ("N.CR X   0005   00000058") nombran la nota
    # que aplicó: se busca para que el panel pueda abrirla (ref_cpb_codi). Una sola consulta.
    patron = re.compile(r'^\W*(\S+ \S)\s+(\d+)\s+(\d+)\s*$')
    claves = {}
    for r in extracto['renglones']:
        m = r['es_detalle'] and patron.match(r['concepto'] or '')
        if m:
            claves[r['concepto']] = (m.group(1), m.group(2), int(m.group(3)))
    referencias = {}
    if claves:
        filtro = Q()
        for com, pref, nume in set(claves.values()):
            filtro |= Q(com_codi_id=com, cpb_pref=pref, cpb_nume=nume)
        por_clave = {(c.com_codi_id, c.cpb_pref, c.cpb_nume): c.cpb_codi
                     for c in Comprobante.objects.filter(filtro, cpb_tipo='V').only('cpb_codi', 'com_codi', 'cpb_pref', 'cpb_nume')}
        referencias = {concepto: por_clave.get(clave) for concepto, clave in claves.items()}

    return JsonResponse({
        'cliente': {
            'cli_codi': cliente.cli_codi,
            'cli_nomb': cliente.cli_nomb,
            'cli_cuit': cliente.cli_cuit,
            'cli_dire': cliente.cli_dire,
            'cli_tele': cliente.cli_tele,
            'loc_nomb': cliente.loc_codi.loc_nomb if cliente.loc_codi_id else None,
        },
        'desde': desde.isoformat(),
        'hasta': hasta.isoformat(),
        'saldo_inicial': num(extracto['saldo_inicial']),
        'saldo_final': num(extracto['saldo_final']),
        'renglones': [{
            'cpb_codi': r['cpb_codi'],
            'fecha': r['fecha'].isoformat() if r['fecha'] else None,
            'concepto': r['concepto'],
            'debito': num(r['debito']),
            'credito': num(r['credito']),
            'saldo': num(r['saldo']),
            'es_detalle': r['es_detalle'],
            'ref_cpb_codi': referencias.get(r['concepto']) if r['es_detalle'] else None,
        } for r in extracto['renglones']],
    })


@require_http_methods(['GET', 'OPTIONS'])
def saldos_clientes_pdf(request):
    """
    GET /saldos-clientes/pdf/?fecha=2026-11-14&zon_codi=3&loc_codi=12
    Listado de saldos de clientes al día `fecha` (fecha de factura), como SaldCFF de GeneXus.
    Solo para el Panel de Vendedores (JWT con 'vendedor_suplantante' de un vendedor activo):
    el vendedor ve su cartera; el gerente (ven_gere), todos los clientes.
    zon_codi y loc_codi son opcionales (los mismos filtros del panel).
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})

    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    if not auth_header.startswith('Bearer '):
        return JsonResponse({'success': False, 'detail': 'Token requerido'}, status=401)
    try:
        token = AccessToken(auth_header[7:].strip())
    except TokenError:
        return JsonResponse({'success': False, 'detail': 'Token inválido o vencido'}, status=401)
    ven_codi = token.get('vendedor_suplantante')
    vendedor = Vendedor.objects.filter(ven_codi=ven_codi, ven_actv=1).first() if ven_codi else None
    if vendedor is None:
        return JsonResponse({'success': False, 'detail': 'Solo los vendedores pueden ver el listado de saldos'}, status=403)

    try:
        fecha = datetime.strptime(request.GET.get('fecha', ''), '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'success': False, 'detail': 'fecha es requerida (AAAA-MM-DD)'}, status=400)

    clientes = Clientes.objects.all()
    if not vendedor.ven_gere:
        clientes = clientes.filter(ven_codi=vendedor)

    filtros = {'zona': 'Todos', 'localidad': 'Todas', 'vendedor': 'Todos' if vendedor.ven_gere else vendedor.ven_nomb}
    try:
        zon_codi = request.GET.get('zon_codi')
        if zon_codi:
            zona = Zona.objects.filter(zon_codi=int(zon_codi)).first()
            clientes = clientes.filter(zon_codi_id=int(zon_codi))
            filtros['zona'] = (zona.zon_nomb if zona else '') or zon_codi
        loc_codi = request.GET.get('loc_codi')
        if loc_codi:
            localidad = Localidad.objects.filter(loc_codi=int(loc_codi)).first()
            clientes = clientes.filter(loc_codi_id=int(loc_codi))
            filtros['localidad'] = (localidad.loc_nomb if localidad else '') or loc_codi
    except ValueError:
        return JsonResponse({'success': False, 'detail': 'zon_codi / loc_codi inválido'}, status=400)

    try:
        pdf_file = SaldosService.generar_pdf(clientes, fecha, filtros)
    except Exception as e:
        logger.exception('Error al generar el listado de saldos')
        return JsonResponse({'success': False, 'detail': f'Error al generar PDF: {e}'}, status=500)

    return FileResponse(pdf_file, as_attachment=True, filename=f"saldos_clientes_{fecha:%Y%m%d}.pdf", content_type='application/pdf')


@require_http_methods(['GET', 'OPTIONS'])
def ventas_vendedor_pdf(request):
    """
    GET /ventas-vendedor/pdf/?desde=2026-11-01&hasta=2026-11-30&zon_codi=3&loc_codi=12
    Listado general de ventas (facturado) entre desde y hasta: comprobantes de venta
    no anulados de la cartera del vendedor; el gerente (ven_gere) ve todos los clientes.
    Mismos permisos y filtros opcionales que saldos_clientes_pdf.
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})

    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    if not auth_header.startswith('Bearer '):
        return JsonResponse({'success': False, 'detail': 'Token requerido'}, status=401)
    try:
        token = AccessToken(auth_header[7:].strip())
    except TokenError:
        return JsonResponse({'success': False, 'detail': 'Token inválido o vencido'}, status=401)
    ven_codi = token.get('vendedor_suplantante')
    vendedor = Vendedor.objects.filter(ven_codi=ven_codi, ven_actv=1).first() if ven_codi else None
    if vendedor is None:
        return JsonResponse({'success': False, 'detail': 'Solo los vendedores pueden ver el listado de ventas'}, status=403)

    try:
        desde = datetime.strptime(request.GET.get('desde', ''), '%Y-%m-%d').date()
        hasta = datetime.strptime(request.GET.get('hasta', ''), '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'success': False, 'detail': 'desde y hasta son requeridos (AAAA-MM-DD)'}, status=400)
    if desde > hasta:
        return JsonResponse({'success': False, 'detail': 'desde no puede ser mayor que hasta'}, status=400)

    clientes = Clientes.objects.all()
    if not vendedor.ven_gere:
        clientes = clientes.filter(ven_codi=vendedor)

    filtros = {'zona': 'Todas', 'localidad': 'Todas', 'vendedor': 'Todos' if vendedor.ven_gere else vendedor.ven_nomb}
    try:
        zon_codi = request.GET.get('zon_codi')
        if zon_codi:
            zona = Zona.objects.filter(zon_codi=int(zon_codi)).first()
            clientes = clientes.filter(zon_codi_id=int(zon_codi))
            filtros['zona'] = (zona.zon_nomb if zona else '') or zon_codi
        loc_codi = request.GET.get('loc_codi')
        if loc_codi:
            localidad = Localidad.objects.filter(loc_codi=int(loc_codi)).first()
            clientes = clientes.filter(loc_codi_id=int(loc_codi))
            filtros['localidad'] = (localidad.loc_nomb if localidad else '') or loc_codi
    except ValueError:
        return JsonResponse({'success': False, 'detail': 'zon_codi / loc_codi inválido'}, status=400)

    try:
        pdf_file = VentasService.generar_pdf(clientes, desde, hasta, filtros)
    except Exception as e:
        logger.exception('Error al generar el listado de ventas')
        return JsonResponse({'success': False, 'detail': f'Error al generar PDF: {e}'}, status=500)

    return FileResponse(pdf_file, as_attachment=True, filename=f"ventas_{desde:%Y%m%d}_{hasta:%Y%m%d}.pdf", content_type='application/pdf')


@require_http_methods(['GET', 'OPTIONS'])
def comprobante_pdf(request, cpb_codi):
    """
    GET /comprobantes/<cpb_codi>/pdf/
    Impresión de un comprobante de venta (factura, remito, nota de crédito/débito).
    Lo puede pedir el cliente dueño del comprobante y cualquier vendedor activo.
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})

    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    if not auth_header.startswith('Bearer '):
        return JsonResponse({'success': False, 'detail': 'Token requerido'}, status=401)
    try:
        token = AccessToken(auth_header[7:].strip())
    except TokenError:
        return JsonResponse({'success': False, 'detail': 'Token inválido o vencido'}, status=401)

    cpb = Comprobante.objects.filter(cpb_codi=cpb_codi).first()
    if cpb is None:
        return JsonResponse({'success': False, 'detail': 'Comprobante no encontrado'}, status=404)

    ven_codi = token.get('vendedor_suplantante')
    es_vendedor = bool(ven_codi) and Vendedor.objects.filter(ven_codi=ven_codi, ven_actv=1).exists()
    if not es_vendedor and str(token.get('user_id')) != str(cpb.cli_codi_id):
        return JsonResponse({'success': False, 'detail': 'No tiene acceso a este comprobante'}, status=403)

    if cpb.com_codi_id == 'MOV':
        # saldo inicial, cheques rechazados...: ajustes de cuenta corriente sin impresión en GeneXus
        return JsonResponse({'success': False, 'detail': 'Los movimientos de cuenta corriente no tienen comprobante para imprimir'}, status=400)

    try:
        if cpb.cpb_tipo == 'C':
            pdf_file = ReciboService.generar_pdf(cpb)
        else:
            pdf_file = ComprobanteService.generar_pdf(cpb)
    except Exception as e:
        logger.exception('Error al generar el PDF del comprobante')
        return JsonResponse({'success': False, 'detail': f'Error al generar PDF: {e}'}, status=500)

    nombre = f"{cpb.com_codi_id}_{cpb.cpb_pref or ''}-{str(cpb.cpb_nume or 0).zfill(8)}.pdf".replace(' ', '_')
    return FileResponse(pdf_file, as_attachment=False, filename=nombre, content_type='application/pdf')


# ================================================================
# HEALTH CHECK & CSRF
# ================================================================

@api_view(['GET', 'OPTIONS'])
def health_check(request):
    """Simple health check endpoint para verificar CORS"""
    return Response({
        "status": "ok",
        "message": "API is running",
        "origin": request.META.get('HTTP_ORIGIN', 'N/A'),
        "method": request.method
    })

@api_view(['GET', 'POST', 'OPTIONS'])
def get_csrf_token(request):
    """
    GET /csrf/ - Obtener token CSRF
    Debe ser llamado antes de hacer POST a login/registro
    """
    from django.middleware.csrf import get_token
    
    if request.method == 'OPTIONS':
        return Response({'status': 'ok'})
    
    token = get_token(request)
    return Response({
        "csrfToken": token,
        "message": "CSRF token obtenido exitosamente"
    })


# ================================================================
# AUTENTICACIÓN - CLIENTES Y VENDEDORES
# ================================================================

@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def cliente_login(request):
    """
    POST /api/cliente-login/
    
    Login para clientes.
    
    Body:
    {
        "email": "cliente@example.com",
        "password": "password123"
    }
    
    Response (200):
    {
        "success": true,
        "access": "eyJhbGc...",
        "refresh": "eyJhbGc...",
        "cliente": {
            "cli_codi": 1,
            "cli_nomb": "Juan Pérez",
            "cli_emai": "juan@example.com"
        }
    }
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        try:
            data = json.loads(request.body)
        except:
            return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)
        
        email = data.get('email')
        password = data.get('password') or ''

        if not email:
            return JsonResponse(
                {'success': False, 'detail': 'Email requerido'},
                status=400
            )

        # Buscar en Clientes primero
        try:
            cliente = Clientes.objects.get(cli_emai=email)
        except Clientes.MultipleObjectsReturned:
            cantidad = Clientes.objects.filter(cli_emai=email).count()
            return JsonResponse(
                {
                    'success': False,
                    'detail': f'Hay {cantidad} cuentas registradas con este email. '
                               f'Por favor contactate con soporte para resolverlo.'
                },
                status=409
            )
        except Clientes.DoesNotExist:
            # Si no existe en Clientes, buscar en Registro
            try:
                registro = Registro.objects.get(reg_emai=email)
                return JsonResponse(
                    {'success': False, 'detail': 'Tu cuenta está pendiente de aprobación. Por favor, espera a que sea aprobada.'}, 
                    status=401
                )
            except Registro.DoesNotExist:
                return JsonResponse(
                    {'success': False, 'detail': 'Email o contraseña incorrectos'}, 
                    status=401
                )
        
        # Cliente existente (p.ej. importado desde GeneXus, o inactivo
        # todavía sin activar) sin contraseña asignada todavía: en vez de
        # "contraseña incorrecta" (o del aviso de cuenta pendiente de
        # activación), el front debe ofrecerle definir una nueva. Esto va
        # antes de chequear cli_acti a propósito: un cliente inactivo tiene
        # que poder asignarse una contraseña igual, y recién se entera de
        # que su cuenta está pendiente de activación cuando ya tiene
        # contraseña y efectivamente intenta iniciar sesión con ella.
        # Excepción: si ya hay una solicitud pendiente de aprobación (ver
        # cliente_asignar_clave), no lo mandamos de nuevo al formulario de
        # "Asignar nueva contraseña" -sin sin_contrasena, el front se queda
        # en el login mostrando el aviso- porque solo se puede hacer una vez.
        if not cliente.cli_clav or not cliente.cli_clav.strip():
            if Registro.objects.filter(reg_emai=email, reg_clie=False).exists():
                return JsonResponse(
                    {
                        'success': False,
                        'detail': 'Ya está registrado. Espere a ser aprobado e iniciá sesión.'
                    },
                    status=200
                )

            return JsonResponse(
                {
                    'success': False,
                    'sin_contrasena': True,
                    'detail': 'Tu cuenta todavía no tiene una contraseña asignada. Por favor, asigná una nueva contraseña.'
                },
                status=200
            )

        # Verificar que cliente esté activo. Se chequea después de la rama
        # sin_contrasena de arriba para que un cliente inactivo pueda seguir
        # asignándose una contraseña; una vez que ya tiene una y la usa para
        # loguearse, ahí sí se lo bloquea con este aviso.
        if not cliente.cli_acti:
            return JsonResponse(
                {'success': False, 'detail': 'Tu cuenta está pendiente de activación. Por favor, espere a que sea activada.'},
                status=401
            )

        # Verificar contraseña
        if not cliente.check_password(password):
            return JsonResponse(
                {'success': False, 'detail': 'Email o contraseña incorrectos'}, 
                status=401
            )

        # Generar JWT tokens
        refresh = RefreshToken()
        refresh['user_id'] = cliente.cli_codi
        refresh['user_type'] = 'cliente'  # ← IMPORTANTE: Marca como cliente
        
        # Retornar datos del cliente + JWT tokens
        return JsonResponse({
            "success": True,
            "access": str(refresh.access_token),
            "refresh": str(refresh),
            "cliente": {
                "cli_codi": cliente.cli_codi,
                "cli_nomb": cliente.cli_nomb,
                "cli_emai": cliente.cli_emai,
                "cli_ndoc": cliente.cli_ndoc,
                "cli_celu": cliente.cli_celu,
                "cli_tele": cliente.cli_tele,
                "cli_dire": cliente.cli_dire,
                "cli_fchc": cliente.cli_fchc.isoformat() if cliente.cli_fchc else None,
                "cli_desc": float(cliente.cli_desc) if cliente.cli_desc else 0,
                "cli_precs1": float(cliente.cli_precs1) if cliente.cli_precs1 else 0,
                "cli_precs2": float(cliente.cli_precs2) if cliente.cli_precs2 else 0,
                "loc_codi": cliente.loc_codi_id,
                "loc_nomb": cliente.loc_codi.loc_nomb if cliente.loc_codi else None,
                "ven_codi": cliente.ven_codi_id if cliente.ven_codi else None,
                "ven_gere": bool(cliente.ven_codi.ven_gere) if cliente.ven_codi_id else False,
            }
        }, status=200)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'detail': str(e)
        }, status=500)


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def cliente_asignar_clave(request):
    """
    POST /api/cliente-asignar-clave/

    Un Cliente existente (p.ej. importado desde GeneXus) que todavía no
    tiene contraseña asignada (cli_clav vacío) puede definir una acá. La
    contraseña NO se graba directamente en Clientes: queda pendiente en
    Registro (reg_codi, reg_emai, reg_clav) para que se aplique de la misma
    forma que el resto de las altas/cambios de clientes.

    Body: {"email": "...", "password": "..."}
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})

    try:
        data = json.loads(request.body)
    except:
        return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)

    email = data.get('email')
    password = data.get('password')

    if not email or not password:
        return JsonResponse(
            {'success': False, 'detail': 'Email y contraseña requeridos'},
            status=400
        )

    if len(password) < 3:
        return JsonResponse(
            {'success': False, 'detail': 'La contraseña debe tener al menos 3 caracteres'},
            status=400
        )

    try:
        cliente = Clientes.objects.get(cli_emai=email)
    except Clientes.MultipleObjectsReturned:
        cantidad = Clientes.objects.filter(cli_emai=email).count()
        return JsonResponse(
            {
                'success': False,
                'detail': f'Hay {cantidad} cuentas registradas con este email. '
                           f'Por favor contactate con soporte para resolverlo.'
            },
            status=409
        )
    except Clientes.DoesNotExist:
        return JsonResponse(
            {'success': False, 'detail': 'No existe un cliente con ese email'},
            status=404
        )

    if cliente.cli_clav and cliente.cli_clav.strip():
        return JsonResponse(
            {'success': False, 'detail': 'Esa cuenta ya tiene una contraseña asignada. Iniciá sesión normalmente.'},
            status=400
        )

    try:
        registro = Registro.objects.filter(reg_emai=email).first()

        # Si ya hay una solicitud pendiente (reg_clie=False) para este email,
        # no se puede volver a hacer: solo una vez, hasta que sea aprobada.
        # Evita que se sobrescriba la contraseña pendiente a repetición
        # (spam/fuerza bruta) contra este endpoint público.
        if registro is not None and not registro.reg_clie:
            return JsonResponse(
                {
                    'success': False,
                    'detail': 'Ya está registrado. Espere a ser aprobado e iniciá sesión.'
                },
                status=409
            )

        if registro is None:
            registro = Registro(reg_emai=email)

        registro.reg_nomb = cliente.cli_nomb
        registro.set_password(password)
        registro.reg_clie = False
        registro.save()

        # ================================================================
        # ENVIAR NOTIFICACIÓN POR EMAIL (en thread separado), igual que
        # el alta desde "Registrarse" (RegistroViewSet.create)
        # ================================================================

        def send_asignar_clave_email():
            """Enviar email de notificación de clave asignada en background"""
            try:
                email_body = f"""
Cliente existente asignó su contraseña desde la web (pendiente de aprobación)

ID Registro: {registro.reg_codi}
Código Cliente: {cliente.cli_codi}

Nombre: {cliente.cli_nomb}

CUIT: {cliente.cli_cuit or 'N/A'}
Email: {email}
Teléfono: {cliente.cli_celu or cliente.cli_tele or 'N/A'}
Fecha: {timezone.now().strftime('%d/%m/%Y %H:%M')}

Este registro está pendiente de aprobación.
Revisa en el sistema para procesar esta solicitud.

Saludos,
Sistema Ferreterera Debandi
                """

                send_mail(
                    subject='Nuevo Registro WEB - Asignación de clave',
                    message=email_body,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=['soporte@ferreteradebandi.online'],
                    fail_silently=True,
                )

                logger.info(f"✓ Email de asignación de clave enviado para registro {registro.reg_codi}")

            except Exception as e:
                logger.error(
                    f"✗ Error enviando email de asignación de clave para registro {registro.reg_codi}: {str(e)}",
                    exc_info=True
                )

        email_thread = threading.Thread(target=send_asignar_clave_email, daemon=True)
        email_thread.start()

        return JsonResponse({
            'success': True,
            'message': 'Tu nueva contraseña fue registrada. En breve podrás iniciar sesión con ella.'
        }, status=200)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'detail': str(e)}, status=500)


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def cliente_register(request):
    """
    POST /cliente-register/
    Registro de clientes
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        data = json.loads(request.body)
    except:
        return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)
    
    email = data.get('email') or data.get('cli_emai')
    password = data.get('password') or data.get('cli_clav')
    name = data.get('name') or data.get('cli_nomb')
    document = data.get('document') or data.get('cli_ndoc')
    
    if not all([email, password, name, document]):
        return JsonResponse(
            {'success': False, 'detail': 'Email, contraseña, nombre y documento son requeridos'}, 
            status=400
        )
    
    # Verificar si el email ya existe
    if Clientes.objects.filter(cli_emai=email).exists():
        return JsonResponse(
            {'success': False, 'detail': 'El email ya está registrado'}, 
            status=400
        )
    
    try:
        # Generar cli_codi automáticamente (próximo ID)
        last_cliente = Clientes.objects.all().order_by('-cli_codi').first()
        next_cli_codi = (last_cliente.cli_codi + 1) if last_cliente else 1
        
        # Obtener localidad por defecto (primer registro o la más común)
        default_localidad = Localidad.objects.first()
        if not default_localidad:
            return JsonResponse(
                {'success': False, 'detail': 'No hay localidades configuradas'}, 
                status=500
            )
        
        # Crear cliente SIN guardar contraseña en texto plano
        cliente = Clientes(
            cli_codi=next_cli_codi,
            cli_emai=email,
            cli_nomb=name,
            cli_ndoc=document,
            loc_codi=default_localidad
        )
        
        # Usar set_password() para hashear explícitamente
        cliente.set_password(password)
        
        # Guardar con contraseña hasheada
        cliente.save()
        
        return JsonResponse({
            "success": True,
            "message": "Cliente registrado exitosamente",
            "cliente": {
                "cli_codi": cliente.cli_codi,
                "cli_nomb": cliente.cli_nomb,
                "cli_emai": cliente.cli_emai,
                "cli_ndoc": cliente.cli_ndoc,
                "loc_codi": cliente.loc_codi_id,
            }
        }, status=201)
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'detail': str(e)},
            status=500
        )


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def contacto_enviar(request):
    """
    POST /contacto-enviar/
    Recibe la consulta del formulario de contacto y la envía por email a soporte.
    Body: {"nombre": "...", "email": "...", "telefono": "...", "mensaje": "..."}
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})

    try:
        data = json.loads(request.body)
    except:
        return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)

    nombre = (data.get('nombre') or '').strip()
    email = (data.get('email') or '').strip()
    telefono = (data.get('telefono') or '').strip()
    mensaje = (data.get('mensaje') or '').strip()

    if not all([nombre, email, mensaje]):
        return JsonResponse(
            {'success': False, 'detail': 'Nombre, email y mensaje son requeridos'},
            status=400
        )

    def send_contacto_email():
        try:
            email_body = f"""
Nueva consulta desde el formulario de contacto del sitio web

Nombre: {nombre}
Email: {email}
Teléfono: {telefono or 'No informado'}

Mensaje:
{mensaje}


            """

            send_mail(
                subject=f'Consulta web de - {nombre}',
                message=email_body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=['soporte@ferreteradebandi.online'],
                fail_silently=True,
            )

            logger.info(f"✓ Email de consulta de contacto enviado (de {email})")

        except Exception as e:
            logger.error(
                f"✗ Error enviando email de consulta de contacto (de {email}): {str(e)}",
                exc_info=True
            )

    email_thread = threading.Thread(target=send_contacto_email, daemon=True)
    email_thread.start()

    return JsonResponse({
        'success': True,
        'message': 'Tu mensaje ha sido enviado correctamente'
    }, status=200)


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def cliente_update_password(request):
    """
    POST /cliente-update-password/
    Actualiza/establece la contraseña de un cliente (para testing o reseteo)
    Body: {"email": "...", "password": "..."}
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        data = json.loads(request.body)
    except:
        return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)
    
    email = data.get('email')
    password = data.get('password')
    
    if not email or not password:
        return JsonResponse(
            {'success': False, 'detail': 'Email y contraseña requeridos'}, 
            status=400
        )
    
    try:
        cliente = Clientes.objects.get(cli_emai=email)
        cliente.set_password(password)
        cliente.save()

        return JsonResponse({
            "success": True,
            "message": f"Contraseña actualizada para {email}",
            "cli_codi": cliente.cli_codi
        }, status=200)

    except Clientes.MultipleObjectsReturned:
        cantidad = Clientes.objects.filter(cli_emai=email).count()
        return JsonResponse(
            {
                'success': False,
                'detail': f'Hay {cantidad} cuentas registradas con este email. '
                           f'Por favor contactate con soporte para resolverlo.'
            },
            status=409
        )
    except Clientes.DoesNotExist:
        return JsonResponse(
            {'success': False, 'detail': 'Cliente no encontrado'},
            status=404
        )
    except Exception as e:
        return JsonResponse(
            {'success': False, 'detail': str(e)}, 
            status=500
        )


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def cliente_cambiar_clave(request):
    """
    POST /api/cliente-cambiar-clave/

    Un cliente logueado cambia su propia contraseña. La nueva se graba
    en dos lados, en la misma transacción:
    - En Clientes.cli_clav (el hash de reg_clav), para que en la web
      impacte al instante y ya pueda entrar con la clave nueva.
    - En Registro (reg_clav/reg_clavf, reg_clie=False, reg_exp=False),
      igual que cliente_asignar_clave, para que GeneXus la levante en el
      próximo export y la guarde de su lado. OJO: si antes de eso llega
      un /importar_datos/ con la clave vieja de GeneXus, la pisa.

    Requiere JWT de cliente en header Authorization: Bearer <token>.
    No se permite durante una suplantación de vendedor.

    Body: {"current_password": "...", "new_password": "..."}
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})

    auth_header = request.headers.get('Authorization', '')
    if not auth_header.startswith('Bearer '):
        return JsonResponse({'success': False, 'detail': 'Token requerido'}, status=401)

    try:
        access_token = AccessToken(auth_header.replace('Bearer ', '', 1))
    except TokenError:
        return JsonResponse(
            {'success': False, 'detail': 'Token inválido o expirado. Intenta iniciar sesión de nuevo.'},
            status=401
        )

    if access_token.get('user_type') != 'cliente':
        return JsonResponse({'success': False, 'detail': 'Usuario no es cliente'}, status=403)

    if access_token.get('vendedor_suplantante'):
        return JsonResponse(
            {'success': False, 'detail': 'No se puede cambiar la contraseña del cliente durante una suplantación'},
            status=403
        )

    try:
        data = json.loads(request.body)
    except:
        return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)

    current_password = data.get('current_password') or ''
    new_password = data.get('new_password') or ''

    if not current_password or not new_password:
        return JsonResponse(
            {'success': False, 'detail': 'Contraseña actual y nueva son requeridas'},
            status=400
        )

    if len(new_password) < 3:
        return JsonResponse(
            {'success': False, 'detail': 'La nueva contraseña debe tener al menos 3 caracteres'},
            status=400
        )

    # Misma regla que el registro (auth-modal.tsx): sin Ñ.
    if re.search(r'[ñÑ]', new_password):
        return JsonResponse(
            {'success': False, 'detail': 'La contraseña no puede contener la letra Ñ'},
            status=400
        )

    if current_password == new_password:
        return JsonResponse(
            {'success': False, 'detail': 'La nueva contraseña debe ser diferente a la actual'},
            status=400
        )

    try:
        cliente = Clientes.objects.get(cli_codi=access_token.get('user_id'))
    except Clientes.DoesNotExist:
        return JsonResponse({'success': False, 'detail': 'Cliente no encontrado'}, status=404)

    if not cliente.cli_emai:
        return JsonResponse(
            {'success': False, 'detail': 'Tu cuenta no tiene email asociado. Contactate con soporte.'},
            status=400
        )

    if not cliente.check_password(current_password):
        return JsonResponse({'success': False, 'detail': 'La contraseña actual es incorrecta'}, status=400)

    try:
        # Se reutiliza el Registro del email si existe (reg_emai es único).
        # A diferencia de cliente_asignar_clave, acá sí se puede pisar una
        # solicitud pendiente: el cliente ya se autenticó con su clave
        # actual, así que si cambia de idea vale la última.
        # iexact + strip: si el email del Registro difiere solo en
        # mayúsculas/espacios del de Clientes, se pisa ese mismo Registro en
        # vez de crear otro aparte (y dejar el original con la clave vieja).
        email = cliente.cli_emai.strip()
        registro = Registro.objects.filter(reg_emai__iexact=email).order_by('-reg_fmod').first()
        if registro is None:
            registro = Registro(reg_emai=email)

        registro.reg_nomb = cliente.cli_nomb
        registro.set_password(new_password)
        registro.reg_clie = False
        registro.reg_exp = False

        with transaction.atomic():
            registro.save()
            # update() y no save(): se copia el hash tal cual (sin pasar
            # por el re-hasheo de Clientes.save() ni sus signals).
            Clientes.objects.filter(cli_codi=cliente.cli_codi).update(
                cli_clav=registro.reg_clav, cli_fmod=timezone.now()
            )

        # ======================================================
        # ENVIAR NOTIFICACIÓN POR EMAIL ( igual que
        # cliente_asignar_clave )
        # ================================================================

        def send_cambiar_clave_email():
            """Enviar email de notificación de cambio de clave en background"""
            try:
                email_body = f"""
Cambio de clave: el cliente cambió su contraseña desde la web.

Código Cliente: {cliente.cli_codi}

Nombre: {cliente.cli_nomb}

CUIT: {cliente.cli_cuit or 'N/A'}
Email: {cliente.cli_emai}
Teléfono: {cliente.cli_celu or cliente.cli_tele or 'N/A'}
Fecha: {timezone.now().strftime('%d/%m/%Y %H:%M')}

Saludos,
Sistema Ferreterera Debandi
                """

                send_mail(
                    subject=f'Cambio de contraseña WEB - Cliente {cliente.cli_codi}',
                    message=email_body,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=['soporte@ferreteradebandi.online'],
                    fail_silently=True,
                )

                logger.info(f" Email de cambio de clave enviado para cliente {cliente.cli_codi}")

            except Exception as e:
                logger.error(
                    f" Error enviando email de cambio de clave para cliente {cliente.cli_codi}: {str(e)}",
                    exc_info=True
                )

        email_thread = threading.Thread(target=send_cambiar_clave_email, daemon=True)
        email_thread.start()

        return JsonResponse({
            'success': True,
            'message': 'Tu contraseña fue actualizada. Desde ahora iniciá sesión con tu nueva clave.'
        }, status=200)

    except Exception as e:
        logger.error(f"Error registrando cambio de clave del cliente {cliente.cli_codi}: {str(e)}", exc_info=True)
        return JsonResponse({'success': False, 'detail': 'Error al registrar la nueva contraseña'}, status=500)


@csrf_exempt
@require_http_methods(["POST", "PUT", "OPTIONS"])
def cliente_update_parametros(request):
    """
    POST/PUT /api/cliente-update-parametros/
    Actualiza los parámetros del cliente (márgenes, preferencias)
    
    Requiere JWT token en header Authorization: Bearer <token>
    
    Body:
    {
        "cli_precs1": 60,
        "cli_precs2": 70,
        "cli_desc": 10
    }
    
    Response (200):
    {
        "success": true,
        "cliente": {
            "cli_codi": 1,
            "cli_precs1": 60,
            "cli_precs2": 70,
            "cli_desc": 10,
            "cli_nomb": "Juan"
        }
    }
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        # Obtener token del header
        auth_header = request.headers.get('Authorization', '')
        if not auth_header.startswith('Bearer '):
            return JsonResponse(
                {'success': False, 'detail': 'Token requerido'}, 
                status=401
            )
        
        token = auth_header.replace('Bearer ', '')
        
        # Decodificar JWT
        from rest_framework_simplejwt.tokens import AccessToken
        user_id = None
        try:
            access_token = AccessToken(token)
            user_id = access_token.get('user_id')
            user_type = access_token.get('user_type', '')
            
            if user_type != 'cliente':
                return JsonResponse(
                    {'success': False, 'detail': 'Usuario no es cliente'}, 
                    status=403
                )
        except Exception as e:
            # Si el token falla, intenta obtener el user_id del request body
            import traceback
            traceback.print_exc()
            try:
                data = json.loads(request.body)
                user_id = data.get('cli_codi')
            except:
                pass
            
            if not user_id:
                return JsonResponse(
                    {'success': False, 'detail': 'Token inválido o expirado. Intenta iniciar sesión de nuevo.'}, 
                    status=401
                )
        
        # Obtener datos del request
        try:
            data = json.loads(request.body)
        except:
            return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)
        
        # Usar el user_id del token o del body
        if not user_id and 'cli_codi' in data:
            user_id = data['cli_codi']
        
        if not user_id:
            return JsonResponse(
                {'success': False, 'detail': 'No se pudo obtener el ID del cliente'}, 
                status=400
            )
        
        # Buscar cliente
        try:
            cliente = Clientes.objects.get(cli_codi=user_id)
        except Clientes.DoesNotExist:
            return JsonResponse(
                {'success': False, 'detail': 'Cliente no encontrado'}, 
                status=404
            )
        
        # Actualizar campos si se proporcionan
        if 'cli_precs1' in data:
            valor = data['cli_precs1']
            if valor is not None:
                try:
                    cliente.cli_precs1 = float(valor)
                except (ValueError, TypeError):
                    return JsonResponse(
                        {'success': False, 'detail': 'cli_precs1 debe ser un número'}, 
                        status=400
                    )
        
        if 'cli_precs2' in data:
            valor = data['cli_precs2']
            if valor is not None:
                try:
                    cliente.cli_precs2 = float(valor)
                except (ValueError, TypeError):
                    return JsonResponse(
                        {'success': False, 'detail': 'cli_precs2 debe ser un número'}, 
                        status=400
                    )
        
        if 'cli_desc' in data:
            valor = data['cli_desc']
            if valor is not None:
                try:
                    cliente.cli_desc = float(valor)
                except (ValueError, TypeError):
                    return JsonResponse(
                        {'success': False, 'detail': 'cli_desc debe ser un número'}, 
                        status=400
                    )
        
        # Guardar cliente
        cliente.save()
        
        return JsonResponse({
            "success": True,
            "message": "Parámetros actualizados",
            "cliente": {
                "cli_codi": cliente.cli_codi,
                "cli_nomb": cliente.cli_nomb,
                "cli_emai": cliente.cli_emai,
                "cli_precs1": float(cliente.cli_precs1) if cliente.cli_precs1 else 0,
                "cli_precs2": float(cliente.cli_precs2) if cliente.cli_precs2 else 0,
                "cli_desc": float(cliente.cli_desc) if cliente.cli_desc else 0,
            }
        }, status=200)
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'detail': str(e)}, 
            status=500
        )


# ================================================================
# FAVORITOS (SIN CSRF)
# ================================================================

@require_http_methods(["POST", "DELETE", "OPTIONS"])
def favoritos_manage(request):
    """
    POST /favoritos-manage/
    Agregar o eliminar favoritos
    
    Body: {"cli_codi": 1, "art_codi": 5}
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        data = json.loads(request.body)
    except:
        return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)
    
    cli_codi = data.get('cli_codi')
    art_codi = data.get('art_codi')
    
    if not cli_codi or not art_codi:
        return JsonResponse(
            {'success': False, 'detail': 'cli_codi y art_codi son requeridos'},
            status=400
        )
    
    try:
        # Verificar que existen el cliente y el artículo
        cliente = Clientes.objects.get(cli_codi=cli_codi)
        articulo = Articulo.objects.get(art_codi=art_codi)
    except Clientes.DoesNotExist:
        return JsonResponse(
            {'success': False, 'detail': 'Cliente no encontrado'},
            status=404
        )
    except Articulo.DoesNotExist:
        return JsonResponse(
            {'success': False, 'detail': 'Artículo no encontrado'},
            status=404
        )
    
    if request.method == 'POST':
        # Agregar favorito
        favorito, created = Favoritos.objects.get_or_create(
            cli_codi=cliente,
            art_codi=articulo
        )
        
        return JsonResponse({
            'success': True,
            'message': 'Favorito agregado' if created else 'Ya está en favoritos',
            'fav_codi': favorito.fav_codi,
            'cli_codi': favorito.cli_codi_id,
            'art_codi': favorito.art_codi_id,
        }, status=201 if created else 200)
    
    elif request.method == 'DELETE':
        # Eliminar favorito
        favorito = Favoritos.objects.filter(
            cli_codi=cliente,
            art_codi=articulo
        ).first()
        
        if not favorito:
            return JsonResponse(
                {'success': False, 'detail': 'Favorito no encontrado'},
                status=404
            )
        
        fav_codi = favorito.fav_codi
        favorito.delete()
        
        return JsonResponse({
            'success': True,
            'message': 'Favorito eliminado',
            'fav_codi': fav_codi
        }, status=200)


# ================================================================
# BULK IMPORT ENDPOINT (CON PASSWORD HASHING)
# ================================================================

# ================================================================
# CARRITO (SIN CSRF)
# ================================================================

@require_http_methods(["POST", "PUT", "DELETE", "OPTIONS"])
def carrito_manage(request):
    """
    POST /carrito-manage/  - Agregar item al carrito
    PUT /carrito-manage/   - Actualizar cantidad
    DELETE /carrito-manage/ - Eliminar item del carrito
    
    Body: {"cli_codi": 1, "art_codi": 5, "carr_cant": 2, "carr_pnet": 100, "carr_pfin": 121}
    """
    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})
    
    try:
        data = json.loads(request.body)
    except:
        return JsonResponse({'success': False, 'detail': 'JSON inválido'}, status=400)
    
    cli_codi = data.get('cli_codi')
    art_codi = data.get('art_codi')
    
    if not cli_codi or not art_codi:
        return JsonResponse(
            {'success': False, 'detail': 'cli_codi y art_codi son requeridos'},
            status=400
        )
    
    try:
        # Verificar que existen el cliente y el artículo
        cliente = Clientes.objects.get(cli_codi=cli_codi)
        articulo = Articulo.objects.get(art_codi=art_codi)
    except Clientes.DoesNotExist:
        return JsonResponse(
            {'success': False, 'detail': 'Cliente no encontrado'},
            status=404
        )
    except Articulo.DoesNotExist:
        return JsonResponse(
            {'success': False, 'detail': 'Artículo no encontrado'},
            status=404
        )

    if not cliente.cli_acti:
        return JsonResponse(
            {
                'success': False,
                'detail': 'Tu cuenta está dada de baja. Volvé a iniciar sesión.',
                'code': 'CLIENTE_INACTIVO'
            },
            status=403
        )

    vendedor_error = _vendedor_suplantante_bloqueado(request)
    if vendedor_error:
        return vendedor_error

    # Carrito de quien hace la request: el del cliente o el del vendedor que lo suplanta
    _, ven_codi = _carrito_token(request)

    if request.method == 'POST':
        # Agregar item al carrito
        carr_cant = data.get('carr_cant', 1)
        carr_pnet = data.get('carr_pnet') or articulo.art_pnet
        carr_pfin = data.get('carr_pfin') or articulo.art_pfin
        
        try:
            carr_cant = int(carr_cant)
            if carr_cant < 1:
                return JsonResponse(
                    {'success': False, 'detail': 'Cantidad debe ser >= 1'},
                    status=400
                )
        except (ValueError, TypeError):
            return JsonResponse(
                {'success': False, 'detail': 'carr_cant debe ser un número'},
                status=400
            )
        
        # Crear o actualizar item en carrito
        item, created = CarritoItem.objects.get_or_create(
            cli_codi=cliente,
            ven_codi_id=ven_codi,
            art_codi=articulo,
            defaults={
                'carr_cant': carr_cant,
                'carr_pnet': carr_pnet,
                'carr_pfin': carr_pfin
            }
        )
        
        # Si ya existía, incrementar cantidad
        if not created:
            item.carr_cant += carr_cant
            item.carr_pnet = carr_pnet
            item.carr_pfin = carr_pfin
            item.save()
        
        return JsonResponse({
            'success': True,
            'message': 'Item agregado al carrito',
            'carr_codi': item.carr_codi,
            'cli_codi': item.cli_codi_id,
            'art_codi': item.art_codi_id,
            'carr_cant': item.carr_cant,
            'carr_pnet': float(item.carr_pnet or 0),
            'carr_pfin': float(item.carr_pfin or 0),
        }, status=201 if created else 200)
    
    elif request.method == 'PUT':
        # Actualizar cantidad
        carr_cant = data.get('carr_cant')
        
        if carr_cant is None:
            return JsonResponse(
                {'success': False, 'detail': 'carr_cant es requerido para actualizar'},
                status=400
            )
        
        try:
            carr_cant = int(carr_cant)
            if carr_cant < 0:
                return JsonResponse(
                    {'success': False, 'detail': 'Cantidad no puede ser negativa'},
                    status=400
                )
        except (ValueError, TypeError):
            return JsonResponse(
                {'success': False, 'detail': 'carr_cant debe ser un número'},
                status=400
            )
        
        # Obtener item del carrito
        item = CarritoItem.objects.filter(
            cli_codi=cliente,
            ven_codi_id=ven_codi,
            art_codi=articulo
        ).first()
        
        if not item:
            return JsonResponse(
                {'success': False, 'detail': 'Item no está en el carrito'},
                status=404
            )
        
        if carr_cant == 0:
            # Si cantidad es 0, eliminar
            item.delete()
            return JsonResponse({
                'success': True,
                'message': 'Item eliminado del carrito'
            }, status=200)
        
        item.carr_cant = carr_cant
        item.save()
        
        return JsonResponse({
            'success': True,
            'message': 'Cantidad actualizada',
            'carr_codi': item.carr_codi,
            'carr_cant': item.carr_cant,
        }, status=200)
    
    elif request.method == 'DELETE':
        # Eliminar item del carrito
        item = CarritoItem.objects.filter(
            cli_codi=cliente,
            ven_codi_id=ven_codi,
            art_codi=articulo
        ).first()
        
        if not item:
            return JsonResponse(
                {'success': False, 'detail': 'Item no está en el carrito'},
                status=404
            )
        
        item.delete()
        
        return JsonResponse({
            'success': True,
            'message': 'Item eliminado del carrito'
        }, status=200)




# ================================================================
# IMPORTACIÓN BULK DE DATOS
# ================================================================

def _importar_detalles_comprobante(items, cache_comprobantes):
    """
    Renglones de comprobantes ("dcomprobante" de importar_datos).
    Cada renglón trae com_codi + cpb_pref + cpb_nume de su comprobante (Django
    no conoce el código de GeneXus); con eso se busca y se arma cpb_codi.
    Se procesan agrupados por comprobante y cada grupo es todo o nada: borra
    los renglones que tenía y crea los recibidos. Así, reenviar el mismo lote
    (reintento del script) no duplica renglones, y si un renglón falla el
    comprobante no queda a medias. El script manda todos los renglones de un
    comprobante en el mismo lote.
    """
    resultado = {"total": len(items), "ok": 0, "error": 0, "detalle": []}

    grupos = {}

    for item in items:

        data_item = {
            k: ((v.strip() or None) if isinstance(v, str) else v)
            for k, v in item.items()
        }

        clave = (
            data_item.pop("com_codi", None),
            data_item.pop("cpb_pref", None) or "",  # '' y no NULL, igual que en el comprobante
            data_item.pop("cpb_nume", None),
        )

        grupos.setdefault(clave, []).append((item, data_item))

    for clave, renglones in grupos.items():

        comprobante = cache_comprobantes.get(clave)

        if comprobante is None:

            comprobante = Comprobante.objects.filter(
                com_codi_id=clave[0], cpb_pref=clave[1], cpb_nume=clave[2]
            ).first()

        if comprobante is None:

            resultado["error"] += len(renglones)

            resultado["detalle"].append({
                "error": "Comprobante no encontrado (com_codi + cpb_pref + cpb_nume)",
                "comprobante": list(clave),
            })

            continue

        try:

            with transaction.atomic():

                comprobante.detalles.all().delete()

                for item, data_item in renglones:

                    if data_item.get("dcp_tota") is None:
                        data_item["dcp_tota"] = Decimal("0")

                    # dcp_boni vacío -> default (0)
                    if data_item.get("dcp_boni") is None:
                        data_item.pop("dcp_boni", None)

                    # dcp_band vacío (ventas, conceptos cancelados) -> False
                    if data_item.get("dcp_band") is None:
                        data_item["dcp_band"] = False

                    DetalleComprobante.objects.create(cpb_codi=comprobante, **data_item)

            resultado["ok"] += len(renglones)

        except Exception as e:

            resultado["error"] += len(renglones)

            resultado["detalle"].append({
                "error": str(e),
                "comprobante": list(clave),
            })

    return resultado


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def importar_datos(request):
    """
    POST /importar_datos/
    Importa datos en bulk desde JSON
    """

    if request.method == 'OPTIONS':
        return JsonResponse({'status': 'ok'})

    try:

        data = json.loads(request.body)

    except Exception as e:

        return JsonResponse({

            'success': False,
            'detail': f'JSON inválido: {str(e)}'

        }, status=400)

    MODELOS = {

        "general": (General, "gen_codi"),
        "clientes": (Clientes, "cli_codi"),
        "articulos": (Articulo, "art_codi"),

        "rubros": (Rubro, "rub_codi"),
        "subrubros": (SubRubro, "sru_codi"),
        "marcas": (Marca, "mar_codi"),
        "localidades": (Localidad, "loc_codi"),
        "vendedores": (Vendedor, "ven_codi"),
        "zonas": (Zona, "zon_codi"),

        # cuenta corriente: en este orden (el detalle busca su comprobante)
        "tcomprobante": (TipoComprobantes, "com_codi"),
        "comprobante": (Comprobante, None),     # clave: com_codi + cpb_pref + cpb_nume
        "dcomprobante": (DetalleComprobante, None),
    }

    resultados = {}

    # comprobantes ya buscados en esta request, para no consultar uno por renglón
    cache_comprobantes = {}

    try:

        # =====================================================
        # TABLA POR TABLA
        # =====================================================

        for key, (model, lookup) in MODELOS.items():

            print("===================================")
            print("IMPORTANDO:", key)

            items = data.get(key, [])

            # renglones de comprobantes: van agrupados por comprobante, no registro por registro
            if key == "dcomprobante":

                resultados[key] = _importar_detalles_comprobante(items, cache_comprobantes)

                print(
                    f"OK: {resultados[key]['ok']} | "
                    f"ERROR: {resultados[key]['error']}"
                )

                continue

            resultados[key] = {

                "total": len(items),
                "ok": 0,
                "error": 0,
                "detalle": []

            }

            # =====================================================
            # REGISTRO POR REGISTRO
            # =====================================================

            for item in items:

                try:

                    # ============================================
                    # TRANSACCION POR REGISTRO
                    # ============================================

                    with transaction.atomic():

                        data_item = (
                            item.copy()
                            if isinstance(item, dict)
                            else dict(item)
                        )

                        # ============================================
                        # LIMPIAR STRINGS / VACIOS -> NULL
                        # ============================================

                        for k, v in list(data_item.items()):

                            if isinstance(v, str):

                                v = v.strip()

                                if v == "":
                                    v = None

                            data_item[k] = v

                        # ============================================
                        # FK -> *_id
                        # ============================================

                        for field in model._meta.fields:

                            if field.is_relation and field.many_to_one:

                                fk_name = field.name

                                if fk_name in data_item:

                                    data_item[f"{fk_name}_id"] = (
                                        data_item.pop(fk_name)
                                    )

                        # =====================================================
                        # CLIENTES
                        # =====================================================

                        if key == "clientes":

                            lookup_value = data_item.get("cli_codi")

                            if lookup_value is None:

                                resultados[key]["error"] += 1

                                resultados[key]["detalle"].append({

                                    "error": "Falta cli_codi",
                                    "data": item

                                })

                                continue

                            # ============================================
                            # LIMPIAR UNIQUE
                            # ============================================

                            if not data_item.get("cli_emai"):
                                data_item["cli_emai"] = None

                            if not data_item.get("cli_cuit"):
                                data_item["cli_cuit"] = None

                            # ============================================
                            # LIMPIAR PASSWORD
                            # ============================================

                            clave = data_item.pop(
                                "cli_clav",
                                None
                            )

                            # ============================================
                            # SACAR PK DE DEFAULTS
                            # ============================================

                            data_item.pop("cli_codi", None)

                            # ============================================
                            # UPDATE OR CREATE
                            # ============================================

                            obj, created = model.objects.update_or_create(

                                cli_codi=lookup_value,

                                defaults=data_item
                            )

                            # ============================================
                            # PASSWORD
                            # ============================================

                            if clave:

                                obj.set_password(clave)

                                obj.save()

                            resultados[key]["ok"] += 1

                            continue

                        # =====================================================
                        # VENDEDORES
                        # =====================================================

                        if key == "vendedores":

                            lookup_value = data_item.get("ven_codi")

                            if lookup_value is None:

                                resultados[key]["error"] += 1

                                resultados[key]["detalle"].append({

                                    "error": "Falta ven_codi",
                                    "data": item

                                })

                                continue

                            clave = data_item.pop(
                                "ven_clav",
                                None
                            )

                            data_item.pop("ven_codi", None)

                            # ============================================
                            # 'S'/'N'/vacío -> BOOLEAN (ven_gere)
                            # ============================================

                            if "ven_gere" in data_item:

                                valor_gere = data_item["ven_gere"]

                                if isinstance(valor_gere, bool):
                                    data_item["ven_gere"] = valor_gere
                                elif valor_gere is None:
                                    data_item["ven_gere"] = False
                                else:
                                    data_item["ven_gere"] = (
                                        str(valor_gere).strip().upper() == "S"
                                    )

                            obj, created = model.objects.update_or_create(

                                ven_codi=lookup_value,

                                defaults=data_item
                            )

                            if clave:

                                obj.set_password(clave)

                                obj.save()

                            resultados[key]["ok"] += 1

                            continue

                        # =====================================================
                        # ARTICULOS
                        # =====================================================

                        if key == "articulos":

                            lookup_value = (
                                data_item.get("art_codi")
                                or
                                data_item.get("art_codi_id")
                            )

                            if lookup_value is None:

                                resultados[key]["error"] += 1

                                resultados[key]["detalle"].append({

                                    "error": "Falta art_codi",
                                    "data": item

                                })

                                continue

                            data_item.pop("art_codi", None)
                            data_item.pop("art_codi_id", None)

                            # ============================================
                            # 'S'/'N'/vacío -> BOOLEAN (art_visw)
                            # ============================================

                            if "art_visw" in data_item:

                                valor_visw = data_item["art_visw"]

                                if isinstance(valor_visw, bool):
                                    data_item["art_visw"] = valor_visw
                                elif valor_visw is None:
                                    data_item["art_visw"] = False
                                else:
                                    data_item["art_visw"] = (
                                        str(valor_visw).strip().upper() == "S"
                                    )

                            obj, created = model.objects.update_or_create(

                                art_codi=lookup_value,

                                defaults=data_item
                            )

                            resultados[key]["ok"] += 1

                            continue

                        # =====================================================
                        # GENERAL
                        # =====================================================
                        # Textos vacíos -> '' (gen_cuit, gen_dire, gen_tele,
                        # gen_emai no aceptan NULL): si uno solo fallara, el
                        # registro entero no se guarda y tampoco se actualiza
                        # la cotización (gen_dola). Sigue en RESTO.

                        if key == "general":

                            for field in model._meta.fields:

                                if (
                                    isinstance(field, models.CharField)
                                    and not field.null
                                    and field.name in data_item
                                    and data_item[field.name] is None
                                ):
                                    data_item[field.name] = ""

                        # =====================================================
                        # TIPOS DE COMPROBANTE
                        # =====================================================

                        if key == "tcomprobante":

                            lookup_value = data_item.pop("com_codi", None)

                            if lookup_value is None:

                                resultados[key]["error"] += 1

                                resultados[key]["detalle"].append({

                                    "error": "Falta com_codi",
                                    "data": item

                                })

                                continue

                            # com_fele no acepta NULL; com_deha vacío -> default (1)
                            if data_item.get("com_fele") is None:
                                data_item["com_fele"] = ""

                            if data_item.get("com_deha") is None:
                                data_item.pop("com_deha", None)

                            model.objects.update_or_create(

                                com_codi=lookup_value,

                                defaults=data_item
                            )

                            resultados[key]["ok"] += 1

                            continue

                        # =====================================================
                        # COMPROBANTES
                        # =====================================================
                        # Se identifican por com_codi + cpb_pref + cpb_nume
                        # (unique_together): cpb_codi es autonumérico de
                        # Django y GeneXus no lo conoce.

                        if key == "comprobante":

                            com_codi = data_item.pop("com_codi_id", None)

                            # '' y no NULL: dos NULL no se consideran iguales
                            # y el mismo comprobante se duplicaría
                            cpb_pref = data_item.pop("cpb_pref", None) or ""

                            cpb_nume = data_item.pop("cpb_nume", None)

                            if com_codi is None or cpb_nume is None:

                                resultados[key]["error"] += 1

                                resultados[key]["detalle"].append({

                                    "error": "Falta com_codi o cpb_nume",
                                    "data": item

                                })

                                continue

                            # banderas vacías = False (no aceptan NULL)
                            for campo_band in ("cpb_band", "vtas_band", "cob_band"):

                                if data_item.get(campo_band) is None:
                                    data_item[campo_band] = False

                            if data_item.get("cpb_tota") is None:
                                data_item["cpb_tota"] = Decimal("0")

                            # cpb_cvta vacío -> default 'CTC'
                            if data_item.get("cpb_cvta") is None:
                                data_item.pop("cpb_cvta", None)

                            obj, created = model.objects.update_or_create(

                                com_codi_id=com_codi,
                                cpb_pref=cpb_pref,
                                cpb_nume=cpb_nume,

                                defaults=data_item
                            )

                            # Los renglones NO se borran acá: si se reenvía solo la
                            # cabecera (ej. una anulación) el comprobante conserva sus
                            # renglones. Cuando llegan renglones, _importar_detalles_comprobante
                            # reemplaza los del comprobante (el script nunca los parte en dos lotes).
                            cache_comprobantes[(com_codi, cpb_pref, cpb_nume)] = obj

                            resultados[key]["ok"] += 1

                            continue

                        # =====================================================
                        # RESTO
                        # =====================================================

                        lookup_value = (
                            data_item.get(lookup)
                            or
                            data_item.get(f"{lookup}_id")
                        )

                        if lookup_value is None:

                            resultados[key]["error"] += 1

                            resultados[key]["detalle"].append({

                                "error": f"Falta campo {lookup}",
                                "data": item

                            })

                            continue

                        lookup_field = (
                            f"{lookup}_id"
                            if any(
                                f.name == lookup and f.is_relation
                                for f in model._meta.fields
                            )
                            else lookup
                        )

                        data_item.pop(lookup, None)
                        data_item.pop(f"{lookup}_id", None)

                        obj, created = model.objects.update_or_create(

                            **{
                                lookup_field: lookup_value
                            },

                            defaults=data_item
                        )

                        resultados[key]["ok"] += 1

                except Exception as e:

                    import traceback

                    print("===================================")
                    print("ERROR IMPORTANDO")
                    print("TABLA:", key)
                    print("ERROR:", str(e))
                    print(traceback.format_exc())

                    resultados[key]["error"] += 1

                    resultados[key]["detalle"].append({

                        "error": str(e),
                        "data": item

                    })

            print(
                f"OK: {resultados[key]['ok']} | "
                f"ERROR: {resultados[key]['error']}"
            )

        return JsonResponse({

            "success": True,
            "resultados": resultados

        }, status=200)

    except Exception as e:

        import traceback

        print(traceback.format_exc())

        return JsonResponse({

            "success": False,
            "error": str(e)

        }, status=500)


# ================================================================
# ACTUALIZACIÓN MASIVA DE PRECIOS (SOLO UPDATE, NUNCA CREA)
# ================================================================

PRECIOS_CAMPOS = ('art_pnet', 'art_pfin', 'art_cost', 'art_uti1', 'art_cdol')
PRECIOS_DOS_DECIMALES = Decimal('0.01')
PRECIOS_MARGEN_MINIMO = 1000  # piso del techo, para que un catálogo chico no quede súper limitado


def _q2(valor):
    """Redondea a 2 decimales, igual que un DecimalField(decimal_places=2)
    al guardar por el ORM (acá se escribe por SQL directo, así que hay
    que hacerlo a mano)."""
    return valor.quantize(PRECIOS_DOS_DECIMALES)


def _precios_limite_maximo():
    """Techo defensivo del tamaño del request, calculado en base al
    catálogo real en vez de un número fijo: si el catálogo crece o se
    achica, el límite se mueve solo, sin tocar código. El x2 da margen
    para que el catálogo pueda casi duplicarse antes de que este
    endpoint necesite un ajuste manual."""
    total_articulos = Articulo.objects.count()
    return max(total_articulos * 2, PRECIOS_MARGEN_MINIMO)


@api_view(['POST'])
@authentication_classes([APIKeyAuthentication, SimpleJWTAuthentication])
@permission_classes([IsAuthenticatedWithJWTOrAPIKey])
def actualizar_precios(request):
    """
    POST /api/actualizar-precios/

    Actualiza en bloque SOLO los campos de precio de artículos que ya
    existen (nunca crea artículos nuevos ni toca otros campos).

    Body esperado:
    {
        "articulos": [
            {"art_codi": 1023, "art_pnet": 1500.00, "art_pfin": 1815.00,
             "art_cost": 1200.00, "art_uti1": 25.00, "art_cdol": 0},
            ...
        ]
    }

    Misma lógica de negocio que Articulo.save()/recalcular_desde_dolar,
    pero resuelta en memoria en vez de con una query por artículo:
    - Si art_cdol > 0 (artículo valuado en dólares): se ignoran los
      art_cost/art_pnet/art_pfin que vengan en el body y se recalculan
      desde art_cdol * cotización vigente (General.gen_dola), el
      margen art_uti1 del body y el art_tiva/art_descu ya guardados del
      artículo. Igual que recalcular_desde_dolar().
    - Si art_cdol == 0: se graban art_cost/art_pnet/art_pfin/art_uti1
      tal cual vienen en el body (se asume que ya vienen calculados).

    Todo el UPDATE se hace en UNA sola transacción (nada de trocear en
    lotes): medido localmente con el catálogo completo (~4500
    artículos, 7 corridas por variante), una única transacción tarda
    ~21ms de mediana; trocear en lotes de 100/300/500/1000 da ~22-25ms
    (cada COMMIT extra suma su propio overhead). O sea que acá trocear
    no reduce el bloqueo (ya es de milisegundos) y encima lo hace más
    lento. Con el WAL activado en apps.py esa transacción tampoco
    bloquea a quienes solo leen (ver GestionConfig._configurar_sqlite);
    _precios_limite_maximo() pone el techo de cuánto puede llegar a
    durar, calculado en base al catálogo real (no un número fijo) para
    no quedar desactualizado si el catálogo crece o se achica.

    Se usa UPDATE parametrizado (cursor.executemany), no
    Articulo.save() ni bulk_update() del ORM, por velocidad: medido
    sobre el mismo catálogo completo, Articulo.save() por artículo es
    lo más lento (dispara 1 query extra por artículo para leer la
    cotización), bulk_update() ~3.2s (arma un UPDATE con CASE WHEN por
    fila, SQL gigante que hay que replanear), y este UPDATE
    parametrizado sin trocear ~0.02s (mismo UPDATE preparado, se
    reutiliza fila a fila).
    """
    try:
        body = json.loads(request.body)
    except Exception as e:
        return JsonResponse(
            {'success': False, 'detail': f'JSON inválido: {str(e)}'},
            status=400,
        )

    items = body.get('articulos')
    if not isinstance(items, list):
        return JsonResponse(
            {'success': False, 'detail': "Falta 'articulos' (lista)"},
            status=400,
        )

    limite_maximo = _precios_limite_maximo()
    if len(items) > limite_maximo:
        return JsonResponse(
            {
                'success': False,
                'detail': f'Máximo {limite_maximo} artículos por request, llegaron {len(items)}',
            },
            status=400,
        )

    inicio = time.monotonic()

    # -------------------------------------------------------------
    # 1) Parsear y validar cada fila en memoria (sin tocar la DB)
    # -------------------------------------------------------------
    validos = {}  # art_codi -> {campo: Decimal}
    invalidos = []

    for item in items:
        if not isinstance(item, dict):
            invalidos.append({'data': item, 'error': 'Item no es un objeto'})
            continue

        try:
            art_codi = int(item.get('art_codi'))
        except (TypeError, ValueError):
            invalidos.append({'data': item, 'error': 'art_codi inválido o ausente'})
            continue

        valores = {}
        error_campo = None
        for campo in PRECIOS_CAMPOS:
            valor = item.get(campo)
            if valor is None:
                error_campo = f'Falta {campo}'
                break
            try:
                valores[campo] = Decimal(str(valor))
            except InvalidOperation:
                error_campo = f'{campo} no es numérico: {valor!r}'
                break

        if error_campo:
            invalidos.append({'art_codi': art_codi, 'error': error_campo})
            continue

        validos[art_codi] = valores

    # -------------------------------------------------------------
    # 2) Traer de una sola vez qué art_codi existen de verdad (nunca
    #    se crea ninguno) + los datos que hacen falta para replicar
    #    recalcular_desde_dolar (art_descu, art_tiva), que no vienen
    #    en el body.
    # -------------------------------------------------------------
    codigos = list(validos.keys())
    metadata = {
        fila['art_codi']: fila
        for fila in Articulo.objects.filter(art_codi__in=codigos).values(
            'art_codi', 'art_descu', 'art_tiva'
        )
    }
    no_encontrados = [c for c in codigos if c not in metadata]
    a_actualizar = [c for c in codigos if c in metadata]

    general = General.objects.only('gen_dola').first()
    cotizacion = Decimal(str(general.gen_dola)) if general and general.gen_dola else Decimal('0')

    # -------------------------------------------------------------
    # 3) Resolver, por artículo, los valores finales a grabar
    # -------------------------------------------------------------
    a_grabar = {}  # art_codi -> (pnet, pfin, cost, uti1, cdol)
    for codigo in a_actualizar:
        valores = validos[codigo]
        art_cdol = valores['art_cdol']
        art_uti1 = valores['art_uti1']

        if art_cdol > 0:
            # Valuado en dólares: se recalcula igual que
            # Articulo.recalcular_desde_dolar(), ignorando el
            # cost/pnet/pfin que haya mandado el body.
            fila = metadata[codigo]
            art_descu = fila['art_descu'] or Decimal('0')
            art_tiva = Decimal(str(fila['art_tiva'])) if fila['art_tiva'] else Decimal('21')

            art_cost = art_cdol * cotizacion
            art_pnet = art_cost * (1 + art_uti1 / 100)
            art_pfin = (art_pnet * (1 + art_tiva / 100)) - art_descu
        else:
            art_cost = valores['art_cost']
            art_pnet = valores['art_pnet']
            art_pfin = valores['art_pfin']

        a_grabar[codigo] = (
            _q2(art_pnet), _q2(art_pfin), _q2(art_cost), _q2(art_uti1), _q2(art_cdol),
        )

    # -------------------------------------------------------------
    # 4) Actualizar todo en una sola transacción (ver docstring: es lo
    #    más rápido medido, y a este volumen no vale la pena trocear)
    # -------------------------------------------------------------
    ahora = timezone.now()
    sql = (
        "UPDATE gestion_articulo "
        "SET art_pnet=%s, art_pfin=%s, art_cost=%s, art_uti1=%s, art_cdol=%s, art_fmod=%s "
        "WHERE art_codi=%s"
    )
    filas = [
        (*a_grabar[codigo], ahora, codigo)
        for codigo in a_actualizar
    ]

    with connection.cursor() as cursor:
        with transaction.atomic():
            cursor.executemany(sql, filas)
    actualizados = len(filas)

    return JsonResponse({
        'success': True,
        'total_recibidos': len(items),
        'actualizados': actualizados,
        'no_encontrados': no_encontrados,
        'invalidos': invalidos,
        'tiempo_seg': round(time.monotonic() - inicio, 3),
    }, status=200)



# ================================================================
# ACTUALIZACIÓN MASIVA DE CLAVES DE CLIENTES (SOLO UPDATE, NUNCA CREA)
# ================================================================

# A diferencia de los precios, acá cada fila cuesta un hash PBKDF2
# (cientos de ms), así que el techo es fijo y chico: es para las claves
# que cambiaron desde el último sync, no para mandar el padrón entero.
CLAVES_LIMITE_MAXIMO = 500


@api_view(['POST'])
@authentication_classes([APIKeyAuthentication])
@permission_classes([_RequireRealAuth])
def actualizar_claves(request):
    """
    POST /api/actualizar-claves/

    Graba en bloque SOLO cli_clav de clientes que ya existen (nunca crea
    clientes ni toca otros campos). Es la vuelta del cambio de clave
    hecho desde la web (cliente_cambiar_clave / cliente_asignar_clave ->
    Registro -> GeneXus): GeneXus manda acá la clave ya aprobada.

    Solo API Key, sin bypass de API_DEBUG_MODE (como RegistroViewSet):
    son credenciales, no alcanza con un JWT de la web.

    Body esperado:
    {
        "clientes": [
            {"cli_codi": 1023, "cli_clav": "clave en texto plano"},
            ...
        ]
    }
    """
    try:
        body = json.loads(request.body)
    except Exception as e:
        return JsonResponse(
            {'success': False, 'detail': f'JSON inválido: {str(e)}'},
            status=400,
        )

    items = body.get('clientes')
    if not isinstance(items, list):
        return JsonResponse(
            {'success': False, 'detail': "Falta 'clientes' (lista)"},
            status=400,
        )

    if len(items) > CLAVES_LIMITE_MAXIMO:
        return JsonResponse(
            {
                'success': False,
                'detail': f'Máximo {CLAVES_LIMITE_MAXIMO} clientes por request, llegaron {len(items)}',
            },
            status=400,
        )

    inicio = time.monotonic()

    # -------------------------------------------------------------
    # 1) Parsear y validar cada fila en memoria (sin tocar la DB)
    # -------------------------------------------------------------
    validos = {}  # cli_codi -> clave en texto plano
    invalidos = []

    for item in items:
        if not isinstance(item, dict):
            invalidos.append({'error': 'Item no es un objeto'})
            continue

        try:
            cli_codi = int(item.get('cli_codi'))
        except (TypeError, ValueError):
            invalidos.append({'error': 'cli_codi inválido o ausente'})
            continue

        clave = item.get('cli_clav')
        if not isinstance(clave, str) or not clave.strip():
            invalidos.append({'cli_codi': cli_codi, 'error': 'Falta cli_clav'})
            continue

        validos[cli_codi] = clave

    # -------------------------------------------------------------
    # 2) Traer de una sola vez qué cli_codi existen (nunca se crea)
    # -------------------------------------------------------------
    codigos = list(validos.keys())
    existentes = set(
        Clientes.objects.filter(cli_codi__in=codigos).values_list('cli_codi', flat=True)
    )
    no_encontrados = [c for c in codigos if c not in existentes]
    a_actualizar = [c for c in codigos if c in existentes]

    # -------------------------------------------------------------
    # 3) Hashear y grabar todo en una sola transacción. Por SQL
    #    directo (como actualizar_precios) para no pasar por
    #    Clientes.save() ni sus signals: acá solo cambia la clave.
    # -------------------------------------------------------------
    from django.contrib.auth.hashers import make_password

    ahora = timezone.now()
    filas = [
        (make_password(validos[codigo]), ahora, codigo)
        for codigo in a_actualizar
    ]
    sql = "UPDATE gestion_clientes SET cli_clav=%s, cli_fmod=%s WHERE cli_codi=%s"

    with connection.cursor() as cursor:
        with transaction.atomic():
            cursor.executemany(sql, filas)

    return JsonResponse({
        'success': True,
        'total_recibidos': len(items),
        'actualizados': len(filas),
        'no_encontrados': no_encontrados,
        'invalidos': invalidos,
        'tiempo_seg': round(time.monotonic() - inicio, 3),
    }, status=200)
