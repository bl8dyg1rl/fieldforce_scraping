#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ffscraper.py - Captura de datos internos y fotos de Fieldforce.

Flujo:
    1) python ffscraper.py login
    2) python ffscraper.py capture --minutes 10
    3) python ffscraper.py download
    4) (opcional) python ffscraper.py api "https://.../api/jobs?page={page}" --pages 20

Requisitos:
    pip install -r requirements.txt
    python -m playwright install chromium
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright, Error as PWError

import difflib
import unicodedata
import httpx
import random
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed


class Throttle:
    """Pausa global compartida cuando el servidor responde 429."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._until = 0.0

    def wait(self) -> None:
        with self._lock:
            delay = self._until - time.time()
        if delay > 0:
            time.sleep(delay)

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._until = max(self._until, time.time() + seconds)


# Consola de Windows: evitar UnicodeEncodeError con mensajes que traen flechas/acentos
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ----------------------------------------------------------------------------
# Configuracion
# ----------------------------------------------------------------------------

ORIGIN = os.getenv("FF_ORIGIN", "https://myaccount.getfieldforce.com")
API = os.getenv("FF_API", "https://myaccountapi.getfieldforce.com")
LOGIN_URL = os.getenv(
    "FF_LOGIN_URL",
    ORIGIN + "/#/user/login?returnUrl=%2Fdashboard",
)
# Pantalla por la que arranca "capture". Cambiala si prefieres otra.
START_URL = os.getenv("FF_START_URL", ORIGIN + "/#/dashboard")

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "sesion.json"          # cookies + localStorage (NO compartir)
PROFILE_DIR = ROOT / "perfil"         # perfil de Chrome persistente (mejor para reCAPTCHA)
CHROME_PROFILE = ROOT / "perfil-cdp"  # perfil de Chrome real usado en modo CDP
OUT = ROOT / "capturas"
JSON_DIR = OUT / "json"
IMG_DIR = OUT / "imagenes"
INDEX = OUT / "index.jsonl"
MANIFEST = OUT / "manifest.csv"

FOTOS = ROOT / "fotos"
FOTOS_MANIFEST = FOTOS / "manifest.csv"
TOKEN_FILE = ROOT / "_token.txt"

IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".tif", ".tiff")
MAX_TEXT_BYTES = 25 * 1024 * 1024


# ----------------------------------------------------------------------------
# Utilidades
# ----------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def ts() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decode_body(raw: bytes) -> str:
    """El API de Fieldforce mezcla UTF-8 y Latin-1; probamos en orden."""
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def safe_name(url: str, fallback: str = "archivo") -> str:
    name = Path(urlparse(url).path).name or fallback
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80]
    return name or fallback


def ext_for(content_type: str, url: str) -> str:
    ct = (content_type or "").lower()
    table = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "image/bmp": ".bmp",
        "image/heic": ".heic",
        "image/heif": ".heic",
        "image/tiff": ".tif",
        "application/pdf": ".pdf",
        "video/mp4": ".mp4",
        "video/mov": ".mov",
        "application/zip": ".zip",
    }
    for key, ext in table.items():
        if key in ct:
            return ext
    ext = Path(urlparse(url).path).suffix.lower()
    return ext if re.fullmatch(r"\.[a-z0-9]{2,5}", ext or "") else ""


def ensure_dirs() -> None:
    for d in (OUT, JSON_DIR, IMG_DIR):
        d.mkdir(parents=True, exist_ok=True)


def append_jsonl(path: Path, entry: dict) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def append_manifest(entry: dict) -> None:
    fields = ["ts", "sha256", "bytes", "content_type", "source", "path", "url"]
    new = not MANIFEST.exists()
    with MANIFEST.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new:
            w.writeheader()
        w.writerow({k: entry.get(k, "") for k in fields})


def save_bytes(data: bytes, content_type: str, url: str, source: str) -> Path | None:
    """Guarda un binario deduplicando por hash. Devuelve la ruta o None si ya existia."""
    if not data:
        return None
    digest = sha256(data)
    ext = ext_for(content_type, url)
    path = IMG_DIR / f"{digest[:20]}{ext}"
    if path.exists():
        return None
    path.write_bytes(data)
    append_manifest(
        {
            "ts": ts(),
            "sha256": digest,
            "bytes": len(data),
            "content_type": content_type,
            "source": source,
            "path": str(path),
            "url": url,
        }
    )
    return path


def require_state() -> None:
    if not STATE.exists():
        sys.exit("No existe sesion.json. Ejecuta primero:  python ffscraper.py login")


def read_index() -> list[dict]:
    if not INDEX.exists():
        return []
    rows = []
    with INDEX.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


# ----------------------------------------------------------------------------
# 1) LOGIN
#
# Dos modos:
#   (por defecto) CDP: abre Chrome REAL, sin flags de automatizacion, y se
#                     conecta por el protocolo de DevTools. Es el unico modo
#                     que pasa reCAPTCHA Enterprise de forma fiable.
#   --playwright:     Chrome lanzado por Playwright con perfil persistente.
#                     Util si no hay Chrome instalado, pero puede fallar el captcha.
# ----------------------------------------------------------------------------

def find_chrome() -> str | None:
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    if local:
        candidates.append(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe")
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def free_port(preferred: int = 9222) -> int:
    for port in range(preferred, preferred + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return preferred


def wait_cdp(port: int, timeout: float = 60.0) -> dict:
    url = f"http://127.0.0.1:{port}/json/version"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            time.sleep(0.4)
    raise RuntimeError(f"Chrome no abrio el puerto de depuracion {port}")


def attach_token_capture(context, page) -> dict:
    """Escucha /api/Login y guarda el JWT en _token.txt."""
    capturado: dict = {}

    def on_response(resp) -> None:
        try:
            if "/api/Login" in resp.url and resp.request.method == "POST":
                data = json.loads(decode_body(resp.body()))
                token = data.get("Token")
                if token:
                    capturado["token"] = token
                    TOKEN_FILE.write_text(token, encoding="utf-8")
                    log("Token capturado y guardado en _token.txt")
        except Exception:
            pass

    context.on("response", on_response)
    return capturado


def _token_desde_localstorage(page) -> None:
    try:
        token = page.evaluate("() => localStorage.getItem('token')")
        if token:
            TOKEN_FILE.write_text(token, encoding="utf-8")
            log("Token leido de localStorage y guardado en _token.txt")
    except Exception:
        pass


def _login_cdp(args) -> None:
    chrome = find_chrome()
    if not chrome:
        log("No encontre Chrome instalado; usando el modo Playwright.")
        return _login_playwright(args)

    CHROME_PROFILE.mkdir(parents=True, exist_ok=True)
    port = free_port(9222)
    cmd = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={CHROME_PROFILE}",
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
        LOGIN_URL,
    ]
    log(f"Abriendo Chrome real (CDP en el puerto {port})...")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        info = wait_cdp(port)
        log(f"Conectado a {info.get('Browser', 'Chrome')}")

        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            pages = [pg for pg in context.pages if "getfieldforce" in pg.url]
            page = pages[0] if pages else (context.pages[0] if context.pages else context.new_page())

            if args.verbose:
                page.on("console", lambda m: log(f"CONSOLE {m.type}: {m.text[:300]}") if m.type == "error" else None)
                page.on("requestfailed", lambda r: log(f"FALLO RED {r.failure}  {r.url[:200]}"))

            page.wait_for_timeout(1500)
            attach_token_capture(context, page)
            print()
            print("=" * 70)
            print("  CHROME REAL ABIERTO (sin flags de automatizacion).")
            print("  Inicia sesion y resuelve el captcha como en tu dia a dia.")
            print("=" * 70)
            print()
            try:
                input("  Cuando ya estes dentro del dashboard, pulsa ENTER aqui... ")
            except (EOFError, KeyboardInterrupt):
                pass

            print(f"  URL actual: {page.url}")
            try:
                print(f"  navigator.webdriver: {page.evaluate('() => navigator.webdriver')}")
            except Exception:
                pass
            _token_desde_localstorage(page)
            context.storage_state(path=str(STATE))
            browser.close()
    finally:
        try:
            proc.terminate()
        except Exception:
            pass

    log(f"Sesion guardada en: {STATE}")
    log("Siguiente paso:  python ffscraper.py capture --minutes 10")


def launch_human(p, headless: bool):
    """
    Chrome lanzado por Playwright con perfil persistente.
    Plan B: no pasa el captcha de forma fiable.
    """
    base = dict(
        headless=headless,
        ignore_default_args=["--enable-automation"],
        args=[
            "--disable-blink-features=AutomationControlled",
            "--start-maximized",
        ],
        no_viewport=True,
    )

    last_error = None
    for channel in ("chrome", "msedge", None):
        try:
            opts = dict(base)
            if channel:
                opts["channel"] = channel
            context = p.chromium.launch_persistent_context(str(PROFILE_DIR), **opts)
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            log(f"Navegador: {channel or 'Chromium de Playwright'}  |  perfil: {PROFILE_DIR}")
            return context
        except PWError as exc:
            last_error = exc
            log(f"No se pudo abrir {channel or 'Chromium'}: {str(exc).splitlines()[0]}")

    raise last_error  # type: ignore[misc]


def launch_with_state(p, headless: bool):
    """Navegador limpio que toma las cookies de sesion.json (para capturar)."""
    last_error = None
    for channel in ("chrome", "msedge", None):
        try:
            opts = dict(
                headless=headless,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )
            if channel:
                opts["channel"] = channel
            browser = p.chromium.launch(**opts)
            context = browser.new_context(
                storage_state=str(STATE),
                viewport=None if not headless else {"width": 1440, "height": 900},
            )
            log(f"Navegador: {channel or 'Chromium de Playwright'}")
            return browser, context
        except PWError as exc:
            last_error = exc
            log(f"No se pudo abrir {channel or 'Chromium'}: {str(exc).splitlines()[0]}")

    raise last_error  # type: ignore[misc]


def _login_playwright(args) -> None:
    ensure_dirs()
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context = launch_human(p, headless=False)
        page = context.pages[0] if context.pages else context.new_page()

        if args.verbose:
            page.on("console", lambda m: log(f"CONSOLE {m.type}: {m.text[:300]}") if m.type == "error" else None)
            page.on("requestfailed", lambda r: log(f"FALLO RED {r.failure}  {r.url[:200]}"))

        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)
        attach_token_capture(context, page)

        print()
        print("=" * 70)
        print("  VENTANA ABIERTA: inicia sesion manualmente (usuario, clave, 2FA).")
        print("  Resuelve el captcha con calma, como en un navegador normal.")
        print("=" * 70)
        print()
        try:
            input("  Cuando ya estes dentro del dashboard, pulsa ENTER aqui... ")
        except (EOFError, KeyboardInterrupt):
            pass

        print(f"  URL actual: {page.url}")
        context.storage_state(path=str(STATE))
        context.close()

    log(f"Sesion guardada en: {STATE}")
    log("Ya puedes ejecutar:  python ffscraper.py capture --minutes 10")


def cmd_login(args) -> None:
    ensure_dirs()
    if args.playwright:
        _login_playwright(args)
    else:
        _login_cdp(args)


# ----------------------------------------------------------------------------
# 2) CAPTURA: graba JSON e imagenes mientras navegas
# ----------------------------------------------------------------------------

def build_handler(stats: dict, opts):
    def on_response(resp) -> None:
        try:
            req = resp.request
            rtype = req.resource_type
            url = resp.url
            status = resp.status
            ctype = (resp.headers.get("content-type") or "").lower()

            if url.startswith(("data:", "blob://")) and rtype not in ("image", "media"):
                return

            # --- JSON de la API ---
            if rtype in ("xhr", "fetch") and status < 400 and "image" not in ctype:
                try:
                    raw = resp.body()
                except Exception:
                    return
                if not raw or len(raw) > MAX_TEXT_BYTES:
                    return
                text = decode_body(raw)
                if text.lstrip()[:1] not in "{[":
                    return
                name = f"{sha256(text.encode('utf-8'))[:16]}_{safe_name(url, 'api')}.json"
                path = JSON_DIR / name
                if path.exists():
                    return
                path.write_text(text, encoding="utf-8")
                append_jsonl(
                    INDEX,
                    {
                        "ts": ts(),
                        "kind": "json",
                        "url": url,
                        "method": req.method,
                        "status": status,
                        "content_type": ctype,
                        "path": str(path),
                        "has_auth_header": bool(req.headers.get("authorization")),
                    },
                )
                stats["json"] += 1
                log(f"JSON  {status}  {url}")
                return

            # --- Imagenes / adjuntos (incluye blob: y URLs firmadas) ---
            is_media = rtype in ("image", "media") or ctype.startswith(("image/", "video/")) \
                or ctype in ("application/pdf", "application/octet-stream")
            if is_media and not opts.no_images:
                try:
                    body = resp.body()
                except Exception:
                    return
                if len(body) < opts.min_bytes:
                    return
                saved = save_bytes(body, ctype, url, "captura")
                if saved:
                    stats["img"] += 1
                    log(f"IMG   {len(body) // 1024:>7} KB  {saved.name}  <-  {url}")
                    append_jsonl(
                        INDEX,
                        {
                            "ts": ts(),
                            "kind": "image",
                            "url": url,
                            "method": req.method,
                            "status": status,
                            "content_type": ctype,
                            "path": str(saved),
                        },
                    )
        except PWError:
            return
        except Exception as exc:  # nunca romper el handler por un recurso raro
            if opts.verbose:
                log(f"  (omitido: {exc})")

    return on_response


def cmd_capture(args) -> None:
    require_state()
    ensure_dirs()
    stats = {"json": 0, "img": 0}
    deadline = time.monotonic() + (args.minutes * 60) if args.minutes else None

    with sync_playwright() as p:
        browser, context = launch_with_state(p, args.headless)
        context.on("response", build_handler(stats, args))
        page = context.new_page()
        page.goto(START_URL, wait_until="domcontentloaded")

        log("Navega por la app: abre las listas, los registros y cada foto a tamano completo.")
        log("Pulsa Ctrl+C para terminar." + (f"  (auto-stop en {args.minutes} min)" if args.minutes else ""))

        try:
            while True:
                if page.is_closed():
                    log("La pestana se cerro. Terminando captura.")
                    break
                if deadline and time.monotonic() > deadline:
                    log("Tiempo cumplido.")
                    break
                page.wait_for_timeout(1000)
        except KeyboardInterrupt:
            log("Captura detenida por el usuario.")
        finally:
            try:
                context.storage_state(path=str(STATE))  # renueva cookies/tokens
            except Exception:
                pass
            browser.close()

    log(f"Captura terminada: {stats['json']} JSON, {stats['img']} imagenes.")
    log(f"Revisa: {OUT}")
    log("Siguiente paso:  python ffscraper.py download")


# ----------------------------------------------------------------------------
# 3) DESCUBRIR URLs de fotos dentro de los JSON capturados
# ----------------------------------------------------------------------------

def looks_like_media_url(s: str) -> bool:
    low = s.lower()
    if not low.startswith(("http://", "https://", "/")):
        return False
    path = low.split("?", 1)[0]
    if path.endswith(IMG_EXT):
        return True
    return any(k in low for k in ("/photo", "/image", "/media/", "/files/", "/attachment", "/download"))


def walk_strings(obj, out: list[str]) -> None:
    if isinstance(obj, dict):
        for value in obj.values():
            walk_strings(value, out)
    elif isinstance(obj, list):
        for value in obj:
            walk_strings(value, out)
    elif isinstance(obj, str):
        out.append(obj)


def collect_media_urls() -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    # Ya descargadas en la fase de captura: no repetir
    for row in read_index():
        if row.get("kind") == "image":
            seen.add(row.get("url", ""))

    for row in read_index():
        if row.get("kind") != "json":
            continue
        path = Path(row.get("path", ""))
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        strings: list[str] = []
        walk_strings(data, strings)
        for s in strings:
            if s in seen or not looks_like_media_url(s):
                continue
            seen.add(s)
            urls.append(urljoin(ORIGIN + "/", s))

    return urls


# ----------------------------------------------------------------------------
# 4) DESCARGA con la sesion guardada (sin abrir navegador)
# ----------------------------------------------------------------------------

def cmd_download(args) -> None:
    require_state()
    ensure_dirs()
    urls = collect_media_urls() if args.from_json else []

    if not urls:
        log("No encontre URLs de fotos en los JSON capturados.")
        log("Sugerencia: ejecuta 'capture' y abre cada foto; o usa 'api' con el endpoint de listado.")
        return

    if args.limit:
        urls = urls[: args.limit]

    log(f"Descargando {len(urls)} recursos...")
    ok = fail = dup = 0

    with sync_playwright() as p:
        req = p.request.new_context(
            storage_state=str(STATE),
            extra_http_headers={
                "Referer": ORIGIN + "/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
        )
        for i, url in enumerate(urls, 1):
            try:
                resp = req.get(url, timeout=90_000)
            except PWError as exc:
                fail += 1
                log(f"[{i}/{len(urls)}] ERROR  {exc.__class__.__name__}  {url}")
                continue

            if not resp.ok:
                fail += 1
                log(f"[{i}/{len(urls)}] HTTP {resp.status}  {url}")
                if resp.status in (401, 403):
                    log("  -> Sesion caducada. Ejecuta: python ffscraper.py login")
                    break
                continue

            body = resp.body()
            if len(body) < args.min_bytes:
                dup += 1
                continue

            saved = save_bytes(body, resp.headers.get("content-type", ""), url, "download")
            if saved:
                ok += 1
                log(f"[{i}/{len(urls)}] OK  {len(body) // 1024:>7} KB  {saved.name}")
            else:
                dup += 1

            time.sleep(args.delay)

    log(f"Listo. Nuevas: {ok} | Duplicadas/pequenas: {dup} | Fallidas: {fail}")
    log(f"Carpeta: {IMG_DIR}")


# ----------------------------------------------------------------------------
# 5) API directa (cuando ya conoces el endpoint)
# ----------------------------------------------------------------------------

def cmd_api(args) -> None:
    require_state()
    ensure_dirs()

    if args.pages and "{page}" in args.url:
        urls = [args.url.replace("{page}", str(i)) for i in range(args.start, args.start + args.pages)]
    else:
        urls = [args.url]

    with sync_playwright() as p:
        req = p.request.new_context(
            storage_state=str(STATE),
            extra_http_headers={"Referer": ORIGIN + "/", "Accept": "application/json"},
        )
        for n, url in enumerate(urls, 1):
            resp = req.get(url, timeout=90_000)
            if not resp.ok:
                log(f"[{n}] HTTP {resp.status}  {url}")
                if resp.status in (401, 403):
                    log("  -> Sesion caducada. Ejecuta: python ffscraper.py login")
                    break
                continue

            text = decode_body(resp.body())
            name = f"api_{sha256(text.encode('utf-8'))[:16]}_{safe_name(url, 'api')}.json"
            path = JSON_DIR / name
            path.write_text(text, encoding="utf-8")
            append_jsonl(
                INDEX,
                {"ts": ts(), "kind": "json", "url": url, "method": "GET",
                 "status": resp.status, "content_type": "application/json", "path": str(path)},
            )
            log(f"[{n}/{len(urls)}] OK  {len(text) // 1024} KB  ->  {path.name}")

            if args.show > 0:
                try:
                    pretty = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
                except Exception:
                    pretty = text
                print(pretty[: args.show])
                print("...\n")

    log("Siguiente paso:  python ffscraper.py download")


# ----------------------------------------------------------------------------
# 5-bis) IMPORTAR SESION desde tu Chrome normal (sin captcha)
# ----------------------------------------------------------------------------

def _from_editor(c: dict) -> dict:
    same = str(c.get("sameSite", "Lax")).lower()
    same_map = {"no_restriction": "None", "none": "None", "lax": "Lax",
                "strict": "Strict", "unspecified": "Lax"}
    exp = c.get("expirationDate")
    return {
        "name": c.get("name", ""),
        "value": c.get("value", ""),
        "domain": c.get("domain") or "myaccount.getfieldforce.com",
        "path": c.get("path") or "/",
        "expires": int(exp) if exp else -1,
        "httpOnly": bool(c.get("httpOnly", True)),
        "secure": bool(c.get("secure", True)),
        "sameSite": same_map.get(same, "Lax"),
    }


def _from_header(text: str) -> list[dict]:
    """Parsea el header 'Cookie: a=1; b=2' copiado de DevTools."""
    out = []
    for chunk in text.replace("\r", "").replace("\n", ";").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, _, value = chunk.partition("=")
        out.append({
            "name": name.strip(),
            "value": value.strip(),
            "domain": "myaccount.getfieldforce.com",
            "path": "/",
            "expires": -1,
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        })
    return out


def check_session() -> bool:
    """Abre el dashboard en headless con sesion.json y comprueba si sigue logueado."""
    with sync_playwright() as p:
        browser, context = launch_with_state(p, headless=True)
        page = context.new_page()
        page.goto(START_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(6000)
        final = page.url
        log(f"URL final: {final}")
        ok = "login" not in final.lower()
        if ok:
            log("SESION VALIDA.")
            context.storage_state(path=str(STATE))
        else:
            log("SESION NO VALIDA (redirige al login). Revisa las cookies o importa tambien localStorage.")
        browser.close()
        return ok


def cmd_import(args) -> None:
    ensure_dirs()
    path = Path(args.file)
    if not path.exists():
        sys.exit(f"No existe el archivo: {path}")

    raw = path.read_text(encoding="utf-8", errors="ignore").strip()
    cookies: list[dict] = []
    origins: list[dict] = []

    looks_json = path.suffix.lower() == ".json" or raw.startswith(("{", "["))
    if looks_json:
        data = json.loads(raw)
        if isinstance(data, dict) and "cookies" in data:
            cookies = data.get("cookies", [])
            origins = data.get("origins", [])
        else:
            cookies = [_from_editor(c) for c in data]
    else:
        cookies = _from_header(raw)

    if args.localstorage:
        ls_path = Path(args.localstorage)
        if not ls_path.exists():
            sys.exit(f"No existe {ls_path}. Ese paso es opcional: solo se usa si la sesion no queda valida.")
        ls = json.loads(ls_path.read_text(encoding="utf-8"))
        if isinstance(ls, dict):
            items = [{"name": k, "value": str(v)} for k, v in ls.items()]
        else:
            items = ls
        origins = [{"origin": args.origin, "localStorage": items}]

    if not cookies and not origins:
        sys.exit("No encontre cookies ni localStorage en el archivo.")

    STATE.write_text(
        json.dumps({"cookies": cookies, "origins": origins}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    log(f"Importadas {len(cookies)} cookies y {len(origins)} origen(es) de localStorage.")

    if args.check:
        check_session()


# ----------------------------------------------------------------------------
# 6) FOTOS: recorre las ordenes de trabajo y descarga su galeria completa
# ----------------------------------------------------------------------------

def _jwt_info(tok: str) -> dict:
    try:
        part = tok.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part).decode("utf-8"))
    except Exception:
        return {}


def resolve_token(explicit: str | None = None) -> str:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    if TOKEN_FILE.exists():
        candidates.append(TOKEN_FILE.read_text(encoding="utf-8").strip())
    for row in reversed(read_index()):
        if row.get("kind") == "json" and row.get("url", "").endswith("/api/Login"):
            try:
                data = json.loads(Path(row["path"]).read_text(encoding="utf-8"))
                if data.get("Token"):
                    candidates.append(data["Token"])
            except Exception:
                continue

    now = time.time()
    for tok in candidates:
        if tok and _jwt_info(tok).get("exp", 0) > now:
            TOKEN_FILE.write_text(tok, encoding="utf-8")
            return tok
    sys.exit("No hay token valido. Vuelve a ejecutar: python ffscraper.py login")


def _api_ctx(p, tok: str):
    return p.request.new_context(
        storage_state=str(STATE),
        extra_http_headers={
            "Token": tok,
            "Authorization": f"Bearer {tok}",
            "Referer": ORIGIN + "/",
        },
    )


def _session_fields(tok: str) -> dict:
    info = _jwt_info(tok)
    return {
        "Email": info.get("sub", ""),
        "EmployeeId": int(info.get("id", 0) or 0),
        "LanguageId": 1,
        "TimeZoneOffset": 300,
    }


def _post_json(req, path: str, payload: dict) -> dict:
    last_error = None
    for attempt in range(1, 4):
        try:
            resp = req.post(
                API + path,
                data=json.dumps(payload),
                headers={"Content-Type": "application/json"},
                timeout=120_000,
            )
            if not resp.ok:
                raise RuntimeError(f"HTTP {resp.status} en {path}")
            return json.loads(decode_body(resp.body()))
        except PWError as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(1.5 * attempt)
    raise last_error  # type: ignore[misc]


def append_fotos_manifest(entry: dict) -> None:
    fields = ["ts", "work_order", "token_id", "media_id", "question_id", "tag",
              "file_name", "file_path", "declared_size_kb", "bytes", "sha256", "local_path"]
    new = not FOTOS_MANIFEST.exists()
    with FOTOS_MANIFEST.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new:
            w.writeheader()
        w.writerow({k: entry.get(k, "") for k in fields})


def _dashboard_defaults(req, tok: str) -> tuple[int, int]:
    try:
        d = _post_json(req, "/api/WorkOrder/GetDashboardDefaultData", dict(_session_fields(tok)))
        return int(d.get("DefaultTicketTypeId") or 130), int(d.get("DefaultDateRangeFilterId") or 1)
    except Exception:
        return 130, 1


def _norm_texto(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.lower().split())


def resolver_ticket_type(req, tok: str, valor) -> int | None:
    """Acepta un id (127) o un nombre, tolerando acentos y mayusculas."""
    if valor is None or valor == "":
        return None
    try:
        return int(valor)
    except (TypeError, ValueError):
        pass

    d = _post_json(req, "/api/WorkOrder/GetDashboardDefaultData", dict(_session_fields(tok)))
    objetivo = _norm_texto(valor)
    pares: list[tuple[str, int]] = []
    for w in d.get("WorkOrderTypes") or []:
        try:
            for f in json.loads(w.get("FilterJSON") or "[]"):
                for item in f.get("SelectionItems") or []:
                    nombre = str(item.get("Value", "")).strip()
                    if nombre:
                        pares.append((nombre, int(item.get("Key"))))
        except Exception:
            continue

    for nombre, key in pares:
        if _norm_texto(nombre) == objetivo:
            return key

    candidatos = [(n, k) for n, k in pares
                  if objetivo in _norm_texto(n) or _norm_texto(n) in objetivo]
    if len(candidatos) == 1:
        return candidatos[0][1]
    if len(candidatos) > 1:
        raise RuntimeError("Varios tipos coinciden: " +
                           ", ".join(f"{n} ({k})" for n, k in candidatos))

    # ultimo recurso: similitud (tolera plurales, tildes, palabras faltantes)
    puntajes = sorted(
        ((difflib.SequenceMatcher(None, objetivo, _norm_texto(n)).ratio(), n, k)
         for n, k in pares),
        reverse=True,
    )
    if puntajes:
        mejor, segundo = puntajes[0][0], (puntajes[1][0] if len(puntajes) > 1 else 0)
        if mejor >= 0.85 and mejor - segundo >= 0.03:
            return puntajes[0][2]
        if mejor >= 0.85:
            raise RuntimeError("Varios tipos se parecen: " +
                               ", ".join(f"{n} ({k})" for _, n, k in puntajes[:3]))

    raise RuntimeError("No encontre el tipo '{}'. Disponibles: {}".format(
        valor, ", ".join(sorted({n for n, _ in pares}))))


def nombre_tipo(req, tok: str, tipo_id: int) -> str:
    try:
        d = _post_json(req, "/api/WorkOrder/GetDashboardDefaultData", dict(_session_fields(tok)))
        for w in d.get("WorkOrderTypes") or []:
            for f in json.loads(w.get("FilterJSON") or "[]"):
                for item in f.get("SelectionItems") or []:
                    if int(item.get("Key", -1)) == int(tipo_id):
                        return str(item.get("Value") or tipo_id)
    except Exception:
        pass
    return str(tipo_id)


def resolver_workflow(req, tok: str, valor):
    """Devuelve (filtro_listo_para_Filters, nombre) para un workflow por nombre o id."""
    if valor is None or valor == "":
        return None, None

    d = _post_json(req, "/api/WorkOrder/GetDashboardDefaultData", dict(_session_fields(tok)))
    pares = []
    for w in d.get("Workflows") or []:
        nombre = str(w.get("Value", "")).strip()
        if not nombre:
            continue
        pares.append((nombre, int(w.get("Key")), w.get("FilterJSON")))

    try:
        vid = int(valor)
        for nombre, key, fj in pares:
            if key == vid:
                return json.loads(fj), nombre
    except (TypeError, ValueError):
        pass

    objetivo = _norm_texto(valor)
    for nombre, key, fj in pares:
        if _norm_texto(nombre) == objetivo:
            return json.loads(fj), nombre

    candidatos = [(n, k, f) for n, k, f in pares
                  if objetivo in _norm_texto(n) or _norm_texto(n) in objetivo]
    if len(candidatos) == 1:
        return json.loads(candidatos[0][2]), candidatos[0][0]
    if len(candidatos) > 1:
        raise RuntimeError("Varios workflows coinciden: " +
                           ", ".join(f"{n} ({k})" for n, k, _ in candidatos))

    puntajes = sorted(
        ((difflib.SequenceMatcher(None, objetivo, _norm_texto(n)).ratio(), n, k, f)
         for n, k, f in pares),
        reverse=True,
    )
    if puntajes:
        mejor, segundo = puntajes[0][0], (puntajes[1][0] if len(puntajes) > 1 else 0)
        if mejor >= 0.85 and mejor - segundo >= 0.03:
            return json.loads(puntajes[0][3]), puntajes[0][1]
        if mejor >= 0.85:
            raise RuntimeError("Varios workflows se parecen: " +
                               ", ".join(f"{n} ({k})" for _, n, k, _ in puntajes[:3]))

    raise RuntimeError("No encontre el workflow '{}'. Disponibles: {}".format(
        valor, ", ".join(sorted({n for n, _, _ in pares}))))


def fetch_work_orders(req, tok: str, pages: int = 0, page_size: int = 100,
                      ticket_type: int | None = None,
                      filters: list | None = None) -> list[dict]:
    if filters:
        tipo, rango = 0, 1
    elif ticket_type:
        tipo, rango = int(ticket_type), 1
    else:
        tipo, rango = _dashboard_defaults(req, tok)
    log(f"  tipo de orden: TicketTypeId {tipo} | DateRangeFilterId {rango}"
        + (" | filtro por workflow" if filters else ""))
    base = {
        "IsAdvanceSearch": False, "Filters": filters or [], "SearchQuery": "",
        "SearchResultId": 0, "PageSize": page_size, "ModuleId": 4,
        "SortIndex": 1, "SortOrder": "desc", "CallingSource": None,
        "SearchCategoryId": 0, "SearchId": 0, "CategoryId": 11,
        "TicketTypeId": tipo, "DateRangeFilterId": rango,
        **_session_fields(tok),
    }
    out: list[dict] = []
    total = 0
    page = 0
    while True:
        data = _post_json(req, "/api/WorkOrder/GetWorkOrderList", dict(base, PageNumber=page))
        items = data.get("WorkOrders") or []
        total = data.get("TotalCount", 0)
        if not items:
            break
        out.extend(items)
        page += 1
        log(f"  listado: pagina {page}  ({len(out)}/{total})")
        if pages and page >= pages:
            break
        if total and len(out) >= total:
            break
        time.sleep(0.15)
    return out


def get_ticket_responses(req, tok: str, token_id: int) -> dict:
    payload = {
        "TokenId": token_id, "SiteId": 0, "SectionId": 0, "SubsectionId": 0,
        "FetchResponses": 1, "FetchSectionsAndImages": 1,
        "FetchQuestionsForFirst": 1, "FilterActionId": 0,
        **_session_fields(tok),
    }
    return _post_json(req, "/api/Ticket/GetTicketResponses", payload)


def download_work_order(req, tok: str, wo: dict, min_bytes: int, delay: float,
                        only_images: bool = False) -> tuple[int, int]:
    token_id = int(wo.get("TokenId") or 0)
    number = wo.get("WorkOrderNumber") or f"WO_{token_id}"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(number))
    folder = FOTOS / safe
    folder.mkdir(parents=True, exist_ok=True)

    data = get_ticket_responses(req, tok, token_id)
    (folder / "respuestas.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    ok = skip = 0
    for item in data.get("Gallery") or []:
        file_path = item.get("FilePath")
        if not file_path:
            continue
        if only_images:
            category = int(item.get("MediaCategoryId") or 0)
            ext = Path(str(item.get("FileName") or file_path)).suffix.lower()
            if category and category != 1:
                continue
            if not category and ext not in IMG_EXT:
                continue
        name = re.sub(r"[^A-Za-z0-9._-]+", "_",
                      str(item.get("FileName") or Path(str(file_path)).name))
        dest = folder / name
        if dest.exists() and dest.stat().st_size > 0:
            skip += 1
            continue

        url = f"{API}/Image/GetMediaWithJWT?jwt={tok}&path={file_path}"
        try:
            resp = req.get(url, timeout=180_000)
        except PWError as exc:
            log(f"    error {type(exc).__name__}: {file_path}")
            continue
        if not resp.ok:
            log(f"    HTTP {resp.status}: {file_path}")
            continue
        body = resp.body()
        if len(body) < min_bytes:
            continue

        dest.write_bytes(body)
        ok += 1
        append_fotos_manifest({
            "ts": ts(), "work_order": number, "token_id": token_id,
            "media_id": item.get("MediaId", ""), "question_id": item.get("QuestionId", ""),
            "tag": item.get("Tag", ""), "file_name": name, "file_path": file_path,
            "declared_size_kb": item.get("FileSize", ""), "bytes": len(body),
            "sha256": sha256(body), "local_path": str(dest),
        })
        log(f"    OK  {len(body) // 1024:>6} KB  {safe}/{name}")
        time.sleep(delay)

    return ok, skip


def cmd_photos(args) -> None:
    require_state()
    FOTOS.mkdir(parents=True, exist_ok=True)
    tok = resolve_token(args.jwt)
    info = _jwt_info(tok)
    hours = (info.get("exp", 0) - time.time()) / 3600
    log(f"Token de {info.get('sub', '?')} | valido {hours:.1f} h")

    with sync_playwright() as p:
        req = _api_ctx(p, tok)

        if args.all:
            wos = fetch_work_orders(req, tok, pages=args.pages)
        elif args.token_id:
            wos = [{"TokenId": t} for t in args.token_id]
        else:
            seen: dict[int, str] = {}
            for row in read_index():
                if row.get("kind") != "json":
                    continue
                try:
                    data = json.loads(Path(row["path"]).read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(data, dict):
                    for w in data.get("WorkOrders") or []:
                        if w.get("TokenId"):
                            seen[int(w["TokenId"])] = w.get("WorkOrderNumber", "")
            wos = [{"TokenId": t, "WorkOrderNumber": n} for t, n in sorted(seen.items())]

        if args.limit:
            wos = wos[: args.limit]
        if not wos:
            log("No hay ordenes para procesar. Usa --all o --token-id.")
            return

        log(f"Ordenes a procesar: {len(wos)}")
        if args.dry_run:
            for wo in wos:
                print(f"  {wo.get('WorkOrderNumber', wo.get('TokenId')):12} TokenId={wo.get('TokenId')}")
            return

        total_ok = total_skip = 0
        for i, wo in enumerate(wos, 1):
            tid = wo.get("TokenId")
            num = wo.get("WorkOrderNumber") or tid
            log(f"[{i}/{len(wos)}] {num}  (TokenId {tid})")
            try:
                ok, skip = download_work_order(req, tok, wo, args.min_bytes, args.delay)
                total_ok += ok
                total_skip += skip
                if not ok and not skip:
                    log("    sin fotos")
            except Exception as exc:
                log(f"    fallo: {str(exc).splitlines()[0]}")
            time.sleep(args.wo_delay)

    log(f"Listo: {total_ok} fotos nuevas, {total_skip} ya existentes.")
    log(f"Carpeta: {FOTOS}")


def get_survey(req, tok: str, token_id: int, subsection_id: int = 0,
               first: int = 0) -> dict:
    payload = {
        "TokenId": token_id, "SiteId": 0, "SectionId": 0,
        "SubsectionId": subsection_id, "FetchResponses": 1,
        "FetchSectionsAndImages": 1, "FetchQuestionsForFirst": first,
        "FilterActionId": 0, **_session_fields(tok),
    }
    return _post_json(req, "/api/Ticket/GetTicketResponses", payload)


MAP_FILE = ROOT / "mapa_preguntas.json"


def load_question_map() -> dict:
    if MAP_FILE.exists():
        try:
            return json.loads(MAP_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_question_map(mapping: dict) -> None:
    MAP_FILE.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")


PROGRESO = ROOT / "progreso_scraping.csv"
CAMPOS_PROGRESO = ["ts", "order", "token_id", "status", "mode",
                   "questions", "responses", "media_total", "media_ok",
                   "media_skip", "seconds", "error"]


def append_progress(row: dict) -> None:
    """Escribe una linea y la fuerza a disco. Sobrevive a cortes de luz."""
    nuevo = not PROGRESO.exists()
    with PROGRESO.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_PROGRESO)
        if nuevo:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in CAMPOS_PROGRESO})
        f.flush()
        os.fsync(f.fileno())


def load_progress() -> dict[str, dict]:
    """Devuelve el ultimo estado registrado por orden."""
    ultimo: dict[str, dict] = {}
    if not PROGRESO.exists():
        return ultimo
    with PROGRESO.open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("order"):
                ultimo[r["order"]] = r
    return ultimo


def con_reintentos(fn, intentos: int = 3, base: float = 2.0):
    last = None
    for i in range(1, intentos + 1):
        try:
            return fn()
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            last = exc
            msg = str(exc).lower()
            if any(x in msg for x in ("401", "403", "invalid api key", "jwt")):
                raise
            if i < intentos:
                espera = base * (2 ** (i - 1))
                log(f"    reintento {i}/{intentos - 1} en {espera:.0f}s: {str(exc).splitlines()[0][:120]}")
                time.sleep(espera)
    raise last  # type: ignore[misc]


def descargar_media_orden(req, tok: str, number: str, gallery: list,
                          delay: float = 0.0, min_bytes: int = 0,
                          workers: int = 6, token_id: int = 0,
                          faltantes_path: Path | None = None) -> dict:
    """Descarga las imagenes/videos en paralelo. Reanudable por archivo existente."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", number)
    folder = FOTOS / safe / "media"
    folder.mkdir(parents=True, exist_ok=True)

    pendientes: list[tuple[str, Path]] = []
    skip = 0
    for g in gallery:
        file_path = g.get("FilePath")
        if not file_path:
            continue
        name = re.sub(r"[^A-Za-z0-9._-]+", "_",
                      str(g.get("FileName") or Path(str(file_path)).name))
        dest = folder / name
        if dest.exists() and dest.stat().st_size > 0:
            skip += 1
            continue
        pendientes.append((file_path, dest))

    total = len(pendientes)
    headers = {
        "Token": tok,
        "Authorization": f"Bearer {tok}",
        "Referer": ORIGIN + "/",
    }
    throttle = Throttle()

    def bajar(client, file_path: str, dest: Path) -> tuple[str, str]:
        url = f"{API}/Image/GetMediaWithJWT?jwt={tok}&path={file_path}"
        part = dest.with_name(dest.name + ".part")
        last = ""
        for intento in range(1, 6):
            throttle.wait()
            try:
                with client.stream("GET", url) as r:
                    if r.status_code == 404:
                        return "missing", "HTTP 404 (no existe en el servidor)"
                    if r.status_code == 429:
                        retry_after = r.headers.get("retry-after", "")
                        pausa = float(retry_after) if retry_after.replace(".", "").isdigit() \
                            else min(60.0, 5.0 * intento)
                        throttle.pause(pausa + random.uniform(0, 2))
                        last = "HTTP 429 (rate limit)"
                        continue
                    if r.status_code != 200:
                        last = f"HTTP {r.status_code}"
                        if r.status_code in (401, 403):
                            return "fail", last
                        raise RuntimeError(last)
                    with part.open("wb") as f:
                        for chunk in r.iter_bytes(65536):
                            f.write(chunk)
                size = part.stat().st_size
                if size == 0 or (min_bytes and size < min_bytes):
                    part.unlink(missing_ok=True)
                    last = "archivo vacio o demasiado pequeno"
                    raise RuntimeError(last)
                os.replace(part, dest)
                return "ok", ""
            except Exception as exc:
                last = str(exc).splitlines()[0][:120]
                part.unlink(missing_ok=True)
                if intento < 5:
                    time.sleep(min(30.0, 1.5 * intento) + random.uniform(0, 1))
        return "fail", last

    ok = fail = missing = 0
    errores: list[str] = []
    faltantes_items: list[tuple[str, str, str]] = []
    if pendientes:
        limits = httpx.Limits(max_connections=workers, max_keepalive_connections=workers)
        with httpx.Client(headers=headers, timeout=180.0, limits=limits,
                          follow_redirects=True) as client:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futuros = {pool.submit(bajar, client, fp, dest): (fp, dest)
                           for fp, dest in pendientes}
                for i, fut in enumerate(as_completed(futuros), 1):
                    fp, dest = futuros[fut]
                    estado, error = fut.result()
                    if estado == "ok":
                        ok += 1
                    elif estado == "missing":
                        missing += 1
                        faltantes_items.append((dest.name, fp, error))
                    else:
                        fail += 1
                        errores.append(f"{dest.name}: {error}")
                    if i % 25 == 0 or i == total:
                        log(f"    media {i}/{total}  (ok {ok}, faltan {missing}, fallos {fail})")

    nuevos_faltantes = registrar_faltantes(
        faltantes_path or FALTANTES_CSV, number, token_id, faltantes_items)

    return {"ok": ok, "skip": skip, "fail": fail, "missing": missing,
            "nuevos_faltantes": nuevos_faltantes,
            "total": len(gallery), "errores": errores}


ORDENES_CSV = ROOT / "ordenes.csv"
FALTANTES_CSV = ROOT / "faltantes.csv"


def registrar_faltantes(path: Path, order: str, token_id: int, items: list) -> int:
    """Registra faltantes sin duplicar (misma orden + mismo file_path)."""
    existentes: set[tuple[str, str]] = set()
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                existentes.add((r.get("order", ""), r.get("file_path", "")))

    nuevos = [(n, p, m) for n, p, m in items if (order, p) not in existentes]
    if not nuevos:
        return 0

    campos = ["ts", "order", "token_id", "file_name", "file_path", "motivo"]
    nuevo_archivo = not path.exists()
    with path.open("a", newline="",
                   encoding="utf-8-sig" if nuevo_archivo else "utf-8") as f:
        w = csv.DictWriter(f, fieldnames=campos)
        if nuevo_archivo:
            w.writeheader()
        for n, p, m in nuevos:
            w.writerow({"ts": ts(), "order": order, "token_id": token_id,
                        "file_name": n, "file_path": p, "motivo": m})
    return len(nuevos)


CAMPOS_ORDEN = ["number", "token_id", "location", "workflow", "type",
                "planned_date", "status", "created_by", "created_on",
                "completed_date", "assigned_to", "assignee_departments",
                "description", "last_activity_on", "last_activity_by",
                "rejected_by_reviewer1", "rejected_on", "review_status",
                "accepted_reviewer1", "rejected_reviewer1",
                "accepted_reviewer2", "rejected_reviewer2",
                "timeline_last", "actualizado",
                "task_type_form", "task_summary", "project", "timeline"]


def actualizar_ordenes_csv(row: dict) -> None:
    """Inserta/actualiza una fila en el ordenes.csv global sin duplicar."""
    existentes: dict[str, dict] = {}
    if ORDENES_CSV.exists():
        with ORDENES_CSV.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                if r.get("number"):
                    existentes[r["number"]] = {k: r.get(k, "") for k in CAMPOS_ORDEN}
    existentes[row["number"]] = row
    tmp = ORDENES_CSV.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_ORDEN)
        w.writeheader()
        w.writerows(existentes.values())
    os.replace(tmp, ORDENES_CSV)



def fmt_ff(dt) -> str:
    """20251031114137 -> 2025-10-31 11:41:37. Tolera epoch s/ms e ISO."""
    s = str(dt or "").strip()
    if not s:
        return ""
    if len(s) == 14 and s.isdigit():
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:{s[12:14]}"
    if s.isdigit() and len(s) == 13:
        try:
            return datetime.fromtimestamp(int(s) / 1000).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""
    if s.isdigit() and len(s) == 10:
        try:
            return datetime.fromtimestamp(int(s)).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""
    m = re.search(r"/Date\((\d+)\)/", s)
    if m:
        try:
            return datetime.fromtimestamp(int(m.group(1)) / 1000).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""
    if "T" in s or "-" in s:
        if re.match(r"^\d{4}-\d{2}-\d{2}T", s):
            return s.replace("T", " ").split(".")[0][:19]
        return s
    return ""


def get_work_order_details(req, tok: str, token_id: int) -> dict:
    payload = {
        "EventId": token_id, "TokenId": token_id,
        "Email": _session_fields(tok)["Email"],
        "LanguageId": 1, "TimeZoneOffset": 300,
    }
    return _post_json(req, "/api/WorkOrder/GetWorkOrderDetails", payload)


def get_work_order_summary(req, tok: str, token_id: int) -> dict:
    fields = _session_fields(tok)
    payload = {
        "tokenId": token_id, "email": fields["Email"],
        "empId": fields["EmployeeId"], "langId": "1",
        "timeZoneOffset": fields["TimeZoneOffset"],
    }
    return _post_json(req, "/api/WorkOrder/GetWorkOrderSummary", payload)


def guardar_orden(folder: Path, number: str, token_id: int,
                  listado: dict | None, detalle: dict | None,
                  resumen: dict | None) -> None:
    listado = listado or {}
    detalle = detalle or {}
    resumen = resumen or {}

    campos_resumen = {}
    for f in resumen.get("Fields") or []:
        campos_resumen[str(f.get("KeyName", ""))] = f.get("KeyValue")

    def buscar_revisor(texto: str) -> str:
        for k, v in campos_resumen.items():
            if texto in k.lower():
                return str(v or "")
        return ""

    timeline = resumen.get("Timeline") or []
    timeline_txt = "; ".join(
        f"{t.get('StatusText', '')} ({t.get('EmployeeName', '')}) {fmt_ff(t.get('UpdatedOn'))}"
        for t in timeline[-3:]
    )

    row = {
        "number": number,
        "token_id": token_id,
        "location": listado.get("LocationCode") or detalle.get("LocationCode") or "",
        "workflow": listado.get("Workflow", ""),
        "type": listado.get("WorkOrderType", ""),
        "planned_date": fmt_ff(listado.get("PlannedDate")),
        "status": listado.get("WorkOrderStatus") or detalle.get("WorkOrderStatus") or "",
        "created_by": listado.get("CreatedByUser", ""),
        "created_on": fmt_ff(listado.get("CreatedOn")),
        "completed_date": fmt_ff(listado.get("CompletedDate")),
        "assigned_to": "; ".join(a.get("Assignee", "") for a in (listado.get("Assignees") or [])),
        "assignee_departments": "; ".join(d.get("DepartmentName", "")
                                          for d in (listado.get("AssigneesDepartments") or [])),
        "description": listado.get("Description", ""),
        "last_activity_on": fmt_ff(listado.get("LastActivityOn")),
        "last_activity_by": listado.get("LastActivityByUser", ""),
        "rejected_by_reviewer1": fmt_ff(listado.get("RejectedByReviewer1")),
        "rejected_on": fmt_ff(listado.get("RejectedOn")),
        "review_status": detalle.get("ReviewStatus", ""),
        "accepted_reviewer1": buscar_revisor("accepted by reviewer 1"),
        "rejected_reviewer1": buscar_revisor("rejected by reviewer 1") or fmt_ff(listado.get("RejectedByReviewer1")),
        "accepted_reviewer2": buscar_revisor("accepted by reviewer 2"),
        "rejected_reviewer2": buscar_revisor("rejected by reviewer 2"),
        "timeline_last": timeline_txt,
        "actualizado": ts(),
    }

    (folder / "orden.json").write_text(json.dumps({
        "listado": listado,
        "detalle": detalle,
        "resumen": resumen,
        "csv": row,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # orden.csv de esa orden (una fila), junto al JSON
    with (folder / "orden.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_ORDEN)
        w.writeheader()
        w.writerow(row)

    # ordenes.csv global: actualiza la fila de esta orden sin duplicar
    actualizar_ordenes_csv(row)


def _pick(d: dict, keys: list) -> str:
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return str(v)
    return ""


def procesar_survey(req, tok: str, token_id: int, number: str,
                    mapping: dict, with_media: bool = False,
                    media_delay: float = 0.0, min_bytes: int = 0,
                    listado: dict | None = None, workers: int = 6,
                    faltantes_path: Path | None = None) -> dict:
    full = get_survey(req, tok, token_id, 0, 0)
    questions = full.get("SurveyQuestions") or []
    if not questions:
        raise RuntimeError("la orden no devolvio preguntas")

    responses = {r["QuestionId"]: r for r in (full.get("Responses") or [])}
    options = {o["OptionChoiceId"]: o.get("OptionText", "")
               for o in (full.get("SurveyOpts") or [])}
    gallery: dict[int, list] = {}
    for g in full.get("Gallery") or []:
        gallery.setdefault(g["QuestionId"], []).append(g)
    subs = [{"id": s["SubSectionId"], "name": s["SubSectionTitle"]}
            for s in (full.get("Subsections") or [])]

    faltantes = [s for s in subs
                 if any(str(q["QuestionId"]) not in mapping
                        or "order" not in mapping.get(str(q["QuestionId"]), {})
                        for q in questions)]
    if faltantes:
        log(f"    mapeando subsecciones ({len(faltantes)} llamadas)...")
        for s in subs:
            d = get_survey(req, tok, token_id, s["id"], 0)
            for i, q in enumerate(d.get("SurveyQuestions") or []):
                mapping[str(q["QuestionId"])] = {"id": s["id"], "name": s["name"], "order": i}
            time.sleep(0.15)
        save_question_map(mapping)

    rows = []
    for q in questions:
        qid = q["QuestionId"]
        info = mapping.get(str(qid), {"id": 0, "name": ""})
        r = responses.get(qid, {})
        media = gallery.get(qid, [])
        opt_id = int(r.get("EmpOptionChoiceId") or 0)
        rows.append({
            "subseccion_id": info["id"],
            "subseccion": info["name"],
            "question_id": qid,
            "title": q.get("QuestionText", "").strip(),
            "media": "; ".join(m.get("FileName", "") for m in media) if media else "Not Required",
            "value": (r.get("Reading") or "").strip() or "Not Required",
            "option_choice": options.get(opt_id, "") if opt_id else "Not Required",
            "comments": r.get("AnswerComments", "") or "",
            "requiere_foto": q.get("PhotoReq"),
            "media_count": len(media),
            "media_detalle": media,
            "orden": info.get("order", 99999),
        })

    orden_sub = {s["id"]: i for i, s in enumerate(subs)}
    rows.sort(key=lambda x: (orden_sub.get(x["subseccion_id"], 999), x["orden"]))

    folder = FOTOS / re.sub(r"[^A-Za-z0-9._-]+", "_", number)
    folder.mkdir(parents=True, exist_ok=True)

    consolidado = {
        "work_order": number,
        "token_id": token_id,
        "generated_at": ts(),
        "counts": {
            "questions": len(questions),
            "responses": len(responses),
            "media": len(full.get("Gallery") or []),
            "subsections": len(subs),
        },
        "subsections": [
            {
                "id": s["id"],
                "name": s["name"],
                "questions": [r for r in rows if r["subseccion_id"] == s["id"]],
            }
            for s in subs
        ],
    }
    (folder / "formulario.json").write_text(
        json.dumps(consolidado, ensure_ascii=False, indent=2), encoding="utf-8")

    campos = ["subseccion", "title", "media", "value", "option_choice",
              "comments", "question_id", "requiere_foto", "media_count"]
    with (folder / "formulario.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    if not (folder / "formulario.json").exists() or (folder / "formulario.csv").stat().st_size == 0:
        raise RuntimeError("no se escribieron los archivos de salida")

    detalle = resumen = None
    try:
        detalle = get_work_order_details(req, tok, token_id)
    except Exception as exc:
        log(f"    aviso: detalle no disponible ({str(exc).splitlines()[0][:90]})")
    try:
        resumen = get_work_order_summary(req, tok, token_id)
    except Exception as exc:
        log(f"    aviso: resumen no disponible ({str(exc).splitlines()[0][:90]})")
    guardar_orden(folder, number, token_id, listado, detalle, resumen)

    media_stats = {"ok": 0, "skip": 0, "fail": 0, "total": 0, "errores": []}
    if with_media:
        media_stats = descargar_media_orden(
            req, tok, number, full.get("Gallery") or [], media_delay, min_bytes,
            workers, token_id, faltantes_path)
        log(f"    media: {media_stats['ok']} nuevos, {media_stats['skip']} ya existian, "
            f"{media_stats['missing']} no existen, {media_stats['fail']} fallidos")
        if media_stats["missing"]:
            log(f"    aviso: {media_stats['missing']} medios dan 404 y se registraron en faltantes.csv")
        if media_stats["fail"]:
            raise RuntimeError(
                f"{media_stats['fail']} medios fallaron (ej: {media_stats['errores'][0]})")

    return {
        "questions": len(questions),
        "responses": len(responses),
        "media_total": len(full.get("Gallery") or []),
        "media_ok": media_stats["ok"],
        "media_skip": media_stats["skip"],
        "media_missing": media_stats["missing"],
        "folder": folder,
    }


def cmd_survey(args) -> None:
    """Extrae el formulario completo de una o varias ordenes, con registro de progreso."""
    require_state()
    FOTOS.mkdir(parents=True, exist_ok=True)
    tok = resolve_token(args.jwt)
    mapping = load_question_map()
    progreso = load_progress()

    with sync_playwright() as p:
        req = _api_ctx(p, tok)

        filtro_wf, nombre_wf = resolver_workflow(req, tok, args.workflow)
        tipo = resolver_ticket_type(req, tok, args.ticket_type)
        if args.all:
            orders = fetch_work_orders(req, tok, ticket_type=tipo, filters=filtro_wf)
            if args.limit:
                orders = orders[: args.limit]
        else:
            orders = [{"TokenId": args.token_id,
                       "WorkOrderNumber": args.number or f"WO_{args.token_id}"}]

        if args.faltantes_file:
            falt_path = Path(args.faltantes_file)
        elif nombre_wf:
            etiqueta = re.sub(r"[^A-Za-z0-9]+", "_", nombre_wf).strip("_")
            falt_path = ROOT / f"faltantes_{etiqueta}.csv"
        elif tipo:
            etiqueta = re.sub(r"[^A-Za-z0-9]+", "_",
                              nombre_tipo(req, tok, tipo)).strip("_")
            falt_path = ROOT / f"faltantes_{etiqueta}.csv"
        else:
            falt_path = ROOT / "faltantes.csv"
        log(f"Faltantes: {falt_path.name}")

        n = len(orders)
        log(f"Ordenes a procesar: {n}  |  registro: {PROGRESO.name}")
        total = {"ok": 0, "skip": 0, "fail": 0}

        i = 0
        while i < n:
            wo = orders[i]
            i += 1
            token_id = int(wo.get("TokenId") or 0)
            number = wo.get("WorkOrderNumber") or f"WO_{token_id}"

            # El skip se basa SOLO en progreso_scraping.csv, no en las carpetas:
            # puedes borrar fotos/<orden>/ y la orden seguira marcada como hecha.
            prev = progreso.get(number, {})
            if not args.force and prev.get("status") == "ok":
                if not args.with_media or prev.get("mode") == "full":
                    total["skip"] += 1
                    log(f"[{i}/{n}] {number}  ya procesada segun progreso_scraping.csv (skip)")
                    continue

            log(f"[{i}/{n}] {number}  (TokenId {token_id})")
            t0 = time.monotonic()
            append_progress({"ts": ts(), "order": number, "token_id": token_id,
                             "status": "started",
                             "mode": "full" if args.with_media else "form"})
            try:
                r = con_reintentos(
                    lambda: procesar_survey(req, tok, token_id, number, mapping,
                                            args.with_media, args.media_delay,
                                            args.min_bytes, wo, args.workers,
                                            falt_path),
                    intentos=3,
                )
                seg = round(time.monotonic() - t0, 1)
                append_progress({
                    "ts": ts(), "order": number, "token_id": token_id,
                    "status": "ok",
                    "mode": "full" if args.with_media else "form",
                    "questions": r["questions"], "responses": r["responses"],
                    "media_total": r["media_total"], "media_ok": r["media_ok"],
                    "media_skip": r["media_skip"], "seconds": seg,
                    "error": (f"faltantes:{r['media_missing']}"
                              if r.get("media_missing") else ""),
                })
                progreso[number] = {"status": "ok",
                                    "mode": "full" if args.with_media else "form"}
                total["ok"] += 1
                extra = (f", {r['media_missing']} faltantes"
                         if r.get("media_missing") else "")
                log(f"    OK  {r['questions']} preguntas, {r['responses']} respuestas, "
                    f"{r['media_total']} medios ({r['media_ok']} nuevos{extra})  ({seg}s)")

            except KeyboardInterrupt:
                append_progress({"ts": ts(), "order": number, "token_id": token_id,
                                 "status": "interrupted",
                                 "mode": "full" if args.with_media else "form",
                                 "seconds": round(time.monotonic() - t0, 1),
                                 "error": "Ctrl+C"})
                log("Interrumpido. Al reejecutar, esta orden se reintenta.")
                return

            except Exception as exc:
                msg = str(exc).splitlines()[0][:300]
                append_progress({"ts": ts(), "order": number, "token_id": token_id,
                                 "status": "fail",
                                 "mode": "full" if args.with_media else "form",
                                 "seconds": round(time.monotonic() - t0, 1),
                                 "error": msg})
                progreso[number] = {"status": "fail"}
                total["fail"] += 1
                log(f"    ERROR: {msg}")
                if not args.continue_on_error:
                    log("Detenido. Reejecuta el mismo comando y retomara desde esta orden.")
                    break

            time.sleep(0.15)

    log(f"Resumen: {total['ok']} ok | {total['skip']} omitidas | {total['fail']} con error")
    log(f"Registro: {PROGRESO}")


def cmd_token(args) -> None:
    """Abre la app con la sesion guardada y captura el JWT de las llamadas a la API."""
    require_state()
    with sync_playwright() as p:
        browser, context = launch_with_state(p, headless=False)
        encontrado: dict = {}

        def on_request(req) -> None:
            try:
                if "myaccountapi" in req.url:
                    h = {k.lower(): v for k, v in req.headers.items()}
                    t = h.get("token") or h.get("authorization", "").replace("Bearer ", "")
                    if t and t.count(".") == 2:
                        encontrado.setdefault("token", t)
            except Exception:
                pass

        def on_response(resp) -> None:
            try:
                if "/api/Login" in resp.url and resp.request.method == "POST":
                    d = json.loads(decode_body(resp.body()))
                    if d.get("Token"):
                        encontrado["token"] = d["Token"]
            except Exception:
                pass

        context.on("request", on_request)
        context.on("response", on_response)

        page = context.new_page()
        page.goto(START_URL, wait_until="domcontentloaded")
        log("Esperando el token... si aparece el login, inicia sesion en la ventana.")
        deadline = time.time() + args.timeout
        while time.time() < deadline and "token" not in encontrado:
            page.wait_for_timeout(1000)

        if "token" not in encontrado:
            for expr in ("localStorage.getItem('token')", "sessionStorage.getItem('token')"):
                try:
                    t = page.evaluate(f"() => {expr}")
                    if t and t.count(".") == 2:
                        encontrado["token"] = t
                        break
                except Exception:
                    pass

        if "token" in encontrado:
            TOKEN_FILE.write_text(encontrado["token"], encoding="utf-8")
            context.storage_state(path=str(STATE))
            info = _jwt_info(encontrado["token"])
            restantes = (info.get("exp", 0) - time.time()) / 3600
            log(f"Token guardado en _token.txt | valido {restantes:.1f} h")
        else:
            log("No se encontro el token. Deja la ventana abierta e inicia sesion; luego reejecuta.")

        browser.close()


def cmd_marcar(args) -> None:
    """Marca una orden como terminada (o pendiente) sin descargar nada."""
    if not PROGRESO.parent.exists():
        PROGRESO.parent.mkdir(parents=True, exist_ok=True)
    append_progress({
        "ts": ts(),
        "order": args.order,
        "token_id": args.token_id or "",
        "status": args.status,
        "mode": args.mode,
        "error": "marcado manualmente",
    })
    log(f"{args.order} marcada como {args.status} (mode={args.mode})")


def cmd_verificar(args) -> None:
    """Compara, por orden, los medios que reporta la API contra lo descargado + faltantes."""
    require_state()
    tok = resolve_token(None)
    progreso = load_progress()

    faltantes: dict[str, set[str]] = {}
    path_falt = Path(args.faltantes_file) if args.faltantes_file else None
    if path_falt and path_falt.exists():
        with path_falt.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                faltantes.setdefault(r.get("order", ""), set()).add(r.get("file_path", ""))

    with sync_playwright() as p:
        req = _api_ctx(p, tok)
        filtro, _ = resolver_workflow(req, tok, args.workflow)
        tipo = resolver_ticket_type(req, tok, args.ticket_type)

        if args.all or args.workflow or args.ticket_type:
            orders = fetch_work_orders(req, tok, ticket_type=tipo, filters=filtro)
            if args.limit:
                orders = orders[: args.limit]
        else:
            orders = [{"TokenId": args.token_id,
                       "WorkOrderNumber": args.number or f"WO_{args.token_id}"}]

        log(f"Verificando {len(orders)} ordenes...")
        ok = 0
        problemas: list[tuple[str, int, int, int, int, str]] = []

        for i, wo in enumerate(orders, 1):
            tid = int(wo.get("TokenId") or 0)
            num = wo.get("WorkOrderNumber") or f"WO_{tid}"
            try:
                d = get_survey(req, tok, tid, 0, 0)
                total = len(d.get("Gallery") or [])
            except Exception as exc:
                problemas.append((num, 0, 0, 0, 0, f"API: {str(exc).splitlines()[0][:60]}"))
                continue

            row = progreso.get(num, {})
            descargados = int(row.get("media_ok") or 0) + int(row.get("media_skip") or 0)
            faltan = len(faltantes.get(num, set()))
            status = row.get("status", "sin registro")

            if status != "ok":
                problemas.append((num, total, descargados, faltan, 0, f"estado={status}"))
            elif descargados + faltan != total:
                problemas.append((num, total, descargados, faltan, 0,
                                  f"descuadre: {descargados}+{faltan} != {total}"))
            else:
                ok += 1

            if i % 50 == 0 or i == len(orders):
                log(f"  {i}/{len(orders)} revisadas")

    print()
    print(f"Correctas: {ok} | Con diferencias: {len(problemas)}")
    if problemas:
        print(f"{'orden':14} {'total':>6} {'desc':>6} {'falt':>6}  detalle")
        for num, total, desc, falt, _, detalle in problemas:
            print(f"{num:14} {total:>6} {desc:>6} {falt:>6}  {detalle}")


def cmd_estado(args) -> None:
    ultimo = load_progress()
    if not ultimo:
        log("No hay progreso registrado todavia.")
        return
    from collections import Counter
    counts = Counter(r.get("status", "?") for r in ultimo.values())
    print(f"Ordenes registradas: {len(ultimo)}")
    for k, v in counts.items():
        print(f"  {k:12} {v}")
    oks = [r for r in ultimo.values() if r.get("status") == "ok"]
    if oks:
        last = max(oks, key=lambda r: r.get("ts", ""))
        print(f"Ultima OK: {last.get('order')}  ({last.get('ts')})")
    fallidas = [r for r in ultimo.values() if r.get("status") in ("fail", "interrupted", "started")]
    if fallidas:
        print("Pendientes/fallidas:")
        for r in fallidas[-10:]:
            print(f"  {r.get('order'):12} {r.get('status'):12} {r.get('error','')[:60]}")



def resolver_task_type(req, tok: str, valor):
    d = _post_json(req, "/api/TaskFormBuilder/GetTaskTypeListLite", dict(_session_fields(tok)))
    tipos = [(str(t.get("TaskType", "")).strip(), int(t.get("TaskTypeId")))
             for t in (d.get("Types") or []) if t.get("TaskType")]
    if valor is None or valor == "":
        return None, None
    try:
        vid = int(valor)
        nombre = next((n for n, k in tipos if k == vid), str(vid))
        return vid, nombre
    except (TypeError, ValueError):
        pass

    objetivo = _norm_texto(valor)
    for n, k in tipos:
        if _norm_texto(n) == objetivo:
            return k, n
    cand = [(n, k) for n, k in tipos if objetivo in _norm_texto(n) or _norm_texto(n) in objetivo]
    if len(cand) == 1:
        return cand[0][1], cand[0][0]
    if len(cand) > 1:
        raise RuntimeError("Varios tipos de tarea coinciden: " +
                           ", ".join(f"{n} ({k})" for n, k in cand))

    puntajes = sorted(((difflib.SequenceMatcher(None, objetivo, _norm_texto(n)).ratio(), n, k)
                       for n, k in tipos), reverse=True)
    if puntajes and puntajes[0][0] >= 0.85:
        return puntajes[0][2], puntajes[0][1]
    raise RuntimeError("No encontre el tipo de tarea '{}'. Disponibles: {}".format(
        valor, ", ".join(sorted(n for n, _ in tipos))))


def fetch_tasks(req, tok: str, task_type_id: int, pages: int = 0,
                page_size: int = 100) -> list[dict]:
    base = {
        "IsAdvanceSearch": False, "Filters": [], "SearchQuery": "", "SearchResultId": 0,
        "PageSize": page_size, "ModuleId": 156, "SortIndex": 1, "SortOrder": "desc",
        "CallingSource": None, "SearchCategoryId": 0, "SearchId": 0, "CategoryId": 0,
        "TaskTypeId": task_type_id, **_session_fields(tok),
    }
    out: list[dict] = []
    total = 0
    page = 0
    while True:
        d = _post_json(req, "/api/TaskManagement/GetTaskList", dict(base, PageNumber=page))
        items = d.get("TaskList") or []
        if not items:
            break
        by_assignee: dict = {}
        for a in d.get("TaskAssignees") or []:
            by_assignee.setdefault(a.get("TaskId"), []).append(a)
        by_location: dict = {}
        for loc in d.get("TaskLocations") or []:
            by_location.setdefault(loc.get("TaskId"), []).append(loc)
        for it in items:
            it["_assignees"] = by_assignee.get(it.get("TaskId"), [])
            it["_locations"] = by_location.get(it.get("TaskId"), [])
            it["_udf"] = [u for u in (d.get("UserDefinedFieldsResponses") or [])
                          if u.get("TaskId") == it.get("TaskId")]
        out.extend(items)
        total = items[0].get("TotalCount") or d.get("TotalCount") or 0
        page += 1
        log(f"  listado: pagina {page}  ({len(out)}/{total})")
        if pages and page >= pages:
            break
        if total and len(out) >= total:
            break
        time.sleep(0.15)
    return out


def get_task_survey(req, tok: str, task_id: int) -> dict:
    return _post_json(req, "/api/TaskManagement/GetTaskSurvey",
                      {"TaskId": task_id, **_session_fields(tok)})


def get_task_timeline(req, tok: str, task_id: int) -> dict:
    payload = {"TaskId": task_id, "ToDate": 0, "FromDate": 0,
               "ShowApprovalTimeline": False, **_session_fields(tok)}
    return _post_json(req, "/api/TaskManagement/GetTaskStatusTimeline", payload)


def normalizar_timeline(timeline: list) -> list[dict]:
    out = []
    for t in timeline or []:
        out.append({
            "status": str(t.get("Status") or "").strip(),
            "created_by": str(t.get("CreatedBy") or "").strip(),
            "created_on": (fmt_ff(t.get("CreatedOn"))
                           if str(t.get("CreatedOn") or "").strip() else ""),
            "category_id": t.get("CategoryId"),
            "order_index": t.get("OrderIndex"),
            "raw": t,
        })
    return out


def procesar_task(req, tok: str, task: dict, with_media: bool,
                  media_delay: float, min_bytes: int, workers: int,
                  faltantes_path: Path | None,
                  task_type_name: str = "") -> dict:
    task_id = int(task.get("TaskId") or 0)
    number = task.get("TaskNumber") or f"TASK_{task_id}"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(number))
    folder = FOTOS / safe
    folder.mkdir(parents=True, exist_ok=True)

    s = get_task_survey(req, tok, task_id)
    timeline: list[dict] = []
    try:
        tl = get_task_timeline(req, tok, task_id)
        timeline = normalizar_timeline(tl.get("StatusTimelinelist") or [])
    except Exception as exc:
        log(f"    aviso: timeline no disponible ({str(exc).splitlines()[0][:90]})")
    timeline_desc = list(reversed(timeline))
    questions = s.get("Questions") or []
    responses = {r.get("QuestionId"): r for r in (s.get("Responses") or [])}
    sections = {x.get("SectionId"): x.get("Section", "") for x in (s.get("Sections") or [])}
    media_by_q: dict[int, list] = {}
    for m in s.get("Media") or []:
        if not m.get("IsDeleted"):
            media_by_q.setdefault(m.get("QuestionId"), []).append(m)

    rows = []
    for q in questions:
        qid = q.get("QuestionId")
        r = responses.get(qid) or {}
        media = media_by_q.get(qid, [])
        option = (r.get("DropdownValue") or "").strip()
        rows.append({
            "seccion_id": q.get("SectionId"),
            "seccion": sections.get(q.get("SectionId"), ""),
            "question_id": qid,
            "title": (q.get("QuestionText") or "").strip(),
            "media": "; ".join(m.get("FileName", "") for m in media) if media else "Not Required",
            "value": (r.get("ResponseValue") or "").strip() or "Not Required",
            "option_choice": option or "Not Required",
            "comments": r.get("AnswerComment", "") or "",
            "requiere_foto": q.get("PhotoReq"),
            "media_count": len(media),
            "media_detalle": media,
            "orden": q.get("OrderIndex", 0),
        })
    rows.sort(key=lambda x: (x["seccion_id"] or 0, x["orden"]))

    consolidado = {
        "task": number,
        "task_id": task_id,
        "generated_at": ts(),
        "counts": {
            "questions": len(questions),
            "responses": len(responses),
            "media": sum(len(v) for v in media_by_q.values()),
            "sections": len(sections),
        },
        "sections": [
            {
                "id": sid,
                "name": name,
                "questions": [r for r in rows if r["seccion_id"] == sid],
            }
            for sid, name in sections.items()
        ],
    }
    (folder / "formulario.json").write_text(
        json.dumps(consolidado, ensure_ascii=False, indent=2), encoding="utf-8")

    campos = ["seccion", "title", "media", "value", "option_choice",
              "comments", "question_id", "requiere_foto", "media_count"]
    with (folder / "formulario.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    (folder / "tarea.json").write_text(json.dumps({
        "listado": task,
        "survey_counts": consolidado["counts"],
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------- orden.json / orden.csv (resumen tipo Overview) ----------
    def uniq(valores) -> list[str]:
        out: list[str] = []
        for v in valores:
            v = str(v or "").strip()
            if v and v not in out:
                out.append(v)
        return out

    resumen_tarea = _pick(task, ["TaskSummary", "Description", "Summary"])
    if not resumen_tarea:
        for u in task.get("_udf") or []:
            qt = str(u.get("QuestionText") or "").lower()
            if "summary" in qt or "resumen" in qt:
                resumen_tarea = str(u.get("ResponseValue") or "").strip()
                if resumen_tarea:
                    break

    locs = uniq(_pick(x, ["EntityCode", "EntityName", "LocationCode", "SiteCode",
                          "LocationName", "SiteName", "Location", "Name", "Code"])
                for x in (task.get("_locations") or []))
    assigns = uniq(_pick(x, ["Assignee", "Name", "FullName", "EmpFullName",
                             "EmployeeName", "UserName", "Initials", "Value"])
                   for x in (task.get("_assignees") or []))
    depts = uniq(_pick(x, ["DepartmentName", "Department", "DepartmentTitle"])
                 for x in (task.get("_assignees") or []))

    row = {
        "number": number,
        "token_id": task_id,
        "location": "; ".join(locs),
        "workflow": _pick(task, ["WorkFlow", "Workflow"]),
        "type": task_type_name or "",
        "planned_date": fmt_ff(task.get("PlannedDate") or task.get("DueDate") or ""),
        "status": _pick(task, ["Status"]),
        "created_by": _pick(task, ["CreatedBy", "CreatedByName", "CreatedByUser",
                                   "CreatedByUserName", "CreatorName"]),
        "created_on": fmt_ff(task.get("CreatedOn")),
        "completed_date": fmt_ff(task.get("CompletedDate") or task.get("CompletedOn") or ""),
        "assigned_to": "; ".join(assigns),
        "assignee_departments": "; ".join(depts),
        "description": resumen_tarea,
        "last_activity_on": fmt_ff(task.get("LastActivityOn") or ""),
        "last_activity_by": _pick(task, ["LastActivityBy", "UpdatedBy", "ModifiedBy"]),
        "rejected_by_reviewer1": "", "rejected_on": "", "review_status": "",
        "accepted_reviewer1": "", "rejected_reviewer1": "",
        "accepted_reviewer2": "", "rejected_reviewer2": "",
        "timeline_last": " | ".join(
            f"{x['status']} ({x['created_by']}) {x['created_on']}" for x in timeline_desc[:3]),
        "actualizado": ts(),
        "task_type_form": _pick(task, ["FormType", "SurveyName", "TaskTypeForm"]),
        "task_summary": resumen_tarea,
        "project": _pick(task, ["ProjectName", "Project"]),
        "timeline": " ; ".join(
            f"{x['status']} | {x['created_by']} | {x['created_on']}" for x in timeline_desc),
    }
    (folder / "orden.json").write_text(json.dumps({
        "listado": task,
        "csv": row,
        "tipo": "task",
        "timeline": timeline,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    with (folder / "orden.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_ORDEN)
        w.writeheader()
        w.writerow(row)
    actualizar_ordenes_csv(row)

    media_all = [m for v in media_by_q.values() for m in v]
    media_stats = {"ok": 0, "skip": 0, "fail": 0, "missing": 0, "total": 0, "errores": []}
    if with_media:
        media_stats = descargar_media_orden(
            req, tok, number, media_all, media_delay, min_bytes,
            workers, task_id, faltantes_path)
        log(f"    media: {media_stats['ok']} nuevos, {media_stats['skip']} ya existian, "
            f"{media_stats['missing']} no existen, {media_stats['fail']} fallidos")
        if media_stats["fail"]:
            raise RuntimeError(
                f"{media_stats['fail']} medios fallaron (ej: {media_stats['errores'][0]})")

    return {
        "questions": len(questions),
        "responses": len(responses),
        "media_total": len(media_all),
        "media_ok": media_stats["ok"],
        "media_skip": media_stats["skip"],
        "media_missing": media_stats["missing"],
        "folder": folder,
    }


def cmd_tasks(args) -> None:
    require_state()
    FOTOS.mkdir(parents=True, exist_ok=True)
    tok = resolve_token(args.jwt)
    progreso = load_progress()

    with sync_playwright() as p:
        req = _api_ctx(p, tok)
        tipo_id, tipo_nombre = resolver_task_type(req, tok, args.task_type)
        if tipo_id is None:
            sys.exit("Indica --task-type, por ejemplo: --task-type \"Vandalismo / Hurto\"")

        if args.faltantes_file:
            falt_path = Path(args.faltantes_file)
        else:
            etiqueta = re.sub(r"[^A-Za-z0-9]+", "_", tipo_nombre).strip("_").lower()
            falt_path = ROOT / f"faltantes_{etiqueta}.csv"

        log(f"Tipo de tarea: {tipo_nombre} (TaskTypeId {tipo_id})")
        log(f"Faltantes: {falt_path.name}")

        tasks = fetch_tasks(req, tok, tipo_id, pages=args.pages)
        if args.limit:
            tasks = tasks[: args.limit]
        log(f"Tareas a procesar: {len(tasks)}")

        total = {"ok": 0, "skip": 0, "fail": 0}
        n = len(tasks)
        for i, task in enumerate(tasks, 1):
            task_id = int(task.get("TaskId") or 0)
            number = task.get("TaskNumber") or f"TASK_{task_id}"

            prev = progreso.get(number, {})
            if not args.force and prev.get("status") == "ok":
                if not args.with_media or prev.get("mode") == "full":
                    total["skip"] += 1
                    log(f"[{i}/{n}] {number}  ya procesada (skip)")
                    continue

            log(f"[{i}/{n}] {number}  (TaskId {task_id})")
            t0 = time.monotonic()
            append_progress({"ts": ts(), "order": number, "token_id": task_id,
                             "status": "started",
                             "mode": "full" if args.with_media else "form"})
            try:
                r = con_reintentos(
                    lambda: procesar_task(req, tok, task, args.with_media,
                                          args.media_delay, args.min_bytes,
                                          args.workers, falt_path, tipo_nombre),
                    intentos=3,
                )
                seg = round(time.monotonic() - t0, 1)
                append_progress({
                    "ts": ts(), "order": number, "token_id": task_id,
                    "status": "ok", "mode": "full" if args.with_media else "form",
                    "questions": r["questions"], "responses": r["responses"],
                    "media_total": r["media_total"], "media_ok": r["media_ok"],
                    "media_skip": r["media_skip"], "seconds": seg,
                    "error": (f"faltantes:{r['media_missing']}"
                              if r.get("media_missing") else ""),
                })
                progreso[number] = {"status": "ok",
                                    "mode": "full" if args.with_media else "form"}
                total["ok"] += 1
                extra = (f", {r['media_missing']} faltantes"
                         if r.get("media_missing") else "")
                log(f"    OK  {r['questions']} preguntas, {r['responses']} respuestas, "
                    f"{r['media_total']} medios ({r['media_ok']} nuevos{extra})  ({seg}s)")
            except KeyboardInterrupt:
                append_progress({"ts": ts(), "order": number, "token_id": task_id,
                                 "status": "interrupted",
                                 "mode": "full" if args.with_media else "form",
                                 "error": "Ctrl+C"})
                log("Interrumpido. Al reejecutar, esta tarea se reintenta.")
                return
            except Exception as exc:
                msg = str(exc).splitlines()[0][:300]
                append_progress({"ts": ts(), "order": number, "token_id": task_id,
                                 "status": "fail",
                                 "mode": "full" if args.with_media else "form",
                                 "error": msg})
                progreso[number] = {"status": "fail"}
                total["fail"] += 1
                log(f"    ERROR: {msg}")
                if not args.continue_on_error:
                    log("Detenido. Reejecuta el mismo comando y retomara desde esta tarea.")
                    break
            time.sleep(0.15)

    log(f"Resumen: {total['ok']} ok | {total['skip']} omitidas | {total['fail']} con error")
    log(f"Registro: {PROGRESO.name}")


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Scraper de datos internos y fotos de Fieldforce")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="Abre el navegador para iniciar sesion a mano")
    p_login.add_argument("--verbose", action="store_true", help="Mostrar errores de consola y fallos de red")
    p_login.add_argument("--playwright", action="store_true",
                         help="Usar Chrome lanzado por Playwright (plan B si falla el modo CDP)")
    p_login.set_defaults(func=cmd_login)

    p_cap = sub.add_parser("capture", help="Graba JSON e imagenes mientras navegas")
    p_cap.add_argument("--minutes", type=float, default=0, help="Auto-detener tras N minutos (0 = manual)")
    p_cap.add_argument("--headless", action="store_true", help="Sin ventana (puede fallar con captcha)")
    p_cap.add_argument("--no-images", action="store_true", help="Solo guardar JSON")
    p_cap.add_argument("--min-bytes", type=int, default=0, help="Ignorar archivos menores a N bytes")
    p_cap.add_argument("--verbose", action="store_true")
    p_cap.set_defaults(func=cmd_capture)

    p_dl = sub.add_parser("download", help="Descarga fotos encontradas en los JSON")
    p_dl.add_argument("--from-json", action="store_true", default=True)
    p_dl.add_argument("--limit", type=int, default=0)
    p_dl.add_argument("--min-bytes", type=int, default=5_000, help="Ignorar miniaturas/archivos diminutos")
    p_dl.add_argument("--delay", type=float, default=0.3, help="Segundos entre descargas")
    p_dl.set_defaults(func=cmd_download)

    p_api = sub.add_parser("api", help="Llama un endpoint con la sesion guardada")
    p_api.add_argument("url", help="URL del endpoint; usa {page} para paginar")
    p_api.add_argument("--pages", type=int, default=0, help="Cuantas paginas pedir")
    p_api.add_argument("--start", type=int, default=1, help="Primera pagina")
    p_api.add_argument("--show", type=int, default=1500, help="Caracteres a imprimir (0 = nada)")
    p_api.set_defaults(func=cmd_api)

    p_imp = sub.add_parser("import-cookies", help="Crea sesion.json desde tu Chrome normal (sin captcha)")
    p_imp.add_argument("file", help="Archivo .txt con el header Cookie, o .json exportado por Cookie-Editor")
    p_imp.add_argument("--localstorage", help="JSON con las claves de localStorage (opcional)")
    p_imp.add_argument("--origin", default=ORIGIN, help="Origen para localStorage")
    p_imp.add_argument("--no-check", dest="check", action="store_false", help="No verificar la sesion")
    p_imp.set_defaults(func=cmd_import, check=True)

    p_ph = sub.add_parser("photos", help="Descarga la galeria de fotos de las ordenes de trabajo")
    p_ph.add_argument("--all", action="store_true", help="Recorrer todas las ordenes de trabajo")
    p_ph.add_argument("--token-id", type=int, nargs="+", help="Uno o varios TokenId concretos")
    p_ph.add_argument("--pages", type=int, default=0, help="Limitar paginas del listado (100 por pagina)")
    p_ph.add_argument("--limit", type=int, default=0, help="Limitar numero de ordenes a procesar")
    p_ph.add_argument("--dry-run", action="store_true", help="Solo listar las ordenes, sin descargar")
    p_ph.add_argument("--jwt", help="Token JWT manual (si no, usa el ultimo capturado)")
    p_ph.add_argument("--min-bytes", type=int, default=1000, help="Ignorar archivos menores a N bytes")
    p_ph.add_argument("--delay", type=float, default=0.2, help="Segundos entre fotos")
    p_ph.add_argument("--wo-delay", type=float, default=0.1, help="Segundos entre ordenes")
    p_ph.set_defaults(func=cmd_photos)

    p_sv = sub.add_parser("survey", help="Extrae el formulario completo de una o varias ordenes")
    p_sv.add_argument("--token-id", type=int, help="TokenId de la orden de trabajo")
    p_sv.add_argument("--number", help="Numero de orden, ej. FF34023 (para nombrar la carpeta)")
    p_sv.add_argument("--all", action="store_true", help="Todas las ordenes del listado")
    p_sv.add_argument("--ticket-type", help="Tipo de orden: 'MG Installation' o 127")
    p_sv.add_argument("--workflow",
                      help="Workflow: 'Vandalismo en sitio de telecomunicaciones' o 576")
    p_sv.add_argument("--faltantes-file",
                      help="Nombre del CSV de faltantes (por defecto segun el tipo)")
    p_sv.add_argument("--limit", type=int, default=0, help="Limitar numero de ordenes")
    p_sv.add_argument("--force", action="store_true", help="Reprocesar aunque ya este OK")
    p_sv.add_argument("--with-media", action="store_true",
                      help="Descargar tambien las imagenes y videos de cada orden")
    p_sv.add_argument("--media-delay", type=float, default=0.0,
                      help="Segundos entre descargas (0 = sin pausa)")
    p_sv.add_argument("--workers", type=int, default=6,
                      help="Descargas simultaneas por orden (1-12). Baja a 4 si ves 429")
    p_sv.add_argument("--min-bytes", type=int, default=0,
                      help="Rechazar archivos menores a N bytes (0 = aceptar todos)")
    p_sv.add_argument("--continue-on-error", action="store_true",
                      help="Seguir con la siguiente orden si una falla")
    p_sv.add_argument("--jwt", help="Token JWT manual")
    p_sv.set_defaults(func=cmd_survey)

    p_es = sub.add_parser("estado", help="Muestra el progreso del scraping")
    p_es.set_defaults(func=cmd_estado)

    p_vf = sub.add_parser("verificar", help="Cuadra API vs descargado vs faltantes, sin descargar")
    p_vf.add_argument("--workflow", help="Workflow: nombre o id")
    p_vf.add_argument("--ticket-type", help="Tipo de orden: nombre o id")
    p_vf.add_argument("--faltantes-file", help="CSV de faltantes a cruzar")
    p_vf.add_argument("--all", action="store_true", help="Todas las ordenes del filtro")
    p_vf.add_argument("--limit", type=int, default=0)
    p_vf.add_argument("--order", help="Numero de orden")
    p_vf.add_argument("--number", help="Alias de --order")
    p_vf.add_argument("--token-id", type=int)
    p_vf.set_defaults(func=cmd_verificar)

    p_tk = sub.add_parser("token", help="Captura el JWT desde la app y lo guarda en _token.txt")
    p_tk.add_argument("--timeout", type=int, default=90, help="Segundos de espera")
    p_tk.set_defaults(func=cmd_token)

    p_ts = sub.add_parser("tasks", help="Scraping de tareas (Task Management)")
    p_ts.add_argument("--task-type", required=True,
                      help="Tipo de tarea: 'Vandalismo / Hurto' o 21")
    p_ts.add_argument("--limit", type=int, default=0, help="Limitar numero de tareas")
    p_ts.add_argument("--pages", type=int, default=0, help="Limitar paginas del listado")
    p_ts.add_argument("--with-media", action="store_true",
                      help="Descargar fotos, videos y documentos")
    p_ts.add_argument("--media-delay", type=float, default=0.0)
    p_ts.add_argument("--workers", type=int, default=6,
                      help="Descargas simultaneas (1-12)")
    p_ts.add_argument("--min-bytes", type=int, default=0,
                      help="Rechazar archivos menores a N bytes (0 = todos)")
    p_ts.add_argument("--faltantes-file",
                      help="CSV de faltantes (por defecto faltantes_<tipo>.csv)")
    p_ts.add_argument("--force", action="store_true", help="Reprocesar aunque ya este OK")
    p_ts.add_argument("--continue-on-error", action="store_true")
    p_ts.add_argument("--jwt", help="Token JWT manual")
    p_ts.set_defaults(func=cmd_tasks)

    p_mk = sub.add_parser("marcar", help="Marca una orden como terminada sin descargar")
    p_mk.add_argument("--order", required=True, help="Numero de orden, ej. FF34023")
    p_mk.add_argument("--token-id", type=int, help="TokenId de la orden")
    p_mk.add_argument("--status", default="ok",
                      choices=["ok", "fail", "interrupted", "started"])
    p_mk.add_argument("--mode", default="full", choices=["full", "form"])
    p_mk.set_defaults(func=cmd_marcar)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
