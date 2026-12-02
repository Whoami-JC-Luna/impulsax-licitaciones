"""Criterio de clasificación (congelado) y proveedores de IA intercambiables.

El proveedor se elige con PROVEEDOR en el .env (ver config):
- claude: CLI `claude -p`, con el prompt por stdin. Se usa para desarrollar.
- openai: SDK oficial. Es el de la web publicada.

El modelo lo decide quien llama, según la tarea (config.MODELO_CLASIFICACION,
config.MODELO_EXTRACCION).

Cada llamada registra tokens y coste; resumen() da el total de la ejecución.
"""

import csv
import json
import logging
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from motor import config

log = logging.getLogger(__name__)

# --- Criterio (congelado: no tocar sin volver a validar contra la referencia) ---
CRITERIO = """Eres analista de licitaciones públicas para una agencia que DESARROLLA webs, aplicaciones,
software a medida, plataformas SaaS y soluciones de inteligencia artificial, y que también presta
mantenimiento, soporte e implantación de software.

Clasifica cada licitación en una de estas etiquetas:
- "si": el objeto es desarrollar, implantar, mantener, dar soporte o evolucionar software, webs,
  aplicaciones o plataformas (incluido SaaS y asistencia técnica informática centrada en software), o IA.
- "dudosa": relacionada con software pero no es trabajo de una agencia de desarrollo: compra o
  renovación de licencias/suscripciones de productos de terceros sin desarrollo ni implantación,
  o servicios digitales adyacentes (p. ej. comunicación digital, servicios documentales).
- "no": hardware, telecomunicaciones/conectividad, obras, suministros físicos, eventos, formación,
  u otros temas ajenos al software aunque el CPV o una palabra del título lo sugieran.
"""

PROVEEDORES = ("claude", "openai")


class ErrorIA(Exception):
    """Fallo controlado al llamar a la IA o al interpretar su respuesta."""


@dataclass
class Consumo:
    """Acumulado de la ejecución."""
    llamadas: int = 0
    tokens_entrada: int = 0
    tokens_salida: int = 0
    coste_usd: Decimal = Decimal(0)
    coste_desconocido: bool = False  # alguna llamada sin precio conocido

    def sumar(self, entrada: int, salida: int, coste: Decimal | None) -> None:
        self.llamadas += 1
        self.tokens_entrada += entrada
        self.tokens_salida += salida
        if coste is None:
            self.coste_desconocido = True
        else:
            self.coste_usd += coste


consumo = Consumo()
_tarea = ""  # la fija llamar() para el registro acumulado

COLUMNAS_CONSUMO = ["fecha", "proveedor", "modelo", "tarea", "llamadas",
                    "tokens_entrada", "tokens_salida", "coste_usd", "nota"]


def _apuntar(modelo: str | None, entrada: int, salida: int, coste: Decimal | None) -> None:
    """Añade la llamada al registro acumulado (datos/consumo_ia.csv)."""
    ruta = config.CSV_CONSUMO_IA
    nuevo = not ruta.exists()
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with ruta.open("a", encoding="utf-8", newline="") as fh:
        escritor = csv.DictWriter(fh, fieldnames=COLUMNAS_CONSUMO)
        if nuevo:
            escritor.writeheader()
        escritor.writerow({
            "fecha": datetime.now(config.ZONA_HORARIA).isoformat(timespec="seconds"),
            "proveedor": config.IA_PROVEEDOR, "modelo": modelo or "", "tarea": _tarea,
            "llamadas": 1, "tokens_entrada": entrada, "tokens_salida": salida,
            "coste_usd": "" if coste is None else str(coste), "nota": "",
        })


def _registrar(modelo: str | None, entrada: int, salida: int, coste: Decimal | None,
               segundos: float | None = None) -> None:
    consumo.sumar(entrada, salida, coste)
    _apuntar(modelo, entrada, salida, coste)
    log.info(
        "llamada %d a %s%s: %d tokens de entrada, %d de salida, coste %s%s",
        consumo.llamadas, config.IA_PROVEEDOR, f" ({modelo})" if modelo else "",
        entrada, salida,
        f"{coste:.4f} $" if coste is not None else "desconocido (modelo sin precio en config)",
        f", {segundos:.0f} s" if segundos is not None else "",
    )


# --- Proveedores ----------------------------------------------------------------


def _claude(prompt: str, modelo: str | None) -> str:
    # El prompt va por stdin: un pliego entero supera el límite de tamaño de
    # un argumento (128 KB en Linux).
    cmd = ["claude", "-p", "--output-format", "json"]
    if modelo:
        cmd += ["--model", modelo]
    try:
        # Se lanza desde una carpeta neutra para que el CLI no cargue el
        # contexto del proyecto (CLAUDE.md, memoria): solo cuenta el prompt.
        proc = subprocess.run(
            cmd, input=prompt, capture_output=True, text=True,
            timeout=config.TIMEOUT_IA, check=True, cwd=tempfile.gettempdir(),
        )
    except FileNotFoundError as e:
        raise ErrorIA("no se encuentra el comando 'claude' en el PATH") from e
    except subprocess.TimeoutExpired as e:
        raise ErrorIA(f"claude -p no respondió en {config.TIMEOUT_IA} s") from e
    except subprocess.CalledProcessError as e:
        detalle = (e.stderr or e.stdout or "").strip()[:500]
        raise ErrorIA(f"claude -p terminó con código {e.returncode}: {detalle}") from e

    try:
        datos = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise ErrorIA(f"claude -p no devolvió JSON: {proc.stdout[:300]!r}") from e
    if datos.get("is_error"):
        raise ErrorIA(f"claude -p devolvió un error: {str(datos.get('result'))[:500]}")

    uso = datos.get("usage") or {}
    entrada = sum(
        uso.get(k) or 0
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    # total_cost_usd es el coste equivalente en API; con suscripción se
    # descuenta de la cuota, no se cobra aparte.
    coste = datos.get("total_cost_usd")
    duracion = datos.get("duration_ms")
    _registrar(
        modelo, entrada, uso.get("output_tokens") or 0,
        Decimal(str(coste)) if coste is not None else None,
        duracion / 1000 if duracion else None,
    )
    return datos.get("result") or ""


def _openai(prompt: str, modelo: str | None) -> str:
    import openai  # solo hace falta con este proveedor

    if not modelo:
        raise ErrorIA("falta el modelo de OpenAI para esta tarea en el .env "
                      "(OPENAI_MODEL_CLASIFICACION / OPENAI_MODEL_EXTRACCION)")
    try:
        cliente = openai.OpenAI(timeout=config.TIMEOUT_IA)  # lee OPENAI_API_KEY del entorno
        resp = cliente.chat.completions.create(
            model=modelo,
            messages=[{"role": "user", "content": prompt}],
        )
    except openai.APITimeoutError as e:
        raise ErrorIA(f"OpenAI no respondió en {config.TIMEOUT_IA} s") from e
    except openai.APIStatusError as e:
        raise ErrorIA(f"OpenAI respondió HTTP {e.status_code}: {e.message}") from e
    except openai.APIConnectionError as e:
        raise ErrorIA(f"no se pudo conectar con OpenAI: {e}") from e
    except openai.OpenAIError as e:  # p. ej. falta OPENAI_API_KEY
        raise ErrorIA(f"error de OpenAI: {e}") from e

    entrada = resp.usage.prompt_tokens if resp.usage else 0
    salida = resp.usage.completion_tokens if resp.usage else 0
    precios = config.PRECIOS_OPENAI_USD_POR_MILLON.get(modelo)
    coste = (
        (Decimal(entrada) * precios[0] + Decimal(salida) * precios[1]) / Decimal(1_000_000)
        if precios else None
    )
    _registrar(modelo, entrada, salida, coste)
    return resp.choices[0].message.content or ""


def llamar(prompt: str, modelo: str | None, tarea: str = "") -> str:
    """Envía el prompt al proveedor configurado, con el modelo de la tarea.

    tarea (p. ej. "clasificacion", "extraccion:1952") queda en el registro
    acumulado de consumo.
    """
    global _tarea
    _tarea = tarea
    if config.IA_PROVEEDOR == "claude":
        return _claude(prompt, modelo)
    if config.IA_PROVEEDOR == "openai":
        return _openai(prompt, modelo)
    raise ErrorIA(
        f"PROVEEDOR desconocido: {config.IA_PROVEEDOR!r} (válidos: {', '.join(PROVEEDORES)})"
    )


# --- Respuesta ------------------------------------------------------------------


def extraer_json(texto: str) -> list:
    """Extrae el array JSON de la respuesta (por si viene envuelto en ```json ... ```)."""
    m = re.search(r"\[.*\]", texto, re.S)
    if not m:
        raise ErrorIA(f"la respuesta no contiene un array JSON: {texto[:300]!r}")
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise ErrorIA(f"el array JSON de la respuesta no es válido: {e}") from e


def extraer_objeto(texto: str) -> dict:
    """Extrae el objeto JSON de la respuesta."""
    m = re.search(r"\{.*\}", texto, re.S)
    if not m:
        raise ErrorIA(f"la respuesta no contiene un objeto JSON: {texto[:300]!r}")
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise ErrorIA(f"el objeto JSON de la respuesta no es válido: {e}") from e


def resumen() -> None:
    """Registra el consumo total de la ejecución."""
    if not consumo.llamadas:
        log.info("IA: ninguna llamada en esta ejecución")
        return
    coste = f"{consumo.coste_usd:.4f} $"
    if consumo.coste_desconocido:
        coste += " (incompleto: hay llamadas sin precio)"
    nota = " (coste equivalente en API; con suscripción se descuenta de la cuota)" \
        if config.IA_PROVEEDOR == "claude" else ""
    log.info(
        "IA %s: %d llamadas, %d tokens de entrada, %d de salida, coste %s%s",
        config.IA_PROVEEDOR, consumo.llamadas, consumo.tokens_entrada,
        consumo.tokens_salida, coste, nota,
    )
