"""Autenticación del Portal NC contra Active Directory de Claro.

La contraseña se valida por LDAP/NTLM y nunca se almacena. La vinculación
reutiliza el ``Usuario.pk`` existente para conservar hallazgos, compromisos,
roles, jefatura y auditoría. Ante una coincidencia ambigua se bloquea el acceso
en vez de crear una segunda cuenta.
"""
from __future__ import annotations

import logging
import re
import ssl
from dataclasses import dataclass

from django.conf import settings
from django.contrib.auth.backends import BaseBackend, ModelBackend
from django.db import transaction
from django.db.models import Q

from .models import Usuario


log = logging.getLogger(__name__)
CODIGO_DOMINIO_RE = re.compile(r"^[CE]\d{5}$", re.IGNORECASE)
PREFIJO_IDENTIDAD = "ldap"


class DominioNoDisponible(Exception):
    """El directorio no pudo atender la validación."""


class VinculacionDirectorioError(Exception):
    """La identidad es válida, pero no se puede vincular de forma inequívoca."""


@dataclass(frozen=True)
class ResultadoDominio:
    ok: bool
    motivo: str
    nombres: str = ""
    apellidos: str = ""
    correo: str = ""


def normalizar_codigo(valor):
    codigo = str(valor or "").strip()
    if "\\" in codigo:
        codigo = codigo.rsplit("\\", 1)[-1]
    if "@" in codigo:
        codigo = codigo.split("@", 1)[0]
    return codigo.upper()


def identidad_directorio(codigo):
    codigo = normalizar_codigo(codigo)
    if not CODIGO_DOMINIO_RE.fullmatch(codigo):
        raise ValueError("El código de directorio debe tener el formato C12345 o E12345.")
    dominio = settings.LDAP_DOMINIO_NETBIOS.strip().upper()
    return f"{PREFIJO_IDENTIDAD}:{dominio}:{codigo}"


def codigo_identidad_directorio(valor):
    partes = str(valor or "").split(":")
    if len(partes) != 3 or partes[0].casefold() != PREFIJO_IDENTIDAD:
        return None
    codigo = normalizar_codigo(partes[2])
    return codigo if CODIGO_DOMINIO_RE.fullmatch(codigo) else None


def es_identificador_corporativo(identificador):
    valor = str(identificador or "").strip()
    if CODIGO_DOMINIO_RE.fullmatch(normalizar_codigo(valor)):
        return True
    if "@" not in valor:
        return False
    return valor.casefold().rsplit("@", 1)[-1] in settings.DOMINIOS_CORREO_CLARO


def _usuarios_por_identificador(identificador):
    valor = str(identificador or "").strip()
    if not valor:
        return []
    return list(
        Usuario.objects.filter(Q(username__iexact=valor) | Q(email__iexact=valor))
        .only("pk", "corporate_identifier", "is_active")
        .order_by("pk")
    )


def _codigo_desde_identificador(identificador):
    valor = str(identificador or "").strip()
    directo = normalizar_codigo(valor)
    if CODIGO_DOMINIO_RE.fullmatch(directo):
        return directo
    usuarios = _usuarios_por_identificador(valor)
    codigos = {
        codigo
        for codigo in (codigo_identidad_directorio(u.corporate_identifier) for u in usuarios)
        if codigo
    }
    return next(iter(codigos)) if len(codigos) == 1 else None


class ValidadorLDAP:
    """Valida credenciales y obtiene atributos públicos mediante ldap3."""

    SUBCODIGOS = {
        "775": "CUENTA_BLOQUEADA",
        "533": "CUENTA_DESHABILITADA",
        "701": "CUENTA_DESHABILITADA",
        "532": "CLAVE_VENCIDA",
        "773": "CLAVE_VENCIDA",
        "52e": "CREDENCIALES",
        "525": "CREDENCIALES",
    }

    def validar(self, codigo, clave):
        try:
            from ldap3 import NTLM, Connection, Server, Tls
            from ldap3.core.exceptions import LDAPException
            from ldap3.utils.conv import escape_filter_chars
        except ImportError as exc:
            log.error("Faltan dependencias para autenticar contra Active Directory")
            raise DominioNoDisponible("LDAP_NO_INSTALADO") from exc

        conexion = None
        try:
            modo = settings.LDAP_MODO
            tls = None
            if modo in {"starttls", "ldaps"}:
                tls = Tls(
                    validate=ssl.CERT_REQUIRED,
                    ca_certs_file=settings.LDAP_CA_CERT or None,
                )
            servidor = Server(
                settings.LDAP_HOST,
                port=636 if modo == "ldaps" else 389,
                use_ssl=modo == "ldaps",
                tls=tls,
                connect_timeout=settings.LDAP_TIMEOUT_CONEXION,
            )
            conexion = Connection(
                servidor,
                user=f"{settings.LDAP_DOMINIO_NETBIOS}\\{codigo}",
                password=clave,
                authentication=NTLM,
                receive_timeout=settings.LDAP_TIMEOUT_RESPUESTA,
                auto_bind=False,
                raise_exceptions=False,
            )
            conexion.open()
            if modo == "starttls" and not conexion.start_tls():
                raise DominioNoDisponible("LDAP_STARTTLS")
            if not conexion.bind():
                mensaje = str((conexion.result or {}).get("message", "")).lower()
                motivo = next(
                    (
                        valor
                        for subcodigo, valor in self.SUBCODIGOS.items()
                        if f"data {subcodigo}" in mensaje
                    ),
                    "CREDENCIALES",
                )
                return ResultadoDominio(False, motivo)
            encontrado = conexion.search(
                settings.LDAP_BASE_DN,
                f"(sAMAccountName={escape_filter_chars(codigo)})",
                attributes=["givenName", "sn", "mail", "displayName", "userAccountControl"],
            )
            if not encontrado or not conexion.entries:
                return ResultadoDominio(False, "USUARIO_NO_ENCONTRADO")
            if len(conexion.entries) != 1:
                log.error("Active Directory devolvió una identidad no inequívoca")
                raise DominioNoDisponible("LDAP_IDENTIDAD_AMBIGUA")
            entrada = conexion.entries[0]

            def valor(atributo):
                return (getattr(entrada, atributo).value if atributo in entrada else None) or ""

            if int(valor("userAccountControl") or 0) & 2:
                return ResultadoDominio(False, "CUENTA_DESHABILITADA")
            nombres = str(valor("givenName")).strip()
            apellidos = str(valor("sn")).strip()
            if not nombres:
                partes = str(valor("displayName")).strip().split()
                nombres = partes[0] if partes else ""
                apellidos = " ".join(partes[1:])
            return ResultadoDominio(
                True,
                "OK",
                nombres=nombres,
                apellidos=apellidos,
                correo=str(valor("mail")).strip().lower(),
            )
        except DominioNoDisponible:
            raise
        except (LDAPException, OSError, ssl.SSLError, ValueError) as exc:
            log.warning("Active Directory no disponible: %s", type(exc).__name__)
            raise DominioNoDisponible(type(exc).__name__) from None
        finally:
            if conexion is not None:
                try:
                    conexion.unbind()
                except Exception:
                    pass


def validador_dominio():
    return ValidadorLDAP()


class ClaroDirectoryBackend(BaseBackend):
    """Autentica en AD y conserva la identidad interna ya relacionada."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        if not settings.LDAP_ENABLED:
            return None
        identificador = username or kwargs.get("identificador")
        codigo = _codigo_desde_identificador(identificador)
        if not codigo:
            return None
        resultado = validador_dominio().validar(codigo, password or "")
        if not resultado.ok:
            log.info("Active Directory rechazó una autenticación: %s", resultado.motivo)
            return None
        return self._sincronizar(codigo, resultado)

    @staticmethod
    def _seleccionar_candidato(codigo, resultado):
        identidad = identidad_directorio(codigo)
        vinculados = list(
            Usuario.objects.select_for_update().filter(corporate_identifier=identidad)
        )
        if len(vinculados) > 1:
            raise VinculacionDirectorioError(
                "La identidad corporativa está duplicada. Contacta al administrador."
            )
        if vinculados:
            return vinculados[0], identidad

        por_codigo = list(
            Usuario.objects.select_for_update().filter(username__iexact=codigo)
        )
        correo = resultado.correo.strip().lower()
        por_correo = list(
            Usuario.objects.select_for_update().filter(email__iexact=correo)
        ) if correo else []
        candidatos = {usuario.pk: usuario for usuario in [*por_codigo, *por_correo]}
        incompatibles = [
            usuario
            for usuario in candidatos.values()
            if codigo_identidad_directorio(usuario.corporate_identifier)
            and usuario.corporate_identifier != identidad
        ]
        if incompatibles:
            raise VinculacionDirectorioError(
                "La cuenta encontrada ya está vinculada a otra identidad corporativa."
            )
        compatibles = [
            usuario
            for usuario in candidatos.values()
            if not codigo_identidad_directorio(usuario.corporate_identifier)
            or usuario.corporate_identifier == identidad
        ]
        if len(compatibles) > 1:
            raise VinculacionDirectorioError(
                "Hay más de una cuenta del portal que coincide con tu identidad. "
                "Contacta al administrador para unificarla."
            )
        if len(compatibles) == 1:
            return compatibles[0], identidad
        if not settings.LDAP_AUTO_CREATE_USERS:
            raise VinculacionDirectorioError(
                "Tu cuenta de dominio es válida, pero aún no está habilitada en el Portal NC."
            )
        return None, identidad

    @classmethod
    def _sincronizar(cls, codigo, resultado):
        with transaction.atomic():
            user, identidad = cls._seleccionar_candidato(codigo, resultado)
            creado = user is None
            if creado:
                user = Usuario(username=codigo, is_active=True, roles=["USUARIO"])
            elif not user.is_active:
                raise VinculacionDirectorioError(
                    "La cuenta del portal está desactivada. Contacta al administrador."
                )

            identidad_anterior = user.corporate_identifier
            user.corporate_identifier = identidad
            if resultado.nombres:
                user.first_name = resultado.nombres[:150]
            if resultado.apellidos:
                user.last_name = resultado.apellidos[:150]
            if resultado.correo:
                user.email = resultado.correo[:254]
            user.set_unusable_password()
            user.save()

            if creado:
                user.set_roles(["USUARIO"])
            if identidad_anterior != identidad:
                from apps.catalogos.models import AuditoriaAdministracion

                AuditoriaAdministracion.objects.create(
                    usuario=user,
                    entidad="Usuario",
                    objeto=str(user.pk),
                    accion="vincular_directorio",
                    antes={"corporate_identifier": identidad_anterior or ""},
                    despues={"corporate_identifier": identidad},
                )
        return user

    def get_user(self, user_id):
        try:
            user = Usuario.objects.get(pk=user_id)
        except Usuario.DoesNotExist:
            return None
        if settings.LDAP_ENABLED and not codigo_identidad_directorio(
            user.corporate_identifier
        ):
            return None
        return user if user.is_active else None


class PortalLocalBackend(ModelBackend):
    """Permite cuentas locales, pero nunca omite AD para una cuenta vinculada."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        identificador = username or kwargs.get(Usuario.USERNAME_FIELD)
        if settings.LDAP_ENABLED:
            if es_identificador_corporativo(identificador):
                return None
            usuarios = _usuarios_por_identificador(identificador)
            if any(codigo_identidad_directorio(u.corporate_identifier) for u in usuarios):
                return None
            if not settings.LDAP_ALLOW_LOCAL_ACCOUNTS:
                return None
        return super().authenticate(request, username=username, password=password, **kwargs)

    def get_user(self, user_id):
        user = super().get_user(user_id)
        if user is None or not settings.LDAP_ENABLED:
            return user
        if codigo_identidad_directorio(user.corporate_identifier):
            return None
        return user if settings.LDAP_ALLOW_LOCAL_ACCOUNTS else None
