# Checklist: del alta a la emisión de un documento

Pasos en orden de dependencia para dejar un emisor listo y emitir su primer
documento electrónico ante la DIAN. Cada paso indica el endpoint y lo que no
puede faltar. Las rutas cuelgan de `/api/`.

> Autenticación: el **frontend** usa la sesión en cookie `httpOnly`
> (`Cookie: access_token=<jwt>`, que escribe el login; con `credentials:
> "include"` porque va a otro dominio); el **ERP** usa API Key
> (`Authorization: Api-Key <prefijo>.<secreto>`).
> **No existe `Authorization: Bearer`**: `JWTAuthentication` de simplejwt no
> está en la lista y un cliente escrito contra esa suposición recibe 401.
> Ver [docs/autenticacion.md](autenticacion.md).
>
> Errores: todas las respuestas 4xx/5xx tienen el mismo cuerpo
> `{"detail": "<mensaje>", "errores": [{"codigo": "<código>", "mensaje": "<msg>"}]}`.
> La lista nunca va vacía y el cliente decide por `codigo`. Cuando el error es de
> un campo, su ruta va delante del mensaje
> (`detalles[0].impuestos[0].tributo: Este campo es obligatorio.`). Lo normaliza
> `apps.nucleo.api.exception_handler`.

---

## 0. Prerrequisitos del sistema (una sola vez)

- [ ] **Catálogos DIAN cargados**: `python manage.py cargar_catalogos`
      (tipos de identificación, organización, tributos, países, municipios, …).
- [ ] **Backblaze B2 configurado** (`B2_*` en `.env`): obligatorio para subir
      certificados; el `.p12` se guarda siempre en B2, nunca en disco.
- [ ] **Entorno** definido (`ENV`: `dev`, `test` o `prod`). El ambiente DIAN (`2` habilitación / `1` producción) lo manda cada documento en su campo `ambiente`; fuera de `ENV=prod` solo se admite `2`.
- [ ] **Usuario staff** inicial para poder crear usuarios y llaves.

## 1. Cuenta (opcional)

- [ ] *(opcional, solo staff)* `POST /api/emisores/cuenta/` con `{"nombre": "RedDoc ERP"}`
      → agrupador de emisores (p. ej. el ERP que los integra). Solo `id` y `nombre`;
      no da acceso a nada. Una cuenta con emisores no se puede borrar (400).

## 2. Usuario y acceso

- [ ] `POST /api/seguridad/usuario/` (solo staff) → usuario por **email**.
- [ ] `POST /api/seguridad/token/` con email + contraseña → obtiene `access`/`refresh` (JWT).
- [ ] *(ERP, opcional)* `POST /api/seguridad/llave-api/` → credencial API Key para el ERP.

## 3. Emisor (OFE)

- [ ] *(opcional)* `GET /api/emisores/emisor/validar-nit/?nit=<NIT>` → consulta el RUES
      y autocompleta datos. El alta **no** lo exige: es ayuda para el formulario.
- [ ] `POST /api/emisores/emisor/` → crea el emisor a nombre de quien hace la petición
      (razón social, NIT + DV, tipo de organización, ubicación, responsabilidades, correo).
  - `pais`, `departamento` y `municipio` **obligatorios y por `id`** del catálogo, como
    enteros; el código DANE/ISO o el id como texto responden 400. El municipio tiene
    que ser del departamento enviado.
  - `responsabilidades` sigue por **código** (`["O-13"]`).
  - `correo` **obligatorio** y válido.
  - `cuenta` opcional (id de `/api/emisores/cuenta/` o `null`).
  - **Tipos estrictos**: cada valor con su tipo JSON (enteros como número, textos como
    texto, booleanos como `true`/`false`); si no, 400 con código `tipo_invalido` en
    cada campo, antes que cualquier otro error. Aplica también al PATCH.
  - **Edición** solo por `PATCH` (PUT responde 405) y solo de `razon_social`,
    `tipo_organizacion`, `direccion`, `pais`, `departamento`, `municipio` y `correo`.
    Cualquier otro campo responde 400 con código `campo_no_actualizable`: el resto
    (NIT, `referencia_externa`, `cuenta`, teléfono, ambientes…) se fija en el alta.
  - **Borrado** (`DELETE /api/emisores/emisor/{id}/`) solo de un emisor vacío: si tiene
    software, certificado, resoluciones, documentos emitidos o recibidos, nóminas,
    empleados, eventos o adjuntos de recepción responde 400 diciendo qué tiene.

## 4. Certificado digital

Va **antes** que el software: es lo que firma la consulta de numeración y los
documentos, así que sin él los pasos 5 a 7 no arrancan. Registrar un software
sin certificado cargado y vigente responde 400.

- [ ] `POST /api/emisores/certificado/cargar/` (multipart: `emisor`, `archivo` .p12/.pfx, `clave`).
  - Se **valida** antes de guardar: integridad + clave, llave RSA ≥ 2048, vigencia,
    y que el **NIT del certificado coincida** con el del emisor.
  - `vigente_desde`/`vigente_hasta` se autocompletan del propio certificado.
  - Se guarda en **B2** (`<id_emisor>/certificados/<uuid>.p12`, con la extensión
    del archivo subido: el nombre lo pone el sistema, no el archivo). Si el
    guardado falla después de subirlo, el `.p12` se borra del bucket. **Uno por emisor**, y lo
    impone la base (`Certificado.emisor` es `OneToOne`): ya no hay histórico ni
    bandera `activo`.
- [ ] *(para renovar)* `DELETE /api/emisores/certificado/{id}/` y volver a cargar,
      en ese orden. Con uno ya cargado, `cargar/` responde 400 diciendo cuál
      borrar: renovar son dos pasos explícitos, no un reemplazo silencioso.
  - **La baja borra también el `.p12` de B2.** Si el bucket falla, la fila vuelve
    (502) para poder reintentar. Ten a mano el archivo nuevo antes de borrar:
    entre el `DELETE` y el `cargar/` el emisor no puede emitir.
  - El emisor lleva el resumen: `certificado_activo` (si hay `.p12` cargado) y
    `certificado_vence`. Son de **solo lectura** y los reescribe el propio
    certificado al cargarse y al borrarse. `certificado_activo` no dice que esté
    vigente —eso se responde con `certificado_vence`—.

## 5. Software DIAN

- [ ] `POST /api/emisores/software/` con `emisor`, `tipo`, `identificador` y `pin`
      (más `test_set_id` si se va a correr el Set de Pruebas) → registra el software
      **y deja montado el resto de la habilitación** (ver abajo).
  - Antes de registrar nada comprueba que el emisor exista y que tenga su
    **certificado cargado y no vencido** (paso 4). Si no, responde 400.
  - Los tres datos los entrega la DIAN al aprobar el software. El `test_set_id`
    es opcional en el modelo —un software ya en producción no tiene set de
    pruebas—, pero sin él no se puede emitir el Set de Pruebas después.
  - **Uno por emisor y operación**, y lo impone un índice único
    `(emisor, tipo)`. Las tres conviven —la DIAN habilita facturación, nómina y
    documento equivalente por separado, cada una con su SoftwareID y su PIN—;
    lo que no cabe es un segundo del mismo tipo. Ya no hay campo `activo`.
  - **Cambiar de software es actualizar el que hay** (`PATCH
    /api/emisores/software/{id}/`), no registrar otro: un `POST` repetido del
    mismo tipo responde 400 con la ruta del existente.
  - **Qué admite la actualización:** el `emisor` y el `tipo` no cambian nunca
    (400 si llegan con otro valor), y con el Set de Pruebas aceptado el software
    ya no se puede modificar. `set_pruebas_aceptado` es de solo lectura: lo
    marca el backend cuando la DIAN acepta el set.
  - `modulo` (solo lectura) segmenta la habilitación para los ERP: `nomina`
    para el de nómina y `facturacion` para facturación y documento equivalente.
    Se filtra con `GET /api/emisores/software/?modulo=<facturacion|nomina>`.
  - **Al registrarlo se siembra el resto**, en la misma transacción, para que el
    alta no termine a medias:
    - la **resolución del Set de Pruebas** (`SETP` 18760000001, con su clave
      técnica) — solo en facturación y solo si el emisor está en ambiente de
      pruebas para esa operación;
    - **3 facturas de prueba en borrador**, numeradas desde el `rango_desde` de
      esa resolución, y **1 nota crédito en borrador** que anula la primera
      (concepto 2, mismo consecutivo). La nota no se puede firmar hasta que esa
      factura esté aceptada —lleva su CUFE—: antes, `emitir` responde 400.
    - Para emitirlos todos de una vez: `POST /api/emisores/software/{id}/habilitar/`
      (facturación y nómina; en nómina, primero las nóminas y después sus notas
      de ajuste). En la misma petición firma, envía y consulta hasta que
      cada documento quede aceptado o rechazado, o la DIAN dé el Set por
      aceptado. Si responde `dian_sin_respuesta` o `tiempo_agotado`, se vuelve a
      llamar y sigue donde quedó.
  - El de **nómina** no lleva resolución —numera con prefijo y consecutivo
    propios— y deja en su lugar **10 nóminas en borrador**, prefijo `NESETP`,
    **una por mes hacia atrás desde el mes en curso**. Los periodos distintos no
    son un adorno: la DIAN rechaza con la regla 90 una segunda nómina del mismo
    trabajador para el mismo periodo, así que diez del mes en curso serían nueve
    rechazos. Las **notas de ajuste** no se pueden sembrar aquí: una nota lleva
    el CUNE del documento que ajusta, y el CUNE no existe hasta emitir. Se crean
    después, con `POST /api/emisores/software/{id}/crear-nota-ajuste-prueba/`.
  - El de **documento equivalente** siembra la resolución `EPOS` (número
    `18760000001`, rango 1 a 1.000.000, tipo `20`, que se crea en el catálogo
    si falta) y **2 documentos equivalentes P.O.S. en borrador**, numerados
    desde el 1, con su bloque de caja de prueba.
  - Nada se siembra si el emisor ya está en producción para esa operación, y
    repetirlo no duplica lo que ya exista.
  - El `ProviderID` del XML **no se registra**: en software propio el proveedor
    tecnológico es el propio emisor, así que sale de su NIT (y el `schemeID`, de
    su dígito de verificación).

- [ ] *(si al Set le faltan nóminas)* `POST
      /api/emisores/software/{id}/crear-nomina-prueba/`, con
      `{"consecutivo": <n>}` opcional → una más, igual que las que siembra el
      alta. **Solo sobre un software de nómina.**
  - Sin `consecutivo`, el siguiente libre del emisor para el prefijo `NESETP`.
  - El periodo **continúa la serie hacia atrás**, para no repetir mes (regla
    90). Si hace falta otro, se ajusta en el borrador con un `PATCH`.
- [ ] *(para las notas de ajuste del Set)* `POST
      /api/emisores/software/{id}/crear-nota-ajuste-prueba/`, sin cuerpo → 11
      notas de ajuste de reemplazo en borrador. **Solo sobre un software de
      nómina.**
  - Van sobre la nómina **aceptada y sin errores** más reciente del emisor; si
    no hay ninguna, 400 y no se crea nada.
  - Toman el prefijo de esa nómina y los consecutivos siguientes libres.
- [ ] *(si al Set le faltan documentos)* `POST
      /api/emisores/resolucion/{id}/crear-documento-prueba/`, con
      `{"consecutivo": <n>}` opcional → uno más, igual que los que siembra el
      alta, sobre la resolución que se indique.
  - **El tipo lo decide la resolución**, no el cuerpo: su `tipo_factura` es el
    mismo código que el `codigo_dian` del tipo de documento, así que una de
    facturación (01) da una factura de venta, una de documento soporte (05), un
    documento soporte, y una de documento equivalente (20), un P.O.S. con la
    misma caja y cajero de prueba que deja el alta. Las numeraciones de notas (91, 92, 95) se rechazan: las
    notas heredan el número del documento que corrigen.
  - Sin `consecutivo`, toma **el siguiente libre** de esa resolución para ese
    tipo; con el rango agotado responde 400.
  - Se niega sobre una resolución inactiva, sobre un emisor que ya esté en
    producción para esa operación —gastaría un consecutivo real, y no se
    recuperan—.

> **El Set de Pruebas no se corre de principio a fin.** El alta del software
> deja el material creado (resolución y facturas en borrador), pero **firmarlo y
> enviarlo es manual**, con los endpoints de documentos (pasos 7 y 8).
>
> Mientras `SoftwareDian.set_pruebas_aceptado` sea `False` y el emisor esté en
> ambiente de pruebas para esa operación, los envíos van por `SendTestSetAsync`
> con el `test_set_id` del software; después, por `SendBillSync`.
>
> Las banderas **sí se marcan solas**: cuando la DIAN responde que el set está
> cerrado, `_marcar_habilitacion_superada` pone `set_pruebas_aceptado` y la
> `habilitado_*` de esa operación (`apps/dian/servicios.py`). Se comprueba tanto
> al enviar como al consultar, porque `SendTestSetAsync` no da veredicto: el
> "Set de prueba … se encuentra Aceptado" solo aparece al preguntar por su
> ZipKey con `GetStatusZip`.
>
> Al marcarse `set_pruebas_aceptado` (solo al pasar de `False` a `True`) sale un
> correo por Zinc al **correo del emisor** (`Emisor.correo`), con la marca
> RedEDoc: «Set de pruebas aceptado», con la operación, el software y los pasos
> que siguen (`apps/emisores/servicios/aviso_habilitacion.py`). Sale tras
> confirmar la transacción y un fallo de Zinc solo queda en el log. Solo con
> `ENV=prod`: en `dev` y `test` se omite, para no escribirle a un cliente real
> desde otro entorno. Sin `correo` en el emisor, tampoco sale.
>
> En ese mismo momento se borran los documentos de habilitación del emisor que
> no quedaron aceptados: los de ambiente de pruebas en `borrador`, `firmado` o
> `rechazado`. En facturación son las facturas de venta y las notas crédito y
> débito (`limpiar_facturas_de_habilitacion`); en documento equivalente, los
> P.O.S. y sus notas de ajuste crédito y débito
> (`limpiar_documentos_equivalentes_de_habilitacion`); en nómina, las nóminas
> y sus notas de ajuste (`limpiar_nominas_de_habilitacion`). Se quedan los aceptados, los
> `enviado` (aún pueden recibir veredicto) y lo que referencie una nota que se
> queda. Corre tras confirmar la transacción y un fallo solo queda en el log.
> El documento soporte no se limpia: no es parte de ningún set.

## 6. Resolución de facturación

Hay dos vías. La recomendada es traer los datos directamente de la DIAN
(incluida la **clave técnica**, que no se puede cargar manualmente por la API):

- [ ] `GET /api/emisores/software/resolucion-consulta/?emisor=<id>` → consulta
      en la DIAN (`GetNumberingRange`) las resoluciones del emisor, **sin
      guardar nada**, separadas por software (facturación y documento
      equivalente). Sirve para ver a qué software está asociada cada una antes
      de importarla. La clave técnica no se expone: `tiene_clave_tecnica` solo
      dice si la DIAN la devolvió.
- [ ] `POST /api/emisores/resolucion/importar-dian/` con
      `{"emisor": <id>}` → recorre **todos** los softwares del emisor que se
      numeran con resolución (facturación y documento equivalente, con el Set
      de Pruebas aceptado o no), consulta `GetNumberingRange` con cada uno (la
      DIAN solo responde por software) y crea las resoluciones que falten,
      guardando la `clave_tecnica` en el servidor. El tipo de factura lo decide
      el software: `01` con el de facturación, `20` con el de documento
      equivalente. Requiere que el emisor tenga certificado; sin ningún
      software así responde 400 `sin_software`. Responde las
      resoluciones del emisor igual que el listado: paginadas (`?page=`) y con
      sus filtros (`?ambiente=`, `?modulo=`). (`consulta-dian`, la previsualización por software, se
      eliminó el 2026-10-19.)
      Cada una queda con el `ambiente` con el que se consultó a la DIAN: `2`
      (habilitación) mientras el emisor no esté habilitado para esa operación,
      `1` (producción) después.
- [ ] `POST /api/emisores/resolucion/validar/` con `{"emisor": <id>,
      "resoluciones": [{"numero_resolucion", "prefijo", "rango_desde",
      "rango_hasta", "vigente_desde", "vigente_hasta"}]}` → corre el mismo
      `importar-dian` y contrasta cada resolución de la lista con las del
      emisor. Responde una entrada por resolución con `validado` (el emisor la
      tiene), `inconsistencia` (la tiene, pero algún rango o vigencia enviado no
      coincide) y los datos registrados. Solo `numero_resolucion` es
      obligatorio; lo demás se compara si se envía. Sin `resoluciones`, o con
      la lista vacía, no hace nada y responde `[]`.

- [ ] *(alternativa manual)* `POST /api/emisores/resolucion/` → número y fecha de
      resolución, `prefijo`, `rango_desde`/`rango_hasta`, vigencias, `tipo_factura`
      y `ambiente` (`1` producción, `2` habilitación; obligatorio).
      La numeración **no la lleva la resolución**: el consecutivo de cada
      documento llega en su propio campo `consecutivo` y solo se valida que caiga
      dentro del rango autorizado.

El `ambiente` de la resolución dice de cuál de los dos es la numeración. Las del
Set de Pruebas que siembra el alta del software (18760000001, prefijos SETP y
EPOS) nacen en `2`. El listado se filtra por él, solo o junto con el emisor:
`GET /api/emisores/resolucion/?emisor=<id>&ambiente=<1|2>`.

El `modulo` la clasifica para los ERP: `facturacion`, `nomina` o `compras`. Es
opcional al crearla: si no viene, sale del `tipo_factura` —`compras` si es de
documento soporte (05) o de su nota de ajuste (95), `facturacion` en cualquier
otro caso—. Se puede cambiar después con un `PATCH`; `nomina` solo la tiene la
resolución a la que se le ponga a mano, porque la nómina no se numera con
resolución. Se filtra con
`GET /api/emisores/resolucion/?modulo=<facturacion|nomina|compras>`, combinable
con los otros dos; otro valor responde 400.

## 7. Documento electrónico

- [ ] `POST /api/documentos/documento/` (`DocumentoCrearSerializer`):
      `documento_tipo`, `emisor`, `numero_resolucion`, `adquiriente`, `moneda`,
      formas/medios de pago, y `detalles` (cada uno con sus `impuestos`/tributos).
      Los totales se calculan al crear.
      `referencia_externa` es opcional: el id del documento en el sistema que
      lo crea. Se guarda tal cual, se devuelve, se busca con
      `?referencia_externa=<id>` y va a Zinc como `documentoId` al notificar
      (junto con `documentoUUID`, el id de nobelio).
- La estructura es **estricta**: una clave que no sea un campo escribible —en
  el documento, el `adquiriente`, los `detalles`, sus `impuestos` o el bloque
  `pos`— responde 400 con el código `campo_desconocido` o `campo_solo_lectura`,
  y una obligatoria que falte, con `required`.
  Los importes de cada línea (`cantidad`, `valor_unitario`, `valor_total`) y de
  cada impuesto (`base_gravable`, `tarifa`, `valor`) son obligatorios: un cero se
  manda, no se deduce de que falte.
  Las claves `prefijo` y `numero_resolucion` también son obligatorias, en todos
  los tipos: con `""` si la resolución numera sin prefijo, y con `""` de
  resolución en las notas, que no la llevan. Que el valor cuadre con el tipo y
  con la resolución se comprueba después, con los datos: una nota que traiga
  `numero_resolucion` con valor responde 400.
  `fecha_emision` es obligatoria y tiene que ser la de hoy. `hora_emision` no se
  envía: la pone el sistema al firmar, y si viene es un campo desconocido.
  `forma_pago` y `medio_pago` son obligatorias y no admiten null. `fecha_vencimiento`
  es obligatoria como clave y admite null: a crédito tiene que traer fecha (no
  anterior a la emisión); en contado, si viene, se descarta y se guarda en null;
  en las notas tiene que ir en null, o responde 400.
  `tipo_operacion` (id del catálogo `/api/catalogos/tipo-operacion/`, que es el
  propio código) es opcional y solo lo admite la factura de venta: sin él sale
  como estándar (`CustomizationID` 10). En cualquier otro tipo responde 400,
  porque las notas y el documento soporte deducen su `CustomizationID` del
  propio documento. Se admiten 10 (estándar), 9 (AIU) y 12 (transporte); 11
  (mandatos) y 13 (cambiario) están en el catálogo pero responden 400 hasta que
  se construyan sus grupos del XML.
  - **AIU (9):** la `nota` de la línea es opcional. La regla FAV03 pide que la
    de Administración empiece por «Contrato de servicios AIU por concepto de:»
    y el objeto del contrato, pero es notificación, no rechazo, y nobelio no la
    exige. Las líneas cuyo concepto no forma parte de la base gravable van sin
    impuestos (FAX01): eso lo decide el ERP.
  - **Transporte (12):** cada línea que factura una remesa del RNDC trae
    `remesa` con `radicado` (entero hasta 100.000 millones), `consecutivo`
    (alfanumérico, hasta 15), `valor_flete` y `cantidad` (enteros mayores que
    cero) y `unidad` (`KGM` o `GLL`). Las líneas sin `remesa` son servicios
    adicionales. Al menos una línea tiene que traerla, y en cualquier otro tipo
    de operación `remesa` responde 400.
  El `digito_verificacion` del `adquiriente` no se envía: lo calcula el sistema
  a partir del NIT, y mandarlo responde 400 con `campo_solo_lectura`.
  El nombre desglosado del `adquiriente` (`primer_nombre`, `segundo_nombre`,
  `primer_apellido`, `segundo_apellido`) es opcional: la DIAN no rechaza un
  documento sin `cac:Person`, y el XML lo emite solo con las partes que vengan.
  Si es persona jurídica (`tipo_organizacion` 1), los nombres que vengan se
  descartan. Los cuatro admiten `null`,
  que se guarda como vacío. Una persona jurídica solo se identifica con NIT
  (31), documento de identificación extranjero (42) o NIT de otro país (50);
  otro tipo responde 400. Vale también en el documento soporte.
  `responsabilidades` del `adquiriente` es obligatoria como clave; admite `[]`,
  que el XML emite como `R-99-PN`.
  El `correo` del `adquiriente` es obligatorio y no admite vacío, en todos los
  tipos: es a donde se notifica. Si el `pais` es Colombia, `departamento`,
  `municipio` y `direccion` son obligatorios, y el municipio tiene que ser de ese
  departamento; en otro país, departamento y
  municipio se descartan. El `telefono` es opcional.
  En cada línea, `codigo_producto` es obligatorio y no admite vacío, y los
  `numero_linea` no pueden repetirse dentro del documento.
  Si una línea trae `periodo_desde` y `periodo_hasta`, el inicio tiene que ser
  anterior al fin (iguales no valen).
  `fecha_compra` es opcional y solo va en el documento soporte y su nota de
  ajuste (en otro tipo responde 400): es la fecha de la operación, que puede
  ser anterior a la de emisión (Decreto 442 de 2023) pero no posterior a hoy.
  Así se soporta hoy una compra de días pasados. Es el `StartDate` de las
  líneas que no traen su `periodo_desde`; sin las dos, va la fecha de emisión.
  En esas líneas tiene que quedar antes de su `periodo_hasta`.
  `descuento` es obligatorio en cada línea (0 si no hay), y `valor_total` tiene que
  ser cantidad × valor unitario − descuento, con un céntimo de tolerancia.
  Cantidad, valor unitario, total de la línea y base gravable tienen que ser
  mayores que cero (código `mayor_que_cero`); tarifa y valor del impuesto,
  descuento de la línea, descuentos y cargos del documento y subtotal del
  P.O.S. pueden ser cero, pero no negativos (`min_value`).
  Las retenciones (tributos 05, 06, 07 y 08) solo se admiten en el documento
  soporte y su nota de ajuste; en factura, notas y P.O.S. responden 400.
  `total_descuentos` no puede superar el valor bruto (la suma de los `valor_total`
  de las líneas); igualarlo sí vale.
  En las notas, `documento_referencia` es el id en nobelio (UUID) del documento
  que corrigen, del mismo emisor. Es obligatorio en las notas de ajuste (de
  documento soporte y de documento equivalente P.O.S.). En la nota crédito y la
  débito de factura es opcional: con él salen como «nota que referencia una
  factura electrónica» (`CustomizationID` 20 y 30, con `BillingReference`); sin
  él, como «sin referencia a facturas» (22 y 32, sin `BillingReference` ni
  `ReferenceID`, pero con el concepto en `DiscrepancyResponse`). Sin referencia
  la nota lleva además el `InvoicePeriod` del documento, que la DIAN exige
  (regla CAE04: dentro de un mes y de 30 días): inicio y fin son la fecha de
  emisión de la nota. No se recibe en la petición. La anulación
  (concepto 2 de la nota crédito) no puede ir sin referencia: responde 400 en
  `documento_referencia`. Si viene, además tiene que ser:
  - **de su tipo**: la nota crédito y la débito corrigen una factura de venta,
    la nota de ajuste un documento soporte, y las notas de ajuste crédito y
    débito un documento equivalente P.O.S.;
  - **aceptado por la DIAN** (estado `aceptado`): la nota lleva su CUFE y la
    DIAN comprueba que exista;
  - **del mismo `ambiente`** que la nota.

  Se comprueba en ese orden y responde 400 en `documento_referencia` con la
  primera que falle.
- **Duplicado:** si ya existe un documento con el mismo emisor, tipo, prefijo y
  consecutivo, responde **409** con código `documento_duplicado` y la ruta del
  existente en la cabecera `Location`. Se comprueba después de la estructura y
  antes que los datos, así que un reintento sigue recibiendo 409 aunque su
  fecha ya no sea la de hoy. Dos creaciones simultáneas también dan 409. Antes se descartaba y el documento se creaba sin ese dato.
  Se comprueba **antes que ningún dato**, junto con los obligatorios que falten:
  si la estructura está mal, la respuesta solo trae eso, y los errores de datos
  salen en el intento siguiente.
  Vale igual para `POST /api/nomina/nomina/`, su `empleado` y sus `conceptos`.
- La resolución se pide **siempre** por `numero_resolucion` (el número DIAN, que
  es lo que el emisor conoce); el id no se acepta al crear. Se busca entre las
  **activas** del emisor del documento; si el número está repetido (importado
  para varios tipos de factura o prefijos) desempata el `prefijo` del documento,
  y si aun así no se puede decidir responde 400. En la lectura vuelven
  `resolucion` (id) y `resolucion_numero`. En un `PATCH` no hay que repetirlo:
  se usa la resolución que el documento ya tiene.
- El `adquiriente` va **anidado en el documento**, no por id: no hay cartera de
  clientes ni endpoint propio. Cada documento guarda su copia del receptor (1:1,
  `documento.adquiriente`), que es la que quedó firmada en el XML y entró en el
  CUFE; así, corregir un dato del cliente en una factura nueva no reescribe las
  ya emitidas. Se puede corregir el de un borrador con `PATCH` sobre el
  documento, y al borrar el documento se borra con él.
- Un documento **firmado o posterior no se puede modificar** (400): sus datos ya
  viajaron en el XML y en el CUFE, y cambiarlos solo lograría que el PDF dejara
  de coincidir con lo firmado.
- Se rechaza (400 en `prefijo` o `consecutivo`) si el número del documento no cabe
  en lo que autorizó la resolución: el `prefijo` tiene que ser el de la resolución
  y el `consecutivo` estar entre `rango_desde` y `rango_hasta` (extremos incluidos).
  Sin esto el documento se crea, se firma —consumiendo consecutivo— y la DIAN lo
  rechaza al enviarlo. También se comprueba al modificarlo con `PATCH`.
- Se rechaza (400 en `emisor`) si el emisor **no está en condiciones de firmar**:
  inactivo, sin certificado, o con el certificado vencido o aún sin regir.
  Es la misma regla que aplica `emitir/` (`emisores.servicios.motivo_no_puede_emitir`),
  comprobada ya al crear para no dejar borradores que nunca se van a poder emitir.

## 8. Ciclo de vida DIAN

- [ ] **Crear por la API ya emite** (desde el 2026-09-22): `POST /documento/`
      responde 201 en `borrador` y encola `emitir_documento`, que un worker de
      Celery firma y envía. Hace falta el worker corriendo (o
      `CELERY_TASK_ALWAYS_EAGER=True` en desarrollo); apágalo con
      `DOCUMENTOS_EMITIR_AL_CREAR=False` para emitir solo a mano. Los documentos
      que siembran los comandos de habilitación no pasan por la API y **no** se
      emiten solos. La tarea no reintenta: lo que quede a medias se termina con
      `emitir/`.
- [ ] `POST /api/documentos/documento/{id}/emitir/` → genera XML UBL 2.1, calcula
      **CUFE/CUDE**, **firma XAdES-EPES** (requiere el certificado del emisor,
      vigente) y **envía a la DIAN** por WS, todo en una llamada; devuelve
      `estado`, `accion`, `cufe_cude`, `track_id`, `fecha_validacion`,
      `es_valido`, `codigo_estado` y errores.
      No hay `enviar/` ni `actualizar-estado/`: desde el 2026-09-16 es la misma
      acción, que hace lo que le falta al documento. Se llama hasta que el
      estado sea final:
      `borrador` → firma y envía; `firmado` (un 502 anterior) → envía el mismo
      CUFE; `enviado` (sin veredicto) → consulta y aplica, sin reenviar;
      `aceptado` y `rechazado` → 400. Un rechazado se borra y se crea de nuevo
      corregido, o se pasa a borrador con `reiniciar/` (abajo).
      Se usa `SendTestSetAsync` (con el `test_set_id`) solo mientras se está en
      habilitación **y** el Set de Pruebas aún no ha sido aceptado; una vez
      aceptado (`SoftwareDian.set_pruebas_aceptado`) o en producción, `SendBillSync`.
      El documento queda en `aceptado`, `rechazado` o —si la DIAN no ha resuelto
      todavía— `enviado`.
- [ ] *(cuando haga falta)* `GET /api/documentos/documento/{id}/consultar/` →
      pregunta a la DIAN **sin tocar** el documento, en cualquier estado —sirve
      para leer el detalle de un rechazado—; devuelve `es_valido`,
      `codigo_estado` y errores.
- [ ] *(cuando haga falta)* `POST /api/documentos/documento/{id}/reiniciar/`, sin
      cuerpo → pasa un documento `rechazado` a `borrador` para volver a llamar
      a `emitir/` con el mismo número (CUFE nuevo). Es para rechazos que no
      venían de los datos del documento (una regla corregida en nobelio, el
      certificado, la resolución). Borra CUFE, XML firmado, `track_id` y
      operación de envío; los errores se quedan hasta el siguiente envío.
      La fecha de emisión pasa a hoy (FAD09) y el vencimiento se corre los
      mismos días. En otro estado → 400.
- [ ] `GET /api/documentos/documento/{id}/xml/` → descarga el XML firmado.
- [ ] `GET /api/documentos/documento/{id}/pdf/` → descarga la representación gráfica (PDF con QR).

---

### Resumen de dependencias

```
Usuario / Llave API
      └→ Emisor → Certificado (B2, uno por emisor)
                    └→ Software DIAN (uno por operación)
                         └→ Resolución SETP  ┐ se siembran solas
                         └→ 3 facturas + NC  ┘ al registrar el de facturación
                → Resolución (real, importada de la DIAN)
                → Documento (lleva dentro al adquiriente)
                       └→ emitir (firma y envía) → xml/pdf
                                      │
                                      └→ (enviado) emitir otra vez: consulta
                                         y aplica · consultar: solo lee
```

Estados del documento (`DocumentoEstado.Nombre`):
`borrador → firmado → enviado | aceptado | rechazado` (y `rechazado → borrador`
con `reiniciar/`).
