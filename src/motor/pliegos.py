"""Pliegos: enlaces del feed y descarga de los documentos.

Para las licitaciones del resultado (en_resultado = True en clasificadas.csv)
saca del feed, de su versión más reciente, los enlaces a los documentos:
  LegalDocumentReference      -> PCAP
  TechnicalDocumentReference  -> PPT
  AdditionalDocumentReference -> ANEXO1, ANEXO2...
y los descarga en datos/pliegos/<expediente>/<TIPO>__<nombre>.<ext>.

Reglas de buen comportamiento:
- El feed solo trae el enlace: el documento está en el servidor de cada
  plataforma, así que antes de descargar se lee el robots.txt de ESE servidor
  (con nuestro User-Agent) y se respeta.
- PLACSP: su robots.txt es Disallow: /, pero los enlaces vienen del feed de
  datos abiertos; se descargan y se deja anotado en el log.
- Cataluña: solo dentro de la franja de config (Visit-time de su robots.txt,
  que robotparser no interpreta). Fuera de ella se saltan con un aviso y se
  bajan en la siguiente ejecución.
- Pausa entre peticiones al mismo servidor: la de config o el Crawl-delay de
  su robots.txt, la mayor.
- El formato se decide por la firma del fichero, no por la URL ni el nombre.
- Lo ya descargado no se vuelve a bajar; manifest.csv guarda el SHA-256.

Prueba rápida:
    uv run python -m motor.pliegos --simular          # qué hay que bajar, sin red
    uv run python -m motor.pliegos --solo-registrar   # manifest y estado, sin descargar
    uv run python -m motor.pliegos
"""

import argparse
import csv
import glob
import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

from motor import config
from motor.fuentes import ErrorDescarga, bajar, fecha_atom
from motor.parseo import FUENTES, NS

log = logging.getLogger(__name__)

TIPOS = (
    ("LegalDocumentReference", "PCAP"),
    ("TechnicalDocumentReference", "PPT"),
    ("AdditionalDocumentReference", "ANEXO"),
)
_ENTRY = f"{{{NS['atom']}}}entry"

# Dominio -> nombre de la plataforma, solo para informar.
PLATAFORMAS = (
    ("contrataciondelestado.es", "PLACSP"),
    ("contrataciondelsectorpublico.gob.es", "PLACSP"),
    ("contractaciopublica.cat", "Cataluña"),
    ("euskadi.eus", "Euskadi"),
    ("contratosdegalicia.gal", "Galicia"),
    ("juntadeandalucia.es", "Andalucía"),
    ("contratos-publicos.comunidad.madrid", "Madrid"),
    ("hacienda.navarra.es", "Navarra"),
    ("larioja.org", "La Rioja"),
)
# origen: "feed" (enlace del feed, descargado por el módulo), "ficha" (bajado de la
# ficha de la plataforma porque el feed no lo enlaza, p. ej. carátulas de Euskadi) o "manual" (puesto
# a mano en la carpeta del expediente). En los manuales, url es la ficha.
COLUMNAS_MANIFEST = ["expediente", "tipo", "fichero", "sha256", "url", "origen"]
COLUMNAS_ESTADO = [
    "id", "expediente", "plataforma", "documentos", "descargados", "pendientes",
    "manuales", "origen_pliegos", "pliegos_pendientes", "detalle",
]
DETALLE_MANUAL = ("descarga manual: el robots.txt de la plataforma impide el acceso "
                  "automático y no hay vía oficial para los documentos")

# Causas por las que un documento queda pendiente (columna pliegos_pendientes).
FRANJA = "franja horaria"
ROBOTS = "robots.txt"
ROBOTS_ILEGIBLE = "robots.txt ilegible"
ERROR = "error de descarga"
SIN_ENLACES = "sin enlaces en el feed"
NO_DESCARGADO = "pendiente de descarga"


def es_dominio(host: str, dominios: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in dominios)


def plataforma(host: str) -> str:
    for dominio, nombre in PLATAFORMAS:
        if es_dominio(host, (dominio,)):
            return nombre
    return host or "(sin host)"


def extension(datos: bytes) -> str | None:
    """Formato real del fichero según su firma; None si no es un documento."""
    if datos.startswith(b"%PDF"):
        return ".pdf"
    if datos.startswith(b"PK\x03\x04"):  # Office moderno (ZIP)
        if b"word/" in datos:
            return ".docx"
        if b"xl/" in datos:
            return ".xlsx"
        return ".zip"
    if datos.startswith(b"\xd0\xcf\x11\xe0"):  # Office antiguo (OLE)
        if "WordDocument".encode("utf-16-le") in datos:
            return ".doc"
        if "Workbook".encode("utf-16-le") in datos:
            return ".xls"
        return ".ole"
    return None


def slug(expediente: str) -> str:
    """Nombre de carpeta del expediente (mismo criterio que las descargas previas)."""
    return re.sub(r"[^A-Za-z0-9]", "_", expediente)


# --- Documentos del feed --------------------------------------------------------


@dataclass
class Documento:
    expediente: str
    etiqueta: str  # PCAP, PPT, ANEXO1...
    url: str
    carpeta: Path
    stem: str  # <etiqueta>__<nombre sin extensión>

    @property
    def host(self) -> str:
        return urlparse(self.url).hostname or ""

    def existente(self) -> Path | None:
        """Fichero ya descargado (con cualquier extensión), si lo hay."""
        previos = sorted(self.carpeta.glob(glob.escape(self.stem) + ".*"))
        return previos[0] if previos else None


@dataclass
class Licitacion:
    id: str
    expediente: str
    titulo: str
    enlace: str
    documentos: list[Documento]

    @property
    def plataforma(self) -> str:
        hosts = Counter(plataforma(d.host) for d in self.documentos)
        if hosts:
            return hosts.most_common(1)[0][0]
        return plataforma(urlparse(self.enlace).hostname or "") if self.enlace else "(sin documentos)"

    @property
    def carpeta(self) -> Path:
        return config.DIR_PLIEGOS / slug(self.expediente)

    def manuales(self) -> list[Path]:
        """Ficheros de la carpeta que no corresponden a ningún enlace del feed:
        documentos puestos a mano (se ignoran los ocultos y los temporales)."""
        if not self.carpeta.is_dir():
            return []
        del_feed = {d.existente() for d in self.documentos} - {None}
        de_ficha = ficheros_de_ficha()
        return sorted(
            p for p in self.carpeta.iterdir()
            if p.is_file() and not p.name.startswith(".") and p not in del_feed
            and p not in de_ficha
        )


def ficheros_de_ficha() -> set[Path]:
    """Documentos bajados de la ficha de la plataforma (origen "ficha" en el
    manifest): no vienen del feed, pero tampoco son manuales."""
    if not config.MANIFEST_PLIEGOS.exists():
        return set()
    with config.MANIFEST_PLIEGOS.open(encoding="utf-8", newline="") as fh:
        return {config.DIR_DATOS / f["fichero"] for f in csv.DictReader(fh) if f.get("origen") == "ficha"}


def tipo_manual(fichero: Path) -> str:
    """Tipo de un documento manual según su nombre: PCAP__x.pdf -> PCAP."""
    m = re.match(r"(PCAP|PPT|ANEXO\d*)", fichero.name, re.I)
    return m.group(1).upper() if m else "OTRO"


def entradas_recientes(ids: set[str]) -> dict[str, ET.Element]:
    """Versión más reciente en el feed de cada licitación pedida."""
    recientes: dict[str, tuple[datetime, ET.Element]] = {}
    for directorio in FUENTES.values():
        for fichero in sorted(directorio.glob("*.atom")):
            for _, elem in ET.iterparse(fichero, events=("end",)):
                if elem.tag != _ENTRY:
                    continue
                id_ = elem.findtext("atom:id", namespaces=NS)
                if id_ in ids:
                    updated = fecha_atom(elem.findtext("atom:updated", namespaces=NS) or "")
                    previa = recientes.get(id_)
                    if previa is None or updated > previa[0]:
                        if previa is not None:
                            previa[1].clear()
                        recientes[id_] = (updated, elem)  # se conserva: no se limpia
                        continue
                elem.clear()
    return {id_: elem for id_, (_, elem) in recientes.items()}


def documentos(expediente: str, entrada: ET.Element) -> list[Documento]:
    cfs = entrada.find("cacx:ContractFolderStatus", NS)
    if cfs is None:
        return []
    carpeta = config.DIR_PLIEGOS / slug(expediente)
    docs = []
    for elemento, tipo in TIPOS:
        for k, ref in enumerate(cfs.findall(f"cac:{elemento}", NS), 1):
            nombre = ref.findtext("cbc:ID", namespaces=NS) or tipo
            url = ref.findtext("cac:Attachment/cac:ExternalReference/cbc:URI", namespaces=NS)
            if not url:
                continue
            base = re.sub(r"[^\w.\- ]", "_", nombre).strip()
            base = re.sub(r"\.(pdf|docx?|xlsx?|zip)$", "", base, flags=re.I)
            etiqueta = f"ANEXO{k}" if tipo == "ANEXO" else tipo
            docs.append(Documento(expediente, etiqueta, url.strip(), carpeta, f"{etiqueta}__{base}"))
    return docs


def cargar_licitaciones() -> list[Licitacion]:
    """Licitaciones del resultado con sus documentos, según el feed."""
    with config.CSV_CLASIFICADAS.open(encoding="utf-8", newline="") as fh:
        filas = [f for f in csv.DictReader(fh) if f.get("en_resultado") == "True"]
    entradas = entradas_recientes({f["id"] for f in filas})
    licitaciones = []
    for f in filas:
        entrada = entradas.get(f["id"])
        if entrada is None:
            log.warning("%s no aparece en el feed: no se pueden sacar sus pliegos", f["expediente"])
            continue
        docs = documentos(f["expediente"], entrada)
        etiquetas = {d.etiqueta for d in docs}
        for falta in ("PCAP", "PPT"):
            if falta not in etiquetas:
                log.warning("%s: el feed no trae enlace al %s", f["expediente"], falta)
        licitaciones.append(Licitacion(f["id"], f["expediente"], f["titulo"], f["enlace"], docs))
    return licitaciones


# --- Permisos y cortesía ----------------------------------------------------------


def en_franja(ahora: datetime, inicio=config.CATALUNA_FRANJA_INICIO, fin=config.CATALUNA_FRANJA_FIN) -> bool:
    """¿Está la hora dentro de la franja? Admite franjas que cruzan la medianoche."""
    t = ahora.astimezone(config.ZONA_HORARIA).time()
    return (t >= inicio or t < fin) if inicio > fin else (inicio <= t < fin)


def _franja_texto() -> str:
    inicio = config.CATALUNA_FRANJA_INICIO.strftime("%H:%M")
    fin = config.CATALUNA_FRANJA_FIN.strftime("%H:%M")
    return f"{inicio} a {fin}"


@dataclass
class Permiso:
    ok: bool
    motivo: str
    pausa: float = 0
    causa: str = ""  # si no está permitido: FRANJA, ROBOTS o ROBOTS_ILEGIBLE


class Permisos:
    """robots.txt por servidor, franja de Cataluña y pausa entre peticiones."""

    def __init__(self) -> None:
        self._robots: dict[str, RobotFileParser | None] = {}
        self._ultima: dict[str, float] = {}
        self._anotado: set[str] = set()

    def esperar(self, host: str, pausa: float) -> None:
        transcurrido = time.monotonic() - self._ultima.get(host, float("-inf"))
        if transcurrido < pausa:
            time.sleep(pausa - transcurrido)

    def marcar(self, host: str) -> None:
        self._ultima[host] = time.monotonic()

    def _robots_de(self, host: str) -> RobotFileParser | None:
        """Lee el robots.txt del servidor con nuestro User-Agent (None si no se pudo)."""
        if host in self._robots:
            return self._robots[host]
        rp = RobotFileParser()
        url = f"https://{host}/robots.txt"
        try:
            texto = bajar(url, accept="text/plain").decode("utf-8", errors="replace")
            rp.parse(texto.splitlines())
            log.info("robots.txt de %s leído", host)
        except ErrorDescarga as e:
            codigo = getattr(e.__cause__, "code", None)
            if codigo in (401, 403):
                rp.disallow_all = True  # mismo criterio que robotparser
                log.info("robots.txt de %s: HTTP %s, se trata como prohibido", host, codigo)
            elif codigo is not None and 400 <= codigo < 500:
                rp.allow_all = True
                log.info("robots.txt de %s: HTTP %s, sin restricciones", host, codigo)
            else:
                log.warning("no se pudo leer el robots.txt de %s (%s): se salta el servidor", host, e)
                rp = None
        finally:
            self.marcar(host)
        self._robots[host] = rp
        return rp

    def permiso(self, url: str, ahora: datetime | None = None) -> Permiso:
        """Si se puede descargar la URL, con qué pausa, y si no, por qué."""
        host = urlparse(url).hostname or ""
        if es_dominio(host, config.CATALUNA_DOMINIOS) and not en_franja(ahora or datetime.now(config.ZONA_HORARIA)):
            return Permiso(False, f"fuera de la franja {_franja_texto()} de su robots.txt", causa=FRANJA)
        rp = self._robots_de(host)
        if rp is None:
            return Permiso(False, "no se pudo leer su robots.txt", causa=ROBOTS_ILEGIBLE)
        if rp.can_fetch(config.USER_AGENT, url):
            motivo = "robots.txt lo permite"
        elif es_dominio(host, config.DOMINIOS_DATOS_ABIERTOS):
            motivo = "robots.txt Disallow, enlace del feed de datos abiertos"
            if host not in self._anotado:
                self._anotado.add(host)
                log.info("%s: su robots.txt no permite rastrear, pero los enlaces vienen del "
                         "feed de datos abiertos de la PLACSP; se descargan", host)
        else:
            return Permiso(False, "robots.txt lo prohíbe", causa=ROBOTS)
        crawl_delay = rp.crawl_delay(config.USER_AGENT) or 0
        return Permiso(True, motivo, max(config.PAUSA_ENTRE_PETICIONES, float(crawl_delay)))


# --- Descarga ---------------------------------------------------------------------


def _escribir(destino: Path, datos: bytes) -> None:
    """Escritura atómica. El temporal empieza por '.' para que no lo confunda la
    búsqueda de ficheros ya descargados (<stem>.*)."""
    temporal = destino.with_name(f".{destino.name}.part")
    temporal.write_bytes(datos)
    temporal.replace(destino)


def _relativa(fichero: Path) -> str:
    return fichero.relative_to(config.DIR_DATOS).as_posix()


def leer_manifest() -> dict[str, dict[str, str]]:
    if not config.MANIFEST_PLIEGOS.exists():
        return {}
    with config.MANIFEST_PLIEGOS.open(encoding="utf-8", newline="") as fh:
        # Los manifiestos anteriores no tenían columna origen: todo venía del feed.
        return {f["fichero"]: {**f, "origen": f.get("origen") or "feed"} for f in csv.DictReader(fh)}


def guardar_manifest(filas: dict[str, dict[str, str]]) -> None:
    """Escribe el manifest (atómico), sin las filas de ficheros que ya no existen."""
    for fichero in [f for f in filas if not (config.DIR_DATOS / f).exists()]:
        log.info("manifest: se quita %s (el fichero ya no existe)", fichero)
        del filas[fichero]
    temporal = config.MANIFEST_PLIEGOS.with_name(config.MANIFEST_PLIEGOS.name + ".part")
    with temporal.open("w", newline="", encoding="utf-8") as fh:
        escritor = csv.DictWriter(fh, fieldnames=COLUMNAS_MANIFEST)
        escritor.writeheader()
        escritor.writerows(sorted(filas.values(), key=lambda f: (f["expediente"], f["fichero"])))
    temporal.replace(config.MANIFEST_PLIEGOS)


@dataclass
class Pendiente:
    """Documento que no se ha podido descargar en esta ejecución."""
    expediente: str
    etiqueta: str
    host: str
    causa: str
    motivo: str


def guardar_estado(licitaciones: list[Licitacion], pendientes: list[Pendiente]) -> None:
    """Estado de los pliegos por licitación, para el panel (escritura atómica)."""
    filas = []
    for lic in licitaciones:
        suyos = [p for p in pendientes if p.expediente == lic.expediente]
        causas = sorted({p.causa for p in suyos})
        manuales = lic.manuales()
        origen = "+".join(o for o, hay in (("feed", lic.documentos), ("manual", manuales)) if hay)
        if not lic.documentos and manuales:
            detalle = DETALLE_MANUAL
        elif not lic.documentos:
            causas, detalle = [SIN_ENLACES], "el feed no trae enlaces a los documentos"
        elif FRANJA in causas:
            hosts = sorted({p.host for p in suyos if p.causa == FRANJA})
            detalle = (f"el robots.txt de {', '.join(hosts)} solo permite el acceso automático "
                       f"de {_franja_texto()}; se bajarán en la próxima ejecución dentro de la franja")
        else:
            detalle = "; ".join(f"{p.etiqueta}: {p.motivo}" for p in suyos)
        if lic.documentos and manuales:
            detalle = "; ".join(x for x in (detalle, f"{len(manuales)} documentos añadidos a mano") if x)
        filas.append({
            "id": lic.id,
            "expediente": lic.expediente,
            "plataforma": lic.plataforma,
            "documentos": str(len(lic.documentos)),
            "descargados": str(len(lic.documentos) - len(suyos)),
            "pendientes": str(len(suyos)),
            "manuales": str(len(manuales)),
            "origen_pliegos": origen,
            "pliegos_pendientes": "; ".join(causas),
            "detalle": detalle,
        })
    temporal = config.ESTADO_PLIEGOS.with_name(config.ESTADO_PLIEGOS.name + ".part")
    with temporal.open("w", newline="", encoding="utf-8") as fh:
        escritor = csv.DictWriter(fh, fieldnames=COLUMNAS_ESTADO)
        escritor.writeheader()
        escritor.writerows(filas)
    temporal.replace(config.ESTADO_PLIEGOS)


def _resumen_franja(pendientes: list[Pendiente]) -> None:
    franja = [p for p in pendientes if p.causa == FRANJA]
    if not franja:
        return
    for host in sorted({p.host for p in franja}):
        del_host = [p for p in franja if p.host == host]
        log.warning(
            "FRANJA HORARIA: %d documentos de %d licitaciones de %s sin descargar. Su robots.txt "
            "solo permite el acceso automático de %s, así que se bajarán en la próxima "
            "ejecución dentro de la franja.",
            len(del_host), len({p.expediente for p in del_host}), host, _franja_texto(),
        )


def _permiso_sin_red(url: str) -> Permiso:
    """En modo solo registro no se pide nada: se informa de por qué queda pendiente."""
    host = urlparse(url).hostname or ""
    if es_dominio(host, config.CATALUNA_DOMINIOS) and not en_franja(datetime.now(config.ZONA_HORARIA)):
        return Permiso(False, f"fuera de la franja {_franja_texto()} de su robots.txt", causa=FRANJA)
    return Permiso(False, "ejecución solo de registro, sin descargas", causa=NO_DESCARGADO)


def descargar(licitaciones: list[Licitacion], solo_registrar: bool = False) -> tuple[Counter, list[Pendiente]]:
    """Descarga lo pendiente y registra lo que hay en disco (feed y manual).

    Con solo_registrar no se toca la red: solo se actualizan manifest y estado.
    """
    permisos = Permisos()
    manifest = leer_manifest()
    cuenta: Counter = Counter()
    pendientes: list[Pendiente] = []
    for i, lic in enumerate(licitaciones, 1):
        log.info("%d/%d %s [%s] %s", i, len(licitaciones), lic.expediente, lic.plataforma, lic.titulo[:70])
        if not lic.documentos and not lic.manuales():
            log.warning("   sin documentos: %s", SIN_ENLACES)
        for doc in lic.documentos:
            fichero = doc.existente()
            if fichero is not None:
                cuenta["existentes"] += 1
            else:
                permiso = _permiso_sin_red(doc.url) if solo_registrar else permisos.permiso(doc.url)
                if not permiso.ok:
                    if permiso.causa == FRANJA:
                        log.warning("   %s: pendiente por franja horaria (%s solo permite acceso "
                                    "automático de %s; se bajará en la próxima ejecución dentro "
                                    "de la franja)", doc.etiqueta, doc.host, _franja_texto())
                    else:
                        log.warning("   %s: saltado (%s)", doc.etiqueta, permiso.motivo)
                    pendientes.append(Pendiente(lic.expediente, doc.etiqueta, doc.host,
                                                permiso.causa, permiso.motivo))
                    cuenta["saltados"] += 1
                    continue
                permisos.esperar(doc.host, permiso.pausa)
                try:
                    datos = bajar(doc.url, accept="*/*")
                except ErrorDescarga as e:
                    log.error("   %s: error (%s)", doc.etiqueta, e)
                    pendientes.append(Pendiente(lic.expediente, doc.etiqueta, doc.host, ERROR, str(e)))
                    cuenta["errores"] += 1
                    continue
                finally:
                    permisos.marcar(doc.host)
                ext = extension(datos)
                if ext is None:
                    motivo = f"no es un documento ({len(datos)} bytes, empieza por {datos[:15]!r})"
                    log.error("   %s: %s", doc.etiqueta, motivo)
                    pendientes.append(Pendiente(lic.expediente, doc.etiqueta, doc.host, ERROR, motivo))
                    cuenta["errores"] += 1
                    continue
                motivo = permiso.motivo
                doc.carpeta.mkdir(parents=True, exist_ok=True)
                fichero = doc.carpeta / f"{doc.stem}{ext}"
                _escribir(fichero, datos)
                aviso = "" if ext == ".pdf" or doc.etiqueta.startswith("ANEXO") else " (⚠ el PCAP/PPT no es PDF)"
                log.info("   %s: %s (%.0f KB) · %s%s",
                         doc.etiqueta, fichero.name, len(datos) / 1024, motivo, aviso)
                cuenta["descargados"] += 1
            manifest[_relativa(fichero)] = {
                "expediente": doc.expediente,
                "tipo": doc.etiqueta,
                "fichero": _relativa(fichero),
                "sha256": hashlib.sha256(fichero.read_bytes()).hexdigest(),
                "url": doc.url,
                "origen": "feed",
            }
        for fichero in lic.manuales():
            datos = fichero.read_bytes()
            ext = extension(datos)
            if ext is None:
                log.warning("   manual %s: no parece un documento (firma %r)", fichero.name, datos[:8])
            elif ext != fichero.suffix.lower():
                log.warning("   manual %s: la firma dice %s, no %s", fichero.name, ext, fichero.suffix)
            log.info("   %s: %s (%.0f KB) · descarga manual", tipo_manual(fichero),
                     fichero.name, len(datos) / 1024)
            cuenta["manuales"] += 1
            manifest[_relativa(fichero)] = {
                "expediente": lic.expediente,
                "tipo": tipo_manual(fichero),
                "fichero": _relativa(fichero),
                "sha256": hashlib.sha256(datos).hexdigest(),
                "url": lic.enlace,  # la ficha de la licitación
                "origen": "manual",
            }
    guardar_manifest(manifest)
    guardar_estado(licitaciones, pendientes)
    return cuenta, pendientes


def simular(licitaciones: list[Licitacion]) -> None:
    """Qué habría que descargar, sin tocar la red."""
    por_plataforma: dict[str, Counter] = {}
    for lic in licitaciones:
        pendientes = [d for d in lic.documentos if d.existente() is None]
        nueva = not (config.DIR_PLIEGOS / slug(lic.expediente)).is_dir()
        c = por_plataforma.setdefault(lic.plataforma, Counter())
        c["licitaciones"] += 1
        c["nuevas"] += nueva
        c["documentos"] += len(lic.documentos)
        c["pendientes"] += len(pendientes)
        manuales = lic.manuales()
        c["manuales"] += len(manuales)
        log.info("%s %-28s [%s] %d docs, %d pendientes: %s%s",
                 "NUEVA" if nueva else "     ", lic.expediente[:28], lic.plataforma,
                 len(lic.documentos), len(pendientes), ", ".join(d.etiqueta for d in pendientes) or "-",
                 f" | manuales: {', '.join(p.name for p in manuales)}" if manuales else "")
    for nombre, c in sorted(por_plataforma.items()):
        log.info("%-10s licitaciones %d (nuevas %d) | documentos %d, pendientes %d, manuales %d",
                 nombre, c["licitaciones"], c["nuevas"], c["documentos"], c["pendientes"], c["manuales"])
    log.info("hosts de los documentos pendientes: %s", dict(Counter(
        d.host for lic in licitaciones for d in lic.documentos if d.existente() is None)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Saca del feed y descarga los pliegos.")
    modo = parser.add_mutually_exclusive_group()
    modo.add_argument("--simular", action="store_true",
                      help="solo contar qué hay que descargar, sin tocar la red ni escribir nada")
    modo.add_argument("--solo-registrar", action="store_true",
                      help="actualizar manifest y estado con lo que hay en disco, sin descargar")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if not config.CSV_CLASIFICADAS.exists():
        log.error("no existe %s: lanza antes la clasificación", config.CSV_CLASIFICADAS)
        return 1
    config.asegurar_directorios()
    licitaciones = cargar_licitaciones()
    log.info("%d licitaciones del resultado, %d documentos en el feed",
             len(licitaciones), sum(len(l.documentos) for l in licitaciones))
    if args.simular:
        simular(licitaciones)
        return 0
    if args.solo_registrar:
        log.info("modo solo registro: no se descarga nada")
    cuenta, pendientes = descargar(licitaciones, solo_registrar=args.solo_registrar)
    log.info("descargados %d · ya existían %d · manuales %d · saltados %d · errores %d",
             cuenta["descargados"], cuenta["existentes"], cuenta["manuales"],
             cuenta["saltados"], cuenta["errores"])
    _resumen_franja(pendientes)
    sin_enlaces = [l for l in licitaciones if not l.documentos]
    sin_nada = [l.expediente for l in sin_enlaces if not l.manuales()]
    con_manual = [l.expediente for l in sin_enlaces if l.manuales()]
    if con_manual:
        log.info("DESCARGA MANUAL (el feed no trae enlaces): %s", ", ".join(con_manual))
    if sin_nada:
        log.warning("SIN ENLACES EN EL FEED Y SIN DOCUMENTOS: %s", ", ".join(sin_nada))
    log.info("manifiesto: %s · estado por licitación: %s",
             config.MANIFEST_PLIEGOS, config.ESTADO_PLIEGOS)
    return 1 if cuenta["errores"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
