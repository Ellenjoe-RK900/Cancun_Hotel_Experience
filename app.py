import os
import re
import time
import uuid
import io
import qrcode
from contextlib import contextmanager
from datetime import datetime, timezone, date, timedelta
from functools import wraps
from zoneinfo import ZoneInfo
import secrets

from bson import ObjectId
from flask import (
    Flask, abort, flash, jsonify, redirect, send_file,
    render_template, request, session, url_for
)
from pymongo import MongoClient, ReturnDocument
from pymongo.errors import PyMongoError
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv


# CONFIGURACION
load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY")

if not app.secret_key:
    raise RuntimeError("Configura SECRET_KEY en .env o Render")

uri = os.getenv("MONGO_URI")
if not uri:
    raise RuntimeError("Configura MONGO_URI en .env o Render")

client = MongoClient(uri, serverSelectionTimeoutMS=10000)
db = client["cancun_hotel_experience"]

hoteles = db["hoteles"]
usuarios = db["usuarios"]
reservas = db["reservas"]
ofertas = db["ofertas"]

usuarios.create_index("correo", unique=True)
reservas.create_index("qr_token", unique=True, sparse=True)
reservas.create_index("folio_publico", unique=True, sparse=True)
reservas.create_index([
    ("hotel_id", 1),
    ("estado", 1),
    ("entrada", 1),
    ("salida", 1)
])

ofertas.create_index([("hotel_id", 1), ("activa", 1)])

DURACION_RESERVA = timedelta(seconds=15)


# FUNCIONES GENERALES

def ahora():
    return datetime.now(timezone.utc)


@app.template_filter("mxn")
def mxn(value):
    return f"${float(value):,.2f} MXN"


def oid(value):
    try:
        return ObjectId(value)
    except Exception:
        abort(404)


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("uid"):
            flash("Inicia sesión para continuar.", "warning")
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("uid") or not session.get("admin"):
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


# RESERVAS TEMPORALES

def vencer_reservas():
    """Marca las reservas temporales cuyo plazo terminó."""
    reservas.update_many(
        {
            "estado": "temporal",
            "vence_en": {"$lte": ahora()}
        },
        {
            "$set": {
                "estado": "vencida"
            }
        }
    )


@contextmanager
def bloquear_hotel(hotel_id):
    """
    Bloqueo temporal en MongoDB para serializar
    las operaciones de reserva de un mismo hotel.
    """
    token = uuid.uuid4().hex
    adquirido = False

    for intento in range(40):
        instante = ahora()

        hotel = hoteles.find_one_and_update(
            {
                "_id": hotel_id,
                "$or": [
                    {"reserva_lock_hasta": {"$exists": False}},
                    {"reserva_lock_hasta": {"$lte": instante}}
                ]
            },
            {
                "$set": {
                    "reserva_lock_token": token,
                    "reserva_lock_hasta": instante + timedelta(seconds=30)
                }
            },
            return_document=ReturnDocument.AFTER
        )

        if hotel:
            adquirido = True
            break

        if not hoteles.find_one({"_id": hotel_id}, {"_id": 1}):
            abort(404)

        time.sleep(0.1)

    if not adquirido:
        raise RuntimeError(
            "El sistema está procesando otra reserva. Intenta nuevamente."
        )

    try:
        yield
    finally:
        hoteles.update_one(
            {
                "_id": hotel_id,
                "reserva_lock_token": token
            },
            {
                "$unset": {
                    "reserva_lock_token": "",
                    "reserva_lock_hasta": ""
                }
            }
        )


def capacidad_hotel(hotel_id):
    """
    Inicializa la capacidad total conservando
    las reservas confirmadas del sistema anterior.
    Se debe ejecutar con el bloqueo del hotel.
    """
    hotel = hoteles.find_one({"_id": hotel_id})

    if not hotel:
        abort(404)

    if "capacidad_total" not in hotel:
        # 'habitaciones' representa la capacidad inicial, no un stock
        # que disminuya por cada reserva en esta versión.
        capacidad = int(hotel.get("habitaciones", 0))

        hoteles.update_one(
            {
                "_id": hotel_id,
                "capacidad_total": {"$exists": False}
            },
            {"$set": {"capacidad_total": capacidad}}
        )

        hotel = hoteles.find_one({"_id": hotel_id})

    return int(hotel["capacidad_total"])


def habitaciones_ocupadas(hotel_id, entrada, salida):
    """
    Cuenta las habitaciones que coinciden con
    cualquier parte del intervalo solicitado.
    La fecha de salida no ocupa otra noche.
    """
    return reservas.count_documents({
        "hotel_id": hotel_id,
        "entrada": {"$lt": salida},
        "salida": {"$gt": entrada},
        "$or": [
            {"estado": "confirmada"},
            {
                "estado": "temporal",
                "vence_en": {"$gt": ahora()}
            }
        ]
    })


def disponibilidad_hotel(hotel, entrada=None, salida=None):
    """Disponibilidad para noches concretas; por defecto, esta noche."""
    if entrada is None:
        entrada = date.today().isoformat()
    if salida is None:
        salida = (date.today() + timedelta(days=1)).isoformat()
    total = int(hotel.get("capacidad_total", hotel.get("habitaciones", 0)))
    ocupadas = habitaciones_ocupadas(hotel["_id"], entrada, salida)
    disponibles = max(0, total - ocupadas)
    return disponibles, total, ocupadas


def hotel_para_mostrar(hotel, entrada=None, salida=None):
    """Copia de presentación: no altera la capacidad guardada en Atlas."""
    copia = dict(hotel)
    disponibles, total, ocupadas = disponibilidad_hotel(hotel, entrada, salida)
    copia["habitaciones"] = disponibles
    copia["habitaciones_disponibles"] = disponibles
    copia["capacidad_total"] = total
    copia["habitaciones_ocupadas"] = ocupadas
    copia["agotado"] = disponibles == 0
    copia["pocas_habitaciones"] = 0 < disponibles <= 3
    return copia


def maximo_reservas_simultaneas(hotel_id):
    """Pico de reservas activas superpuestas; salida no ocupa la noche."""
    eventos = []
    docs = reservas.find({
        "hotel_id": hotel_id,
        "$or": [
            {"estado": "confirmada"},
            {"estado": "temporal", "vence_en": {"$gt": ahora()}}
        ]
    }, {"entrada": 1, "salida": 1})
    for r in docs:
        if r.get("entrada") and r.get("salida"):
            eventos.append((r["entrada"], 1))
            eventos.append((r["salida"], -1))
    eventos.sort(key=lambda evento: (evento[0], evento[1]))
    actual = maximo = 0
    for _, cambio in eventos:
        actual += cambio
        maximo = max(maximo, actual)
    return maximo


def hotel_data(form):
    nombre = form.get("nombre", "").strip()
    zona = form.get("zona", "").strip()
    descripcion = form.get("descripcion", "").strip()
    imagen = form.get("imagen", "").strip()

    if not nombre or not zona or len(nombre) > 100 or len(zona) > 100:
        raise ValueError(
            "Nombre y zona son obligatorios (máximo 100 caracteres)."
        )

    if len(descripcion) > 1500:
        raise ValueError("Descripción demasiado larga.")

    if imagen and not re.match(r"^https://", imagen):
        raise ValueError("La imagen debe ser una URL HTTPS.")

    try:
        precio = float(form.get("precio", ""))
        stock = int(form.get("habitaciones", ""))
    except (TypeError, ValueError):
        raise ValueError("Precio y habitaciones deben ser números válidos.")

    if not 0 < precio <= 1000000 or not 0 <= stock <= 10000:
        raise ValueError("Precio o habitaciones fuera de rango.")

    etiquetas_permitidas = ['Todo incluido', 'Frente al mar', 'Alberca', 'Piscina infinity', 'Spa', 'Wi-Fi', 'Restaurante', 'Gimnasio', 'Solo adultos', 'Familiar', 'Estacionamiento', 'Jacuzzi']
    etiquetas = [etiqueta for etiqueta in form.getlist("etiquetas") if etiqueta in etiquetas_permitidas]
    etiquetas = list(dict.fromkeys(etiquetas))

    return {
        "nombre": nombre,
        "zona": zona,
        "descripcion": descripcion,
        "imagen": imagen,
        "precio": round(precio, 2),
        "habitaciones": stock,
        "capacidad_total": stock,
        "etiquetas": etiquetas
    }


def serialize_hotel(h):
    disponibles, total, ocupadas = disponibilidad_hotel(h)
    return {
        "id": str(h["_id"]),
        "nombre": h["nombre"],
        "zona": h["zona"],
        "descripcion": h.get("descripcion", ""),
        "imagen": h.get("imagen", ""),
        "etiquetas": h.get("etiquetas", []),
        "precio": h["precio"],
        "habitaciones": disponibles,
        "capacidad_total": total,
        "habitaciones_ocupadas": ocupadas,
        "agotado": disponibles == 0,
        "pocas_habitaciones": 0 < disponibles <= 3
    }


# PAGINA PRINCIPAL


@app.route("/")
def index():
    q = request.args.get("q", "").strip()

    filtro = {
        "$or": [
            {"nombre": {"$regex": re.escape(q), "$options": "i"}},
            {"zona": {"$regex": re.escape(q), "$options": "i"}}
        ]
    } if q else {}

    lista_hoteles = list(
        hoteles.find(filtro).sort("nombre", 1)
    )

    entrada = date.today().isoformat()
    salida = (date.today() + timedelta(days=1)).isoformat()

    for hotel in lista_hoteles:
        hotel_id = hotel["_id"]

        if "capacidad_total" not in hotel:
            with bloquear_hotel(hotel_id):
                capacidad_hotel(hotel_id)
            hotel = hoteles.find_one({"_id": hotel_id})

        capacidad = int(
            hotel.get(
                "capacidad_total",
                hotel.get("habitaciones", 0)
            )
        )

        ocupadas = habitaciones_ocupadas(
            hotel_id,
            entrada,
            salida
        )

        hotel["disponibles"] = max(
            0, capacidad - ocupadas
        )

        hotel["agotado"] = hotel["disponibles"] == 0

        hotel["pocas_habitaciones"] = (
            0 < hotel["disponibles"] <= 3
        )

    return render_template(
        "index.html",
        hoteles=lista_hoteles,
        q=q
    )


@app.route("/hotel/<hotel_id>")
def detalle(hotel_id):
    hotel = hoteles.find_one({"_id": oid(hotel_id)})

    if not hotel:
        abort(404)

    return render_template("detalle.html", hotel=hotel_para_mostrar(hotel))



# OFERTAS Y PROMOCIONES CHEX
# Los intervalos de estancia son inclusivos para entrada y salida;
# una oferta aplica solo si cubre todas las noches de la reserva.

def oferta_vigente(oferta, entrada, salida):
    """La promoción se puede contratar durante su vigencia.

    Las reservas pueden tener fechas de estancia posteriores al fin de la
    promoción. Se mantienen las fechas de estancia antiguas solo como datos
    históricos, sin usarlas para restringir el descuento.
    """
    hoy = date.today().isoformat()
    return (oferta.get("activa", False)
            and oferta.get("publicar_desde", "0000-01-01") <= hoy
            and oferta.get("publicar_hasta", "9999-12-31") >= hoy)


def buscar_oferta(hotel_id, entrada, salida, codigo=""):
    """Escoge la mejor promoción válida, nunca suma descuentos."""
    candidatas = []
    for oferta in ofertas.find({"hotel_id": hotel_id, "activa": True}):
        clave = oferta.get("codigo", "").strip().upper()
        solicitado = codigo.strip().upper()
        if solicitado:
            if clave != solicitado:
                continue
        elif clave:
            continue
        if oferta_vigente(oferta, entrada, salida):
            candidatas.append(oferta)
    return max(candidatas, key=lambda o: o["descuento"], default=None)


def oferta_data(form):
    titulo = form.get("titulo", "").strip()
    descripcion = form.get("descripcion", "").strip()
    codigo = form.get("codigo", "").strip().upper()
    if not titulo or len(titulo) > 100 or len(descripcion) > 500:
        raise ValueError("Indica un título (máximo 100 caracteres) y una descripción breve.")
    if codigo and not re.fullmatch(r"[A-Z0-9_-]{3,20}", codigo):
        raise ValueError("El código debe tener entre 3 y 20 letras, números, guiones o guiones bajos.")
    try:
        descuento = int(form.get("descuento", ""))
    except (TypeError, ValueError):
        raise ValueError("El descuento debe ser un número entero.")
    if not 1 <= descuento <= 90:
        raise ValueError("El descuento debe estar entre 1% y 90%.")
    hotel_id = oid(form.get("hotel_id", ""))
    if not hoteles.find_one({"_id": hotel_id}, {"_id": 1}):
        raise ValueError("El hotel seleccionado no existe.")
    campos = {}
    for clave in ("publicar_desde", "publicar_hasta"):
        valor = form.get(clave, "").strip()
        try:
            campos[clave] = date.fromisoformat(valor).isoformat()
        except (ValueError, TypeError):
            raise ValueError("Completa las fechas de inicio y finalización.")
    if campos["publicar_hasta"] < campos["publicar_desde"]:
        raise ValueError("La fecha de finalización no puede ser anterior al inicio.")
    return {"hotel_id": hotel_id, "titulo": titulo, "descripcion": descripcion,
            "codigo": codigo, "descuento": descuento,
            "activa": form.get("activa") == "on", **campos}


@app.get("/ofertas")
def ver_ofertas():
    hoy = date.today().isoformat()
    lista = []
    for o in ofertas.find({"activa": True, "publicar_desde": {"$lte": hoy}, "publicar_hasta": {"$gte": hoy}}).sort("descuento", -1):
        if o.get("codigo", "").strip():
            continue  # No publicar promociones privadas que requieren código.
        hotel = hoteles.find_one({"_id": o["hotel_id"]})
        if not hotel:
            continue
        o["hotel"] = hotel
        o["precio_oferta"] = round(float(hotel["precio"]) * (100 - o["descuento"]) / 100, 2)
        lista.append(o)
    return render_template("ofertas.html", ofertas=lista)


@app.get("/admin/ofertas")
@admin_required
def admin_ofertas():
    lista = list(ofertas.find().sort("creada_en", -1))
    nombres = {h["_id"]: h["nombre"] for h in hoteles.find({}, {"nombre": 1})}
    return render_template("admin_ofertas.html", ofertas=lista, nombres=nombres)


@app.route("/admin/ofertas/nueva", methods=["GET", "POST"])
@admin_required
def nueva_oferta():
    if request.method == "POST":
        try:
            data = oferta_data(request.form)
            data["creada_en"] = ahora()
            ofertas.insert_one(data)
            flash("Oferta creada correctamente.", "success")
            return redirect(url_for("admin_ofertas"))
        except ValueError as e:
            flash(str(e), "danger")
    return render_template("formulario_oferta.html", oferta=None, hoteles=list(hoteles.find().sort("nombre", 1)))


@app.route("/admin/ofertas/<oferta_id>/editar", methods=["GET", "POST"])
@admin_required
def editar_oferta(oferta_id):
    identificador = oid(oferta_id)
    oferta = ofertas.find_one({"_id": identificador})
    if not oferta:
        abort(404)
    if request.method == "POST":
        try:
            data = oferta_data(request.form)
            ofertas.update_one({"_id": identificador}, {"$set": data})
            flash("Oferta actualizada.", "success")
            return redirect(url_for("admin_ofertas"))
        except ValueError as e:
            flash(str(e), "danger")
    return render_template("formulario_oferta.html", oferta=oferta, hoteles=list(hoteles.find().sort("nombre", 1)))


@app.post("/admin/ofertas/<oferta_id>/eliminar")
@admin_required
def eliminar_oferta(oferta_id):
    ofertas.delete_one({"_id": oid(oferta_id)})
    flash("Oferta eliminada. Las reservas existentes conservan su precio.", "success")
    return redirect(url_for("admin_ofertas"))


# REGISTRO Y ACCESO

@app.route("/registro", methods=["GET", "POST"])
def registro():
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        correo = request.form.get("correo", "").strip().lower()
        clave = request.form.get("clave", "")

        valido = (
            nombre
            and len(nombre) <= 100
            and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", correo)
            and len(clave) >= 8
        )

        if not valido:
            flash(
                "Revisa tus datos. La contraseña debe tener mínimo 8 caracteres.",
                "danger"
            )

        elif usuarios.find_one({"correo": correo}):
            flash("Este correo ya está registrado.", "danger")

        else:
            usuarios.insert_one({
                "nombre": nombre,
                "correo": correo,
                "clave_hash": generate_password_hash(clave),
                "admin": False
            })

            flash("Cuenta creada. Ya puedes iniciar sesión.", "success")
            return redirect(url_for("login"))

    return render_template("registro.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        correo = request.form.get("correo", "").strip().lower()
        usuario = usuarios.find_one({"correo": correo})

        if usuario and check_password_hash(
            usuario["clave_hash"],
            request.form.get("clave", "")
        ):
            session.clear()
            session.update(
                uid=str(usuario["_id"]),
                nombre=usuario["nombre"],
                admin=bool(usuario.get("admin"))
            )
            return redirect(url_for("index"))

        flash("Credenciales incorrectas.", "danger")

    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


# ADMINISTRACION DE HOTELES

@app.route("/admin")
@admin_required
def admin():
    return render_template(
        "admin.html",
        hoteles=list(hoteles.find().sort("nombre", 1))
    )


@app.route("/admin/hotel/nuevo", methods=["GET", "POST"])
@admin_required
def nuevo():
    if request.method == "POST":
        try:
            hoteles.insert_one(hotel_data(request.form))
            flash("Hotel agregado.", "success")
            return redirect(url_for("admin"))
        except ValueError as e:
            flash(str(e), "danger")

    return render_template("formulario.html", hotel=None)


@app.route("/admin/hotel/<hotel_id>/editar", methods=["GET", "POST"])
@admin_required
def editar(hotel_id):
    identificador = oid(hotel_id)
    hotel = hoteles.find_one({"_id": identificador})

    if not hotel:
        abort(404)

    if request.method == "POST":
        try:
            data = hotel_data(request.form)

            with bloquear_hotel(identificador):
                vencer_reservas()

                minimo = maximo_reservas_simultaneas(identificador)
                if data["capacidad_total"] < minimo:
                    raise ValueError(
                        f"No puedes reducir a {data['capacidad_total']} habitaciones: "
                        f"hay hasta {minimo} reservas activas para fechas coincidentes."
                    )

                hoteles.update_one(
                    {"_id": identificador},
                    {"$set": data}
                )

            flash("Hotel actualizado.", "success")
            return redirect(url_for("admin"))

        except ValueError as e:
            flash(str(e), "danger")
        except RuntimeError as e:
            flash(str(e), "warning")

    return render_template("formulario.html", hotel=hotel)


@app.post("/admin/hotel/<hotel_id>/eliminar")
@admin_required
def eliminar(hotel_id):
    identificador = oid(hotel_id)

    with bloquear_hotel(identificador):
        if reservas.count_documents({"hotel_id": identificador}) > 0 or ofertas.count_documents({"hotel_id": identificador}) > 0:
            flash(
                "No se puede eliminar un hotel con reservas u ofertas asociadas.",
                "warning"
            )
        else:
            hoteles.delete_one({"_id": identificador})
            flash("Hotel eliminado.", "success")

    return redirect(url_for("admin"))


# CREAR RESERVA TEMPORAL

@app.post("/hotel/<hotel_id>/reservar")
@login_required
def reservar(hotel_id):
    identificador = oid(hotel_id)

    try:
        entrada = date.fromisoformat(request.form.get("entrada", ""))
        salida = date.fromisoformat(request.form.get("salida", ""))
        huespedes = int(request.form.get("huespedes", "1"))

        if (
            entrada < date.today()
            or salida <= entrada
            or (salida - entrada).days > 30
            or not 1 <= huespedes <= 8
        ):
            raise ValueError

    except (ValueError, TypeError):
        flash(
            "Selecciona fechas válidas (máximo 30 noches) y de 1 a 8 huéspedes.",
            "danger"
        )
        return redirect(url_for("detalle", hotel_id=hotel_id))

    try:
        with bloquear_hotel(identificador):
            vencer_reservas()

            capacidad = capacidad_hotel(identificador)
            ocupadas = habitaciones_ocupadas(
                identificador,
                entrada.isoformat(),
                salida.isoformat()
            )

            if ocupadas >= capacidad:
                flash(
                    "No hay habitaciones disponibles para esas fechas.",
                    "warning"
                )
                return redirect(url_for("detalle", hotel_id=hotel_id))

            hotel = hoteles.find_one({"_id": identificador})
            instante = ahora()

            codigo = request.form.get("codigo_oferta", "").strip().upper()
            oferta = buscar_oferta(identificador, entrada.isoformat(), salida.isoformat(), codigo)
            if codigo and (not oferta or oferta.get("codigo") != codigo):
                flash("El código promocional no es válido para estas fechas.", "warning")
                return redirect(url_for("detalle", hotel_id=hotel_id))
            total_original = round(hotel["precio"] * (salida - entrada).days, 2)
            descuento = oferta["descuento"] if oferta else 0
            total_final = round(total_original * (100 - descuento) / 100, 2)

            reserva = {
                "hotel_id": identificador,
                "usuario_id": oid(session["uid"]),
                "hotel_nombre": hotel["nombre"],
                "entrada": entrada.isoformat(),
                "salida": salida.isoformat(),
                "huespedes": huespedes,
                "noches": (salida - entrada).days,
                "total": total_final,
                "total_original": total_original,
                "descuento_porcentaje": descuento,
                "oferta_id": oferta["_id"] if oferta else None,
                "oferta_titulo": oferta["titulo"] if oferta else "",
                "codigo_oferta": oferta.get("codigo", "") if oferta else "",
                "cantidad": 1,
                "estado": "temporal",
                "creado_en": instante,
                "vence_en": instante + DURACION_RESERVA
            }

            reservas.insert_one(reserva)

    except RuntimeError as e:
        flash(str(e), "warning")
        return redirect(url_for("detalle", hotel_id=hotel_id))

    flash(
        "Habitación apartada durante 15 segundos. Confirma antes de que venza.",
        "success"
    )
    return redirect(url_for("mis_reservas"))


# CONSULTAR MIS RESERVAS

@app.route("/mis-reservas")
@login_required
def mis_reservas():
    vencer_reservas()

    docs = list(
        reservas.find({
            "usuario_id": oid(session["uid"]),
            "oculta_historial": {"$ne": True}
        }).sort("creado_en", -1)
    )

    # MongoDB/PyMongo devuelve fechas UTC sin tzinfo por defecto.
    # Entregar al navegador segundos Unix evita sumar el desfase local.
    for r in docs:
        vence = r.get("vence_en")
        if isinstance(vence, datetime):
            if vence.tzinfo is None:
                vence = vence.replace(tzinfo=timezone.utc)
            r["vence_timestamp_ms"] = int(vence.timestamp() * 1000)

    for r in docs:
        if r.get("estado") == "confirmada":
            r.update(preparar_pase(r))

    # Compatibilidad con reservas confirmadas antes de añadir el QR.
    for r in docs:
        if r.get("estado") == "confirmada" and not r.get("qr_token"):
            token = uuid.uuid4().hex
            reservas.update_one(
                {"_id": r["_id"], "qr_token": {"$exists": False}},
                {"$set": {"qr_token": token}}
            )
            r["qr_token"] = reservas.find_one({"_id": r["_id"]}, {"qr_token": 1}).get("qr_token")

    return render_template(
        "reservas.html",
        reservas=docs
    )


# CONFIRMAR RESERVA TEMPORAL

@app.post("/reserva/<reserva_id>/confirmar")
@login_required
def confirmar(reserva_id):
    identificador = oid(reserva_id)
    usuario_id = oid(session["uid"])

    original = reservas.find_one({
        "_id": identificador,
        "usuario_id": usuario_id
    })

    if not original:
        abort(404)

    try:
        with bloquear_hotel(original["hotel_id"]):
            instante = ahora()

            resultado = reservas.update_one(
                {
                    "_id": identificador,
                    "usuario_id": usuario_id,
                    "estado": "temporal",
                    "vence_en": {"$gt": instante}
                },
                {
                    "$set": {
                        "estado": "confirmada",
                        "confirmada_en": instante,
                        "qr_token": original.get("qr_token") or uuid.uuid4().hex,
                        **datos_pase(original)
                    }
                }
            )

            if resultado.modified_count:
                flash(
                    "¡Tu reservación de hotel fue confirmada!",
                    "success"
                )
            else:
                vencer_reservas()
                flash(
                    "No se pudo confirmar. La reserva pudo haber vencido.",
                    "warning"
                )

    except RuntimeError as e:
        flash(str(e), "warning")

    return redirect(url_for("mis_reservas"))


# VERIFICACION PUBLICA DE RESERVA MEDIANTE QR

@app.get("/verificar-reserva/<token>")
def verificar_reserva(token):
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        abort(404)
    # Actualizar los estados de las reservas temporales vencidas.
    vencer_reservas()
    r = reservas.find_one({"qr_token": token})
    if not r:
        abort(404)
    r = preparar_pase(r)
    return render_template("verificar_reserva.html", reserva=r)


@app.get("/reserva/<reserva_id>/qr.png")
@login_required
def qr_reserva(reserva_id):
    r = reservas.find_one({
        "_id": oid(reserva_id),
        "usuario_id": oid(session["uid"]),
        "estado": "confirmada",
        "qr_token": {"$exists": True}
    })
    if not r:
        abort(404)
    url = url_for("verificar_reserva", token=r["qr_token"], _external=True)
    imagen = qrcode.make(url)
    archivo = io.BytesIO()
    imagen.save(archivo, format="PNG")
    archivo.seek(0)
    respuesta = send_file(archivo, mimetype="image/png", download_name="qr-reserva.png")
    respuesta.headers["Cache-Control"] = "no-store"
    return respuesta


# CANCELAR RESERVA

@app.post("/reserva/<reserva_id>/cancelar")
@login_required
def cancelar(reserva_id):
    identificador = oid(reserva_id)
    usuario_id = oid(session["uid"])

    original = reservas.find_one({
        "_id": identificador,
        "usuario_id": usuario_id
    })

    if not original:
        abort(404)

    try:
        with bloquear_hotel(original["hotel_id"]):
            vencer_reservas()

            resultado = reservas.update_one(
                {
                    "_id": identificador,
                    "usuario_id": usuario_id,
                    "estado": {"$in": ["temporal", "confirmada"]},
                    "estado_pase": {"$ne": "UTILIZADO"}
                },
                {
                    "$set": {
                        "estado": "cancelada",
                        "cancelada_en": ahora(),
                        "estado_pase": "CANCELADO"
                    }
                }
            )

            if resultado.modified_count:
                flash(
                    "Reserva cancelada. La habitación volvió a estar disponible.",
                    "success"
                )
            else:
                flash(
                    "Esta reserva ya no se puede cancelar.",
                    "warning"
                )

    except RuntimeError as e:
        flash(str(e), "warning")

    return redirect(url_for("mis_reservas"))


# OCULTAR RESERVAS ANTIGUAS DEL HISTORIAL DEL USUARIO
# Conserva el registro en MongoDB para auditoría y para evitar
# modificar accidentalmente la ocupación de habitaciones.

@app.post("/reserva/<reserva_id>/eliminar-historial")
@login_required
def eliminar_reserva_historial(reserva_id):
    resultado = reservas.update_one(
        {
            "_id": oid(reserva_id),
            "usuario_id": oid(session["uid"]),
            "estado": {"$in": ["cancelada", "vencida"]}
        },
        {"$set": {"oculta_historial": True, "oculta_en": ahora()}}
    )
    if resultado.matched_count:
        flash("Reserva retirada de tu historial.", "success")
    else:
        flash("Solo puedes retirar reservas canceladas o vencidas.", "warning")
    return redirect(url_for("mis_reservas"))


# API

@app.get("/api/hoteles")
def api_hoteles():
    return jsonify([
        serialize_hotel(h)
        for h in hoteles.find()
    ])


@app.get("/api/hoteles/<hotel_id>")
def api_hotel(hotel_id):
    hotel = hoteles.find_one({"_id": oid(hotel_id)})

    if not hotel:
        return jsonify({"error": "No encontrado"}), 404

    return jsonify(serialize_hotel(hotel))


# ERRORES

@app.errorhandler(403)
@app.errorhandler(404)
def error(e):
    return render_template(
        "error.html",
        mensaje=str(e)
    ), e.code


# SMARTPASS: el estado del pase no modifica la ocupación hotelera.
def datos_pase(r):
    limite = datetime.combine(date.fromisoformat(r["salida"]), datetime.min.time(), tzinfo=ZoneInfo("America/Cancun")) + timedelta(hours=12)
    return {"folio_publico": "CHEX-" + secrets.token_hex(6).upper(), "estado_pase": "ACTIVO", "pase_vence_en": limite.astimezone(timezone.utc), "utilizado_en": None, "validado_por": None}


def preparar_pase(r):
    if r.get("estado") == "confirmada" and not r.get("folio_publico"):
        campos = datos_pase(r)
        if not r.get("qr_token"):
            campos["qr_token"] = uuid.uuid4().hex
        reservas.update_one({"_id": r["_id"], "estado": "confirmada", "folio_publico": {"$exists": False}}, {"$set": campos})
    reservas.update_one({"_id": r["_id"], "estado_pase": "ACTIVO", "pase_vence_en": {"$lte": ahora()}}, {"$set": {"estado_pase": "VENCIDO"}})
    return reservas.find_one({"_id": r["_id"]}) or r


def actualizar_pases():
    vencer_reservas()
    for r in reservas.find({"estado": "confirmada", "folio_publico": {"$exists": False}}):
        preparar_pase(r)
    reservas.update_many({"estado_pase": "ACTIVO", "pase_vence_en": {"$lte": ahora()}}, {"$set": {"estado_pase": "VENCIDO"}})


@app.get("/pase/<token>/qr.png")
def pase_qr(token):
    if not reservas.find_one({"qr_token": token}):
        abort(404)
    f = io.BytesIO()
    qrcode.make(url_for("verificar_reserva", token=token, _external=True)).save(f, format="PNG")
    f.seek(0)
    return send_file(f, mimetype="image/png", max_age=0)


@app.get("/admin/escaner")
@admin_required
def escaner():
    return render_template("escaner.html")


@app.post("/api/validar-pase")
@admin_required
def validar_pase():
    if not request.is_json:
        return jsonify(mensaje="Solicitud JSON requerida"), 400
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or not isinstance(data.get("token"), str):
        return jsonify(mensaje="Introduce un token o folio"), 400
    token = data["token"].strip().rstrip("/").split("/")[-1]
    r = reservas.find_one({"$or": [{"qr_token": token}, {"folio_publico": token.upper()}]})
    if not r:
        return jsonify(mensaje="PASE NO ENCONTRADO"), 404
    r = preparar_pase(r)
    estado = r.get("estado_pase") or {"cancelada":"CANCELADO", "vencida":"VENCIDO"}.get(r.get("estado"), "NO CONFIRMADO")
    if estado != "ACTIVO":
        return jsonify(mensaje=estado), 409
    hoy = datetime.now(ZoneInfo("America/Cancun")).date().isoformat()
    if hoy < r["entrada"]:
        return jsonify(mensaje="Aún no inicia la reservación"), 409
    instante = ahora()
    resultado = reservas.find_one_and_update({"_id": r["_id"], "estado": "confirmada", "estado_pase": "ACTIVO", "pase_vence_en": {"$gt": instante}}, {"$set": {"estado_pase": "UTILIZADO", "utilizado_en": instante, "validado_por": oid(session["uid"])}}, return_document=ReturnDocument.AFTER)
    if not resultado:
        actual = preparar_pase(r)
        return jsonify(mensaje=actual.get("estado_pase", "RECHAZADO")), 409
    return jsonify(mensaje="ACEPTADO", folio=resultado["folio_publico"], hotel=resultado["hotel_nombre"], hora=instante.isoformat())


@app.get("/api/estadisticas")
@admin_required
def estadisticas():
    actualizar_pases()
    estados = {e: reservas.count_documents({"estado_pase": e}) for e in ("ACTIVO", "UTILIZADO", "VENCIDO", "CANCELADO")}
    estados["VENCIDO"] += reservas.count_documents({"estado":"vencida", "estado_pase":{"$exists":False}})
    estados["CANCELADO"] += reservas.count_documents({"estado":"cancelada", "estado_pase":{"$exists":False}})
    top = list(reservas.aggregate([{"$match":{"estado":"confirmada"}}, {"$group":{"_id":"$hotel_nombre","n":{"$sum":1}}}, {"$sort":{"n":-1}}, {"$limit":1}]))
    recientes = [{"folio":r.get("folio_publico"), "hotel":r.get("hotel_nombre"), "hora":r["utilizado_en"].isoformat()+"Z"} for r in reservas.find({"estado_pase":"UTILIZADO"}).sort("utilizado_en",-1).limit(10)]
    return jsonify(estados=estados, total=sum(estados.values()), hotel=top[0]["_id"] if top else "Sin datos", recientes=recientes, actualizado=ahora().isoformat())


@app.get("/admin/tablero")
@admin_required
def tablero():
    return render_template("tablero.html")


@app.get("/sw.js")
def service_worker():
    return send_file("static/sw.js", mimetype="application/javascript", max_age=0)


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG") == "1")
