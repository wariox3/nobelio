"""`GET /api/monitor/`: todo lo que pinta el tablero de monitoreo, de una vez.

Antes el cliente lo armaba con entre 4 y 43 peticiones: los dos
`resumen-monitor/`, un conteo de software y hasta 40 páginas del listado de
documentos, que va de 10 en 10 y no filtra por fecha, para dibujar la gráfica
por hora. Aquí son seis consultas fijas, sin importar cuántos documentos haya.

Es una app aparte y no parte de `nucleo` porque lee de documentos, nómina y
emisores, y `nucleo` es la base de la que dependen ellas: ponerlo ahí invertiría
la dependencia.

Los conteos son las mismas funciones que usan los dos `resumen-monitor/`, para
que el tablero y esos endpoints no puedan contar distinto.
"""
from datetime import timedelta

from django.db.models import Count, Q
from django.db.models.functions import ExtractHour
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers as campos
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.documentos.models import Documento, DocumentoEstado
from apps.documentos.serializers import DocumentoListaSerializer
from apps.documentos.servicios import conteos_monitor as conteos_documentos
from apps.documentos.views import DocumentoViewSet
from apps.documentos.views.documento import RESPUESTA_RESUMEN_MONITOR, para_listado
from apps.emisores.models import SoftwareDian
from apps.nomina.models import Nomina
from apps.nomina.servicios import conteos_monitor as conteos_nominas
from apps.nomina.views.nomina import RESPUESTA_RESUMEN_MONITOR_NOMINA
from apps.nucleo.api import entero_de_query
from apps.nucleo.models import Ambiente
from apps.seguridad.alcance import acotar_al_alcance

HORAS_GRAFICA = 24
CANTIDAD_ULTIMOS = 10

RESPUESTA_MONITOR = inline_serializer(
    name="MonitorRespuesta",
    fields={
        "documentos": RESPUESTA_RESUMEN_MONITOR,
        "nominas": RESPUESTA_RESUMEN_MONITOR_NOMINA,
        "software_sin_set": campos.IntegerField(
            help_text="Softwares con `set_pruebas_aceptado = false`.",
        ),
        "emitidos_por_hora": inline_serializer(
            name="MonitorEmitidosPorHora",
            many=True,
            fields={
                "hora": campos.CharField(
                    help_text="Inicio de la franja en hora local, `AAAA-MM-DDTHH:00`.",
                ),
                "total": campos.IntegerField(),
            },
            help_text=(
                "Siempre 24 franjas de una hora, de la que empezó hace 23 horas "
                "a la actual, en orden ascendente. Sin borradores."
            ),
        ),
        "ultimos_documentos": DocumentoListaSerializer(
            many=True,
            help_text="Los 10 documentos de producción más recientes.",
        ),
    },
)


class MonitorView(APIView):
    """Resumen del tablero de monitoreo en una sola respuesta.

    Respeta el alcance como los `ViewSet` (`AlcanceEmisorMixin`): cada parte
    cuenta solo los emisores que alcanza el solicitante, y ``?emisor=`` acota
    a uno de ellos, igual que en los `resumen-monitor/`.
    """

    def _acotado(self, qs):
        qs = acotar_al_alcance(qs, self.request)
        if self.emisor is not None:
            qs = qs.filter(emisor=self.emisor)
        return qs

    @extend_schema(
        operation_id="monitor_retrieve",
        parameters=[
            OpenApiParameter(
                name="emisor", type=OpenApiTypes.INT, location=OpenApiParameter.QUERY,
                description="Acota todo el resumen a un emisor (dentro del alcance).",
            ),
        ],
        responses={200: RESPUESTA_MONITOR},
    )
    def get(self, request):
        """Conteos por estado, software sin set, gráfica por hora y últimos documentos.

        - `documentos` y `nominas`: lo mismo que sus `resumen-monitor/`.
        - `software_sin_set`: softwares cuyo Set de Pruebas no está aceptado.
        - `emitidos_por_hora`: 24 franjas de una hora en la zona del servidor
          (`TIME_ZONE`), la última es la actual; las vacías van en 0. Cuenta
          por `fecha_emision` y `hora_emision` y deja fuera los borradores,
          cuya fecha es la de creación y no la de emisión.
        - `ultimos_documentos`: los 10 de producción (`ambiente = 1`) más
          recientes, con la forma del listado de documentos.
        """
        self.emisor = entero_de_query(request.query_params, "emisor")
        documentos = self._acotado(Documento.objects.all())
        return Response({
            "documentos": conteos_documentos(documentos),
            "nominas": conteos_nominas(self._acotado(Nomina.objects.all())),
            "software_sin_set": self._acotado(
                SoftwareDian.objects.filter(set_pruebas_aceptado=False),
            ).count(),
            "emitidos_por_hora": emitidos_por_hora(documentos),
            "ultimos_documentos": DocumentoListaSerializer(
                ultimos_documentos(self._acotado(DocumentoViewSet.queryset.all())),
                many=True,
                context={"request": request},
            ).data,
        })


def emitidos_por_hora(documentos):
    """Documentos emitidos en cada una de las últimas 24 horas, en hora local.

    `fecha_emision` y `hora_emision` son dos campos en la hora local, así que
    la ventana se calcula en esa zona y se filtra por los dos: todo lo de hoy
    y lo de ayer desde la hora de inicio. Un solo GROUP BY por fecha y hora;
    las franjas sin documentos se rellenan con 0. Lo que el GROUP BY devuelva
    fuera de la ventana —un documento de hoy con hora futura— no se cuenta.
    """
    actual = timezone.localtime().replace(minute=0, second=0, microsecond=0)
    franjas = [actual - timedelta(hours=n) for n in range(HORAS_GRAFICA - 1, -1, -1)]
    inicio = franjas[0]
    filas = (
        documentos
        .exclude(estado__nombre=DocumentoEstado.Nombre.BORRADOR)
        .filter(
            Q(fecha_emision=actual.date())
            | Q(fecha_emision=inicio.date(), hora_emision__gte=inicio.time())
        )
        .order_by()
        .values("fecha_emision", hora=ExtractHour("hora_emision"))
        .annotate(total=Count("id"))
    )
    totales = {(f["fecha_emision"], f["hora"]): f["total"] for f in filas}
    return [
        {
            "hora": franja.strftime("%Y-%m-%dT%H:00"),
            "total": totales.get((franja.date(), franja.hour), 0),
        }
        for franja in franjas
    ]


def ultimos_documentos(documentos):
    """Los documentos de producción más recientes, listos para el listado.

    ``documentos`` es el queryset del `DocumentoViewSet` ya acotado: trae sus
    `select_related`, y `para_listado` pone las precargas del listado.
    """
    return (
        para_listado(documentos.filter(ambiente=Ambiente.PRODUCCION))
        .order_by("-fecha_emision", "-hora_emision")[:CANTIDAD_ULTIMOS]
    )
