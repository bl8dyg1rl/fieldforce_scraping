import os
import csv
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed
from tqdm import tqdm

# ================= CONFIGURACIÓN =================
RUTA_PRINCIPAL = r'G:\Mi unidad\Documentación Ordenes de Trabajo Fieldforce'

# Archivo Excel que ya tiene las demás carpetas bien
EXCEL_COMPLETO = 'Resumen_Sitios_Completo.xlsx'

# Nombre exacto que quieres que aparezca en la columna Carpeta_Nivel_1
NOMBRE_ETIQUETA = 'Vandalismo / Hurto'

NOMBRE_ARCHIVO = 'orden.csv'
COLUMNA_OBJETIVO = 'location'
MODO_EXTRACCION = 'primero'  # 'primero', 'unicos' o 'todos'
HILOS = 10
# =================================================

def encontrar_carpeta_objetivo(ruta_principal):
    """Busca la carpeta aunque Windows haya cambiado la '/' por '_' o espacios."""
    for entry in os.scandir(ruta_principal):
        if entry.is_dir():
            nombre_lower = entry.name.lower()
            if 'vandalismo' in nombre_lower and 'hurto' in nombre_lower:
                return entry.path, entry.name
    return None, None

def procesar_subcarpeta(entry_n2):
    n2_nombre = entry_n2.name.strip()
    n2_ruta = entry_n2.path

    ruta_csv = os.path.join(n2_ruta, NOMBRE_ARCHIVO)
    if not os.path.isfile(ruta_csv):
        try:
            archivos = {e.name.lower().strip(): e.path for e in os.scandir(n2_ruta) if e.is_file()}
            ruta_csv = archivos.get(NOMBRE_ARCHIVO.lower())
        except Exception:
            ruta_csv = None

    if not ruta_csv:
        return []

    for enc in ('utf-8-sig', 'latin-1'):
        try:
            with open(ruta_csv, mode='r', encoding=enc, newline='') as f:
                primera_linea = f.readline()
                if not primera_linea:
                    return [{'Carpeta': n2_nombre, 'Carpeta_Nivel_1': NOMBRE_ETIQUETA, 'location': None}]
                delim = ';' if primera_linea.count(';') > primera_linea.count(',') else ','
                f.seek(0)

                lector = csv.DictReader(f, delimiter=delim)
                if not lector.fieldnames:
                    return [{'Carpeta': n2_nombre, 'Carpeta_Nivel_1': NOMBRE_ETIQUETA, 'location': None}]

                col_real = next(
                    (c for c in lector.fieldnames if c and c.strip().lower() == COLUMNA_OBJETIVO.lower()),
                    None
                )
                if not col_real:
                    return [{'Carpeta': n2_nombre, 'Carpeta_Nivel_1': NOMBRE_ETIQUETA, 'location': 'Columna no encontrada'}]

                if MODO_EXTRACCION == 'primero':
                    for fila in lector:
                        val = fila.get(col_real)
                        if val is not None and str(val).strip() != '':
                            return [{'Carpeta': n2_nombre, 'Carpeta_Nivel_1': NOMBRE_ETIQUETA, 'location': val.strip()}]
                    return [{'Carpeta': n2_nombre, 'Carpeta_Nivel_1': NOMBRE_ETIQUETA, 'location': None}]

                valores = [
                    fila[col_real].strip() for fila in lector
                    if fila.get(col_real) is not None and str(fila[col_real]).strip() != ''
                ]
                if MODO_EXTRACCION == 'unicos':
                    unicos = list(dict.fromkeys(valores))
                    return [{'Carpeta': n2_nombre, 'Carpeta_Nivel_1': NOMBRE_ETIQUETA, 'location': ', '.join(unicos) if unicos else None}]
                else:
                    return [{'Carpeta': n2_nombre, 'Carpeta_Nivel_1': NOMBRE_ETIQUETA, 'location': v} for v in valores]

        except UnicodeDecodeError:
            continue
        except Exception as e:
            return [{'Carpeta': n2_nombre, 'Carpeta_Nivel_1': NOMBRE_ETIQUETA, 'location': f'Error: {e}'}]

    return [{'Carpeta': n2_nombre, 'Carpeta_Nivel_1': NOMBRE_ETIQUETA, 'location': 'Error de codificación'}]

if __name__ == '__main__':
    ruta_objetivo, nombre_real = encontrar_carpeta_objetivo(RUTA_PRINCIPAL)
    if not ruta_objetivo:
        raise FileNotFoundError(f"No se encontró ninguna carpeta con 'Vandalismo' y 'Hurto' dentro de: {RUTA_PRINCIPAL}")

    print(f"Carpeta encontrada: '{nombre_real}'")
    subcarpetas = [e for e in os.scandir(ruta_objetivo) if e.is_dir()]
    print(f"Procesando {len(subcarpetas)} subcarpetas...")

    datos_nuevos = []
    with ThreadPoolExecutor(max_workers=HILOS) as executor:
        futuros = [executor.submit(procesar_subcarpeta, sub) for sub in subcarpetas]
        for fut in tqdm(as_completed(futuros), total=len(futuros), desc="Leyendo CSVs"):
            datos_nuevos.extend(fut.result())

    if not datos_nuevos:
        print("No se encontraron archivos orden.csv dentro de esa carpeta.")
        exit()

    df_nuevos = pd.DataFrame(datos_nuevos)
    df_nuevos['Carpeta'] = df_nuevos['Carpeta'].astype(str).str.strip()

    # Leer el Excel completo existente
    print(f"\nActualizando '{EXCEL_COMPLETO}'...")
    df_existente = pd.read_excel(EXCEL_COMPLETO)
    df_existente['Carpeta'] = df_existente['Carpeta'].astype(str).str.strip()

    # Eliminar versiones viejas/incompletas de esas mismas carpetas para reemplazarlas con los datos frescos
    df_sin_duplicados = df_existente[~df_existente['Carpeta'].isin(df_nuevos['Carpeta'])]

    # Unir lo que ya estaba bien + lo recién procesado de Vandalismo / Hurto
    df_final = pd.concat([df_sin_duplicados, df_nuevos], ignore_index=True)
    df_final.sort_values(by=['Carpeta_Nivel_1', 'Carpeta'], inplace=True)
    df_final.set_index('Carpeta', inplace=True)
    df_final = df_final[['Carpeta_Nivel_1', 'location']]

    # Sobrescribir el Excel completo (asegúrate de tenerlo cerrado en Excel antes de correr esto)
    df_final.to_excel(EXCEL_COMPLETO)
    print(f"¡Listo! Se agregaron/actualizaron {len(df_nuevos)} registros en {os.path.abspath(EXCEL_COMPLETO)}")