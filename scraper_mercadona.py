#!/usr/bin/env python3
"""
Descarga el catalogo de Mercadona (precios y ofertas) y lo guarda en products.json,
conservando el HISTORIAL de precios de ejecuciones anteriores y los productos de otros
supermercados (por ejemplo Ahorramas) que ya estuvieran en el archivo.

Uso:
    python scraper_mercadona.py            # almacen de Madrid por defecto
    python scraper_mercadona.py bcn1       # otro almacen

IMPORTANTE: ejecutalo siempre en la misma carpeta (o en el repositorio de GitHub)
donde esta el products.json anterior. Asi lee el historial y le anade el precio de hoy.
Si lo ejecutas en una carpeta vacia, el historial empieza de cero.

Formato de cada producto:
  i = identificador estable, s = supermercado, n = nombre, p = precio del envase,
  r = precio por kg/L, f = unidad de referencia, o = precio antes de oferta,
  h = historial [[fecha, precio], ...] (solo se anota cuando el precio cambia)
  d = fecha desde la que el producto ya no esta en el catalogo (si falta, esta disponible)
  m = direccion (URL) de la imagen del producto
  c = categoria, por ejemplo "Huevos, leche y mantequilla > Leche y bebidas vegetales > Leche entera"
"""
import json
import os
import sys
import time
from datetime import date

import requests

BASE = "https://tienda.mercadona.es/api"
WH = sys.argv[1] if len(sys.argv) > 1 else "mad1"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; uso-personal)"}
FICHERO = "products.json"
DIAS_RETENCION = 365   # cuanto tiempo se guarda un producto retirado del catalogo
MIN_PRODUCTOS = 1000   # si se descargan menos, se asume que algo ha fallado y no se guarda


def get(path):
    url = f"{BASE}{path}{'&' if '?' in path else '?'}lang=es&wh={WH}"
    for intento in range(3):
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            print(f"  reintento {intento + 1} ({e})")
            time.sleep(2 * (intento + 1))
    raise RuntimeError(f"No se pudo descargar {url}")


def num(x):
    try:
        return round(float(x), 2)
    except (TypeError, ValueError):
        return None


def cargar_anteriores():
    """Lee el products.json anterior y devuelve {id: producto completo}."""
    if not os.path.exists(FICHERO):
        return {}
    try:
        with open(FICHERO, encoding="utf-8") as f:
            antiguo = json.load(f)
        return {p["i"]: p for p in antiguo.get("products", []) if "i" in p}
    except (json.JSONDecodeError, OSError, KeyError):
        print("Aviso: no pude leer el historial anterior, empiezo de cero.")
        return {}


def actualizar_historial(h, hoy, precio):
    h = [list(x) for x in h]
    if h and h[-1][0] == hoy:
        h[-1][1] = precio              # mismo dia: sobrescribe
    elif not h or h[-1][1] != precio:  # solo anota si el precio cambio
        h.append([hoy, precio])
    return h


def main():
    hoy = date.today().isoformat()
    anteriores = cargar_anteriores()
    productos = {}
    categorias = get("/categories/")["results"]
    for top in categorias:
        for sub in top.get("categories", []):
            print(f"{top['name']} > {sub['name']}")
            detalle = get(f"/categories/{sub['id']}/")
            for grupo in detalle.get("categories", []):
                for p in grupo.get("products", []):
                    pi = p.get("price_instructions", {})
                    precio = num(pi.get("unit_price"))
                    if precio is None:
                        continue
                    anterior = num(pi.get("previous_unit_price"))
                    pid = f"mercadona:{p['id']}"
                    productos[pid] = {
                        "i": pid,
                        "s": "Mercadona",
                        "n": p.get("display_name", "").strip(),
                        "p": precio,
                        "r": num(pi.get("reference_price")),
                        "f": pi.get("reference_format"),
                        "o": anterior if anterior and anterior > precio else None,
                        "m": p.get("thumbnail"),   # URL de la imagen
                        "c": " > ".join(x for x in (top.get("name"), sub.get("name"), grupo.get("name")) if x),
                        "h": actualizar_historial(anteriores.get(pid, {}).get("h", []), hoy, precio),
                    }
            time.sleep(0.3)  # no saturar el servidor

    if len(productos) < MIN_PRODUCTOS:
        raise SystemExit(f"Solo se descargaron {len(productos)} productos; no guardo nada para no marcar todo como retirado.")

    # Conserva los productos que ya no estan en el catalogo, marcados con la fecha ("d")
    retirados = 0
    for pid, viejo in anteriores.items():
        if pid in productos:
            continue
        if not pid.startswith("mercadona:"):
            productos[pid] = viejo   # productos de otros supermercados: se conservan tal cual
            continue
        try:
            desde = viejo.get("d") or hoy
            if (date.fromisoformat(hoy) - date.fromisoformat(desde)).days > DIAS_RETENCION:
                continue
        except ValueError:
            desde = hoy
        viejo["d"] = desde
        viejo["o"] = None
        productos[pid] = viejo
        retirados += 1

    salida = {"updated": hoy, "products": list(productos.values())}
    with open(FICHERO, "w", encoding="utf-8") as f:
        json.dump(salida, f, ensure_ascii=False, separators=(",", ":"))
    con_cambios = sum(1 for p in productos.values() if len(p["h"]) > 1)
    print(f"Listo: {len(productos)} productos ({con_cambios} con cambios de precio, {retirados} retirados del catalogo)")


if __name__ == "__main__":
    main()
