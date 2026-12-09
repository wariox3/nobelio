"""Serializers de la API de recepción."""
from .adjunto import AdjuntoSerializer
from .carga import CargaDocumentoSerializer, ResultadoCargaSerializer
from .correo import CorreoSerializer
from .documento import (
    DocumentoRecibidoDetalleSerializer,
    DocumentoRecibidoResumenSerializer,
    DocumentoRecibidoSerializer,
    RegistroCompraSerializer,
)
from .evento import (
    AceptacionSerializer,
    EventoSerializer,
    ResultadoAceptacionSerializer,
    SolicitudEventoSerializer,
)

__all__ = [
    "AceptacionSerializer",
    "AdjuntoSerializer",
    "CargaDocumentoSerializer",
    "CorreoSerializer",
    "DocumentoRecibidoDetalleSerializer",
    "DocumentoRecibidoResumenSerializer",
    "DocumentoRecibidoSerializer",
    "EventoSerializer",
    "RegistroCompraSerializer",
    "ResultadoAceptacionSerializer",
    "ResultadoCargaSerializer",
    "SolicitudEventoSerializer",
]
