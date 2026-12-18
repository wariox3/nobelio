"""Conteos del monitor de documentos.

Los comparten `GET /api/documentos/documento/resumen-monitor/` y
`GET /api/monitor/`. Están aquí y no en la vista para que los dos cuenten lo
mismo: si un estado se añade o cambia de nombre, cambia en un solo sitio.
"""
from django.db.models import Count, Q

from apps.documentos.models import DocumentoEstado

Nombre = DocumentoEstado.Nombre

ESTADOS_MONITOR = (Nombre.BORRADOR, Nombre.FIRMADO, Nombre.ENVIADO, Nombre.RECHAZADO)


def conteos_monitor(qs):
    """Un solo ``aggregate`` sobre ``qs``: cuántos hay en cada estado pendiente.

    Cuenta `borrador`, `firmado`, `enviado` y `rechazado`, y los `aceptado` que
    siguen sin `respuesta_validado`. ``qs`` llega ya acotado (alcance, filtros);
    se le quitan el orden y las precargas, que en un agregado sobran.
    """
    conteos = {
        nombre: Count("id", filter=Q(estado__nombre=nombre))
        for nombre in ESTADOS_MONITOR
    }
    conteos["aceptado_sin_respuesta_validado"] = Count(
        "id", filter=Q(estado__nombre=Nombre.ACEPTADO, respuesta_validado=False),
    )
    return qs.prefetch_related(None).order_by().aggregate(**conteos)
