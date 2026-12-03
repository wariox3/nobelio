"""Serializers de los documentos recibidos."""
from rest_framework import serializers

from apps.recepcion.models import Documento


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


class RegistroCompraSerializer(serializers.Serializer):
    """Entrada de ``POST {id}/registrar-compra/``."""

    referencia_externa = serializers.CharField(
        max_length=100, trim_whitespace=True,
        help_text="Código del documento en el software del integrador.",
    )
