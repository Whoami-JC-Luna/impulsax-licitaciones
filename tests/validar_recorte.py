"""Valida el recorte con las licitaciones ya revisadas (sin IA).

Para cada expediente de revision/revision.json con su JSON en datos/pliegos/,
saca los datos clave revisados (importes, puntos, porcentajes, horas y fechas)
y comprueba si aparecen en el texto completo de los pliegos y en el recorte.
Un dato que no está ni en el texto completo no cuenta contra el recorte
(puede venir del anuncio o ser un cálculo).

    uv run python tests/validar_recorte.py
"""

import json
import re
import sys
from decimal import Decimal, InvalidOperation

from motor import config, recorte
from motor.pliegos import slug

NUM = re.compile(r"\d{1,3}(?:[.  ]\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?")


def _decimal(token: str) -> Decimal | None:
    t = token.replace(" ", "").replace(" ", "")
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        return Decimal(t).normalize()
    except InvalidOperation:
        return None


def numeros(texto: str) -> set[Decimal]:
    return {d for d in (_decimal(m.group()) for m in NUM.finditer(texto)) if d is not None}


def _plano(texto: str) -> str:
    return re.sub(r"\s+", " ", recorte._normal(texto))


def datos_clave(j: dict, cambios: dict) -> list[tuple[str, str, object]]:
    """(tipo, etiqueta, valor) de los datos a buscar."""
    datos = []
    pagan = j.get("cuanto_pagan") or {}
    for campo in ("importe_sin_iva", "importe_con_iva", "valor_estimado"):
        if pagan.get(campo) not in (None, ""):
            datos.append(("importe", campo, Decimal(str(pagan[campo])).normalize()))
    tabla = (j.get("baremo") or {}).get("tabla") or []
    for fila in tabla:
        if fila.get("puntos") not in (None, ""):
            datos.append(("puntos", fila["criterio"][:40], fila["puntos"]))
    textos = [f.get("como_se_calcula") or "" for f in tabla] + [str(v) for v in cambios.values()]
    for t in textos:
        for p in re.findall(r"(\d+(?:[.,]\d+)?)\s*%", t):
            datos.append(("porcentaje", f"{p} %", p.replace(".", ",")))
        for f in re.findall(r"\b\d{1,2}/\d{1,2}/\d{4}\b", t):
            datos.append(("fecha", f, f))
    cierre = j.get("cierre") or {}
    if cierre.get("hora_fin"):
        datos.append(("hora", "hora_fin", cierre["hora_fin"]))
    if cierre.get("fecha_hora_literal"):
        d = cierre["fecha_hora_literal"][:10]
        datos.append(("fecha", "fecha_cierre", f"{d[8:10]}/{d[5:7]}/{d[:4]}"))
    # Sin duplicados, conservando el orden.
    return list(dict.fromkeys(datos))


def presente(tipo: str, valor: object, texto_plano: str, nums: set[Decimal]) -> bool:
    if tipo == "importe":
        return valor in nums
    if tipo == "puntos":
        n = re.escape(str(valor))
        return bool(re.search(rf"\b{n}\s*(puntos|punts|ptos|pts|p\.|punto|punt)\b", texto_plano)
                    or re.search(rf"(hasta|fins a|ata|maxim[oa]?|max\.?)\s*(de\s*)?{n}\b", texto_plano))
    if tipo == "porcentaje":
        n = str(valor).replace(",", "[.,]")
        return bool(re.search(rf"\b{n}\s*(%|por ?cien|per ?cent)", texto_plano))
    if tipo == "hora":
        h, m = str(valor).split(":")
        return bool(re.search(rf"\b0?{int(h)}\s*[:.,h]\s*{m}\b", texto_plano))
    if tipo == "fecha":
        d, mth, y = str(valor).split("/")
        return bool(re.search(rf"\b0?{int(d)}[/.-]0?{int(mth)}[/.-]{y}\b", texto_plano))
    return False


def main() -> int:
    revision = json.loads((config.DIR_REVISION / "revision.json").read_text(encoding="utf-8"))
    total_completo = total_recorte = 0
    faltan_total = 0
    for expediente, rev in revision.items():
        if expediente == "_info":
            continue
        ruta_json = config.DIR_PLIEGOS / f"{slug(expediente)}.json"
        if not ruta_json.exists():
            print(f"{expediente}: sin JSON revisado, se omite")
            continue
        j = json.loads(ruta_json.read_text(encoding="utf-8"))
        r = recorte.recortar(expediente)
        completo = "\n".join(
            recorte.texto_pdf(d.ruta).texto
            for d in recorte.documentos_expediente(expediente)
            if d.ruta.suffix.lower() == ".pdf"
        )
        plano_c, plano_r = _plano(completo), _plano(r.texto)
        nums_c, nums_r = numeros(completo), numeros(r.texto)

        datos = datos_clave(j, rev.get("cambios") or {})
        en_completo = [(t, e, v) for t, e, v in datos if presente(t, v, plano_c, nums_c)]
        faltan = [(t, e, v) for t, e, v in en_completo if not presente(t, v, plano_r, nums_r)]
        no_en_pliego = [(t, e, v) for t, e, v in datos if (t, e, v) not in en_completo]
        total_completo += r.palabras_completo
        total_recorte += r.palabras_recorte
        faltan_total += len(faltan)

        print(f"\n{expediente}: {r.palabras_completo} → {r.palabras_recorte} palabras "
              f"({100 * r.palabras_recorte / max(r.palabras_completo, 1):.0f} %) | "
              f"datos en el pliego {len(en_completo)}/{len(datos)}, "
              f"en el recorte {len(en_completo) - len(faltan)}/{len(en_completo)}")
        if r.sin_coincidencias:
            print(f"   bloques sin coincidencias: {', '.join(r.sin_coincidencias)}")
        for o in r.omitidos:
            print(f"   omitido: {o}")
        for t, e, v in faltan:
            print(f"   FALTA en el recorte: {t} {e} = {v}")
        for t, e, v in no_en_pliego:
            print(f"   (no localizado ni en el texto completo: {t} {e} = {v})")

    print(f"\nTOTAL: {total_completo} → {total_recorte} palabras "
          f"({100 * total_recorte / max(total_completo, 1):.0f} %) · datos que faltan en el recorte: {faltan_total}")
    return 1 if faltan_total else 0


if __name__ == "__main__":
    sys.exit(main())
