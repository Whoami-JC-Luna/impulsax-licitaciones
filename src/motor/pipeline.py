"""Orquestador: lanza los pasos del motor en orden con una sola orden.

    fuentes → parseo → filtrado → clasificacion → pliegos → recorte
    → extraccion → verificacion → exportacion

No duplica lógica: cada paso llama al main() del módulo, igual que
`python -m motor.<modulo>`, y se para en el primer paso que falle.

- Respeta las cachés y nunca fuerza: fuentes va en modo incremental,
  clasificación reutiliza las etiquetas previas y extracción solo llama a la
  IA si el recorte ha cambiado.
- Antes de clasificación y extracción cuenta lo que iría a la IA. Si hay algo
  nuevo, se detiene salvo con --si-ia.
- La revisión manual (revision/revision.json) no es un paso aparte: la
  aplican verificación y exportación.
- --fecha cambia config.FECHA_OBJETIVO para toda la ejecución. Los ficheros
  de datos/ no llevan fecha en el nombre: otra fecha sobrescribe los de la
  actual.

Prueba rápida:
    uv run pipeline --listar
    uv run pipeline --desde parseo --hasta filtrado      # sin red ni IA
    uv run pipeline                                      # todo, sin IA nueva
    uv run pipeline --desde clasificacion --si-ia        # permite llamar a la IA
"""

import argparse
import logging
import time
from dataclasses import dataclass
from datetime import date
from typing import Callable

from motor import (
    clasificacion, config, exportacion, extraccion, filtrado, fuentes, parseo,
    pliegos, recorte, verificacion,
)

log = logging.getLogger(__name__)


class Parada(Exception):
    """El pipeline se detiene a propósito (no es un fallo del paso)."""


# ── Comprobaciones previas de los pasos con IA (solo leen, no escriben) ─────

def _clasificacion_pendientes() -> int:
    """Candidatas sin etiqueta previa: las que clasificacion.main() mandaría a la IA."""
    if not config.CSV_CANDIDATAS.exists():
        return 0  # el propio paso avisará de que falta el filtrado
    candidatas, _ = clasificacion._leer(config.CSV_CANDIDATAS)
    previas = clasificacion.etiquetas_previas(config.CSV_CLASIFICADAS)
    return sum(f["id"] not in previas for f in candidatas)


def _extraccion_pendientes() -> int:
    """Expedientes con recorte y sin extracción válida en caché."""
    if not config.CSV_CLASIFICADAS.exists():
        return 0
    pendientes = 0
    for expediente in recorte.expedientes_resultado():
        origen = recorte.ruta_recorte(expediente)
        if not origen.exists():
            continue  # sin recorte no se extrae (extraccion lo avisa)
        sha = extraccion._sha256(origen.read_text(encoding="utf-8"))
        pendientes += not extraccion.en_cache(expediente, sha)
    return pendientes


# ── Pasos ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Paso:
    nombre: str
    descripcion: str
    ejecutar: Callable[[], int]
    red: bool = False
    pendientes_ia: Callable[[], int] | None = None


PASOS: tuple[Paso, ...] = (
    Paso("fuentes", "descarga incremental de los dos feeds de la PLACSP",
         lambda: fuentes.main(["--incremental"]), red=True),
    Paso("parseo", "licitaciones publicadas el día, sin anuladas ni plazo vencido",
         parseo.main),
    Paso("filtrado", "candidatas: CPV o palabras clave y < 70.000 € sin IVA",
         filtrado.main),
    Paso("clasificacion", "relacionadas o no; la IA solo para candidatas nuevas",
         lambda: clasificacion.main([]), pendientes_ia=_clasificacion_pendientes),
    Paso("pliegos", "descarga de los pliegos respetando el robots.txt de cada servidor",
         lambda: pliegos.main([]), red=True),
    Paso("recorte", "secciones útiles de los pliegos",
         lambda: recorte.main([])),
    Paso("extraccion", "datos de los pliegos con IA; caché por hash del recorte",
         lambda: extraccion.main([]), pendientes_ia=_extraccion_pendientes),
    Paso("verificacion", "comprobaciones sin IA, con la revisión manual aplicada",
         verificacion.main),
    Paso("exportacion", "resultados.json y CSV para el panel",
         exportacion.main),
)
NOMBRES = [p.nombre for p in PASOS]


def listar() -> None:
    for i, p in enumerate(PASOS, 1):
        marcas = ", ".join(m for m, si in (("red", p.red), ("IA", p.pendientes_ia)) if si)
        print(f"{i}. {p.nombre:<14} {p.descripcion}" + (f"  [{marcas}]" if marcas else ""))


def ejecutar(desde: str, hasta: str, si_ia: bool) -> int:
    i, j = NOMBRES.index(desde), NOMBRES.index(hasta)
    if i > j:
        log.error("--desde %s va después de --hasta %s", desde, hasta)
        return 2
    seleccion = PASOS[i:j + 1]
    log.info("pipeline · fecha %s · pasos %s", config.FECHA_OBJETIVO,
             " → ".join(p.nombre for p in seleccion))
    inicio = time.monotonic()
    for n, paso in enumerate(seleccion, 1):
        log.info("── [%d/%d] %s: %s", n, len(seleccion), paso.nombre, paso.descripcion)
        t = time.monotonic()
        try:
            if paso.pendientes_ia:
                pendientes = paso.pendientes_ia()
                if pendientes and not si_ia:
                    raise Parada(
                        f"{paso.nombre} llamaría a la IA con {pendientes} elementos nuevos. "
                        f"Para seguir: uv run pipeline --desde {paso.nombre} --si-ia"
                    )
                log.info("   %s", f"{pendientes} elementos nuevos para la IA (permitido con --si-ia)"
                         if pendientes else "nada nuevo para la IA: todo en caché")
            codigo = paso.ejecutar()
        except Parada as e:
            log.warning("── PARADO en %s: %s", paso.nombre, e)
            return 3
        except Exception:
            log.exception("── ERROR en %s: excepción no controlada; se para aquí", paso.nombre)
            return 1
        if codigo:
            log.error("── ERROR en %s (código %s): se para aquí. Revisa el log de arriba y "
                      "relanza con --desde %s", paso.nombre, codigo, paso.nombre)
            return codigo
        log.info("── %s terminado en %.1f s", paso.nombre, time.monotonic() - t)
    log.info("pipeline terminado en %.1f s", time.monotonic() - inicio)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lanza los pasos del motor en orden.")
    parser.add_argument("--fecha", type=date.fromisoformat, default=config.FECHA_OBJETIVO,
                        help=f"día objetivo AAAA-MM-DD (por defecto {config.FECHA_OBJETIVO})")
    parser.add_argument("--desde", choices=NOMBRES, default=NOMBRES[0], help="primer paso")
    parser.add_argument("--hasta", choices=NOMBRES, default=NOMBRES[-1], help="último paso")
    parser.add_argument("--si-ia", action="store_true",
                        help="permitir llamadas a la IA con elementos nuevos")
    parser.add_argument("--listar", action="store_true",
                        help="mostrar los pasos en orden sin ejecutar nada")
    args = parser.parse_args(argv)

    if args.listar:
        listar()
        return 0
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    config.FECHA_OBJETIVO = args.fecha  # los módulos la leen de config al usarla
    return ejecutar(args.desde, args.hasta, args.si_ia)


if __name__ == "__main__":
    raise SystemExit(main())
