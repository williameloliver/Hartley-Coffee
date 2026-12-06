"""
Hartley Coffee - API Flask con base de datos relacional y control de acceso.

Arquitectura
------------
* Frontend estatico (static/index.html) que consume esta API por HTTP.
* Backend Flask + Flask-SQLAlchemy (ORM). En produccion usa PostgreSQL (Neon)
  a traves de la variable de entorno DATABASE_URL; en local usa SQLite.

Seguridad (Semana 12)
---------------------
* Autenticacion: tabla `users`. El administrador entra con usuario y
  contrasena (guardada solo como hash PBKDF2-SHA256). Los cajeros entran con
  usuario y un "codigo de turno" de 16 caracteres que cambia cada dia.
* Codigo de turno: HMAC-SHA256(DAILY_SECRET, "usuario|AAAA-MM-DD") en hora de
  Chile. El servidor lo recalcula; nunca se guarda en la base ni en GitHub.
  El administrador lo genera fuera de linea con herramientas/owve_acceso.py.
* Autorizacion por roles: `admin` (todo) y `cajero` (ventas e inventario).
  Los permisos se validan en el servidor, no solo ocultando botones.
* Sesion firmada (SECRET_KEY) en cookie HttpOnly + Secure + SameSite=Strict.
  La sesion del cajero vence al cambiar el dia, igual que su codigo.
* Limite de intentos: tabla `access_log` registra cada intento de acceso y
  bloquea 15 minutos tras 5 fallos por usuario (o 20 por IP).
* Inyeccion SQL: todas las consultas pasan por el ORM (parametrizadas).
* Secretos solo en variables de entorno (Render), nunca en el repositorio.
"""
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from functools import wraps
from zoneinfo import ZoneInfo

from flask import Flask, g, jsonify, request, send_from_directory, session
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash

# ---------------------------------------------------------------------------
# Configuracion
# ---------------------------------------------------------------------------
CHILE_TZ = ZoneInfo("America/Santiago")
IS_PRODUCTION = bool(os.environ.get("RENDER")) or os.environ.get("APP_ENV") == "production"

app = Flask(__name__, static_folder="static")
# Render pone un proxy delante: confiamos en un salto para obtener la IP real.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

database_url = os.environ.get("DATABASE_URL", "sqlite:///hartley_coffee.db")
# Neon entrega "postgresql://..."; se fuerza el driver psycopg 3 (psycopg[binary]),
# que es el instalado en requirements.txt (correccion aplicada en la Semana 10).
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql+psycopg://", 1)
elif database_url.startswith("postgresql://"):
    database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)


def required_secret(name):
    """Lee un secreto del entorno. En produccion es obligatorio; en local se
    genera uno temporal para poder desarrollar sin exponer nada."""
    value = os.environ.get(name, "")
    if value:
        return value
    if IS_PRODUCTION:
        raise RuntimeError("Falta la variable de entorno %s." % name)
    print("[AVISO] %s no definido: se usa un valor temporal solo para desarrollo." % name)
    return secrets.token_hex(32)


app.config.update(
    SQLALCHEMY_DATABASE_URI=database_url,
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
    SECRET_KEY=required_secret("SECRET_KEY"),
    SESSION_COOKIE_NAME="hc_session",
    SESSION_COOKIE_HTTPONLY=True,          # JavaScript no puede leer la cookie
    SESSION_COOKIE_SECURE=IS_PRODUCTION,   # solo viaja por HTTPS en produccion
    SESSION_COOKIE_SAMESITE="Strict",      # no se envia desde otros sitios (CSRF)
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,    # 2 MB maximo por solicitud
)
DAILY_SECRET = required_secret("DAILY_SECRET")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin").strip().lower()
ADMIN_PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "").strip()

MAX_FAILS_PER_USER = 5
MAX_FAILS_PER_IP = 20
LOCK_WINDOW = timedelta(minutes=15)
USERNAME_RE = re.compile(r"^[a-z0-9_.-]{3,30}$")
CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # sin 0/O ni 1/I (evita confusiones)
# Hash ficticio para que un usuario inexistente tarde lo mismo que uno real.
DUMMY_HASH = "pbkdf2:sha256:600000$hartley$" + "0" * 64

db = SQLAlchemy(app)


# ---------------------------------------------------------------------------
# Modelos (tablas relacionales)
# ---------------------------------------------------------------------------
class Product(db.Model):
    __tablename__ = "products"
    id = db.Column(db.String(80), primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    price = db.Column(db.Integer, nullable=False)
    type = db.Column(db.String(20), nullable=False)
    recipe_grams = db.Column(db.Float, nullable=False, default=0)


class ComboComponent(db.Model):
    __tablename__ = "combo_components"
    id = db.Column(db.Integer, primary_key=True)
    combo_id = db.Column(db.String(80), db.ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    component_product_id = db.Column(db.String(80), db.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    quantity = db.Column(db.Integer, nullable=False, default=1)


class Sale(db.Model):
    __tablename__ = "sales"
    id = db.Column(db.String(80), primary_key=True)
    product_id = db.Column(db.String(80), db.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    product_name = db.Column(db.String(120), nullable=False)
    unit_price = db.Column(db.Integer, nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    mode = db.Column(db.String(20), nullable=False, default="quick")
    created_at_ms = db.Column(db.BigInteger, nullable=False)


class Expense(db.Model):
    __tablename__ = "expenses"
    id = db.Column(db.String(80), primary_key=True)
    amount = db.Column(db.Integer, nullable=False)
    description = db.Column(db.String(200), nullable=False)
    category = db.Column(db.String(80), nullable=False)
    created_at_ms = db.Column(db.BigInteger, nullable=False)


class Inventory(db.Model):
    __tablename__ = "inventory"
    id = db.Column(db.Integer, primary_key=True)
    day_date = db.Column(db.String(10), nullable=False)
    start_cups = db.Column(db.String(40), nullable=False, default="")
    end_cups = db.Column(db.String(40), nullable=False, default="")
    start_grams = db.Column(db.String(40), nullable=False, default="")
    end_grams = db.Column(db.String(40), nullable=False, default="")
    notes = db.Column(db.Text, nullable=False, default="")


class ExtraStock(db.Model):
    __tablename__ = "extra_stock"
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.String(80), db.ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    start_units = db.Column(db.String(40), nullable=False, default="")
    end_units = db.Column(db.String(40), nullable=False, default="")


class User(db.Model):
    """Usuarios del sistema. Solo el admin tiene hash de contrasena; los
    cajeros se autentican con su codigo de turno diario."""
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(30), unique=True, nullable=False)
    role = db.Column(db.String(10), nullable=False)  # "admin" | "cajero"
    password_hash = db.Column(db.String(255), nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))
    __table_args__ = (db.CheckConstraint("role IN ('admin','cajero')", name="ck_users_role"),)


class AccessLog(db.Model):
    """Bitacora de accesos: sirve para auditoria y para limitar intentos."""
    __tablename__ = "access_log"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    username = db.Column(db.String(30), nullable=False)
    ip = db.Column(db.String(64), nullable=False, default="")
    event = db.Column(db.String(20), nullable=False)  # login_ok | login_fail | login_locked | logout
    created_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc), index=True)


# ---------------------------------------------------------------------------
# Utilidades de seguridad
# ---------------------------------------------------------------------------
def today_chile():
    """Fecha actual en Chile (el codigo de turno cambia a medianoche local)."""
    return datetime.now(CHILE_TZ).date().isoformat()


def shift_code(username, day_iso):
    """Codigo de turno de 16 caracteres para un cajero en una fecha.
    Debe coincidir exactamente con herramientas/owve_acceso.py."""
    msg = ("%s|%s" % (username.lower(), day_iso)).encode("utf-8")
    digest = hmac.new(DAILY_SECRET.encode("utf-8"), msg, hashlib.sha256).digest()
    number = int.from_bytes(digest[:10], "big")  # 80 bits -> 16 simbolos base 32
    chars = []
    for _ in range(16):
        chars.append(CODE_ALPHABET[number & 31])
        number >>= 5
    return "".join(chars)


def normalize_code(raw):
    """Acepta el codigo con guiones, espacios o minusculas."""
    return re.sub(r"[^0-9A-Za-z]", "", raw or "").upper()


def client_ip():
    return (request.remote_addr or "")[:64]


def log_access(event, username, user=None):
    db.session.add(AccessLog(event=event, username=username[:30],
                             user_id=user.id if user else None, ip=client_ip()))
    db.session.commit()


def is_locked(username):
    since = datetime.now(timezone.utc) - LOCK_WINDOW
    fails_user = AccessLog.query.filter(AccessLog.username == username,
                                        AccessLog.event == "login_fail",
                                        AccessLog.created_at >= since).count()
    fails_ip = AccessLog.query.filter(AccessLog.ip == client_ip(),
                                      AccessLog.event == "login_fail",
                                      AccessLog.created_at >= since).count()
    return fails_user >= MAX_FAILS_PER_USER or fails_ip >= MAX_FAILS_PER_IP


def current_user():
    """Usuario de la sesion actual, revalidado contra la base en cada
    solicitud (si el admin desactiva a alguien, pierde acceso de inmediato)."""
    if "user" in g:
        return g.user
    g.user = None
    uid = session.get("uid")
    if uid is None:
        return None
    user = db.session.get(User, uid)
    if user is None or not user.active:
        session.clear()
        return None
    if user.role == "cajero" and session.get("shift") != today_chile():
        session.clear()  # el turno termino: hay que ingresar el codigo de hoy
        return None
    g.user = user
    return user


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            return jsonify({"error": "Debes iniciar sesion."}), 401
        return view(*args, **kwargs)
    return wrapper


def role_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            user = current_user()
            if user is None:
                return jsonify({"error": "Debes iniciar sesion."}), 401
            if user.role not in roles:
                return jsonify({"error": "No tienes permisos para esta accion."}), 403
            return view(*args, **kwargs)
        return wrapper
    return decorator


@app.before_request
def csrf_guard():
    """Defensa CSRF adicional a SameSite: toda escritura de la API debe ser JSON
    y traer la cabecera X-Requested-With (un formulario externo no puede)."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.path.startswith("/api/"):
        if request.headers.get("X-Requested-With") != "HartleyCoffee" or not request.is_json:
            return jsonify({"error": "Solicitud rechazada."}), 400


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    if IS_PRODUCTION:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp


def ensure_schema():
    """Crea las tablas que falten (no toca las existentes) y sincroniza la
    cuenta de administrador desde las variables de entorno."""
    with app.app_context():
        db.create_all()
        if not USERNAME_RE.match(ADMIN_USERNAME):
            raise RuntimeError("ADMIN_USERNAME invalido.")
        admin = User.query.filter_by(username=ADMIN_USERNAME).first()
        if not ADMIN_PASSWORD_HASH:
            print("[AVISO] ADMIN_PASSWORD_HASH no definido: no se puede entrar como administrador.")
            return
        if not ADMIN_PASSWORD_HASH.startswith(("pbkdf2:", "scrypt:")):
            raise RuntimeError("ADMIN_PASSWORD_HASH no tiene un formato de hash valido.")
        if admin is None:
            admin = User(username=ADMIN_USERNAME, role="admin")
            db.session.add(admin)
        admin.role = "admin"
        admin.active = True
        admin.password_hash = ADMIN_PASSWORD_HASH
        db.session.commit()


# ---------------------------------------------------------------------------
# Rutas publicas
# ---------------------------------------------------------------------------
@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/health")
def health():
    try:
        db.session.execute(text("SELECT 1"))
        return jsonify({"status": "ok", "database": "connected"})
    except Exception:
        db.session.rollback()
        return jsonify({"status": "error", "database": "unavailable"}), 503


# ---------------------------------------------------------------------------
# Autenticacion
# ---------------------------------------------------------------------------
@app.post("/api/login")
def login():
    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username", "")).strip().lower()
    secret = str(payload.get("password", ""))
    generic = jsonify({"error": "Usuario o clave incorrectos."}), 401

    if not USERNAME_RE.match(username) or not secret or len(secret) > 200:
        return generic
    if is_locked(username):
        log_access("login_locked", username)
        return jsonify({"error": "Demasiados intentos. Espera 15 minutos."}), 429

    user = User.query.filter_by(username=username).first()
    ok = False
    if user is not None and user.active and user.role == "admin" and user.password_hash:
        ok = check_password_hash(user.password_hash, secret)
    elif user is not None and user.active and user.role == "cajero":
        ok = hmac.compare_digest(normalize_code(secret), shift_code(username, today_chile()))
    else:
        check_password_hash(DUMMY_HASH, secret)  # mismo tiempo de respuesta

    if not ok:
        log_access("login_fail", username, user)
        return generic

    session.clear()  # evita fijacion de sesion
    session.permanent = True
    session["uid"] = user.id
    session["shift"] = today_chile()
    log_access("login_ok", username, user)
    return jsonify({"username": user.username, "role": user.role, "shift": session["shift"]})


@app.post("/api/logout")
def logout():
    user = current_user()
    if user is not None:
        log_access("logout", user.username, user)
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/me")
@login_required
def me():
    user = current_user()
    return jsonify({"username": user.username, "role": user.role, "shift": session.get("shift")})


# ---------------------------------------------------------------------------
# Estado de la cafeteria (CRUD sobre las tablas relacionales)
# ---------------------------------------------------------------------------
def serialize_state():
    products = Product.query.order_by(Product.name).all()
    components = ComboComponent.query.all()
    by_combo = {}
    for c in components:
        by_combo.setdefault(c.combo_id, []).append({
            "productId": c.component_product_id,
            "qty": c.quantity
        })
    product_data = []
    for p in products:
        item = {"id": p.id, "name": p.name, "price": p.price, "type": p.type}
        if p.type == "coffee":
            item["recipeGrams"] = p.recipe_grams
        if p.type == "combo":
            item["components"] = by_combo.get(p.id, [])
        product_data.append(item)

    sales = [{
        "id": s.id, "productId": s.product_id, "name": s.product_name,
        "price": s.unit_price, "qty": s.quantity, "mode": s.mode, "ts": s.created_at_ms
    } for s in Sale.query.order_by(Sale.created_at_ms.desc()).all()]
    expenses = [{
        "id": e.id, "amount": e.amount, "description": e.description,
        "category": e.category, "ts": e.created_at_ms
    } for e in Expense.query.order_by(Expense.created_at_ms.desc()).all()]

    inv = Inventory.query.first()
    stock = {}
    for row in ExtraStock.query.all():
        stock[row.product_id] = {"start": row.start_units, "end": row.end_units}
    inventory = {
        "startCups": inv.start_cups if inv else "",
        "endCups": inv.end_cups if inv else "",
        "startGrams": inv.start_grams if inv else "",
        "endGrams": inv.end_grams if inv else "",
        "extraStock": stock,
        "notes": inv.notes if inv else ""
    }
    return {
        "brand": "Hartley Coffee",
        "dayDate": inv.day_date if inv else today_chile(),
        "products": product_data, "sales": sales, "expenses": expenses,
        "inventory": inventory
    }


@app.get("/api/state")
@login_required
def get_state():
    if Product.query.count() == 0 and Sale.query.count() == 0 and Expense.query.count() == 0:
        return jsonify(None)
    return jsonify(serialize_state())


# --- Normalizadores: permiten comparar lo que envia el cliente con la base ---
def norm_product(p):
    comps = []
    if p.get("type") == "combo":
        comps = sorted((str(c.get("productId", "")), int(c.get("qty", 1)))
                       for c in (p.get("components") or []))
    grams = round(float(p.get("recipeGrams", 0) or 0), 3) if p.get("type") == "coffee" else 0
    return (str(p.get("id")), str(p.get("name", ""))[:120], int(float(p.get("price", 0))),
            str(p.get("type")), grams, tuple(comps))


def norm_sale(s):
    return (str(s.get("id")), str(s.get("productId", "")), int(float(s.get("price", 0))),
            int(s.get("qty", 1)), int(s.get("ts", 0)))


def norm_expense(e):
    return (str(e.get("id")), int(float(e.get("amount", 0))), str(e.get("description", ""))[:200],
            str(e.get("category", ""))[:80], int(e.get("ts", 0)))


def check_cashier_changes(payload, products, sales, expenses):
    """Autorizacion fina del rol cajero: solo puede AGREGAR ventas y editar el
    inventario. No puede tocar productos, gastos, ventas existentes ni la fecha."""
    current = serialize_state()
    if sorted(map(norm_product, products)) != sorted(map(norm_product, current["products"])):
        return "Un cajero no puede modificar productos."
    if sorted(map(norm_expense, expenses)) != sorted(map(norm_expense, current["expenses"])):
        return "Un cajero no puede registrar ni borrar gastos."
    incoming = {s[0]: s for s in map(norm_sale, sales)}
    for old in map(norm_sale, current["sales"]):
        if incoming.get(old[0]) != old:
            return "Un cajero no puede eliminar ni editar ventas registradas."
    if str(payload.get("dayDate") or current["dayDate"])[:10] != current["dayDate"]:
        return "Solo el administrador puede comenzar una jornada nueva."
    return None


@app.put("/api/state")
@login_required
def put_state():
    user = current_user()
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Se esperaba un objeto JSON."}), 400
    products = payload.get("products", [])
    sales = payload.get("sales", [])
    expenses = payload.get("expenses", [])
    inventory = payload.get("inventory", {})
    if not all(isinstance(x, list) for x in (products, sales, expenses)) or not isinstance(inventory, dict):
        return jsonify({"error": "Productos, ventas y gastos deben ser listas."}), 400
    if len(products) > 500 or len(sales) > 20000 or len(expenses) > 5000:
        return jsonify({"error": "Demasiados registros en una sola solicitud."}), 413

    try:
        if user.role != "admin":
            if Product.query.count() == 0:
                return jsonify({"error": "El administrador debe configurar la cafeteria primero."}), 403
            problem = check_cashier_changes(payload, products, sales, expenses)
            if problem:
                return jsonify({"error": problem}), 403

        # Reemplaza el estado en UNA transaccion: o se guarda todo o nada.
        ComboComponent.query.delete()
        Sale.query.delete()
        Expense.query.delete()
        ExtraStock.query.delete()
        Product.query.delete()

        for p in products:
            if not p.get("id") or not p.get("name") or p.get("type") not in ("coffee", "extra", "combo"):
                raise ValueError("Producto invalido.")
            db.session.add(Product(
                id=str(p["id"])[:80], name=str(p["name"])[:120],
                price=max(0, int(float(p.get("price", 0)))),
                type=p["type"], recipe_grams=max(0.0, float(p.get("recipeGrams", 0) or 0))
            ))
        db.session.flush()

        valid_product_ids = {str(p["id"]) for p in products}
        for p in products:
            if p.get("type") == "combo":
                for c in p.get("components", []):
                    component_id = str(c.get("productId", ""))
                    if component_id not in valid_product_ids or component_id == str(p["id"]):
                        raise ValueError("Componente de combo invalido.")
                    db.session.add(ComboComponent(
                        combo_id=str(p["id"]), component_product_id=component_id,
                        quantity=max(1, int(c.get("qty", 1)))
                    ))

        for s in sales:
            product_id = str(s.get("productId", ""))
            if product_id not in valid_product_ids:
                raise ValueError("Una venta referencia un producto inexistente.")
            db.session.add(Sale(
                id=str(s["id"])[:80], product_id=product_id,
                product_name=str(s.get("name", ""))[:120],
                unit_price=max(0, int(float(s.get("price", 0)))),
                quantity=max(1, int(s.get("qty", 1))),
                mode=str(s.get("mode", "quick"))[:20],
                created_at_ms=int(s.get("ts", 0))
            ))

        for e in expenses:
            db.session.add(Expense(
                id=str(e["id"])[:80], amount=max(0, int(float(e.get("amount", 0)))),
                description=str(e.get("description", ""))[:200],
                category=str(e.get("category", "Otros"))[:80],
                created_at_ms=int(e.get("ts", 0))
            ))

        inv = Inventory.query.first()
        if inv is None:
            inv = Inventory()
            db.session.add(inv)
        day = str(payload.get("dayDate") or today_chile())[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
            raise ValueError("Fecha de jornada invalida.")
        inv.day_date = day
        inv.start_cups = str(inventory.get("startCups", ""))[:40]
        inv.end_cups = str(inventory.get("endCups", ""))[:40]
        inv.start_grams = str(inventory.get("startGrams", ""))[:40]
        inv.end_grams = str(inventory.get("endGrams", ""))[:40]
        inv.notes = str(inventory.get("notes", ""))[:5000]
        for product_id, stock in (inventory.get("extraStock") or {}).items():
            if str(product_id) in valid_product_ids and isinstance(stock, dict):
                db.session.add(ExtraStock(
                    product_id=str(product_id),
                    start_units=str(stock.get("start", ""))[:40],
                    end_units=str(stock.get("end", ""))[:40]
                ))
        db.session.commit()
        return jsonify({"ok": True, "message": "Datos guardados en la base relacional."})
    except (ValueError, KeyError, TypeError) as exc:
        db.session.rollback()
        return jsonify({"error": str(exc) or "Datos invalidos."}), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "No se pudo guardar: revisa las relaciones entre productos, combos y ventas."}), 409
    except Exception:
        db.session.rollback()
        app.logger.exception("Error guardando estado")
        return jsonify({"error": "Error interno al guardar los datos."}), 500


# ---------------------------------------------------------------------------
# Administracion de usuarios y bitacora (solo admin)
# ---------------------------------------------------------------------------
def user_json(u):
    return {"id": u.id, "username": u.username, "role": u.role, "active": u.active}


@app.get("/api/users")
@role_required("admin")
def list_users():
    return jsonify([user_json(u) for u in User.query.order_by(User.role, User.username).all()])


@app.post("/api/users")
@role_required("admin")
def create_user():
    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username", "")).strip().lower()
    if not USERNAME_RE.match(username):
        return jsonify({"error": "Usuario: 3 a 30 caracteres (a-z, 0-9, punto, guion)."}), 400
    if User.query.filter_by(username=username).first():
        return jsonify({"error": "Ese usuario ya existe."}), 409
    user = User(username=username, role="cajero", active=True)
    db.session.add(user)
    db.session.commit()
    return jsonify(user_json(user)), 201


@app.patch("/api/users/<int:user_id>")
@role_required("admin")
def update_user(user_id):
    user = db.session.get(User, user_id)
    if user is None:
        return jsonify({"error": "Usuario no encontrado."}), 404
    if user.role == "admin":
        return jsonify({"error": "La cuenta de administrador se gestiona desde Render."}), 403
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get("active"), bool):
        return jsonify({"error": "Se esperaba active: true/false."}), 400
    user.active = payload["active"]
    db.session.commit()
    return jsonify(user_json(user))


@app.delete("/api/users/<int:user_id>")
@role_required("admin")
def delete_user(user_id):
    user = db.session.get(User, user_id)
    if user is None:
        return jsonify({"error": "Usuario no encontrado."}), 404
    if user.role == "admin":
        return jsonify({"error": "No se puede eliminar al administrador."}), 403
    db.session.delete(user)
    db.session.commit()
    return jsonify({"ok": True})


@app.get("/api/access-log")
@role_required("admin")
def access_log():
    rows = AccessLog.query.order_by(AccessLog.created_at.desc()).limit(30).all()
    return jsonify([{
        "username": r.username, "event": r.event, "ip": r.ip,
        "at": r.created_at.astimezone(CHILE_TZ).strftime("%d-%m %H:%M") if r.created_at.tzinfo
              else r.created_at.replace(tzinfo=timezone.utc).astimezone(CHILE_TZ).strftime("%d-%m %H:%M")
    } for r in rows])


@app.get("/api/schema")
@role_required("admin")
def schema_info():
    return jsonify({
        "tables": ["products", "combo_components", "sales", "expenses", "inventory",
                   "extra_stock", "users", "access_log"],
        "database_engine": db.engine.dialect.name
    })


ensure_schema()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
