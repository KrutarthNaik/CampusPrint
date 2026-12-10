import io, os, re, sqlite3, secrets, uuid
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
    db().execute('UPDATE orders SET selected_pages=pages WHERE selected_pages=0')
    db().execute('UPDATE orders SET total_paise=total*100 WHERE total_paise=0')
    db().execute('''CREATE TABLE IF NOT EXISTS order_documents(
        id INTEGER PRIMARY KEY,order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        filename TEXT NOT NULL,stored TEXT NOT NULL,pages INTEGER NOT NULL,selected_pages INTEGER NOT NULL,
        page_range TEXT NOT NULL DEFAULT '')''')
    db().execute('CREATE TABLE IF NOT EXISTS app_settings(name TEXT PRIMARY KEY,value TEXT NOT NULL)')
    db().execute("INSERT OR IGNORE INTO app_settings(name,value) VALUES('pending_cash_order_limit','3')")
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

def setting(name,default=None):
    row=db().execute('SELECT value FROM app_settings WHERE name=?',(name,)).fetchone()
    return row['value'] if row else default

def money(paise):
    return f'{paise//100}.{paise%100:02d}'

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
    orders=db().execute('SELECT * FROM orders WHERE user_id=? ORDER BY id DESC',(session['uid'],)).fetchall()
    return render_template('student.html',orders=orders,order_documents=documents_for([o['id'] for o in orders]))

@app.post('/orders/quote')
@auth('student')
def order_quote():
    try:
        _,documents,selected,page_charge,binding_charge,total_paise=quote_order(request.form,request.files.getlist('pdfs') or request.files.getlist('pdf'),request.form.getlist('page_ranges'))
        options=order_options(request.form)
        return {'documents':[{'filename':d['filename'],'pages':d['pages'],'selected_pages':d['selected_pages'],'page_range':d['page_range']} for d in documents],
                'selected_pages':selected,'copies':options['copies'],'mode':options['mode'],'paper_size':options['paper_size'],
                'sidedness':options['sidedness'],'binding':options['binding'],'page_charge_paise':page_charge,
                'binding_charge_paise':binding_charge,'total_paise':total_paise,'total':total_paise//100},200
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
            pending=db().execute("SELECT COUNT(*) FROM orders WHERE user_id=? AND payment_method='Cash' AND payment='Unpaid' AND status NOT IN ('Rejected','Collected')",(session['uid'],)).fetchone()[0]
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

@app.get('/orders/<int:oid>/receipt')
@auth('student')
def receipt(oid):
    o=order(oid)
    if o['user_id']!=session['uid']: abort(403)
    if o['payment']!='Verified' or not o['payment_verified_at']: abort(403)
    verifier=db().execute('SELECT name FROM users WHERE id=?',(o['payment_verified_by'],)).fetchone() if o['payment_verified_by'] else None
    response=app.make_response(render_template('receipt.html',o=o,amount=money(o['payment_amount_paise'] or o['total_paise']),verifier=verifier['name'] if verifier else 'Shopkeeper'))
    if request.args.get('download')=='1':
        response.headers['Content-Disposition']=f'attachment; filename="CampusPrint-receipt-{oid}.html"'
    return response

@app.get('/shop')
@auth('shop')
def shop():
    orders=db().execute('SELECT orders.*,users.name FROM orders JOIN users ON users.id=orders.user_id ORDER BY orders.id').fetchall()
    cash_outstanding=db().execute("SELECT COALESCE(SUM(total_paise),0) FROM orders WHERE payment_method='Cash' AND cash_accepted=1 AND payment='Unpaid'").fetchone()[0]
    try: pending_cash_limit=int(setting('pending_cash_order_limit','3'))
    except (TypeError,ValueError): pending_cash_limit=3
    return render_template('shop.html',orders=orders,order_documents=documents_for([o['id'] for o in orders]),revenue=sum(o['total'] for o in orders if o['payment']=='Verified'),cash_outstanding=cash_outstanding,pending_cash_limit=pending_cash_limit,money=money)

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

@app.post('/shop/<int:oid>/<action>')
@auth('shop')
def update(oid,action):
    o=order(oid)
    if action=='verify' and o['payment_method']=='UPI' and o['payment']=='Pending verification':
        cur=db().execute("UPDATE orders SET payment='Verified',status='Queued',payment_verified_at=CURRENT_TIMESTAMP,payment_amount_paise=total_paise,payment_verified_by=? WHERE id=? AND payment='Pending verification' AND payment_method='UPI'",(session['uid'],oid))
    elif action=='reject' and o['payment_method']=='UPI' and o['payment']=='Pending verification': cur=db().execute("UPDATE orders SET payment='Unpaid',reference=NULL WHERE id=? AND payment='Pending verification' AND payment_method='UPI'",(oid,))
    elif action=='accept-cash' and o['payment_method']=='Cash' and o['payment']=='Unpaid' and o['status']=='Awaiting acceptance':
        cur=db().execute("UPDATE orders SET cash_accepted=1,status='Queued' WHERE id=? AND payment='Unpaid' AND payment_method='Cash' AND status='Awaiting acceptance'",(oid,))
    elif action=='reject-cash' and o['payment_method']=='Cash' and o['payment']=='Unpaid' and o['status']=='Awaiting acceptance':
        cur=db().execute("UPDATE orders SET status='Rejected' WHERE id=? AND payment='Unpaid' AND payment_method='Cash' AND status='Awaiting acceptance'",(oid,))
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
        flash(f"Cash payment confirmed. Change due: ₹{money(received_paise-o['total_paise'])}.")
    elif action=='next' and o['payment_method']=='UPI' and o['payment']=='Verified' and o['status'] in STATES[:-1]:
        cur=db().execute('UPDATE orders SET status=? WHERE id=? AND status=? AND payment=\'Verified\'',(STATES[STATES.index(o['status'])+1],oid,o['status']))
    elif action=='next' and o['payment_method']=='Cash' and o['cash_accepted'] and o['status'] in STATES[:-1]:
        if o['status']=='Ready' and o['payment']!='Verified': abort(400)
        if o['status']!='Ready' and o['payment']!='Unpaid': abort(400)
        cur=db().execute("UPDATE orders SET status=? WHERE id=? AND status=? AND payment=? AND cash_accepted=1",(STATES[STATES.index(o['status'])+1],oid,o['status'],o['payment']))
    else: abort(400)
    if cur.rowcount!=1: db().rollback(); abort(400)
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
