"""Estados estructurales del workflow; las transiciones se validan en Python."""
ESTADOS = [
    ("BORRADOR", "Borrador"), ("PENDIENTE_VALIDACION", "Pendiente de validación"),
    ("DEVUELTO", "Devuelto"), ("VALIDADO", "Validado"),
    ("ACCION_INMEDIATA", "Acción inmediata"), ("EN_ANALISIS", "En análisis"),
    ("PBI_EN_GESTION", "PBI en gestión"), ("PLAN_ACCION", "Plan de acción"),
    ("EN_IMPLEMENTACION", "En implementación"), ("EN_VERIFICACION", "En verificación"),
    ("CERRADO", "Cerrado"), ("REABIERTO", "Reabierto"), ("CANCELADO", "Cancelado"),
]

# Agrupaciones visibles en el panel y en el filtro de Seguimiento. Son
# excluyentes para que sus cantidades siempre coincidan con el total.
GRUPO_EN_PROCESO = "__EN_PROCESO__"
GRUPO_EN_CALIDAD = "__EN_CALIDAD__"
GRUPO_CERRADOS = "__CERRADOS__"
ESTADOS_EN_CALIDAD = {"PENDIENTE_VALIDACION", "EN_VERIFICACION"}
ESTADOS_FINALIZADOS = {"CERRADO", "CANCELADO"}
ESTADOS_EN_PROCESO = {
    codigo for codigo, _ in ESTADOS
    if codigo not in ESTADOS_EN_CALIDAD | ESTADOS_FINALIZADOS
}
GRUPOS_ESTADO = [
    (GRUPO_EN_PROCESO, "En proceso"),
    (GRUPO_EN_CALIDAD, "En Calidad"),
    (GRUPO_CERRADOS, "Cerrados"),
]


def grupo_estado_hallazgo(estado):
    if estado in ESTADOS_EN_CALIDAD:
        return "EN_CALIDAD"
    if estado in ESTADOS_FINALIZADOS:
        return "CERRADO"
    return "EN_PROCESO"


def etiqueta_grupo_estado(estado):
    return {
        "EN_PROCESO": "En proceso",
        "EN_CALIDAD": "En Calidad",
        "CERRADO": "Cerrados",
    }[grupo_estado_hallazgo(estado)]
