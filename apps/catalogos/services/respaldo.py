"""Respaldo y restauración portátiles de los datos funcionales del portal.

El archivo no contiene secretos de infraestructura ni sesiones. Conserva las
claves primarias porque los JSON históricos del portal también guardan algunos
identificadores y deben seguir apuntando al mismo registro tras restaurar.
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from pathlib import PurePosixPath
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.core import serializers
from django.db import DEFAULT_DB_ALIAS, connections, transaction


FORMATO_RESPALDO = 1
MANIFESTO = "manifest.json"
ARCHIVOS_METADATA = "data/hallazgos.archivoevidencia.json"
MAXIMO_MANIFESTO = 2 * 1024 * 1024

# Orden de inserción: cada modelo aparece después de sus dependencias.
MODELOS = (
    "accounts.usuario",
    "accounts.usuariorol",
    "catalogos.catalogo",
    "catalogos.configuracionimpacto",
    "catalogos.configuracionurgencia",
    "catalogos.proceso",
    "catalogos.procesovalidador",
    "catalogos.subproceso",
    "catalogos.matrizprioridad",
    "catalogos.preguntacausa",
    "hallazgos.correlativosac",
    "hallazgos.hallazgo",
    "hallazgos.ciclotratamiento",
    "hallazgos.accion",
    "hallazgos.pbi",
    "hallazgos.evaluacioneficacia",
    "hallazgos.comunicacionhallazgo",
    "hallazgos.evidencia",
    "hallazgos.historialhallazgo",
    "hallazgos.notificacion",
    "catalogos.auditoriaadministracion",
)


class ErrorRespaldo(Exception):
    """El paquete no es íntegro, compatible o restaurable."""


@dataclass(frozen=True)
class ResultadoRestauracion:
    registros: int
    evidencias: int
    creado_en: str
    identificador: str


def _modelo(etiqueta):
    app_label, model_name = etiqueta.split(".", 1)
    return apps.get_model(app_label, model_name)


def _ruta_datos(etiqueta):
    return f"data/{etiqueta}.json"


def _json_bytes(valor):
    return json.dumps(
        valor,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _sha256(contenido):
    return hashlib.sha256(contenido).hexdigest()


def _firma_esquema():
    estructura = {}
    for etiqueta in (*MODELOS, "hallazgos.archivoevidencia"):
        modelo = _modelo(etiqueta)
        estructura[etiqueta] = [
            {
                "nombre": campo.name,
                "columna": campo.column,
                "tipo": campo.get_internal_type(),
                "nulo": campo.null,
            }
            for campo in modelo._meta.concrete_fields
            if not (etiqueta == "hallazgos.archivoevidencia" and campo.name == "contenido")
        ]
    return _sha256(_json_bytes(estructura))


def crear_respaldo(destino, *, using=DEFAULT_DB_ALIAS):
    """Escribe un ZIP desde una fotografía transaccional consistente."""
    conexion = connections[using]
    ya_estaba_en_transaccion = conexion.in_atomic_block
    with transaction.atomic(using=using):
        if not ya_estaba_en_transaccion:
            with conexion.cursor() as cursor:
                if conexion.vendor == "postgresql":
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                elif conexion.vendor == "oracle":
                    cursor.execute("SET TRANSACTION READ ONLY")
        return _crear_respaldo_en_transaccion(destino, using=using)


def _crear_respaldo_en_transaccion(destino, *, using):
    checksums = {}
    conteos = {}
    total_registros = 0
    with zipfile.ZipFile(
        destino,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
        allowZip64=True,
    ) as paquete:
        for etiqueta in MODELOS:
            modelo = _modelo(etiqueta)
            queryset = modelo._base_manager.using(using).order_by(modelo._meta.pk.name)
            contenido = serializers.serialize("json", queryset).encode("utf-8")
            ruta = _ruta_datos(etiqueta)
            paquete.writestr(ruta, contenido)
            checksums[ruta] = _sha256(contenido)
            cantidad = queryset.count()
            conteos[etiqueta] = cantidad
            total_registros += cantidad

        ArchivoEvidencia = _modelo("hallazgos.archivoevidencia")
        archivos = []
        for archivo in (
            ArchivoEvidencia._base_manager.using(using)
            .select_related("evidencia")
            .order_by("pk")
            .iterator()
        ):
            contenido = bytes(archivo.contenido)
            huella = _sha256(contenido)
            if archivo.sha256 and archivo.sha256.lower() != huella:
                raise ErrorRespaldo(
                    f"La evidencia {archivo.evidencia_id} no supera la comprobación SHA-256."
                )
            if archivo.evidencia.tamanio != len(contenido):
                raise ErrorRespaldo(
                    f"El tamaño registrado de la evidencia {archivo.evidencia_id} no coincide con su documento."
                )
            ruta = f"evidencias/{archivo.evidencia_id}-{archivo.pk}.bin"
            paquete.writestr(ruta, contenido)
            checksums[ruta] = huella
            archivos.append({
                "pk": archivo.pk,
                "evidencia_id": archivo.evidencia_id,
                "ruta": ruta,
                "sha256": huella,
                "tamanio": len(contenido),
            })

        Evidencia = _modelo("hallazgos.evidencia")
        if set(Evidencia._base_manager.using(using).values_list("pk", flat=True)) != {
            archivo["evidencia_id"] for archivo in archivos
        }:
            raise ErrorRespaldo(
                "Existen evidencias sin documento BLOB o documentos sin evidencia asociada."
            )

        metadata_archivos = _json_bytes(archivos)
        paquete.writestr(ARCHIVOS_METADATA, metadata_archivos)
        checksums[ARCHIVOS_METADATA] = _sha256(metadata_archivos)
        conteos["hallazgos.archivoevidencia"] = len(archivos)
        total_registros += len(archivos)

        manifiesto = {
            "formato": "portal-nc-respaldo",
            "version_formato": FORMATO_RESPALDO,
            "identificador": str(uuid4()),
            "creado_en": datetime.now(dt_timezone.utc).isoformat(),
            "firma_esquema": _firma_esquema(),
            "modelos": list(MODELOS),
            "conteos": conteos,
            "total_registros": total_registros,
            "total_evidencias": len(archivos),
            "checksums": checksums,
            "incluye": [
                "usuarios_y_roles",
                "catalogos_y_configuracion",
                "hallazgos_y_expedientes",
                "compromisos_y_seguimientos",
                "evaluaciones_y_comunicaciones",
                "auditoria",
                "evidencias_binarias",
            ],
            "excluye": ["sesiones", "secretos", "configuracion_env", "codigo_fuente"],
        }
        paquete.writestr(MANIFESTO, _json_bytes(manifiesto))
    return manifiesto


def _validar_nombre_zip(nombre):
    ruta = PurePosixPath(nombre)
    return bool(
        nombre
        and "\\" not in nombre
        and not ruta.is_absolute()
        and ".." not in ruta.parts
        and not nombre.endswith("/")
    )


def _leer_json(paquete, ruta, *, limite=None):
    info = paquete.getinfo(ruta)
    if limite is not None and info.file_size > limite:
        raise ErrorRespaldo(f"El archivo interno {ruta} supera el tamaño permitido.")
    try:
        return json.loads(paquete.read(ruta).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ErrorRespaldo(f"El archivo interno {ruta} no contiene JSON válido.") from error


def _abrir_y_validar(origen):
    try:
        origen.seek(0)
        paquete = zipfile.ZipFile(origen, mode="r", allowZip64=True)
    except (OSError, zipfile.BadZipFile) as error:
        raise ErrorRespaldo("El archivo seleccionado no es un respaldo ZIP válido del Portal NC.") from error

    try:
        informaciones = paquete.infolist()
        nombres = [info.filename for info in informaciones]
        if len(nombres) != len(set(nombres)) or any(not _validar_nombre_zip(n) for n in nombres):
            raise ErrorRespaldo("El respaldo contiene rutas internas inseguras o duplicadas.")
        if MANIFESTO not in nombres:
            raise ErrorRespaldo("El respaldo no contiene manifest.json.")
        if any(info.flag_bits & 0x1 for info in informaciones):
            raise ErrorRespaldo("No se admiten archivos ZIP cifrados.")
        maximo = getattr(settings, "MAX_BACKUP_UNCOMPRESSED_SIZE", 20 * 1024**3)
        if sum(info.file_size for info in informaciones) > maximo:
            raise ErrorRespaldo("El contenido descomprimido del respaldo supera el límite configurado.")

        manifiesto = _leer_json(paquete, MANIFESTO, limite=MAXIMO_MANIFESTO)
        if manifiesto.get("formato") != "portal-nc-respaldo" or manifiesto.get("version_formato") != FORMATO_RESPALDO:
            raise ErrorRespaldo("El respaldo pertenece a otro formato o versión del portal.")
        if manifiesto.get("firma_esquema") != _firma_esquema():
            raise ErrorRespaldo(
                "El respaldo no corresponde a la misma versión de estructura del Portal NC."
            )
        if tuple(manifiesto.get("modelos", [])) != MODELOS:
            raise ErrorRespaldo("La lista de modelos del respaldo está incompleta o alterada.")
        checksums = manifiesto.get("checksums")
        if not isinstance(checksums, dict):
            raise ErrorRespaldo("El respaldo no contiene el inventario de integridad.")
        esperados = set(checksums) | {MANIFESTO}
        if set(nombres) != esperados:
            raise ErrorRespaldo("El contenido del respaldo no coincide con su inventario.")
        for ruta, esperado in checksums.items():
            contenido = paquete.read(ruta)
            if _sha256(contenido) != esperado:
                raise ErrorRespaldo(f"El archivo interno {ruta} está dañado o fue modificado.")

        conteos = manifiesto.get("conteos", {})
        for etiqueta in MODELOS:
            ruta = _ruta_datos(etiqueta)
            registros = _leer_json(paquete, ruta)
            if not isinstance(registros, list) or len(registros) != conteos.get(etiqueta):
                raise ErrorRespaldo(f"El conteo del modelo {etiqueta} no coincide.")
            if any(registro.get("model") != etiqueta for registro in registros):
                raise ErrorRespaldo(f"El archivo de {etiqueta} contiene registros de otro modelo.")

        archivos = _leer_json(paquete, ARCHIVOS_METADATA)
        if not isinstance(archivos, list) or len(archivos) != conteos.get("hallazgos.archivoevidencia"):
            raise ErrorRespaldo("El inventario de evidencias no coincide con el manifiesto.")
        rutas_archivos = set()
        evidencias = set()
        pks = set()
        for archivo in archivos:
            ruta = archivo.get("ruta")
            if (
                not isinstance(ruta, str)
                or ruta not in checksums
                or ruta in rutas_archivos
                or archivo.get("pk") in pks
                or archivo.get("evidencia_id") in evidencias
            ):
                raise ErrorRespaldo("El inventario de evidencias contiene duplicados o rutas inválidas.")
            contenido = paquete.read(ruta)
            if len(contenido) != archivo.get("tamanio") or _sha256(contenido) != archivo.get("sha256"):
                raise ErrorRespaldo(f"La evidencia {archivo.get('evidencia_id')} está dañada.")
            rutas_archivos.add(ruta)
            evidencias.add(archivo.get("evidencia_id"))
            pks.add(archivo.get("pk"))

        datos_evidencias = _leer_json(paquete, _ruta_datos("hallazgos.evidencia"))
        if {registro.get("pk") for registro in datos_evidencias} != evidencias:
            raise ErrorRespaldo("No todas las evidencias tienen su documento binario correspondiente.")

        usuarios = _leer_json(paquete, _ruta_datos("accounts.usuario"))
        if not any(
            registro.get("fields", {}).get("is_active")
            and (
                registro.get("fields", {}).get("is_superuser")
                or "ADMINISTRADOR" in (registro.get("fields", {}).get("roles") or [])
            )
            for registro in usuarios
        ):
            raise ErrorRespaldo("El respaldo no contiene un administrador activo; no es seguro restaurarlo.")
        return paquete, manifiesto, archivos
    except ErrorRespaldo:
        paquete.close()
        raise
    except Exception as error:
        paquete.close()
        raise ErrorRespaldo("El respaldo está incompleto, dañado o no puede leerse.") from error


def _restaurar_modelo(paquete, etiqueta, *, using):
    contenido = paquete.read(_ruta_datos(etiqueta)).decode("utf-8")
    if etiqueta in {"accounts.usuariorol", "catalogos.procesovalidador"}:
        # Algunas instalaciones PostgreSQL históricas tienen triggers que
        # reconstruyen estas tablas espejo al insertar usuarios/procesos. En
        # Oracle la sincronización la hace Django. Se acepta el espejo ya
        # creado cuando representa exactamente la misma relación.
        modelo = _modelo(etiqueta)
        campos_unicos = (
            ("usuario_id", "rol")
            if etiqueta == "accounts.usuariorol"
            else ("proceso_id", "usuario_id")
        )
        cantidad = 0
        for objeto in serializers.deserialize("json", contenido, using=using):
            filtros = {campo: getattr(objeto.object, campo) for campo in campos_unicos}
            if not modelo._base_manager.using(using).filter(**filtros).exists():
                objeto.save(using=using)
            cantidad += 1
        return cantidad
    if etiqueta != "accounts.usuario":
        cantidad = 0
        for objeto in serializers.deserialize("json", contenido, using=using):
            objeto.save(using=using)
            cantidad += 1
        return cantidad

    # La relación jefe es autorreferencial: primero se insertan todos los
    # usuarios y después se enlazan para que el orden de sus IDs sea irrelevante.
    registros = json.loads(contenido)
    jefaturas = {}
    for registro in registros:
        jefaturas[registro["pk"]] = registro["fields"].get("jefe")
        registro["fields"]["jefe"] = None
    temporal = json.dumps(registros, ensure_ascii=False)
    for objeto in serializers.deserialize("json", temporal, using=using):
        objeto.save(using=using)
    Usuario = _modelo("accounts.usuario")
    for usuario_id, jefe_id in jefaturas.items():
        if jefe_id is not None:
            Usuario._base_manager.using(using).filter(pk=usuario_id).update(jefe_id=jefe_id)
    return len(registros)


def restaurar_respaldo(origen, *, using=DEFAULT_DB_ALIAS):
    """Valida y reemplaza los datos funcionales en una sola transacción."""
    paquete, manifiesto, archivos = _abrir_y_validar(origen)
    ArchivoEvidencia = _modelo("hallazgos.archivoevidencia")
    try:
        with transaction.atomic(using=using):
            # Los hijos se eliminan antes que los padres para respetar PROTECT.
            ArchivoEvidencia._base_manager.using(using).all().delete()
            for etiqueta in reversed(MODELOS):
                _modelo(etiqueta)._base_manager.using(using).all().delete()

            total = 0
            for etiqueta in MODELOS:
                total += _restaurar_modelo(paquete, etiqueta, using=using)

            for archivo in archivos:
                contenido = paquete.read(archivo["ruta"])
                objeto = ArchivoEvidencia(
                    pk=archivo["pk"],
                    evidencia_id=archivo["evidencia_id"],
                    contenido=contenido,
                    sha256=archivo["sha256"],
                )
                objeto.save_base(raw=True, using=using, force_insert=True)
                total += 1

            for etiqueta in MODELOS:
                esperado = manifiesto["conteos"][etiqueta]
                actual = _modelo(etiqueta)._base_manager.using(using).count()
                if actual != esperado:
                    raise ErrorRespaldo(
                        f"La comprobación final de {etiqueta} esperaba {esperado} registros y encontró {actual}."
                    )
            if ArchivoEvidencia._base_manager.using(using).count() != len(archivos):
                raise ErrorRespaldo("La comprobación final de evidencias no coincide.")
    except ErrorRespaldo:
        raise
    except Exception as error:
        raise ErrorRespaldo(
            "La base de datos rechazó la restauración. No se aplicó ningún cambio. "
            f"Detalle técnico: {error}"
        ) from error
    finally:
        paquete.close()

    return ResultadoRestauracion(
        registros=total,
        evidencias=len(archivos),
        creado_en=manifiesto["creado_en"],
        identificador=manifiesto["identificador"],
    )
