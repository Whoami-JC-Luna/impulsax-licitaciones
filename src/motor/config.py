"""Configuración del sistema.

Centraliza fechas, rutas, URLs de las fuentes, límites y cortesía de rastreo.
Los valores sensibles o que cambian por entorno se leen del fichero `.env`
de la raíz del proyecto.
"""

import os
from datetime import date, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

# --- Raíz del proyecto ------------------------------------------------------
# config.py vive en src/motor/, así que la raíz está dos niveles por encima.
RAIZ = Path(__file__).resolve().parents[2]

load_dotenv(RAIZ / ".env")

# --- Objetivo de la búsqueda -------------------------------------------------
# Fecha de publicación a extraer. Se puede sobrescribir con FECHA_OBJETIVO
# (formato ISO, AAAA-MM-DD) en el .env.
FECHA_OBJETIVO: date = date.fromisoformat(os.getenv("FECHA_OBJETIVO", "2026-11-24"))

# Importe máximo sin IVA. El filtro es estricto: importe < IMPORTE_MAXIMO_SIN_IVA.
IMPORTE_MAXIMO_SIN_IVA = Decimal("70000.00")

# --- Identificación y cortesía de rastreo ------------------------------------
USER_AGENT = "Prueba/0.1 (jcluna.dev@moonline.es)"

# Pausa entre peticiones al mismo servidor, en segundos.
PAUSA_ENTRE_PETICIONES = 3.0

# Tiempo máximo de espera de red por petición, en segundos. Se aplica a la
# conexión y a cada lectura de bloque, no a la descarga completa: las páginas
# del feed pesan 10-20 MB y el servidor a veces responde lento.
TIMEOUT_PETICION = 300

# Franja horaria permitida para rastrear la plataforma de Cataluña.
# Su robots.txt declara Visit-time, que urllib.robotparser no interpreta,
# así que se aplica a mano. La franja cruza la medianoche (18:00 -> 07:00).
ZONA_HORARIA = ZoneInfo("Europe/Madrid")
CATALUNA_FRANJA_INICIO = time(18, 0)
CATALUNA_FRANJA_FIN = time(7, 0)
# Dominios a los que se aplica esa franja (incluye sus subdominios).
CATALUNA_DOMINIOS = ("contractaciopublica.cat",)

# Dominios de la PLACSP: su robots.txt es Disallow: /, pero los documentos se
# descargan porque sus enlaces vienen del feed de datos abiertos de Hacienda.
DOMINIOS_DATOS_ABIERTOS = (
    "contrataciondelestado.es",
    "contrataciondelsectorpublico.gob.es",
)

# --- Fuentes: feeds ATOM de la PLACSP ----------------------------------------
# Licitaciones publicadas en perfiles de contratante alojados en la PLACSP.
FEED_PERFILES = (
    "https://contrataciondelsectorpublico.gob.es/sindicacion/"
    "sindicacion_643/licitacionesPerfilesContratanteCompleto3.atom"
)
# Plataformas autonómicas agregadas por interconexión (sin contratos menores).
FEED_AGREGADAS = (
    "https://contrataciondelsectorpublico.gob.es/sindicacion/"
    "sindicacion_1044/PlataformasAgregadasSinMenores.atom"
)

# --- Rutas de datos -----------------------------------------------------------
DIR_DATOS = RAIZ / "datos"
DIR_FEEDS_PAGINAS = DIR_DATOS / "feeds" / "paginas"
DIR_FEEDS_AGREGADAS = DIR_DATOS / "feeds" / "agregadas"
DIR_PLIEGOS = DIR_DATOS / "pliegos"
DIR_EVIDENCIAS = DIR_DATOS / "evidencias"
DIR_EXTRACCIONES = DIR_DATOS / "extracciones"  # <expediente>.json de la IA
JSON_VERIFICACION = DIR_DATOS / "verificacion.json"  # avisos y cierre calculado por licitación
JSON_RESULTADOS = DIR_DATOS / "resultados.json"  # salida final para el panel
CSV_DESCARGA_DIA = DIR_DATOS / "licitaciones_dia.csv"  # las vigentes del día, descargable desde el panel
CSV_DESCARGA_EXCLUIDAS = DIR_DATOS / "excluidas_plazo_dia.csv"  # las excluidas por plazo vencido, descargable
CSV_CONSUMO_IA = DIR_DATOS / "consumo_ia.csv"  # registro acumulado de llamadas a la IA

# Consultas manuales al buscador oficial de la PLACSP: fecha de publicación =
# 24/11/2026 y estado "Publicada". (fecha y hora de la consulta, total). El total
# baja con los días porque el buscador mira el estado actual. Se compara con
# el criterio (a) del parseo; la última consulta es la de referencia.
BUSCADOR_CONSULTAS: list[tuple[str, int]] = [
    ("30/11/2026", 681),
    ("01/12/2026, mañana", 671),
    ("01/12/2026, noche", 666),
    ("02/12/2026, 22:08", 652),
]
# Misma consulta con el filtro de importe hasta 70.000,00 €.
BUSCADOR_CONSULTAS_HASTA_70K: list[tuple[str, int]] = [
    ("02/12/2026, 22:08", 296),
]

# Salidas intermedias del pipeline.
CSV_PUBLICADAS_DIA = DIR_DATOS / "publicadas_dia.csv"
CSV_EXCLUIDAS_PLAZO = DIR_DATOS / "excluidas_plazo.csv"  # plazo vencido antes del día objetivo
CSV_CANDIDATAS = DIR_DATOS / "candidatas.csv"
CSV_CLASIFICADAS = DIR_DATOS / "clasificadas.csv"
MANIFEST_PLIEGOS = DIR_PLIEGOS / "manifest.csv"  # documento -> sha256 y URL
ESTADO_PLIEGOS = DIR_PLIEGOS / "estado.csv"  # licitación -> pliegos completos o pendientes
# El recorte de cada expediente se guarda como datos/pliegos/<expediente>.recorte.txt
SUFIJO_RECORTE = ".recorte.txt"

# Revisión manual versionada (revision.json, referencia.csv). No se crea
# automáticamente: si falta, es un error, no algo que haya que regenerar.
DIR_REVISION = RAIZ / "revision"
CSV_REFERENCIA = DIR_REVISION / "referencia.csv"  # clasificación manual de candidatas
JSON_REVISION = DIR_REVISION / "revision.json"  # correcciones y avisos de la extracción

DIRECTORIOS_DATOS = (
    DIR_FEEDS_PAGINAS,
    DIR_FEEDS_AGREGADAS,
    DIR_PLIEGOS,
    DIR_EVIDENCIAS,
    DIR_EXTRACCIONES,
)


def asegurar_directorios() -> None:
    """Crea las carpetas de datos si no existen.

    Se llama desde el punto de entrada del pipeline, no al importar el módulo,
    para que importar config no tenga efectos secundarios en disco.
    """
    for directorio in DIRECTORIOS_DATOS:
        directorio.mkdir(parents=True, exist_ok=True)


# --- IA -----------------------------------------------------------------------
# Proveedor elegido en el .env con PROVEEDOR (por defecto, claude):
#   - claude: CLI `claude -p` (desarrollo).
#   - openai: SDK oficial (web publicada). La clave, OPENAI_API_KEY, la lee el SDK.
IA_PROVEEDOR: str = os.getenv("PROVEEDOR", "claude").strip().lower()

# Un modelo por tarea:
#   - clasificación: una llamada pequeña, compensa el modelo bueno (gama media).
#   - extracción de pliegos: la cara; modelo pequeño (y recorte del texto).
# Se resuelve en este orden: <PROVEEDOR>_MODEL_<TAREA> en el .env
# (p. ej. OPENAI_MODEL_CLASIFICACION), luego <PROVEEDOR>_MODEL como valor común
# y, por último, el valor por defecto del proveedor. Para OpenAI no hay valor
# por defecto: hay que indicar los modelos en el .env.
_MODELOS_POR_DEFECTO = {
    "claude": {"CLASIFICACION": "sonnet", "EXTRACCION": "haiku"},
}


def _modelo(tarea: str) -> str | None:
    prefijo = IA_PROVEEDOR.upper()
    return (
        os.getenv(f"{prefijo}_MODEL_{tarea}")
        or os.getenv(f"{prefijo}_MODEL")
        or _MODELOS_POR_DEFECTO.get(IA_PROVEEDOR, {}).get(tarea)
    )


MODELO_CLASIFICACION: str | None = _modelo("CLASIFICACION")
MODELO_EXTRACCION: str | None = _modelo("EXTRACCION")

# Tiempo máximo por llamada a la IA, en segundos (un pliego entero tarda).
TIMEOUT_IA = 900

# Precios de OpenAI en USD por millón de tokens: modelo -> (entrada, salida).
# Rellenar con los precios vigentes de los modelos de clasificación y extracción.
# Si el modelo no está, se registran los tokens y el coste queda como desconocido.
PRECIOS_OPENAI_USD_POR_MILLON: dict[str, tuple[Decimal, Decimal]] = {
    # "nombre-del-modelo": (Decimal("0.00"), Decimal("0.00")),
}
