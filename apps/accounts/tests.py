from urllib.parse import parse_qs, urlparse
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from django.core.management import CommandError, call_command
from django.contrib.auth import authenticate
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Usuario
from .domain_auth import (
    DominioNoDisponible,
    ResultadoDominio,
    VinculacionDirectorioError,
    identidad_directorio,
)


MICROSOFT_SETTINGS = {
    "MICROSOFT_SSO_ENABLED": True,
    "MICROSOFT_TENANT_ID": "tenant-corporativo",
    "MICROSOFT_CLIENT_ID": "cliente-portal",
    "MICROSOFT_CLIENT_SECRET": "secreto-de-prueba",
    "MICROSOFT_REDIRECT_URI": "http://testserver/cuentas/microsoft/callback/",
}


@override_settings(**MICROSOFT_SETTINGS)
class MicrosoftLoginTests(TestCase):
    def test_login_muestra_acceso_microsoft(self):
        response = self.client.get(reverse("login"))
        self.assertContains(response, "Ingresar con Microsoft")
        self.assertContains(response, reverse("microsoft_start"))
        self.assertContains(response, "login-user-symbol")
        self.assertContains(response, 'rel="icon"', count=3)
        self.assertContains(response, "favicon-nc")
        self.assertContains(response, "apple-touch-icon-nc")
        self.assertNotContains(response, ">♙<")

    def test_favicon_raiz_redirige_al_icono_del_portal(self):
        response = self.client.get(reverse("favicon"))
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.url, "/static/images/favicon-nc.ico")

    def test_inicio_crea_state_y_pkce(self):
        response = self.client.get(reverse("microsoft_start"), {"next": "/buscar/"})
        self.assertEqual(response.status_code, 302)
        parsed = urlparse(response.url)
        params = parse_qs(parsed.query)
        self.assertEqual(
            parsed.path,
            "/tenant-corporativo/oauth2/v2.0/authorize",
        )
        self.assertEqual(params["client_id"], ["cliente-portal"])
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertIn("User.Read", params["scope"][0])
        oauth = self.client.session["microsoft_oauth"]
        self.assertEqual(params["state"], [oauth["state"]])
        self.assertTrue(oauth["code_verifier"])
        self.assertEqual(self.client.session["microsoft_next"], "/buscar/")

    @patch("apps.accounts.views.fetch_profile")
    @patch("apps.accounts.views.exchange_code")
    def test_callback_crea_usuario_y_sincroniza_perfil(self, exchange_code, fetch_profile):
        exchange_code.return_value = {"access_token": "token-temporal"}
        fetch_profile.return_value = {
            "id": "abc-123",
            "displayName": "Ana Torres",
            "givenName": "Ana",
            "surname": "Torres",
            "mail": "ana.torres@empresa.com",
            "userPrincipalName": "ana.torres@empresa.com",
            "jobTitle": "Jefa de Calidad",
            "department": "Calidad y Procesos",
        }
        self.client.get(reverse("microsoft_start"))
        oauth = self.client.session["microsoft_oauth"]

        response = self.client.get(
            reverse("microsoft_callback"),
            {"state": oauth["state"], "code": "codigo-autorizacion"},
        )

        self.assertRedirects(response, reverse("inicio"))
        user = Usuario.objects.get(email="ana.torres@empresa.com")
        self.assertEqual(user.get_full_name(), "Ana Torres")
        self.assertEqual(user.cargo, "Jefa de Calidad")
        self.assertEqual(user.area, "Calidad y Procesos")
        self.assertEqual(
            user.corporate_identifier,
            "microsoft:tenant-corporativo:abc-123",
        )
        self.assertFalse(user.has_usable_password())
        self.assertTrue(user.has_role("USUARIO"))
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
        self.assertNotIn("microsoft_oauth", self.client.session)
        self.assertNotIn("token-temporal", str(dict(self.client.session)))
        exchange_code.assert_called_once_with(
            "codigo-autorizacion",
            MICROSOFT_SETTINGS["MICROSOFT_REDIRECT_URI"],
            oauth["code_verifier"],
        )
        fetch_profile.assert_called_once_with("token-temporal")

    @patch("apps.accounts.views.exchange_code")
    def test_callback_rechaza_state_invalido(self, exchange_code):
        self.client.get(reverse("microsoft_start"))
        response = self.client.get(
            reverse("microsoft_callback"),
            {"state": "incorrecto", "code": "codigo"},
        )
        self.assertRedirects(response, reverse("login"))
        exchange_code.assert_not_called()
        self.assertFalse(Usuario.objects.exists())

    @patch("apps.accounts.views.fetch_profile")
    @patch("apps.accounts.views.exchange_code")
    def test_callback_vincula_cuenta_local_por_correo(self, exchange_code, fetch_profile):
        local = Usuario.objects.create_user(
            username="ana.local",
            email="ana@empresa.com",
            password="UnaClaveLocalSegura-123",
        )
        exchange_code.return_value = {"access_token": "token"}
        fetch_profile.return_value = {
            "id": "microsoft-ana",
            "displayName": "Ana Microsoft",
            "mail": "ana@empresa.com",
            "userPrincipalName": "ana@empresa.com",
            "jobTitle": "Analista",
            "department": "Operaciones",
        }
        self.client.get(reverse("microsoft_start"))
        oauth = self.client.session["microsoft_oauth"]
        with patch.object(
            connection.features,
            "supports_select_for_update_with_limit",
            False,
        ):
            self.client.get(
                reverse("microsoft_callback"),
                {"state": oauth["state"], "code": "codigo"},
            )
        local.refresh_from_db()
        self.assertEqual(Usuario.objects.count(), 1)
        self.assertEqual(local.corporate_identifier, "microsoft:tenant-corporativo:microsoft-ana")
        self.assertTrue(local.has_usable_password())


class MicrosoftDisabledTests(TestCase):
    @override_settings(
        MICROSOFT_SSO_ENABLED=False,
        MICROSOFT_TENANT_ID="",
        MICROSOFT_CLIENT_ID="",
        MICROSOFT_CLIENT_SECRET="",
    )
    def test_configuracion_incompleta_vuelve_al_login(self):
        response = self.client.get(reverse("microsoft_start"), follow=True)
        self.assertRedirects(response, reverse("login"))
        self.assertContains(response, "todavía no está configurado")


class ImportarUsuariosOperacionesTests(TestCase):
    @staticmethod
    def crear_xlsx(ruta):
        filas = [
            ["Cod. Comunicación", "Correo electrónico", "Jefe", "Nombre completo", "Área", "Gerencia", "Dirección"],
            ["C10001", "carlos1@claro.com.pe", "MARIA GOMEZ PEREZ", "CARLOS VICENTE FARFAN ACHAMISO", "Facturación", "Operaciones", "Operaciones Comerciales"],
            ["C10002", "carlos2@claro.com.pe", "MARIA GOMEZ PEREZ", "CARLOS EDUARDO FARFAN CASTRO", "Facturación", "Operaciones", "Operaciones Comerciales"],
            ["C10003", "maria.gomez@claro.com.pe", "", "MARIA GOMEZ PEREZ", "Operaciones", "Operaciones", "Operaciones Comerciales"],
        ]
        def celda(columna, fila, valor):
            return f'<c r="{columna}{fila}" t="inlineStr"><is><t>{valor}</t></is></c>'
        letras = "ABCDEFG"
        cuerpo = "".join(
            f'<row r="{numero}">{"".join(celda(letras[i], numero, valor) for i, valor in enumerate(valores))}</row>'
            for numero, valores in enumerate(filas, 1)
        )
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{cuerpo}</sheetData></worksheet>'
        )
        with ZipFile(ruta, "w") as archivo:
            archivo.writestr("xl/worksheets/sheet1.xml", xml)

    def test_importa_perfiles_claves_jefaturas_y_resuelve_usuario_duplicado(self):
        existente = Usuario.objects.create_user(
            username="acceso.anterior",
            email="carlos1@claro.com.pe",
            password="ClaveAnterior-2026!",
            roles=["ADMINISTRADOR"],
            area="Área anterior",
        )
        with TemporaryDirectory() as carpeta:
            ruta = Path(carpeta) / "usuarios.xlsx"
            self.crear_xlsx(ruta)
            salida = StringIO()
            call_command("importar_usuarios_operaciones", ruta, dry_run=True, stdout=salida)
            self.assertIn("3 usuarios", salida.getvalue())
            self.assertEqual(Usuario.objects.count(), 1)

            # Reproduce la restricción de Oracle: SELECT FOR UPDATE no puede
            # combinarse con la consulta limitada que genera QuerySet.first().
            with patch.object(
                connection.features,
                "supports_select_for_update_with_limit",
                False,
            ):
                call_command(
                    "importar_usuarios_operaciones", ruta,
                    restablecer_claves=True, stdout=StringIO(),
                )
                # Repetir la carga actualiza las mismas cuentas y no cambia los
                # nombres de acceso ya resueltos.
                call_command(
                    "importar_usuarios_operaciones", ruta,
                    restablecer_claves=True, stdout=StringIO(),
                )

        self.assertEqual(Usuario.objects.count(), 3)
        primero = Usuario.objects.get(email="carlos1@claro.com.pe")
        segundo = Usuario.objects.get(email="carlos2@claro.com.pe")
        jefa = Usuario.objects.get(email="maria.gomez@claro.com.pe")
        self.assertEqual((primero.username, segundo.username, jefa.username), (
            "carlos.farfan", "carlos.farfan.2", "maria.gomez",
        ))
        self.assertTrue(primero.check_password("C10001"))
        self.assertTrue(segundo.check_password("C10002"))
        self.assertEqual(primero.pk, existente.pk)
        self.assertEqual(primero.roles, ["USUARIO"])
        self.assertEqual(primero.area, "Facturación")
        self.assertEqual(primero.gerencia, "Operaciones")
        self.assertEqual(primero.direccion, "Operaciones Comerciales")
        self.assertEqual(primero.jefe, jefa)
        self.assertEqual(jefa.cargo, "Jefe")


DIRECTORY_SETTINGS = {
    "LDAP_ENABLED": True,
    "LDAP_DOMINIO_NETBIOS": "CLARO",
    "LDAP_AUTO_CREATE_USERS": False,
    "LDAP_ALLOW_LOCAL_ACCOUNTS": False,
    "DOMINIOS_CORREO_CLARO": {"claro.com.pe"},
}


@override_settings(**DIRECTORY_SETTINGS)
class ActiveDirectoryLoginTests(TestCase):
    def setUp(self):
        self.jefe = Usuario.objects.create_user(
            username="jefa.portal",
            email="jefa@claro.com.pe",
            password="Clave-local-jefa-2026!",
        )
        self.usuario = Usuario.objects.create_user(
            username="christian.portal",
            email="christian@claro.com.pe",
            password="Clave-local-anterior-2026!",
            first_name="Nombre anterior",
            roles=["USUARIO", "VALIDADOR"],
            area="Facturación",
            gerencia="Operaciones",
            direccion="Operaciones Comerciales",
            cargo="Analista",
            jefe=self.jefe,
        )

    @staticmethod
    def resultado(correo="christian@claro.com.pe"):
        return ResultadoDominio(
            True,
            "OK",
            nombres="Christhian",
            apellidos="De Paul",
            correo=correo,
        )

    @patch("apps.accounts.domain_auth.validador_dominio")
    def test_vincula_el_mismo_usuario_y_conserva_datos_de_negocio(self, validador):
        from apps.catalogos.models import Proceso, TipoRegistro
        from apps.hallazgos.models import Hallazgo

        tipo = TipoRegistro.objects.create(codigo="NOC", nombre="No conforme")
        proceso = Proceso.objects.create(nombre="Facturación")
        hallazgo = Hallazgo.objects.create(
            codigo="SAC-NOC-2026-0001",
            titulo="Hallazgo existente",
            tipo_registro=tipo,
            proceso=proceso,
            responsable=self.usuario,
            registrado_por=self.usuario,
            updated_by=self.usuario,
        )
        id_original = self.usuario.pk
        validador.return_value.validar.return_value = self.resultado()

        autenticado = authenticate(username="C27826", password="Clave-AD")

        self.assertEqual(autenticado.pk, id_original)
        self.assertEqual(Usuario.objects.count(), 2)
        self.usuario.refresh_from_db()
        hallazgo.refresh_from_db()
        self.assertEqual(hallazgo.responsable_id, id_original)
        self.assertEqual(hallazgo.registrado_por_id, id_original)
        self.assertEqual(self.usuario.corporate_identifier, "ldap:CLARO:C27826")
        self.assertEqual(self.usuario.roles, ["USUARIO", "VALIDADOR"])
        self.assertEqual(self.usuario.area, "Facturación")
        self.assertEqual(self.usuario.gerencia, "Operaciones")
        self.assertEqual(self.usuario.direccion, "Operaciones Comerciales")
        self.assertEqual(self.usuario.cargo, "Analista")
        self.assertEqual(self.usuario.jefe_id, self.jefe.pk)
        self.assertFalse(self.usuario.has_usable_password())
        self.assertEqual(self.usuario.get_full_name(), "Christhian De Paul")
        validador.return_value.validar.assert_called_once_with("C27826", "Clave-AD")

    @patch("apps.accounts.domain_auth.validador_dominio")
    def test_usuario_vinculado_no_puede_eludir_ad_con_su_clave_local(self, validador):
        self.usuario.corporate_identifier = identidad_directorio("C27826")
        self.usuario.save(update_fields=["corporate_identifier"])
        validador.return_value.validar.return_value = ResultadoDominio(False, "CREDENCIALES")

        autenticado = authenticate(
            username=self.usuario.username,
            password="Clave-local-anterior-2026!",
        )

        self.assertIsNone(autenticado)
        validador.return_value.validar.assert_called_once()

    @patch("apps.accounts.domain_auth.validador_dominio")
    def test_codigo_de_dominio_nunca_cae_al_backend_local(self, validador):
        Usuario.objects.create_user(username="C27826", password="Clave-local-2026!")
        validador.return_value.validar.return_value = ResultadoDominio(False, "CREDENCIALES")

        self.assertIsNone(authenticate(username="C27826", password="Clave-local-2026!"))

    def test_cuenta_local_no_vinculada_no_es_un_bypass_por_defecto(self):
        local = Usuario.objects.create_user(
            username="cuenta.local",
            email="cuenta.local@proveedor.net",
            password="Clave-local-2026!",
        )

        self.assertIsNone(
            authenticate(username=local.username, password="Clave-local-2026!")
        )

    @override_settings(LDAP_ALLOW_LOCAL_ACCOUNTS=True)
    def test_cuenta_local_solo_funciona_si_se_habilita_expresamente(self):
        local = Usuario.objects.create_user(
            username="cuenta.contingencia",
            email="cuenta@proveedor.net",
            password="Clave-contingencia-2026!",
        )

        autenticado = authenticate(
            username=local.username,
            password="Clave-contingencia-2026!",
        )

        self.assertEqual(autenticado.pk, local.pk)

    def test_sesion_local_anterior_se_invalida_al_activar_ad(self):
        self.client.force_login(
            self.usuario,
            backend="apps.accounts.domain_auth.PortalLocalBackend",
        )

        response = self.client.get(reverse("inicio"))

        self.assertRedirects(
            response,
            f"{reverse('login')}?next={reverse('inicio')}",
        )

    @override_settings(MICROSOFT_SSO_ENABLED=True)
    def test_ruta_microsoft_no_permite_eludir_ad(self):
        response = self.client.get(reverse("microsoft_start"))

        self.assertRedirects(response, reverse("login"))
        self.assertNotIn("microsoft_oauth", self.client.session)

    @patch("apps.accounts.domain_auth.validador_dominio")
    def test_correo_duplicado_bloquea_vinculacion_ambigua(self, validador):
        Usuario.objects.create_user(
            username="christian.duplicado",
            email=self.usuario.email,
            password="Otra-clave-local-2026!",
        )
        validador.return_value.validar.return_value = self.resultado()

        with self.assertRaises(VinculacionDirectorioError):
            authenticate(username="C27826", password="Clave-AD")

        self.assertFalse(
            Usuario.objects.filter(corporate_identifier="ldap:CLARO:C27826").exists()
        )

    @patch("apps.accounts.domain_auth.validador_dominio")
    def test_cuenta_de_ad_no_preparada_no_se_crea_automaticamente(self, validador):
        validador.return_value.validar.return_value = self.resultado("nuevo@claro.com.pe")

        with self.assertRaises(VinculacionDirectorioError):
            authenticate(username="C99999", password="Clave-AD")

        self.assertFalse(Usuario.objects.filter(username="C99999").exists())

    @override_settings(LDAP_AUTO_CREATE_USERS=True)
    @patch("apps.accounts.domain_auth.validador_dominio")
    def test_autocreacion_solo_ocurre_si_se_habilita_expresamente(self, validador):
        validador.return_value.validar.return_value = self.resultado("nuevo@claro.com.pe")

        usuario = authenticate(username="C99999", password="Clave-AD")

        self.assertEqual(usuario.username, "C99999")
        self.assertEqual(usuario.roles, ["USUARIO"])
        self.assertFalse(usuario.has_usable_password())

    @patch("apps.accounts.domain_auth.validador_dominio")
    def test_login_muestra_error_controlado_si_ad_no_responde(self, validador):
        validador.return_value.validar.side_effect = DominioNoDisponible("timeout")

        response = self.client.post(
            reverse("login"),
            {"username": "C27826", "password": "Clave-AD"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No pudimos validar tu contraseña de dominio")
        self.assertNotContains(response, "Traceback")


class VincularUsuariosDirectorioTests(TestCase):
    crear_xlsx = staticmethod(ImportarUsuariosOperacionesTests.crear_xlsx)

    def setUp(self):
        self.admin = Usuario.objects.create_superuser(
            username="admin.directorio",
            email="admin@claro.com.pe",
            password="Clave-admin-2026!",
        )
        self.usuarios = [
            Usuario.objects.create_user(
                username="carlos.uno",
                email="carlos1@claro.com.pe",
                password="Clave-local-1-2026!",
                roles=["USUARIO"],
                area="Facturación",
            ),
            Usuario.objects.create_user(
                username="carlos.dos",
                email="carlos2@claro.com.pe",
                password="Clave-local-2-2026!",
                roles=["VALIDADOR"],
            ),
            Usuario.objects.create_user(
                username="maria.gomez",
                email="maria.gomez@claro.com.pe",
                password="Clave-local-3-2026!",
                roles=["ADMINISTRADOR"],
            ),
        ]

    def test_dry_run_no_modifica_y_aplicacion_conserva_ids_roles_y_perfiles(self):
        instantanea = {
            usuario.pk: (list(usuario.roles), usuario.area, usuario.username)
            for usuario in self.usuarios
        }
        with TemporaryDirectory() as carpeta:
            ruta = Path(carpeta) / "usuarios.xlsx"
            self.crear_xlsx(ruta)
            salida = StringIO()
            call_command("vincular_usuarios_directorio", ruta, dry_run=True, stdout=salida)
            self.assertIn("No se modificó la base de datos", salida.getvalue())
            self.assertFalse(
                Usuario.objects.filter(corporate_identifier__startswith="ldap:").exists()
            )

            call_command(
                "vincular_usuarios_directorio",
                ruta,
                ejecutado_por=self.admin.username,
                stdout=StringIO(),
            )

        for usuario in self.usuarios:
            usuario.refresh_from_db()
            roles, area, username = instantanea[usuario.pk]
            self.assertEqual(usuario.roles, roles)
            self.assertEqual(usuario.area, area)
            self.assertEqual(usuario.username, username)
            self.assertTrue(usuario.corporate_identifier.startswith("ldap:CLARO:C"))

    def test_acepta_plantilla_minima_de_codigo_y_correo(self):
        filas = [
            ["Cod. Comunicación", "Correo electrónico"],
            ["C10001", "carlos1@claro.com.pe"],
            ["C10002", "carlos2@claro.com.pe"],
            ["C10003", "maria.gomez@claro.com.pe"],
        ]

        def celda(columna, fila, valor):
            return f'<c r="{columna}{fila}" t="inlineStr"><is><t>{valor}</t></is></c>'

        cuerpo = "".join(
            f'<row r="{numero}">{celda("A", numero, valores[0])}{celda("B", numero, valores[1])}</row>'
            for numero, valores in enumerate(filas, 1)
        )
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{cuerpo}</sheetData></worksheet>'
        )
        with TemporaryDirectory() as carpeta:
            ruta = Path(carpeta) / "vinculacion.xlsx"
            with ZipFile(ruta, "w") as archivo:
                archivo.writestr("xl/worksheets/sheet1.xml", xml)

            salida = StringIO()
            call_command("vincular_usuarios_directorio", ruta, dry_run=True, stdout=salida)

        self.assertIn("3 usuarios inequívocos", salida.getvalue())


class ProbarDirectorioCommandTests(TestCase):
    @patch("apps.accounts.management.commands.probar_directorio.getpass")
    @patch("apps.accounts.management.commands.probar_directorio.validador_dominio")
    def test_prueba_credencial_sin_crear_ni_modificar_usuarios(self, validador, getpass):
        getpass.return_value = "Clave-AD"
        validador.return_value.validar.return_value = ResultadoDominio(
            True,
            "OK",
            nombres="Usuario",
            apellidos="Piloto",
            correo="piloto@claro.com.pe",
        )
        salida = StringIO()

        call_command("probar_directorio", codigo="C27826", stdout=salida)

        self.assertIn("No se modificó la base de datos", salida.getvalue())
        self.assertFalse(Usuario.objects.exists())
        validador.return_value.validar.assert_called_once_with("C27826", "Clave-AD")


class FusionarUsuariosDuplicadosTests(TestCase):
    def setUp(self):
        from apps.catalogos.models import Proceso

        self.admin = Usuario.objects.create_superuser(
            username="admin.fusion",
            email="admin.fusion@claro.com.pe",
            password="Clave-admin-2026!",
        )
        self.principal = Usuario.objects.create_user(
            username="usuario.historico",
            email="persona@claro.com.pe",
            password="Clave-local-2026!",
            roles=["USUARIO"],
            cargo="Analista",
        )
        self.duplicado = Usuario.objects.create_user(
            username="usuario.validador",
            email="PERSONA@CLARO.COM.PE",
            password="Otra-clave-2026!",
            roles=["VALIDADOR"],
            gerencia="Control y Mejoras",
        )
        self.proceso = Proceso.objects.create(
            nombre="Proceso de prueba de fusión",
            validadores_ids=[self.duplicado.pk],
        )

    def test_dry_run_no_modifica_y_fusion_conserva_principal(self):
        from apps.catalogos.models import AuditoriaAdministracion, ProcesoValidador

        salida = StringIO()
        call_command(
            "fusionar_usuarios_duplicados",
            principal_id=self.principal.pk,
            duplicado_id=self.duplicado.pk,
            dry_run=True,
            stdout=salida,
        )
        self.assertIn("No se modificó la base de datos", salida.getvalue())
        self.assertTrue(Usuario.objects.get(pk=self.duplicado.pk).is_active)

        call_command(
            "fusionar_usuarios_duplicados",
            principal_id=self.principal.pk,
            duplicado_id=self.duplicado.pk,
            ejecutado_por=self.admin.username,
            stdout=StringIO(),
        )

        self.principal.refresh_from_db()
        self.duplicado.refresh_from_db()
        self.proceso.refresh_from_db()
        self.assertEqual(self.principal.roles, ["USUARIO", "VALIDADOR"])
        self.assertEqual(self.principal.cargo, "Analista")
        self.assertEqual(self.principal.gerencia, "Control y Mejoras")
        self.assertEqual(self.proceso.validadores_ids, [self.principal.pk])
        self.assertTrue(
            ProcesoValidador.objects.filter(
                proceso=self.proceso,
                usuario=self.principal,
            ).exists()
        )
        self.assertFalse(self.duplicado.is_active)
        self.assertEqual(self.duplicado.email, "")
        self.assertEqual(self.duplicado.roles, [])
        self.assertFalse(self.duplicado.has_usable_password())
        self.assertTrue(
            AuditoriaAdministracion.objects.filter(
                objeto=str(self.principal.pk),
                accion="fusionar_usuario_duplicado",
            ).exists()
        )

    def test_rechaza_duplicado_con_informacion_de_negocio(self):
        from apps.catalogos.models import TipoRegistro
        from apps.hallazgos.models import Hallazgo

        tipo = TipoRegistro.objects.create(codigo="INCIDENTE", nombre="Incidente")
        Hallazgo.objects.create(
            codigo="SAC-INC-2026-0001",
            titulo="Hallazgo del duplicado",
            tipo_registro=tipo,
            proceso=self.proceso,
            responsable=self.duplicado,
            registrado_por=self.duplicado,
            updated_by=self.duplicado,
        )

        with self.assertRaisesMessage(CommandError, "información de negocio"):
            call_command(
                "fusionar_usuarios_duplicados",
                principal_id=self.principal.pk,
                duplicado_id=self.duplicado.pk,
                dry_run=True,
                stdout=StringIO(),
            )


class RelationalSyncFallbackTests(TestCase):
    """La aplicación conserva relaciones aunque Oracle no permita crear triggers."""

    def test_usuario_sincroniza_roles_relacionales(self):
        from .models import UsuarioRol

        usuario = Usuario.objects.create_user(
            username="sin.triggers",
            password="clave-segura",
            roles=["VALIDADOR", "USUARIO"],
        )
        self.assertEqual(
            set(UsuarioRol.objects.filter(usuario=usuario).values_list("rol", flat=True)),
            {"USUARIO", "VALIDADOR"},
        )

        usuario.set_roles(["ADMINISTRADOR"])
        self.assertEqual(
            list(UsuarioRol.objects.filter(usuario=usuario).values_list("rol", flat=True)),
            ["ADMINISTRADOR"],
        )

    def test_proceso_sincroniza_validadores_relacionales(self):
        from apps.catalogos.models import Proceso, ProcesoValidador

        validador = Usuario.objects.create_user(
            username="validador.sin.triggers",
            password="clave-segura",
            roles=["VALIDADOR"],
        )
        proceso = Proceso.objects.create(
            nombre="Proceso sin triggers",
            validadores_ids=[validador.pk],
        )
        self.assertTrue(
            ProcesoValidador.objects.filter(
                proceso=proceso,
                usuario=validador,
            ).exists()
        )

        proceso.validadores.set([])
        self.assertFalse(ProcesoValidador.objects.filter(proceso=proceso).exists())
