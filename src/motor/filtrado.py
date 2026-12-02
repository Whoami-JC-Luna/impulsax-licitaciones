"""Filtro de candidatas: desarrollo web, software o IA por debajo del límite.

Parte de las licitaciones del día (salida de motor.parseo) y se queda con:
- Tema: algún CPV que empiece por 72 (servicios TI) o 48 (paquetes de
  software), o palabras clave en el título ("IA" solo en mayúsculas y como
  palabra suelta).
- Importe: presupuesto sin IVA inferior a config.IMPORTE_MAXIMO_SIN_IVA. Si
  con IVA lo supera, se avisa. Si no trae importe, no se descarta: se marca
  para revisar.

Es una red amplia a propósito: el ruido lo quita después la clasificación
con IA.

Prueba rápida:
    uv run python -m motor.filtrado
"""

import csv
import logging
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from motor import config

log = logging.getLogger(__name__)

CPV_TI = ("72", "48")  # 72: servicios TI / 48: paquetes de software
PALABRAS = re.compile(
    r"software|aplicaci[oó]n|app\b|web|portal|plataforma|desarrollo|programa inform|"
    r"inform[aá]tic|digital|sede electr[oó]nica|inteligencia artificial|chatbot|"
    r"automatizaci[oó]n|base de datos|licencia",
    re.IGNORECASE,
)
IA = re.compile(r"\bIA\b")  # en mayúsculas, palabra suelta

AVISO_SIN_IMPORTE = "SIN IMPORTE EN EL FEED: revisar"
AVISO_PRESUPUESTO_0 = "presupuesto 0 (acuerdo marco): filtrado por valor estimado"
AVISO_CON_IVA = f"≥{config.IMPORTE_MAXIMO_SIN_IVA:,.0f} € con IVA".replace(",", ".")


def _importe(texto: str | None) -> Decimal | None:
    if not texto:
        return None
    try:
        return Decimal(texto)
    except InvalidOperation:
        log.warning("importe no numérico: %r", texto)
        return None


def _motivo(fila: dict[str, str]) -> str:
    """Por qué encaja en el tema: 'cpv', 'texto', 'cpv+texto' o '' si no encaja."""
    por_cpv = any(c.startswith(CPV_TI) for c in fila["cpv"].split())
    titulo = fila["titulo"] or ""
    por_texto = bool(PALABRAS.search(titulo) or IA.search(titulo))
    return "+".join(m for m, ok in (("cpv", por_cpv), ("texto", por_texto)) if ok)


def filtrar(filas: list[dict[str, str]]) -> list[dict[str, str]]:
    """Devuelve las candidatas, con las columnas 'motivo' y 'aviso' añadidas."""
    limite = config.IMPORTE_MAXIMO_SIN_IVA
    candidatas = []
    for fila in filas:
        motivo = _motivo(fila)
        if not motivo:
            continue
        sin_iva = _importe(fila["importe_sin_iva"])
        if sin_iva == 0:
            # Presupuesto 0 (típico de acuerdos marco): se trata como sin
            # importe. Si hay valor estimado, se filtra con él.
            estimado = _importe(fila["valor_estimado"])
            if estimado:
                if estimado >= limite:
                    continue
                aviso = AVISO_PRESUPUESTO_0
            else:
                aviso = AVISO_SIN_IMPORTE
        elif sin_iva is None:
            aviso = AVISO_SIN_IMPORTE
        elif sin_iva >= limite:
            continue
        else:
            con_iva = _importe(fila["importe_con_iva"])
            aviso = AVISO_CON_IVA if con_iva is not None and con_iva >= limite else ""
        candidatas.append({**fila, "motivo": motivo, "aviso": aviso})
    candidatas.sort(key=lambda f: f["motivo"])  # estable: respeta el orden de entrada
    return candidatas


def leer_csv(origen: Path) -> tuple[list[dict[str, str]], list[str]]:
    with origen.open(encoding="utf-8", newline="") as fh:
        lector = csv.DictReader(fh)
        return list(lector), list(lector.fieldnames or [])


def guardar_csv(filas: list[dict[str, str]], columnas: list[str], destino: Path) -> Path:
    """Escritura atómica: primero a .part y luego se renombra."""
    temporal = destino.with_name(destino.name + ".part")
    with temporal.open("w", newline="", encoding="utf-8") as fh:
        escritor = csv.DictWriter(fh, fieldnames=columnas)
        escritor.writeheader()
        escritor.writerows(filas)
    temporal.replace(destino)
    return destino


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    origen, destino = config.CSV_PUBLICADAS_DIA, config.CSV_CANDIDATAS
    if not origen.exists():
        log.error("no existe %s: lanza antes el parseo (motor.parseo)", origen)
        return 1

    filas, columnas = leer_csv(origen)
    candidatas = filtrar(filas)
    guardar_csv(candidatas, columnas + ["motivo", "aviso"], destino)

    log.info("publicadas el día: %d -> candidatas: %d (%s)", len(filas), len(candidatas), destino)
    for i, f in enumerate(candidatas, 1):
        importe = _importe(f["importe_sin_iva"]) or Decimal(0)
        log.info(
            "%3d. [%s] %12s € | %-4s | %-26s | %s %s",
            i, f["motivo"], f"{importe:,.2f}", f["estado"], f["cpv"][:26],
            f["titulo"][:90], f["aviso"],
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
