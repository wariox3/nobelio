# Nobelio — Servicio de Facturación Electrónica DIAN (Colombia)

Servicio en **Django + DRF** para emitir documentos electrónicos ante la DIAN:
**factura de venta, notas crédito/débito, documento soporte y su nota de
ajuste**. Implementa el
pipeline completo conforme al Anexo Técnico v1.9 (Resolución DIAN 000165/2023):

```
Documento → XML UBL 2.1 → CUFE/CUDE → Firma XAdES-EPES → Envío WS DIAN → PDF+QR
```

El pipeline está cubierto por pruebas y validado contra los **XSD oficiales** de
la DIAN: factura, notas, documento soporte, documento equivalente P.O.S. y
nómina. El CUFE, el CUDE y el CUDS se verifican contra los ejemplos oficiales
del Anexo; el CUNE **no tiene ejemplo oficial** que cuadre —el del anexo no
reproduce su propio hash—, así que lo que se fija es su composición, anclada a
la nómina que la DIAN aceptó.

---

## Tabla de contenido

- [Características](#características)
- [Requisitos](#requisitos)
- [Instalación](#instalación)
- [Configuración (.env)](#configuración-env)
- [Puesta en marcha](#puesta-en-marcha)
- [Documentación de la API](#documentación-de-la-api)
- [Flujo de uso completo (API)](#flujo-de-uso-completo-api)
- [Comandos de gestión](#comandos-de-gestión)
- [Estructura del proyecto](#estructura-del-proyecto)
- [Pruebas](#pruebas)
- [Pendientes para producción](#pendientes-para-producción)

---

## Características

- **Catálogos DIAN** cargados desde las listas oficiales Genericode (`.gc`).
- **Generación XML UBL 2.1** para los 4 tipos de documento, validada contra XSD.
- **CUFE/CUDE** (SHA-384) según el Anexo Técnico (verificado con los ejemplos oficiales).
- **Firma XAdES-EPES** con certificado `.p12`, verificada criptográficamente y
  también fuera de su documento.
- **Nómina electrónica** aceptada por la DIAN en habilitación. Ojo al orden de
  las declaraciones de la raíz: ver [docs/anexo-nomina.md](docs/anexo-nomina.md) §9 bis.
- **Cliente SOAP** de los Web Services DIAN con WS-Security (Set de Pruebas y producción).
- **Representación gráfica PDF** con código QR.
- **API REST** (DRF) que orquesta todo el ciclo de vida.
- **Emisión en segundo plano** con Celery y RabbitMQ: crear un documento lo
  encola para firmarlo y enviarlo, y al aceptarse se avisa a los webhooks del
  emisor y a los de su cuenta (`/api/emisores/webhook/` con `cuenta` en vez de
  `emisor`: uno solo vale para todos los emisores que agrupa).

---

## Requisitos

- Python 3.12+
- Dependencias en `requirements.txt` (Django 5.1, DRF, lxml, cryptography,
  reportlab, qrcode, requests, …).
- Un certificado digital `.p12` emitido por una entidad autorizada (para firmar).
- Un broker RabbitMQ para las tareas en segundo plano (en el servidor, CloudAMQP).
  En desarrollo se puede prescindir de él con `CELERY_TASK_ALWAYS_EAGER=True`.

---

## Instalación

> ¿Primera vez montando el proyecto? Ver
> [docs/entorno-desarrollo.md](docs/entorno-desarrollo.md) para los pasos
> completos desde cero (PostgreSQL, venv, `.env`).

```bash
# 1. Clonar y entrar al proyecto
cd nobelio

# 2. Crear y activar un entorno virtual
python3 -m venv .venv
source .venv/bin/activate

# 3. Instalar dependencias
pip install -r requirements.txt
```

---

## Configuración (.env)

Copia la plantilla y ajusta los valores:

```bash
cp .env.example .env
```

Variables principales (`config/settings/base.py` las lee con `django-environ`):

| Variable | Descripción | Por defecto |
|----------|-------------|-------------|
| `DJANGO_SECRET_KEY` | Clave secreta de Django | inseguro (cámbiala) |
| `DEBUG` | Modo depuración | `True` (dev) |
| `ALLOWED_HOSTS` | Hosts permitidos (CSV) | `localhost,127.0.0.1` |
| `DATABASE_URL` | Conexión PostgreSQL (obligatorio) | — |
| `DB_CONN_MAX_AGE` | Segundos que se reutiliza una conexión a la base (`0` = una por petición) | `60` |
| `CATALOGOS_EN_MEMORIA_SEGUNDOS` | Segundos que cada proceso guarda los catálogos DIAN antes de releerlos (`0` = sin memoria) | `300` |
| `ENV` | Entorno del despliegue: `dev`, `test` o `prod`. Fuera de `prod` no se crea ningún documento ni nómina en el ambiente 1, ni se envía nada a la DIAN de producción | `dev` |
| `DIAN_ENVIRONMENT` | En desuso: el ambiente lo trae cada documento o nómina en su campo `ambiente` | `2` |
| `DIAN_POLICY_ID` | URL de la política de firma | política v2 DIAN |
| `DIAN_POLICY_HASH` | SHA-256 (base64) del PDF de la política | el de la política v2 |
| `CERT_ENCRYPTION_KEY` | Clave Fernet que cifra la clave del `.p12` (**obligatoria**) | — |
| `WEBHOOK_ENCRYPTION_KEY` | Clave Fernet que cifra el secreto de los webhooks; vacía impide guardar uno con secreto | *(vacío)* |
| `INBOUND_TOKEN` | Bearer del Email Worker de Cloudflare en `POST /recepcion/inbound`; vacío rechaza todo con 401 | *(vacío)* |
| `THROTTLE_USUARIO` | Tope de peticiones por credencial | `5000/hour` |
| `THROTTLE_ANONIMO` | Tope de peticiones sin credencial, donde la ruta no trae el suyo propio | `30/hour` |
| `SENTRY_DSN` | Errores a Sentry; vacío lo desactiva | *(vacío)* |
| `SENTRY_ENTORNO` | Entorno con el que se etiquetan los eventos | `desarrollo` |
| `CELERY_BROKER_URL` | Broker RabbitMQ; en el servidor, la `amqps://` de CloudAMQP | `amqp://guest:guest@localhost:5672//` |
| `CELERY_TASK_ALWAYS_EAGER` | Corre las tareas en el acto, sin broker. Solo desarrollo | `False` |
| `DOCUMENTOS_EMITIR_AL_CREAR` | Crear un documento lo encola para emitir | `True` |

> Los settings se dividen en `config/settings/{base,dev,prod}.py`.
> Por defecto se usa `config.settings.dev`.

---

## Puesta en marcha

```bash
# Migraciones
python manage.py migrate

# Cargar los catálogos DIAN (tipos, tributos, municipios, monedas, …)
python manage.py cargar_catalogos

# Crear el usuario staff inicial (da de alta usuarios y llaves)
python manage.py createsuperuser

# Levantar el servidor de desarrollo
python manage.py runserver

# Y, en otra terminal, el worker que emite y avisa a los webhooks
.venv/bin/celery -A config worker -l info -Q emitir_documento,avisos_webhook,recepcion,celery \
    --without-gossip --without-mingle --without-heartbeat
```

Sin el worker, los documentos que se crean se quedan en `borrador` esperando en
la cola. Sin broker, la creación funciona igual pero no encola nada (queda en el
log): se emiten con `emitir/`. Para desarrollar sin RabbitMQ,
`CELERY_TASK_ALWAYS_EAGER=True` corre las tareas dentro de la petición.

- API: `http://localhost:8000/api/`
- Estado: `http://localhost:8000/estado/`

> No hay sitio de administración: `django.contrib.admin` no está instalado y la
> API es *stateless* (sin sesiones ni cookies). Todo se hace por la API o por
> comandos de gestión.

Inspeccionar catálogos sin BD:

```bash
python manage.py listas                  # resumen de las listas .gc
python manage.py listas TipoResponsabilidad
```

---

## Documentación de la API

El esquema **OpenAPI 3** se genera del código con
[drf-spectacular](https://drf-spectacular.readthedocs.io/) y se sirve en tres
rutas, las tres públicas:

| Ruta | Qué es |
|---|---|
| `/api/docs/` | Swagger UI: se navega y se prueban las peticiones |
| `/api/redoc/` | Redoc: se lee de corrido, mejor para entregar |
| `/api/schema/` | El YAML crudo, para generar un cliente |

El mismo esquema está **versionado en `schema.yml`**, en la raíz. Es lo que se
entrega a quien integra un ERP: genera su cliente sin depender de que el
servidor esté arriba, y cada cambio del contrato se ve en el diff de la revisión
igual que el código.

Por eso hay que regenerarlo **en el mismo commit** que el cambio de la API:

```bash
python manage.py spectacular --file schema.yml
```

`config/tests_esquema.py` lo comprueba de dos formas y falla si alguna no se
cumple: que el archivo del repositorio coincide con el código, y que el esquema
se genera sin avisos —un aviso es un endpoint que quedó sin describir, y en la
documentación sale como una caja vacía—.

Las piezas propias que el generador no puede deducir viven en
`apps/nucleo/esquema.py`: las dos autenticaciones (API Key y cookie) y el cuerpo
de error común. Un endpoint nuevo que no sea un `ModelViewSet` normalmente
necesita su `@extend_schema`; los de `apps/seguridad/views/` sirven de ejemplo.

---

## Flujo de uso completo (API)

> **Paso a paso (alta → emisión):** ver [docs/checklist-emision.md](docs/checklist-emision.md).

> Autenticación: el navegador usa la **sesión en cookies** `httpOnly` que emite
> `POST /api/seguridad/token/` —no hay `Bearer`— y el ERP usa **API Key**
> (`Authorization: Api-Key <prefijo>.<secreto>`). Ver [docs/autenticacion.md](docs/autenticacion.md).
> Cada credencial alcanza los emisores que posee más los que le hayan asignado;
> una API Key alcanza exactamente lo mismo que su dueño. Lo ajeno no aparece en
> los listados y responde 404. Los catálogos (`/api/catalogos/...`) son
> públicos y de solo lectura: no piden credencial.

### 0. Obtener una credencial

Cada persona emite sus propias llaves; el emisor cuelga siempre de un usuario.
Desde la línea de comandos:

```bash
python manage.py crear_llave_api --usuario ana@empresa.co --nombre "ERP producción"
# → Authorization: Api-Key <prefijo>.<secreto>   (se muestra una sola vez)

export API_KEY='<prefijo>.<secreto>'
```

### 1. Consultar catálogos (para obtener los IDs)

Son públicos: no llevan credencial.

```bash
# Qué catálogos hay, de qué anexo técnico salen y qué campos los usan
curl "http://localhost:8000/api/catalogos/"
curl "http://localhost:8000/api/catalogos/tipo-identificacion/"
curl "http://localhost:8000/api/catalogos/tributo/?search=IVA"
curl "http://localhost:8000/api/catalogos/municipio/?search=Medell"
# Un catálogo entero, sin paginar
curl "http://localhost:8000/api/catalogos/municipio/exportar/"
```

Cada campo de la API que recibe un catálogo dice cuál en el esquema
(`x-catalogo`) y si va por `id` o por `codigo` (`x-catalogo-valor`). La ficha de
cada catálogo está en `apps/catalogos/registro.py`, y `RegistroTests` falla si
un serializer usa un catálogo que no está ahí.

### 2. Crear el emisor (OFE)

```bash
curl -X POST http://localhost:8000/api/emisores/emisor/ \
  -H "Content-Type: application/json" -H "Authorization: Api-Key $API_KEY" \
  -d '{
    "razon_social": "Empresa Demo SAS",
    "tipo_identificacion": 31,
    "numero_identificacion": "700085371",
    "digito_verificacion": "1",
    "tipo_organizacion": 1,
    "responsabilidades": [],
    "pais": 46, "departamento": 1, "municipio": 1,
    "direccion": "Calle 1 # 2-3",
    "correo": "facturacion@empresa.co",
    "cuenta": null
  }'
```

`pais`, `departamento` y `municipio` son **obligatorios y van por `id`** del
catálogo (en el ejemplo: Colombia, Antioquia, Medellín), igual que el resto de
catálogos de la API. Los ids son fijos en todos los ambientes (columna `id` del
`.gc`), así que se pueden guardar en el ERP. Mandar el código (`"CO"`, `"05"`,
`"05001"`) o el id como texto (`"1"`) responde 400 en ese campo. El municipio
tiene que ser del departamento enviado. La respuesta también devuelve los ids.

`responsabilidades` es la excepción: sigue por **código** (`["O-13", "O-15"]`),
que es lo que viaja en el `TaxLevelCode` del XML.

El `correo` es **obligatorio** al crear: no se acepta ausente, vacío, `null` ni
con formato inválido.

`cuenta` es **opcional**: el id de la cuenta que agrupa al emisor (p. ej. el ERP
que lo integra), o `null`. Las cuentas solo agrupan, no dan acceso a nada, y se
administran en `/api/emisores/cuenta/` (solo staff; únicamente `id` y `nombre`).

**Tipos estrictos.** Cada campo tiene que llegar con su tipo JSON: los ids, los
ambientes y demás enteros como número (`31`, no `"31"`), los textos como texto
(`"700085371"`, no `700085371`) y los booleanos como `true`/`false` (no `"true"`
ni `1`). Si algún valor no cumple, la respuesta es 400 con código `tipo_invalido`
en cada campo que falla, todos juntos y antes que cualquier otro error. Vale para
crear y para editar.

**Listar los emisores** es `GET /api/emisores/emisor/`: los del alcance, del más
nuevo al más viejo. `?cuenta=<id>` acota a los de una cuenta y `?search=` busca
por razón social o identificación.

**Editar un emisor** es solo por `PATCH /api/emisores/emisor/{id}/` (PUT responde
405), y solo admite estos campos:

```json
{
  "razon_social": "Semantica Digital S.A.S",
  "tipo_organizacion": 1,
  "direccion": "Calle 10 # 20-30",
  "pais": 46, "departamento": 1, "municipio": 1,
  "correo": "facturacion@empresa.co"
}
```

Se puede mandar cualquier subconjunto. Cualquier otro campo —identificación,
`referencia_externa`, `cuenta`, teléfono, código postal, correo en copia,
responsabilidades, `activo`…— responde 400 con código
`campo_no_actualizable` y no se guarda nada del PATCH. Esos se fijan en el alta.

El **dueño no se envía**: el emisor queda a nombre de quien hace la petición
(con una API Key, a nombre de la persona dueña de la llave). El NIT es **único
en toda la plataforma**: si ya está dado de alta, responde 400 en
`numero_identificacion` con código `emisor_duplicado`, sin decir de quién es, y
con el `emisor_id` del existente al lado de `detail` y `errores`:

```json
{
  "detail": "La solicitud no es válida.",
  "errores": [{"codigo": "emisor_duplicado", "mensaje": "numero_identificacion: El emisor con identificación 900000000 ya está dado de alta."}],
  "emisor_id": 12
}
```

El alta no consulta el RUES; lo que se rechaza es repetir un emisor ya
dado de alta. Para comprobar un NIT (y autocompletar el
formulario) está `GET /api/emisores/emisor/validar-nit/?nit=<NIT>`.

Luego registra para ese emisor (ver
[docs/checklist-emision.md](docs/checklist-emision.md) para el detalle):

- **Certificado digital** — `POST /api/emisores/certificado/cargar/` (multipart
  con el `.p12` y su `clave`; se valida y se guarda en Backblaze B2). Va primero:
  es lo que firma todo lo que sigue, y sin él no se puede registrar el software.
  **Uno por emisor**: para renovarlo se borra el que hay
  (`DELETE /api/emisores/certificado/{id}/`, que se lleva también el `.p12` del
  bucket) y se carga el nuevo, en ese orden.
- **Software DIAN** — `POST /api/emisores/software/` con `tipo`, `identificador`,
  `pin` y `test_set_id` (los que entrega la DIAN). Comprueba que el emisor tenga
  su certificado cargado y vigente. **Uno por emisor y operación**
  —facturación, nómina y documento equivalente se habilitan por separado y
  conviven—: para cambiarlo se actualiza el que hay, no se registra otro.
  Al registrarlo se siembra además el material del Set de Pruebas, para que el
  alta no termine a medias: el de facturación deja la resolución `SETP` y dos
  facturas en borrador; el de nómina, diez nóminas, una por mes. El Set de
  Pruebas no se corre desde aquí: esos documentos se firman y se envían con los
  endpoints de documentos.
  El `ProviderID` del XML no se guarda: en software propio es el NIT del emisor.
- **Resolución de facturación** — `POST /api/emisores/resolucion/importar-dian/`
  con `{"emisor": <id>}` trae de la DIAN las de todos sus softwares aceptados,
  con su `clave_tecnica` (o `POST /api/emisores/resolucion/` para cargarla a mano).
  `POST /api/emisores/resolucion/validar/` con `emisor` y una lista de
  `resoluciones` hace esa misma importación y dice, por cada una, si el emisor
  la tiene y si sus rangos y vigencias coinciden con los enviados.

### 3. Crear el documento (con receptor, líneas e impuestos)

Los totales se calculan automáticamente a partir de los detalles. La resolución
se indica con `numero_resolucion` —el número que la DIAN le dio al emisor, que
es el que este conoce—; se busca entre las resoluciones **activas** de ese
emisor y se guarda su id. El `prefijo` y el `consecutivo` tienen que caber en lo
que esa resolución autorizó, o la petición responde 400.

La estructura es estricta: una clave que no sea un campo del documento —también
dentro del `adquiriente`, las líneas y sus impuestos— responde 400 con el código
`campo_desconocido`, en vez de descartarse. Un campo mal escrito no pasa en silencio.
Se comprueba antes que los datos, junto con los obligatorios que falten: si la
estructura está mal, la respuesta solo trae eso.

Los datos del `adquiriente` van **dentro de cada documento**: no hay cartera de
clientes ni endpoint propio. Cada documento guarda su copia del receptor, que es
la que quedó firmada en el XML y entró en el CUFE.

```bash
curl -X POST http://localhost:8000/api/documentos/documento/ \
  -H "Content-Type: application/json" -H "Authorization: Api-Key $API_KEY" \
  -d '{
    "documento_tipo": "<id-tipo>",
    "emisor": "<id-emisor>",
    "numero_resolucion": "18760000001",
    "adquiriente": {
      "razon_social": "Cliente Demo",
      "tipo_identificacion": 1,
      "numero_identificacion": "800199436",
      "tipo_organizacion": 1, "pais": 1,
      "responsabilidades": ["<id-responsabilidad>"]
    },
    "prefijo": "SETP", "consecutivo": 990000001, "numero": "SETP990000001",
    "fecha_emision": "<fecha-de-hoy>",
    "forma_pago": "<id-contado>", "medio_pago": "<id-medio>",
    "fecha_vencimiento": null,
    "moneda": 1,
    "detalles": [
      {
        "numero_linea": 1, "descripcion": "Producto demo", "codigo_producto": "PRD-1",
        "cantidad": "1", "unidad_medida": 1,
        "valor_unitario": "1000000", "valor_total": "1000000.00", "descuento": "0.00",
        "impuestos": [
          {"tributo": 1, "base_gravable": "1000000.00", "tarifa": "19.00", "valor": "190000.00"}
        ]
      }
    ]
  }'
```

`documento_tipo` es el **id** de la fila de `DocumentoTipo` cuyo `codigo` es
`factura_venta`, `nota_credito`, `nota_debito`, `documento_soporte` o `nomina`.

### 4. Emitir (firma y envía a la DIAN)

**Crear el documento ya lo emite**: el 201 sale en `borrador` y un worker de
Celery lo firma y lo envía (`DOCUMENTOS_EMITIR_AL_CREAR`). El resultado se lee
en el documento (`GET …/documento/<id>/`, o filtrando la lista por `estado`), y
si el emisor o su cuenta tienen webhooks, llega por el aviso de validación. La tarea no
reintenta: lo que se quede a medias —la DIAN no respondió, el broker estaba
caído— se termina con `emitir/`, que hace exactamente lo mismo en la petición.

`emitir/` es una sola llamada: genera el XML UBL, calcula el CUFE, firma y envía. Se usa
`SendTestSetAsync` (con el `test_set_id` del software) solo mientras se está en
habilitación (documento con `ambiente` 2) **y** el Set de Pruebas todavía no ha sido
aceptado. En cuanto la DIAN lo acepta hay que marcar
`SoftwareDian.set_pruebas_aceptado` a mano, y a partir de ahí —o en producción—
se usa `SendBillSync` (síncrono).

```bash
curl -X POST http://localhost:8000/api/documentos/documento/<id>/emitir/ \
  -H "Authorization: Api-Key $API_KEY"
# → { "estado": "...", "accion": "enviado", "cufe_cude": "8bb918b1...f5bd9b4",
#     "track_id": "...", "fecha_validacion": "...", "es_valido": true/false,
#     "codigo_estado": "...", "descripcion": "...", "errores": [...] }
```

El documento queda en `aceptado`, `rechazado` o —si la DIAN aún no ha
resuelto, como en el Set de Pruebas— `enviado`. **Se vuelve a llamar a
`emitir/` hasta que el estado sea final**: según cómo esté el documento, hace lo
que le falta.

| Estado | `emitir/` hace |
|---|---|
| `borrador` | Firma y envía (`accion: enviado`) |
| `firmado` (un 502 anterior) | Envía el mismo CUFE (`accion: enviado`) |
| `enviado` | Consulta y aplica el resultado, sin reenviar (`accion: consultado`) |
| `aceptado` / `rechazado` | 400, sin llamar a la DIAN |

La firma se guarda antes de enviar, así que un 502 no pierde nada. El rechazado
no se reemite: se borra y se crea de nuevo corregido.

```bash
# Consulta sin efectos, en cualquier estado: devuelve lo que dice la DIAN.
curl -H "Authorization: Api-Key $API_KEY" \
  http://localhost:8000/api/documentos/documento/<id>/consultar/
```

### 6. Descargar artefactos

```bash
curl -H "Authorization: Api-Key $API_KEY" \
  http://localhost:8000/api/documentos/documento/<id>/xml/ -o factura.xml
curl -H "Authorization: Api-Key $API_KEY" \
  http://localhost:8000/api/documentos/documento/<id>/pdf/ -o factura.pdf
```

### 7. Monitorear

`GET /api/monitor/` trae en una sola respuesta lo que pinta un tablero de
monitoreo, en vez de juntarlo de los dos `resumen-monitor/`, el listado de
software y varias páginas del de documentos. Respeta el alcance como cualquier
listado, y `?emisor=<id>` lo acota a un emisor.

```bash
curl -H "Authorization: Api-Key $API_KEY" http://localhost:8000/api/monitor/
# → { "documentos": {"borrador": 0, "firmado": 0, "enviado": 0, "rechazado": 0,
#                    "aceptado_sin_respuesta_validado": 0},
#     "nominas":    {"borrador": 0, "firmado": 0, "enviado": 0, "rechazado": 0},
#     "software_sin_set": 0,
#     "emitidos_por_hora": [{"hora": "2026-12-17T10:00", "total": 0}, ...],
#     "ultimos_documentos": [ ... ] }
```

- `documentos` y `nominas`: los mismos conteos que
  `/api/documentos/documento/resumen-monitor/` y
  `/api/nomina/nomina/resumen-monitor/` (salen de las mismas funciones).
- `software_sin_set`: softwares con `set_pruebas_aceptado = false`.
- `emitidos_por_hora`: siempre 24 franjas de una hora en la hora local del
  servidor (`TIME_ZONE`), de la que empezó hace 23 horas a la actual, en orden
  ascendente; las vacías van en 0. Cuenta por `fecha_emision` y `hora_emision`
  y no incluye los borradores, cuya fecha es la de creación.
- `ultimos_documentos`: los 10 documentos de producción (`ambiente = 1`) más
  recientes, con la misma forma que el listado de documentos.

### 8. Informe de consumo

`GET /api/informes/consumo/?fecha_desde=2026-12-01&fecha_hasta=2026-12-31` da los
totales del periodo, con una fila por emisor:

```json
[{"emisor": 2, "razon_social": "Empresa SAS", "numero_identificacion": "900123456",
  "documentos": 120, "nominas": 15, "eventos": 60}]
```

Las dos fechas son obligatorias e inclusivas; `&emisor=<id>` acota a uno y
`&cuenta=<id>` a los emisores de una cuenta. Sin filtros salen todos los del
alcance, en cero los que no tuvieron consumo. Solo cuenta lo que la DIAN aceptó en producción;
en los eventos RADIAN de los documentos recibidos, los `registrado`.

### Notas crédito/débito

Mismo flujo cambiando `documento_tipo`: `nota_credito` y `nota_debito` llevan
`documento_referencia` (el id de la factura que corrigen) y un
`concepto_correccion` de la lista de su tipo. Usan CUDE y no llevan resolución:
heredan la numeración del documento que corrigen. Sin referencia salen como
«sin referencia a facturas», salvo la anulación (concepto 2), que la exige.

**Si el documento corregido se emitió en otro sistema**, no hay que crearlo en
nobelio: en vez de `documento_referencia` se mandan sus datos. Lo admiten la
nota crédito y la nota de ajuste al documento soporte.

```json
"documento_referencia_externo": {
  "numero": "FE123",
  "cufe_cude": "<CUFE de la factura o CUDS del soporte, 96 hexadecimales>",
  "fecha": "2026-11-20"
}
```

Las dos referencias a la vez responden 400, y también un CUFE/CUDS que ya es de
un documento de ese emisor en nobelio: el error trae el id que hay que usar. Que
el documento exista y esté aceptado solo lo comprueba la DIAN, al emitir la nota.

### Documento soporte

Para las adquisiciones a sujetos **no obligados a facturar**. Mismo endpoint,
pero con tres diferencias que no se ven en la forma del payload —el detalle
está en [docs/anexo-documento-soporte.md](docs/anexo-documento-soporte.md)—:

**1. El bloque `adquiriente` es el vendedor.** En el documento soporte quien
emite es el comprador, así que ahí van los datos del no obligado al que se le
compró. En el XML sale como `AccountingSupplierParty`, y el `emisor` va como
`AccountingCustomerParty`. El campo se llama `adquiriente` porque la fila es la
misma para todos los tipos; en código está el alias `Documento.contraparte`.

**2. Lleva resolución de numeración propia**, distinta de la de facturación: la
DIAN autoriza el rango contra `InvoiceTypeCode=05`. Hay que registrarla con su
`tipo_factura` (el código `05` del catálogo) y pasar su `numero_resolucion` al
crear el documento. No necesita clave técnica: el CUDS se calcula con el PIN del
software.

**3. Las retenciones son un impuesto más de la línea**, con el tributo `05`
(ReteIVA) o `06` (ReteFuente). Se reconocen por el código: no suman al
`total_a_pagar` y en el XML salen en su propio `cac:WithholdingTaxTotal`.

El identificador es el **CUDS** (`CUDS-SHA384`), que no es el CUDE: su
composición lleva un solo impuesto en vez de tres, y el vendedor antes que el
adquiriente. El `CustomizationID` (10 residente / 11 no residente) se deduce del
país del vendedor.

> El tipo `05` del catálogo lo carga `cargar_catalogos` desde
> `datos/listas/documento-soporte/`. Si vienes de una base anterior, vuelve a
> ejecutarlo.

#### Nota de ajuste (tipo 95)

Es a la que se corrige un documento soporte lo que la nota crédito es a la
factura: se crea con `documento_tipo` = `nota_ajuste`, el `documento_referencia`
del DS que ajusta (o `documento_referencia_externo`, si se emitió en otro
sistema) y un `concepto_correccion` de su **propia** lista
(`ConceptoNotaAjuste`: 1 devolución parcial, 2 anulación, 3 rebaja o descuento,
4 ajuste de precio, 5 otros). Repite las partes del DS —el `adquiriente` sigue
siendo el vendedor— y con ellas las retenciones y la fecha de compra de cada
línea, pero como toda nota hereda la numeración del documento que corrige: no
lleva resolución ni `InvoiceControl`. Su raíz es `CreditNote` con
`CreditNoteTypeCode=95`, su identificador es un CUDS y el `BillingReference`
apunta al CUDS del DS ajustado.

El documento soporte **no tiene habilitación propia**: con el Set de Pruebas de
la factura aceptado, el emisor ya queda habilitado también para emitirlo, así
que el `test_set_id` único de `SoftwareDian` basta.

Pendiente: la representación gráfica todavía usa los rótulos de la factura.

---

## Comandos de gestión

| Comando | Descripción |
|---------|-------------|
| `python manage.py cargar_catalogos` | Carga las listas DIAN `.gc` en la BD (idempotente). |
| `python manage.py listas [Nombre]` | Inspecciona las listas de valores `.gc`. |
| `python manage.py crear_llave_api --usuario <correo> --nombre "..."` | Crea la API Key de una integración (muestra el secreto una sola vez). |
| `python manage.py emitir_documento <uuid> [--enviar]` | Firma y (opcional) envía un documento a la DIAN. |

---

## Estructura del proyecto

```
nobelio/
├── config/                  Proyecto Django (settings, urls)
│   ├── settings/            base.py · dev.py · prod.py
│   └── urls.py              Monta cada app bajo /api/<dominio>/
├── apps/
│   ├── nucleo/              Modelos base abstractos + errores de la API
│   ├── seguridad/           Usuario (JWT), LlaveApi (ERP) y alcance multi-inquilino
│   ├── utilidades/          Almacenamiento en B2 y cliente RUES
│   ├── catalogos/           Catálogos DIAN + parser Genericode (.gc)
│   │   ├── genericode.py    Parser de listas .gc
│   │   └── datos/listas/    Listas oficiales DIAN (.gc)
│   │       └── documento-soporte/  Listas propias del DS (no se cargan aún)
│   ├── emisores/            Emisor (OFE), cuenta, software, certificado, resolución
│   ├── documentos/          Documento electrónico, detalles, impuestos, receptor, API
│   ├── nomina/              Nómina electrónica: empleado, nómina, conceptos y API
│   ├── monitor/             GET /api/monitor/: el tablero de monitoreo en una respuesta
│   ├── informes/            GET /api/informes/consumo/: totales de un periodo por emisor
│   └── dian/                Núcleo DIAN:
│       ├── identificadores.py   CUFE / CUDE / código de seguridad
│       ├── ubl.py              Generación XML UBL 2.1 (factura, notas, soporte)
│       ├── firma.py            Firma XAdES-EPES
│       ├── soap.py             Cliente SOAP + WS-Security
│       ├── representacion.py   PDF + QR
│       ├── servicios.py        Orquestación del pipeline
│       ├── datos/xsd/          Esquemas XSD oficiales DIAN
│       │   └── nomina/         XSD propios de nómina (no es UBL)
│       └── datos/ejemplos/     Ejemplificaciones oficiales DIAN
├── docs/
│   ├── checklist-emision.md    Del alta del emisor a la emisión, paso a paso
│   ├── autenticacion.md        JWT, API Key y alcance multi-inquilino
│   ├── anexo-tecnico.md        Resumen del Anexo Técnico v1.9
│   ├── anexo-documento-soporte.md  Resumen del Anexo del DS v1.1 (Res. 000167)
│   ├── anexo-nomina.md         Resumen del Anexo de Nómina v1.0 (Res. 000013)
│   ├── almacenamiento-xml.md   XML firmado y respuestas DIAN en B2
│   ├── entorno-desarrollo.md   Montar el proyecto desde cero
│   └── despliegue.md           Puesta en producción en un VPS
├── requirements.txt
└── manage.py
```

---

## Pruebas

```bash
python manage.py test          # toda la suite
python manage.py test apps.dian  # solo el núcleo DIAN
```

La suite cubre: parser de catálogos, CUFE/CUDE (contra ejemplos oficiales),
generación UBL (validada contra XSD), firma XAdES (verificada criptográficamente),
cliente SOAP (WS-Security), PDF, servicios y la API end-to-end.

---

## Pendientes para producción

Estos puntos solo se confirman al integrar contra el ambiente real de la DIAN:

1. Configurar `DIAN_POLICY_HASH` con el SHA-256 (base64) del PDF de la política
   de firma (`apps/dian/firma.calcular_hash_politica()` lo calcula).
2. Cargar el `.p12`, el `test_set_id` y las claves técnicas reales del emisor.
3. Validar contra el **Set de Pruebas**. El de nómina ya pasa: el rechazo ZE02
   que lo bloqueaba está resuelto. Su causa no era la firma sino el **orden de
   las declaraciones de namespace de la raíz**, que debe copiar el de la
   ejemplificación oficial; ver [docs/anexo-nomina.md](docs/anexo-nomina.md)
   §9 bis, que además explica cómo diagnosticar un ZE02 futuro sin gastar
   envíos. Del sobre SOAP quedan por confirmar la canonicalización exclusiva y
   el `X509IssuerName`.
4. Poner el QR en **todas las páginas** de la representación gráfica.
5. **Documento soporte**: el XML ya se genera con los roles invertidos, el CUDS
   y las retenciones (ver [docs/anexo-documento-soporte.md](docs/anexo-documento-soporte.md)).
   La nota de ajuste (tipo 95) ya se emite y no necesita habilitación aparte.
   Falta la representación gráfica con sus rótulos.

---

> Documentación oficial de referencia: *Caja de Herramientas FE V19 (v2026)* de la DIAN
> (Anexo Técnico, XSD, listas de valores y guía de Web Services).
