"""Recorte de los pliegos: el texto útil para los 4 bloques, sin IA.

1. Texto de cada PDF con pypdf (sin dependencias del sistema), quitando las
   líneas que se repiten en muchas páginas (sellos de firma, cabeceras, pies)
   y las que solo son paginación.
2. Se queda con ventanas de líneas alrededor de las coincidencias de unos
   patrones en castellano, catalán y gallego, agrupados por bloque:
     objeto, económico (presupuesto, valor estimado, duración, prórroga, pago),
     criterios (adjudicación y fórmula del precio), anormales (bajas
     temerarias), presentación (plazo y lugar) y cuadro de características.
   Si de algún bloque no hay ninguna coincidencia, se avisa.

Documentos de un expediente (según el manifest de pliegos):
- Los repetidos por SHA-256 se leen una sola vez.
- Una corrección de errores va la primera y entera: manda sobre el pliego.
- Un anexo que es el cuadro de características (o la hoja de
  especificaciones) entra entero; los demás anexos, por patrones (el baremo
  puede estar en un anexo).
- Del PPT entran además sus primeras líneas (objeto y alcance).
- Los .docx se leen con python-docx (párrafos y tablas); los demás formatos que
  no son PDF (.doc, .xlsx: modelos de oferta) se omiten.

Prueba rápida:
    uv run python -m motor.recorte                    # las 25 del resultado
    uv run python -m motor.recorte --expediente 55027/2026
"""

import argparse
import collections
import csv
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from lxml import etree
from pypdf import PdfReader

from motor import config
from motor.pliegos import slug

log = logging.getLogger(__name__)
logging.getLogger("pypdf").setLevel(logging.ERROR)  # avisos de PDFs mal formados

# --- Patrones por bloque ----------------------------------------------------------
# Se comparan con la línea en minúsculas y sin tildes (es / ca / gl).
# (patrones, líneas antes, líneas después) para un título; para menciones, MENCION.
BLOQUES: dict[str, tuple[list[str], int, int]] = {
    "objeto": ([
        r"\bobje(to|cte) del contra", r"\bobxecto do contrato",
        r"\balcance\b", r"\babast\b",
        r"\bdescripcio(n)? (del|de l.|do) (servicio|servei|servizo|suministro|subministrament|subministracion)",
        r"\bnecesidad(es)? a satisfacer", r"\bnecessitats? a satisfer",
    ], 1, 12),
    "economico": ([
        r"\bpresupuesto (base )?de licitacion", r"\bpressupost (base )?de licitacio",
        r"\borzamento (base )?de licitacion", r"\bvalor estima[dt]",
        r"\bduracion\b", r"\bdurada\b", r"\bplazo de (ejecucion|duracion|vigencia)",
        r"\btermini d.execucio", r"\bprazo de (execucion|duracion|vixencia)",
        r"\bprorroga", r"\bprorrogues\b",
        r"\bforma de pag(o|ament|amento)", r"\bregimen de pagos", r"\babono del precio",
        r"\bpag(o|ament) del preu", r"\bfacturaci", r"\banualidad", r"\banualitat",
    ], 2, 15),
    "criterios": ([
        r"\bcriterios? de (adjudicacion|valoracion|adxudicacion)",
        r"\bcriteris? d.(adjudicacio|valoracio)",
        r"\bformula\b", r"\bpuntuacio(n)?\b", r"\bponderacio(n)?\b", r"\bbaremo\b",
        r"\boferta economica\b", r"\bjuicio de valor", r"\bjudici de valor", r"\bxuizo de valor",
        r"\bcriterios? (automaticos|evaluables|cuantificables)",
        r"\bcriteris? (automatics|avaluables|quantificables)",
        # Líneas con puntos de un (sub)criterio: "Hasta 3 puntos", "7 punts"…
        r"\b\d+(?:[.,]\d+)? ?(puntos|punts|ptos|pts)\b",
    ], 3, 40),
    "anormales": ([
        r"\banormalmente baix", r"\banormalmente baj", r"\banormalment baix",
        r"\btemerari", r"\bdesproporcionad", r"\bdesproporcionat",
        r"\bvalores anormales", r"\bvalors anormals",
        r"\bparametros obxectivos", r"\bparametres objectius", r"\bparametros objetivos",
        r"\bart(iculo|icle|\.)? ?149\b",
    ], 2, 25),
    "presentacion": ([
        r"\bpresentacio(n)? (de|das) (las |les )?(ofertas|ofertes|proposiciones|proposicions)",
        r"\b(plazo|termini|prazo) de presentacio", r"\b(lugar|lloc) de presentacio",
        r"\bfecha limite", r"\bdata limit", r"\bhora limit",
        r"\blicitacio(n)? electronica", r"\bsobre digital",
        r"\bherramienta de preparacion", r"\beina de preparacio",
    ], 2, 15),
    "cuadro": ([
        r"\bcuadro (resumen )?de caracteristicas", r"\bquadre (resum )?de caracteristiques",
        r"\bcadro (resumo )?de caracteristicas", r"\bcuadro resumen", r"\bquadre resum",
        r"\bcadro resumo", r"\bhoja resumen", r"\bfull resum", r"\bfolla resumo",
        r"\bcaratula\b", r"\bhoja de especificaciones", r"\bfull d.especificacions",
    ], 0, 150),
}
_REGEX = {b: re.compile("|".join(p)) for b, (p, _, _) in BLOQUES.items()}

# Ventana (antes, después) para una mención en el cuerpo del texto, no un
# título. -1: el bloque no recoge menciones (solo títulos).
MENCION: dict[str, tuple[int, int]] = {
    "objeto": (-1, -1),
    "economico": (1, 4),
    "criterios": (1, 6),
    "anormales": (1, 8),
    "presentacion": (1, 4),
    "cuadro": (-1, -1),
}
# Una línea es un título si el patrón empieza en sus primeros caracteres
# (deja sitio a "12.- ", "Cláusula 5.", "Anexo I -") y la línea es corta.
TITULO_MAX_INICIO = 25
TITULO_MAX_LARGO = 100

CORRECCION = re.compile(
    r"correccion de (errores|erros)|correccio d.(errades|errors)|rectificacio(n)?\b"
)
INDICE = re.compile(r"(\.{4,}|…{2,}|_{4,})\s*\d+\s*$")  # entradas del índice
LINEAS_INICIO_PPT = 60
MAX_PALABRAS_ENTERO = 10000  # tope para que un cuadro o una corrección entren enteros


def _normal(linea: str) -> str:
    """Minúsculas y sin tildes, para buscar patrones."""
    sin_tildes = unicodedata.normalize("NFKD", linea).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", sin_tildes.lower())


def _palabras(texto: str) -> int:
    return len(texto.split())


# --- Texto de un PDF --------------------------------------------------------------


@dataclass
class TextoPdf:
    lineas: list[str]  # líneas limpias
    paginas: list[int]  # página (1..n) de cada línea
    num_paginas: int
    repetidas: int

    @property
    def texto(self) -> str:
        return "\n".join(self.lineas)


def _sin_paginacion(linea: str) -> str:
    """Normaliza quitando solo el número de página final ("...C.S.V: 8")."""
    linea = re.sub(r"(p[áa]g(ina)?\.?\s*)?\d+(\s*(de|/)\s*\d+)?\s*$", "", linea, flags=re.I)
    return re.sub(r"\s+", " ", linea).strip()


def texto_pdf(ruta: Path) -> TextoPdf:
    """Texto de un PDF sin las líneas que se repiten en muchas páginas."""
    paginas = [(p.extract_text() or "") for p in PdfReader(ruta).pages]
    apariciones = collections.Counter(
        n for p in paginas for n in {_sin_paginacion(l) for l in p.splitlines()} if n
    )
    repetidas = {
        n for n, c in apariciones.items() if len(paginas) > 3 and c >= len(paginas) * 0.5
    }
    lineas, num = [], []
    for i, pagina in enumerate(paginas, 1):
        for linea in pagina.splitlines():
            limpia = re.sub(r"[ \t]+", " ", linea).strip()
            norm = _sin_paginacion(linea)
            if not limpia or norm in repetidas or not norm:  # vacía, repetida o solo paginación
                continue
            lineas.append(limpia)
            num.append(i)
    return TextoPdf(lineas, num, len(paginas), len(repetidas))


def texto_docx(ruta: Path) -> TextoPdf:
    """Texto de un .docx en orden de documento: párrafos y tablas (una línea por
    fila, celdas separadas por " | "). La página se aproxima con los saltos
    de página que guarda Word (renderizados y explícitos)."""
    documento = Document(ruta)
    lineas, paginas, pagina = [], [], 1

    def saltos(elemento) -> int:
        xml = etree.tostring(elemento, encoding="unicode")
        return xml.count("lastRenderedPageBreak") + xml.count('w:type="page"')

    for el in documento.element.body.iterchildren():
        etiqueta = el.tag.rsplit("}", 1)[-1]
        if etiqueta == "p":
            texto = re.sub(r"\s+", " ", Paragraph(el, documento).text).strip()
            if texto:
                lineas.append(texto)
                paginas.append(pagina)
        elif etiqueta == "tbl":
            for fila in Table(el, documento).rows:
                celdas = dict.fromkeys(  # sin repetir celdas combinadas
                    re.sub(r"\s+", " ", c.text).strip() for c in fila.cells
                )
                texto = " | ".join(c for c in celdas if c)
                if texto:
                    lineas.append(texto)
                    paginas.append(pagina)
        pagina += saltos(el)
    return TextoPdf(lineas, paginas, pagina, 0)


LECTORES = {".pdf": texto_pdf, ".docx": texto_docx}


# --- Documentos de un expediente ---------------------------------------------------


@dataclass
class Doc:
    tipo: str  # PCAP, PPT, ANEXO1...
    ruta: Path
    sha256: str
    texto: TextoPdf | None = None
    rol: str = ""  # correccion | cuadro | pcap | ppt | anexo
    duplicado_de: str = ""


def documentos_expediente(expediente: str) -> list[Doc]:
    """Documentos del expediente según el manifest, en orden PCAP, PPT, anexos."""
    with config.MANIFEST_PLIEGOS.open(encoding="utf-8", newline="") as fh:
        filas = [f for f in csv.DictReader(fh) if f["expediente"] == expediente]
    orden = {"PCAP": 0, "PPT": 1}
    filas.sort(key=lambda f: (orden.get(f["tipo"], 2), f["tipo"], f["fichero"]))
    return [Doc(f["tipo"], config.DIR_DATOS / f["fichero"], f["sha256"]) for f in filas]


def _rol(doc: Doc) -> str:
    inicio = _normal(" ".join(doc.texto.lineas[:40])) if doc.texto else ""
    if CORRECCION.search(_normal(doc.ruta.name)) or CORRECCION.search(inicio):
        return "correccion"
    if doc.tipo == "PCAP":
        return "pcap"
    if doc.tipo == "PPT":
        return "ppt"
    if _REGEX["cuadro"].search(_normal(doc.ruta.name)) or _REGEX["cuadro"].search(inicio):
        return "cuadro"
    return "anexo"


# --- Recorte --------------------------------------------------------------------


@dataclass
class Recorte:
    expediente: str
    texto: str
    palabras_completo: int
    palabras_recorte: int
    bloques: dict[str, int]  # bloque -> coincidencias
    leidos: list[str] = field(default_factory=list)
    omitidos: list[str] = field(default_factory=list)  # (motivo incluido)

    @property
    def sin_coincidencias(self) -> list[str]:
        return [b for b, n in self.bloques.items() if n == 0]


def _rangos(t: TextoPdf, coincidencias: collections.Counter) -> list[tuple[int, int]]:
    """Rangos de líneas [ini, fin) alrededor de las coincidencias de cada bloque."""
    rangos = []
    for i, linea in enumerate(t.lineas):
        norm = _normal(linea)
        if INDICE.search(norm):  # índice del pliego: no aporta contenido
            continue
        for bloque, regex in _REGEX.items():
            m = regex.search(norm)
            if not m:
                continue
            # Un título (línea corta que empieza por el patrón, quizá numerada)
            # abre la ventana grande; una mención en el cuerpo ("…el objeto del
            # contrato…"), la corta. Así no se arrastran páginas por referencias.
            titulo = m.start() <= TITULO_MAX_INICIO and len(norm) <= TITULO_MAX_LARGO
            antes, despues = BLOQUES[bloque][1:] if titulo else MENCION[bloque]
            if antes < 0:  # este bloque no recoge menciones
                continue
            rangos.append((max(0, i - antes), min(len(t.lineas), i + despues + 1)))
            coincidencias[bloque] += 1
    return rangos


def _unir(rangos: list[tuple[int, int]]) -> list[tuple[int, int]]:
    unidos: list[tuple[int, int]] = []
    for ini, fin in sorted(rangos):
        if unidos and ini <= unidos[-1][1]:
            unidos[-1] = (unidos[-1][0], max(unidos[-1][1], fin))
        else:
            unidos.append((ini, fin))
    return unidos


def _fragmento(t: TextoPdf, rangos: list[tuple[int, int]]) -> str:
    partes = []
    for ini, fin in rangos:
        pag_ini, pag_fin = t.paginas[ini], t.paginas[fin - 1]
        pags = f"pág. {pag_ini}" if pag_ini == pag_fin else f"págs. {pag_ini}-{pag_fin}"
        partes.append(f"[{pags}]\n" + "\n".join(t.lineas[ini:fin]))
    return "\n[…]\n".join(partes)


def recortar(expediente: str) -> Recorte:
    docs = documentos_expediente(expediente)
    vistos: dict[str, str] = {}
    leidos: list[Doc] = []
    omitidos: list[str] = []
    for doc in docs:
        if doc.sha256 in vistos:
            doc.duplicado_de = vistos[doc.sha256]
            omitidos.append(f"{doc.tipo} ({doc.ruta.name}): idéntico a {doc.duplicado_de}, se lee una vez")
            continue
        vistos[doc.sha256] = doc.tipo
        lector = LECTORES.get(doc.ruta.suffix.lower())
        if lector is None:
            omitidos.append(f"{doc.tipo} ({doc.ruta.name}): formato no soportado (ni PDF ni .docx)")
            continue
        try:
            doc.texto = lector(doc.ruta)
        except Exception as e:  # documento dañado o cifrado: se informa y se sigue
            omitidos.append(f"{doc.tipo} ({doc.ruta.name}): no se pudo leer ({e})")
            continue
        doc.rol = _rol(doc)
        leidos.append(doc)

    # Corrección de errores primero (manda), luego PCAP, cuadro, PPT y anexos.
    prioridad = {"correccion": 0, "pcap": 1, "cuadro": 2, "ppt": 3, "anexo": 4}
    leidos.sort(key=lambda d: prioridad[d.rol])

    coincidencias: collections.Counter = collections.Counter({b: 0 for b in BLOQUES})
    secciones = []
    for doc in leidos:
        t = doc.texto
        cabecera = f"=== {doc.tipo}: {doc.ruta.name}"
        nota = {"correccion": "CORRECCIÓN DE ERRORES: prevalece sobre los pliegos",
                "cuadro": "cuadro de características"}.get(doc.rol)
        rangos = _rangos(t, coincidencias)
        if nota:
            # Entra entero si cabe; si no, por patrones como el resto (mejor
            # que truncarlo y perder el final, donde suele ir el baremo).
            if _palabras(t.texto) <= MAX_PALABRAS_ENTERO:
                secciones.append(f"{cabecera} ({nota}, completo) ===\n{t.texto}")
                continue
            omitidos.append(f"{doc.tipo} ({doc.ruta.name}): {nota} de {_palabras(t.texto)} "
                            f"palabras, supera el tope de {MAX_PALABRAS_ENTERO}: se recorta por patrones")
            cabecera += f" ({nota}, por patrones)"
        if doc.rol == "ppt":
            rangos.append((0, min(LINEAS_INICIO_PPT, len(t.lineas))))
        rangos = _unir(rangos)
        if rangos:
            secciones.append(f"{cabecera} ===\n{_fragmento(t, rangos)}")

    texto = "\n\n".join(secciones)
    return Recorte(
        expediente=expediente,
        texto=texto,
        palabras_completo=sum(_palabras(d.texto.texto) for d in leidos),
        palabras_recorte=_palabras(texto),
        bloques=dict(coincidencias),
        leidos=[f"{d.tipo}={d.rol}" for d in leidos],
        omitidos=omitidos,
    )


def ruta_recorte(expediente: str) -> Path:
    return config.DIR_PLIEGOS / f"{slug(expediente)}{config.SUFIJO_RECORTE}"


def guardar(recorte: Recorte) -> Path:
    destino = ruta_recorte(recorte.expediente)
    temporal = destino.with_name(destino.name + ".part")
    temporal.write_text(recorte.texto, encoding="utf-8")
    temporal.replace(destino)
    return destino


def expedientes_con_pliegos() -> list[str]:
    """Expedientes del manifest (en el orden en que aparecen)."""
    with config.MANIFEST_PLIEGOS.open(encoding="utf-8", newline="") as fh:
        return list(dict.fromkeys(f["expediente"] for f in csv.DictReader(fh)))


def expedientes_resultado() -> list[str]:
    """Expedientes del resultado (en_resultado = True en clasificadas.csv)."""
    with config.CSV_CLASIFICADAS.open(encoding="utf-8", newline="") as fh:
        return [f["expediente"] for f in csv.DictReader(fh) if f.get("en_resultado") == "True"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recorta los pliegos a las secciones útiles.")
    parser.add_argument("--expediente", action="append",
                        help="solo este expediente (se puede repetir)")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if not config.MANIFEST_PLIEGOS.exists():
        log.error("no existe %s: lanza antes motor.pliegos", config.MANIFEST_PLIEGOS)
        return 1
    con_pliegos = set(expedientes_con_pliegos())
    expedientes = args.expediente or expedientes_resultado()
    sin_pliegos = [e for e in expedientes if e not in con_pliegos]
    for expediente in expedientes:
        if expediente not in con_pliegos:
            log.warning("%s: sin documentos en el manifest (ver estado.csv de pliegos), "
                        "no se recorta", expediente)
            continue
        r = recortar(expediente)
        destino = guardar(r)
        log.info("%s: %d → %d palabras (%.0f %%) · %s", expediente, r.palabras_completo,
                 r.palabras_recorte, 100 * r.palabras_recorte / max(r.palabras_completo, 1),
                 destino.name)
        for o in r.omitidos:
            log.info("   omitido: %s", o)
        if r.sin_coincidencias:
            log.warning("   sin coincidencias en: %s", ", ".join(r.sin_coincidencias))
    log.info("recortados %d de %d expedientes%s", len(expedientes) - len(sin_pliegos),
             len(expedientes), f"; sin pliegos: {', '.join(sin_pliegos)}" if sin_pliegos else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
