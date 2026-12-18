# Recepción de facturas de proveedores

Estado: **en construcción, por pasos**. Iniciado el 2026-10-02. Hoy los correos
llegan, se registran y se procesan: cabeceras, adjuntos y documentos.

Nobelio recibe por correo las facturas que los proveedores les mandan a los
emisores registrados, extrae los documentos electrónicos (factura, nota crédito,
nota débito) y los deja disponibles en nobelio, desde donde el emisor los
consulta y les registra los eventos RADIAN. El proceso de recibo existe solo
aquí: no se le entrega nada al ERP. Nobelio no es multitenant: la
"empresa" es el `Emisor`, y el acceso se resuelve con el alcance de siempre
(`apps/seguridad/alcance.py`).

## Flujo

```
proveedor ──► compras@cliente.com ──(reenvío)──► <nit>@recepcion.rededoc.uk
                                                         │
                                       Cloudflare Email Routing (catch-all)
                                                         │
                                          Email Worker `nobelio-recepcion`
                                           1. guarda el MIME en R2
                                           2. POST /recepcion/inbound
                                                         │
                                         nobelio: registra `rec_correo`
                                                         │
                          Celery (cola `recepcion`): `procesar_correo`
```

| Ambiente | Dominio del buzón | nobelio |
|---|---|---|
| Pruebas | `<nit>@recepcion.rededoc.uk` | `https://api.rededoc.uk` |
| Producción | `<nit>@recepcion.rededoc.co` | `https://api.rededoc.co` |

### Lo que manda el Worker

`POST /recepcion/inbound`, fuera de `/api/` y sin barra final (`APPEND_SLASH`
no puede redirigir un POST):

| Cabecera | Contenido |
|---|---|
| `Content-Type` | `message/rfc822` |
| `Authorization` | `Bearer <INBOUND_TOKEN>` |
| `X-Envelope-To` | destinatario, p. ej. `901192048@recepcion.rededoc.uk` |
| `X-Envelope-From` | remitente del sobre |
| `X-Raw-Key` | clave del objeto en R2: `AAAA-MM-DD/<uuid>.eml` |

El body es el MIME crudo. Este Bearer es solo de esta ruta: no tiene nada que
ver con la autenticación de la API (`docs/autenticacion.md`).

## Estado

### Hecho

- **App `apps.recepcion`** con el modelo `Correo` (`rec_correo`):
  alias, sha256 (único), raw_key, envelope_from/to, message_id, asunto,
  recibido_en, estado, error_detalle, intentos, confirmacion_reenvio y emisor
  (FK nullable, `PROTECT`). Migración `0001_initial`.
- **Endpoint `POST /recepcion/inbound`** (`apps/recepcion/views/inbound.py`):
  - Valida el Bearer contra `INBOUND_TOKEN` con `hmac.compare_digest`. Si la
    variable está vacía rechaza todo (falla cerrado).
  - Lee el body por stream con un tope de 30 MB (413), sin pasar por
    `DATA_UPLOAD_MAX_MEMORY_SIZE`.
  - Idempotente por el SHA-256 del body: 201 si es nuevo, 200 si ya existía.
  - Guarda el alias (parte local de `X-Envelope-To`, en minúsculas) y, si es
    el NIT de un emisor, lo asocia (`Emisor.numero_identificacion`, sin DV).
    Si no corresponde a ninguno, el correo queda sin emisor. No abre el MIME
    ni sus adjuntos, y no encola nada.
- **Tests**: `apps/recepcion/tests_inbound.py`, 14 casos.
- **API de consulta `GET /api/recepcion/correo/`** (`apps/recepcion/views/correo.py`),
  de solo lectura y acotada con `AlcanceEmisorMixin`: cada usuario ve los
  correos de sus emisores, y el staff todos, incluidos los que no tienen emisor.
  - Filtros: `?emisor=<id>`, `?estado=<estado>`, `?origen=correo|carga`,
    `?envelope_to=<texto>` (el destinatario del sobre contiene el texto, sin
    distinguir mayúsculas),
    `?desde=AAAA-MM-DD` y `?hasta=AAAA-MM-DD` (sobre `recibido_en`, en hora de
    Colombia, inclusive).
  - `?search=` en remitente, asunto y Message-ID; `?ordering=recibido_en|estado`.
  - Pagina igual que los documentos: 25 por defecto, `?page_size=` hasta 100,
    y el orden siempre desempata por `id`.
  - Expone `raw_key` (la clave del MIME en R2) pero no `sha256`. Tests en `apps/recepcion/tests_api.py`.
  - `GET /api/recepcion/correo/<id>/mime/` descarga el correo original
    (`correo-<id>.eml`, `message/rfc822`) desde R2, con el mismo alcance que el
    listado. Una carga manual no tiene MIME (404), y un MIME que ya no está en
    R2 también da 404; sin `R2_*`, 503, y si R2 falla, 502.
  - `DELETE /api/recepcion/correo/<id>/` elimina un correo **sin emisor** (el de
    una empresa que no está ni va a estar en la plataforma): la fila, sus
    adjuntos en B2 y su MIME en R2 (`apps/recepcion/r2.py`), o nada. Un correo con emisor
    responde 400; sin las variables `R2_*`, 503, y si R2 falla, 502 y la fila
    se queda. Como los correos sin emisor solo los ve el staff o una llave de
    alcance global, en la práctica solo ellos pueden eliminarlos.
  - `DELETE /api/recepcion/correo/<id>/eliminar-admin/` fuerza la eliminación
    de **cualquier** correo: sus documentos (de cualquier emisor), todos sus
    adjuntos en B2 y el MIME en R2. Solo el staff o una llave de alcance global (permiso
    `AlcanceTotal` de `apps/seguridad/alcance.py`); el resto, 403. Responde 200
    con `{correo, documentos, archivos}`. Filas en una transacción y archivos
    dentro de ella: si B2 o R2 fallan, las filas vuelven (502) y repetir la
    petición termina el trabajo. Sin `R2_*`, 503 sin tocar nada.
- **Procesamiento en Celery** (`apps/recepcion/tareas.py`, cola `recepcion`):
  - El endpoint encola `procesar_correo` al registrar el correo, y también al
    recibir un repetido que sigue `pendiente` (por si el broker falló la
    primera vez).
  - `apps/recepcion/procesamiento.py` descarga el MIME de R2 (`r2.py`) y
    guarda asunto y `Message-ID` decodificados. Si el remitente es
    `forwarding-noreply@google.com`, el estado es `confirmacion_reenvio` y en
    `confirmacion_reenvio` quedan el código y el enlace. Si es
    `noreply@zoho.com` (Zoho Mail), también `confirmacion_reenvio`, con el
    código (`Confirmation code`, en el HTML) y la cuenta que reenvía; si Zoho
    cambia el texto y no aparece el código, queda el correo entero sin
    etiquetas. Si no es ninguno de los dos, `procesado`.
  - Solo procesa correos `pendiente` o `error`: puede correr dos veces sin
    efecto doble, y un correo en error se reprocesa reencolándolo.
  - Fallos transitorios de R2 (red, 5xx): 5 reintentos a 1, 2, 4, 8 y 16
    minutos. Permanentes (sin el MIME, credenciales rechazadas, sin `R2_*`):
    `error` en el acto. Cada intento suma a `intentos`.
  - En desarrollo también lee de R2, con las mismas variables.
- **Documentos** (`apps/recepcion/extraccion.py` y `procesamiento.py`):
  - Recorre XML y PDF adjuntos, ZIP (también anidados) y correos adjuntos
    (`message/rfc822` o `.eml`). Un `.docx`/`.xlsx` no se abre como ZIP.
  - Lee el AttachedDocument (documento del CDATA de
    `cac:Attachment/cac:ExternalReference/cbc:Description` y validación de
    `ResultOfVerification`) o un Invoice, CreditNote o DebitNote suelto.
    Invoice con 01–04 es factura de venta; otro código (05, documento
    soporte) se ignora.
  - Seguridad: XML sin DTD, entidades ni red (no hay XXE), y topes de 4 niveles
    de anidamiento, 200 archivos y 100 MB descomprimidos; pasarlos deja el
    correo en `error`.
  - El PDF va con el XML de su mismo nombre en el mismo contenedor; si hay un
    solo documento y un solo PDF, van juntos aunque estén en sitios distintos.
  - Modelo `Documento` (`rec_documento`), aparte de `doc_documento` (allá el
    emisor factura; aquí recibe). Reusa `DocumentoTipo` y `Moneda`. No tiene
    archivos propios: son `Adjunto` con `documento` apuntándole.
- **Adjuntos** (`rec_adjunto`, `apps/recepcion/adjuntos.py`): **todos** los
  archivos del correo, ya fuera de sus ZIP (los ZIP no se guardan; su
  contenido sí, y un ZIP dañado se guarda tal cual).
  - Campos: `correo` (siempre), `documento` (si es de uno), `emisor`, `rol`
    (`xml`, `xml_documento`, `pdf`, `otro`), `archivo` en B2, `nombre`
    original (sin rutas), `tipo_contenido`, `tamano`, `sha256`, `creado_en`.
  - `emisor` (2026-10-19, migración `recepcion/0013`, que lo llena en los
    que ya había): el del documento si el adjunto es de uno, y si no el del
    correo; nulo si el correo no tiene emisor. Es lo que acota quién ve el
    adjunto.
  - La base de datos garantiza un solo archivo por rol y documento, y que un
    adjunto sin documento sea `otro`.
  - En B2: `<emisor del adjunto, o sin-emisor>/recepcion/<aaaa>/<mm>/<uuid>.<ext>`.
    El nombre del proveedor nunca llega al bucket.
  - Los archivos de un documento repetido o de un receptor desconocido quedan
    como `otro`. No se deduplica por hash.
  - El registro de documentos y adjuntos es todo o nada: si B2 falla a mitad,
    se deshace y se borra lo que alcanzó a subir; el reintento no duplica.
  - `PROTECT` hacia correo y documento: se borran solo con
    `adjuntos.eliminar_correo`, que borra también B2 y R2.
  - API: `GET /api/recepcion/adjunto/?emisor=<id>` (**`emisor` obligatorio**:
    sin él, 400; filtros `?correo`, `?documento`, `?rol`, `?search` en el
    nombre), su detalle y `descargar/` (siempre como descarga, con el nombre
    original). `GET /api/recepcion/correo/<id>/adjuntos/` los lista por
    correo. Cada quien ve solo los adjuntos cuyo `emisor` alcanza; los de
    `emisor` nulo, solo quien alcanza todos.
  - El emisor del documento es el del **NIT receptor del XML**, aunque el
    correo llegara a otro buzón. Si el correo no tenía emisor, toma ese.
  - CUFE único: un repetido se ignora (sin fila ni archivos).
  - Estado del correo: `procesado` (al menos un documento de un emisor, nuevo o
    repetido), `sin_documentos` o `empresa_desconocida` (ninguno es de un
    emisor; no se guarda nada).
  - En `GET /api/recepcion/correo/` cada correo trae `documentos`, solo los de
    los emisores que alcanza quien consulta.
  - No se verifica la firma ni el CUFE de los documentos.
- **API de documentos `GET /api/recepcion/documento/`**
  (`apps/recepcion/views/documento.py`), de solo lectura y acotada con
  `AlcanceEmisorMixin`. `basename` propio (`documento-recibido`) para no chocar
  con `documento-detail` de la emisión.
  - Filtros: `?emisor`, `?correo`, `?documento_tipo`, `?proveedor` (NIT sin DV)
    y `?desde`/`?hasta` sobre `fecha_emision`.
    `?ordering=fecha_emision|numero|total_a_pagar|creado_en`.
  - `?search=`: CUFE/CUDE completo y exacto, NIT del proveedor por el
    comienzo, y número y razón social en cualquier parte.
  - Paginación (2026-10-08, es el listado de más consumo): 25 por defecto,
    `?page_size=` hasta 100 (`PaginacionAjustable`). El orden siempre
    desempata por `id` (`OrdenEstable`), así que con OFFSET ninguna fila se
    repite ni se pierde entre páginas.
  - Índices: `(emisor, -fecha_emision, -creado_en, -id)` cubre la bandeja en
    orden y sin ordenar aparte. La búsqueda va con `UPPER(cufe_cude)` y con
    trigramas (`pg_trgm`, GIN) sobre `UPPER()` de NIT, número y razón social.
    `tiene_pdf` y `tiene_xml_factura` salen con `EXISTS` en la misma consulta,
    sin cargar los adjuntos.
  - Recomendación para el front: mandar siempre `emisor` y un rango de fechas
    por defecto (el mes en curso).
  - Descargas: `xml/` (como llegó), `xml-factura/` (el documento sin el
    AttachedDocument; si llegó suelto, el mismo de `xml/`) y `pdf/` (400 si el
    proveedor no lo mandó). `tiene_pdf` y `tiene_xml_factura` lo anticipan.
  - Detalle `GET {id}/detalle/` (2026-12-09): los campos de `GET {id}/` más
    `eventos` (todos, en orden de solicitud) y `adjuntos`: los del documento
    (uno por rol) y los `otro` del correo, que no son de ningún documento, en
    una sola lista que se distingue por `rol` y se acota con
    `adjuntos_visibles` (el emisor de los `otro` es el del correo). Solo
    metadatos; los archivos se bajan por sus rutas.
- **Carga manual `POST /api/recepcion/documento/cargar/`** (2026-10-08), para
  quien no quiere recibir por correo. `multipart/form-data` con `emisor` y
  `archivo` (`.zip` o `.xml`, hasta 10 MB). Se procesa en el request con la
  misma extracción del correo (`extraccion.extraer_archivo`,
  `procesamiento.cargar`).
  - **Seguridad:** el emisor tiene que estar en el alcance y cada documento
    tiene que traer su NIT como receptor. Los de otro receptor se rechazan,
    aunque ese NIT sea de otro emisor de la plataforma.
  - Responde `creados`, `repetidos` y `rechazados`. 201 si creó alguno; 200 si
    todos estaban registrados (no guarda nada); 400 si no hay documentos o
    todos son de otro receptor.
  - La carga es una fila de `rec_correo` con `origen = carga`, `usuario` (quién
    la subió), `asunto` = nombre del archivo y `sha256` nulo. Solo se guarda si
    creó al menos un documento, así que siempre queda `procesado` y nunca es
    reprocesable. Se lista con `GET /api/recepcion/correo/?origen=carga` y se
    borra con `eliminar-admin/`, que no toca R2 porque no hay MIME.
  - No verifica la firma del XML. El CUFE sí se verifica ante la DIAN, igual
    que en los correos (ver el punto siguiente).
- **Verificación del CUFE ante la DIAN** (2026-10-08,
  `apps/recepcion/verificacion.py`). La validación que trae el AttachedDocument
  la escribe el proveedor, así que no prueba nada. Cada documento nuevo, por
  correo o por carga, encola `verificar_documento`, que consulta `GetStatus`
  por el CUFE.
  - Usa el **certificado del emisor que recibe** y el **ambiente del
    documento**: `ProfileExecutionID` del XML, guardado en `ambiente`; si no
    venía, producción.
  - El resultado va en `verificacion_estado`: `pendiente`, `valido`,
    `invalido` (la DIAN no lo reconoce o lo rechazó), `no_verificable` (el
    emisor no tiene certificado vigente) o `error` (la DIAN no respondió tras 5
    reintentos). También se guardan `verificacion_codigo` (StatusCode),
    `verificacion_descripcion` y `verificado_en`.
  - `POST /api/recepcion/documento/{id}/verificar/` repite la consulta en el
    momento. `?verificacion_estado=` filtra la bandeja.
  - Comando `verificar_documentos --todos` (o `--id <uuid>`): verifica los
    pendientes, en error y no verificables. Sirve para los documentos que
    llegaron antes de esto y para los de un emisor que acaba de cargar su
    certificado.
  - Confirmado en producción (2026-10-09): `GetStatus` responde por un CUFE
    que emitió otro (el proveedor). Una factura real dio `valido`, «Procesado
    Correctamente», con las notificaciones de la validación del proveedor
    (RUT01, FAK08) en `verificacion_descripcion`: son del XML del proveedor,
    no errores, y no cambian el estado.
  - ⚠ Falta saber qué `StatusCode` devuelve un CUFE inexistente. Las pruebas
    suponen `66`.
- **Recepción terminada** (2026-10-17): `Documento.estado_recepcion`, booleano,
  `False` por defecto. Una **factura de venta de contado** no admite eventos
  RADIAN (LGC62) ni saca acuse automático, pero **no termina sola** al
  verificarse (decidido 2026-11-17): queda en `False` para que el emisor la
  vea, y la cierra con `POST /api/recepcion/documento/{id}/aceptar-contado/`
  (`descarte.aceptar_contado`), que solo pone `estado_recepcion` en `True` y no
  envía nada a la DIAN. Responde 400 si no es factura de venta de contado, si
  no está verificada como válida, si está descartada o si ya terminó. La forma de pago de los documentos de antes
  se lee de su XML la primera vez (`eventos.codigo_forma_pago`). Hasta el
  2026-11-17 sí terminaban al verificarse como válidas, y la migración
  `recepcion/0010` marcó las que ya lo estaban: esas siguen en `True`. En la
  API: el campo en el documento y `?estado_recepcion=true|false`. Una factura a crédito pasa a
  `True` cuando la DIAN registra su aceptación (033) o su reclamo (031)
  (`eventos.CIERRAN_RECEPCION`, en `_guardar_respuesta`); la migración
  `recepcion/0011` marca las que ya los tenían. Las notas quedan en `False`.
- **Descartar** (2026-10-19): `POST /api/recepcion/documento/{id}/descartar/`
  (`apps/recepcion/descarte.py`). El emisor no hará nada más con el
  documento: queda intacto (datos, archivos), con `estado_descartado` y
  `estado_recepcion` en `True`. Responde 400 si ya está descartado, si su
  recepción ya terminó o si tiene **algún evento**, en cualquier estado
  (decidido 2026-10-19). Un descartado no admite eventos RADIAN, tampoco el
  acuse automático (`eventos._validar_documento`, y otra vez bajo el candado
  del emisor en `solicitar`, el mismo que toma el descarte). Filtro
  `?estado_descartado=true|false`.
  - **Restaurar**: `POST /api/recepcion/documento/{id}/restaurar/`
    (`descarte.restaurar`). `estado_descartado` vuelve a `False` y
    `estado_recepcion` a `False`. 400 si no está descartado. El acuse automático omitido mientras estuvo
    descartado no se pide solo.
- **Registro de compra** (2026-12-03): `POST /api/recepcion/documento/{id}/registrar-compra/`
  con `{"referencia_externa": "<código en el ERP>"}` (`apps/recepcion/compra.py`).
  El integrador avisa que ya registró el documento como compra en su software:
  `registro_compra` queda en `True` y `referencia_externa` con su código. Repetir
  con la misma referencia es idempotente (200); 400 si falta la referencia, si
  el documento está descartado o si ya se registró con otra. No toca la DIAN.
  Filtros `?registro_compra=true|false` y `?referencia_externa=<código>`.
- **Desvincular compra** (2026-12-03): `POST /api/recepcion/documento/{id}/desvincular-compra/`
  sin cuerpo (`compra.desvincular_compra`). Deshace el registro: `registro_compra`
  vuelve a `False` y `referencia_externa` queda vacía, para cuando el integrador
  anuló la compra en su sistema. Idempotente: si no estaba registrado responde
  200 sin cambios. Se permite aunque el documento esté descartado. No toca la DIAN.
- **Comando `reprocesar_correos`** (`apps/recepcion/management/commands/`):
  `--id <n>` o `--todos`. Corre en el mismo proceso, no en Celery, y muestra
  cómo quedó cada correo.
  - Reprocesa los correos en `error`, en `pendiente` y en
    `empresa_desconocida` (`procesamiento.reprocesar`). Con `--todos` se
    salta los pendientes de menos de 30 minutos, que pueden seguir en la cola.
  - Antes borra los adjuntos del intento anterior, de la base y de B2
    (`adjuntos.vaciar_correo`), para no duplicarlos. Un correo con documentos
    no se reprocesa.
  - Si el correo sigue sin emisor, lo busca otra vez por el alias
    (`procesamiento.emisor_del_alias`, el mismo del endpoint).
  - Si R2 o B2 fallan, el correo queda `pendiente` y sin adjuntos, listo para
    otro intento. Tests en `apps/recepcion/tests_reprocesar.py`.
- **nginx**: bloque `location = /recepcion/inbound` con `client_max_body_size
  30M` (`docs/despliegue.md`).
- **Cloudflare (pruebas, `rededoc.uk`)**, funcionando de punta a punta:
  - Email Routing activo en `rededoc.uk`, con el subdominio `recepcion`.
  - Bucket R2 `nobelio-inbound-raw`.
  - Worker `nobelio-recepcion` con la vinculación R2 `RAW` y la variable
    `NOBELIO_URL = https://api.rededoc.uk/recepcion/inbound`.
  - Regla catch-all: enviar al Worker `nobelio-recepcion`.
  - Secreto `INBOUND_TOKEN` en el Worker, el mismo valor en `/opt/nobelio/.env`.
    Desplegado y verificado el 2026-10-03: los correos entran con `201`.
  - El paso a paso está en «Montaje en Cloudflare», más abajo, y el código del
    Worker en `cloudflare/recepcion/`.
- **Cloudflare (producción, `rededoc.co`)** ✅ (2026-10-09): montado con
  «Montaje en Cloudflare» (Worker `nobelio-recepcion-produccion`). Verificado
  de punta a punta: los correos a `<nit>@recepcion.rededoc.co` se registran y
  Celery los procesa (asunto, adjuntos, documentos).
  - Pendiente: dejar `NOBELIO_URL` del Worker en el dominio definitivo,
    `https://api.rededoc.co/recepcion/inbound`.

## Siguientes pasos

Los eventos RADIAN (sección siguiente): R1, R2 y R4 hechos; R3 espera la prueba
real. R5 se descartó.

## Eventos RADIAN (análisis, 2026-10-06)

Fuente: **Anexo Técnico RADIAN 1.1** (Resolución 000085 de 2022), resumido en
[anexo-radian.md](anexo-radian.md). Los ejemplos oficiales del 030 al 034
están en `apps/dian/datos/ejemplos/radian/` y validan contra el XSD que ya
teníamos. Lo marcado con ⚠ sigue abierto.

### Qué son

Un evento es un `ApplicationResponse` UBL 2.1 firmado que un participante le
transmite a la DIAN sobre una factura electrónica de venta ya validada. La DIAN
lo valida, lo registra en RADIAN y queda ligado al CUFE.

**Alcance: solo los eventos que el emisor emite como adquiriente**, sobre las
facturas que recibe de sus proveedores (`rec_documento`), desde el
frontend de nobelio: el proceso de recibo existe solo aquí, el ERP no
interviene. Los eventos sobre las facturas que el emisor emite **quedan fuera**:
enterarse de los eventos de sus clientes, la aceptación tácita (034) y el
bloqueo de notas sobre facturas aceptadas (decidido 2026-10-06).

| Código | Evento | Lo emite | Se lo dirige a | Plazo (regla DIAN) |
|---|---|---|---|---|
| 030 | Acuse de recibo | Adquiriente | Facturador | No antes de la fecha de la factura (DC24a) |
| 032 | Recibo del bien o prestación del servicio | Adquiriente | Facturador | No antes del 030 (DC24b) |
| 033 | Aceptación expresa | Adquiriente | Facturador | Dentro de 3 días hábiles del 032 (DC24c) |
| 031 | Reclamo | Adquiriente | Facturador | Excluye al 033. Plazo: 3 días hábiles por el Código de Comercio; el anexo RADIAN no trae regla propia ⚠ |

El 034 (aceptación tácita) lo emite el facturador, así que lo emite el proveedor
y no nos toca.

- El 030 y el 032 llevan la **persona** que recibe (documento, nombres, cargo
  y área). El 031 lleva el concepto (`Concepto de Reclamo.gc`) en
  `cbc:ResponseCode/@listID`.
- La DIAN rechaza un evento repetido y uno incoherente con los anteriores.
- Con aceptación (033 o 034), el proveedor ya no puede emitir notas crédito ni
  débito sobre esa factura.
- El anexo dice que estos eventos son para facturas **a crédito** que se
  quieren usar como título valor, y la DIAN lo exige: un 030 sobre una factura
  de contado se rechazó en producción con la regla LGC62 («La factura
  referenciada no es de tipo crédito, PaymentMeansID=2», 2026-10-09). Los
  eventos de título valor (035–051) **quedan fuera de alcance**.
- Las reglas campo a campo de los eventos (`AAxx`) no están en este anexo sino
  en el **Anexo Técnico FE 1.9**, que no tenemos ⚠. Con los ejemplos y el
  encabezado común alcanza para construirlos; los rechazos en habilitación
  dirán lo que falte.

### Técnica (confirmada en el anexo)

- **XML**: el encabezado es `CustomizationID` 1,
  `ProfileID` «DIAN 2.1: ApplicationResponse de la Factura Electrónica de
  Venta», `ProfileExecutionID` y `UUID/@schemeID` según el ambiente. El
  `cbc:ID` es un consecutivo propio (sin resolución) que no se repite por tipo
  de evento. Después vienen `SenderParty`, `ReceiverParty` y
  `DocumentResponse`, con la referencia a la factura (número, CUFE y tipo 01).
  `DianExtensions` como en la factura, pero sin `InvoiceControl`. Firma
  XAdES-EPES de siempre.
- **CUDE**: `SHA-384(Num_DE + Fec_Emi + Hor_Emi + NitFE + DocAdq + ResponseCode
  + ID factura + DocumentTypeCode + PIN)`. El vector del anexo está comprobado
  (en `anexo-radian.md`). El `SoftwareSecurityCode` es el de la factura.
- **WS**: el mismo endpoint y el mismo sobre que la factura.
  `SendEventUpdateStatus(contentFile)` es síncrono, recibe un ZIP con un solo
  `ApplicationResponse` y responde como `SendBillSync`.
  `GetStatusEvent(trackId=CUFE)` devuelve los eventos de la factura: sirve
  para conciliar lo que tenemos con lo que registró la DIAN.
- **Entrega a la contraparte**: por correo, con el asunto
  `Evento;<factura>;<NIT>;<nombre>;<número evento>;<código>;<línea opcional>`
  y un ZIP de máximo 2 MB con el `AttachedDocument` (el evento y la respuesta
  de la DIAN). nobelio no la hace: R5 se descartó (2026-10-09).
- **Software**: se envía con el `SoftwareDian` de facturación del emisor, y la
  DIAN lo exige (confirmado en producción el 2026-10-09): un 030 con un
  SoftwareID y un PIN inventados, sobre una factura de contado para que no
  pudiera registrarse, se rechazó con **AAB24b** («El identificador del
  software … no corresponde a un software autorizado para este OFE») y
  **AAD06** (el CUDE no cuadra: la DIAN lo recalcula con el PIN registrado).
  Con el software real del emisor solo salió LGC62, así que no hay una
  habilitación aparte para eventos. Sin cargo ni área de la persona que
  recibe, la DIAN notifica **AAH17** y **AAH18**, sin rechazar.

### Lo que hay y lo que falta

| Pieza | Estado |
|---|---|
| Firma XAdES, sobre WS-Security, ZIP, `SoftwareSecurityCode` | Hay. Se reusan |
| XSD de `ApplicationResponse` y ejemplos 030–033 | Hay |
| CUDE del evento | Hecho (R2): `calcular_cude_evento`, probado con el vector del anexo |
| XML del evento (`ApplicationResponse`) | Hecho (R2): `ConstructorEvento`, firmado y validado contra el XSD |
| `AttachedDocument` | Hay el de las facturas. Hay que adaptarlo al evento |
| Catálogo de eventos | Hecho (R1): `EventoRadian`, transcrito de los ejemplos, porque ninguna lista `.gc` trae los 030–033 vigentes |
| Conceptos de reclamo | Hecho (R1): `ConceptoReclamo` |
| `SendEventUpdateStatus` / `GetStatusEvent` | Hecho (R3): `enviar_evento` y `consultar_eventos` en `soap.py`, sin probar aún contra la DIAN |
| Días hábiles con festivos de Colombia | Hecho (R1): catálogo `Festivo` y `calendario.py` |

### Pasos

En orden: cada paso se cierra (código, tests, despliegue en pruebas) antes de
empezar el siguiente.

- **R1. Catálogos** ✅ (2026-10-06): `EventoRadian` (030–033, id = código),
  `ConceptoReclamo` (lista oficial, id = código) y `Festivo` (propio: código =
  fecha, id = `AAAAMMDD`, 2026 y 2027) en `apps/catalogos`, cargados por
  `cargar_catalogos` (migración `0002`). Los dos primeros se publican en
  `/api/catalogos/evento-radian/` y `/api/catalogos/concepto-reclamo/`.
  `apps/catalogos/calendario.py` tiene `es_habil(fecha)` y
  `sumar_dias_habiles(desde, n)`. Si falta el año de festivos que un plazo
  recorre, lanza `FestivosNoCargados` en vez de contar mal. **Mantenimiento:**
  cargar los festivos del año siguiente antes del 1 de enero
  (`datos/listas/calendario/README.md`).
- **R2. Generación** ✅ (2026-10-06): `ConstructorEvento` en
  `apps/dian/ubl/evento.py`. No parte de un modelo: recibe un `Evento` con sus
  `Parte` (quien lo emite y el proveedor) y la `Persona` que recibe (030 y
  032). Valida que el código sea 030–033, que el 030 y el 032 traigan la
  persona y que el 031 traiga el concepto.
  - `calcular_cude_evento` en `identificadores.py`, con el vector del anexo.
  - Se firma con el `FirmadorXAdES` de siempre y valida contra el XSD.
  - La estructura es la del ejemplo oficial 030, elemento por elemento, salvo
    una diferencia: el DV (`@schemeID`) solo se emite en identificaciones NIT,
    no en cédulas. Los ejemplos ponen `4` de relleno en casi todas, también en
    NIT donde no cuadra. ⚠ Confirmarlo en habilitación (R3).
  - Tests en `apps/dian/tests_evento.py`.
- **R3. WS** (en curso): `enviar_evento` (`SendEventUpdateStatus`) y
  `consultar_eventos` (`GetStatusEvent`) en `soap.py`, con tests del sobre ✅
  (2026-10-09, `apps/dian/tests_soap.py`, `EventosRadianTests`).
  - `enviar_evento` manda solo `contentFile` y lee la respuesta como
    `SendBillSync` (`RespuestaDian`, el CUDE en `track_id`).
  - `consultar_eventos(cufe)` devuelve `RespuestaEventos`: la respuesta y los
    eventos (`codigo`, `descripcion`) de los `cac:DocumentResponse` del
    ApplicationResponse. ⚠ Sin ejemplo oficial de esa respuesta: confirmar con
    la primera consulta real.
  - Prueba real: en **producción**, un 030 sobre una factura de proveedor ya
    recibida (decidido 2026-10-09; el acuse es legítimo, pero queda en RADIAN
    y no se deshace). Se hace con la API de R4 (`POST .../evento/`), y la
    consulta con el comando `consultar_eventos --id <uuid>`
    (`apps/recepcion/management/commands/`), que no guarda nada en la base y
    deja la respuesta cruda de `GetStatusEvent` en `capturas/eventos/`.
  - Por la API (2026-11-26), solo lectura y sin guardar nada:
    `GET /api/recepcion/documento/{id}/eventos-radian/` (la factura recibida) y
    `GET /api/documentos/documento/{id}/eventos-radian/` (la emitida: lo que
    hizo el adquiriente). Las dos usan `servicios.consultar_eventos_radian` y
    devuelven la respuesta de la DIAN más `eventos` (`codigo`, `descripcion`).
    Hubo un comando `probar_evento` que mandaba el 030 con un número a mano;
    se quitó porque chocaba con la numeración de R4.
  - Primer 030 real (2026-10-09): rechazado por LGC62, factura de contado
    (de ahí la regla de solo facturas a crédito). Software: confirmado que
    hace falta el del emisor y que no hay habilitación aparte (ver «Técnica»).
  - En producción ya hay eventos registrados: el 030 `ACR1` del emisor 14 y,
    tras el cambio de prefijo, sus 032 reenviados (2026-12-06, todos
    registrados). Quedan por confirmar los ⚠ (forma de `GetStatusEvent`, el DV).
- **R4. Eventos del adquiriente** ✅ (2026-10-09, sin probar aún contra la
  DIAN): modelo `Evento` (`rec_evento`, FK a `rec_documento`) y servicio
  `apps/recepcion/eventos.py`. Tests en `apps/recepcion/tests_eventos.py`.
  - `solicitar` valida antes de ir a la DIAN: solo facturas de venta **a
    crédito** (`forma_pago` 2; una de contado responde 400) con
    `verificacion_estado = valido`; orden 030 → 032 → 033 o 031; el 033 y el
    031 se excluyen; los dos van dentro de 3 días hábiles del 032 (fecha de
    su firma); un evento no se repite si está pendiente, registrado o en
    error (uno rechazado sí se puede volver a pedir, con otro número). Crea
    el evento `pendiente` y lo envía.
  - **Envío síncrono en la API** (2026-12-06): `POST .../evento/` envía en la
    misma petición y responde con el evento ya `registrado`, `rechazado` o en
    `error`. La DIAN responde en la misma llamada (`SendEventUpdateStatus` es
    síncrono), y con la cola el usuario veía `pendiente` y no podía pedir el
    siguiente evento, que exige el anterior registrado. El envío va después de
    confirmar la transacción, fuera del candado del emisor. Puede tardar lo que
    tarde la DIAN, hasta 20 s (`eventos.TIMEOUT_DIAN`, menos que los 60 s del
    cliente SOAP en la emisión, para no retener un worker de gunicorn); si se
    pasa, el evento queda en `error` y se reenvía con `enviar/`. El acuse automático sigue por la cola (`enviar_evento`, cola
    `recepcion`): nadie espera su respuesta. Las dos rutas y el reenvío pasan
    por `eventos.enviar_o_marcar`.
  - **Aceptar de una vez** (2026-12-06): `POST /api/recepcion/documento/<id>/aceptar/`
    con `{"persona": {...}}` (`eventos.aceptar`). Envía lo que falte de
    030 → 032 → 033, uno tras otro y síncrono, con la misma persona en el 030
    y el 032. Se salta los ya registrados y se detiene en el primero que no
    quede registrado. Responde 200 con `completa`, `eventos` (los enviados en
    esta llamada) y `detalle` (dónde se detuvo). 400 si se detuvo sin enviar
    ninguno (factura que no admite eventos, reclamo, uno previo pendiente o en
    error, plazo vencido). Solo aceptación: el reclamo (031) va aparte, con
    `evento/` (decidido 2026-12-06).
  - Numeración: consecutivo por emisor y tipo, con prefijo `REDEDOCACR` (030),
    `REDEDOCREC` (031), `REDEDOCRBS` (032) y `REDEDOCACE` (033). Hasta el
    2026-12-04 eran `ACR`, `REC`, `RBS` y `ACE`, sin `REDEDOC`: en producción
    el emisor 14 ya había numerado `RBS1`… en 2022 con otro software y la
    DIAN rechazó los 032 con la regla 90 («Documento procesado
    anteriormente»), devolviendo su ApplicationResponse de 2022. El `cbc:ID`
    no se repite en toda la historia del emisor; `REDEDOC` lo aparta de lo que
    haya numerado antes. Sin guion bajo: el anexo no dice si lo admite. El
    contador sigue donde iba (el siguiente 032 del emisor 14 era `REDEDOCRBS5`).
    Confirmado el 2026-12-06: reenviados con el prefijo nuevo, los 032 del
    emisor 14 quedaron registrados. Sale de un contador propio
    (`ConsecutivoEvento`, `rec_consecutivo_evento`, migración
    `recepcion/0009`, que lo inicializa con el máximo de los eventos que ya
    había), no del máximo de `rec_evento`: así un rechazado eliminado no
    devuelve su número. Bajo candado del emisor, para que dos peticiones no
    saquen el mismo.
  - `enviar` genera el XML (fecha, hora y CUDE del momento), lo firma, lo
    manda y guarda la respuesta: `registrado` o `rechazado` (o `error` si la
    DIAN responde StatusCode 500: falló ella y puede o no haberlo
    registrado; antes se guardaba como `rechazado`, le pasó a `RBS1`), y en B2 el XML
    firmado y el ApplicationResponse de la DIAN. Al registrarse, actualiza
    `Documento.radian_estado` (`sin_eventos`, `acuse`, `recibo`, `aceptada`,
    `reclamada`).
  - Ambiente bloqueado (2026-10-17): fuera de `ENV=prod` no se piden
    eventos sobre facturas de producción (`apps/nucleo/entorno.py`). `solicitar`
    responde 400 antes de crear el evento, así que no gasta número. Si uno ya
    creado llega al envío bloqueado, `enviar` lo deja en `error` con el motivo
    y no lo genera ni lo envía. Antes se quedaba en `pendiente` sin explicación:
    le pasó a `ACR2` en desarrollo, que se marcó `rechazado` a mano.
  - Sin reintentos automáticos: si la DIAN no responde, puede que sí lo haya
    registrado. Queda en `error` y se reenvía con
    `POST /api/recepcion/evento/<id>/enviar/`, con el mismo XML y CUDE. ⚠ Si
    la DIAN ya lo tenía, lo rechazará como repetido; conciliar con
    `GetStatusEvent` queda para cuando se conozca su respuesta.
  - Acuse automático: al verificarse una factura como válida
    (`verificacion.verificar`), si el emisor tiene `acuse_automatico`
    encendido (apagado por defecto) y la persona que recibe configurada. Lo
    que lo impida queda en el log y la factura sigue su camino.
  - Emisor: `acuse_automatico` y la persona que recibe
    (`recibe_tipo_identificacion`, `recibe_numero_identificacion`,
    `recibe_nombres`, `recibe_apellidos`, `recibe_cargo`, `recibe_area`),
    actualizables por `PATCH /api/emisores/emisor/<id>/`. La persona va
    completa o no va. **Solo la usa el acuse automático** (decidido
    2026-10-19): en `POST .../evento/` la `persona` es obligatoria en el 030
    y el 032 (400 si falta) y no se toma la del emisor.
  - El documento guarda ahora el tipo de identificación y de organización del
    proveedor (`proveedor_tipo_identificacion`, `proveedor_tipo_organizacion`),
    que el evento repite en el `ReceiverParty`. Los documentos de antes los
    tienen vacíos y salen como NIT y persona jurídica.
  - API: `POST /api/recepcion/documento/<id>/evento/` (`{codigo, persona
    (030 y 032), concepto_reclamo (031)}`, 201 con el evento ya enviado o 400 con el motivo);
    `GET /api/recepcion/evento/` (filtros `documento`, `emisor`, `estado`,
    `codigo`), `enviar/`, `xml/` y `respuesta/`; `?radian_estado=` en los
    documentos.
  - El documento guarda la forma de pago (`forma_pago`, FK al catálogo, de
    `cac:PaymentMeans/cbc:ID`; migración `recepcion/0008`). Los documentos de
    antes la tienen vacía: se lee de su XML en B2 la primera vez que se pide
    un evento, y se guarda. Si no se puede saber, el evento sigue y decide la
    DIAN. Una factura de contado tampoco saca acuse automático.
  - El borrado forzado del correo (`eliminar-admin/`) se lleva sus eventos y
    los archivos de B2; en RADIAN siguen registrados.
  - `DELETE /api/recepcion/evento/<id>/` (2026-10-09) elimina un evento
    **rechazado** y sus archivos en B2 (`eventos.eliminar`); los demás
    estados responden 400. Con él se van el motivo y la respuesta de la DIAN.
    Su número no se vuelve a usar. Sirve, por ejemplo, para dejar sin eventos
    una factura de contado y poder eliminarla.
  - `DELETE /api/recepcion/documento/<id>/` (2026-10-09) elimina un documento
    **sin ningún evento** (en cualquier estado; con alguno, 400) y sus
    adjuntos en B2 (`adjuntos.eliminar_documento`). El correo se queda con
    su MIME y sus demás adjuntos; una carga manual que se queda sin
    documentos se elimina con él. Un correo ya procesado no se reprocesa
    (`reprocesar_correos` solo toma pendientes, en error o de empresa
    desconocida), así que el documento no vuelve solo; se puede recargar a
    mano con `cargar/`. Tests en `apps/recepcion/tests_eventos.py`.
- **R5. Notificación al proveedor** ❌ descartado (2026-10-09): nobelio no le
  manda al proveedor el `AttachedDocument` del evento por correo. El evento
  queda registrado en RADIAN, donde el proveedor lo consulta.

## Decisiones

| Tema | Decisión |
|---|---|
| Nombres de tablas | `rec_correo`, `rec_documento`, `rec_adjunto` y `rec_evento` (modelos `Correo`, `Documento`, `Adjunto` y `Evento`) |
| Integración con el ERP | Ninguna: el recibo vive solo en nobelio. Se descartaron el webhook `documento_recibido` (`rec_aviso`) y el `evento_radian` (decidido 2026-10-06) |
| `rec_documento` aparte de `doc_documento` | Los roles están invertidos (allá el emisor factura, aquí recibe) y las acciones de emisión no aplican. Se reusan los catálogos `DocumentoTipo` y `Moneda` |
| Emisor del documento | El del NIT receptor del XML, no el del buzón |
| Archivos | Todos en `rec_adjunto` (también el XML y el PDF del documento), con `correo` siempre y `documento` opcional. Se descartó una tabla de archivos genérica (`arc_archivo`) |
| Adjuntos guardados | Los archivos finales, no los ZIP que los envolvían. Sin deduplicar por hash |
| Tests | `django.test.TestCase` con `manage.py test`, como el resto. Sin pytest |
| Idempotencia del endpoint | SHA-256 del body. `X-Raw-Key` no sirve porque cambia en cada entrega |
| Eliminar un evento | Solo los rechazados, que no existen en RADIAN. Su número no se reutiliza (2026-10-09) |
| Eliminar un documento | Solo sin eventos RADIAN, en ningún estado: uno registrado está en RADIAN y uno rechazado guarda la respuesta de la DIAN. El correo se queda (2026-10-09) |
| CUFE repetido | Se ignora: CUFE único en `rec_documento` y, si ya existe, no se crea nada ni se marca (decidido 2026-10-03) |
| Carpeta en R2 | Fecha en UTC (`AAAA-MM-DD/<uuid>.eml`): un correo después de las 19:00 de Colombia cae en la del día siguiente. Solo organiza; la fecha que cuenta es `recibido_en` |
| Numeración de eventos RADIAN | Consecutivo en nobelio por emisor y tipo de evento, con prefijo por código: `ACR`, `REC`, `RBS`, `ACE` (decidido 2026-10-06); desde el 2026-12-04 con `REDEDOC` delante (`REDEDOCACR`…) por choque con numeración anterior del emisor |
| Notificación del evento al proveedor | No se hace: R5 descartado. El evento vale con el registro en RADIAN (2026-10-09) |
| Reenvío de eventos | Sin reintentos automáticos: un evento sin respuesta queda en `error` y se reenvía a mano con el mismo XML (2026-10-09) |
| Eventos sobre facturas no verificadas | No: la DIAN tiene que tener la factura como válida (`verificacion_estado`) antes de cualquier evento (2026-10-09) |
| Recepción terminada | `estado_recepcion` en `True` para las facturas de contado al verificarse como válidas. Las facturas a crédito, al registrarse el 033 o el 031: con el reclamo también, porque no cabe otro evento; lo comercial lo dice `radian_estado = reclamada` (decidido 2026-10-17) |
| Acuse (030) | Automático al verificarse la factura como válida, si el emisor lo enciende: apagado por defecto (decidido 2026-10-09) |
| Persona que recibe (030/032) | Un valor por defecto en el emisor que la petición puede reemplazar |
| Alcance RADIAN | Solo como adquiriente (030–033 sobre `rec_documento`), operado desde nobelio, sin ERP ni webhook. Nada sobre las facturas emitidas: ni 034, ni consulta de eventos de los clientes, ni bloqueo de notas (decidido 2026-10-06) |
| Tabla de eventos RADIAN | `rec_evento`, con FK a `rec_documento`. `doc_documento_evento` no tiene nada que ver: es la bitácora de estados de la emisión ante la DIAN |
| Festivos | Catálogo propio (`Festivo`), mantenido a mano cada año. Se descartó la librería `holidays` |
| Facturas con eventos | Solo facturas 01 **a crédito**: la DIAN rechaza las de contado (LGC62, confirmado en producción el 2026-10-09). Antes era cualquier factura 01, a la espera de lo que dijera la DIAN |
| MIME crudo | En R2 (vinculación nativa del Worker), no en B2. Se evaluó B2 vía API S3 desde el Worker y se descartó (2026-10-03) |
| Token | Obligatorio y falla cerrado. La primera versión fue abierta, a propósito, para probar el flujo |
| Asociación con la empresa | El buzón es el NIT del emisor sin DV (`901192048@recepcion.rededoc.co`). Se asocia en el endpoint; sin campo ni tabla aparte |

## Montaje en Cloudflare

Paso a paso para dejar funcionando un buzón `<nit>@recepcion.<dominio>`. Los
ejemplos son de pruebas (`rededoc.uk`); en producción cambia el dominio por
`rededoc.co` y usa los nombres de la columna de producción:

| | Pruebas | Producción |
|---|---|---|
| Zona | `rededoc.uk` | `rededoc.co` |
| Bucket R2 | `nobelio-inbound-raw` | `nobelio-inbound-raw-produccion` |
| Worker | `nobelio-recepcion` | `nobelio-recepcion-produccion` |
| `NOBELIO_URL` | `https://api.rededoc.uk/recepcion/inbound` | `https://api.rededoc.co/recepcion/inbound` |

Todo se hace a mano en el dashboard de Cloudflare (dash.cloudflare.com). El
código del Worker está en `cloudflare/recepcion/worker.js`: es la fuente de
verdad, y lo que se pega en el editor del dashboard sale de ahí. Si se cambia
en el dashboard, se copia de vuelta al repo.

> El Worker de pruebas se creó en su momento desde el dashboard, y
> `worker.js` se reconstruyó después a partir de este contrato. Antes de pegarlo
> en pruebas, compáralo con el código desplegado (paso 4.2): pegarlo lo
> reemplaza.

### 1. Servidor: `.env` y nginx

Ya descrito en `docs/despliegue.md`; en resumen:

1. Genera el token:
   `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. En `/opt/nobelio/.env`: `INBOUND_TOKEN` con ese valor y las `R2_*`
   (paso 3 de aquí).
3. El bloque `location = /recepcion/inbound` de nginx, con
   `client_max_body_size 30M`.
4. Reinicia gunicorn y el worker de Celery, que debe escuchar la cola
   `recepcion`.

Comprueba que responde, sin token: `curl -i -X POST
https://api.rededoc.uk/recepcion/inbound` → `401`.

### 2. Bucket R2

*R2 Object Storage* → *Create bucket* → `nobelio-inbound-raw`, ubicación
automática, clase *Standard*. Sin acceso público.

### 3. Token de API de R2 (para nobelio)

Es con lo que el worker de Celery descarga el MIME. *R2* → *Manage R2 API
Tokens* → *Create API token*:

- Permisos: *Object Read & Write*.
- Alcance: solo el bucket del paso 2.

Copia al `.env` del servidor:

```
R2_ACCOUNT_ID=<Account ID, en la portada de R2>
R2_ACCESS_KEY_ID=<Access Key ID>
R2_SECRET_ACCESS_KEY=<Secret Access Key>
R2_BUCKET=nobelio-inbound-raw
```

El secreto solo se muestra una vez.

### 4. Desplegar el Worker

A mano, en el dashboard. Los nombres de los botones pueden variar un poco
según la versión del dashboard; el orden es el mismo.

**4.1. Crear el Worker** (si ya existe, como en pruebas, salta al 4.2):

1. Menú izquierdo → *Workers & Pages* → *Create* (o *Create application*).
2. Pestaña *Workers* → *Start with Hello World!* (la plantilla vacía).
3. *Worker name*: `nobelio-recepcion` (producción:
   `nobelio-recepcion-produccion`).
4. *Deploy*. Queda publicado con el "Hello World"; se reemplaza en el 4.2.

**4.2. Pegar el código:**

1. En el Worker → *Edit code* (arriba a la derecha).
2. Si el Worker ya existía, copia primero lo que hay en el editor y compáralo
   con `cloudflare/recepcion/worker.js`. Si difieren en algo que no sea forma,
   detente y revísalo antes de seguir.
3. Selecciona todo el contenido de `worker.js` (el archivo del editor suele
   llamarse `worker.js` o `index.js`; da igual) y reemplázalo por el del repo.
4. *Deploy* (botón azul, arriba a la derecha) y confirma.

Todavía no funciona: faltan la vinculación, la variable y el secreto. Si llega
un correo en este punto, el Worker falla y el log lo muestra.

**4.3. Vinculación con R2 (`RAW`):**

1. Vuelve al Worker → pestaña *Settings* → *Bindings* → *Add*.
2. Tipo *R2 bucket*.
3. *Variable name*: `RAW` (exactamente así, en mayúsculas, y sin `env.`
   delante: el `env.` lo pone el código). Con otro nombre, el Worker falla con
   `Cannot read properties of undefined (reading 'put')`.
4. *R2 bucket*: `nobelio-inbound-raw` (producción:
   `nobelio-inbound-raw-produccion`).
5. *Deploy* / *Save*.

**4.4. Variable `NOBELIO_URL`:**

1. *Settings* → *Variables and Secrets* → *Add*.
2. *Type*: *Text*.
3. *Variable name*: `NOBELIO_URL`.
4. *Value*: `https://api.rededoc.uk/recepcion/inbound` (producción:
   `https://api.rededoc.co/recepcion/inbound`). Sin barra final: con barra,
   Django responde 404.
5. *Deploy* / *Save*.

**4.5. Secreto `INBOUND_TOKEN`:**

1. *Settings* → *Variables and Secrets* → *Add*.
2. *Type*: *Secret* (no *Text*: el secreto no se vuelve a mostrar ni queda
   en texto plano en el dashboard).
3. *Variable name*: `INBOUND_TOKEN`.
4. *Value*: el mismo token del paso 1, idéntico al de `/opt/nobelio/.env`.
   Pégalo sin espacios ni salto de línea al final.
5. *Deploy* / *Save*.

**4.6. Comprobar la configuración.** En *Settings* deben verse:

| Sección | Nombre | Tipo | Valor |
|---|---|---|---|
| *Bindings* | `RAW` | R2 bucket | el bucket del paso 2 |
| *Variables and Secrets* | `NOBELIO_URL` | Text | la URL de `/recepcion/inbound` |
| *Variables and Secrets* | `INBOUND_TOKEN` | Secret | *(oculto)* |

Y en *Deployments*, la última versión con la fecha de hoy. Cada cambio en
*Settings* crea una versión nueva; no hace falta volver a pegar el código.

**Cambiar el token después**: *Settings* → *Variables and Secrets* →
`INBOUND_TOKEN` → *Edit* → nuevo valor → *Deploy*. Cambia también el `.env`
y reinicia gunicorn; mientras uno y otro no coincidan, los correos fallan con
`401` (el MIME queda en R2).

### 5. Email Routing en la zona

En la zona (`rededoc.uk`) → *Email* → *Email Routing*:

1. **Activarlo** (*Get started* / *Enable Email Routing*). Cloudflare propone
   los registros MX y el TXT de SPF del dominio raíz; acéptalos. Si la zona ya
   recibe correo en otro proveedor, no los aceptes en el raíz: basta con el
   subdominio del punto 2.
2. **Subdominio**: *Settings* → *Subdomains* → *Add subdomain* → `recepcion`.
   Agrega los MX (`route1/2/3.mx.cloudflare.net`) y el SPF de
   `recepcion.rededoc.uk`. Verifica en *DNS* que existan.
3. **Regla catch-all**: *Routing rules* → *Catch-all address* → *Edit*:
   acción *Send to a Worker*, destino `nobelio-recepcion`, y actívala.

No hace falta verificar direcciones de destino: el Worker es el destino.

### 6. Verificar de punta a punta

1. Abre los logs en vivo del Worker: *Workers & Pages* → el Worker → *Logs*
   (o *Observability*) → *Begin log stream* / *Live*.
2. Desde cualquier buzón (Gmail sirve), manda un correo con una factura
   adjunta a `<nit de un emisor registrado>@recepcion.rededoc.uk`.
3. En los logs debe salir `recepcion.ok 201 to=... key=AAAA-MM-DD/<uuid>.eml`.
4. En R2, el objeto con esa clave.
5. En nobelio, `GET /api/recepcion/correo/` lo lista, primero `pendiente` y,
   cuando el worker de Celery lo procesa, con sus adjuntos y documentos.

| Síntoma | Causa |
|---|---|
| El correo rebota al remitente | Falta el MX del subdominio o la regla catch-all está apagada |
| `recepcion.fallo ... 401` | `INBOUND_TOKEN` distinto en el Worker y en el `.env` (o vacío en el `.env`) |
| `recepcion.fallo ... 413` | nginx sin el bloque de `/recepcion/inbound` (corta en 1 MB) |
| `recepcion.fallo ... 5xx` o error de red, tras 3 reintentos | nobelio caído; el MIME quedó en R2 (ver abajo) |
| El correo queda `pendiente` | Worker de Celery sin la cola `recepcion`, o sin las `R2_*` |

Si nobelio no registró un correo, el MIME sigue en R2 con la clave del log:
descárgalo (*R2* → bucket → objeto → *Download*) y publícalo con el `curl`
de la sección siguiente, poniendo esa clave en `X-Raw-Key` y el destinatario
original en `X-Envelope-To`.

## Probar el endpoint

Local (`manage.py runserver`, con `INBOUND_TOKEN` en el `.env`):

```bash
curl -i -X POST http://localhost:8000/recepcion/inbound \
  -H "Authorization: Bearer $INBOUND_TOKEN" \
  -H "Content-Type: message/rfc822" \
  -H "X-Envelope-To: 901192048@recepcion.rededoc.uk" \
  -H "X-Envelope-From: facturas@proveedor.test" \
  -H "X-Raw-Key: 2026-10-02/prueba.eml" \
  --data-binary @correo.eml
```

La primera vez responde `201 {"id": n, "estado": "pendiente"}` y la misma
petición repetida, `200` con el mismo id. En pruebas es la misma petición
contra `https://api.rededoc.uk/recepcion/inbound`.

```bash
python manage.py test apps.recepcion
```
