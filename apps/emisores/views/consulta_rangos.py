"""Consulta a la DIAN de los rangos de numeración de un emisor.

La comparten ``resolucion/importar-dian`` y ``resolucion/validar``, que los
guardan, y ``software/resolucion-consulta``, que solo los muestra.
"""
from datetime import date

import requests
from rest_framework.exceptions import NotFound, ValidationError

from apps.dian import servicios as dian
from apps.dian import soap
from apps.emisores import models
from apps.emisores.servicios.resolucion_pruebas import (
    RESOLUCION_POR_TIPO_DE_SOFTWARE,
)
from apps.nucleo.api import ErrorPasarela, ErrorSolicitud
from apps.nucleo.entorno import ambiente_segun_habilitacion
from apps.seguridad.alcance import exigir_alcance


def a_fecha(valor: str):
    """Convierte una fecha de la DIAN (ISO, con o sin hora) a ``date``."""
    if not valor:
        return None
    try:
        return date.fromisoformat(valor[:10])
    except ValueError:
        return None


class ConsultaRangosMixin:
    """Los pasos comunes de una consulta a ``GetNumberingRange``."""

    def _emisor_indicado(self, valor):
        """El emisor con ese id, si existe y está al alcance del solicitante."""
        if valor in (None, ""):
            raise ValidationError(
                {"emisor": "El parámetro 'emisor' es obligatorio."}
            )
        try:
            pk = int(valor)
        except (TypeError, ValueError):
            raise ValidationError({"emisor": "Debe ser un número entero."})
        emisor = models.Emisor.objects.filter(pk=pk).first()
        if emisor is None:
            raise NotFound(f"No existe un emisor con id {pk}.")
        exigir_alcance(self.request, emisor)
        return emisor

    def _softwares_con_resolucion(self, emisor):
        """Los softwares del emisor que se numeran con resolución (aceptados o
        no), cada uno con su código de tipo de factura."""
        softwares = list(
            models.SoftwareDian.objects
            .filter(emisor=emisor, tipo__in=RESOLUCION_POR_TIPO_DE_SOFTWARE)
            .select_related("emisor")
            .order_by("tipo")
        )
        if not softwares:
            raise ErrorSolicitud(
                "El emisor no tiene ningún software que se numere con "
                "resolución (facturación o documento equivalente).",
                code="sin_software",
            )
        return [(s, self._codigo_tipo_factura(s)) for s in softwares]

    def _codigo_tipo_factura(self, software):
        """El código de tipo de factura con el que entran los rangos del software."""
        receta = RESOLUCION_POR_TIPO_DE_SOFTWARE.get(software.tipo)
        if receta is None:
            raise ErrorSolicitud(
                f"El software de {software.get_tipo_display().lower()} no se "
                f"numera con resolución: no tiene rangos que consultar."
            )
        return receta["codigo_tipo_factura"]

    def _ambiente_de(self, software):
        """El ambiente DIAN en el que están los rangos de ese software.

        Habilitado para esa operación, sus prefijos están en producción;
        mientras no, en habilitación. En dev y test se consulta siempre ahí.
        """
        return ambiente_segun_habilitacion(
            software.emisor.habilitado_para(software.tipo)
        )

    def _consultar(self, software):
        """Llama a la DIAN; devuelve un ``RespuestaRangos`` o lanza la excepción."""
        try:
            return dian.consultar_rangos_numeracion(
                software.emisor, software=software,
                ambiente=self._ambiente_de(software),
            )
        except dian.ErrorEmision as exc:
            raise ErrorSolicitud(str(exc))
        except requests.HTTPError as exc:
            # La DIAN suele responder 500 con un soap:Fault que explica la causa.
            fault = ""
            if exc.response is not None:
                fault = soap.extraer_fault(exc.response.content)
            raise ErrorPasarela(f"La DIAN rechazó la consulta: {fault or exc}")
        except requests.RequestException as exc:
            raise ErrorPasarela(f"Error al comunicarse con la DIAN: {exc}")
