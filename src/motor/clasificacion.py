"""Clasificación de las candidatas con IA: si / dudosa / no.

Reutiliza las etiquetas de una clasificación anterior (por defecto,
datos/clasificadas.csv; por atom:id) y manda a la IA solo las candidatas
nuevas, en una sola llamada con config.MODELO_CLASIFICACION.

La IA propone y la revisión manual confirma: si revision/referencia.csv tiene
la licitación, etiqueta_final es la manual; si no, la de la IA. Además se
compara la IA con la referencia.

Prueba rápida:
    uv run python -m motor.clasificacion
    uv run python -m motor.clasificacion --previas datos/clasificadas_anterior.csv
"""

import argparse
import csv
import logging
from pathlib import Path

from motor import config, ia

log = logging.getLogger(__name__)

ETIQUETAS = ("si", "dudosa", "no")
SIN_RESPUESTA = "SIN RESPUESTA"

# Relacionadas: "si" + "dudosa" (en_resultado = True). Solo el "no" excluye;
# entre "si" y "dudosa" la etiqueta informa del encaje (trabajo de una agencia
# de desarrollo frente a software de terceros) y no decide el resultado.
# Pliegos, recorte, extracción y verificación trabajan sobre las relacionadas.
#
# El resultado del reto lo decide después la CATEGORÍA del objeto principal
# (revision/referencia.csv, columna categoria, confirmada a mano): entran las
# Web, Software o IA; las de Servicios TI o dudosas van a "Posible interés, a
# revisar" (motor.exportacion).
#
# Regla para las dudosas (revisión manual, revision/referencia.csv): entran si
# el OBJETO PRINCIPAL es software o web (producto, licencia, desarrollo,
# mantenimiento o servicios TI con CPV 72/48); no entran, y se etiquetan "no",
# si es otro servicio que solo usa lo digital como medio (p. ej. comunicación
# y difusión digital) o un suministro de hardware que incluye alguna licencia
# de forma accesoria (p. ej. equipamiento informático + AutoCAD LT).
ETIQUETAS_RESULTADO = ("si", "dudosa")

FORMATO = """
Devuelve SOLO un array JSON, sin texto adicional, con un objeto por licitación:
[{"id": "<id>", "etiqueta": "si|dudosa|no", "motivo": "<máx. 15 palabras>"}]

Licitaciones:
"""

COLUMNAS_NUEVAS = [
    "etiqueta_ia", "motivo_ia", "modelo_ia", "clasificacion",
    "etiqueta_final", "origen_etiqueta_final", "en_resultado",
]


def _leer(origen: Path) -> tuple[list[dict[str, str]], list[str]]:
    with origen.open(encoding="utf-8", newline="") as fh:
        lector = csv.DictReader(fh)
        return list(lector), list(lector.fieldnames or [])


def _guardar(filas: list[dict[str, str]], columnas: list[str], destino: Path) -> None:
    temporal = destino.with_name(destino.name + ".part")
    with temporal.open("w", newline="", encoding="utf-8") as fh:
        escritor = csv.DictWriter(fh, fieldnames=columnas)
        escritor.writeheader()
        escritor.writerows(filas)
    temporal.replace(destino)


def etiquetas_previas(origen: Path) -> dict[str, dict[str, str]]:
    """id -> {etiqueta, motivo, modelo} de una clasificación anterior (si la hay)."""
    if not origen.exists():
        return {}
    filas, _ = _leer(origen)
    return {
        f["id"]: {
            "etiqueta": f["etiqueta_ia"],
            "motivo": f["motivo_ia"],
            "modelo": f.get("modelo_ia", ""),  # las primeras 37 no lo registraban
        }
        for f in filas
        if f.get("etiqueta_ia") in ETIQUETAS  # no se reutiliza un "SIN RESPUESTA"
    }


def referencia_manual(origen: Path) -> dict[str, str]:
    """id -> etiqueta manual (vacío si no hay referencia)."""
    if not origen.exists():
        return {}
    return {f["id"]: f["etiqueta"] for f in _leer(origen)[0] if f.get("etiqueta") in ETIQUETAS}


def _prompt(filas: list[dict[str, str]]) -> str:
    lineas = [
        f'- id={f["id"]} | título: {f["titulo"]} | CPV: {f["cpv"] or "-"} | órgano: {f["organo"]} '
        f'| importe sin IVA: {f["importe_sin_iva"] or "?"}'
        for f in filas
    ]
    return ia.CRITERIO + FORMATO + "\n".join(lineas)


def clasificar_con_ia(filas: list[dict[str, str]]) -> dict[str, dict[str, str]]:
    """id -> {etiqueta, motivo, modelo} para las filas dadas, en una sola llamada."""
    if not filas:
        return {}
    modelo = config.MODELO_CLASIFICACION
    log.info("clasificando %d candidatas nuevas con %s (%s), una sola llamada",
             len(filas), config.IA_PROVEEDOR, modelo or "modelo por defecto")
    respuesta = ia.extraer_json(ia.llamar(_prompt(filas), modelo, tarea="clasificacion"))
    resultado: dict[str, dict[str, str]] = {}
    for item in respuesta:
        if not isinstance(item, dict) or "id" not in item:
            log.warning("elemento de respuesta ignorado: %r", item)
            continue
        etiqueta = str(item.get("etiqueta", "")).strip().lower()
        if etiqueta not in ETIQUETAS:
            log.warning("etiqueta no válida %r para %s", etiqueta, item["id"])
            continue
        resultado[str(item["id"])] = {
            "etiqueta": etiqueta,
            "motivo": str(item.get("motivo", "")),
            "modelo": f"{config.IA_PROVEEDOR}:{modelo or 'defecto'}",
        }
    return resultado


def comparar_con_referencia(filas: list[dict[str, str]], ref: dict[str, str]) -> None:
    """Coincidencia de la IA con la clasificación manual."""
    evaluadas = [f for f in filas if f["id"] in ref]
    fallos = [f for f in evaluadas if f["etiqueta_ia"] != ref[f["id"]]]
    log.info("coincidencia IA / clasificación manual: %d/%d",
             len(evaluadas) - len(fallos), len(evaluadas))
    for f in fallos:
        log.info("  manual=%-6s ia=%-6s | %s | %s",
                 ref[f["id"]], f["etiqueta_ia"], f["titulo"][:70], f["motivo_ia"])
    sin_ref = [f for f in filas if f["id"] not in ref]
    if sin_ref:
        log.info("%d candidatas sin clasificación manual (pendientes de confirmar):", len(sin_ref))
        for f in sin_ref:
            log.info("  ia=%-6s | %s | %s", f["etiqueta_ia"], f["titulo"][:70], f["motivo_ia"])
    faltan = ref.keys() - {f["id"] for f in filas}
    if faltan:
        log.warning("%d licitaciones de la referencia ya no están entre las candidatas", len(faltan))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clasifica las candidatas con IA.")
    parser.add_argument(
        "--previas", type=Path, default=config.CSV_CLASIFICADAS,
        help="CSV del que reutilizar etiquetas (por defecto, el propio clasificadas.csv)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    origen, destino = config.CSV_CANDIDATAS, config.CSV_CLASIFICADAS
    if not origen.exists():
        log.error("no existe %s: lanza antes el filtrado (motor.filtrado)", origen)
        return 1

    candidatas, columnas = _leer(origen)
    previas = etiquetas_previas(args.previas)
    nuevas = [f for f in candidatas if f["id"] not in previas]
    log.info("%d candidatas: %d con etiqueta previa (%s), %d nuevas",
             len(candidatas), len(candidatas) - len(nuevas), args.previas.name, len(nuevas))

    try:
        resultado = clasificar_con_ia(nuevas)
    except ia.ErrorIA as e:
        log.error("clasificación con IA fallida: %s", e)
        return 1
    finally:
        ia.resumen()

    ref = referencia_manual(config.CSV_REFERENCIA)
    filas = []
    for f in candidatas:
        if f["id"] in previas:
            x, clasificacion = previas[f["id"]], "reutilizada"
        else:
            x, clasificacion = resultado.get(f["id"]), "nueva"
        if x is None:
            log.warning("sin respuesta de la IA para %s", f["id"])
            x = {"etiqueta": SIN_RESPUESTA, "motivo": "", "modelo": ""}
        manual = ref.get(f["id"])
        final = manual or x["etiqueta"]
        filas.append({
            **f,
            "etiqueta_ia": x["etiqueta"],
            "motivo_ia": x["motivo"],
            "modelo_ia": x["modelo"],
            "clasificacion": clasificacion,
            # La IA propone y la revisión manual confirma.
            "etiqueta_final": final,
            "origen_etiqueta_final": "manual" if manual else "ia",
            "en_resultado": str(final in ETIQUETAS_RESULTADO),
        })

    _guardar(filas, columnas + COLUMNAS_NUEVAS, destino)
    recuento = {e: sum(f["etiqueta_final"] == e for f in filas) for e in (*ETIQUETAS, SIN_RESPUESTA)}
    origenes = {o: sum(f["origen_etiqueta_final"] == o for f in filas) for o in ("manual", "ia")}
    log.info("guardadas %d en %s | etiqueta final: %s | origen: %s",
             len(filas), destino, recuento, origenes)
    log.info("en el resultado (%s): %d", " + ".join(ETIQUETAS_RESULTADO),
             sum(f["en_resultado"] == "True" for f in filas))

    if ref:
        comparar_con_referencia(filas, ref)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
