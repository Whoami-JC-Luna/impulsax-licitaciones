"""Exportación de los resultados para el panel: datos/resultados.json.

Sigue el formato del resultados.json del panel del 1/12 (exportar_web.py) y
añade lo nuevo del sistema. Las relacionadas (en_resultado = True en
clasificadas.csv: etiqueta sí o dudosa) se reparten por la categoría del
objeto principal, confirmada a mano en revision/referencia.csv:
  - "licitaciones" (el resultado): alguna categoría Web, Software o IA;
  - "a_revisar" (posible interés): Servicios TI, dudosa o sin categoría.
El encaje sí/dudosa ya no decide el resultado: queda como dato de la ficha.
Para cada una:
  - datos básicos del feed (expediente, órgano, título, enlace, plataforma,
    estado, categoría con su motivo, encaje sí/dudosa y su origen);
  - los 4 bloques ("pliego"): datos finales de motor.verificacion (revisión
    humana o extracción de IA, con revision.json aplicada), con el cierre de
    verificacion.json (fecha, etiqueta y nota);
  - documentos con su origen (feed, ficha o manual) y estado de los pliegos;
  - revisión: estado, campos corregidos, avisos (incluidas las discrepancias
    anotadas), cifras confirmadas y avisos de la verificación.
Arriba, los metadatos de la ejecución: fecha objetivo, fecha de los datos,
embudo y coste de IA acumulado.

    uv run python -m motor.exportacion
"""

import csv
import json
import logging
import statistics
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from motor import config, fuentes, parseo, revision, verificacion
from motor.parseo import FUENTES
from motor.pliegos import plataforma
from urllib.parse import urlparse

log = logging.getLogger(__name__)


def _leer(ruta: Path) -> list[dict[str, str]]:
    if not ruta.exists():
        return []
    with ruta.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _num(x) -> float | None:
    """Importe del CSV como número JSON (el panel espera números, no texto)."""
    try:
        return float(Decimal(x))
    except Exception:
        return None


def fecha_datos() -> dict[str, str | None]:
    """El <updated> más reciente de cada feed: hasta cuándo llegan los datos."""
    return {
        nombre.lower(): (f.isoformat(timespec="minutes") if (f := fuentes.ultima_actualizacion(d)) else None)
        for nombre, d in FUENTES.items()
    }


def coste_ia() -> dict:
    filas = _leer(config.CSV_CONSUMO_IA)
    total = sum((Decimal(f["coste_usd"]) for f in filas if f["coste_usd"]), Decimal(0))
    por_tarea: dict[str, Decimal] = {}
    for f in filas:
        tarea = f["tarea"].split(":", 1)[0] or "otra"
        por_tarea[tarea] = por_tarea.get(tarea, Decimal(0)) + Decimal(f["coste_usd"] or 0)
    return {
        "usd": float(round(total, 4)),
        "llamadas": sum(int(f["llamadas"] or 0) for f in filas),
        "tokens_entrada": sum(int(f["tokens_entrada"] or 0) for f in filas),
        "tokens_salida": sum(int(f["tokens_salida"] or 0) for f in filas),
        "por_tarea": {t: float(round(c, 4)) for t, c in por_tarea.items()},
        "sin_precio": any(not f["coste_usd"] for f in filas),
        "nota": "Coste equivalente en API. Con claude -p y suscripción se descuenta de la cuota.",
    }


def documentos() -> dict[str, list[dict]]:
    """expediente -> [{tipo, nombre, url, origen}] según el manifest de pliegos."""
    docs: dict[str, list[dict]] = {}
    for d in _leer(config.MANIFEST_PLIEGOS):
        docs.setdefault(d["expediente"], []).append({
            "tipo": d["tipo"],
            "nombre": Path(d["fichero"]).name.split("__", 1)[-1],
            "url": d["url"],
            "origen": d.get("origen") or "feed",
        })
    return docs


# Categoría del objeto principal (revision/referencia.csv, columna categoria;
# varias separadas por "+"). Enunciado del reto: "licitaciones relacionadas con
# desarrollo web, software e inteligencia artificial".
CATEGORIAS = {"web": "Web", "software": "Software", "ia": "IA",
              "servicios_ti": "Servicios TI", "dudosa": "Dudosa"}
CATEGORIAS_RESULTADO = {"web", "software", "ia"}


def categorias() -> dict[str, tuple[list[str], str]]:
    """id -> (categorías, motivo) confirmadas a mano en referencia.csv."""
    salida = {}
    for f in _leer(config.CSV_REFERENCIA):
        cats = [c.strip() for c in (f.get("categoria") or "").split("+") if c.strip()]
        desconocidas = set(cats) - CATEGORIAS.keys()
        if desconocidas:
            log.warning("categoría no válida %s en %s", desconocidas, f["expediente"])
        if cats:
            salida[f["id"]] = (cats, f.get("motivo_categoria") or "")
    return salida


COLUMNAS_DESCARGA = ["expediente", "titulo", "organo", "importe_sin_iva", "plataforma", "estado", "enlace"]


def _plataforma(fila: dict[str, str]) -> str:
    return plataforma(urlparse(fila["enlace"]).hostname or "")


def cobertura(vigentes: list[dict[str, str]]) -> dict:
    """Reparto por plataforma de las licitaciones vigentes del día."""
    por_plataforma = Counter(_plataforma(f) for f in vigentes)
    return {
        "total": len(vigentes),
        "por_plataforma": dict(por_plataforma.most_common()),
        "autonomicas": len([p for p in por_plataforma if p != "PLACSP"]),
        "nota": "Las comunidades que no aparecen publican directamente en la PLACSP. No se incluyen "
                "los contratos menores, que no se publican en los datos abiertos de las plataformas autonómicas.",
    }


def _escribir_csv(destino: Path, filas: list[dict], columnas: list[str]) -> Path:
    """CSV descargable desde el panel. UTF-8 con BOM para que Excel lo abra
    con las tildes bien."""
    temporal = destino.with_name(destino.name + ".part")
    with temporal.open("w", encoding="utf-8-sig", newline="") as fh:
        escritor = csv.DictWriter(fh, fieldnames=columnas, extrasaction="ignore")
        escritor.writeheader()
        escritor.writerows(filas)
    temporal.replace(destino)
    return destino


def guardar_descarga(vigentes: list[dict[str, str]]) -> Path:
    """CSV con las licitaciones vigentes del día."""
    filas = sorted(vigentes, key=lambda f: (_plataforma(f), f["expediente"]))
    return _escribir_csv(config.CSV_DESCARGA_DIA,
                         [{**f, "plataforma": _plataforma(f)} for f in filas], COLUMNAS_DESCARGA)


COLUMNAS_EXCLUIDAS = ["expediente", "titulo", "organo", "plataforma", "fuente", "estado", "plazo_feed",
                      "dias_vencido", "importe_sin_iva", "primera_publicacion", "enlace"]


def guardar_excluidas(lista: list[dict]) -> Path:
    """CSV con las excluidas por plazo vencido, por plataforma y plazo."""
    filas = sorted(lista, key=lambda i: (i["plataforma"], i["plazo_feed"], i["expediente"]))
    return _escribir_csv(config.CSV_DESCARGA_EXCLUIDAS, filas, COLUMNAS_EXCLUIDAS)


def excluidas_plazo(filas: list[dict[str, str]], revisiones: dict,
                    vigentes: list[dict[str, str]], candidatas: list[dict[str, str]]) -> dict:
    """Bloque de «Cómo se comprueba»: licitaciones excluidas por plazo vencido
    antes del día objetivo, con su desglose. Las que ya estaban clasificadas
    como sí/dudosa (p. ej. 1952 y 10/2026) conservan su etiqueta y los datos de
    pliego extraídos. Incluye también las vigentes sin plazo en el feed, que no
    se excluyen: se marcan."""
    manual = {f["id"]: f["etiqueta"] for f in _leer(config.CSV_REFERENCIA)}
    ids_candidatas = {f["id"] for f in candidatas}
    lista = []
    for f in sorted(filas, key=lambda f: (f["cierre"], f["expediente"])):
        etiqueta = manual.get(f["id"])
        item = {
            "id": f["id"], "expediente": f["expediente"], "titulo": f["titulo"], "organo": f["organo"],
            "fuente": f["fuente"], "plataforma": plataforma(urlparse(f["enlace"]).hostname or ""),
            "estado": f["estado"], "plazo_feed": f["cierre"], "motivo": f["motivo_exclusion"],
            "importe_sin_iva": _num(f["importe_sin_iva"]), "primera_publicacion": f["primera_publicacion"],
            "anuncios_dia": f["anuncios_dia"], "enlace": f["enlace"],
            # días entre el fin del plazo y el día objetivo (00:00)
            "dias_vencido": (config.FECHA_OBJETIVO - datetime.fromisoformat(f["cierre"]).date()).days
                            if f["cierre"] else None,
            "etiqueta": etiqueta,  # solo si llegó a clasificarse antes de la regla
        }
        if etiqueta in ("si", "dudosa"):
            pliego, origen = verificacion.datos_finales(f["expediente"], revisiones)
            if pliego is not None:
                pliego.pop("_meta", None)
                item["pliego"], item["origen_datos"] = pliego, origen
        lista.append(item)
    return {
        "regla": "Se excluye toda licitación cuyo plazo de presentación del feed "
                 f"(TenderSubmissionDeadlinePeriod) es anterior al {config.FECHA_OBJETIVO:%d/%m/%Y} a las 00:00.",
        "total": len(filas),
        "por_origen": dict(Counter(f["fuente"] for f in filas)),
        "por_estado": dict(Counter(f["estado"] for f in filas)),
        "por_origen_estado": {f"{o} · {e}": n for (o, e), n in Counter((f["fuente"], f["estado"]) for f in filas).most_common()},
        "por_origen_plataforma": [
            {"origen": o, "plataforma": p, "n": n}
            for (o, p), n in Counter((i["fuente"], i["plataforma"]) for i in lista).most_common()
        ],
        "republicadas": sum(f.get("republicada") == "True" for f in filas),
        "dias_vencido": {
            "min": min(dias), "mediana": statistics.median(dias), "max": max(dias),
        } if (dias := [i["dias_vencido"] for i in lista if i["dias_vencido"] is not None]) else None,
        "antes_clasificadas": {i["expediente"]: i["etiqueta"] for i in lista if i["etiqueta"]},
        "antes_en_resultado": [i["expediente"] for i in lista if i["etiqueta"] in ("si", "dudosa")],
        # Vigentes sin plazo en el feed: no se excluyen, se marcan (nota_plazo)
        "sin_plazo": [
            {"expediente": f["expediente"], "titulo": f["titulo"], "plataforma": _plataforma(f),
             "estado": f["estado"], "nota": f["nota_plazo"], "candidata": f["id"] in ids_candidatas}
            for f in vigentes if f.get("nota_plazo")
        ],
        "descarga_csv": {"fichero": config.CSV_DESCARGA_EXCLUIDAS.name, "filas": len(lista)},
        "lista": lista,
    }


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    vigentes = _leer(config.CSV_PUBLICADAS_DIA)  # tras excluir plazo vencido
    excluidas = _leer(config.CSV_EXCLUIDAS_PLAZO)
    publicadas = vigentes + excluidas  # todas las publicadas el día (criterio b)
    candidatas = _leer(config.CSV_CANDIDATAS)
    clasificadas = _leer(config.CSV_CLASIFICADAS)
    if not clasificadas:
        log.error("no hay %s: lanza antes el pipeline hasta la clasificación", config.CSV_CLASIFICADAS)
        return 1
    revisiones = revision.cargar()
    verif = json.loads(config.JSON_VERIFICACION.read_text(encoding="utf-8")) if config.JSON_VERIFICACION.exists() else {}
    estado_pliegos = {f["expediente"]: f for f in _leer(config.ESTADO_PLIEGOS)}
    docs = documentos()
    referencia = {f["id"]: f["etiqueta"] for f in _leer(config.CSV_REFERENCIA)}
    cats = categorias()

    licitaciones, a_revisar = [], []
    for f in clasificadas:
        if f.get("en_resultado") != "True":
            continue
        exp = f["expediente"]
        rev = revisiones.get(exp) or {}
        pliego, origen_datos = verificacion.datos_finales(exp, revisiones)
        v = verif.get(exp) or {}
        if pliego is not None:
            pliego.pop("_meta", None)
            if v.get("cierre"):
                pliego.setdefault("cierre", {}).update(v["cierre"])
            pliego.get("cierre", {}).pop("fecha_anuncio", None)  # marca interna de la revisión
        ep = estado_pliegos.get(exp) or {}
        categoria, motivo_categoria = cats.get(f["id"], ([], ""))
        if not categoria:
            log.warning("%s sin categoría en %s: va a «a revisar»", exp, config.CSV_REFERENCIA.name)
            motivo_categoria = "Sin categoría confirmada en la revisión manual"
        destino_lista = licitaciones if CATEGORIAS_RESULTADO & set(categoria) else a_revisar
        destino_lista.append({
            "id": f["id"], "expediente": exp, "titulo": f["titulo"], "organo": f["organo"],
            "fuente": f["fuente"],
            "plataforma": plataforma(urlparse(f["enlace"]).hostname or ""),
            "estado": f["estado"],
            "republicada": f.get("republicada") == "True",
            "primera_publicacion": f.get("primera_publicacion"),
            "anuncios_dia": f.get("anuncios_dia"),
            "importe_sin_iva": _num(f["importe_sin_iva"]),
            "importe_con_iva": _num(f["importe_con_iva"]),
            "valor_estimado": _num(f["valor_estimado"]),
            "cpv": f["cpv"], "cierre_feed": f["cierre"], "enlace": f["enlace"],
            # Categoría del objeto (decide el resultado); el encaje sí/dudosa es solo informativo
            "categoria": categoria,
            "motivo_categoria": motivo_categoria,
            "etiqueta": f["etiqueta_final"],
            "origen_etiqueta": f.get("origen_etiqueta_final"),
            "etiqueta_ia": f["etiqueta_ia"],  # lo que propuso la IA (puede no coincidir con la final)
            "motivo": f["motivo_ia"],
            "pliego": pliego,
            "origen_datos": origen_datos,
            "documentos": docs.get(exp, []),
            "pliegos": {
                "origen": ep.get("origen_pliegos") or None,
                "pendientes": ep.get("pliegos_pendientes") or None,
                "detalle": ep.get("detalle") or None,
            },
            "revision": {
                "estado": rev.get("estado", "checks" if pliego else "pendiente"),
                "corregidos": list((rev.get("cambios") or {}).keys()),
                "avisos": rev.get("avisos", []),
                "cifras_confirmadas": rev.get("cifras_confirmadas", []),
                "avisos_verificacion": v.get("avisos", []),
            },
        })

    conteo = lambda e: sum(f["etiqueta_final"] == e for f in clasificadas)
    datos = {
        "ejemplo": False,
        "generado": datetime.now(config.ZONA_HORARIA).isoformat(timespec="minutes"),
        "fecha": config.FECHA_OBJETIVO.isoformat(),
        "fecha_datos": fecha_datos(),
        "embudo": {
            # Última consulta manual al buscador oficial ("Publicada").
            "web_publicadas": config.BUSCADOR_CONSULTAS[-1][1],
            "web_consulta": config.BUSCADOR_CONSULTAS[-1][0],
            "publicadas": len(publicadas),
            "placsp": sum(f["fuente"] == "PLACSP" for f in publicadas),
            "agregadas": sum(f["fuente"] == "Agregadas" for f in publicadas),
            "nuevas": sum(f["republicada"] == "False" for f in publicadas),
            "republicadas": sum(f["republicada"] == "True" for f in publicadas),
            # Criterio (a) del parseo: lo que cuenta el buscador filtrando por
            # "Publicada" (estado PUB y cualquier anuncio ese día).
            "publicadas_criterio_buscador": len(parseo.validacion_buscador(parseo.cargar())),
            "plazo_vencido": len(excluidas),
            "vigentes": len(vigentes),
            "candidatas": len(candidatas),
            "si": conteo("si"), "dudosas": conteo("dudosa"), "no": conteo("no"),
            # Relacionadas (sí + dudosa) → resultado (Web/Software/IA) + a revisar
            "relacionadas": len(licitaciones) + len(a_revisar),
            "resultado": len(licitaciones),
            "a_revisar": len(a_revisar),
            "por_categoria": {
                CATEGORIAS[c]: n for c, n in Counter(
                    c for l in licitaciones + a_revisar for c in l["categoria"]).most_common()
            },
        },
        "calidad": {
            "coincidencia_manual": {
                "aciertos": sum(referencia.get(f["id"]) == f["etiqueta_ia"] for f in clasificadas if f["id"] in referencia),
                "total": sum(f["id"] in referencia for f in clasificadas),
            } if referencia else None,
            "escapadas_reglas": None,  # requiere una revisión de las no candidatas que no existe en este sistema
            "verificacion_avisos": sum(bool((verif.get(l["expediente"]) or {}).get("avisos")) for l in licitaciones + a_revisar),
            "sin_plazo_feed": sum(bool(f.get("nota_plazo")) for f in vigentes),
            # Consultas manuales al buscador oficial: fecha de publicación =
            # día objetivo y estado "Publicada" (el total baja con los días).
            "consultas_buscador": [
                {"fecha_hora": fh, "total": n, "filtro": "Publicada"} for fh, n in config.BUSCADOR_CONSULTAS
            ] + [
                {"fecha_hora": fh, "total": n, "filtro": "Publicada · importe hasta 70.000,00 €"}
                for fh, n in config.BUSCADOR_CONSULTAS_HASTA_70K
            ],
            "excluidas_plazo": excluidas_plazo(excluidas, revisiones, vigentes, candidatas),
        },
        "cobertura": cobertura(vigentes),
        "descarga_csv": {"fichero": config.CSV_DESCARGA_DIA.name, "filas": len(vigentes)},
        "coste_ia": coste_ia(),
        "categorias": CATEGORIAS,
        "licitaciones": licitaciones,
        # Posible interés: relacionadas cuyo objeto no es Web, Software ni IA
        # (Servicios TI o dudosa). No se descartan: quedan para revisar.
        "a_revisar": a_revisar,
    }

    guardar_descarga(vigentes)
    guardar_excluidas(datos["calidad"]["excluidas_plazo"]["lista"])
    destino = config.JSON_RESULTADOS
    temporal = destino.with_name(destino.name + ".part")
    temporal.write_text(json.dumps(datos, ensure_ascii=False, indent=2), encoding="utf-8")
    temporal.replace(destino)
    e = datos["embudo"]
    log.info("%s: %d licitaciones + %d a revisar · embudo %d → %d → %d → %d + %d · categorías %s · coste IA %.4f $",
             destino, len(licitaciones), len(a_revisar),
             e["publicadas"], e["vigentes"], e["candidatas"], e["resultado"], e["a_revisar"],
             e["por_categoria"], datos["coste_ia"]["usd"])
    sin_pliego = [l["expediente"] for l in licitaciones + a_revisar if l["pliego"] is None]
    if sin_pliego:
        log.warning("sin datos de pliego: %s", ", ".join(sin_pliego))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
