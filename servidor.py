# Uso: pip install -r requirements.txt && python3 servidor.py  (puerto 8080 o variable PORT)
# Cuentas por POST en / y salas en /ws. Con DATABASE_URL las cuentas van a Postgres;
# sin ella, a datos.json (que en Render gratis se borra al reiniciar).
import asyncio, hashlib, hmac, json, os, random, re, secrets, time
from aiohttp import web, WSMsgType

ARCHIVO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datos.json")
BASE = re.sub(r"([?&])channel_binding=[^&]*&?", r"\1", os.environ.get("DATABASE_URL", "")).rstrip("?&")
cuentas, intentos, bd = {}, {}, None
presentes = {}  # id de cada juego en línea -> última vez que avisó

async def abrir_datos(app):
    global bd
    if BASE:
        import asyncpg
        bd = await asyncpg.create_pool(BASE, min_size=0, max_size=4)
        await bd.execute("create table if not exists cuentas (id text primary key, datos text not null)")
        for f in await bd.fetch("select id, datos from cuentas"):
            cuentas[f["id"]] = json.loads(f["datos"])
    elif os.path.exists(ARCHIVO):
        with open(ARCHIVO, encoding="utf-8") as f:
            cuentas.update(json.load(f))

async def grabar(uid):
    if bd:
        await bd.execute("insert into cuentas values ($1, $2) on conflict (id) do update set datos = $2", uid, json.dumps(cuentas[uid]))
    else:
        with open(ARCHIVO + ".tmp", "w", encoding="utf-8") as f:
            json.dump(cuentas, f)
        os.replace(ARCHIVO + ".tmp", ARCHIVO)

def huella(clave, sal):
    return hashlib.pbkdf2_hmac("sha256", clave.encode(), bytes.fromhex(sal), 100_000).hex()

def responder(ok, codigo=200, **datos):
    return web.json_response(dict(datos, ok=ok), status=codigo, headers={"Access-Control-Allow-Origin": "*"})

async def permisos(req):
    return web.Response(headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type"})

async def cuenta(req):
    try:
        p = await req.json()
        if p["accion"] == "presencia":
            ahora, quien = time.time(), str(p["id"])[:32]
            if p.get("en"):
                presentes[quien] = ahora
            else:
                presentes.pop(quien, None)
            for k in [k for k, t in presentes.items() if ahora - t > 30]:
                del presentes[k]
            return responder(True, conectados=len(presentes))
        accion, nombre = p["accion"], str(p["usuario"]).strip()
        uid = nombre.lower()
        c = cuentas.get(uid)
        if accion in ("registrar", "entrar"):
            clave = str(p["clave"])
            if accion == "registrar":
                if not re.fullmatch(r"\w{3,14}", nombre) or not 6 <= len(clave) <= 64:
                    return responder(False, msg="Nombre de 3 a 14 letras o números y contraseña de 6 o más")
                if c:
                    return responder(False, msg="Ese nombre ya está usado")
                sal = secrets.token_hex(16)
                h = await asyncio.to_thread(huella, clave, sal)
                if uid in cuentas:
                    return responder(False, msg="Ese nombre ya está usado")
                c = cuentas[uid] = {"nombre": nombre, "sal": sal, "huella": h, "tokens": [], "datos": dict(p.get("datos") or {})}
            else:
                ahora = time.time()
                previos = [t for t in intentos.get(uid, []) if ahora - t < 300]
                if len(previos) >= 10:
                    return responder(False, msg="Demasiados intentos, esperá 5 minutos")
                intentos[uid] = previos + [ahora]
                if not c or not hmac.compare_digest(c["huella"], await asyncio.to_thread(huella, clave, c["sal"])):
                    return responder(False, msg="Nombre o contraseña incorrectos")
                intentos.pop(uid)
            token = secrets.token_hex(24)
            c["tokens"] = (c["tokens"] + [hashlib.sha256(token.encode()).hexdigest()])[-5:]
            await grabar(uid)
            return responder(True, usuario=c["nombre"], token=token, datos=c["datos"])
        if not c or hashlib.sha256(str(p["token"]).encode()).hexdigest() not in c["tokens"]:
            return responder(False, 403, msg="La sesión venció, entrá de nuevo")
        if accion == "guardar":
            if not isinstance(p["datos"], dict):
                return responder(False, 400)
            c["datos"] = p["datos"]
            await grabar(uid)
            return responder(True)
        if accion == "cargar":
            return responder(True, datos=c["datos"])
        return responder(False, 400)
    except (ValueError, KeyError, TypeError):
        return responder(False, 400)

salas = {}  # codigo -> {"publica", "gente": {lugar: (ws, nombre)}, "mapa": None hasta empezar}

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

app = web.Application(client_max_size=1_000_000)
app.on_startup.append(abrir_datos)
app.add_routes([web.get("/", inicio), web.post("/", cuenta), web.options("/", permisos), web.get("/ws", sala_ws)])
web.run_app(app, port=int(os.environ.get("PORT", 8080)))
