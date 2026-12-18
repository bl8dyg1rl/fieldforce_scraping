import os
import csv
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed
from tqdm import tqdm

# ================= CONFIGURACIÓN =================
# Pega aquí la ruta que copiaste (mantén la 'r' al inicio)
RUTA_PRINCIPAL = r'G:\Mi unidad\Documentación Ordenes de Trabajo Fieldforce'

NOMBRE_ARCHIVO = 'orden.csv'
COLUMNA_OBJETIVO = 'location'

# 'primero' -> primer valor de location (el más rápido)
# 'unicos'  -> une valores distintos separados por coma
# 'todos'   -> crea una fila por cada registro en orden.csv
MODO_EXTRACCION = 'primero'

# Hilos en paralelo (entre 8 y 12 es ideal para Google Drive de Escritorio)
HILOS = 10

# El Excel final se guardará en la misma carpeta donde pongas este script
ARCHIVO_SALIDA = 'Resumen_Sitios.xlsx'
# =================================================

def listar_nivel_2(entry_nivel_1):
    subcarpetas = []
    try:
        with os.scandir(entry_nivel_1.path) as it2:
            for entry2 in it2:
                if entry2.is_dir():
                    subcarpetas.append((entry_nivel_1.name, entry2.name, entry2.path))
    except Exception as e:
        print(f"Error listando '{entry_nivel_1.path}': {e}")
    return subcarpetas

def procesar_subcarpeta(info):
    n1_nombre, n2_nombre, n2_ruta = info
    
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
                    return [{'Carpeta': n2_nombre, 'location': None}]
                delim = ';' if primera_linea.count(';') > primera_linea.count(',') else ','
                f.seek(0)
                
                lector = csv.DictReader(f, delimiter=delim)
                if not lector.fieldnames:
                    return [{'Carpeta': n2_nombre, 'location': None}]
                
                col_real = next(
                    (c for c in lector.fieldnames if c and c.strip().lower() == COLUMNA_OBJETIVO.lower()),
                    None
                )
                if not col_real:
                    return [{'Carpeta': n2_nombre, 'location': 'Columna no encontrada'}]
                
                if MODO_EXTRACCION == 'primero':
                    for fila in lector:
                        val = fila.get(col_real)
                        if val is not None and str(val).strip() != '':
                            return [{'Carpeta': n2_nombre, 'location': val.strip()}]
                    return [{'Carpeta': n2_nombre, 'location': None}]
                
                valores = [
                    fila[col_real].strip() for fila in lector
                    if fila.get(col_real) is not None and str(fila[col_real]).strip() != ''
                ]
                if MODO_EXTRACCION == 'unicos':
                    unicos = list(dict.fromkeys(valores))
                    return [{'Carpeta': n2_nombre, 'location': ', '.join(unicos) if unicos else None}]
                else:
                    return [{'Carpeta': n2_nombre, 'location': v} for v in valores]
                    
        except UnicodeDecodeError:
            continue
        except Exception as e:
            return [{'Carpeta': n2_nombre, 'location': f'Error: {e}'}]
            
    return [{'Carpeta': n2_nombre, 'location': 'Error de codificación'}]

if __name__ == '__main__':
    if not os.path.exists(RUTA_PRINCIPAL):
        raise FileNotFoundError(f"No se encontró la ruta: {RUTA_PRINCIPAL}")

    print("1/2 Escaneando carpetas de Nivel 1 y Nivel 2...")
    carpetas_n1 = [e for e in os.scandir(RUTA_PRINCIPAL) if e.is_dir()]

    tareas_nivel_2 = []
    with ThreadPoolExecutor(max_workers=HILOS) as executor:
        for resultado in tqdm(executor.map(listar_nivel_2, carpetas_n1), total=len(carpetas_n1), desc="Nivel 1"):
            tareas_nivel_2.extend(resultado)

    print(f"Se encontraron {len(tareas_nivel_2)} subcarpetas de Nivel 2.")
    print(f"2/2 Leyendo '{NOMBRE_ARCHIVO}' en paralelo...")

    datos = []
    with ThreadPoolExecutor(max_workers=HILOS) as executor:
        futuros = [executor.submit(procesar_subcarpeta, item) for item in tareas_nivel_2]
        for futuro in tqdm(as_completed(futuros), total=len(futuros), desc="CSVs"):
            datos.extend(futuro.result())

    df_final = pd.DataFrame(datos)
    if not df_final.empty:
        df_final.sort_values(by='Carpeta', inplace=True)
        df_final.set_index('Carpeta', inplace=True)
        df_final.to_excel(ARCHIVO_SALIDA)
        print(f"\n¡Listo! Se guardaron {len(df_final)} registros en: {os.path.abspath(ARCHIVO_SALIDA)}")
    else:
        print("\nNo se encontraron archivos orden.csv en las subcarpetas.")