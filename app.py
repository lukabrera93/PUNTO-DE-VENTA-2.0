import csv, io, unicodedata, os, re, sqlite3, shutil, datetime, secrets, threading, webbrowser
from pathlib import Path
from contextlib import contextmanager
from functools import wraps
from flask import Flask, request, jsonify, session, g, send_from_directory, Response
from werkzeug.security import generate_password_hash, check_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
BACKUPS = os.path.join(BASE, "respaldos")
os.makedirs(DATA, exist_ok=True)
os.makedirs(BACKUPS, exist_ok=True)
DB = os.environ.get("POS_DB", os.path.join(DATA, "pos.db"))
REDONDEO = 100  # los precios se redondean a multiplos de 100 Gs.

app = Flask(__name__, static_folder="static", static_url_path="")
_kf = os.path.join(DATA, "secret.key")
if not os.path.exists(_kf):
    with open(_kf, "w") as f:
        f.write(secrets.token_hex(32))
with open(_kf) as f:
    app.secret_key = f.read().strip()
app.config.update(SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=500 * 1024 * 1024,
                  PERMANENT_SESSION_LIFETIME=datetime.timedelta(hours=12))

SCHEMA = """
CREATE TABLE IF NOT EXISTS usuarios(
 id INTEGER PRIMARY KEY, nombre TEXT NOT NULL, usuario TEXT UNIQUE NOT NULL,
 clave_hash TEXT NOT NULL, rol TEXT NOT NULL DEFAULT 'administrador',
 activo INTEGER NOT NULL DEFAULT 1, creado_en TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS configuracion(clave TEXT PRIMARY KEY, valor TEXT);
CREATE TABLE IF NOT EXISTS productos(
 id INTEGER PRIMARY KEY, nombre TEXT NOT NULL, medida TEXT NOT NULL DEFAULT '',
 costo_vigente INTEGER NOT NULL CHECK(costo_vigente>=0),
 porcentaje_ganancia REAL NOT NULL CHECK(porcentaje_ganancia>=0),
 precio_venta INTEGER NOT NULL,
 stock_actual INTEGER NOT NULL DEFAULT 0 CHECK(stock_actual>=0),
 stock_minimo INTEGER NOT NULL DEFAULT 0,
 activo INTEGER NOT NULL DEFAULT 1, creado_en TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS historial_costos_precios(
 id INTEGER PRIMARY KEY, producto_id INTEGER NOT NULL REFERENCES productos(id),
 fecha_hora TEXT NOT NULL, costo_anterior INTEGER, costo_nuevo INTEGER,
 precio_anterior INTEGER, precio_nuevo INTEGER, origen TEXT NOT NULL, usuario_id INTEGER);
CREATE TABLE IF NOT EXISTS proveedores(
 id INTEGER PRIMARY KEY, nombre TEXT UNIQUE NOT NULL, ruc TEXT, telefono TEXT, ciudad TEXT,
 activo INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS compras(
 id INTEGER PRIMARY KEY, fecha_hora TEXT NOT NULL, proveedor_id INTEGER REFERENCES proveedores(id),
 nro_comprobante TEXT, lugar_compra TEXT, total INTEGER NOT NULL, usuario_id INTEGER,
 estado TEXT NOT NULL DEFAULT 'registrada');
CREATE TABLE IF NOT EXISTS compras_detalle(
 id INTEGER PRIMARY KEY, compra_id INTEGER NOT NULL REFERENCES compras(id),
 producto_id INTEGER NOT NULL REFERENCES productos(id),
 cantidad INTEGER NOT NULL CHECK(cantidad>0), costo_unitario INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ventas(
 id INTEGER PRIMARY KEY, numero INTEGER UNIQUE NOT NULL, fecha_hora TEXT NOT NULL,
 usuario_id INTEGER, total INTEGER NOT NULL, estado TEXT NOT NULL DEFAULT 'completada');
CREATE TABLE IF NOT EXISTS ventas_detalle(
 id INTEGER PRIMARY KEY, venta_id INTEGER NOT NULL REFERENCES ventas(id),
 producto_id INTEGER NOT NULL REFERENCES productos(id), nombre_producto TEXT NOT NULL,
 cantidad INTEGER NOT NULL CHECK(cantidad>0), precio_unitario INTEGER NOT NULL,
 costo_unitario INTEGER NOT NULL, subtotal INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pagos_venta(
 id INTEGER PRIMARY KEY, venta_id INTEGER NOT NULL REFERENCES ventas(id),
 forma_pago TEXT NOT NULL, monto INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS movimientos_stock(
 id INTEGER PRIMARY KEY, producto_id INTEGER NOT NULL REFERENCES productos(id),
 fecha_hora TEXT NOT NULL, tipo TEXT NOT NULL, cantidad INTEGER NOT NULL,
 stock_resultante INTEGER NOT NULL, referencia_id INTEGER, usuario_id INTEGER);
CREATE TABLE IF NOT EXISTS presupuestos(
 id INTEGER PRIMARY KEY, numero INTEGER UNIQUE NOT NULL, fecha_hora TEXT NOT NULL, valido_hasta TEXT NOT NULL,
 cliente TEXT, observaciones TEXT, usuario_id INTEGER, total INTEGER NOT NULL,
 estado TEXT NOT NULL DEFAULT 'pendiente', venta_id INTEGER REFERENCES ventas(id));
CREATE TABLE IF NOT EXISTS presupuestos_detalle(
 id INTEGER PRIMARY KEY, presupuesto_id INTEGER NOT NULL REFERENCES presupuestos(id),
 producto_id INTEGER NOT NULL REFERENCES productos(id), nombre_producto TEXT NOT NULL,
 cantidad INTEGER NOT NULL CHECK(cantidad>0), precio_unitario INTEGER NOT NULL, subtotal INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cajas(
 id INTEGER PRIMARY KEY, abierta_en TEXT NOT NULL, usuario_apertura_id INTEGER, monto_inicial INTEGER NOT NULL DEFAULT 0,
 cerrada_en TEXT, usuario_cierre_id INTEGER, efectivo_esperado INTEGER, efectivo_contado INTEGER, diferencia INTEGER,
 observaciones TEXT, estado TEXT NOT NULL DEFAULT 'abierta');
CREATE TABLE IF NOT EXISTS movimientos_caja(
 id INTEGER PRIMARY KEY, caja_id INTEGER NOT NULL REFERENCES cajas(id), fecha_hora TEXT NOT NULL,
 tipo TEXT NOT NULL, concepto TEXT NOT NULL, forma_pago TEXT NOT NULL, monto INTEGER NOT NULL CHECK(monto>0),
 referencia_id INTEGER, descripcion TEXT, usuario_id INTEGER);
CREATE INDEX IF NOT EXISTS ix_movcaja ON movimientos_caja(caja_id);
CREATE TABLE IF NOT EXISTS auditoria(
 id INTEGER PRIMARY KEY, usuario_id INTEGER, fecha_hora TEXT NOT NULL, accion TEXT NOT NULL,
 tabla TEXT, registro_id INTEGER, detalle TEXT, motivo TEXT);
CREATE TABLE IF NOT EXISTS clientes(
 id INTEGER PRIMARY KEY, nombre TEXT NOT NULL, ruc_ci TEXT, telefono TEXT, direccion TEXT, notas TEXT,
 activo INTEGER NOT NULL DEFAULT 1, creado_en TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS ix_prod_nombre ON productos(nombre);
CREATE INDEX IF NOT EXISTS ix_ventas_fecha ON ventas(fecha_hora);
CREATE INDEX IF NOT EXISTS ix_mov_prod ON movimientos_stock(producto_id, fecha_hora);
"""


def conectar():
    c = sqlite3.connect(DB, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init_db():
    c = conectar()
    c.executescript(SCHEMA)
    c.execute("INSERT OR IGNORE INTO configuracion VALUES('negocio_nombre','Hierrería')")
    cols = [r["name"] for r in c.execute("PRAGMA table_info(ventas)")]
    for nombre, tipo in (("anulada_en", "TEXT"), ("anulada_por", "INTEGER"), ("motivo_anulacion", "TEXT"), ("cliente_id", "INTEGER")):
        if nombre not in cols:
            c.execute("ALTER TABLE ventas ADD COLUMN %s %s" % (nombre, tipo))
    cols = [r["name"] for r in c.execute("PRAGMA table_info(movimientos_stock)")]
    if "motivo" not in cols:
        c.execute("ALTER TABLE movimientos_stock ADD COLUMN motivo TEXT")
    cols = [r["name"] for r in c.execute("PRAGMA table_info(proveedores)")]
    for nombre in ("contacto", "notas"):
        if nombre not in cols:
            c.execute("ALTER TABLE proveedores ADD COLUMN %s TEXT" % nombre)
    c.close()


def respaldo():
    if not os.path.exists(DB):
        return
    destino = os.path.join(BACKUPS, "pos-%s.db" % datetime.date.today().isoformat())
    if not os.path.exists(destino):
        src = conectar()
        dst = sqlite3.connect(destino)
        src.backup(dst)
        dst.close()
        src.close()
    depurar()


def depurar():
    """Conserva los ultimos: 30 automaticos, 50 manuales y 10 de seguridad."""
    for pref, quedan in (("pos-", 30), ("manual-", 50), ("antes-", 10)):
        for f in sorted(x for x in os.listdir(BACKUPS) if x.startswith(pref) and x.endswith(".db"))[:-quedan]:
            os.remove(os.path.join(BACKUPS, f))


def db():
    if "db" not in g:
        g.db = conectar()
    return g.db


@app.teardown_appcontext
def cerrar(_):
    d = g.pop("db", None)
    if d is not None:
        d.close()


@contextmanager
def tx():
    c = db()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


class Error(Exception):
    def __init__(self, msg, code=400):
        self.msg, self.code = msg, code


@app.errorhandler(Error)
def _err(e):
    return jsonify(error=e.msg), e.code


ROLES = {"administrador": "Administrador", "cajero": "Cajero / Vendedor", "deposito": "Depósito"}
TODOS = {"vender", "anular_venta", "presupuestos", "caja", "clientes", "compras", "ajustar_stock", "proveedores",
         "ver_costos", "gestionar_productos", "ver_reportes", "respaldos", "usuarios"}
PERMISOS = {"administrador": TODOS,
            "cajero": {"vender", "presupuestos", "caja", "clientes"},
            "deposito": {"compras", "ajustar_stock", "proveedores", "ver_costos"}}


def permisos_de(rol):
    return PERMISOS.get(rol, set())


def usuario_actual():
    return db().execute("SELECT id, nombre, rol, activo FROM usuarios WHERE id=?", (session.get("uid"),)).fetchone()


def login_requerido(f):
    @wraps(f)
    def w(*a, **k):
        if "uid" not in session:
            raise Error("Iniciá sesión para continuar.", 401)
        u = usuario_actual()
        if not u or not u["activo"]:
            session.clear()
            raise Error("Iniciá sesión para continuar.", 401)
        return f(*a, **k)
    return w


def requiere(perm):
    def deco(f):
        @wraps(f)
        def w(*a, **k):
            if perm not in permisos_de(usuario_actual()["rol"]):
                raise Error("No tenés permiso para hacer esto.", 403)
            return f(*a, **k)
        return w
    return deco


def ahora():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def precio_de(costo, pct):
    return int(round(costo * (1 + pct / 100.0) / REDONDEO)) * REDONDEO


def entero(v, nombre, minimo=0):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise Error("%s debe ser un número entero." % nombre)
    if n < minimo:
        raise Error("%s no puede ser menor a %d." % (nombre, minimo))
    return n


def num_pct(v):
    try:
        p = float(v)
    except (TypeError, ValueError):
        raise Error("El porcentaje de ganancia no es válido.")
    if p < 0:
        raise Error("El porcentaje de ganancia no puede ser negativo.")
    return p


# ---------- sesión ----------
@app.get("/api/me")
def me():
    n = db().execute("SELECT COUNT(*) FROM usuarios").fetchone()[0]
    if "uid" in session:
        u = db().execute("SELECT nombre, rol, activo FROM usuarios WHERE id=?", (session["uid"],)).fetchone()
        if u and u["activo"]:
            return jsonify(logged=True, nombre=u["nombre"], rol=u["rol"], rol_nombre=ROLES.get(u["rol"], u["rol"]),
                           permisos=sorted(permisos_de(u["rol"])))
    return jsonify(logged=False, setup=(n == 0))


@app.post("/api/setup")
def setup():
    d = request.get_json(force=True)
    with tx() as c:
        if c.execute("SELECT COUNT(*) FROM usuarios").fetchone()[0]:
            raise Error("El sistema ya fue configurado.", 403)
        nombre, usuario, clave = (d.get("nombre") or "").strip(), (d.get("usuario") or "").strip(), d.get("clave") or ""
        if not nombre or not usuario or len(clave) < 6:
            raise Error("Completá el nombre y el usuario. La clave debe tener al menos 6 caracteres.")
        cur = c.execute("INSERT INTO usuarios(nombre,usuario,clave_hash) VALUES(?,?,?)",
                        (nombre, usuario, generate_password_hash(clave)))
        session.permanent = True
        session["uid"] = cur.lastrowid
    return jsonify(ok=True)


@app.post("/api/login")
def login():
    d = request.get_json(force=True)
    u = db().execute("SELECT * FROM usuarios WHERE usuario=? AND activo=1", ((d.get("usuario") or "").strip(),)).fetchone()
    if not u or not check_password_hash(u["clave_hash"], d.get("clave") or ""):
        raise Error("Usuario o clave incorrectos.", 401)
    session.permanent = True
    session["uid"] = u["id"]
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


# ---------- productos ----------
def fila(r):
    return {k: r[k] for k in r.keys()}


@app.get("/api/productos")
@login_requerido
def productos():
    rows = db().execute("SELECT * FROM productos WHERE activo=1 ORDER BY nombre, medida").fetchall()
    out = [fila(r) for r in rows]
    if "ver_costos" not in permisos_de(usuario_actual()["rol"]):
        for d in out:
            d.pop("costo_vigente", None)
            d.pop("porcentaje_ganancia", None)
    return jsonify(out)


@app.post("/api/productos")
@login_requerido
@requiere("gestionar_productos")
def producto_nuevo():
    d = request.get_json(force=True)
    nombre = (d.get("nombre") or "").strip()
    if not nombre:
        raise Error("Indicá el nombre del producto.")
    costo = entero(d.get("costo"), "El costo")
    if costo <= 0:
        raise Error("El costo debe ser mayor a cero.")
    pct = num_pct(d.get("porcentaje", 0))
    stock = entero(d.get("stock", 0), "El stock")
    minimo = entero(d.get("stock_minimo", 0), "El stock mínimo")
    precio = precio_de(costo, pct)
    uid = session["uid"]
    with tx() as c:
        cur = c.execute("""INSERT INTO productos(nombre,medida,costo_vigente,porcentaje_ganancia,precio_venta,stock_actual,stock_minimo)
                           VALUES(?,?,?,?,?,?,?)""", (nombre, (d.get("medida") or "").strip(), costo, pct, precio, stock, minimo))
        pid = cur.lastrowid
        c.execute("""INSERT INTO historial_costos_precios(producto_id,fecha_hora,costo_nuevo,precio_nuevo,origen,usuario_id)
                     VALUES(?,?,?,?,'alta',?)""", (pid, ahora(), costo, precio, uid))
        if stock:
            c.execute("""INSERT INTO movimientos_stock(producto_id,fecha_hora,tipo,cantidad,stock_resultante,usuario_id)
                         VALUES(?,?,'inventario_inicial',?,?,?)""", (pid, ahora(), stock, stock, uid))
    return jsonify(id=pid)


@app.put("/api/productos/<int:pid>")
@login_requerido
@requiere("gestionar_productos")
def producto_corregir(pid):
    """Correccion manual del costo vigente y/o del porcentaje de ganancia."""
    d = request.get_json(force=True)
    with tx() as c:
        p = c.execute("SELECT * FROM productos WHERE id=?", (pid,)).fetchone()
        if not p:
            raise Error("Producto no encontrado.", 404)
        costo = entero(d["costo"], "El costo") if "costo" in d else p["costo_vigente"]
        pct = num_pct(d["porcentaje"]) if "porcentaje" in d else p["porcentaje_ganancia"]
        if costo <= 0:
            raise Error("El costo debe ser mayor a cero.")
        precio = precio_de(costo, pct)
        c.execute("UPDATE productos SET costo_vigente=?, porcentaje_ganancia=?, precio_venta=? WHERE id=?", (costo, pct, precio, pid))
        c.execute("""INSERT INTO historial_costos_precios(producto_id,fecha_hora,costo_anterior,costo_nuevo,precio_anterior,precio_nuevo,origen,usuario_id)
                     VALUES(?,?,?,?,?,?,'correccion_manual',?)""",
                  (pid, ahora(), p["costo_vigente"], costo, p["precio_venta"], precio, session["uid"]))
    return jsonify(ok=True)


# ---------- compras ----------
@app.get("/api/compras")
@login_requerido
@requiere("compras")
def compras():
    rows = db().execute("""
        SELECT c.id, c.fecha_hora, COALESCE(pr.nombre,'') AS proveedor, c.nro_comprobante, c.lugar_compra,
               d.cantidad, d.costo_unitario, p.nombre || ' ' || p.medida AS producto
        FROM compras c JOIN compras_detalle d ON d.compra_id=c.id JOIN productos p ON p.id=d.producto_id
        LEFT JOIN proveedores pr ON pr.id=c.proveedor_id
        WHERE c.estado='registrada' ORDER BY c.id DESC, d.id LIMIT 200""").fetchall()
    return jsonify([fila(r) for r in rows])


@app.post("/api/compras")
@login_requerido
@requiere("compras")
def compra_nueva():
    d = request.get_json(force=True)
    items = d.get("items") or []
    if not items:
        raise Error("Agregá al menos un producto a la compra.")
    uid, avisos, total = session["uid"], [], 0
    with tx() as c:
        nombre_prov = (d.get("proveedor") or "").strip()
        prov_id = None
        if nombre_prov:
            c.execute("INSERT OR IGNORE INTO proveedores(nombre) VALUES(?)", (nombre_prov,))
            prov_id = c.execute("SELECT id FROM proveedores WHERE nombre=?", (nombre_prov,)).fetchone()[0]
        cur = c.execute("""INSERT INTO compras(fecha_hora,proveedor_id,nro_comprobante,lugar_compra,total,usuario_id)
                           VALUES(?,?,?,?,0,?)""", (ahora(), prov_id, (d.get("nro_comprobante") or "").strip(),
                                                    (d.get("lugar_compra") or "").strip(), uid))
        cid = cur.lastrowid
        for it in items:
            p = c.execute("SELECT * FROM productos WHERE id=?", (it.get("producto_id"),)).fetchone()
            if not p:
                raise Error("Producto no encontrado en la compra.", 404)
            q = entero(it.get("cantidad"), "La cantidad", 1)
            co = entero(it.get("costo"), "El costo", 1)
            total += q * co
            c.execute("INSERT INTO compras_detalle(compra_id,producto_id,cantidad,costo_unitario) VALUES(?,?,?,?)", (cid, p["id"], q, co))
            nuevo_stock = p["stock_actual"] + q
            costo, precio = p["costo_vigente"], p["precio_venta"]
            nom = (p["nombre"] + " " + p["medida"]).strip()
            if co > costo:  # el costo vigente solo sube con las compras
                costo = co
                precio = precio_de(costo, p["porcentaje_ganancia"])
                c.execute("""INSERT INTO historial_costos_precios(producto_id,fecha_hora,costo_anterior,costo_nuevo,precio_anterior,precio_nuevo,origen,usuario_id)
                             VALUES(?,?,?,?,?,?,'compra',?)""", (p["id"], ahora(), p["costo_vigente"], costo, p["precio_venta"], precio, uid))
                avisos.append("%s: el costo subió de %d a %d Gs. y el precio pasó de %d a %d Gs." % (nom, p["costo_vigente"], costo, p["precio_venta"], precio))
            elif co < costo:
                avisos.append("%s: costo pagado %d menor al vigente. Se mantiene %d Gs. y el precio no cambia." % (nom, co, costo))
            c.execute("UPDATE productos SET stock_actual=?, costo_vigente=?, precio_venta=? WHERE id=?", (nuevo_stock, costo, precio, p["id"]))
            c.execute("""INSERT INTO movimientos_stock(producto_id,fecha_hora,tipo,cantidad,stock_resultante,referencia_id,usuario_id)
                         VALUES(?,?,'compra',?,?,?,?)""", (p["id"], ahora(), q, nuevo_stock, cid, uid))
        c.execute("UPDATE compras SET total=? WHERE id=?", (total, cid))
        if d.get("forma_pago") == "efectivo_caja":  # la compra se paga con efectivo de la caja
            caja = caja_abierta(c)
            if not caja:
                raise Error("Abrí la caja para pagar la compra con efectivo de caja.")
            if resumen_caja(c, caja)["efectivo_esperado"] < total:
                raise Error("No hay suficiente efectivo en caja para pagar esta compra.")
            c.execute("""INSERT INTO movimientos_caja(caja_id,fecha_hora,tipo,concepto,forma_pago,monto,referencia_id,descripcion,usuario_id)
                         VALUES(?,?,'egreso','compra_contado','efectivo',?,?,?,?)""", (caja["id"], ahora(), total, cid, "Compra Nº %d" % cid, uid))
    return jsonify(id=cid, total=total, avisos=avisos)


# ---------- ventas ----------
def gs(n):
    return "{:,}".format(int(n)).replace(",", ".")


@app.post("/api/ventas")
@login_requerido
@requiere("vender")
def venta_nueva():
    d = request.get_json(force=True)
    items = d.get("items") or []
    if not items:
        raise Error("Agregá al menos un producto a la venta.")
    efectivo = entero(d.get("efectivo", 0), "El efectivo")
    transf = entero(d.get("transferencia", 0), "La transferencia")
    uid = session["uid"]
    presid = d.get("presupuesto_id")
    cliente_id = d.get("cliente_id") or None
    with tx() as c:
        if presid:
            pr = c.execute("SELECT * FROM presupuestos WHERE id=?", (presid,)).fetchone()
            if not pr or estado_efectivo(pr) != "pendiente":
                raise Error("El presupuesto ya no está vigente.")
        if not caja_abierta(c):
            raise Error("Abrí la caja antes de vender (pestaña Caja).")
        nombre_cli = ""
        if cliente_id:
            cl = c.execute("SELECT nombre FROM clientes WHERE id=? AND activo=1", (cliente_id,)).fetchone()
            if not cl:
                raise Error("Cliente no encontrado.", 404)
            nombre_cli = cl["nombre"]
        lineas, total, pedido = [], 0, {}
        for it in items:  # une lineas repetidas del mismo producto
            q = entero(it.get("cantidad"), "La cantidad", 1)
            pedido[it.get("producto_id")] = pedido.get(it.get("producto_id"), 0) + q
        for pid, q in pedido.items():
            p = c.execute("SELECT * FROM productos WHERE id=? AND activo=1", (pid,)).fetchone()
            if not p:
                raise Error("Producto no encontrado.", 404)
            if q > p["stock_actual"]:
                raise Error("No hay stock suficiente de %s. Stock disponible: %d." % ((p["nombre"] + " " + p["medida"]).strip(), p["stock_actual"]))
            sub = q * p["precio_venta"]
            total += sub
            lineas.append((p, q, sub))
        if efectivo + transf < total:
            raise Error("El pago no alcanza. Faltan %s Gs." % gs(total - efectivo - transf))
        if transf > total:
            raise Error("La transferencia no puede superar el total de la venta.")
        numero = (c.execute("SELECT COALESCE(MAX(numero),0) FROM ventas").fetchone()[0]) + 1
        fecha = ahora()
        cur = c.execute("INSERT INTO ventas(numero,fecha_hora,usuario_id,total,cliente_id) VALUES(?,?,?,?,?)", (numero, fecha, uid, total, cliente_id))
        vid = cur.lastrowid
        if presid:
            c.execute("UPDATE presupuestos SET estado='convertido', venta_id=? WHERE id=?", (vid, presid))
        texto = []
        for p, q, sub in lineas:
            nom = (p["nombre"] + " " + p["medida"]).strip()
            c.execute("""INSERT INTO ventas_detalle(venta_id,producto_id,nombre_producto,cantidad,precio_unitario,costo_unitario,subtotal)
                         VALUES(?,?,?,?,?,?,?)""", (vid, p["id"], nom, q, p["precio_venta"], p["costo_vigente"], sub))
            nuevo = p["stock_actual"] - q
            c.execute("UPDATE productos SET stock_actual=? WHERE id=?", (nuevo, p["id"]))
            c.execute("""INSERT INTO movimientos_stock(producto_id,fecha_hora,tipo,cantidad,stock_resultante,referencia_id,usuario_id)
                         VALUES(?,?,'venta',?,?,?,?)""", (p["id"], fecha, -q, nuevo, vid, uid))
            texto.append("%d x %s\n      %s  =  %s" % (q, nom, gs(p["precio_venta"]), gs(sub)))
        if efectivo:
            c.execute("INSERT INTO pagos_venta(venta_id,forma_pago,monto) VALUES(?,'efectivo',?)", (vid, min(efectivo, total - transf)))
        if transf:
            c.execute("INSERT INTO pagos_venta(venta_id,forma_pago,monto) VALUES(?,'transferencia',?)", (vid, transf))
        efec_neto = min(efectivo, total - transf)
        for forma, monto in (("efectivo", efec_neto), ("transferencia", transf)):
            if monto > 0:
                c.execute("""INSERT INTO movimientos_caja(caja_id,fecha_hora,tipo,concepto,forma_pago,monto,referencia_id,descripcion,usuario_id)
                             VALUES(?,?,'ingreso','venta',?,?,?,?,?)""", (caja_abierta(c)["id"], fecha, forma, monto, vid, "Venta Nº %d" % numero, uid))
        vuelto = efectivo + transf - total
        negocio = c.execute("SELECT valor FROM configuracion WHERE clave='negocio_nombre'").fetchone()[0]
    ticket = "\n".join([negocio.upper(), "Ticket Nº %06d" % numero, fecha] + (["Cliente: " + nombre_cli] if nombre_cli else []) + ["-" * 32] + texto +
                       ["-" * 32, "TOTAL: %s Gs." % gs(total), "Efectivo: %s  Transf.: %s" % (gs(efectivo), gs(transf)),
                        "Vuelto: %s" % gs(vuelto), "Gracias por su compra"])
    return jsonify(id=vid, numero=numero, total=total, vuelto=vuelto, ticket=ticket)


@app.get("/api/ventas")
@login_requerido
@requiere("vender")
def ventas_lista():
    hoy = datetime.date.today().isoformat()
    desde, hasta = request.args.get("desde") or hoy, request.args.get("hasta") or hoy
    try:
        datetime.date.fromisoformat(desde)
        datetime.date.fromisoformat(hasta)
    except ValueError:
        raise Error("Las fechas no son válidas.")
    rows = db().execute("""SELECT v.id, v.numero, v.fecha_hora, v.total, v.estado, v.motivo_anulacion, COALESCE(c.nombre,'') AS cliente
                           FROM ventas v LEFT JOIN clientes c ON c.id=v.cliente_id
                           WHERE date(v.fecha_hora) BETWEEN ? AND ? ORDER BY v.id DESC LIMIT 300""", (desde, hasta)).fetchall()
    return jsonify([fila(r) for r in rows])


@app.get("/api/ventas/<int:vid>")
@login_requerido
@requiere("vender")
def venta_ver(vid):
    c = db()
    v = c.execute("SELECT * FROM ventas WHERE id=?", (vid,)).fetchone()
    if not v:
        raise Error("Venta no encontrada.", 404)
    negocio = c.execute("SELECT valor FROM configuracion WHERE clave='negocio_nombre'").fetchone()[0]
    cl = c.execute("SELECT nombre FROM clientes WHERE id=?", (v["cliente_id"],)).fetchone() if v["cliente_id"] else None
    t = [negocio.upper(), "Ticket Nº %06d (COPIA)" % v["numero"], v["fecha_hora"]] + (["Cliente: " + cl["nombre"]] if cl else []) + ["-" * 32]
    for d in c.execute("SELECT * FROM ventas_detalle WHERE venta_id=? ORDER BY id", (vid,)):
        t.append("%d x %s\n      %s  =  %s" % (d["cantidad"], d["nombre_producto"], gs(d["precio_unitario"]), gs(d["subtotal"])))
    pagos = {r["forma_pago"]: r["monto"] for r in c.execute("SELECT forma_pago, monto FROM pagos_venta WHERE venta_id=?", (vid,))}
    t += ["-" * 32, "TOTAL: %s Gs." % gs(v["total"]), "Efectivo: %s  Transf.: %s" % (gs(pagos.get("efectivo", 0)), gs(pagos.get("transferencia", 0)))]
    if v["estado"] == "anulada":
        t += ["*** VENTA ANULADA ***", "Motivo: %s" % (v["motivo_anulacion"] or "")]
    return jsonify(ticket="\n".join(t))


@app.post("/api/ventas/<int:vid>/anular")
@login_requerido
@requiere("anular_venta")
def venta_anular(vid):
    motivo = ((request.get_json(force=True) or {}).get("motivo") or "").strip()
    if not motivo:
        raise Error("Escribí el motivo de la anulación.")
    uid = session["uid"]
    with tx() as c:
        v = c.execute("SELECT * FROM ventas WHERE id=?", (vid,)).fetchone()
        if not v:
            raise Error("Venta no encontrada.", 404)
        if v["estado"] != "completada":
            raise Error("Esta venta ya está anulada.")
        caja = caja_abierta(c)
        if not caja:
            raise Error("Abrí la caja para anular la venta: la devolución se registra en la caja.")
        pagos = {r["forma_pago"]: r["monto"] for r in c.execute("SELECT forma_pago, monto FROM pagos_venta WHERE venta_id=?", (vid,))}
        if pagos.get("efectivo", 0) > resumen_caja(c, caja)["efectivo_esperado"]:
            raise Error("No hay suficiente efectivo en caja para devolver el dinero de esta venta.")
        ahora_ = ahora()
        for forma, monto in pagos.items():
            if monto > 0:
                c.execute("""INSERT INTO movimientos_caja(caja_id,fecha_hora,tipo,concepto,forma_pago,monto,referencia_id,descripcion,usuario_id)
                             VALUES(?,?,'egreso','anulacion',?,?,?,?,?)""", (caja["id"], ahora_, forma, monto, vid, "Anulación venta Nº %d" % v["numero"], uid))
        for d in c.execute("SELECT producto_id, cantidad FROM ventas_detalle WHERE venta_id=?", (vid,)).fetchall():
            p = c.execute("SELECT stock_actual FROM productos WHERE id=?", (d["producto_id"],)).fetchone()
            nuevo = p["stock_actual"] + d["cantidad"]
            c.execute("UPDATE productos SET stock_actual=? WHERE id=?", (nuevo, d["producto_id"]))
            c.execute("""INSERT INTO movimientos_stock(producto_id,fecha_hora,tipo,cantidad,stock_resultante,referencia_id,usuario_id)
                         VALUES(?,?,'anulacion_venta',?,?,?,?)""", (d["producto_id"], ahora_, d["cantidad"], nuevo, vid, uid))
        c.execute("UPDATE ventas SET estado='anulada', anulada_en=?, anulada_por=?, motivo_anulacion=? WHERE id=?", (ahora_, uid, motivo, vid))
        c.execute("INSERT INTO auditoria(usuario_id,fecha_hora,accion,tabla,registro_id,detalle,motivo) VALUES(?,?,'venta_anulada','ventas',?,?,?)",
                  (uid, ahora_, vid, "Venta Nº %d por %d Gs." % (v["numero"], v["total"]), motivo))
    return jsonify(ok=True)


# ---------- usuarios ----------
def admins_activos(c):
    return c.execute("SELECT COUNT(*) FROM usuarios WHERE rol='administrador' AND activo=1").fetchone()[0]


def nueva_clave(d, obligatoria):
    clave = d.get("clave") or ""
    if obligatoria or clave:
        if len(clave) < 6:
            raise Error("La clave debe tener al menos 6 caracteres.")
    return clave


@app.get("/api/usuarios")
@login_requerido
@requiere("usuarios")
def usuarios_lista():
    rows = db().execute("SELECT id, nombre, usuario, rol, activo FROM usuarios ORDER BY nombre").fetchall()
    return jsonify([fila(r) for r in rows])


@app.post("/api/usuarios")
@login_requerido
@requiere("usuarios")
def usuario_nuevo():
    d = request.get_json(force=True)
    nombre, usuario, rol = txt(d, "nombre"), txt(d, "usuario"), d.get("rol")
    if not nombre or not usuario:
        raise Error("Completá el nombre y el usuario.")
    if rol not in PERMISOS:
        raise Error("Elegí un rol válido.")
    clave = nueva_clave(d, True)
    with tx() as c:
        if c.execute("SELECT 1 FROM usuarios WHERE lower(usuario)=lower(?)", (usuario,)).fetchone():
            raise Error("Ya existe un usuario con ese nombre de usuario.")
        cur = c.execute("INSERT INTO usuarios(nombre,usuario,clave_hash,rol) VALUES(?,?,?,?)", (nombre, usuario, generate_password_hash(clave), rol))
        c.execute("INSERT INTO auditoria(usuario_id,fecha_hora,accion,tabla,registro_id,detalle) VALUES(?,?,'usuario_creado','usuarios',?,?)",
                  (session["uid"], ahora(), cur.lastrowid, "%s (%s)" % (usuario, rol)))
    return jsonify(ok=True)


@app.put("/api/usuarios/<int:uid_>")
@login_requerido
@requiere("usuarios")
def usuario_editar(uid_):
    d = request.get_json(force=True)
    with tx() as c:
        u = c.execute("SELECT * FROM usuarios WHERE id=?", (uid_,)).fetchone()
        if not u:
            raise Error("Usuario no encontrado.", 404)
        cambios = []
        if "activo" in d:
            if uid_ == session["uid"] and not d["activo"]:
                raise Error("No podés desactivar tu propio usuario.")
            c.execute("UPDATE usuarios SET activo=? WHERE id=?", (1 if d["activo"] else 0, uid_))
            cambios.append("activo=%s" % (1 if d["activo"] else 0))
        else:
            nombre, rol = txt(d, "nombre"), d.get("rol", u["rol"])
            if not nombre:
                raise Error("Escribí el nombre.")
            if rol not in PERMISOS:
                raise Error("Elegí un rol válido.")
            c.execute("UPDATE usuarios SET nombre=?, rol=? WHERE id=?", (nombre, rol, uid_))
            if rol != u["rol"]:
                cambios.append("rol %s -> %s" % (u["rol"], rol))
            clave = nueva_clave(d, False)
            if clave:
                c.execute("UPDATE usuarios SET clave_hash=? WHERE id=?", (generate_password_hash(clave), uid_))
                cambios.append("clave restablecida")
        if admins_activos(c) < 1:
            raise Error("Tiene que quedar al menos un administrador activo.")
        if cambios:
            c.execute("INSERT INTO auditoria(usuario_id,fecha_hora,accion,tabla,registro_id,detalle) VALUES(?,?,'usuario_modificado','usuarios',?,?)",
                      (session["uid"], ahora(), uid_, "%s: %s" % (u["usuario"], ", ".join(cambios))))
    return jsonify(ok=True)


@app.post("/api/mi-clave")
@login_requerido
def mi_clave():
    d = request.get_json(force=True)
    nueva = nueva_clave({"clave": d.get("nueva")}, True)
    with tx() as c:
        u = c.execute("SELECT * FROM usuarios WHERE id=?", (session["uid"],)).fetchone()
        if not check_password_hash(u["clave_hash"], d.get("actual") or ""):
            raise Error("La clave actual no es correcta.")
        c.execute("UPDATE usuarios SET clave_hash=? WHERE id=?", (generate_password_hash(nueva), u["id"]))
    return jsonify(ok=True)


# ---------- importacion de productos ----------
ALIAS = {"nombre": "nombre", "producto": "nombre", "descripcion": "nombre", "medida": "medida", "costo": "costo",
         "costodecompra": "costo", "preciodecosto": "costo", "porcentaje": "porcentaje", "ganancia": "porcentaje",
         "porcentajeganancia": "porcentaje", "stock": "stock", "cantidad": "stock", "existencia": "stock",
         "stockminimo": "stock_minimo", "minimo": "stock_minimo"}
MAX_FILAS = 2000


def norm(h):
    t = unicodedata.normalize("NFD", str(h or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", t)


def a_numero(v):
    if v is None or str(v).strip() == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).strip().replace("Gs.", "").replace("Gs", "").replace("%", "").replace(" ", "").replace("\u00a0", "")
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    elif "," in t:
        t = t.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", t) else t.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    return float(t)


def leer_tabla(f):
    nombre = (f.filename or "").lower()
    datos = f.read()
    if nombre.endswith(".xlsx"):
        try:
            import openpyxl
        except ImportError:
            raise Error("Para leer archivos de Excel (.xlsx) ejecutá de nuevo instalar.bat, o guardá el archivo como CSV desde Excel.")
        try:
            wb = openpyxl.load_workbook(io.BytesIO(datos), read_only=True, data_only=True)
            return [list(r) for r in wb.active.iter_rows(values_only=True)]
        except Exception:
            raise Error("No se pudo leer el archivo de Excel. Probá guardarlo de nuevo como .xlsx o como CSV.")
    if nombre.endswith(".csv") or nombre.endswith(".txt"):
        try:
            texto = datos.decode("utf-8-sig")
        except UnicodeDecodeError:
            texto = datos.decode("latin-1")
        primera = texto.splitlines()[0] if texto.strip() else ""
        sep = max((";", ",", "\t"), key=primera.count)
        return list(csv.reader(io.StringIO(texto), delimiter=sep))
    raise Error("Formato no admitido. Usá un archivo Excel (.xlsx) o CSV.")


def analizar_importacion(c, rows, pct_def):
    rows = [r for r in rows if r and any(x is not None and str(x).strip() != "" for x in r)]
    if not rows:
        raise Error("El archivo está vacío.")
    hdr = [ALIAS.get(norm(x)) for x in rows[0]]
    if "nombre" not in hdr or "costo" not in hdr:
        raise Error("No encontré las columnas obligatorias: nombre y costo. Descargá la plantilla y usá esos títulos en la primera fila.")
    if len(rows) - 1 > MAX_FILAS:
        raise Error("El archivo tiene más de %d filas. Dividilo en partes." % MAX_FILAS)
    idx = {k: hdr.index(k) for k in set(hdr) if k}
    existentes = {(r["nombre"].strip().lower(), r["medida"].strip().lower()) for r in c.execute("SELECT nombre, medida FROM productos")}
    validos, errores, omitidos, vistos = [], [], [], set()
    for n, row in enumerate(rows[1:], start=2):
        def val(k):
            i = idx.get(k)
            return row[i] if i is not None and i < len(row) else None

        def num(k, etiqueta):
            try:
                return a_numero(val(k))
            except ValueError:
                raise ValueError("%s no es un número válido." % etiqueta)
        try:
            nombre = str(val("nombre") or "").strip()
            if not nombre:
                raise ValueError("Falta el nombre.")
            medida = str(val("medida") or "").strip()
            costo = num("costo", "El costo")
            if costo is None or costo <= 0:
                raise ValueError("El costo debe ser un número mayor a cero.")
            pct = num("porcentaje", "El porcentaje")
            pct = pct_def if pct is None else pct
            if pct < 0:
                raise ValueError("El porcentaje no puede ser negativo.")
            enteros = []
            for k, et in (("stock", "El stock"), ("stock_minimo", "El stock mínimo")):
                v = num(k, et)
                v = 0 if v is None else v
                if v < 0 or v != int(v):
                    raise ValueError("%s debe ser un número entero, sin decimales." % et)
                enteros.append(int(v))
        except ValueError as e:
            errores.append({"fila": n, "error": str(e)})
            continue
        clave = (nombre.lower(), medida.lower())
        if clave in existentes or clave in vistos:
            omitidos.append({"fila": n, "nombre": (nombre + " " + medida).strip(), "motivo": "Ya existe un producto con ese nombre y medida."})
            continue
        vistos.add(clave)
        costo = int(round(costo))
        validos.append(dict(fila=n, nombre=nombre, medida=medida, costo=costo, porcentaje=pct, precio=precio_de(costo, pct),
                            stock=enteros[0], stock_minimo=enteros[1]))
    return validos, errores, omitidos


@app.get("/api/productos/plantilla")
@login_requerido
@requiere("gestionar_productos")
def productos_plantilla():
    csv_txt = ("nombre;medida;costo;porcentaje;stock;stock_minimo\r\n"
               "Hierro 8 mm;12 m;48000;30;40;10\r\n"
               "Alambre de atar;rollo 1 kg;14000;35;25;8\r\n")
    return Response("\ufeff" + csv_txt, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=plantilla-productos.csv"})


@app.post("/api/productos/importar")
@login_requerido
@requiere("gestionar_productos")
def productos_importar():
    f = request.files.get("archivo")
    if not f:
        raise Error("Elegí un archivo.")
    try:
        pct_def = float(request.form.get("porcentaje") or 30)
    except ValueError:
        raise Error("El porcentaje por defecto no es válido.")
    if pct_def < 0:
        raise Error("El porcentaje por defecto no puede ser negativo.")
    rows = leer_tabla(f)
    if request.form.get("simular") == "1":
        v, e, o = analizar_importacion(db(), rows, pct_def)
        return jsonify(listos=v[:50], total_listos=len(v), errores=e[:100], total_errores=len(e), omitidos=o[:100], total_omitidos=len(o))
    uid = session["uid"]
    with tx() as c:
        v, e, o = analizar_importacion(c, rows, pct_def)
        if e:
            raise Error("El archivo tiene %d fila(s) con errores. No se importó nada: corregilas y probá de nuevo." % len(e))
        if not v:
            raise Error("No hay productos nuevos para importar.")
        f_ = ahora()
        for p in v:
            cur = c.execute("""INSERT INTO productos(nombre,medida,costo_vigente,porcentaje_ganancia,precio_venta,stock_actual,stock_minimo)
                               VALUES(?,?,?,?,?,?,?)""", (p["nombre"], p["medida"], p["costo"], p["porcentaje"], p["precio"], p["stock"], p["stock_minimo"]))
            c.execute("""INSERT INTO historial_costos_precios(producto_id,fecha_hora,costo_nuevo,precio_nuevo,origen,usuario_id)
                         VALUES(?,?,?,?,'importacion',?)""", (cur.lastrowid, f_, p["costo"], p["precio"], uid))
            if p["stock"]:
                c.execute("""INSERT INTO movimientos_stock(producto_id,fecha_hora,tipo,cantidad,stock_resultante,usuario_id,motivo)
                             VALUES(?,?,'inventario_inicial',?,?,?,'Importación desde archivo')""", (cur.lastrowid, f_, p["stock"], p["stock"], uid))
    return jsonify(importados=len(v), omitidos=len(o))


# ---------- inventario ----------
def ajustar_stock(c, pid, nuevo, motivo, uid):
    p = c.execute("SELECT * FROM productos WHERE id=? AND activo=1", (pid,)).fetchone()
    if not p:
        raise Error("Producto no encontrado.", 404)
    delta = nuevo - p["stock_actual"]
    if delta == 0:
        return 0
    f = ahora()
    c.execute("UPDATE productos SET stock_actual=? WHERE id=?", (nuevo, pid))
    c.execute("""INSERT INTO movimientos_stock(producto_id,fecha_hora,tipo,cantidad,stock_resultante,usuario_id,motivo)
                 VALUES(?,?,?,?,?,?,?)""", (pid, f, "ajuste_entrada" if delta > 0 else "ajuste_salida", delta, nuevo, uid, motivo))
    c.execute("INSERT INTO auditoria(usuario_id,fecha_hora,accion,tabla,registro_id,detalle,motivo) VALUES(?,?,'stock_ajustado','productos',?,?,?)",
              (uid, f, pid, "%s: %d -> %d" % ((p["nombre"] + " " + p["medida"]).strip(), p["stock_actual"], nuevo), motivo))
    return delta


@app.post("/api/inventario/ajuste")
@login_requerido
@requiere("ajustar_stock")
def inventario_ajuste():
    d = request.get_json(force=True)
    nuevo = entero(d.get("nuevo_stock"), "El stock nuevo")
    motivo = (d.get("motivo") or "").strip()
    if not motivo:
        raise Error("Elegí el motivo del ajuste.")
    nota = (d.get("nota") or "").strip()
    with tx() as c:
        if not ajustar_stock(c, d.get("producto_id"), nuevo, motivo + (": " + nota if nota else ""), session["uid"]):
            raise Error("El stock nuevo es igual al actual. No hay nada que ajustar.")
    return jsonify(ok=True)


@app.post("/api/inventario/conteo")
@login_requerido
@requiere("ajustar_stock")
def inventario_conteo():
    items = (request.get_json(force=True) or {}).get("items") or []
    if not items:
        raise Error("No cargaste ningún conteo.")
    n = 0
    with tx() as c:
        for it in items:
            if ajustar_stock(c, it.get("producto_id"), entero(it.get("contado"), "El conteo"), "Conteo físico", session["uid"]):
                n += 1
    return jsonify(ajustados=n)


@app.put("/api/productos/<int:pid>/minimo")
@login_requerido
@requiere("ajustar_stock")
def producto_minimo(pid):
    m = entero((request.get_json(force=True) or {}).get("stock_minimo"), "El stock mínimo")
    with tx() as c:
        if not c.execute("SELECT 1 FROM productos WHERE id=?", (pid,)).fetchone():
            raise Error("Producto no encontrado.", 404)
        c.execute("UPDATE productos SET stock_minimo=? WHERE id=?", (m, pid))
    return jsonify(ok=True)


@app.get("/api/productos/<int:pid>/movimientos")
@login_requerido
def producto_movimientos(pid):
    rows = db().execute("""SELECT m.fecha_hora, m.tipo, m.cantidad, m.stock_resultante, COALESCE(m.motivo,'') AS motivo,
        COALESCE(u.nombre,'') AS usuario,
        CASE WHEN m.tipo IN ('venta','anulacion_venta') THEN (SELECT numero FROM ventas WHERE id=m.referencia_id) ELSE m.referencia_id END AS ref
        FROM movimientos_stock m LEFT JOIN usuarios u ON u.id=m.usuario_id
        WHERE m.producto_id=? ORDER BY m.id DESC LIMIT 200""", (pid,)).fetchall()
    return jsonify([fila(r) for r in rows])


# ---------- proveedores y clientes ----------
def txt(d, k):
    return (d.get(k) or "").strip()


def nombre_ficha(d):
    n = txt(d, "nombre")
    if not n:
        raise Error("Escribí el nombre.")
    return n


@app.get("/api/proveedores")
@login_requerido
@requiere("proveedores")
def proveedores_lista():
    rows = db().execute("""SELECT p.id, p.nombre, p.ruc, p.telefono, p.ciudad, p.contacto, p.notas,
        COALESCE(SUM(CASE WHEN c.estado='registrada' THEN c.total END),0) AS total, MAX(c.fecha_hora) AS ultima
        FROM proveedores p LEFT JOIN compras c ON c.proveedor_id=p.id WHERE p.activo=1 GROUP BY p.id ORDER BY p.nombre""").fetchall()
    return jsonify([fila(r) for r in rows])


@app.post("/api/proveedores")
@login_requerido
@requiere("proveedores")
def proveedor_nuevo():
    d = request.get_json(force=True)
    n = nombre_ficha(d)
    with tx() as c:
        if c.execute("SELECT 1 FROM proveedores WHERE nombre=?", (n,)).fetchone():
            raise Error("Ya existe un proveedor con ese nombre.")
        c.execute("INSERT INTO proveedores(nombre,ruc,telefono,ciudad,contacto,notas) VALUES(?,?,?,?,?,?)",
                  (n, txt(d, "ruc"), txt(d, "telefono"), txt(d, "ciudad"), txt(d, "contacto"), txt(d, "notas")))
    return jsonify(ok=True)


@app.put("/api/proveedores/<int:pid>")
@login_requerido
@requiere("proveedores")
def proveedor_editar(pid):
    d = request.get_json(force=True)
    with tx() as c:
        if not c.execute("SELECT 1 FROM proveedores WHERE id=?", (pid,)).fetchone():
            raise Error("Proveedor no encontrado.", 404)
        if "activo" in d:
            c.execute("UPDATE proveedores SET activo=? WHERE id=?", (1 if d["activo"] else 0, pid))
        else:
            n = nombre_ficha(d)
            if c.execute("SELECT 1 FROM proveedores WHERE nombre=? AND id<>?", (n, pid)).fetchone():
                raise Error("Ya existe un proveedor con ese nombre.")
            c.execute("UPDATE proveedores SET nombre=?, ruc=?, telefono=?, ciudad=?, contacto=?, notas=? WHERE id=?",
                      (n, txt(d, "ruc"), txt(d, "telefono"), txt(d, "ciudad"), txt(d, "contacto"), txt(d, "notas"), pid))
    return jsonify(ok=True)


@app.get("/api/proveedores/<int:pid>/compras")
@login_requerido
@requiere("proveedores")
def proveedor_compras(pid):
    rows = db().execute("""SELECT c.fecha_hora, c.nro_comprobante, c.lugar_compra, p.nombre || ' ' || p.medida AS producto, d.cantidad, d.costo_unitario
        FROM compras c JOIN compras_detalle d ON d.compra_id=c.id JOIN productos p ON p.id=d.producto_id
        WHERE c.proveedor_id=? AND c.estado='registrada' ORDER BY c.id DESC, d.id LIMIT 200""", (pid,)).fetchall()
    return jsonify([fila(r) for r in rows])


@app.get("/api/clientes")
@login_requerido
@requiere("clientes")
def clientes_lista():
    rows = db().execute("""SELECT c.id, c.nombre, c.ruc_ci, c.telefono, c.direccion, c.notas,
        COALESCE(SUM(CASE WHEN v.estado='completada' THEN v.total END),0) AS total, MAX(v.fecha_hora) AS ultima
        FROM clientes c LEFT JOIN ventas v ON v.cliente_id=c.id WHERE c.activo=1 GROUP BY c.id ORDER BY c.nombre""").fetchall()
    return jsonify([fila(r) for r in rows])


@app.post("/api/clientes")
@login_requerido
@requiere("clientes")
def cliente_nuevo():
    d = request.get_json(force=True)
    n = nombre_ficha(d)
    with tx() as c:
        c.execute("INSERT INTO clientes(nombre,ruc_ci,telefono,direccion,notas) VALUES(?,?,?,?,?)",
                  (n, txt(d, "ruc_ci"), txt(d, "telefono"), txt(d, "direccion"), txt(d, "notas")))
    return jsonify(ok=True)


@app.put("/api/clientes/<int:cid>")
@login_requerido
@requiere("clientes")
def cliente_editar(cid):
    d = request.get_json(force=True)
    with tx() as c:
        if not c.execute("SELECT 1 FROM clientes WHERE id=?", (cid,)).fetchone():
            raise Error("Cliente no encontrado.", 404)
        if "activo" in d:
            c.execute("UPDATE clientes SET activo=? WHERE id=?", (1 if d["activo"] else 0, cid))
        else:
            c.execute("UPDATE clientes SET nombre=?, ruc_ci=?, telefono=?, direccion=?, notas=? WHERE id=?",
                      (nombre_ficha(d), txt(d, "ruc_ci"), txt(d, "telefono"), txt(d, "direccion"), txt(d, "notas"), cid))
    return jsonify(ok=True)


@app.get("/api/clientes/<int:cid>/ventas")
@login_requerido
@requiere("clientes")
def cliente_ventas(cid):
    rows = db().execute("SELECT numero, fecha_hora, total, estado FROM ventas WHERE cliente_id=? ORDER BY id DESC LIMIT 100", (cid,)).fetchall()
    return jsonify([fila(r) for r in rows])


# ---------- respaldos ----------
NOMBRE_OK = re.compile(r"^[A-Za-z0-9._-]+\.db$")


def copiar_db(destino):
    src, dst = conectar(), sqlite3.connect(destino)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def validar_respaldo(path):
    with open(path, "rb") as f:
        if f.read(16) != b"SQLite format 3\x00":
            raise Error("El archivo no es un respaldo válido.")
    try:
        c = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
        try:
            ok = c.execute("PRAGMA integrity_check").fetchone()[0]
            tablas = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            n = c.execute("SELECT COUNT(*) FROM usuarios").fetchone()[0] if "usuarios" in tablas else 0
        finally:
            c.close()
    except sqlite3.DatabaseError:
        raise Error("El archivo no es un respaldo válido.")
    if ok != "ok" or not {"usuarios", "productos", "ventas"} <= tablas or n == 0:
        raise Error("El archivo no es un respaldo válido de este sistema.")


def restaurar_desde(path):
    validar_respaldo(path)
    copiar_db(os.path.join(BACKUPS, "antes-de-restaurar-%s.db" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
    src, dst = sqlite3.connect(path), conectar()
    try:
        src.backup(dst)
    except sqlite3.OperationalError:
        raise Error("No se pudo restaurar porque la base está en uso. Probá de nuevo en unos segundos.")
    finally:
        src.close()
        dst.close()
    init_db()  # actualiza respaldos hechos con versiones anteriores del sistema
    depurar()
    session.clear()


@app.get("/api/respaldos")
@login_requerido
@requiere("respaldos")
def respaldos_lista():
    out = []
    for f in os.listdir(BACKUPS):
        if NOMBRE_OK.match(f):
            st = os.stat(os.path.join(BACKUPS, f))
            tipo = {"pos-": "Automático", "manual-": "Manual", "antes-": "Seguridad"}
            out.append(dict(nombre=f, tamano=st.st_size, tipo=next((v for k, v in tipo.items() if f.startswith(k)), "Otro"),
                            fecha=datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")))
    out.sort(key=lambda x: x["fecha"], reverse=True)
    return jsonify(out)


@app.post("/api/respaldos")
@login_requerido
@requiere("respaldos")
def respaldo_crear():
    nombre = "manual-%s.db" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    copiar_db(os.path.join(BACKUPS, nombre))
    depurar()
    return jsonify(nombre=nombre)


@app.get("/api/respaldos/<nombre>/descargar")
@login_requerido
@requiere("respaldos")
def respaldo_descargar(nombre):
    if not NOMBRE_OK.match(nombre) or not os.path.exists(os.path.join(BACKUPS, nombre)):
        raise Error("Respaldo no encontrado.", 404)
    return send_from_directory(BACKUPS, nombre, as_attachment=True, download_name="respaldo-pos-hierros-" + nombre)


@app.post("/api/respaldos/restaurar")
@login_requerido
@requiere("respaldos")
def respaldo_restaurar():
    if "archivo" in request.files:
        tmp = os.path.join(BACKUPS, "subido-temporal.tmp")
        request.files["archivo"].save(tmp)
        try:
            restaurar_desde(tmp)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    else:
        nombre = (request.get_json(force=True) or {}).get("nombre", "")
        if not NOMBRE_OK.match(nombre) or not os.path.exists(os.path.join(BACKUPS, nombre)):
            raise Error("Respaldo no encontrado.", 404)
        restaurar_desde(os.path.join(BACKUPS, nombre))
    return jsonify(ok=True)


# ---------- presupuestos ----------
def estado_efectivo(r):
    if r["estado"] == "pendiente" and r["valido_hasta"] < datetime.date.today().isoformat():
        return "vencido"
    return r["estado"]


@app.get("/api/presupuestos")
@login_requerido
@requiere("presupuestos")
def presupuestos():
    rows = db().execute("SELECT * FROM presupuestos ORDER BY id DESC LIMIT 200").fetchall()
    out = []
    for r in rows:
        d = fila(r)
        d["estado"] = estado_efectivo(r)
        out.append(d)
    return jsonify(out)


@app.get("/api/presupuestos/<int:pid>")
@login_requerido
@requiere("presupuestos")
def presupuesto(pid):
    r = db().execute("SELECT * FROM presupuestos WHERE id=?", (pid,)).fetchone()
    if not r:
        raise Error("Presupuesto no encontrado.", 404)
    items = db().execute("""SELECT d.producto_id, d.nombre_producto, d.cantidad, d.precio_unitario, d.subtotal,
                            p.precio_venta AS precio_actual, p.stock_actual
                            FROM presupuestos_detalle d JOIN productos p ON p.id=d.producto_id
                            WHERE d.presupuesto_id=? ORDER BY d.id""", (pid,)).fetchall()
    d = fila(r)
    d["estado"] = estado_efectivo(r)
    d["items"] = [fila(i) for i in items]
    negocio = db().execute("SELECT valor FROM configuracion WHERE clave='negocio_nombre'").fetchone()[0]
    t = [negocio.upper(), "PRESUPUESTO Nº %06d" % d["numero"], "No válido como factura", d["fecha_hora"],
         "Válido hasta: " + d["valido_hasta"]]
    if d["cliente"]:
        t.append("Cliente: " + d["cliente"])
    t.append("-" * 32)
    for i in d["items"]:
        t.append("%d x %s\n      %s  =  %s" % (i["cantidad"], i["nombre_producto"], gs(i["precio_unitario"]), gs(i["subtotal"])))
    t += ["-" * 32, "TOTAL: %s Gs." % gs(d["total"])]
    if d["observaciones"]:
        t.append(d["observaciones"])
    t.append("Los precios pueden cambiar después de la fecha de validez.")
    d["texto"] = "\n".join(t)
    return jsonify(d)


@app.post("/api/presupuestos")
@login_requerido
@requiere("presupuestos")
def presupuesto_nuevo():
    d = request.get_json(force=True)
    items = d.get("items") or []
    if not items:
        raise Error("Agregá al menos un producto al presupuesto.")
    dias = entero(d.get("validez_dias", 7), "La validez", 1)
    with tx() as c:
        pedido = {}
        for it in items:
            q = entero(it.get("cantidad"), "La cantidad", 1)
            pedido[it.get("producto_id")] = pedido.get(it.get("producto_id"), 0) + q
        lineas, total = [], 0
        for pid, q in pedido.items():  # el presupuesto no exige ni descuenta stock
            p = c.execute("SELECT * FROM productos WHERE id=? AND activo=1", (pid,)).fetchone()
            if not p:
                raise Error("Producto no encontrado.", 404)
            sub = q * p["precio_venta"]
            total += sub
            lineas.append((p, q, sub))
        numero = (c.execute("SELECT COALESCE(MAX(numero),0) FROM presupuestos").fetchone()[0]) + 1
        hasta = (datetime.date.today() + datetime.timedelta(days=dias)).isoformat()
        cur = c.execute("""INSERT INTO presupuestos(numero,fecha_hora,valido_hasta,cliente,observaciones,usuario_id,total)
                           VALUES(?,?,?,?,?,?,?)""", (numero, ahora(), hasta, (d.get("cliente") or "").strip(),
                                                      (d.get("observaciones") or "").strip(), session["uid"], total))
        presid = cur.lastrowid
        for p, q, sub in lineas:
            c.execute("""INSERT INTO presupuestos_detalle(presupuesto_id,producto_id,nombre_producto,cantidad,precio_unitario,subtotal)
                         VALUES(?,?,?,?,?,?)""", (presid, p["id"], (p["nombre"] + " " + p["medida"]).strip(), q, p["precio_venta"], sub))
    return jsonify(id=presid, numero=numero)


@app.post("/api/presupuestos/<int:pid>/rechazar")
@login_requerido
@requiere("presupuestos")
def presupuesto_rechazar(pid):
    with tx() as c:
        r = c.execute("SELECT * FROM presupuestos WHERE id=?", (pid,)).fetchone()
        if not r:
            raise Error("Presupuesto no encontrado.", 404)
        if r["estado"] != "pendiente":
            raise Error("Solo se puede rechazar un presupuesto pendiente.")
        c.execute("UPDATE presupuestos SET estado='rechazado' WHERE id=?", (pid,))
    return jsonify(ok=True)


# ---------- reportes ----------
@app.get("/api/reportes")
@login_requerido
@requiere("ver_reportes")
def reportes():
    hoy = datetime.date.today().isoformat()
    desde, hasta = request.args.get("desde") or hoy, request.args.get("hasta") or hoy
    try:
        datetime.date.fromisoformat(desde)
        datetime.date.fromisoformat(hasta)
    except ValueError:
        raise Error("Las fechas no son válidas.")
    if desde > hasta:
        raise Error("La fecha desde no puede ser posterior a la fecha hasta.")
    c, f = db(), (desde, hasta)
    w = "v.estado='completada' AND date(v.fecha_hora) BETWEEN ? AND ?"
    gan = "SUM((d.precio_unitario-d.costo_unitario)*d.cantidad)"
    v = c.execute("SELECT COUNT(*) n, COALESCE(SUM(total),0) t FROM ventas v WHERE " + w, f).fetchone()
    g = c.execute("SELECT COALESCE(%s,0) g, COALESCE(SUM(d.costo_unitario*d.cantidad),0) costo FROM ventas_detalle d JOIN ventas v ON v.id=d.venta_id WHERE %s" % (gan, w), f).fetchone()
    pagos = {r["f"]: r["m"] for r in c.execute("SELECT p.forma_pago f, SUM(p.monto) m FROM pagos_venta p JOIN ventas v ON v.id=p.venta_id WHERE %s GROUP BY p.forma_pago" % w, f)}
    por_dia = [fila(r) for r in c.execute("SELECT date(v.fecha_hora) fecha, COUNT(DISTINCT v.id) tickets, SUM(d.subtotal) total, %s ganancia FROM ventas v JOIN ventas_detalle d ON d.venta_id=v.id WHERE %s GROUP BY date(v.fecha_hora) ORDER BY fecha DESC" % (gan, w), f)]
    top = [fila(r) for r in c.execute("SELECT d.nombre_producto producto, SUM(d.cantidad) cantidad, SUM(d.subtotal) monto, %s ganancia FROM ventas_detalle d JOIN ventas v ON v.id=d.venta_id WHERE %s GROUP BY d.producto_id ORDER BY cantidad DESC LIMIT 50" % (gan, w), f)]
    bajo = [fila(r) for r in c.execute("SELECT nombre, medida, stock_actual, stock_minimo FROM productos WHERE activo=1 AND stock_actual<=stock_minimo ORDER BY stock_actual, nombre")]
    sin = [fila(r) for r in c.execute("""SELECT nombre, medida, stock_actual FROM productos p WHERE activo=1 AND stock_actual>0
        AND NOT EXISTS (SELECT 1 FROM ventas_detalle d JOIN ventas v ON v.id=d.venta_id WHERE d.producto_id=p.id
        AND v.estado='completada' AND date(v.fecha_hora)>=date('now','localtime','-30 day')) ORDER BY stock_actual DESC""")]
    return jsonify(desde=desde, hasta=hasta, tickets=v["n"], total=v["t"], promedio=(v["t"] // v["n"] if v["n"] else 0),
                   ganancia=g["g"], costo=g["costo"], pagos=pagos, por_dia=por_dia, mas_vendidos=top, stock_bajo=bajo, sin_movimiento=sin)


# ---------- caja ----------
def caja_abierta(c):
    return c.execute("SELECT * FROM cajas WHERE estado='abierta' ORDER BY id DESC LIMIT 1").fetchone()


def resumen_caja(c, caja):
    rows = c.execute("SELECT * FROM movimientos_caja WHERE caja_id=? ORDER BY id", (caja["id"],)).fetchall()
    ve = vt = oi = eg = 0
    for m in rows:
        if m["forma_pago"] == "efectivo":
            if m["tipo"] == "egreso":
                eg += m["monto"]
            elif m["concepto"] == "venta":
                ve += m["monto"]
            else:
                oi += m["monto"]
        elif m["concepto"] == "venta":
            vt += m["monto"]
        elif m["concepto"] == "anulacion":
            vt -= m["monto"]
    return dict(ventas_efectivo=ve, ventas_transferencia=vt, otros_ingresos=oi, egresos=eg,
                efectivo_esperado=caja["monto_inicial"] + ve + oi - eg, movimientos=[fila(m) for m in rows])


@app.get("/api/caja")
@login_requerido
@requiere("caja")
def caja_estado():
    c = db()
    ab = caja_abierta(c)
    out = {"abierta": False}
    if ab:
        out = dict(abierta=True, id=ab["id"], abierta_en=ab["abierta_en"], monto_inicial=ab["monto_inicial"], **resumen_caja(c, ab))
    out["historial"] = [fila(r) for r in c.execute("SELECT * FROM cajas WHERE estado='cerrada' ORDER BY id DESC LIMIT 15")]
    return jsonify(out)


@app.post("/api/caja/abrir")
@login_requerido
@requiere("caja")
def caja_abrir():
    d = request.get_json(force=True)
    monto = entero(d.get("monto_inicial", 0), "El monto inicial")
    with tx() as c:
        if caja_abierta(c):
            raise Error("Ya hay una caja abierta.")
        c.execute("INSERT INTO cajas(abierta_en,usuario_apertura_id,monto_inicial) VALUES(?,?,?)", (ahora(), session["uid"], monto))
    return jsonify(ok=True)


CONCEPTOS = {"gasto": "egreso", "retiro": "egreso", "ingreso_varios": "ingreso"}


@app.post("/api/caja/movimiento")
@login_requerido
@requiere("caja")
def caja_movimiento():
    d = request.get_json(force=True)
    concepto = d.get("concepto")
    if concepto not in CONCEPTOS:
        raise Error("Elegí el tipo de movimiento.")
    monto = entero(d.get("monto"), "El monto", 1)
    desc = (d.get("descripcion") or "").strip()
    if not desc:
        raise Error("Escribí una descripción del movimiento.")
    with tx() as c:
        caja = caja_abierta(c)
        if not caja:
            raise Error("Abrí la caja para registrar movimientos.")
        tipo = CONCEPTOS[concepto]
        if tipo == "egreso" and resumen_caja(c, caja)["efectivo_esperado"] < monto:
            raise Error("No hay suficiente efectivo en caja para este egreso.")
        c.execute("""INSERT INTO movimientos_caja(caja_id,fecha_hora,tipo,concepto,forma_pago,monto,descripcion,usuario_id)
                     VALUES(?,?,?,?,'efectivo',?,?,?)""", (caja["id"], ahora(), tipo, concepto, monto, desc, session["uid"]))
    return jsonify(ok=True)


@app.post("/api/caja/cerrar")
@login_requerido
@requiere("caja")
def caja_cerrar():
    d = request.get_json(force=True)
    contado = entero(d.get("efectivo_contado"), "El efectivo contado")
    with tx() as c:
        ab = caja_abierta(c)
        if not ab:
            raise Error("No hay una caja abierta.")
        esperado = resumen_caja(c, ab)["efectivo_esperado"]
        c.execute("""UPDATE cajas SET cerrada_en=?,usuario_cierre_id=?,efectivo_esperado=?,efectivo_contado=?,diferencia=?,
                     observaciones=?,estado='cerrada' WHERE id=?""",
                  (ahora(), session["uid"], esperado, contado, contado - esperado, (d.get("observaciones") or "").strip(), ab["id"]))
    return jsonify(esperado=esperado, contado=contado, diferencia=contado - esperado)


@app.get("/")
def inicio():
    return app.send_static_file("index.html")


def abrir():
    webbrowser.open("http://127.0.0.1:5000")


init_db()
if __name__ == "__main__":
    respaldo()
    threading.Timer(1.5, abrir).start()
    # Para usar desde otras PCs de la red: host="0.0.0.0" (luego, en una etapa posterior)
    app.run(host="127.0.0.1", port=5000)
