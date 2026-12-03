from django import forms
from django.contrib.auth import authenticate
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.core.exceptions import ValidationError
from .models import ROLES, Usuario
from .domain_auth import (
    CODIGO_DOMINIO_RE, DominioNoDisponible, VinculacionDirectorioError,
    codigo_identidad_directorio, identidad_directorio, normalizar_codigo,
)


def configurar_procesos_validacion(formulario):
    """Muestra en el usuario los procesos que podrá revisar como Validador."""
    from apps.catalogos.models import Proceso, ProcesoValidador

    formulario.fields["procesos_validacion"] = forms.ModelMultipleChoiceField(
        label="Procesos que valida",
        queryset=Proceso.objects.filter(activo=True).order_by("nombre"),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text=(
            "Obligatorio para un Validador activo. Solo verá los hallazgos "
            "enviados a verificación de estos procesos."
        ),
    )
    if formulario.instance and formulario.instance.pk:
        formulario.fields["procesos_validacion"].initial = Proceso.objects.filter(
            pk__in=ProcesoValidador.objects.filter(
                usuario_id=formulario.instance.pk,
            ).values("proceso_id"),
        )


def validar_procesos_validacion(formulario, datos):
    roles = set(datos.get("roles") or [])
    procesos = datos.get("procesos_validacion")
    usuario_activo = datos.get("is_active", True)
    if "VALIDADOR" not in roles and procesos:
        formulario.add_error(
            "procesos_validacion",
            "Seleccione el rol Validador para asignar procesos.",
        )
    elif "VALIDADOR" in roles and usuario_activo and not procesos:
        formulario.add_error(
            "procesos_validacion",
            "Seleccione al menos un proceso para que el Validador reciba hallazgos.",
        )
    return datos


class AccesoForm(AuthenticationForm):
    username = forms.CharField(label="Usuario de acceso", widget=forms.TextInput(attrs={"class": "input", "autocomplete": "username"}))
    password = forms.CharField(label="Contraseña", strip=False, widget=forms.PasswordInput(attrs={"class": "input", "autocomplete": "current-password"}))
    recordarme = forms.BooleanField(label="Recordarme", required=False)

    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": "Usuario o contraseña incorrectos.",
        "directory_unavailable": (
            "No pudimos validar tu contraseña de dominio en este momento. "
            "Intenta nuevamente en unos minutos."
        ),
        "directory_link": "%(mensaje)s",
    }

    def clean(self):
        username = self.cleaned_data.get("username")
        password = self.cleaned_data.get("password")
        if username is not None and password:
            try:
                self.user_cache = authenticate(
                    self.request, username=username, password=password
                )
            except DominioNoDisponible as error:
                raise ValidationError(
                    self.error_messages["directory_unavailable"],
                    code="directory_unavailable",
                ) from error
            except VinculacionDirectorioError as error:
                raise ValidationError(
                    self.error_messages["directory_link"],
                    code="directory_link",
                    params={"mensaje": str(error)},
                ) from error
            if self.user_cache is None:
                raise self.get_invalid_login_error()
            self.confirm_login_allowed(self.user_cache)
        return self.cleaned_data


def campo_codigo_directorio():
    """Crea una instancia independiente del campo usado por cada formulario."""
    return forms.CharField(
        label="Código de Active Directory",
        required=False,
        max_length=6,
        help_text=(
            "Opcional. Formato C12345 o E12345. Vincula esta cuenta existente "
            "sin cambiar su ID, roles, hallazgos ni responsabilidades."
        ),
        widget=forms.TextInput(attrs={"class": "input", "placeholder": "C12345"}),
    )


class CodigoDirectorioMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Este mixin no hereda del metaclass declarativo de Django. El campo
        # debe agregarse expresamente para que exista tanto en creación como
        # en edición. Antes solo se advertía el problema al abrir un usuario
        # ya vinculado, porque se intentaba asignar el valor inicial a un
        # campo inexistente.
        if "codigo_directorio" not in self.fields:
            self.fields["codigo_directorio"] = campo_codigo_directorio()
        codigo = codigo_identidad_directorio(
            self.instance.corporate_identifier if self.instance and self.instance.pk else ""
        )
        if codigo:
            self.fields["codigo_directorio"].initial = codigo

    def clean_codigo_directorio(self):
        codigo = normalizar_codigo(self.cleaned_data.get("codigo_directorio"))
        if not codigo:
            return ""
        if not CODIGO_DOMINIO_RE.fullmatch(codigo):
            raise forms.ValidationError("Use el formato C12345 o E12345.")
        identidad = identidad_directorio(codigo)
        repetido = Usuario.objects.filter(corporate_identifier=identidad)
        if self.instance and self.instance.pk:
            repetido = repetido.exclude(pk=self.instance.pk)
        if repetido.exists():
            raise forms.ValidationError("Este código ya está vinculado a otro usuario.")
        return codigo

    def save(self, commit=True):
        usuario = super().save(commit=False)
        codigo = self.cleaned_data.get("codigo_directorio")
        if codigo:
            usuario.corporate_identifier = identidad_directorio(codigo)
        if commit:
            usuario.save()
            self.save_m2m()
        return usuario


class UsuarioCreacionForm(CodigoDirectorioMixin, UserCreationForm):
    roles = forms.MultipleChoiceField(choices=ROLES, widget=forms.CheckboxSelectMultiple)

    class Meta(UserCreationForm.Meta):
        model = Usuario
        fields = (
            "username", "first_name", "last_name", "email", "area", "gerencia",
            "direccion", "cargo", "jefe",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        configurar_procesos_validacion(self)

    def clean(self):
        return validar_procesos_validacion(self, super().clean())


class UsuarioEdicionForm(CodigoDirectorioMixin, forms.ModelForm):
    roles = forms.MultipleChoiceField(choices=ROLES, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = Usuario
        fields = (
            "first_name", "last_name", "email", "area", "gerencia", "direccion",
            "cargo", "jefe", "is_active",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        configurar_procesos_validacion(self)
        if self.instance.pk:
            self.fields["roles"].initial = self.instance.roles

    def clean(self):
        return validar_procesos_validacion(self, super().clean())
