"""Registrar un documento recibido como compra en el software del integrador.

El integrador (el ERP que consume nobelio) trae los documentos recibidos, los
contabiliza como compra en su sistema y avisa aquí con el código que les dio:
``registro_compra`` queda en ``True`` y ``referencia_externa`` con ese código.
Así puede pedir solo los que le faltan (``?registro_compra=false``).

No toca la DIAN ni los eventos RADIAN: es una marca del integrador.
"""
import logging

from django.db import transaction

from apps.nucleo.registro import campos
from apps.recepcion.models import Documento

logger = logging.getLogger(__name__)


class CompraNoRegistrable(Exception):
    """El documento no se puede registrar como compra. El mensaje dice por qué."""


def registrar_compra(documento, referencia_externa, *, usuario=None):
    """Marca ``documento`` como registrado en compras con ``referencia_externa``.

    Repetirlo con la misma referencia no cambia nada (el integrador puede
    reintentar sin miedo). Lanza ``CompraNoRegistrable`` si la referencia está
    vacía, si el documento está descartado o si ya se registró con otra
    referencia.
    """
    referencia_externa = (referencia_externa or "").strip()
    if not referencia_externa:
        raise CompraNoRegistrable("La referencia externa es obligatoria.")
    with transaction.atomic():
        documento = Documento.objects.select_for_update().get(pk=documento.pk)
        if documento.registro_compra:
            if documento.referencia_externa == referencia_externa:
                return documento
            raise CompraNoRegistrable(
                "El documento ya está registrado como compra con la referencia "
                f"{documento.referencia_externa!r}."
            )
        if documento.estado_descartado:
            raise CompraNoRegistrable("El documento está descartado.")
        documento.registro_compra = True
        documento.referencia_externa = referencia_externa
        documento.save(update_fields=["registro_compra", "referencia_externa", "actualizado_en"])
    logger.info("recepcion.compra_registrada %s", campos(
        documento=documento.pk, referencia_externa=referencia_externa,
        usuario=getattr(usuario, "pk", None),
    ))
    return documento


def desvincular_compra(documento, *, usuario=None):
    """Quita la marca de compra: ``registro_compra`` en ``False`` y sin referencia.

    Para cuando el integrador anuló o borró la compra en su sistema y el
    documento debe volver a la lista de pendientes. Si no estaba registrado no
    cambia nada (el integrador puede reintentar sin miedo).
    """
    with transaction.atomic():
        documento = Documento.objects.select_for_update().get(pk=documento.pk)
        if not documento.registro_compra and not documento.referencia_externa:
            return documento
        referencia_anterior = documento.referencia_externa
        documento.registro_compra = False
        documento.referencia_externa = ""
        documento.save(update_fields=["registro_compra", "referencia_externa", "actualizado_en"])
    logger.info("recepcion.compra_desvinculada %s", campos(
        documento=documento.pk, referencia_externa=referencia_anterior,
        usuario=getattr(usuario, "pk", None),
    ))
    return documento
