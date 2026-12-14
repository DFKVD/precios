#!/usr/bin/env python3
"""
Descarga los precios de Dia (dia.es) y los FUSIONA en products.json, conservando los productos
de otros supermercados (Mercadona, Ahorramas...) y el historial de precios.

Uso:
    pip install requests beautifulsoup4
    python scraper_dia.py --prueba   # prueba rapida: lee UNA categoria y muestra lo que entiende
    python scraper_dia.py            # descarga todo y actualiza products.json

Ejecutalo siempre en la misma carpeta donde esta products.json.

IMPORTANTE: Dia no tiene API publica documentada. Este script lee las paginas de categoria de la
tienda online (HTML). Si la web cambia su diseno, puede dejar de funcionar y habra que ajustarlo.
Los precios online pueden depender del codigo postal. Revisa los terminos de uso de la web.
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

BASE = "https://www.dia.es"
SEMILLA = BASE + "/frutas/c/L105"      # pagina cuyo menu usamos para descubrir las categorias
API_PRUEBA = BASE + "/api/v1/plp-back/l1/all/L105/reduced"
TIENDA = "Dia"
PREFIJO = "dia:"
FICHERO = "products.json"
# Cabeceras como las de un navegador normal (con un User-Agent raro, Dia responde 403)
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.7",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
LEER_SUBCATEGORIAS = True  # ademas de cada categoria principal, lee sus subcategorias (mas completo, mas lento)
PAUSA = 1.5                # segundos entre peticiones (se le suma un poco al azar)
MAX_REINTENTOS = 4
MAX_SEGUIDOS = 3           # si fallan tantas categorias seguidas, se para para no insistir
DIAS_RETENCION = 365
MIN_PRODUCTOS = 1000       # descarga completa con menos productos que esto = algo falla, no se guarda

CAT_RE = re.compile(r"/c/L\d+$")
PRECIO = r"(\d{1,3}(?:\.\d{3})*,\d{2})\s*€"
RE_UNIDAD = re.compile(PRECIO + r"\s*/\s*([A-Za-zÁÉÍÓÚáéíóúÑñ.]+)")
RE_SUELTO = re.compile(PRECIO + r"(?!\s*/)")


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
            if r.status_code == 403:
                # Diagnostico: que servidor o proteccion nos bloquea
                print(f"  403 Forbidden. Servidor: {r.headers.get('Server')} | "
                      f"cabeceras: {[k for k in r.headers if k.lower().startswith(('cf-', 'x-', 'akamai'))][:8]}")
                cuerpo = re.sub(r"\s+", " ", r.text)[:300]
                print(f"  texto de la respuesta: {cuerpo}")
                if intento >= 2:
                    break
                time.sleep(5)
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

def limpio(tag):
    return re.sub(r"\s+", " ", tag.get_text(" ", strip=True).replace("\xa0", " ")) if tag else ""


def parsear_pagina(html, categoria=None):
    """Devuelve {id: producto} con los productos de una pagina de categoria.

    Cada producto es un <div data-test-id="product-card"> con:
      - enlace y nombre:   a[data-test-id=search-product-card-name]  (href .../p/ID)
      - precio actual:     [data-test-id=search-product-card-unit-price]      "1,25 €"
      - precio por kg/L:   [data-test-id=search-product-card-kilo-price]      "(2,49 €/KILO)"
    """
    soup = BeautifulSoup(html, "html.parser")
    productos = {}
    for c in soup.select('div[data-test-id="product-card"]'):
        a = c.select_one('a[data-test-id="search-product-card-name"]') or c.select_one('a[href*="/p/"]')
        m = re.search(r"/p/(\d+)", a.get("href", "")) if a else None
        if not m:
            continue
        pid = m.group(1)
        if pid in productos:
            continue
        nombre = limpio(c.select_one(".search-product-card__product-name") or a)
        m_precio = RE_SUELTO.search(limpio(c.select_one('[data-test-id="search-product-card-unit-price"]')))
        if not nombre or not m_precio:
            continue
        precio = num(m_precio.group(1))

        ref, fmt = None, None
        m_ref = RE_UNIDAD.search(limpio(c.select_one('[data-test-id="search-product-card-kilo-price"]')))
        if m_ref:
            ref, fmt = num(m_ref.group(1)), formato(m_ref.group(2))

        # Precio anterior: otro importe MAYOR en la zona de precios (aun sin verificar con una oferta real)
        zona = limpio(c.select_one('[data-test-id="search-product-card-prices"]'))
        mayores = [num(x) for x in RE_SUELTO.findall(zona) if num(x) > precio]
        anterior = max(mayores) if mayores else None

        foto = c.select_one("img.search-product-card__product-image")
        src = foto.get("src", "") if foto else ""
        imagen = src if src.startswith("http") else f"{BASE}/product_images/{pid}/{pid}_ISO_0_ES.jpg?imwidth=176"

        productos[pid] = {
            "i": PREFIJO + pid,
            "s": TIENDA,
            "n": nombre,
            "p": precio,
            "r": ref,
            "f": fmt,
            "o": anterior,
            "m": imagen,
            "c": categoria,
        }
    return productos


def categorias_en(html):
    """Categorias del menu: (principales, subcategorias, nombres) donde nombres = {url: nombre}."""
    soup = BeautifulSoup(html, "html.parser")
    principales, subs, nombres = set(), set(), {}
    for a in soup.find_all("a", href=True):
        href = urljoin(BASE + "/", a["href"]).split("#")[0].split("?")[0]
        ruta = urlparse(href)
        if not ruta.netloc.endswith("dia.es") or not CAT_RE.search(ruta.path):
            continue
        tramos = [p for p in ruta.path.split("/") if p]
        (principales if len(tramos) == 3 else subs).add(href)
        texto = limpio(a)
        if texto and not texto.lower().startswith("todo") and href not in nombres:
            nombres[href] = texto
    return principales, subs, nombres


def nombre_de(url, nombres):
    return nombres.get(url) or urlparse(url).path.split("/")[-3].replace("-", " ").capitalize()


def profundidad(c):
    return c.count(">") + 1 if c else 0


def fusionar(destino, nuevos):
    """Mezcla productos; si uno aparece varias veces se queda con la categoria mas concreta."""
    for pid, p in nuevos.items():
        v = destino.get(pid)
        if v is None or profundidad(p.get("c")) > profundidad(v.get("c")):
            destino[pid] = p


def descargar_categoria(url, categoria=None):
    html = get(url)
    pausa()
    return parsear_pagina(html, categoria), html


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
    print(f"Prueba con {SEMILLA}")
    html = get(SEMILLA)
    with open("pagina_prueba_dia.html", "w", encoding="utf-8") as f:
        f.write(html)
    productos = parsear_pagina(html)
    principales, subs, _ = categorias_en(html)
    print(f"Productos entendidos: {len(productos)} | categorias principales: {len(principales)} | subcategorias: {len(subs)}")
    for p in list(productos.values())[:10]:
        extra = f" (antes {p['o']})" if p["o"] else ""
        unidad = f" · {p['r']} €/{p['f']}" if p["r"] else ""
        print(f"  {p['n']}: {p['p']} €{extra}{unidad}")
    if not productos:
        print("\nLa pagina que recibe el script NO trae productos (la web los carga aparte con JavaScript).")
        print(f"Pruebo la direccion de datos que vi en la pagina: {API_PRUEBA}")
        try:
            r = SESION.get(API_PRUEBA, timeout=30)
            print(f"  respuesta {r.status_code}, {len(r.text)} caracteres; empieza por: {r.text[:300]!r}")
            with open("dia_api_prueba.json", "w", encoding="utf-8") as f:
                f.write(r.text)
        except requests.RequestException as e:
            print(f"  no se pudo leer: {e}")
        print("Envíame los archivos pagina_prueba_dia.html y dia_api_prueba.json para ajustar el script.")


def main():
    if "--prueba" in sys.argv:
        return prueba()

    hoy = date.today().isoformat()
    todos = cargar_todos()
    anteriores = {i: p for i, p in todos.items() if i.startswith(PREFIJO)}
    resto = {i: p for i, p in todos.items() if not i.startswith(PREFIJO)}

    html0 = get(SEMILLA)
    principales, subs0, nombres0 = categorias_en(html0)
    if not principales:
        raise SystemExit("No encontre categorias en el menu; la web habra cambiado. No guardo nada.")
    urls = sorted(principales)
    random.shuffle(urls)   # si un dia nos cortan a mitad, no se pierden siempre las mismas
    print(f"{len(urls)} categorias principales")

    encontrados, fallidas, seguidos = {}, [], 0
    for n, url in enumerate(urls):
        print(f"[{n + 1}/{len(urls)}] {url}")
        prods = {}
        try:
            nombre = nombre_de(url, nombres0)
            prods, html = descargar_categoria(url, nombre)
            if LEER_SUBCATEGORIAS:
                slug = urlparse(url).path.split("/")[1]
                _, subs, nombres = categorias_en(html)
                for sub in sorted(x for x in subs if urlparse(x).path.split("/")[1] == slug):
                    extra, _ = descargar_categoria(sub, f"{nombre} > {nombre_de(sub, nombres)}")
                    fusionar(prods, extra)
            seguidos = 0
        except RuntimeError as e:
            print(f"  FALLO: {e}")
            fallidas.append(url)
            seguidos += 1
            if seguidos >= MAX_SEGUIDOS:
                print("La web nos esta limitando (demasiados fallos seguidos). Paro aqui para no insistir.")
                fallidas += urls[n + 1:]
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
        raise SystemExit("No se descargo ningun producto de Dia; no guardo nada.")
    if completo and len(productos) < MIN_PRODUCTOS:
        raise SystemExit(f"Solo se descargaron {len(productos)} productos de Dia; no guardo nada.")

    retirados = 0
    for key, viejo in anteriores.items():
        if key in productos:
            continue
        if not completo:
            productos[key] = viejo   # descarga incompleta: no sabemos si lo retiraron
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
    print(f"Listo: {len(encontrados)} productos de Dia actualizados hoy ({retirados} retirados). "
          f"Total en el archivo: {len(salida['products'])}")
    if not completo:
        print(f"AVISO: descarga INCOMPLETA. {len(fallidas)} de {len(urls)} categorias sin leer; "
              "esos productos conservan su ultimo precio conocido.")


if __name__ == "__main__":
    main()
