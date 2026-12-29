"""Cloud Run staging API. Keep IAM authentication enabled for initial tests."""
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response, Depends
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, ConfigDict

PROJECT = os.environ.get('GOOGLE_CLOUD_PROJECT', 'amup-kg-fee-manager')
DATABASE = os.environ.get('FIRESTORE_DATABASE', '(default)')
# Deliberately separate staging data from any future production collections.
NAMESPACE = 'amup_staging_v1'
COOKIE = '__Host-amup_session'
SESSION_HOURS = 8
REMEMBER_SESSION_HOURS = 7 * 24
app = FastAPI(title='AMUP KG Cloud staging', docs_url=None, redoc_url=None, openapi_url=None)


def utcnow():
    return datetime.now(timezone.utc)


def database():
    from google.cloud import firestore
    return firestore.Client(project=PROJECT, database=DATABASE)


def collection(db, name):
    return db.collection(NAMESPACE).document('school').collection(name)


def normalize_username(value):
    value = value.strip().lower()
    if not re.fullmatch(r'[a-z0-9][a-z0-9_.-]{2,39}', value):
        raise ValueError('Username must have 3–40 letters, numbers, dots, underscores or hyphens.')
    return value


def hash_password(password, salt=None):
    if not 12 <= len(password) <= 128:
        raise ValueError('Use a password of 12–128 characters.')
    salt = salt or secrets.token_hex(16)
    key = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=1, maxmem=64*1024*1024)
    return {'salt': salt, 'password_hash': key.hex()}


def verify_password(password, record):
    try:
        return hmac.compare_digest(hash_password(password, record['salt'])['password_hash'], record['password_hash'])
    except (ValueError, KeyError, TypeError):
        return False


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def public_user(username, user):
    return {k: user.get(k) for k in ('name','role','teacher','officer','division','active')} | {'username': username}


def permitted(user, division):
    return user['role'] == 'super_admin' or (user.get('teacher') is True and user.get('division') == division)


@app.middleware('http')
async def guard(request: Request, call_next):
    # Same-origin requests only; no cross-origin or public browser database access.
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        if request.headers.get('sec-fetch-site') == 'cross-site':
            return JSONResponse({'detail':'Cross-site request rejected'}, 403)
        origin = request.headers.get('origin')
        # The authenticated Cloud Shell preview proxy can rewrite Host.
        # Permit only HTTPS Cloud Shell preview origins with browser same-origin metadata.
        preview = (request.headers.get('sec-fetch-site') == 'same-origin'
                   and bool(re.fullmatch(r'https://[a-zA-Z0-9.-]+\.cloudshell\.dev', origin or '')))
        if origin and origin.rstrip('/') != 'https://' + request.headers.get('host','') and not preview:
            return JSONResponse({'detail':'Origin rejected'}, 403)
        if not request.headers.get('content-type','').startswith('application/json'):
            return JSONResponse({'detail':'JSON required'}, 415)
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Content-Security-Policy'] = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    return response


@app.get('/', response_class=HTMLResponse)
def portal():
    return Path(__file__).with_name('portal.html').read_text(encoding='utf-8')


@app.get('/healthz')
def health():
    return {'status':'ok','stage':'staging','database_connected':False,'note':'Process health only'}


@app.get('/readyz')
def ready():
    # Read-only permission check: no student information returned or created.
    try:
        database().collection(NAMESPACE).document('school').get(timeout=8)
    except Exception:
        raise HTTPException(503, 'Firestore read check failed. Verify runtime identity and database permissions.')
    return {'status':'ok','firestore_read_access':True,'stage':'staging'}


class Login(BaseModel):
    model_config = ConfigDict(extra='forbid')
    username: str = Field(min_length=3,max_length=40)
    password: str = Field(min_length=1,max_length=128)
    remember_me: bool = False


class StaffCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    username: str = Field(min_length=3,max_length=40)
    name: str = Field(min_length=1,max_length=100)
    password: str = Field(min_length=12,max_length=128)
    role: Literal['teacher','officer','super_admin']
    teacher: bool = False
    officer: bool = False
    division: str = Field(default='',max_length=40)


class Empty(BaseModel):
    model_config = ConfigDict(extra='forbid')


def authenticated(request: Request):
    token = request.cookies.get(COOKIE,'')
    if not 30 <= len(token) <= 150:
        raise HTTPException(401,'Sign in required')
    db = database()
    session = collection(db,'sessions').document(token_digest(token)).get().to_dict() or {}
    if not session.get('expires') or session['expires'] <= utcnow():
        raise HTTPException(401,'Session expired')
    username = session['username']
    user = collection(db,'staff').document(username).get().to_dict() or {}
    if not user.get('active') or user.get('session_version',0) != session.get('version'):
        raise HTTPException(401,'Account unavailable')
    return username,user


def super_admin(identity=Depends(authenticated)):
    if identity[1].get('role') != 'super_admin':
        raise HTTPException(403,'Super Admin only')
    return identity


@app.post('/api/login')
def login(data: Login, response: Response):
    from google.cloud import firestore
    try:
        username = normalize_username(data.username)
    except ValueError:
        raise HTTPException(401,'Invalid credentials')
    db = database()
    userref = collection(db,'staff').document(username)
    limitref = collection(db,'login_limits').document(username)
    now = utcnow()
    # Per-account attempt budget is transactional across instances.
    @firestore.transactional
    def reserve(transaction):
        limits = limitref.get(transaction=transaction).to_dict() or {}
        start = limits.get('window_start')
        count = limits.get('count',0) if start and now-start < timedelta(minutes=15) else 0
        if count >= 8:
            return False
        transaction.set(limitref,{'window_start':start if count else now,'count':count+1})
        return True
    if not reserve(db.transaction()):
        raise HTTPException(429,'Too many attempts. Try again later.')
    user = userref.get().to_dict() or {}
    # Dummy hash on unknown usernames to reduce timing differences.
    candidate = user or {'salt':'00'*16,'password_hash':'00'*64}
    valid = verify_password(data.password,candidate)
    if not user.get('active') or not valid:
        raise HTTPException(401,'Invalid credentials')
    token = secrets.token_urlsafe(32)
    session_hours = REMEMBER_SESSION_HOURS if data.remember_me else SESSION_HOURS
    collection(db,'sessions').document(token_digest(token)).create({'username':username,'expires':now+timedelta(hours=session_hours),'version':user.get('session_version',0)})
    response.set_cookie(COOKIE,token,secure=True,httponly=True,samesite='strict',path='/',max_age=session_hours*3600)
    return public_user(username,user)


@app.get('/api/me')
def me(identity=Depends(authenticated)):
    return public_user(*identity)


@app.post('/api/logout')
def logout(data: Empty, request: Request, response: Response):
    token = request.cookies.get(COOKIE,'')
    if 30 <= len(token) <= 150:
        collection(database(),'sessions').document(token_digest(token)).delete()
    response.delete_cookie(COOKIE,path='/',secure=True,httponly=True,samesite='strict')
    return {'ok':True}


@app.get('/api/staff')
def staff_list(identity=Depends(super_admin)):
    return [public_user(s.id,s.to_dict()) for s in collection(database(),'staff').stream()]


@app.post('/api/staff', status_code=201)
def create_staff(data: StaffCreate, identity=Depends(super_admin)):
    from google.api_core.exceptions import AlreadyExists
    try:
        username = normalize_username(data.username)
        credentials = hash_password(data.password)
    except ValueError as exc:
        raise HTTPException(400,str(exc))
    # Do not allow the staging web UI to create another super administrator.
    if data.role == 'super_admin':
        raise HTTPException(403,'Additional Super Admin accounts require authorized operator setup')
    teacher = data.teacher or data.role == 'teacher'
    officer = data.officer or data.role == 'officer'
    division = data.division.strip().upper()
    if teacher and not division:
        raise HTTPException(400,'Class division required')
    name = data.name.strip()
    if not name:
        raise HTTPException(400,'Staff name required')
    record = {'name':name,'role':data.role,'teacher':teacher,'officer':officer,'division':division if teacher else '', 'active':True,'session_version':0,'created_at':utcnow(),'created_by':identity[0]} | credentials
    try:
        collection(database(),'staff').document(username).create(record)
    except AlreadyExists:
        raise HTTPException(409,'Username already exists')
    return public_user(username,record)


from fee_api import install as install_fee_api
install_fee_api(app,database,collection,authenticated)

@app.get('/cloud', response_class=HTMLResponse)
def cloud_screen(request: Request):
    try:
        authenticated(request)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        response = RedirectResponse('/', status_code=303)
        response.headers['Cache-Control'] = 'no-store'
        response.delete_cookie(COOKIE,path='/',secure=True,httponly=True,samesite='strict')
        return response
    return HTMLResponse(Path(__file__).with_name('cloud.html').read_text(encoding='utf-8'),headers={'Cache-Control':'no-store'})
