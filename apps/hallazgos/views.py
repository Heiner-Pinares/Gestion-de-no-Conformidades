"""Adaptadores HTTP. Las reglas y transacciones pertenecen a services."""
import io
from pathlib import Path
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from apps.accounts.permissions import (
    es_administrador,
    es_participante_hallazgo,
    exigir_administrador,
    puede_gestionar,
    puede_validar,
    puede_ver,
)
from apps.catalogos.models import CategoriaCausa
from .forms import (
    AccionForm, ActividadPlanForm, AnalisisCausaForm, BuscarHallazgoForm, ComunicacionForm,
    EvaluacionEficaciaForm, EvidenciaForm, EvidenciaPlanForm, HallazgoForm, PBIForm,
    ReprogramacionForm, SeguimientoForm, SeguimientoLineaForm, TransicionForm,
    CargaMasivaHallazgosForm, SolicitudEvaluacionEficaciaForm,
)
from .models import Accion, ArchivoEvidencia, Evidencia, Hallazgo, HistorialHallazgo, Notificacion
from .selectors import acciones_disponibles, hallazgos_visibles, indicadores, timeline_hallazgo
from .services import (
    AccionService, CausaService, CodigoSACService, ComunicacionService,
    CorreoCompromisoError, CorreoCompromisoService, EficaciaService,
    EvidenciaService, HallazgoService, PBIService, WorkflowService,
)
from .services.plantillas import generar_plantilla
from .importacion_masiva import ErrorCargaMasiva, procesar_carga
from .exportacion_masiva import generar_exportacion_masiva


def obtener_hallazgo(usuario, pk):
    return get_object_or_404(hallazgos_visibles(usuario), pk=pk)


def preparar_historial_hallazgo(pagina, hallazgo):
    """Añade presentación legible a la auditoría sin alterar los datos guardados."""
    tipos = {
        "EVALUACION_EFICACIA": ("evaluacion", "Evaluación de eficacia"),
        "SEGUIMIENTO_ACCION": ("seguimiento", "Seguimiento de compromiso"),
        "EVIDENCIA": ("evidencia", "Evidencia adjunta"),
        "REPROGRAMACION": ("reprogramacion", "Reprogramación aprobada"),
        "SOLICITUD_REPROGRAMACION": ("reprogramacion", "Solicitud de reprogramación"),
        "REPROGRAMACION_RECHAZADA": ("alerta", "Reprogramación rechazada"),
        "CREAR_ACCION": ("seguimiento", "Compromiso registrado"),
        "COMUNICACION": ("evidencia", "Comunicación registrada"),
        "REGISTRO_PBI": ("evidencia", "Referencia PBI registrada"),
        "FINALIZAR_ANALISIS": ("evaluacion", "Análisis de causa finalizado"),
        "REABRIR_ANALISIS": ("seguimiento", "Análisis de causa reabierto"),
        "GUARDAR_ANALISIS": ("seguimiento", "Análisis de causa actualizado"),
        "CREACION": ("general", "Hallazgo creado"),
        "ACTUALIZACION": ("general", "Identificación actualizada"),
        "DEVOLVER": ("alerta", "Corrección solicitada"),
        "CANCELAR": ("alerta", "Hallazgo cancelado"),
    }
    transiciones = {
        "ENVIAR", "VALIDAR", "INICIAR_INMEDIATA", "INICIAR_ANALISIS",
        "INICIAR_PBI", "PLANIFICAR", "INICIAR_IMPLEMENTACION",
        "ENVIAR_VERIFICACION", "CERRAR", "REABRIR",
        "CONTINUAR_IDENTIFICACION", "COMPLETAR_ANALISIS",
    }
    eventos = list(pagina.object_list)
    evidencia_ids = {
        evento.metadata_json.get("evidencia")
        for evento in eventos
        if evento.accion == "EVIDENCIA" and evento.metadata_json.get("evidencia")
    }
    evidencias = {
        evidencia.pk: evidencia
        for evidencia in hallazgo.evidencias.filter(pk__in=evidencia_ids)
    }
    for evento in eventos:
        evento.historial_tipo, evento.historial_etiqueta = tipos.get(
            evento.accion,
            ("transicion", "Transición de estado") if evento.accion in transiciones else ("general", "Detalle"),
        )
        evento.evidencia_detalle = evidencias.get(evento.metadata_json.get("evidencia"))
    pagina.object_list = eventos
    return pagina


def exigir_gestion(usuario, hallazgo):
    if not puede_gestionar(usuario, hallazgo):
        raise PermissionDenied


def errores(form, error):
    form.add_error(None, error.messages)


def redirigir_siguiente_paso(hallazgo):
    if hallazgo.estado == "EN_ANALISIS":
        return redirect("hallazgo_causa", pk=hallazgo.pk)
    if hallazgo.estado == "ACCION_INMEDIATA":
        return redirect("hallazgo_accion", pk=hallazgo.pk)
    return redirect("hallazgo_detalle", pk=hallazgo.pk)


def contexto_registro(form, *, hallazgo=None, **extra):
    contexto = {"form": form, "hallazgo": hallazgo, **extra}
    if hallazgo is not None:
        codigos = {
            str(tipo.pk): CodigoSACService.previsualizar(tipo=tipo)
            for tipo in form.fields["tipo_registro"].queryset
        }
        tipo_guardado_id = Hallazgo.objects.values_list("tipo_registro_id", flat=True).get(pk=hallazgo.pk)
        codigos[str(tipo_guardado_id)] = hallazgo.codigo
        seleccionado = form["tipo_registro"].value()
        contexto.update(
            codigos_sac=codigos,
            codigo_previsualizado=codigos.get(str(seleccionado), hallazgo.codigo),
        )
        return contexto
    codigos = {
        str(tipo.pk): CodigoSACService.previsualizar(tipo=tipo)
        for tipo in form.fields["tipo_registro"].queryset
    }
    seleccionado = form["tipo_registro"].value()
    contexto.update(codigos_sac=codigos, codigo_previsualizado=codigos.get(str(seleccionado), ""))
    return contexto


def completar_formulario(request, form, titulo, operacion, hallazgo=None, **contexto):
    if request.method == "POST" and form.is_valid():
        try:
            operacion(form.cleaned_data)
        except ValidationError as error:
            errores(form, error)
        else:
            messages.success(request, "La información se guardó correctamente.")
            return redirect("hallazgo_detalle", pk=hallazgo.pk)
    return render(request, "hallazgos/formulario.html", {"form": form, "titulo": titulo, "hallazgo": hallazgo, **contexto})


@login_required
def inicio(request):
    qs = hallazgos_visibles(request.user)
    resumen = indicadores(request.user)
    resumen["en_proceso"] = qs.exclude(estado__in=["BORRADOR", "PENDIENTE_VALIDACION", "DEVUELTO", "CERRADO", "CANCELADO"]).count()
    plantilla = "administrador/inicio.html" if es_administrador(request.user) else "hallazgos/inicio.html"
    contexto = {"recientes": qs[:8], "resumen": resumen}
    if es_administrador(request.user):
        metricas = [
            {
                "valor": resumen["total"], "etiqueta": "Total hallazgos",
                "detalle": "Registros del sistema", "tono": "blue", "icono": "document",
                "filtro": "",
            },
            {
                "valor": resumen["pendientes"], "etiqueta": "Pendientes",
                "detalle": "Requieren atención", "tono": "amber", "icono": "clock",
                "filtro": BuscarHallazgoForm.ESTADO_PENDIENTES,
            },
            {
                "valor": resumen["en_analisis"], "etiqueta": "En análisis",
                "detalle": "Análisis de causa raíz", "tono": "purple", "icono": "settings",
                "filtro": BuscarHallazgoForm.ESTADO_ANALISIS,
            },
            {
                "valor": resumen["cerrados"], "etiqueta": "Cerrados",
                "detalle": "Gestión finalizada", "tono": "green", "icono": "check",
                "filtro": "CERRADO",
            },
        ]
        contexto.update(
            metricas_admin=metricas,
            ultima_actualizacion=qs.order_by("-updated_at").values_list("updated_at", flat=True).first(),
        )
    return render(request, plantilla, contexto)


def ayuda(request):
    return render(request, "ayuda.html")


@login_required
def hallazgo_crear(request):
    if not request.user.has_perm("accounts.registrar_hallazgo"):
        raise PermissionDenied
    form = HallazgoForm(request.POST or None, usuario=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            hallazgo = HallazgoService.crear(usuario=request.user, datos=form.cleaned_data, borrador=False)
        except ValidationError as error:
            errores(form, error)
        else:
            destino = "análisis de causa raíz" if hallazgo.estado == "EN_ANALISIS" else "solución inmediata"
            messages.success(request, f"{hallazgo.codigo} avanzó a {destino}.")
            try:
                resultado_correo = CorreoCompromisoService.enviar_nuevo_hallazgo(
                    hallazgo=hallazgo,
                    usuario=request.user,
                )
            except CorreoCompromisoError as error:
                messages.warning(
                    request,
                    "El hallazgo se registró correctamente, pero no se pudo "
                    f"completar el correo al responsable: {error}",
                )
            else:
                if resultado_correo.aceptado:
                    messages.success(
                        request,
                        "El correo del nuevo hallazgo fue aceptado por sendmail. "
                        "La entrega final depende del sistema corporativo.",
                    )
            return redirigir_siguiente_paso(hallazgo)
    return render(request, "hallazgos/registro.html", contexto_registro(
        form,
        titulo="Registro de Solicitud de Acción Correctiva",
        timeline=timeline_hallazgo(Hallazgo(estado="BORRADOR")),
    ))


@login_required
def hallazgo_editar(request, pk):
    hallazgo = obtener_hallazgo(request.user, pk)
    administrador = es_administrador(request.user)
    autor = es_participante_hallazgo(request.user, hallazgo)
    revisor = puede_validar(request.user, hallazgo) and hallazgo.estado == "PENDIENTE_VALIDACION"
    ciclo = hallazgo.ciclo_actual
    accion_sin_actividades = hallazgo.estado == "ACCION_INMEDIATA" and ciclo is not None and not ciclo.acciones.exists()
    if not administrador and not ((autor and (hallazgo.estado in ["BORRADOR", "DEVUELTO", "EN_ANALISIS"] or accion_sin_actividades)) or revisor):
        raise PermissionDenied
    version = hallazgo.version
    form = HallazgoForm(request.POST or None, instance=hallazgo, usuario=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            version = forms.IntegerField(min_value=1).clean(request.POST.get("version"))
            with transaction.atomic():
                actualizado = HallazgoService.actualizar(
                    usuario=request.user, hallazgo=hallazgo, datos=form.cleaned_data,
                    version=version, completo=request.POST.get("accion") == "continuar",
                )
                if request.POST.get("accion") == "continuar" and actualizado.estado in {"BORRADOR", "DEVUELTO"}:
                    actualizado = WorkflowService.continuar_identificacion(usuario=request.user, hallazgo=actualizado)
                hallazgo = actualizado
        except ValidationError as error:
            errores(form, error)
        else:
            messages.success(request, "Identificación actualizada con trazabilidad.")
            if request.POST.get("accion") == "continuar":
                return redirigir_siguiente_paso(hallazgo)
            return redirect("hallazgo_detalle", pk=pk)
    return render(request, "hallazgos/registro.html", contexto_registro(
        form,
        hallazgo=hallazgo,
        version=version,
        titulo="Corregir identificación",
        timeline=timeline_hallazgo(hallazgo),
        edicion_administrativa=administrador,
    ))


@login_required
def hallazgo_etapa_admin(request, pk, etapa):
    """Navegación auditada entre etapas, exclusiva del administrador."""
    exigir_administrador(request.user)
    hallazgo = obtener_hallazgo(request.user, pk)
    if etapa == 1:
        return redirect("hallazgo_editar", pk=pk)
    if etapa == 2:
        if hallazgo.ciclo_actual is None:
            messages.warning(request, "Primero complete la identificación para crear el plan del hallazgo.")
            return redirect("hallazgo_editar", pk=pk)
        return redirect("hallazgo_causa", pk=pk)
    if etapa == 3:
        if hallazgo.ciclo_actual is None:
            messages.warning(request, "El hallazgo todavía no tiene un plan de compromisos.")
            return redirect("hallazgo_detalle", pk=pk)
        return redirect("hallazgo_acciones_seguimiento", pk=pk)
    if etapa == 4:
        if hallazgo.ciclo_actual is None:
            messages.warning(request, "El hallazgo todavía no tiene un plan para evaluar.")
            return redirect("hallazgo_detalle", pk=pk)
        return redirect("hallazgo_eficacia", pk=pk)
    raise Http404


@login_required
def hallazgo_buscar(request):
    qs = hallazgos_visibles(request.user)
    estados_disponibles = qs.order_by().values_list("estado", flat=True).distinct()
    form = BuscarHallazgoForm(
        request.GET or None,
        estados_disponibles=estados_disponibles,
    )
    if request.GET and form.is_valid():
        datos = form.cleaned_data
        if datos.get("codigo"):
            qs = qs.filter(Q(codigo__icontains=datos["codigo"]) | Q(titulo__icontains=datos["codigo"]))
        estado = datos.get("estado")
        if estado == BuscarHallazgoForm.ESTADO_PENDIENTES:
            qs = qs.exclude(estado__in=["CERRADO", "CANCELADO"])
        elif estado == BuscarHallazgoForm.ESTADO_ANALISIS:
            qs = qs.filter(estado__in=["EN_ANALISIS", "PBI_EN_GESTION"])
        elif estado:
            qs = qs.filter(estado=estado)
        for nombre in ("tipo_registro", "proceso", "fuente_deteccion"):
            if datos.get(nombre):
                qs = qs.filter(**{nombre: datos[nombre]})
        if datos.get("fecha_desde"):
            qs = qs.filter(fecha_registro__date__gte=datos["fecha_desde"])
        if datos.get("fecha_hasta"):
            qs = qs.filter(fecha_registro__date__lte=datos["fecha_hasta"])
    elif request.GET:
        qs = qs.none()
    filtros = request.GET.copy()
    filtros.pop("page", None)
    es_admin = es_administrador(request.user)
    plantilla = "administrador/hallazgos.html" if es_admin else "hallazgos/buscar.html"
    return render(request, plantilla, {
        "form": form,
        "page_obj": Paginator(qs, 10 if es_admin else 25).get_page(request.GET.get("page")),
        "filtros": filtros.urlencode(),
        "total_hallazgos": Hallazgo.objects.count() if es_admin else 0,
    })


@login_required
def hallazgo_carga_masiva(request):
    if not es_administrador(request.user):
        raise PermissionDenied
    form = CargaMasivaHallazgosForm(request.POST or None, request.FILES or None)
    resultado = None
    codigos_generados = []
    errores_carga = []
    if request.method == "POST" and form.is_valid():
        guardar = request.POST.get("accion") == "importar"
        try:
            resultado = procesar_carga(
                form.cleaned_data["archivo"],
                ejecutado_por=request.user,
                guardar=guardar,
            )
            codigos_generados = resultado.pop("codigos_generados", [])
        except ErrorCargaMasiva as exc:
            errores_carga = exc.errores
        else:
            if guardar:
                messages.success(request, f"Carga completada: {resultado['hallazgos']} hallazgos y {resultado['compromisos']} compromisos creados.")
            else:
                messages.success(request, "Validación correcta. No se guardó ningún dato; ya puede ejecutar Importar.")
    return render(request, "administrador/carga_masiva_hallazgos.html", {
        "form": form,
        "resultado": resultado,
        "codigos_generados": codigos_generados,
        "errores_carga": errores_carga,
    })


@login_required
def hallazgo_carga_masiva_plantilla(request):
    if not es_administrador(request.user):
        raise PermissionDenied
    ruta = Path(settings.BASE_DIR) / "resources" / "plantillas" / "plantilla_carga_masiva_hallazgos.xlsx"
    if not ruta.is_file():
        raise Http404("La plantilla de carga masiva no está instalada.")
    return FileResponse(
        ruta.open("rb"),
        as_attachment=True,
        filename="plantilla_carga_masiva_hallazgos.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@login_required
def hallazgos_exportar_todos(request):
    if not es_administrador(request.user):
        raise PermissionDenied
    contenido, _ = generar_exportacion_masiva()
    fecha = timezone.localdate().strftime("%Y%m%d")
    respuesta = FileResponse(
        io.BytesIO(contenido),
        as_attachment=True,
        filename=f"hallazgos_exportados_{fecha}.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    return respuesta


@login_required
@require_POST
def hallazgo_eliminar(request, pk):
    if not es_administrador(request.user):
        raise PermissionDenied
    hallazgo = get_object_or_404(Hallazgo, pk=pk)
    if request.POST.get("confirmacion", "").strip() != hallazgo.codigo:
        messages.error(request, "No se eliminó el hallazgo: la confirmación no corresponde al código del caso.")
        return redirect("hallazgo_buscar")
    codigo = HallazgoService.eliminar(usuario=request.user, hallazgo=hallazgo)
    messages.success(request, f"El hallazgo {codigo} y todos sus datos relacionados fueron eliminados.")
    return redirect("hallazgo_buscar")


@login_required
@require_POST
def hallazgos_eliminar_varios(request):
    if not es_administrador(request.user):
        raise PermissionDenied
    if request.POST.get("confirmacion", "").strip() != "ELIMINAR_SELECCIONADOS":
        messages.error(request, "No se eliminaron hallazgos porque faltó confirmar la operación.")
        return redirect("hallazgo_buscar")
    try:
        codigos = HallazgoService.eliminar_varios(
            usuario=request.user,
            ids=request.POST.getlist("hallazgo_ids"),
        )
    except ValidationError as error:
        messages.error(request, error.messages[0])
    else:
        messages.success(
            request,
            f"Se eliminaron {len(codigos)} hallazgos y todos sus datos relacionados.",
        )
    return redirect("hallazgo_buscar")


@login_required
@require_POST
def hallazgos_eliminar_todos(request):
    if not es_administrador(request.user):
        raise PermissionDenied
    if request.POST.get("confirmacion", "").strip() != "ELIMINAR TODO":
        messages.error(
            request,
            'No se eliminaron hallazgos. Escriba exactamente "ELIMINAR TODO" para confirmar.',
        )
        return redirect("hallazgo_buscar")
    try:
        codigos = HallazgoService.eliminar_todos(usuario=request.user)
    except ValidationError as error:
        messages.error(request, error.messages[0])
    else:
        messages.success(
            request,
            f"Se eliminaron los {len(codigos)} hallazgos y todos sus datos relacionados.",
        )
    return redirect("hallazgo_buscar")


@login_required
def hallazgo_plantilla_descargar(request, pk, tipo):
    """Entrega una copia completada de las plantillas oficiales del hallazgo."""
    hallazgo = obtener_hallazgo(request.user, pk)
    if hallazgo.estado != "CERRADO":
        raise Http404("Las plantillas solo están disponibles para hallazgos cerrados.")
    try:
        contenido, nombre = generar_plantilla(hallazgo, tipo)
    except ValueError as error:
        raise Http404(str(error)) from error
    return FileResponse(
        io.BytesIO(contenido),
        as_attachment=True,
        filename=nombre,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@login_required
def validaciones_admin(request):
    """Bandeja administrativa del paso 4; no interviene en la identificación."""
    if not es_administrador(request.user):
        raise PermissionDenied
    vista = request.GET.get("vista", "revision").strip().lower()
    if vista not in {"revision", "listos", "cerrados"}:
        vista = "revision"

    qs = hallazgos_visibles(request.user)
    prioridad = request.GET.get("prioridad", "").strip()
    desde = request.GET.get("desde", "").strip()
    hasta = request.GET.get("hasta", "").strip()
    if prioridad:
        qs = qs.filter(prioridad_snapshot=prioridad)
    if desde:
        qs = qs.filter(fecha_registro__date__gte=desde)
    if hasta:
        qs = qs.filter(fecha_registro__date__lte=hasta)

    casos_en_verificacion = list(qs.filter(estado="EN_VERIFICACION").order_by("-fecha_registro"))
    casos_listos = []
    casos_en_revision = []
    for hallazgo in casos_en_verificacion:
        ciclo = hallazgo.ciclo_actual
        ultima = ciclo.evaluaciones.first() if ciclo else None
        actividades_vigentes = ciclo.acciones.exclude(estado="CANCELADA") if ciclo else None
        hallazgo.listo_para_cierre = bool(
            ciclo
            and actividades_vigentes.exists()
            and not actividades_vigentes.exclude(estado="COMPLETADA", porcentaje_avance=100).exists()
            and ultima
            and ultima.resultado == "EFICAZ"
        )
        if hallazgo.listo_para_cierre:
            casos_listos.append(hallazgo)
        else:
            casos_en_revision.append(hallazgo)

    casos_cerrados = list(qs.filter(estado="CERRADO").order_by("-fecha_registro"))
    casos_por_vista = {
        "revision": casos_en_revision,
        "listos": casos_listos,
        "cerrados": casos_cerrados,
    }
    casos = casos_por_vista[vista]

    def enlace_vista(destino):
        parametros = request.GET.copy()
        parametros["vista"] = destino
        parametros.pop("page", None)
        return f"{reverse('validaciones_admin')}?{parametros.urlencode()}"

    pagina = Paginator(casos, 8).get_page(request.GET.get("page"))
    filtros = request.GET.copy()
    filtros.pop("page", None)
    return render(request, "administrador/validaciones.html", {
        "pagina": pagina,
        "filtros": filtros.urlencode(),
        "prioridad": prioridad,
        "desde": desde,
        "hasta": hasta,
        "vista_validacion": vista,
        "enlaces_validacion": {
            "revision": enlace_vista("revision"),
            "listos": enlace_vista("listos"),
            "cerrados": enlace_vista("cerrados"),
        },
        "resumen_validaciones": {
            "listos": len(casos_listos),
            "en_revision": len(casos_en_revision),
            "cerrados": len(casos_cerrados),
        },
    })


@login_required
def hallazgo_detalle(request, pk):
    h = obtener_hallazgo(request.user, pk)
    ciclo = h.ciclo_actual
    gestionar = puede_gestionar(request.user, h)
    actividades = list(
        ciclo.acciones.select_related("responsable").prefetch_related(
            Prefetch(
                "eventos",
                queryset=HistorialHallazgo.objects.select_related("usuario").order_by("-fecha_hora", "-pk"),
            ),
            "evidencias",
        )
        if ciclo else []
    )
    en_tratamiento = h.estado in {"ACCION_INMEDIATA", "EN_ANALISIS", "PBI_EN_GESTION", "PLAN_ACCION", "EN_IMPLEMENTACION", "REABIERTO"}
    for a in actividades:
        a.historial_compacto = [
            evento for evento in a.eventos.all()
            if evento.accion in {"SEGUIMIENTO_ACCION", "REPROGRAMACION"}
        ]
        evidencias_accion = list(a.evidencias.all())
        evidencias_por_id = {evidencia.pk: evidencia for evidencia in evidencias_accion}
        eventos_por_id = {evento.pk: evento for evento in a.eventos.all()}
        evidencias_usadas = set()
        for evento in a.historial_compacto:
            metadata = evento.metadata_json or {}
            ids = list(metadata.get("evidencia_ids") or [])
            if metadata.get("evidencia_id"):
                ids.append(metadata["evidencia_id"])
            solicitud = eventos_por_id.get(metadata.get("solicitud_id"))
            metadata_solicitud = solicitud.metadata_json or {} if solicitud else {}
            if metadata_solicitud.get("evidencia_id"):
                ids.append(metadata_solicitud["evidencia_id"])
            evento.evidencias_detalle = [
                evidencias_por_id[evidencia_id]
                for evidencia_id in dict.fromkeys(ids)
                if evidencia_id in evidencias_por_id
            ]
            if not evento.evidencias_detalle and evento.accion == "SEGUIMIENTO_ACCION":
                descripcion = f"Seguimiento: {evento.comentario.strip()}"
                candidatas = [
                    evidencia for evidencia in evidencias_accion
                    if evidencia.pk not in evidencias_usadas and evidencia.descripcion == descripcion
                ]
                if candidatas:
                    evento.evidencias_detalle = [min(
                        candidatas,
                        key=lambda evidencia: abs((evidencia.fecha_carga - evento.fecha_hora).total_seconds()),
                    )]
            evidencias_usadas.update(evidencia.pk for evidencia in evento.evidencias_detalle)
        a.reprogramaciones_count = sum(
            evento.accion == "REPROGRAMACION" for evento in a.historial_compacto
        )
        a.puede_actualizar = en_tratamiento and a.estado not in {"COMPLETADA", "CANCELADA"} and (gestionar or (a.responsable_id == request.user.pk and request.user.has_perm("accounts.registrar_hallazgo")))
        a.solicitud_reprogramacion = next((evento for evento in a.eventos.all()
            if evento.accion == "SOLICITUD_REPROGRAMACION" and evento.metadata_json.get("estado") == "PENDIENTE"), None)
        a.puede_aprobar_reprogramacion = bool(
            a.solicitud_reprogramacion
            and a.solicitud_reprogramacion.metadata_json.get("aprobador_id") == request.user.pk
        )
    autor = es_participante_hallazgo(request.user, h)
    historial = preparar_historial_hallazgo(
        Paginator(h.historial.select_related("usuario"), 20).get_page(request.GET.get("page")),
        h,
    )
    transiciones = acciones_disponibles(request.user, h)
    puede_solicitar_evaluacion = any(codigo == "enviar_verificacion" for codigo, _ in transiciones)
    ultima_evaluacion = ciclo.evaluaciones.first() if ciclo else None
    actividades_vigentes = [a for a in actividades if a.estado != "CANCELADA"]
    total_actividades = len(actividades_vigentes)
    actividades_completadas = sum(
        a.estado == "COMPLETADA" and a.porcentaje_avance == 100 for a in actividades_vigentes
    )
    cierre_listo = bool(
        h.estado == "EN_VERIFICACION"
        and total_actividades > 0
        and actividades_completadas == total_actividades
        and ultima_evaluacion
        and ultima_evaluacion.resultado == "EFICAZ"
    )
    fecha_inicio_plan = timezone.localtime(ciclo.fecha_inicio).date() if ciclo else None
    responsable_compromiso = bool(
        ciclo
        and request.user.has_perm("accounts.registrar_hallazgo")
        and ciclo.acciones.filter(responsable=request.user).exists()
    )
    reportante_hallazgo = bool(
        h.registrado_por_id == request.user.pk
        and request.user.has_perm("accounts.registrar_hallazgo")
    )
    puede_adjuntar_evidencia_plan = bool(
        ciclo
        and h.estado not in {"CERRADO", "CANCELADO"}
        and (
            gestionar
            or puede_validar(request.user, h)
            or responsable_compromiso
            or reportante_hallazgo
            or es_administrador(request.user)
        )
    )
    context = {
        "hallazgo": h, "ciclo": ciclo, "timeline": timeline_hallazgo(h),
        "transiciones": [(codigo, etiqueta) for codigo, etiqueta in transiciones if codigo != "cerrar"],
        "acciones": actividades,
        "gestionar": gestionar and en_tratamiento, "puede_editar": (autor and (h.estado in {"BORRADOR", "DEVUELTO", "EN_ANALISIS"} or (h.estado == "ACCION_INMEDIATA" and ciclo is not None and not ciclo.acciones.exists()))) or (puede_validar(request.user, h) and h.estado == "PENDIENTE_VALIDACION"),
        "puede_causa": gestionar and h.estado == "EN_ANALISIS",
        "puede_reabrir_analisis": bool(
            gestionar
            and ciclo
            and ciclo.analisis_fin is not None
            and not actividades
            and h.estado in {"ACCION_INMEDIATA", "PBI_EN_GESTION", "PLAN_ACCION"}
        ),
        "puede_accion": gestionar and h.estado in {"ACCION_INMEDIATA", "REABIERTO", "PLAN_ACCION", "EN_IMPLEMENTACION"},
        "puede_pbi": gestionar and h.estado in {"PBI_EN_GESTION", "PLAN_ACCION", "EN_IMPLEMENTACION"} and h.origen_tecnologico,
        "puede_evaluar": puede_validar(request.user, h) and request.user.has_perm("accounts.evaluar_eficacia") and h.estado == "EN_VERIFICACION",
        "historial": historial,
        "ciclos": h.ciclos.prefetch_related("evaluaciones__evaluador", "acciones__responsable", "comunicaciones", "pbis"),
        "mostrar_cierre_administrativo": h.estado == "EN_VERIFICACION",
        "es_administrador": es_administrador(request.user),
        "cierre_listo": cierre_listo,
        "puede_aprobar_cierre": cierre_listo and any(codigo == "cerrar" for codigo, _ in transiciones),
        "ultima_evaluacion": ultima_evaluacion,
        "total_actividades": total_actividades,
        "actividades_completadas": actividades_completadas,
        "reprogramacion_form": ReprogramacionForm(solicitante=request.user),
        "evidencias_plan": ciclo.evidencias_cierre.select_related("subido_por") if ciclo else Evidencia.objects.none(),
        "evidencia_plan_form": EvidenciaPlanForm(),
        "puede_adjuntar_evidencia_plan": puede_adjuntar_evidencia_plan,
        "hallazgo_admite_evidencias": h.estado not in {"CERRADO", "CANCELADO"},
        "solicitud_evaluacion_form": SolicitudEvaluacionEficaciaForm(
            fecha_minima=fecha_inicio_plan,
        ),
        "analisis_pendiente": bool(
            gestionar
            and h.es_critica == "SI"
            and ciclo
            and ciclo.analisis_fin is None
            and h.estado in {"ACCION_INMEDIATA", "PBI_EN_GESTION", "PLAN_ACCION", "EN_IMPLEMENTACION"}
        ),
        "abrir_evaluacion": puede_solicitar_evaluacion and request.GET.get("abrir_evaluacion") == "1",
        "evaluacion_enviada": request.GET.get("evaluacion_enviada") == "1",
    }
    return render(request, "hallazgos/detalle.html", context)


@login_required
@require_POST
def hallazgo_solicitar_evaluacion(request, pk):
    h = obtener_hallazgo(request.user, pk)
    disponibles = dict(acciones_disponibles(request.user, h))
    if "enviar_verificacion" not in disponibles:
        raise PermissionDenied
    ciclo = h.ciclo_actual
    fecha_inicio = timezone.localtime(ciclo.fecha_inicio).date() if ciclo else None
    form = SolicitudEvaluacionEficaciaForm(
        request.POST,
        request.FILES,
        fecha_minima=fecha_inicio,
    )
    if not form.is_valid():
        for errores_campo in form.errors.values():
            for mensaje in errores_campo:
                messages.error(request, mensaje)
        return redirect(f"{reverse('hallazgo_detalle', args=[h.pk])}?abrir_evaluacion=1")
    datos = form.cleaned_data
    try:
        with transaction.atomic():
            evidencia = EvidenciaService.subir(
                usuario=request.user,
                hallazgo=h,
                archivo=datos["archivo"],
                descripcion=f"Evaluación de eficacia · {datos['titulo_falla']}: {datos['comentario']}",
            )
            WorkflowService.ejecutar(
                usuario=request.user,
                hallazgo=h,
                accion="enviar_verificacion",
                comentario=datos["comentario"],
                metadata={
                    "titulo_falla": datos["titulo_falla"],
                    "fecha_evaluacion_solicitada": datos["fecha_evaluacion"].isoformat(),
                    "evidencia": evidencia.pk,
                    "ciclo": ciclo.numero,
                },
            )
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
        return redirect(f"{reverse('hallazgo_detalle', args=[h.pk])}?abrir_evaluacion=1")
    return redirect(f"{reverse('hallazgo_detalle', args=[h.pk])}?evaluacion_enviada=1")


@login_required
def hallazgo_transicion(request, pk, accion):
    h = obtener_hallazgo(request.user, pk)
    disponibles = dict(acciones_disponibles(request.user, h))
    if accion not in disponibles:
        raise PermissionDenied
    if accion == "enviar_verificacion":
        return redirect(f"{reverse('hallazgo_detalle', args=[h.pk])}?abrir_evaluacion=1")
    form = TransicionForm(request.POST or None, initial={"version": h.version})
    if accion == "cerrar":
        form.fields["comentario"].required = True
        form.fields["comentario"].label = "Comentario del visto bueno"
        form.fields["confirmar"].label = "Confirmo el visto bueno y el cierre definitivo del hallazgo."
    return completar_formulario(request, form, disponibles[accion], lambda d: WorkflowService.ejecutar(usuario=request.user, hallazgo=h, accion=accion, comentario=d.get("comentario", ""), version=d.get("version")), h,
        aviso=f"Estado actual: {h.get_estado_display()}. Se comprobarán los requisitos antes de confirmar.",
        peligro="Esta decisión queda registrada en el historial. Indica el motivo y confirma la acción." if accion in {"cerrar", "cancelar", "devolver", "reabrir"} else "")


@login_required
def hallazgo_causa(request, pk):
    h = obtener_hallazgo(request.user, pk)
    exigir_gestion(request.user, h)
    ciclo = h.ciclo_actual
    administrador = es_administrador(request.user)
    completando_analisis_pendiente = bool(
        ciclo
        and ciclo.analisis_fin is None
        and h.estado in {"ACCION_INMEDIATA", "PBI_EN_GESTION", "PLAN_ACCION", "EN_IMPLEMENTACION"}
    )
    if not administrador and h.estado != "EN_ANALISIS" and not completando_analisis_pendiente:
        raise PermissionDenied
    analisis = ciclo
    form = AnalisisCausaForm(request.POST or None, instance=analisis)
    if request.method == "POST" and form.is_valid():
        finalizar = request.POST.get("finalizar") == "1"
        try:
            with transaction.atomic():
                CausaService.guardar(usuario=request.user, hallazgo=h, datos=form.datos_servicio(), finalizar=finalizar)
                if finalizar and h.estado == "EN_ANALISIS" and not administrador:
                    h = WorkflowService.completar_analisis(usuario=request.user, hallazgo=h)
        except ValidationError as error:
            errores(form, error)
        else:
            if finalizar:
                if administrador:
                    messages.success(
                        request,
                        "El administrador actualizó el análisis de causa sin modificar el estado del hallazgo.",
                    )
                    return redirect("hallazgo_detalle", pk=pk)
                if completando_analisis_pendiente:
                    messages.success(
                        request,
                        "Análisis de causa completado. Ya puedes registrar la evaluación de eficacia.",
                    )
                    return redirect(f"{reverse('hallazgo_detalle', args=[pk])}?abrir_evaluacion=1")
                messages.success(request, "Checklist completado. El paso 3 está habilitado.")
                if h.estado == "PBI_EN_GESTION":
                    return redirect("hallazgo_pbi", pk=pk)
                return redirect("hallazgo_accion", pk=pk)
            messages.success(request, "Checklist guardado. Puedes continuar completándolo.")
            return redirect("hallazgo_causa", pk=pk)
    grupos = []
    abrir_error = True
    intento_finalizar = request.method == "POST" and request.POST.get("finalizar") == "1"
    for grupo in form.categorias:
        preguntas = [{"obj": p["pregunta"], "texto": p["texto"], "respuesta": p["respuesta"], "comentario": p["comentario"]} for p in grupo["preguntas"]]
        otro = grupo.get("otro")
        tiene_error_otro = bool(otro and (otro["texto"].errors or otro["respuesta"].errors or otro["comentario"].errors))
        tiene_error = any(x["respuesta"].errors or x["comentario"].errors for x in preguntas) or tiene_error_otro
        incompleto = intento_finalizar and any(not x["respuesta"].value() for x in preguntas)
        abrir = abrir_error and (tiene_error or incompleto)
        if abrir:
            abrir_error = False
        grupos.append({"categoria": grupo["categoria"], "preguntas": preguntas, "otro": otro, "abrir": abrir})
    return render(request, "hallazgos/causa.html", {"hallazgo": h, "ciclo": ciclo, "form": form, "grupos": grupos, "campos_control": [form[n] for n in form.fields if n.startswith("control_")], "timeline": timeline_hallazgo(h), "edicion_administrativa": administrador})


@login_required
@require_POST
def hallazgo_reabrir_analisis(request, pk):
    h = obtener_hallazgo(request.user, pk)
    try:
        WorkflowService.reabrir_analisis(usuario=request.user, hallazgo=h)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
        return redirect("hallazgo_accion", pk=pk)
    messages.success(
        request,
        "El análisis fue reabierto. Tus respuestas anteriores se conservaron para que puedas completarlas o corregirlas.",
    )
    return redirect("hallazgo_causa", pk=pk)


@login_required
def hallazgo_accion(request, pk):
    h = obtener_hallazgo(request.user, pk)
    exigir_gestion(request.user, h)
    if h.estado not in {"ACCION_INMEDIATA", "REABIERTO", "PLAN_ACCION", "EN_IMPLEMENTACION"}:
        raise PermissionDenied
    ActividadFormSet = forms.formset_factory(ActividadPlanForm, extra=0, can_delete=True, min_num=1, validate_min=True)
    ciclo = h.ciclo_actual
    acciones_existentes = ciclo.acciones.count()
    tipos_existentes = set(
        ciclo.acciones.exclude(estado="CANCELADA").values_list("tipo", flat=True)
    )
    if acciones_existentes:
        requiere_correctiva = h.estado == "PLAN_ACCION" and h.es_critica == "SI" and not ciclo.acciones.filter(tipo="CORRECTIVA").exclude(estado="CANCELADA").exists()
        inicial = [{
            "tipo": "CORRECTIVA",
            "descripcion": "Definir acción correctiva" if requiere_correctiva else "",
            "fet_inicial": timezone.localdate(),
        }]
    else:
        inicial = [{"tipo": "INMEDIATA", "descripcion": "Registrar solución inmediata", "fet_inicial": timezone.localdate()}]
    formset = ActividadFormSet(
        request.POST or None,
        initial=inicial if request.method == "GET" else None,
        prefix="actividades",
        form_kwargs={"es_critica": h.es_critica == "SI"},
    )
    if request.method == "POST" and formset.is_valid():
        formularios = [f for f in formset.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]
        acciones_creadas = []
        try:
            tipos = set(tipos_existentes)
            tipos.update(f.cleaned_data["tipo"] for f in formularios)
            if h.es_critica == "SI" and not {"INMEDIATA", "CORRECTIVA"}.issubset(tipos):
                raise ValidationError(
                    "No puedes guardar todavía: una no conformidad crítica debe incluir como mínimo "
                    "una Solución inmediata y una Acción correctiva."
                )
            if h.es_critica != "SI" and "INMEDIATA" not in tipos:
                raise ValidationError(
                    "No puedes guardar todavía: una no conformidad no crítica debe incluir como mínimo "
                    "una Solución inmediata."
                )
            with transaction.atomic():
                for formulario in formularios:
                    acciones_creadas.append(
                        AccionService.crear(
                            usuario=request.user,
                            hallazgo=h,
                            datos=formulario.datos_servicio(),
                        )
                    )
                h.refresh_from_db()
                if h.estado == "PLAN_ACCION":
                    h = WorkflowService.ejecutar(usuario=request.user, hallazgo=h, accion="iniciar_implementacion")
        except ValidationError as error:
            formset._non_form_errors = formset.error_class(error.messages)
        else:
            aceptados = 0
            fallidos = []
            for accion in acciones_creadas:
                try:
                    resultado = CorreoCompromisoService.enviar_asignacion(
                        accion=accion,
                        usuario=request.user,
                    )
                except CorreoCompromisoError as error:
                    fallidos.append(f"{accion.codigo}: {error}")
                else:
                    aceptados += int(resultado.aceptado)
            if aceptados:
                messages.success(
                    request,
                    f"{aceptados} correo(s) de asignación fueron aceptados por sendmail. "
                    "La entrega final al buzón depende del sistema corporativo.",
                )
            if fallidos:
                messages.warning(
                    request,
                    "Los compromisos se guardaron, pero no se pudo completar el correo: "
                    + " | ".join(fallidos),
                )
            return redirect("hallazgo_acciones_creadas", pk=h.pk)
    siguiente = acciones_existentes + 1
    return render(request, "hallazgos/plan_actividades.html", {
        "hallazgo": h, "formset": formset, "timeline": timeline_hallazgo(h), "siguiente_numero": siguiente,
        "puede_volver_identificacion": acciones_existentes == 0,
        "puede_editar_analisis": acciones_existentes == 0 and ciclo.analisis_fin is not None,
        "modo_adicional": acciones_existentes > 0,
        "requiere_accion_correctiva": h.es_critica == "SI",
        "tiene_solucion_inmediata": "INMEDIATA" in tipos_existentes,
        "tiene_accion_correctiva": "CORRECTIVA" in tipos_existentes,
    })


@login_required
def hallazgo_acciones_creadas(request, pk):
    h = obtener_hallazgo(request.user, pk)
    ciclo = h.ciclo_actual
    acciones = ciclo.acciones.select_related("responsable").prefetch_related("eventos") if ciclo else Accion.objects.none()
    return render(request, "hallazgos/actividades_creadas.html", {"hallazgo": h, "acciones": acciones})


@login_required
def hallazgo_acciones_seguimiento(request, pk):
    h = obtener_hallazgo(request.user, pk)
    exigir_gestion(request.user, h)
    administrador = es_administrador(request.user)
    ciclo = h.ciclo_actual
    acciones = list(ciclo.acciones.select_related("responsable").prefetch_related("eventos") if ciclo else [])
    lineas = []
    todos_validos = True
    for accion in acciones:
        prefijo = f"accion-{accion.pk}"
        formulario = None if not administrador and accion.estado in {"COMPLETADA", "CANCELADA"} else SeguimientoLineaForm(
            request.POST or None,
            prefix=prefijo,
            accion=accion,
            edicion_administrativa=administrador,
            initial={"estado": accion.estado, "fecha_real": accion.fecha_real},
        )
        if request.method == "POST" and formulario is not None:
            todos_validos = formulario.is_valid() and todos_validos
        fechas = [e.metadata_json.get("nueva_fecha", "—") for e in accion.reprogramaciones]
        fechas += ["—"] * (3 - len(fechas))
        lineas.append({"accion": accion, "form": formulario, "reprogramaciones": fechas[:3]})
    error_general = ""
    accion_solicitada = request.POST.get("accion", "guardar")
    if request.method == "POST" and accion_solicitada not in {"guardar", "evaluar"}:
        error_general = "La acción solicitada no es válida."
    elif request.method == "POST" and todos_validos:
        try:
            with transaction.atomic():
                for linea in lineas:
                    accion, formulario = linea["accion"], linea["form"]
                    if formulario is None:
                        continue
                    estado = formulario.cleaned_data["estado"]
                    fecha_real = formulario.cleaned_data.get("fecha_real")
                    cambio_administrativo = administrador and any(
                        formulario.cleaned_data[campo] != getattr(accion, campo)
                        for campo in ("tipo", "descripcion", "responsable", "fet_inicial", "fecha_vigente")
                    )
                    if estado != accion.estado or fecha_real != accion.fecha_real or cambio_administrativo:
                        avance = 100 if estado == "COMPLETADA" else (50 if estado == "EN_PROCESO" else 0)
                        AccionService.seguir(usuario=request.user, accion=accion, datos={
                            "estado": estado,
                            "porcentaje_avance": avance,
                            "fecha_real": fecha_real,
                            "comentario": (
                                "Corrección administrativa registrada desde la navegación por etapas."
                                if administrador
                                else "Actualización registrada desde el seguimiento de actividades."
                            ),
                            **({
                                "tipo": formulario.cleaned_data["tipo"],
                                "descripcion": formulario.cleaned_data["descripcion"],
                                "responsable": formulario.cleaned_data["responsable"],
                                "fet_inicial": formulario.cleaned_data["fet_inicial"],
                                "fecha_vigente": formulario.cleaned_data["fecha_vigente"],
                            } if administrador else {}),
                        }, edicion_administrativa=administrador)
                h.refresh_from_db()
                if accion_solicitada == "evaluar" and h.estado != "EN_VERIFICACION":
                    WorkflowService.ejecutar(usuario=request.user, hallazgo=h, accion="enviar_verificacion")
        except ValidationError as error:
            error_general = " ".join(error.messages)
        else:
            if accion_solicitada == "evaluar":
                messages.success(
                    request,
                    "El hallazgo fue enviado a Calidad para la evaluación de eficacia.",
                )
                return redirect("hallazgo_detalle", pk=h.pk)
            messages.success(
                request,
                "Las actividades fueron corregidas con trazabilidad administrativa."
                if administrador
                else "El seguimiento de las actividades fue guardado.",
            )
            return redirect("hallazgo_acciones_seguimiento", pk=h.pk)
    actividades_vigentes = [a for a in acciones if a.estado != "CANCELADA"]
    total = len(actividades_vigentes)
    completadas = sum(a.estado == "COMPLETADA" for a in actividades_vigentes)
    progreso = round(100 * completadas / total) if total else 0
    puede_evaluar = bool(
        total > 0
        and completadas == total
        and h.estado in {"ACCION_INMEDIATA", "EN_IMPLEMENTACION"}
    )
    return render(request, "hallazgos/seguimiento_actividades.html", {
        "hallazgo": h, "lineas": lineas, "total": total, "completadas": completadas,
        "progreso": progreso, "puede_evaluar": puede_evaluar,
        "pendientes": total - completadas, "error_general": error_general,
        "timeline": timeline_hallazgo(h), "edicion_administrativa": administrador,
    })


def obtener_accion(usuario, pk):
    a = get_object_or_404(Accion.objects.select_related("ciclo__hallazgo", "responsable").prefetch_related("eventos"), pk=pk)
    if not puede_ver(usuario, a.hallazgo):
        raise Http404
    if not puede_gestionar(usuario, a.hallazgo) and not (a.responsable_id == usuario.pk and usuario.has_perm("accounts.registrar_hallazgo")):
        raise PermissionDenied
    return a


@login_required
def accion_seguimiento(request, pk):
    a = obtener_accion(request.user, pk)
    ahora = timezone.localtime().replace(second=0, microsecond=0)
    form = SeguimientoForm(
        request.POST or None,
        request.FILES or None,
        accion=a,
        initial={"porcentaje_avance": a.porcentaje_avance, "fecha_seguimiento": ahora},
    )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                actualizada = AccionService.seguir(
                    usuario=request.user,
                    accion=a,
                    datos=form.datos_servicio(),
                )
                archivo = form.cleaned_data.get("archivo")
                if archivo:
                    evidencia = EvidenciaService.subir(
                        usuario=request.user,
                        hallazgo=actualizada.hallazgo,
                        accion=actualizada,
                        archivo=archivo,
                        descripcion=f"Seguimiento: {form.cleaned_data['comentario'].strip()}",
                    )
                    seguimiento = actualizada.seguimientos.filter(usuario=request.user).order_by(
                        "-fecha_hora", "-pk"
                    ).first()
                    metadata = dict(seguimiento.metadata_json or {})
                    metadata["evidencia_ids"] = list(dict.fromkeys([
                        *(metadata.get("evidencia_ids") or []), evidencia.pk,
                    ]))
                    seguimiento.metadata_json = metadata
                    seguimiento.save(update_fields=["metadata_json"])
        except ValidationError as error:
            errores(form, error)
        else:
            messages.success(request, f"El seguimiento de {a.codigo} fue guardado.")
            return redirect("hallazgo_detalle", pk=a.hallazgo.pk)
    return render(request, "hallazgos/seguimiento_accion.html", {
        "form": form,
        "hallazgo": a.hallazgo,
        "accion": a,
        "fecha_seguimiento": ahora,
    })


@login_required
def accion_reprogramar(request, pk):
    a = obtener_accion(request.user, pk)
    form = ReprogramacionForm(request.POST or None, request.FILES or None, solicitante=request.user, accion=a)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                solicitud = AccionService.solicitar_reprogramacion(
                    usuario=request.user, accion=a,
                    nueva_fecha=form.cleaned_data["nueva_fecha"],
                    motivo=form.cleaned_data["motivo"],
                    aprobador=form.cleaned_data["aprobador"],
                )
                archivo = form.cleaned_data.get("archivo")
                if archivo:
                    evidencia = EvidenciaService.subir(
                        usuario=request.user, hallazgo=a.hallazgo, accion=a, archivo=archivo,
                        descripcion=f"Solicitud de reprogramación: {form.cleaned_data['motivo'].strip()}",
                    )
                    metadata = dict(solicitud.metadata_json)
                    metadata["evidencia_id"] = evidencia.pk
                    solicitud.metadata_json = metadata
                    solicitud.save(update_fields=["metadata_json"])
        except ValidationError as error:
            errores(form, error)
        else:
            messages.success(request, f"La solicitud para reprogramar {a.codigo} fue enviada a aprobación.")
            try:
                CorreoCompromisoService.enviar_reprogramacion(
                    solicitud=solicitud,
                    usuario=request.user,
                )
            except CorreoCompromisoError as error:
                messages.warning(
                    request,
                    "La solicitud quedó registrada, pero no se pudo enviar el correo "
                    f"al responsable de jefatura: {error}",
                )
            return redirect("hallazgo_detalle", pk=a.hallazgo.pk)
    return render(request, "hallazgos/reprogramacion_accion.html", {
        "form": form, "hallazgo": a.hallazgo, "accion": a,
    })


@login_required
@require_POST
def accion_reprogramacion_resolver(request, pk, decision):
    if decision not in {"aprobar", "rechazar"}:
        raise Http404
    solicitud = get_object_or_404(
        HistorialHallazgo.objects.select_related("accion_relacionada__ciclo__hallazgo"),
        pk=pk, accion="SOLICITUD_REPROGRAMACION",
    )
    hallazgo = solicitud.hallazgo
    try:
        AccionService.resolver_reprogramacion(
            usuario=request.user, solicitud_id=solicitud.pk, aprobar=decision == "aprobar",
        )
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        resultado = "aprobada" if decision == "aprobar" else "rechazada"
        messages.success(request, f"La solicitud de reprogramación fue {resultado}.")
    return redirect("hallazgo_detalle", pk=hallazgo.pk)


@login_required
def hallazgo_eficacia(request, pk):
    h = obtener_hallazgo(request.user, pk)
    administrador = es_administrador(request.user)
    autorizado = administrador or (
        puede_validar(request.user, h)
        and request.user.has_perm("accounts.evaluar_eficacia")
    )
    if not autorizado or (not administrador and h.estado != "EN_VERIFICACION"):
        raise PermissionDenied
    ciclo = h.ciclo_actual
    if ciclo is None:
        messages.error(request, "El hallazgo todavía no tiene un plan para evaluar.")
        return redirect("hallazgo_detalle", pk=h.pk)
    ultima_evaluacion = ciclo.evaluaciones.first()
    actividades_vigentes = ciclo.acciones.exclude(estado="CANCELADA") if ciclo else None
    actividades_incompletas = (
        not actividades_vigentes.exists()
        or actividades_vigentes.exclude(estado="COMPLETADA", porcentaje_avance=100).exists()
    )
    if actividades_incompletas and not (administrador and ultima_evaluacion is not None):
        messages.error(request, "Termine todas las actividades al 100 % antes de pasar a la evaluación de eficacia. Las canceladas no se consideran.")
        return redirect("hallazgo_acciones_seguimiento", pk=h.pk)
    inicial = {
        "fecha_evaluacion": ultima_evaluacion.fecha_evaluacion if ultima_evaluacion else timezone.localdate(),
        "resultado": ultima_evaluacion.resultado if ultima_evaluacion else None,
        "comentario": ultima_evaluacion.comentario if ultima_evaluacion else "",
    }
    form = EvaluacionEficaciaForm(request.POST or None, initial=inicial)
    if request.method == "POST" and form.is_valid():
        try:
            EficaciaService.evaluar(
                usuario=request.user,
                hallazgo=h,
                datos=form.cleaned_data,
                edicion_administrativa=administrador,
            )
        except ValidationError as error:
            errores(form, error)
        else:
            messages.success(
                request,
                "La evaluación fue corregida con trazabilidad administrativa."
                if administrador
                else "La evaluación de eficacia fue guardada correctamente.",
            )
            return redirect("hallazgo_detalle", pk=h.pk)
    acciones = list(h.ciclo_actual.acciones.exclude(estado="CANCELADA").prefetch_related("eventos"))
    total = len(acciones)
    completadas = sum(a.estado == "COMPLETADA" for a in acciones)
    eficiencia = round(sum(a.eficiencia for a in acciones) / total) if total else 0
    return render(request, "hallazgos/eficacia.html", {
        "hallazgo": h, "form": form, "timeline": timeline_hallazgo(h), "total": total,
        "completadas": completadas, "abiertas": total - completadas, "eficiencia": eficiencia,
        "edicion_administrativa": administrador,
        "ultima_evaluacion": ultima_evaluacion,
    })


@login_required
def hallazgo_pbi(request, pk):
    h = obtener_hallazgo(request.user, pk)
    exigir_gestion(request.user, h)
    form = PBIForm(request.POST or None)
    return completar_formulario(request, form, "Registrar referencia PBI", lambda d: PBIService.guardar(usuario=request.user, hallazgo=h, datos=d), h, aviso="Registra la referencia del PBI gestionado en Helix. Esta pantalla no crea ni envía tickets externos.")


@login_required
def hallazgo_comunicacion(request, pk):
    h = obtener_hallazgo(request.user, pk)
    exigir_gestion(request.user, h)
    form = ComunicacionForm(request.POST or None, initial={"fecha": timezone.localtime().strftime("%Y-%m-%dT%H:%M")})
    return completar_formulario(request, form, "Registrar comunicación", lambda d: ComunicacionService.registrar(usuario=request.user, hallazgo=h, datos=d), h, aviso="Deja constancia de una comunicación ya realizada: destinatarios, medio, fecha y contenido.")


@login_required
def hallazgo_evidencia(request, pk):
    h = obtener_hallazgo(request.user, pk)
    form = EvidenciaForm(request.POST or None, request.FILES or None, hallazgo=h)
    return completar_formulario(request, form, "Adjuntar evidencia", lambda d: EvidenciaService.subir(usuario=request.user, hallazgo=h, **d), h, multipart=True, aviso="PDF, documentos de Office —incluido PPTX—, imágenes o EML de hasta 100 MB. La descarga requiere acceso al caso.")


@login_required
@require_POST
def hallazgo_evidencia_plan(request, pk):
    h = obtener_hallazgo(request.user, pk)
    ciclo = h.ciclo_actual
    if ciclo is None:
        raise PermissionDenied
    form = EvidenciaPlanForm(request.POST, request.FILES)
    if not form.is_valid():
        for errores_campo in form.errors.values():
            for mensaje in errores_campo:
                messages.error(request, mensaje)
        return redirect(f"{reverse('hallazgo_detalle', args=[h.pk])}#evidencias-plan")
    try:
        EvidenciaService.subir(
            usuario=request.user,
            hallazgo=h,
            cierre=ciclo,
            **form.cleaned_data,
        )
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(request, "La evidencia complementaria fue agregada al plan correctamente.")
    return redirect(f"{reverse('hallazgo_detalle', args=[h.pk])}#evidencias-plan")


@login_required
def evidencia_descargar(request, pk):
    evidencia = get_object_or_404(
        Evidencia.objects.select_related("hallazgo__proceso", "contenido_db"),
        pk=pk,
    )
    if not puede_ver(request.user, evidencia.hallazgo):
        raise Http404
    try:
        forzar_descarga = evidencia.mime_type == "message/rfc822"
        respuesta = FileResponse(
            io.BytesIO(bytes(evidencia.contenido_db.contenido)),
            as_attachment=forzar_descarga or request.GET.get("ver") != "1",
            filename=evidencia.nombre_original,
            content_type=evidencia.mime_type,
        )
    except ArchivoEvidencia.DoesNotExist as error:
        raise Http404("La evidencia no está disponible.") from error
    respuesta["X-Content-Type-Options"] = "nosniff"
    respuesta["Cache-Control"] = "private, no-store"
    return respuesta


@login_required
def notificaciones(request):
    qs = request.user.notificaciones.filter(hallazgo__in=hallazgos_visibles(request.user)).select_related("hallazgo")
    return render(request, "hallazgos/notificaciones.html", {"pagina": Paginator(qs, 25).get_page(request.GET.get("page"))})


@login_required
@require_POST
def notificacion_leer(request, pk):
    aviso = get_object_or_404(Notificacion, pk=pk, usuario=request.user, hallazgo__in=hallazgos_visibles(request.user))
    if not aviso.leida:
        aviso.leida, aviso.fecha_lectura = True, timezone.now()
        aviso.save(update_fields=["leida", "fecha_lectura"])
    return redirect("hallazgo_detalle", pk=aviso.hallazgo_id)
