"""Formas del esquema OpenAPI que comparten documentos y nómina.

Las acciones que hablan con la DIAN —emitir y las consultas— devuelven lo mismo
en las dos apps, salvo el identificador (CUFE/CUDE o CUNE). Viven aquí para que
el componente sea uno solo: dos `inline_serializer` con el mismo nombre y
distinta definición chocarían en el esquema, y con nombres distintos el
integrador tendría dos tipos para la misma respuesta.
"""
from drf_spectacular.utils import inline_serializer
from rest_framework import serializers


def campos_respuesta_dian():
    """Lo que devuelve la DIAN, común a emitir y a las consultas."""
    return {
        "estado": serializers.CharField(
            help_text="Estado en el sistema tras la operación.",
        ),
        "es_valido": serializers.BooleanField(
            help_text="`true` si la DIAN lo dio por válido.",
        ),
        "codigo_estado": serializers.CharField(
            help_text="Código de estado de la DIAN (`00` aceptado, `99` con errores…).",
        ),
        "descripcion": serializers.CharField(
            help_text="Descripción del estado según la DIAN.",
        ),
        "errores": serializers.ListField(
            child=serializers.CharField(),
            help_text="Reglas de rechazo y notificaciones, tal como las devuelve la DIAN.",
        ),
    }


def campo_track_id():
    return serializers.CharField(
        help_text=(
            "ZipKey si salió al Set de Pruebas; identificador del envío si salió "
            "síncrono."
        ),
    )


def campos_emision():
    """Lo que añade `emitir/` a la respuesta de la DIAN, en las dos apps."""
    return {
        "accion": serializers.CharField(
            help_text=(
                "Qué hizo esta llamada: `enviado` (firmó si hacía falta y envió; "
                "también cuando estaba enviado y la DIAN dijo no tenerlo: reenvió "
                "el mismo XML firmado) o `consultado` (estaba enviado sin "
                "veredicto: consultó y aplicó el resultado, sin reenviar)."
            ),
        ),
        "track_id": campo_track_id(),
        "fecha_validacion": serializers.DateTimeField(
            allow_null=True, help_text="Cuándo lo validó la DIAN; nula mientras no.",
        ),
    }


RESPUESTA_CONSULTA_DIAN = inline_serializer(
    name="ConsultaDianRespuesta", fields=campos_respuesta_dian(),
)


def _campos_eventos_radian():
    """La respuesta de GetStatusEvent: la de la DIAN, sin estado local, y los eventos."""
    campos = campos_respuesta_dian()
    del campos["estado"]  # la consulta no toca el documento
    campos["eventos"] = inline_serializer(
        name="EventoRadianDian",
        many=True,
        fields={
            "codigo": serializers.CharField(
                help_text="Código del evento (`030` acuse, `031` reclamo, `032` "
                          "recibo, `033` aceptación expresa, `034` tácita…).",
            ),
            "descripcion": serializers.CharField(
                help_text="Descripción del evento según la DIAN.",
            ),
        },
        help_text=(
            "Los eventos registrados en la DIAN, en el orden en que los devuelve. "
            "⚠ Se leen solo código y descripción: la forma completa de la "
            "respuesta está por confirmar contra la DIAN."
        ),
    )
    return campos


RESPUESTA_EVENTOS_RADIAN = inline_serializer(
    name="EventosRadianRespuesta", fields=_campos_eventos_radian(),
)


def datos_eventos_radian(resultado):
    """El cuerpo de la respuesta a partir de un ``soap.RespuestaEventos``."""
    respuesta = resultado.respuesta
    return {
        "es_valido": respuesta.es_valido,
        "codigo_estado": respuesta.codigo_estado,
        "descripcion": respuesta.descripcion_estado,
        "errores": respuesta.errores,
        "eventos": [
            {"codigo": e.codigo, "descripcion": e.descripcion} for e in resultado.eventos
        ],
    }
