"""Configuración del portal para PostgreSQL local u Oracle en producción."""
import os
import tempfile
from pathlib import Path
import environ
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent
env = environ.Env(DEBUG=(bool, False))
# Los secretos locales tienen prioridad y nunca deben versionarse.
local_env = BASE_DIR / ".env.local"
if local_env.exists():
    environ.Env.read_env(local_env)
environ.Env.read_env(BASE_DIR / ".env")


def secreto(nombre: str, archivo_nombre: str, *, default: str | None = None) -> str:
    """Obtiene un secreto desde archivo o entorno sin exponer su contenido."""
    archivo = env(archivo_nombre, default="").strip()
    if archivo:
        ruta = Path(archivo)
        if not ruta.is_absolute():
            ruta = BASE_DIR / ruta
        try:
            valor = ruta.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as error:
            raise ImproperlyConfigured(
                f"No se pudo leer el archivo configurado en {archivo_nombre}."
            ) from error
        if not valor:
            raise ImproperlyConfigured(f"El archivo configurado en {archivo_nombre} está vacío.")
        return valor
    valor = env(nombre, default=default)
    if valor is None or (default is None and not str(valor)):
        raise ImproperlyConfigured(
            f"Falta {nombre}. Defina {nombre} o, preferentemente, {archivo_nombre}."
        )
    return str(valor)


SECRET_KEY = secreto("SECRET_KEY", "SECRET_KEY_FILE")
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=["127.0.0.1", "localhost"])
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])
INSTALLED_APPS = [
    "config.apps.PortalConfig",
    "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "apps.accounts", "apps.catalogos", "apps.hallazgos",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"], "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
        "apps.accounts.context_processors.perfil",
    ]},
}]
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"
DB_ENGINE = env("DB_ENGINE", default="postgresql").strip().lower()
if DB_ENGINE in {"postgres", "postgresql"}:
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql", "NAME": env("DB_NAME"),
        "USER": env("DB_USER"), "PASSWORD": secreto("DB_PASSWORD", "DB_PASSWORD_FILE"),
        "HOST": env("DB_HOST", default="127.0.0.1"), "PORT": env("DB_PORT", default="5432"),
        "CONN_MAX_AGE": 60, "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {"connect_timeout": 5},
    }}
elif DB_ENGINE == "oracle":
    DB_SCHEMA = env("DB_SCHEMA", default="USRFACT").strip().upper()
    # Se conserva exactamente el usuario recibido para conectarse. La versión
    # normalizada solo se usa en las validaciones de seguridad.
    DB_USER = env("DB_USER").strip()
    DB_USER_NORMALIZADO = DB_USER.upper()
    DB_REQUIRE_DML_ONLY = env.bool("DB_REQUIRE_DML_ONLY", default=True)
    DB_ALLOWED_USERS = {
        usuario.strip().upper()
        for usuario in env.list(
            "DB_ALLOWED_USERS",
            default=["USRFACSOP"],
        )
        if usuario.strip()
    }
    if DB_SCHEMA != "USRFACT":
        raise ImproperlyConfigured("DB_SCHEMA debe ser USRFACT para este paquete de base de datos.")
    if DB_REQUIRE_DML_ONLY and DB_USER_NORMALIZADO == DB_SCHEMA:
        raise ImproperlyConfigured(
            "El portal no puede conectarse como USRFACT. Use una cuenta con permisos DML."
        )
    if DB_REQUIRE_DML_ONLY and DB_ALLOWED_USERS and DB_USER_NORMALIZADO not in DB_ALLOWED_USERS:
        raise ImproperlyConfigured(
            "DB_USER debe ser una cuenta DML autorizada: " + ", ".join(sorted(DB_ALLOWED_USERS))
        )
    ORACLE_THICK_MODE = env.bool("ORACLE_THICK_MODE", default=False)
    ORACLE_CLIENT_LIB_DIR = env("ORACLE_CLIENT_LIB_DIR", default="").strip()
    if ORACLE_THICK_MODE:
        if not ORACLE_CLIENT_LIB_DIR:
            raise ImproperlyConfigured(
                "ORACLE_CLIENT_LIB_DIR es obligatorio cuando ORACLE_THICK_MODE=True."
            )
        directorio_cliente = Path(ORACLE_CLIENT_LIB_DIR)
        if not directorio_cliente.is_dir():
            raise ImproperlyConfigured(
                "No existe el directorio configurado en ORACLE_CLIENT_LIB_DIR."
            )
        if not (directorio_cliente / "oci.dll").is_file():
            raise ImproperlyConfigured(
                "ORACLE_CLIENT_LIB_DIR no contiene oci.dll. Extraiga allí Oracle Instant Client Basic x64."
            )
        try:
            import oracledb

            oracledb.init_oracle_client(lib_dir=str(directorio_cliente))
        except Exception as error:
            raise ImproperlyConfigured(
                "No se pudo inicializar Oracle Thick. Revise Instant Client x64 y Microsoft Visual C++ Redistributable."
            ) from error
    DATABASES = {"default": {
        # Oracle 19c admite identificadores de 128 caracteres. El backend de
        # Django conserva por compatibilidad un límite de 30 que truncaba la
        # tabla oficial tbl_auditoria_administracion_nc (31 caracteres).
        "ENGINE": "config.oracle_backend",
        "NAME": env("DB_DSN"),
        "USER": DB_USER,
        "PASSWORD": secreto("DB_PASSWORD", "DB_PASSWORD_FILE"),
        "CONN_MAX_AGE": env.int("DB_CONN_MAX_AGE", default=60),
        "CONN_HEALTH_CHECKS": True,
    }}
else:
    raise ImproperlyConfigured("DB_ENGINE debe ser postgresql u oracle.")
AUTH_USER_MODEL = "accounts.Usuario"
AUTHENTICATION_BACKENDS = [
    "apps.accounts.domain_auth.ClaroDirectoryBackend",
    "apps.accounts.domain_auth.PortalLocalBackend",
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "es-pe"
TIME_ZONE = "America/Lima"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
PORTAL_STATIC_SOURCE_MODE = env.bool("PORTAL_STATIC_SOURCE_MODE", default=False)


def _static_root_predeterminado() -> Path:
    """Devuelve una carpeta escribible y propia de la cuenta en Windows.

    El checkout puede pertenecer al administrador que instaló el portal y el
    proceso web puede ejecutarse con otra cuenta. Guardar ``collectstatic``
    dentro del repositorio hacía que ambas cuentas disputaran los permisos de
    ``staticfiles.json``. LOCALAPPDATA mantiene una copia independiente para la
    cuenta que realmente inicia Waitress.
    """
    if os.name == "nt":
        base_usuario = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        return Path(base_usuario) / "PortalNC" / "staticfiles"
    return BASE_DIR / "staticfiles"


# Puede fijarse una ruta compartida mediante STATIC_ROOT, siempre que la cuenta
# que ejecuta el portal tenga permisos de modificación sobre toda la carpeta.
STATIC_ROOT = Path(env("STATIC_ROOT", default=str(_static_root_predeterminado())))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage"
            if PORTAL_STATIC_SOURCE_MODE
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        ),
    },
}
# El servicio programado puede leer el checkout, pero algunos servidores
# bloquean el manifiesto generado por una sesión administrativa diferente.
# En ese modo WhiteNoise resuelve únicamente los directorios static declarados.
WHITENOISE_USE_FINDERS = PORTAL_STATIC_SOURCE_MODE
# Durante pruebas y despliegues graduales permite resolver desde STATICFILES_DIRS;
# El inicio manual con run.py start ejecuta collectstatic. La tarea programada
# valida y sirve los recursos versionados directamente desde static.
WHITENOISE_MANIFEST_STRICT = False
MEDIA_ROOT = Path(env("MEDIA_ROOT", default=str(BASE_DIR / "media")))
MEDIA_URL = "/evidencias-privadas/"  # Nunca publicada como directorio estático.
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
# Los archivos grandes se derivan a un temporal después de 2 MB para no
# mantenerlos íntegramente en RAM durante el parseo multipart. El límite de la
# solicitud deja margen para los campos del formulario además del archivo.
MAX_EVIDENCE_SIZE = env.int("MAX_EVIDENCE_SIZE", default=100 * 1024 * 1024)
DATA_UPLOAD_MAX_MEMORY_SIZE = env.int(
    "DATA_UPLOAD_MAX_MEMORY_SIZE", default=110 * 1024 * 1024
)
# El respaldo se procesa por streaming/archivo temporal; este límite protege
# contra cargas accidentales sin impedir expedientes con muchas evidencias.
MAX_BACKUP_UPLOAD_SIZE = env.int("MAX_BACKUP_UPLOAD_SIZE", default=20 * 1024**3)
MAX_BACKUP_UNCOMPRESSED_SIZE = env.int(
    "MAX_BACKUP_UNCOMPRESSED_SIZE", default=20 * 1024**3
)
FILE_UPLOAD_PERMISSIONS = 0o600
FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o700
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "inicio"
LOGOUT_REDIRECT_URL = "login"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
# Las sesiones quedan dentro del mismo esquema de 24 tablas.
SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_AGE = 8 * 60 * 60
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
SESSION_COOKIE_SECURE = env.bool("SESSION_COOKIE_SECURE", default=not DEBUG)
CSRF_COOKIE_SECURE = env.bool("CSRF_COOKIE_SECURE", default=not DEBUG)
SECURE_SSL_REDIRECT = env.bool("SECURE_SSL_REDIRECT", default=not DEBUG)
SECURE_HSTS_SECONDS = env.int("SECURE_HSTS_SECONDS", default=0 if DEBUG else 31536000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
SECURE_HSTS_PRELOAD = env.bool("SECURE_HSTS_PRELOAD", default=False)
if env.bool("TRUST_X_FORWARDED_PROTO", default=False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SAC_SEQUENCE_SCOPE = env("SAC_SEQUENCE_SCOPE", default="TYPE")
REQUIRE_CLOSED_PBI = env.bool("REQUIRE_CLOSED_PBI", default=False)
ENABLE_DEMO_DATA = env.bool("ENABLE_DEMO_DATA", default=False)
MICROSOFT_SSO_ENABLED = env.bool("MICROSOFT_SSO_ENABLED", default=False)
MICROSOFT_TENANT_ID = env("MICROSOFT_TENANT_ID", default="")
MICROSOFT_CLIENT_ID = env("MICROSOFT_CLIENT_ID", default="")
MICROSOFT_CLIENT_SECRET = secreto(
    "MICROSOFT_CLIENT_SECRET",
    "MICROSOFT_CLIENT_SECRET_FILE",
    default="",
)
MICROSOFT_REDIRECT_URI = env("MICROSOFT_REDIRECT_URI", default="")

# Active Directory de Claro. Al habilitarlo, una identidad se vincula con el
# mismo Usuario.pk existente; así no cambia la propiedad de ningún hallazgo.
LDAP_ENABLED = env.bool("LDAP_ENABLED", default=False)
DOMINIOS_CORREO_CLARO = {
    dominio.strip().casefold()
    for dominio in env.list("DOMINIOS_CORREO_CLARO", default=["claro.com.pe"])
    if dominio.strip()
}
LDAP_HOST = env("LDAP_HOST", default="claro.pe").strip()
LDAP_DOMINIO_NETBIOS = env("LDAP_DOMINIO_NETBIOS", default="CLARO").strip()
LDAP_BASE_DN = env("LDAP_BASE_DN", default="dc=claro,dc=pe").strip()
LDAP_MODO = env("LDAP_MODO", default="plano").strip().lower()
if LDAP_MODO not in {"plano", "starttls", "ldaps"}:
    raise ImproperlyConfigured("LDAP_MODO debe ser plano, starttls o ldaps.")
LDAP_CA_CERT = env("LDAP_CA_CERT", default="").strip()
LDAP_TIMEOUT_CONEXION = env.int("LDAP_TIMEOUT_CONEXION", default=5)
LDAP_TIMEOUT_RESPUESTA = env.int("LDAP_TIMEOUT_RESPUESTA", default=10)
# Cerrado por defecto: solo ingresan cuentas previamente creadas o vinculadas
# por correo/código. Durante la preparación LDAP debe permanecer desactivado;
# una vez activo no se deja una contraseña local paralela salvo aprobación
# explícita mediante LDAP_ALLOW_LOCAL_ACCOUNTS.
LDAP_AUTO_CREATE_USERS = env.bool("LDAP_AUTO_CREATE_USERS", default=False)
LDAP_ALLOW_LOCAL_ACCOUNTS = env.bool("LDAP_ALLOW_LOCAL_ACCOUNTS", default=False)

# Entrega corporativa de correos mediante sendmail en un servidor SSH.
# Los destinatarios se toman de Usuario.email y Usuario.jefe, no del POST.
CORREO_COMPROMISOS_ENABLED = env.bool("CORREO_COMPROMISOS_ENABLED", default=False)
CORREO_SSH_HOST = env("CORREO_SSH_HOST", default="").strip()
CORREO_SSH_PORT = env.int("CORREO_SSH_PORT", default=22)
CORREO_SSH_USER = env("CORREO_SSH_USER", default="").strip()
CORREO_SSH_PASSWORD = secreto(
    "CORREO_SSH_PASSWORD", "CORREO_SSH_PASSWORD_FILE", default=""
)
CORREO_SSH_TIMEOUT = env.int("CORREO_SSH_TIMEOUT", default=10)
PORTAL_RUNTIME_ROOT = Path(
    env(
        "PORTAL_RUNTIME_ROOT",
        default=str(
            Path(os.environ["PROGRAMDATA"]) / "PortalNC"
            if os.environ.get("PROGRAMDATA")
            else BASE_DIR / "work"
        ),
    )
)
CORREO_SSH_KNOWN_HOSTS = env(
    "CORREO_SSH_KNOWN_HOSTS",
    default=str(PORTAL_RUNTIME_ROOT / "correo_known_hosts"),
)
CORREO_REMITENTE_NOMBRE = env(
    "CORREO_REMITENTE_NOMBRE",
    default="Portal Claro - Gestión de No Conformidades",
).strip()
CORREO_REMITENTE_EMAIL = env("CORREO_REMITENTE_EMAIL", default="").strip()
PORTAL_PUBLIC_URL = env("PORTAL_PUBLIC_URL", default="").strip()
LOGGING = {
    "version": 1, "disable_existing_loggers": False,
    "formatters": {"standard": {"format": "{asctime} {levelname} {name}: {message}", "style": "{"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "standard"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {"django.db.backends": {"level": "WARNING"}},
}
