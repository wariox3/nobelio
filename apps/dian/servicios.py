"""
Servicios de orquestación del ciclo de vida de un documento electrónico.

Encadena el pipeline completo:
    documento → XML UBL → CUFE → firma XAdES → envío a la DIAN → estado

Cada paso actualiza el estado del documento y guarda los artefactos (CUFE, XML
firmado, respuesta DIAN). Las credenciales (certificado) y el cliente SOAP se
pueden inyectar para facilitar las pruebas sin red ni .p12 reales.
"""
from __future__ import annotations

import logging
import re

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from apps.dian import firma, identificadores as ident, soap, ubl
from apps.documentos.models import (
    Documento,
    DocumentoError,
    DocumentoEstado,
    DocumentoEvento,
    DocumentoTipo,
)
from apps.emisores.models import SoftwareDian
from apps.emisores.servicios import aviso_habilitacion
from apps.emisores.servicios import (
    MENSAJE_EMISOR_INACTIVO,
    certificado_del_emisor,
    motivo_no_puede_emitir,
    webhooks,
)
from apps.nucleo.entorno import ambiente_segun_habilitacion
from apps.nucleo.models import Ambiente
from apps.nucleo.registro import campos

# La traza del pipeline. Deja una línea por transición de estado —firmado,
# enviado, respuesta de la DIAN— porque cuando un documento sale mal en
# producción esto es lo único que queda: el documento guarda en qué estado
# acabó, pero no cuándo pasó, con qué ambiente ni por qué operación salió.
logger = logging.getLogger(__name__)


def _registrar_veredicto(evento, obj, respuesta, extra="", etiqueta="documento"):
    """Deja la línea de una respuesta de la DIAN ya aplicada al documento.

    El nivel lo decide el resultado: un rechazo sale como ``WARNING`` para que
    se pueda pescar sin leer el resto (``journalctl -p warning``), y lo demás
    como ``INFO``. No es un ``ERROR`` porque no lo es: la DIAN contestó y el
    documento quedó bien anotado; lo que falla es el contenido, y eso se
    corrige y se reenvía.

    Del rechazo se guarda el número de errores y **solo el primero**: vienen en
    tandas de la misma familia, así que el primero identifica el problema y los
    demás alargan la línea sin añadir nada. El detalle completo queda en la
    respuesta guardada.
    """
    errores = respuesta.errores or []
    estado = obj.estado.nombre if obj.estado_id else ""
    linea = campos(**{etiqueta: obj.pk, "emisor": obj.emisor_id})
    if extra:
        linea = f"{linea} {extra}"
    linea = "{} {}".format(linea, campos(
        estado=estado,
        track_id=respuesta.track_id,
        errores=len(errores),
        primero=errores[0] if errores else "",
    ))
    nivel = logging.WARNING if estado == DocumentoEstado.Nombre.RECHAZADO else logging.INFO
    logger.log(nivel, "%s %s", evento, linea)


def _estado(nombre: str) -> DocumentoEstado:
    """Devuelve la instancia de estado por su nombre (FK de Documento.estado)."""
    return DocumentoEstado.objects.get(nombre=nombre)


# El evento que deja llegar a cada estado. `borrador` no está: se llega al crear,
# y crear no deja evento. Sirve también para la nómina: `NominaEvento.Tipo` tiene
# los mismos valores (lo comprueba `test_documento_y_nomina_tienen_los_mismos_tipos`).
EVENTO_POR_ESTADO = {
    DocumentoEstado.Nombre.FIRMADO: DocumentoEvento.Tipo.FIRMADO,
    DocumentoEstado.Nombre.ENVIADO: DocumentoEvento.Tipo.ENVIADO,
    DocumentoEstado.Nombre.ACEPTADO: DocumentoEvento.Tipo.VALIDADO,
    DocumentoEstado.Nombre.RECHAZADO: DocumentoEvento.Tipo.RECHAZADO,
}


def registrar_cambio_de_estado(obj, estado_anterior, datos):
    """Deja el evento del estado al que acaba de pasar ``obj``, si cambió.

    ``obj`` es un documento o una nómina: los dos tienen ``eventos``. Si el
    estado es el mismo que antes —una consulta que no trajo veredicto, un
    reenvío que no movió nada— no se registra nada: solo se guardan cambios.

    Va en la misma transacción que el cambio, cuando la hay: si el cambio se
    deshace, el evento también.
    """
    nombre = obj.estado.nombre if obj.estado_id else ""
    if nombre == estado_anterior or nombre not in EVENTO_POR_ESTADO:
        return None
    evento = obj.eventos.create(tipo=EVENTO_POR_ESTADO[nombre], datos=datos)
    # Aquí y no en cada sitio que acepta: es el único punto por el que pasan
    # el envío y la consulta de estado. Solo documentos: el contrato con torio
    # no cubre la nómina.
    if nombre == DocumentoEstado.Nombre.ACEPTADO and isinstance(obj, Documento):
        webhooks.responder_validado_al_confirmar(obj)
    return evento


def datos_del_veredicto(obj, respuesta, origen):
    """El detalle de un evento que sale de una respuesta de la DIAN.

    ``origen`` dice de dónde vino el cambio: ``envio`` o ``consulta``.
    """
    datos = {
        "origen": origen,
        "envio": obj.envio,
        "track_id": obj.track_id,
        "codigo_estado": respuesta.codigo_estado,
    }
    if obj.estado.nombre == DocumentoEstado.Nombre.ACEPTADO:
        datos["fecha_validacion"] = obj.fecha_validacion
    elif obj.estado.nombre == DocumentoEstado.Nombre.RECHAZADO:
        datos["errores"] = list(respuesta.errores)
    return datos


class ErrorEmision(Exception):
    """Error en el proceso de emisión de un documento."""


MENSAJE_SIN_ACUSE = (
    "La DIAN todavía no ha acreditado este documento: no hay ApplicationResponse "
    "con el que armar el contenedor. Consulte el estado y espere a que quede "
    "aceptado."
)


# "Regla: <regla>, <Tipo>: <mensaje>" (Rechazo / Notificación).
_RE_ERROR = re.compile(
    r"Regla:\s*(?P<regla>[^,]+),\s*(?P<tipo>[^:]+):\s*(?P<mensaje>.*)",
    re.IGNORECASE | re.DOTALL,
)


def _parsear_error(texto: str, respaldo: str = "") -> dict:
    """Parsea un error de la DIAN a ``{regla, tipo, mensaje}``.

    ``respaldo`` es el texto con el que se rellena el mensaje cuando la DIAN
    manda la regla **sin explicación**: llega un ``Regla: NIAE238, Rechazo:`` a
    secas y el rechazo se guardaba como una fila en blanco, que en la API y en
    el ERP se ve igual que no haber recibido ningún error. Lo normal es pasarle
    el ``StatusDescription`` de la respuesta, que al menos dice de qué iba
    ("Validación contiene errores en campos mandatorios"). La regla, que es lo
    único accionable, ya va en su columna.
    """
    m = _RE_ERROR.match(texto.strip())
    if not m:
        return {
            "regla": "",
            "tipo": DocumentoError.Tipo.OTRO,
            "mensaje": texto.strip() or respaldo,
        }
    etiqueta = m.group("tipo").strip().lower()
    if etiqueta.startswith("rechaz"):
        tipo = DocumentoError.Tipo.RECHAZO
    elif etiqueta.startswith("notif"):
        tipo = DocumentoError.Tipo.NOTIFICACION
    else:
        tipo = DocumentoError.Tipo.OTRO
    return {
        "regla": m.group("regla").strip(),
        "tipo": tipo,
        "mensaje": m.group("mensaje").strip() or respaldo,
    }


def _ya_procesado(respuesta) -> bool:
    """La regla 90 de la DIAN ("Documento procesado anteriormente"), **sola**.

    Dice que la DIAN ya tiene ese CUFE de un envío previo, no que lo haya
    aprobado: el envío duplicado vuelve con código 99 tanto si aquella vez se
    aceptó como si se rechazó. Solo cuenta como aceptación cuando llega sin
    ningún otro rechazo; si la acompañan reglas de contenido (FAJ26, FAK26…),
    lo que hubo antes fue un rechazo y darlo por aceptado dejaría el documento
    con un estado que la DIAN no comparte —y, al ser terminal, sin forma de
    corregirlo ni de borrarlo—.

    Las notificaciones no estorban: son informativas y no rechazan nada.
    """
    procesado = False
    for texto in respuesta.errores:
        datos = _parsear_error(texto)
        if datos["tipo"] == DocumentoError.Tipo.NOTIFICACION:
            continue
        if "procesado anteriormente" in datos["mensaje"].lower():
            procesado = True
            continue
        return False
    return procesado


def _set_pruebas_cerrado(respuesta) -> bool:
    """La DIAN dice que el Set de Pruebas ya está aceptado.

    ``SendTestSetAsync`` deja de admitir envíos en cuanto la habilitación se
    aprueba y responde "Set de prueba con identificador <uuid> se encuentra
    Aceptado" —sin ``ErrorMessage``, así que no es un rechazo del documento:
    es que la operación ya no aplica y toca pasarse a ``SendBillSync``.
    """
    textos = [respuesta.descripcion_estado, *respuesta.errores]
    return any(
        "set de prueba" in t.lower() and "aceptado" in t.lower()
        for t in textos if t
    )


# La bandera de habilitación que le toca a cada software. Cada operación se
# habilita por separado: cerrar el Set de Pruebas de nómina no dice nada de la
# facturación ni al revés.
CAMPO_HABILITADO_POR_SOFTWARE = {
    SoftwareDian.Tipo.NOMINA: "habilitado_nomina",
    SoftwareDian.Tipo.DOCUMENTO_EQUIVALENTE: "habilitado_documento_equivalente",
}


def _marcar_habilitacion_superada(software, emisor):
    """Deja constancia de que la habilitación terminó.

    Es el único momento en que la DIAN lo dice por sí misma; hasta ahora ambas
    banderas se marcaban a mano y olvidarlas dejaba al emisor enviando al Set
    de Pruebas para siempre.

    Cada operación tiene su bandera y su software, y se habilitan por separado:
    cerrar el Set de Pruebas de nómina no dice nada de la facturación ni al
    revés, así que se marca la que corresponde al software que se usó.
    """
    if not software.set_pruebas_aceptado:
        software.set_pruebas_aceptado = True
        software.save(update_fields=["set_pruebas_aceptado", "actualizado_en"])
        # Solo al pasar de falso a verdadero: el aviso sale una vez por software.
        aviso_habilitacion.avisar_al_confirmar(software)
        if software.tipo in _SOFTWARES_CON_LIMPIEZA:
            # Al confirmar y no ahora: esto corre dentro del bloqueo del
            # documento que trajo la aceptación, y la limpieza no debe tocarlo.
            tipo = software.tipo
            transaction.on_commit(lambda: _limpiar_habilitacion(emisor, tipo))
    campo = CAMPO_HABILITADO_POR_SOFTWARE.get(
        software.tipo, "habilitado_facturacion"
    )
    if not getattr(emisor, campo):
        setattr(emisor, campo, True)
        emisor.save(update_fields=[campo, "actualizado_en"])


# Los sets que, al cerrarse, borran lo de habilitación que no quedó aceptado.
_SOFTWARES_CON_LIMPIEZA = (
    SoftwareDian.Tipo.FACTURACION,
    SoftwareDian.Tipo.DOCUMENTO_EQUIVALENTE,
    SoftwareDian.Tipo.NOMINA,
)


def _limpiar_habilitacion(emisor, tipo_software):
    """Borra lo de habilitación que no quedó aceptado, según el set que se cerró.

    Nómina borra sus nóminas y notas; facturación, sus facturas y notas
    crédito y débito; documento equivalente, sus P.O.S. y notas de ajuste. Un
    fallo aquí no tumba nada: la habilitación ya quedó marcada y confirmada, y
    la limpieza solo ordena. Se anota y se sigue.
    """
    # Aquí y no arriba: esos módulos importan de este.
    from apps.emisores.servicios import factura_prueba, nomina_prueba

    limpiar = {
        SoftwareDian.Tipo.FACTURACION: factura_prueba.limpiar_facturas_de_habilitacion,
        SoftwareDian.Tipo.DOCUMENTO_EQUIVALENTE: (
            factura_prueba.limpiar_documentos_equivalentes_de_habilitacion
        ),
        SoftwareDian.Tipo.NOMINA: nomina_prueba.limpiar_nominas_de_habilitacion,
    }[tipo_software]
    try:
        limpiar(emisor)
    except Exception:
        logger.exception("habilitacion.limpieza_fallida %s", campos(
            emisor=emisor.pk, software=tipo_software,
        ))


def desmarcar_habilitacion(software):
    """Deshace `_marcar_habilitacion_superada`: vuelve a dejar sin habilitar.

    Baja las dos banderas que aquella sube, la del software y la del emisor
    para esa operación, y nada más: las demás operaciones no se tocan. Con
    ellas abajo los envíos vuelven al Set de Pruebas y el software se puede
    modificar o borrar otra vez.

    Es idempotente.
    """
    emisor = software.emisor
    if software.set_pruebas_aceptado:
        software.set_pruebas_aceptado = False
        software.save(update_fields=["set_pruebas_aceptado", "actualizado_en"])
    campo = CAMPO_HABILITADO_POR_SOFTWARE.get(
        software.tipo, "habilitado_facturacion"
    )
    if getattr(emisor, campo):
        setattr(emisor, campo, False)
        emisor.save(update_fields=[campo, "actualizado_en"])
    return campo


def _anotar_si_cerro_el_set(respuesta, software, emisor):
    """Marca la habilitación si la DIAN dice que el Set de Pruebas ya está cerrado.

    Hace falta en la **consulta** y no solo en el envío porque
    ``SendTestSetAsync`` no da veredicto: responde un ZipKey a secas, y el
    "Set de prueba con identificador <uuid> se encuentra Aceptado" solo aparece
    al preguntar por ese ZipKey con ``GetStatusZip``.

    Sin esto —lo que pasó el 2026-09-01 con el documento equivalente— la
    habilitación no se marcaba nunca por esta vía: los documentos se quedaban en
    ``enviado``, cada envío nuevo volvía al Set de Pruebas ya cerrado y la
    bandera del emisor seguía en falso sin que nada lo dijera.

    No toca el estado del documento a propósito: que el set esté cerrado no dice
    nada de *este* documento, que sigue sin veredicto. Lo que cambia es el
    camino del siguiente envío, que ya sale por la operación síncrona.
    """
    if _set_pruebas_cerrado(respuesta):
        _marcar_habilitacion_superada(software, emisor)


def _guardar_respuesta(documento, respuesta):
    """Registra el resultado DIAN: SOAP crudo en B2 y los rechazos como filas.

    El ``respuesta_archivo`` se asigna sin guardar (el caller hace ``save``);
    las filas ``DocumentoError`` se reemplazan de inmediato.
    """
    if respuesta.xml_crudo:
        documento.respuesta_archivo.save(
            f"{documento.numero}.dian.xml",
            ContentFile(respuesta.xml_crudo.encode("utf-8")),
            save=False,
        )
    # Solo se guardan los rechazos (las notificaciones son informativas).
    documento.errores.all().delete()
    filas = []
    for e in respuesta.errores:
        datos = _parsear_error(e, respaldo=respuesta.descripcion_estado)
        if datos["tipo"] == DocumentoError.Tipo.NOTIFICACION:
            continue
        filas.append(DocumentoError(documento=documento, **datos))
    DocumentoError.objects.bulk_create(filas)


# Campos del documento que se actualizan al registrar una respuesta de la DIAN.
_CAMPOS_RESPUESTA = ["respuesta_archivo"]


def _software_del_emisor(emisor, tipo=SoftwareDian.Tipo.FACTURACION):
    """El software DIAN del emisor para esa operación.

    Facturación y nómina se habilitan por separado, cada una con su SoftwareID
    y su PIN, y los dos entran en el identificador (CUFE/CUDE de la factura,
    CUNE de la nómina). Firmar con el software de la otra operación daría un
    identificador que la DIAN no puede reproducir, así que se exige el del tipo
    que corresponde en vez de caer al que haya.

    Es uno o ninguno: hay un índice único por (emisor, tipo).
    """
    software = emisor.softwares.filter(tipo=tipo).first()
    if software is None:
        etiqueta = SoftwareDian.Tipo(tipo).label.lower()
        raise ErrorEmision(
            f"El emisor no tiene registrado un software DIAN de {etiqueta}."
        )
    return software


def _certificado_para_firmar(emisor):
    """El certificado con el que firmar, comprobando que se pueda usar.

    Misma regla que al crear el documento (``motivo_no_puede_emitir``): sin ella
    se podría firmar con un certificado vencido y la DIAN rechazaría el envío.
    """
    motivo = motivo_no_puede_emitir(emisor)
    if motivo:
        raise ErrorEmision(motivo)
    return certificado_del_emisor(emisor)


# Qué software DIAN usa cada tipo de ``Documento``. Lo que no esté aquí sale con
# el de facturación, que es lo que han hecho siempre la factura, las notas y el
# documento soporte.
SOFTWARE_POR_TIPO = {
    DocumentoTipo.Codigo.DOCUMENTO_EQUIVALENTE_POS: SoftwareDian.Tipo.DOCUMENTO_EQUIVALENTE,
    DocumentoTipo.Codigo.NOTA_AJUSTE_DE_CREDITO: SoftwareDian.Tipo.DOCUMENTO_EQUIVALENTE,
    DocumentoTipo.Codigo.NOTA_AJUSTE_DE_DEBITO: SoftwareDian.Tipo.DOCUMENTO_EQUIVALENTE,
}


def _software_de(documento):
    """El software DIAN del tipo de documento.

    La factura, las notas y el documento soporte salen con el de facturación;
    la nómina va aparte (``_software_de_nomina``) y el documento
    equivalente tiene el suyo, porque la DIAN lo habilita por separado y su PIN
    entra en el CUDE.
    """
    tipo = SOFTWARE_POR_TIPO.get(
        documento.documento_tipo.codigo, SoftwareDian.Tipo.FACTURACION
    )
    return _software_del_emisor(documento.emisor, tipo)


def _certificado_de(documento):
    return _certificado_para_firmar(documento.emisor)


def construir_firmador(documento, *, llave=None, certificado=None, cadena=None):
    """Crea el FirmadorXAdES, cargando el .p12 del emisor si no se inyecta."""
    return construir_firmador_emisor(
        documento.emisor, llave=llave, certificado=certificado, cadena=cadena
    )


def construir_firmador_emisor(emisor, *, llave=None, certificado=None, cadena=None,
                              policy_name=None):
    """Igual que ``construir_firmador`` pero partiendo del emisor.

    ``policy_name`` es el ``xades:Description`` de la política de firma, que el
    anexo fija distinto para cada operación; sin él sale el de facturación.
    """
    if llave is None or certificado is None:
        cert_modelo = _certificado_para_firmar(emisor)
        with cert_modelo.archivo.open("rb") as fh:
            llave, certificado, cadena = firma.cargar_pkcs12(fh.read(), cert_modelo.clave)
    return firma.FirmadorXAdES(
        llave, certificado, cadena=cadena,
        policy_id=settings.DIAN_POLICY_ID,
        policy_hash=settings.DIAN_POLICY_HASH,
        policy_name=policy_name or settings.DIAN_POLICY_NAME,
    )


def generar_y_firmar(documento, *, firmador=None, ambiente=None, **cred):
    """Genera el XML UBL, calcula el CUFE y firma el documento.

    Guarda ``cufe_cude`` y ``xml_firmado`` y deja el documento en estado FIRMADO.
    Devuelve los bytes del XML firmado.

    La ``hora_emision`` se fija aquí, en el momento de firmar, y la
    ``fecha_emision`` tiene que ser la de hoy (regla FAD09): lo que el XML
    declara como emisión y lo que la firma sella como ``SigningTime`` son el
    mismo acto.
    """
    # El ambiente es el del documento, que lo heredó de su emisor al crearse.
    # Se puede forzar por parámetro (lo usan las pruebas), y en ese caso queda
    # sellado abajo: lo que entra en el CUFE tiene que ser lo mismo que después
    # decide a qué servidor se envía.
    ambiente = ambiente if ambiente is not None else documento.ambiente

    bloqueados = {
        DocumentoEstado.Nombre.FIRMADO: "El documento ya está firmado.",
        DocumentoEstado.Nombre.ENVIADO: "El documento ya fue enviado a la DIAN.",
        DocumentoEstado.Nombre.ACEPTADO: "El documento ya fue aceptado por la DIAN.",
        # Volver a firmarlo no cambia nada de lo que la DIAN rechazó —el
        # documento no se edita—: solo produce otro CUFE para el mismo número.
        DocumentoEstado.Nombre.RECHAZADO: (
            "El documento fue rechazado por la DIAN y no se vuelve a emitir: "
            "páselo a borrador con reiniciar/, o bórrelo y créelo de nuevo con "
            "los datos corregidos."
        ),
    }
    if documento.estado_id and documento.estado.nombre in bloqueados:
        raise ErrorEmision(bloqueados[documento.estado.nombre])

    # Firmar es emitir: el SigningTime es de ahora, así que un IssueDate de otro
    # día es un rechazo seguro (regla FAD09). Se corta antes de construir el XML
    # porque el documento ya tiene su consecutivo reservado y el rechazo lo
    # gastaría. El serializer valida lo mismo al crear, pero entre crear y
    # firmar puede haber pasado un día: aquí es donde la comparación es cierta.
    hoy = timezone.localdate()
    if documento.fecha_emision != hoy:
        raise ErrorEmision(
            f"El documento tiene fecha de emisión {documento.fecha_emision} y se "
            f"firmaría hoy ({hoy}); la DIAN lo rechazaría (regla FAD09). "
            "Actualice la fecha de emisión antes de emitir."
        )

    # La hora sí se corrige en vez de exigirse: emitir y firmar son el mismo
    # acto, así que la hora de emisión es la de ahora y no la que trajera el
    # documento desde que se creó. Va antes de construir el XML porque entra en
    # el CUFE, y la fecha ya se comprobó justo arriba (así el par fecha+hora que
    # se firma es coherente).
    documento.hora_emision = timezone.localtime().time()

    # Dar de baja un emisor (activo=False) tiene que cortar la emisión: es la
    # forma de suspender a un cliente sin tocar las credenciales de su cuenta.
    # El certificado no se exige aquí sino en `construir_firmador`, que es quien
    # lo necesita (las pruebas inyectan el firmador y no cargan .p12).
    if not documento.emisor.activo:
        raise ErrorEmision(MENSAJE_EMISOR_INACTIVO)

    software = _software_de(documento)

    codigo_tipo = documento.documento_tipo.codigo
    # La factura y el documento soporte se numeran con resolución: sin ella no
    # hay sts:InvoiceControl que emitir. Cada uno con la suya, que la DIAN
    # autoriza por separado.
    if codigo_tipo in DocumentoTipo.CODIGOS_CON_RESOLUCION and documento.resolucion is None:
        raise ErrorEmision(
            f"{documento.documento_tipo.nombre} no tiene resolución de "
            "numeración asociada."
        )
    if (
        codigo_tipo in DocumentoTipo.CODIGOS_CON_REFERENCIA_OBLIGATORIA
        and not documento.tiene_referencia
    ):
        raise ErrorEmision("La nota debe referenciar el documento que corrige.")
    if (
        codigo_tipo == DocumentoTipo.Codigo.NOTA_CREDITO
        and not documento.tiene_referencia
        and documento.concepto_correccion == Documento.ConceptoNotaCredito.ANULACION
    ):
        raise ErrorEmision("Una anulación de factura debe referenciar la factura que anula.")
    # La nota lleva el número, el CUFE y la fecha del documento que corrige, y
    # la DIAN comprueba que exista. El serializer ya lo exige al crear la nota
    # por la API; aquí se vuelve a mirar porque el alta del software siembra la
    # nota crédito del Set de Pruebas antes de que su factura esté emitida.
    referencia = documento.documento_referencia
    if referencia is not None and referencia.estado.nombre != DocumentoEstado.Nombre.ACEPTADO:
        raise ErrorEmision(
            f"El documento {referencia.numero or referencia.pk} que corrige esta "
            f"nota está «{referencia.estado.descripcion}»: emítalo primero; la "
            "nota se firma cuando la DIAN lo haya aceptado, porque lleva su CUFE."
        )

    # El identificador se recalcula en cada firma. `construir` reutiliza el
    # `cufe_cude` que ya tenga el documento, y la `hora_emision` que acaba de
    # fijarse arriba entra en el CUFE/CUDE/CUDS: al re-firmar (p. ej. tras un
    # rechazo) el XML saldría con el hash del intento anterior y su propio
    # contenido no lo reproduciría -> rechazo FAD06/DSAD06.
    documento.cufe_cude = ""

    constructor = ubl.constructor_para(
        documento,
        software=software,
        resolucion=documento.resolucion,
        ambiente=ambiente,
        clave_tecnica=documento.resolucion.clave_tecnica if documento.resolucion else "",
    )
    xml = constructor.generar_xml()
    documento.cufe_cude = constructor.cufe

    if firmador is None:
        firmador = construir_firmador(documento, **cred)
    xml_firmado = firmador.firmar(xml)

    documento.xml_archivo.save(
        f"{documento.numero}.xml", ContentFile(xml_firmado), save=False
    )
    documento.ambiente = ambiente
    estado_anterior = documento.estado.nombre if documento.estado_id else ""
    documento.estado = _estado(DocumentoEstado.Nombre.FIRMADO)
    documento.save(update_fields=[
        "cufe_cude", "hora_emision", "xml_archivo", "ambiente", "estado",
        "actualizado_en",
    ])
    registrar_cambio_de_estado(
        documento, estado_anterior, {"cufe_cude": documento.cufe_cude},
    )
    logger.info("documento.firmado %s", campos(
        documento=documento.pk,
        emisor=documento.emisor_id,
        tipo=codigo_tipo,
        numero=documento.numero,
        ambiente=ambiente,
        cufe=documento.cufe_cude,
    ))
    return xml_firmado


def generar_attached_document(documento, *, firmador=None, ambiente=None,
                              exigir_acuse=False, **cred):
    """Arma y firma el AttachedDocument: el paquete que se entrega al comprador.

    Envuelve el XML firmado y el ApplicationResponse de la DIAN en un solo
    documento. No se guarda: se genera cuando se pide, porque no contiene nada
    que no esté ya en el XML del documento y en su respuesta.

    Con ``exigir_acuse`` falla si la DIAN todavía no ha respondido. Se usa al
    notificar al adquiriente —donde entregar un documento sin validar sería
    engañoso— y no al descargarlo, donde el emisor puede querer verlo antes.
    """
    ambiente = ambiente if ambiente is not None else documento.ambiente
    if not documento.xml_archivo:
        raise ErrorEmision("El documento no está firmado; no hay nada que adjuntar.")
    if not documento.cufe_cude:
        raise ErrorEmision("El documento no tiene CUFE; emítalo primero.")

    # El acuse es lo que prueba la validación. Sin él el contenedor se arma
    # igual —sirve para entregar el documento—, pero no acredita nada.
    acuse = b""
    if documento.respuesta_archivo:
        with documento.respuesta_archivo.open("rb") as fh:
            acuse = soap.extraer_application_response(fh.read())
    if exigir_acuse and not acuse:
        raise ErrorEmision(MENSAJE_SIN_ACUSE)

    constructor = ubl.ConstructorAttachedDocument(
        documento,
        software=_software_de(documento),
        ambiente=ambiente,
        xml_documento=documento.leer_xml(),
        application_response=acuse,
    )
    xml = constructor.generar_xml()
    if firmador is None:
        firmador = construir_firmador(documento, **cred)
    return firmador.firmar(xml)


def construir_cliente_emisor(emisor, ambiente, *, llave=None, certificado=None, timeout=None):
    """Crea el ClienteDian con la URL del ambiente y el certificado del emisor.

    ``timeout`` (segundos) reemplaza el del cliente (60 s), por ejemplo para
    los eventos RADIAN, que se envían dentro de la petición.
    """
    if llave is None or certificado is None:
        cert_modelo = _certificado_para_firmar(emisor)
        with cert_modelo.archivo.open("rb") as fh:
            llave, certificado, _ = firma.cargar_pkcs12(fh.read(), cert_modelo.clave)
    url = settings.DIAN_WSDL[ambiente].replace("?wsdl", "")
    if timeout is None:
        return soap.ClienteDian(url, llave, certificado, ambiente=ambiente)
    return soap.ClienteDian(url, llave, certificado, ambiente=ambiente, timeout=timeout)


def construir_cliente(documento, ambiente, *, llave=None, certificado=None):
    """Crea el ClienteDian para el emisor del documento."""
    return construir_cliente_emisor(
        documento.emisor, ambiente, llave=llave, certificado=certificado,
    )


def consultar_rangos_numeracion(emisor, *, cliente=None, ambiente=None,
                                software=None, **cred):
    """Consulta los rangos de numeración (resoluciones) del emisor en la DIAN.

    Usa el software DIAN del emisor. El WS pide por separado el NIT del
    OFE y el del proveedor tecnológico; en software propio son el mismo, así que
    va el del emisor en los dos. Devuelve un ``soap.RespuestaRangos`` con el
    código/descripción de la DIAN y los rangos (cada uno con su clave técnica).
    """
    software = software or _software_del_emisor(emisor)
    # Aquí no hay documento del que tomar el ambiente: habilitado para esa
    # operación, los prefijos están en producción; mientras no, en
    # habilitación (y fuera de ENV=prod, siempre ahí).
    if ambiente is None:
        ambiente = ambiente_segun_habilitacion(
            emisor.habilitado_para(software.tipo)
        )
    if cliente is None:
        cliente = construir_cliente_emisor(emisor, ambiente, **cred)
    return cliente.consultar_rangos_numeracion(
        emisor.numero_identificacion,
        emisor.numero_identificacion,
        software.identificador,
    )


def consultar_adquiriente(emisor, tipo_identificacion, numero_identificacion, *,
                          cliente=None, ambiente=None, **cred):
    """Consulta en la DIAN (GetAcquirer) el nombre y correo de un adquiriente.

    El WS exige firma WS-Security, así que se consulta con el certificado del
    emisor. ``tipo_identificacion`` es un ``catalogos.TipoIdentificacion``: a
    la DIAN va su código. Devuelve un ``soap.RespuestaAdquiriente``.
    """
    # GetAcquirer es del servicio de facturación: producción si el emisor ya
    # está habilitado para facturar, si no habilitación.
    if ambiente is None:
        ambiente = ambiente_segun_habilitacion(
            emisor.habilitado_para(SoftwareDian.Tipo.FACTURACION)
        )
    if cliente is None:
        cliente = construir_cliente_emisor(emisor, ambiente, **cred)
    return cliente.consultar_adquiriente(
        tipo_identificacion.codigo, numero_identificacion,
    )


# Prefijos del nombre de archivo de la familia del documento equivalente
# (numeral 8.13.5). Comparten el mismo consecutivo anual.
PREFIJO_ARCHIVO_DOCUMENTO_EQUIVALENTE = "ds"
PREFIJO_ARCHIVO_NOTA_AJUSTE_DE = "ncs"

PREFIJO_ARCHIVO_POR_TIPO = {
    DocumentoTipo.Codigo.DOCUMENTO_EQUIVALENTE_POS: PREFIJO_ARCHIVO_DOCUMENTO_EQUIVALENTE,
    DocumentoTipo.Codigo.NOTA_AJUSTE_DE_CREDITO: PREFIJO_ARCHIVO_NOTA_AJUSTE_DE,
    DocumentoTipo.Codigo.NOTA_AJUSTE_DE_DEBITO: PREFIJO_ARCHIVO_NOTA_AJUSTE_DE,
}


def _nombre_archivo_envio(documento, software) -> str:
    """El nombre del XML que viaja a la DIAN.

    La factura, las notas y el documento soporte llevan el número del documento
    y así los viene aceptando la DIAN desde el principio; no se toca.

    Que a la factura se lo acepten **no** es razón para hacer lo mismo aquí, y se
    valoró el 2026-09-01: prueba que la DIAN no mira el nombre en esa operación
    y hoy, no que su anexo no lo pida. El del documento equivalente lo especifica
    con detalle —consecutivo de archivos propio y reinicio cada 1 de enero— y
    este proyecto ya se llevó un ZE02 por dar por hecho que la DIAN no
    comprobaría algo que su anexo sí definía. Se cumple la nomenclatura.

    El documento equivalente y sus notas sí usan la nomenclatura del anexo
    (numeral 8.13.5) —``ds`` y ``ncs``, compartiendo consecutivo—,
    que además de estar especificada lleva un consecutivo **de archivos
    enviados** propio. Se reserva aquí, al enviar, y no al firmar: si se
    reservara antes, cada reintento gastaría uno.
    """
    from apps.documentos.models import ConsecutivoArchivoDocumentoEquivalente

    prefijo = PREFIJO_ARCHIVO_POR_TIPO.get(documento.documento_tipo.codigo)
    if prefijo is None:
        return f"{documento.numero}.xml"

    anio = timezone.localdate().year
    consecutivo = ConsecutivoArchivoDocumentoEquivalente.siguiente(
        documento.emisor, anio
    )
    return ident.nombre_archivo_documento_equivalente(
        prefijo,
        nit=documento.emisor.numero_identificacion,
        codigo_pt=software.codigo_proveedor_tecnologico,
        anio=anio,
        consecutivo=consecutivo,
    ) + ".xml"


def enviar_a_dian(documento, *, cliente=None, ambiente=None, **cred):
    """Empaqueta y envía el XML firmado a la DIAN; actualiza el estado.

    Usa SendTestSetAsync (con el TestSetId del software) solo mientras se está
    en habilitación y el Set de Pruebas aún NO ha sido aceptado. Una vez
    aceptado (``software.set_pruebas_aceptado``) o en producción, usa
    SendBillSync (síncrono).

    Si la DIAN responde que el Set de Pruebas ya está aceptado, se marcan las
    banderas de habilitación y el documento sale por SendBillSync en el mismo
    envío (ver ``_set_pruebas_cerrado``).
    """
    # El mismo que se selló al firmar: enviar a un servidor distinto del que
    # declara el XML es un rechazo seguro.
    ambiente = ambiente if ambiente is not None else documento.ambiente
    if documento.estado_id and documento.estado.nombre == DocumentoEstado.Nombre.ACEPTADO:
        raise ErrorEmision("El documento ya fue aceptado por la DIAN.")
    if not documento.xml_archivo:
        raise ErrorEmision("El documento no está firmado; ejecute generar_y_firmar primero.")

    software = _software_de(documento)
    if cliente is None:
        cliente = construir_cliente(documento, ambiente, **cred)

    xml = documento.leer_xml()
    nombre = _nombre_archivo_envio(documento, software)

    usar_set_pruebas = ambiente == 2 and not software.set_pruebas_aceptado
    if usar_set_pruebas:
        respuesta = cliente.enviar_set_pruebas(xml, nombre, software.test_set_id)
        # La DIAN aceptó la habilitación entre un envío y otro: se anota y se
        # reenvía por el camino que ya corresponde, en vez de dejar el
        # documento en 'enviado' con un mensaje que no habla de él.
        if _set_pruebas_cerrado(respuesta):
            _marcar_habilitacion_superada(software, documento.emisor)
            usar_set_pruebas = False
            respuesta = cliente.enviar_factura_sincrono(xml, nombre)
    else:
        respuesta = cliente.enviar_factura_sincrono(xml, nombre)

    # Queda anotado con qué operación salió: es lo que decide cómo se consulta
    # después. Antes se deducía comparando el track_id con el CUFE, que es una
    # inferencia que falla cuando la DIAN devuelve un trackId propio.
    documento.envio = (
        Documento.Envio.SET_PRUEBAS if usar_set_pruebas else Documento.Envio.SINCRONO
    )

    estado_anterior = documento.estado.nombre if documento.estado_id else ""
    _guardar_respuesta(documento, respuesta)
    if respuesta.track_id:
        documento.track_id = respuesta.track_id
    # "Documento procesado anteriormente" (regla 90): la DIAN ya tiene ese CUFE
    # de un envío previo; en la práctica ya está aceptado, no es un rechazo.
    if respuesta.es_valido or _ya_procesado(respuesta):
        documento.estado = _estado(DocumentoEstado.Nombre.ACEPTADO)
        if not documento.fecha_validacion:
            documento.fecha_validacion = respuesta.fecha_validacion or timezone.now()
    elif respuesta.errores:
        documento.estado = _estado(DocumentoEstado.Nombre.RECHAZADO)
    else:
        documento.estado = _estado(DocumentoEstado.Nombre.ENVIADO)
    documento.save(update_fields=[
        *_CAMPOS_RESPUESTA, "track_id", "envio", "estado", "fecha_validacion",
        "actualizado_en",
    ])
    registrar_cambio_de_estado(
        documento, estado_anterior, datos_del_veredicto(documento, respuesta, "envio"),
    )
    _registrar_veredicto("documento.enviado", documento, respuesta, campos(
        tipo=documento.documento_tipo.codigo,
        numero=documento.numero,
        ambiente=ambiente,
        envio=documento.envio,
        archivo=nombre,
    ))
    return respuesta


def _cliente_para(documento, cliente, ambiente, **cred):
    """El cliente SOAP de las consultas, ya resuelto el ambiente."""
    ambiente = ambiente if ambiente is not None else documento.ambiente
    if cliente is None:
        cliente = construir_cliente(documento, ambiente, **cred)
    return cliente


def consultar_estado(documento, *, cliente=None, ambiente=None, track_id=None, **cred):
    """GetStatus: pregunta por el **documento**, por su CUFE.

    Solo lectura: NO modifica el documento; devuelve lo que responde la DIAN.
    Para aplicar el resultado está ``actualizar_estado``, que usa `emitir/`
    cuando el documento quedó en ``enviado``.

    El identificador por defecto es el CUFE porque es el del documento: el
    ``track_id`` de un envío al Set de Pruebas es un ZipKey, que aquí no
    significa nada. Es también la única forma de saber cómo quedó un documento
    cuya entrega ya no dice nada útil —cuando el zip responde "procesado
    anteriormente"—. ``track_id`` sigue disponible para forzar otro.
    """
    cliente = _cliente_para(documento, cliente, ambiente, **cred)
    clave = track_id or documento.cufe_cude
    if not clave:
        raise ErrorEmision("El documento no tiene CUFE; emítalo primero.")
    return cliente.consultar_estado(clave)


def consultar_eventos_radian(documento, *, cliente=None, ambiente=None, **cred):
    """GetStatusEvent: los eventos RADIAN que la DIAN tiene sobre una factura.

    Solo lectura: no guarda nada. Sirve igual para una factura emitida (qué
    hizo el adquiriente) que para una recibida (qué registramos nosotros); en
    las dos se consulta con el certificado del emisor y por el CUFE de la
    factura. Una recibida puede no tener ambiente: llegó por correo y se da por
    producción, como el comando ``consultar_eventos``.
    """
    if ambiente is None:
        ambiente = documento.ambiente or Ambiente.PRODUCCION
    cliente = _cliente_para(documento, cliente, ambiente, **cred)
    if not documento.cufe_cude:
        raise ErrorEmision("El documento no tiene CUFE.")
    return cliente.consultar_eventos(documento.cufe_cude)


def consultar_estado_zip(documento, *, cliente=None, ambiente=None, zip_key=None, **cred):
    """GetStatusZip: pregunta por el **envío**, por su ZipKey.

    Solo lectura, igual que ``consultar_estado``. Es la consulta de lo que se
    mandó con SendTestSetAsync, que es asíncrono y devuelve un ZipKey —el
    ``track_id`` del documento— en vez de un veredicto. Cuidado: responde por
    esa entrega concreta, no por el documento; un reenvío del mismo CUFE sale
    como duplicado (regla 90) aunque el documento esté aceptado.
    """
    cliente = _cliente_para(documento, cliente, ambiente, **cred)
    clave = zip_key or documento.track_id
    if not clave:
        raise ErrorEmision("El documento no tiene track_id; envíelo a la DIAN primero.")
    return cliente.consultar_estado_zip(clave)


def consultar_segun_envio(documento, *, cliente=None, ambiente=None, **cred):
    """La consulta que corresponde a cómo se envió el documento.

    Lo dice ``documento.envio``, que rellena ``enviar_a_dian``. Los documentos
    enviados antes de que existiera ese campo lo tienen vacío: para ellos se
    conserva la heurística de siempre —un track_id distinto del CUFE en
    ambiente 2 es un ZipKey—, que es lo mejor que se puede deducir.
    """
    ambiente = ambiente if ambiente is not None else documento.ambiente
    consulta = consultar_estado_zip if _se_consulta_por_zip(documento, ambiente) else consultar_estado
    return consulta(documento, cliente=cliente, ambiente=ambiente, **cred)


def _se_consulta_por_zip(documento, ambiente):
    """Si el envío se consulta por su ZipKey (GetStatusZip) y no por el CUFE."""
    if documento.envio:
        return documento.envio == Documento.Envio.SET_PRUEBAS
    return ambiente == 2 and documento.track_id != documento.cufe_cude


# Lo que responde GetStatus cuando la DIAN no tiene ningún documento con ese
# CUFE: "TrackId no existe en los registros de la DIAN.", con código 66.
CODIGO_NO_EXISTE_EN_DIAN = "66"


def _no_existe_en_dian(documento, respuesta) -> bool:
    """La DIAN dice que no tiene el documento: el envío nunca se registró.

    Solo cuenta en la consulta por CUFE. La del Set de Pruebas pregunta por un
    ZipKey —una entrega, no el documento— y reenviar ahí gastaría cupo del set.
    """
    if _se_consulta_por_zip(documento, documento.ambiente):
        return False
    if respuesta.es_valido or respuesta.errores:
        return False
    return (
        respuesta.codigo_estado == CODIGO_NO_EXISTE_EN_DIAN
        or "no existe en los registros" in (respuesta.descripcion_estado or "").lower()
    )


# El único estado desde el que tiene sentido aplicar lo que diga la DIAN: se
# envió y no trajo veredicto. `aceptado` y `rechazado` son terminales —el
# rechazado no se reemite: se borra y se crea corregido, o `reiniciar` lo pasa a
# borrador— y lo no enviado no tiene nada que consultar. Leer, se puede
# siempre: eso es `consultar/`.
_ESTADOS_ACTUALIZABLES = {
    DocumentoEstado.Nombre.ENVIADO,
}


def actualizar_estado(documento, *, cliente=None, ambiente=None, **cred):
    """Consulta la DIAN y aplica el resultado al documento.

    Solo desde ``enviado``: es lo que hace `emitir/` con un documento que se
    envió sin veredicto. Nunca reenvía.
    """
    codigo_actual = documento.estado.nombre if documento.estado_id else ""
    if codigo_actual not in _ESTADOS_ACTUALIZABLES:
        raise ErrorEmision(
            "Solo se aplica el estado de la DIAN a documentos enviados y sin "
            "veredicto."
        )

    respuesta = consultar_segun_envio(
        documento, cliente=cliente, ambiente=ambiente, **cred
    )
    _guardar_respuesta(documento, respuesta)
    _anotar_si_cerro_el_set(respuesta, _software_de(documento), documento.emisor)
    if respuesta.es_valido or _ya_procesado(respuesta):
        documento.estado = _estado(DocumentoEstado.Nombre.ACEPTADO)
        if not documento.fecha_validacion:
            documento.fecha_validacion = respuesta.fecha_validacion or timezone.now()
    elif respuesta.errores:
        documento.estado = _estado(DocumentoEstado.Nombre.RECHAZADO)
    documento.save(update_fields=[
        *_CAMPOS_RESPUESTA, "estado", "fecha_validacion", "actualizado_en",
    ])
    registrar_cambio_de_estado(
        documento, codigo_actual, datos_del_veredicto(documento, respuesta, "consulta"),
    )
    _registrar_veredicto("documento.estado_actualizado", documento, respuesta, campos(
        numero=documento.numero,
        desde=codigo_actual,
        envio=documento.envio,
    ))
    return respuesta


# ---------------------------------------------------------------------------
# Emitir: de donde esté hasta el estado final
# ---------------------------------------------------------------------------
ACCION_ENVIADO = "enviado"
ACCION_CONSULTADO = "consultado"

MENSAJES_NO_EMITIBLE = {
    DocumentoEstado.Nombre.ACEPTADO: "El documento {numero} ya fue aceptado por la DIAN.",
    DocumentoEstado.Nombre.RECHAZADO: (
        "El documento {numero} fue rechazado por la DIAN y no se vuelve a "
        "emitir: su detalle se consulta con consultar/; se pasa a borrador con "
        "reiniciar/ o se borra y se crea de nuevo corregido."
    ),
}


def _bloquear(documento):
    """Relee el documento con ``FOR UPDATE``. Hay que estar en transacción.

    Sin esto, dos emisiones simultáneas del mismo documento —la tarea que se
    encola al crearlo y una llamada a `emitir/`, o dos llamadas— hacen el
    trabajo dos veces: gastan dos veces el consecutivo, dejan dos XML firmados
    con CUFE distinto o mandan el mismo documento dos veces a la DIAN.
    """
    return Documento.objects.select_for_update().get(pk=documento.pk)


def emitir(documento):
    """Lleva el documento a su estado final ante la DIAN.

    La usan `emitir/` y la tarea que se encola al crear el documento, así que
    las dos se comportan igual y se excluyen por el mismo bloqueo. Devuelve
    ``(documento, accion, respuesta)``, con el documento releído.

    **Son dos transacciones, y a propósito.** La firma se confirma antes de
    enviar: si el envío falla por red —o la DIAN recibe el documento y la
    respuesta se pierde—, el documento queda `firmado` con su CUFE, y el
    reintento manda **ese mismo** CUFE. En una sola transacción la firma se
    desharía con el fallo, el reintento firmaría con otra hora y otro CUFE para
    el mismo número, y la DIAN, que ya tenía el primero, lo rechazaría.

    Según el estado:

    - `borrador`: se firma y se envía.
    - `firmado` —un intento anterior que no llegó a enviar—: solo se envía.
    - `enviado` —sin veredicto, como en el Set de Pruebas—: se consulta y se
      aplica el resultado, sin reenviar. Salvo que la DIAN diga que el
      documento no existe (``_no_existe_en_dian``): el envío nunca se
      registró, y se reenvía **el mismo XML firmado**, con el mismo CUFE. Si
      la DIAN sí lo tuviera, respondería "procesado anteriormente" (regla 90),
      que ya se trata como aceptado; nunca sale un CUFE nuevo para el número.
    - `aceptado` y `rechazado`: ``ErrorEmision``. El rechazado no se reemite
      tal cual: antes se pasa a borrador con ``reiniciar``.

    Lanza ``ErrorEmision`` por lo que no se puede emitir y
    ``requests.RequestException`` si la DIAN no responde.
    """
    with transaction.atomic():
        documento = _bloquear(documento)
        estado = documento.estado.nombre
        if estado in MENSAJES_NO_EMITIBLE:
            raise ErrorEmision(MENSAJES_NO_EMITIBLE[estado].format(numero=documento.numero))
        if estado == DocumentoEstado.Nombre.ENVIADO:
            respuesta = actualizar_estado(documento)
            if not _no_existe_en_dian(documento, respuesta):
                return documento, ACCION_CONSULTADO, respuesta
            logger.warning("documento.reenvio_no_existe_en_dian %s", campos(
                documento=documento.pk,
                emisor=documento.emisor_id,
                numero=documento.numero,
                cufe=documento.cufe_cude,
            ))
            # Dentro del mismo bloqueo: si el envío falla por red, se deshace
            # también lo guardado de la consulta y el documento sigue `enviado`.
            return documento, ACCION_ENVIADO, enviar_a_dian(documento)
        if estado != DocumentoEstado.Nombre.FIRMADO:
            # Lo que no se puede firmar lo explica el propio servicio.
            generar_y_firmar(documento)

    with transaction.atomic():
        documento = _bloquear(documento)
        # Entre las dos transacciones otra emisión pudo enviarlo.
        if documento.estado.nombre != DocumentoEstado.Nombre.FIRMADO:
            raise ErrorEmision(
                f"El documento {documento.numero} ya no está firmado y "
                f"pendiente de envío: está '{documento.estado.nombre}'."
            )
        return documento, ACCION_ENVIADO, enviar_a_dian(documento)


def reiniciar(documento):
    """Devuelve a `borrador` un documento rechazado por la DIAN.

    Para volver a emitirlo con el mismo número cuando lo que la DIAN rechazó
    no estaba en los datos del documento (una regla que ya se corrigió en
    nobelio, el certificado, la resolución…). La DIAN no guarda los
    rechazados, así que el número sigue libre para ella.

    Se borra lo que produjeron la firma y el envío: CUFE, XML firmado,
    track_id y operación de envío. La próxima firma calcula un CUFE nuevo con
    la hora de ese momento. La fecha de emisión pasa a hoy, que es la única
    que se puede firmar (FAD09), y el vencimiento se corre los mismos días. Se quedan los errores y la respuesta cruda de la
    DIAN, que explican el rechazo hasta el siguiente envío (que los
    reemplaza), y los eventos del documento, que son su historia.

    Lanza ``ErrorEmision`` si el documento no está rechazado.
    """
    with transaction.atomic():
        documento = _bloquear(documento)
        estado = documento.estado.nombre
        if estado != DocumentoEstado.Nombre.RECHAZADO:
            raise ErrorEmision(
                f"Solo se reinicia un documento rechazado por la DIAN; "
                f"{documento.numero} está '{estado}'."
            )
        cufe_anterior = documento.cufe_cude
        fecha_anterior = documento.fecha_emision
        # Se refecha a hoy: firmar exige que la emisión sea de hoy (FAD09). El
        # vencimiento se corre lo mismo, para conservar el plazo del crédito.
        hoy = timezone.localdate()
        if documento.fecha_vencimiento:
            documento.fecha_vencimiento += hoy - fecha_anterior
        documento.fecha_emision = hoy
        documento.estado = _estado(DocumentoEstado.Nombre.BORRADOR)
        documento.cufe_cude = ""
        documento.track_id = ""
        documento.envio = ""
        documento.fecha_validacion = None
        # Solo se suelta la referencia: el XML rechazado se queda en B2.
        documento.xml_archivo = ""
        documento.save(update_fields=[
            "estado", "cufe_cude", "track_id", "envio", "fecha_validacion",
            "xml_archivo", "fecha_emision", "fecha_vencimiento", "actualizado_en",
        ])
    logger.info("documento.reiniciado %s", campos(
        documento=documento.pk,
        emisor=documento.emisor_id,
        numero=documento.numero,
        cufe_anterior=cufe_anterior,
        fecha_anterior=fecha_anterior,
    ))
    return documento


# ---------------------------------------------------------------------------
# Nómina electrónica
# ---------------------------------------------------------------------------
# Vive en su propio módulo (`servicios_nomina`) y se reexporta aquí para no
# romper a quien ya importaba `servicios.generar_y_firmar_nomina`. El import va
# al final a propósito: ese módulo importa de este, y arriba sería un ciclo.
from apps.dian.servicios_nomina import (  # noqa: E402,F401
    PREFIJO_ARCHIVO_NOMINA,
    PREFIJO_ARCHIVO_NOTA_AJUSTE_NOMINA,
    PREFIJO_ARCHIVO_ZIP_NOMINA,
    actualizar_estado_nomina,
    consultar_estado_nomina,
    consultar_segun_envio_nomina,
    emitir_nomina,
    enviar_nomina_a_dian,
    generar_y_firmar_nomina,
)
