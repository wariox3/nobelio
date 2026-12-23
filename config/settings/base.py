"""
Configuración base de Nobelio — Servicio de Facturación Electrónica DIAN Colombia.

Los settings se dividen en:
  - base.py : configuración común a todos los ambientes
  - dev.py  : desarrollo local
  - prod.py : producción

Selecciona el módulo con la variable de entorno DJANGO_SETTINGS_MODULE,
por defecto config.settings.dev (ver manage.py / wsgi.py / asgi.py).
"""
from datetime import timedelta
from pathlib import Path

import environ
from django.core.exceptions import ImproperlyConfigured

from config import observabilidad

# BASE_DIR apunta a la raíz del repositorio (donde está manage.py).
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# --- Variables de entorno (.env) -------------------------------------------
env = environ.Env(
    DEBUG=(bool, False),
)
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("DJANGO_SECRET_KEY", default="dev-insecure-change-me")
DEBUG = env("DEBUG", default=False)
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=[])

# --- Entorno del despliegue -------------------------------------------------
# Dónde corre nobelio: `dev`, `test` o `prod`. No es el ambiente DIAN, que es de
# cada emisor: es el seguro que va por encima. Fuera de `prod` no se crea ningún
# documento en el ambiente 1 ni se le envía nada a la DIAN de producción, diga
# lo que diga el emisor (ver `apps/nucleo/entorno.py`).
#
# Sin definir vale `dev`, el lado seguro: un servidor de producción al que le
# falte `ENV=prod` rechaza los envíos con un error claro en vez de que uno de
# desarrollo emita en real por descuido.
ENTORNOS = ("dev", "test", "prod")
ENV = env("ENV", default="dev")
if ENV not in ENTORNOS:
    raise ImproperlyConfigured(
        f"ENV='{ENV}' no es válido: tiene que ser uno de {', '.join(ENTORNOS)}."
    )

# Clave Fernet con la que se cifra la clave del .p12 en la base
# (`Certificado.clave`; ver apps/utilidades/cifrado.py). Se genera con:
#
#     python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
#
# Va aparte de DJANGO_SECRET_KEY a propósito: la SECRET_KEY se rota cuando se
# quiere invalidar los JWT, y hacerlo no puede dejar ilegibles las claves de los
# certificados de todos los emisores.
#
# No tiene `default`: si falta, `env()` lanza ImproperlyConfigured y el proyecto
# no arranca. Es deliberado. Un default silencioso significaría que un
# despliegue con la variable mal escrita seguiría funcionando y guardando las
# claves en claro, que es justamente lo que esto viene a evitar.
#
# Y tampoco arranca si está mal formada (`config.claves.clave_fernet`): antes
# una clave que no era Fernet dejaba arrancar y reventaba al cargar o leer el
# primer certificado, con el .p12 ya subido. Pasó en producción el 2026-09-15.
from config.claves import clave_fernet  # noqa: E402

CERT_ENCRYPTION_KEY = clave_fernet("CERT_ENCRYPTION_KEY", env("CERT_ENCRYPTION_KEY"))

# --- Aplicaciones -----------------------------------------------------------
DJANGO_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.staticfiles",
    # Por los índices de `rec_documento`: al cargar registra `OpClass` como
    # envoltorio de las expresiones de índice. Sin ella, un GinIndex con
    # `gin_trgm_ops` sobre una expresión sale con SQL inválido.
    "django.contrib.postgres",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    # Guarda los refresh anulados. Hace falta para que la rotación signifique
    # algo: sin la lista negra, el token viejo seguiría sirviendo después de
    # rotarlo, y cerrar sesión no cerraría nada.
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    # Esquema OpenAPI 3. No añade rutas por sí sola: las monta config/urls.py.
    "drf_spectacular",
]

LOCAL_APPS = [
    "apps.nucleo",
    "apps.seguridad",
    "apps.catalogos",
    "apps.emisores",
    "apps.documentos",
    "apps.nomina",
    "apps.dian",
    "apps.recepcion",
    "apps.monitor",
    "apps.informes",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

# API stateless: la autenticación la resuelve DRF por petición (JWT / API Key),
# así que no hacen falta los middleware de sesión ni de autenticación de Django.
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# --- Base de datos (PostgreSQL) ---------------------------------------------
# DATABASE_URL es obligatorio: si falta, la app falla al arrancar.
DATABASES = {
    "default": {
        **env.db_url("DATABASE_URL"),
        # Segundos que un hilo conserva su conexión entre peticiones. Con `0`,
        # el default de Django, cada petición abría una nueva, y con la base
        # fuera del servidor eso es un TCP y un handshake TLS cada vez: medido
        # sobre una creación de documento, la aplicación tarda ~30 ms y la
        # petición en producción ~420 ms. Cada hilo de gunicorn guarda la suya,
        # así que son hasta `workers × threads` conexiones vivas (12 por
        # servidor): el plan de la base tiene que admitirlas. `0` vuelve al
        # comportamiento anterior.
        "CONN_MAX_AGE": env.int("DB_CONN_MAX_AGE", default=60),
        # Una conexión guardada puede haberla cerrado el otro lado —reinicio o
        # mantenimiento del servicio, un corte por inactividad—. Con esto se
        # comprueba al empezar cada petición y se reabre, en vez de fallar la
        # primera consulta con un 500.
        "CONN_HEALTH_CHECKS": True,
    },
}

# --- Modelo de usuario personalizado ---------------------------------------
AUTH_USER_MODEL = "seguridad.Usuario"

# --- Validación de contraseñas ---------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        # Por encima de los 8 de Django: el alta es pública y la contraseña es
        # lo único entre un desconocido y los documentos fiscales de su cuenta.
        "OPTIONS": {"min_length": 10},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# --- Catálogos en memoria ----------------------------------------------------
# Segundos que cada proceso guarda las tablas de catálogo DIAN antes de volver a
# leerlas. Crear un documento valida una decena de ids de catálogo, y con la base
# remota cada uno era un viaje por la red. Un id nuevo se encuentra enseguida; un
# cambio en una fila existente tarda como mucho esto en verse, o un reinicio del
# servicio. `0` apaga la memoria. Ver apps/catalogos/memoria.py.
CATALOGOS_EN_MEMORIA_SEGUNDOS = env.int("CATALOGOS_EN_MEMORIA_SEGUNDOS", default=300)

# --- Internacionalización (Colombia) ---------------------------------------
LANGUAGE_CODE = "es-co"
TIME_ZONE = "America/Bogota"
USE_I18N = True
USE_TZ = True

# --- Archivos estáticos y media --------------------------------------------
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

# --- Pasarela de correo (Zinc) ---------------------------------------------
# Servicio HTTP propio para enviar correos; ver apps/utilidades/zinc.py.
ZINC_URL_BASE = env("ZINC_URL_BASE", default="http://zinc.semantica.com.co")
# Nombre que ve el destinatario como remitente del correo.
ZINC_NOMBRE_REMITENTE = env("ZINC_NOMBRE_REMITENTE", default="RedDoc ERP")
# Correo al que llega el aviso de cada usuario nuevo (registro público o API de
# usuarios); ver apps/seguridad/aviso_usuario_nuevo.py. Vacío lo desactiva.
CORREO_AVISO_USUARIO_NUEVO = env(
    "CORREO_AVISO_USUARIO_NUEVO", default="maestradaz3@gmail.com"
)

# --- Caché ---
# La usa solo el throttling, y por eso importa más de lo que parece: los
# contadores de LocMemCache viven en la memoria de cada worker, así que con N
# workers de Gunicorn un tope de 5/hora se convierte en 5·N/hora, y se reinicia
# en cada despliegue. En producción tiene que ser un backend compartido: Redis
# (`REDIS_URL=redis://host:6379/0`, o `rediss://` con TLS).


def configurar_cache(url):
    """La caché de `url`, con los ajustes que su backend no trae por defecto.

    Con Redis va el backend de Django (`django-redis` no está instalado, así que
    django-environ elige ese), y le faltan dos cosas:
    - Prefijo propio (`REDIS_KEY_PREFIX`): el Redis puede ser compartido con
      otros proyectos o entornos, y sin él nuestras claves (`throttle_login_…`)
      se mezclarían con las suyas.
    - Tiempos de espera: sin ellos, un Redis que no contesta deja colgado al
      worker en cada petición que cuenta un tope, en vez de fallar.
      `health_check_interval` revisa antes de usarla una conexión que lleva
      rato quieta: el servicio administrado cierra las inactivas.

    Lo que venga en la URL (`?key_prefix=`, `?socket_timeout=`) manda sobre esto.
    """
    cache = env.cache_url_config(url)
    if cache["BACKEND"].endswith(".RedisCache"):
        cache.setdefault("KEY_PREFIX", env("REDIS_KEY_PREFIX", default="nobelio"))
        opciones = cache.setdefault("OPTIONS", {})
        opciones.setdefault("socket_connect_timeout", 2)
        opciones.setdefault("socket_timeout", 2)
        opciones.setdefault("health_check_interval", 30)
    return cache


# Sin `REDIS_URL`, la de memoria del proceso: vale para `runserver`, no para
# varios workers. Vacía cuenta como no definida, igual que si no existiera.
CACHES = {"default": configurar_cache(env("REDIS_URL", default="") or "locmemcache://")}

# --- Páginas del frontend ---------------------------------------------------
# Raíz del sitio que abre la persona en el navegador, no de esta API. De aquí
# cuelgan las páginas a las que apuntan los correos que mandamos, y por eso está
# en una sola variable: son varias URLs del mismo sitio, y tenerlas sueltas hacía
# que mudarse de dominio fuera cambiar unas y olvidarse de otras —el enlace roto
# no se ve hasta que alguien recibe el correo—.
BASE_FRONTEND = env("BASE_FRONTEND", default="http://localhost:4321").rstrip("/")

# Las rutas cuelgan de ahí y no se configuran por separado: son páginas del
# mismo sitio, y las rutas las decide el front, no el despliegue. Si alguna se
# renombra, se cambia aquí.
#
# Recibe el token de verificación por query string y lo reenvía a
# `POST /api/seguridad/registro/verificar/`. Vive fuera de la API porque la
# confirma una persona en el navegador, no un cliente de la API.
URL_VERIFICACION_CORREO = f"{BASE_FRONTEND}/verificar-correo"
# Recibe el token de recuperación y lo reenvía junto con la contraseña nueva a
# `POST /api/seguridad/token/restablecer/`.
URL_RESTABLECER_CLAVE = f"{BASE_FRONTEND}/restablecer-clave"

# --- Almacenamiento en Backblaze B2 (S3-compatible) ------------------------
# Credenciales de una "Application Key" de B2 con acceso al bucket. Si no están
# configuradas (dev/test), los archivos caen al almacenamiento local.
B2_BUCKET = env("B2_BUCKET", default="")
B2_ENDPOINT_URL = env("B2_ENDPOINT_URL", default="")  # p.ej. https://s3.us-west-004.backblazeb2.com
B2_REGION = env("B2_REGION", default="")              # p.ej. us-west-004
B2_KEY_ID = env("B2_KEY_ID", default="")              # keyID (access key)
B2_APP_KEY = env("B2_APP_KEY", default="")            # applicationKey (secret key)
B2_HABILITADO = bool(B2_BUCKET and B2_ENDPOINT_URL and B2_KEY_ID and B2_APP_KEY)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Captura de diagnóstico del tráfico SOAP con la DIAN (ver apps/dian/soap.py).
# Vacío —lo normal— no captura nada. Con un directorio, cada invocación deja ahí
# el sobre enviado y la respuesta cruda: lleva el documento firmado y el
# certificado, así que se activa para depurar un rechazo y se apaga después.
DIAN_DIRECTORIO_CAPTURA = env("DIAN_DIRECTORIO_CAPTURA", default="")

# --- Registro (logging) -----------------------------------------------------
# Todo sale por stdout y lo recoge journald a través de la unidad de systemd
# (ver docs/despliegue.md): la aplicación no abre ficheros, no rota nada y no
# hay que darle permisos sobre /var/log. Se lee con:
#
#     journalctl -u nobelio -f
#     journalctl -u nobelio --since today | grep estado=RECHAZADO
#
# El logger que importa es `apps`: de él cuelgan las trazas de emisión que deja
# `apps.dian.servicios` (firmado, enviado, respuesta de la DIAN, notificado).
# Se configura el padre y no cada módulo para poder subir o bajar el nivel de
# todo el proyecto en un sitio.
LOGGING = {
    "version": 1,
    # Los loggers de terceros que ya existan siguen funcionando; esta
    # configuración añade, no sustituye.
    "disable_existing_loggers": False,
    "formatters": {
        "nobelio": {
            # Fecha, nivel, módulo y la línea de `clave=valor` que arma
            # `apps.nucleo.registro.campos`. Pensado para grep, no para leerlo
            # con una herramienta.
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "consola": {
            "class": "logging.StreamHandler",
            "formatter": "nobelio",
        },
    },
    "loggers": {
        "apps": {
            "handlers": ["consola"],
            "level": env("LOG_LEVEL", default="INFO"),
            # Sin propagar: si no, la misma línea saldría dos veces en cuanto
            # el root tenga handler.
            "propagate": False,
        },
        # Los 500 del borde HTTP. Django los registra aquí, y hasta ahora se
        # perdían: es la otra mitad de poder investigar un fallo después.
        "django.request": {
            "handlers": ["consola"],
            "level": "WARNING",
            "propagate": False,
        },
    },
}

# --- Sentry -----------------------------------------------------------------
# Solo se activa si hay DSN, así que en dev y en la suite no existe. El detalle
# de qué se envía y del filtro de nombres sensibles está en config/observabilidad.py,
# que es donde hay que apuntar cada campo nuevo que lleve un secreto.
SENTRY_DSN = env("SENTRY_DSN", default="")
SENTRY_ENTORNO = env("SENTRY_ENTORNO", default="desarrollo")
SENTRY_TRACES = env.float("SENTRY_TRACES", default=0.0)
SENTRY_RELEASE = env("SENTRY_RELEASE", default="")

observabilidad.configurar(
    dsn=SENTRY_DSN,
    entorno=SENTRY_ENTORNO,
    traces=SENTRY_TRACES,
    release=SENTRY_RELEASE,
)

# --- Django REST Framework --------------------------------------------------
REST_FRAMEWORK = {
    # Errores con cuerpo homogéneo: {"detail": ..., "errores": {...}}.
    "EXCEPTION_HANDLER": "apps.nucleo.api.exception_handler",
    # Generador del esquema OpenAPI. Ver SPECTACULAR_SETTINGS más abajo.
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # Dos vías coexistiendo: API Key (ERP) y JWT (frontend SPA). Ver
    # docs/autenticacion.md. Ambas son stateless (sin sesión, sin CSRF).
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.seguridad.autenticacion.LlaveApiAuthentication",
        # La sesión del navegador, solo desde la cookie httpOnly. Ver
        # apps/seguridad/autenticacion.py.
        "apps.seguridad.autenticacion.JwtDeCookie",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "DEFAULT_FILTER_BACKENDS": [
        "rest_framework.filters.SearchFilter",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 10,
    # Un tope por credencial. No había ninguno: una API Key con un bucle roto
    # —o alguien probando ids— podía martillear la API sin encontrar resistencia,
    # y cada petición autenticada por llave cuesta un PBKDF2 y una escritura
    # (§D2), así que el coste de un abuso no es solo el tráfico.
    #
    # `user` cubre lo autenticado (llave o JWT) y `anon` el borde sin
    # credencial. Son ajustables por entorno para poder subirlos sin desplegar
    # código el día que un punto de venta con muchas cajas se quede corto.
    "DEFAULT_THROTTLE_CLASSES": [
        # El de DRF no vale: construye su clave con `request.user.pk` y el
        # principal de una API Key no es un modelo. Ver apps/seguridad/limites.py.
        "apps.seguridad.limites.LimitePorCredencial",
        # Se aparta donde la vista declara `throttle_scope`: si no, su tope
        # único por IP se sumaba al de cada ruta pública y las ahogaba a todas.
        "apps.seguridad.limites.LimiteAnonimo",
        # Solo actúa donde la vista declara `throttle_scope`; en el resto no
        # estorba. Lo usan las rutas públicas, que son anónimas y caras: cada
        # una crea filas o dispara un correo por la pasarela. Propio por lo
        # mismo que el de credencial: el de DRF no entiende la API Key.
        "apps.seguridad.limites.LimitePorAmbito",
        # Ráfaga corta por IP y tope por destinatario. Ver limites.py: DRF
        # aplica todos, así que frena el más estricto de los que apliquen.
        "apps.seguridad.limites.LimiteRafaga",
        "apps.seguridad.limites.LimitePorCorreo",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "user": env("THROTTLE_USUARIO", default="5000/hour"),
        "anon": env("THROTTLE_ANONIMO", default="30/hour"),
        # --- Rutas públicas (sin credencial). Cada una lleva un tope
        # sostenido por IP y otro de ráfaga; las que reciben un correo llevan
        # además uno por destinatario, que es el que protege a la víctima
        # cuando el atacante rota de IP.
        #
        # Darse de alta tres veces en una hora desde la misma IP ya es raro, y
        # cada alta manda un correo.
        #
        # La ráfaga es 3/min y no 1/min porque una IP no es una persona: en una
        # oficina detrás de un NAT, o en un mismo computador, dar de alta a dos
        # personas seguidas es normal y con 1/min la segunda se comía un 429 sin
        # haber hecho nada raro. Tres seguidas siguen frenando a un guion, que es
        # de lo que protege este tope.
        "registro": env("THROTTLE_REGISTRO", default="3/hour"),
        "registro_rafaga": env("THROTTLE_REGISTRO_RAFAGA", default="3/min"),
        # Confirmar se reintenta algo más (el cliente de correo precarga el
        # enlace, la persona recarga), pero es una operación de una vez.
        "verificacion": env("THROTTLE_VERIFICACION", default="10/hour"),
        "verificacion_rafaga": env("THROTTLE_VERIFICACION_RAFAGA", default="5/min"),
        # Reenviar manda un correo a una dirección que elige quien pide: sin
        # tope por destinatario es una máquina de spam contra terceros.
        "reenvio": env("THROTTLE_REENVIO", default="5/hour"),
        "reenvio_rafaga": env("THROTTLE_REENVIO_RAFAGA", default="2/min"),
        "reenvio_correo": env("THROTTLE_REENVIO_CORREO", default="3/hour"),
        # El login es el endpoint más atacado de cualquier servicio abierto. El
        # tope por correo es el que importa: sin él, repartir el ataque entre
        # muchas IP deja la cuenta sin protección ninguna.
        "login": env("THROTTLE_LOGIN", default="20/hour"),
        "login_rafaga": env("THROTTLE_LOGIN_RAFAGA", default="5/min"),
        "login_correo": env("THROTTLE_LOGIN_CORREO", default="10/hour"),
        # Segundo paso. El freno real a la fuerza bruta sobre seis dígitos no es
        # este, sino el contador de intentos del desafío, que vive en la base;
        # esto solo modera el tráfico.
        "mfa": env("THROTTLE_MFA", default="20/hour"),
        "mfa_rafaga": env("THROTTLE_MFA_RAFAGA", default="10/min"),
        # Reenviar manda un correo: más estrecho.
        "mfa_envio": env("THROTTLE_MFA_ENVIO", default="5/hour"),
        "mfa_envio_rafaga": env("THROTTLE_MFA_ENVIO_RAFAGA", default="2/min"),
        # Enrolar y desactivar, sobre la propia cuenta y ya autenticado.
        "mfa_gestion": env("THROTTLE_MFA_GESTION", default="20/hour"),
        # Recuperar manda un correo a la dirección que diga quien pide, así que
        # el tope por destinatario es el que protege a la víctima del spam.
        "recuperar": env("THROTTLE_RECUPERAR", default="5/hour"),
        "recuperar_rafaga": env("THROTTLE_RECUPERAR_RAFAGA", default="2/min"),
        "recuperar_correo": env("THROTTLE_RECUPERAR_CORREO", default="3/hour"),
        # Restablecer no manda nada, pero es donde se prueba un token: acotado
        # para que no se pueda barrer a fuerza bruta.
        "restablecer": env("THROTTLE_RESTABLECER", default="10/hour"),
        "restablecer_rafaga": env("THROTTLE_RESTABLECER_RAFAGA", default="5/min"),
        "refresco": env("THROTTLE_REFRESCO", default="120/hour"),
        # --- Rutas autenticadas con tope propio.
        #
        # Probar un webhook hace que nobelio le pegue a una URL que puso el
        # cliente y le devuelva lo que respondió: acotado para que no sirva de
        # escáner. Unas cuantas seguidas bastan para ir corrigiendo el secreto.
        "webhook_prueba": env("THROTTLE_WEBHOOK_PRUEBA", default="10/min"),
        # Catálogos: públicos y de solo lectura, por IP. Holgado porque un
        # buscador de municipios pide en cada tecla, y detrás de un NAT una
        # oficina entera cuenta como una IP; la compilación del sitio de
        # documentación son unas veinte peticiones. La ráfaga frena a quien
        # los descargue en bucle.
        "catalogos": env("THROTTLE_CATALOGOS", default="1000/hour"),
        "catalogos_rafaga": env("THROTTLE_CATALOGOS_RAFAGA", default="120/min"),
    },
    # Cuántos proxies hay delante. Sin esto DRF usa la cabecera
    # `X-Forwarded-For` tal cual cuando viene, y como la manda el cliente,
    # cualquiera se salta todos los topes por IP mandando una distinta en cada
    # petición. Con el número exacto se lee la posición correcta de la cadena,
    # que es la única que el proxy no deja falsificar.
    #   0 = sin proxy (usa REMOTE_ADDR)   1 = un proxy delante
    "NUM_PROXIES": env.int("NUM_PROXIES", default=0),
}

# --- JWT (frontend SPA) -----------------------------------------------------
SIMPLE_JWT = {
    # Corto a propósito: con la sesión en cookie y rotación de refresh, el access
    # es lo único que viaja en cada petición y no se puede revocar antes de que
    # venza. 15 minutos es el precio de no consultar la lista negra siempre.
    "ACCESS_TOKEN_LIFETIME": timedelta(
        minutes=env.int("JWT_ACCESS_MINUTOS", default=15)
    ),
    # Vencimiento por *inactividad*: la rotación lo corre hacia adelante en cada
    # refresco. El tope absoluto lo pone SESION_MAXIMA.
    "REFRESH_TOKEN_LIFETIME": timedelta(days=env.int("JWT_REFRESH_DIAS", default=1)),
    # Cada refresco entrega un refresh nuevo y anula el anterior: un token robado
    # deja de servir en cuanto el dueño legítimo refresca.
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
}

# Tope absoluto de una sesión, aunque se use sin interrupciones. Sin él, la
# rotación corre el vencimiento indefinidamente y una sesión no caduca nunca:
# un refresh robado y rotado a diario viviría para siempre, y el segundo factor
# solo se verifica al iniciar sesión. Viaja en el claim propio `ses`.
SESION_MAXIMA = timedelta(days=env.int("SESION_MAXIMA_DIAS", default=30))

# --- Sesión en cookie -------------------------------------------------------
# El navegador recibe los JWT en cookies httpOnly, que el JavaScript no puede
# leer: un XSS ya no se lleva la sesión. Los clientes que no son navegador
# (ERP, curl) siguen usando `Authorization`, sea API Key o Bearer.
AUTH_COOKIE_DOMAIN = env("AUTH_COOKIE_DOMAIN", default=None) or None
# Obligatorio en producción; en desarrollo estorba porque no hay HTTPS.
AUTH_COOKIE_SECURE = env.bool("AUTH_COOKIE_SECURE", default=not DEBUG)
# `Lax` es lo que frena el CSRF: el navegador no manda la cookie en peticiones
# de escritura que vengan de otro sitio. Exige que la SPA y la API compartan
# dominio registrable (app.midominio.com y api.midominio.com).
AUTH_COOKIE_SAMESITE = env("AUTH_COOKIE_SAMESITE", default="Lax")

# --- Segundo factor ---------------------------------------------------------
# Clave Fernet que cifra los secretos TOTP y con la que se hashean los códigos.
# Separada de CERT_ENCRYPTION_KEY y de SECRET_KEY a propósito: son secretos de
# dominios distintos y rotar uno no puede dejar inservibles los otros.
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Vacía sí arranca (el MFA falla al usarlo, no antes); mal formada, no.
MFA_ENCRYPTION_KEY = clave_fernet(
    "MFA_ENCRYPTION_KEY", env("MFA_ENCRYPTION_KEY", default=""), obligatoria=False,
)

# --- Webhooks ---------------------------------------------------------------
# Clave Fernet que cifra el secreto con el que se firman los avisos de cada
# webhook. Aparte de las otras por lo mismo: rotar una no invalida las demás.
# Vacía arranca, y lo que falla es guardar un webhook con secreto.
WEBHOOK_ENCRYPTION_KEY = clave_fernet(
    "WEBHOOK_ENCRYPTION_KEY", env("WEBHOOK_ENCRYPTION_KEY", default=""),
    obligatoria=False,
)

# Token con el que el Email Worker de Cloudflare publica los correos en
# `POST /recepcion/inbound` (`Authorization: Bearer <token>`). Es el mismo valor
# que el secreto `INBOUND_TOKEN` del Worker. Vacío —el default— el endpoint
# responde 401 a todo: falla cerrado, para que un despliegue sin la variable no
# deje abierta una ruta pública que escribe en la base.
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
INBOUND_TOKEN = env("INBOUND_TOKEN", default="")

# Bucket R2 donde el Email Worker guarda el MIME crudo de cada correo
# (`Correo.raw_key`). Token de API de R2 con lectura y escritura sobre ese
# bucket: nobelio lo lee para procesar y lo borra al eliminar el correo. Sin
# estas variables no se puede eliminar un correo, para no dejar su MIME
# huérfano en R2.
R2_ACCOUNT_ID = env("R2_ACCOUNT_ID", default="")
R2_ACCESS_KEY_ID = env("R2_ACCESS_KEY_ID", default="")
R2_SECRET_ACCESS_KEY = env("R2_SECRET_ACCESS_KEY", default="")
R2_BUCKET = env("R2_BUCKET", default="nobelio-inbound-raw")
R2_HABILITADO = bool(R2_ACCOUNT_ID and R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY and R2_BUCKET)

# --- Celery (tareas en segundo plano) ----------------------------------------
# Broker RabbitMQ, gestionado (CloudAMQP): la URL es `amqps://`, porque está en
# internet. Ver config/celery.py y docs/despliegue.md.
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="amqp://guest:guest@localhost:5672//")
if CELERY_BROKER_URL.startswith("amqps://"):
    # Con `amqps://` a secas py-amqp verifica el certificado pero no el nombre
    # del servidor —no manda `server_hostname`—, así que un certificado válido
    # de otro dominio pasaría. `server_hostname: None` hace que kombu ponga el
    # host de la URL: se verifica el nombre y se manda el SNI.
    import ssl

    CELERY_BROKER_USE_SSL = {"cert_reqs": ssl.CERT_REQUIRED, "server_hostname": None}
# Una conexión por proceso para publicar. Los planes gestionados limitan las
# conexiones simultáneas, y cada proceso de gunicorn que encola abre las suyas.
CELERY_BROKER_POOL_LIMIT = 1
# Una tarea se confirma al terminar y no al tomarla: si el worker muere a mitad,
# RabbitMQ la vuelve a entregar en vez de perderla. Por eso toda tarea tiene que
# poder correr dos veces sin efecto doble (ver cada `tareas.py`).
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
# De a una por proceso: las tareas esperan a la DIAN o a un webhook, y con el
# prefetch por defecto un proceso acapara las que otro podría estar corriendo.
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
# El resultado queda en el documento; no hay backend de resultados que mantener.
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
# Una cola por tipo de tarea: así cada una puede tener su propio worker, y una
# racha de avisos lentos no demora las emisiones. El worker tiene que
# escucharlas con `-Q` (docs/despliegue.md); una tarea sin ruta cae en `celery`.
CELERY_TASK_ROUTES = {
    "apps.documentos.tareas.emitir_documento": {"queue": "emitir_documento"},
    "apps.emisores.tareas.*": {"queue": "avisos_webhook"},
    "apps.recepcion.tareas.*": {"queue": "recepcion"},
}
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
# Encolar se hace dentro de una petición (crear el documento, emitirlo). Con el
# broker caído el reintento por defecto dejaba la petición colgada; así falla en
# un par de segundos y la petición sigue.
CELERY_BROKER_CONNECTION_TIMEOUT = 3
CELERY_TASK_PUBLISH_RETRY_POLICY = {
    "max_retries": 2, "interval_start": 0, "interval_step": 0.5, "interval_max": 1,
}
# Corre las tareas en el acto, sin broker ni worker. Solo para desarrollo sin
# RabbitMQ y para la suite; en el servidor, nunca: la emisión volvería a
# esperar a la DIAN dentro de la petición que crea el documento.
CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_TASK_ALWAYS_EAGER", default=False)

# Si crear un documento lo encola para emitir. Apagado, el documento se queda en
# borrador y se emite con `emitir/`, como antes de la cola.
DOCUMENTOS_EMITIR_AL_CREAR = env.bool("DOCUMENTOS_EMITIR_AL_CREAR", default=True)

# --- CORS (la SPA vive en otro dominio) -------------------------------------
# Orígenes permitidos del frontend, p. ej. https://app.midominio.com
CORS_ALLOWED_ORIGINS = env.list("CORS_ALLOWED_ORIGINS", default=[])
# Activar solo si el refresh viaja en cookie httpOnly.
CORS_ALLOW_CREDENTIALS = env.bool("CORS_ALLOW_CREDENTIALS", default=False)

# ===========================================================================
# Configuración DIAN
# ===========================================================================
# Ya no gobierna nada: el ambiente lo trae cada documento o nómina al crearse
# (campo `ambiente`, obligatorio en la API) y lo sella al firmar. Se conserva
# porque lo leen las `ambiente_por_defecto()` que las migraciones antiguas
# referencian como default.
DIAN_ENVIRONMENT = env.int("DIAN_ENVIRONMENT", default=2)

# Endpoints de los Web Services de la DIAN por ambiente.
DIAN_WSDL = {
    # Habilitación
    2: env(
        "DIAN_WSDL_HABILITACION",
        default="https://vpfe-hab.dian.gov.co/WcfDianCustomerServices.svc?wsdl",
    ),
    # Producción
    1: env(
        "DIAN_WSDL_PRODUCCION",
        default="https://vpfe.dian.gov.co/WcfDianCustomerServices.svc?wsdl",
    ),
}

# Identificador de la política de firma DIAN (XAdES-EPES).
DIAN_POLICY_ID = env(
    "DIAN_POLICY_ID",
    default="https://facturaelectronica.dian.gov.co/politicadefirma/v2/politicadefirmav2.pdf",
)
DIAN_POLICY_NAME = env(
    "DIAN_POLICY_NAME",
    default="Política de firma para facturas electrónicas de la República de Colombia.",
)
# La nómina lleva su propio texto en xades:SigPolicyId/xades:Description: el
# anexo de nómina lo fija en el numeral 7.10 y dice "nóminas" donde el de
# factura dice "facturas". Es la misma política —mismo Identifier y mismo
# SigPolicyHash—, solo cambia la descripción.
DIAN_POLICY_NAME_NOMINA = env(
    "DIAN_POLICY_NAME_NOMINA",
    default="Política de firma para nóminas electrónicas de la República de Colombia.",
)
# Hash (SHA-256 en base64) del PDF de la política de firma DIAN. Es el valor que
# va en xades:SigPolicyHash/ds:DigestValue. Debe corresponder al PDF de
# DIAN_POLICY_ID; calcularlo con apps.dian.firma.calcular_hash_politica().
DIAN_POLICY_HASH = env(
    "DIAN_POLICY_HASH",
    default="dMoMvtcG5aIzgYo0tIsSQeVJBDnUnfSOfBpxXrmor0Y=",
)

# --- Fabricante del software (documento equivalente) -------------------------
# La extensión `InformacionDelFabricanteDelSoftware` del tiquete P.O.S. describe
# a **quien hizo el software**, no a quien emite, así que es de la plataforma y
# no del emisor: los tiquetes de cualquier cliente dicen lo mismo. Estuvieron
# como campos de `SoftwareDian` y se movieron aquí el 2026-09-01 al ver que
# rellenarlos por emisor invitaba a copiar ahí la razón social del emisor —que
# es lo que hace el XML mentir sobre quién fabricó el software, y solo se nota
# con el segundo cliente—.
#
# `SoftwareDian` conserva los tres campos como **excepción por emisor**: la DIAN
# admite que un obligado use software propio en vez del de un proveedor
# tecnológico, y ese sí tiene otro fabricante. Vacíos, mandan estos.
#
# Las reglas DEAB41 a DEAB46 son de rechazo: si los tres salen vacíos, la DIAN
# devuelve el documento.
DIAN_FABRICANTE_NOMBRE = env(
    "DIAN_FABRICANTE_NOMBRE", default="Mario A. Estrada",
)
DIAN_FABRICANTE_RAZON_SOCIAL = env(
    "DIAN_FABRICANTE_RAZON_SOCIAL", default="Semantica Digital S.A.S",
)
DIAN_FABRICANTE_NOMBRE_SOFTWARE = env(
    "DIAN_FABRICANTE_NOMBRE_SOFTWARE", default="RedEDoc",
)

# Carpeta con las listas de valores oficiales DIAN en formato Genericode (.gc).
CATALOGOS_LISTAS_DIR = BASE_DIR / "apps" / "catalogos" / "datos" / "listas"

# Carpeta con los esquemas XSD oficiales DIAN (validación del XML UBL).
DIAN_XSD_DIR = BASE_DIR / "apps" / "dian" / "datos" / "xsd"

# --- Esquema OpenAPI (documentación de la API) ------------------------------
# El esquema es público: lo consumen el frontend y quien integre un ERP, y
# esconderlo no protegería nada que no esté ya en las rutas. Lo que sí importa
# es que describa la realidad, y por eso hay dos cosas más:
#
#   - `apps/nucleo/esquema.py` enseña a spectacular las dos autenticaciones
#     propias (API Key y JWT en cookie), que si no aparecerían como "sin auth".
#   - `schema.yml`, versionado en la raíz, es el contrato que se entrega al
#     integrador. Lo regenera `manage.py spectacular --file schema.yml` y
#     `config/tests_esquema.py` falla si se queda atrás del código.
SPECTACULAR_SETTINGS = {
    "TITLE": "RedEDoc — API de facturación electrónica DIAN",
    "DESCRIPTION": (
        "Emisión de documentos electrónicos ante la DIAN (Colombia): factura, "
        "notas, documento soporte, documento equivalente P.O.S. y nómina.\n\n"
        "**Autenticación.** Una sola credencial, en cabecera:\n\n"
        "```\n"
        "Authorization: Api-Key <prefijo>.<secreto>\n"
        "```\n\n"
        "La entrega quien administra la plataforma y se muestra **una sola "
        "vez**. Alcanza los emisores de la persona a cuyo nombre se creó: lo "
        "ajeno no aparece en los listados y responde 404. No hay `Bearer`.\n\n"
        "**Errores.** Todos comparten cuerpo: `detail` con el mensaje y `errores` "
        "con los fallos por campo cuando los hay.\n\n"
        "**Límites de peticiones.** Hay un tope por credencial. Al superarlo la "
        "respuesta es 429 con la cabecera `Retry-After`.\n\n"
        "**Catálogos.** `/api/catalogos/…` es público y de solo lectura: no "
        "pide credencial. Son las listas oficiales de la DIAN, y sus valores son "
        "lo que el resto de la API espera recibir. `GET /api/catalogos/` las "
        "enumera, y cada campo que recibe una lleva `x-catalogo` (su nombre) y "
        "`x-catalogo-valor` (`id` o `codigo`)."
    ),
    "VERSION": "1.0.0",
    # El esquema no lleva las rutas de la propia documentación: describirse a sí
    # misma no le sirve a nadie y ensucia el listado.
    "SERVE_INCLUDE_SCHEMA": False,
    # Sin el prefijo común, cada operación se agrupa por su app y no por "api".
    "SCHEMA_PATH_PREFIX": "/api",
    # Swagger UI desde CDN. La alternativa es `drf-spectacular-sidecar`, que
    # sirve los estáticos desde el propio servidor y obligaría a un
    # `collectstatic` que hoy el despliegue no hace (ver docs/despliegue.md).
    "SWAGGER_UI_DIST": "//cdn.jsdelivr.net/npm/swagger-ui-dist@latest",
    "SWAGGER_UI_FAVICON_HREF": "//cdn.jsdelivr.net/npm/swagger-ui-dist@latest/favicon-32x32.png",
    "REDOC_DIST": "//cdn.jsdelivr.net/npm/redoc@next/bundles/redoc.standalone.js",
    # Nombres de los `enum` compartidos. Sin esto, spectacular ve el mismo
    # juego de valores en varios campos y o los fusiona bajo el nombre de uno
    # —`AmbienteFacturacionEnum` para los tres ambientes—, o los desempata con
    # un sufijo aleatorio (`Envio5a8Enum`) que cambia de una generación a otra y
    # ensucia el diff de `schema.yml`.
    "ENUM_NAME_OVERRIDES": {
        # Los tres ambientes del emisor son la misma lista: habilitación o
        # producción (apps.nucleo.models.Ambiente).
        "AmbienteEnum": "apps.nucleo.models.Ambiente.choices",
        # La operación con la que se envió a la DIAN. Las dos clases se llaman
        # `Envio` y no valen lo mismo —`bill_sync` frente a `nomina_sync`—, así
        # que sin nombrarlas spectacular las desempata con un sufijo aleatorio
        # que cambia entre generaciones.
        # Sin `.choices` al final: `deep_import_string` solo baja un nivel de
        # atributo, y `Documento.Envio.choices` son dos.
        "EnvioDocumentoEnum": "apps.documentos.models.Documento.Envio",
        "EnvioNominaEnum": "apps.nomina.models.Nomina.Envio",
        # Los eventos de documento y de nómina tienen la misma lista, y `tipo` es
        # un nombre de campo que usan otros modelos con otras.
        "TipoEventoEnum": "apps.documentos.models.DocumentoEvento.Tipo",
        # El tipo de software sale como `tipo` en el software y como
        # `tipo_software` al validar una resolución: una lista, un nombre.
        "SoftwareDianTipoEnum": "apps.emisores.models.SoftwareDian.Tipo",
        # `valor` es un nombre demasiado común para quedarse con el enum.
        "ValorCatalogoEnum": "apps.catalogos.serializers.resumen.VALORES",
    },
    "COMPONENT_SPLIT_REQUEST": True,
    # Qué NO se publica. `/api/seguridad/` queda fuera del esquema: su
    # destinatario, quien integra un ERP, no lo necesita, y publicar el detalle
    # del ingreso, el registro y el segundo factor solo le ahorra trabajo a
    # quien los quiera atacar. No los esconde —siguen respondiendo—: decide qué
    # publicamos. El porqué completo, en `apps/nucleo/esquema.py`.
    "PREPROCESSING_HOOKS": ["apps.nucleo.esquema.excluir_seguridad"],
    # El cuerpo de error es el mismo en toda la API porque lo impone el
    # `exception_handler`, así que se documenta una vez y se cuelga de las
    # operaciones en vez de repetirlo en cada vista.
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        # La única credencial del contrato publicado es la llave de API. La
        # sesión en cookies sigue funcionando; simplemente no se anuncia aquí.
        "apps.nucleo.esquema.solo_llave_api",
        "apps.nucleo.esquema.documentar_errores",
    ],
}
