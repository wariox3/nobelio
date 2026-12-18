"""Servicios de dominio de la nómina electrónica."""
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.documentos.models import DocumentoEstado
from apps.nomina.models import Nomina, NominaConcepto

CERO = Decimal("0")

# Lo que cuentan `resumen-monitor/` y `GET /api/monitor/`.
ESTADOS_MONITOR = (
    DocumentoEstado.Nombre.BORRADOR, DocumentoEstado.Nombre.FIRMADO,
    DocumentoEstado.Nombre.ENVIADO, DocumentoEstado.Nombre.RECHAZADO,
)


def conteos_monitor(qs):
    """Un solo ``aggregate`` sobre ``qs``: cuántas nóminas hay en cada estado
    de ``ESTADOS_MONITOR``.

    Lo comparten `resumen-monitor/` y `GET /api/monitor/`, para que los dos
    cuenten lo mismo. ``qs`` llega ya acotado; se le quitan el orden y las
    precargas, que en un agregado sobran.
    """
    return qs.prefetch_related(None).order_by().aggregate(**{
        nombre: Count("id", filter=Q(estado__nombre=nombre))
        for nombre in ESTADOS_MONITOR
    })

# Lo que la nota hereda del documento que ajusta. Son las condiciones del
# periodo y las partes: la nota de reemplazo repite **entero** el documento
# anterior (numeral 5.5.8), así que copiarlas es lo correcto y además evita el
# descuadre de que el ERP reenvíe a mano trece campos y uno salga distinto.
#
# Fuera quedan, a propósito: la identificación del documento (prefijo,
# consecutivo y número, que son suyos), los identificadores DIAN (CUNE, envío,
# trackId, estado, artefactos) y la ``Novedad``, que el XSD de la nota ni
# siquiera define.
CAMPOS_HEREDADOS = (
    "emisor",
    "empleado",
    # El ambiente se copia y no se resuelve del emisor: la nota apunta al CUNE
    # del documento anterior, que se firmó en uno concreto. Si el emisor ya pasó
    # a producción, una nota "de producción" sobre una nómina de habilitación
    # señalaría un documento que en ese ambiente no existe.
    "ambiente",
    "periodo_nomina",
    "fecha_liquidacion_inicio",
    "fecha_liquidacion_fin",
    "tiempo_laborado",
    "fecha_pago",
    "codigo_trabajador",
    "alto_riesgo_pension",
    "salario_integral",
    "sueldo",
    "fecha_retiro",
    "tipo_trabajador",
    "subtipo_trabajador",
    "tipo_contrato",
    "lugar_trabajo_pais",
    "lugar_trabajo_departamento",
    "lugar_trabajo_municipio",
    "lugar_trabajo_direccion",
    "forma_pago",
    "medio_pago",
    "banco",
    "tipo_cuenta",
    "numero_cuenta",
    "moneda",
    "trm",
)


def siguiente_consecutivo(emisor, prefijo) -> int:
    """El siguiente número libre del emisor para ese prefijo.

    Bloquea las filas del emisor y el prefijo mientras mira el máximo, así que
    hay que llamarlo dentro de una transacción (``crear_nota_ajuste`` lo es).
    Sin el bloqueo, dos notas de ajuste pedidas a la vez leían el mismo máximo y
    salían con el mismo número: una de las dos moría contra la restricción de
    unicidad —con un 500, porque nadie capturaba el ``IntegrityError``— y, si la
    restricción no hubiera estado, habrían llegado repetidas a la DIAN.

    Bloquear un ``aggregate`` no se puede (``select_for_update`` no admite
    agregados), así que se bloquea la última fila y se lee su consecutivo. Es la
    misma fila que decide el resultado.
    """
    ultima = (
        Nomina.objects.select_for_update()
        .filter(emisor=emisor, prefijo=prefijo)
        .order_by("-consecutivo")
        .first()
    )
    return (ultima.consecutivo if ultima else 0) + 1


@transaction.atomic
def crear_nota_ajuste(nomina, *, tipo_nota, prefijo=None, consecutivo=None,
                      notas=None, exigir_cune=True) -> Nomina:
    """Crea —solo crea— la nota de ajuste de una nómina ya emitida.

    La nota de nómina no es una nota crédito: no lleva diferencias sino el
    documento corregido completo (``TipoNota`` 1, *Reemplazar*) o nada más que
    la cabecera y el señalamiento del anterior (``TipoNota`` 2, *Eliminar*). Por
    eso esto clona: reemplazar significa repetir el documento entero, y el único
    sitio donde ese documento está completo y tal como se firmó es el propio
    predecesor.

    Queda en borrador, y tal cual sale es idéntica al original: solo sirve para
    reemitirlo, que es lo que pide el Set de Pruebas. La nómina no se edita, así
    que una nota que **corrija** algo no sale de aquí: se crea por
    ``POST /api/nomina/nomina/`` con ``tipo_xml`` 103 y el documento corregido
    completo. En los dos casos, después se llama a ``emitir``, que firma y envía.

    La eliminación sale sin conceptos y con los totales en cero: su XML no lleva
    ni ``Devengados`` ni ``DevengadosTotal``, y los totales entran en el CUNE
    (ver ``docs/anexo-nomina.md`` §6).

    ``exigir_cune=False`` deja crearla sobre una nómina aún sin emitir: lo usa
    la siembra del Set de Pruebas, que deja la nota lista desde el alta. El
    CUNE y la fecha del predecesor se leen al firmar la nota, y la firma exige
    que el predecesor ya esté aceptado.
    """
    if tipo_nota not in Nomina.TipoNota.values:
        raise ValueError(
            f"`tipo_nota` debe ser 1 (reemplazar) o 2 (eliminar), no {tipo_nota!r}."
        )
    if exigir_cune and not nomina.cune:
        raise ValueError(
            "La nómina que se ajusta todavía no tiene CUNE: emítala antes de "
            "ajustarla."
        )

    es_eliminacion = tipo_nota == Nomina.TipoNota.ELIMINAR
    prefijo = nomina.prefijo if prefijo is None else prefijo
    if consecutivo is None:
        consecutivo = siguiente_consecutivo(nomina.emisor, prefijo)

    ahora = timezone.localtime()
    nota = Nomina(
        **{c: getattr(nomina, c) for c in CAMPOS_HEREDADOS},
        tipo_xml=Nomina.TipoXML.AJUSTE,
        tipo_nota=tipo_nota,
        nomina_predecesora=nomina,
        prefijo=prefijo,
        consecutivo=consecutivo,
        fecha_generacion=ahora.date(),
        hora_generacion=ahora.time(),
        notas=nomina.notas if notas is None else notas,
        total_devengados=CERO if es_eliminacion else nomina.total_devengados,
        total_deducciones=CERO if es_eliminacion else nomina.total_deducciones,
        redondeo=CERO if es_eliminacion else nomina.redondeo,
        total_comprobante=CERO if es_eliminacion else nomina.total_comprobante,
    )
    nota.save()

    if not es_eliminacion:
        NominaConcepto.objects.bulk_create(
            [_copiar_concepto(fila, nota) for fila in nomina.conceptos.all()]
        )
    return nota


def _copiar_concepto(fila, nota) -> NominaConcepto:
    """La misma línea colgando de la nota.

    Los campos se leen del modelo en vez de listarse aquí: la tabla de conceptos
    es la unión de los atributos de los 44 conceptos del anexo y crece cada vez
    que la DIAN añade uno, así que una lista escrita a mano se quedaría corta en
    silencio —y un devengado copiado a medias es un total que no cuadra—.
    """
    campos = [
        campo.attname
        for campo in NominaConcepto._meta.concrete_fields
        if campo.attname not in ("id", "nomina_id")
        and not getattr(campo, "auto_now", False)
        and not getattr(campo, "auto_now_add", False)
    ]
    return NominaConcepto(
        nomina=nota, **{campo: getattr(fila, campo) for campo in campos}
    )
