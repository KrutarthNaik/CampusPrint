import csv, hmac, importlib.util, io, json, logging, math, os, re, sqlite3, secrets, sys, uuid, time, hashlib, base64, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from functools import wraps
from urllib.parse import urlencode
import click
from flask import Flask, request, render_template, redirect, url_for, session, flash, abort, send_from_directory, g, has_app_context, has_request_context, make_response
from werkzeug.middleware.proxy_fix import ProxyFix
try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(dotenv_path=None, override=False):
        env_file=Path(dotenv_path or '.env')
        if not env_file.is_file():
            return False
        for raw in env_file.read_text(encoding='utf-8').splitlines():
            line=raw.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key,val=line.split('=',1)
            key=key.strip()
            val=val.strip().strip('"').strip("'")
            if key and (override or key not in os.environ):
                os.environ[key]=val
        return True
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from pypdf import PdfReader

from db_backend import (
    DB_INTEGRITY_ERRORS,
    acquire_tx_lock,
    active_database_backend,
    connection_backend,
    is_postgres_url,
    open_db_connection,
    resolve_database_url,
)
from migrations import run_migrations
from storage_backend import (
    LocalPDFStorage,
    SupabasePDFStorage,
    active_storage_provider,
    get_storage_backend,
    validate_object_key,
)

load_dotenv(Path(__file__).resolve().parent / '.env')

app = Flask(__name__)
IS_VERCEL = os.getenv('VERCEL', '').strip() == '1' or bool(os.getenv('VERCEL_ENV', '').strip())
IS_PRODUCTION = (
    os.getenv('CAMPUSPRINT_ENV', '').strip().lower() == 'production'
    or os.getenv('FLASK_ENV', '').strip().lower() == 'production'
    or os.getenv('VERCEL_ENV', '').strip().lower() == 'production'
)
_env_secret = os.getenv('SECRET_KEY', '').strip()
if IS_PRODUCTION and len(_env_secret) < 32:
    raise RuntimeError('SECRET_KEY environment variable of at least 32 characters is required in production.')
if IS_VERCEL or os.getenv('TRUST_PROXY_HEADERS', '0') == '1':
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
_logger = logging.getLogger('campusprint')
if not _logger.handlers:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
app.config.update(
    SECRET_KEY=_env_secret or secrets.token_hex(32),
    MAX_CONTENT_LENGTH=20*1024*1024,
    SESSION_COOKIE_NAME='campusprint_session',
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=IS_PRODUCTION or os.getenv('SESSION_COOKIE_SECURE','0')=='1',
    PERMANENT_SESSION_LIFETIME=timedelta(hours=max(1,int(os.getenv('SESSION_LIFETIME_HOURS','8')))),
    LOGIN_RATE_LIMIT=int(os.getenv('LOGIN_RATE_LIMIT','5')),
    LOGIN_RATE_WINDOW=int(os.getenv('LOGIN_RATE_WINDOW','300')),
    UPLOAD_RATE_LIMIT=int(os.getenv('UPLOAD_RATE_LIMIT','20')),
    UPLOAD_RATE_WINDOW=int(os.getenv('UPLOAD_RATE_WINDOW','60')),
    PICKUP_RATE_LIMIT=int(os.getenv('PICKUP_RATE_LIMIT','10')),
    PICKUP_RATE_WINDOW=int(os.getenv('PICKUP_RATE_WINDOW','300')),
    PICKUP_PIN_TTL_SECONDS=max(60,int(os.getenv('PICKUP_PIN_TTL_SECONDS','900'))),
)
MAX_DOCUMENTS=10
MAX_PDF_BYTES=20*1024*1024
MAX_PDF_PAGES=500
MAX_INSTRUCTIONS_LENGTH=500
BW_PAGE_PRICE_PAISE=200
COLOR_PAGE_PRICE_PAISE=800
A3_PRICE_MULTIPLIER=2
SPIRAL_BINDING_PRICE_PAISE=3000
_default_root = os.getenv('CAMPUSPRINT_INSTANCE_DIR') or ('/tmp/campusprint' if IS_VERCEL else app.instance_path)
ROOT = Path(_default_root)
UPLOAD = ROOT / 'uploads'
if not IS_VERCEL:
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    UPLOAD.mkdir(mode=0o700, parents=True, exist_ok=True)
UPI=os.getenv('SHOP_UPI_ID','')
STATES=['Queued','Printing','Ready','Collected']
COMPLAINT_CATEGORIES=('Print quality','Payment / refund','Queue / delay','Missing pages / binding','Pickup / QR issue','Other')
COMPLAINT_STATUSES=('Open','In review','Resolved','Closed')
PRINTER_STATUSES=('available','busy','offline','maintenance')
DUMMY_PASSWORD_HASH=generate_password_hash('campusprint-dummy-password-check')

def log_event(event, **fields):
    safe = {k: v for k, v in fields.items() if k not in ('password', 'secret', 'key', 'token', 'signature', 'pin')}
    _logger.info('%s %s', event, json.dumps(safe, default=str))

def storage():
    provider = active_storage_provider(is_production=IS_PRODUCTION)
    if provider == 'supabase':
        return get_storage_backend(UPLOAD, is_production=IS_PRODUCTION)
    return LocalPDFStorage(UPLOAD)

def validate_production_config():
    errors = []
    warnings = []
    if len((os.getenv('SECRET_KEY') or '').strip()) < 32:
        errors.append('SECRET_KEY must be set to at least 32 characters.')
    db_url = resolve_database_url()
    if not db_url:
        errors.append('DATABASE_URL (or POSTGRES_URL) must point to managed PostgreSQL (e.g., Neon).')
    elif not is_postgres_url(db_url):
        errors.append('DATABASE_URL must use a postgresql:// or postgres:// scheme in production.')
    try:
        prov = active_storage_provider(is_production=True)
        if prov != 'supabase':
            errors.append('STORAGE_PROVIDER must be supabase with private bucket credentials in production.')
    except RuntimeError as exc:
        errors.append(str(exc))
    cron_secret = (os.getenv('CRON_SECRET') or '').strip()
    if len(cron_secret) < 24:
        errors.append('CRON_SECRET must be set to at least 24 characters for scheduled cleanup endpoint.')
    if not (os.getenv('RAZORPAY_KEY_ID') or '').strip() or not (os.getenv('RAZORPAY_KEY_SECRET') or '').strip():
        warnings.append('RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET not set: online card/UPI checkout falls back to manual UPI verification.')
    elif not (os.getenv('RAZORPAY_WEBHOOK_SECRET') or '').strip():
        warnings.append('RAZORPAY_WEBHOOK_SECRET not set: automated webhook reconciliation endpoint will return 503.')
    return {'ok': len(errors) == 0, 'is_production': IS_PRODUCTION, 'errors': errors, 'warnings': warnings}

def db():
    if 'db' not in g:
        g.db = open_db_connection(ROOT)
    return g.db

@app.teardown_appcontext
def close(_):
    if 'db' in g:
        g.db.close()

_SCHEMA_INITIALIZED=False

def init():
    global _SCHEMA_INITIALIZED
    run_migrations(db())
    for name,value in [('pending_cash_order_limit','3'),('printer_bw_ppm','30'),('printer_color_ppm','12'),('binding_minutes','10'),('printer_paused_until','0'),('bw_page_price_paise',str(BW_PAGE_PRICE_PAISE)),('color_page_price_paise',str(COLOR_PAGE_PRICE_PAISE)),('a4_surcharge_paise','0'),('a3_multiplier_bps',str(A3_PRICE_MULTIPLIER*100)),('spiral_binding_price_paise',str(SPIRAL_BINDING_PRICE_PAISE)),('duplex_sheet_discount_paise','0'),('shop_open_time','00:00'),('shop_close_time','23:59'),('shop_temporarily_closed','0'),('shop_closure_reason',''),('printer_available','1'),('printer_note',''),('pdf_retention_hours','0'),('abandoned_pdf_retention_hours','168'),('allow_student_registration','1'),('allow_shopkeeper_applications','1'),('max_upload_documents',str(MAX_DOCUMENTS)),('max_upload_mb','20'),('max_pdf_pages',str(MAX_PDF_PAGES)),('global_max_pdf_retention_hours','720'),('support_email',''),('supports_binding','1'),('accepts_cash','1'),('accepts_upi','1'),('shop_specialty','')]:
        db().execute('INSERT OR IGNORE INTO app_settings(name,value) VALUES(?,?)',(name,value))
    db().execute('''INSERT OR IGNORE INTO print_queue(order_id)
        SELECT id FROM orders WHERE status IN ('Queued','Printing')
        AND (payment='Verified' OR (payment_method='Cash' AND cash_accepted=1)) ORDER BY id''')
    password=os.getenv('SHOP_PASSWORD')
    if password:
        db().execute('INSERT OR IGNORE INTO users(name,email,password,role) VALUES(?,?,?,?)',('Print Shop',os.getenv('SHOP_EMAIL','shop@campus.local').lower(),generate_password_hash(password),'shop'))
    shop_rows=db().execute("SELECT id,name,email FROM users WHERE role='shop' ORDER BY id ASC").fetchall()
    if db().execute('SELECT COUNT(*) FROM shops').fetchone()[0]==0:
        first_shop=shop_rows[0] if shop_rows else None
        cur=db().execute('INSERT INTO shops(owner_id,name,contact_email,upi_id) VALUES(?,?,?,?)',(first_shop['id'] if first_shop else None,first_shop['name'] if first_shop else 'Campus Print Shop',first_shop['email'] if first_shop else '',UPI))
        db().execute('INSERT OR IGNORE INTO shop_settings(shop_id,name,value) SELECT ?,name,value FROM app_settings',(cur.lastrowid,))
    for suser in shop_rows:
        has_shop=db().execute('SELECT id FROM shops WHERE owner_id=?',(suser['id'],)).fetchone()
        if not has_shop:
            unowned=db().execute('SELECT id FROM shops WHERE owner_id IS NULL ORDER BY id ASC LIMIT 1').fetchone()
            if unowned:
                db().execute("UPDATE shops SET owner_id=?, name=CASE WHEN name='Campus Print Shop' THEN ? ELSE name END, contact_email=CASE WHEN contact_email='' THEN ? ELSE contact_email END WHERE id=?",(suser['id'],suser['name'],suser['email'],unowned['id']))
                db().execute('INSERT OR IGNORE INTO shop_settings(shop_id,name,value) SELECT ?,name,value FROM app_settings',(unowned['id'],))
            else:
                cur=db().execute('INSERT INTO shops(owner_id,name,contact_email,upi_id) VALUES(?,?,?,?)',(suser['id'],suser['name'],suser['email'],UPI))
                db().execute('INSERT OR IGNORE INTO shop_settings(shop_id,name,value) SELECT ?,name,value FROM app_settings',(cur.lastrowid,))
    default_shop_row=db().execute('SELECT id FROM shops ORDER BY id ASC LIMIT 1').fetchone()
    if default_shop_row:
        default_sid=int(default_shop_row['id'])
        db().execute('UPDATE orders SET shop_id=? WHERE shop_id IS NULL',(default_sid,))
        db().execute('UPDATE complaints SET shop_id=COALESCE((SELECT o.shop_id FROM orders o WHERE o.id=complaints.order_id),?) WHERE shop_id IS NULL',(default_sid,))
    for srow in db().execute('SELECT id, qr_code_id FROM shops ORDER BY id ASC').fetchall():
        ensure_default_printer(int(srow['id']))
        if not srow['qr_code_id']:
            db().execute('UPDATE shops SET qr_code_id=? WHERE id=? AND qr_code_id IS NULL',(secrets.token_urlsafe(12),int(srow['id'])))
    db().commit()
    _SCHEMA_INITIALIZED=True

def ensure_local_schema_once():
    global _SCHEMA_INITIALIZED
    if not _SCHEMA_INITIALIZED and not IS_PRODUCTION and active_database_backend()=='sqlite':
        init()

def normalize_role(raw):
    value=(raw or '').strip().lower()
    return {'student':'student','shop':'shop','shopkeeper':'shop','admin':'admin','administrator':'admin'}.get(value)

def role_label(role):
    return {'student':'STUDENT','shop':'SHOPKEEPER','admin':'ADMIN'}.get(role,(role or 'UNKNOWN').upper())

def dashboard_endpoint(role):
    if role=='admin': return 'admin_dashboard'
    if role=='shop': return 'shop'
    return 'student'

def clean_profile_text(value,max_len):
    text=(value or '').strip()
    if len(text)>max_len or any(ord(ch)<32 for ch in text): return None
    return text

def valid_user_fields(name,email,password):
    valid_name=1<=len(name)<=100 and not any(ord(ch)<32 for ch in name)
    valid_email=len(email)<=254 and re.fullmatch(r'^[^@\s]+@[^@\s]+\.[^@\s]+$',email) is not None
    valid_pw=8<=len(password)<=128
    return valid_name and valid_email and valid_pw

def log_account_audit(target_user_id,action,details='',actor_id=None,actor_role=None):
    if actor_id is None and has_request_context():
        actor_id=session.get('uid')
    if actor_role is None:
        actor_role=(session.get('role') if has_request_context() else None) or 'system'
    db().execute('INSERT INTO account_audit_logs(target_user_id,actor_id,actor_role,action,details) VALUES(?,?,?,?,?)',(target_user_id,actor_id,actor_role,action,(details or '')[:250]))

def ensure_default_printer(shop_id):
    if not shop_id: return None
    existing=db().execute('SELECT * FROM printers WHERE shop_id=? ORDER BY id ASC LIMIT 1',(shop_id,)).fetchone()
    if existing: return existing
    bw_ppm=30; color_ppm=12
    row_bw=db().execute("SELECT value FROM shop_settings WHERE shop_id=? AND name='printer_bw_ppm'",(shop_id,)).fetchone()
    row_col=db().execute("SELECT value FROM shop_settings WHERE shop_id=? AND name='printer_color_ppm'",(shop_id,)).fetchone()
    try:
        if row_bw: bw_ppm=min(200,max(1,int(row_bw['value'])))
    except (TypeError,ValueError): pass
    try:
        if row_col: color_ppm=min(200,max(1,int(row_col['value'])))
    except (TypeError,ValueError): pass
    cur=db().execute('''INSERT INTO printers(shop_id,name,supports_bw,supports_color,supports_a4,supports_a3,supports_duplex,bw_ppm,color_ppm,status,status_note,is_active)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,1)''',(shop_id,'Primary Printer',1,1,1,1,1,bw_ppm,color_ppm,'available',''))
    return db().execute('SELECT * FROM printers WHERE id=?',(cur.lastrowid,)).fetchone()

def seed_shop_settings(shop_id):
    db().execute('INSERT OR IGNORE INTO shop_settings(shop_id,name,value) SELECT ?,name,value FROM app_settings',(shop_id,))
    ensure_default_printer(shop_id)

def ensure_shop_for_owner(uid):
    existing=db().execute('SELECT * FROM shops WHERE owner_id=?',(uid,)).fetchone()
    if existing: return existing
    user=db().execute('SELECT id,name,email,role FROM users WHERE id=?',(uid,)).fetchone()
    if not user or user['role']!='shop': return None
    unowned=db().execute('SELECT * FROM shops WHERE owner_id IS NULL ORDER BY id ASC LIMIT 1').fetchone()
    earliest_unassigned=db().execute("SELECT id FROM users WHERE role='shop' AND id NOT IN (SELECT owner_id FROM shops WHERE owner_id IS NOT NULL) ORDER BY id ASC LIMIT 1").fetchone()
    if unowned and earliest_unassigned and int(earliest_unassigned['id'])==int(uid):
        db().execute("UPDATE shops SET owner_id=?, name=CASE WHEN name='Campus Print Shop' THEN ? ELSE name END, contact_email=CASE WHEN contact_email='' THEN ? ELSE contact_email END WHERE id=?",(uid,user['name'],user['email'],unowned['id']))
        seed_shop_settings(unowned['id'])
        db().commit()
        return db().execute('SELECT * FROM shops WHERE id=?',(unowned['id'],)).fetchone()
    if earliest_unassigned and int(earliest_unassigned['id'])<int(uid):
        ensure_shop_for_owner(earliest_unassigned['id'])
    cur=db().execute('INSERT INTO shops(owner_id,name,contact_email,upi_id,qr_code_id) VALUES(?,?,?,?,?)',(uid,user['name'],user['email'],UPI,secrets.token_urlsafe(12)))
    seed_shop_settings(cur.lastrowid)
    db().commit()
    return db().execute('SELECT * FROM shops WHERE id=?',(cur.lastrowid,)).fetchone()

def global_setting(name,default=None):
    row=db().execute('SELECT value FROM app_settings WHERE name=?',(name,)).fetchone()
    return row['value'] if row else default

def set_global_setting(name,value):
    db().execute('INSERT INTO app_settings(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value',(name,str(value)))

def platform_settings():
    defaults={
        'allow_student_registration':1,
        'allow_shopkeeper_applications':1,
        'max_upload_documents':MAX_DOCUMENTS,
        'max_upload_mb':MAX_PDF_BYTES//(1024*1024),
        'max_pdf_pages':MAX_PDF_PAGES,
        'global_max_pdf_retention_hours':720,
        'support_email':'',
    }
    if not has_app_context(): return dict(defaults)
    cfg=dict(defaults)
    for k in ('allow_student_registration','allow_shopkeeper_applications'):
        cfg[k]=1 if global_setting(k,'1')=='1' else 0
    for k,lo,hi in [('max_upload_documents',1,20),('max_upload_mb',1,20),('max_pdf_pages',1,2000),('global_max_pdf_retention_hours',0,720)]:
        try: cfg[k]=min(hi,max(lo,int(global_setting(k,str(defaults[k])))))
        except (TypeError,ValueError): cfg[k]=defaults[k]
    cfg['support_email']=(global_setting('support_email','') or '').strip()
    return cfg

def active_announcements(role=None):
    if not has_app_context(): return []
    if role in ('student','shop','admin'):
        return db().execute("SELECT id,title,message,audience,created FROM announcements WHERE is_active=1 AND (audience='all' OR audience=?) ORDER BY id DESC LIMIT 3",(role,)).fetchall()
    return db().execute("SELECT id,title,message,audience,created FROM announcements WHERE is_active=1 AND audience='all' ORDER BY id DESC LIMIT 3").fetchall()

def active_shops_list():
    for suser in db().execute("SELECT id FROM users WHERE role='shop' AND status='active' ORDER BY id ASC").fetchall():
        ensure_shop_for_owner(suser['id'])
    return db().execute("SELECT s.* FROM shops s LEFT JOIN users u ON u.id=s.owner_id WHERE COALESCE(s.is_active,1)=1 AND (s.owner_id IS NULL OR u.status='active') ORDER BY s.id ASC").fetchall()

def default_shop():
    shops=active_shops_list()
    if shops: return shops[0]
    row=db().execute('SELECT * FROM shops ORDER BY id ASC LIMIT 1').fetchone()
    if row: return row
    cur=db().execute("INSERT INTO shops(name,upi_id,qr_code_id) VALUES('Campus Print Shop',?,?)",(UPI,secrets.token_urlsafe(12)))
    seed_shop_settings(cur.lastrowid)
    db().commit()
    return db().execute('SELECT * FROM shops WHERE id=?',(cur.lastrowid,)).fetchone()

def current_shop():
    if not has_request_context() or not session.get('uid') or session.get('role')!='shop':
        return None
    return ensure_shop_for_owner(session['uid'])

def shop_by_id(sid):
    if not sid: return None
    return db().execute('SELECT * FROM shops WHERE id=?',(int(sid),)).fetchone()

def default_shop_id():
    s=default_shop()
    return int(s['id']) if s else 1

def effective_shop_id(row):
    sid=row['shop_id'] if row and 'shop_id' in row.keys() else None
    return int(sid) if sid is not None else default_shop_id()

def resolve_student_shop(raw_shop_id=None):
    raw=(str(raw_shop_id).strip() if raw_shop_id is not None else '')
    if not raw: return default_shop()
    if not raw.isdigit() or int(raw)<=0:
        raise ValueError('Select a valid print shop.')
    target=db().execute("SELECT s.* FROM shops s LEFT JOIN users u ON u.id=s.owner_id WHERE s.id=? AND COALESCE(s.is_active,1)=1 AND (s.owner_id IS NULL OR u.status='active')",(int(raw),)).fetchone()
    if not target:
        raise ValueError('Selected print shop is unavailable.')
    return target

def log_shop_audit(shop_id,event_type,details='',actor_id=None):
    if actor_id is None and has_request_context():
        actor_id=session.get('uid')
    db().execute('INSERT INTO shop_audit_logs(shop_id,actor_id,event_type,details) VALUES(?,?,?,?)',(shop_id,actor_id,event_type,(details or '')[:250]))

@app.before_request
def protect():
    ensure_local_schema_once()
    if request.endpoint in ('razorpay_webhook', 'cron_cleanup_pdfs'): return
    if request.method in ('POST','PUT','PATCH','DELETE') and (not session.get('csrf') or not secrets.compare_digest(session['csrf'],request.form.get('csrf',''))):
        g.csrf_failed = True
        abort(400, description='Your form session expired or changed in another tab. Refresh the page and submit again.')
    if session.get('uid') and request.endpoint not in ('static','health','healthz','manifest_json','service_worker','offline_page'):
        u=db().execute('SELECT id,name,role,status,password_changed_at FROM users WHERE id=?',(session['uid'],)).fetchone()
        if not u or u['status']!='active':
            status=u['status'] if u else 'missing'
            session.clear()
            if status=='suspended': flash('Your account has been suspended. Contact an administrator.')
            elif status=='pending_approval': flash('Your shopkeeper account is awaiting administrator approval.')
            elif status=='deleted': flash('This account has been deleted.')
            return redirect(url_for('login'))
        if int(u['password_changed_at'] or 0) > int(session.get('issued_at') or 0):
            session.clear()
            flash('Your password was changed. Please sign in again.')
            return redirect(url_for('login'))
        session['name']=u['name']
        session['role']=u['role']

@app.errorhandler(400)
def handle_bad_request(err):
    message=getattr(err,'description',None) or 'Invalid request. Check your form inputs and try again.'
    csrf_expired=bool(getattr(g,'csrf_failed',False))
    wants_json=(
        request.path in ('/orders/quote','/orders/compare','/api/uploads/presign','/api/uploads/validate','/shop/pickup/scan-qr','/student/qr/scan','/api/locations/shops','/api/locations/search','/api/locations/reverse','/notifications/push/subscribe','/notifications/push/unsubscribe')
        or request.path.endswith(('/gateway/order','/gateway/status'))
        or request.accept_mimetypes['application/json'] > request.accept_mimetypes['text/html']
    )
    if wants_json:
        return {'error':message,'csrf_expired':csrf_expired},400
    role=session.get('role') if session.get('uid') else None
    if role=='admin': back_url=url_for('admin_dashboard')
    elif role=='shop': back_url=url_for('shop')
    elif role=='student': back_url=url_for('student')
    else: back_url=url_for('login')
    return render_template('bad_request.html',error_message=message,csrf_expired=csrf_expired,back_url=back_url),400

@app.errorhandler(403)
def handle_forbidden(_err):
    if request.accept_mimetypes['application/json'] > request.accept_mimetypes['text/html']:
        return {'error':'Forbidden'},403
    return render_template('bad_request.html',error_message='Access forbidden for your account role.',csrf_expired=False,back_url=url_for('login')),403

@app.errorhandler(413)
def handle_payload_too_large(_err):
    msg='Upload exceeds server request size limit. Use direct upload or smaller PDFs.'
    wants_json=(
        request.path in ('/orders/quote','/orders/compare','/api/uploads/presign','/api/uploads/validate')
        or request.accept_mimetypes['application/json'] > request.accept_mimetypes['text/html']
    )
    if wants_json:
        return {'error':msg},413
    return render_template('bad_request.html',error_message=msg,csrf_expired=False,back_url=url_for('student')),413

@app.errorhandler(500)
def handle_internal_error(err):
    log_event('unhandled_internal_error',path=request.path,error_type=type(err).__name__)
    if request.accept_mimetypes['application/json'] > request.accept_mimetypes['text/html']:
        return {'error':'An internal server error occurred.'},500
    return render_template('bad_request.html',error_message='Something went wrong processing that request. Please try again.',csrf_expired=False,back_url='/'),500

@app.after_request
def security_headers(response):
    response.headers.setdefault('X-Content-Type-Options','nosniff')
    response.headers.setdefault('X-Frame-Options','SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy','strict-origin-when-cross-origin')
    response.headers.setdefault('Permissions-Policy','geolocation=(self), microphone=(), camera=(self)')
    if IS_PRODUCTION and (request.is_secure or request.headers.get('X-Forwarded-Proto','')=='https'):
        response.headers.setdefault('Strict-Transport-Security','max-age=31536000; includeSubDomains')
    supa_origin=(os.getenv('SUPABASE_URL') or '').strip().rstrip('/')
    connect_extra=f' {supa_origin}' if supa_origin.startswith('https://') else ''
    response.headers.setdefault('Content-Security-Policy',f"default-src 'self'; script-src 'self' https://checkout.razorpay.com https://*.razorpay.com; style-src 'self' 'unsafe-inline' https://checkout.razorpay.com https://*.razorpay.com; font-src 'self' data: https://*.razorpay.com; img-src 'self' data: blob: https://tile.openstreetmap.org https://*.tile.openstreetmap.org https://*.razorpay.com; frame-src 'self' blob: https://api.razorpay.com https://checkout.razorpay.com https://*.razorpay.com; media-src 'self' blob:; connect-src 'self'{connect_extra} https://api.razorpay.com https://checkout.razorpay.com https://lumberjack.razorpay.com https://*.razorpay.com; worker-src 'self'; manifest-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'")
    if session.get('uid'):
        response.headers.setdefault('Cache-Control','private, no-store')
    if has_app_context() and getattr(g,'_pending_pushes',None):
        try:
            flush_pending_pushes()
        except Exception:
            pass
    return response

@app.context_processor
def context():
    if 'csrf' not in session: session['csrf']=secrets.token_hex(24)
    ctx_shop_id=None
    if has_request_context() and session.get('uid'):
        if session.get('role')=='shop':
            cur_shop=current_shop()
            ctx_shop_id=cur_shop['id'] if cur_shop else None
        elif session.get('role')=='student':
            raw_sid=(request.args.get('shop_id') or '').strip()
            if raw_sid.isdigit():
                try: ctx_shop_id=resolve_student_shop(raw_sid)['id']
                except ValueError: ctx_shop_id=default_shop()['id']
    role_now=session.get('role') if (has_request_context() and session.get('uid')) else None
    gw_cfg=gateway_config()
    gateway_info={'enabled':gw_cfg['enabled'],'mode':gw_cfg['mode'],'is_test':gw_cfg['mode']=='sandbox'}
    return dict(csrf=session['csrf'], states=STATES, money=money, pricing=pricing_config(ctx_shop_id), rate_label=rate_label, multiplier_label=multiplier_label, refund_status=order_refund_status, role_label=role_label, announcements=active_announcements(role_now), platform_cfg=platform_settings(), gateway_info=gateway_info, map_cfg=map_client_config())

def client_actor():
    return request.remote_addr or 'local'

def is_rate_limited(scope,actor,limit,window,now=None):
    now=int(time.time() if now is None else now)
    cutoff=now-window
    count=db().execute('SELECT COUNT(*) FROM rate_limits WHERE scope=? AND actor=? AND ts>?',(scope,actor,cutoff)).fetchone()[0]
    return count>=limit

def record_rate_event(scope,actor,window,now=None):
    now=int(time.time() if now is None else now)
    db().execute('DELETE FROM rate_limits WHERE scope=? AND ts<=?',(scope,now-window))
    db().execute('INSERT INTO rate_limits(scope,actor,ts) VALUES(?,?,?)',(scope,actor,now))

def abort_rate_limited(retry_after,message='Too many requests. Please wait before trying again.'):
    wants_json=request.path=='/orders/quote' or request.accept_mimetypes.best=='application/json'
    resp=make_response({'error':message} if wants_json else message,429)
    resp.headers['Retry-After']=str(max(1,int(retry_after)))
    return resp

def log_order_audit(order_id,event_type,old_status=None,new_status=None,old_payment=None,new_payment=None,amount_paise=None,details='',actor_id=None,actor_role=None):
    if actor_id is None and has_request_context():
        actor_id=session.get('uid')
    if actor_role is None:
        actor_role=(session.get('role') if has_request_context() else None) or 'system'
    db().execute('''INSERT INTO order_audit_logs(order_id,actor_id,actor_role,event_type,old_status,new_status,old_payment,new_payment,amount_paise,details)
        VALUES(?,?,?,?,?,?,?,?,?,?)''',(order_id,actor_id,actor_role,event_type,old_status,new_status,old_payment,new_payment,amount_paise,(details or '')[:250]))

def auth(*roles):
    allowed=set(roles)
    def decorate(fn):
        @wraps(fn)
        def wrapped(*a,**kw):
            uid=session.get('uid')
            if not uid: return redirect(url_for('login'))
            u=db().execute('SELECT id,name,role,status FROM users WHERE id=?',(uid,)).fetchone()
            if not u or u['status']!='active':
                status=u['status'] if u else 'missing'
                session.clear()
                if status=='suspended': flash('Your account has been suspended. Contact an administrator.')
                elif status=='pending_approval': flash('Your shopkeeper account is awaiting administrator approval.')
                elif status=='deleted': flash('This account has been deleted.')
                return redirect(url_for('login'))
            session['name']=u['name']
            session['role']=u['role']
            if u['role'] not in allowed: abort(403)
            return fn(*a,**kw)
        return wrapped
    return decorate

@app.route('/')
def home():
    if session.get('uid'): return redirect(url_for(dashboard_endpoint(session.get('role'))))
    return render_template('auth.html',register=False,shop_register=False,selected_role='')

@app.route('/register',methods=['GET','POST'])
def register():
    if request.method=='POST':
        if not platform_settings()['allow_student_registration']:
            flash('Student self-registration is currently disabled by an administrator.')
            return render_template('auth.html',register=True,shop_register=False,selected_role='student'),403
        requested_role=(request.form.get('role') or '').strip().lower()
        if requested_role not in ('','student'): abort(403)
        name=request.form.get('name','').strip(); email=request.form.get('email','').strip().lower(); password=request.form.get('password','')
        college=clean_profile_text(request.form.get('college',''),120)
        department=clean_profile_text(request.form.get('department',''),120)
        roll_number=clean_profile_text(request.form.get('roll_number',''),50)
        if not valid_user_fields(name,email,password) or college is None or department is None or roll_number is None:
            flash('Enter a name (max 100 chars), valid email, optional academic profile fields and password of 8–128 characters.')
        else:
            try:
                cur=db().execute("INSERT INTO users(name,email,password,role,status,created,college,department,roll_number) VALUES(?,?,?,'student','active',CURRENT_TIMESTAMP,?,?,?)",(name,email,generate_password_hash(password),college,department,roll_number))
                log_account_audit(cur.lastrowid,'student_registered',email,actor_id=cur.lastrowid,actor_role='student')
                db().commit()
                flash('Account created. Sign in.'); return redirect(url_for('login'))
            except DB_INTEGRITY_ERRORS: db().rollback(); flash('Email already registered.')
    return render_template('auth.html',register=True,shop_register=False,selected_role='student')

@app.route('/register/shopkeeper',methods=['GET','POST'])
def register_shopkeeper():
    if request.method=='POST':
        if not platform_settings()['allow_shopkeeper_applications']:
            flash('Shopkeeper self-applications are currently disabled by an administrator.')
            return render_template('auth.html',register=False,shop_register=True,selected_role='shop'),403
        requested_role=(request.form.get('role') or '').strip().lower()
        if requested_role not in ('','shop','shopkeeper'): abort(403)
        name=request.form.get('name','').strip(); email=request.form.get('email','').strip().lower(); password=request.form.get('password','')
        if not valid_user_fields(name,email,password): flash('Enter a shop name (max 100 chars), valid email and password of 8–128 characters.')
        else:
            try:
                cur=db().execute("INSERT INTO users(name,email,password,role,status,created) VALUES(?,?,?,'shop','pending_approval',CURRENT_TIMESTAMP)",(name,email,generate_password_hash(password)))
                log_account_audit(cur.lastrowid,'shopkeeper_requested',email,actor_id=cur.lastrowid,actor_role='shop')
                db().commit()
                flash('Shopkeeper account request submitted. An administrator must approve your account before you can sign in.')
                return redirect(url_for('login'))
            except DB_INTEGRITY_ERRORS: db().rollback(); flash('Email already registered.')
    return render_template('auth.html',register=False,shop_register=True,selected_role='shop')

@app.route('/register/admin',methods=['GET','POST'])
def register_admin_blocked():
    abort(403)

def handle_login(route_role=None):
    expected_role=route_role
    if request.method=='POST':
        form_role=(request.form.get('role') or '').strip()
        if form_role:
            normalized_form_role=normalize_role(form_role)
            if not normalized_form_role: abort(400)
            if expected_role and normalized_form_role!=expected_role: abort(403)
            expected_role=normalized_form_role
        email=request.form.get('email','').strip().lower()
        password=request.form.get('password','')
        ip=client_actor()
        limit=max(1,int(app.config.get('LOGIN_RATE_LIMIT',5)))
        window=max(1,int(app.config.get('LOGIN_RATE_WINDOW',300)))
        if is_rate_limited('login_fail',ip,limit*2,window) or (email and is_rate_limited('login_fail',f'{ip}:{email}',limit,window)):
            return abort_rate_limited(window,'Too many failed login attempts. Please try again later.')
        u=db().execute('SELECT * FROM users WHERE email=?',(email,)).fetchone()
        if len(password)<=128 and u and check_password_hash(u['password'],password):
            if expected_role and u['role']!=expected_role:
                record_rate_event('login_fail',ip,window)
                if email: record_rate_event('login_fail',f'{ip}:{email}',window)
                db().commit()
                flash(f'These credentials do not belong to a {role_label(expected_role)} account.')
                return render_template('auth.html',register=False,shop_register=False,selected_role=expected_role or ''),403
            if u['status']=='suspended':
                flash('This account is suspended. Contact an administrator.')
                return render_template('auth.html',register=False,shop_register=False,selected_role=expected_role or ''),403
            if u['status']=='deleted':
                flash('This account has been deleted.')
                return render_template('auth.html',register=False,shop_register=False,selected_role=expected_role or ''),403
            if u['status']!='active':
                flash('This shopkeeper account is pending administrator approval.')
                return render_template('auth.html',register=False,shop_register=False,selected_role=expected_role or ''),403
            session.clear(); session.permanent=True
            session.update(uid=u['id'],role=u['role'],name=u['name'],csrf=secrets.token_hex(24),issued_at=int(time.time()*1000))
            return redirect(url_for(dashboard_endpoint(u['role'])))
        if not u:
            check_password_hash(DUMMY_PASSWORD_HASH,password[:128])
        record_rate_event('login_fail',ip,window)
        if email: record_rate_event('login_fail',f'{ip}:{email}',window)
        db().commit()
        flash('Invalid credentials.')
    return render_template('auth.html',register=False,shop_register=False,selected_role=expected_role or '')

@app.route('/login',methods=['GET','POST'])
def login():
    return handle_login()

@app.route('/login/<role_slug>',methods=['GET','POST'])
def login_by_role(role_slug):
    role=normalize_role(role_slug)
    if not role: abort(404)
    return handle_login(role)

@app.post('/logout')
def logout():
    uid=session.get('uid')
    if uid:
        try:
            db().execute('UPDATE push_subscriptions SET is_active=0, updated=CURRENT_TIMESTAMP WHERE user_id=?',(uid,))
            db().commit()
        except Exception:
            db().rollback()
    session.clear()
    response=redirect(url_for('home'))
    response.headers['Cache-Control']='private, no-store'
    return response

def pricing_config(shop_id=None):
    defaults={
        'bw_page_price_paise':BW_PAGE_PRICE_PAISE,
        'color_page_price_paise':COLOR_PAGE_PRICE_PAISE,
        'a4_surcharge_paise':0,
        'a3_multiplier_bps':A3_PRICE_MULTIPLIER*100,
        'spiral_binding_price_paise':SPIRAL_BINDING_PRICE_PAISE,
        'duplex_sheet_discount_paise':0,
    }
    if not has_app_context(): return dict(defaults)
    config={}
    for name,default in defaults.items():
        try: config[name]=int(setting(name,str(default),shop_id=shop_id))
        except (TypeError,ValueError): config[name]=default
    config['bw_page_price_paise']=min(50000,max(1,config['bw_page_price_paise']))
    config['color_page_price_paise']=min(100000,max(1,config['color_page_price_paise']))
    config['a4_surcharge_paise']=min(50000,max(0,config['a4_surcharge_paise']))
    config['a3_multiplier_bps']=min(1000,max(100,config['a3_multiplier_bps']))
    config['spiral_binding_price_paise']=min(200000,max(0,config['spiral_binding_price_paise']))
    config['duplex_sheet_discount_paise']=min(50000,max(0,config['duplex_sheet_discount_paise']))
    return config

def shop_service_config(shop_id=None):
    defaults={'supports_binding':True,'accepts_cash':True,'accepts_upi':True,'shop_specialty':''}
    if not has_app_context(): return dict(defaults)
    return {
        'supports_binding':setting('supports_binding','1',shop_id=shop_id)!='0',
        'accepts_cash':setting('accepts_cash','1',shop_id=shop_id)!='0',
        'accepts_upi':setting('accepts_upi','1',shop_id=shop_id)!='0',
        'shop_specialty':(setting('shop_specialty','',shop_id=shop_id) or '').strip(),
    }

def shop_capability_summary(shop_id):
    svc=shop_service_config(shop_id)
    rates=pricing_config(shop_id)
    rows=db().execute('SELECT supports_bw,supports_color,supports_a4,supports_a3,supports_duplex FROM printers WHERE shop_id=? AND is_active=1',(int(shop_id),)).fetchall()
    return {
        'supports_bw':any(int(r['supports_bw']) for r in rows),
        'supports_color':any(int(r['supports_color']) for r in rows),
        'supports_a4':any(int(r['supports_a4']) for r in rows),
        'supports_a3':any(int(r['supports_a3']) for r in rows),
        'supports_duplex':any(int(r['supports_duplex']) for r in rows),
        'supports_binding':svc['supports_binding'],
        'accepts_cash':svc['accepts_cash'],
        'accepts_upi':svc['accepts_upi'],
        'shop_specialty':svc['shop_specialty'],
        'bw_page_price_paise':rates['bw_page_price_paise'],
        'color_page_price_paise':rates['color_page_price_paise'],
        'spiral_binding_price_paise':rates['spiral_binding_price_paise'],
    }

def rate_label(paise):
    return str(paise//100) if paise%100==0 else money(paise)

def multiplier_label(bps):
    return str(bps//100) if bps%100==0 else f'{bps/100:.2f}'.rstrip('0').rstrip('.')

def effective_page_rate_paise(mode,paper_size='A4',rates=None,shop_id=None):
    rates=rates or pricing_config(shop_id)
    base_rate=rates['bw_page_price_paise'] if mode=='bw' else rates['color_page_price_paise']
    if paper_size=='A3':
        return (base_rate*rates['a3_multiplier_bps']+50)//100
    return base_rate+rates['a4_surcharge_paise']

def price_breakdown(pages,copies,mode,binding,paper_size='A4',rates=None,sidedness='single',sheets_saved=0,shop_id=None):
    rates=rates or pricing_config(shop_id)
    effective_page_rate=effective_page_rate_paise(mode,paper_size=paper_size,rates=rates,shop_id=shop_id)
    page_charge=pages*copies*effective_page_rate
    if sidedness=='double' and sheets_saved>0 and rates.get('duplex_sheet_discount_paise',0)>0:
        page_charge=max(0,page_charge-int(sheets_saved)*int(rates['duplex_sheet_discount_paise']))
    binding_charge=rates['spiral_binding_price_paise']*copies if binding=='spiral' else 0
    return page_charge,binding_charge

def price(pages,copies,mode,binding,paper_size='A4',shop_id=None):
    return sum(price_breakdown(pages,copies,mode,binding,paper_size,shop_id=shop_id))

def paper_requirements(documents,copies):
    """Return sheet counts, keeping each document's duplex sides together."""
    copies=int(copies)
    single=sum(int(doc['selected_pages'])*copies for doc in documents)
    double=sum(((int(doc['selected_pages'])+1)//2)*copies for doc in documents)
    return {'single_sided_sheets':single,'double_sided_sheets':double,'sheets_saved':single-double}

def completed_paper_savings(orders,documents_by_order):
    return sum(
        paper_requirements(documents_by_order.get(order['id']) or [{'selected_pages':order['selected_pages']}],order['copies'])['sheets_saved']
        for order in orders
        if order['status'] in ('Ready','Collected') and order['sidedness']=='double'
    )

def setting(name,default=None,shop_id=None):
    if shop_id is None and has_app_context():
        if has_request_context() and session.get('uid') and session.get('role')=='shop':
            cur=current_shop()
            shop_id=cur['id'] if cur else None
        if shop_id is None:
            row_shop=db().execute('SELECT id FROM shops ORDER BY id ASC LIMIT 1').fetchone()
            shop_id=row_shop['id'] if row_shop else None
    if shop_id is not None:
        row=db().execute('SELECT value FROM shop_settings WHERE shop_id=? AND name=?',(shop_id,name)).fetchone()
        if row: return row['value']
    row=db().execute('SELECT value FROM app_settings WHERE name=?',(name,)).fetchone()
    return row['value'] if row else default

def set_shop_setting(shop_id,name,value):
    db().execute('INSERT INTO shop_settings(shop_id,name,value) VALUES(?,?,?) ON CONFLICT(shop_id,name) DO UPDATE SET value=excluded.value',(shop_id,name,str(value)))

def money(paise):
    sign='-' if paise<0 else ''
    paise=abs(int(paise))
    return f'{sign}{paise//100}.{paise%100:02d}'

def shop_hours_config(shop_id=None):
    time_re=re.compile(r'^(?:[01]\d|2[0-3]):[0-5]\d$')
    open_time=setting('shop_open_time','00:00',shop_id=shop_id) or '00:00'
    close_time=setting('shop_close_time','23:59',shop_id=shop_id) or '23:59'
    if not time_re.fullmatch(open_time) or not time_re.fullmatch(close_time) or open_time==close_time:
        open_time,close_time='00:00','23:59'
    temporarily_closed=1 if setting('shop_temporarily_closed','0',shop_id=shop_id)=='1' else 0
    closure_reason=(setting('shop_closure_reason','',shop_id=shop_id) or '').strip()
    return {'open_time':open_time,'close_time':close_time,'temporarily_closed':temporarily_closed,'closure_reason':closure_reason}

def shop_open_state(now=None,shop_id=None):
    now=int(time.time() if now is None else now)
    hours=shop_hours_config(shop_id=shop_id)
    if hours['temporarily_closed']:
        note=f"Temporarily closed · {hours['closure_reason']}" if hours['closure_reason'] else 'Temporarily closed'
        return False,note
    open_t,close_t=hours['open_time'],hours['close_time']
    if (open_t,close_t)==('00:00','23:59'): return True,None
    hm=time.strftime('%H:%M',time.localtime(now))
    is_open=(open_t<=hm<close_t) if open_t<close_t else (hm>=open_t or hm<close_t)
    if is_open: return True,f'{open_t}–{close_t}'
    return False,f'Closed · Hours {open_t}–{close_t}'

def queue_config(shop_id=None):
    defaults={'printer_bw_ppm':30,'printer_color_ppm':12,'binding_minutes':10,'printer_paused_until':0,'printer_available':1}
    config={}
    for name,default in defaults.items():
        try: config[name]=int(setting(name,str(default),shop_id=shop_id))
        except (TypeError,ValueError): config[name]=default
    config['printer_bw_ppm']=min(120,max(1,config['printer_bw_ppm']))
    config['printer_color_ppm']=min(120,max(1,config['printer_color_ppm']))
    config['binding_minutes']=min(240,max(0,config['binding_minutes']))
    config['printer_paused_until']=max(0,config['printer_paused_until'])
    config['printer_available']=1 if config['printer_available'] else 0
    config['printer_note']=(setting('printer_note','',shop_id=shop_id) or '').strip()
    return config

def parse_coordinates(lat_raw,lng_raw):
    lat_s=(lat_raw or '').strip()
    lng_s=(lng_raw or '').strip()
    if not lat_s and not lng_s:
        return None,None
    if not lat_s or not lng_s:
        raise ValueError('Provide both latitude and longitude, or leave both blank.')
    try:
        lat=float(lat_s); lng=float(lng_s)
    except ValueError as exc:
        raise ValueError('Latitude and longitude must be valid decimal numbers.') from exc
    if not (-90.0<=lat<=90.0) or not (-180.0<=lng<=180.0) or lat!=lat or lng!=lng:
        raise ValueError('Latitude must be between -90 and 90 and longitude between -180 and 180.')
    return round(lat,6),round(lng,6)

class GeocodingError(Exception):
    pass

_GEOCODE_CACHE={}
_GEOCODE_LAST_TS=0.0
_GEOCODE_CACHE_TTL=3600

def geocoding_config():
    provider=(os.getenv('GEOCODING_PROVIDER','nominatim') or 'nominatim').strip().lower()
    if provider not in ('nominatim','photon','locationiq','custom','disabled'):
        provider='nominatim'
    base_url=(os.getenv('GEOCODING_BASE_URL','') or '').strip().rstrip('/')
    if not base_url:
        if provider=='nominatim': base_url='https://nominatim.openstreetmap.org'
        elif provider=='photon': base_url='https://photon.komoot.io'
        elif provider=='locationiq': base_url='https://us1.locationiq.com'
    api_key=(os.getenv('GEOCODING_API_KEY','') or '').strip()
    ua=(os.getenv('GEOCODING_USER_AGENT','CampusPrint/1.0') or 'CampusPrint/1.0').strip()
    contact=(os.getenv('GEOCODING_CONTACT_EMAIL','') or '').strip()
    if contact and contact not in ua:
        ua=f'{ua} ({contact})'
    try:
        min_ms=int(os.getenv('GEOCODING_MIN_INTERVAL_MS','1100' if provider=='nominatim' else '250'))
    except (TypeError,ValueError):
        min_ms=1100 if provider=='nominatim' else 250
    if provider=='nominatim':
        min_ms=max(1000,min_ms)
    else:
        min_ms=max(0,min_ms)
    enabled=(provider!='disabled') and bool(base_url) and (provider!='locationiq' or bool(api_key))
    # Public Nominatim usage policy strictly disallows autocomplete requests.
    allow_autocomplete=False if provider=='nominatim' else (enabled and os.getenv('GEOCODING_ALLOW_AUTOCOMPLETE','0')=='1' and provider in ('photon','locationiq','custom'))
    attribution='© OpenStreetMap contributors'
    if provider=='locationiq':
        attribution='Search © LocationIQ · Map data © OpenStreetMap contributors'
    elif provider=='photon':
        attribution='Search © Photon · Map data © OpenStreetMap contributors'
    elif provider=='nominatim':
        attribution='Search © Nominatim · Map data © OpenStreetMap contributors'
    return {
        'provider':provider,
        'base_url':base_url,
        'api_key':api_key,
        'user_agent':ua,
        'contact_email':contact,
        'min_interval_ms':min_ms,
        'enabled':enabled,
        'allow_autocomplete':allow_autocomplete,
        'attribution':attribution,
    }

def map_client_config():
    cfg=geocoding_config()
    tile_url=(os.getenv('MAP_TILE_URL','https://tile.openstreetmap.org/{z}/{x}/{y}.png') or 'https://tile.openstreetmap.org/{z}/{x}/{y}.png').strip()
    return {
        'tile_url':tile_url,
        'attribution':'© OpenStreetMap contributors',
        'search_attribution':cfg['attribution'],
        'external_enabled':cfg['enabled'],
        'external_autocomplete':cfg['allow_autocomplete'],
        'provider':cfg['provider'],
    }

def geocode_http_json(url,headers=None):
    req_headers={'Accept':'application/json','User-Agent':headers.get('User-Agent','CampusPrint/1.0') if headers else 'CampusPrint/1.0'}
    req=urllib.request.Request(url,headers=req_headers,method='GET')
    try:
        with urllib.request.urlopen(req,timeout=8) as resp:
            raw=resp.read(256*1024).decode('utf-8')
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raise GeocodingError(f'Address lookup service returned HTTP {exc.code}. Plot your location manually on the map.') from exc
    except (urllib.error.URLError,OSError,ValueError,UnicodeDecodeError) as exc:
        raise GeocodingError('Address lookup service is unavailable. You can still select a registered shop, click the map, or enter coordinates.') from exc

def _geocode_throttle(min_interval_ms):
    global _GEOCODE_LAST_TS
    if min_interval_ms<=0:
        return
    now=time.monotonic()
    wait_s=(min_interval_ms/1000.0)-(now-_GEOCODE_LAST_TS)
    if wait_s>0:
        time.sleep(min(wait_s,2.0))
    _GEOCODE_LAST_TS=time.monotonic()

def _geocode_cache_get(key):
    entry=_GEOCODE_CACHE.get(key)
    if not entry:
        return None
    ts,val=entry
    if time.time()-ts>_GEOCODE_CACHE_TTL:
        _GEOCODE_CACHE.pop(key,None)
        return None
    return val

def _geocode_cache_set(key,val):
    if len(_GEOCODE_CACHE)>=256:
        oldest=min(_GEOCODE_CACHE.items(),key=lambda kv:kv[1][0])[0]
        _GEOCODE_CACHE.pop(oldest,None)
    _GEOCODE_CACHE[key]=(time.time(),val)

def _format_photon_label(props):
    parts=[]
    for k in ('name','street','housenumber','district','suburb','city','town','village','state','postcode','country'):
        v=props.get(k)
        if v and str(v) not in parts:
            parts.append(str(v))
    return ', '.join(parts)

def geocode_search_external(query,limit=6):
    cfg=geocoding_config()
    if not cfg['enabled']:
        raise GeocodingError('External address lookup is disabled or missing configuration. Use registered shops or click the map.')
    clean_q=clean_profile_text(query,200)
    if not clean_q or len(clean_q)<2:
        raise ValueError('Enter at least 2 characters to search an address, college, landmark, or PIN code.')
    cache_key=(cfg['provider'],'search',clean_q.lower(),int(limit))
    cached=_geocode_cache_get(cache_key)
    if cached is not None:
        return cached
    _geocode_throttle(cfg['min_interval_ms'])
    provider=cfg['provider']
    params={'q':clean_q,'limit':str(max(1,min(10,int(limit))))}
    if provider in ('nominatim','custom'):
        params.update({'format':'jsonv2','addressdetails':'1'})
        if cfg['contact_email']:
            params['email']=cfg['contact_email']
        endpoint=f"{cfg['base_url']}/search?{urlencode(params)}"
    elif provider=='photon':
        endpoint=f"{cfg['base_url']}/api?{urlencode(params)}"
    elif provider=='locationiq':
        params.update({'key':cfg['api_key'],'format':'json','addressdetails':'1'})
        endpoint=f"{cfg['base_url']}/v1/search?{urlencode(params)}"
    else:
        raise GeocodingError('Unsupported geocoding provider.')
    raw=geocode_http_json(endpoint,{'User-Agent':cfg['user_agent']})
    items=[]
    rows=raw.get('features',[]) if provider=='photon' else (raw if isinstance(raw,list) else [])
    for entry in rows:
        try:
            if provider=='photon':
                coords=(entry.get('geometry') or {}).get('coordinates') or []
                if len(coords)<2: continue
                lat,lng=parse_coordinates(str(coords[1]),str(coords[0]))
                props=entry.get('properties') or {}
                label=_format_photon_label(props) or f'{lat}, {lng}'
                area=str(props.get('suburb') or props.get('city') or props.get('district') or '')
                postcode=str(props.get('postcode') or '')
            else:
                lat,lng=parse_coordinates(str(entry.get('lat','')),str(entry.get('lon','')))
                addr_obj=entry.get('address') or {}
                label=str(entry.get('display_name') or '').strip() or f'{lat}, {lng}'
                area=str(addr_obj.get('suburb') or addr_obj.get('neighbourhood') or addr_obj.get('city') or addr_obj.get('town') or '')
                postcode=str(addr_obj.get('postcode') or '')
        except ValueError:
            continue
        items.append({
            'label':label[:260],
            'address':label[:260],
            'area':area[:100],
            'postcode':postcode[:20],
            'lat':lat,
            'lng':lng,
            'source':provider,
            'attribution':cfg['attribution'],
        })
    _geocode_cache_set(cache_key,items)
    return items

def geocode_reverse_external(lat_raw,lng_raw):
    lat,lng=parse_coordinates(str(lat_raw),str(lng_raw))
    if lat is None or lng is None:
        raise ValueError('Provide valid latitude and longitude coordinates.')
    cfg=geocoding_config()
    if not cfg['enabled']:
        raise GeocodingError('Reverse geocoding is unavailable. Enter the shop address manually.')
    cache_key=(cfg['provider'],'reverse',round(lat,5),round(lng,5))
    cached=_geocode_cache_get(cache_key)
    if cached is not None:
        return cached
    _geocode_throttle(cfg['min_interval_ms'])
    provider=cfg['provider']
    if provider in ('nominatim','custom'):
        params={'format':'jsonv2','lat':f'{lat:.6f}','lon':f'{lng:.6f}','addressdetails':'1'}
        if cfg['contact_email']:
            params['email']=cfg['contact_email']
        endpoint=f"{cfg['base_url']}/reverse?{urlencode(params)}"
    elif provider=='photon':
        endpoint=f"{cfg['base_url']}/reverse?{urlencode({'lat':f'{lat:.6f}','lon':f'{lng:.6f}'})}"
    elif provider=='locationiq':
        endpoint=f"{cfg['base_url']}/v1/reverse?{urlencode({'key':cfg['api_key'],'format':'json','lat':f'{lat:.6f}','lon':f'{lng:.6f}','addressdetails':'1'})}"
    else:
        raise GeocodingError('Reverse geocoding unsupported.')
    raw=geocode_http_json(endpoint,{'User-Agent':cfg['user_agent']})
    if provider=='photon':
        feats=raw.get('features') or []
        props=(feats[0].get('properties') or {}) if feats else {}
        display_name=_format_photon_label(props)
        area=str(props.get('suburb') or props.get('city') or '')
        postcode=str(props.get('postcode') or '')
    else:
        display_name=str(raw.get('display_name') or '').strip()
        addr_obj=raw.get('address') or {}
        area=str(addr_obj.get('suburb') or addr_obj.get('neighbourhood') or addr_obj.get('city') or addr_obj.get('town') or '')
        postcode=str(addr_obj.get('postcode') or '')
    if not display_name:
        raise GeocodingError('No street address found at that point. Enter or refine the shop address manually.')
    result={
        'lat':lat,
        'lng':lng,
        'display_name':display_name[:280],
        'address':display_name[:280],
        'area':area[:100],
        'postcode':postcode[:20],
        'source':provider,
        'attribution':cfg['attribution'],
    }
    _geocode_cache_set(cache_key,result)
    return result

def search_registered_shops(query='',limit=10):
    q_norm=(query or '').strip().lower()
    shops=active_shops_list()
    results=[]
    for s in shops:
        sid=int(s['id'])
        overview=shop_printers_overview(sid)
        active_printers=[p for p in overview['printers'] if int(p['is_active'])]
        printer_text=' '.join((p['name'] or '').lower() for p in active_printers)
        haystack=' '.join([
            (s['name'] or '').lower(),
            (row_get(s,'location','') or '').lower(),
            (row_get(s,'address','') or '').lower(),
            printer_text,
        ])
        if q_norm and q_norm not in haystack:
            continue
        is_open,hours_note=shop_open_state(shop_id=sid)
        hours=shop_hours_config(sid)
        rates=pricing_config(sid)
        lat_val=row_get(s,'latitude',None)
        lng_val=row_get(s,'longitude',None)
        results.append({
            'id':sid,
            'name':s['name'],
            'location':row_get(s,'location','') or '',
            'address':row_get(s,'address','') or '',
            'latitude':float(lat_val) if (lat_val is not None and lat_val!='') else None,
            'longitude':float(lng_val) if (lng_val is not None and lng_val!='') else None,
            'shop_open':is_open,
            'availability_state':hours_note or ('Open' if is_open else 'Closed'),
            'open_time':hours['open_time'],
            'close_time':hours['close_time'],
            'bw_rupees':money(rates['bw_page_price_paise']),
            'color_rupees':money(rates['color_page_price_paise']),
            'binding_rupees':money(rates['spiral_binding_price_paise']),
            'active_printers':len(active_printers),
            'available_printers':int(overview['counts']['available']),
        })
        if len(results)>=limit:
            break
    return results

def parse_printer_form(form):
    name=clean_profile_text(form.get('name',''),100)
    if not name:
        raise ValueError('Enter a valid printer name (1–100 characters).')
    supports_bw=1 if form.get('supports_bw') in ('1','on','true','yes') else 0
    supports_color=1 if form.get('supports_color') in ('1','on','true','yes') else 0
    supports_a4=1 if form.get('supports_a4') in ('1','on','true','yes') else 0
    supports_a3=1 if form.get('supports_a3') in ('1','on','true','yes') else 0
    supports_duplex=1 if form.get('supports_duplex') in ('1','on','true','yes') else 0
    if not supports_bw and not supports_color:
        raise ValueError('Select at least B&W or Color capability for the printer.')
    if not supports_a4 and not supports_a3:
        raise ValueError('Select at least A4 or A3 paper support for the printer.')
    try:
        bw_ppm=int(form.get('bw_ppm','30'))
        color_ppm=int(form.get('color_ppm','12'))
    except (TypeError,ValueError) as exc:
        raise ValueError('Printer speed must be a whole number (1–200 pages/min).') from exc
    if not 1<=bw_ppm<=200 or not 1<=color_ppm<=200:
        raise ValueError('Printer speeds must be between 1 and 200 pages/min.')
    status=(form.get('status') or 'available').strip().lower()
    if status not in PRINTER_STATUSES:
        raise ValueError('Choose available, busy, offline, or maintenance printer status.')
    status_note=clean_profile_text(form.get('status_note',''),160)
    if status_note is None:
        raise ValueError('Printer status note cannot contain control characters or exceed 160 characters.')
    return {
        'name':name,'supports_bw':supports_bw,'supports_color':supports_color,
        'supports_a4':supports_a4,'supports_a3':supports_a3,'supports_duplex':supports_duplex,
        'bw_ppm':bw_ppm,'color_ppm':color_ppm,'status':status,'status_note':status_note,
    }

def printer_compatibility_error(printer,ord_row):
    if ord_row['mode']=='bw' and not printer['supports_bw']:
        return f'Printer "{printer["name"]}" does not support black-and-white printing.'
    if ord_row['mode']=='color' and not printer['supports_color']:
        return f'Printer "{printer["name"]}" does not support color printing.'
    if ord_row['paper_size']=='A4' and not printer['supports_a4']:
        return f'Printer "{printer["name"]}" does not support A4 paper.'
    if ord_row['paper_size']=='A3' and not printer['supports_a3']:
        return f'Printer "{printer["name"]}" does not support A3 paper.'
    if ord_row['sidedness']=='double' and not printer['supports_duplex']:
        return f'Printer "{printer["name"]}" does not support double-sided printing.'
    return None

def compatible_printers_for_order(printers_list,ord_row):
    return [
        p for p in printers_list
        if p['is_active'] and p['status']=='available' and printer_compatibility_error(p,ord_row) is None
    ]

def shop_printers_overview(shop_id):
    ensure_default_printer(shop_id)
    rows=db().execute('SELECT * FROM printers WHERE shop_id=? ORDER BY is_active DESC, id ASC',(shop_id,)).fetchall()
    config=queue_config(shop_id)
    active_orders=db().execute('''SELECT o.id, o.filename, o.status, o.mode, o.paper_size, o.sidedness, o.binding,
        o.pages, o.selected_pages, o.copies, o.printer_id, u.name AS student_name
        FROM orders o JOIN users u ON u.id=o.user_id
        WHERE o.shop_id=? AND o.printer_id IS NOT NULL AND o.status IN ('Queued','Printing')
        ORDER BY CASE WHEN o.status='Printing' THEN 0 ELSE 1 END, o.id ASC''',(shop_id,)).fetchall()
    hist_counts={
        int(r['printer_id']):int(r['cnt'])
        for r in db().execute('SELECT printer_id, COUNT(*) AS cnt FROM orders WHERE shop_id=? AND printer_id IS NOT NULL GROUP BY printer_id',(shop_id,)).fetchall()
    }
    by_printer={int(p['id']):[] for p in rows}
    for ord_row in active_orders:
        pid=int(ord_row['printer_id'])
        if pid in by_printer:
            by_printer[pid].append(ord_row)
    enriched=[]
    counts={'total':len(rows),'active':0,'available':0,'busy':0,'offline':0,'maintenance':0,'deactivated':0}
    for p in rows:
        pid=int(p['id'])
        assigned=by_printer.get(pid,[])
        total_seconds=0; total_pages=0
        for ord_row in assigned:
            pages=int(ord_row['selected_pages'] or ord_row['pages'])*int(ord_row['copies'])
            total_pages+=pages
            speed=int(p['color_ppm']) if ord_row['mode']=='color' else int(p['bw_ppm'])
            total_seconds+=(pages*60+max(1,speed)-1)//max(1,speed)
            if ord_row['binding']=='spiral':
                total_seconds+=config['binding_minutes']*60
        item=dict(p)
        item['assigned_orders']=assigned
        item['assigned_count']=len(assigned)
        item['assigned_pages']=total_pages
        item['estimated_seconds']=total_seconds
        item['estimated_minutes']=(total_seconds+59)//60
        item['historical_orders_count']=hist_counts.get(pid,0)
        enriched.append(item)
        if p['is_active']:
            counts['active']+=1
            st=p['status'] if p['status'] in PRINTER_STATUSES else 'offline'
            counts[st]+=1
        else:
            counts['deactivated']+=1
    return {'printers':enriched,'counts':counts}

def calculate_queue_estimates(rows,config,now=None,printers=None):
    now=int(time.time() if now is None else now)
    rows=sorted(rows,key=lambda row:(0 if row['status']=='Printing' else 1,-int(row['priority']),int(row['queue_id'])))
    printer_ready=max(now,int(config['printer_paused_until']))
    per_printer_ready={}
    estimates={}
    for position,row in enumerate(rows,1):
        assigned_pid=row['printer_id'] if (printers and 'printer_id' in row.keys() and row['printer_id'] is not None) else None
        assigned_p=printers.get(int(assigned_pid)) if assigned_pid is not None else None
        if assigned_p:
            lane_ready=per_printer_ready.get(int(assigned_pid),max(now,int(config['printer_paused_until'])))
            start=max(lane_ready,now,int(row['available_at']))
            speed=int(assigned_p['color_ppm']) if row['mode']=='color' else int(assigned_p['bw_ppm'])
        else:
            start=max(printer_ready,now,int(row['available_at']))
            speed=config['printer_color_ppm'] if row['mode']=='color' else config['printer_bw_ppm']
        pages=int(row['selected_pages'] or row['pages'])*int(row['copies'])
        print_seconds=(pages*60+max(1,speed)-1)//max(1,speed)
        binding_seconds=config['binding_minutes']*60 if row['binding']=='spiral' else 0
        finish=start+print_seconds+binding_seconds
        estimates[int(row['order_id'])]={'position':position,'priority':int(row['priority']),'status':row['status'],'wait_minutes':(max(0,start-now)+59)//60,'pickup_epoch':finish,'completion_minutes':(finish-now+59)//60}
        if assigned_p:
            per_printer_ready[int(assigned_pid)]=finish
        else:
            printer_ready=finish
    return estimates

def shop_availability_state(shop_id,now=None,has_active_rows=None):
    now=int(time.time() if now is None else now)
    config=queue_config(shop_id)
    paused_until=config['printer_paused_until']
    is_open,hours_note=shop_open_state(now,shop_id=shop_id)
    if not is_open:
        return {'state':hours_note,'until':None}
    if not config['printer_available']:
        state=f"Temporarily unavailable · {config['printer_note']}" if config['printer_note'] else 'Temporarily unavailable · printer offline'
        return {'state':state,'until':paused_until if paused_until>now else None}
    total_printers=db().execute('SELECT COUNT(*) FROM printers WHERE shop_id=?',(shop_id,)).fetchone()[0]
    if total_printers>0:
        usable=db().execute("SELECT COUNT(*) FROM printers WHERE shop_id=? AND is_active=1 AND status IN ('available','busy')",(shop_id,)).fetchone()[0]
        if usable==0:
            return {'state':'Temporarily unavailable · no active printers ready','until':paused_until if paused_until>now else None}
    if paused_until>now:
        return {'state':'Temporarily unavailable','until':paused_until}
    if has_active_rows is None:
        has_active_rows=bool(db().execute("SELECT 1 FROM print_queue q JOIN orders o ON o.id=q.order_id WHERE o.status IN ('Queued','Printing') AND o.shop_id=? LIMIT 1",(shop_id,)).fetchone())
    if has_active_rows:
        return {'state':'Open · queue active'+(f' ({hours_note})' if hours_note else ''),'until':None}
    return {'state':'Open · accepting orders'+(f' ({hours_note})' if hours_note else ''),'until':None}

def queue_snapshot(user_id=None,now=None,shop_id=None):
    now=int(time.time() if now is None else now)
    def_sid=default_shop_id()
    if user_id is None:
        sid=int(shop_id) if shop_id is not None else def_sid
        rows=db().execute('''SELECT q.id AS queue_id,q.order_id,q.priority,q.available_at,o.user_id,o.status,o.pages,o.selected_pages,o.copies,o.mode,o.binding,o.printer_id
            FROM print_queue q JOIN orders o ON o.id=q.order_id WHERE o.status IN ('Queued','Printing') AND COALESCE(o.shop_id,?)=?
            ORDER BY q.priority DESC,q.id''',(def_sid,sid)).fetchall()
        config=queue_config(sid)
        printers={int(p['id']):p for p in db().execute('SELECT * FROM printers WHERE shop_id=? AND is_active=1',(sid,)).fetchall()}
        estimates=calculate_queue_estimates(rows,config,now,printers=printers)
        availability=shop_availability_state(sid,now=now,has_active_rows=bool(rows))
        statuses={int(row['id']):row['status'] for row in db().execute('SELECT id,status FROM orders WHERE COALESCE(shop_id,?)=?',(def_sid,sid)).fetchall()}
        return availability,estimates,statuses
    own=db().execute('SELECT id,status,shop_id FROM orders WHERE user_id=?',(user_id,)).fetchall()
    active_shop_ids={effective_shop_id(row) for row in own if row['status'] in ('Queued','Printing')}
    all_estimates={}
    for sid in active_shop_ids:
        shop_rows=db().execute('''SELECT q.id AS queue_id,q.order_id,q.priority,q.available_at,o.user_id,o.status,o.pages,o.selected_pages,o.copies,o.mode,o.binding,o.printer_id
            FROM print_queue q JOIN orders o ON o.id=q.order_id WHERE o.status IN ('Queued','Printing') AND COALESCE(o.shop_id,?)=?
            ORDER BY q.priority DESC,q.id''',(def_sid,sid)).fetchall()
        shop_printers={int(p['id']):p for p in db().execute('SELECT * FROM printers WHERE shop_id=? AND is_active=1',(sid,)).fetchall()}
        all_estimates.update(calculate_queue_estimates(shop_rows,queue_config(sid),now,printers=shop_printers))
    estimates={int(row['id']):all_estimates[int(row['id'])] for row in own if int(row['id']) in all_estimates}
    for row in own:
        if row['status']=='Ready':
            estimates[int(row['id'])]={'position':None,'priority':0,'status':'Ready','wait_minutes':0,'pickup_epoch':now,'completion_minutes':0,'ready':True}
    statuses={int(row['id']):row['status'] for row in own}
    target_sid=int(shop_id) if shop_id is not None else def_sid
    availability=shop_availability_state(target_sid,now=now)
    return availability,estimates,statuses

def ensure_print_can_start(oid,now=None,shop_id=None):
    now=int(time.time() if now is None else now)
    ord_row=order(oid)
    def_sid=default_shop_id()
    sid=int(shop_id) if shop_id is not None else effective_shop_id(ord_row)
    config=queue_config(sid)
    if not config['printer_available']: abort(400)
    if ord_row['cancel_status']=='Pending approval': abort(400)
    if config['printer_paused_until']>now: abort(400)
    ensure_default_printer(sid)
    entry=db().execute("SELECT q.order_id,q.available_at FROM print_queue q WHERE q.order_id=?",(oid,)).fetchone()
    if not entry or int(entry['available_at'])>now: abort(400)

    assigned_pid=row_get(ord_row,'printer_id',None)
    if assigned_pid is not None:
        printer=db().execute('SELECT * FROM printers WHERE id=? AND shop_id=?',(int(assigned_pid),sid)).fetchone()
        if not printer or not printer['is_active'] or printer['status']!='available':
            abort(400)
        if printer_compatibility_error(printer,ord_row) is not None:
            abort(400)
        if db().execute("SELECT 1 FROM orders WHERE status='Printing' AND COALESCE(shop_id,?)=? AND printer_id=? AND id<>? LIMIT 1",(def_sid,sid,int(assigned_pid),oid)).fetchone():
            abort(400)
        first=db().execute("SELECT q.order_id FROM print_queue q JOIN orders o ON o.id=q.order_id WHERE o.status='Queued' AND COALESCE(o.shop_id,?)=? AND o.printer_id=? ORDER BY q.priority DESC,q.id LIMIT 1",(def_sid,sid,int(assigned_pid))).fetchone()
        if not first or int(first['order_id'])!=oid:
            abort(400)
        return printer

    first_unassigned=db().execute("SELECT q.order_id FROM print_queue q JOIN orders o ON o.id=q.order_id WHERE o.status='Queued' AND COALESCE(o.shop_id,?)=? AND o.printer_id IS NULL ORDER BY q.priority DESC,q.id LIMIT 1",(def_sid,sid)).fetchone()
    if not first_unassigned or int(first_unassigned['order_id'])!=oid:
        abort(400)
    candidates=db().execute("SELECT * FROM printers WHERE shop_id=? AND is_active=1 AND status='available' ORDER BY id ASC",(sid,)).fetchall()
    for cand in candidates:
        if printer_compatibility_error(cand,ord_row) is not None:
            continue
        in_use=db().execute("SELECT 1 FROM orders WHERE status='Printing' AND COALESCE(shop_id,?)=? AND printer_id=? AND id<>? LIMIT 1",(def_sid,sid,int(cand['id']),oid)).fetchone()
        if not in_use:
            return cand
    abort(400)

PUSH_SUPPORTED_PREFIXES=(
    'order-accepted:',
    'payment-verified:',
    'cash-payment-confirmed:',
    'printing-started:',
    'documents-ready:',
    'pickup-pin-regenerated:',
    'order-collected:',
)

class PushSubscriptionExpired(Exception):
    pass

def webpush_config():
    public_key=(os.getenv('VAPID_PUBLIC_KEY','') or '').strip()
    private_key=(os.getenv('VAPID_PRIVATE_KEY','') or '').strip()
    subject=(os.getenv('VAPID_SUBJECT','') or '').strip()
    has_lib=importlib.util.find_spec('pywebpush') is not None
    configured=bool(public_key and private_key and subject)
    return {
        'public_key':public_key,
        'private_key':private_key,
        'subject':subject,
        'library_installed':has_lib,
        'configured':configured,
        'enabled':configured and has_lib,
    }

def safe_lock_screen_notification(oid,event_key,title=''):
    """Return (lock_screen_body, target_url) without exposing pickup codes, filenames, or payment refs."""
    key=(event_key or '').strip()
    if key.startswith('order-accepted:'):
        return f'Order #{oid} was accepted and added to the print queue.',f'/student#order-{oid}'
    if key.startswith(('payment-verified:','cash-payment-confirmed:')):
        return f'Payment for order #{oid} has been confirmed.',f'/orders/{oid}/receipt'
    if key.startswith('printing-started:'):
        return f'Printing has started for order #{oid}.',f'/student#order-{oid}'
    if key.startswith(('documents-ready:','pickup-pin-regenerated:')):
        return f'Order #{oid} is ready for pickup. Open CampusPrint to view your pickup verification code.',f'/orders/{oid}/pickup'
    if key.startswith('order-collected:'):
        return f'Collection for order #{oid} was confirmed.',f'/orders/{oid}/receipt'
    if key.startswith('order-delayed:'):
        return f'Order #{oid} queue estimate has been updated.',f'/student#order-{oid}'
    return f'Order #{oid} has a new status update. Open CampusPrint to view details.',f'/student#order-{oid}'

def send_web_push_message(subscription_row,payload_json,cfg):
    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        return False
    try:
        webpush(
            subscription_info={
                'endpoint':subscription_row['endpoint'],
                'keys':{'p256dh':subscription_row['p256dh'],'auth':subscription_row['auth']},
            },
            data=payload_json,
            vapid_private_key=cfg['private_key'],
            vapid_claims={'sub':cfg['subject']},
            ttl=3600,
            timeout=5,
        )
        return True
    except WebPushException as exc:
        status_code=getattr(getattr(exc,'response',None),'status_code',None)
        if status_code in (404,410):
            raise PushSubscriptionExpired('Subscription expired') from exc
        return False
    except Exception:
        return False

def flush_pending_pushes():
    pending=list(getattr(g,'_pending_pushes',[]))
    g._pending_pushes=[]
    if not pending:
        return
    cfg=webpush_config()
    if not cfg['configured']:
        return
    removed=False
    for uid,oid,event_key,title in pending:
        subs=db().execute(
            "SELECT ps.* FROM push_subscriptions ps JOIN users u ON u.id=ps.user_id WHERE ps.user_id=? AND ps.is_active=1 AND u.status='active'",
            (int(uid),)
        ).fetchall()
        if not subs:
            continue
        safe_body,target_url=safe_lock_screen_notification(oid,event_key,title)
        payload_json=json.dumps({
            'title':title,
            'body':safe_body,
            'tag':event_key,
            'url':target_url,
            'order_id':int(oid),
        })
        for sub in subs:
            try:
                send_web_push_message(sub,payload_json,cfg)
            except PushSubscriptionExpired:
                db().execute('DELETE FROM push_subscriptions WHERE id=?',(sub['id'],))
                removed=True
    if removed:
        db().commit()

def notify_student(oid,event_key,title,message):
    row=db().execute('SELECT user_id FROM orders WHERE id=?',(oid,)).fetchone()
    if row:
        cur=db().execute('INSERT OR IGNORE INTO notifications(user_id,order_id,event_key,title,message) VALUES(?,?,?,?,?)',
                     (row['user_id'],oid,event_key,title,message))
        if cur.rowcount==1 and event_key.startswith(PUSH_SUPPORTED_PREFIXES):
            if not hasattr(g,'_pending_pushes'):
                g._pending_pushes=[]
            g._pending_pushes.append((int(row['user_id']),int(oid),event_key,title))

def canonical_page_ranges(pages_iterable):
    ordered=sorted(set(int(p) for p in pages_iterable))
    if not ordered:
        return ''
    parts=[]
    start=prev=ordered[0]
    for num in ordered[1:]:
        if num==prev+1:
            prev=num
        else:
            parts.append(str(start) if start==prev else f'{start}-{prev}')
            start=prev=num
    parts.append(str(start) if start==prev else f'{start}-{prev}')
    return ','.join(parts)

def selected_page_count(page_range,pages,allow_duplicates=False):
    page_range=(page_range or '').strip()
    if not page_range or page_range.lower()=='all': return pages, ''
    selected=set(); canonical=[]
    for part in page_range.split(','):
        match=re.fullmatch(r'\s*(\d+)\s*(?:-\s*(\d+)\s*)?',part)
        if not match: raise ValueError('Enter page ranges like 1-3, 1,3,5, or 3.')
        first=int(match.group(1)); last=int(match.group(2) or first)
        if first<1 or last<first or last>pages: raise ValueError(f'Page ranges must be between 1 and {pages}.')
        span=set(range(first,last+1))
        if not allow_duplicates and selected.intersection(span): raise ValueError('Page ranges cannot repeat pages.')
        selected.update(span); canonical.append(str(first) if first==last else f'{first}-{last}')
    normalized=canonical_page_ranges(selected) if allow_duplicates else ','.join(canonical)
    return len(selected), normalized

def format_selected_pages_summary(selection_mode,pages,chosen,canonical):
    if selection_mode=='all' or (not canonical and chosen==pages):
        return f'All {pages} pages (1–{pages})' if pages>1 else 'All 1 page (page 1)'
    if selection_mode=='first_n':
        if chosen==1:
            return f'First 1 page (page 1) · 1 of {pages} selected'
        return f'First {chosen} pages (1–{chosen}) · {chosen} of {pages} selected'
    word='page' if chosen==1 else 'pages'
    return f'Custom ({canonical}) · {chosen} {word} selected (of {pages})'

def resolve_page_selection(selection_mode,first_n_raw,custom_range_raw,pages):
    mode=(selection_mode or '').strip().lower()
    if not mode:
        chosen,normalized=selected_page_count(custom_range_raw,pages,allow_duplicates=False)
        eff_mode='all' if (not normalized and chosen==pages) else 'custom'
        return chosen,normalized,eff_mode,format_selected_pages_summary(eff_mode,pages,chosen,normalized)
    if mode not in ('all','first_n','custom'):
        raise ValueError('Choose a valid page selection mode.')
    if mode=='all':
        return pages,'','all',format_selected_pages_summary('all',pages,pages,'')
    if mode=='first_n':
        raw=(first_n_raw or '').strip()
        if not re.fullmatch(r'\d+',raw):
            raise ValueError(f'Enter how many initial pages to print (1 to {pages}).')
        n=int(raw)
        if not 1<=n<=pages:
            raise ValueError(f'First N pages must be between 1 and {pages}.')
        normalized='' if n==pages else ('1' if n==1 else f'1-{n}')
        return n,normalized,'first_n',format_selected_pages_summary('first_n',pages,n,normalized)
    custom=(custom_range_raw or '').strip()
    if not custom:
        raise ValueError('Enter a custom page range like 1-3, 1,3,5, or 3.')
    chosen,normalized=selected_page_count(custom,pages,allow_duplicates=True)
    return chosen,normalized,'custom',format_selected_pages_summary('custom',pages,chosen,normalized)

def order_options(form):
    mode=form.get('mode'); binding=form.get('binding'); paper_size=form.get('paper_size','A4'); sidedness=form.get('sidedness','single')
    payment_method=form.get('payment_method','UPI')
    try: copies=int(form.get('copies','0'))
    except (TypeError,ValueError): copies=0
    instructions=form.get('instructions','').strip()
    if not 1<=copies<=50: raise ValueError('Copies must be between 1 and 50.')
    if mode not in ('bw','color'): raise ValueError('Choose black-and-white or color printing.')
    if paper_size not in ('A4','A3'): raise ValueError('Choose A4 or A3 paper.')
    if sidedness not in ('single','double'): raise ValueError('Choose single-sided or double-sided printing.')
    if binding not in ('none','spiral'): raise ValueError('Choose valid binding options.')
    if payment_method not in ('UPI','Cash'): raise ValueError('Choose UPI or Cash at Pickup.')
    if len(instructions)>MAX_INSTRUCTIONS_LENGTH: raise ValueError(f'Printing instructions must be {MAX_INSTRUCTIONS_LENGTH} characters or fewer.')
    return {'copies':copies,'mode':mode,'paper_size':paper_size,'sidedness':sidedness,'binding':binding,'instructions':instructions,'payment_method':payment_method}

_ACTIVE_PDF_PATTERN=re.compile(rb'/(?:JavaScript|JS|Launch)(?![A-Za-z0-9_])')
_STREAM_PAYLOAD_PATTERN=re.compile(rb'stream(?:\r\n|\r|\n).*?(?:\r\n|\r|\n)endstream',re.DOTALL)
_ACTIVE_PDF_KEYS=('/JavaScript','/JS','/Launch')

def pdf_has_active_actions(data,reader=None):
    if data:
        non_stream=_STREAM_PAYLOAD_PATTERN.sub(b' ',data)
        if _ACTIVE_PDF_PATTERN.search(non_stream):
            return True
    if reader is None:
        return False
    stack=[]
    try:
        root=reader.trailer.get('/Root')
        if root is not None: stack.append(root)
        for idx in range(len(reader.pages)):
            stack.append(reader.pages[idx])
    except Exception:
        pass
    visited=set()
    nodes=0
    while stack and nodes<5000:
        cur=stack.pop()
        nodes+=1
        try:
            ref=getattr(cur,'indirect_reference',None)
            if ref is not None:
                key=(getattr(ref,'idnum',None),getattr(ref,'generation',None))
                if key in visited: continue
                visited.add(key)
            if hasattr(cur,'get_object'):
                cur=cur.get_object()
        except Exception:
            continue
        if isinstance(cur,dict):
            for k,v in cur.items():
                ks=str(k)
                if ks in _ACTIVE_PDF_KEYS:
                    return True
                if ks=='/S' and str(v) in _ACTIVE_PDF_KEYS:
                    return True
                stack.append(v)
        elif isinstance(cur,list):
            stack.extend(cur)
        else:
            if str(cur) in _ACTIVE_PDF_KEYS:
                return True
    return False

def validate_pdf_bytes(data,filename,limits):
    max_bytes=limits['max_upload_mb']*1024*1024
    max_pages=limits['max_pdf_pages']
    if not data or len(data)>max_bytes:
        raise ValueError(f"Each PDF must be smaller than {limits['max_upload_mb']} MB.")
    if b'%PDF-' not in data[:1024]:
        raise ValueError('Could not read a PDF. Check that each file is a valid, unencrypted PDF.')
    if pdf_has_active_actions(data):
        raise ValueError('PDF documents containing embedded scripts or launch actions are not permitted.')
    try:
        reader=PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                decrypted=reader.decrypt('')
            except Exception as exc:
                raise ValueError('Encrypted PDFs are not supported.') from exc
            if not decrypted:
                raise ValueError('Encrypted PDFs are not supported.')
        if pdf_has_active_actions(b'',reader):
            raise ValueError('PDF documents containing embedded scripts or launch actions are not permitted.')
        pages=len(reader.pages)
    except Exception as exc:
        if isinstance(exc,ValueError) and str(exc).startswith(('Encrypted','Page ranges','PDF documents')): raise
        raise ValueError('Could not read a PDF. Check that each file is a valid, unencrypted PDF.') from exc
    if not 1<=pages<=max_pages:
        raise ValueError(f'Each PDF must contain 1–{max_pages} pages.')
    return pages

def validate_documents(files,ranges,page_modes=None,first_n_values=None):
    limits=platform_settings()
    max_docs=limits['max_upload_documents']
    max_bytes=limits['max_upload_mb']*1024*1024
    files=[f for f in files if f and f.filename]
    if not files: raise ValueError('Choose at least one PDF document.')
    if len(files)>max_docs: raise ValueError(f'Choose no more than {max_docs} PDF documents per order.')
    if ranges and len(ranges)!=len(files): raise ValueError('A page range is required for each document.')
    if page_modes and len(page_modes)!=len(files): raise ValueError('A page selection mode is required for each document.')
    if first_n_values and len(first_n_values)!=len(files): raise ValueError('A page count is required for each document.')
    documents=[]
    total_bytes=0
    for index,f in enumerate(files):
        original=Path(f.filename).name
        if not original.lower().endswith('.pdf'): raise ValueError('Every document must be a PDF file.')
        filename=secure_filename(original) or 'document.pdf'
        if not filename.lower().endswith('.pdf'): filename='document.pdf'
        data=f.read(max_bytes+1)
        pages=validate_pdf_bytes(data,filename,limits)
        total_bytes+=len(data)
        if total_bytes>max_bytes: raise ValueError(f"Combined PDF upload must be {limits['max_upload_mb']} MB or smaller.")
        mode_raw=page_modes[index] if page_modes else ''
        first_n_raw=first_n_values[index] if first_n_values else ''
        custom_raw=ranges[index] if ranges else ''
        chosen,normalized,sel_mode,summary=resolve_page_selection(mode_raw,first_n_raw,custom_raw,pages)
        documents.append({'filename':filename,'data':data,'pages':pages,'selected_pages':chosen,'page_range':normalized,'selection_mode':sel_mode,'selection_summary':summary})
    return documents

def load_staged_documents(upload_ids,ranges,page_modes=None,first_n_values=None,user_id=None):
    uid=int(user_id if user_id is not None else session['uid'])
    limits=platform_settings()
    max_docs=limits['max_upload_documents']
    max_bytes=limits['max_upload_mb']*1024*1024
    cleaned_ids=[str(item or '').strip() for item in (upload_ids or []) if str(item or '').strip()]
    if not cleaned_ids: raise ValueError('Choose at least one PDF document.')
    if len(cleaned_ids)>max_docs: raise ValueError(f'Choose no more than {max_docs} PDF documents per order.')
    if len(set(cleaned_ids))!=len(cleaned_ids): raise ValueError('Duplicate staged document references are not allowed.')
    if ranges and len(ranges)!=len(cleaned_ids): raise ValueError('A page range is required for each document.')
    if page_modes and len(page_modes)!=len(cleaned_ids): raise ValueError('A page selection mode is required for each document.')
    if first_n_values and len(first_n_values)!=len(cleaned_ids): raise ValueError('A page count is required for each document.')
    placeholders=','.join('?' for _ in cleaned_ids)
    rows=db().execute(f'SELECT * FROM staged_uploads WHERE user_id=? AND id IN ({placeholders})',[uid,*cleaned_ids]).fetchall()
    by_id={row['id']:row for row in rows}
    if len(by_id)!=len(cleaned_ids):
        raise ValueError('One or more uploaded PDFs expired or belong to another account. Re-upload and try again.')
    now_ts=int(time.time())
    total_bytes=0
    documents=[]
    for index,up_id in enumerate(cleaned_ids):
        row=by_id[up_id]
        if row['status']!='validated' or int(row['expires_at'] or 0)<=now_ts or int(row['pages'] or 0)<1:
            raise ValueError('One or more uploaded PDFs are unvalidated or expired. Re-upload and try again.')
        if not validate_object_key(row['object_key']):
            raise ValueError('Invalid staged PDF reference.')
        size_b=int(row['size_bytes'] or 0)
        if size_b<=0 or size_b>max_bytes:
            raise ValueError(f"Each PDF must be smaller than {limits['max_upload_mb']} MB.")
        total_bytes+=size_b
        if total_bytes>max_bytes:
            raise ValueError(f"Combined PDF upload must be {limits['max_upload_mb']} MB or smaller.")
        mode_raw=page_modes[index] if page_modes else ''
        first_n_raw=first_n_values[index] if first_n_values else ''
        custom_raw=ranges[index] if ranges else ''
        chosen,normalized,sel_mode,summary=resolve_page_selection(mode_raw,first_n_raw,custom_raw,int(row['pages']))
        documents.append({'filename':row['filename'],'stored':row['object_key'],'staged_id':up_id,'pages':int(row['pages']),'selected_pages':chosen,'page_range':normalized,'selection_mode':sel_mode,'selection_summary':summary})
    return documents

def quote_order(form,files,ranges,shop_id=None,page_modes=None,first_n_values=None):
    options=order_options(form)
    if page_modes is None and hasattr(form,'getlist'):
        page_modes=form.getlist('page_modes')
    if first_n_values is None and hasattr(form,'getlist'):
        first_n_values=form.getlist('first_n_pages')
    staged_ids=form.getlist('staged_upload_ids') if hasattr(form,'getlist') else []
    staged_ids=[s.strip() for s in staged_ids if s and s.strip()]
    valid_files=[f for f in (files or []) if f and f.filename]
    if staged_ids and not valid_files:
        documents=load_staged_documents(staged_ids,ranges,page_modes=page_modes,first_n_values=first_n_values)
    else:
        documents=validate_documents(files,ranges,page_modes=page_modes,first_n_values=first_n_values)
    selected=sum(doc['selected_pages'] for doc in documents)
    paper=paper_requirements(documents,options['copies'])
    page_charge,binding_charge=price_breakdown(selected,options['copies'],options['mode'],options['binding'],options['paper_size'],sidedness=options['sidedness'],sheets_saved=paper['sheets_saved'],shop_id=shop_id)
    total_paise=page_charge+binding_charge
    return options,documents,selected,page_charge,binding_charge,total_paise

def documents_for(order_ids):
    if not order_ids: return {}
    placeholders=','.join('?' for _ in order_ids)
    rows=db().execute(f'SELECT * FROM order_documents WHERE order_id IN ({placeholders}) ORDER BY id',order_ids).fetchall()
    result={oid:[] for oid in order_ids}
    for row in rows: result[row['order_id']].append(row)
    return result

def filter_student_orders(user_id,args):
    q_raw=(args.get('q') or '').strip()
    status_raw=(args.get('status') or '').strip()
    payment_method_raw=(args.get('payment_method') or '').strip()
    payment_raw=(args.get('payment') or '').strip()
    date_from=(args.get('date_from') or '').strip()
    date_to=(args.get('date_to') or '').strip()
    date_re=re.compile(r'^\d{4}-\d{2}-\d{2}$')
    if not date_re.fullmatch(date_from): date_from=''
    if not date_re.fullmatch(date_to): date_to=''
    clauses=['orders.user_id=?']; params=[user_id]
    if q_raw:
        like=f'%{q_raw.lower()}%'
        if q_raw.lstrip('#').isdigit():
            clauses.append("(orders.id=? OR LOWER(orders.filename) LIKE ? OR LOWER(COALESCE(orders.reference,'')) LIKE ? OR LOWER(COALESCE(orders.instructions,'')) LIKE ? OR EXISTS (SELECT 1 FROM order_documents d WHERE d.order_id=orders.id AND LOWER(d.filename) LIKE ?))")
            params.extend([int(q_raw.lstrip('#')),like,like,like,like])
        else:
            clauses.append("(LOWER(orders.filename) LIKE ? OR LOWER(COALESCE(orders.reference,'')) LIKE ? OR LOWER(COALESCE(orders.instructions,'')) LIKE ? OR EXISTS (SELECT 1 FROM order_documents d WHERE d.order_id=orders.id AND LOWER(d.filename) LIKE ?))")
            params.extend([like,like,like,like])
    if status_raw:
        if status_raw=='Cancellation requested':
            clauses.append("orders.cancel_status='Pending approval'")
        elif status_raw in ('Awaiting payment','Awaiting acceptance','Queued','Printing','Ready','Collected','Cancelled','Rejected'):
            clauses.append('orders.status=?'); params.append(status_raw)
    if payment_method_raw in ('UPI','Cash'):
        clauses.append('orders.payment_method=?'); params.append(payment_method_raw)
    if payment_raw in ('Unpaid','Pending verification','Verified','Partially refunded','Refunded'):
        clauses.append('orders.payment=?'); params.append(payment_raw)
    if date_from:
        clauses.append('SUBSTR(orders.created,1,10)>=?'); params.append(date_from)
    if date_to:
        clauses.append('SUBSTR(orders.created,1,10)<=?'); params.append(date_to)
    where='WHERE '+' AND '.join(clauses)
    rows=db().execute(f'SELECT * FROM orders {where} ORDER BY orders.id DESC',params).fetchall()
    filters={'q':q_raw,'status':status_raw,'payment_method':payment_method_raw,'payment':payment_raw,'date_from':date_from,'date_to':date_to}
    return rows,filters,any(filters.values())

@app.route('/student')
@auth('student')
def student():
    return render_student()

def render_student(pickup_data=None,form_prefill=None,order_error=None):
    all_orders=db().execute('SELECT * FROM orders WHERE user_id=? ORDER BY id DESC',(session['uid'],)).fetchall()
    all_documents=documents_for([o['id'] for o in all_orders])
    orders,filters,has_filters=filter_student_orders(session['uid'],request.args)
    reorder_raw=(request.args.get('reorder') or '').strip()
    reorder_prefill=db().execute('SELECT * FROM orders WHERE id=? AND user_id=?',(int(reorder_raw),session['uid'])).fetchone() if reorder_raw.isdigit() else None
    shops=active_shops_list()
    requested_sid=(request.args.get('shop_id') or (form_prefill.get('shop_id') if form_prefill else '') or '').strip()
    if requested_sid.isdigit():
        try: selected_shop=resolve_student_shop(requested_sid)
        except ValueError: selected_shop=default_shop()
    elif reorder_prefill and reorder_prefill['shop_id']:
        try: selected_shop=resolve_student_shop(reorder_prefill['shop_id'])
        except ValueError: selected_shop=default_shop()
    else:
        selected_shop=default_shop()
    selected_sid=selected_shop['id'] if selected_shop else None
    availability,estimates,statuses=queue_snapshot(session['uid'],shop_id=selected_sid)
    student_profile=db().execute('SELECT id,name,email,college,department,roll_number,created FROM users WHERE id=?',(session['uid'],)).fetchone()
    active_orders_count=sum(1 for o in all_orders if o['status'] in ('Awaiting payment','Awaiting acceptance','Queued','Printing','Ready'))
    open_complaints_count=db().execute("SELECT COUNT(*) FROM complaints WHERE user_id=? AND status IN ('Open','In review')",(session['uid'],)).fetchone()[0]
    shop_names={int(s['id']):s['name'] for s in shops}
    shop_map={int(s['id']):s for s in shops}
    printer_names={int(p['id']):p['name'] for p in db().execute('SELECT id,name FROM printers').fetchall()}
    pin_data={int(o['id']):student_pin_view(o) for o in orders if o['status']=='Ready'}
    submission_token=secrets.token_hex(16)
    direct_upload_enabled=bool(getattr(storage(),'supports_direct_upload',False))
    return render_template('student.html',orders=orders,all_orders_count=len(all_orders),active_orders_count=active_orders_count,open_complaints_count=open_complaints_count,student_profile=student_profile,order_documents=all_documents,filters=filters,has_filters=has_filters,reorder_prefill=reorder_prefill,form_prefill=form_prefill,order_error=order_error,submission_token=submission_token,direct_upload_enabled=direct_upload_enabled,paper_saved=completed_paper_savings(all_orders,all_documents),availability=availability,queue_estimates=estimates,statuses=statuses,pickup_data=pickup_data or {},pin_data=pin_data,shops=shops,selected_shop=selected_shop,shop_names=shop_names,shop_map=shop_map,printer_names=printer_names,pricing=pricing_config(selected_sid))

def student_account_context(uid):
    user=db().execute('SELECT id,name,email,role,status,created,college,department,roll_number,deletion_status,deletion_reason,deletion_requested_at,deletion_decided_at,deletion_decision_note FROM users WHERE id=?',(uid,)).fetchone()
    orders=db().execute('SELECT * FROM orders WHERE user_id=?',(uid,)).fetchall()
    docs=documents_for([o['id'] for o in orders])
    active_orders=sum(1 for o in orders if o['status'] in ('Awaiting acceptance','Queued','Printing','Ready') or (o['payment_method']=='Cash' and o['cash_accepted'] and o['payment']=='Unpaid' and o['status'] not in ('Cancelled','Rejected')))
    open_complaints=db().execute("SELECT COUNT(*) FROM complaints WHERE user_id=? AND status IN ('Open','In review')",(uid,)).fetchone()[0]
    return dict(user=user,total_orders=len(orders),active_orders=active_orders,paper_saved=completed_paper_savings(orders,docs),open_complaints=open_complaints)

@app.get('/student/account')
@auth('student')
def student_account():
    return render_template('student_account.html',**student_account_context(session['uid']))

@app.post('/student/account/profile')
@auth('student')
def student_update_profile():
    name=request.form.get('name','').strip()
    email=request.form.get('email','').strip().lower()
    college=clean_profile_text(request.form.get('college',''),120)
    department=clean_profile_text(request.form.get('department',''),120)
    roll_number=clean_profile_text(request.form.get('roll_number',''),50)
    valid_name=1<=len(name)<=100 and not any(ord(ch)<32 for ch in name)
    valid_email=len(email)<=254 and re.fullmatch(r'^[^@\s]+@[^@\s]+\.[^@\s]+$',email) is not None
    if not valid_name or not valid_email or college is None or department is None or roll_number is None:
        flash('Enter a valid name, email, and profile details without control characters.')
        return render_template('student_account.html',**student_account_context(session['uid'])),400
    try:
        db().execute('UPDATE users SET name=?,email=?,college=?,department=?,roll_number=? WHERE id=?',(name,email,college,department,roll_number,session['uid']))
        log_account_audit(session['uid'],'profile_updated',f'{email} | {college} | {department} | {roll_number}')
        db().commit()
        session['name']=name
        flash('Student profile updated.')
        return redirect(url_for('student_account'))
    except DB_INTEGRITY_ERRORS:
        db().rollback()
        flash('Email is already registered to another account.')
        return render_template('student_account.html',**student_account_context(session['uid'])),409

@app.post('/student/account/password')
@auth('student')
def student_change_password():
    actor=f"user:{session['uid']}"
    limit=max(1,int(app.config.get('LOGIN_RATE_LIMIT',5)))
    window=max(1,int(app.config.get('LOGIN_RATE_WINDOW',300)))
    if is_rate_limited('pw_change',actor,limit,window):
        return abort_rate_limited(window,'Too many incorrect password attempts. Please wait before trying again.')
    current_password=request.form.get('current_password','')
    new_password=request.form.get('new_password','')
    confirm_password=request.form.get('confirm_password','')
    user_row=db().execute('SELECT password FROM users WHERE id=?',(session['uid'],)).fetchone()
    if len(current_password)>128 or not user_row or not check_password_hash(user_row['password'],current_password):
        record_rate_event('pw_change',actor,window)
        db().commit()
        flash('Current password is incorrect.')
        return render_template('student_account.html',**student_account_context(session['uid'])),403
    if not 8<=len(new_password)<=128:
        flash('New password must be between 8 and 128 characters.')
        return render_template('student_account.html',**student_account_context(session['uid'])),400
    if new_password!=confirm_password:
        flash('New password and confirmation do not match.')
        return render_template('student_account.html',**student_account_context(session['uid'])),400
    now_ms=int(time.time()*1000)
    db().execute('UPDATE users SET password=?, password_changed_at=? WHERE id=?',(generate_password_hash(new_password),now_ms,session['uid']))
    log_account_audit(session['uid'],'password_changed','Student updated password')
    db().commit()
    session['csrf']=secrets.token_hex(24)
    session['issued_at']=now_ms
    flash('Password updated successfully.')
    return redirect(url_for('student_account'))

@app.post('/student/account/delete-request')
@auth('student')
def student_request_deletion():
    actor=f"user:{session['uid']}"
    limit=max(1,int(app.config.get('LOGIN_RATE_LIMIT',5)))
    window=max(1,int(app.config.get('LOGIN_RATE_WINDOW',300)))
    if is_rate_limited('pw_change',actor,limit,window):
        return abort_rate_limited(window,'Too many incorrect password attempts. Please wait before trying again.')
    current_password=request.form.get('current_password','')
    reason=clean_profile_text(request.form.get('reason',''),250)
    user_row=db().execute('SELECT password,deletion_status FROM users WHERE id=?',(session['uid'],)).fetchone()
    if len(current_password)>128 or not user_row or not check_password_hash(user_row['password'],current_password):
        record_rate_event('pw_change',actor,window)
        db().commit()
        flash('Current password is incorrect.')
        return render_template('student_account.html',**student_account_context(session['uid'])),403
    if reason is None or len(reason)<3:
        flash('Provide a deletion reason (3–250 characters).')
        return render_template('student_account.html',**student_account_context(session['uid'])),400
    if user_row['deletion_status']=='pending':
        flash('An account deletion request is already pending administrator review.')
        return redirect(url_for('student_account'))
    db().execute("UPDATE users SET deletion_status='pending', deletion_reason=?, deletion_requested_at=CURRENT_TIMESTAMP, deletion_decided_at=NULL, deletion_decision_note='' WHERE id=?",(reason,session['uid']))
    log_account_audit(session['uid'],'account_deletion_requested',reason)
    db().commit()
    flash('Account deletion request submitted for administrator review.')
    return redirect(url_for('student_account'))

@app.post('/student/account/delete-cancel')
@auth('student')
def student_cancel_deletion():
    cur=db().execute("UPDATE users SET deletion_status='', deletion_reason='', deletion_requested_at=NULL WHERE id=? AND deletion_status='pending'",(session['uid'],))
    if cur.rowcount:
        log_account_audit(session['uid'],'account_deletion_cancelled','Student withdrew deletion request')
        db().commit()
        flash('Account deletion request withdrawn.')
    return redirect(url_for('student_account'))

def render_student_complaints(selected_complaint=None,status_code=200):
    status_filter=(request.args.get('status') or '').strip()
    if status_filter not in COMPLAINT_STATUSES:
        status_filter=''
    q=(request.args.get('q') or '').strip()
    clauses=['c.user_id=?']; params=[session['uid']]
    if status_filter:
        clauses.append('c.status=?'); params.append(status_filter)
    if q:
        like=f'%{q.lower()}%'
        if q.isdigit():
            clauses.append('(c.id=? OR c.order_id=? OR LOWER(c.subject) LIKE ? OR LOWER(c.description) LIKE ?)')
            params.extend([int(q),int(q),like,like])
        else:
            clauses.append('(LOWER(c.subject) LIKE ? OR LOWER(c.description) LIKE ? OR LOWER(c.category) LIKE ?)')
            params.extend([like,like,like])
    where='WHERE '+' AND '.join(clauses)
    complaints=db().execute(f'''SELECT c.*, o.filename AS order_filename, o.status AS order_status, s.name AS shop_name
        FROM complaints c LEFT JOIN orders o ON o.id=c.order_id LEFT JOIN shops s ON s.id=c.shop_id
        {where} ORDER BY c.id DESC''',params).fetchall()
    student_orders=db().execute('SELECT id,filename,status,created,shop_id FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 100',(session['uid'],)).fetchall()
    return render_template(
        'student_complaints.html',
        complaints=complaints,
        student_orders=student_orders,
        shops=active_shops_list(),
        categories=COMPLAINT_CATEGORIES,
        statuses=COMPLAINT_STATUSES,
        selected_complaint=selected_complaint,
        filters={'status':status_filter,'q':q},
        has_filters=bool(status_filter or q),
    ),status_code

@app.route('/student/complaints',methods=['GET','POST'])
@auth('student')
def student_complaints():
    if request.method=='POST':
        category=(request.form.get('category') or '').strip()
        subject=clean_profile_text(request.form.get('subject',''),120)
        description=(request.form.get('description') or '').strip()
        order_raw=(request.form.get('order_id') or '').strip()
        if category not in COMPLAINT_CATEGORIES: abort(400)
        if subject is None or len(subject)<3 or not 10<=len(description)<=1500:
            flash('Enter a subject (3–120 chars) and description (10–1500 chars).')
            return render_student_complaints(status_code=400)
        order_id=None
        complaint_shop_id=None
        if order_raw:
            if not order_raw.isdigit() or int(order_raw)<=0: abort(400)
            ord_row=db().execute('SELECT id,user_id,shop_id FROM orders WHERE id=?',(int(order_raw),)).fetchone()
            if not ord_row: abort(404)
            if ord_row['user_id']!=session['uid']: abort(403)
            order_id=ord_row['id']
            complaint_shop_id=ord_row['shop_id']
        else:
            try:
                complaint_shop_id=resolve_student_shop(request.form.get('shop_id'))['id']
            except ValueError as exc:
                flash(str(exc))
                return render_student_complaints(status_code=400)
        cur=db().execute("INSERT INTO complaints(user_id,order_id,shop_id,category,subject,description,status) VALUES(?,?,?,?,?,?,'Open')",(session['uid'],order_id,complaint_shop_id,category,subject,description))
        log_account_audit(session['uid'],'complaint_submitted',f'Complaint #{cur.lastrowid}: {subject}')
        db().commit()
        flash(f'Complaint #{cur.lastrowid} submitted. Track updates below.')
        return redirect(url_for('student_complaints'))
    return render_student_complaints()

@app.get('/student/complaints/<int:cid>')
@auth('student')
def student_complaint_detail(cid):
    c=db().execute('''SELECT c.*, o.filename AS order_filename, o.status AS order_status, s.name AS shop_name
        FROM complaints c LEFT JOIN orders o ON o.id=c.order_id LEFT JOIN shops s ON s.id=c.shop_id WHERE c.id=?''',(cid,)).fetchone()
    if not c: abort(404)
    if c['user_id']!=session['uid']: abort(403)
    return render_student_complaints(selected_complaint=c)

@app.post('/complaints/<int:cid>/status')
@auth('shop','admin')
def update_complaint_status(cid):
    c=db().execute('SELECT * FROM complaints WHERE id=?',(cid,)).fetchone()
    if not c: abort(404)
    if session['role']=='shop':
        cur_shop=current_shop()
        if not cur_shop or int(c['shop_id'] or 0)!=int(cur_shop['id']):
            abort(403)
    new_status=(request.form.get('status') or '').strip()
    note=clean_profile_text(request.form.get('resolution_note',''),500)
    esc_note=clean_profile_text(request.form.get('escalation_note',''),300)
    if new_status not in COMPLAINT_STATUSES or note is None or esc_note is None: abort(400)
    if request.form.get('escalate') in ('1','on','true'):
        escalated=1
    elif new_status in ('Resolved','Closed') and session['role']=='admin':
        escalated=0
    else:
        escalated=int(c['escalated'] or 0)
    final_esc_note=esc_note or (c['escalation_note'] if escalated else '')
    resolved_by=session['uid'] if new_status in ('Resolved','Closed') else c['resolved_by']
    resolved_at=datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S') if new_status in ('Resolved','Closed') else None
    db().execute('UPDATE complaints SET status=?, resolution_note=?, resolved_by=?, resolved_at=?, escalated=?, escalation_note=?, updated=CURRENT_TIMESTAMP WHERE id=?',(new_status,note,resolved_by,resolved_at,escalated,final_esc_note,cid))
    if c['order_id']:
        notify_student(c['order_id'],f'complaint-status:{cid}:{new_status}:{int(time.time())}',f'Complaint #{cid} {new_status.lower()}',f'Complaint "{c["subject"]}" marked {new_status}.')
    action_name='complaint_escalated' if (escalated and not c['escalated']) else 'complaint_updated'
    log_account_audit(c['user_id'],action_name,f'Complaint #{cid} -> {new_status}'+(' [ESCALATED]' if escalated else ''))
    if c['shop_id']:
        log_shop_audit(c['shop_id'],action_name,f'Complaint #{cid} -> {new_status}'+(' [ESCALATED]' if escalated else ''))
    db().commit()
    flash(f'Updated complaint #{cid} to {new_status}.')
    if session['role']=='admin':
        dest='admin_platform' if request.form.get('next')=='platform' else 'admin_dashboard'
        return redirect(url_for(dest))
    return redirect(url_for('shop'))

@app.get('/queue/status')
@auth('student','shop')
def queue_status():
    if session['role']=='shop':
        cur_shop=current_shop()
        sid=cur_shop['id']
        def_sid=default_shop_id()
        availability,estimates,statuses=queue_snapshot(shop_id=sid)
        payments={int(row['id']):{'method':row['payment_method'],'status':row['payment']} for row in db().execute('SELECT id,payment_method,payment FROM orders WHERE COALESCE(shop_id,?)=?',(def_sid,sid)).fetchall()}
        return {'availability':availability,'orders':estimates,'statuses':statuses,'payments':payments}
    try:
        sid=resolve_student_shop(request.args.get('shop_id'))['id']
    except ValueError:
        sid=default_shop()['id']
    availability,estimates,statuses=queue_snapshot(session['uid'],shop_id=sid)
    payments={int(row['id']):{'method':row['payment_method'],'status':row['payment']} for row in db().execute('SELECT id,payment_method,payment FROM orders WHERE user_id=?',(session['uid'],)).fetchall()}
    return {'availability':availability,'orders':estimates,'statuses':statuses,'payments':payments}

@app.get('/notifications')
@auth('student')
def notification_history():
    rows=db().execute('SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 100',(session['uid'],)).fetchall()
    unread=db().execute('SELECT COUNT(*) FROM notifications WHERE user_id=? AND read_at IS NULL',(session['uid'],)).fetchone()[0]
    return render_template('notifications.html',notifications=rows,unread_count=unread)

@app.get('/notifications/status')
@auth('student')
def notification_status():
    raw=request.args.get('after_id')
    try: after_id=int(raw) if raw is not None else None
    except ValueError: abort(400)
    if after_id is not None and after_id<0: abort(400)
    if after_id is None:
        rows=db().execute('SELECT id,order_id,event_key,title,message,created,read_at FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 50',(session['uid'],)).fetchall()
        rows=list(reversed(rows))
    else:
        rows=db().execute('SELECT id,order_id,event_key,title,message,created,read_at FROM notifications WHERE user_id=? AND id>? ORDER BY id LIMIT 100',(session['uid'],after_id)).fetchall()
    unread=db().execute('SELECT COUNT(*) FROM notifications WHERE user_id=? AND read_at IS NULL',(session['uid'],)).fetchone()[0]
    items=[]
    for row in rows:
        item=dict(row)
        safe_body,target_url=safe_lock_screen_notification(row['order_id'],row['event_key'],row['title'])
        item['lock_screen_body']=safe_body
        item['target_url']=target_url
        items.append(item)
    return {'unread_count':unread,'latest_id':int(rows[-1]['id']) if rows else (after_id or 0),
            'notifications':items}

@app.get('/notifications/push-config')
@auth('student','shop','admin')
def notification_push_config():
    cfg=webpush_config()
    active_count=db().execute('SELECT COUNT(*) FROM push_subscriptions WHERE user_id=? AND is_active=1',(session['uid'],)).fetchone()[0]
    return {
        'enabled':cfg['configured'],
        'delivery_ready':cfg['enabled'],
        'library_installed':cfg['library_installed'],
        'public_key':cfg['public_key'] if cfg['configured'] else '',
        'active_subscriptions':int(active_count),
    },200

def _valid_push_endpoint(endpoint):
    val=(endpoint or '').strip()
    if not val or len(val)>1024 or any(ch.isspace() or ord(ch)<32 for ch in val):
        return ''
    if not val.startswith('https://'):
        return ''
    host=val[8:].split('/',1)[0].split(':',1)[0].lower()
    if host in ('localhost','127.0.0.1','::1','[::1]','0.0.0.0'):
        return ''
    return val

@app.post('/notifications/push/subscribe')
@auth('student','shop','admin')
def push_subscribe():
    endpoint=_valid_push_endpoint(request.form.get('endpoint',''))
    p256dh=(request.form.get('p256dh','') or '').strip()
    auth_key=(request.form.get('auth','') or '').strip()
    if not endpoint:
        return {'error':'Valid HTTPS push endpoint is required.'},400
    if not re.fullmatch(r'^[A-Za-z0-9_-]{16,256}=*$',p256dh) or not re.fullmatch(r'^[A-Za-z0-9_-]{8,128}=*$',auth_key):
        return {'error':'Invalid Web Push encryption keys.'},400
    ua=(request.headers.get('User-Agent') or '')[:200]
    db().execute('''INSERT INTO push_subscriptions(user_id,endpoint,p256dh,auth,user_agent,is_active,last_error,updated)
        VALUES(?,?,?,?,?,1,'',CURRENT_TIMESTAMP)
        ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id,p256dh=excluded.p256dh,auth=excluded.auth,
        user_agent=excluded.user_agent,is_active=1,last_error='',updated=CURRENT_TIMESTAMP''',
        (session['uid'],endpoint,p256dh,auth_key,ua))
    db().commit()
    return {'status':'subscribed','active':True},200

@app.post('/notifications/push/unsubscribe')
@auth('student','shop','admin')
def push_unsubscribe():
    endpoint=(request.form.get('endpoint') or '').strip()
    if endpoint:
        db().execute('DELETE FROM push_subscriptions WHERE user_id=? AND endpoint=?',(session['uid'],endpoint))
    else:
        db().execute('DELETE FROM push_subscriptions WHERE user_id=?',(session['uid'],))
    db().commit()
    return {'status':'unsubscribed','active':False},200

@app.post('/notifications/<int:notification_id>/read')
@auth('student')
def mark_notification_read(notification_id):
    cur=db().execute('UPDATE notifications SET read_at=COALESCE(read_at,CURRENT_TIMESTAMP) WHERE id=? AND user_id=?',(notification_id,session['uid']))
    if cur.rowcount!=1: abort(404)
    db().commit(); return redirect(url_for('notification_history'))

@app.post('/notifications/read-all')
@auth('student')
def mark_all_notifications_read():
    db().execute('UPDATE notifications SET read_at=CURRENT_TIMESTAMP WHERE user_id=? AND read_at IS NULL',(session['uid'],))
    db().commit(); return redirect(url_for('notification_history'))

def enforce_upload_rate_limit():
    actor=f"user:{session['uid']}"
    limit=max(1,int(app.config.get('UPLOAD_RATE_LIMIT',20)))
    window=max(1,int(app.config.get('UPLOAD_RATE_WINDOW',60)))
    if is_rate_limited('upload',actor,limit,window):
        return abort_rate_limited(window,'Upload rate limit reached. Please wait a minute before submitting again.')
    record_rate_event('upload',actor,window)
    db().commit()
    return None

@app.post('/orders/quote')
@auth('student')
def order_quote():
    limited=enforce_upload_rate_limit()
    if limited: return limited
    try:
        target_shop=resolve_student_shop(request.form.get('shop_id'))
        sid=target_shop['id']
        options,documents,selected,page_charge,binding_charge,total_paise=quote_order(
            request.form,
            request.files.getlist('pdfs') or request.files.getlist('pdf'),
            request.form.getlist('page_ranges'),
            shop_id=sid,
            page_modes=request.form.getlist('page_modes'),
            first_n_values=request.form.getlist('first_n_pages'),
        )
        rates=pricing_config(sid)
        unit_rate=effective_page_rate_paise(options['mode'],paper_size=options['paper_size'],rates=rates,shop_id=sid)
        paper=paper_requirements(documents,options['copies'])
        single_total=sum(price_breakdown(selected,options['copies'],options['mode'],options['binding'],options['paper_size'],rates=rates,sidedness='single',sheets_saved=0,shop_id=sid))
        double_total=sum(price_breakdown(selected,options['copies'],options['mode'],options['binding'],options['paper_size'],rates=rates,sidedness='double',sheets_saved=paper['sheets_saved'],shop_id=sid))
        cost_savings_paise=max(0,single_total-double_total)
        payload={'documents':[{
                    'filename':d['filename'],'pages':d['pages'],'selected_pages':d['selected_pages'],
                    'page_range':d['page_range'],'selection_mode':d['selection_mode'],'selection_summary':d['selection_summary'],
                    'printed_pages':d['selected_pages']*options['copies'],
                    'page_charge_paise':d['selected_pages']*options['copies']*unit_rate,
                } for d in documents],
                'shop_id':sid,'shop_name':target_shop['name'],
                'total_pdf_pages':sum(d['pages'] for d in documents),
                'selected_pages':selected,'copies':options['copies'],
                'total_printed_pages':selected*options['copies'],
                'rate_per_page_paise':unit_rate,
                'binding_rate_paise':rates['spiral_binding_price_paise'] if options['binding']=='spiral' else 0,
                'mode':options['mode'],
                'mode_label':'Color' if options['mode']=='color' else 'Black & white',
                'paper_size':options['paper_size'],
                'sidedness':options['sidedness'],
                'sidedness_label':'Double-sided' if options['sidedness']=='double' else 'Single-sided',
                'binding':options['binding'],
                'binding_label':'Spiral binding' if options['binding']=='spiral' else 'No binding',
                'payment_method':options['payment_method'],
                'page_charge_paise':page_charge,
                'binding_charge_paise':binding_charge,'total_paise':total_paise,'total':total_paise//100,
                **paper,'recommend_double_sided':paper['sheets_saved']>0 and options['binding']!='spiral' and options['sidedness']!='double'}
        if cost_savings_paise>0:
            payload['cost_savings_paise']=cost_savings_paise
        return payload,200
    except ValueError as exc: return {'error':str(exc)},400

WALKING_SPEED_MPM=80.0

def haversine_meters(lat1,lng1,lat2,lng2):
    """Calculate great-circle distance in meters using the Haversine formula."""
    r=6371000.0
    p1,p2=math.radians(float(lat1)),math.radians(float(lat2))
    dp=math.radians(float(lat2)-float(lat1))
    dl=math.radians(float(lng2)-float(lng1))
    a=math.sin(dp/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2.0*r*math.atan2(math.sqrt(a),math.sqrt(max(0.0,1.0-a)))

def format_distance_label(meters):
    if meters is None:
        return None
    if meters<1000.0:
        return f'{int(round(meters))} m'
    return f'{meters/1000.0:.2f} km'

def estimate_walking_minutes(meters):
    if meters is None:
        return None
    if meters<=0:
        return 0
    return int(math.ceil(meters/WALKING_SPEED_MPM))

def printer_orderable_error(printer,ord_options,shop_id=None,has_printing_job=None):
    """Return a user-facing reason if a printer cannot immediately accept an order, else None."""
    sid=int(shop_id if shop_id is not None else printer['shop_id'])
    is_open,hours_note=shop_open_state(shop_id=sid)
    if not is_open:
        return f'Shop closed ({hours_note})'
    cfg=queue_config(sid)
    if not cfg['printer_available']:
        return 'Shop queue temporarily paused'
    if not int(printer['is_active']):
        return 'Printer deactivated'
    st=(printer['status'] or '').strip().lower()
    if st=='busy':
        if has_printing_job is None:
            has_printing_job=bool(db().execute("SELECT 1 FROM orders WHERE printer_id=? AND shop_id=? AND status='Printing' LIMIT 1",(int(printer['id']),sid)).fetchone())
        if not has_printing_job:
            note=(row_get(printer,'status_note','') or '').strip()
            return 'Printer busy'+(f' ({note})' if note else '')
    elif st!='available':
        note=(row_get(printer,'status_note','') or '').strip()
        return f'Printer {st}'+(f' ({note})' if note else '')
    svc=shop_service_config(sid)
    if ord_options.get('binding')=='spiral' and not svc['supports_binding']:
        return 'Shop does not offer spiral binding'
    if ord_options.get('payment_method')=='Cash' and not svc['accepts_cash']:
        return 'Shop accepts UPI only (Cash at Pickup disabled)'
    if ord_options.get('payment_method')=='UPI' and not svc['accepts_upi']:
        return 'Shop accepts Cash at Pickup only'
    return printer_compatibility_error(printer,ord_options)

def compare_nearby_printers(options,documents,student_lat=None,student_lng=None,sort_by='best',now=None,filters=None):
    """Compare eligible printers across active shops using Haversine distance, ETA, and independent shop pricing."""
    now=int(time.time() if now is None else now)
    filters=filters or {}
    req_payment=(filters.get('payment_method') or '').strip()
    req_open_only=bool(filters.get('open_only'))
    req_binding=bool(filters.get('require_binding'))
    req_max_rate=filters.get('max_rate_paise')
    req_max_dist=filters.get('max_distance_m')
    sort_key=(sort_by or 'best').strip().lower()
    if sort_key not in ('best','nearest','cheapest','fastest'):
        sort_key='best'
    has_student_loc=(student_lat is not None and student_lng is not None)
    selected_pages=sum(int(doc['selected_pages']) for doc in documents)
    paper=paper_requirements(documents,options['copies'])
    shops=active_shops_list()
    eligible=[]
    unavailable=[]

    for s in shops:
        sid=int(s['id'])
        is_open,hours_note=shop_open_state(now=now,shop_id=sid)
        cfg=queue_config(sid)
        rates=pricing_config(sid)
        svc=shop_service_config(sid)
        payment_methods=[]
        if svc['accepts_upi']: payment_methods.append('UPI')
        if svc['accepts_cash']: payment_methods.append('Cash')
        unit_rate=effective_page_rate_paise(options['mode'],options['paper_size'],rates=rates,shop_id=sid)
        page_charge,binding_charge=price_breakdown(
            selected_pages,options['copies'],options['mode'],options['binding'],
            options['paper_size'],rates=rates,sidedness=options['sidedness'],
            sheets_saved=paper['sheets_saved'],shop_id=sid
        )
        total_paise=page_charge+binding_charge
        shop_lat=row_get(s,'latitude',None)
        shop_lng=row_get(s,'longitude',None)
        has_shop_coords=(shop_lat is not None and shop_lng is not None and shop_lat!='' and shop_lng!='')
        distance_m=haversine_meters(student_lat,student_lng,float(shop_lat),float(shop_lng)) if (has_student_loc and has_shop_coords) else None
        walking_min=estimate_walking_minutes(distance_m)
        downtime_sec=max(0,int(cfg['printer_paused_until'])-now)
        downtime_min=(downtime_sec+59)//60 if downtime_sec>0 else 0
        overview=shop_printers_overview(sid)
        shop_hours=f"{setting('shop_open_time','00:00',shop_id=sid)}-{setting('shop_close_time','23:59',shop_id=sid)}"

        for p in overview['printers']:
            if not int(p['is_active']):
                continue
            has_printing_job=any(ord_row['status']=='Printing' for ord_row in p.get('assigned_orders',[]))
            reason=printer_orderable_error(p,options,shop_id=sid,has_printing_job=has_printing_job)
            if reason is None:
                if req_open_only and not is_open:
                    reason=f'Shop closed ({hours_note})'
                elif req_binding and not svc['supports_binding']:
                    reason='Shop does not offer spiral binding'
                elif req_payment=='Cash' and not svc['accepts_cash']:
                    reason='Shop accepts UPI only (Cash at Pickup disabled)'
                elif req_payment=='UPI' and not svc['accepts_upi']:
                    reason='Shop accepts Cash at Pickup only'
                elif req_max_rate is not None and unit_rate>req_max_rate:
                    reason=f'Rate ₹{money(unit_rate)}/pg exceeds ₹{money(req_max_rate)}/pg filter'
                elif req_max_dist is not None and (distance_m is None or distance_m>req_max_dist):
                    reason='Set location to filter by distance' if distance_m is None else f'Outside {req_max_dist} m filter ({format_distance_label(distance_m)})'
            speed=int(p['color_ppm']) if options['mode']=='color' else int(p['bw_ppm'])
            printed_pages=selected_pages*int(options['copies'])
            job_print_sec=(printed_pages*60+max(1,speed)-1)//max(1,speed)
            job_bind_sec=(int(cfg['binding_minutes'])*60) if options['binding']=='spiral' else 0
            job_duration_sec=job_print_sec+job_bind_sec
            queue_sec=downtime_sec+int(p.get('estimated_seconds',int(p['estimated_minutes'])*60))
            completion_sec=queue_sec+job_duration_sec
            queue_wait_min=(queue_sec+59)//60
            print_min=(job_duration_sec+59)//60
            completion_min=(completion_sec+59)//60
            earliest_pickup_min=max(completion_min,walking_min) if walking_min is not None else completion_min
            caps=[]
            if p['supports_bw']: caps.append('B&W')
            if p['supports_color']: caps.append('Color')
            if p['supports_a4']: caps.append('A4')
            if p['supports_a3']: caps.append('A3')
            if p['supports_duplex']: caps.append('Duplex')

            entry={
                'shop_id':sid,
                'shop_name':s['name'],
                'shop_location':row_get(s,'location','') or '',
                'shop_address':row_get(s,'address','') or '',
                'shop_lat':float(shop_lat) if has_shop_coords else None,
                'shop_lng':float(shop_lng) if has_shop_coords else None,
                'shop_open':is_open,
                'shop_hours':shop_hours,
                'shop_hours_note':hours_note,
                'shop_specialty':svc['shop_specialty'],
                'supports_binding':svc['supports_binding'],
                'accepts_cash':svc['accepts_cash'],
                'accepts_upi':svc['accepts_upi'],
                'payment_methods':payment_methods,
                'service_tags':([*caps]+(['Spiral Binding'] if svc['supports_binding'] else ['No Binding'])+payment_methods),
                'printer_id':int(p['id']),
                'printer_name':p['name'],
                'printer_status':p['status'],
                'printer_status_note':row_get(p,'status_note','') or '',
                'capabilities':caps,
                'speed_ppm':speed,
                'queue_orders':int(p['assigned_count']),
                'queue_pages':int(p['assigned_pages']),
                'downtime_minutes':downtime_min,
                'queue_wait_minutes':queue_wait_min,
                'print_minutes':print_min,
                'completion_minutes':completion_min,
                'pickup_epoch':now+completion_sec,
                'distance_m':round(distance_m,1) if distance_m is not None else None,
                'distance_label':format_distance_label(distance_m),
                'walking_minutes':walking_min,
                'earliest_pickup_minutes':earliest_pickup_min,
                'rate_per_page_paise':unit_rate,
                'binding_rate_paise':rates['spiral_binding_price_paise'] if options['binding']=='spiral' else 0,
                'page_charge_paise':page_charge,
                'binding_charge_paise':binding_charge,
                'total_paise':total_paise,
                'total':total_paise//100,
                'total_label':money(total_paise),
                'highlights':[],
                'score':None,
                'orderable':reason is None,
                'unavailable_reason':reason or '',
            }
            if reason is None:
                eligible.append(entry)
            else:
                unavailable.append(entry)

    if eligible:
        min_price=min(e['total_paise'] for e in eligible)
        max_price=max(e['total_paise'] for e in eligible)
        min_pickup=min(e['earliest_pickup_minutes'] for e in eligible)
        max_pickup=max(e['earliest_pickup_minutes'] for e in eligible)
        dists=[e['distance_m'] for e in eligible if e['distance_m'] is not None]
        min_dist=min(dists) if dists else None
        max_dist=max(dists) if dists else None

        def norm_val(val,lo,hi):
            return 0.0 if hi<=lo else (val-lo)/float(hi-lo)

        for e in eligible:
            np=norm_val(e['total_paise'],min_price,max_price)
            nt=norm_val(e['earliest_pickup_minutes'],min_pickup,max_pickup)
            if e['distance_m'] is not None and min_dist is not None:
                nd=norm_val(e['distance_m'],min_dist,max_dist)
                raw_score=0.35*np+0.35*nt+0.30*nd
            else:
                raw_score=0.50*np+0.50*nt
            e['score']=round(raw_score,4)
            e['match_percent']=int(round(100.0*(1.0-raw_score)))

        def key_best(e):
            return (e['score'],e['total_paise'],e['earliest_pickup_minutes'],e['distance_m'] if e['distance_m'] is not None else float('inf'),e['shop_id'],e['printer_id'])
        def key_cheapest(e):
            return (e['total_paise'],e['earliest_pickup_minutes'],e['distance_m'] if e['distance_m'] is not None else float('inf'),e['shop_id'],e['printer_id'])
        def key_fastest(e):
            return (e['earliest_pickup_minutes'],e['completion_minutes'],e['total_paise'],e['distance_m'] if e['distance_m'] is not None else float('inf'),e['shop_id'],e['printer_id'])
        def key_nearest(e):
            return (0 if e['distance_m'] is not None else 1,e['distance_m'] if e['distance_m'] is not None else float('inf'),e['score'],e['earliest_pickup_minutes'],e['total_paise'],e['shop_id'],e['printer_id'])

        best_item=min(eligible,key=key_best)
        cheap_item=min(eligible,key=key_cheapest)
        fast_item=min(eligible,key=key_fastest)
        with_dist=[e for e in eligible if e['distance_m'] is not None]
        near_item=min(with_dist,key=key_nearest) if with_dist else None

        best_item['highlights'].append('Best match')
        cheap_item['highlights'].append('Cheapest')
        fast_item['highlights'].append('Fastest')
        if near_item is not None:
            near_item['highlights'].append('Nearest')

        sorters={'best':key_best,'nearest':key_nearest,'cheapest':key_cheapest,'fastest':key_fastest}
        eligible.sort(key=sorters[sort_key])

    return {
        'eligible':eligible,
        'unavailable':unavailable,
        'sort_by':sort_key,
        'location_used':has_student_loc,
        'scoring_mode':'weighted_location' if (has_student_loc and any(e['distance_m'] is not None for e in eligible)) else 'price_time_fallback',
        'selected_pages':selected_pages,
        'copies':options['copies'],
        'total_printed_pages':selected_pages*int(options['copies']),
        **paper,
    }

@app.get('/api/locations/shops')
@auth('student','shop','admin')
def api_location_shops():
    q=(request.args.get('q') or '').strip()
    if len(q)>200:
        return {'error':'Search query is too long.'},400
    return {'shops':search_registered_shops(q,limit=12)},200

@app.get('/api/locations/search')
@auth('student','shop','admin')
def api_location_search():
    actor=f"user:{session.get('uid')}:{client_actor()}"
    if is_rate_limited('geocode',actor,30,60):
        return abort_rate_limited(60,'Too many address search requests. Please wait a moment.')
    record_rate_event('geocode',actor,60); db().commit()
    q=(request.args.get('q') or '').strip()
    mode=(request.args.get('mode') or 'explicit').strip().lower()
    if mode not in ('autocomplete','explicit'):
        mode='explicit'
    if len(q)<2:
        return {'error':'Enter at least 2 characters to search.'},400
    shops=search_registered_shops(q,limit=10)
    cfg=geocoding_config()
    if mode=='autocomplete' and not cfg['allow_autocomplete']:
        return {
            'shops':shops,
            'places':[],
            'external_enabled':cfg['enabled'],
            'external_autocomplete':False,
            'attribution':cfg['attribution'],
            'notice':'Press Search to look up external addresses, colleges, landmarks, or PIN codes.',
        },200
    if not cfg['enabled']:
        return {
            'shops':shops,
            'places':[],
            'external_enabled':False,
            'external_autocomplete':False,
            'notice':'External address search is disabled. Select a registered CampusPrint shop or pin manually on the map.',
        },200
    try:
        places=geocode_search_external(q,limit=6)
        return {
            'shops':shops,
            'places':places,
            'external_enabled':True,
            'external_autocomplete':cfg['allow_autocomplete'],
            'attribution':cfg['attribution'],
        },200
    except ValueError as exc:
        return {'error':str(exc),'shops':shops,'places':[]},400
    except GeocodingError as exc:
        return {'error':str(exc),'shops':shops,'places':[],'geocoder_unavailable':True},503

@app.get('/api/locations/reverse')
@auth('student','shop','admin')
def api_location_reverse():
    actor=f"user:{session.get('uid')}:{client_actor()}"
    if is_rate_limited('geocode',actor,30,60):
        return abort_rate_limited(60,'Too many reverse geocoding requests. Please wait a moment.')
    record_rate_event('geocode',actor,60); db().commit()
    try:
        result=geocode_reverse_external(request.args.get('lat',''),request.args.get('lng',''))
        return result,200
    except ValueError as exc:
        return {'error':str(exc)},400
    except GeocodingError as exc:
        return {'error':str(exc),'geocoder_unavailable':True},503

@app.post('/api/uploads/presign')
@auth('student')
def presign_upload():
    limited=enforce_upload_rate_limit()
    if limited: return limited
    limits=platform_settings()
    max_bytes=limits['max_upload_mb']*1024*1024
    raw_name=(request.form.get('filename') or '').strip()
    original=Path(raw_name).name
    if not original.lower().endswith('.pdf'):
        return {'error':'Every document must be a PDF file.'},400
    filename=secure_filename(original) or 'document.pdf'
    if not filename.lower().endswith('.pdf'): filename='document.pdf'
    try:
        size_bytes=int((request.form.get('size_bytes') or '0').strip())
    except (TypeError,ValueError):
        return {'error':'Invalid PDF file size.'},400
    if size_bytes<=0 or size_bytes>max_bytes:
        return {'error':f"Each PDF must be smaller than {limits['max_upload_mb']} MB."},400
    store=storage()
    if not getattr(store,'supports_direct_upload',False):
        return {'mode':'multipart'},200
    upload_id=uuid.uuid4().hex
    object_key=f"orders/{session['uid']}/{upload_id}.pdf"
    expires_at=int(time.time())+1800
    signed_url=store.create_signed_upload_url(object_key,expires_in=120)
    db().execute(
        "INSERT INTO staged_uploads(id,user_id,object_key,filename,size_bytes,pages,status,expires_at) VALUES(?,?,?,?,?,0,'pending',?)",
        (upload_id,session['uid'],object_key,filename,size_bytes,expires_at),
    )
    db().commit()
    return {'mode':'direct','upload_id':upload_id,'signed_url':signed_url,'method':'PUT','content_type':'application/pdf','expires_at':expires_at},200

@app.post('/api/uploads/validate')
@auth('student')
def validate_staged_upload():
    upload_id=(request.form.get('upload_id') or '').strip()
    if not upload_id:
        return {'error':'Upload reference is required.'},400
    row=db().execute('SELECT * FROM staged_uploads WHERE id=? AND user_id=?',(upload_id,session['uid'])).fetchone()
    if not row:
        return {'error':'Staged upload not found.'},404
    now_ts=int(time.time())
    if int(row['expires_at'] or 0)<=now_ts:
        try: storage().delete(row['object_key'])
        except Exception: pass
        db().execute('DELETE FROM staged_uploads WHERE id=?',(upload_id,))
        db().commit()
        return {'error':'Upload session expired. Re-upload your PDF.'},400
    limits=platform_settings()
    max_bytes=limits['max_upload_mb']*1024*1024
    store=storage()
    try:
        data=store.get_bytes(row['object_key'],max_bytes)
        if not data:
            raise ValueError('Uploaded PDF was not found in private storage. Try uploading again.')
        pages=validate_pdf_bytes(data,row['filename'],limits)
    except ValueError as exc:
        try: store.delete(row['object_key'])
        except Exception: pass
        db().execute('DELETE FROM staged_uploads WHERE id=?',(upload_id,))
        db().commit()
        return {'error':str(exc)},400
    db().execute("UPDATE staged_uploads SET status='validated',pages=?,size_bytes=? WHERE id=? AND user_id=?",(pages,len(data),upload_id,session['uid']))
    db().commit()
    return {'upload_id':upload_id,'filename':row['filename'],'pages':pages,'size_bytes':len(data),'status':'validated'},200

@app.post('/orders/compare')
@auth('student')
def compare_orders():
    actor=f"user:{session.get('uid')}"
    if is_rate_limited('compare',actor,60,60):
        return abort_rate_limited(60,'Too many comparison requests. Please wait a moment and try again.')
    record_rate_event('compare',actor,60)
    try:
        options=order_options(request.form)
        student_lat,student_lng=parse_coordinates(request.form.get('student_lat',''),request.form.get('student_lng',''))
        files=[f for f in (request.files.getlist('pdfs') or request.files.getlist('pdf')) if f and f.filename]
        staged_ids=[s.strip() for s in request.form.getlist('staged_upload_ids') if s and s.strip()]
        uses_sample_pages=False
        if files:
            documents=validate_documents(files,request.form.getlist('page_ranges'),page_modes=request.form.getlist('page_modes'),first_n_values=request.form.getlist('first_n_pages'))
        elif staged_ids:
            documents=load_staged_documents(staged_ids,request.form.getlist('page_ranges'),page_modes=request.form.getlist('page_modes'),first_n_values=request.form.getlist('first_n_pages'))
        else:
            uses_sample_pages=True
            try:
                sample_pages=max(1,min(1000,int((request.form.get('sample_pages') or '1').strip())))
            except (TypeError,ValueError):
                sample_pages=1
            documents=[{'filename':'sample.pdf','pages':sample_pages,'selected_pages':sample_pages,'page_range':'','selection_mode':'all'}]
        sort_by=request.form.get('sort_by','best')
        f_mode=(request.form.get('filter_mode') or '').strip().lower()
        if f_mode in ('bw','color'):
            options=dict(options); options['mode']=f_mode
        f_size=(request.form.get('filter_paper_size') or '').strip().upper()
        if f_size in ('A4','A3'):
            options=dict(options); options['paper_size']=f_size
        f_duplex=(request.form.get('filter_duplex') or '').strip().lower() in ('1','true','on','yes')
        if f_duplex:
            options=dict(options); options['sidedness']='double'
        f_binding=(request.form.get('filter_binding') or '').strip().lower() in ('1','true','on','yes')
        if f_binding:
            options=dict(options); options['binding']='spiral'
        f_payment=(request.form.get('filter_payment') or '').strip()
        if f_payment in ('UPI','Cash'):
            options=dict(options); options['payment_method']=f_payment
        else:
            f_payment=''
        f_open=(request.form.get('filter_open_only') or '').strip().lower() in ('1','true','on','yes')
        f_max_rate_raw=(request.form.get('filter_max_rate') or '').strip()
        f_max_rate_paise=None
        if f_max_rate_raw:
            try:
                f_max_rate_paise=int(Decimal(f_max_rate_raw)*100)
                if f_max_rate_paise<0: f_max_rate_paise=None
            except (InvalidOperation,ValueError):
                f_max_rate_paise=None
        f_max_dist_raw=(request.form.get('filter_max_distance_m') or '').strip()
        f_max_dist_m=int(f_max_dist_raw) if f_max_dist_raw.isdigit() and int(f_max_dist_raw)>0 else None
        req_filters={'payment_method':f_payment,'open_only':f_open,'require_binding':f_binding,'max_rate_paise':f_max_rate_paise,'max_distance_m':f_max_dist_m}
        result=compare_nearby_printers(options,documents,student_lat=student_lat,student_lng=student_lng,sort_by=sort_by,filters=req_filters)
        result['uses_sample_pages']=uses_sample_pages
        result['active_filters']={'mode':f_mode if f_mode in ('bw','color') else '','paper_size':f_size if f_size in ('A4','A3') else '','duplex':f_duplex,'binding':f_binding,'payment_method':f_payment,'open_only':f_open,'max_rate_paise':f_max_rate_paise,'max_distance_m':f_max_dist_m}
        return result,200
    except ValueError as exc:
        return {'error':str(exc)},400

@app.post('/orders')
@auth('student')
def create_order():
    limited=enforce_upload_rate_limit()
    if limited: return limited
    sub_tok=(request.form.get('submission_token') or '').strip()
    if sub_tok:
        used_tokens=list(session.get('used_order_tokens',[]))
        existing_tok=db().execute('SELECT 1 FROM order_submission_tokens WHERE token=?',(sub_tok,)).fetchone()
        if sub_tok in used_tokens or existing_tok:
            flash('This order was already submitted.')
            return redirect(url_for('student'))
    created_keys=[]
    store=storage()
    try:
        target_shop=resolve_student_shop(request.form.get('shop_id'))
        sid=target_shop['id']
        is_open,hours_note=shop_open_state(shop_id=sid)
        if not is_open: raise ValueError(f'The shop is currently not accepting new orders ({hours_note}).')
        options,documents,selected,page_charge,binding_charge,total_paise=quote_order(request.form,request.files.getlist('pdfs') or request.files.getlist('pdf'),request.form.getlist('page_ranges'),shop_id=sid)
        svc=shop_service_config(sid)
        if options['binding']=='spiral' and not svc['supports_binding']:
            raise ValueError('Selected print shop does not offer spiral binding.')
        if options['payment_method']=='Cash' and not svc['accepts_cash']:
            raise ValueError('Selected print shop accepts UPI only (Cash at Pickup is disabled).')
        if options['payment_method']=='UPI' and not svc['accepts_upi']:
            raise ValueError('Selected print shop accepts Cash at Pickup only.')
        raw_pid=(request.form.get('printer_id') or '').strip()
        assigned_pid=None
        assigned_printer_name=None
        if raw_pid:
            if not raw_pid.isdigit() or int(raw_pid)<=0:
                raise ValueError('Select a valid printer for the chosen shop.')
            chosen_printer=db().execute('SELECT * FROM printers WHERE id=? AND shop_id=?',(int(raw_pid),sid)).fetchone()
            if not chosen_printer:
                raise ValueError('Selected printer does not belong to the chosen print shop.')
            compat_err=printer_orderable_error(chosen_printer,options,shop_id=sid)
            if compat_err:
                raise ValueError(compat_err)
            assigned_pid=int(chosen_printer['id'])
            assigned_printer_name=chosen_printer['name']
        else:
            ensure_default_printer(sid)
            active_printers=db().execute('SELECT * FROM printers WHERE shop_id=? AND is_active=1',(sid,)).fetchall()
            if active_printers and not any(printer_compatibility_error(p,options) is None for p in active_printers):
                raise ValueError('This print shop does not have an active printer supporting the selected print options (color, paper size, or duplex).')
        total=total_paise//100
        stored_documents=[]
        for doc in documents:
            if doc.get('staged_id') and doc.get('stored'):
                stored=doc['stored']
            else:
                obj_key=f"orders/{session['uid']}/{uuid.uuid4().hex}.pdf" if store.provider_name!='local' else uuid.uuid4().hex+'.pdf'
                stored=store.put_bytes(obj_key,doc['data'])
                created_keys.append(stored)
            stored_documents.append((doc,stored))
        db().execute('BEGIN IMMEDIATE')
        acquire_tx_lock(db(),'create_order_user',session['uid'])
        if sub_tok:
            tok_claim=db().execute('INSERT OR IGNORE INTO order_submission_tokens(token,user_id,created_at) VALUES(?,?,?)',(sub_tok,session['uid'],int(time.time())))
            if tok_claim.rowcount!=1:
                db().rollback()
                for key in created_keys: store.delete(key)
                flash('This order was already submitted.')
                return redirect(url_for('student'))
        for doc,_ in stored_documents:
            if doc.get('staged_id'):
                st_upd=db().execute("UPDATE staged_uploads SET status='committed' WHERE id=? AND user_id=? AND status='validated'",(doc['staged_id'],session['uid']))
                if st_upd.rowcount!=1:
                    raise ValueError('One or more uploaded PDFs are no longer available. Re-upload and try again.')
        if options['payment_method']=='Cash':
            try: pending_limit=int(setting('pending_cash_order_limit','3',shop_id=sid))
            except (TypeError,ValueError): pending_limit=3
            pending=db().execute("SELECT COUNT(*) FROM orders WHERE user_id=? AND shop_id=? AND payment_method='Cash' AND payment='Unpaid' AND status NOT IN ('Rejected','Cancelled','Collected')",(session['uid'],sid)).fetchone()[0]
            if pending>=pending_limit: raise ValueError('You have reached the limit for pending Cash at Pickup orders.')
        total_pages=sum(doc['pages'] for doc in documents)
        display_name=documents[0]['filename'] if len(documents)==1 else f"{documents[0]['filename']} + {len(documents)-1} more"
        initial_status='Awaiting acceptance' if options['payment_method']=='Cash' else 'Awaiting payment'
        cur=db().execute('''INSERT INTO orders(user_id,shop_id,printer_id,filename,stored,pages,copies,mode,binding,total,paper_size,sidedness,instructions,selected_pages,total_paise,page_charge_paise,binding_charge_paise,payment_method,status)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(session['uid'],sid,assigned_pid,display_name,stored_documents[0][1],total_pages,options['copies'],options['mode'],options['binding'],total,options['paper_size'],options['sidedness'],options['instructions'],selected,total_paise,page_charge,binding_charge,options['payment_method'],initial_status))
        for doc,stored in stored_documents:
            db().execute('INSERT INTO order_documents(order_id,filename,stored,pages,selected_pages,page_range) VALUES(?,?,?,?,?,?)',
                (cur.lastrowid,doc['filename'],stored,doc['pages'],doc['selected_pages'],doc['page_range']))
        printer_detail=f' · Printer #{assigned_pid} ({assigned_printer_name})' if assigned_pid else ''
        log_order_audit(cur.lastrowid,'order_created',old_status=None,new_status=initial_status,old_payment=None,new_payment='Unpaid',amount_paise=total_paise,details=f'{options["payment_method"]} · {len(stored_documents)} PDF(s){printer_detail}')
        db().commit()
        if sub_tok:
            used_tokens=list(session.get('used_order_tokens',[]))
            used_tokens.append(sub_tok)
            session['used_order_tokens']=used_tokens[-25:]
        if options['payment_method']=='Cash':
            flash(f'Cash at Pickup order #{cur.lastrowid} submitted and awaiting shopkeeper acceptance.')
    except ValueError as exc:
        db().rollback()
        for key in created_keys:
            try: store.delete(key)
            except Exception: pass
        flash(str(exc))
        return render_student(form_prefill=request.form,order_error=str(exc)),400
    except Exception:
        db().rollback()
        for key in created_keys:
            try: store.delete(key)
            except Exception: pass
        err_msg='Could not save the order. Please try again.'
        flash(err_msg)
        return render_student(form_prefill=request.form,order_error=err_msg),400
    return redirect(url_for('payment',oid=cur.lastrowid))

def order(oid):
    o=db().execute('SELECT * FROM orders WHERE id=?',(oid,)).fetchone()
    if not o: abort(404)
    return o

class GatewayError(Exception):
    pass

def gateway_config():
    key_id=os.getenv('RAZORPAY_KEY_ID','').strip()
    key_secret=os.getenv('RAZORPAY_KEY_SECRET','').strip()
    webhook_secret=os.getenv('RAZORPAY_WEBHOOK_SECRET','').strip()
    api_base=(os.getenv('RAZORPAY_API_BASE','https://api.razorpay.com/v1').strip() or 'https://api.razorpay.com/v1').rstrip('/')
    enabled=bool(key_id and key_secret)
    if not enabled: mode='unconfigured'
    elif key_id.startswith('rzp_test_'): mode='sandbox'
    else: mode='live'
    return {
        'provider':'razorpay',
        'key_id':key_id,
        'key_secret':key_secret,
        'webhook_secret':webhook_secret,
        'api_base':api_base,
        'enabled':enabled,
        'webhook_enabled':bool(webhook_secret),
        'mode':mode,
    }

def razorpay_request(method,path,payload=None):
    cfg=gateway_config()
    if not cfg['enabled']:
        raise GatewayError('Automated UPI payment gateway credentials are not configured.')
    if not cfg['api_base'].startswith('https://'):
        raise GatewayError('Payment gateway API base URL must use HTTPS.')
    url=f"{cfg['api_base']}/{path.lstrip('/')}"
    auth_token=base64.b64encode(f"{cfg['key_id']}:{cfg['key_secret']}".encode('utf-8')).decode('ascii')
    headers={'Authorization':f'Basic {auth_token}','Accept':'application/json'}
    data=None
    if payload is not None:
        data=json.dumps(payload).encode('utf-8')
        headers['Content-Type']='application/json'
    req=urllib.request.Request(url,data=data,headers=headers,method=method.upper())
    try:
        with urllib.request.urlopen(req,timeout=10) as resp:
            body=resp.read().decode('utf-8')
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        err_msg='Payment gateway request failed.'
        try:
            parsed=json.loads(exc.read().decode('utf-8'))
            err_msg=(parsed.get('error',{}).get('description') or err_msg)[:180]
        except Exception:
            pass
        raise GatewayError(err_msg) from exc
    except (urllib.error.URLError,OSError,ValueError) as exc:
        raise GatewayError('Could not reach the payment gateway. Please try again.') from exc

def verify_razorpay_checkout_signature(gateway_order_id,gateway_payment_id,signature,key_secret):
    if not gateway_order_id or not gateway_payment_id or not signature or not key_secret:
        return False
    expected=hmac.new(key_secret.encode('utf-8'),f'{gateway_order_id}|{gateway_payment_id}'.encode('utf-8'),hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected,signature)

def verify_razorpay_webhook_signature(raw_body,signature,webhook_secret):
    if not raw_body or not signature or not webhook_secret:
        return False
    expected=hmac.new(webhook_secret.encode('utf-8'),raw_body,hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected,signature)

def resolve_gateway_tx_mode(payment_entity=None):
    if payment_entity and isinstance(payment_entity.get('livemode'),bool):
        return 'live' if payment_entity['livemode'] else 'test'
    mode=gateway_config()['mode']
    if mode=='sandbox': return 'test'
    if mode=='live': return 'live'
    return ''

def resolve_gateway_method(payment_entity):
    if not payment_entity: return ''
    method=(payment_entity.get('method') or '').strip().lower()
    if method=='wallet':
        wallet=(payment_entity.get('wallet') or '').strip().lower()
        if wallet: return f'wallet:{wallet}'[:32]
    return method[:32]

def finalize_gateway_payment(oid,gateway_order_id,payment_entity,source='gateway'):
    pay_id=(payment_entity.get('id') or '').strip()
    entity_order_id=(payment_entity.get('order_id') or '').strip()
    currency=(payment_entity.get('currency') or '').strip().upper()
    status=(payment_entity.get('status') or '').strip().lower()
    captured_flag=payment_entity.get('captured')
    tx_mode=resolve_gateway_tx_mode(payment_entity)
    pay_method=resolve_gateway_method(payment_entity)
    mode_tag=' [Test Mode]' if tx_mode=='test' else ''
    try: amount_paise=int(payment_entity.get('amount',-1))
    except (TypeError,ValueError): amount_paise=-1

    db().execute('BEGIN IMMEDIATE')
    o=order(oid)
    attempt=db().execute('SELECT * FROM gateway_payments WHERE order_id=? AND gateway_order_id=?',(oid,gateway_order_id)).fetchone()
    attempt_mode=(row_get(attempt,'mode','') or '').strip().lower() if attempt else ''
    if attempt and attempt_mode and tx_mode and attempt_mode!=tx_mode:
        log_order_audit(oid,'gateway_mode_mismatch',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],amount_paise=amount_paise if amount_paise>=0 else None,details=f'{source}: attempt mode {attempt_mode} vs tx mode {tx_mode}',actor_id=None,actor_role='gateway')
        db().commit()
        raise ValueError('Payment gateway mode mismatch (test vs live).')
    if not attempt or o['payment_method']!='UPI' or not entity_order_id or entity_order_id!=gateway_order_id or currency!='INR' or amount_paise!=int(o['total_paise']) or amount_paise!=int(attempt['amount_paise']):
        log_order_audit(oid,'gateway_validation_failed',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],amount_paise=amount_paise if amount_paise>=0 else None,details=f'{source}: mismatch for {gateway_order_id}{mode_tag}',actor_id=None,actor_role='gateway')
        db().commit()
        raise ValueError('Payment amount, currency, or order identity mismatch.')

    if status=='captured':
        if captured_flag is False:
            db().rollback(); raise ValueError('Payment is not marked captured.')
        if not pay_id:
            db().rollback(); raise ValueError('Missing payment ID.')
        if o['payment'] in ('Verified','Partially refunded','Refunded'):
            if o['gateway_payment_id']==pay_id or o['reference']==pay_id:
                db().rollback(); return 'already_verified'
            db().execute("UPDATE gateway_payments SET gateway_payment_id=COALESCE(gateway_payment_id,?),status='duplicate_captured',mode=COALESCE(NULLIF(mode,''),?),payment_method_detail=COALESCE(NULLIF(payment_method_detail,''),?),updated=CURRENT_TIMESTAMP WHERE id=?",(pay_id,tx_mode,pay_method,attempt['id']))
            log_order_audit(oid,'duplicate_payment_detected',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],amount_paise=amount_paise,details=f'{source}: duplicate payment {pay_id}{mode_tag}',actor_id=None,actor_role='gateway')
            db().commit(); return 'duplicate_ignored'
        other=db().execute('SELECT id FROM orders WHERE (reference=? OR gateway_payment_id=?) AND id<>?',(pay_id,pay_id,oid)).fetchone()
        if other:
            db().rollback(); raise ValueError('Payment ID already linked to another order.')
        db().execute("UPDATE gateway_payments SET gateway_payment_id=?,status='captured',error_message='',mode=?,payment_method_detail=?,updated=CURRENT_TIMESTAMP WHERE id=?",(pay_id,tx_mode,pay_method,attempt['id']))
        if o['status']=='Awaiting payment' and o['payment'] in ('Unpaid','Pending verification'):
            cur=db().execute('''UPDATE orders SET payment='Verified',status='Queued',payment_verified_at=CURRENT_TIMESTAMP,
                payment_amount_paise=total_paise,reference=?,gateway_provider='razorpay',gateway_order_id=?,
                gateway_payment_id=?,gateway_status='captured',gateway_error='',gateway_mode=?,gateway_method=?
                WHERE id=? AND status='Awaiting payment' AND payment_verified_at IS NULL''',
                (pay_id,gateway_order_id,pay_id,tx_mode,pay_method,oid))
            if cur.rowcount!=1: db().rollback(); raise ValueError('Order state changed during verification.')
            db().execute('INSERT OR IGNORE INTO print_queue(order_id) VALUES(?)',(oid,))
            method_note=f' via {pay_method.upper()}' if pay_method else ''
            notify_student(oid,f'payment-verified:{oid}','Payment verified',f'Automated Razorpay payment{method_note} for order #{oid} has been confirmed{mode_tag}.')
            notify_student(oid,f'order-accepted:{oid}','Order accepted',f'Order #{oid} has been accepted and added to the print queue.')
            log_order_audit(oid,'gateway_payment_captured',old_status=o['status'],new_status='Queued',old_payment=o['payment'],new_payment='Verified',amount_paise=amount_paise,details=f'{source}: {pay_id}{method_note}{mode_tag}',actor_id=None,actor_role='gateway')
            db().commit(); return 'captured'
        if o['status']=='Cancelled' and o['payment']=='Unpaid':
            db().execute('''UPDATE orders SET payment='Verified',payment_verified_at=CURRENT_TIMESTAMP,
                payment_amount_paise=total_paise,reference=?,gateway_provider='razorpay',gateway_order_id=?,
                gateway_payment_id=?,gateway_status='captured',gateway_error='',gateway_mode=?,gateway_method=? WHERE id=? AND payment='Unpaid' ''',
                (pay_id,gateway_order_id,pay_id,tx_mode,pay_method,oid))
            log_order_audit(oid,'late_payment_on_cancelled_order',old_status=o['status'],new_status='Cancelled',old_payment='Unpaid',new_payment='Verified',amount_paise=amount_paise,details=f'{source}: {pay_id}{mode_tag}',actor_id=None,actor_role='gateway')
            db().commit(); return 'captured_cancelled'
        db().rollback(); raise ValueError('Order cannot accept captured payment in its current state.')

    if status in ('authorized','created'):
        db().execute("UPDATE gateway_payments SET gateway_payment_id=COALESCE(?,gateway_payment_id),status='pending',error_message='',mode=?,payment_method_detail=COALESCE(NULLIF(?,''),payment_method_detail),updated=CURRENT_TIMESTAMP WHERE id=?",(pay_id or None,tx_mode,pay_method,attempt['id']))
        if o['payment']=='Unpaid':
            db().execute("UPDATE orders SET gateway_provider='razorpay',gateway_order_id=?,gateway_payment_id=COALESCE(?,gateway_payment_id),gateway_status='pending',gateway_error='',gateway_mode=?,gateway_method=COALESCE(NULLIF(?,''),gateway_method) WHERE id=?",(gateway_order_id,pay_id or None,tx_mode,pay_method,oid))
            log_order_audit(oid,'gateway_payment_pending',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],amount_paise=amount_paise,details=f'{source}: {status} {pay_id}{mode_tag}',actor_id=None,actor_role='gateway')
        db().commit(); return 'pending'

    if status=='failed':
        err=(payment_entity.get('error_description') or payment_entity.get('error_reason') or 'Payment failed')[:200]
        db().execute("UPDATE gateway_payments SET gateway_payment_id=COALESCE(?,gateway_payment_id),status='failed',error_message=?,mode=?,payment_method_detail=COALESCE(NULLIF(?,''),payment_method_detail),updated=CURRENT_TIMESTAMP WHERE id=?",(pay_id or None,err,tx_mode,pay_method,attempt['id']))
        if o['payment']=='Unpaid':
            db().execute("UPDATE orders SET gateway_provider='razorpay',gateway_order_id=?,gateway_payment_id=COALESCE(?,gateway_payment_id),gateway_status='failed',gateway_error=?,gateway_mode=?,gateway_method=COALESCE(NULLIF(?,''),gateway_method) WHERE id=?",(gateway_order_id,pay_id or None,err,tx_mode,pay_method,oid))
            notify_student(oid,f'payment-failed:{oid}:{pay_id or gateway_order_id}','Payment failed',f'Payment attempt for order #{oid} failed{mode_tag}: {err}')
            log_order_audit(oid,'gateway_payment_failed',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],amount_paise=amount_paise,details=f'{source}: {err}{mode_tag}',actor_id=None,actor_role='gateway')
        db().commit(); return 'failed'

    db().rollback(); raise ValueError('Unsupported gateway payment status.')

@app.route('/orders/<int:oid>/payment',methods=['GET','POST'])
@auth('student')
def payment(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    documents=documents_for([oid]).get(oid,[])
    if request.method=='POST' and o['payment_method']=='UPI' and o['payment']=='Unpaid' and o['status']=='Awaiting payment':
        ref=request.form.get('reference','').strip()
        if not re.fullmatch(r'^[\x21-\x7E ]{6,80}$',ref): flash('Enter a valid transaction reference.')
        else:
            try:
                db().execute('BEGIN IMMEDIATE')
                cur=db().execute("UPDATE orders SET payment='Pending verification',reference=? WHERE id=? AND payment='Unpaid' AND payment_method='UPI' AND status='Awaiting payment' AND cancel_status<>'Pending approval'",(ref,oid))
                if cur.rowcount!=1: db().rollback(); abort(400)
                log_order_audit(oid,'payment_reference_submitted',old_status=o['status'],new_status=o['status'],old_payment='Unpaid',new_payment='Pending verification',amount_paise=o['total_paise'],details=f'Reference {ref}')
                db().commit(); return redirect(url_for('student'))
            except DB_INTEGRITY_ERRORS: db().rollback(); flash('Reference already used.')
    order_shop=shop_by_id(o['shop_id']) or default_shop()
    assigned_pid=row_get(o,'printer_id',None)
    order_printer=db().execute('SELECT * FROM printers WHERE id=?',(int(assigned_pid),)).fetchone() if assigned_pid else None
    shop_upi=(order_shop['upi_id'] or UPI or '').strip() if order_shop else UPI
    shop_name=(order_shop['name'] or 'CampusPrint') if order_shop else 'CampusPrint'
    link='upi://pay?'+urlencode(dict(pa=shop_upi,pn=shop_name,am=money(o['total_paise']),cu='INR',tn=f'Order {oid}')) if shop_upi and o['payment_method']=='UPI' else None
    cfg=gateway_config()
    return render_template('payment.html',o=o,documents=documents,link=link,order_shop=order_shop,order_printer=order_printer,gateway={'enabled':cfg['enabled'],'mode':cfg['mode'],'is_test':cfg['mode']=='sandbox'})

@app.post('/orders/<int:oid>/gateway/order')
@auth('student')
def create_gateway_order(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    if o['payment_method']!='UPI' or o['payment']!='Unpaid' or o['status']!='Awaiting payment' or o['cancel_status']=='Pending approval':
        return {'error':'Order is not eligible for UPI gateway checkout.'},400
    cfg=gateway_config()
    if not cfg['enabled']:
        return {'error':'Automated UPI payment gateway credentials are not configured.'},503
    tx_mode='test' if cfg['mode']=='sandbox' else 'live'
    retry=request.form.get('retry')=='1'
    existing=db().execute("SELECT * FROM gateway_payments WHERE order_id=? AND status='created' AND amount_paise=? AND (mode='' OR mode=?) ORDER BY id DESC LIMIT 1",(oid,int(o['total_paise']),tx_mode)).fetchone()
    if existing and not retry and o['gateway_status'] not in ('failed','cancelled',''):
        gateway_order_id=existing['gateway_order_id']
    else:
        try:
            rzp_order=razorpay_request('POST','/orders',{
                'amount':int(o['total_paise']),
                'currency':'INR',
                'receipt':f'cp_{oid}_{int(time.time())}',
                'payment_capture':1,
                'notes':{'campusprint_order_id':str(oid),'mode':tx_mode},
            })
        except GatewayError as exc:
            return {'error':str(exc)},502
        gateway_order_id=(rzp_order.get('id') or '').strip()
        if not gateway_order_id or int(rzp_order.get('amount',-1))!=int(o['total_paise']) or (rzp_order.get('currency') or '').upper()!='INR':
            return {'error':'Invalid order response received from payment gateway.'},502
        db().execute('BEGIN IMMEDIATE')
        db().execute("UPDATE gateway_payments SET status='superseded',updated=CURRENT_TIMESTAMP WHERE order_id=? AND status='created'",(oid,))
        db().execute('INSERT INTO gateway_payments(order_id,provider,gateway_order_id,amount_paise,currency,status,mode) VALUES(?,?,?,?,?,?,?)',(oid,'razorpay',gateway_order_id,int(o['total_paise']),'INR','created',tx_mode))
        db().execute("UPDATE orders SET gateway_provider='razorpay',gateway_order_id=?,gateway_status='created',gateway_error='',gateway_mode=? WHERE id=?",(gateway_order_id,tx_mode,oid))
        log_order_audit(oid,'gateway_order_created',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],amount_paise=int(o['total_paise']),details=f'{gateway_order_id} [{tx_mode}]')
        db().commit()
    student_user=db().execute('SELECT name,email FROM users WHERE id=?',(session['uid'],)).fetchone()
    order_shop=shop_by_id(o['shop_id']) or default_shop()
    shop_label=(order_shop['name'] or 'CampusPrint') if order_shop else 'CampusPrint'
    is_test=(cfg['mode']=='sandbox')
    return {
        'key_id':cfg['key_id'],
        'gateway_order_id':gateway_order_id,
        'amount':int(o['total_paise']),
        'currency':'INR',
        'order_id':oid,
        'mode':cfg['mode'],
        'is_test':is_test,
        'name':f'{shop_label} · CampusPrint' if shop_label!='CampusPrint' else 'CampusPrint',
        'description':f"{'Test Mode · ' if is_test else ''}Print order #{oid}",
        'prefill':{'name':student_user['name'] if student_user else session.get('name',''),'email':student_user['email'] if student_user else ''},
    },200

@app.post('/orders/<int:oid>/gateway/verify')
@auth('student')
def verify_gateway_payment(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    cfg=gateway_config()
    if not cfg['enabled']:
        flash('Automated UPI payment gateway credentials are not configured.')
        return redirect(url_for('payment',oid=oid)),503
    gateway_order_id=request.form.get('razorpay_order_id','').strip()
    gateway_payment_id=request.form.get('razorpay_payment_id','').strip()
    signature=request.form.get('razorpay_signature','').strip()
    attempt=db().execute('SELECT * FROM gateway_payments WHERE order_id=? AND gateway_order_id=?',(oid,gateway_order_id)).fetchone()
    tx_mode='test' if cfg['mode']=='sandbox' else 'live'
    attempt_mode=(row_get(attempt,'mode','') or '').strip().lower() if attempt else ''
    if attempt and attempt_mode and attempt_mode!=tx_mode:
        log_order_audit(oid,'gateway_mode_mismatch',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details=f'checkout_verify: attempt mode {attempt_mode} vs active mode {tx_mode}')
        db().commit(); abort(400)
    if not attempt or not verify_razorpay_checkout_signature(gateway_order_id,gateway_payment_id,signature,cfg['key_secret']):
        log_order_audit(oid,'gateway_signature_invalid',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details=f'{gateway_order_id} / {gateway_payment_id}')
        db().commit(); abort(400)
    try:
        payment_entity=razorpay_request('GET',f'/payments/{gateway_payment_id}')
        fetched_pay_id=(payment_entity.get('id') or '').strip()
        if not fetched_pay_id or fetched_pay_id!=gateway_payment_id:
            log_order_audit(oid,'gateway_validation_failed',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details=f'checkout_verify: payment id mismatch {gateway_payment_id}',actor_id=None,actor_role='gateway')
            db().commit(); abort(400)
        outcome=finalize_gateway_payment(oid,gateway_order_id,payment_entity,source='checkout_verify')
    except GatewayError as exc:
        flash(f'Could not verify payment with gateway: {exc}')
        return redirect(url_for('payment',oid=oid))
    except ValueError:
        abort(400)
    if outcome in ('captured','already_verified','duplicate_ignored'):
        flash('UPI payment verified (Razorpay Test Mode) and order added to the print queue.' if cfg['mode']=='sandbox' else 'UPI payment verified and order added to the print queue.')
        return redirect(url_for('student'))
    if outcome=='pending':
        flash('Payment is pending confirmation from your bank/UPI app. Your order will queue automatically once captured.')
        return redirect(url_for('payment',oid=oid))
    flash('Payment did not succeed. You can safely retry payment below.')
    return redirect(url_for('payment',oid=oid))

def row_get(row,key,default=''):
    if row is None:
        return default
    try:
        val=row[key]
        return default if val is None else val
    except (IndexError,KeyError,TypeError):
        return default

@app.post('/orders/<int:oid>/gateway/status')
@auth('student')
def update_gateway_checkout_status(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    if o['payment_method']!='UPI' or o['payment']!='Unpaid' or o['status']!='Awaiting payment':
        return {'error':'Order is not awaiting UPI payment.'},400
    state=request.form.get('state','').strip().lower()
    if state not in ('cancelled','failed'): abort(400)
    gateway_order_id=request.form.get('gateway_order_id','').strip() or row_get(o,'gateway_order_id','')
    error_message=request.form.get('error','').strip()[:200]
    if state=='cancelled' and not error_message:
        error_message='Checkout cancelled by student.'
    db().execute('BEGIN IMMEDIATE')
    if gateway_order_id:
        db().execute("UPDATE gateway_payments SET status=?,error_message=?,updated=CURRENT_TIMESTAMP WHERE order_id=? AND gateway_order_id=? AND status='created'",(state,error_message,oid,gateway_order_id))
    db().execute("UPDATE orders SET gateway_status=?,gateway_error=? WHERE id=? AND payment='Unpaid' AND status='Awaiting payment'",(state,error_message,oid))
    log_order_audit(oid,f'gateway_checkout_{state}',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details=error_message)
    db().commit()
    return {'status':state},200

@app.post('/webhooks/razorpay')
def razorpay_webhook():
    cfg=gateway_config()
    if not cfg['webhook_enabled']:
        return {'error':'Webhook secret is not configured.'},503
    raw_body=request.get_data(cache=False)
    signature=request.headers.get('X-Razorpay-Signature','')
    if not verify_razorpay_webhook_signature(raw_body,signature,cfg['webhook_secret']):
        abort(400)
    try:
        payload=json.loads(raw_body.decode('utf-8'))
    except (UnicodeDecodeError,ValueError):
        abort(400)
    event_id=(request.headers.get('X-Razorpay-Event-Id') or hashlib.sha256(raw_body).hexdigest()).strip()
    event_type=(payload.get('event') or '').strip()
    db().execute('BEGIN IMMEDIATE')
    claim=db().execute('INSERT OR IGNORE INTO gateway_webhook_events(event_id,event_type,order_id) VALUES(?,?,NULL)',(event_id,event_type))
    db().commit()
    if claim.rowcount!=1:
        return {'status':'duplicate_ignored'},200

    linked_order_id=None
    if event_type in ('payment.captured','order.paid','payment.authorized','payment.failed'):
        payment_entity=payload.get('payload',{}).get('payment',{}).get('entity') or {}
        gateway_order_id=(payment_entity.get('order_id') or '').strip()
        if not gateway_order_id:
            return {'status':'ignored'},200
        attempt=db().execute('SELECT order_id FROM gateway_payments WHERE gateway_order_id=?',(gateway_order_id,)).fetchone()
        if not attempt:
            return {'status':'ignored'},200
        linked_order_id=int(attempt['order_id'])
        try:
            finalize_gateway_payment(linked_order_id,gateway_order_id,payment_entity,source=f'webhook:{event_type}')
        except ValueError:
            db().execute('DELETE FROM gateway_webhook_events WHERE event_id=?',(event_id,))
            db().commit()
            abort(400)
    elif event_type in ('refund.processed','refund.failed'):
        refund_entity=payload.get('payload',{}).get('refund',{}).get('entity') or {}
        pay_id=(refund_entity.get('payment_id') or '').strip()
        refund_id=(refund_entity.get('id') or '').strip()
        row=db().execute('SELECT id,status,payment FROM orders WHERE gateway_payment_id=?',(pay_id,)).fetchone() if pay_id else None
        if row:
            linked_order_id=int(row['id'])
            db().execute('BEGIN IMMEDIATE')
            db().execute('UPDATE orders SET gateway_refund_id=COALESCE(gateway_refund_id,?),gateway_status=? WHERE id=?',(refund_id or None,event_type,linked_order_id))
            log_order_audit(linked_order_id,f'gateway_{event_type.replace(".","_")}',old_status=row['status'],new_status=row['status'],old_payment=row['payment'],new_payment=row['payment'],amount_paise=refund_entity.get('amount'),details=refund_id,actor_id=None,actor_role='gateway')
            db().commit()

    if linked_order_id is not None:
        db().execute('UPDATE gateway_webhook_events SET order_id=? WHERE event_id=?',(linked_order_id,event_id))
        db().commit()
    return {'status':'ok'},200

@app.post('/orders/<int:oid>/reorder')
@auth('student')
def reorder_order(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    limited=enforce_upload_rate_limit()
    if limited: return limited
    try:
        target_shop=resolve_student_shop(o['shop_id'])
    except ValueError:
        target_shop=default_shop()
    sid=target_shop['id']
    is_open,hours_note=shop_open_state(shop_id=sid)
    if not is_open:
        flash(f'The shop is currently not accepting new orders ({hours_note}).')
        return redirect(url_for('student'))
    svc=shop_service_config(sid)
    if o['binding']=='spiral' and not svc['supports_binding']:
        flash('This shop no longer offers spiral binding. Choose another shop to reorder.')
        return redirect(url_for('student'))
    if o['payment_method']=='Cash' and not svc['accepts_cash']:
        flash('This shop currently accepts UPI only. Choose another shop or payment method to reorder.')
        return redirect(url_for('student'))
    if o['payment_method']=='UPI' and not svc['accepts_upi']:
        flash('This shop currently accepts Cash at Pickup only. Choose another shop or payment method to reorder.')
        return redirect(url_for('student'))
    if o['files_deleted_at']:
        flash(f'Previous PDF files for order #{oid} were deleted. Your printing preferences are pre-filled—please upload a fresh PDF.')
        return redirect(url_for('student',reorder=oid,shop_id=sid))
    docs=documents_for([oid]).get(oid,[])
    source_docs=docs if docs else [{'filename':o['filename'],'stored':o['stored'],'pages':o['pages'],'selected_pages':o['selected_pages'] or o['pages'],'page_range':''}]
    store=storage()
    resolved_docs=[]
    for doc in source_docs:
        src_key=doc['stored']
        if isinstance(store,LocalPDFStorage):
            src_ok=bool(resolve_private_pdf(src_key))
        else:
            src_ok=bool(validate_object_key(src_key) and store.exists(src_key))
        if not src_ok:
            flash(f'Previous PDF files for order #{oid} were deleted. Your printing preferences are pre-filled—please upload a fresh PDF.')
            return redirect(url_for('student',reorder=oid,shop_id=sid))
        resolved_docs.append((doc,src_key))
    selected=sum(int(doc['selected_pages'] or doc['pages']) for doc,_ in resolved_docs)
    paper=paper_requirements([{'selected_pages':int(doc['selected_pages'] or doc['pages'])} for doc,_ in resolved_docs],int(o['copies']))
    page_charge,binding_charge=price_breakdown(selected,int(o['copies']),o['mode'],o['binding'],o['paper_size'],sidedness=o['sidedness'],sheets_saved=paper['sheets_saved'],shop_id=sid)
    total_paise=page_charge+binding_charge
    total=total_paise//100
    created_keys=[]
    try:
        stored_copies=[]
        key_prefix=f"orders/{session['uid']}/" if store.provider_name!='local' else ''
        for doc,src_key in resolved_docs:
            new_stored=f'{key_prefix}{uuid.uuid4().hex}.pdf'
            store.copy(src_key,new_stored)
            created_keys.append(new_stored)
            stored_copies.append((doc,new_stored))
        db().execute('BEGIN IMMEDIATE')
        acquire_tx_lock(db(),'reorder_user',session['uid'])
        if o['payment_method']=='Cash':
            try: pending_limit=int(setting('pending_cash_order_limit','3',shop_id=sid))
            except (TypeError,ValueError): pending_limit=3
            pending=db().execute("SELECT COUNT(*) FROM orders WHERE user_id=? AND shop_id=? AND payment_method='Cash' AND payment='Unpaid' AND status NOT IN ('Rejected','Cancelled','Collected')",(session['uid'],sid)).fetchone()[0]
            if pending>=pending_limit: raise ValueError('You have reached the limit for pending Cash at Pickup orders.')
        total_pages=sum(int(doc['pages']) for doc,_ in resolved_docs)
        initial_status='Awaiting acceptance' if o['payment_method']=='Cash' else 'Awaiting payment'
        cur=db().execute('''INSERT INTO orders(user_id,shop_id,filename,stored,pages,copies,mode,binding,total,paper_size,sidedness,instructions,selected_pages,total_paise,page_charge_paise,binding_charge_paise,payment_method,status,reordered_from_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(session['uid'],sid,o['filename'],stored_copies[0][1],total_pages,o['copies'],o['mode'],o['binding'],total,o['paper_size'],o['sidedness'],o['instructions'],selected,total_paise,page_charge,binding_charge,o['payment_method'],initial_status,oid))
        for doc,new_stored in stored_copies:
            db().execute('INSERT INTO order_documents(order_id,filename,stored,pages,selected_pages,page_range) VALUES(?,?,?,?,?,?)',
                (cur.lastrowid,doc['filename'],new_stored,doc['pages'],doc['selected_pages'] or doc['pages'],doc['page_range'] or ''))
        log_order_audit(cur.lastrowid,'order_created',old_status=None,new_status=initial_status,old_payment=None,new_payment='Unpaid',amount_paise=total_paise,details=f'Reordered from #{oid}')
        db().commit()
    except ValueError as exc:
        db().rollback()
        for key in created_keys:
            try: store.delete(key)
            except Exception: pass
        flash(str(exc)); return redirect(url_for('student'))
    except Exception:
        db().rollback()
        for key in created_keys:
            try: store.delete(key)
            except Exception: pass
        flash('Could not reorder this job. Please try again.'); return redirect(url_for('student'))
    flash(f'Reordered from order #{oid} using current rates (₹{money(total_paise)}).')
    return redirect(url_for('payment',oid=cur.lastrowid))

@app.post('/orders/<int:oid>/cancel')
@auth('student')
def cancel_order(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    if o['status'] not in ('Awaiting payment','Awaiting acceptance','Queued') or o['cancel_status']=='Pending approval': abort(400)
    if 'reason' in request.form:
        reason=request.form.get('reason','').strip()
        if not 3<=len(reason)<=250: abort(400)
    else:
        if o['payment']!='Unpaid': abort(400)
        reason='Cancelled by student'
    if o['payment']=='Unpaid':
        db().execute('BEGIN IMMEDIATE')
        cur=db().execute("UPDATE orders SET status='Cancelled',reference=NULL,cancel_status='Approved',cancel_reason=?,cancel_requested_at=CURRENT_TIMESTAMP,cancel_decided_at=CURRENT_TIMESTAMP WHERE id=? AND user_id=? AND payment='Unpaid' AND status IN ('Awaiting payment','Awaiting acceptance','Queued') AND cancel_status<>'Pending approval'",(reason,oid,session['uid']))
        if cur.rowcount!=1: db().rollback(); abort(400)
        db().execute('DELETE FROM print_queue WHERE order_id=?',(oid,))
        notify_student(oid,f'order-cancelled:{oid}','Order cancelled',f'Order #{oid} was cancelled.')
        log_order_audit(oid,'order_cancelled',old_status=o['status'],new_status='Cancelled',old_payment=o['payment'],new_payment='Unpaid',details=reason)
        db().commit()
        purge_order_if_immediate(oid,'Cancelled unpaid order')
        flash(f'Order #{oid} cancelled.')
        return redirect(url_for('student'))
    if o['payment'] in ('Pending verification','Verified','Partially refunded'):
        db().execute('BEGIN IMMEDIATE')
        cur=db().execute("UPDATE orders SET cancel_status='Pending approval',cancel_reason=?,cancel_requested_at=CURRENT_TIMESTAMP,cancel_decided_at=NULL,cancel_decided_by=NULL,cancel_decision_note='' WHERE id=? AND user_id=? AND payment IN ('Pending verification','Verified','Partially refunded') AND status IN ('Awaiting payment','Awaiting acceptance','Queued') AND cancel_status<>'Pending approval'",(reason,oid,session['uid']))
        if cur.rowcount!=1: db().rollback(); abort(400)
        notify_student(oid,f'cancel-requested:{oid}:{int(time.time())}','Cancellation requested',f'Cancellation request for order #{oid} was submitted for shopkeeper approval.')
        log_order_audit(oid,'cancellation_requested',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details=reason)
        db().commit(); flash(f'Cancellation request for order #{oid} sent for shopkeeper approval.')
        return redirect(url_for('student'))
    abort(400)

@app.get('/orders/<int:oid>/receipt')
@auth('student','shop')
def receipt(oid):
    o=order(oid)
    if session['role']=='student':
        if o['user_id']!=session['uid']: abort(403)
    elif session['role']=='shop':
        cur_shop=current_shop()
        if not cur_shop or effective_shop_id(o)!=int(cur_shop['id']): abort(403)
    if o['payment'] not in ('Verified','Partially refunded','Refunded') or not o['payment_verified_at']: abort(403)
    verifier=db().execute('SELECT name FROM users WHERE id=?',(o['payment_verified_by'],)).fetchone() if o['payment_verified_by'] else None
    collector=db().execute('SELECT name FROM users WHERE id=?',(o['collected_by'],)).fetchone() if o['collected_by'] else None
    student_user=db().execute('SELECT name,email FROM users WHERE id=?',(o['user_id'],)).fetchone()
    order_shop=shop_by_id(effective_shop_id(o))
    assigned_pid=row_get(o,'printer_id',None)
    order_printer=db().execute('SELECT * FROM printers WHERE id=?',(int(assigned_pid),)).fetchone() if assigned_pid else None
    documents=documents_for([oid]).get(oid,[])
    gross,refunded,net=order_financials(o)
    if verifier:
        verifier_label=verifier['name']
    elif row_get(o,'gateway_provider','')=='razorpay':
        verifier_label='Razorpay Automated Gateway (Test Mode)' if row_get(o,'gateway_mode','')=='test' else 'Razorpay Automated Gateway'
    else:
        verifier_label='Shopkeeper'
    response=app.make_response(render_template('receipt.html',o=o,documents=documents,student_user=student_user,order_shop=order_shop,order_printer=order_printer,amount=money(gross or o['total_paise']),refunded_paise=refunded,net_amount=money(net),refund_state=order_refund_status(o),verifier=verifier_label,collector=collector['name'] if collector else None,pickup_confirmed=(session['role']=='shop')))
    if request.args.get('download')=='1':
        response.headers['Content-Disposition']=f'attachment; filename="CampusPrint-receipt-{oid}.html"'
    return response

def parse_ts(value):
    if not value: return None
    raw=str(value).strip()
    if not raw: return None
    for fmt in ('%Y-%m-%d %H:%M:%S','%Y-%m-%dT%H:%M:%S','%Y-%m-%d %H:%M:%S.%f','%Y-%m-%dT%H:%M:%S.%f'):
        try: return datetime.strptime(raw,fmt).replace(tzinfo=timezone.utc)
        except ValueError: pass
    try:
        dt=datetime.fromisoformat(raw.replace('Z','+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None

def order_financials(o):
    gross=int(o['payment_amount_paise'] if o['payment_amount_paise'] is not None else o['total_paise'])
    raw_refund=max(0,int(o['refund_paise'] or 0))
    state=o['payment']
    if state=='Verified':
        refunded=min(gross,raw_refund)
        return gross,refunded,gross-refunded
    if state in ('Refunded','Partially refunded'):
        refunded=gross if (state=='Refunded' and raw_refund==0) else min(gross,raw_refund)
        return gross,refunded,max(0,gross-refunded)
    return 0,0,0

def order_refund_status(o):
    gross,refunded,net=order_financials(o)
    state=o['payment']
    if state=='Refunded':
        return f'Refund completed (₹{money(refunded)})'
    if state=='Partially refunded':
        if o['status']=='Cancelled' and net>0:
            return f'Partially refunded (₹{money(refunded)}) · ₹{money(net)} pending confirmation'
        return f'Partially refunded (₹{money(refunded)})'
    if state=='Verified':
        if o['status']=='Cancelled' and net>0:
            return f'Refund pending confirmation (₹{money(net)})'
        if o['cancel_status']=='Pending approval':
            return f'Awaiting cancellation approval (prepaid ₹{money(net)})'
    if state=='Pending verification':
        if o['status']=='Cancelled':
            return 'Unverified payment cancelled · no confirmed refund recorded'
        if o['cancel_status']=='Pending approval':
            return 'Awaiting shopkeeper check of submitted payment reference'
    return None

def resolve_private_pdf(stored_name):
    if not stored_name or not isinstance(stored_name,str): return None
    clean=Path(stored_name).name
    if clean!=stored_name or '/' in stored_name or '\\' in stored_name or '..' in stored_name or not clean.lower().endswith('.pdf'):
        return None
    upload_root=UPLOAD.resolve()
    candidate=upload_root/clean
    try:
        if candidate.is_symlink(): return None
        resolved=candidate.resolve()
    except OSError:
        return None
    if resolved.parent!=upload_root or not resolved.is_file():
        return None
    return resolved

def retention_config(shop_id=None):
    defaults={'pdf_retention_hours':0,'abandoned_pdf_retention_hours':168}
    if not has_app_context(): return dict(defaults)
    config={}
    for name,default in defaults.items():
        try: config[name]=int(setting(name,str(default),shop_id=shop_id))
        except (TypeError,ValueError): config[name]=default
    global_cap=platform_settings()['global_max_pdf_retention_hours']
    config['pdf_retention_hours']=min(global_cap,720,max(0,config['pdf_retention_hours']))
    config['abandoned_pdf_retention_hours']=min(2160,max(1,config['abandoned_pdf_retention_hours']))
    return config

def purge_order_pdfs(oid,reason='Retention policy',actor_id=None,actor_role='system'):
    o=db().execute('SELECT * FROM orders WHERE id=?',(oid,)).fetchone()
    if not o: return 0
    docs=documents_for([oid]).get(oid,[])
    candidates={o['stored']} | {d['stored'] for d in docs}
    already_marked=bool(o['files_deleted_at'])
    db().execute('UPDATE orders SET files_deleted_at=COALESCE(files_deleted_at,CURRENT_TIMESTAMP) WHERE id=?',(oid,))
    deleted=0
    store=storage()
    for stored_name in candidates:
        if not stored_name: continue
        still_used=db().execute('''SELECT 1 FROM orders WHERE id<>? AND files_deleted_at IS NULL AND (stored=? OR EXISTS (SELECT 1 FROM order_documents d WHERE d.order_id=orders.id AND d.stored=?)) LIMIT 1''',(oid,stored_name,stored_name)).fetchone()
        if still_used: continue
        if isinstance(store,LocalPDFStorage):
            path=resolve_private_pdf(stored_name)
            if path:
                path.unlink(missing_ok=True)
                deleted+=1
        elif validate_object_key(stored_name):
            try:
                if store.delete(stored_name): deleted+=1
            except Exception as exc:
                log_event('storage_delete_failed', order_id=oid, error=str(exc))
    if not already_marked:
        log_order_audit(oid,'documents_purged',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details=f'{reason} ({deleted} file(s) deleted)',actor_id=actor_id,actor_role=actor_role)
    return deleted

def purge_order_if_immediate(oid,reason):
    o=db().execute('SELECT * FROM orders WHERE id=?',(oid,)).fetchone()
    if not o or o['status'] not in ('Collected','Cancelled','Rejected') or o['files_deleted_at']: return 0
    if retention_config(o['shop_id'])['pdf_retention_hours']!=0: return 0
    deleted=purge_order_pdfs(oid,reason=reason)
    db().commit()
    return deleted

def cleanup_expired_pdfs(now=None,dry_run=False,shop_id=None,max_orders=None):
    now_ts=int(time.time() if now is None else now)
    now_dt=datetime.fromtimestamp(now_ts,timezone.utc)
    orders_purged=0; files_deleted=0; orphan_files_deleted=0; staged_deleted=0
    if shop_id is not None:
        active_rows=db().execute('SELECT * FROM orders WHERE files_deleted_at IS NULL AND shop_id=? ORDER BY id ASC',(shop_id,)).fetchall()
    else:
        active_rows=db().execute('SELECT * FROM orders WHERE files_deleted_at IS NULL ORDER BY id ASC').fetchall()
    processed_orders=0
    for o in active_rows:
        if max_orders and processed_orders>=int(max_orders):
            break
        ret=retention_config(o['shop_id'])
        terminal_cutoff=now_dt-timedelta(hours=ret['pdf_retention_hours'])
        abandoned_cutoff=now_dt-timedelta(hours=ret['abandoned_pdf_retention_hours'])
        if o['status'] in ('Collected','Cancelled','Rejected'):
            closed_dt=parse_ts(o['collected_at']) or parse_ts(o['cancel_decided_at']) or parse_ts(o['refunded_at']) or parse_ts(o['created'])
            if closed_dt and closed_dt<=terminal_cutoff:
                orders_purged+=1
                processed_orders+=1
                if not dry_run:
                    files_deleted+=purge_order_pdfs(o['id'],reason='Scheduled retention cleanup')
        elif o['status']=='Awaiting payment' and o['payment']=='Unpaid' and o['cancel_status']!='Pending approval':
            created_dt=parse_ts(o['created'])
            if created_dt and created_dt<=abandoned_cutoff:
                orders_purged+=1
                processed_orders+=1
                if not dry_run:
                    db().execute("UPDATE orders SET status='Cancelled',cancel_status='Approved',cancel_reason='Expired unpaid order cleanup',cancel_decided_at=CURRENT_TIMESTAMP WHERE id=? AND status='Awaiting payment' AND payment='Unpaid'",(o['id'],))
                    files_deleted+=purge_order_pdfs(o['id'],reason='Expired unpaid retention cleanup')
    store=storage()
    if shop_id is None:
        expired_staged=db().execute("SELECT id,object_key FROM staged_uploads WHERE status<>'committed' AND expires_at<=?",(now_ts,)).fetchall()
        for srow in expired_staged:
            staged_deleted+=1
            if not dry_run:
                still_ref=db().execute('SELECT 1 FROM orders WHERE stored=? UNION ALL SELECT 1 FROM order_documents WHERE stored=? LIMIT 1',(srow['object_key'],srow['object_key'])).fetchone()
                if not still_ref and validate_object_key(srow['object_key']):
                    try: store.delete(srow['object_key'])
                    except Exception: pass
                db().execute('DELETE FROM staged_uploads WHERE id=?',(srow['id'],))
        if not dry_run:
            db().execute('DELETE FROM order_submission_tokens WHERE created_at<=?',(now_ts-86400,))
            db().execute('DELETE FROM rate_limits WHERE ts<=?',(now_ts-86400,))
    if not dry_run:
        db().commit()
    if shop_id is None and isinstance(store,LocalPDFStorage):
        referenced=set()
        for row in db().execute('SELECT stored FROM orders WHERE files_deleted_at IS NULL').fetchall():
            if row['stored']: referenced.add(row['stored'])
        for row in db().execute('SELECT d.stored FROM order_documents d JOIN orders o ON o.id=d.order_id WHERE o.files_deleted_at IS NULL').fetchall():
            if row['stored']: referenced.add(row['stored'])
        for row in db().execute('SELECT object_key FROM staged_uploads').fetchall():
            if row['object_key']: referenced.add(row['object_key'])
        upload_root=UPLOAD.resolve()
        if upload_root.is_dir():
            for entry in upload_root.iterdir():
                if entry.is_symlink() or not entry.is_file() or not entry.name.lower().endswith('.pdf'): continue
                if entry.name in referenced: continue
                try:
                    if entry.stat().st_mtime<=now_ts-900:
                        orphan_files_deleted+=1
                        if not dry_run: entry.unlink(missing_ok=True)
                except OSError:
                    pass
    return {'orders_purged':orders_purged,'files_deleted':files_deleted,'orphan_files_deleted':orphan_files_deleted,'staged_deleted':staged_deleted,'dry_run':dry_run}

def shop_order(oid,shop_id):
    o=order(oid)
    if effective_shop_id(o)!=int(shop_id): abort(403)
    return o

def can_download_order_pdf(o):
    return o['status'] in ('Queued','Printing','Ready') and not o['files_deleted_at'] and (o['payment'] in ('Verified','Partially refunded') or (o['payment_method']=='Cash' and o['cash_accepted'] and o['payment']=='Unpaid'))

def filter_shop_orders(args,shop_id=None):
    order_id_raw=(args.get('order_id') or '').strip().lstrip('#')
    student_raw=(args.get('student') or '').strip()
    status_raw=(args.get('status') or '').strip()
    payment_method_raw=(args.get('payment_method') or '').strip()
    q_raw=(args.get('q') or '').strip()
    clauses=[]; params=[]
    if shop_id is not None:
        clauses.append('COALESCE(orders.shop_id,?)=?'); params.extend([default_shop_id(),int(shop_id)])
    if order_id_raw:
        if order_id_raw.isdigit():
            clauses.append('orders.id=?'); params.append(int(order_id_raw))
        else:
            clauses.append('1=0')
    if student_raw:
        like=f'%{student_raw.lower()}%'
        clauses.append('(LOWER(users.name) LIKE ? OR LOWER(users.email) LIKE ?)')
        params.extend([like,like])
    if q_raw:
        like=f'%{q_raw.lower()}%'
        if q_raw.lstrip('#').isdigit():
            clauses.append("(orders.id=? OR LOWER(users.name) LIKE ? OR LOWER(users.email) LIKE ? OR LOWER(orders.filename) LIKE ? OR LOWER(COALESCE(orders.reference,'')) LIKE ?)")
            params.extend([int(q_raw.lstrip('#')),like,like,like,like])
        else:
            clauses.append("(LOWER(users.name) LIKE ? OR LOWER(users.email) LIKE ? OR LOWER(orders.filename) LIKE ? OR LOWER(COALESCE(orders.reference,'')) LIKE ?)")
            params.extend([like,like,like,like])
    if status_raw:
        if status_raw=='Incoming':
            clauses.append("orders.status IN ('Awaiting payment','Awaiting acceptance')")
        elif status_raw=='Completed':
            clauses.append("orders.status='Collected'")
        elif status_raw=='Cancellation requested':
            clauses.append("orders.cancel_status='Pending approval'")
        elif status_raw in ('Awaiting payment','Awaiting acceptance','Queued','Printing','Ready','Collected','Rejected','Cancelled'):
            clauses.append('orders.status=?'); params.append(status_raw)
    if payment_method_raw in ('UPI','Cash'):
        clauses.append('orders.payment_method=?'); params.append(payment_method_raw)
    where=('WHERE '+' AND '.join(clauses)) if clauses else ''
    rows=db().execute(f'SELECT orders.*,users.name,users.email FROM orders JOIN users ON users.id=orders.user_id {where} ORDER BY orders.id DESC',params).fetchall()
    filters={'order_id':order_id_raw,'student':student_raw,'status':status_raw,'payment_method':payment_method_raw,'q':q_raw}
    return rows,filters,any(filters.values())

def compute_shop_analytics(all_orders,all_documents,now=None):
    now_dt=datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(now,timezone.utc)
    today=now_dt.date()
    week_start=today-timedelta(days=6)
    month_start=today-timedelta(days=29)
    daily=weekly=monthly=upi_rev=cash_rev=net_rev=refunded_total=0
    test_mode_rev=live_rev=test_mode_count=0
    for o in all_orders:
        gross,refunded,net=order_financials(o)
        if gross<=0: continue
        paid_dt=parse_ts(o['payment_verified_at']) or parse_ts(o['created']) or now_dt
        refund_dt=parse_ts(o['refunded_at']) or paid_dt
        paid_date=paid_dt.date(); refund_date=refund_dt.date()
        if paid_date==today: daily+=gross
        if paid_date>=week_start: weekly+=gross
        if paid_date>=month_start: monthly+=gross
        if refunded>0:
            if refund_date==today: daily-=refunded
            if refund_date>=week_start: weekly-=refunded
            if refund_date>=month_start: monthly-=refunded
        if o['payment_method']=='UPI': upi_rev+=net
        elif o['payment_method']=='Cash': cash_rev+=net
        if row_get(o,'gateway_mode','')=='test':
            test_mode_rev+=net
            test_mode_count+=1
        else:
            live_rev+=net
        net_rev+=net; refunded_total+=refunded

    outstanding_orders=[o for o in all_orders if o['payment_method']=='Cash' and o['cash_accepted'] and o['payment']=='Unpaid' and o['status'] in ('Queued','Printing','Ready')]
    cash_outstanding_paise=sum(int(o['total_paise']) for o in outstanding_orders)
    printed_orders=[o for o in all_orders if o['status'] in ('Ready','Collected')]
    printed_pages=sum(int(o['selected_pages'] or o['pages'])*int(o['copies']) for o in printed_orders)

    durations=[]
    for o in printed_orders:
        start=parse_ts(o['created']); end=parse_ts(o['ready_at']) or parse_ts(o['collected_at'])
        if start and end and end>=start:
            durations.append((end-start).total_seconds()/60.0)
    avg_processing_minutes=round(sum(durations)/len(durations),1) if durations else None

    hour_counts={}
    for o in all_orders:
        dt=parse_ts(o['created'])
        if dt: hour_counts[dt.hour]=hour_counts.get(dt.hour,0)+1
    peak_hours=sorted(
        [{'hour':h,'label':f'{h:02d}:00–{(h+1)%24:02d}:00','count':c} for h,c in hour_counts.items()],
        key=lambda item:(-item['count'],item['hour'])
    )
    max_hour_count=peak_hours[0]['count'] if peak_hours else 0
    peak_hour_label=f"{peak_hours[0]['label']} ({peak_hours[0]['count']} orders)" if peak_hours else 'No orders yet'

    service_pool=[o for o in all_orders if o['status'] not in ('Rejected','Cancelled')] or list(all_orders)
    mode_counts={'bw':0,'color':0}; size_counts={'A4':0,'A3':0}; side_counts={'single':0,'double':0}; bind_counts={'none':0,'spiral':0}; combo_counts={}
    for o in service_pool:
        if o['mode'] in mode_counts: mode_counts[o['mode']]+=1
        if o['paper_size'] in size_counts: size_counts[o['paper_size']]+=1
        if o['sidedness'] in side_counts: side_counts[o['sidedness']]+=1
        if o['binding'] in bind_counts: bind_counts[o['binding']]+=1
        label=f"{'B&W' if o['mode']=='bw' else 'Color'} · {o['paper_size']} · {'Double-sided' if o['sidedness']=='double' else 'Single-sided'} · {'Spiral' if o['binding']=='spiral' else 'No binding'}"
        combo_counts[label]=combo_counts.get(label,0)+1
    top_combos=sorted([{'label':k,'count':v} for k,v in combo_counts.items()],key=lambda x:(-x['count'],x['label']))[:4]

    baseline_sheets=actual_sheets=sheets_saved=potential_extra_sheets=double_sided_orders=0
    for o in service_pool:
        if o['sidedness']=='double': double_sided_orders+=1
    for o in printed_orders:
        docs=all_documents.get(o['id']) or [{'selected_pages':o['selected_pages'] or o['pages']}]
        req=paper_requirements(docs,o['copies'])
        baseline_sheets+=req['single_sided_sheets']
        if o['sidedness']=='double':
            actual_sheets+=req['double_sided_sheets']
            sheets_saved+=req['sheets_saved']
        else:
            actual_sheets+=req['single_sided_sheets']
            potential_extra_sheets+=req['sheets_saved']
    saved_percent=round(sheets_saved*100.0/baseline_sheets,1) if baseline_sheets else 0.0

    return {
        'daily_revenue_paise':daily,
        'weekly_revenue_paise':weekly,
        'monthly_revenue_paise':monthly,
        'net_revenue_paise':net_rev,
        'test_mode_revenue_paise':test_mode_rev,
        'live_revenue_paise':live_rev,
        'test_mode_orders_count':test_mode_count,
        'refunded_total_paise':refunded_total,
        'upi_revenue_paise':upi_rev,
        'cash_revenue_paise':cash_rev,
        'cash_outstanding_paise':cash_outstanding_paise,
        'cash_outstanding_count':len(outstanding_orders),
        'total_orders':len(all_orders),
        'printed_orders':len(printed_orders),
        'printed_pages':printed_pages,
        'avg_processing_minutes':avg_processing_minutes,
        'processed_sample_size':len(durations),
        'peak_hours':peak_hours[:6],
        'max_hour_count':max_hour_count,
        'peak_hour_label':peak_hour_label,
        'service_pool_count':len(service_pool),
        'mode_counts':mode_counts,
        'size_counts':size_counts,
        'side_counts':side_counts,
        'bind_counts':bind_counts,
        'top_combos':top_combos,
        'paper_saved_sheets':sheets_saved,
        'baseline_sheets':baseline_sheets,
        'actual_sheets':actual_sheets,
        'saved_percent':saved_percent,
        'potential_extra_sheets':potential_extra_sheets,
        'double_sided_orders':double_sided_orders,
    }

@app.get('/shop')
@auth('shop')
def shop():
    cur_shop=current_shop()
    sid=cur_shop['id']
    def_sid=default_shop_id()
    all_orders=db().execute('SELECT orders.*,users.name,users.email FROM orders JOIN users ON users.id=orders.user_id WHERE COALESCE(orders.shop_id,?)=? ORDER BY orders.id',(def_sid,sid)).fetchall()
    all_documents=documents_for([o['id'] for o in all_orders])
    analytics=compute_shop_analytics(all_orders,all_documents)
    filtered_orders,filters,has_filters=filter_shop_orders(request.args,shop_id=sid)
    order_groups={
        'incoming':[o for o in filtered_orders if o['status'] in ('Awaiting payment','Awaiting acceptance')],
        'queued':[o for o in filtered_orders if o['status']=='Queued'],
        'printing':[o for o in filtered_orders if o['status']=='Printing'],
        'ready':[o for o in filtered_orders if o['status']=='Ready'],
        'completed':[o for o in filtered_orders if o['status']=='Collected'],
        'closed':[o for o in filtered_orders if o['status'] in ('Rejected','Cancelled')],
    }
    try: pending_cash_limit=int(setting('pending_cash_order_limit','3',shop_id=sid))
    except (TypeError,ValueError): pending_cash_limit=3
    availability,estimates,statuses=queue_snapshot(shop_id=sid)
    config=queue_config(sid)
    downtime_minutes=max(0,(config['printer_paused_until']-int(time.time())+59)//60)
    audits=db().execute('''SELECT a.*,u.name AS shopkeeper FROM queue_priority_audit a JOIN orders o ON o.id=a.order_id JOIN users u ON u.id=a.shopkeeper_id WHERE COALESCE(o.shop_id,?)=? ORDER BY a.id DESC LIMIT 20''',(def_sid,sid)).fetchall()
    order_audits=db().execute('''SELECT l.*,u.name AS actor_name FROM order_audit_logs l JOIN orders o ON o.id=l.order_id LEFT JOIN users u ON u.id=l.actor_id WHERE COALESCE(o.shop_id,?)=? ORDER BY l.id DESC LIMIT 30''',(def_sid,sid)).fetchall()
    shop_audits=db().execute('''SELECT l.*,u.name AS actor_name FROM shop_audit_logs l LEFT JOIN users u ON u.id=l.actor_id WHERE l.shop_id=? ORDER BY l.id DESC LIMIT 30''',(sid,)).fetchall()
    complaints=db().execute('''SELECT c.*, u.name AS student_name, u.email AS student_email, o.filename AS order_filename
        FROM complaints c JOIN users u ON u.id=c.user_id LEFT JOIN orders o ON o.id=c.order_id
        WHERE COALESCE(c.shop_id,?)=?
        ORDER BY CASE WHEN c.status IN ('Open','In review') THEN 0 ELSE 1 END, c.id DESC LIMIT 40''',(def_sid,sid)).fetchall()
    printers_overview=shop_printers_overview(sid)
    printers_list=printers_overview['printers']
    printer_map={int(p['id']):p for p in printers_list}
    return render_template(
        'shop.html',
        shop_info=cur_shop,
        orders=all_orders,
        filtered_orders=filtered_orders,
        order_groups=order_groups,
        filters=filters,
        has_filters=has_filters,
        order_documents=all_documents,
        analytics=analytics,
        paper_saved=analytics['paper_saved_sheets'],
        revenue=analytics['net_revenue_paise']//100,
        cash_outstanding=analytics['cash_outstanding_paise'],
        pending_cash_limit=pending_cash_limit,
        money=money,
        queue_estimates=estimates,
        statuses=statuses,
        availability=availability,
        queue_config=config,
        shop_hours=shop_hours_config(sid),
        service_cfg=shop_service_config(sid),
        shop_caps=shop_capability_summary(sid),
        retention=retention_config(sid),
        downtime_minutes=downtime_minutes,
        printers_overview=printers_overview,
        printers_list=printers_list,
        printer_map=printer_map,
        printer_statuses=PRINTER_STATUSES,
        compatible_printers_for_order=lambda ord_row: compatible_printers_for_order(printers_list,ord_row),
        audits=audits,
        order_audits=order_audits,
        shop_audits=shop_audits,
        complaints=complaints,
        complaint_statuses=COMPLAINT_STATUSES,
        can_download_pdf=can_download_order_pdf,
        order_financials=order_financials,
    )

def shop_account_context(uid):
    user=db().execute('SELECT id,name,email,role,status,created FROM users WHERE id=?',(uid,)).fetchone()
    shop_row=ensure_shop_for_owner(uid)
    sid=shop_row['id']
    def_sid=default_shop_id()
    shop_orders=db().execute('SELECT orders.*,users.name,users.email FROM orders JOIN users ON users.id=orders.user_id WHERE COALESCE(orders.shop_id,?)=?',(def_sid,sid)).fetchall()
    docs=documents_for([o['id'] for o in shop_orders])
    analytics=compute_shop_analytics(shop_orders,docs)
    shop_audits=db().execute('SELECT l.*,u.name AS actor_name FROM shop_audit_logs l LEFT JOIN users u ON u.id=l.actor_id WHERE l.shop_id=? ORDER BY l.id DESC LIMIT 25',(sid,)).fetchall()
    return dict(user=user,shop_info=shop_row,shop_hours=shop_hours_config(sid),service_cfg=shop_service_config(sid),shop_caps=shop_capability_summary(sid),analytics=analytics,shop_audits=shop_audits,printers_overview=shop_printers_overview(sid))

@app.get('/shop/account')
@auth('shop')
def shop_account():
    return render_template('shop_account.html',**shop_account_context(session['uid']))

@app.post('/shop/account/profile')
@auth('shop')
def shop_update_profile():
    name=request.form.get('name','').strip()
    email=request.form.get('email','').strip().lower()
    valid_name=1<=len(name)<=100 and not any(ord(ch)<32 for ch in name)
    valid_email=len(email)<=254 and re.fullmatch(r'^[^@\s]+@[^@\s]+\.[^@\s]+$',email) is not None
    if not valid_name or not valid_email:
        flash('Enter a valid name (max 100 chars) and email address.')
        return render_template('shop_account.html',**shop_account_context(session['uid'])),400
    cur_shop=current_shop()
    try:
        db().execute('UPDATE users SET name=?, email=? WHERE id=?',(name,email,session['uid']))
        log_account_audit(session['uid'],'shopkeeper_profile_updated',email)
        log_shop_audit(cur_shop['id'],'shopkeeper_profile_updated',f'{name} ({email})')
        db().commit()
        session['name']=name
        flash('Shopkeeper profile updated.')
        return redirect(url_for('shop_account'))
    except DB_INTEGRITY_ERRORS:
        db().rollback()
        flash('Email is already registered to another account.')
        return render_template('shop_account.html',**shop_account_context(session['uid'])),409

@app.post('/shop/account/shop-profile')
@auth('shop')
def shop_update_business_profile():
    cur_shop=current_shop()
    sid=cur_shop['id']
    dest_shop=(request.form.get('next')=='shop')
    shop_name=clean_profile_text(request.form.get('shop_name') if 'shop_name' in request.form else cur_shop['name'],120)
    contact_phone=clean_profile_text(request.form.get('contact_phone') if 'contact_phone' in request.form else cur_shop['contact_phone'],30)
    contact_email=((request.form.get('contact_email') if 'contact_email' in request.form else cur_shop['contact_email']) or '').strip().lower()
    location=clean_profile_text(request.form.get('location') if 'location' in request.form else cur_shop['location'],200)
    upi_id=((request.form.get('upi_id') if 'upi_id' in request.form else cur_shop['upi_id']) or '').strip()
    address=clean_profile_text(request.form.get('address') if 'address' in request.form else row_get(cur_shop,'address',''),300)
    valid_email=(contact_email=='') or (len(contact_email)<=254 and re.fullmatch(r'^[^@\s]+@[^@\s]+\.[^@\s]+$',contact_email) is not None)
    valid_upi=(upi_id=='') or (len(upi_id)<=100 and not any(ch.isspace() or ord(ch)<32 for ch in upi_id))
    try:
        if 'latitude' in request.form or 'longitude' in request.form:
            lat,lng=parse_coordinates(request.form.get('latitude',''),request.form.get('longitude',''))
        else:
            lat=row_get(cur_shop,'latitude',None)
            lng=row_get(cur_shop,'longitude',None)
    except ValueError as exc:
        flash(str(exc))
        return (shop(),400) if dest_shop else (render_template('shop_account.html',**shop_account_context(session['uid'])),400)
    if not shop_name or contact_phone is None or not valid_email or location is None or not valid_upi or address is None:
        flash('Enter a valid shop name, contact email/phone, address, location, and optional UPI ID.')
        return (shop(),400) if dest_shop else (render_template('shop_account.html',**shop_account_context(session['uid'])),400)
    if request.form.get('location_confirmation_required')=='1' and request.form.get('confirm_location') not in ('1','on','true'):
        flash('Confirm the shop address and pinned map coordinates before saving.')
        return (shop(),400) if dest_shop else (render_template('shop_account.html',**shop_account_context(session['uid'])),400)
    hours_note=''
    if 'open_time' in request.form and 'close_time' in request.form:
        time_re=re.compile(r'^(?:[01]\d|2[0-3]):[0-5]\d$')
        open_time=request.form.get('open_time','00:00').strip()
        close_time=request.form.get('close_time','23:59').strip()
        temporarily_closed='1' if request.form.get('temporarily_closed') in ('1','on','true') else '0'
        closure_reason=request.form.get('closure_reason','').strip()
        if not time_re.fullmatch(open_time) or not time_re.fullmatch(close_time) or open_time==close_time or len(closure_reason)>200:
            flash('Enter valid opening and closing times (HH:MM) and keep any closure note within 200 characters.')
            return (shop(),400) if dest_shop else (render_template('shop_account.html',**shop_account_context(session['uid'])),400)
        for k,v in [('shop_open_time',open_time),('shop_close_time',close_time),('shop_temporarily_closed',temporarily_closed),('shop_closure_reason',closure_reason)]:
            set_shop_setting(sid,k,v)
        hours_note=f' | {open_time}-{close_time}'
    db().execute('UPDATE shops SET name=?,contact_phone=?,contact_email=?,location=?,upi_id=?,address=?,latitude=?,longitude=? WHERE id=?',(shop_name,contact_phone,contact_email,location,upi_id,address,lat,lng,sid))
    coord_note=f' | ({lat},{lng})' if (lat is not None and lng is not None) else ''
    log_shop_audit(sid,'shop_profile_updated',f'{shop_name} | {location or address or "no location"}{coord_note}{hours_note}')
    db().commit()
    flash('Shop details updated.')
    return redirect(url_for('shop' if dest_shop else 'shop_account'))

@app.post('/shop/printers')
@auth('shop')
def shop_add_printer():
    sid=current_shop()['id']
    try:
        data=parse_printer_form(request.form)
    except ValueError as exc:
        flash(str(exc))
        return shop(),400
    cur=db().execute('''INSERT INTO printers(shop_id,name,supports_bw,supports_color,supports_a4,supports_a3,supports_duplex,bw_ppm,color_ppm,status,status_note,is_active)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,1)''',(sid,data['name'],data['supports_bw'],data['supports_color'],data['supports_a4'],data['supports_a3'],data['supports_duplex'],data['bw_ppm'],data['color_ppm'],data['status'],data['status_note']))
    log_shop_audit(sid,'printer_added',f"Printer #{cur.lastrowid}: {data['name']} ({data['status']}, B&W {data['bw_ppm']} ppm, Color {data['color_ppm']} ppm)")
    db().commit()
    flash(f'Added printer "{data["name"]}".')
    return redirect(url_for('shop'))

@app.post('/shop/printers/<int:pid>/update')
@auth('shop')
def shop_update_printer(pid):
    sid=current_shop()['id']
    p=db().execute('SELECT * FROM printers WHERE id=?',(pid,)).fetchone()
    if not p: abort(404)
    if int(p['shop_id'])!=int(sid): abort(403)
    try:
        data=parse_printer_form(request.form)
    except ValueError as exc:
        flash(str(exc))
        return shop(),400
    if not p['is_active'] and data['status']=='available':
        flash('Reactivate this printer before marking it available.')
        return shop(),400
    printing_now=db().execute("SELECT * FROM orders WHERE printer_id=? AND status='Printing'",(pid,)).fetchall()
    for ord_row in printing_now:
        fake_p={**data,'is_active':p['is_active']}
        compat_err=printer_compatibility_error(fake_p,ord_row)
        if compat_err:
            flash(f'Cannot remove capability required by actively printing order #{ord_row["id"]}.')
            return shop(),400
        if data['status'] in ('offline','maintenance'):
            flash(f'Finish printing order #{ord_row["id"]} before setting printer {data["status"]}.')
            return shop(),400
    db().execute('BEGIN IMMEDIATE')
    db().execute('''UPDATE printers SET name=?,supports_bw=?,supports_color=?,supports_a4=?,supports_a3=?,supports_duplex=?,bw_ppm=?,color_ppm=?,status=?,status_note=?,updated=CURRENT_TIMESTAMP
        WHERE id=? AND shop_id=?''',(data['name'],data['supports_bw'],data['supports_color'],data['supports_a4'],data['supports_a3'],data['supports_duplex'],data['bw_ppm'],data['color_ppm'],data['status'],data['status_note'],pid,sid))
    unassigned=0
    queued_on_printer=db().execute("SELECT * FROM orders WHERE printer_id=? AND shop_id=? AND status IN ('Queued','Awaiting acceptance','Awaiting payment')",(pid,sid)).fetchall()
    for ord_row in queued_on_printer:
        if data['status'] in ('offline','maintenance') or not p['is_active'] or printer_compatibility_error(data,ord_row):
            db().execute('UPDATE orders SET printer_id=NULL WHERE id=?',(ord_row['id'],))
            unassigned+=1
    log_shop_audit(sid,'printer_updated',f"Printer #{pid}: {data['name']} ({data['status']})" + (f'; unassigned {unassigned} queued order(s)' if unassigned else ''))
    db().commit()
    flash(f'Updated printer "{data["name"]}".')
    return redirect(url_for('shop'))

@app.post('/shop/printers/<int:pid>/status')
@auth('shop')
def shop_update_printer_status(pid):
    sid=current_shop()['id']
    p=db().execute('SELECT * FROM printers WHERE id=?',(pid,)).fetchone()
    if not p: abort(404)
    if int(p['shop_id'])!=int(sid): abort(403)
    status=(request.form.get('status') or '').strip().lower()
    note=clean_profile_text(request.form.get('status_note',''),160)
    if status not in PRINTER_STATUSES or note is None:
        flash('Invalid printer status or note.')
        return shop(),400
    if not p['is_active'] and status!='offline':
        flash('Deactivated printers remain offline until reactivated.')
        return shop(),400
    if status in ('offline','maintenance') and db().execute("SELECT 1 FROM orders WHERE printer_id=? AND status='Printing' LIMIT 1",(pid,)).fetchone():
        flash('Complete the currently printing order before marking this printer offline or under maintenance.')
        return shop(),400
    db().execute('BEGIN IMMEDIATE')
    db().execute('UPDATE printers SET status=?, status_note=?, updated=CURRENT_TIMESTAMP WHERE id=? AND shop_id=?',(status,note,pid,sid))
    unassigned=0
    if status in ('offline','maintenance'):
        cur=db().execute("UPDATE orders SET printer_id=NULL WHERE printer_id=? AND shop_id=? AND status IN ('Queued','Awaiting acceptance','Awaiting payment')",(pid,sid))
        unassigned=cur.rowcount
    log_shop_audit(sid,'printer_status_updated',f"Printer #{pid} ({p['name']}) -> {status}" + (f' ({note})' if note else '') + (f'; unassigned {unassigned} queued order(s)' if unassigned else ''))
    db().commit()
    flash(f'Printer "{p["name"]}" status set to {status}.')
    return redirect(url_for('shop'))

@app.post('/shop/printers/<int:pid>/deactivate')
@auth('shop')
def shop_toggle_printer(pid):
    sid=current_shop()['id']
    p=db().execute('SELECT * FROM printers WHERE id=?',(pid,)).fetchone()
    if not p: abort(404)
    if int(p['shop_id'])!=int(sid): abort(403)
    action=(request.form.get('action') or '').strip().lower()
    target_active=1 if (action=='activate' or not p['is_active']) else 0
    if target_active==0 and db().execute("SELECT 1 FROM orders WHERE printer_id=? AND status='Printing' LIMIT 1",(pid,)).fetchone():
        flash('Complete the actively printing job before deactivating this printer.')
        return shop(),400
    db().execute('BEGIN IMMEDIATE')
    if target_active==0:
        db().execute("UPDATE printers SET is_active=0, status='offline', updated=CURRENT_TIMESTAMP WHERE id=? AND shop_id=?",(pid,sid))
        cur=db().execute("UPDATE orders SET printer_id=NULL WHERE printer_id=? AND shop_id=? AND status IN ('Queued','Awaiting acceptance','Awaiting payment')",(pid,sid))
        log_shop_audit(sid,'printer_deactivated',f"Deactivated printer #{pid} ({p['name']}); unassigned {cur.rowcount} queued order(s); historical orders preserved")
        flash(f'Deactivated printer "{p["name"]}". Historical orders remain preserved.')
    else:
        db().execute("UPDATE printers SET is_active=1, status='available', updated=CURRENT_TIMESTAMP WHERE id=? AND shop_id=?",(pid,sid))
        log_shop_audit(sid,'printer_activated',f"Reactivated printer #{pid} ({p['name']})")
        flash(f'Reactivated printer "{p["name"]}".')
    db().commit()
    return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/assign-printer')
@auth('shop')
def shop_assign_printer(oid):
    sid=current_shop()['id']
    o=shop_order(oid,sid)
    if o['status'] not in ('Queued','Awaiting acceptance','Awaiting payment'):
        flash('Printer assignment can only be changed before printing starts.')
        return shop(),400
    raw_pid=(request.form.get('printer_id') or '').strip()
    if not raw_pid or raw_pid=='auto':
        db().execute('UPDATE orders SET printer_id=NULL WHERE id=?',(oid,))
        log_order_audit(oid,'printer_unassigned',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details='Cleared assigned printer (auto-match)')
        db().commit()
        flash(f'Order #{oid} returned to automatic compatible printer selection.')
        return redirect(url_for('shop'))
    if not raw_pid.isdigit():
        abort(400)
    pid=int(raw_pid)
    p=db().execute('SELECT * FROM printers WHERE id=?',(pid,)).fetchone()
    if not p: abort(404)
    if int(p['shop_id'])!=int(sid): abort(403)
    if not p['is_active']:
        flash(f'Printer "{p["name"]}" is deactivated.')
        return shop(),400
    if p['status']!='available':
        flash(f'Printer "{p["name"]}" is currently {p["status"]} and unavailable for assignment.')
        return shop(),400
    compat_err=printer_compatibility_error(p,o)
    if compat_err:
        flash(compat_err)
        return shop(),400
    db().execute('UPDATE orders SET printer_id=? WHERE id=?',(pid,oid))
    log_order_audit(oid,'printer_assigned',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details=f'Assigned to {p["name"]} (#{pid})')
    db().commit()
    flash(f'Assigned order #{oid} to printer "{p["name"]}".')
    return redirect(url_for('shop'))

@app.post('/shop/account/password')
@auth('shop')
def shop_change_password():
    actor=f"user:{session['uid']}"
    limit=max(1,int(app.config.get('LOGIN_RATE_LIMIT',5)))
    window=max(1,int(app.config.get('LOGIN_RATE_WINDOW',300)))
    if is_rate_limited('pw_change',actor,limit,window):
        return abort_rate_limited(window,'Too many incorrect password attempts. Please wait before trying again.')
    current_password=request.form.get('current_password','')
    new_password=request.form.get('new_password','')
    confirm_password=request.form.get('confirm_password','')
    user_row=db().execute('SELECT password FROM users WHERE id=?',(session['uid'],)).fetchone()
    if len(current_password)>128 or not user_row or not check_password_hash(user_row['password'],current_password):
        record_rate_event('pw_change',actor,window)
        db().commit()
        flash('Current password is incorrect.')
        return render_template('shop_account.html',**shop_account_context(session['uid'])),403
    if not 8<=len(new_password)<=128:
        flash('New password must be between 8 and 128 characters.')
        return render_template('shop_account.html',**shop_account_context(session['uid'])),400
    if new_password!=confirm_password:
        flash('New password and confirmation do not match.')
        return render_template('shop_account.html',**shop_account_context(session['uid'])),400
    cur_shop=current_shop()
    now_ms=int(time.time()*1000)
    db().execute('UPDATE users SET password=?, password_changed_at=? WHERE id=?',(generate_password_hash(new_password),now_ms,session['uid']))
    log_account_audit(session['uid'],'password_changed','Shopkeeper updated password')
    log_shop_audit(cur_shop['id'],'shopkeeper_password_changed','Shopkeeper updated account password')
    db().commit()
    session['csrf']=secrets.token_hex(24)
    session['issued_at']=now_ms
    flash('Password updated successfully.')
    return redirect(url_for('shop_account'))

def csv_safe(value):
    text='' if value is None else str(value)
    if text and text[0] in ('=','+','-','@','\t','\r'):
        return "'"+text
    return text

@app.get('/shop/export.csv')
@auth('shop')
def export_shop_csv():
    sid=current_shop()['id']
    rows,_,_=filter_shop_orders(request.args,shop_id=sid)
    output=io.StringIO()
    writer=csv.writer(output)
    writer.writerow(['order_id','created','student_name','student_email','filename','pages','selected_pages','copies','mode','paper_size','sidedness','binding','total_inr','payment_method','payment_status','reference','gross_paid_inr','refunded_inr','net_revenue_inr','order_status','payment_verified_at','ready_at','collected_at','refunded_at','refund_reason'])
    for o in rows:
        gross,refunded,net=order_financials(o)
        writer.writerow([
            o['id'],csv_safe(o['created']),csv_safe(o['name']),csv_safe(o['email']),csv_safe(o['filename']),
            o['pages'],o['selected_pages'],o['copies'],csv_safe(o['mode']),csv_safe(o['paper_size']),
            csv_safe(o['sidedness']),csv_safe(o['binding']),money(o['total_paise']),csv_safe(o['payment_method']),
            csv_safe(o['payment']),csv_safe(o['reference'] or ''),money(gross),money(refunded),money(net),
            csv_safe(o['status']),csv_safe(o['payment_verified_at'] or ''),csv_safe(o['ready_at'] or ''),
            csv_safe(o['collected_at'] or ''),csv_safe(o['refunded_at'] or ''),csv_safe(o['refund_reason'] or ''),
        ])
    response=app.make_response(output.getvalue())
    response.headers['Content-Type']='text/csv; charset=utf-8'
    response.headers['Content-Disposition']='attachment; filename="campusprint-orders.csv"'
    response.headers['Cache-Control']='private, no-store'
    response.headers['X-Content-Type-Options']='nosniff'
    return response

def pickup_eligible(o):
    return o['status']=='Ready' and o['payment'] in ('Verified','Partially refunded') and (o['payment_method']=='UPI' or (o['payment_method']=='Cash' and o['cash_received_paise'] is not None))

def pickup_pin_generatable(o):
    return o['status']=='Ready' and (o['payment'] in ('Verified','Partially refunded') or (o['payment_method']=='Cash' and int(o['cash_accepted'] or 0)==1 and o['payment']=='Unpaid'))

def pickup_digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()

def pickup_pin_ttl_seconds():
    return max(60,int(app.config.get('PICKUP_PIN_TTL_SECONDS',900)))

def generate_six_digit_pin():
    return f'{secrets.randbelow(1_000_000):06d}'

def pickup_pin_digest(shop_id,pin_code):
    secret=str(app.config.get('SECRET_KEY') or '').encode('utf-8')
    return hmac.new(secret,f'pickup-pin:{int(shop_id)}:{pin_code}'.encode('utf-8'),hashlib.sha256).hexdigest()

def seal_pickup_pin(oid,pin_code):
    secret=str(app.config.get('SECRET_KEY') or '').encode('utf-8')
    nonce=secrets.token_bytes(16)
    stream=hmac.new(secret,b'pin-enc:'+nonce+f':{int(oid)}'.encode('utf-8'),hashlib.sha256).digest()
    raw=pin_code.encode('ascii')
    cipher=bytes(raw[i]^stream[i] for i in range(6))
    mac=hmac.new(secret,b'pin-mac:'+nonce+f':{int(oid)}:'.encode('utf-8')+cipher,hashlib.sha256).digest()
    return base64.urlsafe_b64encode(nonce+cipher+mac).decode('ascii')

def unseal_pickup_pin(oid,sealed_value):
    if not sealed_value:
        return None
    try:
        blob=base64.urlsafe_b64decode(sealed_value.encode('ascii'))
    except Exception:
        return None
    if len(blob)!=16+6+32:
        return None
    nonce,cipher,mac=blob[:16],blob[16:22],blob[22:]
    secret=str(app.config.get('SECRET_KEY') or '').encode('utf-8')
    expected=hmac.new(secret,b'pin-mac:'+nonce+f':{int(oid)}:'.encode('utf-8')+cipher,hashlib.sha256).digest()
    if not hmac.compare_digest(expected,mac):
        return None
    stream=hmac.new(secret,b'pin-enc:'+nonce+f':{int(oid)}'.encode('utf-8'),hashlib.sha256).digest()
    plain=bytes(cipher[i]^stream[i] for i in range(6)).decode('ascii',errors='ignore')
    return plain if re.fullmatch(r'^\d{6}$',plain) else None

def issue_order_pickup_pin(oid,shop_id,now=None):
    now=int(time.time() if now is None else now)
    expires=now+pickup_pin_ttl_seconds()
    for _ in range(25):
        pin_code=generate_six_digit_pin()
        pin_hash=pickup_pin_digest(shop_id,pin_code)
        collision=db().execute('SELECT 1 FROM orders WHERE pickup_pin_hash=? AND id<>? LIMIT 1',(pin_hash,oid)).fetchone()
        if collision:
            continue
        sealed=seal_pickup_pin(oid,pin_code)
        cur=db().execute(
            "UPDATE orders SET pickup_pin_hash=?,pickup_pin_sealed=?,pickup_pin_issued_at=?,pickup_pin_expires_at=? WHERE id=? AND status='Ready'",
            (pin_hash,sealed,now,expires,oid)
        )
        if cur.rowcount!=1:
            raise ValueError('Order is not ready for pickup code generation.')
        return pin_code,expires
    raise ValueError('Could not allocate a unique pickup code.')

def student_pin_view(o,now=None):
    if not o or not pickup_pin_generatable(o):
        return None
    now=int(time.time() if now is None else now)
    sealed=row_get(o,'pickup_pin_sealed','')
    code=unseal_pickup_pin(o['id'],sealed) if sealed else None
    expires_at=int(row_get(o,'pickup_pin_expires_at',0) or 0)
    expired=bool(not code or not expires_at or expires_at<=now)
    return {
        'code':None if expired else code,
        'expired':expired,
        'expires_at':expires_at,
        'has_record':bool(sealed),
    }

def render_order_pickup_detail(oid,qr_data=None):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    documents=documents_for([oid]).get(oid,[])
    order_shop=shop_by_id(effective_shop_id(o))
    assigned_pid=row_get(o,'printer_id',None)
    order_printer=db().execute('SELECT * FROM printers WHERE id=?',(int(assigned_pid),)).fetchone() if assigned_pid else None
    pin_info=student_pin_view(o)
    amount_due_paise=int(o['total_paise']) if (o['payment_method']=='Cash' and o['payment']=='Unpaid') else 0
    return render_template(
        'order_pickup.html',
        o=o,
        documents=documents,
        order_shop=order_shop,
        order_printer=order_printer,
        pin_info=pin_info,
        qr_data=qr_data or {},
        can_regenerate_pin=pickup_pin_generatable(o),
        can_generate_qr=pickup_eligible(o),
        amount_due_paise=amount_due_paise,
    )

@app.get('/orders/<int:oid>/pickup')
@auth('student')
def student_order_pickup(oid):
    return render_order_pickup_detail(oid)

@app.post('/orders/<int:oid>/pickup-pin')
@auth('student')
def regenerate_pickup_pin(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    if not pickup_pin_generatable(o): abort(400)
    db().execute('BEGIN IMMEDIATE')
    o=order(oid)
    if o['user_id']!=session['uid']: db().rollback(); abort(403)
    if not pickup_pin_generatable(o): db().rollback(); abort(400)
    new_pin,pin_expires=issue_order_pickup_pin(oid,effective_shop_id(o))
    ttl_min=max(1,(pin_expires-int(time.time())+59)//60)
    cash_note=f' Pay ₹{money(o["total_paise"])} in cash at pickup.' if (o['payment_method']=='Cash' and o['payment']=='Unpaid') else ''
    notify_student(
        oid,
        f'pickup-pin-regenerated:{oid}:{int(time.time())}:{secrets.token_hex(3)}',
        'Pickup code regenerated',
        f'Your new 6-digit pickup code for order #{oid} is {new_pin} (valid for {ttl_min} min). Previous 6-digit codes are no longer valid.{cash_note}'
    )
    log_order_audit(oid,'pickup_pin_regenerated',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details='Student regenerated 6-digit pickup code')
    db().commit()
    flash(f'Generated a new 6-digit pickup code for order #{oid}. Previous 6-digit codes are no longer valid.')
    if request.form.get('next')=='detail':
        return redirect(url_for('student_order_pickup',oid=oid))
    return redirect(url_for('student'))

@app.post('/orders/<int:oid>/pickup-token')
@auth('student')
def regenerate_pickup_token(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    if not pickup_eligible(o): abort(400)
    token=secrets.token_urlsafe(32); now=int(time.time()); expires=now+900
    cur=db().execute("UPDATE orders SET pickup_token_hash=?,pickup_token_issued_at=?,pickup_token_expires_at=? WHERE id=? AND user_id=? AND status='Ready' AND payment IN ('Verified','Partially refunded') AND ((payment_method='UPI') OR (payment_method='Cash' AND cash_received_paise IS NOT NULL))",(pickup_digest(token),now,expires,oid,session['uid']))
    if cur.rowcount!=1: db().rollback(); abort(400)
    db().commit()
    qr_payload={'code':token,'qr':pickup_qr_data(token),'expires':expires}
    if request.form.get('next')=='detail':
        return render_order_pickup_detail(oid,qr_data=qr_payload)
    return render_student({oid:qr_payload})

QR_PREFIX_SHOP='CAMPUSPRINT:SHOP:v1:'
QR_PREFIX_PICKUP='CAMPUSPRINT:PICKUP:v1:'
QR_PREFIX_COLLECT='CAMPUSPRINT:COLLECT:v1:'

def pickup_qr_svg_bytes(payload):
    import qrcode
    from qrcode.image.svg import SvgPathImage
    qr=qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,box_size=6,border=4)
    qr.add_data(payload); qr.make(fit=True); image=qr.make_image(image_factory=SvgPathImage)
    output=io.BytesIO(); image.save(output)
    return output.getvalue()

def qr_data_uri(payload):
    return 'data:image/svg+xml;base64,'+base64.b64encode(pickup_qr_svg_bytes(payload)).decode('ascii')

def pickup_qr_data(token):
    return qr_data_uri(f'{QR_PREFIX_PICKUP}{token}')

def ensure_shop_qr_code(shop_id):
    row=db().execute('SELECT id,qr_code_id FROM shops WHERE id=?',(int(shop_id),)).fetchone()
    if not row:
        return ''
    if row['qr_code_id']:
        return row['qr_code_id']
    code=secrets.token_urlsafe(12)
    db().execute('UPDATE shops SET qr_code_id=? WHERE id=? AND qr_code_id IS NULL',(code,int(shop_id)))
    db().commit()
    return code

def shop_qr_payload(shop):
    return f"{QR_PREFIX_SHOP}{ensure_shop_qr_code(shop['id'])}"

def parse_untrusted_qr(raw):
    val=(raw or '').strip()
    if not val or len(val)>256 or any(ch.isspace() or ord(ch)<32 for ch in val):
        return 'unsupported',''
    lower=val.lower()
    if lower.startswith(('http://','https://','javascript:','data:','upi://')) or any(tok in lower for tok in ('razorpay','paytm','phonepe','gpay')):
        return 'unsupported',''
    if val.startswith(QR_PREFIX_SHOP):
        code=val[len(QR_PREFIX_SHOP):]
        return ('shop',code) if re.fullmatch(r'^[A-Za-z0-9_-]{8,64}$',code) else ('unsupported','')
    if val.startswith(QR_PREFIX_PICKUP):
        tok=val[len(QR_PREFIX_PICKUP):]
        return ('pickup',tok) if re.fullmatch(r'^[A-Za-z0-9_-]{20,100}$',tok) else ('unsupported','')
    if val.startswith(QR_PREFIX_COLLECT):
        tok=val[len(QR_PREFIX_COLLECT):]
        return ('collect',tok) if re.fullmatch(r'^[A-Za-z0-9_-]{20,100}$',tok) else ('unsupported','')
    if re.fullmatch(r'^[A-Za-z0-9_-]{20,100}$',val):
        return 'pickup_raw',val
    return 'unsupported',''

def lookup_ready_order_by_pin(sid,pin_code,now=None):
    now=int(time.time() if now is None else now)
    if not re.fullmatch(r'^\d{6}$',pin_code or ''):
        return None,'invalid'
    pin_hash=pickup_pin_digest(sid,pin_code)
    o=db().execute('SELECT orders.*,users.name AS student_name,users.email AS student_email FROM orders JOIN users ON users.id=orders.user_id WHERE pickup_pin_hash=?',(pin_hash,)).fetchone()
    if not o:
        for other in db().execute('SELECT id FROM shops WHERE id<>?',(sid,)).fetchall():
            other_hash=pickup_pin_digest(other['id'],pin_code)
            if db().execute('SELECT 1 FROM orders WHERE pickup_pin_hash=? LIMIT 1',(other_hash,)).fetchone():
                return None,'forbidden_shop'
        return None,'invalid'
    if effective_shop_id(o)!=int(sid):
        return None,'forbidden_shop'
    if o['status']!='Ready' or not pickup_pin_generatable(o):
        return None,'not_ready'
    expires_at=int(row_get(o,'pickup_pin_expires_at',0) or 0)
    if not expires_at or expires_at<=now:
        return None,'expired'
    return o,None

def render_pickup_page_context(review=None,code=None,pin_review=None,pin_code=None,collection_qr_data=None):
    target=pin_review or review or (collection_qr_data.get('order') if collection_qr_data else None)
    review_shop=shop_by_id(effective_shop_id(target)) if target else None
    assigned_pid=row_get(target,'printer_id',None) if target else None
    review_printer=db().execute('SELECT * FROM printers WHERE id=?',(int(assigned_pid),)).fetchone() if assigned_pid else None
    review_documents=documents_for([target['id']]).get(target['id'],[]) if target else []
    amount_due_paise=int(target['total_paise']) if (target and target['payment_method']=='Cash' and target['payment']=='Unpaid') else 0
    delivery_ready=pickup_eligible(target) if target else False
    return render_template(
        'pickup.html',
        review=review,
        code=code,
        pin_review=pin_review,
        pin_code=pin_code,
        collection_qr_data=collection_qr_data,
        review_shop=review_shop,
        review_printer=review_printer,
        review_documents=review_documents,
        amount_due_paise=amount_due_paise,
        delivery_ready=delivery_ready,
        pin_ttl_minutes=max(1,pickup_pin_ttl_seconds()//60),
    )

def complete_pickup_delivery(o,sid,credential_col,credential_digest,verification_method_label,collector_uid=None,collection_source='shop'):
    def_sid=default_shop_id()
    uid=int(collector_uid if collector_uid is not None else session['uid'])
    cur=db().execute(
        f"UPDATE orders SET status='Collected',pickup_token_hash=NULL,pickup_token_expires_at=NULL,pickup_pin_hash=NULL,pickup_pin_sealed=NULL,pickup_pin_expires_at=NULL,collection_qr_hash=NULL,collection_qr_expires_at=NULL,collection_qr_issued_by=NULL,collected_at=CURRENT_TIMESTAMP,collected_by=? WHERE id=? AND COALESCE(shop_id,?)=? AND {credential_col}=? AND status='Ready' AND payment IN ('Verified','Partially refunded') AND payment_verified_at IS NOT NULL AND ((payment_method='UPI') OR (payment_method='Cash' AND cash_received_paise IS NOT NULL))",
        (uid,o['id'],def_sid,sid,credential_digest)
    )
    if cur.rowcount!=1:
        db().rollback()
        abort(400)
    collector_row=db().execute('SELECT name FROM users WHERE id=?',(uid,)).fetchone()
    collector=collector_row['name'] if collector_row else 'Shopkeeper'
    notify_student(o['id'],f'order-collected:{o["id"]}','Order collected',f'Order #{o["id"]} collection was confirmed by the shop.')
    log_order_audit(
        o['id'],
        'order_collected',
        old_status=o['status'],
        new_status='Collected',
        old_payment=o['payment'],
        new_payment=o['payment'],
        amount_paise=o['total_paise'],
        details=f'Verified via {verification_method_label} by {collector} (#{uid})'
    )
    log_shop_audit(sid,'order_delivery_confirmed',f'Order #{o["id"]} collected via {verification_method_label}',actor_id=uid)
    db().commit()
    purge_order_if_immediate(o['id'],'Collected order')
    if collection_source=='student_scan':
        return {'type':'collected','order_id':int(o['id']),'status':'Collected','receipt_url':url_for('receipt',oid=o['id']),'message':f'Order #{o["id"]} collection confirmed and receipt is ready.'},200
    final=order(o['id'])
    verifier=db().execute('SELECT name FROM users WHERE id=?',(final['payment_verified_by'],)).fetchone() if final['payment_verified_by'] else None
    student_user=db().execute('SELECT name,email FROM users WHERE id=?',(final['user_id'],)).fetchone()
    order_shop=shop_by_id(effective_shop_id(final))
    assigned_pid=row_get(final,'printer_id',None)
    order_printer=db().execute('SELECT * FROM printers WHERE id=?',(int(assigned_pid),)).fetchone() if assigned_pid else None
    documents=documents_for([final['id']]).get(final['id'],[])
    gross,refunded,net=order_financials(final)
    if verifier:
        verifier_label=verifier['name']
    elif row_get(final,'gateway_provider','')=='razorpay':
        verifier_label='Razorpay Automated Gateway (Test Mode)' if row_get(final,'gateway_mode','')=='test' else 'Razorpay Automated Gateway'
    else:
        verifier_label='Shopkeeper'
    return render_template('receipt.html',o=final,documents=documents,student_user=student_user,order_shop=order_shop,order_printer=order_printer,amount=money(gross or final['total_paise']),refunded_paise=refunded,net_amount=money(net),refund_state=order_refund_status(final),verifier=verifier_label,collector=collector,pickup_confirmed=True)

@app.get('/shop/pickup')
@auth('shop')
def pickup_page():
    return render_pickup_page_context()

@app.post('/shop/pickup/verify-code')
@auth('shop')
def pickup_verify_code():
    actor=f"shop:{session['uid']}:{client_actor()}"
    limit=max(1,int(app.config.get('PICKUP_RATE_LIMIT',10)))
    window=max(1,int(app.config.get('PICKUP_RATE_WINDOW',300)))
    if is_rate_limited('pickup_fail',actor,limit,window):
        return abort_rate_limited(window,'Too many invalid pickup code attempts. Please wait before trying again.')
    pin_code=request.form.get('pin_code','').strip()
    sid=current_shop()['id']
    o,err=lookup_ready_order_by_pin(sid,pin_code)
    if err=='forbidden_shop':
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(403,description='This pickup code does not belong to your assigned shop.')
    if err=='expired':
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(400,description='This 6-digit pickup code has expired. Ask the student to regenerate a new code.')
    if err or not o:
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(400,description='Invalid, premature, expired, or already used 6-digit pickup code.')
    return render_pickup_page_context(pin_review=o,pin_code=pin_code)

@app.post('/shop/pickup/confirm-code')
@auth('shop')
def pickup_confirm_code():
    actor=f"shop:{session['uid']}:{client_actor()}"
    limit=max(1,int(app.config.get('PICKUP_RATE_LIMIT',10)))
    window=max(1,int(app.config.get('PICKUP_RATE_WINDOW',300)))
    if is_rate_limited('pickup_fail',actor,limit,window):
        return abort_rate_limited(window,'Too many invalid pickup code attempts. Please wait before trying again.')
    pin_code=request.form.get('pin_code','').strip()
    raw_oid=(request.form.get('order_id') or '').strip()
    sid=current_shop()['id']
    db().execute('BEGIN IMMEDIATE')
    o,err=lookup_ready_order_by_pin(sid,pin_code)
    if err=='forbidden_shop':
        db().rollback()
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(403,description='This pickup code does not belong to your assigned shop.')
    if err=='expired':
        db().rollback()
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(400,description='This 6-digit pickup code has expired. Ask the student to regenerate a new code.')
    if err or not o or (raw_oid and str(o['id'])!=raw_oid):
        db().rollback()
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(400,description='Invalid, premature, expired, or already used 6-digit pickup code.')
    if not pickup_eligible(o):
        db().rollback()
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(400,description='Payment must be settled and verified before confirming delivery.')
    return complete_pickup_delivery(o,sid,'pickup_pin_hash',pickup_pin_digest(sid,pin_code),'6-digit numeric pickup code')

@app.get('/shop/qr')
@auth('shop')
def shop_qr_page():
    cur_shop=current_shop()
    payload=shop_qr_payload(cur_shop)
    hours=shop_hours_config(cur_shop['id'])
    return render_template('shop_qr.html',shop_info=cur_shop,shop_hours=hours,shop_qr_uri=qr_data_uri(payload),shop_qr_code=ensure_shop_qr_code(cur_shop['id']))

@app.get('/shop/qr/download')
@auth('shop')
def shop_qr_download():
    cur_shop=current_shop()
    svg_bytes=pickup_qr_svg_bytes(shop_qr_payload(cur_shop))
    resp=make_response(svg_bytes,200)
    resp.headers['Content-Type']='image/svg+xml; charset=utf-8'
    resp.headers['Content-Disposition']=f'attachment; filename="CampusPrint-shop-{cur_shop["id"]}-qr.svg"'
    resp.headers['Cache-Control']='private, no-store'
    resp.headers['X-Content-Type-Options']='nosniff'
    return resp

@app.post('/shop/qr/regenerate')
@auth('shop')
def shop_qr_regenerate():
    cur_shop=current_shop()
    new_code=secrets.token_urlsafe(12)
    db().execute('UPDATE shops SET qr_code_id=? WHERE id=?',(new_code,cur_shop['id']))
    log_shop_audit(cur_shop['id'],'shop_qr_regenerated','Rotated shop identification QR code')
    db().commit()
    flash('Generated a new shop identification QR code. Previous posters are no longer active.')
    return redirect(url_for('shop_qr_page'))

@app.post('/shop/<int:oid>/collection-qr')
@auth('shop')
def shop_issue_collection_qr(oid):
    sid=current_shop()['id']
    o=shop_order(oid,sid)
    if not pickup_eligible(o):
        flash('Order must be Ready with verified payment (or settled cash) before displaying an order collection QR.')
        return redirect(url_for('shop')),400
    token=secrets.token_urlsafe(24)
    now=int(time.time())
    expires=now+pickup_pin_ttl_seconds()
    cur=db().execute(
        "UPDATE orders SET collection_qr_hash=?,collection_qr_expires_at=?,collection_qr_issued_by=? WHERE id=? AND status='Ready' AND payment IN ('Verified','Partially refunded') AND ((payment_method='UPI') OR (payment_method='Cash' AND cash_received_paise IS NOT NULL))",
        (pickup_digest(token),expires,session['uid'],oid)
    )
    if cur.rowcount!=1:
        db().rollback(); abort(400)
    log_order_audit(oid,'collection_qr_issued',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details='Shopkeeper generated order collection QR for student scan')
    db().commit()
    refreshed=db().execute('SELECT orders.*,users.name AS student_name,users.email AS student_email FROM orders JOIN users ON users.id=orders.user_id WHERE orders.id=?',(oid,)).fetchone()
    return render_pickup_page_context(collection_qr_data={
        'order':refreshed,
        'qr':qr_data_uri(f'{QR_PREFIX_COLLECT}{token}'),
        'expires':expires,
    })

@app.post('/shop/pickup/scan-qr')
@auth('shop')
def shop_scan_student_qr():
    actor=f"shop:{session['uid']}:{client_actor()}"
    limit=max(1,int(app.config.get('PICKUP_RATE_LIMIT',10)))
    window=max(1,int(app.config.get('PICKUP_RATE_WINDOW',300)))
    if is_rate_limited('pickup_fail',actor,limit,window):
        return abort_rate_limited(window,'Too many invalid pickup QR attempts. Please wait before trying again.')
    kind,token=parse_untrusted_qr(request.form.get('qr_data',''))
    if kind not in ('pickup','pickup_raw'):
        record_rate_event('pickup_fail',actor,window); db().commit()
        return {'error':'Unsupported QR code. Scan only a student CampusPrint pickup QR code (external URLs and payment QRs are rejected).'},400
    o=db().execute('SELECT orders.*,users.name AS student_name,users.email AS student_email FROM orders JOIN users ON users.id=orders.user_id WHERE pickup_token_hash=?',(pickup_digest(token),)).fetchone()
    sid=current_shop()['id']
    if o and effective_shop_id(o)!=int(sid):
        record_rate_event('pickup_fail',actor,window); db().commit()
        return {'error':'This pickup QR belongs to a different CampusPrint shop.'},403
    if not o or not o['pickup_token_expires_at']:
        record_rate_event('pickup_fail',actor,window); db().commit()
        return {'error':'Invalid or already used pickup QR code.'},400
    if int(o['pickup_token_expires_at'])<=int(time.time()):
        record_rate_event('pickup_fail',actor,window); db().commit()
        return {'error':'This pickup QR code has expired. Ask the student to regenerate it or use their 6-digit code.'},400
    if o['status']!='Ready' or not pickup_pin_generatable(o):
        record_rate_event('pickup_fail',actor,window); db().commit()
        return {'error':'This order is not currently eligible for pickup.'},400
    assigned_pid=row_get(o,'printer_id',None)
    printer_row=db().execute('SELECT name FROM printers WHERE id=?',(int(assigned_pid),)).fetchone() if assigned_pid else None
    amount_due=int(o['total_paise']) if (o['payment_method']=='Cash' and o['payment']=='Unpaid') else 0
    return {
        'order_id':int(o['id']),
        'student_name':o['student_name'],
        'student_email':o['student_email'],
        'filename':o['filename'],
        'copies':int(o['copies']),
        'mode':o['mode'],
        'paper_size':o['paper_size'],
        'binding':o['binding'],
        'printer_name':printer_row['name'] if printer_row else '',
        'total_paise':int(o['total_paise']),
        'total_label':money(o['total_paise']),
        'payment_method':o['payment_method'],
        'payment':o['payment'],
        'status':o['status'],
        'amount_due_paise':amount_due,
        'amount_due_label':money(amount_due),
        'cash_received_label':money(o['cash_received_paise']) if o['cash_received_paise'] is not None else '',
        'cash_change_label':money(o['cash_change_paise'] or 0) if o['cash_received_paise'] is not None else '',
        'needs_cash_settlement':bool(o['payment_method']=='Cash' and o['payment']=='Unpaid'),
        'delivery_ready':pickup_eligible(o),
        'token':token,
    },200

@app.post('/student/qr/scan')
@auth('student')
def student_scan_qr():
    actor=f"student:{session['uid']}:{client_actor()}"
    limit=max(1,int(app.config.get('PICKUP_RATE_LIMIT',10)))
    window=max(1,int(app.config.get('PICKUP_RATE_WINDOW',300)))
    if is_rate_limited('pickup_fail',actor,limit,window):
        return abort_rate_limited(window,'Too many invalid QR scan attempts. Please wait before trying again.')
    kind,payload=parse_untrusted_qr(request.form.get('qr_data',''))
    if kind=='shop':
        s=db().execute("SELECT s.* FROM shops s LEFT JOIN users u ON u.id=s.owner_id WHERE s.qr_code_id=? AND COALESCE(s.is_active,1)=1 AND (s.owner_id IS NULL OR u.status='active')",(payload,)).fetchone()
        if not s:
            record_rate_event('pickup_fail',actor,window); db().commit()
            return {'error':'Registered active print shop not found for this QR code.'},400
        sid=int(s['id'])
        hours=shop_hours_config(sid)
        avail=shop_availability_state(sid)
        rates=pricing_config(sid)
        overview=shop_printers_overview(sid)
        printers_out=[]
        for p in overview['printers']:
            if not int(p['is_active']):
                continue
            caps=[]
            if p['supports_bw']: caps.append('B&W')
            if p['supports_color']: caps.append('Color')
            if p['supports_a4']: caps.append('A4')
            if p['supports_a3']: caps.append('A3')
            if p['supports_duplex']: caps.append('Duplex')
            printers_out.append({
                'id':int(p['id']),
                'name':p['name'],
                'status':p['status'],
                'bw_ppm':int(p['bw_ppm']),
                'color_ppm':int(p['color_ppm']),
                'capabilities':caps,
                'assigned_count':int(p['assigned_count']),
            })
        return {
            'type':'shop',
            'shop':{
                'id':sid,
                'name':s['name'],
                'location':row_get(s,'location','') or '',
                'address':row_get(s,'address','') or '',
                'latitude':row_get(s,'latitude',None),
                'longitude':row_get(s,'longitude',None),
                'contact_phone':row_get(s,'contact_phone','') or '',
                'contact_email':row_get(s,'contact_email','') or '',
            },
            'hours':hours,
            'availability':avail,
            'pricing':{
                'bw_rupees':money(rates['bw_page_price_paise']),
                'color_rupees':money(rates['color_page_price_paise']),
                'a4_surcharge_rupees':money(rates['a4_surcharge_paise']),
                'a3_multiplier':multiplier_label(rates['a3_multiplier_bps']),
                'binding_rupees':money(rates['spiral_binding_price_paise']),
            },
            'printers':printers_out,
            'select_url':url_for('student',shop_id=sid),
        },200
    if kind=='collect':
        db().execute('BEGIN IMMEDIATE')
        o=db().execute('SELECT * FROM orders WHERE collection_qr_hash=?',(pickup_digest(payload),)).fetchone()
        if not o:
            db().rollback()
            record_rate_event('pickup_fail',actor,window); db().commit()
            return {'error':'Invalid or already used order collection QR code.'},400
        if int(o['user_id'])!=int(session['uid']):
            db().rollback()
            record_rate_event('pickup_fail',actor,window); db().commit()
            return {'error':'This order collection QR belongs to a different student account.'},403
        sid=effective_shop_id(o)
        issuer_id=row_get(o,'collection_qr_issued_by',None)
        issuer=db().execute("SELECT u.id FROM users u JOIN shops s ON s.owner_id=u.id WHERE u.id=? AND s.id=? AND u.role='shop' AND u.status='active'",(issuer_id,sid)).fetchone() if issuer_id else None
        if not issuer:
            db().rollback()
            record_rate_event('pickup_fail',actor,window); db().commit()
            return {'error':'Shopkeeper authorization for this collection QR is missing or expired.'},400
        expires_at=int(row_get(o,'collection_qr_expires_at',0) or 0)
        if not expires_at or expires_at<=int(time.time()):
            db().rollback()
            record_rate_event('pickup_fail',actor,window); db().commit()
            return {'error':'Order collection QR has expired. Ask the shopkeeper to generate a fresh collection QR.'},400
        if not pickup_eligible(o):
            db().rollback()
            record_rate_event('pickup_fail',actor,window); db().commit()
            return {'error':'Order payment must be verified and settled by the shopkeeper before collection.'},400
        return complete_pickup_delivery(o,sid,'collection_qr_hash',pickup_digest(payload),'student scan of shopkeeper-authorized collection QR',collector_uid=int(issuer['id']),collection_source='student_scan')
    record_rate_event('pickup_fail',actor,window); db().commit()
    return {'error':'Unsupported QR code. Scan only a registered CampusPrint Shop QR or a shopkeeper-authorized Order Collection QR. Payment QRs and external links are never accepted.'},400

@app.post('/shop/pickup/lookup')
@auth('shop')
def pickup_lookup():
    actor=f"shop:{session['uid']}:{client_actor()}"
    limit=max(1,int(app.config.get('PICKUP_RATE_LIMIT',10)))
    window=max(1,int(app.config.get('PICKUP_RATE_WINDOW',300)))
    if is_rate_limited('pickup_fail',actor,limit,window):
        return abort_rate_limited(window,'Too many invalid pickup code attempts. Please wait before trying again.')
    kind,token=parse_untrusted_qr(request.form.get('code',''))
    if kind not in ('pickup','pickup_raw'):
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(400)
    o=db().execute('SELECT orders.*,users.name AS student_name,users.email AS student_email FROM orders JOIN users ON users.id=orders.user_id WHERE pickup_token_hash=?',(pickup_digest(token),)).fetchone()
    sid=current_shop()['id']
    if o and effective_shop_id(o)!=int(sid):
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(403)
    if not o or not o['pickup_token_expires_at'] or o['pickup_token_expires_at']<=int(time.time()) or not pickup_eligible(o):
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(400,description='Invalid, expired, already used, or not yet payable pickup code.')
    return render_pickup_page_context(review=o,code=token)

@app.post('/shop/pickup/confirm')
@auth('shop')
def pickup_confirm():
    actor=f"shop:{session['uid']}:{client_actor()}"
    limit=max(1,int(app.config.get('PICKUP_RATE_LIMIT',10)))
    window=max(1,int(app.config.get('PICKUP_RATE_WINDOW',300)))
    if is_rate_limited('pickup_fail',actor,limit,window):
        return abort_rate_limited(window,'Too many invalid pickup code attempts. Please wait before trying again.')
    kind,token=parse_untrusted_qr(request.form.get('code',''))
    if kind not in ('pickup','pickup_raw'):
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(400)
    sid=current_shop()['id']
    db().execute('BEGIN IMMEDIATE')
    o=db().execute('SELECT orders.*,users.name AS student_name,users.email AS student_email FROM orders JOIN users ON users.id=orders.user_id WHERE pickup_token_hash=?',(pickup_digest(token),)).fetchone()
    if o and effective_shop_id(o)!=int(sid):
        db().rollback()
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(403)
    if not o or not o['pickup_token_expires_at'] or o['pickup_token_expires_at']<=int(time.time()) or not pickup_eligible(o):
        db().rollback()
        record_rate_event('pickup_fail',actor,window); db().commit()
        abort(400,description='Invalid, expired, already used, or not yet payable pickup code.')
    return complete_pickup_delivery(o,sid,'pickup_token_hash',pickup_digest(token),'QR pickup token')

@app.post('/shop/settings/cash-limit')
@auth('shop')
def configure_cash_limit():
    try: limit=int(request.form.get('pending_cash_limit',''))
    except (TypeError,ValueError): limit=-1
    if not 0<=limit<=50:
        flash('Set the pending cash order limit between 0 and 50.')
    else:
        sid=current_shop()['id']
        set_shop_setting(sid,'pending_cash_order_limit',limit)
        log_shop_audit(sid,'cash_limit_updated',f'Pending cash limit set to {limit}')
        db().commit()
        flash('Pending cash order limit updated.')
    return redirect(url_for('shop'))

@app.post('/shop/settings/pricing')
@auth('shop')
def configure_pricing():
    def parse_decimal(field,low,high,scale=100):
        try:
            val=Decimal(request.form.get(field,'').strip())
            if not val.is_finite() or val.as_tuple().exponent < -2: raise InvalidOperation
            scaled=int(val*scale)
        except (InvalidOperation,ValueError,AttributeError):
            return None
        return scaled if low<=scaled<=high else None

    bw=parse_decimal('bw_page_price',1,50000)
    color=parse_decimal('color_page_price',1,100000)
    a4_raw=request.form.get('a4_surcharge','0').strip() or '0'
    try:
        a4_dec=Decimal(a4_raw)
        if not a4_dec.is_finite() or a4_dec.as_tuple().exponent < -2: raise InvalidOperation
        a4_surcharge=int(a4_dec*100)
        if not 0<=a4_surcharge<=50000: a4_surcharge=None
    except (InvalidOperation,ValueError,AttributeError):
        a4_surcharge=None
    a3_bps=parse_decimal('a3_multiplier',100,1000)
    spiral=parse_decimal('spiral_binding_price',0,200000)
    duplex_raw=request.form.get('duplex_discount','0').strip() or '0'
    try:
        duplex_dec=Decimal(duplex_raw)
        if not duplex_dec.is_finite() or duplex_dec.as_tuple().exponent < -2: raise InvalidOperation
        duplex_discount=int(duplex_dec*100)
        if not 0<=duplex_discount<=50000: duplex_discount=None
    except (InvalidOperation,ValueError,AttributeError):
        duplex_discount=None
    if None in (bw,color,a4_surcharge,a3_bps,spiral,duplex_discount):
        flash('Enter valid positive prices and an A3 multiplier between 1.00 and 10.00.')
    else:
        sid=current_shop()['id']
        for name,value in [
            ('bw_page_price_paise',bw),('color_page_price_paise',color),
            ('a4_surcharge_paise',a4_surcharge),('a3_multiplier_bps',a3_bps),
            ('spiral_binding_price_paise',spiral),('duplex_sheet_discount_paise',duplex_discount),
        ]:
            set_shop_setting(sid,name,value)
        log_shop_audit(sid,'pricing_updated',f'B&W ₹{money(bw)}, Color ₹{money(color)}, A4 +₹{money(a4_surcharge)}, A3 {multiplier_label(a3_bps)}x, Spiral ₹{money(spiral)}')
        db().commit(); flash('Pricing updated for new orders. Existing orders keep their original prices.')
    return redirect(url_for('shop'))

@app.post('/shop/settings/hours')
@auth('shop')
def configure_hours():
    time_re=re.compile(r'^(?:[01]\d|2[0-3]):[0-5]\d$')
    open_time=request.form.get('open_time','00:00').strip()
    close_time=request.form.get('close_time','23:59').strip()
    temporarily_closed='1' if request.form.get('temporarily_closed') in ('1','on','true') else '0'
    closure_reason=request.form.get('closure_reason','').strip()
    if not time_re.fullmatch(open_time) or not time_re.fullmatch(close_time) or open_time==close_time or len(closure_reason)>200:
        flash('Enter valid opening and closing times (HH:MM) and keep any closure note within 200 characters.')
    else:
        sid=current_shop()['id']
        for name,value in [
            ('shop_open_time',open_time),('shop_close_time',close_time),
            ('shop_temporarily_closed',temporarily_closed),('shop_closure_reason',closure_reason),
        ]:
            set_shop_setting(sid,name,value)
        log_shop_audit(sid,'shop_hours_updated',f'{open_time}-{close_time}, closed={temporarily_closed}'+(f' ({closure_reason})' if closure_reason else ''))
        db().commit(); flash('Shop hours and availability updated.')
    return redirect(url_for('shop'))

@app.post('/shop/settings/services')
@auth('shop')
def configure_shop_services():
    sid=current_shop()['id']
    dest_account=(request.form.get('next')=='account')
    supports_binding='1' if request.form.get('supports_binding') in ('1','on','true') else '0'
    accepts_cash='1' if request.form.get('accepts_cash') in ('1','on','true') else '0'
    accepts_upi='1' if request.form.get('accepts_upi') in ('1','on','true') else '0'
    specialty=clean_profile_text(request.form.get('shop_specialty',''),160)
    if specialty is None:
        flash('Keep shop specialty tagline within 160 characters.')
        return redirect(url_for('shop_account' if dest_account else 'shop'))
    if accepts_cash=='0' and accepts_upi=='0':
        flash('Keep at least one payment method (UPI or Cash at Pickup) enabled.')
        return redirect(url_for('shop_account' if dest_account else 'shop'))
    for name,value in [('supports_binding',supports_binding),('accepts_cash',accepts_cash),('accepts_upi',accepts_upi),('shop_specialty',specialty)]:
        set_shop_setting(sid,name,value)
    log_shop_audit(sid,'shop_services_updated',f'binding={supports_binding}, cash={accepts_cash}, upi={accepts_upi}'+(f' | {specialty}' if specialty else ''))
    db().commit()
    flash('Shop service capabilities updated for student discovery filters.')
    return redirect(url_for('shop_account' if dest_account else 'shop'))

@app.post('/shop/queue-settings')
@auth('shop')
def configure_queue():
    try:
        bw=int(request.form.get('printer_bw_ppm',''))
        color=int(request.form.get('printer_color_ppm',''))
        binding=int(request.form.get('binding_minutes',''))
        downtime=int(request.form.get('downtime_minutes',''))
    except (TypeError,ValueError): bw=color=binding=downtime=-1
    available_raw=request.form.get('printer_available','1')
    printer_available='1' if available_raw in ('1','on','true') else '0'
    printer_note=request.form.get('printer_note','').strip()
    if not 1<=bw<=120 or not 1<=color<=120 or not 0<=binding<=240 or not 0<=downtime<=10080 or len(printer_note)>160:
        flash('Use speeds from 1–120 pages/min, binding from 0–240 minutes, downtime from 0–10080 minutes, and keep printer notes within 160 characters.')
    else:
        sid=current_shop()['id']
        paused_until=int(time.time())+downtime*60 if downtime else 0
        for name,value in [('printer_bw_ppm',bw),('printer_color_ppm',color),('binding_minutes',binding),('printer_paused_until',paused_until),('printer_available',printer_available),('printer_note',printer_note)]:
            set_shop_setting(sid,name,value)
        log_shop_audit(sid,'printer_settings_updated',f'BW {bw} ppm, Color {color} ppm, Binding {binding}m, Online={printer_available}, Downtime={downtime}m')
        db().commit(); flash('Queue settings updated.')
    return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/priority')
@auth('shop')
def adjust_priority(oid):
    sid=current_shop()['id']
    shop_order(oid,sid)
    try: priority=int(request.form.get('priority',''))
    except (TypeError,ValueError): priority=99
    reason=request.form.get('reason','').strip()
    if not -10<=priority<=10 or not 8<=len(reason)<=250: abort(400)
    def_sid=default_shop_id()
    db().execute('BEGIN IMMEDIATE')
    row=db().execute("SELECT q.priority FROM print_queue q JOIN orders o ON o.id=q.order_id WHERE q.order_id=? AND COALESCE(o.shop_id,?)=? AND o.status='Queued'",(oid,def_sid,sid)).fetchone()
    if not row: db().rollback(); abort(400)
    old_priority=row['priority']
    cur=db().execute('UPDATE print_queue SET priority=? WHERE order_id=?',(priority,oid))
    if cur.rowcount!=1: db().rollback(); abort(400)
    db().execute('INSERT INTO queue_priority_audit(order_id,shopkeeper_id,old_priority,new_priority,reason) VALUES(?,?,?,?,?)',(oid,session['uid'],old_priority,priority,reason))
    db().commit(); return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/delay')
@auth('shop')
def delay_order(oid):
    sid=current_shop()['id']
    shop_order(oid,sid)
    try: delay=int(request.form.get('delay_minutes',''))
    except (TypeError,ValueError): delay=-1
    if not 0<=delay<=10080: abort(400)
    entry=db().execute('SELECT available_at FROM print_queue WHERE order_id=?',(oid,)).fetchone()
    if not entry: abort(400)
    available_at=int(time.time())+delay*60 if delay else 0
    def_sid=default_shop_id()
    cur=db().execute("UPDATE print_queue SET available_at=? WHERE order_id=? AND EXISTS (SELECT 1 FROM orders WHERE id=? AND COALESCE(shop_id,?)=? AND status='Queued')",(available_at,oid,oid,def_sid,sid))
    if cur.rowcount!=1: db().rollback(); abort(400)
    if delay and int(entry['available_at'])!=available_at:
        notify_student(oid,f'order-delayed:{oid}:{available_at}','Order delayed',f'Order #{oid} has been delayed; its pickup estimate will be recalculated.')
    db().commit(); return redirect(url_for('shop'))

@app.post('/shop/settings/retention')
@auth('shop')
def configure_retention():
    try:
        completed_hours=int(request.form.get('pdf_retention_hours',''))
        abandoned_hours=int(request.form.get('abandoned_pdf_retention_hours',''))
    except (TypeError,ValueError):
        completed_hours=abandoned_hours=-1
    max_ret=platform_settings()['global_max_pdf_retention_hours']
    if not 0<=completed_hours<=max_ret or not 1<=abandoned_hours<=2160:
        flash(f'Set completed/cancelled retention to 0–{max_ret} hours (global cap) and unpaid abandoned retention to 1–2160 hours.')
    else:
        sid=current_shop()['id']
        for name,value in [('pdf_retention_hours',completed_hours),('abandoned_pdf_retention_hours',abandoned_hours)]:
            set_shop_setting(sid,name,value)
        log_shop_audit(sid,'retention_updated',f'Terminal={completed_hours}h, Abandoned={abandoned_hours}h')
        db().commit(); flash('PDF retention settings updated.')
    return redirect(url_for('shop'))

@app.post('/shop/cleanup-pdfs')
@auth('shop')
def run_pdf_cleanup():
    sid=current_shop()['id']
    result=cleanup_expired_pdfs(shop_id=sid)
    log_shop_audit(sid,'manual_pdf_cleanup',f"Purged {result['orders_purged']} orders, {result['files_deleted']} files")
    db().commit()
    flash(f"Cleanup complete: {result['orders_purged']} order(s) purged, {result['files_deleted']} order file(s) and {result['orphan_files_deleted']} orphan file(s) deleted.")
    return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/approve-cancel')
@auth('shop')
def approve_cancel(oid):
    sid=current_shop()['id']
    db().execute('BEGIN IMMEDIATE')
    o=shop_order(oid,sid)
    if o['cancel_status']!='Pending approval' or o['status'] not in ('Awaiting payment','Awaiting acceptance','Queued'):
        db().rollback(); abort(400)
    note=request.form.get('decision_note','').strip()
    if len(note)>250: db().rollback(); abort(400)
    cur=db().execute('''UPDATE orders SET status='Cancelled',cancel_status='Approved',cancel_decided_at=CURRENT_TIMESTAMP,
        cancel_decided_by=?,cancel_decision_note=?,pickup_token_hash=NULL,pickup_token_expires_at=NULL,
        pickup_pin_hash=NULL,pickup_pin_sealed=NULL,pickup_pin_expires_at=NULL,
        collection_qr_hash=NULL,collection_qr_expires_at=NULL,collection_qr_issued_by=NULL
        WHERE id=? AND cancel_status='Pending approval' AND status IN ('Awaiting payment','Awaiting acceptance','Queued')''',
        (session['uid'],note,oid))
    if cur.rowcount!=1: db().rollback(); abort(400)
    db().execute('DELETE FROM print_queue WHERE order_id=?',(oid,))
    _,_,net=order_financials(o)
    msg=f'Order #{oid} cancellation was approved. Refund of ₹{money(net)} is pending confirmation.' if net>0 else f'Order #{oid} cancellation was approved.'
    notify_student(oid,f'order-cancelled:{oid}','Order cancelled',msg)
    log_order_audit(oid,'cancellation_approved',old_status=o['status'],new_status='Cancelled',old_payment=o['payment'],new_payment=o['payment'],amount_paise=net,details=note or o['cancel_reason'])
    db().commit()
    purge_order_if_immediate(oid,'Cancelled order approved')
    flash(f'Approved cancellation for order #{oid}.')
    return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/reject-cancel')
@auth('shop')
def reject_cancel(oid):
    sid=current_shop()['id']
    db().execute('BEGIN IMMEDIATE')
    o=shop_order(oid,sid)
    if o['cancel_status']!='Pending approval' or o['status'] not in ('Awaiting payment','Awaiting acceptance','Queued'):
        db().rollback(); abort(400)
    note=request.form.get('decision_note','').strip()
    if len(note)>250: db().rollback(); abort(400)
    cur=db().execute('''UPDATE orders SET cancel_status='Rejected',cancel_decided_at=CURRENT_TIMESTAMP,
        cancel_decided_by=?,cancel_decision_note=? WHERE id=? AND cancel_status='Pending approval' ''',
        (session['uid'],note,oid))
    if cur.rowcount!=1: db().rollback(); abort(400)
    msg=f'Cancellation request for order #{oid} was declined ({note}).' if note else f'Cancellation request for order #{oid} was declined.'
    notify_student(oid,f'cancel-declined:{oid}:{int(time.time())}','Cancellation declined',msg)
    log_order_audit(oid,'cancellation_declined',old_status=o['status'],new_status=o['status'],old_payment=o['payment'],new_payment=o['payment'],details=note or o['cancel_reason'])
    db().commit(); flash(f'Declined cancellation request for order #{oid}.')
    return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/refund')
@auth('shop')
def refund_order(oid):
    sid=current_shop()['id']
    o=shop_order(oid,sid)
    if o['payment'] not in ('Verified','Partially refunded'): abort(400)
    gross,already_refunded,remaining=order_financials(o)
    if remaining<=0: abort(400)
    raw_amount=request.form.get('refund_amount','').strip()
    if not raw_amount:
        refund_add=remaining
    else:
        try:
            dec=Decimal(raw_amount)
            if not dec.is_finite() or dec<=0 or dec.as_tuple().exponent < -2: raise InvalidOperation
            refund_add=int(dec*100)
        except (InvalidOperation,ValueError,AttributeError):
            abort(400)
        if not 1<=refund_add<=remaining: abort(400)
    reason=request.form.get('refund_reason','').strip() or 'Confirmed refund'
    if len(reason)>250: abort(400)

    gateway_refund_id=o['gateway_refund_id']
    gateway_status=o['gateway_status']
    if o['gateway_provider']=='razorpay' and o['gateway_payment_id']:
        cfg=gateway_config()
        order_mode=(row_get(o,'gateway_mode','') or '').strip().lower()
        active_mode='test' if cfg['mode']=='sandbox' else ('live' if cfg['mode']=='live' else '')
        if order_mode and active_mode and order_mode!=active_mode:
            flash('Cannot process refund: order payment mode does not match the currently configured Razorpay mode.')
            return shop(),400
        try:
            rfnd=razorpay_request('POST',f"/payments/{o['gateway_payment_id']}/refund",{
                'amount':refund_add,
                'speed':'normal',
                'notes':{'campusprint_order_id':str(oid),'reason':reason},
            })
        except GatewayError as exc:
            flash(f'Gateway refund failed: {exc}')
            return redirect(url_for('shop'))
        rfnd_id=(rfnd.get('id') or '').strip()
        if not rfnd_id or rfnd.get('payment_id')!=o['gateway_payment_id'] or int(rfnd.get('amount',-1))!=refund_add or (rfnd.get('status') or '').lower()=='failed':
            flash('Gateway refund did not succeed.')
            return redirect(url_for('shop'))
        gateway_refund_id=rfnd_id
        gateway_status=f"refund.{rfnd.get('status','processed').lower()}"

    db().execute('BEGIN IMMEDIATE')
    o=order(oid)
    if o['payment'] not in ('Verified','Partially refunded'): db().rollback(); abort(400)
    gross,already_refunded,remaining=order_financials(o)
    if refund_add>remaining: db().rollback(); abort(400)
    new_refund=already_refunded+refund_add
    new_payment='Refunded' if new_refund>=gross else 'Partially refunded'
    new_status='Cancelled' if (new_payment=='Refunded' and o['status']!='Collected') else o['status']
    cur=db().execute(
        '''UPDATE orders SET payment=?,refund_paise=?,refunded_at=CURRENT_TIMESTAMP,refunded_by=?,refund_reason=?,status=?,
           gateway_refund_id=?,gateway_status=?,
           pickup_token_hash=CASE WHEN ?='Refunded' THEN NULL ELSE pickup_token_hash END,
           pickup_token_expires_at=CASE WHEN ?='Refunded' THEN NULL ELSE pickup_token_expires_at END,
           pickup_pin_hash=CASE WHEN ?='Refunded' THEN NULL ELSE pickup_pin_hash END,
           pickup_pin_sealed=CASE WHEN ?='Refunded' THEN NULL ELSE pickup_pin_sealed END,
           pickup_pin_expires_at=CASE WHEN ?='Refunded' THEN NULL ELSE pickup_pin_expires_at END,
           collection_qr_hash=CASE WHEN ?='Refunded' THEN NULL ELSE collection_qr_hash END,
           collection_qr_expires_at=CASE WHEN ?='Refunded' THEN NULL ELSE collection_qr_expires_at END,
           collection_qr_issued_by=CASE WHEN ?='Refunded' THEN NULL ELSE collection_qr_issued_by END
           WHERE id=? AND payment=? AND COALESCE(refund_paise,0)=?''',
        (new_payment,new_refund,session['uid'],reason,new_status,gateway_refund_id,gateway_status,new_payment,new_payment,new_payment,new_payment,new_payment,new_payment,new_payment,new_payment,oid,o['payment'],int(o['refund_paise'] or 0))
    )
    if cur.rowcount!=1: db().rollback(); abort(400)
    if new_status=='Cancelled':
        db().execute('DELETE FROM print_queue WHERE order_id=?',(oid,))
        refunded_pid=row_get(o,'printer_id',None)
        if o['status']=='Printing' and refunded_pid is not None:
            if not db().execute("SELECT 1 FROM orders WHERE printer_id=? AND status='Printing' AND id<>? LIMIT 1",(int(refunded_pid),oid)).fetchone():
                db().execute("UPDATE printers SET status='available', updated=CURRENT_TIMESTAMP WHERE id=? AND is_active=1 AND status='busy'",(int(refunded_pid),))
    notify_student(oid,f'payment-refunded:{oid}:{new_refund}','Payment refunded',f'A refund of ₹{money(refund_add)} was confirmed for order #{oid}.')
    log_order_audit(oid,'payment_refunded',old_status=o['status'],new_status=new_status,old_payment=o['payment'],new_payment=new_payment,amount_paise=refund_add,details=f'{reason} ({gateway_refund_id})' if gateway_refund_id else reason)
    db().commit()
    if new_status=='Cancelled':
        purge_order_if_immediate(oid,'Refunded and cancelled order')
    flash(f'Confirmed refund of ₹{money(refund_add)} for order #{oid}.')
    return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/<action>')
@auth('shop')
def update(oid,action):
    sid=current_shop()['id']
    db().execute('BEGIN IMMEDIATE')
    o=shop_order(oid,sid)
    if action=='verify' and o['payment_method']=='UPI' and o['payment']=='Pending verification' and o['status']=='Awaiting payment' and o['payment_verified_at'] is None:
        cur=db().execute("UPDATE orders SET payment='Verified',status='Queued',payment_verified_at=CURRENT_TIMESTAMP,payment_amount_paise=total_paise,payment_verified_by=? WHERE id=? AND payment='Pending verification' AND payment_method='UPI' AND status='Awaiting payment' AND payment_verified_at IS NULL",(session['uid'],oid))
        if cur.rowcount!=1: db().rollback(); abort(400)
        db().execute('INSERT OR IGNORE INTO print_queue(order_id) VALUES(?)',(oid,))
        notify_student(oid,f'payment-verified:{oid}','Payment verified',f'Payment for order #{oid} has been confirmed.')
        notify_student(oid,f'order-accepted:{oid}','Order accepted',f'Order #{oid} has been accepted and added to the print queue.')
        log_order_audit(oid,'payment_verified',old_status=o['status'],new_status='Queued',old_payment='Pending verification',new_payment='Verified',amount_paise=o['total_paise'],details=f'Reference {o["reference"] or ""}')
    elif action=='reject' and o['payment_method']=='UPI' and o['payment']=='Pending verification' and o['status']=='Awaiting payment':
        cur=db().execute("UPDATE orders SET payment='Unpaid',reference=NULL WHERE id=? AND payment='Pending verification' AND payment_method='UPI' AND status='Awaiting payment'",(oid,))
        if cur.rowcount!=1: db().rollback(); abort(400)
        notify_student(oid,f'payment-rejected:{oid}:{o["reference"] or "unknown"}','Payment not verified',f'Payment for order #{oid} could not be verified. You can submit a corrected reference.')
        log_order_audit(oid,'payment_rejected',old_status=o['status'],new_status=o['status'],old_payment='Pending verification',new_payment='Unpaid',amount_paise=o['total_paise'],details=f'Reference {o["reference"] or ""}')
    elif action=='accept-cash' and o['payment_method']=='Cash' and o['payment']=='Unpaid' and o['status']=='Awaiting acceptance':
        cur=db().execute("UPDATE orders SET cash_accepted=1,status='Queued' WHERE id=? AND payment='Unpaid' AND payment_method='Cash' AND status='Awaiting acceptance'",(oid,))
        if cur.rowcount!=1: db().rollback(); abort(400)
        db().execute('INSERT OR IGNORE INTO print_queue(order_id) VALUES(?)',(oid,))
        notify_student(oid,f'order-accepted:{oid}','Order accepted',f'Cash at Pickup order #{oid} has been accepted and added to the print queue.')
        log_order_audit(oid,'cash_order_accepted',old_status=o['status'],new_status='Queued',old_payment='Unpaid',new_payment='Unpaid',amount_paise=o['total_paise'])
    elif action=='reject-cash' and o['payment_method']=='Cash' and o['payment']=='Unpaid' and o['status']=='Awaiting acceptance':
        cur=db().execute("UPDATE orders SET status='Rejected' WHERE id=? AND payment='Unpaid' AND payment_method='Cash' AND status='Awaiting acceptance'",(oid,))
        if cur.rowcount!=1: db().rollback(); abort(400)
        notify_student(oid,f'order-rejected:{oid}','Order rejected',f'Cash at Pickup order #{oid} was rejected by the shop.')
        log_order_audit(oid,'cash_order_rejected',old_status=o['status'],new_status='Rejected',old_payment='Unpaid',new_payment='Unpaid',amount_paise=o['total_paise'])
    elif action=='settle-cash' and o['payment_method']=='Cash' and o['payment']=='Unpaid' and o['cash_accepted'] and o['status']=='Ready' and o['cash_received_paise'] is None and o['payment_verified_at'] is None:
        return_to=(request.form.get('return_to') or '').strip()
        pin_code=(request.form.get('pin_code') or '').strip()
        qr_token=(request.form.get('qr_token') or '').strip()
        try:
            tendered=Decimal(request.form.get('cash_received','').strip())
            if not tendered.is_finite() or tendered<0 or tendered.as_tuple().exponent < -2: raise InvalidOperation
            if tendered>Decimal('92233720368547758.07'): raise InvalidOperation
            received_paise=int(tendered*100)
        except (InvalidOperation,ValueError,AttributeError):
            db().rollback(); abort(400)
        if received_paise<o['total_paise']:
            db().rollback()
            flash(f"Insufficient cash. Amount due: ₹{money(o['total_paise'])}.")
            if return_to=='pickup_pin' and pin_code:
                matched,err=lookup_ready_order_by_pin(sid,pin_code)
                if matched and not err:
                    return render_pickup_page_context(pin_review=matched,pin_code=pin_code),400
                return redirect(url_for('pickup_page'))
            return redirect(url_for('shop'))
        cur=db().execute("UPDATE orders SET payment='Verified',payment_verified_at=CURRENT_TIMESTAMP,payment_amount_paise=total_paise,payment_verified_by=?,cash_received_paise=?,cash_change_paise=? WHERE id=? AND payment='Unpaid' AND payment_method='Cash' AND cash_accepted=1 AND status='Ready' AND cash_received_paise IS NULL AND payment_verified_at IS NULL",(session['uid'],received_paise,received_paise-o['total_paise'],oid))
        if cur.rowcount!=1: db().rollback(); abort(400)
        notify_student(oid,f'cash-payment-confirmed:{oid}','Cash payment confirmed',f'Cash payment for order #{oid} has been confirmed.')
        log_order_audit(oid,'cash_payment_settled',old_status=o['status'],new_status=o['status'],old_payment='Unpaid',new_payment='Verified',amount_paise=o['total_paise'],details=f'Tendered ₹{money(received_paise)}, change ₹{money(received_paise-o["total_paise"])}')
        flash(f"Cash payment confirmed. Change due: ₹{money(received_paise-o['total_paise'])}.")
        if return_to=='pickup_pin' and pin_code:
            db().commit()
            matched,err=lookup_ready_order_by_pin(sid,pin_code)
            if matched and not err:
                return render_pickup_page_context(pin_review=matched,pin_code=pin_code)
            return redirect(url_for('pickup_page'))
        if return_to=='pickup_qr' and qr_token:
            db().commit()
            kind,tok=parse_untrusted_qr(qr_token)
            if kind in ('pickup','pickup_raw'):
                matched=db().execute('SELECT orders.*,users.name AS student_name,users.email AS student_email FROM orders JOIN users ON users.id=orders.user_id WHERE orders.id=? AND pickup_token_hash=?',(oid,pickup_digest(tok))).fetchone()
                if matched and matched['pickup_token_expires_at'] and int(matched['pickup_token_expires_at'])>int(time.time()):
                    return render_pickup_page_context(review=matched,code=tok)
            return redirect(url_for('pickup_page'))
    elif action=='next' and o['payment_method']=='UPI' and o['payment'] in ('Verified','Partially refunded') and o['status'] in STATES[:-2]:
        chosen_printer=ensure_print_can_start(oid) if o['status']=='Queued' else None
        next_status=STATES[STATES.index(o['status'])+1]
        if next_status=='Printing':
            cur=db().execute('''UPDATE orders SET status='Printing',
                printer_id=?,
                printing_started_at=COALESCE(printing_started_at,CURRENT_TIMESTAMP)
                WHERE id=? AND status='Queued' AND payment=?''',(chosen_printer['id'],oid,o['payment']))
            if cur.rowcount!=1: db().rollback(); abort(400)
            db().execute("UPDATE printers SET status='busy', updated=CURRENT_TIMESTAMP WHERE id=? AND status='available'",(chosen_printer['id'],))
        else:
            cur=db().execute('''UPDATE orders SET status=?,
                ready_at=CASE WHEN ?='Ready' THEN COALESCE(ready_at,CURRENT_TIMESTAMP) ELSE ready_at END
                WHERE id=? AND status=? AND payment=?''',(next_status,next_status,oid,o['status'],o['payment']))
            if cur.rowcount!=1: db().rollback(); abort(400)
            finished_pid=row_get(o,'printer_id',None)
            if finished_pid is not None and not db().execute("SELECT 1 FROM orders WHERE printer_id=? AND status='Printing' AND id<>? LIMIT 1",(int(finished_pid),oid)).fetchone():
                db().execute("UPDATE printers SET status='available', updated=CURRENT_TIMESTAMP WHERE id=? AND is_active=1 AND status='busy'",(int(finished_pid),))
        log_order_audit(oid,'status_advanced',old_status=o['status'],new_status=next_status,old_payment=o['payment'],new_payment=o['payment'],details=(f'Printer {chosen_printer["name"]}' if chosen_printer else ''))
    elif action=='next' and o['payment_method']=='Cash' and o['cash_accepted'] and o['status'] in STATES[:-2]:
        if o['payment']!='Unpaid': db().rollback(); abort(400)
        chosen_printer=ensure_print_can_start(oid) if o['status']=='Queued' else None
        next_status=STATES[STATES.index(o['status'])+1]
        if next_status=='Printing':
            cur=db().execute('''UPDATE orders SET status='Printing',
                printer_id=?,
                printing_started_at=COALESCE(printing_started_at,CURRENT_TIMESTAMP)
                WHERE id=? AND status='Queued' AND payment=? AND cash_accepted=1''',(chosen_printer['id'],oid,o['payment']))
            if cur.rowcount!=1: db().rollback(); abort(400)
            db().execute("UPDATE printers SET status='busy', updated=CURRENT_TIMESTAMP WHERE id=? AND status='available'",(chosen_printer['id'],))
        else:
            cur=db().execute('''UPDATE orders SET status=?,
                ready_at=CASE WHEN ?='Ready' THEN COALESCE(ready_at,CURRENT_TIMESTAMP) ELSE ready_at END
                WHERE id=? AND status=? AND payment=? AND cash_accepted=1''',(next_status,next_status,oid,o['status'],o['payment']))
            if cur.rowcount!=1: db().rollback(); abort(400)
            finished_pid=row_get(o,'printer_id',None)
            if finished_pid is not None and not db().execute("SELECT 1 FROM orders WHERE printer_id=? AND status='Printing' AND id<>? LIMIT 1",(int(finished_pid),oid)).fetchone():
                db().execute("UPDATE printers SET status='available', updated=CURRENT_TIMESTAMP WHERE id=? AND is_active=1 AND status='busy'",(int(finished_pid),))
        log_order_audit(oid,'status_advanced',old_status=o['status'],new_status=next_status,old_payment=o['payment'],new_payment=o['payment'],details=(f'Printer {chosen_printer["name"]}' if chosen_printer else ''))
    else:
        db().rollback(); abort(400)
    if action=='next':
        next_status=STATES[STATES.index(o['status'])+1]
        if next_status=='Printing':
            notify_student(oid,f'printing-started:{oid}','Printing started',f'Printing has started for order #{oid}.')
        elif next_status=='Ready':
            issued_pin,pin_expires=issue_order_pickup_pin(oid,sid)
            ttl_min=max(1,(pin_expires-int(time.time())+59)//60)
            cash_note=f' Pay ₹{money(o["total_paise"])} in cash at pickup.' if (o['payment_method']=='Cash' and o['payment']=='Unpaid') else ''
            notify_student(oid,f'documents-ready:{oid}','Documents ready',f'Order #{oid} is ready for pickup. Your 6-digit pickup code is {issued_pin} (valid for {ttl_min} min).{cash_note}')
            log_order_audit(oid,'pickup_pin_issued',old_status='Ready',new_status='Ready',old_payment=o['payment'],new_payment=o['payment'],details='6-digit numeric pickup code issued on Ready')
    db().commit()
    if action=='reject-cash':
        purge_order_if_immediate(oid,'Rejected cash order')
    return redirect(url_for('shop'))

def _serve_authorized_pdf(stored_key,download_name):
    store=storage()
    if isinstance(store,LocalPDFStorage):
        path=resolve_private_pdf(stored_key)
        if not path: abort(404)
        response=send_from_directory(UPLOAD.resolve(),path.name,as_attachment=True,download_name=download_name,mimetype='application/pdf')
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Cache-Control']='private, no-store'
        return response
    if not validate_object_key(stored_key): abort(404)
    try:
        signed_url=store.create_signed_download_url(stored_key,download_name=download_name)
    except Exception:
        abort(404)
    response=redirect(signed_url,code=302)
    response.headers['Cache-Control']='private, no-store'
    response.headers['Referrer-Policy']='no-referrer'
    return response

@app.get('/shop/<int:oid>/pdf')
@auth('shop')
def pdf(oid):
    sid=current_shop()['id']
    o=shop_order(oid,sid)
    if not can_download_order_pdf(o): abort(403)
    docs=documents_for([oid]).get(oid,[])
    selected=docs[0] if docs else {'stored':o['stored'],'filename':o['filename']}
    return _serve_authorized_pdf(selected['stored'],selected['filename'])

@app.get('/shop/<int:oid>/documents/<int:document_id>/pdf')
@auth('shop')
def pdf_document(oid,document_id):
    sid=current_shop()['id']
    o=shop_order(oid,sid)
    if not can_download_order_pdf(o): abort(403)
    doc=db().execute('SELECT * FROM order_documents WHERE id=? AND order_id=?',(document_id,oid)).fetchone()
    if not doc: abort(404)
    return _serve_authorized_pdf(doc['stored'],doc['filename'])

def admin_dashboard_context():
    q=(request.args.get('q') or '').strip()
    role_filter=normalize_role(request.args.get('role')) or ''
    status_filter=(request.args.get('status') or '').strip().lower()
    if status_filter not in ('','active','suspended','pending_approval','deleted'):
        status_filter=''
    clauses=[]; params=[]
    if q:
        like=f'%{q}%'
        if q.isdigit():
            clauses.append("(users.id=? OR LOWER(users.name) LIKE LOWER(?) OR LOWER(users.email) LIKE LOWER(?) OR LOWER(COALESCE(users.roll_number,'')) LIKE LOWER(?) OR LOWER(COALESCE(s.name,'')) LIKE LOWER(?))")
            params.extend([int(q),like,like,like,like])
        else:
            clauses.append("(LOWER(users.name) LIKE LOWER(?) OR LOWER(users.email) LIKE LOWER(?) OR LOWER(COALESCE(users.college,'')) LIKE LOWER(?) OR LOWER(COALESCE(users.department,'')) LIKE LOWER(?) OR LOWER(COALESCE(users.roll_number,'')) LIKE LOWER(?) OR LOWER(COALESCE(s.name,'')) LIKE LOWER(?))")
            params.extend([like,like,like,like,like,like])
    if role_filter:
        clauses.append('users.role=?'); params.append(role_filter)
    if status_filter:
        clauses.append('users.status=?'); params.append(status_filter)
    where=('WHERE '+' AND '.join(clauses)) if clauses else ''
    users_list=db().execute(f'''SELECT users.id, users.name, users.email, users.role, users.status, users.created,
        users.approved_by, users.approved_at, users.suspended_reason, users.college, users.department, users.roll_number,
        users.deletion_status, approver.name AS approver_name, s.id AS shop_id, s.name AS shop_name, COALESCE(s.is_active,1) AS shop_active
        FROM users
        LEFT JOIN users approver ON approver.id=users.approved_by
        LEFT JOIN shops s ON s.owner_id=users.id
        {where} ORDER BY users.id DESC''',params).fetchall()
    pending_shops=db().execute("SELECT id,name,email,created FROM users WHERE role='shop' AND status='pending_approval' ORDER BY id ASC").fetchall()
    pending_deletions=db().execute("SELECT id,name,email,college,department,roll_number,deletion_reason,deletion_requested_at FROM users WHERE role='student' AND deletion_status='pending' ORDER BY deletion_requested_at ASC, id ASC").fetchall()
    complaints=db().execute('''SELECT c.*, u.name AS student_name, u.email AS student_email, o.filename AS order_filename, s.name AS shop_name
        FROM complaints c JOIN users u ON u.id=c.user_id LEFT JOIN orders o ON o.id=c.order_id LEFT JOIN shops s ON s.id=c.shop_id
        ORDER BY c.escalated DESC, CASE WHEN c.status IN ('Open','In review') THEN 0 ELSE 1 END, c.id DESC LIMIT 40''').fetchall()
    summary_row=db().execute('''SELECT
        COUNT(*) AS total_users,
        SUM(CASE WHEN role='student' THEN 1 ELSE 0 END) AS students_count,
        SUM(CASE WHEN role='student' AND status='active' THEN 1 ELSE 0 END) AS active_students_count,
        SUM(CASE WHEN role='shop' THEN 1 ELSE 0 END) AS shops_count,
        SUM(CASE WHEN role='shop' AND status='active' THEN 1 ELSE 0 END) AS active_shopkeepers_count,
        SUM(CASE WHEN role='admin' THEN 1 ELSE 0 END) AS admins_count,
        SUM(CASE WHEN role='admin' AND status='active' THEN 1 ELSE 0 END) AS active_admins_count,
        SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS active_count,
        SUM(CASE WHEN status='suspended' THEN 1 ELSE 0 END) AS suspended_count,
        SUM(CASE WHEN role='shop' AND status='pending_approval' THEN 1 ELSE 0 END) AS pending_shops_count
        FROM users''').fetchone()
    shop_stats=db().execute('''SELECT
        COUNT(*) AS registered_shops,
        SUM(CASE WHEN COALESCE(s.is_active,1)=1 AND (s.owner_id IS NULL OR u.status='active') THEN 1 ELSE 0 END) AS active_shops
        FROM shops s LEFT JOIN users u ON u.id=s.owner_id''').fetchone()
    all_orders=db().execute('SELECT orders.*,users.name,users.email FROM orders JOIN users ON users.id=orders.user_id ORDER BY orders.id DESC').fetchall()
    all_docs=documents_for([o['id'] for o in all_orders])
    platform_analytics=compute_shop_analytics(all_orders,all_docs)
    pending_orders=sum(1 for o in all_orders if o['status'] in ('Awaiting payment','Awaiting acceptance','Queued','Printing','Ready'))
    completed_orders=sum(1 for o in all_orders if o['status']=='Collected')
    closed_orders=sum(1 for o in all_orders if o['status'] in ('Cancelled','Rejected'))
    pending_refund_orders=[o for o in all_orders if o['status']=='Cancelled' and order_financials(o)[2]>0]
    pending_refunds_paise=sum(order_financials(o)[2] for o in pending_refund_orders)
    pending_complaints_count=db().execute("SELECT COUNT(*) FROM complaints WHERE status IN ('Open','In review')").fetchone()[0]
    escalated_complaints_count=db().execute("SELECT COUNT(*) FROM complaints WHERE escalated=1 AND status IN ('Open','In review')").fetchone()[0]
    order_row={
        'total_orders':len(all_orders),
        'pending_orders':pending_orders,
        'completed_orders':completed_orders,
        'closed_orders':closed_orders,
        'active_queue':sum(1 for o in all_orders if o['status'] in ('Queued','Printing','Ready')),
        'pending_refunds_count':len(pending_refund_orders),
        'pending_refunds_paise':pending_refunds_paise,
        'pending_complaints_count':pending_complaints_count,
        'escalated_complaints_count':escalated_complaints_count,
    }
    all_shops=db().execute('''SELECT s.*, u.name AS owner_name, u.email AS owner_email, u.status AS owner_status,
        (SELECT COUNT(*) FROM orders o WHERE COALESCE(o.shop_id,1)=s.id) AS order_count,
        (SELECT COALESCE(SUM(CASE WHEN o.payment IN ('Verified','Partially refunded','Refunded') THEN COALESCE(o.payment_amount_paise,o.total_paise)-COALESCE(o.refund_paise,0) ELSE 0 END),0) FROM orders o WHERE COALESCE(o.shop_id,1)=s.id) AS revenue_paise
        FROM shops s LEFT JOIN users u ON u.id=s.owner_id ORDER BY s.id ASC''').fetchall()
    shopkeepers_list=db().execute("SELECT id,name,email,status FROM users WHERE role='shop' AND status<>'deleted' ORDER BY name ASC, id ASC").fetchall()
    all_printers=db().execute('''SELECT p.*, s.name AS shop_name, COALESCE(s.is_active,1) AS shop_active,
        (SELECT COUNT(*) FROM orders o WHERE o.printer_id=p.id AND o.status IN ('Queued','Printing')) AS active_jobs,
        (SELECT COUNT(*) FROM orders o WHERE o.printer_id=p.id) AS total_jobs
        FROM printers p JOIN shops s ON s.id=p.shop_id
        ORDER BY p.shop_id ASC, p.is_active DESC, p.id ASC''').fetchall()
    printer_stats={
        'total':len(all_printers),
        'active':sum(1 for p in all_printers if p['is_active']),
        'available':sum(1 for p in all_printers if p['is_active'] and p['status']=='available'),
        'busy':sum(1 for p in all_printers if p['is_active'] and p['status']=='busy'),
        'offline':sum(1 for p in all_printers if p['is_active'] and p['status']=='offline'),
        'maintenance':sum(1 for p in all_printers if p['is_active'] and p['status']=='maintenance'),
        'deactivated':sum(1 for p in all_printers if not p['is_active']),
    }
    shop_printer_counts={}
    for s in all_shops:
        sid_k=int(s['id'])
        sp=[p for p in all_printers if int(p['shop_id'])==sid_k]
        shop_printer_counts[sid_k]={
            'total':len(sp),
            'active':sum(1 for p in sp if p['is_active']),
            'available':sum(1 for p in sp if p['is_active'] and p['status']=='available'),
            'busy':sum(1 for p in sp if p['is_active'] and p['status']=='busy'),
        }
    audit_logs=db().execute('''SELECT l.*, tu.name AS target_name, tu.email AS target_email, au.name AS actor_name, au.email AS actor_email
        FROM account_audit_logs l
        LEFT JOIN users tu ON tu.id=l.target_user_id
        LEFT JOIN users au ON au.id=l.actor_id
        ORDER BY l.id DESC LIMIT 40''').fetchall()
    return dict(
        users_list=users_list,
        pending_shops=pending_shops,
        pending_deletions=pending_deletions,
        complaints=complaints,
        complaint_statuses=COMPLAINT_STATUSES,
        summary=summary_row,
        shop_stats=shop_stats,
        platform_analytics=platform_analytics,
        order_summary=order_row,
        all_shops=all_shops,
        all_printers=all_printers,
        printer_stats=printer_stats,
        shop_printer_counts=shop_printer_counts,
        shopkeepers_list=shopkeepers_list,
        audit_logs=audit_logs,
        filters={'q':q,'role':role_filter,'status':status_filter},
        has_filters=bool(q or role_filter or status_filter),
    )

@app.get('/admin')
@auth('admin')
def admin_dashboard():
    return render_template('admin.html',**admin_dashboard_context())

@app.get('/admin/platform')
@auth('admin')
def admin_platform():
    ctx=admin_dashboard_context()
    shop_id_raw=(request.args.get('shop_id') or '').strip()
    status_raw=(request.args.get('order_status') or '').strip()
    payment_method_raw=(request.args.get('payment_method') or '').strip()
    payment_raw=(request.args.get('payment') or '').strip()
    oq_raw=(request.args.get('oq') or '').strip()
    esc_only=request.args.get('escalated_only')=='1'
    sq_raw=(request.args.get('sq') or '').strip()
    shop_status_raw=(request.args.get('shop_status') or '').strip().lower()
    shop_cap_raw=(request.args.get('shop_cap') or '').strip().lower()
    shop_assign_raw=(request.args.get('shop_assign') or '').strip().lower()
    shop_caps_map={int(s['id']):shop_capability_summary(s['id']) for s in ctx['all_shops']}
    filtered_shops=[]
    for s in ctx['all_shops']:
        sid_int=int(s['id'])
        caps=shop_caps_map[sid_int]
        is_active_shop=bool(int(s['is_active'] if 'is_active' in s.keys() else 1))
        if sq_raw:
            needle=sq_raw.lower()
            hay=' '.join([str(s['name'] or ''),str(s['location'] or ''),str(s['address'] or ''),str(caps.get('shop_specialty') or '')]).lower()
            if needle not in hay: continue
        if shop_status_raw=='active' and not is_active_shop: continue
        if shop_status_raw=='inactive' and is_active_shop: continue
        if shop_assign_raw=='assigned' and not s['owner_id']: continue
        if shop_assign_raw=='unassigned' and s['owner_id']: continue
        if shop_cap_raw=='color' and not caps['supports_color']: continue
        if shop_cap_raw=='a3' and not caps['supports_a3']: continue
        if shop_cap_raw=='duplex' and not caps['supports_duplex']: continue
        if shop_cap_raw=='binding' and not caps['supports_binding']: continue
        if shop_cap_raw=='cash' and not caps['accepts_cash']: continue
        if shop_cap_raw=='upi_only' and not (caps['accepts_upi'] and not caps['accepts_cash']): continue
        filtered_shops.append(s)
    clauses=[]; params=[]
    if shop_id_raw.isdigit():
        clauses.append('COALESCE(orders.shop_id,?)=?'); params.extend([default_shop_id(),int(shop_id_raw)])
    if status_raw in ('Awaiting payment','Awaiting acceptance','Queued','Printing','Ready','Collected','Cancelled','Rejected'):
        clauses.append('orders.status=?'); params.append(status_raw)
    if payment_method_raw in ('UPI','Cash'):
        clauses.append('orders.payment_method=?'); params.append(payment_method_raw)
    if payment_raw in ('Unpaid','Pending verification','Verified','Partially refunded','Refunded'):
        clauses.append('orders.payment=?'); params.append(payment_raw)
    if oq_raw:
        like=f'%{oq_raw.lower()}%'
        if oq_raw.lstrip('#').isdigit():
            clauses.append("(orders.id=? OR LOWER(users.name) LIKE ? OR LOWER(users.email) LIKE ? OR LOWER(COALESCE(orders.reference,'')) LIKE ?)")
            params.extend([int(oq_raw.lstrip('#')),like,like,like])
        else:
            clauses.append("(LOWER(users.name) LIKE ? OR LOWER(users.email) LIKE ? OR LOWER(COALESCE(orders.reference,'')) LIKE ?)")
            params.extend([like,like,like])
    where=('WHERE '+' AND '.join(clauses)) if clauses else ''
    platform_orders=db().execute(f'''SELECT orders.*, users.name AS student_name, users.email AS student_email, s.name AS shop_name
        FROM orders JOIN users ON users.id=orders.user_id LEFT JOIN shops s ON s.id=COALESCE(orders.shop_id,1)
        {where} ORDER BY orders.id DESC LIMIT 60''',params).fetchall()
    platform_complaints=db().execute('''SELECT c.*, u.name AS student_name, u.email AS student_email, o.filename AS order_filename, s.name AS shop_name
        FROM complaints c JOIN users u ON u.id=c.user_id LEFT JOIN orders o ON o.id=c.order_id LEFT JOIN shops s ON s.id=c.shop_id
        ''' + ('WHERE c.escalated=1 ' if esc_only else '') + '''
        ORDER BY c.escalated DESC, CASE WHEN c.status IN ('Open','In review') THEN 0 ELSE 1 END, c.id DESC LIMIT 60''').fetchall()
    announcements_list=db().execute('SELECT a.*, u.name AS author_name FROM announcements a LEFT JOIN users u ON u.id=a.created_by ORDER BY a.id DESC LIMIT 30').fetchall()
    order_audits=db().execute('''SELECT l.*, u.name AS actor_name, s.name AS shop_name
        FROM order_audit_logs l JOIN orders o ON o.id=l.order_id LEFT JOIN users u ON u.id=l.actor_id LEFT JOIN shops s ON s.id=COALESCE(o.shop_id,1)
        ORDER BY l.id DESC LIMIT 40''').fetchall()
    shop_audits=db().execute('''SELECT l.*, u.name AS actor_name, s.name AS shop_name
        FROM shop_audit_logs l LEFT JOIN users u ON u.id=l.actor_id LEFT JOIN shops s ON s.id=l.shop_id
        ORDER BY l.id DESC LIMIT 30''').fetchall()
    now_ts=int(time.time())
    security_summary={
        'login_fails_recent':db().execute("SELECT COUNT(*) FROM rate_limits WHERE scope='login_fail' AND ts>?",(now_ts-3600,)).fetchone()[0],
        'password_fails_recent':db().execute("SELECT COUNT(*) FROM rate_limits WHERE scope='pw_change' AND ts>?",(now_ts-3600,)).fetchone()[0],
        'pickup_fails_recent':db().execute("SELECT COUNT(*) FROM rate_limits WHERE scope='pickup_fail' AND ts>?",(now_ts-3600,)).fetchone()[0],
        'gateway_anomalies':db().execute("SELECT COUNT(*) FROM order_audit_logs WHERE event_type IN ('gateway_signature_invalid','gateway_validation_failed','duplicate_payment_detected')").fetchone()[0],
    }
    return render_template(
        'admin_platform.html',
        **ctx,
        platform_orders=platform_orders,
        platform_complaints=platform_complaints,
        announcements_list=announcements_list,
        order_audits=order_audits,
        shop_audits=shop_audits,
        security_summary=security_summary,
        order_financials=order_financials,
        filtered_shops=filtered_shops,
        shop_caps_map=shop_caps_map,
        shop_filters={'sq':sq_raw,'shop_status':shop_status_raw,'shop_cap':shop_cap_raw,'shop_assign':shop_assign_raw},
        can_seed_sample_shops=True,
        order_filters={'shop_id':shop_id_raw,'order_status':status_raw,'payment_method':payment_method_raw,'payment':payment_raw,'oq':oq_raw,'escalated_only':esc_only},
    )

@app.post('/admin/users/<int:uid>/reset-password')
@auth('admin')
def admin_reset_user_password(uid):
    if uid==session['uid']: abort(400)
    target=db().execute('SELECT id,name,email,role,status,password_changed_at FROM users WHERE id=?',(uid,)).fetchone()
    if not target: abort(404)
    if target['status']=='deleted': abort(400)
    supplied=request.form.get('new_password','')
    if supplied:
        if not 8<=len(supplied)<=128:
            flash('Recovery password must be 8–128 characters if specified manually.')
            return redirect(url_for('admin_dashboard'))
        temp_pw=supplied
        mode_note='custom recovery password set by admin'
    else:
        temp_pw=secrets.token_urlsafe(12)
        mode_note='one-time recovery password generated by admin'
    now_ms=max(int(time.time()*1000),int(target['password_changed_at'] or 0)+1)
    db().execute('UPDATE users SET password=?, password_changed_at=? WHERE id=?',(generate_password_hash(temp_pw),now_ms,uid))
    log_account_audit(uid,'admin_password_recovery',f'{target["email"]}: {mode_note}')
    db().commit()
    if supplied:
        flash(f'Password reset for {target["email"]}. Active sessions were invalidated.')
    else:
        flash(f'Temporary recovery password for {target["email"]}: {temp_pw} (active sessions invalidated; share securely once).')
    return redirect(url_for('admin_dashboard'))

@app.post('/admin/shops')
@auth('admin')
def admin_create_shop():
    name=clean_profile_text(request.form.get('name',''),120)
    location=clean_profile_text(request.form.get('location',''),200)
    address=clean_profile_text(request.form.get('address',''),300)
    contact_phone=clean_profile_text(request.form.get('contact_phone',''),30)
    contact_email=(request.form.get('contact_email','') or '').strip().lower()
    owner_raw=(request.form.get('owner_id') or '').strip()
    valid_email=(contact_email=='') or (len(contact_email)<=254 and re.fullmatch(r'^[^@\s]+@[^@\s]+\.[^@\s]+$',contact_email) is not None)
    try:
        lat,lng=parse_coordinates(request.form.get('latitude',''),request.form.get('longitude',''))
    except ValueError as exc:
        flash(str(exc))
        return admin_platform(),400
    if not name or location is None or address is None or contact_phone is None or not valid_email:
        flash('Enter a valid shop name and contact details.')
        return admin_platform(),400
    owner_id=None
    if owner_raw:
        if not owner_raw.isdigit(): abort(400)
        owner=db().execute("SELECT id,role,status FROM users WHERE id=? AND role='shop' AND status<>'deleted'",(int(owner_raw),)).fetchone()
        if not owner: abort(400)
        owner_id=owner['id']
    supports_binding='1' if (request.form.get('supports_binding') in ('1','on','true') or 'supports_binding' not in request.form) else '0'
    if 'service_fields_present' in request.form:
        supports_binding='1' if request.form.get('supports_binding') in ('1','on','true') else '0'
        accepts_cash='1' if request.form.get('accepts_cash') in ('1','on','true') else '0'
        accepts_upi='1' if request.form.get('accepts_upi') in ('1','on','true') else '0'
    else:
        accepts_cash='1'; accepts_upi='1'
    specialty=clean_profile_text(request.form.get('shop_specialty',''),160)
    if specialty is None:
        flash('Keep shop specialty tagline within 160 characters.')
        return admin_platform(),400
    if accepts_cash=='0' and accepts_upi=='0':
        flash('Enable at least one payment method (UPI or Cash at Pickup).')
        return admin_platform(),400
    db().execute('BEGIN IMMEDIATE')
    if owner_id is not None:
        db().execute('UPDATE shops SET owner_id=NULL WHERE owner_id=?',(owner_id,))
    cur=db().execute('INSERT INTO shops(owner_id,name,contact_phone,contact_email,location,upi_id,is_active,address,latitude,longitude,qr_code_id) VALUES(?,?,?,?,?,?,1,?,?,?,?)',(owner_id,name,contact_phone,contact_email,location,UPI,address,lat,lng,secrets.token_urlsafe(12)))
    seed_shop_settings(cur.lastrowid)
    for k,v in [('supports_binding',supports_binding),('accepts_cash',accepts_cash),('accepts_upi',accepts_upi),('shop_specialty',specialty)]:
        set_shop_setting(cur.lastrowid,k,v)
    log_shop_audit(cur.lastrowid,'shop_created_by_admin',f'{name}'+(f' (owner #{owner_id})' if owner_id else ''))
    log_account_audit(owner_id,'shop_created',f'Shop #{cur.lastrowid}: {name}')
    db().commit()
    flash(f'Created print shop "{name}" (#{cur.lastrowid}).')
    return redirect(url_for('admin_platform'))

@app.post('/admin/shops/<int:sid>/assign')
@auth('admin')
def admin_assign_shopkeeper(sid):
    shop_row=shop_by_id(sid)
    if not shop_row: abort(404)
    owner_raw=(request.form.get('owner_id') or '').strip()
    owner_id=None
    if owner_raw:
        if not owner_raw.isdigit(): abort(400)
        owner=db().execute("SELECT id,email FROM users WHERE id=? AND role='shop' AND status<>'deleted'",(int(owner_raw),)).fetchone()
        if not owner: abort(400)
        owner_id=owner['id']
    db().execute('BEGIN IMMEDIATE')
    if owner_id is not None:
        db().execute('UPDATE shops SET owner_id=NULL WHERE owner_id=? AND id<>?',(owner_id,sid))
    db().execute('UPDATE shops SET owner_id=? WHERE id=?',(owner_id,sid))
    log_shop_audit(sid,'shop_owner_assigned',f'Assigned shopkeeper #{owner_id}' if owner_id else 'Unassigned shopkeeper')
    log_account_audit(owner_id,'shop_owner_assigned',f'Shop #{sid} ({shop_row["name"]})')
    db().commit()
    flash(f'Updated shopkeeper assignment for "{shop_row["name"]}".')
    return redirect(url_for('admin_platform'))

@app.post('/admin/shops/<int:sid>/toggle')
@auth('admin')
def admin_toggle_shop(sid):
    shop_row=shop_by_id(sid)
    if not shop_row: abort(404)
    new_state=0 if int(shop_row['is_active'] if 'is_active' in shop_row.keys() else 1)==1 else 1
    db().execute('UPDATE shops SET is_active=? WHERE id=?',(new_state,sid))
    log_shop_audit(sid,'shop_activated' if new_state else 'shop_deactivated',shop_row['name'])
    log_account_audit(shop_row['owner_id'],'shop_status_changed',f'Shop #{sid} is_active={new_state}')
    db().commit()
    flash(f'Shop "{shop_row["name"]}" {"activated" if new_state else "deactivated"}. Historical orders preserved.')
    return redirect(url_for('admin_platform'))

@app.post('/admin/shops/<int:sid>/services')
@auth('admin')
def admin_update_shop_services(sid):
    shop_row=shop_by_id(sid)
    if not shop_row: abort(404)
    supports_binding='1' if request.form.get('supports_binding') in ('1','on','true') else '0'
    accepts_cash='1' if request.form.get('accepts_cash') in ('1','on','true') else '0'
    accepts_upi='1' if request.form.get('accepts_upi') in ('1','on','true') else '0'
    specialty=clean_profile_text(request.form.get('shop_specialty',''),160)
    if specialty is None:
        flash('Keep shop specialty tagline within 160 characters.')
        return redirect(url_for('admin_platform'))
    if accepts_cash=='0' and accepts_upi=='0':
        flash('Keep at least one payment method (UPI or Cash at Pickup) enabled.')
        return redirect(url_for('admin_platform'))
    for k,v in [('supports_binding',supports_binding),('accepts_cash',accepts_cash),('accepts_upi',accepts_upi),('shop_specialty',specialty)]:
        set_shop_setting(sid,k,v)
    log_shop_audit(sid,'admin_shop_services_updated',f'binding={supports_binding}, cash={accepts_cash}, upi={accepts_upi}'+(f' | {specialty}' if specialty else ''))
    db().commit()
    flash(f'Updated service capabilities for "{shop_row["name"]}".')
    return redirect(url_for('admin_platform'))

@app.post('/admin/shops/seed-samples')
@auth('admin')
def admin_seed_sample_shops():
    res=seed_campus_shops(allow_in_production=True)
    created=sum(1 for s in res['shops'] if s['created'])
    existing=len(res['shops'])-created
    flash(f'Loaded sample campus shops: {created} created, {existing} already existed.')
    return redirect(url_for('admin_platform'))

@app.post('/admin/announcements')
@auth('admin')
def admin_publish_announcement():
    title=clean_profile_text(request.form.get('title',''),120)
    message=(request.form.get('message') or '').strip()
    audience=(request.form.get('audience') or 'all').strip().lower()
    if title is None or len(title)<3 or not 5<=len(message)<=500 or audience not in ('all','student','shop'):
        flash('Enter an announcement title (3–120 chars), message (5–500 chars), and valid audience.')
        return redirect(url_for('admin_platform'))
    cur=db().execute('INSERT INTO announcements(title,message,audience,is_active,created_by) VALUES(?,?,?,1,?)',(title,message,audience,session['uid']))
    log_account_audit(session['uid'],'announcement_published',f'#{cur.lastrowid} [{audience}] {title}')
    db().commit()
    flash(f'Published announcement "{title}".')
    return redirect(url_for('admin_platform'))

@app.post('/admin/announcements/<int:aid>/toggle')
@auth('admin')
def admin_toggle_announcement(aid):
    row=db().execute('SELECT * FROM announcements WHERE id=?',(aid,)).fetchone()
    if not row: abort(404)
    new_state=0 if row['is_active'] else 1
    db().execute('UPDATE announcements SET is_active=?, updated=CURRENT_TIMESTAMP WHERE id=?',(new_state,aid))
    log_account_audit(session['uid'],'announcement_updated',f'Announcement #{aid} active={new_state}')
    db().commit()
    flash(f'Announcement #{aid} {"activated" if new_state else "archived"}.')
    return redirect(url_for('admin_platform'))

@app.post('/admin/settings')
@auth('admin')
def admin_update_settings():
    allow_reg='1' if request.form.get('allow_student_registration') in ('1','on','true') else '0'
    allow_shop='1' if request.form.get('allow_shopkeeper_applications') in ('1','on','true') else '0'
    support_email=(request.form.get('support_email') or '').strip().lower()
    valid_email=(support_email=='') or (len(support_email)<=254 and re.fullmatch(r'^[^@\s]+@[^@\s]+\.[^@\s]+$',support_email) is not None)
    try:
        max_docs=int(request.form.get('max_upload_documents',''))
        max_mb=int(request.form.get('max_upload_mb',''))
        max_pages=int(request.form.get('max_pdf_pages',''))
        max_ret=int(request.form.get('global_max_pdf_retention_hours',''))
    except (TypeError,ValueError):
        max_docs=max_mb=max_pages=max_ret=-1
    if not valid_email or not 1<=max_docs<=20 or not 1<=max_mb<=20 or not 1<=max_pages<=2000 or not 0<=max_ret<=720:
        flash('Enter valid platform limits (1–20 PDFs, 1–20 MB, 1–2000 pages, 0–720h retention) and optional support email.')
        return redirect(url_for('admin_platform'))
    for name,value in [
        ('allow_student_registration',allow_reg),
        ('allow_shopkeeper_applications',allow_shop),
        ('max_upload_documents',max_docs),
        ('max_upload_mb',max_mb),
        ('max_pdf_pages',max_pages),
        ('global_max_pdf_retention_hours',max_ret),
        ('support_email',support_email),
    ]:
        set_global_setting(name,value)
    log_account_audit(session['uid'],'platform_settings_updated',f'docs={max_docs}, mb={max_mb}, pages={max_pages}, ret_cap={max_ret}h, reg={allow_reg}, shop_app={allow_shop}')
    db().commit()
    flash('Global platform settings updated.')
    return redirect(url_for('admin_platform'))

@app.post('/admin/cleanup-pdfs')
@auth('admin')
def admin_cleanup_pdfs():
    result=cleanup_expired_pdfs()
    log_account_audit(session['uid'],'admin_pdf_cleanup',f"Purged {result['orders_purged']} orders, {result['files_deleted']} files, {result['orphan_files_deleted']} orphans")
    db().commit()
    flash(f"Platform PDF cleanup complete: {result['orders_purged']} order(s) purged, {result['files_deleted']} file(s) deleted.")
    return redirect(url_for('admin_platform'))

@app.get('/admin/export/<report_type>.csv')
@auth('admin')
def admin_export_csv(report_type):
    if report_type not in ('orders','users','audit','complaints'): abort(404)
    output=io.StringIO()
    writer=csv.writer(output)
    if report_type=='orders':
        writer.writerow(['order_id','created','shop_name','student_name','student_email','total_inr','payment_method','payment_status','gross_paid_inr','refunded_inr','net_revenue_inr','order_status','cancel_status'])
        rows=db().execute('SELECT orders.*, users.name AS student_name, users.email AS student_email, s.name AS shop_name FROM orders JOIN users ON users.id=orders.user_id LEFT JOIN shops s ON s.id=COALESCE(orders.shop_id,1) ORDER BY orders.id DESC').fetchall()
        for o in rows:
            gross,refunded,net=order_financials(o)
            writer.writerow([o['id'],csv_safe(o['created']),csv_safe(o['shop_name'] or ''),csv_safe(o['student_name']),csv_safe(o['student_email']),money(o['total_paise']),csv_safe(o['payment_method']),csv_safe(o['payment']),money(gross),money(refunded),money(net),csv_safe(o['status']),csv_safe(o['cancel_status'] or '')])
    elif report_type=='users':
        writer.writerow(['user_id','name','email','role','status','college','department','roll_number','assigned_shop','created'])
        rows=db().execute('SELECT u.id,u.name,u.email,u.role,u.status,u.college,u.department,u.roll_number,u.created,s.name AS shop_name FROM users u LEFT JOIN shops s ON s.owner_id=u.id ORDER BY u.id DESC').fetchall()
        for u in rows:
            writer.writerow([u['id'],csv_safe(u['name']),csv_safe(u['email']),csv_safe(role_label(u['role'])),csv_safe(u['status']),csv_safe(u['college']),csv_safe(u['department']),csv_safe(u['roll_number']),csv_safe(u['shop_name'] or ''),csv_safe(u['created'])])
    elif report_type=='audit':
        writer.writerow(['audit_id','created','actor_role','actor_email','action','target_email','details'])
        rows=db().execute('SELECT l.*, au.email AS actor_email, tu.email AS target_email FROM account_audit_logs l LEFT JOIN users au ON au.id=l.actor_id LEFT JOIN users tu ON tu.id=l.target_user_id ORDER BY l.id DESC LIMIT 500').fetchall()
        for l in rows:
            writer.writerow([l['id'],csv_safe(l['created']),csv_safe(l['actor_role']),csv_safe(l['actor_email'] or ''),csv_safe(l['action']),csv_safe(l['target_email'] or ''),csv_safe(l['details'])])
    else:
        writer.writerow(['complaint_id','created','shop_name','student_email','order_id','category','subject','status','escalated','resolution_note'])
        rows=db().execute('SELECT c.*, u.email AS student_email, s.name AS shop_name FROM complaints c JOIN users u ON u.id=c.user_id LEFT JOIN shops s ON s.id=c.shop_id ORDER BY c.id DESC').fetchall()
        for c in rows:
            writer.writerow([c['id'],csv_safe(c['created']),csv_safe(c['shop_name'] or ''),csv_safe(c['student_email']),c['order_id'] or '',csv_safe(c['category']),csv_safe(c['subject']),csv_safe(c['status']),c['escalated'],csv_safe(c['resolution_note'])])
    log_account_audit(session['uid'],'admin_report_exported',f'{report_type}.csv')
    db().commit()
    response=app.make_response(output.getvalue())
    response.headers['Content-Type']='text/csv; charset=utf-8'
    response.headers['Content-Disposition']=f'attachment; filename="campusprint-{report_type}.csv"'
    response.headers['Cache-Control']='private, no-store'
    response.headers['X-Content-Type-Options']='nosniff'
    return response

def admin_account_context(uid):
    user=db().execute('SELECT id,name,email,role,status,created FROM users WHERE id=?',(uid,)).fetchone()
    active_admins=db().execute("SELECT COUNT(*) FROM users WHERE role='admin' AND status='active'").fetchone()[0]
    my_audits=db().execute('SELECT l.*, tu.email AS target_email FROM account_audit_logs l LEFT JOIN users tu ON tu.id=l.target_user_id WHERE l.actor_id=? ORDER BY l.id DESC LIMIT 25',(uid,)).fetchall()
    return dict(user=user,active_admins=active_admins,my_audits=my_audits)

@app.get('/admin/account')
@auth('admin')
def admin_account():
    return render_template('admin_account.html',**admin_account_context(session['uid']))

@app.post('/admin/account/profile')
@auth('admin')
def admin_update_profile():
    name=request.form.get('name','').strip()
    email=request.form.get('email','').strip().lower()
    valid_name=1<=len(name)<=100 and not any(ord(ch)<32 for ch in name)
    valid_email=len(email)<=254 and re.fullmatch(r'^[^@\s]+@[^@\s]+\.[^@\s]+$',email) is not None
    if not valid_name or not valid_email:
        flash('Enter a valid name (max 100 chars) and email address.')
        return render_template('admin_account.html',**admin_account_context(session['uid'])),400
    try:
        db().execute('UPDATE users SET name=?, email=? WHERE id=?',(name,email,session['uid']))
        log_account_audit(session['uid'],'admin_profile_updated',email)
        db().commit()
        session['name']=name
        flash('Administrator profile updated.')
        return redirect(url_for('admin_account'))
    except DB_INTEGRITY_ERRORS:
        db().rollback()
        flash('Email is already registered to another account.')
        return render_template('admin_account.html',**admin_account_context(session['uid'])),409

@app.post('/admin/account/password')
@auth('admin')
def admin_change_password():
    actor=f"user:{session['uid']}"
    limit=max(1,int(app.config.get('LOGIN_RATE_LIMIT',5)))
    window=max(1,int(app.config.get('LOGIN_RATE_WINDOW',300)))
    if is_rate_limited('pw_change',actor,limit,window):
        return abort_rate_limited(window,'Too many incorrect password attempts. Please wait before trying again.')
    current_password=request.form.get('current_password','')
    new_password=request.form.get('new_password','')
    confirm_password=request.form.get('confirm_password','')
    user_row=db().execute('SELECT password FROM users WHERE id=?',(session['uid'],)).fetchone()
    if len(current_password)>128 or not user_row or not check_password_hash(user_row['password'],current_password):
        record_rate_event('pw_change',actor,window)
        db().commit()
        flash('Current password is incorrect.')
        return render_template('admin_account.html',**admin_account_context(session['uid'])),403
    if not 8<=len(new_password)<=128:
        flash('New password must be between 8 and 128 characters.')
        return render_template('admin_account.html',**admin_account_context(session['uid'])),400
    if new_password!=confirm_password:
        flash('New password and confirmation do not match.')
        return render_template('admin_account.html',**admin_account_context(session['uid'])),400
    now_ms=int(time.time()*1000)
    db().execute('UPDATE users SET password=?, password_changed_at=? WHERE id=?',(generate_password_hash(new_password),now_ms,session['uid']))
    log_account_audit(session['uid'],'password_changed','Administrator updated password')
    db().commit()
    session['csrf']=secrets.token_hex(24)
    session['issued_at']=now_ms
    flash('Administrator password updated successfully.')
    return redirect(url_for('admin_account'))

@app.post('/admin/shopkeepers')
@auth('admin')
def admin_create_shopkeeper():
    name=request.form.get('name','').strip()
    email=request.form.get('email','').strip().lower()
    password=request.form.get('password','')
    if not valid_user_fields(name,email,password):
        flash('Enter a shopkeeper name (max 100 chars), valid email and password of 8–128 characters.')
        return redirect(url_for('admin_dashboard'))
    try:
        cur=db().execute("INSERT INTO users(name,email,password,role,status,created,approved_by,approved_at) VALUES(?,?,?,'shop','active',CURRENT_TIMESTAMP,?,CURRENT_TIMESTAMP)",(name,email,generate_password_hash(password),session['uid']))
        log_account_audit(cur.lastrowid,'shopkeeper_created',f'{email} created active by admin')
        db().commit()
        ensure_shop_for_owner(cur.lastrowid)
        flash(f'Shopkeeper account created for {email}.')
    except DB_INTEGRITY_ERRORS:
        db().rollback()
        existing=db().execute('SELECT id,role,status FROM users WHERE email=?',(email,)).fetchone()
        if existing and existing['role']=='shop' and existing['status']=='pending_approval':
            flash('That shopkeeper email already has a pending request; approve it below.')
        else:
            flash('Email already registered.')
    return redirect(url_for('admin_dashboard'))

@app.post('/admin/users/<int:uid>/approve')
@auth('admin')
def admin_approve_shopkeeper(uid):
    target=db().execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
    if not target: abort(404)
    if target['role']!='shop': abort(400)
    db().execute("UPDATE users SET status='active', approved_by=?, approved_at=CURRENT_TIMESTAMP, suspended_reason='' WHERE id=?",(session['uid'],uid))
    log_account_audit(uid,'shopkeeper_approved',target['email'])
    db().commit()
    ensure_shop_for_owner(uid)
    flash(f'Approved shopkeeper account {target["email"]}.')
    return redirect(url_for('admin_dashboard'))

@app.post('/admin/users/<int:uid>/status')
@auth('admin')
def admin_update_user_status(uid):
    action=(request.form.get('action') or '').strip().lower()
    reason=(request.form.get('reason') or '').strip()[:200]
    if action not in ('suspend','activate'): abort(400)
    target=db().execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
    if not target: abort(404)
    if action=='suspend':
        if uid==session['uid']: abort(400)
        if target['role']=='admin':
            other_admins=db().execute("SELECT COUNT(*) FROM users WHERE role='admin' AND status='active' AND id!=?",(uid,)).fetchone()[0]
            if other_admins<1: abort(400)
        note=reason or 'Suspended by administrator'
        db().execute("UPDATE users SET status='suspended', suspended_reason=? WHERE id=?",(note,uid))
        db().execute('DELETE FROM push_subscriptions WHERE user_id=?',(uid,))
        log_account_audit(uid,'account_suspended',f'{target["email"]}: {note}')
        flash(f'Suspended account {target["email"]}.')
    else:
        if target['role']=='shop' and not target['approved_at']:
            db().execute("UPDATE users SET status='active', suspended_reason='', approved_by=?, approved_at=CURRENT_TIMESTAMP WHERE id=?",(session['uid'],uid))
        else:
            db().execute("UPDATE users SET status='active', suspended_reason='' WHERE id=?",(uid,))
        log_account_audit(uid,'account_activated',target['email'])
        flash(f'Activated account {target["email"]}.')
    db().commit()
    if action!='suspend' and target['role']=='shop':
        ensure_shop_for_owner(uid)
    return redirect(url_for('admin_dashboard'))

@app.post('/admin/users/<int:uid>/deletion')
@auth('admin')
def admin_process_deletion_request(uid):
    decision=(request.form.get('decision') or '').strip().lower()
    note=clean_profile_text(request.form.get('note',''),200)
    if decision not in ('approve','reject') or note is None: abort(400)
    target=db().execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
    if not target: abort(404)
    if target['role']!='student' or target['deletion_status']!='pending': abort(400)
    if decision=='reject':
        msg=note or 'Declined by administrator'
        db().execute("UPDATE users SET deletion_status='rejected', deletion_decided_at=CURRENT_TIMESTAMP, deletion_decision_note=? WHERE id=?",(msg,uid))
        log_account_audit(uid,'account_deletion_rejected',f'{target["email"]}: {msg}')
        db().commit()
        flash(f'Declined deletion request for {target["email"]}.')
        return redirect(url_for('admin_dashboard'))
    active_count=db().execute("SELECT COUNT(*) FROM orders WHERE user_id=? AND (status IN ('Awaiting acceptance','Queued','Printing','Ready') OR (payment_method='Cash' AND cash_accepted=1 AND payment='Unpaid' AND status NOT IN ('Cancelled','Rejected')))",(uid,)).fetchone()[0]
    if active_count>0:
        flash('Cannot delete student account while active or unsettled print orders remain.')
        return render_template('admin.html',**admin_dashboard_context()),400
    student_orders=db().execute('SELECT id FROM orders WHERE user_id=?',(uid,)).fetchall()
    for row in student_orders:
        purge_order_pdfs(row['id'],reason='Student account deleted',actor_id=session['uid'],actor_role='admin')
    anonymized_email=f'deleted-{uid}-{secrets.token_hex(4)}@deleted.campus.local'
    db().execute('DELETE FROM push_subscriptions WHERE user_id=?',(uid,))
    db().execute("UPDATE users SET name='Deleted Student', email=?, password=?, college='', department='', roll_number='', status='deleted', deletion_status='approved', deletion_decided_at=CURRENT_TIMESTAMP, deletion_decision_note=? WHERE id=?",(anonymized_email,generate_password_hash(secrets.token_urlsafe(32)),note or 'Approved and anonymized',uid))
    log_account_audit(uid,'account_deletion_approved',f'Anonymized user #{uid}')
    db().commit()
    flash(f'Approved deletion and anonymized profile for user #{uid}.')
    return redirect(url_for('admin_dashboard'))

@app.get('/manifest.webmanifest')
def manifest_json():
    manifest={
        'id':'/',
        'name':'CampusPrint — Campus Print Hub',
        'short_name':'CampusPrint',
        'description':'Upload PDFs, compare nearby campus print shops, pay via UPI or Cash, and pick up with QR or 6-digit verification.',
        'start_url':'/',
        'scope':'/',
        'display':'standalone',
        'display_override':['standalone','minimal-ui'],
        'orientation':'any',
        'background_color':'#f3f6f3',
        'theme_color':'#087c66',
        'icons':[
            {'src':url_for('static',filename='icons/icon-192.png'),'sizes':'192x192','type':'image/png','purpose':'any'},
            {'src':url_for('static',filename='icons/icon-512.png'),'sizes':'512x512','type':'image/png','purpose':'any'},
            {'src':url_for('static',filename='icons/icon-192-maskable.png'),'sizes':'192x192','type':'image/png','purpose':'maskable'},
            {'src':url_for('static',filename='icons/icon-512-maskable.png'),'sizes':'512x512','type':'image/png','purpose':'maskable'},
        ],
        'shortcuts':[
            {
                'name':'Student Print Desk',
                'short_name':'Print Desk',
                'description':'Upload PDFs and track live print queue status.',
                'url':'/student',
                'icons':[{'src':url_for('static',filename='icons/icon-192.png'),'sizes':'192x192','type':'image/png'}],
            },
            {
                'name':'Notifications',
                'short_name':'Alerts',
                'description':'Check ready-for-pickup alerts and 6-digit pickup codes.',
                'url':'/notifications',
                'icons':[{'src':url_for('static',filename='icons/icon-192.png'),'sizes':'192x192','type':'image/png'}],
            },
            {
                'name':'Verify Pickup Code',
                'short_name':'Pickup Counter',
                'description':'Shopkeeper QR and 6-digit code pickup verification.',
                'url':'/shop/pickup',
                'icons':[{'src':url_for('static',filename='icons/icon-192.png'),'sizes':'192x192','type':'image/png'}],
            },
            {
                'name':'Shop Dashboard',
                'short_name':'Shop Ops',
                'description':'Manage incoming orders, printers, and pickup settlements.',
                'url':'/shop',
                'icons':[{'src':url_for('static',filename='icons/icon-192.png'),'sizes':'192x192','type':'image/png'}],
            },
        ],
    }
    resp=make_response(json.dumps(manifest),200)
    resp.headers['Content-Type']='application/manifest+json; charset=utf-8'
    resp.headers['Cache-Control']='public, max-age=3600'
    return resp

@app.get('/sw.js')
def service_worker():
    resp=send_from_directory(Path(app.static_folder).resolve(),'sw.js',mimetype='application/javascript')
    resp.headers['Content-Type']='application/javascript; charset=utf-8'
    resp.headers['Service-Worker-Allowed']='/'
    resp.headers['Cache-Control']='no-cache, no-store, must-revalidate'
    return resp

@app.get('/offline')
def offline_page():
    resp=make_response(render_template('offline.html'),200)
    resp.headers['Cache-Control']='public, max-age=3600'
    return resp

@app.route('/api/cron/cleanup-pdfs',methods=['GET','POST'])
def cron_cleanup_pdfs():
    expected=(os.getenv('CRON_SECRET') or '').strip()
    if len(expected)<24:
        return {'status':'error','error':'CRON_SECRET not configured.'},503
    auth_header=(request.headers.get('Authorization') or '').strip()
    expected_header=f'Bearer {expected}'
    if not auth_header or not secrets.compare_digest(auth_header,expected_header):
        log_event('cron_unauthorized',path=request.path)
        return {'status':'error','error':'Unauthorized.'},401
    dry=request.args.get('dry_run')=='1'
    result=cleanup_expired_pdfs(dry_run=dry,max_orders=100)
    log_event('cron_cleanup_completed',**result)
    resp=make_response({'status':'ok',**result},200)
    resp.headers['Cache-Control']='no-store'
    return resp

@app.get('/health')
@app.get('/healthz')
def health():
    db_ok=False; storage_ok=False
    try:
        db_ok=db().execute('SELECT 1').fetchone()[0]==1
    except Exception:
        db_ok=False
    try:
        storage_ok=bool(storage().health_check())
    except Exception:
        storage_ok=False
    ok=db_ok and storage_ok
    resp=make_response({'status':'ok' if ok else 'degraded','database':'ok' if db_ok else 'error','storage':'ok' if storage_ok else 'error'},200 if ok else 503)
    resp.headers['Cache-Control']='no-store'
    return resp

def backup_database(destination_path):
    if active_database_backend()!='sqlite':
        raise RuntimeError('PostgreSQL backups must use your managed provider (Neon PITR/snapshots) or pg_dump rather than SQLite file backup.')
    dest=Path(destination_path).expanduser().resolve()
    dest.parent.mkdir(parents=True,exist_ok=True)
    src_path=ROOT/'campus.db'
    if not src_path.is_file():
        raise FileNotFoundError(f'Database file not found at {src_path}')
    src=sqlite3.connect(src_path)
    dst=sqlite3.connect(dest)
    try:
        src.backup(dst)
        check=dst.execute('PRAGMA quick_check').fetchone()
        if not check or check[0]!='ok':
            raise RuntimeError('Backup integrity verification failed.')
    finally:
        dst.close(); src.close()
    return {'status':'ok','destination':str(dest),'bytes':dest.stat().st_size}

def bootstrap_admin(reset_password=False):
    email=(os.getenv('ADMIN_EMAIL') or '').strip().lower()
    password=os.getenv('ADMIN_PASSWORD') or ''
    name=(os.getenv('ADMIN_NAME') or 'CampusPrint Admin').strip() or 'CampusPrint Admin'
    if not email or not password:
        raise ValueError('ADMIN_EMAIL and ADMIN_PASSWORD environment variables are required.')
    if not valid_user_fields(name,email,password):
        raise ValueError('Invalid ADMIN_NAME, ADMIN_EMAIL, or ADMIN_PASSWORD (password must be 8-128 chars).')
    existing=db().execute('SELECT * FROM users WHERE email=?',(email,)).fetchone()
    if existing:
        if existing['role']!='admin':
            raise ValueError(f'Account {email} already exists with non-admin role {existing["role"]}.')
        if reset_password:
            now_ms=max(int(time.time()*1000),int(existing['password_changed_at'] or 0)+1)
            db().execute("UPDATE users SET name=?, password=?, password_changed_at=?, status='active', suspended_reason='' WHERE id=?",(name,generate_password_hash(password),now_ms,existing['id']))
            log_account_audit(existing['id'],'admin_password_reset',email,actor_id=existing['id'],actor_role='cli')
            action='password_updated'
        else:
            db().execute("UPDATE users SET status='active', suspended_reason='' WHERE id=?",(existing['id'],))
            log_account_audit(existing['id'],'admin_bootstrap_verified',email,actor_id=existing['id'],actor_role='cli')
            action='preserved'
        db().commit()
        return {'status':'ok','action':action,'email':email,'role':'admin'}
    cur=db().execute("INSERT INTO users(name,email,password,role,status,created) VALUES(?,?,?,'admin','active',CURRENT_TIMESTAMP)",(name,email,generate_password_hash(password)))
    log_account_audit(cur.lastrowid,'admin_bootstrapped',email,actor_id=cur.lastrowid,actor_role='cli')
    db().commit()
    return {'status':'ok','action':'created','email':email,'role':'admin'}

def setup_demo_accounts():
    if IS_PRODUCTION:
        raise RuntimeError('Demo account setup is disabled in production.')
    specs=[
        ('student',(os.getenv('DEMO_STUDENT_NAME') or 'Demo Student').strip() or 'Demo Student',(os.getenv('DEMO_STUDENT_EMAIL') or 'student.demo@campus.local').strip().lower(),os.getenv('DEMO_STUDENT_PASSWORD') or ''),
        ('shop',(os.getenv('DEMO_SHOP_NAME') or 'Print Shop').strip() or 'Print Shop',(os.getenv('DEMO_SHOP_EMAIL') or os.getenv('SHOP_EMAIL') or 'shop@campus.local').strip().lower(),os.getenv('DEMO_SHOP_PASSWORD') or os.getenv('SHOP_PASSWORD') or ''),
        ('admin',(os.getenv('DEMO_ADMIN_NAME') or os.getenv('ADMIN_NAME') or 'CampusPrint Admin').strip() or 'CampusPrint Admin',(os.getenv('DEMO_ADMIN_EMAIL') or os.getenv('ADMIN_EMAIL') or 'admin@campus.local').strip().lower(),os.getenv('DEMO_ADMIN_PASSWORD') or os.getenv('ADMIN_PASSWORD') or ''),
    ]
    accounts=[]
    for role,name,email,env_pw in specs:
        if not valid_user_fields(name,email,env_pw or 'PlaceholderPass123'):
            raise ValueError(f'Invalid demo account configuration for {role_label(role)}.')
        if env_pw and not (8<=len(env_pw)<=128):
            raise ValueError(f'Environment password for demo {role_label(role)} must be 8-128 characters.')
        existing=db().execute('SELECT * FROM users WHERE email=?',(email,)).fetchone()
        if existing:
            if existing['role']!=role:
                raise ValueError(f'Existing account {email} has role {existing["role"]} instead of {role}.')
            accounts.append({'role':role_label(role),'email':email,'created':False,'status':existing['status'],'password_source':'existing_preserved'})
            continue
        generated_pw='' if env_pw else secrets.token_urlsafe(12)
        password=env_pw or generated_pw
        cur=db().execute("INSERT INTO users(name,email,password,role,status,created) VALUES(?,?,?,?,'active',CURRENT_TIMESTAMP)",(name,email,generate_password_hash(password),role))
        log_account_audit(cur.lastrowid,'demo_account_created',f'{email} ({role_label(role)})',actor_id=cur.lastrowid,actor_role='cli')
        entry={'role':role_label(role),'email':email,'created':True,'status':'active','password_source':'env' if env_pw else 'generated_temporary'}
        if generated_pw:
            entry['temporary_password']=generated_pw
        accounts.append(entry)
    db().commit()
    for acct in accounts:
        if acct['role']=='SHOPKEEPER':
            row=db().execute('SELECT id FROM users WHERE email=?',(acct['email'],)).fetchone()
            if row: ensure_shop_for_owner(row['id'])
    return {'status':'ok','accounts':accounts}

def seed_campus_shops(allow_in_production=False):
    if IS_PRODUCTION and not allow_in_production:
        raise RuntimeError('Sample shop seeding is disabled in production.')
    specs=[
        {
            'email':'library.shop@campus.local','owner_name':'Central Library Express Print',
            'name':'Central Library Express Print','location':'Central Library Ground Floor',
            'address':'Reading Hall Wing A, Campus Road','phone':'9000010101',
            'lat':19.0762,'lng':72.8779,
            'settings':{'shop_open_time':'07:00','shop_close_time':'22:00','bw_page_price_paise':'150','color_page_price_paise':'700','a4_surcharge_paise':'0','a3_multiplier_bps':'200','spiral_binding_price_paise':'2500','duplex_sheet_discount_paise':'0','supports_binding':'1','accepts_cash':'1','accepts_upi':'1','shop_specialty':'Budget B&W & Fast Duplex'},
            'printers':[
                ('Library Duplex Laser A4',1,0,1,0,1,55,10,'available'),
                ('Library Color Desk A4',1,1,1,0,1,24,16,'available'),
            ],
        },
        {
            'email':'engineering.shop@campus.local','owner_name':'Engineering Block Color & A3 Studio',
            'name':'Engineering Block Color & A3 Studio','location':'Engineering Block B',
            'address':'Lab Corridor Room 104, Tech Quad','phone':'9000010102',
            'lat':19.0774,'lng':72.8791,
            'settings':{'shop_open_time':'08:30','shop_close_time':'20:30','bw_page_price_paise':'200','color_page_price_paise':'600','a4_surcharge_paise':'0','a3_multiplier_bps':'200','spiral_binding_price_paise':'3500','duplex_sheet_discount_paise':'0','supports_binding':'1','accepts_cash':'1','accepts_upi':'1','shop_specialty':'HD Color, CAD & A3 Prints'},
            'printers':[
                ('CAD Color Laser A4/A3',1,1,1,1,1,36,28,'available'),
            ],
        },
        {
            'email':'hostel.shop@campus.local','owner_name':'Hostel Gate 24x7 Quick Copy',
            'name':'Hostel Gate 24x7 Quick Copy','location':'North Hostel Main Gate',
            'address':'Kiosk 3, Hostel Avenue','phone':'9000010103',
            'lat':19.0748,'lng':72.8764,
            'settings':{'shop_open_time':'00:00','shop_close_time':'23:59','bw_page_price_paise':'250','color_page_price_paise':'900','a4_surcharge_paise':'0','a3_multiplier_bps':'200','spiral_binding_price_paise':'3000','duplex_sheet_discount_paise':'0','supports_binding':'0','accepts_cash':'0','accepts_upi':'1','shop_specialty':'24/7 Late-Night B&W (UPI Only)'},
            'printers':[
                ('Night Express B&W A4',1,0,1,0,1,42,8,'available'),
            ],
        },
        {
            'email':'canteen.shop@campus.local','owner_name':'Main Canteen Thesis & Binding Hub',
            'name':'Main Canteen Thesis & Binding Hub','location':'Student Center / Main Canteen',
            'address':'Shop 7, Food Court Arcade','phone':'9000010104',
            'lat':19.0755,'lng':72.8788,
            'settings':{'shop_open_time':'08:00','shop_close_time':'21:00','bw_page_price_paise':'180','color_page_price_paise':'800','a4_surcharge_paise':'0','a3_multiplier_bps':'200','spiral_binding_price_paise':'2000','duplex_sheet_discount_paise':'20','supports_binding':'1','accepts_cash':'1','accepts_upi':'1','shop_specialty':'Lowest-Cost Spiral Binding & Bulk Jobs'},
            'printers':[
                ('Bulk Thesis B&W A4',1,0,1,0,1,60,12,'available'),
                ('Color Studio A4/A3',1,1,1,1,1,30,20,'available'),
            ],
        },
        {
            'email':'design.shop@campus.local','owner_name':'Architecture & Design Plotter Lab',
            'name':'Architecture & Design Plotter Lab','location':'Design Studio Block D',
            'address':'Atelier Floor 2, South Campus','phone':'9000010105',
            'lat':19.0781,'lng':72.8770,
            'settings':{'shop_open_time':'09:00','shop_close_time':'19:00','bw_page_price_paise':'300','color_page_price_paise':'550','a4_surcharge_paise':'0','a3_multiplier_bps':'150','spiral_binding_price_paise':'4000','duplex_sheet_discount_paise':'0','supports_binding':'1','accepts_cash':'1','accepts_upi':'1','shop_specialty':'Cheapest Color & A3 Presentation Sheets'},
            'printers':[
                ('Heavy-Stock Plotter A4/A3',1,1,1,1,0,26,22,'available'),
            ],
        },
    ]
    env_pw='' if IS_PRODUCTION else (os.getenv('DEMO_SHOP_PASSWORD') or '').strip()
    in_req=has_request_context() and bool(session.get('uid'))
    actor_role='admin' if (in_req and session.get('role')=='admin') else 'cli'
    results=[]
    for spec in specs:
        existing_shop=db().execute('SELECT id,name FROM shops WHERE contact_email=? OR name=? LIMIT 1',(spec['email'],spec['name'])).fetchone()
        if existing_shop:
            results.append({'shop_id':int(existing_shop['id']),'name':existing_shop['name'],'email':spec['email'],'created':False})
            continue
        owner=db().execute('SELECT id,role FROM users WHERE email=?',(spec['email'],)).fetchone()
        if owner:
            owner_id=int(owner['id'])
        else:
            pw=env_pw if 8<=len(env_pw)<=128 else secrets.token_urlsafe(12)
            cur_u=db().execute("INSERT INTO users(name,email,password,role,status,created) VALUES(?,?,?,'shop','active',CURRENT_TIMESTAMP)",(spec['owner_name'],spec['email'],generate_password_hash(pw)))
            owner_id=cur_u.lastrowid
            audit_actor=session.get('uid') if in_req else owner_id
            log_account_audit(owner_id,'sample_shopkeeper_created',f'{spec["email"]} ({spec["name"]})',actor_id=audit_actor,actor_role=actor_role)
        cur_s=db().execute(
            'INSERT INTO shops(owner_id,name,contact_phone,contact_email,location,upi_id,is_active,address,latitude,longitude,qr_code_id) VALUES(?,?,?,?,?,?,1,?,?,?,?)',
            (owner_id,spec['name'],spec['phone'],spec['email'],spec['location'],UPI,spec['address'],spec['lat'],spec['lng'],secrets.token_urlsafe(12)),
        )
        sid=cur_s.lastrowid
        db().execute('INSERT OR IGNORE INTO shop_settings(shop_id,name,value) SELECT ?,name,value FROM app_settings',(sid,))
        for k,v in spec['settings'].items():
            set_shop_setting(sid,k,v)
        for p_name,s_bw,s_col,s_a4,s_a3,s_dup,bw_ppm,col_ppm,p_status in spec['printers']:
            db().execute(
                'INSERT INTO printers(shop_id,name,supports_bw,supports_color,supports_a4,supports_a3,supports_duplex,bw_ppm,color_ppm,status,status_note,is_active) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)',
                (sid,p_name,s_bw,s_col,s_a4,s_a3,s_dup,bw_ppm,col_ppm,p_status,''),
            )
        audit_actor=session.get('uid') if in_req else owner_id
        log_shop_audit(sid,'sample_shop_seeded',f'{spec["name"]} ({spec["settings"]["shop_specialty"]})',actor_id=audit_actor)
        results.append({'shop_id':int(sid),'name':spec['name'],'email':spec['email'],'created':True})
    db().commit()
    return {'status':'ok','shops':results}

@app.cli.command('cleanup-pdfs')
@click.option('--dry-run',is_flag=True,help='Report eligible PDFs without deleting files.')
def cleanup_pdfs_command(dry_run):
    result=cleanup_expired_pdfs(dry_run=dry_run)
    click.echo(json.dumps(result))

@app.cli.command('backup-db')
@click.argument('destination')
def backup_db_command(destination):
    result=backup_database(destination)
    click.echo(json.dumps(result))

@app.cli.command('bootstrap-admin')
@click.option('--reset-password',is_flag=True,help='Update password if the configured admin email already exists.')
def bootstrap_admin_command(reset_password):
    try:
        click.echo(json.dumps(bootstrap_admin(reset_password=reset_password)))
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

@app.cli.command('setup-demo-accounts')
def setup_demo_accounts_command():
    try:
        click.echo(json.dumps(setup_demo_accounts()))
    except (RuntimeError,ValueError) as exc:
        raise click.ClickException(str(exc)) from exc

@app.cli.command('seed-campus-shops')
@click.option('--allow-production',is_flag=True,help='Allow seeding the 5 campus sample shops in production.')
def seed_campus_shops_command(allow_production):
    try:
        click.echo(json.dumps(seed_campus_shops(allow_in_production=allow_production)))
    except (RuntimeError,ValueError) as exc:
        raise click.ClickException(str(exc)) from exc

@app.cli.command('migrate-db')
def migrate_db_command():
    init()
    click.echo(json.dumps({'status':'ok','database_backend':active_database_backend()}))

@app.cli.command('check-config')
def check_config_command():
    report=validate_production_config()
    click.echo(json.dumps(report))
    if not report['ok'] and report['is_production']:
        sys.exit(1)

if os.getenv('AUTO_RUN_MIGRATIONS', '0' if IS_VERCEL else '1')=='1':
    with app.app_context():
        init()
if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='migrate-db':
        with app.app_context():
            init()
            print(json.dumps({'status':'ok','database_backend':active_database_backend()}))
    elif len(sys.argv)>1 and sys.argv[1]=='check-config':
        report=validate_production_config()
        print(json.dumps(report))
        if not report['ok'] and report['is_production']:
            sys.exit(1)
    elif len(sys.argv)>1 and sys.argv[1]=='cleanup-pdfs':
        dry='--dry-run' in sys.argv[2:]
        with app.app_context():
            print(json.dumps(cleanup_expired_pdfs(dry_run=dry)))
    elif len(sys.argv)>2 and sys.argv[1]=='backup-db':
        with app.app_context():
            print(json.dumps(backup_database(sys.argv[2])))
    elif len(sys.argv)>1 and sys.argv[1]=='bootstrap-admin':
        reset='--reset-password' in sys.argv[2:]
        with app.app_context():
            try:
                print(json.dumps(bootstrap_admin(reset_password=reset)))
            except ValueError as exc:
                print(json.dumps({'status':'error','error':str(exc)}),file=sys.stderr)
                sys.exit(1)
    elif len(sys.argv)>1 and sys.argv[1]=='setup-demo-accounts':
        with app.app_context():
            try:
                print(json.dumps(setup_demo_accounts()))
            except (RuntimeError,ValueError) as exc:
                print(json.dumps({'status':'error','error':str(exc)}),file=sys.stderr)
                sys.exit(1)
    elif len(sys.argv)>1 and sys.argv[1]=='seed-campus-shops':
        allow_prod='--allow-production' in sys.argv[2:]
        with app.app_context():
            try:
                print(json.dumps(seed_campus_shops(allow_in_production=allow_prod)))
            except (RuntimeError,ValueError) as exc:
                print(json.dumps({'status':'error','error':str(exc)}),file=sys.stderr)
                sys.exit(1)
    else:
        app.run(host=os.getenv('HOST','127.0.0.1'),port=int(os.getenv('PORT','5000')))
