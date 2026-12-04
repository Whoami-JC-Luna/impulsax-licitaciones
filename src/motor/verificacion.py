"""Verificación sin IA de las extracciones y cálculo de la fecha de cierre.

Une verificar.py, checks.py y calcular_cierre.py. Para cada licitación del
resultado toma los datos finales:
  - revisadas (revision.json con estado "revisado" y JSON antiguo en
    datos/pliegos/): el JSON antiguo con los cambios de la revisión;
  - el resto: datos/extracciones/<expediente>.json (con cambios, si los hay).
y comprueba:
  1. importes frente al feed (sin IVA, con IVA, valor estimado) y que el IVA cuadre;
  2. baremo: que la suma dé 100 y que cada criterio tenga puntos;
  3. lugar de presentación sin direcciones físicas ni correos;
  4. campos vacíos y fila de anormalidad;
  5. prórroga "No consta" (¿no hay o no lo dice?) frente a "No";
  6. meses que no cuadran con los años ("4 años (216 meses)");
  7. cifras de la extracción que no aparecen en el texto de los pliegos;
  8. cierre: fecha literal, regla calculada (contrastada con el feed) o, si el
     pliego remite al anuncio, la fecha del feed con su etiqueta.

Guarda el resultado en datos/verificacion.json (para el panel) y muestra solo
lo que marca.

    uv run python -m motor.verificacion
"""

import csv
import json
import logging
import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from motor import config, extraccion, recorte, revision
from motor.pliegos import slug

log = logging.getLogger(__name__)

ETIQUETA_ANUNCIO = "Fecha del anuncio (el pliego remite a él)"
OBLIGATORIOS = [
    "que_piden.resumen", "cuanto_pagan.importe_sin_iva", "cuanto_pagan.importe_con_iva",
    "cuanto_pagan.duracion", "cuanto_pagan.forma_pago", "cierre.lugar",
]
TIPOS_IVA = (Decimal("1.21"), Decimal("1.10"), Decimal("1.04"), Decimal("1"))
RE_ANORMAL = re.compile(r"anormal|temerari|desproporcion", re.I)
RE_DIRECCION = re.compile(
    r"\b(c/|calle|avda\.?|avenida|plaza|pza\.?|paseo|carrer|rúa|kalea|pol[ií]gono)\s|\b\d{5}\b|@",
    re.I,
)
RE_NO_CONSTA = re.compile(r"no consta|no se indica|no se especifica|no se menciona|no figura", re.I)
RE_ANOS_MESES = re.compile(r"(\d+)\s*años?\s*\(?\s*(\d+)\s*meses", re.I)
# Primero el formato inglés con miles y decimales ("29,040.00"); luego el español.
RE_NUM = re.compile(r"\d{1,3}(?:,\d{3})+\.\d+|\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d+,\d+|\d+\.\d+|\d+")

# Festivos nacionales del periodo. El 7/12 es el posible traslado de la
# Constitución (6/12 en domingo): depende de cada comunidad, así que se prueba
# con y sin él y se elige la variante que cuadra con el anuncio.
NACIONALES = {date(2026, 12, 8), date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 6)}
VARIANTES = {"nacionales": NACIONALES, "nacionales + 7/12 (traslado)": NACIONALES | {date(2026, 12, 7)}}


def _dec(valor) -> Decimal | None:
    if valor in (None, ""):
        return None
    try:
        return Decimal(str(valor))
    except InvalidOperation:
        return None


def _mostrar(n: Decimal) -> str:
    """Número sin notación científica ni ceros decimales sobrantes (29040, 10188.81)."""
    texto = f"{n.normalize():f}"
    return texto.rstrip("0").rstrip(".") if "." in texto else texto


def _valor(j: dict, ruta: str):
    for k in ruta.split("."):
        j = j.get(k) if isinstance(j, dict) else None
    return j


def _numero(token: str) -> Decimal:
    if "," in token and "." in token and token.rfind(".") > token.rfind(","):
        return Decimal(token.replace(",", ""))  # formato inglés: 29,040.00
    if "," in token:
        return Decimal(token.replace(".", "").replace(",", "."))
    if re.fullmatch(r"\d{1,3}(\.\d{3})+", token):
        return Decimal(token.replace(".", ""))
    return Decimal(token)


def _numeros(x) -> list[Decimal]:
    """Cifras de un valor del JSON (sin el campo fuente)."""
    if isinstance(x, bool) or x is None:
        return []
    if isinstance(x, (int, float)):
        return [Decimal(str(x))]
    if isinstance(x, str):
        return [_numero(t) for t in RE_NUM.findall(x)]
    if isinstance(x, list):
        return [n for e in x for n in _numeros(e)]
    if isinstance(x, dict):
        return [n for k, v in x.items() if k != "fuente" for n in _numeros(v)]
    return []


# --- Datos de entrada -----------------------------------------------------------


def datos_finales(expediente: str, revisiones: dict) -> tuple[dict | None, str]:
    """(JSON final, origen) de una licitación."""
    rev = revisiones.get(expediente) or {}
    antiguo = config.DIR_PLIEGOS / f"{slug(expediente)}.json"
    if rev.get("estado") == "revisado" and antiguo.exists():
        j, origen = json.loads(antiguo.read_text(encoding="utf-8")), "revisado"
    else:
        ruta = extraccion.ruta_extraccion(expediente)
        if not ruta.exists():
            return None, "sin extracción"
        j, origen = json.loads(ruta.read_text(encoding="utf-8")), "extracción IA"
    return revision.aplicar(j, rev.get("cambios") or {}), origen


def texto_pliegos(expediente: str) -> str:
    partes = []
    for d in recorte.documentos_expediente(expediente):
        lector = recorte.LECTORES.get(d.ruta.suffix.lower())
        if lector and d.ruta.exists():
            try:
                partes.append(lector(d.ruta).texto)
            except Exception:  # documento ilegible: ya lo avisa el recorte
                pass
    return "\n".join(partes)


# --- Cierre ---------------------------------------------------------------------


def _habil(d: date, festivos: set[date]) -> bool:
    return d.weekday() < 5 and d not in festivos


def _calcular(desde: date, dias: int, tipo: str, festivos: set[date]) -> date:
    """Cuenta desde el día siguiente. Hábiles: sin fines de semana ni festivos.
    Naturales: si el último día es inhábil, pasa al primer hábil siguiente."""
    d, n = desde, 0
    while n < dias:
        d += timedelta(days=1)
        if tipo == "naturales" or _habil(d, festivos):
            n += 1
    while tipo == "naturales" and not _habil(d, festivos):
        d += timedelta(days=1)
    return d


def calcular_cierre(c: dict, fila: dict) -> dict:
    """fecha_hora_exacta, calculo, verificacion y etiqueta del cierre."""
    feed = (fila.get("cierre") or "")[:16]  # "AAAA-MM-DD HH:MM" del anuncio
    hora = c.get("hora_fin") or (feed[11:16] if len(feed) >= 16 else None)
    regla = (c.get("regla") or "").lower()

    if c.get("fecha_anuncio") and feed:
        # Revisado: manda el anuncio. Se deja la nota de lo que daría el
        # pliego, sin explicar el motivo de la diferencia.
        def dm(d: date) -> str:
            return f"{d.day}/{d.month}"

        anuncio = date.fromisoformat(feed[:10])
        segun_anuncio = f"Según el anuncio, el {dm(anuncio)} a las {feed[11:16]}, que es la que se usa."
        if c.get("dias") and c.get("tipo_dias") in ("habiles", "naturales"):
            # Lo que daría la regla del pliego desde cada publicación del feed
            # (festivos nacionales), para que se vea por qué no coincide.
            regla_txt = f"{c['dias']} días {c['tipo_dias'].replace('habiles', 'hábiles')} desde la publicación"
            dia = config.FECHA_OBJETIVO

            def fin(desde: date) -> str:
                return dm(_calcular(desde, int(c["dias"]), c["tipo_dias"], NACIONALES))

            if fila.get("republicada") == "True" and fila.get("primera_publicacion"):
                primera = date.fromisoformat(fila["primera_publicacion"])
                nota = (f"Según el pliego, {regla_txt}: el {fin(primera)} contando desde la primera "
                        f"({dm(primera)}) o el {fin(dia)} desde la republicación ({dm(dia)}). {segun_anuncio}")
            else:
                nota = f"Según el pliego, {regla_txt} ({dm(dia)}): el {fin(dia)}. {segun_anuncio}"
        else:
            sin_marca = {k: v for k, v in c.items() if k != "fecha_anuncio"}
            sin_marca["hora_fin"] = hora  # si el pliego no da hora, la del anuncio
            segun_pliego = calcular_cierre(sin_marca, {**fila, "cierre": ""})["fecha_hora_exacta"]
            nota = f"Según el pliego, {segun_pliego}. {segun_anuncio}" if segun_pliego else segun_anuncio
        return {"fecha_hora_exacta": feed, "calculo": nota, "etiqueta": "Fecha del anuncio",
                "verificacion": "Revisado: se usa la fecha del anuncio."}
    if c.get("fecha_hora_literal"):
        exacta, calculo, etiqueta = c["fecha_hora_literal"][:16], "Fecha y hora literales del pliego.", "Fecha del pliego"
    elif c.get("dias") and c.get("tipo_dias") in ("habiles", "naturales"):
        bases = {f"publicación del {config.FECHA_OBJETIVO:%d/%m/%Y}": config.FECHA_OBJETIVO}
        if fila.get("republicada") == "True" and fila.get("primera_publicacion"):
            bases[f"primera publicación ({fila['primera_publicacion']})"] = date.fromisoformat(fila["primera_publicacion"])
        opciones = [
            (f"{_calcular(b, int(c['dias']), c['tipo_dias'], fest).isoformat()} {hora or '??:??'}", nb, nv)
            for nb, b in bases.items() for nv, fest in VARIANTES.items()
        ]
        elegida = next((o for o in opciones if o[0] == feed), opciones[0])
        exacta = elegida[0]
        calculo = (f"{c['dias']} días {c['tipo_dias'].replace('habiles', 'hábiles')} desde el día "
                   f"siguiente a la {elegida[1]}, festivos: {elegida[2]} → ")
        if not c.get("hora_fin") and feed and hora:
            # el pliego no da hora: la fecha es de su regla y la hora, del anuncio
            calculo += f"{exacta[:10]}. La hora ({hora}) es la del anuncio: el pliego no la da."
        else:
            calculo += f"{exacta}."
        etiqueta = "Calculada con la regla del pliego"
    elif feed:
        # El pliego no da fecha ni regla calculable: remite al anuncio.
        exacta, calculo, etiqueta = feed, f"El pliego remite al anuncio{': ' + regla if regla else ''}.", ETIQUETA_ANUNCIO
        return {"fecha_hora_exacta": exacta, "calculo": calculo, "etiqueta": etiqueta,
                "verificacion": "Tomada del anuncio."}
    else:
        return {"fecha_hora_exacta": None, "calculo": "El pliego no da fecha ni regla y el anuncio no trae fecha.",
                "etiqueta": "Sin fecha", "verificacion": "REVISAR: sin fecha de cierre."}

    if not feed:
        verificacion = "El anuncio no trae fecha para contrastar."
    elif exacta == feed:
        verificacion = "Coincide con el anuncio."
    else:
        verificacion = (f"REVISAR: no coincide con el anuncio ({feed}). Posible festivo "
                        "autonómico/local o ampliación de plazo.")
    return {"fecha_hora_exacta": exacta, "calculo": calculo, "etiqueta": etiqueta, "verificacion": verificacion}


# --- Comprobaciones ---------------------------------------------------------------


def comprobar(j: dict, fila: dict, texto: str, rev: dict | None = None) -> list[str]:
    """Avisos de una licitación. Lo que la revisión humana ya ha fijado (cambios,
    discrepancias anotadas, cifras confirmadas) no se vuelve a marcar."""
    rev = rev or {}
    cambios = rev.get("cambios") or {}
    anotados = {a.get("campo") for a in rev.get("avisos") or [] if a.get("campo")}
    confirmadas = {Decimal(str(x["valor"])).normalize() for x in rev.get("cifras_confirmadas") or []}
    avisos = []
    pagan = j.get("cuanto_pagan") or {}
    cierre = j.get("cierre") or {}
    tabla = (j.get("baremo") or {}).get("tabla") or []

    # 1) Importes frente al feed
    for campo in ("importe_sin_iva", "importe_con_iva", "valor_estimado"):
        ext, feed = _dec(pagan.get(campo)), _dec(fila.get(campo))
        if f"cuanto_pagan.{campo}" in anotados:
            continue
        if ext is not None and feed is not None and abs(ext - feed) > 1:
            avisos.append(f"importe: {campo} = {ext} y el feed dice {feed}")
    sin, con = _dec(pagan.get("importe_sin_iva")), _dec(pagan.get("importe_con_iva"))
    if sin and con and not any(abs(con / sin - t) <= Decimal("0.005") for t in TIPOS_IVA):
        avisos.append(f"importe: con IVA / sin IVA = {con / sin:.3f}, no es un tipo de IVA habitual")

    # 2) Baremo
    criterios = [f for f in tabla if not RE_ANORMAL.search(f.get("criterio") or "")]
    sin_puntos = [f.get("criterio") for f in criterios if _dec(f.get("puntos")) is None]
    suma = sum((_dec(f.get("puntos")) or 0) for f in criterios)
    if criterios and suma != 100:
        avisos.append(f"baremo: los puntos suman {suma:g}, no 100")
    for c in sin_puntos:
        avisos.append(f"baremo: criterio sin puntos: {c}")

    # 3) Lugar sin direcciones físicas ni correos
    lugar = cierre.get("lugar") or ""
    if lugar and RE_DIRECCION.search(lugar) and "cierre.lugar" not in cambios:
        avisos.append(f"lugar: incluye una dirección física o un correo: «{lugar[:120]}»")

    # 4) Campos vacíos y anormalidad
    for ruta in OBLIGATORIOS:
        if _valor(j, ruta) in (None, "", []):
            avisos.append(f"vacío: {ruta}")
    if not criterios:
        avisos.append("vacío: baremo")
    filas_anormal = [f for f in tabla if RE_ANORMAL.search(f.get("criterio") or "")]
    if not filas_anormal:
        avisos.append("vacío: fila de anormalidad")
    elif (RE_NO_CONSTA.search(filas_anormal[0].get("como_se_calcula") or "")
          and "baremo.anormalidad" not in cambios):
        avisos.append("anormalidad: «No consta en el pliego» (comprobar si remite a la LCSP)")

    # 5) Prórrogas: "No" frente a "No consta"
    prorroga = str(pagan.get("prorrogas") or "").strip()
    if "cuanto_pagan.prorrogas" in cambios:
        pass  # fijada en la revisión
    elif not prorroga:
        avisos.append("prórroga: vacía (¿no hay prórroga o el pliego no lo dice?)")
    elif RE_NO_CONSTA.search(prorroga):
        avisos.append(f"prórroga: «{prorroga[:80]}» (¿no hay prórroga o el pliego no lo dice?)")

    # 6) Meses que no cuadran con los años
    textos = json.dumps({k: j.get(k) for k in ("cuanto_pagan", "cierre", "observaciones")}, ensure_ascii=False)
    for anos, meses in RE_ANOS_MESES.findall(textos):
        if int(meses) != int(anos) * 12:
            avisos.append(f"duración: «{anos} años ({meses} meses)» no cuadra ({int(anos) * 12} meses)")

    # 7) Cifras de la extracción que no están en los pliegos (ignora 0-31)
    en_texto = {n.normalize() for n in (_numero(t) for t in RE_NUM.findall(texto))}
    usadas = _numeros({k: j.get(k) for k in ("cuanto_pagan", "baremo")})
    faltan = sorted({n for n in usadas
                     if n > 31 and n.normalize() not in en_texto and n.normalize() not in confirmadas})
    if faltan:
        avisos.append("cifras no encontradas en los pliegos: " + ", ".join(_mostrar(n) for n in faltan[:10]))
    return avisos


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    with config.CSV_CLASIFICADAS.open(encoding="utf-8", newline="") as fh:
        filas = {f["expediente"]: f for f in csv.DictReader(fh) if f.get("en_resultado") == "True"}
    revisiones = revision.cargar()

    resultado = {}
    for expediente, fila in filas.items():
        j, origen = datos_finales(expediente, revisiones)
        if j is None:
            resultado[expediente] = {"origen": origen, "avisos": ["sin extracción"], "cierre": None}
            continue
        avisos = comprobar(j, fila, texto_pliegos(expediente), revisiones.get(expediente))
        cierre = calcular_cierre(j.get("cierre") or {}, fila)
        if cierre["verificacion"].startswith("REVISAR"):
            avisos.append(f"cierre: {cierre['verificacion']} ({cierre['calculo']})")
        resultado[expediente] = {"origen": origen, "avisos": avisos, "cierre": cierre}

    destino = config.JSON_VERIFICACION
    temporal = destino.with_name(destino.name + ".part")
    temporal.write_text(json.dumps(resultado, ensure_ascii=False, indent=2), encoding="utf-8")
    temporal.replace(destino)

    marcadas = {e: r for e, r in resultado.items() if r["avisos"]}
    for e, r in marcadas.items():
        print(f"\n{e}  [{r['origen']}]  ⚠ {len(r['avisos'])}")
        for a in r["avisos"]:
            print(f"   - {a}")
    etiquetas = {}
    for r in resultado.values():
        if r["cierre"]:
            etiquetas[r["cierre"]["etiqueta"]] = etiquetas.get(r["cierre"]["etiqueta"], 0) + 1
    print(f"\n{len(marcadas)} de {len(resultado)} licitaciones con avisos · cierre: {etiquetas}")
    print(f"guardado en {destino}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
