"""Compara la extracción nueva (datos/extracciones/) con la revisada.

Referencia: el JSON antiguo de datos/pliegos/<expediente>.json con los cambios
de revision/revision.json aplicados. Para cada expediente revisado compara:
importes, puntos por criterio, prórrogas, cierre (fecha literal o regla),
lugar de presentación y criterio de anormalidad.

Los campos numéricos se comparan exactos; los de texto (prórrogas, lugar,
anormalidad) con una heurística y se muestran los dos textos para revisarlos.

    uv run python tests/comparar_extraccion.py
"""

import json
import re
import sys
from collections import Counter
from decimal import Decimal, InvalidOperation

from motor import config, extraccion, revision
from motor.pliegos import slug

OK, DIFIERE, REVISAR = "✔", "✘", "?"


def _dec(valor) -> Decimal | None:
    if valor in (None, ""):
        return None
    try:
        return Decimal(str(valor).replace(",", "."))
    except InvalidOperation:
        return None


def _texto(valor) -> str:
    return re.sub(r"\s+", " ", str(valor or "")).strip()


def _corto(valor, n=110) -> str:
    t = _texto(valor)
    return t if len(t) <= n else t[: n - 1] + "…"


def comparar_importe(a, b) -> str:
    da, db = _dec(a), _dec(b)
    if da is None and db is None:
        return OK
    if da is None or db is None:
        return DIFIERE
    return OK if abs(da - db) <= Decimal("0.01") else DIFIERE


def puntos(j: dict) -> list[Decimal]:
    """Puntos de las hojas del baremo, en el orden de la tabla.

    Una fila es "padre" si las filas que la siguen inmediatamente (al menos
    dos) suman exactamente sus puntos: se quita para no contar dos veces.
    """
    filas = (j.get("baremo") or {}).get("tabla") or []
    valores = [
        p for f in filas
        if "anormal" not in (f.get("criterio") or "").lower()
        and (p := _dec(f.get("puntos"))) is not None
    ]
    if sum(valores) <= 100:
        # Solo se buscan filas padre si la tabla suma de más (padre + hijos
        # contados dos veces); si no, coincidencias como 10 = 5 + 5 quitarían
        # criterios reales.
        return valores
    hojas = []
    for i, valor in enumerate(valores):
        suma, es_padre = Decimal(0), False
        for j_, siguiente in enumerate(valores[i + 1:], start=1):
            suma += siguiente
            if suma == valor and j_ >= 2:
                es_padre = True
                break
            if suma > valor:
                break
        if not es_padre:
            hojas.append(valor)
    return hojas


def anormalidad(j: dict) -> str:
    for f in (j.get("baremo") or {}).get("tabla") or []:
        if "anormal" in (f.get("criterio") or "").lower():
            return _texto(f.get("como_se_calcula"))
    return ""


def polaridad_prorroga(texto: str) -> str:
    t = texto.lower()
    if not t or t in ("null", "none"):
        return "sin dato"
    if re.search(r"\bno\b|sin pr[oó]rroga|no se (admite|prev)|no s.admet|no hi ha|no cabe", t):
        return "no"
    return "sí"


PLATAFORMAS = {
    "PLACSP": r"plataforma de contrataci[oó]n del (sector p[uú]blico|estado)|placsp|\bplace\b|contrataciondel",
    "Cataluña": r"contractaciopublica|pscp|plataforma de serveis de contractaci|sobre digital",
    "Euskadi": r"euskadi|kontratazio",
    "Galicia": r"contratosdegalicia|contratos p[uú]blicos de galicia",
}


def plataformas(texto: str) -> set[str]:
    t = texto.lower()
    return {n for n, rx in PLATAFORMAS.items() if re.search(rx, t)}


def numeros(texto: str) -> set[str]:
    return set(re.findall(r"\d+(?:[.,]\d+)?", texto))


def comparar(expediente: str, ref: dict, nuevo: dict) -> list[tuple[str, str, str, str]]:
    """(campo, veredicto, referencia, nuevo)."""
    filas = []
    rp, np_ = ref.get("cuanto_pagan") or {}, nuevo.get("cuanto_pagan") or {}
    for campo in ("importe_sin_iva", "importe_con_iva", "valor_estimado"):
        filas.append((campo, comparar_importe(rp.get(campo), np_.get(campo)),
                      str(rp.get(campo)), str(np_.get(campo))))

    pr, pn = sorted(puntos(ref)), sorted(puntos(nuevo))
    if pr == pn:
        v = OK
    elif sum(pr) == sum(pn):
        v = REVISAR  # mismo total, distinto desglose en subcriterios
    else:
        v = DIFIERE
    filas.append(("puntos", v,
                  f"{[float(p) for p in pr]} (Σ {float(sum(pr))})",
                  f"{[float(p) for p in pn]} (Σ {float(sum(pn))})"))

    tr, tn = _texto(rp.get("prorrogas")), _texto(np_.get("prorrogas"))
    v = OK if polaridad_prorroga(tr) == polaridad_prorroga(tn) else DIFIERE
    filas.append(("prórrogas", v, f"[{polaridad_prorroga(tr)}] {_corto(tr)}",
                  f"[{polaridad_prorroga(tn)}] {_corto(tn)}"))

    cr, cn = ref.get("cierre") or {}, nuevo.get("cierre") or {}
    claves = ("fecha_hora_literal", "dias", "tipo_dias", "hora_fin")
    vr = {k: _texto(cr.get(k)).lower() for k in claves}
    vn = {k: _texto(cn.get(k)).lower() for k in claves}
    distintas = [k for k in claves if vr[k] != vn[k]]
    filas.append(("cierre", OK if not distintas else DIFIERE,
                  " · ".join(f"{k}={vr[k] or '-'}" for k in claves),
                  " · ".join(f"{k}={vn[k] or '-'}" for k in claves)))

    lr, ln = _texto(cr.get("lugar")), _texto(cn.get("lugar"))
    if not lr and not ln:
        v = OK
    elif plataformas(lr) and plataformas(lr) == plataformas(ln):
        v = OK
    else:
        v = REVISAR if (lr and ln) else DIFIERE
    filas.append(("lugar", v, _corto(lr), _corto(ln)))

    ar, an = anormalidad(ref), anormalidad(nuevo)
    nr, nn = numeros(ar), numeros(an)
    if not nr and not nn:
        v = REVISAR if (ar or an) else OK
    else:
        jaccard = len(nr & nn) / len(nr | nn)
        v = OK if jaccard >= 0.6 else REVISAR if jaccard >= 0.3 else DIFIERE
    filas.append(("anormalidad", v, _corto(ar, 160), _corto(an, 160)))
    return filas


def main() -> int:
    revisiones = revision.cargar()
    resumen: dict[str, Counter] = {}
    coste_total = Decimal(0)
    for expediente, rev in revisiones.items():
        antiguo = config.DIR_PLIEGOS / f"{slug(expediente)}.json"
        nuevo_ruta = extraccion.ruta_extraccion(expediente)
        if not antiguo.exists() or not nuevo_ruta.exists():
            print(f"\n{expediente}: falta {'el JSON antiguo' if not antiguo.exists() else 'la extracción nueva'}")
            continue
        ref = revision.aplicar(json.loads(antiguo.read_text(encoding="utf-8")), rev.get("cambios") or {})
        nuevo = json.loads(nuevo_ruta.read_text(encoding="utf-8"))
        meta = nuevo.get("_meta") or {}
        coste = Decimal(meta.get("coste_usd") or 0)
        coste_total += coste
        print(f"\n## {expediente}  ({meta.get('modelo')}, {meta.get('tokens_entrada')} tokens entrada, "
              f"{meta.get('tokens_salida')} salida, {coste:.4f} $)")
        for campo, v, r, n in comparar(expediente, ref, nuevo):
            resumen.setdefault(campo, Counter())[v] += 1
            if v == OK:
                print(f"  {v} {campo}: {n}")
            else:
                print(f"  {v} {campo}\n      revisado: {r}\n      nuevo:    {n}")

    print("\n## Resumen por campo (✔ coincide · ✘ difiere · ? revisar a mano)")
    for campo, c in resumen.items():
        print(f"  {campo:16} ✔ {c[OK]}  ✘ {c[DIFIERE]}  ? {c[REVISAR]}")
    print(f"\nCoste total de las extracciones comparadas: {coste_total:.4f} $")
    return 0


if __name__ == "__main__":
    sys.exit(main())
