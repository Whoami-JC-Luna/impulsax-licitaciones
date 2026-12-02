"""Revisión humana de las extracciones (revision/revision.json).

Cada expediente puede tener:
- "cambios": sobrescriben campos del JSON extraído. La clave es una ruta con
  puntos ("cuanto_pagan.prorrogas", "cierre.lugar"), con casos especiales:
    "baremo.anormalidad"   -> como_se_calcula de la fila de anormalidad
    "baremo.criterio:<X>"  -> como_se_calcula del criterio que empieza por <X>
    "baremo.quitar:<X>"    -> quita las filas cuyo criterio empieza por <X>
                              (p. ej. una fila padre contada junto a sus subcriterios)
    "cierre.fecha_anuncio" -> true: el cierre es la fecha del anuncio (feed)
- "avisos": se muestran en el panel. Un aviso con "campo" (p. ej.
  "cuanto_pagan.importe_sin_iva") deja anotada una discrepancia de ese campo:
  la verificación ya no la marca.
- "cifras_confirmadas": cifras comprobadas a mano en el pliego aunque no estén
  escritas en número (p. ej. solo en letras); la verificación no las marca.
- "estado": revisado (revisión completa) | checks (solo correcciones puntuales).
"""

import copy
import json
import logging

from motor import config

log = logging.getLogger(__name__)


def cargar() -> dict[str, dict]:
    """expediente -> revisión (sin la clave _info). Vacío si no hay fichero."""
    if not config.JSON_REVISION.exists():
        return {}
    datos = json.loads(config.JSON_REVISION.read_text(encoding="utf-8"))
    return {k: v for k, v in datos.items() if not k.startswith("_")}


def _fila_anormalidad(tabla: list[dict]) -> dict | None:
    for fila in tabla:
        if "anormal" in (fila.get("criterio") or "").lower():
            return fila
    return None


def aplicar(extraccion: dict, cambios: dict[str, object]) -> dict:
    """Copia de la extracción con los cambios de la revisión aplicados."""
    resultado = copy.deepcopy(extraccion)
    tabla = (resultado.get("baremo") or {}).get("tabla") or []
    for ruta, valor in cambios.items():
        if ruta == "baremo.anormalidad":
            fila = _fila_anormalidad(tabla)
            if fila is None:
                fila = {"criterio": "Anormalidad / baja temeraria", "puntos": None}
                tabla.append(fila)
            fila["como_se_calcula"] = valor
            continue
        if ruta.startswith("baremo.quitar:"):
            prefijo = ruta.split(":", 1)[1]
            quitar = [f for f in tabla if (f.get("criterio") or "").startswith(prefijo)]
            if not quitar:
                log.warning("revisión: no hay criterio que empiece por %r para quitar", prefijo)
            for fila in quitar:
                tabla.remove(fila)
            continue
        if ruta.startswith("baremo.criterio:"):
            prefijo = ruta.split(":", 1)[1]
            filas = [f for f in tabla if (f.get("criterio") or "").startswith(prefijo)]
            if not filas:
                log.warning("revisión: no hay criterio que empiece por %r", prefijo)
            for fila in filas:
                fila["como_se_calcula"] = valor
            continue
        nodo = resultado
        *camino, ultimo = ruta.split(".")
        for parte in camino:
            nodo = nodo.setdefault(parte, {})
        nodo[ultimo] = valor
    return resultado
