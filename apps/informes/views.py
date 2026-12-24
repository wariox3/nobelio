"""`GET /api/informes/consumo/`: cuánto se usó nobelio en un periodo.

Es una app aparte porque lee de documentos, nómina y recepción, y ninguna de
ellas tiene por qué conocer a las otras.
"""
from django.db.models import Count
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers as campos
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.documentos.models import Documento, DocumentoEstado
from apps.emisores.models import Emisor
from apps.nomina.models import Nomina
from apps.nucleo.api import ErrorSolicitud, entero_de_query, fecha_de_query
from apps.nucleo.esquema import ErrorSerializer
from apps.nucleo.models import Ambiente
from apps.recepcion.models import EstadoEvento, Evento
from apps.seguridad.alcance import acotar_al_alcance

RESPUESTA_CONSUMO = inline_serializer(
    name="InformeConsumoEmisor",
    many=True,
    fields={
        "emisor": campos.IntegerField(help_text="Id del emisor."),
        "razon_social": campos.CharField(),
        "numero_identificacion": campos.CharField(),
        "documentos": campos.IntegerField(
            help_text="Documentos aceptados por la DIAN, por `fecha_emision`.",
        ),
        "nominas": campos.IntegerField(
            help_text="Nóminas aceptadas por la DIAN, por `fecha_generacion`.",
        ),
        "eventos": campos.IntegerField(
            help_text="Eventos RADIAN registrados sobre documentos recibidos, "
            "por la fecha de su firma.",
        ),
    },
)


def _fecha_obligatoria(params, nombre):
    fecha = fecha_de_query(params, nombre)
    if fecha is None:
        raise ErrorSolicitud(f"El filtro '{nombre}' es obligatorio (AAAA-MM-DD).")
    return fecha


class ConsumoView(APIView):
    """Consumo de cada emisor que alcanza el solicitante."""

    @extend_schema(
        operation_id="informes_consumo_retrieve",
        parameters=[
            OpenApiParameter(
                name="fecha_desde", type=OpenApiTypes.DATE, required=True,
                location=OpenApiParameter.QUERY,
                description="Primer día del periodo, inclusive.",
            ),
            OpenApiParameter(
                name="fecha_hasta", type=OpenApiTypes.DATE, required=True,
                location=OpenApiParameter.QUERY,
                description="Último día del periodo, inclusive.",
            ),
            OpenApiParameter(
                name="emisor", type=OpenApiTypes.INT, location=OpenApiParameter.QUERY,
                description="Acota a un emisor (dentro del alcance). Sin él, todos.",
            ),
            OpenApiParameter(
                name="cuenta", type=OpenApiTypes.INT, location=OpenApiParameter.QUERY,
                description="Acota a los emisores de una cuenta (dentro del alcance). "
                "Sin él, todos.",
            ),
        ],
        responses={200: RESPUESTA_CONSUMO, 400: ErrorSerializer},
    )
    def get(self, request):
        """Totales de documentos, nóminas y eventos de un periodo, por emisor.

        Una fila por cada emisor del alcance, en orden de razón social; los que
        no tuvieron consumo en el periodo salen en cero.

        Solo cuenta lo que la DIAN aceptó (o registró, en los eventos) en
        **producción**. Cada evento cuenta por separado, también el acuse
        automático; el documento recibido en sí no cuenta.
        """
        params = request.query_params
        desde = _fecha_obligatoria(params, "fecha_desde")
        hasta = _fecha_obligatoria(params, "fecha_hasta")
        if desde > hasta:
            raise ErrorSolicitud("'fecha_desde' no puede ser posterior a 'fecha_hasta'.")
        emisor = entero_de_query(params, "emisor")
        cuenta = entero_de_query(params, "cuenta")

        def por_emisor(modelo, campo_fecha, **aceptado):
            qs = acotar_al_alcance(modelo.objects.all(), request).filter(
                ambiente=Ambiente.PRODUCCION,
                **{f"{campo_fecha}__range": (desde, hasta)},
                **aceptado,
            )
            if emisor is not None:
                qs = qs.filter(emisor=emisor)
            if cuenta is not None:
                qs = qs.filter(emisor__cuenta=cuenta)
            # `order_by()` quita el orden del modelo, que entraría en el GROUP BY.
            return dict(
                qs.order_by().values_list("emisor").annotate(total=Count("pk"))
            )

        aceptado = DocumentoEstado.Nombre.ACEPTADO
        totales = {
            "documentos": por_emisor(Documento, "fecha_emision", estado__nombre=aceptado),
            "nominas": por_emisor(Nomina, "fecha_generacion", estado__nombre=aceptado),
            "eventos": por_emisor(Evento, "fecha", estado=EstadoEvento.REGISTRADO),
        }
        emisores = acotar_al_alcance(Emisor.objects.all(), request, "id")
        if emisor is not None:
            emisores = emisores.filter(pk=emisor)
        if cuenta is not None:
            emisores = emisores.filter(cuenta=cuenta)
        emisores = emisores.order_by("razon_social", "pk").values(
            "id", "razon_social", "numero_identificacion",
        )
        return Response([
            {
                "emisor": fila["id"],
                "razon_social": fila["razon_social"],
                "numero_identificacion": fila["numero_identificacion"],
                **{grupo: conteo.get(fila["id"], 0) for grupo, conteo in totales.items()},
            }
            for fila in emisores
        ])
