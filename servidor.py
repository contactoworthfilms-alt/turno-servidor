# Uso: pip install -r requirements.txt && python3 servidor.py  (puerto 8080 o variable PORT)
# Salas online en /ws y cuentas por POST en /. Las cuentas se guardan en datos.json.
import json, os, time, hashlib, hmac
import random
from aiohttp import web, WSMsgType

ARCHIVO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datos.json")
PRECIOS = {"Original": 0, "Arena": 100, "Bosque": 150, "Glaciar": 250, "Carmesí": 350, "Violeta": 500, "Dorado": 1000}
cupos = {}
try:
    with open(ARCHIVO, encoding="utf-8") as f:
        cuentas = json.load(f)
except FileNotFoundError:
    cuentas = {}

def nivel(e):
    return min(20, e["xp"] // 100)

def hacer(uid, e, accion, dato):
    if accion == "baja":
        # Límite contra trampas: hasta 10 de golpe y después 1 cada 2 segundos
        ahora = time.time()
        cupo, antes = cupos.get(uid, (10, ahora))
        cupo = min(10, cupo + (ahora - antes) / 2)
        n = max(0, min(int(dato), int(cupo)))
        cupos[uid] = (cupo - n, ahora)
        e["oro"] += 10 * n
        e["xp"] += 25 * n
    elif accion in ("comprar", "equipar"):
        if dato not in PRECIOS:
            return "Ese color no existe"
        if accion == "equipar":
            if dato in e["inventario"]:
                e["equipado"] = dato
        elif dato in e["inventario"]:
            return "Ya lo tenés"
        elif e["oro"] < PRECIOS[dato]:
            return "Te falta oro"
        else:
            e["oro"] -= PRECIOS[dato]
            e["inventario"].append(dato)
            return "Compraste " + dato
    elif accion == "cobrar":
        n = int(dato)
        if 1 <= n <= nivel(e) and n not in e["cobrados"]:
            e["cobrados"].append(n)
            e["oro"] += 50
            return "+50 de oro"
    elif accion == "amigo":
        nombre = str(dato).strip()[:20]
        if nombre and nombre not in e["amigos"] and len(e["amigos"]) < 50:
            e["amigos"].append(nombre)
    elif accion == "borrar_amigo":
        if dato in e["amigos"]:
            e["amigos"].remove(dato)
    elif accion == "clan":
        e["clan"] = str(dato).strip()[:20]
    return ""

salas = {}  # codigo -> {"publica", "gente": {lugar: (ws, nombre)}, "mapa": None hasta empezar}

async def cuenta(req):
    try:
        p = await req.json()
        uid, clave = str(p["id"])[:32], str(p["clave"])
        huella = hashlib.sha256(clave.encode()).hexdigest()
        c = cuentas.get(uid)
        if c is None:
            c = cuentas[uid] = {"huella": huella, "estado": {"oro": 200, "xp": 0, "inventario": ["Original"], "equipado": "Original", "cobrados": [], "amigos": [], "clan": ""}}
        if not hmac.compare_digest(c["huella"], huella):
            return web.json_response({"ok": False}, status=403)
        e = c["estado"]
        msg = hacer(uid, e, p["accion"], p.get("dato"))
        miembros = sum(1 for x in cuentas.values() if e["clan"] and x["estado"]["clan"] == e["clan"])
        with open(ARCHIVO + ".tmp", "w", encoding="utf-8") as f:
            json.dump(cuentas, f)
        os.replace(ARCHIVO + ".tmp", ARCHIVO)
        return web.json_response({"ok": True, "msg": msg, "estado": dict(e, miembros=miembros)})
    except (ValueError, KeyError, TypeError):
        return web.json_response({"ok": False}, status=400)

async def enviar(ws, m):
    try:
        await ws.send_json(m)
    except (ConnectionError, RuntimeError):
        pass

async def avisar(codigo):
    s = salas[codigo]
    nombres = {str(k): v[1] for k, v in s["gente"].items()}
    for lugar, (ws, _) in list(s["gente"].items()):
        await enviar(ws, {"t": "sala", "codigo": codigo, "lugar": lugar, "jugadores": nombres})

async def sala_ws(req):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=8192)
    await ws.prepare(req)
    codigo, lugar = None, None
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                m = json.loads(msg.data)
                t = m["t"]
            except (ValueError, KeyError, TypeError):
                continue
            if codigo is None and t in ("rapida", "crear", "unir"):
                nombre = str(m.get("n", "Jugador")).strip()[:14] or "Jugador"
                elegida = None
                if t == "rapida":
                    libres = [c for c, s in salas.items() if s["publica"] and len(s["gente"]) < 4]
                    elegida = random.choice(libres) if libres else None
                elif t == "unir":
                    elegida = str(m.get("codigo", "")).strip().upper()
                    if elegida not in salas or len(salas[elegida]["gente"]) >= 4:
                        await enviar(ws, {"t": "error", "msg": "Sala llena" if elegida in salas else "No existe esa sala"})
                        continue
                if elegida is None:
                    elegida = next(c for c in iter(lambda: "".join(random.choices("ABCDEFGHJKMNPQRSTUVWXYZ23456789", k=4)), None) if c not in salas)
                    salas[elegida] = {"publica": t == "rapida", "gente": {}, "mapa": None}
                codigo = elegida
                s = salas[codigo]
                lugar = next(i for i in range(4) if i not in s["gente"])
                nombres = [v[1] for v in s["gente"].values()]
                while nombre in nombres:
                    nombre += str(lugar + 1)
                s["gente"][lugar] = (ws, nombre)
                await avisar(codigo)
                if s["mapa"] is not None:  # entra con la partida ya empezada
                    await enviar(ws, {"t": "empezar", "mapa": s["mapa"]})
            elif codigo in salas:
                s = salas[codigo]
                if t == "empezar" and lugar == 0 and s["mapa"] is None:
                    s["mapa"] = int(m.get("mapa", 0))
                    for otro, _ in list(s["gente"].values()):
                        await enviar(otro, {"t": "empezar", "mapa": s["mapa"]})
                elif t == "d":  # el anfitrión habla con todos; los demás, con el anfitrión
                    destinos = [k for k in s["gente"] if k != 0] if lugar == 0 else [0]
                    for k in destinos:
                        if k in s["gente"]:
                            await enviar(s["gente"][k][0], {"t": "d", "de": lugar, "d": m.get("d")})
    finally:
        if codigo in salas:
            s = salas[codigo]
            s["gente"].pop(lugar, None)
            if lugar == 0 or not s["gente"]:  # sin anfitrión se cierra la sala
                del salas[codigo]
                for otro, _ in list(s["gente"].values()):
                    await enviar(otro, {"t": "cerrada"})
            else:
                await avisar(codigo)
    return ws

async def inicio(req):
    return web.Response(text="Turno Nocturno: servidor activo")

app = web.Application(client_max_size=4096)
app.add_routes([web.get("/", inicio), web.post("/", cuenta), web.get("/ws", sala_ws)])
web.run_app(app, port=int(os.environ.get("PORT", 8080)))
