# Despliegue del Portal NC en Windows Server y Oracle

## Arquitectura validada

- Django 5.2.17 y Python 3.12.
- PostgreSQL para desarrollo y Oracle 19c o superior para el servidor.
- `python-oracledb` 4.0.2 en modo Thick para admitir el verificador 10G actual de `USRFACSOP`.
- Oracle Instant Client 19c Basic o Basic Light x64 en `C:\oracle\instantclient_19`.
- Waitress 3.0.2 como servidor WSGI en Windows.
- WhiteNoise 6.12.0 para servir los archivos estáticos recolectados desde el mismo proceso.
- Esquema propietario fijo: `USRFACT`.
- Cuenta de la aplicación: `USRFACSOP`, con solo `CREATE SESSION` y DML sobre las 24 tablas.

El portal nunca ejecuta DDL en Oracle. El DBA instala o actualiza el esquema con SQL revisado. En cada arranque, `run.py` compara la base con el código y se detiene si falta una tabla, columna, migración, trigger, permiso o catálogo indispensable. Esto evita que una cuenta web cree o cambie objetos sin control.

## 1. Instalación de las tablas por el DBA

Conectado como `USRFACT`, el DBA ejecuta en homologación:

```text
docs\oracle_usrfact\INSTALAR_USRFACT_TODO_EN_UNO.sql
```

Debe conservar el log y comprobar que termine con `INSTALACION COMPLETADA Y VALIDADA`. El script concede a la cuenta técnica `USRFACSOP` `SELECT`, `INSERT`, `UPDATE` y `DELETE`. No le concede permisos para crear tablas, columnas, secuencias, restricciones ni triggers.

Como las tablas ya fueron creadas en `USRFACT`, el DBA no debe repetir el
instalador. Primero debe reparar los triggers que fallaron durante la ejecución
anterior. Una cuenta DBA ejecuta:

```sql
GRANT CREATE TRIGGER TO USRFACT;
```

Después, conectado como `USRFACT`, se ejecutan estos dos archivos:

```text
docs\oracle_usrfact\11_reparar_triggers_existentes.sql
docs\oracle_usrfact\10_otorgar_permisos_usrfacsop.sql
```

Ambos se pueden repetir sin duplicar datos. El primero crea o reemplaza los 11
triggers corregidos y comprueba que estén válidos y habilitados. El segundo
concede los cuatro permisos DML a `USRFACSOP` y exige un total de 96. Al final,
el DBA puede retirar el privilegio temporal con:

```sql
REVOKE CREATE TRIGGER FROM USRFACT;
```

## 2. Clonar e instalar en Windows Server

Requisitos: Git, Python 3.12 x64 y acceso de red al servicio Oracle.

```powershell
cd C:\Aplicaciones
git clone <URL-DEL-REPOSITORIO> portal_nc
cd portal_nc
powershell -ExecutionPolicy Bypass -File scripts\instalar_windows_oracle.ps1
```

El instalador es idempotente: reutiliza `.venv`, instala las versiones fijadas en `requirements-oracle.txt`, crea `secrets` y solo copia el ejemplo a `.env` cuando ese archivo no existe.

## 3. Configuración sin secretos en Git

Edite `.env` y complete valores no secretos:

```env
DEBUG=False
ALLOWED_HOSTS=172.19.194.219,127.0.0.1,localhost
CSRF_TRUSTED_ORIGINS=http://172.19.194.219:8001
SECURE_SSL_REDIRECT=False
SESSION_COOKIE_SECURE=False
CSRF_COOKIE_SECURE=False
SECURE_HSTS_PRELOAD=False
TRUST_X_FORWARDED_PROTO=False

DB_ENGINE=oracle
DB_DSN="(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=scan-dwo.tim.com.pe)(PORT=1521))(CONNECT_DATA=(SERVER=DEDICATED)(SERVICE_NAME=DWO)))"
DB_SCHEMA=USRFACT
DB_USER=USRFACSOP
DB_PASSWORD_FILE=secrets/oracle_password.txt
DB_REQUIRE_DML_ONLY=True
DB_ALLOWED_USERS=USRFACSOP
DB_CONN_MAX_AGE=0
ORACLE_THICK_MODE=True
ORACLE_CLIENT_LIB_DIR=C:/oracle/instantclient_19

SECRET_KEY_FILE=secrets/django_secret_key.txt
PORTAL_BIND_HOST=0.0.0.0
PORTAL_PORT=8001
PORTAL_THREADS=8
```

`DB_DSN` usa `host:puerto/SERVICE_NAME`. Si el DBA entrega un descriptor TNS completo, colóquelo completo en `DB_DSN`. No use un SID como si fuera `SERVICE_NAME`.

La configuración entregada publica inicialmente por HTTP en `172.19.194.219:8001`. Al habilitar HTTPS en IIS o en el proxy aprobado, cambie `CSRF_TRUSTED_ORIGINS` al origen `https://`, y establezca `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE` y `CSRF_COOKIE_SECURE` en `True`. Active `TRUST_X_FORWARDED_PROTO=True` únicamente cuando el proxy elimine cualquier encabezado entrante y establezca por sí mismo `X-Forwarded-Proto`. Active `SECURE_HSTS_PRELOAD=True` solo después de aprobar la inclusión permanente del dominio y sus subdominios en la lista preload de los navegadores.

Cree los secretos sin mostrarlos en pantalla:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\configurar_secretos_windows.ps1 -ServiceAccount DOMINIO\CuentaServicio
```

El script solicita la contraseña Oracle de forma oculta, genera una `SECRET_KEY` independiente y restringe los archivos a la cuenta de servicio indicada. `.env`, `secrets`, logs, medios y estáticos recolectados están excluidos de Git.

## 4. Habilitar Oracle Thick para la cuenta existente

La cuenta `USRFACSOP` usa un verificador de contraseña 10G que no funciona en
modo Thin. Sin intervención del DBA, instale Oracle Instant Client 19c Basic o
Basic Light **x64**, extraiga su contenido y deje `oci.dll` directamente en:

```text
C:\oracle\instantclient_19\oci.dll
```

Instale también Microsoft Visual C++ Redistributable x64 requerido por Oracle
Instant Client. Después ejecute:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\habilitar_oracle_thick_windows.ps1"
```

El script comprueba Python x64, carga realmente `oci.dll` y actualiza solamente
`ORACLE_THICK_MODE` y `ORACLE_CLIENT_LIB_DIR` en `.env`. No muestra ni modifica
la contraseña.

Antes de cada entrega puede comprobar los archivos versionados con:

```powershell
.\.venv\Scripts\python.exe scripts\verificar_secretos_git.py
```

## 5. Comprobar sin iniciar

```powershell
.\.venv\Scripts\python.exe run.py check
```

El comando muestra solamente el servicio, la versión Oracle, el modo Thick, el usuario y el esquema conectados. Comprueba 24 tablas, 229 columnas, 96 permisos DML, 11 triggers válidos y habilitados, el BLOB de evidencias, catálogos mínimos y que las 56 migraciones registradas coincidan exactamente con el checkout. También ejecuta `django check --deploy`. Nunca imprime la contraseña ni el DSN.

## 6. Crear el primer superusuario

```powershell
.\.venv\Scripts\python.exe run.py createsuperuser
```

Este comando solo inserta datos por el ORM luego de validar el esquema. La contraseña se solicita interactivamente.

## 7. Iniciar el portal

Comando único:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\iniciar_windows_oracle.ps1
```

Equivale a:

```powershell
.\.venv\Scripts\python.exe run.py start
```

Primero valida Oracle y Django, luego ejecuta `collectstatic` y finalmente inicia Waitress. En Windows los estáticos se guardan, por defecto, en `%LOCALAPPDATA%\PortalNC\staticfiles` de la cuenta que inicia el proceso. Esto evita que una instalación realizada por un administrador deje `staticfiles.json` bloqueado para la cuenta de servicio. La ruta puede fijarse con `STATIC_ROOT`, pero esa cuenta debe tener permisos de modificación sobre toda la carpeta. Si la configuración, permisos o esquema no coinciden, el proceso termina antes de abrir el puerto. Para producción, ejecute este comando con una cuenta de servicio y publique HTTPS mediante el proxy inverso aprobado (por ejemplo IIS ARR).

### 7.1 Activar Active Directory sin perder los hallazgos existentes

La integración usa el mismo LDAP/NTLM del portal 4DX. No agrega columnas a
Oracle: guarda la identidad `ldap:CLARO:C12345` en
`tbl_usuario_nc.corporate_identifier`, campo que ya existe. Tampoco crea una
segunda cuenta. La vinculación actualiza el usuario existente y conserva su
`id`; por eso se mantienen sus hallazgos registrados/asignados, compromisos,
roles, proceso, jefatura y auditoría.

No cambie `LDAP_ENABLED=False` hasta terminar estos pasos:

1. Desde **Catálogos → Respaldo completo**, descargue un respaldo íntegro y
   guárdelo fuera del servidor.
2. Actualice dependencias con el instalador idempotente:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\instalar_windows_oracle.ps1"
```

3. Complete la plantilla de vinculación. Solo requiere `Cod. Comunicación` y
   `Correo electrónico`; no vuelve a cargar ni modifica cargo, jefe, área,
   gerencia, roles o hallazgos. Primero haga una validación sin cambios:

```powershell
.\.venv\Scripts\python.exe manage.py vincular_usuarios_directorio "D:\Ruta\usuarios_operaciones.xlsx" --dry-run
```

El comando es todo-o-nada. Si falta un correo, hay dos cuentas con el mismo
correo, se repite un código C/E o el código ya pertenece a otra persona, no
modifica ninguna fila. Corrija todas las observaciones hasta obtener
`Validación correcta`.

4. Pruebe red, credenciales y lectura del directorio con un usuario piloto. La
   contraseña se solicita oculta, no se guarda y la prueba no vincula cuentas:

```powershell
.\.venv\Scripts\python.exe manage.py probar_directorio --codigo C12345
```

5. Aplique la vinculación indicando un administrador responsable. El cierre de
   sesiones obliga a que todos ingresen nuevamente después del cambio:

```powershell
.\.venv\Scripts\python.exe manage.py vincular_usuarios_directorio "D:\Ruta\usuarios_operaciones.xlsx" --ejecutado-por superusuario --cerrar-sesiones
```

6. Compruebe en **Usuarios** que cada persona muestre su código C/E. Revise una
   muestra de hallazgos de varios usuarios y confirme que los responsables y
   registros siguen iguales.
7. Configure `.env`. Mantenga cerradas la autocreación y la contraseña local
   paralela:

```dotenv
LDAP_ENABLED=True
LDAP_HOST=claro.pe
LDAP_DOMINIO_NETBIOS=CLARO
LDAP_BASE_DN=dc=claro,dc=pe
LDAP_MODO=plano
LDAP_CA_CERT=
LDAP_TIMEOUT_CONEXION=5
LDAP_TIMEOUT_RESPUESTA=10
DOMINIOS_CORREO_CLARO=claro.com.pe
LDAP_AUTO_CREATE_USERS=False
LDAP_ALLOW_LOCAL_ACCOUNTS=False
MICROSOFT_SSO_ENABLED=False
```

`LDAP_MODO=plano` conserva la compatibilidad comprobada en 4DX. Para el cierre
de auditoría solicite a Infraestructura LDAPS o StartTLS y el certificado raíz;
entonces use `LDAP_MODO=ldaps` o `LDAP_MODO=starttls` y configure
`LDAP_CA_CERT`. El portal valida el certificado y se niega a iniciar si el
archivo no existe. Nunca use certificados sin validar.

8. Valide y reinicie:

```powershell
.\.venv\Scripts\python.exe run.py check
.\scripts\portal.cmd restart
.\scripts\portal.cmd status
```

9. Ingrese con el usuario piloto usando su código C/E y contraseña de Windows.
   Compruebe que ve sus hallazgos anteriores y puede realizar las mismas
   operaciones. Solo después comunique el cambio a todos los usuarios.

Si necesita retroceder antes de abrir el acceso general, establezca
`LDAP_ENABLED=False`, reinicie y restaure el respaldo únicamente si se detectó
una vinculación incorrecta. No borre usuarios ni cambie sus IDs. Cada
vinculación queda registrada en `tbl_auditoria_administracion_nc`.

## 8. Publicar e iniciar automáticamente sin instalar otro programa

Windows Server ya incluye PowerShell, Firewall y el Programador de tareas. El
script de publicación usa esos componentes para mantener Waitress en ejecución:

- arranca el portal al encender el servidor, aunque nadie inicie sesión;
- reinicia el proceso un minuto después de una falla;
- impide dos instancias simultáneas;
- guarda los logs en `C:\ProgramData\PortalNC`;
- valida los recursos versionados durante la publicación sin escribir en `STATIC_ROOT`;
- sirve los recursos directamente desde `static`, con acceso de solo lectura para la cuenta programada;
- ejecuta primero `run.py check` y no registra la tarea si Oracle o Django fallan;
- no instala NSSM, IIS, Apache, Nginx ni paquetes de Python adicionales.

Durante la publicación solicita una sola vez la contraseña Windows de la
cuenta indicada. La entrada permanece oculta, el script no la escribe en
archivos y Windows la protege dentro del Programador de tareas. Este tipo de
inicio permite que Oracle y el envío de correos sigan teniendo acceso de red.
Si la contraseña de la cuenta cambia, vuelva a ejecutar el mismo comando de
publicación para actualizar la tarea.

Abra **PowerShell como administrador**, sitúese en el repositorio y ejecute:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\publicar_portal_windows.ps1" -ServiceAccount "claro\c27826" -PublicUrl "http://172.19.194.219:8001" -Port 8001 -AllowInternalHttp
```

El modo HTTP crea una regla de firewall de perfil `Domain` limitada por defecto
a `LocalSubnet`. Si los usuarios están en otras subredes corporativas,
Infraestructura debe entregar los rangos autorizados; se pueden indicar sin
abrir el puerto a Internet:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\publicar_portal_windows.ps1" -ServiceAccount "claro\c27826" -PublicUrl "http://172.19.194.219:8001" -Port 8001 -AllowInternalHttp -AllowedRemoteAddress "172.19.0.0/16","10.20.0.0/16"
```

HTTP interno restringe quién llega al puerto, pero no cifra usuarios,
contraseñas ni contenido. La publicación final segura requiere un certificado
confiable y el proxy HTTPS corporativo. Cuando esos dos elementos ya existan,
el mismo script deja Waitress accesible únicamente desde el servidor y activa
las protecciones HTTPS de Django:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\publicar_portal_windows.ps1" -ServiceAccount "claro\c27826" -PublicUrl "https://portal-nc.claro.pe" -BehindHttpsProxy
```

En ese modo el proxy debe enviar las solicitudes a `127.0.0.1:8001`, reemplazar
cualquier `X-Forwarded-Proto` recibido del cliente y establecerlo en `https`.
El script no crea certificados autofirmados porque generarían advertencias en
los navegadores y no sustituyen un certificado corporativo.

La operación diaria se puede hacer con comandos cortos:

```bat
scripts\portal.cmd status
scripts\portal.cmd start
scripts\portal.cmd stop
scripts\portal.cmd restart
scripts\portal.cmd logs
# También se acepta: scripts\portal.cmd log
```

Los usuarios no instalan nada: abren la `PublicUrl` en Chrome o Edge. Deben
estar dentro de la red o VPN autorizada por el firewall.

## 9. Habilitar correos de compromisos

Al guardar una actividad en el paso 3, el portal toma el correo del responsable desde `tbl_usuario_nc.email` y copia al usuario relacionado mediante `tbl_usuario_nc.jefe_id`. El navegador solo envía el identificador del responsable; no puede definir direcciones arbitrarias. El mensaje se construye en texto plano y HTML, y se entrega ejecutando `sendmail` en el servidor corporativo a través de SSH.

Complete estas variables en `.env`:

```dotenv
CORREO_COMPROMISOS_ENABLED=False
CORREO_SSH_HOST=172.19.30.62
CORREO_SSH_PORT=22
CORREO_SSH_USER=usr_mds
CORREO_SSH_PASSWORD_FILE=secrets/correo_ssh_password.txt
CORREO_SSH_TIMEOUT=10
CORREO_SSH_KNOWN_HOSTS=secrets/correo_known_hosts
CORREO_REMITENTE_NOMBRE=Portal Claro - Gestión de No Conformidades
CORREO_REMITENTE_EMAIL=portal-no-conformidades@claro.com.pe
PORTAL_PUBLIC_URL=http://172.19.194.219:8001
```

Confirme con Infraestructura el remitente autorizado antes de usar el valor del ejemplo. Cree el secreto sin mostrarlo ni escribirlo en Git:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\configurar_correo_windows.ps1" -ServiceAccount "claro\c27826"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\preparar_identidad_correo_windows.ps1" -ServiceAccount "claro\c27826"
```

La cuenta indicada debe ser la misma que inicia el portal. El script guarda la contraseña en `secrets\correo_ssh_password.txt` y restringe sus ACL. Después:

1. Mantenga `CORREO_COMPROMISOS_ENABLED=False` durante la instalación y las pruebas funcionales ordinarias.
2. Compruebe que cada responsable tenga un correo válido y, cuando corresponda, un jefe activo con correo.
3. Autorice una prueba controlada con una actividad de prueba.
4. Cambie `CORREO_COMPROMISOS_ENABLED=True` y reinicie el portal.

El segundo script obtiene una vez la clave pública del servidor SSH y la guarda con ACL de solo lectura en `secrets\correo_known_hosts`. El portal nunca escribe ese archivo durante un envío. Una identidad distinta para el mismo host bloquea el correo y exige revisión manual. Un registro `CORREO_COMPROMISO_ACEPTADO` significa que `sendmail` devolvió código 0. No confirma que Outlook haya entregado finalmente el mensaje al buzón. Los intentos fallidos o inciertos quedan en `tbl_historial_hallazgo_nc` y no eliminan el compromiso guardado.

## Actualizar desde Git

Detenga el servicio web, respalde `.env` y `secrets`, y ejecute:

```powershell
git fetch --all --prune
git pull --ff-only
powershell -ExecutionPolicy Bypass -File scripts\instalar_windows_oracle.ps1
.\.venv\Scripts\python.exe run.py check
```

Solo reinicie el portal si `run.py check` termina correctamente. Si el nuevo código requiere cambios de modelo, primero debe existir un SQL Oracle revisado y ejecutado por el DBA. `manage.py` bloquea `migrate`, `makemigrations`, `sqlmigrate`, `squashmigrations`, `test` y `flush` cuando `DB_ENGINE=oracle`.

## Las 24 tablas

| Grupo | Tablas | Uso |
|---|---|---|
| Identidad | `tbl_usuario_nc`, `tbl_usuario_rol_nc` | Cuentas, perfil, contraseñas cifradas y roles. |
| Organización | `tbl_proceso_nc`, `tbl_proceso_validador_nc`, `tbl_subproceso_nc` | Procesos, responsables, validadores y subprocesos. |
| Configuración | `tbl_catalogo_nc`, `tbl_configuracion_impacto_nc`, `tbl_configuracion_urgencia_nc`, `tbl_matriz_prioridad_nc`, `tbl_pregunta_causa_nc` | Catálogos y reglas editables de impacto, urgencia, prioridad y causa raíz. |
| Hallazgo | `tbl_registro_general_nc`, `tbl_ciclo_tratamiento_nc`, `tbl_correlativo_sac_nc`, `tbl_pbi_nc` | Registro principal, ciclos, numeración y referencias PBI. |
| Tratamiento | `tbl_actividad_nc`, `tbl_comunicacion_nc`, `tbl_evaluacion_eficacia_nc` | Acciones, seguimientos, comunicaciones y eficacia. |
| Evidencias | `tbl_evidencia_nc`, `tbl_archivo_evidencia_nc` | Metadatos, hash y contenido BLOB completo de cada archivo. |
| Trazabilidad | `tbl_historial_hallazgo_nc`, `tbl_auditoria_administracion_nc`, `tbl_notificacion_nc` | Historial funcional, auditoría administrativa y avisos internos. |
| Django | `tbl_django_session_nc`, `tbl_django_migrations_nc` | Sesiones autenticadas y línea base de compatibilidad del esquema. |

El inventario exacto de columnas y relaciones está en `docs/oracle_usrfact/manifest_esquema.json`. El instalador contiene 44 claves foráneas, identidades, índices, restricciones, triggers y datos maestros.

## Validación final de producción

La preparación local no sustituye una prueba contra Oracle real. Antes del pase deben completarse en homologación:

1. Los 11 triggers reparados y los 96 permisos de `USRFACSOP` validados en el esquema existente.
2. `run.py check` con la cuenta DML real.
3. Inicio de Waitress y acceso HTTP desde el proxy.
4. Creación, tratamiento, evidencia BLOB, evaluación, cierre y descarga de plantillas de un caso de prueba.
5. Confirmación de HTTPS, respaldo/restauración, monitoreo y rotación de secretos.

### Instalaciones con `UK_CAT_CLASE_VALOR_NC`

El portal admite tanto el índice condicional del instalador oficial como una instalación existente con `UK_CAT_CLASE_VALOR_NC UNIQUE (clase, valor)`. En el segundo caso, `seed_initial_data` completa mediante DML los identificadores técnicos de Tipo, Fuente, Prioridad y Categoría antes de crear los registros faltantes. Esos números no se muestran ni se interpretan como niveles de negocio; los niveles continúan siendo exclusivamente Impacto y Urgencia.

No se requiere que `USRFACT` altere la tabla. Con la cuenta de aplicación `USRFACSOP`, ejecute:

```powershell
.\.venv\Scripts\python.exe manage.py seed_initial_data
.\.venv\Scripts\python.exe run.py check
```

El archivo `docs/oracle_usrfact/12_reparar_indice_catalogo_existente.sql` queda como normalización opcional para el propietario del esquema, pero no es necesario para instalar ni arrancar el portal.

### Actualizar Proceso, Subproceso y Actividad de identificación

Después de actualizar el código en un servidor que ya tiene datos, ejecute con
la cuenta de aplicación `USRFACSOP`:

```powershell
.\.venv\Scripts\python.exe manage.py sincronizar_catalogo_identificacion
.\.venv\Scripts\python.exe run.py check
```

El primer comando usa únicamente `SELECT`, `INSERT` y `UPDATE`. Activa
`Facturacion` con sus tres subprocesos y 18 actividades, e inactiva las
opciones anteriores sin borrarlas para conservar los hallazgos históricos. Es
idempotente: puede repetirse sin duplicar filas.

Las actividades se guardan en `USRFACT.tbl_catalogo_nc` y pueden crearse,
editarse, activarse o inactivarse desde **Administración > Catálogos >
Actividades**. Esta función reutiliza las tablas instaladas y no ejecuta DDL ni
requiere migraciones nuevas.
