"""Serializers de los documentos recibidos."""
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.recepcion.models import Documento

from .adjunto import AdjuntoSerializer
from .evento import EventoSerializer


class DocumentoRecibidoResumenSerializer(serializers.ModelSerializer):
    """Lo que se muestra de cada documento dentro de su correo."""

    documento_tipo = serializers.SlugRelatedField(slug_field="codigo", read_only=True)
    forma_pago_nombre = serializers.CharField(
        source="forma_pago.nombre", read_only=True, allow_null=True,
    )

    class Meta:
        model = Documento
        fields = [
            "id", "emisor", "documento_tipo", "numero", "cufe_cude",
            "fecha_emision", "proveedor_numero_identificacion",
            "proveedor_razon_social", "forma_pago", "forma_pago_nombre",
            "total_a_pagar", "validacion_codigo", "verificacion_estado", "radian_estado",
            "estado_recepcion", "estado_descartado", "registro_compra",
            "referencia_externa",
        ]
        read_only_fields = fields


class DocumentoRecibidoSerializer(serializers.ModelSerializer):
    """Un documento recibido. Los archivos no van aquí: se bajan por sus rutas
    (``xml/``, ``xml-factura/`` y ``pdf/``)."""

    documento_tipo = serializers.SlugRelatedField(slug_field="codigo", read_only=True)
    moneda = serializers.SlugRelatedField(slug_field="codigo", read_only=True)
    forma_pago_nombre = serializers.CharField(
        source="forma_pago.nombre", read_only=True, allow_null=True,
    )
    # Los anota la vista con EXISTS (`DocumentoRecibidoViewSet.get_queryset`).
    tiene_xml_factura = serializers.BooleanField(read_only=True)
    tiene_pdf = serializers.BooleanField(read_only=True)

    class Meta:
        model = Documento
        fields = [
            "id", "emisor", "correo", "documento_tipo", "tipo_codigo_dian",
            "numero", "cufe_cude", "fecha_emision", "hora_emision",
            "proveedor_numero_identificacion", "proveedor_digito_verificacion",
            "proveedor_razon_social", "proveedor_tipo_identificacion",
            "proveedor_tipo_organizacion", "receptor_numero_identificacion", "moneda",
            "forma_pago", "forma_pago_nombre",
            "valor_bruto", "total_impuestos", "total_a_pagar",
            "validacion_codigo", "fecha_validacion", "ambiente",
            "verificacion_estado", "verificacion_codigo", "verificacion_descripcion",
            "verificado_en", "radian_estado", "estado_recepcion",
            "estado_descartado", "registro_compra", "referencia_externa",
            "tiene_xml_factura", "tiene_pdf", "creado_en",
        ]
        read_only_fields = fields


class DocumentoRecibidoDetalleSerializer(DocumentoRecibidoSerializer):
    """Un documento recibido con sus eventos y sus adjuntos, en una sola
    respuesta (``GET {id}/detalle/``).

    Las listas no salen del modelo: las arma la vista, que es la que sabe qué
    alcanza quien pide, y las pasa en el contexto (``eventos``, ``adjuntos`` y
    ``otros_adjuntos``).
    """

    eventos = serializers.SerializerMethodField()
    adjuntos = serializers.SerializerMethodField()
    otros_adjuntos = serializers.SerializerMethodField()

    class Meta(DocumentoRecibidoSerializer.Meta):
        fields = DocumentoRecibidoSerializer.Meta.fields + [
            "eventos", "adjuntos", "otros_adjuntos",
        ]
        read_only_fields = fields

    @extend_schema_field(EventoSerializer(many=True))
    def get_eventos(self, documento):
        """Los eventos RADIAN pedidos sobre el documento, en el orden en que se
        pidieron, en cualquier estado."""
        return EventoSerializer(self.context["eventos"], many=True).data

    @extend_schema_field(AdjuntoSerializer(many=True))
    def get_adjuntos(self, documento):
        """Los archivos del documento: XML recibido, XML del documento y PDF."""
        return AdjuntoSerializer(self.context["adjuntos"], many=True).data

    @extend_schema_field(AdjuntoSerializer(many=True))
    def get_otros_adjuntos(self, documento):
        """Los demás archivos del correo del que vino (rol ``otro``)."""
        return AdjuntoSerializer(self.context["otros_adjuntos"], many=True).data


class RegistroCompraSerializer(serializers.Serializer):
    """Entrada de ``POST {id}/registrar-compra/``."""

    referencia_externa = serializers.CharField(
        max_length=100, trim_whitespace=True,
        help_text="Código del documento en el software del integrador.",
    )
