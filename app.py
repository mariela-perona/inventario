from flask import Flask, render_template, request, jsonify, send_file, session, redirect, url_for
from flask_socketio import SocketIO, emit
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
import sqlite3, os, csv, io, re
from datetime import datetime

app = Flask(__name__)
app.config['SECRET_KEY'] = 'naka-inventario-2026-secret'
CORS(app)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='eventlet')
DB_PATH = os.path.join(os.path.dirname(__file__), 'inventario.db')

ROLES = {
    'admin':      ['dashboard','recepcion','ocs','stock','egreso','historial','sesiones','proveedores','usuarios'],
    'supervisor': ['dashboard','recepcion','ocs','stock','egreso','historial','sesiones','proveedores'],
    'operario':   ['dashboard','recepcion','stock'],
}
ROL_LABELS = {'admin': 'Admin', 'supervisor': 'Supervisor', 'operario': 'Picker'}


# ══════════════════════════════════════════════════════════════
# DB
# ══════════════════════════════════════════════════════════════

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS usuarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                nombre TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                rol TEXT NOT NULL DEFAULT 'operario'
                    CHECK(rol IN ('admin','supervisor','operario')),
                activo INTEGER DEFAULT 1,
                creado_en TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ultimo_acceso TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS productos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                codigo TEXT UNIQUE NOT NULL,
                nombre TEXT NOT NULL,
                categoria TEXT,
                unidad TEXT DEFAULT 'unidad',
                stock_minimo INTEGER DEFAULT 0,
                creado_en TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS proveedores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nombre TEXT NOT NULL,
                contacto TEXT,
                creado_en TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS ordenes_compra (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                numero TEXT NOT NULL,
                proveedor_id INTEGER,
                fecha_emision TEXT,
                fecha_estimada_llegada TEXT,
                estado TEXT DEFAULT 'pendiente'
                    CHECK(estado IN ('pendiente','en_recepcion','completada','parcial','cancelada')),
                moneda TEXT DEFAULT 'USD',
                total REAL DEFAULT 0,
                notas TEXT,
                creado_por TEXT,
                creado_en TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (proveedor_id) REFERENCES proveedores(id)
            );
            CREATE TABLE IF NOT EXISTS items_oc (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                oc_id INTEGER NOT NULL,
                producto_id INTEGER NOT NULL,
                cantidad_pedida INTEGER NOT NULL DEFAULT 0,
                precio_unitario REAL DEFAULT 0,
                FOREIGN KEY (oc_id) REFERENCES ordenes_compra(id),
                FOREIGN KEY (producto_id) REFERENCES productos(id),
                UNIQUE(oc_id, producto_id)
            );
            CREATE TABLE IF NOT EXISTS sesiones_recepcion (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                oc_id INTEGER,
                nombre TEXT,
                proveedor_id INTEGER,
                numero_remito TEXT,
                usuario TEXT NOT NULL,
                estado TEXT DEFAULT 'abierta' CHECK(estado IN ('abierta','cerrada')),
                fecha_inicio TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                fecha_cierre TIMESTAMP,
                notas TEXT,
                FOREIGN KEY (oc_id) REFERENCES ordenes_compra(id),
                FOREIGN KEY (proveedor_id) REFERENCES proveedores(id)
            );
            CREATE TABLE IF NOT EXISTS items_sesion (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sesion_id INTEGER NOT NULL,
                producto_id INTEGER NOT NULL,
                cantidad_esperada INTEGER DEFAULT 0,
                cantidad_recibida INTEGER DEFAULT 0,
                usuario_confirmo TEXT,
                fecha_confirmacion TIMESTAMP,
                FOREIGN KEY (sesion_id) REFERENCES sesiones_recepcion(id),
                FOREIGN KEY (producto_id) REFERENCES productos(id),
                UNIQUE(sesion_id, producto_id)
            );
            CREATE TABLE IF NOT EXISTS movimientos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tipo TEXT NOT NULL CHECK(tipo IN ('ingreso','egreso','ajuste')),
                producto_id INTEGER NOT NULL,
                cantidad INTEGER NOT NULL,
                proveedor_id INTEGER,
                numero_remito TEXT,
                lote TEXT,
                notas TEXT,
                usuario TEXT,
                sesion_id INTEGER,
                fecha TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (producto_id) REFERENCES productos(id),
                FOREIGN KEY (proveedor_id) REFERENCES proveedores(id)
            );
        ''')
        # Migraciones seguras
        for ddl in [
            'ALTER TABLE movimientos ADD COLUMN sesion_id INTEGER',
            'ALTER TABLE sesiones_recepcion ADD COLUMN oc_id INTEGER',
            'ALTER TABLE ordenes_compra ADD COLUMN creado_por TEXT',
            'ALTER TABLE items_sesion ADD COLUMN motivo_faltante TEXT',
            "ALTER TABLE productos ADD COLUMN tipo TEXT CHECK(tipo IN ('nuevo','repo'))",
        ]:
            try: conn.execute(ddl); conn.commit()
            except: pass

        # Usuario admin por defecto si no existe ninguno
        existe = conn.execute('SELECT COUNT(*) FROM usuarios').fetchone()[0]
        if not existe:
            conn.execute(
                "INSERT INTO usuarios (username, nombre, password_hash, rol) VALUES (?,?,?,?)",
                ('admin', 'Administrador', generate_password_hash('naka2026'), 'admin')
            )
            conn.commit()
            print("  Usuario admin creado: admin / naka2026")


def get_stock_actual():
    with get_db() as conn:
        rows = conn.execute('''
            SELECT p.id, p.codigo, p.nombre, p.categoria, p.unidad, p.stock_minimo, p.tipo,
                   COALESCE(SUM(CASE WHEN m.tipo='ingreso' THEN m.cantidad
                                    WHEN m.tipo='egreso'  THEN -m.cantidad
                                    WHEN m.tipo='ajuste'  THEN m.cantidad
                                    ELSE 0 END), 0) AS stock_actual
            FROM productos p
            LEFT JOIN movimientos m ON p.id = m.producto_id
            GROUP BY p.id ORDER BY p.nombre
        ''').fetchall()
        return [dict(r) for r in rows]


# ══════════════════════════════════════════════════════════════
# AUTH
# ══════════════════════════════════════════════════════════════

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            if request.is_json:
                return jsonify({'error': 'No autenticado'}), 401
            return redirect(url_for('login_page'))
        return f(*args, **kwargs)
    return decorated


def role_required(*roles):
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if 'user_id' not in session:
                return jsonify({'error': 'No autenticado'}), 401
            if session.get('rol') not in roles:
                return jsonify({'error': 'Sin permisos'}), 403
            return f(*args, **kwargs)
        return decorated
    return decorator


@app.route('/login', methods=['GET'])
def login_page():
    if 'user_id' in session:
        return redirect(url_for('index'))
    return render_template('login.html')


@app.route('/api/auth/login', methods=['POST'])
def api_login():
    data = request.json
    username = (data.get('username') or '').strip().lower()
    password = data.get('password') or ''
    with get_db() as conn:
        user = conn.execute(
            'SELECT * FROM usuarios WHERE username=? AND activo=1', (username,)
        ).fetchone()
    if not user or not check_password_hash(user['password_hash'], password):
        return jsonify({'ok': False, 'error': 'Usuario o contraseña incorrectos'}), 401
    with get_db() as conn:
        conn.execute('UPDATE usuarios SET ultimo_acceso=CURRENT_TIMESTAMP WHERE id=?', (user['id'],))
        conn.commit()
    session.permanent = True
    session['user_id'] = user['id']
    session['username'] = user['username']
    session['nombre'] = user['nombre']
    session['rol'] = user['rol']
    return jsonify({'ok': True, 'nombre': user['nombre'], 'rol': user['rol'],
                    'permisos': ROLES.get(user['rol'], [])})


@app.route('/api/auth/logout', methods=['POST'])
def api_logout():
    session.clear()
    return jsonify({'ok': True})


@app.route('/api/auth/me')
def api_me():
    if 'user_id' not in session:
        return jsonify(None), 401
    return jsonify({
        'id': session['user_id'], 'username': session['username'],
        'nombre': session['nombre'], 'rol': session['rol'],
        'permisos': ROLES.get(session['rol'], [])
    })


# ══════════════════════════════════════════════════════════════
# USUARIOS (solo admin)
# ══════════════════════════════════════════════════════════════

@app.route('/api/usuarios', methods=['GET', 'POST'])
@login_required
@role_required('admin')
def api_usuarios():
    if request.method == 'GET':
        with get_db() as conn:
            rows = conn.execute(
                'SELECT id, username, nombre, rol, activo, creado_en, ultimo_acceso FROM usuarios ORDER BY nombre'
            ).fetchall()
        return jsonify([dict(r) for r in rows])
    data = request.json
    username = (data.get('username') or '').strip().lower()
    if not username or not data.get('password') or not data.get('nombre'):
        return jsonify({'ok': False, 'error': 'Faltan campos obligatorios'}), 400
    with get_db() as conn:
        try:
            conn.execute(
                'INSERT INTO usuarios (username, nombre, password_hash, rol) VALUES (?,?,?,?)',
                (username, data['nombre'], generate_password_hash(data['password']),
                 data.get('rol', 'operario'))
            )
            conn.commit()
        except Exception as e:
            return jsonify({'ok': False, 'error': 'El usuario ya existe'}), 400
    return jsonify({'ok': True})


@app.route('/api/usuarios/<int:uid>', methods=['PUT', 'DELETE'])
@login_required
@role_required('admin')
def api_usuario(uid):
    if uid == session['user_id'] and request.method == 'DELETE':
        return jsonify({'ok': False, 'error': 'No podés eliminar tu propio usuario'}), 400
    if request.method == 'DELETE':
        with get_db() as conn:
            conn.execute('UPDATE usuarios SET activo=0 WHERE id=?', (uid,))
            conn.commit()
        return jsonify({'ok': True})
    data = request.json
    with get_db() as conn:
        if data.get('password'):
            conn.execute(
                'UPDATE usuarios SET nombre=?, rol=?, activo=?, password_hash=? WHERE id=?',
                (data['nombre'], data['rol'], data.get('activo', 1),
                 generate_password_hash(data['password']), uid)
            )
        else:
            conn.execute(
                'UPDATE usuarios SET nombre=?, rol=?, activo=? WHERE id=?',
                (data['nombre'], data['rol'], data.get('activo', 1), uid)
            )
        conn.commit()
    return jsonify({'ok': True})


@app.route('/api/usuarios/<int:uid>/reset_password', methods=['POST'])
@login_required
@role_required('admin')
def reset_password(uid):
    data = request.json
    nueva = data.get('password', '')
    if len(nueva) < 4:
        return jsonify({'ok': False, 'error': 'La contraseña debe tener al menos 4 caracteres'}), 400
    with get_db() as conn:
        conn.execute('UPDATE usuarios SET password_hash=? WHERE id=?',
                     (generate_password_hash(nueva), uid))
        conn.commit()
    return jsonify({'ok': True})


@app.route('/api/auth/cambiar_password', methods=['POST'])
@login_required
def cambiar_password():
    data = request.json
    with get_db() as conn:
        user = conn.execute('SELECT * FROM usuarios WHERE id=?', (session['user_id'],)).fetchone()
    if not check_password_hash(user['password_hash'], data.get('actual', '')):
        return jsonify({'ok': False, 'error': 'Contraseña actual incorrecta'}), 400
    nueva = data.get('nueva', '')
    if len(nueva) < 4:
        return jsonify({'ok': False, 'error': 'Mínimo 4 caracteres'}), 400
    with get_db() as conn:
        conn.execute('UPDATE usuarios SET password_hash=? WHERE id=?',
                     (generate_password_hash(nueva), session['user_id']))
        conn.commit()
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════
# MAIN APP
# ══════════════════════════════════════════════════════════════

@app.route('/')
@login_required
def index():
    from flask import make_response
    resp = make_response(render_template('index.html'))
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp


@app.route('/api/faltantes')
@login_required
def api_faltantes():
    """Productos faltantes agrupados por OC (sesiones abiertas o cerradas con items sin recibir)."""
    with get_db() as conn:
        rows = conn.execute('''
            SELECT
                oc.id AS oc_id, oc.numero AS oc_numero,
                pr.nombre AS proveedor_nombre,
                s.id AS sesion_id, s.estado AS sesion_estado,
                p.id AS producto_id, p.codigo AS producto_codigo, p.nombre AS producto_nombre,
                i.cantidad_esperada, i.cantidad_recibida,
                (i.cantidad_esperada - i.cantidad_recibida) AS faltante,
                i.motivo_faltante
            FROM items_sesion i
            JOIN sesiones_recepcion s ON i.sesion_id = s.id
            JOIN ordenes_compra oc ON s.oc_id = oc.id
            JOIN productos p ON i.producto_id = p.id
            LEFT JOIN proveedores pr ON oc.proveedor_id = pr.id
            WHERE i.cantidad_esperada > 0
              AND i.cantidad_recibida < i.cantidad_esperada
              AND i.motivo_faltante IS NOT NULL
            ORDER BY oc.id, p.nombre
        ''').fetchall()
    # Agrupar por OC
    from collections import OrderedDict
    grupos = OrderedDict()
    for r in rows:
        oc_id = r['oc_id']
        if oc_id not in grupos:
            grupos[oc_id] = {
                'oc_id': oc_id, 'oc_numero': r['oc_numero'],
                'proveedor_nombre': r['proveedor_nombre'],
                'sesion_id': r['sesion_id'], 'sesion_estado': r['sesion_estado'],
                'items': []
            }
        grupos[oc_id]['items'].append({
            'producto_id': r['producto_id'],
            'producto_codigo': r['producto_codigo'],
            'producto_nombre': r['producto_nombre'],
            'cantidad_esperada': r['cantidad_esperada'],
            'cantidad_recibida': r['cantidad_recibida'],
            'faltante': r['faltante']
        })
    return jsonify(list(grupos.values()))


@app.route('/api/dashboard')
@login_required
def api_dashboard():
    with get_db() as conn:
        stock = get_stock_actual()
        total_productos = len(stock)
        total_unidades  = sum(p['stock_actual'] for p in stock)
        sin_stock       = sum(1 for p in stock if p['stock_actual'] <= 0)
        bajo_minimo     = sum(1 for p in stock if 0 < p['stock_actual'] <= p['stock_minimo'] and p['stock_minimo'] > 0)
        proximas = conn.execute('''
            SELECT oc.*, pr.nombre AS proveedor_nombre,
                   COUNT(i.id) AS total_items,
                   SUM(i.cantidad_pedida) AS total_unidades_oc,
                   julianday(oc.fecha_estimada_llegada) - julianday('now') AS dias_restantes
            FROM ordenes_compra oc
            LEFT JOIN proveedores pr ON oc.proveedor_id = pr.id
            LEFT JOIN items_oc i ON oc.id = i.oc_id
            WHERE oc.estado IN ('pendiente','en_recepcion')
            GROUP BY oc.id ORDER BY oc.fecha_estimada_llegada ASC
        ''').fetchall()
        sesiones_abiertas = conn.execute('''
            SELECT s.*, pr.nombre AS proveedor_nombre, oc.numero AS oc_numero,
                   COUNT(DISTINCT CASE WHEN its.cantidad_recibida>0 THEN its.producto_id END) AS items_con_recepcion,
                   SUM(its.cantidad_recibida) AS unidades_recibidas,
                   (SELECT COUNT(*) FROM items_oc WHERE oc_id=s.oc_id) AS items_oc_total,
                   (SELECT SUM(cantidad_pedida) FROM items_oc WHERE oc_id=s.oc_id) AS unidades_oc_total
            FROM sesiones_recepcion s
            LEFT JOIN proveedores pr ON s.proveedor_id = pr.id
            LEFT JOIN ordenes_compra oc ON s.oc_id = oc.id
            LEFT JOIN items_sesion its ON s.id = its.sesion_id
            WHERE s.estado='abierta'
            GROUP BY s.id ORDER BY s.fecha_inicio DESC
        ''').fetchall()
        ultimos_mov = conn.execute('''
            SELECT m.fecha, m.tipo, p.nombre AS producto, m.cantidad, m.usuario
            FROM movimientos m JOIN productos p ON m.producto_id=p.id
            ORDER BY m.fecha DESC LIMIT 8
        ''').fetchall()
    return jsonify({
        'kpis': {'total_productos': total_productos, 'total_unidades': total_unidades,
                 'sin_stock': sin_stock, 'bajo_minimo': bajo_minimo,
                 'ocs_pendientes': sum(1 for p in proximas if dict(p)['estado']=='pendiente'),
                 'ocs_en_recepcion': sum(1 for p in proximas if dict(p)['estado']=='en_recepcion')},
        'proximas': [dict(r) for r in proximas],
        'sesiones_abiertas': [dict(r) for r in sesiones_abiertas],
        'ultimos_movimientos': [dict(r) for r in ultimos_mov],
    })


# ══════════════════════════════════════════════════════════════
# ÓRDENES DE COMPRA + IMPORTADOR XLS
# ══════════════════════════════════════════════════════════════

@app.route('/api/oc', methods=['GET', 'POST'])
@login_required
def api_oc():
    if request.method == 'GET':
        with get_db() as conn:
            rows = conn.execute('''
                SELECT oc.*, pr.nombre AS proveedor_nombre,
                       COUNT(i.id) AS total_items,
                       SUM(i.cantidad_pedida) AS total_unidades,
                       SUM(CASE WHEN p.tipo='nuevo' THEN 1 ELSE 0 END) AS count_nuevo,
                       SUM(CASE WHEN p.tipo='repo'  THEN 1 ELSE 0 END) AS count_repo
                FROM ordenes_compra oc
                LEFT JOIN proveedores pr ON oc.proveedor_id=pr.id
                LEFT JOIN items_oc i ON oc.id=i.oc_id
                LEFT JOIN productos p ON i.producto_id=p.id
                GROUP BY oc.id ORDER BY oc.creado_en DESC
            ''').fetchall()
        return jsonify([dict(r) for r in rows])
    if session.get('rol') not in ('admin', 'supervisor'):
        return jsonify({'error': 'Sin permisos'}), 403
    data = request.json
    with get_db() as conn:
        cur = conn.execute(
            '''INSERT INTO ordenes_compra
               (numero,proveedor_id,fecha_emision,fecha_estimada_llegada,estado,moneda,total,notas,creado_por)
               VALUES (?,?,?,?,?,?,?,?,?)''',
            (data['numero'], data.get('proveedor_id'), data.get('fecha_emision'),
             data.get('fecha_estimada_llegada'), data.get('estado','pendiente'),
             data.get('moneda','USD'), data.get('total',0), data.get('notas',''),
             session.get('nombre'))
        )
        oc_id = cur.lastrowid; conn.commit()
    socketio.emit('oc_actualizada', {})
    return jsonify({'ok': True, 'id': oc_id})


def _cell_str(val):
    """Convierte valor de celda a string limpio (sin .0 en enteros)."""
    if val is None: return ''
    if isinstance(val, float):
        return str(int(val)) if val == int(val) else str(val)
    return str(val).strip()

def _leer_filas_excel(contenido_bytes, nombre_archivo):
    """Devuelve lista de filas (cada fila = lista de strings). Soporta .xls, .xlsx, .csv."""
    nombre = nombre_archivo.lower()
    if nombre.endswith('.xlsx'):
        import openpyxl, io
        wb = openpyxl.load_workbook(io.BytesIO(contenido_bytes), data_only=True)
        ws = wb.active
        return [[_cell_str(cell.value) for cell in row] for row in ws.iter_rows()]
    elif nombre.endswith('.xls'):
        import xlrd
        wb = xlrd.open_workbook(file_contents=contenido_bytes)
        sheet = wb.sheets()[0]
        return [[_cell_str(sheet.cell_value(r, c)) for c in range(sheet.ncols)]
                for r in range(sheet.nrows)]
    elif nombre.endswith('.csv'):
        import csv, io
        text = contenido_bytes.decode('utf-8-sig', errors='replace')
        return [row for row in csv.reader(io.StringIO(text))]
    else:
        raise ValueError('Formato no soportado. Usá .xlsx, .xls o .csv')


@app.route('/api/oc/previsualizar_xls', methods=['POST'])
@login_required
def previsualizar_xls():
    """Lee encabezado del archivo de Flexxus y devuelve datos sin crear nada."""
    f = request.files.get('archivo')
    if not f: return jsonify({'ok': False, 'error': 'Sin archivo'}), 400
    try:
        filas = _leer_filas_excel(f.read(), f.filename)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400

    numero_oc = ''; proveedor = ''; fecha_emision = ''; moneda = ''; total_oc = 0.0
    for vals in filas[:20]:
        if not vals: continue
        if not numero_oc:
            for v in vals:
                if re.match(r'^0+\d+$', v.replace('-','')):
                    numero_oc = 'OC-' + v.lstrip('0'); break
        if any('R. Social' in v for v in vals):
            idx = next((i for i,v in enumerate(vals) if 'R. Social' in v), -1)
            if idx >= 0 and idx+1 < len(vals): proveedor = vals[idx+1]
        if any('Fecha:' in v for v in vals):
            idx = next((i for i,v in enumerate(vals) if 'Fecha:' in v), -1)
            if idx >= 0 and idx+1 < len(vals) and vals[idx+1]: fecha_emision = vals[idx+1]
        if 'Moneda:' in ' '.join(vals):
            idx = next((i for i,v in enumerate(vals) if 'Moneda:' in v), -1)
            if idx >= 0 and idx+2 < len(vals) and vals[idx+2]: moneda = vals[idx+2]
        for v in vals:
            v_c = v.replace('.','').replace(',','.').strip()
            if re.match(r'^\d{4,}\.\d{2}$', v_c):
                try:
                    t = float(v_c)
                    if t > total_oc: total_oc = t
                except: pass

    codigos_oc = []
    for vals in filas:
        if not vals: continue
        codigo = vals[0] if vals else ''
        if re.match(r'^[A-Z0-9]{4,}', codigo):
            try:
                cant_str = vals[8] if len(vals) > 8 else ''
                cant = float(cant_str.replace(',','.')) if cant_str else 0
                if cant > 0: codigos_oc.append(codigo)
            except: pass

    return jsonify({'ok': True, 'numero_oc': numero_oc, 'proveedor': proveedor,
                    'fecha_emision': fecha_emision, 'moneda': moneda or 'EURO NAKA',
                    'total': total_oc, 'total_productos': len(codigos_oc), 'codigos': codigos_oc})


@app.route('/api/oc/importar_xls', methods=['POST'])
@login_required
def importar_oc_xls():
    if session.get('rol') not in ('admin', 'supervisor'):
        return jsonify({'error': 'Sin permisos'}), 403
    if 'archivo' not in request.files:
        return jsonify({'ok': False, 'error': 'No se recibió archivo'}), 400

    archivo = request.files['archivo']
    nombre_archivo = archivo.filename.lower()
    if not (nombre_archivo.endswith('.xls') or nombre_archivo.endswith('.xlsx')):
        return jsonify({'ok': False, 'error': 'Solo se aceptan archivos .xls o .xlsx'}), 400

    datos = request.form
    fecha_llegada  = datos.get('fecha_estimada_llegada', '')
    numero_manual  = datos.get('numero_oc', '').strip()
    moneda_manual  = datos.get('moneda', 'EURO NAKA')

    try:
        filas = _leer_filas_excel(archivo.read(), archivo.filename)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'No se pudo leer el archivo: {str(e)}'}), 400

    # ── Extraer datos del encabezado (formato Flexxus) ──
    numero_oc = numero_manual
    proveedor_nombre = ''
    fecha_emision_str = ''
    moneda = moneda_manual
    total_oc = 0.0
    notas_oc = ''

    for vals in filas[:20]:
        if not vals: continue
        texto = ' '.join(vals)

        if not numero_oc:
            for v in vals:
                if re.match(r'^0+\d+$', v.replace('-','')):
                    numero_oc = 'OC-' + v.lstrip('0') or 'OC-' + v
                    break

        if any('R. Social' in v for v in vals):
            idx = next((i for i,v in enumerate(vals) if 'R. Social' in v), -1)
            if idx >= 0 and idx+1 < len(vals):
                proveedor_nombre = vals[idx+1].strip()

        if any('Fecha:' in v for v in vals):
            idx = next((i for i,v in enumerate(vals) if 'Fecha:' in v), -1)
            if idx >= 0 and idx+1 < len(vals) and vals[idx+1]:
                fecha_emision_str = vals[idx+1].strip()

        if 'Moneda:' in texto:
            idx = next((i for i,v in enumerate(vals) if 'Moneda:' in v), -1)
            if idx >= 0 and idx+2 < len(vals) and vals[idx+2]:
                moneda = vals[idx+2].strip() or moneda

        if 'O/C generada' in texto:
            notas_oc = texto[:200]

        for v in vals:
            v_clean = v.replace('.','').replace(',','.').strip()
            if re.match(r'^\d{4,}\.\d{2}$', v_clean):
                try:
                    t = float(v_clean)
                    if t > total_oc: total_oc = t
                except: pass

    if not numero_oc:
        numero_oc = f'OC-IMP-{datetime.now().strftime("%Y%m%d%H%M%S")}'

    # ── Detectar columnas automáticamente ──
    col_cod, col_nom, col_cant, col_precio = 0, 1, None, None
    KW_COD  = {'codigo','code','cod','sku','art','articulo','barcode','ean'}
    KW_NOM  = {'nombre','descripcion','producto','name','desc','detalle'}
    KW_CANT = {'cantidad','cant','qty','quantity','unidades','pedido','solicitado'}
    KW_PRC  = {'precio','price','unit','unitario','costo'}
    for vals in filas[:15]:
        row_lower = [v.lower().strip() for v in vals]
        for i, v in enumerate(row_lower):
            if v in KW_COD:   col_cod   = i
            if v in KW_NOM:   col_nom   = i
            if v in KW_CANT:  col_cant  = i
            if v in KW_PRC:   col_precio= i
        if col_cant is not None: break  # encontramos encabezado

    # ── Extraer líneas de productos ──
    productos_xls = []
    for vals in filas:
        if not vals or len(vals) <= max(col_cod, col_nom if col_nom else 0): continue
        codigo   = vals[col_cod] if col_cod < len(vals) else ''
        desc     = vals[col_nom] if col_nom is not None and col_nom < len(vals) else ''
        # Si no detectamos col_cant, buscar primer valor numérico >0 en la fila
        if col_cant is not None and col_cant < len(vals):
            cant_str = vals[col_cant]
        else:
            cant_str = next((v for v in vals[2:] if re.match(r'^\d+([.,]\d+)?$', v.strip()) and float(v.replace(',','.'))>0), '')
        # Precio
        if col_precio is not None and col_precio < len(vals):
            precio_str = vals[col_precio]
        else:
            # intentar cols 9 y 10 como fallback Flexxus
            p9  = vals[9].replace(',','.')  if len(vals) > 9  else '0'
            p10 = vals[10].replace(',','.') if len(vals) > 10 else '0'
            precio_str = p9 if p9 != '0' else p10

        if not re.match(r'^[A-Z0-9\-]{3,}$', codigo.upper()) or not desc: continue
        try: cant = float(cant_str.replace(',','.')) if cant_str else 0
        except: cant = 0
        if cant <= 0: continue
        try: precio = float(precio_str.replace(',','.'))
        except: precio = 0.0
        productos_xls.append({'codigo': codigo, 'nombre': desc,
                              'cantidad': int(cant), 'precio': round(precio, 4)})

    if not productos_xls:
        return jsonify({'ok': False, 'error': 'No se encontraron productos en el archivo. Verificá que el Excel tenga columnas de código, nombre y cantidad.'}), 400

    # ── Buscar o crear proveedor ──
    with get_db() as conn:
        prov_id = None
        if proveedor_nombre:
            prov = conn.execute(
                'SELECT id FROM proveedores WHERE nombre LIKE ?',
                (f'%{proveedor_nombre[:20]}%',)
            ).fetchone()
            if prov:
                prov_id = prov['id']
            else:
                cur = conn.execute('INSERT INTO proveedores (nombre) VALUES (?)', (proveedor_nombre,))
                prov_id = cur.lastrowid
                conn.commit()

        # ── Verificar OC duplicada ──
        existe = conn.execute('SELECT id FROM ordenes_compra WHERE numero=?', (numero_oc,)).fetchone()
        if existe:
            return jsonify({'ok': False, 'error': f'Ya existe una OC con el número {numero_oc}',
                           'numero_oc': numero_oc}), 409

        # ── Crear OC ──
        cur = conn.execute(
            '''INSERT INTO ordenes_compra
               (numero,proveedor_id,fecha_emision,fecha_estimada_llegada,estado,moneda,total,notas,creado_por)
               VALUES (?,?,?,?,?,?,?,?,?)''',
            (numero_oc, prov_id, fecha_emision_str, fecha_llegada,
             'pendiente', moneda, total_oc, notas_oc, session.get('nombre'))
        )
        oc_id = cur.lastrowid
        conn.commit()

        # ── Crear productos nuevos y cargar items_oc ──
        productos_nuevos = 0
        productos_existentes = 0
        items_cargados = 0
        productos_no_encontrados = []

        for p in productos_xls:
            prod = conn.execute('SELECT id FROM productos WHERE codigo=?', (p['codigo'],)).fetchone()
            if not prod:
                cat = _inferir_categoria(p['nombre'])
                conn.execute(
                    'INSERT OR IGNORE INTO productos (codigo,nombre,categoria,unidad,stock_minimo) VALUES (?,?,?,?,0)',
                    (p['codigo'], p['nombre'], cat, 'unidad')
                )
                conn.commit()
                prod = conn.execute('SELECT id FROM productos WHERE codigo=?', (p['codigo'],)).fetchone()
                productos_nuevos += 1
            else:
                productos_existentes += 1

            if prod:
                conn.execute(
                    'INSERT OR REPLACE INTO items_oc (oc_id,producto_id,cantidad_pedida,precio_unitario) VALUES (?,?,?,?)',
                    (oc_id, prod['id'], p['cantidad'], p['precio'])
                )
                items_cargados += 1
            else:
                productos_no_encontrados.append(p['codigo'])

        conn.commit()

    socketio.emit('oc_actualizada', {})
    socketio.emit('dashboard_actualizado', {})
    return jsonify({
        'ok': True,
        'oc_id': oc_id,
        'numero_oc': numero_oc,
        'proveedor': proveedor_nombre,
        'total_productos': len(productos_xls),
        'productos_nuevos': productos_nuevos,
        'productos_existentes': productos_existentes,
        'items_cargados': items_cargados,
        'total_unidades': sum(p['cantidad'] for p in productos_xls),
        'total_valor': total_oc,
        'moneda': moneda,
        'no_encontrados': productos_no_encontrados,
    })


def _inferir_categoria(nombre):
    n = nombre.upper()
    if any(x in n for x in ['BOA','EAGLE','GYM','TOMMY','SWIFT','9.','8.','10.','11.','DRY','CUERDA','ROPE']): return 'Cuerdas'
    if any(x in n for x in ['HMS','BULLETPROOF','STRIKE','MAGNUM','BRUCE','BULLET','MOSQUETON','PURE BENT','PURE SCREW','BENT','JAY','OHM','TRITON','DSG']): return 'Mosquetones'
    if any(x in n for x in ['FINN','FRAGGLE','AUTANA','ARNES','PRIMA','ELEMENT','LOOPO','ORBIT','RACE','ROOKIE','JOKER','VARIO','HARNESS']): return 'Arneses'
    if any(x in n for x in ['GRAMPON','GRODEL','DEMON','CRAMPON','CYBORG','BEAST']): return 'Crampones'
    if any(x in n for x in ['MAGNESIO','CHALK']): return 'Magnesio'
    if any(x in n for x in ['CINTA','DYNEEMA','HMPE','ANILLO','STROP','SLING','RUNNER']): return 'Cintas y Anillos'
    if any(x in n for x in ['HELMET','CASCO','VISOR','EAR','NECK']): return 'Cascos y Accesorios'
    if any(x in n for x in ['FLUX','POLEA','ROLL','SPOC']): return 'Poleas'
    if any(x in n for x in ['CRUISER','FOOT','HAND','ASCENDER']): return 'Bloqueadores'
    if any(x in n for x in ['CASK','BOULDER','CHALK BAG','CRAMPON BAG','ROPE BAG','BAG']): return 'Mochilas y Bolsas'
    if any(x in n for x in ['APOLLO','PLOMADA','THROW']): return 'Arborismo'
    if any(x in n for x in ['ICE','AXE','HACHA','PIOLET','SUMMIT']): return 'Material de Hielo'
    return 'Accesorios'


@app.route('/api/oc/<int:oid>', methods=['GET', 'PUT', 'DELETE'])
@login_required
def api_oc_detalle(oid):
    if request.method == 'DELETE':
        if session.get('rol') not in ('admin', 'supervisor'):
            return jsonify({'error': 'Sin permisos'}), 403
        with get_db() as conn:
            conn.execute('DELETE FROM items_oc WHERE oc_id=?', (oid,))
            conn.execute('DELETE FROM ordenes_compra WHERE id=?', (oid,))
            conn.commit()
        return jsonify({'ok': True})
    if request.method == 'PUT':
        if session.get('rol') not in ('admin', 'supervisor'):
            return jsonify({'error': 'Sin permisos'}), 403
        data = request.json
        with get_db() as conn:
            conn.execute(
                '''UPDATE ordenes_compra SET numero=?,proveedor_id=?,fecha_emision=?,
                   fecha_estimada_llegada=?,estado=?,moneda=?,total=?,notas=? WHERE id=?''',
                (data['numero'],data.get('proveedor_id'),data.get('fecha_emision'),
                 data.get('fecha_estimada_llegada'),data.get('estado','pendiente'),
                 data.get('moneda','USD'),data.get('total',0),data.get('notas',''),oid)
            )
            conn.commit()
        socketio.emit('oc_actualizada', {})
        return jsonify({'ok': True})
    with get_db() as conn:
        oc = conn.execute('''
            SELECT oc.*, pr.nombre AS proveedor_nombre
            FROM ordenes_compra oc LEFT JOIN proveedores pr ON oc.proveedor_id=pr.id
            WHERE oc.id=?''', (oid,)).fetchone()
        if not oc: return jsonify(None), 404
        items = conn.execute('''
            SELECT i.*, p.nombre AS producto_nombre, p.codigo AS producto_codigo, p.categoria, p.unidad,
                   COALESCE((SELECT SUM(its.cantidad_recibida) FROM items_sesion its
                             JOIN sesiones_recepcion s ON its.sesion_id=s.id
                             WHERE its.producto_id=i.producto_id AND s.oc_id=?),0) AS cantidad_recibida_total,
                   COALESCE((SELECT SUM(CASE WHEN m.tipo='ingreso' THEN m.cantidad
                                            WHEN m.tipo='egreso'  THEN -m.cantidad
                                            WHEN m.tipo='ajuste'  THEN m.cantidad ELSE 0 END)
                             FROM movimientos m WHERE m.producto_id=i.producto_id),0) AS stock_actual
            FROM items_oc i JOIN productos p ON i.producto_id=p.id
            WHERE i.oc_id=? ORDER BY p.nombre''', (oid, oid)).fetchall()
        # Productos escaneados en sesiones de esta OC pero que NO estaban en la OC
        fuera_oc = conn.execute('''
            SELECT p.codigo AS producto_codigo, p.nombre AS producto_nombre, p.categoria,
                   SUM(its.cantidad_recibida) AS cantidad_recibida,
                   s.usuario, MAX(its.fecha_confirmacion) AS fecha_confirmacion
            FROM items_sesion its
            JOIN sesiones_recepcion s ON its.sesion_id = s.id
            JOIN productos p ON its.producto_id = p.id
            WHERE s.oc_id = ?
              AND its.producto_id NOT IN (SELECT producto_id FROM items_oc WHERE oc_id = ?)
              AND its.cantidad_recibida > 0
            GROUP BY its.producto_id
            ORDER BY p.nombre''', (oid, oid)).fetchall()
    return jsonify({'oc': dict(oc), 'items': [dict(i) for i in items],
                    'fuera_oc': [dict(r) for r in fuera_oc]})


@app.route('/api/oc/<int:oid>/items', methods=['POST'])
@login_required
def api_oc_item(oid):
    if session.get('rol') not in ('admin', 'supervisor'):
        return jsonify({'error': 'Sin permisos'}), 403
    data = request.json
    with get_db() as conn:
        try:
            conn.execute('INSERT INTO items_oc (oc_id,producto_id,cantidad_pedida,precio_unitario) VALUES (?,?,?,?)',
                         (oid, data['producto_id'], data['cantidad_pedida'], data.get('precio_unitario',0)))
        except:
            conn.execute('UPDATE items_oc SET cantidad_pedida=?,precio_unitario=? WHERE oc_id=? AND producto_id=?',
                         (data['cantidad_pedida'], data.get('precio_unitario',0), oid, data['producto_id']))
        conn.commit()
    return jsonify({'ok': True})


@app.route('/api/oc/<int:oid>/items/<int:prod_id>', methods=['DELETE'])
@login_required
def api_oc_item_delete(oid, prod_id):
    if session.get('rol') not in ('admin', 'supervisor'):
        return jsonify({'error': 'Sin permisos'}), 403
    with get_db() as conn:
        conn.execute('DELETE FROM items_oc WHERE oc_id=? AND producto_id=?', (oid, prod_id))
        conn.commit()
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════
# PRODUCTOS
# ══════════════════════════════════════════════════════════════

@app.route('/api/stock')
@login_required
def api_stock():
    return jsonify(get_stock_actual())


@app.route('/api/productos/buscar')
@login_required
def buscar_producto():
    q = request.args.get('q','').strip()
    if not q: return jsonify([])
    with get_db() as conn:
        rows = conn.execute(
            'SELECT * FROM productos WHERE codigo LIKE ? OR nombre LIKE ? ORDER BY nombre LIMIT 12',
            (f'%{q}%', f'%{q}%')
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route('/api/productos/codigo/<codigo>')
@login_required
def producto_por_codigo(codigo):
    with get_db() as conn:
        row = conn.execute('SELECT * FROM productos WHERE codigo=?', (codigo,)).fetchone()
    return jsonify(dict(row)) if row else (jsonify(None), 404)


@app.route('/api/productos', methods=['GET', 'POST'])
@login_required
def api_productos():
    if request.method == 'GET':
        with get_db() as conn:
            rows = conn.execute('SELECT * FROM productos ORDER BY nombre').fetchall()
        return jsonify([dict(r) for r in rows])
    if session.get('rol') not in ('admin', 'supervisor'):
        return jsonify({'error': 'Sin permisos'}), 403
    data = request.json
    with get_db() as conn:
        try:
            conn.execute('INSERT INTO productos (codigo,nombre,categoria,unidad,stock_minimo) VALUES (?,?,?,?,?)',
                         (data['codigo'],data['nombre'],data.get('categoria',''),data.get('unidad','unidad'),data.get('stock_minimo',0)))
            conn.commit()
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
    socketio.emit('stock_actualizado', get_stock_actual())
    return jsonify({'ok': True})


@app.route('/api/productos/<int:pid>', methods=['PUT', 'DELETE'])
@login_required
def api_producto(pid):
    if session.get('rol') not in ('admin', 'supervisor'):
        return jsonify({'error': 'Sin permisos'}), 403
    if request.method == 'DELETE':
        with get_db() as conn:
            conn.execute('DELETE FROM productos WHERE id=?', (pid,))
            conn.commit()
        socketio.emit('stock_actualizado', get_stock_actual())
        return jsonify({'ok': True})
    data = request.json
    with get_db() as conn:
        conn.execute('UPDATE productos SET codigo=?,nombre=?,categoria=?,unidad=?,stock_minimo=?,tipo=? WHERE id=?',
                     (data['codigo'],data['nombre'],data.get('categoria',''),data.get('unidad','unidad'),
                      data.get('stock_minimo',0),data.get('tipo'),pid))
        conn.commit()
    socketio.emit('stock_actualizado', get_stock_actual())
    return jsonify({'ok': True})


@app.route('/api/productos/leer-codigos', methods=['POST'])
@login_required
def leer_codigos_archivo():
    """Lee un Excel/CSV de la marca y devuelve todos los códigos encontrados."""
    f = request.files.get('archivo')
    if not f:
        return jsonify({'ok': False, 'error': 'No se recibió archivo'}), 400
    import io as _io
    fname = f.filename.lower()
    codigos = []
    try:
        if fname.endswith('.csv'):
            import csv as _csv
            content = f.read().decode('utf-8-sig')
            reader = _csv.DictReader(_io.StringIO(content))
            rows = list(reader)
        else:
            import openpyxl
            wb = openpyxl.load_workbook(_io.BytesIO(f.read()), data_only=True)
            ws = wb.active
            headers = [str(c.value).strip().lower() if c.value else f'col{i}' for i,c in enumerate(next(ws.iter_rows(min_row=1, max_row=1)))]
            rows = [{headers[i]: (str(v).strip() if v is not None else '') for i,v in enumerate(row)} for row in ws.iter_rows(min_row=2, values_only=True)]

        # Buscar columna de código
        def find_col(keys, candidates):
            for c in candidates:
                for k in keys:
                    if c in k: return k
            return None

        if not rows:
            return jsonify({'ok': False, 'error': 'Archivo vacío'}), 400

        keys = list(rows[0].keys())
        col = find_col(keys, ['codigo','código','code','cod','sku','referencia','ref'])
        if not col:
            # Tomar primera columna como código
            col = keys[0]

        codigos = [str(r.get(col,'')).strip() for r in rows if str(r.get(col,'')).strip()]
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Error leyendo archivo: {e}'}), 400

    return jsonify({'ok': True, 'codigos': codigos, 'total': len(codigos)})


@app.route('/api/productos/clasificar-lote', methods=['POST'])
@login_required
def clasificar_lote():
    """Recibe {tipos: {producto_id: 'nuevo'|'repo'}} y actualiza masivamente."""
    if session.get('rol') not in ('admin', 'supervisor'):
        return jsonify({'error': 'Sin permisos'}), 403
    data = request.json or {}
    tipos = data.get('tipos', {})
    if not tipos:
        return jsonify({'ok': False, 'error': 'Sin datos'}), 400
    with get_db() as conn:
        for pid, tipo in tipos.items():
            if tipo in ('nuevo', 'repo'):
                conn.execute('UPDATE productos SET tipo=? WHERE id=?', (tipo, int(pid)))
        conn.commit()
    socketio.emit('stock_actualizado', get_stock_actual())
    return jsonify({'ok': True, 'actualizados': len(tipos)})


@app.route('/api/productos/importar-tipo', methods=['POST'])
@login_required
def importar_tipo_productos():
    """Importa clasificación NUEVO/REPO desde Excel o CSV.
    Columnas esperadas (flexible): código del producto + tipo (nuevo/repo).
    """
    if session.get('rol') not in ('admin', 'supervisor'):
        return jsonify({'error': 'Sin permisos'}), 403
    f = request.files.get('archivo')
    if not f:
        return jsonify({'error': 'No se recibió archivo'}), 400

    import io as _io
    fname = f.filename.lower()
    rows = []

    try:
        if fname.endswith('.csv'):
            import csv as _csv
            content = f.read().decode('utf-8-sig')
            reader = _csv.DictReader(_io.StringIO(content))
            rows = list(reader)
        else:
            # Excel — usar openpyxl
            import openpyxl
            wb = openpyxl.load_workbook(_io.BytesIO(f.read()), data_only=True)
            ws = wb.active
            headers = [str(c.value).strip().lower() if c.value else '' for c in next(ws.iter_rows(min_row=1, max_row=1))]
            for row in ws.iter_rows(min_row=2, values_only=True):
                rows.append({headers[i]: (str(v).strip() if v is not None else '') for i, v in enumerate(row)})
    except Exception as e:
        return jsonify({'error': f'Error leyendo archivo: {e}'}), 400

    # Detectar columnas de código y tipo (tolerante a nombres)
    def find_col(row_keys, candidates):
        for c in candidates:
            for k in row_keys:
                if c in k: return k
        return None

    if not rows:
        return jsonify({'error': 'Archivo vacío'}), 400

    keys = list(rows[0].keys())
    col_cod  = find_col(keys, ['codigo','código','code','cod'])
    col_tipo = find_col(keys, ['tipo','type','clasificacion','clasificación','categoria','categoría'])

    if not col_cod or not col_tipo:
        return jsonify({'error': f'No se encontraron columnas de código y tipo. Columnas detectadas: {keys}'}), 400

    MAPA_TIPO = {
        'nuevo': 'nuevo', 'new': 'nuevo', 'n': 'nuevo',
        'repo': 'repo', 'reposicion': 'repo', 'reposición': 'repo', 'r': 'repo',
    }

    actualizados, no_encontrados, errores = 0, [], 0
    with get_db() as conn:
        for row in rows:
            cod  = str(row.get(col_cod, '') or '').strip()
            tipo_raw = str(row.get(col_tipo, '') or '').strip().lower()
            if not cod: continue
            tipo = MAPA_TIPO.get(tipo_raw)
            if not tipo:
                errores += 1
                continue
            r = conn.execute('UPDATE productos SET tipo=? WHERE codigo=?', (tipo, cod))
            if r.rowcount == 0:
                no_encontrados.append(cod)
            else:
                actualizados += 1
        conn.commit()

    socketio.emit('stock_actualizado', get_stock_actual())
    return jsonify({
        'ok': True,
        'actualizados': actualizados,
        'no_encontrados': no_encontrados,
        'errores_tipo': errores,
    })


# ══════════════════════════════════════════════════════════════
# PROVEEDORES
# ══════════════════════════════════════════════════════════════

@app.route('/api/proveedores', methods=['GET', 'POST'])
@login_required
def api_proveedores():
    if request.method == 'GET':
        with get_db() as conn:
            rows = conn.execute('SELECT * FROM proveedores ORDER BY nombre').fetchall()
        return jsonify([dict(r) for r in rows])
    if session.get('rol') not in ('admin', 'supervisor'):
        return jsonify({'error': 'Sin permisos'}), 403
    data = request.json
    with get_db() as conn:
        conn.execute('INSERT INTO proveedores (nombre,contacto) VALUES (?,?)', (data['nombre'],data.get('contacto','')))
        conn.commit()
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════
# MOVIMIENTOS
# ══════════════════════════════════════════════════════════════

@app.route('/api/movimientos', methods=['GET', 'POST'])
@login_required
def api_movimientos():
    if request.method == 'GET':
        limit = request.args.get('limit', 200)
        producto_id = request.args.get('producto_id')
        tipo = request.args.get('tipo')
        sesion_id = request.args.get('sesion_id')
        with get_db() as conn:
            query = '''SELECT m.*, p.nombre AS producto_nombre, p.codigo AS producto_codigo,
                              pr.nombre AS proveedor_nombre
                       FROM movimientos m JOIN productos p ON m.producto_id=p.id
                       LEFT JOIN proveedores pr ON m.proveedor_id=pr.id'''
            params, filters = [], []
            if producto_id: filters.append('m.producto_id=?'); params.append(producto_id)
            if tipo:        filters.append('m.tipo=?');        params.append(tipo)
            if sesion_id:   filters.append('m.sesion_id=?');   params.append(sesion_id)
            if filters: query += ' WHERE ' + ' AND '.join(filters)
            query += f' ORDER BY m.fecha DESC LIMIT {int(limit)}'
            rows = conn.execute(query, params).fetchall()
        return jsonify([dict(r) for r in rows])
    data = request.json
    with get_db() as conn:
        conn.execute('''INSERT INTO movimientos
                        (tipo,producto_id,cantidad,proveedor_id,numero_remito,lote,notas,usuario,sesion_id)
                        VALUES (?,?,?,?,?,?,?,?,?)''',
                     (data['tipo'],data['producto_id'],data['cantidad'],
                      data.get('proveedor_id'),data.get('numero_remito',''),
                      data.get('lote',''),data.get('notas',''),data.get('usuario',''),data.get('sesion_id')))
        conn.commit()
    socketio.emit('stock_actualizado', get_stock_actual())
    socketio.emit('movimiento_nuevo', data)
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════
# SESIONES DE RECEPCIÓN
# ══════════════════════════════════════════════════════════════

@app.route('/api/sesiones', methods=['GET', 'POST'])
@login_required
def api_sesiones():
    if request.method == 'GET':
        with get_db() as conn:
            rows = conn.execute('''
                SELECT s.*, pr.nombre AS proveedor_nombre, oc.numero AS oc_numero,
                       COUNT(i.id) AS items_count, SUM(i.cantidad_recibida) AS total_unidades
                FROM sesiones_recepcion s
                LEFT JOIN proveedores pr ON s.proveedor_id=pr.id
                LEFT JOIN ordenes_compra oc ON s.oc_id=oc.id
                LEFT JOIN items_sesion i ON s.id=i.sesion_id
                GROUP BY s.id ORDER BY s.fecha_inicio DESC
            ''').fetchall()
        return jsonify([dict(r) for r in rows])
    data = request.json
    oc_id = data.get('oc_id')
    with get_db() as conn:
        proveedor_id = data.get('proveedor_id')
        if oc_id and not proveedor_id:
            oc = conn.execute('SELECT proveedor_id FROM ordenes_compra WHERE id=?', (oc_id,)).fetchone()
            if oc: proveedor_id = oc['proveedor_id']
        cur = conn.execute(
            'INSERT INTO sesiones_recepcion (oc_id,nombre,proveedor_id,numero_remito,usuario,notas) VALUES (?,?,?,?,?,?)',
            (oc_id, data.get('nombre',''), proveedor_id, data.get('numero_remito',''), data['usuario'], data.get('notas',''))
        )
        sesion_id = cur.lastrowid
        if oc_id:
            conn.execute("UPDATE ordenes_compra SET estado='en_recepcion' WHERE id=? AND estado='pendiente'", (oc_id,))
            items = conn.execute('SELECT producto_id,cantidad_pedida FROM items_oc WHERE oc_id=?', (oc_id,)).fetchall()
            for item in items:
                conn.execute('INSERT OR IGNORE INTO items_sesion (sesion_id,producto_id,cantidad_esperada,cantidad_recibida) VALUES (?,?,?,0)',
                             (sesion_id, item['producto_id'], item['cantidad_pedida']))
        conn.commit()
    socketio.emit('dashboard_actualizado', {})
    return jsonify({'ok': True, 'id': sesion_id})


@app.route('/api/sesiones/activa', methods=['GET'])
@login_required
def api_sesion_activa():
    """Devuelve la sesión abierta más reciente (sin fecha_fin), o null."""
    with get_db() as conn:
        sesion = conn.execute('''
            SELECT s.*, pr.nombre AS proveedor_nombre, oc.numero AS oc_numero
            FROM sesiones_recepcion s
            LEFT JOIN proveedores pr ON s.proveedor_id=pr.id
            LEFT JOIN ordenes_compra oc ON s.oc_id=oc.id
            WHERE s.fecha_cierre IS NULL AND s.estado != 'cerrada'
            ORDER BY s.fecha_inicio DESC LIMIT 1
        ''').fetchone()
    if not sesion:
        return jsonify(None)
    return jsonify(dict(sesion))


@app.route('/api/sesiones/<int:sid>', methods=['GET'])
@login_required
def api_sesion(sid):
    with get_db() as conn:
        sesion = conn.execute('''SELECT s.*, pr.nombre AS proveedor_nombre, oc.numero AS oc_numero
                                 FROM sesiones_recepcion s
                                 LEFT JOIN proveedores pr ON s.proveedor_id=pr.id
                                 LEFT JOIN ordenes_compra oc ON s.oc_id=oc.id
                                 WHERE s.id=?''', (sid,)).fetchone()
        if not sesion: return jsonify(None), 404
        items = conn.execute('''SELECT i.*, p.nombre AS producto_nombre, p.codigo AS producto_codigo, p.categoria, p.unidad
                                FROM items_sesion i JOIN productos p ON i.producto_id=p.id
                                WHERE i.sesion_id=? ORDER BY p.nombre''', (sid,)).fetchall()
    return jsonify({'sesion': dict(sesion), 'items': [dict(i) for i in items]})


@app.route('/api/sesiones/<int:sid>/item', methods=['POST'])
@login_required
def api_sesion_item(sid):
    data = request.json
    producto_id = data['producto_id']
    cantidad    = data['cantidad']
    usuario     = data.get('usuario', session.get('nombre',''))
    with get_db() as conn:
        sesion = conn.execute('SELECT * FROM sesiones_recepcion WHERE id=? AND estado=?', (sid,'abierta')).fetchone()
        if not sesion: return jsonify({'ok': False, 'error': 'Sesión no existe o ya fue cerrada'}), 400
        existente = conn.execute('SELECT * FROM items_sesion WHERE sesion_id=? AND producto_id=?', (sid,producto_id)).fetchone()
        if existente:
            conn.execute('UPDATE items_sesion SET cantidad_recibida=cantidad_recibida+?,usuario_confirmo=?,fecha_confirmacion=CURRENT_TIMESTAMP WHERE sesion_id=? AND producto_id=?',
                         (cantidad, usuario, sid, producto_id))
            es_duplicado = True
        else:
            conn.execute('INSERT INTO items_sesion (sesion_id,producto_id,cantidad_esperada,cantidad_recibida,usuario_confirmo,fecha_confirmacion) VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)',
                         (sid, producto_id, data.get('cantidad_esperada',0), cantidad, usuario))
            es_duplicado = False
        sesion_d = dict(sesion)
        conn.execute('INSERT INTO movimientos (tipo,producto_id,cantidad,proveedor_id,numero_remito,lote,notas,usuario,sesion_id) VALUES (?,?,?,?,?,?,?,?,?)',
                     ('ingreso',producto_id,cantidad,sesion_d.get('proveedor_id'),sesion_d.get('numero_remito',''),
                      data.get('lote',''),data.get('notas',''),usuario,sid))
        conn.commit()
    socketio.emit('stock_actualizado', get_stock_actual())
    socketio.emit('sesion_item_agregado', {'sesion_id': sid, 'producto_id': producto_id})
    socketio.emit('dashboard_actualizado', {})
    return jsonify({'ok': True, 'duplicado': es_duplicado})


@app.route('/api/sesiones/<int:sid>/faltantes', methods=['GET'])
@login_required
def sesion_faltantes(sid):
    with get_db() as conn:
        rows = conn.execute('''
            SELECT i.id AS item_sesion_id, p.codigo, p.nombre,
                   i.cantidad_esperada, i.cantidad_recibida,
                   (i.cantidad_esperada - i.cantidad_recibida) AS faltante,
                   i.motivo_faltante
            FROM items_sesion i
            JOIN productos p ON i.producto_id = p.id
            WHERE i.sesion_id = ? AND i.cantidad_esperada > 0
              AND i.cantidad_recibida < i.cantidad_esperada
            ORDER BY p.nombre
        ''', (sid,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route('/api/sesiones/<int:sid>/cerrar', methods=['POST'])
@login_required
def cerrar_sesion(sid):
    data = request.json or {}
    # Guardar motivos de faltante por item
    motivos = data.get('motivos', {})  # {str(item_sesion_id): 'no_llego' | 'otra_caja'}
    with get_db() as conn:
        for item_id, motivo in motivos.items():
            conn.execute('UPDATE items_sesion SET motivo_faltante=? WHERE id=? AND sesion_id=?',
                         (motivo, int(item_id), sid))
        sesion = conn.execute('SELECT oc_id FROM sesiones_recepcion WHERE id=?', (sid,)).fetchone()
        conn.execute("UPDATE sesiones_recepcion SET estado='cerrada',fecha_cierre=CURRENT_TIMESTAMP,notas=? WHERE id=? AND estado='abierta'",
                     (data.get('notas',''), sid))
        if sesion and sesion['oc_id']:
            oc_id = sesion['oc_id']
            items_oc  = conn.execute('SELECT producto_id,cantidad_pedida FROM items_oc WHERE oc_id=?', (oc_id,)).fetchall()
            items_rec = conn.execute('''SELECT producto_id,SUM(cantidad_recibida) AS rec FROM items_sesion its
                                        JOIN sesiones_recepcion s ON its.sesion_id=s.id
                                        WHERE s.oc_id=? GROUP BY producto_id''', (oc_id,)).fetchall()
            rec_map = {r['producto_id']: r['rec'] for r in items_rec}
            completo = all(rec_map.get(i['producto_id'],0) >= i['cantidad_pedida'] for i in items_oc)
            conn.execute("UPDATE ordenes_compra SET estado=? WHERE id=?", ('completada' if completo else 'parcial', oc_id))
        conn.commit()
    socketio.emit('sesion_cerrada', {'id': sid})
    socketio.emit('dashboard_actualizado', {})
    return jsonify({'ok': True})


@app.route('/api/sesiones/<int:sid>/reporte')
@login_required
def reporte_sesion(sid):
    with get_db() as conn:
        sesion = conn.execute('''SELECT s.*, pr.nombre AS proveedor_nombre, oc.numero AS oc_numero
                                 FROM sesiones_recepcion s LEFT JOIN proveedores pr ON s.proveedor_id=pr.id
                                 LEFT JOIN ordenes_compra oc ON s.oc_id=oc.id WHERE s.id=?''', (sid,)).fetchone()
        items  = conn.execute('''SELECT i.id,i.cantidad_esperada,i.cantidad_recibida,i.usuario_confirmo,
                                        i.fecha_confirmacion,i.motivo_faltante,
                                        p.id AS producto_id,p.codigo,p.nombre AS producto,p.categoria,p.unidad,p.tipo
                                 FROM items_sesion i JOIN productos p ON i.producto_id=p.id
                                 WHERE i.sesion_id=? ORDER BY p.nombre''', (sid,)).fetchall()
        stock_map = {}
    out = io.StringIO(); w = csv.writer(out); s = dict(sesion)
    w.writerow([f'REPORTE DE RECEPCIÓN — Sesión #{sid}'])
    w.writerow([f'OC: {s.get("oc_numero","—")}', f'Proveedor: {s["proveedor_nombre"] or "—"}',
                f'Remito: {s["numero_remito"] or "—"}', f'Responsable: {s["usuario"]}',
                f'Inicio: {s["fecha_inicio"]}', f'Cierre: {s["fecha_cierre"] or "abierta"}'])
    w.writerow([])
    w.writerow(['Código','Producto','Categoría','Und.','Tipo','Esperado','Recibido','Diferencia','Estado','Motivo faltante','Confirmado por','Fecha'])
    for i in items:
        d = dict(i); diff = d['cantidad_recibida'] - d['cantidad_esperada']
        estado = 'Sin OC' if d['cantidad_esperada']==0 else ('OK' if diff==0 else (f'EXCESO +{diff}' if diff>0 else f'FALTANTE {diff}'))
        tipo = {'nuevo': 'NUEVO', 'repo': 'REPO'}.get(d['tipo'] or '', '—')
        motivo = {'no_llego':'No llegó','otra_caja':'Viene en otra caja'}.get(d['motivo_faltante'] or '', '')
        w.writerow([d['codigo'],d['producto'],d['categoria'],d['unidad'],tipo,
                    d['cantidad_esperada'],d['cantidad_recibida'],diff,estado,motivo,d['usuario_confirmo'],d['fecha_confirmacion']])
    out.seek(0)
    return send_file(io.BytesIO(out.getvalue().encode('utf-8-sig')), mimetype='text/csv',
                     as_attachment=True, download_name=f'recepcion_sesion_{sid}_{datetime.now().strftime("%Y%m%d")}.csv')


# ══════════════════════════════════════════════════════════════
# EXPORTAR
# ══════════════════════════════════════════════════════════════

@app.route('/api/exportar/stock')
@login_required
def exportar_stock():
    out = io.StringIO(); w = csv.DictWriter(out, fieldnames=['codigo','nombre','categoria','unidad','stock_actual','stock_minimo'])
    w.writeheader(); w.writerows(get_stock_actual()); out.seek(0)
    return send_file(io.BytesIO(out.getvalue().encode('utf-8-sig')), mimetype='text/csv',
                     as_attachment=True, download_name=f'stock_{datetime.now().strftime("%Y%m%d_%H%M")}.csv')


@app.route('/api/exportar/movimientos')
@login_required
def exportar_movimientos():
    with get_db() as conn:
        rows = conn.execute('''SELECT m.fecha,m.tipo,p.codigo,p.nombre AS producto,m.cantidad,
                                      pr.nombre AS proveedor,m.numero_remito,m.lote,m.usuario,m.notas
                               FROM movimientos m JOIN productos p ON m.producto_id=p.id
                               LEFT JOIN proveedores pr ON m.proveedor_id=pr.id ORDER BY m.fecha DESC''').fetchall()
    out = io.StringIO(); w = csv.writer(out)
    w.writerow(['Fecha','Tipo','Código','Producto','Cantidad','Proveedor','Remito','Lote','Usuario','Notas'])
    for r in rows: w.writerow(list(r))
    out.seek(0)
    return send_file(io.BytesIO(out.getvalue().encode('utf-8-sig')), mimetype='text/csv',
                     as_attachment=True, download_name=f'movimientos_{datetime.now().strftime("%Y%m%d_%H%M")}.csv')


# ══════════════════════════════════════════════════════════════
# WEBSOCKET
# ══════════════════════════════════════════════════════════════

@socketio.on('connect')
def on_connect():
    if 'user_id' in session:
        emit('stock_actualizado', get_stock_actual())


if __name__ == '__main__':
    init_db()
    print('\n' + '='*52)
    print('  Sistema de Inventario — Naka Outdoors')
    print('='*52)
    import socket as _sock, os
    ip = _sock.gethostbyname(_sock.gethostname())
    ssl_ctx = None
    if os.path.exists('cert.pem') and os.path.exists('key.pem'):
        ssl_ctx = ('cert.pem', 'key.pem')
        print(f'  Esta PC:    https://localhost:5000')
        print(f'  Red local:  https://{ip}:5000')
    else:
        print(f'  Esta PC:    http://localhost:5000')
        print(f'  Red local:  http://{ip}:5000')
    print(f'  Login:      admin / naka2026')
    print('='*52 + '\n')
    if ssl_ctx:
        socketio.run(app, host='0.0.0.0', port=5000, debug=False,
                     certfile='cert.pem', keyfile='key.pem')
    else:
        socketio.run(app, host='0.0.0.0', port=5000, debug=False)
