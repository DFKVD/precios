#!/usr/bin/env python3
"""
Descarga los precios y ofertas de Ahorramas (ahorramas.com) y los FUSIONA en products.json,
conservando los productos de otros supermercados (Mercadona...) y el historial de precios.

Uso:
    pip install requests beautifulsoup4
    python scraper_ahorramas.py --prueba   # prueba rapida: lee UNA categoria y muestra lo que entiende
    python scraper_ahorramas.py            # descarga todo y actualiza products.json

Ejecutalo siempre en la misma carpeta donde esta products.json.

IMPORTANTE: Ahorramas no tiene API publica. Este script lee las paginas de categoria de la
tienda online (HTML) y extrae nombre, precio, precio por kg/L y precio anterior. Si la web cambia
su diseno, el script puede dejar de funcionar y habra que ajustarlo. Hazlo con calma
(una vez al dia) y revisa los terminos de uso de la web.
"""
import json
import os
import random
import re
import sys
import time
from datetime import date
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE = "https://www.ahorramas.com"
TIENDA = "Ahorramás"
PREFIJO = "ahorramas:"
FICHERO = "products.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; uso-personal)"}
RAIZ = {"frescos", "alimentacion", "bebidas", "lacteos", "limpieza",
        "cuidado-personal", "congelados", "hogar", "bebe", "mascotas"}
TAM_PAGINA = 24            # productos por peticion al paginar
PAUSA = 1.5                # segundos entre peticiones (se le suma un poco al azar)
MAX_REINTENTOS = 4         # reintentos por peticion cuando la web pide esperar (429) o falla
MAX_SEGUIDOS = 3           # si fallan tantas categorias seguidas, se para para no insistir
DIAS_RETENCION = 365       # cuanto tiempo se guarda un producto retirado
MIN_PRODUCTOS = 1000       # si se descargan menos, se asume que algo fallo y no se guarda

PID_RE = re.compile(r"-(\d+)\.html(?:\?.*)?$")
PRECIO = r"(\d{1,3}(?:\.\d{3})*,\d{2})\s*€"
RE_UNIDAD = re.compile(PRECIO + r"\s*/\s*([A-Za-zÁÉÍÓÚáéíóúÑñ.]+)")
RE_REBAJA = re.compile(r"(?:Price reduced from|Precio rebajado de)\s*~*\s*" + PRECIO + r"\s*(?:to|a)\s*~*\s*" + PRECIO, re.I)
RE_PRECIO = re.compile(PRECIO + r"(?!\s*/)")
RE_TOTAL = re.compile(r"\((\d+)\s+productos?\)")


# ---------------------------------------------------------------- utilidades

def num(s):
    return round(float(s.replace(".", "").replace(",", ".")), 2)


SESION = requests.Session()
SESION.headers.update(HEADERS)


def get(url, params=None):
    """Descarga una pagina. Si la web dice 'demasiadas peticiones' (429), espera y reintenta."""
    espera = 20
    for intento in range(1, MAX_REINTENTOS + 1):
        try:
            r = SESION.get(url, params=params, timeout=30)
            if r.status_code == 429 or r.status_code >= 500:
                pedido = r.headers.get("Retry-After", "")
                seg = min(max(int(pedido) if pedido.isdigit() else espera, espera), 240)
                print(f"  la web responde {r.status_code}; espero {seg}s (intento {intento}/{MAX_REINTENTOS})")
                time.sleep(seg)
                espera = min(espera * 2, 240)
                continue
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:
            print(f"  error de red ({e}); reintento {intento}/{MAX_REINTENTOS}")
            time.sleep(5 * intento)
    raise RuntimeError(f"No se pudo descargar {url}")


def pausa():
    time.sleep(PAUSA + random.random())


def formato(u):
    u = u.strip().lower().rstrip(".")
    if u in ("litro", "l", "lt", "litros"):
        return "L"
    if u in ("kilo", "kg", "kilos"):
        return "kg"
    if u in ("unidad", "ud", "uds", "unidades"):
        return "ud"
    return u


# ---------------------------------------------------------------- lectura de paginas

def _valor(tag):
    """Precio de un <span class="value" content="1.05">; si no tiene 'content', lo lee del texto."""
    if tag is None:
        return None
    if tag.get("content"):
        try:
            return round(float(tag["content"]), 2)
        except ValueError:
            pass
    m = RE_PRECIO.search(re.sub(r"\s+", "", tag.get_text(" ", strip=True)))
    return num(m.group(1)) if m else None


def categoria_de(html):
    """Categoria de la pagina a partir de las migas de pan: "Lácteos > Leche"."""
    soup = BeautifulSoup(html, "html.parser")
    nombres = []
    for x in soup.select('[class*="breadcrumb"] a'):
        t = re.sub(r"\s+", " ", x.get_text(" ", strip=True))
        if t and t not in nombres and t.lower() not in ("inicio", "home"):
            nombres.append(t)
    return " > ".join(nombres) or None


def profundidad(c):
    return c.count(">") + 1 if c else 0


def fusionar(destino, nuevos):
    """Mezcla productos; si uno aparece varias veces se queda con la categoria mas concreta."""
    for pid, p in nuevos.items():
        v = destino.get(pid)
        if v is None or profundidad(p.get("c")) > profundidad(v.get("c")):
            destino[pid] = p


def parsear_pagina(html, categoria=None):
    """Devuelve {id: producto} con los productos que aparecen en una pagina de categoria.

    Cada producto es un <div class="product" data-pid="..."> con:
      - nombre:           h2.product-name-gtm
      - precio actual:    span.sales > span.value[content]
      - precio anterior:  span.strike-through.list > span.value[content]   (solo en ofertas)
      - precio por kg/L:  span.unit-price-per-unit con texto "1,05€/LITRO"
    """
    soup = BeautifulSoup(html, "html.parser")
    productos = {}
    for tile in soup.find_all("div", class_="product", attrs={"data-pid": True}):
        pid = tile["data-pid"].strip()
        if not pid:
            continue
        cat = categoria
        if pid in productos:
            continue
        precio = _valor(tile.select_one("span.sales span.value"))
        if precio is None:
            continue
        titulo = tile.select_one("h2.product-name-gtm") or tile.select_one("h2")
        img = tile.select_one("img.tile-image")
        nombre = titulo.get_text(" ", strip=True) if titulo else (img.get("alt", "") if img else "")
        if not nombre:
            continue
        anterior = _valor(tile.select_one("span.strike-through.list span.value"))

        ref, fmt = None, None
        for u in tile.select("span.unit-price-per-unit"):
            m = RE_UNIDAD.search(re.sub(r"\s+", " ", u.get_text(" ", strip=True)))
            if m:
                ref, fmt = num(m.group(1)), formato(m.group(2))

        src = (img.get("src") or img.get("data-src")) if img else None
        imagen = (urljoin(BASE + "/", src).split("?")[0] + "?sw=200&sh=200&sm=fit") if src else None

        productos[pid] = {
            "i": PREFIJO + pid,
            "s": TIENDA,
            "n": nombre,
            "p": precio,
            "r": ref,
            "f": fmt,
            "o": anterior if anterior and anterior > precio else None,
            "m": imagen,
            "c": cat,
        }
    return productos


def total_esperado(html):
    m = RE_TOTAL.search(BeautifulSoup(html, "html.parser").get_text(" ", strip=True))
    return int(m.group(1)) if m else None


def descargar_categoria(url):
    """Lee una categoria, paginando con ?start=&sz= . Devuelve (productos, esperado)."""
    vistos, esperado, categoria = {}, None, None
    for inicio in range(0, 3000, TAM_PAGINA):
        html = get(url, {"start": inicio, "sz": TAM_PAGINA})
        if esperado is None:
            esperado = total_esperado(html)
            categoria = categoria_de(html)
        pagina = parsear_pagina(html, categoria)
        nuevos = [k for k in pagina if k not in vistos]
        fusionar(vistos, pagina)
        pausa()
        if not nuevos:
            break
        if len(pagina) < TAM_PAGINA:   # ultima pagina
            break
    return vistos, esperado


def categorias_en(html):
    """URLs de categoria que aparecen en el menu de una pagina de Ahorramas."""
    soup = BeautifulSoup(html, "html.parser")
    urls = set()
    for a in soup.find_all("a", href=True):
        href = urljoin(BASE + "/", a["href"]).split("#")[0].split("?")[0]
        ruta = urlparse(href)
        partes = [p for p in ruta.path.split("/") if p]
        if (ruta.netloc.endswith("ahorramas.com") and partes and partes[0] in RAIZ
                and not ruta.path.endswith(".html") and "ver-todo" not in partes[-1]):
            urls.add(f"{BASE}/{'/'.join(partes)}/")
    return urls


def descubrir_categorias():
    return categorias_en(get(BASE + "/"))


# ---------------------------------------------------------------- historial y fusion

def actualizar_historial(h, hoy, precio):
    h = [list(x) for x in h]
    if h and h[-1][0] == hoy:
        h[-1][1] = precio
    elif not h or h[-1][1] != precio:
        h.append([hoy, precio])
    return h


def cargar_todos():
    if not os.path.exists(FICHERO):
        return {}
    try:
        with open(FICHERO, encoding="utf-8") as f:
            return {p["i"]: p for p in json.load(f).get("products", []) if "i" in p}
    except (json.JSONDecodeError, OSError, KeyError):
        print("Aviso: no pude leer products.json; empiezo de cero.")
        return {}


def prueba():
    url = BASE + "/lacteos/leche/leche-entera/"
    print(f"Prueba con {url}")
    html = get(url)
    with open("pagina_prueba.html", "w", encoding="utf-8") as f:
        f.write(html)
    productos = parsear_pagina(html)
    print(f"Productos entendidos: {len(productos)} (la web dice: {total_esperado(html)})")
    for p in list(productos.values())[:10]:
        extra = f" (antes {p['o']})" if p["o"] else ""
        unidad = f" · {p['r']} €/{p['f']}" if p["r"] else ""
        print(f"  {p['n']}: {p['p']} €{extra}{unidad}")
    if not productos:
        print("No he entendido ningun producto. Guardé pagina_prueba.html: envíamelo para ajustar el script.")


def main():
    if "--prueba" in sys.argv:
        return prueba()

    hoy = date.today().isoformat()
    todos = cargar_todos()
    anteriores = {i: p for i, p in todos.items() if i.startswith(PREFIJO)}
    resto = {i: p for i, p in todos.items() if not i.startswith(PREFIJO)}

    urls = descubrir_categorias()
    print(f"{len(urls)} categorias encontradas")
    nivel2 = sorted(u for u in urls if len([p for p in urlparse(u).path.split("/") if p]) == 2)
    if not nivel2:
        raise SystemExit("No encontre categorias en la portada; la web habra cambiado. No guardo nada.")
    random.shuffle(nivel2)   # si un dia nos cortan a mitad, no se pierden siempre las mismas

    encontrados, fallidas, seguidos = {}, [], 0
    for n, url in enumerate(nivel2):
        print(f"[{n + 1}/{len(nivel2)}] {url}")
        prods = {}
        try:
            prods, esperado = descargar_categoria(url)
            if esperado and len(prods) < esperado:
                # La paginacion no devolvio todo: se leen tambien las subcategorias
                print(f"  aviso: {len(prods)} de {esperado}; leo las subcategorias")
                for sub in sorted(x for x in urls if x.startswith(url) and x != url):
                    extra, _ = descargar_categoria(sub)
                    fusionar(prods, extra)
            seguidos = 0
        except RuntimeError as e:
            print(f"  FALLO: {e}")
            fallidas.append(url)
            seguidos += 1
            if seguidos >= MAX_SEGUIDOS:
                print("La web nos esta limitando (demasiados fallos seguidos). Paro aqui para no insistir.")
                fallidas += nivel2[n + 1:]
                fusionar(encontrados, prods)
                break
        fusionar(encontrados, prods)

    completo = not fallidas
    productos = {}
    for pid, p in encontrados.items():
        key = PREFIJO + pid
        p["h"] = actualizar_historial(anteriores.get(key, {}).get("h", []), hoy, p["p"])
        productos[key] = p

    if not productos:
        raise SystemExit("No se descargo ningun producto de Ahorramas; no guardo nada.")
    if completo and len(productos) < MIN_PRODUCTOS:
        raise SystemExit(f"Solo se descargaron {len(productos)} productos de Ahorramas; no guardo nada.")

    retirados = 0
    for key, viejo in anteriores.items():
        if key in productos:
            continue
        if not completo:
            # Descarga incompleta: no sabemos si falta porque lo retiraron o porque no llegamos a leerlo.
            productos[key] = viejo
            continue
        try:
            desde = viejo.get("d") or hoy
            if (date.fromisoformat(hoy) - date.fromisoformat(desde)).days > DIAS_RETENCION:
                continue
        except ValueError:
            desde = hoy
        viejo["d"] = desde
        viejo["o"] = None
        productos[key] = viejo
        retirados += 1

    salida = {"updated": hoy, "products": list(resto.values()) + list(productos.values())}
    with open(FICHERO, "w", encoding="utf-8") as f:
        json.dump(salida, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Listo: {len(encontrados)} productos de Ahorramas actualizados hoy ({retirados} retirados). "
          f"Total en el archivo: {len(salida['products'])}")
    if not completo:
        print(f"AVISO: descarga INCOMPLETA. {len(fallidas)} de {len(nivel2)} categorias sin leer; "
              "esos productos conservan su ultimo precio conocido. Se completara en la proxima ejecucion.")


if __name__ == "__main__":
    main()
