"""Fusiona un usuario duplicado sin alterar el historial del usuario principal."""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.accounts.models import Usuario
from apps.catalogos.models import AuditoriaAdministracion, Proceso


RELACIONES_TRASLADABLES = {
    "accounts.UsuarioRol",
    "catalogos.ProcesoValidador",
}
CAMPOS_PERFIL = ("first_name", "last_name", "area", "gerencia", "direccion", "cargo")


def correo_normalizado(valor):
    return str(valor or "").strip().casefold()


def cantidad_relacion(usuario, relacion):
    """Cuenta de forma segura una relación inversa del usuario."""
    try:
        objeto = getattr(usuario, relacion.get_accessor_name())
        return objeto.count() if hasattr(objeto, "count") else int(objeto is not None)
    except relacion.related_model.DoesNotExist:
        return 0


class Command(BaseCommand):
    help = (
        "Consolida un usuario duplicado en el usuario principal, preservando el ID "
        "principal, sus hallazgos y todo su historial."
    )

    def add_arguments(self, parser):
        parser.add_argument("--principal-id", type=int, required=True)
        parser.add_argument("--duplicado-id", type=int, required=True)
        parser.add_argument(
            "--ejecutado-por",
            help="Username del administrador responsable de la fusión.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Valida y muestra el plan sin modificar la base de datos.",
        )

    def handle(self, *args, **options):
        principal_id = options["principal_id"]
        duplicado_id = options["duplicado_id"]
        if principal_id == duplicado_id:
            raise CommandError("El usuario principal y el duplicado no pueden ser el mismo.")

        with transaction.atomic():
            usuarios = {
                usuario.pk: usuario
                for usuario in Usuario.objects.select_for_update()
                .filter(pk__in=[principal_id, duplicado_id])
                .order_by("pk")
            }
            if principal_id not in usuarios:
                raise CommandError(f"No existe el usuario principal ID={principal_id}.")
            if duplicado_id not in usuarios:
                raise CommandError(f"No existe el usuario duplicado ID={duplicado_id}.")
            principal = usuarios[principal_id]
            duplicado = usuarios[duplicado_id]

            self.validar(principal, duplicado)
            procesos = list(
                Proceso.objects.select_for_update()
                .filter(asignaciones_validacion__usuario_id=duplicado.pk)
                .order_by("pk")
            )
            roles_finales = sorted(set(principal.roles or []) | set(duplicado.roles or []))
            perfil_a_completar = {
                campo: getattr(duplicado, campo)
                for campo in CAMPOS_PERFIL
                if not getattr(principal, campo) and getattr(duplicado, campo)
            }
            if principal.jefe_id is None and duplicado.jefe_id not in (None, principal.pk, duplicado.pk):
                perfil_a_completar["jefe_id"] = duplicado.jefe_id

            resumen = (
                f"Principal ID={principal.pk} ({principal.username}); "
                f"duplicado ID={duplicado.pk} ({duplicado.username}); "
                f"roles finales={roles_finales}; procesos trasladados={len(procesos)}; "
                f"campos de perfil completados={sorted(perfil_a_completar)}."
            )
            if options["dry_run"]:
                self.stdout.write(self.style.SUCCESS(
                    "Validación correcta. " + resumen + " No se modificó la base de datos."
                ))
                return

            administrador = self.obtener_administrador(options.get("ejecutado_por"))
            antes = {
                "principal": self.instantanea(principal),
                "duplicado": self.instantanea(duplicado),
                "procesos_duplicado": [proceso.pk for proceso in procesos],
            }

            for proceso in procesos:
                validadores = set(proceso.validadores_ids or [])
                validadores.discard(duplicado.pk)
                validadores.add(principal.pk)
                proceso.validadores_ids = sorted(validadores)
                proceso.save(update_fields=["validadores_ids"])

            principal.roles = roles_finales
            for campo, valor in perfil_a_completar.items():
                setattr(principal, campo, valor)
            principal.save()

            duplicado.roles = []
            duplicado.email = ""
            duplicado.corporate_identifier = None
            duplicado.is_active = False
            duplicado.set_unusable_password()
            duplicado.save()

            AuditoriaAdministracion.objects.create(
                usuario=administrador,
                entidad="Usuario",
                objeto=str(principal.pk),
                accion="fusionar_usuario_duplicado",
                antes=antes,
                despues={
                    "principal": self.instantanea(principal),
                    "duplicado_archivado": self.instantanea(duplicado),
                    "procesos_principal": [proceso.pk for proceso in procesos],
                },
            )

        self.stdout.write(self.style.SUCCESS(
            "Fusión terminada. " + resumen + " El duplicado quedó inactivo y sin correo."
        ))

    def validar(self, principal, duplicado):
        correo_principal = correo_normalizado(principal.email)
        correo_duplicado = correo_normalizado(duplicado.email)
        if not correo_principal or correo_principal != correo_duplicado:
            raise CommandError(
                "Los usuarios solo pueden fusionarse si tienen el mismo correo corporativo."
            )
        if principal.corporate_identifier and duplicado.corporate_identifier:
            if principal.corporate_identifier != duplicado.corporate_identifier:
                raise CommandError("Los usuarios tienen identidades de directorio diferentes.")
        if duplicado.is_superuser and not principal.is_superuser:
            raise CommandError("No se puede absorber un superusuario en una cuenta común.")
        if duplicado.is_staff and not principal.is_staff:
            raise CommandError("No se puede absorber una cuenta staff en una cuenta común.")
        if principal.jefe_id == duplicado.pk:
            raise CommandError("El duplicado figura como jefe del principal; revise esa jerarquía primero.")

        relaciones_no_trasladables = []
        for relacion in duplicado._meta.related_objects:
            etiqueta = relacion.related_model._meta.label
            cantidad = cantidad_relacion(duplicado, relacion)
            if cantidad and etiqueta not in RELACIONES_TRASLADABLES:
                relaciones_no_trasladables.append(f"{etiqueta}: {cantidad}")
        if relaciones_no_trasladables:
            raise CommandError(
                "El usuario duplicado contiene información de negocio que no se fusionará "
                "automáticamente: " + ", ".join(relaciones_no_trasladables)
            )

    @staticmethod
    def obtener_administrador(username):
        if not username:
            raise CommandError("Para aplicar la fusión indique --ejecutado-por USUARIO_ADMIN.")
        try:
            administrador = Usuario.objects.get(username__iexact=username, is_active=True)
        except Usuario.DoesNotExist as error:
            raise CommandError("No existe el administrador activo indicado en --ejecutado-por.") from error
        if not (administrador.is_superuser or administrador.has_role("ADMINISTRADOR")):
            raise CommandError("La cuenta indicada en --ejecutado-por no es administradora.")
        return administrador

    @staticmethod
    def instantanea(usuario):
        return {
            "id": usuario.pk,
            "username": usuario.username,
            "email": usuario.email,
            "roles": list(usuario.roles or []),
            "activo": usuario.is_active,
            "corporate_identifier": usuario.corporate_identifier or "",
        }
