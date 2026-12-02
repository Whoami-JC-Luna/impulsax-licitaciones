"""Extracción con IA de los 4 bloques del reto a partir del recorte de los pliegos.

Entrada: datos/pliegos/<expediente>.recorte.txt (motor.recorte).
Salida:  datos/extracciones/<expediente>.json, con una clave "_meta" (hash del
         recorte, proveedor, modelo, tokens y coste).

Caché: si la extracción ya existe y el recorte no ha cambiado (mismo SHA-256),
no se vuelve a llamar a la IA. Modelo: config.MODELO_EXTRACCION.

Prueba rápida:
    uv run python -m motor.extraccion --revisadas        # las 9 de control
    uv run python -m motor.extraccion                    # todas las del resultado
    uv run python -m motor.extraccion --expediente 1952 --forzar
"""

import argparse
import hashlib
import json
import logging
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from motor import config, ia, recorte, revision
from motor.pliegos import slug

log = logging.getLogger(__name__)

# Mismo prompt que extraer_pliego.py, adaptado a que la entrada es un recorte
# con cabeceras por documento y marcas de página, y a la corrección de errores.
PROMPT = """Eres analista de licitaciones públicas. Extrae información SOLO del texto de los pliegos
que se adjuntan. Es un RECORTE: contiene solo los fragmentos relevantes de cada documento (PCAP,
PPT, cuadro de características y anexos), separados por "[…]". Cada documento empieza con una
cabecera "=== TIPO: fichero ===" y cada fragmento con su página, p. ej. "[pág. 12]" o "[págs. 12-14]".
Pueden estar en castellano, catalán, euskera o gallego: responde siempre en castellano.

Reglas:
- No inventes ni completes con conocimiento externo. Si un dato no aparece, pon null.
- En cada bloque, "fuente" indica documento, cláusula/apartado y página de donde sale
  (p. ej. "PCAP cl. 11, pág. 7").
- Si hay un documento marcado como CORRECCIÓN DE ERRORES, prevalece sobre los pliegos: usa sus
  datos en lugar de los originales y anótalo en "observaciones".
- Importes como números (sin símbolo ni puntos de miles). Si hay lotes, detállalos en "lotes".
- PRÓRROGAS: si el pliego dice expresamente que no hay prórroga (p. ej. "Prórroga: NO", "no se
  prevé prórroga", "no s'admet pròrroga"), escribe "No" seguido de la fuente. Usa null solo si el
  pliego no dice nada sobre prórrogas.
- BAREMO: "tabla" tiene UNA FILA POR CRITERIO de adjudicación, con sus puntos y "como_se_calcula"
  (cómo se valora). Si un criterio se divide en subcriterios con puntos propios, pon UNA FILA POR
  SUBCRITERIO (indicando el criterio al que pertenece en el nombre) y NO añadas la fila del criterio
  padre: la suma de puntos de la tabla debe dar el total del baremo. No agrupes en una sola fila
  subcriterios que el pliego puntúa por separado. En la fila del precio, "como_se_calcula" debe
  incluir la fórmula EXACTA tal como aparece y el significado de cada variable.
  Añade SIEMPRE una última fila con criterio "Anormalidad / baja temeraria", puntos null y en
  "como_se_calcula" el criterio que fija el pliego para considerar una oferta anormalmente baja
  (o la norma a la que remite). Si el pliego no lo indica, escribe "No consta en el pliego".
- CIERRE: si el pliego da una fecha y hora concretas, ponlas en "fecha_hora_literal" (formato
  AAAA-MM-DD HH:MM). Si solo da una regla ("10 días hábiles desde..."), deja "fecha_hora_literal"
  en null y copia la regla en "regla", junto con la hora de fin si la indica en "hora_fin" (HH:MM),
  el número de días en "dias", el tipo ("habiles" o "naturales") en "tipo_dias" y desde cuándo se
  cuenta en "desde". No calcules la fecha: se calcula después.
- LUGAR de presentación: la plataforma o herramienta de presentación electrónica de ofertas (p. ej.
  "Herramienta de preparación y presentación de ofertas de la PLACSP", "Sobre Digital de la
  PSCP", la sede o plataforma electrónica que indique el pliego). No pongas el correo de contacto
  ni la dirección física del órgano, salvo que el pliego admita expresamente la presentación en
  papel o por correo; en ese caso, indícalo así.
- En "observaciones" anota incoherencias o posibles erratas que detectes (importes que no cuadran,
  fórmulas que no tengan sentido, fechas incoherentes).

Devuelve SOLO este JSON, sin texto adicional:
{
  "que_piden": {"resumen": "<objeto y trabajos en 3-4 líneas>", "fuente": ""},
  "cuanto_pagan": {"importe_sin_iva": null, "importe_con_iva": null, "valor_estimado": null,
                   "lotes": null, "duracion": null, "prorrogas": null, "forma_pago": null, "fuente": ""},
  "baremo": {"tabla": [{"criterio": "", "puntos": null, "como_se_calcula": ""}], "fuente": ""},
  "cierre": {"fecha_hora_literal": null, "regla": null, "dias": null, "tipo_dias": null,
             "desde": null, "hora_fin": null, "lugar": null, "requisitos_destacados": null, "fuente": ""},
  "observaciones": null
}
"""


def ruta_extraccion(expediente: str) -> Path:
    return config.DIR_EXTRACCIONES / f"{slug(expediente)}.json"


def _sha256(texto: str) -> str:
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()


def en_cache(expediente: str, sha_recorte: str) -> bool:
    destino = ruta_extraccion(expediente)
    if not destino.exists():
        return False
    try:
        meta = json.loads(destino.read_text(encoding="utf-8")).get("_meta") or {}
    except json.JSONDecodeError:
        return False
    return meta.get("sha256_recorte") == sha_recorte


def _guardar(destino: Path, datos: dict) -> None:
    temporal = destino.with_name(destino.name + ".part")
    temporal.write_text(json.dumps(datos, ensure_ascii=False, indent=2), encoding="utf-8")
    temporal.replace(destino)


def extraer(expediente: str, forzar: bool = False) -> str:
    """Extrae un expediente. Devuelve 'extraida', 'cache' o 'sin recorte'."""
    origen = recorte.ruta_recorte(expediente)
    if not origen.exists():
        log.warning("%s: no hay recorte (%s); lanza antes motor.recorte", expediente, origen.name)
        return "sin recorte"
    texto = origen.read_text(encoding="utf-8")
    sha = _sha256(texto)
    if not forzar and en_cache(expediente, sha):
        log.info("%s: en caché (el recorte no ha cambiado), no se llama a la IA", expediente)
        return "cache"

    antes = (ia.consumo.tokens_entrada, ia.consumo.tokens_salida, ia.consumo.coste_usd)
    resultado = ia.extraer_objeto(ia.llamar(PROMPT + "\n\n" + texto, config.MODELO_EXTRACCION,
                                                  tarea=f"extraccion:{expediente}"))
    entrada = ia.consumo.tokens_entrada - antes[0]
    salida = ia.consumo.tokens_salida - antes[1]
    coste: Decimal = ia.consumo.coste_usd - antes[2]

    resultado["_meta"] = {
        "expediente": expediente,
        "sha256_recorte": sha,
        # Versión del prompt, para saber con cuál se hizo cada extracción. La
        # caché depende solo del recorte: un cambio de prompt se aplica con --forzar.
        "sha256_prompt": _sha256(PROMPT)[:12],
        "palabras_recorte": len(texto.split()),
        "proveedor": config.IA_PROVEEDOR,
        "modelo": config.MODELO_EXTRACCION,
        "fecha": datetime.now(config.ZONA_HORARIA).isoformat(timespec="seconds"),
        "tokens_entrada": entrada,
        "tokens_salida": salida,
        "coste_usd": str(coste),
    }
    _guardar(ruta_extraccion(expediente), resultado)
    log.info("%s: extraída · %d tokens de entrada, %d de salida, %.4f $",
             expediente, entrada, salida, coste)
    return "extraida"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extrae con IA los 4 bloques de los pliegos.")
    grupo = parser.add_mutually_exclusive_group()
    grupo.add_argument("--revisadas", action="store_true",
                       help="solo los expedientes de revision/revision.json (control)")
    grupo.add_argument("--expediente", action="append", help="solo este expediente (repetible)")
    parser.add_argument("--forzar", action="store_true", help="ignorar la caché")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    config.asegurar_directorios()

    if args.revisadas:
        expedientes = list(revision.cargar())
    else:
        expedientes = args.expediente or recorte.expedientes_resultado()
    log.info("extracción de %d expedientes con %s (%s)", len(expedientes),
             config.IA_PROVEEDOR, config.MODELO_EXTRACCION or "modelo por defecto")

    estados: dict[str, int] = {}
    errores = 0
    for expediente in expedientes:
        try:
            estado = extraer(expediente, forzar=args.forzar)
        except ia.ErrorIA as e:
            log.error("%s: extracción fallida: %s", expediente, e)
            estado, errores = "error", errores + 1
        estados[estado] = estados.get(estado, 0) + 1
    log.info("resultado: %s", estados)
    ia.resumen()
    return 1 if errores else 0


if __name__ == "__main__":
    raise SystemExit(main())
