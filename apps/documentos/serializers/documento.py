"""Serializers de lectura y creación del documento electrónico."""
import json
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers

from apps.catalogos.memoria import RelacionDeCatalogo
from apps.catalogos.models import TipoOperacion
from apps.documentos import models
from apps.emisores.models import Emisor, Resolucion
from apps.emisores.servicios import motivo_no_puede_emitir
from apps.nucleo.entorno import validar_ambiente_de_creacion
from apps.nucleo.serializers import EstructuraEstricta
from apps.seguridad.alcance import RelacionDelAlcance

from .adquiriente import AdquirienteSerializer
from .documento_detalle import MENSAJE_PERIODO_AL_REVES, DocumentoDetalleSerializer
from .documento_pos import DocumentoPOSSerializer
from .documento_referencia_externo import DocumentoReferenciaExternoSerializer
from .documento_error import DocumentoErrorSerializer

# El emisor solo conoce el número que le dio la DIAN, no nuestros ids, así que
# el documento se crea con `numero_resolucion` y aquí se traduce a la fila.
MENSAJE_RESOLUCION_NO_ENCONTRADA = (
    "El emisor no tiene una resolución activa con ese número."
)
MENSAJE_RESOLUCION_AMBIGUA = (
    "El emisor tiene varias resoluciones activas con ese número; el prefijo del "
    "documento no distingue cuál usar."
)
MENSAJE_DOCUMENTO_NO_EDITABLE = (
    "El documento ya fue firmado y no se puede modificar."
)


# Factura y documento soporte. La lista vive en el modelo porque
# `generar_y_firmar` exige lo mismo al emitir.
TIPOS_CON_RESOLUCION = models.DocumentoTipo.CODIGOS_CON_RESOLUCION


# `parametros_webhook` es del ERP y nobelio no lo interpreta, pero viaja en cada
# aviso de webhook del documento: el tope evita que un ERP convierta el aviso en
# un vehículo de datos. Se mide sobre el JSON compacto, en bytes UTF-8.
MAXIMO_PARAMETROS_WEBHOOK = 2048
MENSAJE_PARAMETROS_WEBHOOK_NO_OBJETO = (
    "Se espera un objeto JSON, por ejemplo {\"modulo\": \"TUR\"}."
)
MENSAJE_PARAMETROS_WEBHOOK_GRANDE = (
    f"No puede ocupar más de {MAXIMO_PARAMETROS_WEBHOOK} bytes serializado en JSON."
)


class ParametrosWebhookField(serializers.DictField):
    """Objeto JSON libre del ERP: se exige que sea objeto y que no pase del tope.

    Sus claves no se validan —son del ERP—, así que no pasa por
    `EstructuraEstricta`: el recorrido solo baja a los anidados que lo llevan.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("help_text", (
            "Objeto JSON libre del ERP (máximo "
            f"{MAXIMO_PARAMETROS_WEBHOOK} bytes). nobelio no lo interpreta: lo "
            "guarda y lo devuelve tal cual, como `parametros_webhook`, en los "
            "avisos de webhook de validación y notificación de este documento. "
            "Si no se manda, los avisos no llevan la clave."
        ))
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        # `DictField` acepta un `QueryDict` de formulario; aquí solo vale el
        # objeto JSON.
        # `ValidationError` y no `self.fail`: el mensaje lleva llaves, y `fail`
        # lo pasa por `str.format`.
        if not isinstance(data, dict):
            raise serializers.ValidationError(
                MENSAJE_PARAMETROS_WEBHOOK_NO_OBJETO, code="not_a_dict",
            )
        serializado = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(serializado.encode()) > MAXIMO_PARAMETROS_WEBHOOK:
            raise serializers.ValidationError(
                MENSAJE_PARAMETROS_WEBHOOK_GRANDE, code="demasiado_grande",
            )
        # Tal cual llegó: sin convertir los valores, que son del ERP.
        return data


def mensaje_sin_resolucion(tipo):
    """Mensaje para un documento que se numera con resolución y no la indica."""
    return (
        f"{tipo.nombre} debe indicar el número de una resolución activa del emisor."
    )


def mensaje_descuentos_mayores_que_el_bruto(descuentos, bruto):
    """Mensaje para unos descuentos globales que superan el valor bruto."""
    return (
        f"Los descuentos del documento ({descuentos}) no pueden superar su valor "
        f"bruto ({bruto}), que es la suma de los totales de las líneas."
    )


def mensaje_retencion_no_admitida(tipo, tributo):
    """Mensaje para una retención en un tipo que no las separa del total."""
    return (
        f"{tipo.nombre} no admite retenciones: {tributo.nombre} "
        f"({tributo.codigo}) solo va en el documento soporte y su nota de ajuste."
    )


def mensaje_tarifa_no_admitida(tributo, tarifa):
    """Mensaje para una tarifa que no está en la lista de la DIAN del tributo."""
    admitidas = ", ".join(
        f"{t.normalize():f}" for t in sorted(tributo.TARIFAS[tributo.codigo])
    )
    return (
        f"La tarifa {tarifa.normalize():f} % no existe para {tributo.nombre} "
        f"({tributo.codigo}); las de la DIAN son: {admitidas}."
    )


def mensaje_lineas_repetidas(repetidos):
    """Mensaje para un documento con números de línea repetidos."""
    return (
        "Los números de línea no pueden repetirse dentro del documento: "
        f"{', '.join(str(numero) for numero in repetidos)}."
    )


def mensaje_resolucion_no_aplica(tipo):
    """Mensaje para un documento que no se numera con resolución y trae una."""
    return (
        f"{tipo.nombre} no se numera con resolución: envíe `numero_resolucion` "
        "vacío."
    )

# Tipos cuyo XML se construye con DiscrepancyResponse y BillingReference: sin
# el documento corregido no hay nota que valga (ver `_ConstructorNotaUBL`). La
# lista vive en el modelo porque `generar_y_firmar` exige lo mismo al emitir.
# La nota crédito y la débito de factura pueden ir sin referencia: salen como
# «sin referencia a facturas» (CustomizationID 22 y 32).
TIPOS_QUE_EXIGEN_REFERENCIA = models.DocumentoTipo.CODIGOS_CON_REFERENCIA_OBLIGATORIA
# Todas las notas, exijan o no la referencia.
TIPOS_NOTA = models.DocumentoTipo.CODIGOS_CON_REFERENCIA

# Qué tipo de documento corrige cada nota. La nota de factura referencia un
# CUFE, la de ajuste un CUDS y la del documento equivalente un CUDE: cada una
# solo tiene sentido sobre el suyo, y el XML lo dice en el @schemeName.
TIPO_QUE_CORRIGE_CADA_NOTA = {
    models.DocumentoTipo.Codigo.NOTA_CREDITO: models.DocumentoTipo.Codigo.FACTURA_VENTA,
    models.DocumentoTipo.Codigo.NOTA_DEBITO: models.DocumentoTipo.Codigo.FACTURA_VENTA,
    models.DocumentoTipo.Codigo.NOTA_AJUSTE: models.DocumentoTipo.Codigo.DOCUMENTO_SOPORTE,
    models.DocumentoTipo.Codigo.NOTA_AJUSTE_DE_CREDITO:
        models.DocumentoTipo.Codigo.DOCUMENTO_EQUIVALENTE_POS,
    models.DocumentoTipo.Codigo.NOTA_AJUSTE_DE_DEBITO:
        models.DocumentoTipo.Codigo.DOCUMENTO_EQUIVALENTE_POS,
}


# Lista de conceptos de corrección (ResponseCode) aplicable a cada tipo de nota.
CONCEPTOS_POR_TIPO = {
    models.DocumentoTipo.Codigo.NOTA_CREDITO: models.Documento.ConceptoNotaCredito,
    models.DocumentoTipo.Codigo.NOTA_DEBITO: models.Documento.ConceptoNotaDebito,
    # La nota de ajuste tiene su propia lista (ConceptoNotaAjuste del anexo DS):
    # los códigos coinciden en número con los de la nota crédito pero no en
    # redacción, y es la que la DIAN valida en el ResponseCode.
    models.DocumentoTipo.Codigo.NOTA_AJUSTE: models.Documento.ConceptoNotaAjuste,
    # Y las del documento equivalente, la suya (numeral 16.6): las dos, crédito
    # y débito, comparten lista.
    models.DocumentoTipo.Codigo.NOTA_AJUSTE_DE_CREDITO:
        models.Documento.ConceptoNotaAjusteDocumentoEquivalente,
    models.DocumentoTipo.Codigo.NOTA_AJUSTE_DE_DEBITO:
        models.Documento.ConceptoNotaAjusteDocumentoEquivalente,
}


def mensaje_concepto_invalido(tipo, conceptos):
    """Mensaje que enumera los conceptos válidos para ese tipo de nota."""
    opciones = ", ".join(f"{c.value} ({c.label})" for c in conceptos)
    return (
        f"Indique por qué se corrige el documento. Para una {tipo.nombre.lower()} "
        f"los conceptos son: {opciones}."
    )


MENSAJE_CONCEPTO_SOLO_EN_NOTAS = (
    "Solo las notas —crédito, débito y de ajuste— llevan concepto de corrección."
)

# Forma de pago a crédito (lista FormasPago de la DIAN): 1 contado, 2 crédito.
CODIGO_FORMA_PAGO_CREDITO = "2"

MENSAJE_CREDITO_SIN_VENCIMIENTO = (
    "Una venta a crédito debe indicar hasta cuándo hay plazo para pagar: "
    "informe la fecha de vencimiento."
)
MENSAJE_VENCIMIENTO_ANTERIOR_A_EMISION = (
    "La fecha de vencimiento no puede ser anterior a la de emisión."
)


def mensaje_vencimiento_en_nota(tipo):
    """Mensaje para una nota que trae fecha de vencimiento."""
    return (
        f"{tipo.nombre} no lleva fecha de vencimiento: envíe `fecha_vencimiento` "
        "en null."
    )


def mensaje_referencia_de_otro_tipo(tipo, esperado, referencia):
    """Mensaje para una nota que referencia un documento que no corrige."""
    return (
        f"Una {tipo.nombre.lower()} corrige un documento de tipo "
        f"{esperado.label.lower()}, y el {referencia.numero or referencia.pk} es "
        f"{referencia.documento_tipo.nombre.lower()}."
    )


def mensaje_referencia_no_aceptada(referencia):
    """Mensaje para una nota sobre un documento que la DIAN no ha aceptado."""
    return (
        f"El documento {referencia.numero or referencia.pk} está "
        f"«{referencia.estado.descripcion}»: solo se corrige un documento "
        "aceptado por la DIAN, porque la nota lleva su CUFE y la DIAN comprueba "
        "que exista."
    )


def mensaje_referencia_de_otro_ambiente(referencia):
    """Mensaje para una nota de un ambiente sobre un documento del otro."""
    return (
        f"El documento {referencia.numero or referencia.pk} es del ambiente "
        f"{referencia.ambiente} ({referencia.get_ambiente_display().lower()}): la "
        "nota tiene que ir en el mismo."
    )


MENSAJE_ANULACION_SIN_REFERENCIA = (
    "Una anulación de factura (concepto 2) debe referenciar la factura que "
    "anula: indique su id en `documento_referencia` o, si se emitió en otro "
    "sistema, sus datos en `documento_referencia_externo`."
)


def mensaje_nota_sin_referencia(tipo):
    """Mensaje para una nota que no indica el documento que corrige.

    Nombra el tipo que corrige esa nota (`TIPO_QUE_CORRIGE_CADA_NOTA`): la de
    ajuste referencia un documento soporte, no una factura.
    """
    esperado = TIPO_QUE_CORRIGE_CADA_NOTA[tipo.codigo]
    mensaje = (
        f"Una {tipo.nombre.lower()} debe referenciar el documento que corrige: "
        "indique en `documento_referencia` el id del documento de tipo "
        f"{esperado.label.lower()}"
    )
    if tipo.codigo in TIPOS_CON_REFERENCIA_EXTERNA:
        mensaje += (
            " o, si se emitió en otro sistema, sus datos en "
            "`documento_referencia_externo`"
        )
    return mensaje + "."


# Las notas que admiten un documento corregido emitido fuera de nobelio.
TIPOS_CON_REFERENCIA_EXTERNA = models.DocumentoTipo.CODIGOS_CON_REFERENCIA_EXTERNA

MENSAJE_DOS_REFERENCIAS = (
    "Indique el documento que corrige la nota de una sola forma: "
    "`documento_referencia` si está en nobelio o `documento_referencia_externo` "
    "si se emitió en otro sistema, no los dos."
)


def mensaje_referencia_externa_no_aplica(tipo):
    """Mensaje para un documento que no admite referencia externa y la trae."""
    return (
        f"{tipo.nombre} no admite `documento_referencia_externo`: por ahora solo "
        "la nota crédito y la nota de ajuste al documento soporte pueden corregir "
        "un documento emitido en otro sistema."
    )


def mensaje_referencia_externa_en_nobelio(documento):
    """Mensaje para una referencia externa a un documento que sí está en nobelio."""
    return (
        f"El documento {documento.numero} con ese CUFE/CUDE/CUDS está en nobelio: "
        f"indique su id ({documento.pk}) en `documento_referencia` en vez de "
        "`documento_referencia_externo`."
    )


MENSAJE_REFERENCIA_EXTERNA_POSTERIOR = (
    "La fecha del documento corregido no puede ser posterior a la de la nota."
)


def mensaje_fecha_emision_no_es_hoy(hoy):
    """Mensaje para una fecha de emisión que no es la de hoy.

    La regla FAD09 de la DIAN exige que la fecha de generación coincida con la
    de la firma, y se firma en el momento de emitir: cualquier otra fecha
    produce un rechazo que ya cuesta un consecutivo.
    """
    return (
        f"La fecha de emisión debe ser la de hoy ({hoy}): la DIAN rechaza "
        "(regla FAD09) los documentos cuya fecha de generación no coincide "
        "con la fecha de la firma."
    )



# Los tipos con fecha de la operación aparte de la de emisión.
TIPOS_CON_FECHA_COMPRA = frozenset({
    models.DocumentoTipo.Codigo.DOCUMENTO_SOPORTE,
    models.DocumentoTipo.Codigo.NOTA_AJUSTE,
})


def mensaje_fecha_compra_no_aplica(tipo):
    """Mensaje para una fecha de compra en un tipo que no la lleva."""
    return (
        f"{tipo.nombre} no lleva fecha de compra: solo va en el documento "
        f"soporte y su nota de ajuste."
    )


def mensaje_tipo_operacion_no_aplica(tipo):
    """Mensaje para un tipo de operación en un tipo que no lo elige."""
    return (
        f"{tipo.nombre} no lleva tipo de operación: solo lo elige la factura de "
        f"venta. En las notas y el documento soporte sale del propio documento."
    )


def mensaje_tipo_operacion_no_admitido(tipo_operacion):
    """Mensaje para un tipo de operación que nobelio todavía no construye."""
    return (
        f"El tipo de operación {tipo_operacion.codigo} ({tipo_operacion.nombre}) "
        f"todavía no se puede emitir: solo se admiten 10 (estándar), 09 (AIU) y "
        f"12 (transporte)."
    )


MENSAJE_TRANSPORTE_SIN_REMESA = (
    "Una factura de transporte (tipo de operación 12) tiene que facturar al "
    "menos una remesa del RNDC: informe `remesa` en las líneas que la facturan. "
    "Las líneas sin remesa son servicios adicionales."
)
MENSAJE_REMESA_SOLO_EN_TRANSPORTE = (
    "La remesa solo va en una factura de transporte (`tipo_operacion` 12)."
)


def mensaje_fecha_compra_futura(hoy):
    """Mensaje para una fecha de compra posterior a hoy."""
    return f"La fecha de compra no puede ser posterior a hoy ({hoy})."


def mensaje_prefijo_ajeno(resolucion):
    """Mensaje para un prefijo que no es el que autorizó la resolución."""
    prefijo = f"'{resolucion.prefijo}'" if resolucion.prefijo else "sin prefijo"
    return (
        f"La resolución {resolucion.numero_resolucion} numera {prefijo}, "
        "no con este prefijo."
    )


def mensaje_consecutivo_fuera_de_rango(resolucion):
    """Mensaje para un consecutivo fuera del rango autorizado."""
    return (
        f"Está fuera del rango autorizado por la resolución "
        f"{resolucion.numero_resolucion} ({resolucion.rango_desde} a "
        f"{resolucion.rango_hasta})."
    )


# Cuánto se admite de diferencia entre el impuesto informado y el calculado.
# Un céntimo: es lo máximo que puede separar a dos redondeos legítimos del mismo
# producto a dos decimales, y por debajo de eso ya no hay error que avisar.
TOLERANCIA_IMPUESTO = Decimal("0.01")
CERO = Decimal("0")
CIEN = Decimal("100")


def mensaje_impuesto_descuadrado(linea, tributo, esperado, recibido):
    """Mensaje del impuesto que no cuadra con su base y su tarifa."""
    return (
        f"Línea {linea}, tributo {tributo}: la tarifa aplicada sobre la base da "
        f"{esperado} y se informó {recibido}."
    )


MENSAJE_POS_SIN_DATOS = (
    "El documento equivalente P.O.S. necesita el bloque `pos` con la caja y los "
    "datos de la venta: sin él no se pueden armar las extensiones que la DIAN "
    "exige (reglas DEPD11 y DEPD21)."
)
MENSAJE_POS_SOLO_EN_POS = (
    "Solo el documento equivalente P.O.S. lleva el bloque `pos`."
)


def _precargar(instancia, relacion, objetos):
    """Deja ``objetos`` como el contenido ya leído de una relación a muchos.

    Es lo mismo que hace ``prefetch_related`` después de su consulta: un
    queryset con el resultado puesto, guardado donde el manager lo busca. Así
    ``instancia.<relacion>.all()`` devuelve esos objetos sin ir a la base.
    """
    queryset = getattr(instancia, relacion).get_queryset()
    queryset._result_cache = list(objetos)
    queryset._prefetch_done = True
    instancia.__dict__.setdefault("_prefetched_objects_cache", {})[relacion] = queryset


class DocumentoSerializer(serializers.ModelSerializer):
    """Serializer de lectura del documento, con detalles anidados."""

    detalles = DocumentoDetalleSerializer(many=True, read_only=True)
    errores = DocumentoErrorSerializer(many=True, read_only=True)
    adquiriente = AdquirienteSerializer(read_only=True)
    # Solo lo trae el P.O.S.; en los demás tipos sale nulo.
    pos = DocumentoPOSSerializer(read_only=True)
    documento_tipo_nombre = serializers.CharField(
        source="documento_tipo.nombre", read_only=True
    )
    estado_nombre = serializers.CharField(source="estado.nombre", read_only=True)
    estado_descripcion = serializers.CharField(source="estado.descripcion", read_only=True)
    emisor_razon_social = serializers.CharField(source="emisor.razon_social", read_only=True)
    # El número es lo que el emisor reconoce de su resolución; el id es interno.
    resolucion_numero = serializers.CharField(
        source="resolucion.numero_resolucion", read_only=True, default=None,
    )
    documento_referencia_externo = DocumentoReferenciaExternoSerializer(
        read_only=True, allow_null=True,
    )
    parametros_webhook = ParametrosWebhookField(read_only=True, allow_null=True)

    class Meta:
        model = models.Documento
        fields = [
            "id", "documento_tipo", "documento_tipo_nombre",
            "estado", "estado_nombre", "estado_descripcion",
            "emisor", "emisor_razon_social",
            "resolucion", "resolucion_numero", "adquiriente",
            "prefijo", "consecutivo", "numero", "cufe_cude", "track_id",
            "envio", "ambiente", "fecha_validacion", "notificado",
            "respuesta_validado", "referencia_externa", "parametros_webhook", "errores",
            "concepto_correccion", "fecha_vencimiento",
            "orden_compra", "orden_compra_fecha", "orden_compra_tipo",
            "orden_compra_documento",
            "fecha_emision", "hora_emision", "fecha_compra",
            "moneda", "forma_pago", "medio_pago", "tipo_operacion",
            "valor_bruto", "total_impuestos",
            "total_descuentos", "descuentos_motivo", "total_cargos", "cargos_motivo",
            "total_a_pagar", "documento_referencia", "documento_referencia_externo",
            "observaciones", "detalles", "pos", "creado_en", "actualizado_en",
        ]
        read_only_fields = [
            "estado", "cufe_cude", "track_id", "envio", "ambiente", "fecha_validacion",
            "notificado", "respuesta_validado",
            "valor_bruto", "total_impuestos",
            "total_a_pagar", "creado_en", "actualizado_en",
        ]


class DocumentoListaSerializer(DocumentoSerializer):
    """Versión para el listado: sin las líneas anidadas y, del estado, solo el nombre.

    De los errores va solo cuántos son: para pintar la lista basta saber que un
    documento tiene rechazos, y el detalle es quien los explica. Además el
    ViewSet lo resuelve anotando un ``COUNT``, así que ni siquiera se traen las
    filas de error.
    """

    detalles = None  # se quita el campo heredado
    estado_descripcion = None  # en la lista solo va estado_nombre
    errores = None  # en la lista solo va el conteo
    total_errores = serializers.SerializerMethodField()

    class Meta(DocumentoSerializer.Meta):
        fields = [
            *[
                f for f in DocumentoSerializer.Meta.fields
                if f not in {"detalles", "estado_descripcion", "errores"}
            ],
            "total_errores",
        ]
        read_only_fields = [
            f for f in DocumentoSerializer.Meta.read_only_fields
            if f not in {"detalles", "estado_descripcion"}
        ]

    def get_total_errores(self, obj) -> int:
        """Usa la anotación del ViewSet; si no está, cuenta a mano."""
        anotado = getattr(obj, "total_errores", None)
        return anotado if anotado is not None else obj.errores.count()


class DocumentoCrearSerializer(EstructuraEstricta, serializers.ModelSerializer):
    """Serializer de creación con detalles e impuestos anidados.

    Calcula automáticamente los totales a partir de los detalles.

    La estructura es estricta en todos los niveles: una clave que no sea un
    campo escribible —aquí o en el adquiriente, las líneas, sus impuestos o el
    bloque `pos`— responde 400 con el código `campo_desconocido`, en vez de
    perderse.
    Se comprueba antes que ningún dato, junto con los obligatorios que falten: si
    la estructura está mal, la respuesta solo trae eso, y los errores de datos
    salen en el intento siguiente.

    La resolución se indica siempre con `numero_resolucion` (el número que la
    DIAN le dio al emisor, lo único que este conoce); el id no se acepta. Los
    datos del `adquiriente` van anidados en cada documento y se guardan con él.
    """

    # Moneda, forma y medio de pago salen de la memoria de catálogos; el tipo de
    # documento no es catálogo y se busca en la base.
    serializer_related_field = RelacionDeCatalogo

    detalles = DocumentoDetalleSerializer(many=True)
    # Solo el P.O.S. lo lleva; lo comprueba `_validar_pos`, que es quien conoce
    # el tipo de documento.
    pos = DocumentoPOSSerializer(required=False)
    # Clave obligatoria en todos los tipos, como `prefijo`, pero admite `""`:
    # solo la factura, el documento soporte y el P.O.S. se numeran con
    # resolución, y las notas —que llevan su propia numeración y cuyo XML ni
    # siquiera incluye el InvoiceControl— la mandan vacía. Que un tipo con
    # resolución la traiga con valor, y una nota vacía, lo exige `validate()`.
    numero_resolucion = serializers.CharField(
        write_only=True, required=True, allow_blank=True,
    )
    adquiriente = AdquirienteSerializer()
    # Todo lo que se referencia se busca solo dentro del alcance del
    # solicitante: un id de otra cuenta responde igual que uno inexistente.
    # Con su certificado: `validate()` comprueba que sea vigente, y traerlo aparte
    # era otra consulta.
    emisor = RelacionDelAlcance(
        queryset=Emisor.objects.select_related("certificado"), campo_emisor="id",
    )
    # Con su tipo y su estado: `_validar_referencia` mira los dos.
    documento_referencia = RelacionDelAlcance(
        queryset=models.Documento.objects.select_related("documento_tipo", "estado"),
        required=False, allow_null=True,
    )
    # El documento corregido cuando se emitió en otro sistema (solo la nota
    # crédito y la de ajuste, por ahora): excluyente con `documento_referencia`.
    documento_referencia_externo = DocumentoReferenciaExternoSerializer(
        required=False, allow_null=True,
    )
    # Opcional: torio y los demás ERP no lo mandan. Es un valor opaco del ERP
    # que vuelve en los avisos de webhook del documento.
    parametros_webhook = ParametrosWebhookField(required=False, allow_null=True)

    class Meta:
        model = models.Documento
        fields = [
            "id", "documento_tipo", "emisor", "ambiente", "numero_resolucion",
            "referencia_externa", "parametros_webhook",
            "adquiriente", "prefijo", "consecutivo", "numero",
            "fecha_emision", "fecha_compra", "moneda", "forma_pago", "medio_pago",
            "tipo_operacion", "total_descuentos", "descuentos_motivo",
            "total_cargos", "cargos_motivo", "documento_referencia",
            "documento_referencia_externo", "concepto_correccion", "fecha_vencimiento",
            "orden_compra", "orden_compra_fecha", "orden_compra_tipo",
            "orden_compra_documento",
            "observaciones", "detalles", "pos",
        ]
        # La clave `prefijo` es obligatoria aunque admita vacío: la DIAN autoriza
        # numeraciones sin prefijo, y para ellas se manda `""`. Omitirla no
        # puede ser la forma de decirlo, igual que un importe en cero se manda.
        # Que coincida con el de la resolución lo comprueba `validate()`.
        #
        # `fecha_emision` es obligatoria aunque el modelo tenga la de hoy por
        # defecto, y además tiene que ser hoy (`validate_fecha_emision`). La
        # hora no está en la lista: la pone `generar_y_firmar` con la de la
        # firma, así que la que mandara el ERP se descartaba sin avisar.
        #
        # `forma_pago` y `medio_pago` también, y sin nulo: si faltaban, el XML
        # salía como contado en efectivo, y una venta a crédito sin forma de
        # pago se emitía como contado sin que la regla del vencimiento llegara a
        # aplicarse. `fecha_vencimiento` es obligatoria como clave pero admite
        # null: una nota tiene que mandarlo así, y en un contado la fecha que
        # venga se descarta (`_validar_vencimiento`).
        #
        # `ambiente` es obligatorio: ya no se hereda del emisor, lo dice quien
        # crea el documento (1 producción, 2 habilitación). Qué valores se
        # admiten lo comprueba `validate()`.
        extra_kwargs = {
            "ambiente": {"required": True},
            "prefijo": {"required": True, "allow_blank": True},
            # Los descuentos y cargos globales pueden ser cero, no negativos: un
            # descuento negativo es un cargo con otro nombre, y al revés.
            "total_descuentos": {"min_value": Decimal("0")},
            "total_cargos": {"min_value": Decimal("0")},
            "fecha_emision": {"required": True},
            "forma_pago": {"required": True, "allow_null": False},
            "medio_pago": {"required": True, "allow_null": False},
            "fecha_vencimiento": {"required": True, "allow_null": True},
            "fecha_compra": {"required": False, "allow_null": True},
            "tipo_operacion": {"required": False, "allow_null": True},
        }
        # Sin validador de unicidad, a propósito: el duplicado no es un error de
        # datos (400) sino un conflicto (409) con un documento que ya existe, y
        # lo resuelve `DocumentoViewSet.create`, que devuelve dónde está. La
        # lista vacía es explícita porque sin ella DRF deduciría el validador de
        # la restricción del modelo.
        validators = []

    def validate_fecha_emision(self, fecha):
        """Solo se admite la fecha de hoy (regla FAD09).

        Vale igual para una fecha pasada que para una futura: lo que la DIAN
        compara es el día del ``IssueDate`` contra el del ``SigningTime``.
        """
        hoy = timezone.localdate()
        if fecha != hoy:
            raise serializers.ValidationError(mensaje_fecha_emision_no_es_hoy(hoy))
        return fecha

    def validate_detalles(self, detalles):
        if not detalles:
            raise serializers.ValidationError("El documento debe tener al menos un detalle.")
        # La base exige el número de línea único dentro del documento, pero
        # descubrirlo al insertar era un `IntegrityError` sin capturar: un 500.
        numeros = [detalle["numero_linea"] for detalle in detalles]
        repetidos = sorted({numero for numero in numeros if numeros.count(numero) > 1})
        if repetidos:
            raise serializers.ValidationError(mensaje_lineas_repetidas(repetidos))
        return detalles

    def validate(self, attrs):
        """Resuelve la resolución y comprueba que el documento sea coherente.

        Traduce el `numero_resolucion` a la fila del emisor, exige que el
        documento referenciado sea de ese emisor —si no, una nota crédito podría
        colgar de la factura de otro—, que el número quepa en la
        resolución y que el emisor esté en condiciones de firmar.
        """
        # Una vez firmado, los datos del documento ya viajaron en el XML y en el
        # CUFE: cambiarlos aquí solo lograría que el PDF dejara de coincidir con
        # lo firmado.
        if self.instance is not None and not self.instance.es_borrador:
            raise serializers.ValidationError(MENSAJE_DOCUMENTO_NO_EDITABLE)

        emisor = attrs.get("emisor") or getattr(self.instance, "emisor", None)
        # No es un campo del modelo: sale de attrs siempre, o `create` reventaría.
        numero_resolucion = attrs.pop("numero_resolucion", None)
        if emisor is None:
            # Falta el emisor: ya lo reporta la validación de campo obligatorio.
            return attrs
        tipo = attrs.get("documento_tipo") or getattr(self.instance, "documento_tipo", None)
        validar_ambiente_de_creacion(
            self, attrs, emisor,
            models.Documento.operacion_de(tipo.codigo if tipo else ""),
        )
        # Una nota con resolución no es un dato de más que se pueda ignorar: se
        # buscaba, se le asociaba y su prefijo y rango se validaban contra ella,
        # cuando la nota tiene su propia numeración.
        if (
            numero_resolucion
            and tipo is not None
            and tipo.codigo not in TIPOS_CON_RESOLUCION
        ):
            raise serializers.ValidationError(
                {"numero_resolucion": mensaje_resolucion_no_aplica(tipo)}
            )
        if numero_resolucion:
            attrs["resolucion"] = self._resolucion_por_numero(
                emisor, numero_resolucion, attrs, tipo,
            )
        # La resolución no se comprueba aquí: se buscó ya acotada a este emisor.
        # El adquiriente tampoco: sus datos llegan en la propia petición.
        referencia = attrs.get("documento_referencia")
        if referencia is None and self.instance is not None:
            referencia = self.instance.documento_referencia
        if referencia is not None and referencia.emisor_id != emisor.pk:
            raise serializers.ValidationError(
                {"documento_referencia": "No pertenece al emisor del documento."}
            )
        externo = self._referencia_externa(attrs, tipo, referencia, emisor)
        # Una nota sin referencia es un documento que nace muerto: se crea bien,
        # consume un consecutivo y solo falla al emitirlo, cuando ya no se puede
        # editar. La misma regla la exige `generar_y_firmar`.
        if (
            referencia is None
            and externo is None
            and tipo is not None
            and tipo.codigo in TIPOS_QUE_EXIGEN_REFERENCIA
        ):
            raise serializers.ValidationError(
                {"documento_referencia": mensaje_nota_sin_referencia(tipo)}
            )
        self._validar_referencia(attrs, tipo, referencia)
        self._validar_concepto(attrs, tipo)
        self._validar_anulacion_sin_referencia(attrs, tipo, referencia or externo)
        self._validar_vencimiento(attrs, tipo)
        self._validar_fecha_compra(attrs, tipo)
        self._validar_tipo_operacion(attrs, tipo)
        self._validar_retenciones(attrs, tipo)
        self._validar_tarifas(attrs)
        self._validar_descuentos_globales(attrs)

        resolucion = attrs.get("resolucion") or getattr(self.instance, "resolucion", None)
        # Sin resolución no hay sts:InvoiceControl que emitir —ni clave técnica
        # con la que calcular el CUFE en la factura—. Lo mismo exige
        # `generar_y_firmar`.
        if resolucion is None and tipo is not None and tipo.codigo in TIPOS_CON_RESOLUCION:
            raise serializers.ValidationError(
                {"numero_resolucion": mensaje_sin_resolucion(tipo)}
            )
        if resolucion is not None:
            errores = self._errores_de_numeracion(resolucion, attrs)
            if errores:
                raise serializers.ValidationError(errores)

        self._validar_impuestos(attrs)
        self._validar_pos(attrs, tipo)

        # Lo último, para no tapar un error de datos de la propia petición con
        # uno de configuración del emisor: sin certificado cargado y vigente el
        # documento nacería muerto —se crearía bien y reventaría al firmarlo—,
        # así que se dice ya y no en `emitir/`.
        motivo = motivo_no_puede_emitir(emisor)
        if motivo:
            raise serializers.ValidationError({"emisor": motivo})
        return attrs

    def _validar_descuentos_globales(self, attrs):
        """Los descuentos del documento no superan su valor bruto.

        El ``cac:AllowanceCharge`` del documento declara el descuento sobre el
        valor bruto (``_descuentos_documento``), y ``create`` calcula el total a
        pagar como bruto − descuentos + cargos + impuestos. Unos descuentos
        mayores que el bruto dejaban un descuento más grande que su base y, sin
        cargos ni impuestos que lo compensaran, un total a pagar negativo.

        Igualarlo sí vale: un documento descontado entero es raro, pero no
        contradice nada. Cargos e impuestos no pueden ser negativos, así que
        con esto el total a pagar ya no puede quedar por debajo de cero.
        """
        descuentos = attrs.get("total_descuentos") or CERO
        if not descuentos:
            return
        bruto = sum(
            (detalle["valor_total"] for detalle in attrs.get("detalles") or []), CERO,
        )
        if descuentos > bruto:
            raise serializers.ValidationError({
                "total_descuentos": mensaje_descuentos_mayores_que_el_bruto(
                    descuentos, bruto,
                ),
            })

    def _validar_fecha_compra(self, attrs, tipo):
        """La fecha de la operación, solo en el soporte y su nota de ajuste.

        El Decreto 442 de 2023 separa la fecha de la operación de la de
        generación: la de emisión sigue siendo hoy (FAD09) y esta puede ser
        anterior, para soportar una compra de días pasados. Futura no, porque
        sería documentar una compra que no ha ocurrido.

        Es el ``StartDate`` de las líneas que no traen su ``periodo_desde``, así
        que en esas líneas tiene que quedar antes de su ``periodo_hasta``, con
        la misma regla que el periodo de la línea.
        """
        fecha = attrs.get("fecha_compra")
        if fecha is None:
            return
        if tipo is not None and tipo.codigo not in TIPOS_CON_FECHA_COMPRA:
            raise serializers.ValidationError(
                {"fecha_compra": mensaje_fecha_compra_no_aplica(tipo)}
            )
        hoy = timezone.localdate()
        if fecha > hoy:
            raise serializers.ValidationError(
                {"fecha_compra": mensaje_fecha_compra_futura(hoy)}
            )
        errores = [
            {"periodo_hasta": MENSAJE_PERIODO_AL_REVES}
            if (
                detalle.get("periodo_desde") is None
                and detalle.get("periodo_hasta") is not None
                and not fecha < detalle["periodo_hasta"]
            ) else {}
            for detalle in attrs.get("detalles") or []
        ]
        if any(errores):
            raise serializers.ValidationError({"detalles": errores})

    def _validar_tipo_operacion(self, attrs, tipo):
        """El tipo de operación y lo que cada uno exige a las líneas.

        - Solo lo elige la factura de venta. En las notas y el documento soporte
          el ``CustomizationID`` sale del propio documento —con o sin factura
          referenciada, país del vendedor—, y sus listas no son esta: un 11 en
          un documento soporte es «no residente», no «mandatos».
        - De la lista, solo los que nobelio sabe construir
          (``TipoOperacion.ADMITIDOS``): estándar, AIU y transporte.
        - **AIU (09)**: nada más. El texto con que el anexo pide empezar la nota
          de la línea de Administración (regla FAV03) es notificación, no
          rechazo, y por decisión de negocio no se exige: la nota es opcional.
        - **Transporte (12)**: al menos una línea factura una remesa del RNDC;
          es lo que hace de la factura una de transporte de carga (numeral
          19.2). Las líneas sin remesa son servicios adicionales.
        - La remesa solo va en una factura de transporte: en cualquier otra se
          perdería sin llegar al XML.

        Hoy la API no expone edición, pero como las demás validaciones de aquí
        contempla ``self.instance``: si llegara a cambiarse el tipo de operación
        de un borrador, se comprueba contra las líneas que ya tiene (que no se
        editan, ver ``update``).
        """
        if self.instance is not None and "tipo_operacion" not in attrs:
            return
        tipo_operacion = attrs.get("tipo_operacion")
        if "detalles" in attrs:
            remesas = [detalle.get("remesa") for detalle in attrs["detalles"]]
        elif self.instance is not None:
            remesas = [detalle.remesa for detalle in self.instance.detalles.all()]
        else:
            remesas = []

        if tipo_operacion is not None:
            if tipo is not None and tipo.codigo != models.DocumentoTipo.Codigo.FACTURA_VENTA:
                raise serializers.ValidationError(
                    {"tipo_operacion": mensaje_tipo_operacion_no_aplica(tipo)}
                )
            if tipo_operacion.codigo not in TipoOperacion.ADMITIDOS:
                raise serializers.ValidationError(
                    {"tipo_operacion": mensaje_tipo_operacion_no_admitido(tipo_operacion)}
                )
        codigo = tipo_operacion.codigo if tipo_operacion is not None else None

        if codigo != TipoOperacion.TRANSPORTE:
            errores = [
                {"remesa": MENSAJE_REMESA_SOLO_EN_TRANSPORTE} if remesa else {}
                for remesa in remesas
            ]
            if any(errores):
                raise serializers.ValidationError({"detalles": errores})
        elif not any(remesas):
            raise serializers.ValidationError(
                {"detalles": MENSAJE_TRANSPORTE_SIN_REMESA}
            )

    def _validar_retenciones(self, attrs, tipo):
        """Las retenciones solo van en los tipos que las separan del total.

        Hoy son el documento soporte y su nota de ajuste
        (``CODIGOS_CON_RETENCIONES``): allí salen en ``WithholdingTaxTotal`` y
        no suman al total a pagar. En los demás no había nada que las separara:
        una ReteFuente en una factura salía como un ``TaxTotal`` más y
        **aumentaba** el total a pagar, cuando lo retenido se descuenta. Se
        rechazan por decisión de MarioA, en vez de emitirlas aparte, mientras
        ningún tipo más las necesite.

        El error se cuelga del tributo exacto (``detalles[0].impuestos[1].tributo``)
        con la misma forma anidada que DRF da a los errores de campo.
        """
        if tipo is None or tipo.codigo in models.DocumentoTipo.CODIGOS_CON_RETENCIONES:
            return
        detalles = attrs.get("detalles") or []
        errores = []
        for detalle in detalles:
            impuestos = [
                {"tributo": mensaje_retencion_no_admitida(tipo, imp["tributo"])}
                if imp["tributo"].es_retencion else {}
                for imp in detalle.get("impuestos") or []
            ]
            errores.append({"impuestos": impuestos} if any(impuestos) else {})
        if any(errores):
            raise serializers.ValidationError({"detalles": errores})

    def _validar_tarifas(self, attrs):
        """La tarifa del IVA y del INC tiene que ser una de las de la DIAN.

        Las listas son ``Tributo.TARIFAS``. En factura la DIAN rechaza una
        tarifa fuera de lista; en el documento soporte solo la notifica (NSAX14,
        NSAS14), pero se rechaza igual en todos los tipos: un IVA al 8 % no es
        una tarifa rara sino un dato equivocado. El 2026-12-18 dos notas de
        ajuste salieron con IVA al 8 % —la tarifa general del INC— en un
        arrendamiento, y ese IVA de más las dejó por encima del documento
        soporte que corregían (VLR02).

        El error se cuelga de la tarifa exacta (``detalles[0].impuestos[1].tarifa``),
        como en ``_validar_retenciones``.
        """
        errores = []
        for detalle in attrs.get("detalles") or []:
            impuestos = []
            for imp in detalle.get("impuestos") or []:
                tributo, tarifa = imp.get("tributo"), imp.get("tarifa")
                if tributo is None or tarifa is None or tributo.admite_tarifa(tarifa):
                    impuestos.append({})
                else:
                    impuestos.append({"tarifa": mensaje_tarifa_no_admitida(tributo, tarifa)})
            errores.append({"impuestos": impuestos} if any(impuestos) else {})
        if any(errores):
            raise serializers.ValidationError({"detalles": errores})

    def _validar_impuestos(self, attrs):
        """El impuesto informado tiene que ser el de su base por su tarifa.

        Se comprueba en vez de recalcularse, por lo mismo que los totales de la
        nómina: quien liquida es el ERP, y un descuadre es un error suyo que hay
        que sacar a la luz y no tapar. Aquí además el que lo tapa es el que
        paga: la DIAN lo rechaza con DEAS07 y DEAX07 —y sus equivalentes en
        factura y documento soporte—, así que dejarlo pasar solo aplaza el
        fallo hasta el envío y de paso gasta el consecutivo y, en habilitación,
        un cupo del Set de Pruebas.

        No es una comprobación teórica: el 2026-09-01 un P.O.S. salió con base
        y tarifa en cero y el impuesto informado, porque la petición traía los
        campos con otro nombre y DRF ignora lo que no conoce. Todo cuadraba
        salvo la aritmética, y eso solo lo dijo la DIAN.

        Se admite un céntimo de diferencia: dos redondeos legítimos a dos
        decimales pueden separarse eso y no más.

        ⚠️ Vale mientras todos los tributos sean porcentuales, que es lo único
        que el constructor sabe emitir hoy (``_bloque_impuesto`` siempre pone
        ``cbc:Percent``). Los impuestos por unidad del documento equivalente
        —IBUA, ICUI— se calculan por cantidad y no por porcentaje: el día que se
        implementen hay que dejarlos fuera de esta regla.
        """
        detalles = attrs.get("detalles")
        if not detalles:
            return

        errores = []
        for detalle in detalles:
            linea = detalle.get("numero_linea", "?")
            for impuesto in detalle.get("impuestos") or []:
                base = impuesto.get("base_gravable") or CERO
                tarifa = impuesto.get("tarifa") or CERO
                valor = impuesto.get("valor") or CERO
                esperado = (base * tarifa / CIEN).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                if abs(esperado - valor) > TOLERANCIA_IMPUESTO:
                    tributo = impuesto.get("tributo")
                    errores.append(mensaje_impuesto_descuadrado(
                        linea, getattr(tributo, "codigo", tributo), esperado, valor,
                    ))
        if errores:
            raise serializers.ValidationError({"detalles": errores})

    def _validar_pos(self, attrs, tipo):
        """El bloque ``pos`` es del P.O.S., y en el P.O.S. es obligatorio.

        Se corta al crear y no al firmar porque el documento ya tiene su
        consecutivo reservado: descubrirlo al emitir lo gastaría.

        Ausente en una edición significa "no lo toques"; en una creación, que
        falta.
        """
        codigo = tipo.codigo if tipo is not None else None
        datos = attrs.get("pos")
        if codigo != models.DocumentoTipo.Codigo.DOCUMENTO_EQUIVALENTE_POS:
            if datos:
                raise serializers.ValidationError({"pos": MENSAJE_POS_SOLO_EN_POS})
            return
        if datos is None and self.instance is not None:
            return
        if not datos:
            raise serializers.ValidationError({"pos": MENSAJE_POS_SIN_DATOS})

    def _validar_referencia(self, attrs, tipo, referencia):
        """El documento que corrige una nota tiene que poder corregirse.

        Tres condiciones, en este orden, y la primera que falle es la que se
        informa:

        - **Su tipo**: el que corrige la nota (``TIPO_QUE_CORRIGE_CADA_NOTA``).
          Una nota crédito sobre otra nota o sobre un documento soporte salía
          con un CUFE que no es de una factura.
        - **Aceptado por la DIAN**: la nota lleva su número, su CUFE y su fecha,
          y la DIAN comprueba que exista. Sobre un borrador salía sin CUFE; sobre
          uno rechazado, con uno que la DIAN no conoce.
        - **Del mismo ambiente**: una nota de producción sobre una factura de
          habilitación referencia un documento que en producción no existe.

        Como la regla de la referencia obligatoria, evita una nota que se crea
        bien, consume su consecutivo y solo falla al emitirla.
        """
        if referencia is None or tipo is None:
            return
        esperado = TIPO_QUE_CORRIGE_CADA_NOTA.get(tipo.codigo)
        if esperado is None:
            return
        if referencia.documento_tipo.codigo != esperado:
            raise serializers.ValidationError({
                "documento_referencia":
                    mensaje_referencia_de_otro_tipo(tipo, esperado, referencia),
            })
        if referencia.estado.nombre != models.DocumentoEstado.Nombre.ACEPTADO:
            raise serializers.ValidationError({
                "documento_referencia": mensaje_referencia_no_aceptada(referencia),
            })
        ambiente = attrs.get("ambiente", getattr(self.instance, "ambiente", None))
        if ambiente is not None and int(ambiente) != referencia.ambiente:
            raise serializers.ValidationError({
                "documento_referencia": mensaje_referencia_de_otro_ambiente(referencia),
            })

    def _referencia_externa(self, attrs, tipo, referencia, emisor):
        """El documento corregido emitido en otro sistema, ya validado.

        Solo lo admiten las notas de ``TIPOS_CON_REFERENCIA_EXTERNA`` y nunca
        junto con `documento_referencia`: la nota corrige un documento, y dos
        referencias dejarían al XML eligiendo cuál. La fecha no puede ser
        posterior a la de la nota: no se corrige lo que todavía no existía.
        Y si el documento sí está en nobelio se pide su id: como externo se
        saltaría lo que `_validar_referencia` comprueba y quedaría sin enlazar.

        Lo demás que `_validar_referencia` mira en un documento de nobelio
        —tipo, estado, ambiente— aquí no se puede: no está en la base. Lo
        comprueba la DIAN al recibir la nota.
        """
        if "documento_referencia_externo" in attrs:
            externo = attrs["documento_referencia_externo"]
        else:
            externo = getattr(self.instance, "documento_referencia_externo", None)
        if externo is None:
            return None
        if tipo is not None and tipo.codigo not in TIPOS_CON_REFERENCIA_EXTERNA:
            raise serializers.ValidationError(
                {"documento_referencia_externo": mensaje_referencia_externa_no_aplica(tipo)}
            )
        if referencia is not None:
            raise serializers.ValidationError(
                {"documento_referencia_externo": MENSAJE_DOS_REFERENCIAS}
            )
        fecha_nota = attrs.get(
            "fecha_emision", getattr(self.instance, "fecha_emision", None),
        )
        if fecha_nota is not None and externo["fecha"] > fecha_nota.isoformat():
            raise serializers.ValidationError(
                {"documento_referencia_externo": {
                    "fecha": [MENSAJE_REFERENCIA_EXTERNA_POSTERIOR],
                }}
            )
        # En minúsculas, que es como nobelio guarda los que calcula.
        propio = models.Documento.objects.filter(
            emisor=emisor, cufe_cude=externo["cufe_cude"].lower(),
        ).only("numero").first()
        if propio is not None:
            raise serializers.ValidationError({
                "documento_referencia_externo":
                    mensaje_referencia_externa_en_nobelio(propio),
            })
        return externo

    def _validar_anulacion_sin_referencia(self, attrs, tipo, referencia):
        """Una anulación (concepto 2) tiene que decir qué factura anula.

        La nota crédito puede ir sin referencia («sin referencia a facturas»,
        CustomizationID 22), pero anular ninguna factura no tiene sentido. La
        misma regla la exige `generar_y_firmar`.
        """
        if referencia is not None or tipo is None:
            return
        if tipo.codigo != models.DocumentoTipo.Codigo.NOTA_CREDITO:
            return
        concepto = attrs.get("concepto_correccion")
        if concepto is None and self.instance is not None:
            concepto = self.instance.concepto_correccion
        if concepto == models.Documento.ConceptoNotaCredito.ANULACION:
            raise serializers.ValidationError(
                {"documento_referencia": MENSAJE_ANULACION_SIN_REFERENCIA}
            )

    def _validar_concepto(self, attrs, tipo):
        """El concepto de corrección va en las notas, y con su propia lista.

        Se exige en vez de asumir uno: el ``ResponseCode`` es lo que le dice a
        la DIAN si la nota anula la factura o solo devuelve parte, y ninguna
        suposición nuestra puede acertar eso por el emisor.
        """
        if tipo is None:
            return
        concepto = attrs.get("concepto_correccion")
        if concepto is None and self.instance is not None:
            concepto = self.instance.concepto_correccion
        conceptos = CONCEPTOS_POR_TIPO.get(tipo.codigo)
        if conceptos is None:
            if concepto:
                raise serializers.ValidationError(
                    {"concepto_correccion": MENSAJE_CONCEPTO_SOLO_EN_NOTAS}
                )
            return
        if concepto not in conceptos.values:
            raise serializers.ValidationError(
                {"concepto_correccion": mensaje_concepto_invalido(tipo, conceptos)}
            )

    def _validar_vencimiento(self, attrs, tipo):
        """El plazo de pago: solo a crédito, obligatorio ahí, coherente siempre.

        La DIAN exige el ``DueDate`` cuando la venta es a crédito, y sin campo
        que lo lleve el documento saldría sin él y lo rechazarían al enviarlo.

        En contado se descarta, por decisión de MarioA: antes llegaba al XML con
        ``DueDate`` y ``PaymentDueDate``, contradiciendo su propia forma de pago,
        y ahora se guarda en nulo —la respuesta lo muestra así—. En las notas sí
        se rechaza: su UBL no tiene ``DueDate``, pero ``PaymentMeans`` es común a
        todos los tipos, así que la fecha salía a medias en ``PaymentDueDate``.
        """
        def dato(campo):
            if campo in attrs:
                return attrs[campo]
            return getattr(self.instance, campo, None)

        vencimiento = dato("fecha_vencimiento")
        # Todas las notas, con o sin referencia: ninguna lleva DueDate.
        if tipo is not None and tipo.codigo in TIPOS_NOTA:
            if vencimiento is not None:
                raise serializers.ValidationError(
                    {"fecha_vencimiento": mensaje_vencimiento_en_nota(tipo)}
                )
            return

        forma_pago = dato("forma_pago")
        es_credito = forma_pago is not None and forma_pago.codigo == CODIGO_FORMA_PAGO_CREDITO
        if not es_credito and vencimiento is not None:
            attrs["fecha_vencimiento"] = None
            return
        if es_credito and vencimiento is None:
            raise serializers.ValidationError(
                {"fecha_vencimiento": MENSAJE_CREDITO_SIN_VENCIMIENTO}
            )
        emision = dato("fecha_emision")
        if vencimiento is not None and emision is not None and vencimiento < emision:
            raise serializers.ValidationError(
                {"fecha_vencimiento": MENSAJE_VENCIMIENTO_ANTERIOR_A_EMISION}
            )

    def _errores_de_numeracion(self, resolucion, attrs):
        """Comprueba que el número del documento quepa en lo que autorizó la DIAN.

        El prefijo y el rango son parte de la resolución: numerar fuera de ellos
        produce un documento que la DIAN rechaza al enviarlo, así que se corta
        aquí y no cuando ya está firmado y consumió un consecutivo.
        """
        def dato(campo):
            if campo in attrs:
                return attrs[campo]
            return getattr(self.instance, campo, None)

        errores = {}
        if (dato("prefijo") or "") != resolucion.prefijo:
            errores["prefijo"] = mensaje_prefijo_ajeno(resolucion)

        consecutivo = dato("consecutivo")
        if consecutivo is not None and not (
            resolucion.rango_desde <= consecutivo <= resolucion.rango_hasta
        ):
            errores["consecutivo"] = mensaje_consecutivo_fuera_de_rango(resolucion)
        return errores

    def _resolucion_por_numero(self, emisor, numero, attrs, tipo):
        """Busca la resolución del emisor por su número DIAN.

        Se acota al emisor —que el campo `emisor` ya restringió al alcance del
        solicitante—, así que un número ajeno responde igual que uno
        inexistente. Solo se consideran las activas: numerar con una dada de
        baja es justo lo que la bandera impide.
        """
        candidatas = list(
            Resolucion.objects
            .filter(emisor=emisor, numero_resolucion=numero, activa=True)
            .select_related("tipo_factura")
        )
        if not candidatas:
            raise serializers.ValidationError(
                {"numero_resolucion": MENSAJE_RESOLUCION_NO_ENCONTRADA}
            )
        # El número se repite si se importó para varios tipos de documento o
        # prefijos. Desempata primero el tipo del documento —el `codigo_dian`
        # del tipo es el código del catálogo con el que se guardó la
        # resolución—, y si eso no basta, el prefijo.
        if len(candidatas) > 1 and tipo is not None and tipo.codigo_dian:
            del_tipo = [r for r in candidatas if r.tipo_factura.codigo == tipo.codigo_dian]
            # Si ninguna es de ese tipo no se descarta nada: el emisor puede
            # haber registrado su numeración bajo un solo tipo.
            if del_tipo:
                candidatas = del_tipo
        if len(candidatas) > 1:
            candidatas = [r for r in candidatas if r.prefijo == (attrs.get("prefijo") or "")]
            if len(candidatas) != 1:
                raise serializers.ValidationError(
                    {"numero_resolucion": MENSAJE_RESOLUCION_AMBIGUA}
                )
        return candidatas[0]

    # Sin punto de guardado propio: la vista ya abre la transacción, y un
    # savepoint anidado eran dos viajes más a la base para nada. Fuera de una
    # transacción —el serializer usado suelto— sigue abriendo la suya.
    @transaction.atomic(savepoint=False)
    def create(self, validated_data):
        detalles_data = validated_data.pop("detalles")
        adquiriente_data = validated_data.pop("adquiriente")
        pos_data = validated_data.pop("pos", None)
        descuentos = validated_data.get("total_descuentos", Decimal("0")) or Decimal("0")
        cargos = validated_data.get("total_cargos", Decimal("0")) or Decimal("0")

        # En el documento soporte las retenciones no suman al total a pagar: el
        # adquiriente las practica sobre el pago, no se las cobra el vendedor, y
        # en el XML van fuera del TaxInclusiveAmount.
        retenciones_aparte = (
            validated_data["documento_tipo"].codigo
            in models.DocumentoTipo.CODIGOS_CON_RETENCIONES
        )
        # Los totales salen de los datos ya validados y entran en el propio
        # INSERT: calcularlos después obligaba a un UPDATE del documento.
        valor_bruto = sum((d["valor_total"] for d in detalles_data), Decimal("0"))
        total_impuestos = sum(
            (
                impuesto["valor"]
                for detalle in detalles_data
                for impuesto in detalle.get("impuestos", [])
                if not (retenciones_aparte and impuesto["tributo"].es_retencion)
            ),
            Decimal("0"),
        )

        documento = models.Documento.objects.create(
            valor_bruto=valor_bruto,
            total_impuestos=total_impuestos,
            total_a_pagar=valor_bruto - descuentos + cargos + total_impuestos,
            **validated_data,
        )

        responsabilidades = sorted(
            set(adquiriente_data.pop("responsabilidades", [])), key=lambda r: r.codigo,
        )
        adquiriente = models.Adquiriente.objects.create(
            documento=documento, **adquiriente_data
        )
        # `add` y no `set`: el adquiriente es nuevo, así que no hay nada que
        # quitar, y `set` consultaba las que ya tenía —incluso con la lista
        # vacía—. En PostgreSQL `add` es un solo INSERT, y sin nada que añadir
        # no va a la base.
        adquiriente.responsabilidades.add(*responsabilidades)

        if pos_data is not None:
            models.DocumentoPOS.objects.create(documento=documento, **pos_data)
        else:
            # Sin esto, la respuesta consulta la tabla para descubrir que no hay.
            models.Documento.pos.related.set_cached_value(documento, None)

        # Las líneas y sus impuestos se insertan en bloque: con un INSERT por
        # fila, cada línea costaba dos viajes a la base, y un tiquete P.O.S. de
        # veinte líneas pasaba de cuarenta. Ninguno de los dos modelos tiene
        # `save()` propio ni señales, que `bulk_create` se saltaría.
        detalles = []
        impuestos_por_detalle = []
        for detalle_data in detalles_data:
            impuestos_data = detalle_data.pop("impuestos", [])
            detalle = models.DocumentoDetalle(documento=documento, **detalle_data)
            detalles.append(detalle)
            impuestos_por_detalle.append(impuestos_data)
        # PostgreSQL devuelve los ids del INSERT, así que los impuestos ya
        # pueden apuntar a su línea.
        models.DocumentoDetalle.objects.bulk_create(detalles)

        impuestos = []
        for detalle, impuestos_data in zip(detalles, impuestos_por_detalle):
            del_detalle = [
                models.DocumentoDetalleImpuesto(detalle=detalle, **imp)
                for imp in impuestos_data
            ]
            impuestos.extend(del_detalle)
            _precargar(detalle, "impuestos", del_detalle)
        models.DocumentoDetalleImpuesto.objects.bulk_create(impuestos)

        # La respuesta del 201 se arma con lo que se acaba de guardar, en vez
        # de releerlo: eran seis consultas más dos por línea para devolver lo
        # mismo que ya está en memoria. El orden es el que daría la base
        # —`ordering` de cada modelo—, y la prueba
        # `test_la_respuesta_de_crear_es_la_misma_que_la_lectura` vigila que
        # el cuerpo no se aparte del de `GET`.
        _precargar(documento, "detalles", sorted(detalles, key=lambda d: d.numero_linea))
        _precargar(documento, "errores", [])
        _precargar(adquiriente, "responsabilidades", responsabilidades)
        return documento

    @transaction.atomic
    def update(self, instance, validated_data):
        """Permite corregir al receptor mientras el documento sea un borrador.

        El adquiriente no tiene endpoint propio, así que este es el único sitio
        donde se puede arreglar un dato suyo antes de emitir.

        Las **líneas no se editan**. Antes ni siquiera se decía: `detalles` es un
        campo anidado y escribible, así que un `PUT` que las trajera llegaba a
        `ModelSerializer.update` con una relación inversa y reventaba con un 500.
        Ahora se rechaza con un 400 que explica qué hacer. Editarlas de verdad
        obligaría a reemplazarlas y recalcular los tres totales, y quien corrige
        una línea de un borrador está a tiempo de borrarlo y rehacerlo: es una
        operación menos y ningún riesgo de que los totales queden a medias.
        """
        if "detalles" in validated_data:
            raise serializers.ValidationError({
                "detalles": (
                    "Las líneas de un documento no se editan. Borre el "
                    "borrador y vuelva a crearlo con las líneas correctas."
                )
            })
        adquiriente_data = validated_data.pop("adquiriente", None)
        pos_data = validated_data.pop("pos", None)
        documento = super().update(instance, validated_data)
        if pos_data is not None:
            models.DocumentoPOS.objects.update_or_create(
                documento=documento, defaults=pos_data,
            )
        if adquiriente_data is not None:
            responsabilidades = adquiriente_data.pop("responsabilidades", None)
            adquiriente = documento.adquiriente
            for campo, valor in adquiriente_data.items():
                setattr(adquiriente, campo, valor)
            adquiriente.save()
            if responsabilidades is not None:
                adquiriente.responsabilidades.set(responsabilidades)
        return documento

    def to_representation(self, instance):
        return DocumentoSerializer(instance, context=self.context).data
