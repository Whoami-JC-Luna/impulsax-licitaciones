"""Parseo de los feeds Atom descargados.

Lee todos los .atom de datos/feeds/, se queda con la versión más reciente de
cada licitación (por atom:id, comparando <updated> como datetime), aplica las
marcas de borrado (at:deleted-entry) y saca las licitaciones publicadas en la
fecha objetivo.

Marcas de borrado: ANULADA se excluye; CERRADA se marca pero se queda.

Criterios (se excluyen además las de plazo vencido antes del día objetivo):
- (b) el que se guarda: anuncio de licitación (DOC_CN) o publicación de pliegos
  (DOC_CD) con fecha el día objetivo, en cualquier estado salvo anulada. Deja
  fuera el anuncio previo (DOC_PIN) y los anuncios de adjudicación,
  formalización, modificación, etc. de contratos antiguos.
- (a) solo de validación: estado PUB y cualquier anuncio ese día. Es lo que
  cuenta el buscador oficial filtrando por "Publicada".

Prueba rápida:
    uv run python -m motor.parseo
"""

import csv
import logging
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from motor import config
from motor.fuentes import fecha_atom

log = logging.getLogger(__name__)

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "cbc": "urn:dgpe:names:draft:codice:schema:xsd:CommonBasicComponents-2",
    "cac": "urn:dgpe:names:draft:codice:schema:xsd:CommonAggregateComponents-2",
    "cbcx": "urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonBasicComponents-2",
    "cacx": "urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonAggregateComponents-2",
    "at": "http://purl.org/atompub/tombstones/1.0",
}
_ENTRY = f"{{{NS['atom']}}}entry"
_DELETED = f"{{{NS['at']}}}deleted-entry"
_ISSUE_DATE = f"{{{NS['cbc']}}}IssueDate"

# Nombre de la fuente -> carpeta de páginas descargadas.
FUENTES: dict[str, Path] = {
    "PLACSP": config.DIR_FEEDS_PAGINAS,
    "Agregadas": config.DIR_FEEDS_AGREGADAS,
}

ESTADO_PUBLICADA = "PUB"
ESTADO_ANULADA = "ANUL"
MOTIVO_ANULADA = "ANULADA"

# Tipos de anuncio (NoticeTypeCode) que cuentan como "licitación publicada".
TIPOS_LICITACION = frozenset({"DOC_CN", "DOC_CD"})

COLUMNAS = [
    "fuente", "id", "updated", "publicada_el_dia", "anuncios_dia",
    "primera_publicacion", "republicada", "expediente", "estado", "organo",
    "titulo", "tipo", "importe_sin_iva", "importe_con_iva", "valor_estimado",
    "cpv", "cierre", "nota_plazo", "enlace", "borrada", "motivo_borrado",
]
NOTA_SIN_PLAZO = "sin plazo en el feed"
MOTIVO_PLAZO_VENCIDO = "plazo vencido antes del día objetivo"


@dataclass
class Licitacion:
    fuente: str
    id: str
    updated: datetime
    # (tipo de anuncio, fecha) de cada publicación, en cualquier medio.
    publicaciones: list[tuple[str, date]]
    expediente: str | None
    estado: str | None
    organo: str | None
    titulo: str | None
    tipo: str | None
    importe_sin_iva: Decimal | None
    importe_con_iva: Decimal | None
    valor_estimado: Decimal | None
    cpv: str
    cierre: str
    enlace: str | None
    borrada: bool = False
    motivo_borrado: str = ""

    # tipos=None significa cualquier tipo de anuncio.

    def fechas(self, tipos: frozenset[str] | None = None) -> list[date]:
        return sorted({f for t, f in self.publicaciones if tipos is None or t in tipos})

    def publicada_el(self, dia: date, tipos: frozenset[str] | None = None) -> bool:
        return dia in self.fechas(tipos)

    def anuncios_el(self, dia: date) -> list[str]:
        return sorted({t for t, f in self.publicaciones if f == dia})

    def primera_publicacion(self, tipos: frozenset[str] | None = None) -> date | None:
        fechas = self.fechas(tipos)
        return fechas[0] if fechas else None

    def republicada(self, dia: date, tipos: frozenset[str] | None = None) -> bool:
        """Ya tenía una publicación (de esos tipos) anterior al día objetivo."""
        primera = self.primera_publicacion(tipos)
        return primera is not None and primera < dia

    @property
    def anulada(self) -> bool:
        return self.estado == ESTADO_ANULADA or self.motivo_borrado == MOTIVO_ANULADA

    @property
    def plazo(self) -> datetime | None:
        """Fin del plazo de presentación del feed (TenderSubmissionDeadlinePeriod),
        en hora local. None si el feed no lo trae."""
        if not self.cierre:
            return None
        fecha, _, hora = self.cierre.partition(" ")
        try:
            dia = date.fromisoformat(fecha[:10])
            h = time.fromisoformat(hora[:5]) if hora else time(0, 0)
        except ValueError:
            return None
        return datetime.combine(dia, h)

    def plazo_vencido(self, dia: date) -> bool:
        """El plazo del feed terminó antes del día objetivo a las 00:00."""
        return self.plazo is not None and self.plazo < datetime.combine(dia, time(0, 0))


@dataclass
class Marca:
    """Marca de borrado (at:deleted-entry) más reciente de una licitación."""
    when: datetime
    motivo: str


@dataclass
class Corpus:
    licitaciones: dict[str, Licitacion] = field(default_factory=dict)
    marcas: dict[str, Marca] = field(default_factory=dict)
    ficheros: int = 0
    entradas: int = 0
    sin_datos: int = 0


# --- Lectura de entradas --------------------------------------------------------


def _importe(texto: str | None, id_: str) -> Decimal | None:
    if not texto:
        return None
    try:
        return Decimal(texto.strip())
    except InvalidOperation:
        log.warning("importe no numérico %r en %s", texto, id_)
        return None


def _publicaciones(cfs: ET.Element) -> list[tuple[str, date]]:
    """(tipo de anuncio, fecha) de todas las publicaciones, en cualquier medio."""
    publicaciones = {
        (
            (vni.findtext("cbcx:NoticeTypeCode", namespaces=NS) or "").strip(),
            date.fromisoformat(d.text.strip()[:10]),  # tolera un sufijo de zona
        )
        for vni in cfs.findall("cacx:ValidNoticeInfo", NS)
        for d in vni.iter(_ISSUE_DATE)
        if d.text
    }
    return sorted(publicaciones, key=lambda p: (p[1], p[0]))


def _leer_entrada(entry: ET.Element, fuente: str) -> Licitacion | None:
    cfs = entry.find("cacx:ContractFolderStatus", NS)
    id_ = entry.findtext("atom:id", namespaces=NS)
    updated = entry.findtext("atom:updated", namespaces=NS)
    if cfs is None or not id_ or not updated:
        return None

    def texto(nodo: ET.Element | None, ruta: str) -> str | None:
        return nodo.findtext(ruta, namespaces=NS) if nodo is not None else None

    pp = cfs.find("cac:ProcurementProject", NS)
    plazo = cfs.find("cac:TenderingProcess/cac:TenderSubmissionDeadlinePeriod", NS)
    link = entry.find("atom:link", NS)
    cpvs = (
        pp.findall("cac:RequiredCommodityClassification/cbc:ItemClassificationCode", NS)
        if pp is not None else []
    )
    return Licitacion(
        fuente=fuente,
        id=id_,
        updated=fecha_atom(updated),
        publicaciones=_publicaciones(cfs),
        expediente=texto(cfs, "cbc:ContractFolderID"),
        estado=texto(cfs, "cbcx:ContractFolderStatusCode"),
        organo=texto(cfs, "cacx:LocatedContractingParty/cac:Party/cac:PartyName/cbc:Name"),
        titulo=texto(pp, "cbc:Name"),
        tipo=texto(pp, "cbc:TypeCode"),
        importe_sin_iva=_importe(texto(pp, "cac:BudgetAmount/cbc:TaxExclusiveAmount"), id_),
        importe_con_iva=_importe(texto(pp, "cac:BudgetAmount/cbc:TotalAmount"), id_),
        valor_estimado=_importe(
            texto(pp, "cac:BudgetAmount/cbc:EstimatedOverallContractAmount"), id_
        ),
        cpv=" ".join(c.text for c in cpvs if c.text),
        cierre=f"{texto(plazo, 'cbc:EndDate') or ''} {texto(plazo, 'cbc:EndTime') or ''}".strip(),
        enlace=link.get("href") if link is not None else None,
    )


def _leer_marca(elem: ET.Element) -> tuple[str, Marca] | None:
    ref, when = elem.get("ref"), elem.get("when")
    if not ref or not when:
        return None
    comentario = elem.find("at:comment", NS)
    motivo = (comentario.get("type") or "") if comentario is not None else ""
    return ref, Marca(fecha_atom(when), motivo)


# --- Carga del corpus -----------------------------------------------------------


def cargar() -> Corpus:
    """Lee todas las páginas de las dos fuentes.

    Se queda con la versión más reciente de cada licitación y con la marca de
    borrado más reciente de cada una, y aplica las marcas: una licitación está
    borrada si su marca es posterior a su última versión.
    """
    corpus = Corpus()
    for fuente, directorio in FUENTES.items():
        ficheros = sorted(directorio.glob("*.atom"))
        if not ficheros:
            log.warning("[%s] no hay páginas en %s", fuente, directorio)
        for fichero in ficheros:
            corpus.ficheros += 1
            for _, elem in ET.iterparse(fichero, events=("end",)):
                if elem.tag == _ENTRY:
                    corpus.entradas += 1
                    lic = _leer_entrada(elem, fuente)
                    elem.clear()
                    if lic is None:
                        corpus.sin_datos += 1
                        continue
                    previa = corpus.licitaciones.get(lic.id)
                    if previa is None or lic.updated > previa.updated:
                        corpus.licitaciones[lic.id] = lic
                elif elem.tag == _DELETED:
                    leida = _leer_marca(elem)
                    elem.clear()
                    if leida is None:
                        continue
                    ref, marca = leida
                    previa = corpus.marcas.get(ref)
                    if previa is None or marca.when > previa.when:
                        corpus.marcas[ref] = marca

    for lic in corpus.licitaciones.values():
        marca = corpus.marcas.get(lic.id)
        if marca is not None and marca.when > lic.updated:
            lic.borrada = True
            lic.motivo_borrado = marca.motivo

    log.info(
        "%d ficheros, %d entradas leídas (%d sin datos de licitación), "
        "%d licitaciones únicas %s, %d marcas de borrado",
        corpus.ficheros, corpus.entradas, corpus.sin_datos, len(corpus.licitaciones),
        dict(Counter(l.fuente for l in corpus.licitaciones.values())), len(corpus.marcas),
    )
    return corpus


def publicadas_dia(corpus: Corpus, fecha: date | None = None) -> list[Licitacion]:
    """Criterio (b): anuncio de licitación o de pliegos el día objetivo, salvo anuladas."""
    dia = fecha or config.FECHA_OBJETIVO
    return [
        l for l in corpus.licitaciones.values()
        if l.publicada_el(dia, TIPOS_LICITACION) and not l.anulada
    ]


def validacion_buscador(corpus: Corpus, fecha: date | None = None) -> list[Licitacion]:
    """Criterio (a): estado PUB y cualquier anuncio el día objetivo.

    Es lo que devuelve el buscador oficial filtrando por "Publicada"; se usa
    solo para validar la descarga y el parseo contra él.
    """
    dia = fecha or config.FECHA_OBJETIVO
    return [
        l for l in corpus.licitaciones.values()
        if l.publicada_el(dia) and l.estado == ESTADO_PUBLICADA and not l.anulada
    ]


# --- Salida ---------------------------------------------------------------------


def _fila(lic: Licitacion, dia: date) -> dict[str, str]:
    def s(valor: object) -> str:
        if valor is None:
            return ""
        if isinstance(valor, datetime):  # milisegundos, como el feed
            return valor.isoformat(timespec="milliseconds")
        if isinstance(valor, date):
            return valor.isoformat()
        return str(valor)

    return {
        "fuente": lic.fuente,
        "id": lic.id,
        "updated": s(lic.updated),
        "publicada_el_dia": s(lic.publicada_el(dia, TIPOS_LICITACION)),
        "anuncios_dia": "+".join(lic.anuncios_el(dia)),
        "primera_publicacion": s(lic.primera_publicacion(TIPOS_LICITACION)),
        "republicada": s(lic.republicada(dia, TIPOS_LICITACION)),
        "expediente": s(lic.expediente),
        "estado": s(lic.estado),
        "organo": s(lic.organo),
        "titulo": s(lic.titulo),
        "tipo": s(lic.tipo),
        "importe_sin_iva": s(lic.importe_sin_iva),
        "importe_con_iva": s(lic.importe_con_iva),
        "valor_estimado": s(lic.valor_estimado),
        "cpv": lic.cpv,
        "cierre": lic.cierre,
        "nota_plazo": "" if lic.plazo else NOTA_SIN_PLAZO,
        "enlace": s(lic.enlace),
        "borrada": s(lic.borrada),
        "motivo_borrado": lic.motivo_borrado,
    }


def guardar_csv(licitaciones: list[Licitacion], fecha: date | None = None,
                destino: Path = config.CSV_PUBLICADAS_DIA,
                motivos: dict[str, str] | None = None) -> Path:
    """Escribe el CSV (atómico). Con motivos (id -> texto) añade la columna
    motivo_exclusion: es el formato del CSV de excluidas."""
    dia = fecha or config.FECHA_OBJETIVO
    filas = sorted(licitaciones, key=lambda l: (l.fuente, l.expediente or "", l.id))
    columnas = COLUMNAS + (["motivo_exclusion"] if motivos is not None else [])
    temporal = destino.with_name(destino.name + ".part")
    with temporal.open("w", newline="", encoding="utf-8") as fh:
        escritor = csv.DictWriter(fh, fieldnames=columnas)
        escritor.writeheader()
        for l in filas:
            fila = _fila(l, dia)
            if motivos is not None:
                fila["motivo_exclusion"] = motivos.get(l.id, "")
            escritor.writerow(fila)
    temporal.replace(destino)
    log.info("guardadas %d licitaciones en %s", len(filas), destino)
    return destino


def _resumen(nombre: str, lics: list[Licitacion], dia: date,
             tipos: frozenset[str] | None, por_estado: bool) -> None:
    fuentes = Counter(l.fuente for l in lics)
    republicadas = sum(l.republicada(dia, tipos) for l in lics)
    log.info(
        "%s: %d | PLACSP %d, Agregadas %d | nuevas %d, republicadas %d | CERRADA marcadas %d",
        nombre, len(lics), fuentes["PLACSP"], fuentes["Agregadas"],
        len(lics) - republicadas, republicadas,
        sum(l.motivo_borrado == "CERRADA" for l in lics),
    )
    if por_estado:
        estados = Counter(l.estado or "(sin estado)" for l in lics)
        log.info("    por estado: %s", ", ".join(f"{e} {n}" for e, n in estados.most_common()))


def separar_por_plazo(lics: list[Licitacion], dia: date) -> tuple[list[Licitacion], dict[str, Licitacion], dict[str, str]]:
    """(vigentes, excluidas por id, motivo por id).

    Se excluye toda licitación cuyo plazo de presentación del feed terminó
    antes del día objetivo a las 00:00: no se podía presentar oferta ese día
    (p. ej. anuncios posteriores al cierre que la agregación etiqueta como
    DOC_CN). Sin plazo en el feed no se excluye: se marca.
    """
    vigentes, excluidas, motivos = [], {}, {}
    for l in lics:
        if l.plazo_vencido(dia):
            excluidas[l.id] = l
            motivos[l.id] = f"{MOTIVO_PLAZO_VENCIDO} ({l.plazo:%Y-%m-%d %H:%M})"
        else:
            vigentes.append(l)
    return vigentes, excluidas, motivos


def seleccionar(corpus: Corpus, fecha: date | None = None) -> list[Licitacion]:
    """Registra los números de los dos criterios y devuelve el (b), sin plazo vencido."""
    dia = fecha or config.FECHA_OBJETIVO
    anuladas = sum(
        l.anulada for l in corpus.licitaciones.values()
        if l.publicada_el(dia, TIPOS_LICITACION)
    )
    a = validacion_buscador(corpus, dia)
    b = publicadas_dia(corpus, dia)

    _resumen("(a) validación, estado PUB + cualquier anuncio", a, dia, None, por_estado=False)
    log.info("    compárese con el buscador oficial filtrado por \"Publicada\"")
    _resumen("(b) licitaciones del día, DOC_CN/DOC_CD salvo anuladas", b, dia,
             TIPOS_LICITACION, por_estado=True)
    log.info("    anuladas excluidas: %d", anuladas)

    vigentes, excluidas, motivos = separar_por_plazo(b, dia)
    log.info("    plazo vencido antes del %s (excluidas, en %s): %d · sin plazo en el feed (se quedan, marcadas): %d",
             dia, config.CSV_EXCLUIDAS_PLAZO.name, len(excluidas), sum(l.plazo is None for l in vigentes))
    _resumen("(b) tras excluir plazo vencido", vigentes, dia, TIPOS_LICITACION, por_estado=True)
    guardar_csv(list(excluidas.values()), dia, config.CSV_EXCLUIDAS_PLAZO, motivos)
    return vigentes


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    config.asegurar_directorios()
    corpus = cargar()
    if not corpus.licitaciones:
        log.error("no hay licitaciones: lanza antes la descarga (motor.fuentes)")
        return 1
    guardar_csv(seleccionar(corpus))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
