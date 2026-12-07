"""Selecciona las fotos de dispositivos concretos (Stellar/HY-CONTROL, SMU02C,
ESM-02, R4875G / R4850G) de las ordenes ya descargadas por ffscraper.py.

No descarga nada: trabaja sobre fotos/<orden>/formulario.json + media/.
La idea es pasar de "todas las fotos de la orden" a "candidatas por dispositivo"
y luego exportar solo lo revisado, listo para etiquetar.

Uso:
  python seleccionar_dispositivos.py inventario         # CSV de todas las fotos + candidatas
  python seleccionar_dispositivos.py inventario --ocr   # ademas intenta leer el modelo en la foto
  python seleccionar_dispositivos.py galeria            # galeria HTML para revisar rapido
  python seleccionar_dispositivos.py exportar           # copia las marcadas ok=1 a dataset/

Flujo recomendado:
  1) inventario
  2) abrir seleccion/galeria.html y marcar ok=1 / device_final en seleccion/revision.csv
  3) exportar
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FOTOS = ROOT / "fotos"
SEL = ROOT / "seleccion"
DATASET = SEL / "dataset"
MUESTRA = SEL / "muestra"
THUMBS = SEL / "thumbs"

# ---------------------------------------------------------------- dispositivos

# Se busca sobre "tag" (la pregunta del formulario) y "subsection".
# Son heuristicas: no todas las preguntas nombran la marca, por eso el OCR
# y la revision manual siguen siendo necesarios para el etiquetado fino.
REGLAS = {
    "stellar": r"hy[- ]?control|stellar",
    "smu02c": r"\bsmu\b|smu02|display del controlador|panel de control del rectificador|planta rectificadora",
    "r48xx": r"\br48\d{2}\b|r4875|r4850|rectificador|rectificadora",
    "esm02": r"\besm\b|esm-?02|bater[ií]as?\b|banco de bater",
}

# Fotos que no traen el nombre del equipo pero suelen mostrarlo
# (nameplates, resumen de equipo instalado / legado, conexiones NOC).
SECCIONES_UTILES = r"control y (comunicaci|monitoreo)|planta rectificadora|hy[- ]?control|bater|resumen de equipo|medidor de energ|inversor"

# Texto que puede aparecer impreso en el equipo (para --ocr).
OCR_DEVICE = [
    ("smu02c", r"SMU ?0?2C?"),
    ("esm02", r"ESM ?-? ?0?2"),
    ("r4875g", r"R ?4875 ?G"),
    ("r4850g", r"R ?4850 ?G"),
    ("stellar", r"STELLAR|HY[- ]?CONTROL"),
]

CAMPOS = [
    "order", "token_id", "media_id", "file_name", "question_id", "subsection",
    "tag", "device", "motivo", "exists", "bytes", "created_on", "lat", "lon",
    "respuesta", "ruta",
]

CAMPOS_REVISION = ["ok", "device_final", "device", "file_name", "order", "tag", "notas"]


def sin_acentos(txt: str) -> str:
    txt = unicodedata.normalize("NFKD", txt or "")
    return "".join(c for c in txt if not unicodedata.combining(c)).lower()


def clasificar(tag: str, subsection: str) -> tuple[str, str]:
    """Devuelve (dispositivos separados por |, motivo)."""
    t = sin_acentos(f"{tag} {subsection}")
    hits, motivos = [], []
    for dev, patron in REGLAS.items():
        if re.search(patron, t):
            hits.append(dev)
            motivos.append(f"tag:{dev}")
    if not hits and re.search(SECCIONES_UTILES, t):
        hits.append("sin_clasificar")
        motivos.append("seccion_util")
    return "|".join(hits), ";".join(motivos)


# ---------------------------------------------------------------- lectura

def iter_media(doc, ctx: dict | None = None):
    """Recorre el JSON y devuelve (media_dict, contexto) de cualquier forma.

    El contexto arrastra subseccion y respuesta de la pregunta que contiene
    la foto, para no depender de la forma exacta del JSON.
    """
    ctx = ctx or {}
    if isinstance(doc, dict):
        c = dict(ctx)
        if doc.get("subseccion"):
            c["subsection"] = doc["subseccion"]
        elif doc.get("name") and not c.get("subsection"):
            c["subsection"] = doc["name"]
        if "value" in doc or "option_choice" in doc:
            c["respuesta"] = str(doc.get("value") or doc.get("option_choice") or "")
        if doc.get("MediaId") and doc.get("FileName"):
            yield doc, c
        for v in doc.values():
            yield from iter_media(v, c)
    elif isinstance(doc, list):
        for v in doc:
            yield from iter_media(v, ctx)


def cargar_orden(carpeta: Path) -> list[dict]:
    """Lee formulario.json / respuestas.json de una orden y devuelve sus fotos."""
    filas: list[dict] = []
    for nombre in ("formulario.json", "respuestas.json"):
        f = carpeta / nombre
        if not f.exists():
            continue
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"  ! {f.name}: {exc}")
            continue
        vistos = set()
        for item, ctx in iter_media(doc):
            mid = str(item.get("MediaId") or "")
            if not mid or mid in vistos:
                continue
            vistos.add(mid)
            tag = str(item.get("Tag") or "")
            file_name = str(item.get("FileName") or "")
            sub = str(ctx.get("subsection") or "")
            device, motivo = clasificar(tag, sub)
            ruta = carpeta / "media" / file_name
            filas.append({
                "order": carpeta.name,
                "token_id": file_name.split("_")[0],
                "media_id": mid,
                "file_name": file_name,
                "question_id": str(item.get("QuestionId") or ""),
                "subsection": sub,
                "tag": tag,
                "device": device,
                "motivo": motivo,
                "exists": int(ruta.exists()),
                "bytes": ruta.stat().st_size if ruta.exists() else 0,
                "created_on": str(item.get("cOn") or ""),
                "lat": str(item.get("ImageLat") or ""),
                "lon": str(item.get("ImageLong") or ""),
                "respuesta": ctx.get("respuesta", ""),
                "ruta": str(ruta.relative_to(ROOT)) if ruta.exists() else "",
            })
        if filas:
            break
    return filas


def recolectar() -> list[dict]:
    if not FOTOS.exists():
        sys.exit(f"No existe {FOTOS}. Corre primero: python ffscraper.py photos --all")
    carpetas = sorted(p for p in FOTOS.iterdir() if p.is_dir())
    print(f"Ordenes descargadas: {len(carpetas)}")
    filas: list[dict] = []
    for i, c in enumerate(carpetas, 1):
        n = cargar_orden(c)
        if n:
            print(f"  [{i}/{len(carpetas)}] {c.name}: {len(n)} fotos")
        filas.extend(n)
    return filas


# ---------------------------------------------------------------- OCR opcional

def motor_ocr():
    """Devuelve una funcion imagen->texto, o None si no hay motor instalado."""
    try:
        from rapidocr_onnxruntime import RapidOCR  # pip install rapidocr-onnxruntime
        motor = RapidOCR()

        def leer(path: Path) -> str:
            res, _ = motor(str(path))
            return " ".join(x[1] for x in (res or []))

        print("OCR: rapidocr_onnxruntime")
        return leer
    except Exception:
        pass
    try:
        import pytesseract  # requiere el binario tesseract en el PATH
        from PIL import Image

        def leer(path: Path) -> str:
            return pytesseract.image_to_string(Image.open(path))

        print("OCR: pytesseract")
        return leer
    except Exception:
        return None


def aplicar_ocr(filas: list[dict]) -> None:
    leer = motor_ocr()
    if not leer:
        print("  (sin motor OCR: instala 'pip install rapidocr-onnxruntime')")
        return
    cambiadas = 0
    for i, r in enumerate(filas, 1):
        if not r["exists"] or not r["device"]:
            continue
        try:
            texto = leer(ROOT / r["ruta"])
        except Exception:
            continue
        plano = sin_acentos(texto).replace(" ", "")
        for dev, patron in OCR_DEVICE:
            if re.search(patron.replace(" ", ""), plano, re.I):
                if dev not in r["device"].split("|"):
                    r["device"] = dev if r["device"] == "sin_clasificar" else f"{r['device']}|{dev}"
                r["motivo"] += f";ocr:{dev}"
                cambiadas += 1
                break
        if i % 25 == 0:
            print(f"    OCR {i}/{len(filas)}")
    print(f"  OCR confirmo/cambio {cambiadas} fotos")


# ---------------------------------------------------------------- comandos

def escribir_csv(path: Path, campos: list[str], filas: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
        w.writeheader()
        w.writerows(filas)


def cmd_inventario(args) -> None:
    filas = recolectar()
    if not filas:
        sys.exit("No hay formularios con fotos. Descarga ordenes con 'photos'.")
    cand = [r for r in filas if r["device"]]
    print(f"\nFotos inventariadas : {len(filas)}")
    print(f"Candidatas           : {len(cand)}")
    if args.ocr:
        aplicar_ocr(cand)

    import collections
    print("\nCandidatas por dispositivo:")
    for dev, n in collections.Counter(
            d for r in cand for d in r["device"].split("|") if d).most_common():
        print(f"  {n:5d}  {dev}")

    print("\nCandidatas por pregunta (top 15):")
    for (sub, tag), n in collections.Counter((r["subsection"], r["tag"]) for r in cand).most_common(15):
        print(f"  {n:5d}  [{sub}] {tag[:90]}")

    SEL.mkdir(parents=True, exist_ok=True)
    escribir_csv(SEL / "fotos_inventario.csv", CAMPOS, filas)
    escribir_csv(SEL / "candidatas.csv", CAMPOS, cand)
    if not (SEL / "revision.csv").exists():
        escribir_csv(SEL / "revision.csv", CAMPOS_REVISION, [
            {"ok": "", "device_final": r["device"].replace("sin_clasificar", "").split("|")[0],
             "device": r["device"], "file_name": r["file_name"], "order": r["order"],
             "tag": r["tag"], "notas": ""} for r in cand])
    print(f"\nEscrito: {SEL / 'fotos_inventario.csv'}")
    print(f"Escrito: {SEL / 'candidatas.csv'}")
    print(f"Escrito: {SEL / 'revision.csv'}  (marca ok=1 y, si hace falta, corrige device_final)")
    print("Siguiente: python seleccionar_dispositivos.py galeria")


def cmd_galeria(args) -> None:
    src = SEL / "candidatas.csv"
    if not src.exists():
        sys.exit("Falta candidatas.csv. Corre primero: inventario")
    with src.open(encoding="utf-8-sig", newline="") as f:
        filas = list(csv.DictReader(f))
    rev = {}
    rp = SEL / "revision.csv"
    if rp.exists():
        with rp.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                rev[r["file_name"]] = r

    try:
        from PIL import Image
    except Exception:
        sys.exit("Falta Pillow: pip install pillow")

    THUMBS.mkdir(parents=True, exist_ok=True)
    grupos: dict[str, list[dict]] = {}
    for r in filas:
        for dev in (r["device"] or "otros").split("|"):
            if dev:
                grupos.setdefault(dev, []).append(r)

    orden_dev = ["stellar", "smu02c", "esm02", "r48xx", "sin_clasificar", "otros"]
    nombres = {"stellar": "Stellar / HY-CONTROL", "smu02c": "Huawei SMU02C",
               "esm02": "Huawei ESM-02", "r48xx": "Huawei R4875G / R4850G",
               "sin_clasificar": "Seccion util (revisar)", "otros": "Otros"}
    partes = ["""<!doctype html><meta charset="utf-8">
<title>Fotos candidatas por dispositivo</title>
<style>
body{font:14px system-ui;background:#111;color:#eee;margin:0;padding:16px}
h2{border-bottom:1px solid #444;padding-bottom:6px;margin-top:32px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px}
figure{margin:0;background:#1c1c1c;padding:8px;border-radius:8px}
img{width:100%;height:180px;object-fit:cover;border-radius:4px;background:#000}
figcaption{font-size:11px;color:#bbb;word-break:break-all;margin-top:6px}
.tag{color:#7fd;font-size:11px;display:block;margin-top:2px}
.ok{outline:2px solid #2e7d32}
a{color:#9cf}
</style>
<p>Marca <b>ok=1</b> en <code>seleccion/revision.csv</code> para las que quieras exportar.
Las miniaturas son solo para revisar; el original es el enlace del nombre.</p>"""]
    for dev in orden_dev:
        if dev not in grupos:
            continue
        lista = sorted(grupos[dev], key=lambda r: (r["order"], r["file_name"]))
        partes.append(f"<h2>{nombres[dev]} <small>({len(lista)})</small></h2><div class='grid'>")
        for r in lista:
            orig = Path(r["ruta"])
            if not orig.is_absolute():
                orig = ROOT / orig
            thumb = THUMBS / (orig.stem + ".jpg")
            if not thumb.exists() and orig.exists():
                try:
                    im = Image.open(orig)
                    im.thumbnail((420, 420))
                    im.convert("RGB").save(thumb, "JPEG", quality=80)
                except Exception:
                    thumb = None
            ok = (rev.get(r["file_name"], {}).get("ok") == "1")
            src_img = thumb.relative_to(SEL).as_posix() if isinstance(thumb, Path) and thumb.exists() else \
                Path("..", r["ruta"]).as_posix()
            partes.append(
                f"<figure class='{'ok' if ok else ''}'>"
                f"<a href='{Path('..', r['ruta']).as_posix()}' target='_blank'>"
                f"<img loading='lazy' src='{src_img}'></a>"
                f"<figcaption><a href='{Path('..', r['ruta']).as_posix()}' target='_blank'>{r['file_name']}</a>"
                f"<span class='tag'>{r['tag'][:120]}</span>"
                f"<span class='tag'>{r['order']} · {r['device']}</span></figcaption></figure>")
        partes.append("</div>")
    (SEL / "galeria.html").write_text("\n".join(partes), encoding="utf-8")
    print(f"Galeria: {SEL / 'galeria.html'}")
    print(f"Thumbs : {THUMBS}")
    print("Abre la galeria en el navegador, anota ok=1 en revision.csv y luego: exportar")


def cmd_exportar(args) -> None:
    rp = SEL / "revision.csv"
    if not rp.exists():
        sys.exit("Falta revision.csv. Corre primero: inventario")
    with rp.open(encoding="utf-8-sig", newline="") as f:
        filas = [r for r in csv.DictReader(f) if r["ok"].strip() == "1"]
    if not filas:
        sys.exit("Ninguna fila con ok=1 en revision.csv")

    inventario = {}
    ip = SEL / "fotos_inventario.csv"
    if ip.exists():
        with ip.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                inventario[r["file_name"]] = r

    exportadas = []
    for r in filas:
        dev = (r["device_final"] or r["device"] or "otros").split("|")[0].strip() or "otros"
        base = inventario.get(r["file_name"], {})
        origen = Path(base.get("ruta") or "")
        if not origen.is_absolute():
            origen = ROOT / origen
        if not origen.exists():
            print(f"  ! falta {origen}")
            continue
        destino = DATASET / dev
        destino.mkdir(parents=True, exist_ok=True)
        dst = destino / origen.name
        if not dst.exists():
            try:
                dst.hardlink_to(origen)
            except Exception:
                shutil.copy2(origen, dst)
        exportadas.append({
            "device": dev, "file": origen.name, "order": base.get("order", ""),
            "tag": base.get("tag", ""), "ruta": str(dst.relative_to(ROOT)),
        })

    escribir_csv(DATASET / "manifest.csv", ["device", "file", "order", "tag", "ruta"], exportadas)
    print(f"Exportadas {len(exportadas)} fotos a {DATASET}")
    for dev in sorted({e["device"] for e in exportadas}):
        print(f"  {sum(1 for e in exportadas if e['device'] == dev):5d}  {dev}")


PRIORIDAD = [
    r"luces de hy-control",
    r"hy-control funcionando",
    r"panel de control del rectificador",
    r"display del controlador",
    r"funcionamiento de plantas rectificadoras",
    r"noc hybrico",
    r"comunicaci.n de (bater|inversor|medidor)",
    r"terminales apretadas",
    r"conexiones de potencia y comunicaci",
]


def cmd_muestra(args) -> None:
    """Copia un set chico (N por pregunta y orden) desde candidatas.csv.

    Si ya existe manifest.csv, agrega solo fotos nuevas (no repite).
    """
    src = SEL / "candidatas.csv"
    if not src.exists():
        sys.exit("Falta candidatas.csv. Corre primero: inventario")
    with src.open(encoding="utf-8-sig", newline="") as f:
        filas = [r for r in csv.DictReader(f) if r["exists"] == "1"]

    previas: list[dict] = []
    mp = MUESTRA / "manifest.csv"
    if mp.exists():
        with mp.open(encoding="utf-8-sig", newline="") as f:
            previas = list(csv.DictReader(f))
        hechas = {p["file"] for p in previas}
        filas = [r for r in filas if r["file_name"] not in hechas]
        print(f"Ya en la muestra: {len(previas)} fotos (se saltan)")

    def rango(tag: str) -> int:
        t = sin_acentos(tag)
        for i, pat in enumerate(PRIORIDAD):
            if re.search(pat, t):
                return i
        return len(PRIORIDAD)

    filas.sort(key=lambda r: (rango(r["tag"]), r["order"], r["file_name"]))
    usadas: dict[tuple[str, str], int] = {}
    nuevas = []
    for r in filas:
        if len(nuevas) >= args.max:
            break
        clave = (r["order"], r["tag"])
        if usadas.get(clave, 0) >= args.por_pregunta:
            continue
        usadas[clave] = usadas.get(clave, 0) + 1
        devs = (r["device"] or "otros").split("|")
        if {"smu02c", "r48xx"} <= set(devs):
            dev = "rectificadora"
        else:
            dev = devs[0] or "otros"
        destino = MUESTRA / dev
        destino.mkdir(parents=True, exist_ok=True)
        origen = ROOT / r["ruta"]
        dst = destino / origen.name
        if not dst.exists():
            try:
                dst.hardlink_to(origen)
            except Exception:
                shutil.copy2(origen, dst)
        nuevas.append({
            "device": dev, "file": origen.name, "order": r["order"],
            "tag": r["tag"], "ruta": str(dst.relative_to(ROOT)),
        })

    todas = previas + nuevas
    escribir_csv(mp, ["device", "file", "order", "tag", "ruta"], todas)
    print(f"Nuevas: {len(nuevas)} | Total en la muestra: {len(todas)}")
    import collections
    for dev, n in collections.Counter(s["device"] for s in todas).most_common():
        print(f"  {n:4d}  {dev}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("inventario", help="CSV de fotos y candidatas + revision.csv")
    p.add_argument("--ocr", action="store_true", help="intenta leer el modelo impreso en la foto")
    p.set_defaults(func=cmd_inventario)

    p = sub.add_parser("galeria", help="galeria HTML con miniaturas")
    p.set_defaults(func=cmd_galeria)

    p = sub.add_parser("muestra", help="set chico: N fotos por pregunta y orden")
    p.add_argument("--por-pregunta", type=int, default=1)
    p.add_argument("--max", type=int, default=40)
    p.set_defaults(func=cmd_muestra)

    p = sub.add_parser("exportar", help="copia las fotos marcadas ok=1")
    p.set_defaults(func=cmd_exportar)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
