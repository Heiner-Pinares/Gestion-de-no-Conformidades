"""Entrada y mensajes en español. Las reglas se repiten en servicios para POST directo."""
from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.catalogos.models import ConfiguracionImpacto, ConfiguracionUrgencia, FuenteDeteccion, MatrizPrioridad, PreguntaCausa, Proceso, TipoRegistro, Urgencia
from apps.catalogos.services import actividades_para, catalogo_identificacion
from .estados import ESTADOS
from .models import Accion, CicloTratamiento, ComunicacionHallazgo, EvaluacionEficacia, Hallazgo, PBI, SI_NO_NA
from .services.evidencia import validar_archivo
from .services.hallazgo import CAMPOS_HALLAZGO

FECHA = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
FECHA_HORA = forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")
CAUSA_CATEGORIAS = [
    ("METODO", "Método"),
    ("MANO_OBRA", "Mano de obra"),
    ("MAQUINARIA", "Maquinaria"),
    ("MEDICION", "Medición"),
    ("MEDIO_TRABAJO", "Medio de trabajo"),
    ("MATERIAL", "Material"),
]


class SubprocesoSelect(forms.Select):
    """Expone el proceso de cada opción para filtrar el desplegable en el navegador."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        opcion = super().create_option(name, value, label, selected, index, subindex, attrs)
        instancia = getattr(value, "instance", None)
        if instancia is not None:
            opcion["attrs"]["data-proceso"] = str(instancia.proceso_id)
        return opcion


class ActividadSelect(forms.Select):
    """Identifica el subproceso de cada actividad para el filtro dependiente."""

    def __init__(self, *args, subprocesos=None, **kwargs):
        self.subprocesos = subprocesos or {}
        super().__init__(*args, **kwargs)

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        opcion = super().create_option(name, value, label, selected, index, subindex, attrs)
        if value and str(value) in self.subprocesos:
            opcion["attrs"]["data-subproceso"] = str(self.subprocesos[str(value)])
        return opcion


class EstiloForm:
    def estilizar(self):
        for nombre, campo in self.fields.items():
            if not isinstance(campo.widget, (forms.CheckboxInput, forms.RadioSelect, forms.CheckboxSelectMultiple)):
                campo.widget.attrs.setdefault("class", "input")
            if isinstance(campo.widget, forms.Textarea):
                campo.widget.attrs.setdefault("rows", 3)


class HallazgoForm(EstiloForm, forms.ModelForm):
    CAMPOS_VISIBLES = [
        "tipo_registro", "fuente_deteccion", "proceso", "subproceso", "actividad",
        "descripcion", "origen_tecnologico", "ticket_remedy", "responsable", "fecha_deteccion", "fecha_solucion",
        "impacto_clientes", "impacto_tiempo", "impacto_soles", "urgencia", "es_critica",
    ]

    class Meta:
        model = Hallazgo
        fields = CAMPOS_HALLAZGO
        widgets = {"fecha_deteccion": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"), "fecha_solucion": FECHA,
            "descripcion": forms.Textarea(attrs={"rows": 4}), "criterio_categoria": forms.Textarea(attrs={"rows": 2}),
            "requisito_referencia": forms.Textarea(attrs={"rows": 2}), "justificacion_no_impacto": forms.Textarea(attrs={"rows": 2})}
        labels = {"tipo_registro": "Tipo de registro", "fuente_deteccion": "Fuente de detección", "es_critica": "¿No conformidad crítica?", "criterio_categoria": "Criterio de categorización", "requisito_referencia": "Requisito o referencia incumplida", "aplica_impacto": "Aplica evaluación de impacto", "ticket_remedy": "N.º ticket Remedy"}

    def __init__(self, data=None, instance=None, usuario=None, **kwargs):
        self.usuario = usuario
        super().__init__(data=data, instance=instance, **kwargs)
        for nombre in list(self.fields):
            if nombre not in self.CAMPOS_VISIBLES:
                del self.fields[nombre]
        for nombre in ("tipo_registro", "fuente_deteccion", "proceso", "subproceso", "urgencia"):
            self.fields[nombre].queryset = self.fields[nombre].queryset.filter(activo=True)
        campo_subproceso = self.fields["subproceso"]
        campo_subproceso.widget = SubprocesoSelect(
            attrs=campo_subproceso.widget.attrs,
            choices=campo_subproceso.choices,
        )
        self.fields["ticket_remedy"].widget.attrs["placeholder"] = "Ej. INC000001305088"
        self.fields["actividad"].required = False
        self.fields["actividad"].label = "Actividad (opcional)"
        opciones_actividad = []
        subprocesos_por_actividad = {}
        for subproceso in campo_subproceso.queryset.select_related("proceso"):
            for actividad in actividades_para(subproceso.proceso, subproceso):
                opciones_actividad.append((actividad, actividad))
                subprocesos_por_actividad[actividad] = subproceso.pk
        actividad_actual = instance.actividad if instance and instance.pk else ""
        if actividad_actual and actividad_actual not in subprocesos_por_actividad:
            opciones_actividad.append((actividad_actual, actividad_actual))
            if instance.subproceso_id:
                subprocesos_por_actividad[actividad_actual] = instance.subproceso_id
        self.fields["actividad"].widget = ActividadSelect(
            attrs=self.fields["actividad"].widget.attrs,
            choices=[("", "Seleccionar actividad")] + opciones_actividad,
            subprocesos=subprocesos_por_actividad,
        )
        self.fields["descripcion"].widget.attrs["placeholder"] = "Describe de forma clara y concisa la no conformidad encontrada..."
        for nombre in ("tipo_registro", "fuente_deteccion", "urgencia"):
            self.fields[nombre].empty_label = "Seleccionar"
        self.codigo_urgencia_area = ConfiguracionUrgencia.codigo_para_area(usuario.area if usuario else "")
        if self.codigo_urgencia_area:
            self.fields["urgencia"].widget = forms.HiddenInput()
        self.fields["es_critica"].choices = [
            ("", "Seleccionar"),
            ("SI", "Sí - Crítica"),
            ("NO", "No - No crítica"),
        ]
        self.fields["origen_tecnologico"] = forms.TypedChoiceField(
            label="¿Es hallazgo tecnológico?",
            choices=[(True, "Sí"), (False, "No")],
            coerce=lambda valor: valor in (True, "True", "true", "1"),
            empty_value=False,
            initial=instance.origen_tecnologico if instance and instance.pk else False,
            required=False,
            widget=forms.RadioSelect,
        )
        if not self.is_bound and not (instance and instance.pk):
            procesos = list(self.fields["proceso"].queryset[:2])
            if len(procesos) == 1:
                self.initial["proceso"] = procesos[0].pk
        self.fields["responsable"].queryset = get_user_model().objects.filter(is_active=True).order_by("first_name", "username")
        for nombre in ("impacto_clientes", "impacto_tiempo", "impacto_soles"):
            self.fields[nombre] = forms.TypedChoiceField(
                label=nombre.replace("impacto_", "").capitalize(),
                choices=[(1, "Bajo"), (2, "Medio"), (3, "Alto")],
                coerce=int, empty_value=None, required=False, widget=forms.RadioSelect,
            )
        self.fields["tipo_registro"].help_text = "El tipo define el prefijo del código SAC automático."
        self.fields["es_critica"].help_text = "Antes de continuar debe definir Sí o No."
        puede_corregir = instance and instance.pk and (
            instance.estado == "EN_ANALISIS"
            or (
                instance.estado == "ACCION_INMEDIATA"
                and instance.ciclo_actual is not None
                and not instance.ciclo_actual.acciones.exists()
            )
        )
        administrador = bool(usuario and usuario.has_perm("accounts.administrar_plataforma"))
        if instance and instance.pk and not puede_corregir and not administrador:
            self.fields["tipo_registro"].disabled = True
        elif usuario:
            self.fields["responsable"].initial = usuario.pk
            self.fields["fecha_deteccion"].initial = timezone.localtime().replace(second=0, microsecond=0)
        self.estilizar()

    def clean(self):
        datos = super().clean()
        if not datos.get("titulo"):
            datos["titulo"] = (datos.get("descripcion", "").strip() or "Hallazgo por completar")[:250]
        # Mostrar fecha sin hora no debe borrar la hora histórica de una edición.
        deteccion = datos.get("fecha_deteccion")
        previa = self.instance.fecha_deteccion if self.instance.pk else None
        if deteccion and previa and timezone.localdate(deteccion) == timezone.localdate(previa):
            datos["fecha_deteccion"] = previa
        sub, proceso = datos.get("subproceso"), datos.get("proceso")
        if sub and proceso and sub.proceso_id != proceso.pk:
            self.add_error("subproceso", "El subproceso debe pertenecer al proceso seleccionado.")
        actividad = (datos.get("actividad") or "").strip()
        permitidas = actividades_para(proceso, sub) if proceso and sub else ()
        proceso_catalogado = proceso and proceso.nombre in {
            item["nombre"] for item in catalogo_identificacion()
        }
        if actividad and proceso_catalogado and not sub:
            self.add_error("subproceso", "Selecciona el subproceso de la actividad.")
        elif actividad and proceso_catalogado and actividad not in permitidas:
            self.add_error("actividad", "La actividad no pertenece al subproceso seleccionado.")
        if datos.get("origen_tecnologico") and not datos.get("ticket_remedy", "").strip():
            self.add_error("ticket_remedy", "Este campo es obligatorio para hallazgos tecnológicos.")
        if not datos.get("aplica_impacto", True):
            if datos.get("origen_tecnologico"):
                self.add_error("aplica_impacto", "El impacto es obligatorio para un origen tecnológico.")
            if not datos.get("justificacion_no_impacto", "").strip():
                self.add_error("justificacion_no_impacto", "Justifique por qué no aplica el impacto.")
        return datos

    @property
    def datos(self):
        return self.cleaned_data

    @property
    def campos_impacto(self):
        return [self[n] for n in ("impacto_clientes", "impacto_tiempo", "impacto_soles")]

    @property
    def impacto_errores(self):
        return self.is_bound and any(campo.errors for campo in self.campos_impacto)

    @property
    def impacto_resumen(self):
        if self.instance.pk:
            if not self.instance.aplica_impacto:
                return "No aplica"
            return {1: "Bajo", 2: "Medio", 3: "Alto"}.get(self.instance.impacto_resultante, "Sin evaluar")
        return "Sin evaluar"

    @property
    def matriz_prioridad(self):
        return {
            f"{fila.impacto.valor}-{fila.urgencia_id}": {
                "nombre": fila.prioridad.nombre,
                "es_critica": fila.prioridad.codigo == "CRITICA",
            }
            for fila in MatrizPrioridad.objects.select_related("impacto", "prioridad").filter(
                activo=True, prioridad__activo=True
            )
        }

    @property
    def configuracion_impacto(self):
        return ConfiguracionImpacto.objects.first() or ConfiguracionImpacto()

    @property
    def urgencia_configurable(self):
        return bool(self.codigo_urgencia_area)

    @property
    def urgencia_resumen(self):
        if self.is_bound:
            valor = self.data.get(self.add_prefix("urgencia"))
            return Urgencia.objects.filter(pk=valor).values_list("nombre", flat=True).first() or "Sin evaluar"
        if self.instance.pk and self.instance.urgencia_id:
            return self.instance.urgencia.nombre
        return "Sin evaluar"

    @property
    def configuraciones_urgencia(self):
        niveles = {obj.valor: obj for obj in Urgencia.objects.filter(activo=True, valor__in=(1, 2, 3))}
        configuraciones = {obj.codigo: obj for obj in ConfiguracionUrgencia.objects.all()}
        filas = []
        for codigo, titulo, subtitulo, icono in (
            ("POST_FACTURACION", "Vencimiento de ciclo", "Post facturación", "◷"),
            ("FACTURACION", "Emisión de facturación", "Facturación", "▣"),
        ):
            config = configuraciones.get(codigo) or ConfiguracionUrgencia(codigo=codigo, nombre=titulo)
            rangos = config.rangos_usuario
            filas.append({
                "codigo": codigo, "titulo": titulo, "subtitulo": subtitulo, "icono": icono,
                "aplicable": codigo == self.codigo_urgencia_area and config.activo,
                "niveles": [
                    {"nivel": niveles.get(1), "nombre": "Bajo", "rango": rangos["bajo"], "clase": "low"},
                    {"nivel": niveles.get(2), "nombre": "Medio", "rango": rangos["medio"], "clase": "medium"},
                    {"nivel": niveles.get(3), "nombre": "Alto", "rango": rangos["alto"], "clase": "high"},
                ],
                "meta": config.medio_desde,
            })
        return filas

    @property
    def urgencia_meta(self):
        config = ConfiguracionUrgencia.objects.filter(codigo=self.codigo_urgencia_area, activo=True).first()
        return config.medio_desde if config else 28

    @property
    def urgencia_area_nombre(self):
        return dict(ConfiguracionUrgencia.AREAS).get(self.codigo_urgencia_area, "")

    @property
    def campos_proceso(self):
        return [self[n] for n in ("proceso", "subproceso", "actividad")]

    @property
    def puede_continuar(self):
        if not self.instance.pk or self.instance.estado in {"BORRADOR", "DEVUELTO", "EN_ANALISIS"}:
            return True
        ciclo = self.instance.ciclo_actual
        return self.instance.estado == "ACCION_INMEDIATA" and ciclo is not None and not ciclo.acciones.exists()


class TransicionForm(EstiloForm, forms.Form):
    comentario = forms.CharField(label="Motivo / observación", required=False, widget=forms.Textarea)
    version = forms.IntegerField(required=False, widget=forms.HiddenInput)
    confirmar = forms.BooleanField(label="Confirmo la operación y los datos registrados.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.estilizar()


class AnalisisCausaForm(EstiloForm, forms.Form):
    causa_categoria = forms.ChoiceField(
        label="Categoría de la causa raíz",
        required=False,
        choices=[("", "Seleccionar categoría")] + CAUSA_CATEGORIAS,
    )
    causa_raiz = forms.CharField(
        label="Descripción de la causa raíz",
        required=False,
        widget=forms.Textarea(attrs={
            "rows": 4,
            "placeholder": "Describe de forma clara la causa raíz identificada...",
        }),
    )
    control_tipos = forms.MultipleChoiceField(
        label="Tipo de control",
        required=False,
        choices=[("PREVENTIVO", "Preventivo"), ("DETECTIVO", "Detectivo"), ("CORRECTIVO", "Correctivo")],
        widget=forms.CheckboxSelectMultiple,
    )
    control_nombre = forms.CharField(required=False, widget=forms.TextInput(attrs={"placeholder": "Escribe el nombre del control"}))
    control_descripcion = forms.CharField(required=False, widget=forms.TextInput(attrs={"placeholder": "Describe el control"}))
    control_mitiga_riesgo = forms.ChoiceField(required=False, choices=SI_NO_NA, widget=forms.RadioSelect)
    control_frecuencia = forms.CharField(required=False, widget=forms.TextInput(attrs={"placeholder": "Ej. diaria, semanal, mensual"}))
    control_responsable = forms.CharField(required=False, widget=forms.TextInput(attrs={"placeholder": "Responsable del control"}))
    control_evidencia = forms.CharField(required=False, widget=forms.TextInput(attrs={"placeholder": "Evidencia / enlace / referencia"}))

    def __init__(self, data=None, instance=None, **kwargs):
        super().__init__(data=data, **kwargs)
        self.instance = instance
        existentes = {str(r["pregunta_id"]): r for r in instance.respuestas} if instance and instance.pk else {}
        snapshot = {str(p["id"]): p for p in instance.checklist_snapshot} if instance and instance.checklist_snapshot else {}
        consulta = PreguntaCausa.objects.select_related("categoria")
        self.preguntas = list(consulta.filter(pk__in=snapshot) if snapshot else consulta.filter(activo=True, categoria__activo=True))
        self.preguntas_fijas = []
        self.preguntas_otro = []
        self.categorias = []
        grupos = {}
        for pregunta in self.preguntas:
            nombre = pregunta.codigo.replace(".", "_")
            version = snapshot.get(str(pregunta.pk), {"codigo": pregunta.codigo, "texto": pregunta.texto})
            grupo = grupos.setdefault(pregunta.categoria_id, {"categoria": pregunta.categoria, "preguntas": [], "otro": None})
            es_otro = version.get("es_otro", version["texto"].strip().rstrip(":").casefold() == "otro")
            if es_otro:
                self.preguntas_otro.append(pregunta)
                self.fields[f"a_{nombre}"] = forms.BooleanField(required=False, widget=forms.HiddenInput)
                self.fields[f"t_{nombre}"] = forms.CharField(
                    label=f"Pregunta adicional {version['codigo']}", required=False, max_length=500,
                    widget=forms.TextInput(attrs={"placeholder": "Escribe el punto o pregunta adicional..."}),
                )
                self.fields[f"r_{nombre}"] = forms.ChoiceField(
                    label=f"Respuesta {version['codigo']}", choices=SI_NO_NA, required=False, widget=forms.RadioSelect,
                )
                self.fields[f"c_{nombre}"] = forms.CharField(
                    label=f"Comentario {version['codigo']}", required=False,
                    widget=forms.TextInput(attrs={"placeholder": "Escribe un comentario..."}),
                )
                previa = existentes.get(str(pregunta.pk))
                if previa:
                    self.initial[f"a_{nombre}"] = True
                    self.initial[f"t_{nombre}"] = previa.get("texto_snapshot", "")
                    self.initial[f"r_{nombre}"] = previa["respuesta"]
                    self.initial[f"c_{nombre}"] = previa["comentario"]
                grupo["otro"] = {
                    "pregunta": pregunta, "activo": self[f"a_{nombre}"], "texto": self[f"t_{nombre}"],
                    "respuesta": self[f"r_{nombre}"], "comentario": self[f"c_{nombre}"],
                }
                continue
            self.preguntas_fijas.append(pregunta)
            self.fields[f"r_{nombre}"] = forms.ChoiceField(
                label=f"{version['codigo']}. {version['texto']}",
                choices=SI_NO_NA,
                required=False,
                widget=forms.RadioSelect,
            )
            self.fields[f"c_{nombre}"] = forms.CharField(
                label=f"Comentario {version['codigo']}",
                required=False,
                widget=forms.TextInput(attrs={"placeholder": "Escribe un comentario..."}),
            )
            previa = existentes.get(str(pregunta.pk))
            if previa:
                self.initial[f"r_{nombre}"] = previa["respuesta"]
                self.initial[f"c_{nombre}"] = previa["comentario"]
            grupo["preguntas"].append({"pregunta": pregunta, "texto": version["texto"], "respuesta": self[f"r_{nombre}"], "comentario": self[f"c_{nombre}"]})
        self.categorias = list(grupos.values())
        if instance:
            self.initial["causa_raiz"] = instance.causa_raiz
            self.initial["causa_categoria"] = instance.control.get("causa_categoria", "")
            for nombre in ("tipos", "nombre", "descripcion", "mitiga_riesgo", "frecuencia", "responsable", "evidencia"):
                if nombre in instance.control:
                    self.initial[f"control_{nombre}"] = instance.control[nombre]
        self.estilizar()

    def clean(self):
        datos = super().clean()
        if self.data.get("finalizar") == "1":
            if not datos.get("causa_categoria"):
                self.add_error("causa_categoria", "Selecciona la categoría de la causa raíz.")
            if not datos.get("causa_raiz", "").strip():
                self.add_error("causa_raiz", "Describe la causa raíz antes de completar el análisis.")
        for pregunta in self.preguntas_otro:
            nombre = pregunta.codigo.replace(".", "_")
            if not datos.get(f"a_{nombre}"):
                continue
            if not datos.get(f"t_{nombre}", "").strip():
                self.add_error(f"t_{nombre}", "Escribe el punto o pregunta adicional.")
            if not datos.get(f"r_{nombre}"):
                self.add_error(f"r_{nombre}", "Selecciona Sí, No o NA.")
        return datos

    def datos_servicio(self):
        respuestas = []
        for pregunta in self.preguntas_fijas:
            nombre = pregunta.codigo.replace(".", "_")
            valor = self.cleaned_data.get(f"r_{nombre}")
            if valor:
                respuestas.append({"pregunta": pregunta, "respuesta": valor, "comentario": self.cleaned_data.get(f"c_{nombre}", "")})
        otros_activos = []
        for pregunta in self.preguntas_otro:
            nombre = pregunta.codigo.replace(".", "_")
            if not self.cleaned_data.get(f"a_{nombre}"):
                continue
            otros_activos.append(str(pregunta.pk))
            respuestas.append({
                "pregunta": pregunta,
                "texto_personalizado": self.cleaned_data[f"t_{nombre}"].strip(),
                "respuesta": self.cleaned_data[f"r_{nombre}"],
                "comentario": self.cleaned_data.get(f"c_{nombre}", ""),
            })
        return {"causa_categoria": self.cleaned_data["causa_categoria"],
            "causa_raiz": self.cleaned_data["causa_raiz"], "respuestas": respuestas,
            "otros_activos": otros_activos,
            "control": {nombre: self.cleaned_data[f"control_{nombre}"] for nombre in ("tipos", "nombre", "descripcion", "mitiga_riesgo", "frecuencia", "responsable", "evidencia")}}


class AccionForm(EstiloForm, forms.ModelForm):
    class Meta:
        model = Accion
        fields = ["tipo", "descripcion", "responsable", "fecha_inicio", "fet_inicial", "resultado_esperado", "comentario"]
        widgets = {"fecha_inicio": FECHA, "fet_inicial": FECHA}
        labels = {"fet_inicial": "Fecha estimada de término inicial"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["responsable"].queryset = get_user_model().objects.filter(is_active=True)
        self.fields["fecha_inicio"].initial = timezone.localdate()
        self.estilizar()

    def clean(self):
        datos = super().clean()
        inicio, fin = datos.get("fecha_inicio"), datos.get("fet_inicial")
        if fin and (fin < timezone.localdate() or (inicio and fin < inicio)):
            self.add_error("fet_inicial", "El compromiso no puede ser anterior a hoy ni al inicio.")
        return datos


class ActividadPlanForm(EstiloForm, forms.Form):
    tipo = forms.ChoiceField(choices=Accion.TIPOS_PLAN)
    descripcion = forms.CharField(widget=forms.TextInput(attrs={"placeholder": "Describe la actividad"}))
    responsable = forms.ModelChoiceField(queryset=get_user_model().objects.none(), empty_label="Responsable AC")
    fet_inicial = forms.DateField(label="FET inicial", widget=FECHA)

    def __init__(self, *args, es_critica=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["responsable"].queryset = get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        self.fields["fet_inicial"].widget.attrs["min"] = timezone.localdate().isoformat()
        self.estilizar()

    def clean_fet_inicial(self):
        valor = self.cleaned_data.get("fet_inicial")
        if valor and valor < timezone.localdate():
            raise ValidationError("La FET no puede ser anterior a hoy.")
        return valor

    def datos_servicio(self):
        descripcion = self.cleaned_data["descripcion"].strip()
        return {
            "tipo": self.cleaned_data["tipo"],
            "descripcion": descripcion,
            "responsable": self.cleaned_data.get("responsable"),
            "fecha_inicio": timezone.localdate(),
            "fet_inicial": self.cleaned_data.get("fet_inicial"),
            "resultado_esperado": descripcion,
            "comentario": "",
        }


class SeguimientoLineaForm(forms.Form):
    estado = forms.ChoiceField(choices=Accion.ESTADOS)
    fecha_real = forms.DateField(required=False, widget=FECHA)

    def __init__(self, *args, accion=None, edicion_administrativa=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.accion = accion
        self.edicion_administrativa = edicion_administrativa
        if edicion_administrativa:
            self.fields["tipo"] = forms.ChoiceField(choices=Accion.TIPOS_PLAN)
            self.fields["descripcion"] = forms.CharField(widget=forms.Textarea(attrs={"rows": 2}))
            self.fields["responsable"] = forms.ModelChoiceField(
                queryset=get_user_model().objects.filter(is_active=True).order_by(
                    "first_name", "last_name", "username",
                ),
            )
            self.fields["fet_inicial"] = forms.DateField(widget=FECHA)
            self.fields["fecha_vigente"] = forms.DateField(widget=FECHA)
            if accion:
                self.initial.update({
                    "tipo": accion.tipo,
                    "descripcion": accion.descripcion,
                    "responsable": accion.responsable_id,
                    "fet_inicial": accion.fet_inicial,
                    "fecha_vigente": accion.fecha_vigente,
                })
        if accion and accion.estado == "EN_PROCESO":
            self.fields["estado"].choices = [
                opcion for opcion in Accion.ESTADOS if opcion[0] != "PENDIENTE"
            ]
        self.fields["fecha_real"].widget.attrs["max"] = timezone.localdate().isoformat()

    def clean(self):
        datos = super().clean()
        estado, fecha = datos.get("estado"), datos.get("fecha_real")
        if estado == "COMPLETADA" and fecha is None:
            self.add_error("fecha_real", "Indique la fecha real para completar la actividad.")
        if estado != "COMPLETADA" and fecha is not None:
            self.add_error("fecha_real", "La fecha real solo corresponde a una actividad completada.")
        if fecha and (fecha < self.accion.fecha_inicio or fecha > timezone.localdate()):
            self.add_error("fecha_real", "La fecha real debe estar entre el inicio de la actividad y hoy.")
        if self.edicion_administrativa:
            for nombre in ("fet_inicial", "fecha_vigente"):
                valor = datos.get(nombre)
                if valor and valor < self.accion.fecha_inicio:
                    self.add_error(nombre, "La fecha no puede ser anterior al inicio de la actividad.")
        return datos


class SeguimientoForm(EstiloForm, forms.Form):
    estado = forms.ChoiceField(label="Nuevo estado", choices=Accion.ESTADOS)
    porcentaje_avance = forms.IntegerField(
        label="Nuevo avance (%)", min_value=0, max_value=100,
        widget=forms.NumberInput(attrs={"inputmode": "numeric"}),
    )
    fecha_seguimiento = forms.DateTimeField(
        label="Fecha de seguimiento", required=False, disabled=True,
        widget=FECHA_HORA,
    )
    comentario = forms.CharField(
        label="Comentario de seguimiento", max_length=500,
        widget=forms.Textarea(attrs={"rows": 4, "maxlength": 500}),
    )
    archivo = forms.FileField(
        label="Adjuntar evidencia", required=False,
        help_text="PDF, PPTX, PNG, JPEG o EML; máximo 100 MB.",
    )

    def __init__(self, *args, accion=None, **kwargs):
        self.accion = accion
        super().__init__(*args, **kwargs)
        if accion:
            if accion.estado == "EN_PROCESO":
                self.fields["estado"].choices = [
                    opcion for opcion in Accion.ESTADOS if opcion[0] != "PENDIENTE"
                ]
            self.fields["estado"].initial = accion.estado
        self.fields["estado"].widget.attrs.update({"data-follow-state": "", "class": "input"})
        self.fields["porcentaje_avance"].widget.attrs.update({
            "data-follow-progress": "",
            "data-current-progress": str(accion.porcentaje_avance if accion else 0),
            "min": str(accion.porcentaje_avance if accion else 0),
            "class": "input",
        })
        self.fields["comentario"].widget.attrs.update({"data-follow-comment": ""})
        self.fields["archivo"].widget.attrs.update({"accept": ".pdf,.pptx,.png,.jpg,.jpeg,.eml", "data-follow-file": ""})
        self.estilizar()

    def clean(self):
        datos = super().clean()
        estado = datos.get("estado")
        avance = datos.get("porcentaje_avance")
        if avance is None or not estado:
            return datos
        if self.accion and estado != "CANCELADA" and avance < self.accion.porcentaje_avance:
            self.add_error("porcentaje_avance", "El nuevo avance no puede ser menor que el avance actual.")
        if estado in {"PENDIENTE", "CANCELADA"} and avance != 0:
            self.add_error("porcentaje_avance", "Una actividad pendiente o cancelada debe registrar 0 %.")
        elif estado == "EN_PROCESO" and not 1 <= avance <= 99:
            self.add_error("porcentaje_avance", "Una actividad en proceso debe registrar un avance entre 1 % y 99 %.")
        elif estado == "COMPLETADA" and avance != 100:
            self.add_error("porcentaje_avance", "Una actividad terminada debe registrar 100 %.")
        return datos

    def clean_archivo(self):
        archivo = self.cleaned_data.get("archivo")
        if archivo:
            validar_archivo(archivo)
        return archivo

    def datos_servicio(self):
        avance = self.cleaned_data["porcentaje_avance"]
        estado = self.cleaned_data["estado"]
        fecha_real = timezone.localdate() if estado == "COMPLETADA" else None
        return {
            "estado": estado,
            "porcentaje_avance": avance,
            "fecha_real": fecha_real,
            "comentario": self.cleaned_data["comentario"].strip(),
        }


class AprobadorReprogramacionField(forms.ModelChoiceField):
    def label_from_instance(self, usuario):
        nombre = usuario.get_full_name() or usuario.username
        return f"{nombre} – {usuario.cargo}" if usuario.cargo else nombre


class ReprogramacionForm(EstiloForm, forms.Form):
    nueva_fecha = forms.DateField(label="Nueva fecha propuesta", widget=FECHA)
    motivo = forms.CharField(
        label="Motivo de la reprogramación", max_length=500,
        widget=forms.Textarea(attrs={"rows": 5, "maxlength": 500, "placeholder": "Describe el motivo de la reprogramación..."}),
    )
    archivo = forms.FileField(
        label="Evidencia", required=False,
        help_text="PDF, DOC, DOCX, XLS, XLSX, PPTX, JPG, PNG o EML; máximo 100 MB.",
    )
    aprobador = AprobadorReprogramacionField(
        label="Responsable de jefatura que aprobará",
        queryset=get_user_model().objects.none(), empty_label="Seleccionar responsable",
    )

    def __init__(self, *args, solicitante=None, accion=None, **kwargs):
        self.accion = accion
        super().__init__(*args, **kwargs)
        aprobadores = get_user_model().objects.filter(is_active=True)
        if solicitante is not None:
            aprobadores = aprobadores.exclude(pk=solicitante.pk)
        self.fields["aprobador"].queryset = aprobadores.order_by("first_name", "last_name", "username")
        self.fields["nueva_fecha"].widget.attrs["min"] = timezone.localdate().isoformat()
        self.fields["archivo"].widget.attrs.update({
            "accept": ".pdf,.doc,.docx,.xls,.xlsx,.pptx,.png,.jpg,.jpeg,.eml", "data-reprogram-file": "",
        })
        self.fields["motivo"].widget.attrs["data-reprogram-reason"] = ""
        self.estilizar()

    def clean_nueva_fecha(self):
        valor = self.cleaned_data["nueva_fecha"]
        if valor < timezone.localdate():
            raise ValidationError("La nueva fecha no puede ser anterior a hoy.")
        if self.accion and valor < self.accion.fecha_inicio:
            raise ValidationError("La nueva fecha no puede ser anterior al inicio de la acción.")
        if self.accion and valor == self.accion.fecha_vigente:
            raise ValidationError("La nueva fecha debe ser distinta de la fecha vigente.")
        return valor

    def clean_archivo(self):
        archivo = self.cleaned_data.get("archivo")
        if archivo:
            validar_archivo(archivo)
        return archivo


class EvaluacionEficaciaForm(EstiloForm, forms.ModelForm):
    class Meta:
        model = EvaluacionEficacia
        fields = ["fecha_evaluacion", "resultado", "comentario"]
        widgets = {"fecha_evaluacion": FECHA}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["fecha_evaluacion"].initial = timezone.localdate()
        self.fields["resultado"].choices = [
            (valor, "Seleccionar" if valor == "" else etiqueta)
            for valor, etiqueta in self.fields["resultado"].choices
        ]
        self.fields["comentario"].widget.attrs["placeholder"] = "Registra el resultado de la evaluación..."
        self.estilizar()


class SolicitudEvaluacionEficaciaForm(EstiloForm, forms.Form):
    fecha_evaluacion = forms.DateField(
        label="Fecha de evaluación",
        widget=FECHA,
        initial=timezone.localdate,
    )
    titulo_falla = forms.CharField(
        label="Título de la falla",
        max_length=250,
        widget=forms.TextInput(attrs={"placeholder": "Título de la falla"}),
    )
    archivo = forms.FileField(
        label="Adjuntar evidencia",
        help_text="PDF, JPG, PNG, DOCX, XLSX, PPTX o EML; máximo 100 MB por archivo.",
    )
    comentario = forms.CharField(
        label="Comentario",
        max_length=1000,
        widget=forms.Textarea(attrs={
            "rows": 4,
            "placeholder": "Describe el resultado observado y por qué la solución puede ser evaluada.",
        }),
    )

    def __init__(self, *args, fecha_minima=None, **kwargs):
        self.fecha_minima = fecha_minima
        super().__init__(*args, **kwargs)
        self.fields["archivo"].widget.attrs["accept"] = ".pdf,.docx,.xlsx,.pptx,.png,.jpg,.jpeg,.eml"
        self.estilizar()

    def clean_fecha_evaluacion(self):
        fecha = self.cleaned_data["fecha_evaluacion"]
        if fecha > timezone.localdate():
            raise ValidationError("La fecha de evaluación no puede estar en el futuro.")
        if self.fecha_minima and fecha < self.fecha_minima:
            raise ValidationError("La fecha de evaluación no puede ser anterior al inicio del plan.")
        return fecha

    def clean_archivo(self):
        archivo = self.cleaned_data["archivo"]
        validar_archivo(archivo)
        return archivo


class PBIForm(EstiloForm, forms.ModelForm):
    class Meta:
        model = PBI
        fields = ["numero_pbi", "ticket_incidente", "sistema", "herramienta", "responsable_ti", "estado", "fecha_cierre", "observacion"]
        widgets = {"fecha_cierre": FECHA}
        labels = {"numero_pbi": "N.º PBI (referencia manual)"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["responsable_ti"].queryset = get_user_model().objects.filter(is_active=True)
        self.estilizar()


class ComunicacionForm(EstiloForm, forms.ModelForm):
    class Meta:
        model = ComunicacionHallazgo
        fields = ["destinatarios", "medio", "descripcion", "fecha"]
        widgets = {"fecha": FECHA_HORA}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.estilizar()


class EvidenciaForm(EstiloForm, forms.Form):
    archivo = forms.FileField(help_text="PDF, DOC, DOCX, XLS, XLSX, PPTX, PNG, JPEG o EML; máximo 100 MB.")
    descripcion = forms.CharField(label="Descripción", required=False, widget=forms.Textarea)

    def __init__(self, *args, hallazgo=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.contextos = {}
        opciones = [("", "Identificación / expediente general")]
        ciclo = hallazgo.ciclo_actual if hallazgo else None
        if ciclo:
            for nombre, consulta in [("accion", ciclo.acciones.all()), ("analisis", CicloTratamiento.objects.filter(pk=ciclo.pk, analisis_inicio__isnull=False)), ("evaluacion", ciclo.evaluaciones.all())]:
                for obj in consulta:
                    clave = f"{nombre}:{obj.pk}"
                    self.contextos[clave] = (nombre, obj)
                    opciones.append((clave, f"{nombre.capitalize()} · {getattr(obj, 'codigo', obj.pk)}"))
        self.fields["contexto"] = forms.ChoiceField(label="Relacionar evidencia con", choices=opciones, required=False)
        self.fields["archivo"].widget.attrs["accept"] = ".pdf,.doc,.docx,.xls,.xlsx,.pptx,.png,.jpg,.jpeg,.eml"
        self.estilizar()

    def clean(self):
        datos = super().clean()
        clave = datos.pop("contexto", "")
        if clave in self.contextos:
            nombre, obj = self.contextos[clave]
            datos[nombre] = obj
        return datos

    def clean_archivo(self):
        archivo = self.cleaned_data["archivo"]
        validar_archivo(archivo)
        return archivo


class EvidenciaPlanForm(EstiloForm, forms.Form):
    archivo = forms.FileField(
        label="Archivo",
        help_text="PDF, DOC, DOCX, XLS, XLSX, PPTX, PNG, JPEG o EML; máximo 100 MB.",
    )
    descripcion = forms.CharField(
        label="Descripción de la evidencia",
        max_length=500,
        widget=forms.Textarea(attrs={
            "rows": 2,
            "placeholder": "Indica qué demuestra el documento o a qué parte del plan corresponde.",
        }),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["archivo"].widget.attrs["accept"] = ".pdf,.doc,.docx,.xls,.xlsx,.pptx,.png,.jpg,.jpeg,.eml"
        self.estilizar()

    def clean_archivo(self):
        archivo = self.cleaned_data["archivo"]
        validar_archivo(archivo)
        return archivo


class BuscarHallazgoForm(EstiloForm, forms.Form):
    ESTADO_PENDIENTES = "__PENDIENTES__"
    ESTADO_ANALISIS = "__ANALISIS__"
    FILTROS_RESUMEN = (
        (ESTADO_PENDIENTES, "Pendientes (requieren atención)"),
        (ESTADO_ANALISIS, "En análisis (incluye gestión PBI)"),
    )

    codigo = forms.CharField(label="Código o título", required=False)
    estado = forms.ChoiceField(choices=[("", "Todos")] + ESTADOS, required=False)
    tipo_registro = forms.ModelChoiceField(label="Tipo", queryset=TipoRegistro.objects.all(), required=False)
    proceso = forms.ModelChoiceField(queryset=Proceso.objects.all(), required=False)
    fuente_deteccion = forms.ModelChoiceField(
        label="Fuente de detección",
        queryset=FuenteDeteccion.objects.all(),
        required=False,
    )
    fecha_desde = forms.DateField(required=False, widget=FECHA)
    fecha_hasta = forms.DateField(required=False, widget=FECHA)

    def __init__(self, *args, estados_disponibles=None, **kwargs):
        super().__init__(*args, **kwargs)
        if estados_disponibles is not None:
            disponibles = {str(estado) for estado in estados_disponibles}
            solicitado = self.data.get("estado") if self.is_bound else self.initial.get("estado")
            if solicitado in dict(ESTADOS):
                disponibles.add(solicitado)
            self.fields["estado"].choices = [
                ("", "Todos"),
                *self.FILTROS_RESUMEN,
                *[
                    (codigo, etiqueta)
                    for codigo, etiqueta in ESTADOS
                    if codigo in disponibles
                ],
            ]
        self.estilizar()

    def clean(self):
        datos = super().clean()
        desde, hasta = datos.get("fecha_desde"), datos.get("fecha_hasta")
        if desde and hasta and desde > hasta:
            self.add_error("fecha_hasta", "La fecha final debe ser igual o posterior a la inicial.")
        return datos


class CargaMasivaHallazgosForm(forms.Form):
    archivo = forms.FileField(
        label="Plantilla completada",
        help_text="Suba la plantilla de una sola hoja, o un ZIP con el XLSX y sus evidencias. Máximo 100 MB.",
        widget=forms.ClearableFileInput(attrs={"accept": ".xlsx,.zip"}),
    )

    def clean_archivo(self):
        archivo = self.cleaned_data["archivo"]
        if not archivo.name.lower().endswith((".xlsx", ".zip")):
            raise forms.ValidationError("Seleccione un archivo XLSX o ZIP.")
        if archivo.size > 100 * 1024 * 1024:
            raise forms.ValidationError("El archivo supera 100 MB.")
        return archivo
