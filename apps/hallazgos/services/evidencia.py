import hashlib
import os
import warnings
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from PIL import Image, UnidentifiedImageError

from apps.accounts.permissions import puede_gestionar, puede_validar
from apps.hallazgos.models import ArchivoEvidencia, Evidencia
from .common import bloquear, ciclo_vigente, exigir, registrar

MAX_ARCHIVO = settings.MAX_EVIDENCE_SIZE
MAX_ARCHIVO_MB = MAX_ARCHIVO // (1024 * 1024)


def _leer_extremos(archivo, inicio=0, final=0):
    """Lee únicamente las zonas necesarias sin cargar todo el archivo."""
    archivo.seek(0)
    cabecera = archivo.read(inicio) if inicio else b""
    cola = b""
    if final:
        archivo.seek(max(0, archivo.size - final), os.SEEK_SET)
        cola = archivo.read(final)
    archivo.seek(0)
    return cabecera, cola


def validar_archivo(archivo):
    exigir(
        archivo is not None and 0 < archivo.size <= MAX_ARCHIVO,
        f"La evidencia debe pesar entre 1 byte y {MAX_ARCHIVO_MB} MB.",
    )
    extension = Path(archivo.name).suffix.lower()
    exigir(extension in {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".eml"},
           "Se admiten evidencias PDF, DOC, DOCX, XLS, XLSX, PPTX, PNG, JPEG y EML.")
    if extension == ".pdf":
        cabecera, cola = _leer_extremos(archivo, inicio=5, final=2048)
        exigir(cabecera == b"%PDF-" and b"%%EOF" in cola, "El contenido no corresponde a un PDF válido.")
        return "application/pdf"
    if extension in {".doc", ".xls"}:
        cabecera, _ = _leer_extremos(archivo, inicio=8)
        exigir(cabecera == bytes.fromhex("D0CF11E0A1B11AE1"), "El contenido no corresponde a un documento de Office válido.")
        return "application/msword" if extension == ".doc" else "application/vnd.ms-excel"
    if extension in {".docx", ".xlsx", ".pptx"}:
        try:
            archivo.seek(0)
            with zipfile.ZipFile(archivo) as paquete:
                nombres = set(paquete.namelist())
                exigir(paquete.testzip() is None, "El documento de Office está dañado o no es válido.")
        except (zipfile.BadZipFile, OSError) as exc:
            raise ValidationError("El documento de Office está dañado o no es válido.") from exc
        finally:
            archivo.seek(0)
        archivos_requeridos = {
            ".docx": "word/document.xml",
            ".xlsx": "xl/workbook.xml",
            ".pptx": "ppt/presentation.xml",
        }
        tipos_mime = {
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        }
        requerido = archivos_requeridos[extension]
        exigir("[Content_Types].xml" in nombres and requerido in nombres, "El contenido no coincide con la extensión del documento.")
        return tipos_mime[extension]
    if extension == ".eml":
        try:
            archivo.seek(0)
            mensaje = BytesParser(policy=policy.default).parse(archivo, headersonly=True)
        except (TypeError, ValueError, IndexError) as exc:
            raise ValidationError("El contenido no corresponde a un correo EML válido.") from exc
        finally:
            archivo.seek(0)
        cabeceras = ("from", "to", "subject", "date", "message-id")
        exigir(
            any(mensaje.get(cabecera) for cabecera in cabeceras) and not mensaje.defects,
            "El contenido no corresponde a un correo EML válido.",
        )
        return "message/rfc822"
    try:
        archivo.seek(0)
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(archivo) as imagen:
                formato = imagen.format
                imagen.verify()
        archivo.seek(0)
        exigir(formato in {"PNG", "JPEG"}, "El formato de imagen no está permitido.")
        exigir((formato == "PNG" and extension == ".png") or (formato == "JPEG" and extension in {".jpg", ".jpeg"}), "La extensión no coincide con el contenido de imagen.")
        return "image/png" if formato == "PNG" else "image/jpeg"
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValidationError("El contenido de imagen está dañado o no es seguro.") from exc
    finally:
        archivo.seek(0)


class EvidenciaService:
    @staticmethod
    @transaction.atomic
    def subir(*, usuario, hallazgo, archivo, descripcion="", accion=None, analisis=None, evaluacion=None, cierre=None):
        hallazgo = bloquear(hallazgo)
        exigir(hallazgo.estado not in {"CERRADO", "CANCELADO"}, "El hallazgo cerrado o cancelado no admite nuevas evidencias.")
        contextos = [c for c in (accion, analisis, evaluacion, cierre) if c is not None]
        exigir(len(contextos) <= 1, "Asocie la evidencia a un único contexto.")
        autor_borrador = hallazgo.estado in {"BORRADOR", "DEVUELTO"} and hallazgo.registrado_por_id == usuario.pk and usuario.has_perm("accounts.registrar_hallazgo")
        reportante = hallazgo.registrado_por_id == usuario.pk and usuario.has_perm("accounts.registrar_hallazgo")
        ejecutor = accion is not None and accion.responsable_id == usuario.pk and usuario.has_perm("accounts.registrar_hallazgo")
        ejecutor_plan = bool(
            cierre is not None
            and usuario.has_perm("accounts.registrar_hallazgo")
            and cierre.acciones.filter(responsable=usuario).exists()
        )
        administrador = usuario.has_perm("accounts.administrar_plataforma")
        if not (autor_borrador or reportante or puede_gestionar(usuario, hallazgo) or puede_validar(usuario, hallazgo) or ejecutor or ejecutor_plan or administrador):
            raise PermissionDenied("No tiene permiso para adjuntar evidencias a este caso.")
        if contextos:
            contexto = contextos[0]
            ciclo_contexto = contexto if contexto is analisis or contexto is cierre else contexto.ciclo
            exigir(ciclo_contexto.hallazgo_id == hallazgo.pk, "La evidencia no puede relacionarse con otro hallazgo.")
            vigente = ciclo_vigente(hallazgo)
            exigir(ciclo_contexto.pk == vigente.pk, "Los planes anteriores son históricos.")
            if analisis is not None:
                exigir(analisis.analisis_inicio is not None, "Inicie el análisis antes de adjuntar evidencia a él.")
        mime = validar_archivo(archivo)
        archivo.seek(0)
        contenido = archivo.read()
        archivo.seek(0)
        extension = Path(archivo.name).suffix.lower()
        evidencia = Evidencia(hallazgo=hallazgo, accion=accion, analisis=analisis, evaluacion=evaluacion,
            cierre=cierre, archivo=f"db/{uuid4().hex}{extension}", nombre_original=Path(archivo.name).name[:255], mime_type=mime,
            tamanio=archivo.size, subido_por=usuario, descripcion=descripcion)
        evidencia.full_clean()
        evidencia.save()
        ArchivoEvidencia.objects.create(
            evidencia=evidencia,
            contenido=contenido,
            sha256=hashlib.sha256(contenido).hexdigest(),
        )
        registrar(hallazgo, usuario, "EVIDENCIA", descripcion, metadata={"evidencia": evidencia.pk, "nombre": evidencia.nombre_original, "mime": mime, "tamanio": evidencia.tamanio})
        return evidencia
