import os
import json
from flask import Flask, render_template, request, redirect, jsonify, Response
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import unquote
from flask_sqlalchemy import SQLAlchemy

import firebase_admin
from firebase_admin import credentials, firestore

app = Flask(__name__)

# Configuración PostgreSQL en Render
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)

# Inicialización opcional de Firebase / Firestore (respaldo y contingencia)
fs_client = None
try:
    cred_json = os.environ.get('FIREBASE_CREDENTIALS_JSON')
    cred_path = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
    if cred_json:
        cred = credentials.Certificate(json.loads(cred_json))
        if not firebase_admin._apps:
            firebase_admin.initialize_app(cred)
        fs_client = firestore.client()
    elif cred_path and os.path.exists(cred_path):
        cred = credentials.Certificate(cred_path)
        if not firebase_admin._apps:
            firebase_admin.initialize_app(cred)
        fs_client = firestore.client()
except Exception as e:
    print(f"Firestore no inicializado: {e}")
    fs_client = None


class Ticket(db.Model):
    __tablename__ = 'tickets'
    id = db.Column(db.Integer, primary_key=True)
    dni = db.Column(db.String(50))
    nombre = db.Column(db.String(100), default="Ciudadano")
    fecha_registro = db.Column(db.String(50))
    estado = db.Column(db.String(50), default='ESPERA')
    turno = db.Column(db.Integer)
    preferencial = db.Column(db.Boolean, default=False)


class HistorialAtencion(db.Model):
    __tablename__ = 'historial_atenciones'
    id = db.Column(db.Integer, primary_key=True)
    ventanilla = db.Column(db.String(100))
    turno = db.Column(db.Integer)
    fecha = db.Column(db.String(50))
    dni = db.Column(db.String(50))


# Intenta crear tablas en PostgreSQL sin tumbar la app si la BD está caída
postgres_disponible = False
try:
    with app.app_context():
        db.create_all()
    postgres_disponible = True
except Exception as e:
    print(f"PostgreSQL no disponible al iniciar: {e}")
    postgres_disponible = False


PERU_TZ = ZoneInfo("America/Lima")


def obtener_tiempo_peru():
    return datetime.now(PERU_TZ)


OPERADORES = {
    "Ventanilla 01": "Yajaira",
    "Ventanilla 02": "Sandra",
    "Ventanilla 03": "Jhoe"
}

estado_visual = {
    "Ventanilla 01": 0,
    "Ventanilla 02": 0,
    "Ventanilla 03": 0
}

llamados_actuales = {
    "Ventanilla 01": {"turno": 0, "intentos": 0},
    "Ventanilla 02": {"turno": 0, "intentos": 0},
    "Ventanilla 03": {"turno": 0, "intentos": 0}
}


# --- FUNCIONES DE ACCESO DUAL (POSTGRESQL PRINCIPAL + FIRESTORE RESPALDO) ---

def _espejar_ticket_firestore(data):
    if not fs_client:
        return
    try:
        doc_id = f"turno_{data['turno']}"
        fs_client.collection('tickets').document(doc_id).set(data, merge=True)
    except Exception as e:
        print(f"Error replicando ticket en Firestore: {e}")


def _espejar_historial_firestore(data):
    if not fs_client:
        return
    try:
        fs_client.collection('historial_atenciones').add(data)
    except Exception as e:
        print(f"Error replicando historial en Firestore: {e}")


def obtener_tickets_por_estado(estado):
    try:
        rows = Ticket.query.filter_by(estado=estado).order_by(Ticket.turno.asc()).all()
        return [{
            'id': r.id,
            'dni': r.dni,
            'nombre': r.nombre,
            'fecha_registro': r.fecha_registro,
            'estado': r.estado,
            'turno': r.turno,
            'preferencial': bool(r.preferencial)
        } for r in rows]
    except Exception as e:
        db.session.rollback()
        print(f"Lectura de tickets desde PostgreSQL falló ({estado}), usando Firestore: {e}")
        if not fs_client:
            return []
        docs = fs_client.collection('tickets').where('estado', '==', estado).stream()
        items = []
        for d in docs:
            item = d.to_dict() or {}
            item.setdefault('preferencial', False)
            items.append(item)
        items.sort(key=lambda x: x.get('turno', 0))
        return items


def obtener_historial_todos():
    try:
        rows = HistorialAtencion.query.order_by(HistorialAtencion.fecha.desc()).all()
        return [{
            'ventanilla': r.ventanilla,
            'turno': r.turno,
            'fecha': r.fecha,
            'dni': r.dni
        } for r in rows]
    except Exception as e:
        db.session.rollback()
        print(f"Lectura de historial desde PostgreSQL falló, usando Firestore: {e}")
        if not fs_client:
            return []
        docs = fs_client.collection('historial_atenciones').stream()
        items = [d.to_dict() or {} for d in docs]
        items.sort(key=lambda x: str(x.get('fecha', '')), reverse=True)
        return items


def crear_ticket_seguro(dni, preferencial):
    dni = dni.strip()
    if not dni:
        return False

    fecha_str = obtener_tiempo_peru().strftime("%d/%m/%Y %H:%M")

    # 1. Intentar en PostgreSQL
    try:
        existing = Ticket.query.filter_by(dni=dni, estado='ESPERA').first()
        if existing:
            return False

        max_t = db.session.query(db.func.max(Ticket.turno)).scalar() or 0
        nuevo_turno = max_t + 1

        nuevo_ticket = Ticket(
            dni=dni,
            nombre="Ciudadano",
            fecha_registro=fecha_str,
            estado='ESPERA',
            turno=nuevo_turno,
            preferencial=preferencial
        )
        db.session.add(nuevo_ticket)
        db.session.commit()

        _espejar_ticket_firestore({
            'dni': dni,
            'nombre': "Ciudadano",
            'fecha_registro': fecha_str,
            'estado': 'ESPERA',
            'turno': nuevo_turno,
            'preferencial': preferencial
        })
        return True
    except Exception as e:
        db.session.rollback()
        print(f"Registro en PostgreSQL falló, guardando en Firestore: {e}")

    # 2. Contingencia en Firestore si PostgreSQL no responde
    if not fs_client:
        return False

    try:
        activos = fs_client.collection('tickets').where('dni', '==', dni).where('estado', '==', 'ESPERA').limit(1).stream()
        if any(True for _ in activos):
            return False

        todos = fs_client.collection('tickets').stream()
        max_t = max([int((d.to_dict() or {}).get('turno', 0) or 0) for d in todos], default=0)
        nuevo_turno = max_t + 1

        data = {
            'dni': dni,
            'nombre': "Ciudadano",
            'fecha_registro': fecha_str,
            'estado': 'ESPERA',
            'turno': nuevo_turno,
            'preferencial': preferencial
        }
        fs_client.collection('tickets').document(f"turno_{nuevo_turno}").set(data)
        return True
    except Exception as e:
        print(f"Registro en Firestore también falló: {e}")
        return False


def marcar_ticket_y_registrar_historial(turno, dni, ventanilla, nuevo_estado='ATENDIDO'):
    fecha_hist = obtener_tiempo_peru().strftime("%Y-%m-%d %H:%M:%S")
    hist_data = {
        'ventanilla': ventanilla,
        'turno': turno,
        'fecha': fecha_hist,
        'dni': dni
    }

    try:
        t_obj = Ticket.query.filter_by(turno=turno, estado='ESPERA').first()
        if t_obj:
            t_obj.estado = nuevo_estado
        else:
            t_at = Ticket.query.filter_by(turno=turno, estado='ATENDIDO').first()
            if t_at:
                t_at.estado = nuevo_estado

        nuevo_historial = HistorialAtencion(
            ventanilla=ventanilla,
            turno=turno,
            fecha=fecha_hist,
            dni=dni
        )
        db.session.add(nuevo_historial)
        db.session.commit()

        _espejar_ticket_firestore({
            'turno': turno,
            'estado': nuevo_estado
        })
        _espejar_historial_firestore(hist_data)
    except Exception as e:
        db.session.rollback()
        print(f"Actualización en PostgreSQL falló, aplicando en Firestore: {e}")
        if fs_client:
            try:
                fs_client.collection('tickets').document(f"turno_{turno}").set({'estado': nuevo_estado}, merge=True)
                _espejar_historial_firestore(hist_data)
            except Exception as fe:
                print(f"Error en contingencia Firestore: {fe}")


# --- RUTAS ---

@app.route('/obtener_estado_colas')
def obtener_estado_colas():
    v_nombre = unquote(request.args.get('ventanilla', 'Ventanilla 02'))

    docs_espera = obtener_tickets_por_estado('ESPERA')
    cola_espera_dicts = [{
        'turno': t.get('turno'),
        'fecha_registro': t.get('fecha_registro'),
        'preferencial': t.get('preferencial', False)
    } for t in docs_espera]

    if v_nombre != "Ventanilla 03":
        cola_espera_dicts = [t for t in cola_espera_dicts if not t.get('preferencial', False)]

    cola_espera_dicts.sort(key=lambda x: x.get('turno', 0))

    docs_archivados = obtener_tickets_por_estado('ARCHIVADO')
    cola_archivados = [t.get('turno') for t in docs_archivados]

    turno_actual_activo = estado_visual.get(v_nombre, 0)

    return jsonify({
        "turno_actual": turno_actual_activo,
        "cola_espera": [{"turno": t.get('turno'), "hora": t.get('fecha_registro')} for t in cola_espera_dicts],
        "cola_archivados": cola_archivados
    })


@app.route('/actualizar_turno/<ventanilla>', methods=['GET', 'POST'])
def actualizar_turno(ventanilla):
    global estado_visual, llamados_actuales
    v_nombre = unquote(ventanilla)

    if v_nombre in estado_visual:
        tipo = request.args.get('tipo', 'normal')
        ticket_elegido = None

        todos_espera = obtener_tickets_por_estado('ESPERA')

        if v_nombre == "Ventanilla 03" and tipo == 'preferencial':
            pref_docs = [t for t in todos_espera if t.get('preferencial')]
            if pref_docs:
                ticket_elegido = pref_docs[0]

        if not ticket_elegido:
            if v_nombre == "Ventanilla 03":
                esp_docs = todos_espera
            else:
                esp_docs = [t for t in todos_espera if not t.get('preferencial')]

            if esp_docs:
                ticket_elegido = esp_docs[0]

        if not ticket_elegido:
            return jsonify({"status": "vacio"}), 200

        turno_real = ticket_elegido.get('turno')
        dni_ciudadano = ticket_elegido.get('dni')
        es_pref = bool(ticket_elegido.get('preferencial', False))

        marcar_ticket_y_registrar_historial(turno_real, dni_ciudadano, v_nombre, nuevo_estado='ATENDIDO')

        estado_visual[v_nombre] = turno_real
        llamados_actuales[v_nombre] = {"turno": turno_real, "intentos": 1}

        return jsonify({
            "status": "ok",
            "ventanilla": v_nombre,
            "turno": turno_real,
            "es_preferencial": es_pref
        })
    return jsonify({"status": "error"}), 400


@app.route('/estadisticas', methods=['GET'])
def estadisticas():
    filtro = request.args.get('filtro')
    fecha_personalizada = request.args.get('fecha')

    now_peru = obtener_tiempo_peru()
    hoy_str = now_peru.strftime("%Y-%m-%d")
    mes_str = now_peru.strftime("%Y-%m")

    historial_docs = obtener_historial_todos()
    conteo = {}

    for d in historial_docs:
        fecha_str = str(d.get('fecha') or '')
        vent = d.get('ventanilla')
        if not vent:
            continue

        solo_fecha = fecha_str.split(" ")[0] if " " in fecha_str else fecha_str

        incluir = True
        if fecha_personalizada:
            if solo_fecha != fecha_personalizada:
                incluir = False
        else:
            if filtro == 'dia':
                if solo_fecha != hoy_str:
                    incluir = False
            elif filtro == 'mes':
                if not fecha_str.startswith(mes_str):
                    incluir = False

        if incluir:
            conteo[vent] = conteo.get(vent, 0) + 1

    return jsonify([{"ventanilla": v, "colaborador": OPERADORES.get(v), "total": t} for v, t in conteo.items()])


@app.route('/historial', methods=['GET'])
def historial():
    try:
        fecha_filtro = request.args.get('fecha')
        registros = obtener_historial_todos()
        if fecha_filtro:
            registros = [r for r in registros if str(r.get('fecha', '')).split(" ")[0] == fecha_filtro]

        return render_template('historial.html', registros=registros, fecha_filtro=fecha_filtro or "")
    except Exception:
        return render_template('historial.html', registros=[], fecha_filtro="")


@app.route('/obtener_todos_los_turnos')
def obtener_todos_los_turnos():
    global estado_visual, timestamps_visual
    if 'timestamps_visual' not in globals():
        timestamps_visual = {"Ventanilla 01": 0, "Ventanilla 02": 0, "Ventanilla 03": 0}

    resultado = {}
    for v, t in estado_visual.items():
        resultado[v] = {
            "turno": t,
            "timestamp": timestamps_visual.get(v, 0)
        }
    return jsonify(resultado)


@app.route('/resetear_turnos', methods=['POST'])
def resetear_turnos():
    global estado_visual, llamados_actuales
    estado_visual = {"Ventanilla 01": 0, "Ventanilla 02": 0, "Ventanilla 03": 0}
    llamados_actuales = {
        "Ventanilla 01": {"turno": 0, "intentos": 0},
        "Ventanilla 02": {"turno": 0, "intentos": 0},
        "Ventanilla 03": {"turno": 0, "intentos": 0}
    }
    return jsonify({"status": "reseteado"})


@app.route('/', methods=['GET', 'POST'])
def index():
    if request.method == 'POST':
        dni = request.form.get('dni', '').strip()
        preferencial = True if request.form.get('preferencial') == 'on' else False
        if dni:
            crear_ticket_seguro(dni, preferencial)
        return redirect('/')

    tickets = obtener_tickets_por_estado('ESPERA')
    return render_template('index.html', tickets=tickets)


@app.route('/registro', methods=['GET', 'POST'])
def registro():
    if request.method == 'POST':
        dni = request.form.get('dni', '').strip()
        preferencial = True if request.form.get('preferencial') == 'on' else False
        if dni:
            crear_ticket_seguro(dni, preferencial)
        return redirect('/registro?exito=1')

    mensaje = "¡Turno generado con éxito!" if request.args.get('exito') else None
    return render_template('registro.html', mensaje=mensaje)


@app.route('/control')
def control_general():
    return render_template('control.html', operador='Sandra')


@app.route('/control/sandra')
def control_sandra():
    return render_template('control.html', operador='Sandra')


@app.route('/control/yajaira')
def control_yajaira():
    return render_template('control.html', operador='Yajaira')


@app.route('/control/jhoe')
def control_jhoe():
    return render_template('control.html', operador='Jhoe')


@app.route('/repetir_turno/<ventanilla>', methods=['POST'])
def repetir_turno(ventanilla):
    global estado_visual, timestamps_visual, llamados_actuales
    v_nombre = unquote(ventanilla)

    if v_nombre in estado_visual and estado_visual[v_nombre] > 0:
        turno_actual = estado_visual[v_nombre]

        if v_nombre not in llamados_actuales or llamados_actuales[v_nombre]["turno"] != turno_actual:
            llamados_actuales[v_nombre] = {"turno": turno_actual, "intentos": 1}

        llamados_actuales[v_nombre]["intentos"] += 1
        intentos = llamados_actuales[v_nombre]["intentos"]

        archivado = False
        if intentos > 3:
            try:
                t_docs = Ticket.query.filter_by(estado='ATENDIDO', turno=turno_actual).all()
                for t_doc in t_docs:
                    t_doc.estado = 'ARCHIVADO'
                db.session.commit()
            except Exception:
                db.session.rollback()

            if fs_client:
                try:
                    fs_client.collection('tickets').document(f"turno_{turno_actual}").set({'estado': 'ARCHIVADO'}, merge=True)
                except Exception:
                    pass

            archivado = True

            todos_espera = obtener_tickets_por_estado('ESPERA')
            if v_nombre == "Ventanilla 03":
                esp_docs = todos_espera
            else:
                esp_docs = [t for t in todos_espera if not t.get('preferencial')]

            if esp_docs:
                siguiente = esp_docs[0]
                sig_turno = siguiente.get('turno')
                sig_dni = siguiente.get('dni')

                marcar_ticket_y_registrar_historial(sig_turno, sig_dni, v_nombre, nuevo_estado='ATENDIDO')
                estado_visual[v_nombre] = sig_turno
                llamados_actuales[v_nombre] = {"turno": sig_turno, "intentos": 1}
            else:
                estado_visual[v_nombre] = 0
                llamados_actuales[v_nombre] = {"turno": 0, "intentos": 0}

        if 'timestamps_visual' not in globals():
            timestamps_visual = {"Ventanilla 01": 0, "Ventanilla 02": 0, "Ventanilla 03": 0}
        timestamps_visual[v_nombre] = obtener_tiempo_peru().timestamp()

        return jsonify({
            "status": "ok",
            "ventanilla": v_nombre,
            "turno": estado_visual[v_nombre],
            "archivado": archivado
        })

    return jsonify({"status": "error", "mensaje": "No hay turno activo"}), 400


@app.route('/pantalla')
def pantalla():
    return render_template('pantalla.html')


@app.route('/historial_semanal', methods=['GET'])
def historial_semanal():
    try:
        registros = obtener_historial_todos()
        return render_template('historial_semanal.html', registros=registros)
    except Exception:
        return render_template('historial_semanal.html', registros=[])


@app.route('/limpiar_base_datos_secreto')
def limpiar_db():
    global estado_visual, llamados_actuales
    try:
        estado_visual = {"Ventanilla 01": 0, "Ventanilla 02": 0, "Ventanilla 03": 0}
        llamados_actuales = {
            "Ventanilla 01": {"turno": 0, "intentos": 0},
            "Ventanilla 02": {"turno": 0, "intentos": 0},
            "Ventanilla 03": {"turno": 0, "intentos": 0}
        }
        Ticket.query.delete()
        db.session.commit()
        return "¡Contadores en 0 y tickets reiniciados en PostgreSQL! El historial de atenciones se mantiene intacto."
    except Exception as e:
        db.session.rollback()
        return f"Error al limpiar PostgreSQL: {e}"


@app.route('/descargar_sql', methods=['GET'])
def descargar_sql():
    try:
        sql_lines = [
            "-- --------------------------------------------------------",
            "-- Respaldo directo desde la aplicación (PostgreSQL)",
            "-- --------------------------------------------------------\n"
        ]

        tickets = Ticket.query.all()
        sql_lines.append("DROP TABLE IF EXISTS tickets;")
        sql_lines.append("CREATE TABLE tickets (")
        sql_lines.append("    id SERIAL PRIMARY KEY,")
        sql_lines.append("    dni VARCHAR(50),")
        sql_lines.append("    nombre VARCHAR(100),")
        sql_lines.append("    fecha_registro VARCHAR(50),")
        sql_lines.append("    estado VARCHAR(50),")
        sql_lines.append("    turno INTEGER,")
        sql_lines.append("    preferencial BOOLEAN")
        sql_lines.append(");\n")

        for t in tickets:
            preferencial = 'TRUE' if t.preferencial else 'FALSE'
            sql_lines.append(
                f"INSERT INTO tickets (dni, nombre, fecha_registro, estado, turno, preferencial) "
                f"VALUES ('{t.dni}', '{t.nombre}', '{t.fecha_registro}', '{t.estado}', {t.turno}, {preferencial});"
            )

        sql_lines.append("\n")
        historiales = HistorialAtencion.query.all()
        sql_lines.append("DROP TABLE IF EXISTS historial_atenciones;")
        sql_lines.append("CREATE TABLE historial_atenciones (")
        sql_lines.append("    id SERIAL PRIMARY KEY,")
        sql_lines.append("    ventanilla VARCHAR(100),")
        sql_lines.append("    turno INTEGER,")
        sql_lines.append("    fecha VARCHAR(50),")
        sql_lines.append("    dni VARCHAR(50)")
        sql_lines.append(");\n")

        for h in historiales:
            sql_lines.append(
                f"INSERT INTO historial_atenciones (ventanilla, turno, fecha, dni) "
                f"VALUES ('{h.ventanilla}', {h.turno}, '{h.fecha}', '{h.dni}');"
            )

        contenido_sql = "\n".join(sql_lines)
        return Response(
            contenido_sql,
            mimetype="text/sql",
            headers={"Content-disposition": "attachment; filename=respaldo_turnos_postgres.sql"}
        )
    except Exception as e:
        return f"Error al generar el respaldo SQL: {e}", 500


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=port)
