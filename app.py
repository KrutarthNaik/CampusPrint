import io, os, re, sqlite3, secrets, uuid, time, hashlib, base64
from decimal import Decimal, InvalidOperation
from pathlib import Path
from functools import wraps
from urllib.parse import urlencode
from flask import Flask, request, render_template, redirect, url_for, session, flash, abort, send_from_directory, g
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from pypdf import PdfReader

app = Flask(__name__)
app.config.update(SECRET_KEY=os.getenv('SECRET_KEY') or secrets.token_hex(32), MAX_CONTENT_LENGTH=20*1024*1024, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax')
MAX_DOCUMENTS=10
MAX_PDF_BYTES=20*1024*1024
MAX_PDF_PAGES=500
MAX_INSTRUCTIONS_LENGTH=500
BW_PAGE_PRICE_PAISE=200
COLOR_PAGE_PRICE_PAISE=800
A3_PRICE_MULTIPLIER=2
SPIRAL_BINDING_PRICE_PAISE=3000
ROOT=Path(app.instance_path); ROOT.mkdir(exist_ok=True)
UPLOAD=ROOT/'uploads'; UPLOAD.mkdir(exist_ok=True)
UPI=os.getenv('SHOP_UPI_ID','')
STATES=['Queued','Printing','Ready','Collected']

def db():
    if 'db' not in g:
        g.db=sqlite3.connect(ROOT/'campus.db'); g.db.row_factory=sqlite3.Row
        g.db.execute('PRAGMA foreign_keys=ON')
    return g.db

@app.teardown_appcontext
def close(_):
    if 'db' in g: g.db.close()

def init():
    db().executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT NOT NULL,email TEXT UNIQUE NOT NULL,password TEXT NOT NULL,role TEXT NOT NULL DEFAULT 'student');
    CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id),filename TEXT NOT NULL,stored TEXT NOT NULL,pages INTEGER NOT NULL,copies INTEGER NOT NULL,mode TEXT NOT NULL,binding TEXT NOT NULL,total INTEGER NOT NULL,payment TEXT NOT NULL DEFAULT 'Unpaid',reference TEXT UNIQUE,status TEXT NOT NULL DEFAULT 'Awaiting payment',created TEXT DEFAULT CURRENT_TIMESTAMP);''')
    columns={row['name'] for row in db().execute('PRAGMA table_info(orders)')}
    for name, definition in [('paper_size', "TEXT NOT NULL DEFAULT 'A4'"), ('sidedness', "TEXT NOT NULL DEFAULT 'single'"), ('instructions', "TEXT NOT NULL DEFAULT ''"), ('selected_pages', 'INTEGER NOT NULL DEFAULT 0'), ('total_paise', 'INTEGER NOT NULL DEFAULT 0'), ('payment_method', "TEXT NOT NULL DEFAULT 'UPI'"), ('cash_accepted', 'INTEGER NOT NULL DEFAULT 0'), ('payment_verified_at', 'TEXT'), ('payment_amount_paise', 'INTEGER'), ('payment_verified_by', 'INTEGER REFERENCES users(id)'), ('cash_received_paise', 'INTEGER'), ('cash_change_paise', 'INTEGER')]:
        if name not in columns: db().execute(f'ALTER TABLE orders ADD COLUMN {name} {definition}')
    for name, definition in [('pickup_token_hash','TEXT'), ('pickup_token_expires_at','INTEGER'), ('pickup_token_issued_at','INTEGER'), ('collected_at','TEXT'), ('collected_by','INTEGER REFERENCES users(id)')]:
        if name not in columns: db().execute(f'ALTER TABLE orders ADD COLUMN {name} {definition}')
    db().execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_pickup_token ON orders(pickup_token_hash) WHERE pickup_token_hash IS NOT NULL')
    db().execute('UPDATE orders SET selected_pages=pages WHERE selected_pages=0')
    db().execute('UPDATE orders SET total_paise=total*100 WHERE total_paise=0')
    db().execute('''CREATE TABLE IF NOT EXISTS order_documents(
        id INTEGER PRIMARY KEY,order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        filename TEXT NOT NULL,stored TEXT NOT NULL,pages INTEGER NOT NULL,selected_pages INTEGER NOT NULL,
        page_range TEXT NOT NULL DEFAULT '')''')
    db().execute('CREATE TABLE IF NOT EXISTS app_settings(name TEXT PRIMARY KEY,value TEXT NOT NULL)')
    db().execute("INSERT OR IGNORE INTO app_settings(name,value) VALUES('pending_cash_order_limit','3')")
    db().execute('''CREATE TABLE IF NOT EXISTS print_queue(
        id INTEGER PRIMARY KEY AUTOINCREMENT,order_id INTEGER NOT NULL UNIQUE REFERENCES orders(id),
        priority INTEGER NOT NULL DEFAULT 0,available_at INTEGER NOT NULL DEFAULT 0,created TEXT DEFAULT CURRENT_TIMESTAMP)''')
    db().execute('''CREATE TABLE IF NOT EXISTS queue_priority_audit(
        id INTEGER PRIMARY KEY,order_id INTEGER NOT NULL REFERENCES orders(id),shopkeeper_id INTEGER NOT NULL REFERENCES users(id),
        old_priority INTEGER NOT NULL,new_priority INTEGER NOT NULL,reason TEXT NOT NULL,created TEXT DEFAULT CURRENT_TIMESTAMP)''')
    db().execute('''CREATE TABLE IF NOT EXISTS notifications(
        id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,event_key TEXT NOT NULL,
        title TEXT NOT NULL,message TEXT NOT NULL,created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,read_at TEXT,
        UNIQUE(user_id,event_key))''')
    db().execute('CREATE INDEX IF NOT EXISTS idx_notifications_user_id ON notifications(user_id,id)')
    db().execute('CREATE INDEX IF NOT EXISTS idx_notifications_unread ON notifications(user_id,read_at)')
    for name,value in [('printer_bw_ppm','30'),('printer_color_ppm','12'),('binding_minutes','10'),('printer_paused_until','0')]:
        db().execute('INSERT OR IGNORE INTO app_settings(name,value) VALUES(?,?)',(name,value))
    db().execute('''INSERT OR IGNORE INTO print_queue(order_id)
        SELECT id FROM orders WHERE status IN ('Queued','Printing')
        AND (payment='Verified' OR (payment_method='Cash' AND cash_accepted=1)) ORDER BY id''')
    password=os.getenv('SHOP_PASSWORD')
    if password:
        db().execute('INSERT OR IGNORE INTO users(name,email,password,role) VALUES(?,?,?,?)',('Print Shop',os.getenv('SHOP_EMAIL','shop@campus.local').lower(),generate_password_hash(password),'shop'))
    db().commit()

@app.before_request
def protect():
    if request.method=='POST' and (not session.get('csrf') or not secrets.compare_digest(session['csrf'],request.form.get('csrf',''))): abort(400)

@app.context_processor
def context():
    if 'csrf' not in session: session['csrf']=secrets.token_hex(24)
    return dict(csrf=session['csrf'], states=STATES, money=money)

def auth(role):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*a,**kw):
            if not session.get('uid'): return redirect(url_for('login'))
            if session.get('role')!=role: abort(403)
            return fn(*a,**kw)
        return wrapped
    return decorate

@app.route('/')
def home():
    if session.get('uid'): return redirect(url_for('shop' if session['role']=='shop' else 'student'))
    return render_template('auth.html',register=False)

@app.route('/register',methods=['GET','POST'])
def register():
    if request.method=='POST':
        name=request.form.get('name','').strip(); email=request.form.get('email','').strip().lower(); password=request.form.get('password','')
        if not name or '@' not in email or len(password)<8: flash('Enter a name, valid email and password of at least 8 characters.')
        else:
            try:
                db().execute('INSERT INTO users(name,email,password) VALUES(?,?,?)',(name,email,generate_password_hash(password))); db().commit()
                flash('Account created. Sign in.'); return redirect(url_for('login'))
            except sqlite3.IntegrityError: flash('Email already registered.')
    return render_template('auth.html',register=True)

@app.route('/login',methods=['GET','POST'])
def login():
    if request.method=='POST':
        u=db().execute('SELECT * FROM users WHERE email=?',(request.form.get('email','').strip().lower(),)).fetchone()
        if u and check_password_hash(u['password'],request.form.get('password','')):
            session.clear(); session.update(uid=u['id'],role=u['role'],name=u['name']); return redirect(url_for('home'))
        flash('Invalid credentials.')
    return render_template('auth.html',register=False)

@app.post('/logout')
def logout():
    session.clear(); return redirect(url_for('home'))

def price_breakdown(pages,copies,mode,binding,paper_size='A4'):
    page_rate=BW_PAGE_PRICE_PAISE if mode=='bw' else COLOR_PAGE_PRICE_PAISE
    page_charge=pages*copies*page_rate*(A3_PRICE_MULTIPLIER if paper_size=='A3' else 1)
    binding_charge=SPIRAL_BINDING_PRICE_PAISE*copies if binding=='spiral' else 0
    return page_charge,binding_charge

def price(pages,copies,mode,binding,paper_size='A4'):
    return sum(price_breakdown(pages,copies,mode,binding,paper_size))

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

def setting(name,default=None):
    row=db().execute('SELECT value FROM app_settings WHERE name=?',(name,)).fetchone()
    return row['value'] if row else default

def money(paise):
    return f'{paise//100}.{paise%100:02d}'

def queue_config():
    defaults={'printer_bw_ppm':30,'printer_color_ppm':12,'binding_minutes':10,'printer_paused_until':0}
    config={}
    for name,default in defaults.items():
        try: config[name]=int(setting(name,str(default)))
        except (TypeError,ValueError): config[name]=default
    config['printer_bw_ppm']=min(120,max(1,config['printer_bw_ppm']))
    config['printer_color_ppm']=min(120,max(1,config['printer_color_ppm']))
    config['binding_minutes']=min(240,max(0,config['binding_minutes']))
    config['printer_paused_until']=max(0,config['printer_paused_until'])
    return config

def calculate_queue_estimates(rows,config,now=None):
    now=int(time.time() if now is None else now)
    rows=sorted(rows,key=lambda row:(0 if row['status']=='Printing' else 1,-int(row['priority']),int(row['queue_id'])))
    printer_ready=max(now,int(config['printer_paused_until']))
    estimates={}
    for position,row in enumerate(rows,1):
        start=max(printer_ready,now,int(row['available_at']))
        speed=config['printer_color_ppm'] if row['mode']=='color' else config['printer_bw_ppm']
        pages=int(row['selected_pages'] or row['pages'])*int(row['copies'])
        print_seconds=(pages*60+speed-1)//speed
        binding_seconds=config['binding_minutes']*60 if row['binding']=='spiral' else 0
        finish=start+print_seconds+binding_seconds
        estimates[int(row['order_id'])]={'position':position,'priority':int(row['priority']),'status':row['status'],'wait_minutes':(max(0,start-now)+59)//60,'pickup_epoch':finish,'completion_minutes':(finish-now+59)//60}
        printer_ready=finish
    return estimates

def queue_snapshot(user_id=None,now=None):
    now=int(time.time() if now is None else now)
    rows=db().execute('''SELECT q.id AS queue_id,q.order_id,q.priority,q.available_at,o.user_id,o.status,o.pages,o.selected_pages,o.copies,o.mode,o.binding
        FROM print_queue q JOIN orders o ON o.id=q.order_id WHERE o.status IN ('Queued','Printing')
        ORDER BY q.priority DESC,q.id''').fetchall()
    config=queue_config()
    estimates=calculate_queue_estimates(rows,config,now)
    paused_until=config['printer_paused_until']
    if paused_until>now:
        availability={'state':'Temporarily unavailable','until':paused_until}
    elif rows:
        availability={'state':'Open · queue active','until':None}
    else:
        availability={'state':'Open · accepting orders','until':None}
    if user_id is not None:
        own=db().execute('SELECT id,status FROM orders WHERE user_id=?',(user_id,)).fetchall()
        estimates={int(row['id']):estimates[int(row['id'])] for row in own if int(row['id']) in estimates}
        for row in own:
            if row['status']=='Ready': estimates[int(row['id'])]={'position':None,'priority':0,'status':'Ready','wait_minutes':0,'pickup_epoch':now,'completion_minutes':0,'ready':True}
        statuses={int(row['id']):row['status'] for row in own}
    else:
        statuses={int(row['id']):row['status'] for row in db().execute('SELECT id,status FROM orders').fetchall()}
    return availability,estimates,statuses

def ensure_print_can_start(oid,now=None):
    now=int(time.time() if now is None else now)
    config=queue_config()
    first=db().execute("SELECT q.order_id,q.available_at FROM print_queue q JOIN orders o ON o.id=q.order_id WHERE o.status='Queued' ORDER BY q.priority DESC,q.id LIMIT 1").fetchone()
    if not first or int(first['order_id'])!=oid: abort(400)
    entry=first
    if not entry or config['printer_paused_until']>now or int(entry['available_at'])>now: abort(400)
    if db().execute("SELECT 1 FROM orders WHERE status='Printing' AND id<>? LIMIT 1",(oid,)).fetchone(): abort(400)

def notify_student(oid,event_key,title,message):
    row=db().execute('SELECT user_id FROM orders WHERE id=?',(oid,)).fetchone()
    if row:
        db().execute('INSERT OR IGNORE INTO notifications(user_id,order_id,event_key,title,message) VALUES(?,?,?,?,?)',
                     (row['user_id'],oid,event_key,title,message))

def selected_page_count(page_range,pages):
    page_range=page_range.strip()
    if not page_range or page_range.lower()=='all': return pages, ''
    selected=set(); canonical=[]
    for part in page_range.split(','):
        match=re.fullmatch(r'\s*(\d+)\s*(?:-\s*(\d+)\s*)?',part)
        if not match: raise ValueError('Enter page ranges like 1-3,5 or leave blank for all pages.')
        first=int(match.group(1)); last=int(match.group(2) or first)
        if first<1 or last<first or last>pages: raise ValueError(f'Page ranges must be between 1 and {pages}.')
        span=set(range(first,last+1))
        if selected.intersection(span): raise ValueError('Page ranges cannot repeat pages.')
        selected.update(span); canonical.append(str(first) if first==last else f'{first}-{last}')
    return len(selected), ','.join(canonical)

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

def validate_documents(files,ranges):
    files=[f for f in files if f and f.filename]
    if not files: raise ValueError('Choose at least one PDF document.')
    if len(files)>MAX_DOCUMENTS: raise ValueError(f'Choose no more than {MAX_DOCUMENTS} PDF documents per order.')
    if ranges and len(ranges)!=len(files): raise ValueError('A page range is required for each document.')
    documents=[]
    for index,f in enumerate(files):
        original=Path(f.filename).name
        if not original.lower().endswith('.pdf'): raise ValueError('Every document must be a PDF file.')
        filename=secure_filename(original) or 'document.pdf'
        if not filename.lower().endswith('.pdf'): filename='document.pdf'
        data=f.read(MAX_PDF_BYTES+1)
        if not data or len(data)>MAX_PDF_BYTES: raise ValueError('Each PDF must be smaller than 20 MB.')
        try:
            reader=PdfReader(io.BytesIO(data))
            if reader.is_encrypted: raise ValueError('Encrypted PDFs are not supported.')
            pages=len(reader.pages)
        except Exception as exc:
            if isinstance(exc,ValueError) and str(exc).startswith(('Encrypted','Page ranges')): raise
            raise ValueError('Could not read a PDF. Check that each file is a valid, unencrypted PDF.') from exc
        if not 1<=pages<=MAX_PDF_PAGES: raise ValueError(f'Each PDF must contain 1–{MAX_PDF_PAGES} pages.')
        chosen,normalized=selected_page_count(ranges[index] if ranges else '',pages)
        documents.append({'filename':filename,'data':data,'pages':pages,'selected_pages':chosen,'page_range':normalized})
    return documents

def quote_order(form,files,ranges):
    options=order_options(form); documents=validate_documents(files,ranges)
    selected=sum(doc['selected_pages'] for doc in documents)
    page_charge,binding_charge=price_breakdown(selected,options['copies'],options['mode'],options['binding'],options['paper_size'])
    total_paise=page_charge+binding_charge
    return options,documents,selected,page_charge,binding_charge,total_paise

def documents_for(order_ids):
    if not order_ids: return {}
    placeholders=','.join('?' for _ in order_ids)
    rows=db().execute(f'SELECT * FROM order_documents WHERE order_id IN ({placeholders}) ORDER BY id',order_ids).fetchall()
    result={oid:[] for oid in order_ids}
    for row in rows: result[row['order_id']].append(row)
    return result

@app.route('/student')
@auth('student')
def student():
    return render_student()

def render_student(pickup_data=None):
    orders=db().execute('SELECT * FROM orders WHERE user_id=? ORDER BY id DESC',(session['uid'],)).fetchall()
    order_documents=documents_for([o['id'] for o in orders])
    availability,estimates,statuses=queue_snapshot(session['uid'])
    return render_template('student.html',orders=orders,order_documents=order_documents,paper_saved=completed_paper_savings(orders,order_documents),availability=availability,queue_estimates=estimates,statuses=statuses,pickup_data=pickup_data or {})

@app.get('/queue/status')
def queue_status():
    if not session.get('uid'): return redirect(url_for('login'))
    if session.get('role') not in ('student','shop'): abort(403)
    availability,estimates,statuses=queue_snapshot(session['uid'] if session['role']=='student' else None)
    if session['role']=='student':
        payments={int(row['id']):{'method':row['payment_method'],'status':row['payment']} for row in db().execute('SELECT id,payment_method,payment FROM orders WHERE user_id=?',(session['uid'],)).fetchall()}
    else:
        payments={int(row['id']):{'method':row['payment_method'],'status':row['payment']} for row in db().execute('SELECT id,payment_method,payment FROM orders').fetchall()}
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
        rows=db().execute('SELECT id,order_id,title,message,created,read_at FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 50',(session['uid'],)).fetchall()
        rows=list(reversed(rows))
    else:
        rows=db().execute('SELECT id,order_id,title,message,created,read_at FROM notifications WHERE user_id=? AND id>? ORDER BY id LIMIT 100',(session['uid'],after_id)).fetchall()
    unread=db().execute('SELECT COUNT(*) FROM notifications WHERE user_id=? AND read_at IS NULL',(session['uid'],)).fetchone()[0]
    return {'unread_count':unread,'latest_id':int(rows[-1]['id']) if rows else (after_id or 0),
            'notifications':[dict(row) for row in rows]}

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

@app.post('/orders/quote')
@auth('student')
def order_quote():
    try:
        _,documents,selected,page_charge,binding_charge,total_paise=quote_order(request.form,request.files.getlist('pdfs') or request.files.getlist('pdf'),request.form.getlist('page_ranges'))
        options=order_options(request.form)
        paper=paper_requirements(documents,options['copies'])
        return {'documents':[{'filename':d['filename'],'pages':d['pages'],'selected_pages':d['selected_pages'],'page_range':d['page_range']} for d in documents],
                'selected_pages':selected,'copies':options['copies'],'mode':options['mode'],'paper_size':options['paper_size'],
                'sidedness':options['sidedness'],'binding':options['binding'],'page_charge_paise':page_charge,
                'binding_charge_paise':binding_charge,'total_paise':total_paise,'total':total_paise//100,
                **paper,'recommend_double_sided':paper['sheets_saved']>0 and options['binding']!='spiral' and options['sidedness']!='double'},200
    except ValueError as exc: return {'error':str(exc)},400

@app.post('/orders')
@auth('student')
def create_order():
    created=[]
    try:
        options,documents,selected,_,_,total_paise=quote_order(request.form,request.files.getlist('pdfs') or request.files.getlist('pdf'),request.form.getlist('page_ranges'))
        total=total_paise//100
        stored_documents=[]
        for doc in documents:
            stored=uuid.uuid4().hex+'.pdf'; path=UPLOAD/stored; path.write_bytes(doc['data']); created.append(path)
            stored_documents.append((doc,stored))
        db().execute('BEGIN IMMEDIATE')
        if options['payment_method']=='Cash':
            try: pending_limit=int(setting('pending_cash_order_limit','3'))
            except (TypeError,ValueError): pending_limit=3
            pending=db().execute("SELECT COUNT(*) FROM orders WHERE user_id=? AND payment_method='Cash' AND payment='Unpaid' AND status NOT IN ('Rejected','Cancelled','Collected')",(session['uid'],)).fetchone()[0]
            if pending>=pending_limit: raise ValueError('You have reached the limit for pending Cash at Pickup orders.')
        total_pages=sum(doc['pages'] for doc in documents)
        display_name=documents[0]['filename'] if len(documents)==1 else f"{documents[0]['filename']} + {len(documents)-1} more"
        initial_status='Awaiting acceptance' if options['payment_method']=='Cash' else 'Awaiting payment'
        cur=db().execute('''INSERT INTO orders(user_id,filename,stored,pages,copies,mode,binding,total,paper_size,sidedness,instructions,selected_pages,total_paise,payment_method,status)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(session['uid'],display_name,stored_documents[0][1],total_pages,options['copies'],options['mode'],options['binding'],total,options['paper_size'],options['sidedness'],options['instructions'],selected,total_paise,options['payment_method'],initial_status))
        for doc,stored in stored_documents:
            db().execute('INSERT INTO order_documents(order_id,filename,stored,pages,selected_pages,page_range) VALUES(?,?,?,?,?,?)',
                (cur.lastrowid,doc['filename'],stored,doc['pages'],doc['selected_pages'],doc['page_range']))
        db().commit()
    except ValueError as exc:
        db().rollback()
        for path in created: path.unlink(missing_ok=True)
        flash(str(exc)); return redirect(url_for('student'))
    except Exception:
        db().rollback()
        for path in created: path.unlink(missing_ok=True)
        flash('Could not save the order. Please try again.'); return redirect(url_for('student'))
    return redirect(url_for('payment',oid=cur.lastrowid))

def order(oid):
    o=db().execute('SELECT * FROM orders WHERE id=?',(oid,)).fetchone()
    if not o: abort(404)
    return o

@app.route('/orders/<int:oid>/payment',methods=['GET','POST'])
@auth('student')
def payment(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    documents=documents_for([oid]).get(oid,[])
    if request.method=='POST' and o['payment_method']=='UPI' and o['payment']=='Unpaid' and o['status']=='Awaiting payment':
        ref=request.form.get('reference','').strip()
        if not 6<=len(ref)<=80: flash('Enter a valid transaction reference.')
        else:
            try:
                cur=db().execute("UPDATE orders SET payment='Pending verification',reference=? WHERE id=? AND payment='Unpaid' AND payment_method='UPI' AND status='Awaiting payment'",(ref,oid))
                if cur.rowcount!=1: db().rollback(); abort(400)
                db().commit(); return redirect(url_for('student'))
            except sqlite3.IntegrityError: db().rollback(); flash('Reference already used.')
    link='upi://pay?'+urlencode(dict(pa=UPI,pn='CampusPrint',am=money(o['total_paise']),cu='INR',tn=f'Order {oid}')) if UPI and o['payment_method']=='UPI' else None
    return render_template('payment.html',o=o,documents=documents,link=link)

@app.post('/orders/<int:oid>/cancel')
@auth('student')
def cancel_order(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(404)
    cur=db().execute("UPDATE orders SET status='Cancelled',reference=NULL WHERE id=? AND user_id=? AND payment='Unpaid' AND status IN ('Awaiting payment','Awaiting acceptance','Queued')",(oid,session['uid']))
    if cur.rowcount!=1: abort(400)
    notify_student(oid,f'order-cancelled:{oid}','Order cancelled',f'Order #{oid} was cancelled.')
    db().commit(); return redirect(url_for('student'))

@app.get('/orders/<int:oid>/receipt')
@auth('student')
def receipt(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    if o['payment']!='Verified' or not o['payment_verified_at']: abort(403)
    verifier=db().execute('SELECT name FROM users WHERE id=?',(o['payment_verified_by'],)).fetchone() if o['payment_verified_by'] else None
    collector=db().execute('SELECT name FROM users WHERE id=?',(o['collected_by'],)).fetchone() if o['collected_by'] else None
    response=app.make_response(render_template('receipt.html',o=o,amount=money(o['payment_amount_paise'] or o['total_paise']),verifier=verifier['name'] if verifier else 'Shopkeeper',collector=collector['name'] if collector else None))
    if request.args.get('download')=='1':
        response.headers['Content-Disposition']=f'attachment; filename="CampusPrint-receipt-{oid}.html"'
    return response

@app.get('/shop')
@auth('shop')
def shop():
    orders=db().execute('SELECT orders.*,users.name FROM orders JOIN users ON users.id=orders.user_id ORDER BY orders.id').fetchall()
    order_documents=documents_for([o['id'] for o in orders])
    cash_outstanding=db().execute("SELECT COALESCE(SUM(total_paise),0) FROM orders WHERE payment_method='Cash' AND cash_accepted=1 AND payment='Unpaid'").fetchone()[0]
    try: pending_cash_limit=int(setting('pending_cash_order_limit','3'))
    except (TypeError,ValueError): pending_cash_limit=3
    availability,estimates,statuses=queue_snapshot()
    config=queue_config()
    downtime_minutes=max(0,(config['printer_paused_until']-int(time.time())+59)//60)
    audits=db().execute('''SELECT a.*,u.name AS shopkeeper FROM queue_priority_audit a JOIN users u ON u.id=a.shopkeeper_id ORDER BY a.id DESC LIMIT 20''').fetchall()
    return render_template('shop.html',orders=orders,order_documents=order_documents,paper_saved=completed_paper_savings(orders,order_documents),revenue=sum(o['total'] for o in orders if o['payment']=='Verified'),cash_outstanding=cash_outstanding,pending_cash_limit=pending_cash_limit,money=money,queue_estimates=estimates,statuses=statuses,availability=availability,queue_config=config,downtime_minutes=downtime_minutes,audits=audits)

def pickup_eligible(o):
    return o['status']=='Ready' and (o['payment']=='Verified' and (o['payment_method']=='UPI' or o['payment_method']=='Cash' and o['cash_received_paise'] is not None))

def pickup_digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()

@app.post('/orders/<int:oid>/pickup-token')
@auth('student')
def regenerate_pickup_token(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    if not pickup_eligible(o): abort(400)
    token=secrets.token_urlsafe(32); now=int(time.time()); expires=now+900
    cur=db().execute("UPDATE orders SET pickup_token_hash=?,pickup_token_issued_at=?,pickup_token_expires_at=? WHERE id=? AND user_id=? AND status='Ready' AND payment='Verified' AND ((payment_method='UPI') OR (payment_method='Cash' AND cash_received_paise IS NOT NULL))",(pickup_digest(token),now,expires,oid,session['uid']))
    if cur.rowcount!=1: db().rollback(); abort(400)
    db().commit()
    return render_student({oid:{'code':token,'qr':pickup_qr_data(token),'expires':expires}})

def pickup_qr_data(token):
    import qrcode
    from qrcode.image.svg import SvgPathImage
    qr=qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,box_size=6,border=4)
    qr.add_data(token); qr.make(fit=True); image=qr.make_image(image_factory=SvgPathImage)
    output=io.BytesIO(); image.save(output)
    return 'data:image/svg+xml;base64,'+base64.b64encode(output.getvalue()).decode('ascii')

@app.get('/shop/pickup')
@auth('shop')
def pickup_page():
    return render_template('pickup.html',review=None)

@app.post('/shop/pickup/lookup')
@auth('shop')
def pickup_lookup():
    token=request.form.get('code','').strip()
    if not 20<=len(token)<=100: abort(400)
    o=db().execute('SELECT orders.*,users.name AS student_name FROM orders JOIN users ON users.id=orders.user_id WHERE pickup_token_hash=?',(pickup_digest(token),)).fetchone()
    if not o or not o['pickup_token_expires_at'] or o['pickup_token_expires_at']<=int(time.time()) or not pickup_eligible(o): abort(400,description='Invalid, expired, already used, or not yet payable pickup code.')
    return render_template('pickup.html',review=o,code=token)

@app.post('/shop/pickup/confirm')
@auth('shop')
def pickup_confirm():
    token=request.form.get('code','').strip()
    if not 20<=len(token)<=100: abort(400)
    db().execute('BEGIN IMMEDIATE')
    o=db().execute('SELECT orders.*,users.name AS student_name FROM orders JOIN users ON users.id=orders.user_id WHERE pickup_token_hash=?',(pickup_digest(token),)).fetchone()
    if not o or not o['pickup_token_expires_at'] or o['pickup_token_expires_at']<=int(time.time()) or not pickup_eligible(o):
        db().rollback(); abort(400,description='Invalid, expired, already used, or not yet payable pickup code.')
    cur=db().execute("UPDATE orders SET status='Collected',pickup_token_hash=NULL,pickup_token_expires_at=NULL,collected_at=CURRENT_TIMESTAMP,collected_by=? WHERE id=? AND pickup_token_hash=? AND status='Ready' AND payment='Verified' AND ((payment_method='UPI') OR (payment_method='Cash' AND cash_received_paise IS NOT NULL))",(session['uid'],o['id'],pickup_digest(token)))
    if cur.rowcount!=1: db().rollback(); abort(400)
    notify_student(o['id'],f'order-collected:{o["id"]}','Order collected',f'Order #{o["id"]} was collected.')
    db().commit()
    final=order(o['id']); verifier=db().execute('SELECT name FROM users WHERE id=?',(final['payment_verified_by'],)).fetchone() if final['payment_verified_by'] else None
    collector=db().execute('SELECT name FROM users WHERE id=?',(session['uid'],)).fetchone()['name']
    return render_template('receipt.html',o=final,amount=money(final['payment_amount_paise'] or final['total_paise']),verifier=verifier['name'] if verifier else 'Shopkeeper',collector=collector,pickup_confirmed=True)

@app.post('/shop/settings/cash-limit')
@auth('shop')
def configure_cash_limit():
    try: limit=int(request.form.get('pending_cash_limit',''))
    except (TypeError,ValueError): limit=-1
    if not 0<=limit<=50:
        flash('Set the pending cash order limit between 0 and 50.')
    else:
        db().execute("INSERT INTO app_settings(name,value) VALUES('pending_cash_order_limit',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",(str(limit),)); db().commit()
        flash('Pending cash order limit updated.')
    return redirect(url_for('shop'))

@app.post('/shop/queue-settings')
@auth('shop')
def configure_queue():
    try:
        bw=int(request.form.get('printer_bw_ppm',''))
        color=int(request.form.get('printer_color_ppm',''))
        binding=int(request.form.get('binding_minutes',''))
        downtime=int(request.form.get('downtime_minutes',''))
    except (TypeError,ValueError): bw=color=binding=downtime=-1
    if not 1<=bw<=120 or not 1<=color<=120 or not 0<=binding<=240 or not 0<=downtime<=10080:
        flash('Use speeds from 1–120 pages/min, binding from 0–240 minutes, and downtime from 0–10080 minutes.')
    else:
        paused_until=int(time.time())+downtime*60 if downtime else 0
        for name,value in [('printer_bw_ppm',bw),('printer_color_ppm',color),('binding_minutes',binding),('printer_paused_until',paused_until)]:
            db().execute('INSERT INTO app_settings(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value',(name,str(value)))
        db().commit(); flash('Queue settings updated.')
    return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/priority')
@auth('shop')
def adjust_priority(oid):
    order(oid)
    try: priority=int(request.form.get('priority',''))
    except (TypeError,ValueError): priority=99
    reason=request.form.get('reason','').strip()
    if not -10<=priority<=10 or not 8<=len(reason)<=250: abort(400)
    db().execute('BEGIN IMMEDIATE')
    row=db().execute("SELECT q.priority FROM print_queue q JOIN orders o ON o.id=q.order_id WHERE q.order_id=? AND o.status='Queued'",(oid,)).fetchone()
    if not row: db().rollback(); abort(400)
    old_priority=row['priority']
    cur=db().execute('UPDATE print_queue SET priority=? WHERE order_id=?',(priority,oid))
    if cur.rowcount!=1: db().rollback(); abort(400)
    db().execute('INSERT INTO queue_priority_audit(order_id,shopkeeper_id,old_priority,new_priority,reason) VALUES(?,?,?,?,?)',(oid,session['uid'],old_priority,priority,reason))
    db().commit(); return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/delay')
@auth('shop')
def delay_order(oid):
    order(oid)
    try: delay=int(request.form.get('delay_minutes',''))
    except (TypeError,ValueError): delay=-1
    if not 0<=delay<=10080: abort(400)
    entry=db().execute('SELECT available_at FROM print_queue WHERE order_id=?',(oid,)).fetchone()
    if not entry: abort(400)
    available_at=int(time.time())+delay*60 if delay else 0
    cur=db().execute("UPDATE print_queue SET available_at=? WHERE order_id=? AND EXISTS (SELECT 1 FROM orders WHERE id=? AND status='Queued')",(available_at,oid,oid))
    if cur.rowcount!=1: db().rollback(); abort(400)
    if delay and int(entry['available_at'])!=available_at:
        notify_student(oid,f'order-delayed:{oid}:{available_at}','Order delayed',f'Order #{oid} has been delayed; its pickup estimate will be recalculated.')
    db().commit(); return redirect(url_for('shop'))

@app.post('/shop/<int:oid>/<action>')
@auth('shop')
def update(oid,action):
    o=order(oid)
    if action=='verify' and o['payment_method']=='UPI' and o['payment']=='Pending verification':
        cur=db().execute("UPDATE orders SET payment='Verified',status='Queued',payment_verified_at=CURRENT_TIMESTAMP,payment_amount_paise=total_paise,payment_verified_by=? WHERE id=? AND payment='Pending verification' AND payment_method='UPI'",(session['uid'],oid))
        db().execute('INSERT OR IGNORE INTO print_queue(order_id) VALUES(?)',(oid,))
        notify_student(oid,f'payment-verified:{oid}','Payment verified',f'Payment for order #{oid} has been confirmed.')
        notify_student(oid,f'order-accepted:{oid}','Order accepted',f'Order #{oid} has been accepted and added to the print queue.')
    elif action=='reject' and o['payment_method']=='UPI' and o['payment']=='Pending verification':
        cur=db().execute("UPDATE orders SET payment='Unpaid',reference=NULL WHERE id=? AND payment='Pending verification' AND payment_method='UPI'",(oid,))
        notify_student(oid,f'payment-rejected:{oid}:{o["reference"] or "unknown"}','Payment not verified',f'Payment for order #{oid} could not be verified. You can submit a corrected reference.')
    elif action=='accept-cash' and o['payment_method']=='Cash' and o['payment']=='Unpaid' and o['status']=='Awaiting acceptance':
        cur=db().execute("UPDATE orders SET cash_accepted=1,status='Queued' WHERE id=? AND payment='Unpaid' AND payment_method='Cash' AND status='Awaiting acceptance'",(oid,))
        db().execute('INSERT OR IGNORE INTO print_queue(order_id) VALUES(?)',(oid,))
        notify_student(oid,f'order-accepted:{oid}','Order accepted',f'Cash at Pickup order #{oid} has been accepted and added to the print queue.')
    elif action=='reject-cash' and o['payment_method']=='Cash' and o['payment']=='Unpaid' and o['status']=='Awaiting acceptance':
        cur=db().execute("UPDATE orders SET status='Rejected' WHERE id=? AND payment='Unpaid' AND payment_method='Cash' AND status='Awaiting acceptance'",(oid,))
        notify_student(oid,f'order-rejected:{oid}','Order rejected',f'Cash at Pickup order #{oid} was rejected by the shop.')
    elif action=='settle-cash' and o['payment_method']=='Cash' and o['payment']=='Unpaid' and o['cash_accepted'] and o['status']=='Ready':
        try:
            tendered=Decimal(request.form.get('cash_received','').strip())
            if not tendered.is_finite() or tendered<0 or tendered.as_tuple().exponent < -2: raise InvalidOperation
            if tendered>Decimal('92233720368547758.07'): raise InvalidOperation
            received_paise=int(tendered*100)
        except (InvalidOperation,ValueError,AttributeError): abort(400)
        if received_paise<o['total_paise']:
            flash(f"Insufficient cash. Amount due: ₹{money(o['total_paise'])}."); return redirect(url_for('shop'))
        cur=db().execute("UPDATE orders SET payment='Verified',payment_verified_at=CURRENT_TIMESTAMP,payment_amount_paise=total_paise,payment_verified_by=?,cash_received_paise=?,cash_change_paise=? WHERE id=? AND payment='Unpaid' AND payment_method='Cash' AND cash_accepted=1 AND status='Ready' AND cash_received_paise IS NULL",(session['uid'],received_paise,received_paise-o['total_paise'],oid))
        if cur.rowcount!=1: db().rollback(); abort(400)
        notify_student(oid,f'cash-payment-confirmed:{oid}','Cash payment confirmed',f'Cash payment for order #{oid} has been confirmed.')
        flash(f"Cash payment confirmed. Change due: ₹{money(received_paise-o['total_paise'])}.")
    elif action=='next' and o['payment_method']=='UPI' and o['payment']=='Verified' and o['status'] in STATES[:-2]:
        if o['status']=='Queued': ensure_print_can_start(oid)
        cur=db().execute('UPDATE orders SET status=? WHERE id=? AND status=? AND payment=\'Verified\'',(STATES[STATES.index(o['status'])+1],oid,o['status']))
    elif action=='next' and o['payment_method']=='Cash' and o['cash_accepted'] and o['status'] in STATES[:-2]:
        if o['payment']!='Unpaid': abort(400)
        if o['status']=='Queued': ensure_print_can_start(oid)
        cur=db().execute("UPDATE orders SET status=? WHERE id=? AND status=? AND payment=? AND cash_accepted=1",(STATES[STATES.index(o['status'])+1],oid,o['status'],o['payment']))
    else: abort(400)
    if cur.rowcount!=1: db().rollback(); abort(400)
    if action=='next':
        next_status=STATES[STATES.index(o['status'])+1]
        if next_status=='Printing': notify_student(oid,f'printing-started:{oid}','Printing started',f'Printing has started for order #{oid}.')
        elif next_status=='Ready': notify_student(oid,f'documents-ready:{oid}','Documents ready',f'Order #{oid} is ready for pickup.')
    db().commit(); return redirect(url_for('shop'))

@app.get('/shop/<int:oid>/pdf')
@auth('shop')
def pdf(oid):
    o=order(oid)
    if not (o['payment']=='Verified' or (o['payment_method']=='Cash' and o['cash_accepted'] and o['status'] in STATES)): abort(403)
    docs=documents_for([oid]).get(oid,[])
    selected=docs[0] if docs else {'stored':o['stored'],'filename':o['filename']}
    return send_from_directory(UPLOAD,selected['stored'],as_attachment=True,download_name=selected['filename'],mimetype='application/pdf')

@app.get('/shop/<int:oid>/documents/<int:document_id>/pdf')
@auth('shop')
def pdf_document(oid,document_id):
    o=order(oid)
    if not (o['payment']=='Verified' or (o['payment_method']=='Cash' and o['cash_accepted'] and o['status'] in STATES)): abort(403)
    doc=db().execute('SELECT * FROM order_documents WHERE id=? AND order_id=?',(document_id,oid)).fetchone()
    if not doc: abort(404)
    return send_from_directory(UPLOAD,doc['stored'],as_attachment=True,download_name=doc['filename'],mimetype='application/pdf')

with app.app_context(): init()
if __name__=='__main__': app.run()
