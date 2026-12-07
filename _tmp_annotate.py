import json, math

BASE = r"C:\Users\LUCETH\prueba_yolo\fotos_baterias"
IMG = "FF26525_s039_003_29047_32942_0_1_2025031713002927071.jpeg"

# (label, cx, cy, w, h, angulo_grados)
shapes = [
    # --- modulo superior: BAT13 ---
    ("bateria_unidad",             567.5, 256.0, 1135, 512, -1.0),
    ("bateria_numero",             231.0, 260.0,  262,  44,  0.0),
    ("bateria_serial",             339.0, 355.0,  460, 138,  0.0),
    ("bateria_positivo_vacio",     703.0, 355.0,   58, 118, -1.0),
    ("bateria_positivo_conectado", 816.0, 351.0,   62, 122, -1.0),
    ("bateria_negativo_conectado", 912.0, 342.0,   62, 122, -1.0),
    ("bateria_negativo_vacio",     995.0, 338.0,   58, 118, -1.0),
    # --- modulo inferior: BAT12 ---
    ("bateria_unidad",             576.0, 860.0, 1152, 610, -1.0),
    ("bateria_numero",             347.0, 956.0,  214,  56,  0.0),
    ("bateria_serial",             409.0, 1034.0, 330, 120,  0.0),
    ("bateria_puerto_rs485b_vacio", 20.0, 1052.0,  40,  50,  0.0),
    ("bateria_boton_reset",         72.0, 1060.0,  26,  22,  0.0),
    ("bateria_switch_add",         164.0, 1048.0,  78,  32,  0.0),
    # --- instrumento de medicion ---
    ("amperimetro_punta_medicion", 722.0, 650.0,  325, 295, 15.0),
    ("amperimetro_pantalla",       670.0, 1140.0, 200, 118,  0.0),
    # --- tierra ---
    ("bateria_tierra_conectado",  1112.0, 362.0,   60,  55,  0.0),
]

def box(cx, cy, w, h, ang):
    a = math.radians(ang)
    ca, sa = math.cos(a), math.sin(a)
    hw, hh = w / 2.0, h / 2.0
    corners = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
    pts = []
    for dx, dy in corners:
        pts.append([round(cx + dx * ca - dy * sa, 6), round(cy + dx * sa + dy * ca, 6)])
    direction = math.atan2(pts[1][1] - pts[0][1], pts[1][0] - pts[0][0]) % (2 * math.pi)
    return pts, direction

out_shapes = []
for label, cx, cy, w, h, ang in shapes:
    pts, direction = box(cx, cy, w, h, ang)
    out_shapes.append({
        "review_status": "pending",
        "direction": direction,
        "label": label,
        "score": None,
        "points": pts,
        "group_id": None,
        "description": "",
        "difficult": False,
        "shape_type": "rotation",
        "flags": {},
        "attributes": {},
        "kie_linking": [],
    })

doc = {
    "version": "4.3.2",
    "flags": {},
    "checked": False,
    "shapes": out_shapes,
    "imagePath": IMG,
    "imageData": None,
    "imageHeight": 1536,
    "imageWidth": 1152,
    "description": "",
}
p = BASE + r"\FF26525_s039_003_29047_32942_0_1_2025031713002927071.json"
with open(p, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, indent=2, ensure_ascii=False)
print("escrito:", p, "| shapes:", len(out_shapes))
