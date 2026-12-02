"""Descarga de los feeds Atom de la PLACSP.

Los feeds están paginados hacia atrás en el tiempo: la primera página es la
más reciente y el enlace rel="next" lleva a la anterior. Las entradas van
ordenadas por <updated> (última modificación), no por fecha de publicación,
así que hay que bajar también los días posteriores a la fecha objetivo.

Dos modos:
- Carga inicial: baja páginas hasta pasar el día anterior a la fecha objetivo.
- Incremental: baja solo lo nuevo, hasta llegar a la entrada más reciente que
  ya está guardada (el <updated> máximo de todos los ficheros de la carpeta).
  Se prefiere solapar a perder entradas: la página del corte se guarda entera
  y el parseo deduplica luego por atom:id.

Prueba rápida:
    uv run python -m motor.fuentes                 # carga inicial, ambos feeds
    uv run python -m motor.fuentes --incremental   # solo lo nuevo
    uv run python -m motor.fuentes --feed agregadas --incremental
"""

import argparse
import http.client
import io
import logging
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import BinaryIO

from motor import config

log = logging.getLogger(__name__)

# Nombre del feed -> (URL de la primera página, carpeta donde se guardan).
FEEDS: dict[str, tuple[str, Path]] = {
    "paginas": (config.FEED_PERFILES, config.DIR_FEEDS_PAGINAS),
    "agregadas": (config.FEED_AGREGADAS, config.DIR_FEEDS_AGREGADAS),
}

_ATOM = "{http://www.w3.org/2005/Atom}"
_TOMBSTONES = "{http://purl.org/atompub/tombstones/1.0}"
_TAM_BLOQUE = 64 * 1024


class ErrorDescarga(Exception):
    """Fallo controlado al descargar o validar una página del feed."""


# --- Lectura de páginas ---------------------------------------------------------


def fecha_atom(texto: str) -> datetime:
    """Convierte un timestamp Atom (ISO 8601 con zona) en datetime con zona."""
    valor = datetime.fromisoformat(texto.strip())
    if valor.tzinfo is None:  # no debería pasar, pero no mezclamos naive y aware
        valor = valor.replace(tzinfo=config.ZONA_HORARIA)
    return valor


def _analizar(origen: Path | BinaryIO) -> tuple[list[datetime], str | None]:
    """Devuelve las fechas de las entradas de una página y el enlace rel="next".

    Cuenta tanto las entradas normales (<updated>) como las anuladas
    (<at:deleted-entry when="...">), porque también ocupan su sitio en el
    orden temporal del feed. Usa iterparse y libera cada entrada al leerla
    para no cargar en memoria el árbol entero (las páginas pesan 10-20 MB).
    """
    fechas: list[datetime] = []
    siguiente: str | None = None
    for _, elem in ET.iterparse(origen, events=("end",)):
        if elem.tag == f"{_ATOM}entry":
            updated = elem.findtext(f"{_ATOM}updated")
            if updated:
                fechas.append(fecha_atom(updated))
            elem.clear()
        elif elem.tag == f"{_TOMBSTONES}deleted-entry":
            if when := elem.get("when"):
                fechas.append(fecha_atom(when))
            elem.clear()
        elif elem.tag == f"{_ATOM}link" and elem.get("rel") == "next":
            siguiente = elem.get("href")
    return fechas, siguiente


def _ficheros(directorio: Path) -> list[Path]:
    return sorted(directorio.glob("*.atom"))


def ultima_actualizacion(directorio: Path) -> datetime | None:
    """El <updated> más reciente entre todas las páginas guardadas en la carpeta."""
    maximo: datetime | None = None
    for fichero in _ficheros(directorio):
        try:
            fechas, _ = _analizar(fichero)
        except ET.ParseError as e:
            raise ErrorDescarga(f"{fichero} no es un XML válido: {e}") from e
        if fechas and (maximo is None or max(fechas) > maximo):
            maximo = max(fechas)
    return maximo


# --- Red --------------------------------------------------------------------------


def bajar(url: str, accept: str = "application/atom+xml") -> bytes:
    """Descarga una URL por bloques, identificándose con el User-Agent de config.

    Lanza ErrorDescarga si algo va mal (HTTP distinto de 200, timeout, sin
    conexión o descarga cortada).
    """
    peticion = urllib.request.Request(
        url, headers={"User-Agent": config.USER_AGENT, "Accept": accept},
    )
    try:
        with urllib.request.urlopen(peticion, timeout=config.TIMEOUT_PETICION) as resp:
            if resp.status != 200:
                raise ErrorDescarga(f"respuesta HTTP {resp.status} {resp.reason} en {url}")
            datos = bytearray()
            while bloque := resp.read(_TAM_BLOQUE):
                datos += bloque
    except urllib.error.HTTPError as e:
        raise ErrorDescarga(f"respuesta HTTP {e.code} {e.reason} en {url}") from e
    except TimeoutError as e:
        raise ErrorDescarga(
            f"sin respuesta en {config.TIMEOUT_PETICION} s descargando {url}"
        ) from e
    except urllib.error.URLError as e:
        raise ErrorDescarga(f"no se pudo conectar con {url}: {e.reason}") from e
    except http.client.IncompleteRead as e:
        raise ErrorDescarga(
            f"descarga cortada en {url}: llegaron {len(e.partial)} bytes"
        ) from e
    return bytes(datos)


def _guardar(destino: Path, contenido: bytes) -> None:
    """Escritura atómica: un corte a mitad no deja una página a medias en la
    carpeta (y por tanto no contamina el cálculo del corte incremental)."""
    temporal = destino.with_name(destino.name + ".part")
    temporal.write_bytes(contenido)
    temporal.replace(destino)


# --- Descarga ---------------------------------------------------------------------


def _paginas(url: str | None) -> Iterator[tuple[bytes, list[datetime], str | None]]:
    """Recorre el feed hacia atrás, con pausa entre páginas."""
    primera = True
    while url:
        if not primera:
            time.sleep(config.PAUSA_ENTRE_PETICIONES)
        primera = False
        contenido = bajar(url)
        try:
            fechas, url = _analizar(io.BytesIO(contenido))
        except ET.ParseError as e:
            raise ErrorDescarga(f"la página descargada no es un XML válido: {e}") from e
        yield contenido, fechas, url


def descargar(feed: str, incremental: bool = False, fecha: date | None = None) -> list[Path]:
    """Descarga un feed de la PLACSP y devuelve las páginas guardadas.

    feed: "paginas" (perfiles alojados en la PLACSP) o "agregadas".
    incremental: si es True, baja solo lo posterior a lo que ya hay guardado.
    fecha: fecha objetivo para la carga inicial (por defecto, la de config).
    """
    if feed not in FEEDS:
        raise ValueError(f"feed desconocido: {feed!r} (válidos: {', '.join(FEEDS)})")
    url, directorio = FEEDS[feed]
    previas = _ficheros(directorio)

    if incremental:
        corte = ultima_actualizacion(directorio)
        if corte is None:
            raise ErrorDescarga(
                f"no hay descargas previas en {directorio}: lanza primero la carga inicial"
            )
        prefijo = "inc_" + datetime.now(config.ZONA_HORARIA).strftime("%Y%m%d_%H%M") + "_"
        if any(p.name.startswith(prefijo) for p in previas):
            raise ErrorDescarga(
                f"ya existen ficheros {prefijo}*.atom en {directorio}; espera un minuto"
            )
        log.info("[%s] incremental: bajando hasta %s", feed, corte.isoformat(timespec="minutes"))

        def cubierto(fechas: list[datetime]) -> bool:
            return min(fechas) <= corte

    else:
        if previas:
            raise ErrorDescarga(
                f"{directorio} ya tiene {len(previas)} páginas; la carga inicial no "
                "sobrescribe: usa --incremental o vacía la carpeta"
            )
        dia_anterior = (fecha or config.FECHA_OBJETIVO) - timedelta(days=1)
        prefijo = ""
        log.info("[%s] carga inicial: bajando hasta pasar el %s", feed, dia_anterior)

        def cubierto(fechas: list[datetime]) -> bool:
            return min(fechas).astimezone(config.ZONA_HORARIA).date() < dia_anterior

    guardadas: list[Path] = []
    for n, (contenido, fechas, siguiente) in enumerate(_paginas(url), start=1):
        # Una página sin ninguna entrada posterior al corte solo duplica lo
        # guardado (p. ej. si la PLACSP no ha regenerado el feed): no se guarda.
        # Si trae aunque sea una nueva, se guarda entera (solapar > perder).
        if incremental and fechas and max(fechas) <= corte:
            log.info("[%s] sin novedades desde %s", feed, corte.isoformat(timespec="minutes"))
            return guardadas
        destino = directorio / f"{prefijo}{n:02d}.atom"
        _guardar(destino, contenido)
        guardadas.append(destino)

        if not fechas:
            log.warning("[%s] página %d sin entradas (%s)", feed, n, destino.name)
            continue
        nuevas = f", {sum(f > corte for f in fechas)} nuevas" if incremental else ""
        log.info(
            "[%s] página %d: %.1f MB, %d entradas%s, %s -> %s",
            feed, n, len(contenido) / 1_048_576, len(fechas), nuevas,
            min(fechas).isoformat(timespec="minutes"),
            max(fechas).isoformat(timespec="minutes"),
        )
        if cubierto(fechas):
            log.info("[%s] corte alcanzado: %d páginas guardadas", feed, len(guardadas))
            return guardadas
        if not siguiente:
            break

    log.warning(
        "[%s] el feed no tiene más páginas y no se ha llegado al corte: "
        "puede faltar historia (%d páginas guardadas)", feed, len(guardadas),
    )
    return guardadas


# --- Prueba desde línea de comandos -----------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Descarga los feeds Atom de la PLACSP.")
    parser.add_argument(
        "--feed", choices=[*FEEDS, "todos"], default="todos",
        help="feed a descargar (por defecto, los dos)",
    )
    parser.add_argument(
        "--incremental", action="store_true",
        help="bajar solo lo nuevo desde la última descarga",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    config.asegurar_directorios()

    feeds = list(FEEDS) if args.feed == "todos" else [args.feed]
    codigo = 0
    for i, feed in enumerate(feeds):
        if i:  # los dos feeds están en el mismo servidor
            time.sleep(config.PAUSA_ENTRE_PETICIONES)
        try:
            descargar(feed, incremental=args.incremental)
        except ErrorDescarga as e:
            log.error("[%s] %s", feed, e)
            codigo = 1
    return codigo


if __name__ == "__main__":
    raise SystemExit(main())
