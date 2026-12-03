"""Vincula en bloque códigos C/E sin cambiar IDs ni datos de negocio."""
from pathlib import Path

from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models.functions import Lower

from apps.accounts.domain_auth import (
    CODIGO_DOMINIO_RE, codigo_identidad_directorio, identidad_directorio,
    normalizar_codigo,
)
from apps.accounts.management.commands.importar_usuarios_operaciones import leer_xlsx
from apps.accounts.models import Usuario
from apps.catalogos.models import AuditoriaAdministracion


class Command(BaseCommand):
    help = (
        "Vincula usuarios existentes con Active Directory mediante el XLSX de "
        "Operaciones, sin crear cuentas ni modificar roles, perfiles o relaciones."
    )

    def add_arguments(self, parser):
        parser.add_argument("archivo", type=Path)
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Valida todas las coincidencias sin guardar cambios.",
        )
        parser.add_argument(
            "--ejecutado-por",
            help="Username del administrador responsable de la vinculación.",
        )
        parser.add_argument(
            "--cerrar-sesiones", action="store_true",
            help="Cierra todas las sesiones después de vincular para exigir un nuevo acceso.",
        )

    def handle(self, *args, **options):
        filas_excel = iter(leer_xlsx(options["archivo"]))
        try:
            cabecera = [str(valor).strip() for valor in next(filas_excel)]
        except StopIteration as error:
            raise CommandError("El XLSX está vacío.") from error
        columnas = {
            "codigo": "Cod. Comunicación",
            "email": "Correo electrónico",
        }
        indices = {}
        for clave, etiqueta in columnas.items():
            try:
                indices[clave] = cabecera.index(etiqueta)
            except ValueError as error:
                raise CommandError(f"Falta la columna requerida: {etiqueta}") from error
        filas = []
        for numero, fila in enumerate(filas_excel, start=2):
            datos = {
                clave: (fila[indice].strip() if indice < len(fila) else "")
                for clave, indice in indices.items()
            }
            if not any(datos.values()):
                continue
            if not datos["codigo"] or not datos["email"]:
                raise CommandError(
                    f"Fila {numero}: complete Cod. Comunicación y Correo electrónico."
                )
            filas.append({**datos, "fila": numero})
        if not filas:
            raise CommandError("No se encontraron usuarios para vincular.")
        codigos = {}
        correos = set()
        errores = []
        for fila in filas:
            codigo = normalizar_codigo(fila["codigo"])
            correo = fila["email"].strip().casefold()
            if not CODIGO_DOMINIO_RE.fullmatch(codigo):
                errores.append(
                    f"Fila {fila['fila']}: código {fila['codigo']!r} no tiene formato C12345/E12345."
                )
                continue
            if codigo in codigos:
                errores.append(f"Código duplicado en el archivo: {codigo}.")
            codigos[codigo] = {**fila, "codigo_normalizado": codigo, "correo_normalizado": correo}
            correos.add(correo)

        usuarios = list(
            Usuario.objects.annotate(email_normalizado=Lower("email"))
            .filter(email_normalizado__in=correos)
            .order_by("pk")
        )
        por_correo = {}
        for usuario in usuarios:
            correo = usuario.email.casefold()
            por_correo.setdefault(correo, []).append(usuario)

        vinculaciones = []
        usuarios_usados = set()
        for datos in codigos.values():
            coincidencias = por_correo.get(datos["correo_normalizado"], [])
            if not coincidencias:
                errores.append(
                    f"Fila {datos['fila']}: no existe el usuario con correo {datos['email']}."
                )
                continue
            if len(coincidencias) > 1:
                errores.append(
                    f"Fila {datos['fila']}: hay {len(coincidencias)} usuarios con correo {datos['email']}."
                )
                continue
            usuario = coincidencias[0]
            if usuario.pk in usuarios_usados:
                errores.append(
                    f"El usuario {usuario.username} aparece vinculado a más de un código."
                )
                continue
            usuarios_usados.add(usuario.pk)
            identidad = identidad_directorio(datos["codigo_normalizado"])
            existente = Usuario.objects.filter(corporate_identifier=identidad).exclude(pk=usuario.pk)
            if existente.exists():
                errores.append(
                    f"El código {datos['codigo_normalizado']} ya pertenece a otro usuario."
                )
                continue
            codigo_anterior = codigo_identidad_directorio(usuario.corporate_identifier)
            if codigo_anterior and codigo_anterior != datos["codigo_normalizado"]:
                errores.append(
                    f"{usuario.username} ya está vinculado con {codigo_anterior}; no se reemplazó."
                )
                continue
            vinculaciones.append((usuario, identidad, datos["codigo_normalizado"]))

        if errores:
            detalle = "\n".join(f"- {error}" for error in errores[:50])
            if len(errores) > 50:
                detalle += f"\n- ... y {len(errores) - 50} observaciones adicionales."
            raise CommandError(
                "No se aplicó ninguna vinculación. Corrija primero estas observaciones:\n" + detalle
            )

        ya_vinculados = sum(usuario.corporate_identifier == identidad for usuario, identidad, _ in vinculaciones)
        por_vincular = len(vinculaciones) - ya_vinculados
        if options["dry_run"]:
            self.stdout.write(self.style.SUCCESS(
                f"Validación correcta: {len(vinculaciones)} usuarios inequívocos; "
                f"{por_vincular} por vincular y {ya_vinculados} ya vinculados. "
                "No se modificó la base de datos."
            ))
            return

        ejecutado_por = options.get("ejecutado_por")
        if not ejecutado_por:
            raise CommandError("Para aplicar cambios indique --ejecutado-por USUARIO_ADMIN.")
        try:
            administrador = Usuario.objects.get(username__iexact=ejecutado_por, is_active=True)
        except Usuario.DoesNotExist as error:
            raise CommandError("No existe el administrador activo indicado en --ejecutado-por.") from error
        if not (administrador.is_superuser or administrador.has_role("ADMINISTRADOR")):
            raise CommandError("La cuenta indicada en --ejecutado-por no es administradora.")

        actualizados = 0
        with transaction.atomic():
            ids = [usuario.pk for usuario, _, _ in vinculaciones]
            bloqueados = {
                usuario.pk: usuario
                for usuario in Usuario.objects.select_for_update().filter(pk__in=ids)
            }
            for usuario_previo, identidad, codigo in vinculaciones:
                usuario = bloqueados[usuario_previo.pk]
                if usuario.corporate_identifier == identidad:
                    continue
                anterior = usuario.corporate_identifier or ""
                usuario.corporate_identifier = identidad
                usuario.save(update_fields=["corporate_identifier"])
                AuditoriaAdministracion.objects.create(
                    usuario=administrador,
                    entidad="Usuario",
                    objeto=str(usuario.pk),
                    accion="vincular_directorio",
                    antes={"corporate_identifier": anterior},
                    despues={"corporate_identifier": identidad, "codigo": codigo},
                )
                actualizados += 1
            sesiones = Session.objects.all().delete()[0] if options["cerrar_sesiones"] else 0

        self.stdout.write(self.style.SUCCESS(
            f"Vinculación terminada: {actualizados} usuarios actualizados, "
            f"{ya_vinculados} ya estaban vinculados y {sesiones} sesiones cerradas. "
            "No se cambiaron IDs, roles, hallazgos ni relaciones."
        ))
