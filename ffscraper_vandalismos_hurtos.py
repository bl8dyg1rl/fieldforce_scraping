#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ffscraper_vandalismos_hurtos.py

Actualiza las carpetas de las tareas de tipo "Vandalismo / Hurto" que ya
estan en el Drive montado en tu PC. Solo agrega / actualiza:

    <carpeta de la tarea>/
        orden.csv     (resumen tipo Overview)
        orden.json
    <raiz>/
        ordenes_vandalismo_hurto.csv   (indice global de todas)

NO descarga fotos, videos ni formularios. No toca media/ ni formulario.*.

Uso:
    python ffscraper_vandalismos_hurtos.py --root "G:\\Mi unidad\\Fieldforce\\Vandalismo_Hurto"

    # ver que haria, sin escribir nada
    python ffscraper_vandalismos_hurtos.py --root "..." --dry-run

    # solo las primeras N carpetas
    python ffscraper_vandalismos_hurtos.py --root "..." --limit 5

    # otro nombre para el indice global
    python ffscraper_vandalismos_hurtos.py --root "..." --global-file ordenes_vandalismo_hurto.csv

Antes de ejecutar, el token debe estar vigente:
    python ffscraper.py token
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

import ffscraper as ff

ROOT = Path(__file__).resolve().parent
DEFAULT_TASK_TYPE = "Vandalismo / Hurto"
DEFAULT_GLOBAL = "ordenes_vandalismo_hurto.csv"


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

def pick(d: dict, keys: list) -> str:
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return str(v)
    return ""


def uniq(valores) -> list[str]:
    out: list[str] = []
    for v in valores:
        v = str(v or "").strip()
        if v and v not in out:
            out.append(v)
    return out


def build_row(task: dict, task_type_name: str, timeline: list | None = None) -> dict:
    """Misma fila que genera ffscraper.procesar_task para tareas."""
    locs = uniq(pick(x, ["EntityCode", "EntityName", "LocationCode", "SiteCode",
                         "LocationName", "SiteName", "Location", "Name", "Code"])
                for x in (task.get("_locations") or []))
    assigns = uniq(pick(x, ["Assignee", "Name", "FullName", "EmpFullName",
                            "EmployeeName", "UserName", "Initials", "Value"])
                   for x in (task.get("_assignees") or []))
    depts = uniq(pick(x, ["DepartmentName", "Department", "DepartmentTitle"])
                 for x in (task.get("_assignees") or []))
    resumen = pick(task, ["TaskSummary", "Description", "Summary"])
    if not resumen:
        for u in task.get("_udf") or []:
            qt = str(u.get("QuestionText") or "").lower()
            if "summary" in qt or "resumen" in qt:
                resumen = str(u.get("ResponseValue") or "").strip()
                if resumen:
                    break

    timeline = timeline or []
    timeline_desc = list(reversed(timeline))

    return {
        "number": task.get("TaskNumber") or f"TASK_{task.get('TaskId', '')}",
        "token_id": task.get("TaskId"),
        "location": "; ".join(locs),
        "workflow": pick(task, ["WorkFlow", "Workflow"]),
        "type": task_type_name or "",
        "planned_date": ff.fmt_ff(task.get("PlannedDate") or task.get("DueDate") or ""),
        "status": pick(task, ["Status"]),
        "created_by": pick(task, ["CreatedBy", "CreatedByName", "CreatedByUser",
                                  "CreatedByUserName", "CreatorName"]),
        "created_on": ff.fmt_ff(task.get("CreatedOn")),
        "completed_date": ff.fmt_ff(task.get("CompletedDate") or task.get("CompletedOn") or ""),
        "assigned_to": "; ".join(assigns),
        "assignee_departments": "; ".join(depts),
        "description": resumen,
        "last_activity_on": ff.fmt_ff(task.get("LastActivityOn") or ""),
        "last_activity_by": pick(task, ["LastActivityBy", "UpdatedBy", "ModifiedBy"]),
        "rejected_by_reviewer1": "", "rejected_on": "", "review_status": "",
        "accepted_reviewer1": "", "rejected_reviewer1": "",
        "accepted_reviewer2": "", "rejected_reviewer2": "",
        "timeline_last": " | ".join(
            f"{x['status']} ({x['created_by']}) {x['created_on']}" for x in timeline_desc[:3]),
        "actualizado": ff.ts(),
        "task_type_form": pick(task, ["FormType", "SurveyName", "TaskTypeForm"]),
        "task_summary": resumen,
        "project": pick(task, ["ProjectName", "Project"]),
        "timeline": " ; ".join(
            f"{x['status']} | {x['created_by']} | {x['created_on']}" for x in timeline_desc),
    }


def escribir_orden(folder: Path, task: dict, row: dict, timeline: list | None = None) -> None:
    (folder / "orden.json").write_text(json.dumps({
        "listado": task,
        "csv": row,
        "tipo": "task",
        "timeline": timeline or [],
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    with (folder / "orden.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=ff.CAMPOS_ORDEN)
        w.writeheader()
        w.writerow(row)


def cargar_global(path: Path) -> dict[str, dict]:
    existentes: dict[str, dict] = {}
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                if r.get("number"):
                    existentes[r["number"]] = {k: r.get(k, "") for k in ff.CAMPOS_ORDEN}
    return existentes


def guardar_global(path: Path, filas: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=ff.CAMPOS_ORDEN)
        w.writeheader()
        w.writerows(filas.values())


def leer_tarea_json(folder: Path) -> dict:
    p = folder / "tarea.json"
    if not p.exists():
        return {}
    try:
        return (json.loads(p.read_text(encoding="utf-8")) or {}).get("listado") or {}
    except Exception:
        return {}


def nombre_a_numero(nombre: str) -> str:
    m = re.match(r"(FFT\d+)", nombre.strip(), re.IGNORECASE)
    return m.group(1).upper() if m else nombre.strip()


# ----------------------------------------------------------------------------
# Principal
# ----------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Agrega orden.csv / orden.json a las carpetas de Vandalismo / Hurto en Drive")
    ap.add_argument("--root", required=True,
                    help="Carpeta raiz en Drive que contiene las carpetas FFTxxxxx")
    ap.add_argument("--task-type", default=DEFAULT_TASK_TYPE,
                    help="Tipo de tarea (por defecto 'Vandalismo / Hurto')")
    ap.add_argument("--global-file", default=DEFAULT_GLOBAL,
                    help="Nombre del CSV global dentro de --root")
    ap.add_argument("--limit", type=int, default=0, help="Limitar numero de carpetas")
    ap.add_argument("--dry-run", action="store_true", help="Mostrar sin escribir")
    args = ap.parse_args()

    root = Path(args.root)
    if not root.exists():
        sys.exit(f"No existe la carpeta: {root}")

    carpetas = [d for d in sorted(root.iterdir(), key=lambda p: p.name.lower())
                if d.is_dir() and (re.match(r"FFT", d.name, re.IGNORECASE)
                                   or (d / "tarea.json").exists())]
    if args.limit:
        carpetas = carpetas[: args.limit]
    if not carpetas:
        sys.exit("No encontre carpetas FFTxxxxx dentro de --root")

    ff.log(f"Carpetas encontradas en Drive: {len(carpetas)}")

    tok = ff.resolve_token(None)
    headers = {
        "Token": tok,
        "Authorization": f"Bearer {tok}",
        "Referer": ff.ORIGIN + "/",
    }

    with sync_playwright() as p:
        req = p.request.new_context(extra_http_headers=headers, timeout=180_000)
        tipo_id, tipo_nombre = ff.resolver_task_type(req, tok, args.task_type)
        if tipo_id is None:
            sys.exit("No pude resolver el tipo de tarea")
        ff.log(f"Tipo: {tipo_nombre} (TaskTypeId {tipo_id})")

        tasks = ff.fetch_tasks(req, tok, tipo_id)
        ff.log(f"Tareas en Fieldforce: {len(tasks)}")

        timelines: dict[int, list] = {}
        for t in tasks:
            tid = t.get("TaskId")
            if not tid:
                continue
            try:
                tl = ff.get_task_timeline(req, tok, int(tid))
                timelines[int(tid)] = ff.normalizar_timeline(tl.get("StatusTimelinelist") or [])
            except Exception as exc:
                timelines[int(tid)] = []
                ff.log(f"  aviso: timeline {tid} no disponible ({str(exc).splitlines()[0][:80]})")

    por_id = {int(t["TaskId"]): t for t in tasks if t.get("TaskId")}
    por_numero = {str(t.get("TaskNumber", "")).upper(): t for t in tasks if t.get("TaskNumber")}

    global_path = root / args.global_file
    global_rows = {} if args.dry_run else cargar_global(global_path)
    if args.dry_run and global_path.exists():
        global_rows = cargar_global(global_path)

    ok = sin_match = error = 0
    for i, folder in enumerate(carpetas, 1):
        prev = leer_tarea_json(folder)
        tid = prev.get("TaskId")
        numero = str(prev.get("TaskNumber") or nombre_a_numero(folder.name)).upper()

        task = None
        if tid is not None:
            task = por_id.get(int(tid))
        if task is None:
            task = por_numero.get(numero)

        if task is None:
            sin_match += 1
            ff.log(f"[{i}/{len(carpetas)}] {folder.name}  NO esta en el listado actual de Fieldforce")
            continue

        timeline = timelines.get(int(task.get("TaskId") or 0), [])
        row = build_row(task, tipo_nombre, timeline)
        numero = str(row["number"]).upper()

        if args.dry_run:
            ff.log(f"[{i}/{len(carpetas)}] {folder.name} -> {numero} | "
                   f"loc={row['location']} | asignado={row['assigned_to']} | "
                   f"form={row['task_type_form']} | proyecto={row['project']} | "
                   f"creado_por={row['created_by']} | creado={row['created_on']} | "
                   f"timeline={row['timeline_last'][:70]!r}")
        else:
            try:
                escribir_orden(folder, task, row, timeline)
                global_rows[numero] = row
                ok += 1
                ff.log(f"[{i}/{len(carpetas)}] {folder.name}  OK  "
                       f"(loc={row['location'] or '-'} | asignado={row['assigned_to'] or '-'})")
            except Exception as exc:
                error += 1
                ff.log(f"[{i}/{len(carpetas)}] {folder.name}  ERROR: {str(exc).splitlines()[0][:120]}")

    if not args.dry_run and ok:
        try:
            guardar_global(global_path, global_rows)
            ff.log(f"Indice global actualizado: {global_path}")
        except Exception as exc:
            ff.log(f"No pude escribir {global_path.name}: {str(exc).splitlines()[0][:120]}")

    print()
    print(f"Actualizadas: {ok} | Sin coincidencia en Fieldforce: {sin_match} | "
          f"Errores: {error} | Total: {len(carpetas)}")
    if args.dry_run:
        print("(dry-run: no se escribio nada)")


if __name__ == "__main__":
    main()
