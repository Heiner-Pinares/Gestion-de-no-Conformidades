"""Comprobaciones de despliegue de Active Directory."""
from pathlib import Path

from django.conf import settings
from django.core.checks import Error, Warning, register


@register()
def comprobar_directorio(app_configs, **kwargs):
    if not settings.LDAP_ENABLED:
        return []
    resultados = []
    try:
        import ldap3  # noqa: F401
    except ImportError:
        resultados.append(Error(
            "Falta ldap3; Active Directory no puede autenticar usuarios.",
            hint="Ejecute scripts\\instalar_windows_oracle.ps1 para actualizar dependencias.",
            id="accounts.E001",
        ))
    try:
        from Crypto.Hash import MD4  # noqa: F401
    except ImportError:
        resultados.append(Error(
            "Falta pycryptodome; NTLM no puede validar las credenciales del dominio.",
            hint="Ejecute scripts\\instalar_windows_oracle.ps1 para actualizar dependencias.",
            id="accounts.E002",
        ))
    if not settings.LDAP_HOST or not settings.LDAP_DOMINIO_NETBIOS or not settings.LDAP_BASE_DN:
        resultados.append(Error(
            "La configuración de Active Directory está incompleta.",
            hint="Revise LDAP_HOST, LDAP_DOMINIO_NETBIOS y LDAP_BASE_DN.",
            id="accounts.E003",
        ))
    if settings.LDAP_MODO == "plano" and not settings.DEBUG:
        resultados.append(Warning(
            "LDAP usa el puerto 389 sin TLS; las credenciales dependen de la protección de la red corporativa.",
            hint="Solicite LDAPS o StartTLS a TI y configure LDAP_CA_CERT.",
            id="accounts.W001",
        ))
    if settings.LDAP_CA_CERT and not Path(settings.LDAP_CA_CERT).is_file():
        resultados.append(Error(
            f"No existe el certificado LDAP configurado: {settings.LDAP_CA_CERT}",
            id="accounts.E004",
        ))
    if settings.MICROSOFT_SSO_ENABLED:
        resultados.append(Error(
            "Active Directory y Microsoft SSO no pueden estar habilitados al mismo tiempo.",
            hint="Mantenga MICROSOFT_SSO_ENABLED=False cuando LDAP_ENABLED=True.",
            id="accounts.E005",
        ))
    return resultados
