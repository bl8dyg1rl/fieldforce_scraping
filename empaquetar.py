#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
empaquetar.py - Crea Imagenes.zip dentro de cada orden con SOLO fotos y videos.

Los formulario.csv/json y orden.csv/json quedan fuera del ZIP, sin tocar.

Uso:
    python empaquetar.py
    python empaquetar.py --skip-file subidos.txt
    python empaquetar.py --delete-media
    python empaquetar.py --force
"""

import argparse
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FOTOS = ROOT / "fotos"


def main() -> None:
    ap = argparse.ArgumentParser(description="Crea Imagenes.zip por orden")
    ap.add_argument("--skip-file", help="Archivo de texto con numeros de orden a omitir")
    ap.add_argument("--delete-media", action="store_true",
                    help="Borrar la carpeta media/ despues de crear el ZIP")
    ap.add_argument("--force", action="store_true",
                    help="Recrear Imagenes.zip aunque ya exista")
    args = ap.parse_args()

    if not FOTOS.exists():
        sys.exit(f"No existe {FOTOS}")

    omitir: set[str] = set()
    if args.skip_file:
        p = Path(args.skip_file)
        if p.exists():
            omitir = {ln.strip() for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()}
            print(f"Ordenes a omitir: {len(omitir)}")
        else:
            print(f"Aviso: no existe {p}, no se omite ninguna")

    total_ok = total_skip = total_err = 0
    bytes_total = 0

    for folder in sorted(FOTOS.iterdir()):
        if not folder.is_dir():
            continue
        orden = folder.name

        if orden in omitir:
            print(f"  {orden:12} omitida (ya subida)")
            total_skip += 1
            continue

        media = folder / "media"
        if not media.exists():
            print(f"  {orden:12} sin carpeta media/")
            total_skip += 1
            continue

        zpath = folder / "Imagenes.zip"
        if zpath.exists() and not args.force:
            print(f"  {orden:12} ya tiene Imagenes.zip ({zpath.stat().st_size/1048576:.1f} MB)")
            total_skip += 1
            continue

        try:
            n = 0
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
                for f in sorted(media.rglob("*")):
                    if f.is_file():
                        z.write(f, f.relative_to(media))
                        n += 1
            size = zpath.stat().st_size
            bytes_total += size
            total_ok += 1
            print(f"  {orden:12} Imagenes.zip  {n:>4} archivos  {size/1048576:>8.1f} MB")
        except Exception as exc:
            total_err += 1
            print(f"  {orden:12} ERROR: {exc}")
            continue

        if args.delete_media:
            shutil.rmtree(media, ignore_errors=True)

    print()
    print(f"Empaquetadas: {total_ok} | omitidas: {total_skip} | errores: {total_err}")
    print(f"Tamaño generado: {bytes_total/1073741824:.2f} GB")


if __name__ == "__main__":
    main()
