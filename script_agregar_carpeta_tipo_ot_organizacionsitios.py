import os
import pandas as pd
from concurrent.futures import ThreadPoolExecutor
from tqdm import tqdm

# ================= CONFIGURACIÓN =================
RUTA_PRINCIPAL = r'G:\Mi unidad\Documentación Ordenes de Trabajo Fieldforce'
EXCEL_ACTUAL = 'Resumen_Sitios.xlsx'
EXCEL_NUEVO = 'Resumen_Sitios_Completo.xlsx'
HILOS = 10
# =================================================

def mapear_nivel_2(entry_nivel_1):
    pares = []
    try:
        with os.scandir(entry_nivel_1.path) as it2:
            for entry2 in it2:
                if entry2.is_dir():
                    # Guarda (nombre_carpeta_nivel_2, nombre_carpeta_nivel_1)
                    pares.append((entry2.name.strip(), entry_nivel_1.name.strip()))
    except Exception as e:
        print(f"Error listando '{entry_nivel_1.path}': {e}")
    return pares

if __name__ == '__main__':
    print("1/2 Leyendo tu Excel actual...")
    df = pd.read_excel(EXCEL_ACTUAL)
    
    # Asegurar que la columna 'Carpeta' se lea como texto para que el cruce no falle
    df['Carpeta'] = df['Carpeta'].astype(str).str.strip()

    print("2/2 Escaneando solo nombres de carpetas (sin abrir CSVs)...")
    carpetas_n1 = [e for e in os.scandir(RUTA_PRINCIPAL) if e.is_dir()]

    mapa_padre = {}
    with ThreadPoolExecutor(max_workers=HILOS) as executor:
        for resultado in tqdm(executor.map(mapear_nivel_2, carpetas_n1), total=len(carpetas_n1), desc="Carpetas"):
            for n2, n1 in resultado:
                mapa_padre[n2] = n1

    # Cruzar y agregar la columna nueva
    df['Carpeta_Nivel_1'] = df['Carpeta'].map(mapa_padre)

    # Reordenar columnas para que Carpeta quede de índice y Carpeta_Nivel_1 al lado
    df.sort_values(by=['Carpeta_Nivel_1', 'Carpeta'], inplace=True)
    df.set_index('Carpeta', inplace=True)
    df = df[['Carpeta_Nivel_1', 'location']]

    df.to_excel(EXCEL_NUEVO)
    
    sin_cruce = df['Carpeta_Nivel_1'].isna().sum()
    print(f"\n¡Listo! Archivo guardado como: {os.path.abspath(EXCEL_NUEVO)}")
    if sin_cruce > 0:
        print(f"Aviso: {sin_cruce} filas no encontraron coincidencia de carpeta.")