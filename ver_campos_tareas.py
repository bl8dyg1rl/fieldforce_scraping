#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ver_campos_tareas.py - Diagnostico: muestra la forma real de TaskLocations,
TaskAssignees y Labels que devuelve GetTaskList para un tipo de tarea.

Uso:
    python ver_campos_tareas.py
    python ver_campos_tareas.py --task-type "Vandalismo / Hurto"
"""

import argparse
import json

from playwright.sync_api import sync_playwright
import ffscraper as ff


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task-type", default="Vandalismo / Hurto")
    args = ap.parse_args()

    tok = ff.resolve_token(None)
    headers = {"Token": tok, "Authorization": f"Bearer {tok}", "Referer": ff.ORIGIN + "/"}

    with sync_playwright() as p:
        req = p.request.new_context(extra_http_headers=headers, timeout=180_000)
        tipo_id, tipo_nombre = ff.resolver_task_type(req, tok, args.task_type)
        print("tipo:", tipo_nombre, "->", tipo_id)

        payload = {
            "IsAdvanceSearch": False, "Filters": [], "SearchQuery": "", "SearchResultId": 0,
            "PageNumber": 0, "PageSize": 1, "ModuleId": 156, "SortIndex": 1, "SortOrder": "desc",
            "CallingSource": None, "SearchCategoryId": 0, "SearchId": 0, "CategoryId": 0,
            "TaskTypeId": tipo_id, **ff._session_fields(tok),
        }
        d = ff._post_json(req, "/api/TaskManagement/GetTaskList", payload)

    def muestra(nombre: str, arr) -> None:
        print("\n===", nombre, "len:", len(arr) if isinstance(arr, list) else "?", "===")
        if isinstance(arr, list):
            for x in arr[:3]:
                print(json.dumps(x, ensure_ascii=False, indent=2)[:1200])

    t = (d.get("TaskList") or [{}])[0]
    print("\n=== claves de la tarea ===")
    for k, v in t.items():
        print(f"  {k:22} {str(v)[:80]}")

    print("\n=== campos concretos ===")
    for k in ("CreatedBy", "CreatedByName", "CreatedByUser", "CreatedOn",
              "TaskSummary", "Description", "Summary", "ProjectName", "FormType",
              "WorkFlow", "Status", "TaskNumber"):
        print(f"  {k:18} {t.get(k)!r}")

    muestra("UserDefinedFieldsResponses", d.get("UserDefinedFieldsResponses"))
    muestra("TaskLocations", d.get("TaskLocations"))
    muestra("TaskAssignees", d.get("TaskAssignees"))
    muestra("Labels", d.get("Labels"))
    muestra("TaskDropdowns", d.get("TaskDropdowns"))


if __name__ == "__main__":
    main()
