from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
import os, sqlite3, json, secrets, hashlib, hmac, time, uuid, platform, threading, smtplib, ssl, base64, socket
from email.message import EmailMessage

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('COTIZADOR_DATA', str(ROOT / 'data')))
DATA.mkdir(exist_ok=True)
DEVICE = hashlib.sha256((platform.node() + str(uuid.getnode())).encode()).hexdigest()
LOCK = threading.RLock()
# SESSIONS persisted in DB
ATTEMPTS = {}

# --- Hybrid local agent jobs (Point 3) ---
AGENT_JOBS = {}
AGENT_JOBS_LOCK = threading.RLock()
AGENT_JOB_TTL = 300  # 5 min

def _agent_job_cleanup():
    now = time.time()
    with AGENT_JOBS_LOCK:
        stale = [k for k,v in AGENT_JOBS.items() if now - v.get('created_at', now) > AGENT_JOB_TTL]
        for k in stale:
            AGENT_JOBS.pop(k, None)

def _agent_job_create(payload, owner):
    _agent_job_cleanup()
    jid = uuid.uuid4().hex[:16]
    job = {
        'id': jid,
        'owner': owner,
        'status': 'pending',  # pending|done|error
        'created_at': time.time(),
        'updated_at': time.time(),
        'payload': payload,
        'result': None,
    }
    with AGENT_JOBS_LOCK:
        AGENT_JOBS[jid] = job
    return job

def _agent_job_get(jid):
    with AGENT_JOBS_LOCK:
        j = AGENT_JOBS.get(jid)
        return dict(j) if j else None

def _agent_job_set_result(jid, result, status='done'):
    with AGENT_JOBS_LOCK:
        j = AGENT_JOBS.get(jid)
        if not j:
            return None
        j['result'] = result
        j['status'] = status
        j['updated_at'] = time.time()
        return dict(j)

DATABASE_URL = os.environ.get('DATABASE_URL', '').strip()
IS_PG = DATABASE_URL.startswith('postgres://') or DATABASE_URL.startswith('postgresql://')
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = 'postgresql://' + DATABASE_URL[len('postgres://'):]

if IS_PG:
    import psycopg
    from psycopg.rows import dict_row

    class PGConn:
        def __init__(self):
            self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        def execute(self, sql, params=None):
            sql = sql.replace('?', '%s')
            cur = self.conn.cursor()
            cur.execute(sql, params or ())
            return cur
        def executescript(self, sql):
            # split simple DDL script; good enough for our schema init
            cur = self.conn.cursor()
            for stmt in sql.split(';'):
                s = stmt.strip()
                if s:
                    cur.execute(s)
        def commit(self):
            self.conn.commit()
        def rollback(self):
            self.conn.rollback()
        def close(self):
            self.conn.close()
        def __enter__(self):
            return self
        def __exit__(self, exc_type, *args):
            try:
                if exc_type:
                    self.conn.rollback()
                else:
                    self.conn.commit()
            finally:
                self.conn.close()

    def connect():
        return PGConn()

    def init_db():
        with connect() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS users(
                id BIGSERIAL PRIMARY KEY,
                username TEXT UNIQUE,
                email TEXT UNIQUE,
                name TEXT,
                password TEXT,
                role TEXT,
                status TEXT DEFAULT 'activo',
                reset TEXT,
                reset_exp DOUBLE PRECISION
            );
            CREATE TABLE IF NOT EXISTS licenses(
                pin TEXT PRIMARY KEY,
                user_id BIGINT,
                device TEXT,
                revoked INTEGER DEFAULT 0,
                license_id TEXT,
                created_at DOUBLE PRECISION DEFAULT 0,
                expires_at DOUBLE PRECISION DEFAULT 0,
                used_at DOUBLE PRECISION,
                is_invite INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS quotes(
                user_id BIGINT,
                id TEXT,
                payload TEXT,
                PRIMARY KEY(user_id,id)
            );
            CREATE TABLE IF NOT EXISTS admin_events(
                id BIGSERIAL PRIMARY KEY,
                at DOUBLE PRECISION,
                actor_id BIGINT,
                user_id BIGINT,
                action TEXT,
                detail TEXT
            );
            CREATE TABLE IF NOT EXISTS user_profiles(
                user_id BIGINT PRIMARY KEY,
                nombres TEXT,
                apellidos TEXT,
                run TEXT,
                razon_social TEXT,
                rut TEXT,
                email TEXT,
                telefono TEXT,
                direccion TEXT,
                updated_at DOUBLE PRECISION
            );
            CREATE TABLE IF NOT EXISTS sessions(
                token TEXT PRIMARY KEY,
                user_id BIGINT,
                exp DOUBLE PRECISION
            )
            ''')
            c.execute('CREATE UNIQUE INDEX IF NOT EXISTS license_identity ON licenses(license_id)')
            # additive migrations
            cols = {r['column_name'] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_name='licenses'").fetchall()}
            for name, kind in [('license_id','TEXT'),('created_at','DOUBLE PRECISION DEFAULT 0'),('expires_at','DOUBLE PRECISION DEFAULT 0'),('used_at','DOUBLE PRECISION'),('is_invite','INTEGER DEFAULT 0')]:
                if name not in cols:
                    c.execute('ALTER TABLE licenses ADD COLUMN ' + name + ' ' + kind)
            c.execute("UPDATE licenses SET license_id=replace(gen_random_uuid()::text,'-','') WHERE license_id IS NULL")
            c.execute('UPDATE licenses SET is_invite=1 WHERE user_id IS NULL AND device IS NULL')
else:
    DB = DATA / 'local.db'

    class Connection(sqlite3.Connection):
        def __exit__(self, exc_type, *args):
            try:
                return super().__exit__(exc_type, *args)
            finally:
                self.close()

    def connect():
        c = sqlite3.connect(DB, factory=Connection)
        c.row_factory = sqlite3.Row
        return c

    def init_db():
        with connect() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE COLLATE NOCASE,email TEXT UNIQUE COLLATE NOCASE,name TEXT,password TEXT,role TEXT,status TEXT DEFAULT 'activo',reset TEXT,reset_exp REAL);
CREATE TABLE IF NOT EXISTS licenses(pin TEXT PRIMARY KEY,user_id INTEGER,device TEXT,revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS quotes(user_id INTEGER,id TEXT,payload TEXT,PRIMARY KEY(user_id,id));''')
            columns = {r[1] for r in c.execute('PRAGMA table_info(licenses)')}
            for name, kind in [('license_id','TEXT'),('created_at','REAL DEFAULT 0'),('expires_at','REAL DEFAULT 0'),('used_at','REAL'),('is_invite','INTEGER DEFAULT 0')]:
                if name not in columns:
                    c.execute('ALTER TABLE licenses ADD COLUMN ' + name + ' ' + kind)
            c.execute("UPDATE licenses SET license_id=lower(hex(randomblob(12))) WHERE license_id IS NULL")
            c.execute('UPDATE licenses SET is_invite=1 WHERE user_id IS NULL AND device IS NULL')
            c.execute('CREATE UNIQUE INDEX IF NOT EXISTS license_identity ON licenses(license_id)')
            c.execute('CREATE TABLE IF NOT EXISTS admin_events(id INTEGER PRIMARY KEY,at REAL,actor_id INTEGER,user_id INTEGER,action TEXT,detail TEXT)')
            c.execute('CREATE TABLE IF NOT EXISTS user_profiles(user_id INTEGER PRIMARY KEY,nombres TEXT,apellidos TEXT,run TEXT,razon_social TEXT,rut TEXT,email TEXT,telefono TEXT,direccion TEXT,updated_at REAL)')
            c.execute('CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY,user_id INTEGER,exp REAL)')


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()

def password(s):
    salt = secrets.token_hex(16)
    return salt + ':' + hashlib.pbkdf2_hmac('sha256', s.encode(), salt.encode(), 300000).hex()

def verify(s, p):
    salt, p = p.split(':')
    return hmac.compare_digest(p, hashlib.pbkdf2_hmac('sha256', s.encode(), salt.encode(), 300000).hex())

def record(c, actor, target, action, detail=''):
    c.execute('INSERT INTO admin_events(at,actor_id,user_id,action,detail) VALUES(?,?,?,?,?)', (time.time(), actor, target, action, detail))

def row_get(row, key):
    if row is None:
        return None
    try:
        return row[key]
    except Exception:
        return None

init_db()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def respond(self, obj, status=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path == '/health':
            return self.respond({'ok': True, 'ts': time.time(), 'db': 'postgres' if IS_PG else 'sqlite'})
        if self.path.startswith('/api/'):
            return self.api()
        ua = self.headers.get('User-Agent', '').lower()
        is_android = 'android' in ua
        if self.path == '/' and is_android:
            name = 'android_login.html'
        elif self.path == '/admin' and is_android:
            return self.respond({'detail': 'Esta version no permite acceso de administrador'}, 403)
        else:
            files = {
                '/': 'login.html', '/app': 'cotizador.html', '/admin': 'admin.html', '/license': 'license.html',
                '/assets/server_bridge.js': 'server_bridge.js', '/assets/jspdf.umd.min.js': 'jspdf.umd.min.js',
                '/assets/html2canvas.min.js': 'html2canvas.min.js', '/manifest.json': 'manifest.json', '/sw.js': 'sw.js',
                '/download/apk': 'CotizadorPro-Android-debug.apk', '/CotizadorPro-Android-debug.apk': 'CotizadorPro-Android-debug.apk',
                '/.well-known/assetlinks.json': 'assetlinks.json'
            }
            name = files.get(self.path.split('?', 1)[0])
        if not name or not (ROOT / 'frontend' / name).exists():
            return self.respond({'detail': 'No encontrado'}, 404)
        b = (ROOT / 'frontend' / name).read_bytes()
        self.send_response(200)
        self.send_header('Cache-Control', 'no-store')
        if name.endswith('.js'):
            ct = 'application/javascript'
        elif name.endswith('.json'):
            ct = 'application/json'
        elif name.endswith('.apk'):
            ct = 'application/vnd.android.package-archive'
        elif name.endswith('.png'):
            ct = 'image/png'
        else:
            ct = 'text/html; charset=utf-8'
        self.send_header('Content-Type', ct)
        if name.endswith('.apk'):
            self.send_header('Content-Disposition', 'attachment; filename="CotizadorPro-Android-debug.apk"')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        origin = self.headers.get('Origin', '')
        host = self.headers.get('Host', '')
        allowed = ['http://' + host, 'https://' + host]
        if origin and origin not in allowed:
            return self.respond({'detail': 'Origen invalido'}, 403)
        self.api()

    def api(self):
        try:
            with LOCK, connect() as c:
                n = int(self.headers.get('Content-Length', 0))
                if n > 5000000:
                    raise ValueError('Solicitud demasiado grande')
                x = json.loads(self.rfile.read(n)) if n else {}
                raw_path = self.path
                from urllib.parse import urlsplit, parse_qs
                _us = urlsplit(raw_path)
                p = _us.path
                qs = parse_qs(_us.query)

                # --- Hybrid local agent jobs (Point 3) ---
                if p == '/api/agent/jobs/pending' and self.command == 'GET':
                    tok = (qs.get('token', [''])[0] or '').strip()
                    expected = os.environ.get('LOCAL_AGENT_TOKEN', '').strip()
                    if not expected or tok != expected:
                        return self.respond({'detail': 'No autorizado'}, 401)
                    _agent_job_cleanup()
                    with AGENT_JOBS_LOCK:
                        pending = [dict(j) for j in AGENT_JOBS.values() if j.get('status') == 'pending']
                    pending.sort(key=lambda j: j.get('created_at', 0))
                    return self.respond({'ok': True, 'jobs': pending[:20]})

                if p.startswith('/api/agent/jobs/') and p.endswith('/result') and self.command == 'POST':
                    jid = p.split('/')[4] if len(p.split('/')) >= 5 else ''
                    tok = (self.headers.get('X-Agent-Token') or x.get('token') or '').strip()
                    expected = os.environ.get('LOCAL_AGENT_TOKEN', '').strip()
                    if not expected or tok != expected:
                        return self.respond({'detail': 'No autorizado'}, 401)
                    job = _agent_job_set_result(jid, x.get('result') or {}, status=x.get('status') or 'done')
                    if not job:
                        return self.respond({'detail': 'Job no encontrado'}, 404)
                    return self.respond({'ok': True, 'job': {'id': job['id'], 'status': job['status']}})

                if p.startswith('/api/agent/jobs/') and self.command == 'GET':
                    jid = p.split('/')[4] if len(p.split('/')) >= 5 else ''
                    job = _agent_job_get(jid)
                    if not job:
                        return self.respond({'detail': 'Job no encontrado'}, 404)
                    return self.respond({'ok': True, 'job': {'id': job['id'], 'status': job['status'], 'result': job.get('result'), 'updated_at': job.get('updated_at')}})

                if p == '/api/agent/jobs' and self.command == 'POST':
                    u = self.get_user(c)
                    if not u:
                        return self.respond({'detail': 'No autenticado'}, 401)
                    payload = x.get('payload') or {}
                    # allow simple url/query shorthand
                    if not payload:
                        payload = {k: x.get(k) for k in ['url','query','sites','desc'] if x.get(k)}
                    if not payload.get('url') and not payload.get('query') and not payload.get('sites'):
                        return self.respond({'detail': 'Payload inválido'}, 400)
                    job = _agent_job_create(payload, u['id'])
                    return self.respond({'ok': True, 'job': {'id': job['id'], 'status': job['status']}})

                def fail(msg):
                    raise ValueError(msg)

                def strong(pw):
                    if len(pw) < 10:
                        fail('La contraseña necesita al menos 10 caracteres')

                def user_count():
                    r = c.execute('SELECT count(*) AS n FROM users').fetchone()
                    return r['n'] if isinstance(r, dict) else r[0]

                def find_user_by_login(login):
                    login = (login or '').lower()
                    if IS_PG:
                        return c.execute('SELECT * FROM users WHERE LOWER(username)=LOWER(?) OR LOWER(email)=LOWER(?)', (login, login)).fetchone()
                    return c.execute('SELECT * FROM users WHERE username=? OR email=?', (login, login)).fetchone()

                if p == '/api/setup':
                    return self.respond({'needed': user_count() == 0})

                if p in ['/api/auth/setup', '/api/auth/register']:
                    first = user_count() == 0
                    if p.endswith('setup') and not first:
                        fail('Ya existe un administrador')
                    if p.endswith('register') and first:
                        fail('Configure primero el administrador')
                    user = x.get('username', '').strip()
                    email = x.get('email', '').strip().lower() or None

                    def valid_email(value):
                        return len(value) <= 254 and value.count('@') == 1 and bool(value.split('@')[0]) and '.' in value.split('@')[-1] and not any(ch.isspace() for ch in value)

                    if '@' in user:
                        user = user.lower()
                        if not valid_email(user):
                            fail('Ingrese un correo válido en Usuario o correo')
                        if not email:
                            email = user
                    if len(user) < 3 or len(user) > 254 or any(ch.isspace() for ch in user):
                        fail('El usuario debe tener al menos 3 caracteres y no contener espacios')
                    if email and not valid_email(email):
                        fail('Revise el formato del correo opcional')
                    if IS_PG:
                        exists = c.execute('SELECT 1 FROM users WHERE LOWER(username) IN (LOWER(?),LOWER(?)) OR LOWER(email) IN (LOWER(?),LOWER(?))', (user, email, user, email)).fetchone()
                    else:
                        exists = c.execute('SELECT 1 FROM users WHERE username IN (?,?) OR email IN (?,?)', (user, email, user, email)).fetchone()
                    if exists:
                        fail('Este usuario o correo ya está registrado')
                    strong(x.get('password', ''))
                    invite = None
                    if not first:
                        raw_pin = x.get('pin', '').strip().upper()
                        invite = c.execute('SELECT * FROM licenses WHERE pin=? AND user_id IS NULL AND device IS NULL AND revoked=0', (digest(raw_pin),)).fetchone()
                        if not invite:
                            fail('PIN de registro inválido o ya utilizado. Solicita uno al administrador')
                        if (row_get(invite, 'expires_at') or 0) <= time.time():
                            fail('PIN de registro vencido. Solicita uno nuevo al administrador')
                    cur = c.execute('INSERT INTO users(username,email,name,password,role) VALUES(?,?,?,?,?) RETURNING id', (user, email, x.get('name', ''), password(x['password']), 'admin' if first else 'vendedor'))
                    new_row = cur.fetchone()
                    new_id = new_row['id'] if isinstance(new_row, dict) else new_row[0]
                    if invite:
                        c.execute('UPDATE licenses SET user_id=?,device=?,used_at=? WHERE license_id=? AND user_id IS NULL AND device IS NULL AND revoked=0', (new_id, DEVICE, time.time(), row_get(invite, 'license_id')))
                        # rowcount check
                        rc = cur.rowcount if hasattr(cur, 'rowcount') else 1
                        # psycopg cursor from execute above is different; easier to verify by selecting
                        chk = c.execute('SELECT user_id FROM licenses WHERE license_id=?', (row_get(invite, 'license_id'),)).fetchone()
                        if not chk or row_get(chk, 'user_id') != new_id:
                            fail('El PIN ya fue utilizado. Solicita otro al administrador')
                        record(c, None, new_id, 'registro_con_PIN', row_get(invite, 'license_id'))
                    return self.respond({'ok': True, 'licensed': bool(invite)})

                if p == '/api/auth/reset':
                    u = find_user_by_login(x.get('username', '') or x.get('email', ''))
                    if not u:
                        fail('Usuario no encontrado')
                    if not row_get(u, 'reset') or row_get(u, 'reset_exp') < time.time():
                        fail('Código de recuperación inválido o vencido. Solicite uno nuevo al administrador')
                    if not hmac.compare_digest(row_get(u, 'reset'), digest(x.get('code', ''))):
                        fail('Código de recuperación incorrecto')
                    strong(x.get('password', ''))
                    c.execute('UPDATE users SET password=?,reset=NULL,reset_exp=NULL WHERE id=?', (password(x['password']), row_get(u, 'id')))
                    c.execute('DELETE FROM sessions WHERE user_id=?', (row_get(u, 'id'),))
                    return self.respond({'ok': True})

                if p == '/api/auth/login':
                    key = x.get('username', '').lower()
                    a = ATTEMPTS.get(key, [])
                    a = [t for t in a if t > time.time() - 600]
                    if len(a) >= 8:
                        fail('Demasiados intentos. Espere 10 minutos')
                    ATTEMPTS[key] = a + [time.time()]
                    u = find_user_by_login(key)
                    if not u:
                        fail('Usuario no existe')
                    if row_get(u, 'status') != 'activo':
                        fail('Cuenta desactivada. Contacte al administrador')
                    if not verify(x.get('password', ''), row_get(u, 'password')):
                        fail('Contraseña incorrecta')
                    ATTEMPTS.pop(key, None)
                    token = secrets.token_urlsafe(40)
                    c.execute('DELETE FROM sessions WHERE exp < ?', (time.time(),))
                    c.execute('INSERT INTO sessions(token,user_id,exp) VALUES(?,?,?)', (token, row_get(u, 'id'), time.time() + 43200))
                    return self.respond({'access_token': token, 'user': {'id': row_get(u, 'id'), 'username': row_get(u, 'username'), 'role': row_get(u, 'role')}})

                token = self.headers.get('Authorization', '').removeprefix('Bearer ')
                session = c.execute('SELECT user_id,exp FROM sessions WHERE token=?', (token,)).fetchone() if token else None
                u = c.execute('SELECT * FROM users WHERE id=?', (row_get(session,'user_id'),)).fetchone() if session and (row_get(session,'exp') or 0) > time.time() else None
                if not u or row_get(u, 'status') != 'activo':
                    if session: c.execute('DELETE FROM sessions WHERE token=?', (token,))
                    return self.respond({'detail': 'Sesión inválida o cuenta restringida'}, 401)

                if p == '/api/auth/logout':
                    c.execute('DELETE FROM sessions WHERE token=?', (token,))
                    return self.respond({'ok': True})
                if p == '/api/me':
                    return self.respond({'id': row_get(u, 'id'), 'username': row_get(u, 'username'), 'role': row_get(u, 'role')})

                if p.startswith('/api/admin/'):
                    if row_get(u, 'role') != 'admin':
                        return self.respond({'detail': 'Acceso de administrador requerido'}, 403)
                    if p == '/api/admin/invitations':
                        if self.command == 'POST':
                            pin = secrets.token_hex(8).upper()
                            lid = secrets.token_hex(12)
                            now = time.time()
                            c.execute('INSERT INTO licenses(pin,user_id,license_id,created_at,expires_at,is_invite) VALUES(?,NULL,?,?,?,1)', (digest(pin), lid, now, now + 300))
                            record(c, row_get(u, 'id'), None, 'emitir_PIN_registro', lid)
                            return self.respond({'pin': pin, 'license_id': lid, 'expires_at': now + 300, 'server_time': now})
                        rows = []
                        for r in c.execute('SELECT license_id,created_at,expires_at,used_at,revoked FROM licenses WHERE is_invite=1 ORDER BY created_at DESC'):
                            item = dict(r)
                            item['state'] = 'cesada' if r['revoked'] else 'usado' if r['used_at'] else 'caducado' if (r['expires_at'] or 0) <= time.time() else 'pendiente'
                            rows.append(item)
                        return self.respond({'invitations': rows, 'server_time': time.time()})
                    if p == '/api/admin/invitations/delete':
                        r = c.execute('SELECT * FROM licenses WHERE license_id=? AND is_invite=1', (x['license_id'],)).fetchone()
                        if not r:
                            fail('PIN de registro no encontrado')
                        if r['used_at'] or r['device']:
                            fail('Este PIN ya se usó y no se puede eliminar como PIN pendiente')
                        c.execute('DELETE FROM licenses WHERE license_id=?', (x['license_id'],))
                        record(c, row_get(u, 'id'), None, 'eliminar_PIN_registro', x['license_id'])
                        return self.respond({'ok': True})
                    if p == '/api/admin/users':
                        q = 'SELECT id,username,email,name,role,status,(SELECT count(*) FROM quotes WHERE user_id=users.id) AS quote_count FROM users'
                        return self.respond([dict(r) for r in c.execute(q)])
                    if p == '/api/admin/licenses':
                        rows = []
                        q = 'SELECT l.license_id,l.user_id,u.username,l.device,l.revoked,l.created_at,l.expires_at,l.used_at FROM licenses l LEFT JOIN users u ON u.id=l.user_id ORDER BY l.created_at DESC'
                        for r in c.execute(q):
                            item = dict(r)
                            item['state'] = 'cesada' if r['revoked'] else 'activada' if r['device'] else 'caducada' if (r['expires_at'] or 0) <= time.time() else 'pendiente'
                            rows.append(item)
                        return self.respond({'licenses': rows, 'server_time': time.time()})
                    if p == '/api/admin/events':
                        return self.respond([dict(r) for r in c.execute('SELECT e.*,u.username AS actor FROM admin_events e LEFT JOIN users u ON u.id=e.actor_id ORDER BY e.id DESC LIMIT 200')])
                    target = int(x['id'])
                    other = c.execute('SELECT id FROM users WHERE id=?', (target,)).fetchone()
                    if not other:
                        fail('Usuario no encontrado')
                    if target == row_get(u, 'id'):
                        fail('No puede restringir su propia cuenta')
                    if p == '/api/admin/licenses/delete':
                        r = c.execute('SELECT * FROM licenses WHERE license_id=? AND user_id=?', (x['license_id'], target)).fetchone()
                        if not r:
                            fail('PIN no encontrado')
                        if r['device']:
                            fail('La licencia ya fue activada. Use Cesar licencia para detener su uso')
                        c.execute('DELETE FROM licenses WHERE license_id=?', (x['license_id'],))
                        record(c, row_get(u, 'id'), target, 'eliminar_pin', x['license_id'])
                        return self.respond({'ok': True})
                    if p == '/api/admin/licenses/cease':
                        r = c.execute('SELECT * FROM licenses WHERE license_id=? AND user_id=?', (x['license_id'], target)).fetchone()
                        if not r:
                            fail('Licencia no encontrada')
                        c.execute('UPDATE licenses SET revoked=1 WHERE license_id=?', (x['license_id'],))
                        record(c, row_get(u, 'id'), target, 'cesar_licencia', x['license_id'])
                        return self.respond({'ok': True})
                    if p.endswith('/status'):
                        if x['status'] not in ['activo', 'bloqueado', 'suspendido']:
                            fail('Estado inválido')
                        c.execute('UPDATE users SET status=? WHERE id=?', (x['status'], target))
                    elif p.endswith('/delete'):
                        c.execute('DELETE FROM users WHERE id=?', (target,))
                        c.execute('DELETE FROM licenses WHERE user_id=?', (target,))
                        c.execute('DELETE FROM quotes WHERE user_id=?', (target,))
                    elif p.endswith('/pin'):
                        pin = secrets.token_hex(8).upper()
                        lid = secrets.token_hex(12)
                        now = time.time()
                        c.execute('UPDATE licenses SET revoked=1 WHERE user_id=?', (target,))
                        c.execute('INSERT INTO licenses(pin,user_id,license_id,created_at,expires_at) VALUES(?,?,?,?,?)', (digest(pin), target, lid, now, now + 300))
                        record(c, row_get(u, 'id'), target, 'emitir_pin', lid)
                        return self.respond({'pin': pin, 'license_id': lid, 'expires_at': now + 300, 'server_time': now})
                    elif p.endswith('/revoke'):
                        c.execute('UPDATE licenses SET revoked=1 WHERE user_id=?', (target,))
                    elif p.endswith('/reset'):
                        code = secrets.token_urlsafe(24)
                        c.execute('UPDATE users SET reset=?,reset_exp=? WHERE id=?', (digest(code), time.time() + 1800, target))
                        record(c, row_get(u, 'id'), target, 'reset', x.get('status', ''))
                        return self.respond({'code': code})
                    else:
                        fail('Acción desconocida')
                    record(c, row_get(u, 'id'), target, p.rsplit('/', 1)[-1], x.get('status', ''))
                    c.execute('DELETE FROM sessions WHERE user_id=?', (target,))
                    return self.respond({'ok': True})

                if p == '/api/license/status':
                    active = row_get(u, 'role') == 'admin' or bool(c.execute('SELECT 1 FROM licenses WHERE user_id=? AND revoked=0' + ('' if IS_PG else ' AND device=?'), (row_get(u, 'id'),) if IS_PG else (row_get(u, 'id'), DEVICE)).fetchone())
                    return self.respond({'active': active, 'username': row_get(u, 'username')})
                if p == '/api/license/activate':
                    r = c.execute('SELECT * FROM licenses WHERE pin=? AND user_id=? AND revoked=0', (digest(x.get('pin', '')), row_get(u, 'id'))).fetchone()
                    if not r:
                        fail('PIN inválido, eliminado o cesado')
                    if r['device']:
                        fail('Este PIN ya fue utilizado. Cada PIN se activa una sola vez')
                    if (r['expires_at'] or 0) <= time.time():
                        fail('El PIN caducó. Solicite uno nuevo al administrador')
                    c.execute('UPDATE licenses SET device=?,used_at=? WHERE pin=?', (DEVICE, time.time(), r['pin']))
                    record(c, row_get(u, 'id'), row_get(u, 'id'), 'activar_licencia', r['license_id'])
                    return self.respond({'ok': True})

                if p == '/api/license/request':
                    def clean_rut(v):
                        v = (v or '').strip().upper().replace('.', '').replace(' ', '')
                        if not v: return ''
                        if '-' not in v and len(v) >= 2: v = v[:-1] + '-' + v[-1]
                        body, dv = v.split('-') if '-' in v else (v[:-1], v[-1])
                        body = ''.join(ch for ch in body if ch.isdigit())
                        if len(body) == 7: body = '0' + body  # 0 fantasma para cumplir 8 dígitos
                        return body + '-' + dv
                    def rut_valido(v):
                        v = clean_rut(v)
                        if not v or '-' not in v: return False
                        body, dv = v.split('-')
                        if len(body) != 8 or not body.isdigit(): return False
                        if dv not in '0123456789K': return False
                        mult, s = 2, 0
                        for d in reversed(body):
                            s += int(d) * mult
                            mult = mult + 1 if mult < 7 else 2
                        rest = 11 - (s % 11)
                        dv_calc = '0' if rest == 11 else 'K' if rest == 10 else str(rest)
                        return dv_calc == dv
                    nombres = (x.get('nombres') or '').strip()[:120]
                    apellidos = (x.get('apellidos') or '').strip()[:120]
                    run = clean_rut(x.get('run'))
                    razon = (x.get('razon_social') or '').strip()[:200]
                    rut = clean_rut(x.get('rut'))
                    email = (x.get('email') or '').strip().lower()[:254]
                    telefono = (x.get('telefono') or '').strip().replace(' ', '')[:20]
                    direccion = (x.get('direccion') or '').strip()[:300]
                    if not nombres or not apellidos: fail('Ingrese nombres y apellidos')
                    if not rut_valido(run): fail('Ingrese un RUN válido')
                    if not razon: fail('Ingrese razón social o nombre de fantasía')
                    if not rut_valido(rut): fail('Ingrese un RUT válido')
                    if not email or email.count('@') != 1 or '.' not in email.split('@')[-1] or any(ch.isspace() for ch in email): fail('Ingrese un correo electrónico válido')
                    import re
                    if not re.fullmatch(r'\+569\d{8}', telefono): fail('Teléfono inválido. Use formato +56912345678')
                    if not direccion: fail('Ingrese dirección')
                    smtp_host = os.environ.get('SMTP_HOST', '').strip()
                    smtp_port = int(os.environ.get('SMTP_PORT', '587'))
                    smtp_user = os.environ.get('SMTP_USER', '').strip()
                    smtp_pass = os.environ.get('SMTP_PASS', '').strip()
                    smtp_from = os.environ.get('SMTP_FROM', smtp_user).strip()
                    smtp_tls = os.environ.get('SMTP_TLS', '1').strip() != '0'
                    msg_body = f"""Solicitud de datos / activación Cotizador Pro

Nombres: {nombres}
Apellidos: {apellidos}
RUN: {run}
Razón social / Nombre fantasía: {razon}
RUT: {rut}
Correo: {email}
Teléfono: {telefono}
Dirección: {direccion}
Usuario cuenta: {row_get(u,'username')}
ID usuario: {row_get(u,'id')}
"""
                    # guardar perfil del usuario
                    c.execute("""INSERT INTO user_profiles(user_id,nombres,apellidos,run,razon_social,rut,email,telefono,direccion,updated_at)
                                 VALUES(?,?,?,?,?,?,?,?,?,?)
                                 ON CONFLICT(user_id) DO UPDATE SET nombres=excluded.nombres,apellidos=excluded.apellidos,run=excluded.run,razon_social=excluded.razon_social,rut=excluded.rut,email=excluded.email,telefono=excluded.telefono,direccion=excluded.direccion,updated_at=excluded.updated_at""",
                              (row_get(u,'id'), nombres, apellidos, run, razon, rut, email, telefono, direccion, time.time()))
                    if not smtp_host or not smtp_from:
                        return self.respond({'ok': True, 'saved': True, 'email_sent': False, 'detail': 'Datos guardados. El correo no está configurado en el servidor (SMTP_HOST/SMTP_FROM). Contacte al administrador.'})
                    msg = EmailMessage()
                    msg['Subject'] = f'Solicitud de activación - {nombres} {apellidos}'
                    msg['From'] = smtp_from
                    msg['To'] = email
                    admin_copy = os.environ.get('ADMIN_NOTIFY_EMAIL', smtp_from).strip()
                    if admin_copy and admin_copy.lower() != email.lower():
                        msg['Cc'] = admin_copy
                    msg.set_content(msg_body)
                    try:
                        recipients = [email] + ([admin_copy] if admin_copy and admin_copy.lower() != email.lower() else [])
                        if smtp_port == 465:
                            ctx = ssl.create_default_context()
                            with smtplib.SMTP_SSL(smtp_host, smtp_port, context=ctx, timeout=20) as s:
                                if smtp_user: s.login(smtp_user, smtp_pass)
                                s.send_message(msg)
                        else:
                            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as s:
                                s.ehlo()
                                if smtp_tls:
                                    s.starttls(context=ssl.create_default_context())
                                    s.ehlo()
                                if smtp_user: s.login(smtp_user, smtp_pass)
                                s.send_message(msg)
                    except Exception as e:
                        return self.respond({'ok': True, 'saved': True, 'email_sent': False, 'detail': 'Datos recibidos, pero no se pudo enviar el correo: ' + str(e)[:200]})
                    return self.respond({'ok': True, 'saved': True, 'email_sent': True})

                if p == '/api/profile':
                    if self.command == 'GET':
                        pr = c.execute('SELECT nombres,apellidos,run,razon_social,rut,email,telefono,direccion FROM user_profiles WHERE user_id=?', (row_get(u,'id'),)).fetchone()
                        if not pr:
                            return self.respond({'profile': None})
                        return self.respond({'profile': {'nombres':row_get(pr,'nombres') or '','apellidos':row_get(pr,'apellidos') or '','run':row_get(pr,'run') or '','razon_social':row_get(pr,'razon_social') or '','rut':row_get(pr,'rut') or '','email':row_get(pr,'email') or '','telefono':row_get(pr,'telefono') or '','direccion':row_get(pr,'direccion') or ''}})
                    # POST save profile
                    nombres = (x.get('nombres') or '').strip()[:120]
                    apellidos = (x.get('apellidos') or '').strip()[:120]
                    run = (x.get('run') or '').strip().upper()[:12]
                    razon = (x.get('razon_social') or '').strip()[:200]
                    rut = (x.get('rut') or '').strip().upper()[:12]
                    email = (x.get('email') or '').strip().lower()[:254]
                    telefono = (x.get('telefono') or '').strip().replace(' ','')[:20]
                    direccion = (x.get('direccion') or '').strip()[:300]
                    c.execute("""INSERT INTO user_profiles(user_id,nombres,apellidos,run,razon_social,rut,email,telefono,direccion,updated_at)
                                 VALUES(?,?,?,?,?,?,?,?,?,?)
                                 ON CONFLICT(user_id) DO UPDATE SET nombres=excluded.nombres,apellidos=excluded.apellidos,run=excluded.run,razon_social=excluded.razon_social,rut=excluded.rut,email=excluded.email,telefono=excluded.telefono,direccion=excluded.direccion,updated_at=excluded.updated_at""",
                              (row_get(u,'id'), nombres, apellidos, run, razon, rut, email, telefono, direccion, time.time()))
                    return self.respond({'ok': True})

                licensed = row_get(u, 'role') == 'admin' or c.execute('SELECT 1 FROM licenses WHERE user_id=? AND revoked=0' + ('' if IS_PG else ' AND device=?'), (row_get(u, 'id'),) if IS_PG else (row_get(u, 'id'), DEVICE)).fetchone()
                if not licensed:
                    return self.respond({'detail': 'Active el PIN de licencia para este equipo'}, 403)
                if p == '/api/agent/scrape':
                    target = (x.get('url') or '').strip()
                    query = (x.get('query') or '').strip()
                    if not target.startswith(('http://','https://')):
                        return self.respond({'detail':'URL inválida'}, 400)
                    import urllib.parse as _up, urllib.request as _ur, gzip, zlib, re
                    def _custom_scrape_agent(url, timeout=18):
                        headers_list = [
                            {'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36','Accept':'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8','Accept-Language':'es-CL,es;q=0.9,en;q=0.7','Accept-Encoding':'gzip, deflate'},
                            {'User-Agent':'Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36','Accept':'text/html,application/json,*/*;q=0.8','Accept-Language':'es-CL,es;q=0.9','Accept-Encoding':'gzip, deflate'},
                        ]
                        last_err = None
                        for hdrs in headers_list:
                            try:
                                req = _ur.Request(url, headers=hdrs, method='GET')
                                with _ur.urlopen(req, timeout=timeout) as resp:
                                    raw = resp.read(3_000_000)
                                    enc = (resp.headers.get('Content-Encoding') or '').lower()
                                try:
                                    if 'gzip' in enc: raw = gzip.decompress(raw)
                                    elif 'deflate' in enc: raw = zlib.decompress(raw)
                                except Exception: pass
                                content = raw.decode('utf-8', errors='replace')
                                low = content.lower()
                                if 'captcha' in low or 'unusual traffic' in low or 'access denied' in low:
                                    last_err = Exception('bloqueo/captcha detectado'); continue
                                if len(content.strip()) < 60:
                                    last_err = Exception('respuesta muy corta'); continue
                                return content
                            except Exception as e:
                                last_err = e
                        raise last_err or Exception('fetch fallido')
                    def _extract_prices_agent(html, query_text=''):
                        text = html or ''
                        prices = []
                        def addv(raw, w=1):
                            try:
                                v = int(str(raw).replace('.', '').replace(',', '').replace(' ', '').replace('$', ''))
                            except Exception:
                                return
                            if 1000 <= v <= 50000000:
                                prices.append((v, w))
                        for rx in [
                            r'"price"\s*:\s*"?([0-9][0-9.,]{3,})"?',
                            r'"(?:lowPrice|highPrice|offerPrice|salePrice|currentPrice)"\s*:\s*"?([0-9][0-9.,]{3,})"?',
                            r'data-(?:price|precio|product-price|sale-price|normal-price|internet-price)[="\']\s*"?([0-9][0-9.,]{3,})"?',
                            r'itemprop=["\']price["\'][^>]*content=["\']([0-9][0-9.,]{3,})["\']',
                            r'content=["\']([0-9][0-9.,]{3,})["\'][^>]*itemprop=["\']price["\']',
                        ]:
                            for m in re.finditer(rx, text, re.I):
                                addv(m.group(1), 3)
                        for m in re.finditer(r'(?:\$|CLP)\s*([0-9]{1,3}(?:[.\s][0-9]{3})+|[0-9]{4,9})', text, re.I):
                            addv(m.group(1), 2)
                        for m in re.finditer(r'(?:precio|valor|price|oferta|internet|transferencia)[^0-9]{0,30}([0-9]{1,3}(?:[.\s][0-9]{3})+|[0-9]{5,9})', text, re.I):
                            addv(m.group(1), 2)
                        if not prices:
                            for m in re.finditer(r'([0-9]{1,3}(?:\.[0-9]{3}){1,3})', text):
                                addv(m.group(1), 1)
                        vals = sorted(set(v for v, w in prices))
                        if not vals:
                            return {'valor': 0, 'min': 0, 'med': 0, 'max': 0, 'candidatos': []}
                        if len(vals) >= 4:
                            q1 = vals[len(vals) // 4]
                            q3 = vals[(len(vals) * 3) // 4]
                            iqr = max(q3 - q1, 1)
                            lo, hi = max(1000, q1 - int(1.5 * iqr)), q3 + int(1.5 * iqr)
                            filt = [v for v in vals if lo <= v <= hi]
                            if filt:
                                vals = filt
                        minv, maxv = vals[0], vals[-1]
                        medv = vals[len(vals) // 2]
                        freq = {}
                        for v, w in prices:
                            if minv <= v <= maxv:
                                freq[v] = freq.get(v, 0) + w
                        best = max(freq.items(), key=lambda kv: (kv[1], -abs(kv[0] - medv)))[0] if freq else medv
                        return {'valor': best, 'min': minv, 'med': medv, 'max': maxv, 'candidatos': vals[:20]}
                    try:
                        content = _custom_scrape_agent(target, timeout=6)
                        stats = _extract_prices_agent(content, query)
                        if stats['valor'] == 0 and query:
                            try:
                                from urllib.parse import urlparse, quote_plus
                                dom = urlparse(target).netloc.replace('www.','')
                                dq = quote_plus((query + ' precio Chile ' + (('site:'+dom) if dom else '')).strip())
                                ddg_url = 'https://html.duckduckgo.com/html/?q=' + dq
                                ddg_html = _custom_scrape_agent(ddg_url, timeout=8)
                                stats2 = _extract_prices_agent(ddg_html, query)
                                if stats2['valor'] > 0:
                                    stats = stats2
                                    stats['source_hint'] = 'ddg_snippet'
                            except Exception:
                                pass
                        msg = 'Revisé la página y encontré precios.' if stats['valor'] > 0 else 'Revisé la página, pero no pude identificar precios claros. Puedo ayudarte a abrirla y revisar manualmente.'
                        return self.respond({'ok': True, 'source': 'agent_custom', 'url': target, 'stats': stats, 'agent_message': msg})
                    except Exception as e:
                        em = str(e)
                        blocked = any(k in em.lower() for k in ['captcha','bloqueo','access denied','unusual traffic','403','forbidden'])
                        if blocked:
                            return self.respond({'ok': False, 'blocked': True, 'url': target, 'source': 'agent_custom', 'agent_message': 'Hola, soy tu asistente. Encontré un bloqueo/captcha en esta fuente y no puedo resolverlo automáticamente. Te dejo el enlace para que la revises manualmente.'}, 200)
                        return self.respond({'ok': False, 'url': target, 'source': 'agent_custom', 'detail': 'Error agente: ' + em[:180], 'agent_message': 'Tuve un problema al leer esta fuente. Puedes intentar con otra dirección o revisarla manualmente.'}, 200)

                if p == '/api/scraper/fetch':
                    target = (x.get('url') or '').strip()
                    if not target.startswith(('http://','https://')):
                        return self.respond({'detail':'URL inválida'}, 400)
                    import urllib.parse as _up, urllib.request as _ur, gzip, zlib
                    # Custom scraper embebido (sin ScraperAPI, sin proxies externos)
                    def _custom_scrape(target, timeout=18):
                        headers_list = [
                            {
                                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
                                'Accept-Language': 'es-CL,es;q=0.9,en-US;q=0.8,en;q=0.7',
                                'Accept-Encoding': 'gzip, deflate, br',
                                'Cache-Control': 'no-cache',
                                'Pragma': 'no-cache',
                                'Connection': 'keep-alive',
                                'Upgrade-Insecure-Requests': '1',
                                'Sec-Fetch-Dest': 'document',
                                'Sec-Fetch-Mode': 'navigate',
                                'Sec-Fetch-Site': 'none',
                            },
                            {
                                'User-Agent': 'Mozilla/5.0 (Linux; Android 13; SM-G991B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36',
                                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                                'Accept-Language': 'es-CL,es;q=0.9',
                                'Accept-Encoding': 'gzip, deflate',
                                'Connection': 'keep-alive',
                            },
                        ]
                        last_err = None
                        for i, hdrs in enumerate(headers_list):
                            try:
                                req = _ur.Request(target, headers=hdrs, method='GET')
                                with _ur.urlopen(req, timeout=timeout) as resp:
                                    raw = resp.read(3_000_000)
                                    enc = (resp.headers.get('Content-Encoding') or '').lower()
                                    ctype = (resp.headers.get('Content-Type') or '').lower()
                                try:
                                    if 'gzip' in enc:
                                        raw = gzip.decompress(raw)
                                    elif 'deflate' in enc:
                                        raw = zlib.decompress(raw)
                                    elif 'br' in enc:
                                        # brotli no está en stdlib; intentar sin descomprimir
                                        pass
                                except Exception:
                                    pass
                                try:
                                    content = raw.decode('utf-8', errors='replace')
                                except Exception:
                                    content = raw.decode('latin-1', errors='replace')
                                # Detectar páginas de captcha/bloqueo
                                low = content.lower()
                                if 'captcha' in low or 'unusual traffic' in low or 'access denied' in low:
                                    last_err = Exception('bloqueo/captcha detectado')
                                    continue
                                if len(content.strip()) < 60:
                                    last_err = Exception('respuesta muy corta')
                                    continue
                                return content
                            except Exception as e:
                                last_err = e
                                continue
                        raise last_err or Exception('fetch fallido')

                    try:
                        content = _custom_scrape(target, timeout=18)
                        return self.respond({'ok': True, 'content': content[:400_000], 'source': 'custom'})
                    except Exception as e:
                        msg = str(e)
                        blocked = any(k in msg.lower() for k in ['captcha', 'bloqueo', 'access denied', 'unusual traffic', '403', 'forbidden'])
                        if blocked:
                            return self.respond({
                                'ok': False,
                                'blocked': True,
                                'reason': 'captcha_or_block',
                                'url': target,
                                'detail': 'El sitio bloqueó el acceso automático (captcha/bloqueo).',
                                'agent_message': 'Hola, soy tu asistente de búsqueda. Encontré un bloqueo/captcha en esta página y no puedo resolverlo automáticamente. Te dejo el enlace para que lo abras, revises el precio y lo ingreses manualmente en el cotizador si quieres.'
                            }, 200)
                        return self.respond({'detail': 'Error scraper custom: ' + msg[:220]}, 502)
                if p == '/api/send-email':
                    to_addr = (x.get('to') or '').strip()
                    subject = (x.get('subject') or 'Cotización').strip()[:200]
                    body = (x.get('body') or '').strip()[:5000]
                    filename = (x.get('filename') or 'cotizacion.pdf').strip().replace('/', '_').replace('\\', '_')[:120]
                    pdf_b64 = x.get('pdf_base64') or ''
                    if not to_addr or '@' not in to_addr:
                        fail('Correo destinatario inválido')
                    if len(pdf_b64) > 8_000_000:
                        fail('El PDF es demasiado grande')
                    try:
                        pdf_bytes = base64.b64decode(pdf_b64)
                    except Exception:
                        fail('PDF inválido')
                    smtp_host = os.environ.get('SMTP_HOST', '').strip()
                    smtp_port = int(os.environ.get('SMTP_PORT', '587'))
                    smtp_user = os.environ.get('SMTP_USER', '').strip()
                    smtp_pass = os.environ.get('SMTP_PASS', '').strip()
                    smtp_from = os.environ.get('SMTP_FROM', smtp_user).strip()
                    smtp_tls = os.environ.get('SMTP_TLS', '1').strip() != '0'
                    brevo_key = os.environ.get('BREVO_API_KEY', '').strip()
                    # From: correo registrado del emisor (perfil) si existe; Reply-To igual
                    emisor_email = ''
                    emisor_name = ''
                    try:
                        pr = c.execute('SELECT nombres,apellidos,email,razon_social FROM user_profiles WHERE user_id=?', (row_get(u,'id'),)).fetchone()
                        if pr:
                            emisor_email = (row_get(pr,'email') or '').strip()
                            emisor_name = ((row_get(pr,'nombres') or '') + ' ' + (row_get(pr,'apellidos') or '')).strip() or (row_get(pr,'razon_social') or '').strip()
                    except Exception:
                        pass
                    from_addr = emisor_email if emisor_email else smtp_from
                    cc_list = []
                    if emisor_email and emisor_email.lower() != to_addr.lower():
                        cc_list.append(emisor_email)
                    admin_notify = os.environ.get('ADMIN_NOTIFY_EMAIL','').strip()
                    if admin_notify and admin_notify.lower() not in [to_addr.lower()] + [x.lower() for x in cc_list]:
                        cc_list.append(admin_notify)

                    # Prefer Brevo HTTP API when available (works on Render free tier)
                    if brevo_key:
                        try:
                            import urllib.request
                            # Brevo requires a validated sender. Use SMTP_FROM/BREVO_SENDER as sender, emisor as reply-to.
                            brevo_sender = (os.environ.get('BREVO_SENDER', '').strip() or smtp_from or from_addr)
                            payload = {
                                'sender': {'email': brevo_sender, 'name': emisor_name or 'Cotizador Pro'},
                                'to': [{'email': to_addr}],
                                'subject': subject,
                                'textContent': body or 'Adjunto cotización.',
                                'attachment': [{'content': pdf_b64, 'name': filename}]
                            }
                            if cc_list:
                                payload['cc'] = [{'email': e} for e in cc_list]
                            if emisor_email:
                                payload['replyTo'] = {'email': emisor_email, 'name': emisor_name or emisor_email}
                            req = urllib.request.Request('https://api.brevo.com/v3/smtp/email', data=json.dumps(payload).encode('utf-8'), headers={'accept':'application/json','api-key':brevo_key,'content-type':'application/json'}, method='POST')
                            with urllib.request.urlopen(req, timeout=20) as resp:
                                resp.read()
                            return self.respond({'ok': True, 'provider': 'brevo'})
                        except Exception as e:
                            detail = str(e)
                            try:
                                if hasattr(e, 'read'):
                                    detail = e.read().decode('utf-8', 'ignore')[:200]
                            except Exception:
                                pass
                            return self.respond({'detail': 'No se pudo enviar el correo (Brevo): ' + detail[:200]}, 500)

                    if not smtp_host or not smtp_from:
                        return self.respond({'detail': 'Correo no configurado. Configure SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS/SMTP_FROM o BREVO_API_KEY en variables de entorno.'}, 400)
                    msg = EmailMessage()
                    msg['Subject'] = subject
                    if emisor_name and from_addr:
                        msg['From'] = f"{emisor_name} <{from_addr}>"
                    else:
                        msg['From'] = from_addr or smtp_from
                    msg['To'] = to_addr
                    if cc_list:
                        msg['Cc'] = ', '.join(cc_list)
                    if emisor_email:
                        msg['Reply-To'] = emisor_email
                    msg.set_content(body or 'Adjunto cotización.')
                    msg.add_attachment(pdf_bytes, maintype='application', subtype='pdf', filename=filename)
                    try:
                        # Force IPv4 to avoid "Network is unreachable" on hosts with broken IPv6
                        _orig_gai = socket.getaddrinfo
                        def _gai_ipv4(host, port, family=0, type=0, proto=0, flags=0):
                            return _orig_gai(host, port, socket.AF_INET, type, proto, flags)
                        socket.getaddrinfo = _gai_ipv4
                        try:
                            if smtp_port == 465:
                                ctx = ssl.create_default_context()
                                with smtplib.SMTP_SSL(smtp_host, smtp_port, context=ctx, timeout=20) as s:
                                    if smtp_user:
                                        s.login(smtp_user, smtp_pass)
                                    s.send_message(msg)
                            else:
                                with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as s:
                                    s.ehlo()
                                    if smtp_tls:
                                        s.starttls(context=ssl.create_default_context())
                                        s.ehlo()
                                    if smtp_user:
                                        s.login(smtp_user, smtp_pass)
                                    s.send_message(msg)
                        finally:
                            socket.getaddrinfo = _orig_gai
                    except Exception as e:
                        return self.respond({'detail': 'No se pudo enviar el correo: ' + str(e)[:200]}, 500)
                    return self.respond({'ok': True})

                if p == '/api/local/history':
                    if self.command == 'POST':
                        for q in x['quotes']:
                            c.execute('INSERT INTO quotes(user_id,id,payload) VALUES(?,?,?) ON CONFLICT(user_id,id) DO UPDATE SET payload=excluded.payload', (row_get(u, 'id'), str(q['id']), json.dumps(q, ensure_ascii=False)))
                        return self.respond({'ok': True})
                    return self.respond([json.loads(r['payload'] if isinstance(r, dict) else r[0]) for r in c.execute('SELECT payload FROM quotes WHERE user_id=?', (row_get(u, 'id'),))])
                if p == '/api/local/delete':
                    c.execute('DELETE FROM quotes WHERE user_id=? AND id=?', (row_get(u, 'id'), str(x['id'])))
                    return self.respond({'ok': True})
                return self.respond({'detail': 'Ruta desconocida'}, 404)
        except Exception as e:
            import sqlite3 as _sqlite
            if isinstance(e, (ValueError, KeyError, _sqlite.IntegrityError)):
                msg = 'Datos inválidos o usuario/correo duplicado' if isinstance(e, _sqlite.IntegrityError) else str(e)
                return self.respond({'detail': msg}, 400)
            # psycopg integrity
            try:
                import psycopg.errors as pgerr
                if isinstance(e, pgerr.UniqueViolation):
                    return self.respond({'detail': 'Datos inválidos o usuario/correo duplicado'}, 400)
            except Exception:
                pass
            return self.respond({'detail': 'Error interno'}, 500)


if __name__ == '__main__':
    import sys
    port_env = os.environ.get('PORT') or os.environ.get('COTIZADOR_PORT', '8765')
    requested = int(port_env)
    host = '0.0.0.0' if os.environ.get('PORT') else '127.0.0.1'
    server = None
    for port in range(requested, requested + 20):
        try:
            server = ThreadingHTTPServer((host, port), Handler)
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit('ERROR: No hay puertos disponibles entre ' + str(requested) + ' y ' + str(requested + 19))
    url = 'http://' + host + ':' + str(server.server_port)
    print('Cotizador Pro Hibrido iniciado en ' + url + ' — Ctrl+C para detener', flush=True)
    if '--open' in sys.argv and host == '127.0.0.1':
        import webbrowser
        threading.Timer(1, lambda: webbrowser.open(url)).start()
    server.serve_forever()
,''))
                            except Exception:
                                return
                            if 1000 <= v <= 50000000:
                                prices.append((v,w))
                        for rx in [
                            r'"price"\s*:\s*"?([0-9][0-9.,]{3,})"?',
                            r'"(?:lowPrice|highPrice|offerPrice|salePrice|currentPrice)"\s*:\s*"?([0-9][0-9.,]{3,})"?',
                            r'data-(?:price|precio|product-price|sale-price|normal-price|internet-price)[="\']\s*"?([0-9][0-9.,]{3,})"?',
                            r'itemprop=["\']price["\'][^>]*content=["\']([0-9][0-9.,]{3,})["\']',
                            r'content=["\']([0-9][0-9.,]{3,})["\'][^>]*itemprop=["\']price["\']',
                        ]:
                            for m in re.finditer(rx, text, re.I):
                                addv(m.group(1), 3)
                        for m in re.finditer(r'(?:\$|CLP)\s*([0-9]{1,3}(?:[.\s][0-9]{3})+|[0-9]{4,9})', text, re.I):
                            addv(m.group(1), 2)
                        for m in re.finditer(r'(?:precio|valor|price|oferta|internet|transferencia)[^0-9]{0,30}([0-9]{1,3}(?:[.\s][0-9]{3})+|[0-9]{5,9})', text, re.I):
                            addv(m.group(1), 2)
                        if not prices:
                            for m in re.finditer(r'([0-9]{1,3}(?:\.[0-9]{3}){1,3})', text):
                                addv(m.group(1), 1)
                        vals = sorted(set(v for v,w in prices))
                        if not vals:
                            return {'valor':0,'min':0,'med':0,'max':0,'candidatos':[]}
                        if len(vals) >= 4:
                            q1 = vals[len(vals)//4]
                            q3 = vals[(len(vals)*3)//4]
                            iqr = max(q3-q1, 1)
                            lo, hi = max(1000,q1-int(1.5*iqr)), q3+int(1.5*iqr)
                            filt = [v for v in vals if lo <= v <= hi]
                            if filt: vals = filt
                        minv, maxv = vals[0], vals[-1]
                        medv = vals[len(vals)//2]
                        freq = {}
                        for v,w in prices:
                            if minv <= v <= maxv: freq[v]=freq.get(v,0)+w
                        best = max(freq.items(), key=lambda kv:(kv[1], -abs(kv[0]-medv)))[0] if freq else medv
                        return {'valor':best,'min':minv,'med':medv,'max':maxv,'candidatos':vals[:20]}
                    try:
                        content = _custom_scrape_agent(target, timeout=18)
                        stats = _extract_prices_agent(content, query)
                        msg = 'Revisé la página y encontré precios.' if stats['valor'] > 0 else 'Revisé la página, pero no pude identificar precios claros. Puedo ayudarte a abrirla y revisar manualmente.'
                        return self.respond({'ok': True, 'source': 'agent_custom', 'url': target, 'stats': stats, 'agent_message': msg})
                    except Exception as e:
                        em = str(e)
                        blocked = any(k in em.lower() for k in ['captcha','bloqueo','access denied','unusual traffic','403','forbidden'])
                        if blocked:
                            return self.respond({'ok': False, 'blocked': True, 'url': target, 'source': 'agent_custom', 'agent_message': 'Hola, soy tu asistente. Encontré un bloqueo/captcha en esta fuente y no puedo resolverlo automáticamente. Te dejo el enlace para que la revises manualmente.'}, 200)
                        return self.respond({'ok': False, 'url': target, 'source': 'agent_custom', 'detail': 'Error agente: ' + em[:180], 'agent_message': 'Tuve un problema al leer esta fuente. Puedes intentar con otra dirección o revisarla manualmente.'}, 200)

                if p == '/api/scraper/fetch':
                    target = (x.get('url') or '').strip()
                    if not target.startswith(('http://','https://')):
                        return self.respond({'detail':'URL inválida'}, 400)
                    import urllib.parse as _up, urllib.request as _ur, gzip, zlib
                    # Custom scraper embebido (sin ScraperAPI, sin proxies externos)
                    def _custom_scrape(target, timeout=18):
                        headers_list = [
                            {
                                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
                                'Accept-Language': 'es-CL,es;q=0.9,en-US;q=0.8,en;q=0.7',
                                'Accept-Encoding': 'gzip, deflate, br',
                                'Cache-Control': 'no-cache',
                                'Pragma': 'no-cache',
                                'Connection': 'keep-alive',
                                'Upgrade-Insecure-Requests': '1',
                                'Sec-Fetch-Dest': 'document',
                                'Sec-Fetch-Mode': 'navigate',
                                'Sec-Fetch-Site': 'none',
                            },
                            {
                                'User-Agent': 'Mozilla/5.0 (Linux; Android 13; SM-G991B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36',
                                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                                'Accept-Language': 'es-CL,es;q=0.9',
                                'Accept-Encoding': 'gzip, deflate',
                                'Connection': 'keep-alive',
                            },
                        ]
                        last_err = None
                        for i, hdrs in enumerate(headers_list):
                            try:
                                req = _ur.Request(target, headers=hdrs, method='GET')
                                with _ur.urlopen(req, timeout=timeout) as resp:
                                    raw = resp.read(3_000_000)
                                    enc = (resp.headers.get('Content-Encoding') or '').lower()
                                    ctype = (resp.headers.get('Content-Type') or '').lower()
                                try:
                                    if 'gzip' in enc:
                                        raw = gzip.decompress(raw)
                                    elif 'deflate' in enc:
                                        raw = zlib.decompress(raw)
                                    elif 'br' in enc:
                                        # brotli no está en stdlib; intentar sin descomprimir
                                        pass
                                except Exception:
                                    pass
                                try:
                                    content = raw.decode('utf-8', errors='replace')
                                except Exception:
                                    content = raw.decode('latin-1', errors='replace')
                                # Detectar páginas de captcha/bloqueo
                                low = content.lower()
                                if 'captcha' in low or 'unusual traffic' in low or 'access denied' in low:
                                    last_err = Exception('bloqueo/captcha detectado')
                                    continue
                                if len(content.strip()) < 60:
                                    last_err = Exception('respuesta muy corta')
                                    continue
                                return content
                            except Exception as e:
                                last_err = e
                                continue
                        raise last_err or Exception('fetch fallido')

                    try:
                        content = _custom_scrape(target, timeout=18)
                        return self.respond({'ok': True, 'content': content[:400_000], 'source': 'custom'})
                    except Exception as e:
                        msg = str(e)
                        blocked = any(k in msg.lower() for k in ['captcha', 'bloqueo', 'access denied', 'unusual traffic', '403', 'forbidden'])
                        if blocked:
                            return self.respond({
                                'ok': False,
                                'blocked': True,
                                'reason': 'captcha_or_block',
                                'url': target,
                                'detail': 'El sitio bloqueó el acceso automático (captcha/bloqueo).',
                                'agent_message': 'Hola, soy tu asistente de búsqueda. Encontré un bloqueo/captcha en esta página y no puedo resolverlo automáticamente. Te dejo el enlace para que lo abras, revises el precio y lo ingreses manualmente en el cotizador si quieres.'
                            }, 200)
                        return self.respond({'detail': 'Error scraper custom: ' + msg[:220]}, 502)
                if p == '/api/send-email':
                    to_addr = (x.get('to') or '').strip()
                    subject = (x.get('subject') or 'Cotización').strip()[:200]
                    body = (x.get('body') or '').strip()[:5000]
                    filename = (x.get('filename') or 'cotizacion.pdf').strip().replace('/', '_').replace('\\', '_')[:120]
                    pdf_b64 = x.get('pdf_base64') or ''
                    if not to_addr or '@' not in to_addr:
                        fail('Correo destinatario inválido')
                    if len(pdf_b64) > 8_000_000:
                        fail('El PDF es demasiado grande')
                    try:
                        pdf_bytes = base64.b64decode(pdf_b64)
                    except Exception:
                        fail('PDF inválido')
                    smtp_host = os.environ.get('SMTP_HOST', '').strip()
                    smtp_port = int(os.environ.get('SMTP_PORT', '587'))
                    smtp_user = os.environ.get('SMTP_USER', '').strip()
                    smtp_pass = os.environ.get('SMTP_PASS', '').strip()
                    smtp_from = os.environ.get('SMTP_FROM', smtp_user).strip()
                    smtp_tls = os.environ.get('SMTP_TLS', '1').strip() != '0'
                    brevo_key = os.environ.get('BREVO_API_KEY', '').strip()
                    # From: correo registrado del emisor (perfil) si existe; Reply-To igual
                    emisor_email = ''
                    emisor_name = ''
                    try:
                        pr = c.execute('SELECT nombres,apellidos,email,razon_social FROM user_profiles WHERE user_id=?', (row_get(u,'id'),)).fetchone()
                        if pr:
                            emisor_email = (row_get(pr,'email') or '').strip()
                            emisor_name = ((row_get(pr,'nombres') or '') + ' ' + (row_get(pr,'apellidos') or '')).strip() or (row_get(pr,'razon_social') or '').strip()
                    except Exception:
                        pass
                    from_addr = emisor_email if emisor_email else smtp_from
                    cc_list = []
                    if emisor_email and emisor_email.lower() != to_addr.lower():
                        cc_list.append(emisor_email)
                    admin_notify = os.environ.get('ADMIN_NOTIFY_EMAIL','').strip()
                    if admin_notify and admin_notify.lower() not in [to_addr.lower()] + [x.lower() for x in cc_list]:
                        cc_list.append(admin_notify)

                    # Prefer Brevo HTTP API when available (works on Render free tier)
                    if brevo_key:
                        try:
                            import urllib.request
                            # Brevo requires a validated sender. Use SMTP_FROM/BREVO_SENDER as sender, emisor as reply-to.
                            brevo_sender = (os.environ.get('BREVO_SENDER', '').strip() or smtp_from or from_addr)
                            payload = {
                                'sender': {'email': brevo_sender, 'name': emisor_name or 'Cotizador Pro'},
                                'to': [{'email': to_addr}],
                                'subject': subject,
                                'textContent': body or 'Adjunto cotización.',
                                'attachment': [{'content': pdf_b64, 'name': filename}]
                            }
                            if cc_list:
                                payload['cc'] = [{'email': e} for e in cc_list]
                            if emisor_email:
                                payload['replyTo'] = {'email': emisor_email, 'name': emisor_name or emisor_email}
                            req = urllib.request.Request('https://api.brevo.com/v3/smtp/email', data=json.dumps(payload).encode('utf-8'), headers={'accept':'application/json','api-key':brevo_key,'content-type':'application/json'}, method='POST')
                            with urllib.request.urlopen(req, timeout=20) as resp:
                                resp.read()
                            return self.respond({'ok': True, 'provider': 'brevo'})
                        except Exception as e:
                            detail = str(e)
                            try:
                                if hasattr(e, 'read'):
                                    detail = e.read().decode('utf-8', 'ignore')[:200]
                            except Exception:
                                pass
                            return self.respond({'detail': 'No se pudo enviar el correo (Brevo): ' + detail[:200]}, 500)

                    if not smtp_host or not smtp_from:
                        return self.respond({'detail': 'Correo no configurado. Configure SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS/SMTP_FROM o BREVO_API_KEY en variables de entorno.'}, 400)
                    msg = EmailMessage()
                    msg['Subject'] = subject
                    if emisor_name and from_addr:
                        msg['From'] = f"{emisor_name} <{from_addr}>"
                    else:
                        msg['From'] = from_addr or smtp_from
                    msg['To'] = to_addr
                    if cc_list:
                        msg['Cc'] = ', '.join(cc_list)
                    if emisor_email:
                        msg['Reply-To'] = emisor_email
                    msg.set_content(body or 'Adjunto cotización.')
                    msg.add_attachment(pdf_bytes, maintype='application', subtype='pdf', filename=filename)
                    try:
                        # Force IPv4 to avoid "Network is unreachable" on hosts with broken IPv6
                        _orig_gai = socket.getaddrinfo
                        def _gai_ipv4(host, port, family=0, type=0, proto=0, flags=0):
                            return _orig_gai(host, port, socket.AF_INET, type, proto, flags)
                        socket.getaddrinfo = _gai_ipv4
                        try:
                            if smtp_port == 465:
                                ctx = ssl.create_default_context()
                                with smtplib.SMTP_SSL(smtp_host, smtp_port, context=ctx, timeout=20) as s:
                                    if smtp_user:
                                        s.login(smtp_user, smtp_pass)
                                    s.send_message(msg)
                            else:
                                with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as s:
                                    s.ehlo()
                                    if smtp_tls:
                                        s.starttls(context=ssl.create_default_context())
                                        s.ehlo()
                                    if smtp_user:
                                        s.login(smtp_user, smtp_pass)
                                    s.send_message(msg)
                        finally:
                            socket.getaddrinfo = _orig_gai
                    except Exception as e:
                        return self.respond({'detail': 'No se pudo enviar el correo: ' + str(e)[:200]}, 500)
                    return self.respond({'ok': True})

                if p == '/api/local/history':
                    if self.command == 'POST':
                        for q in x['quotes']:
                            c.execute('INSERT INTO quotes(user_id,id,payload) VALUES(?,?,?) ON CONFLICT(user_id,id) DO UPDATE SET payload=excluded.payload', (row_get(u, 'id'), str(q['id']), json.dumps(q, ensure_ascii=False)))
                        return self.respond({'ok': True})
                    return self.respond([json.loads(r['payload'] if isinstance(r, dict) else r[0]) for r in c.execute('SELECT payload FROM quotes WHERE user_id=?', (row_get(u, 'id'),))])
                if p == '/api/local/delete':
                    c.execute('DELETE FROM quotes WHERE user_id=? AND id=?', (row_get(u, 'id'), str(x['id'])))
                    return self.respond({'ok': True})
                return self.respond({'detail': 'Ruta desconocida'}, 404)
        except Exception as e:
            import sqlite3 as _sqlite
            if isinstance(e, (ValueError, KeyError, _sqlite.IntegrityError)):
                msg = 'Datos inválidos o usuario/correo duplicado' if isinstance(e, _sqlite.IntegrityError) else str(e)
                return self.respond({'detail': msg}, 400)
            # psycopg integrity
            try:
                import psycopg.errors as pgerr
                if isinstance(e, pgerr.UniqueViolation):
                    return self.respond({'detail': 'Datos inválidos o usuario/correo duplicado'}, 400)
            except Exception:
                pass
            return self.respond({'detail': 'Error interno'}, 500)


if __name__ == '__main__':
    import sys
    port_env = os.environ.get('PORT') or os.environ.get('COTIZADOR_PORT', '8765')
    requested = int(port_env)
    host = '0.0.0.0' if os.environ.get('PORT') else '127.0.0.1'
    server = None
    for port in range(requested, requested + 20):
        try:
            server = ThreadingHTTPServer((host, port), Handler)
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit('ERROR: No hay puertos disponibles entre ' + str(requested) + ' y ' + str(requested + 19))
    url = 'http://' + host + ':' + str(server.server_port)
    print('Cotizador Pro Hibrido iniciado en ' + url + ' — Ctrl+C para detener', flush=True)
    if '--open' in sys.argv and host == '127.0.0.1':
        import webbrowser
        threading.Timer(1, lambda: webbrowser.open(url)).start()
    server.serve_forever()
