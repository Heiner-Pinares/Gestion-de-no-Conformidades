"""Prueba Active Directory sin crear ni modificar usuarios del portal."""
from getpass import getpass

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.domain_auth import (
    CODIGO_DOMINIO_RE,
    DominioNoDisponible,
    normalizar_codigo,
    validador_dominio,
)


class Command(BaseCommand):
    help = "Valida de forma segura una credencial de AD sin guardar la contraseña ni vincular usuarios."

    def add_arguments(self, parser):
        parser.add_argument("--codigo", required=True, help="Código C/E del usuario piloto.")

    def handle(self, *args, **options):
        codigo = normalizar_codigo(options["codigo"])
        if not CODIGO_DOMINIO_RE.fullmatch(codigo):
            raise CommandError("El código debe tener el formato C12345 o E12345.")
        clave = getpass(f"Contraseña de Windows para {codigo} (no se mostrará): ")
        if not clave:
            raise CommandError("La contraseña no puede estar vacía.")
        try:
            resultado = validador_dominio().validar(codigo, clave)
        except DominioNoDisponible as error:
            raise CommandError(
                "Active Directory no respondió. Revise red, DNS, puerto y configuración LDAP."
            ) from error
        finally:
            clave = None
        if not resultado.ok:
            mensajes = {
                "CUENTA_BLOQUEADA": "La cuenta está bloqueada.",
                "CUENTA_DESHABILITADA": "La cuenta está deshabilitada.",
                "CLAVE_VENCIDA": "La contraseña está vencida o debe cambiarse.",
                "USUARIO_NO_ENCONTRADO": "El usuario no fue encontrado en el directorio.",
                "CREDENCIALES": "Las credenciales no fueron aceptadas.",
            }
            raise CommandError(mensajes.get(resultado.motivo, "La validación fue rechazada."))
        correo = resultado.correo or "sin correo informado por AD"
        self.stdout.write(self.style.SUCCESS(
            f"OK DIRECTORIO: {codigo} fue validado; correo: {correo}. "
            "No se modificó la base de datos."
        ))
