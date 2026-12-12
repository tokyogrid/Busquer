import html
import json
import os
import re
import time
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()

# ================= CONFIGURACIÓN =================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
    raise ValueError("Faltan TELEGRAM_TOKEN o TELEGRAM_CHAT_ID.")

URL = os.getenv(
    "BUYEE_URL",
    "https://buyee.jp/mercari/search?limit=100&lang=es&page=1&searchType=filter"
    "&keyword=%E4%B8%80%E7%95%AA%E3%81%8F%E3%81%98+%E3%83%95%E3%82%A3%E3%82%AE%E3%83%A5%E3%82%A2+%E3%81%BE%E3%81%A8%E3%82%81%E5%A3%B2%E3%82%8A"
    "&price_min=4918&price_max=23771&currencyCode=EUR",
)

ARCHIVO_VISTOS = "vistos.json"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

HEADERS_IMG = {
    "User-Agent": USER_AGENT,
    "Referer": "https://buyee.jp/",
}
# =================================================


def cargar_vistos() -> set:
    if not os.path.exists(ARCHIVO_VISTOS):
        return set()
    with open(ARCHIVO_VISTOS, "r", encoding="utf-8") as f:
        return set(json.load(f))


def guardar_vistos(vistos: set) -> None:
    with open(ARCHIVO_VISTOS, "w", encoding="utf-8") as f:
        json.dump(sorted(vistos), f, ensure_ascii=False, indent=2)


def obtener_lotes() -> list[dict]:
    en_github = os.getenv("GITHUB_ACTIONS") == "true"

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="chrome" if en_github else None,
            headless=False if en_github else True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        context = browser.new_context(
            user_agent=USER_AGENT,
            locale="es-ES",
            viewport={"width": 1280, "height": 800},
        )
        page = context.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )

        resp = page.goto(URL, wait_until="domcontentloaded", timeout=45000)
        status = resp.status if resp else "desconocido"
        print(f"HTTP inicial: {status} | URL: {page.url}")

        try:
            page.wait_for_selector("li.list", timeout=35000)
        except Exception:
            print(f"Título: {page.title()}")
            print("Inicio HTML:", page.content()[:600])
            browser.close()
            raise RuntimeError("No cargaron los lotes (posible bloqueo de AWS WAF).")

        contenido_html = page.content()
        browser.close()

    soup = BeautifulSoup(contenido_html, "html.parser")
    lotes = []

    for li in soup.select("li.list"):
        enlace_tag = li.find("a", href=True)
        if not enlace_tag:
            continue

        href = enlace_tag["href"]
        match_id = re.search(r"/mercari/item/([^?]+)", href)
        if not match_id:
            continue

        item_id = match_id.group(1)
        url_lote = f"https://buyee.jp/mercari/item/{item_id}"

        nombre_tag = li.select_one("h2.name")
        precio_yen_tag = li.select_one("p.price")
        precio_eur_tag = li.select_one("p.price-fx")

        imagen_url = None
        img_tag = li.select_one("img.thumbnail")
        if img_tag:
            if img_tag.has_attr("data-bind"):
                match_img = re.search(r"imagePath:\s*'([^']+)'", img_tag["data-bind"])
                if match_img:
                    imagen_url = match_img.group(1)

            if not imagen_url:
                src = img_tag.get("src", "")
                if src and "loading-spinner" not in src and "noimage" not in src:
                    imagen_url = src

            if imagen_url and imagen_url.startswith("//"):
                imagen_url = "https:" + imagen_url

        lotes.append({
            "id": item_id,
            "nombre": nombre_tag.get_text(strip=True) if nombre_tag else "Sin título",
            "precio_yen": precio_yen_tag.get_text(strip=True) if precio_yen_tag else "N/D",
            "precio_eur": precio_eur_tag.get_text(strip=True) if precio_eur_tag else "",
            "url": url_lote,
            "imagen": imagen_url,
        })

    return lotes


def enviar_texto(texto: str) -> None:
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        data={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": texto,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=15,
    )
    if not r.ok:
        print(f"Error de Telegram ({r.status_code}): {r.text}")


def enviar_telegram(lote: dict) -> None:
    nombre_seguro = html.escape(lote["nombre"])
    precio_texto = f"{lote['precio_yen']} {lote['precio_eur']}".strip()

    mensaje = (
        f"🆕 <b>Nuevo lote encontrado</b>\n\n"
        f"📦 {nombre_seguro}\n"
        f"💴 <b>Precio:</b> {precio_texto}\n"
        f"🔗 <a href='{lote['url']}'>Ver lote en Buyee</a>"
    )

    if lote["imagen"]:
        try:
            img_resp = requests.get(lote["imagen"], headers=HEADERS_IMG, timeout=15)
            if img_resp.ok:
                r = requests.post(
                    f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto",
                    data={
                        "chat_id": TELEGRAM_CHAT_ID,
                        "caption": mensaje,
                        "parse_mode": "HTML",
                    },
                    files={"photo": ("lote.jpg", img_resp.content)},
                    timeout=20,
                )
                if r.ok:
                    return
                print(f"Error enviando foto ({r.status_code}): {r.text}")
        except Exception as e:
            print(f"Fallo descargando foto de {lote['id']}: {e}")

    enviar_texto(mensaje)


def main():
    vistos = cargar_vistos()
    primera_ejecucion = len(vistos) == 0

    lotes = obtener_lotes()
    print(f"Lotes obtenidos: {len(lotes)}")

    if not lotes:
        print("0 lotes encontrados. No se actualiza vistos.json.")
        return

    if primera_ejecucion:
        for lote in lotes:
            vistos.add(lote["id"])
        guardar_vistos(vistos)
        print(f"Primera carga: {len(lotes)} lotes guardados en {ARCHIVO_VISTOS}.")
        return

    nuevos = [lote for lote in lotes if lote["id"] not in vistos]
    if nuevos:
        print(f"Encontrados {len(nuevos)} lotes nuevos.")
        for lote in reversed(nuevos):
            enviar_telegram(lote)
            vistos.add(lote["id"])
            time.sleep(1.5)
        guardar_vistos(vistos)
    else:
        print("Sin novedades.")


if __name__ == "__main__":
    main()
