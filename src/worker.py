from flask import Flask, Response, jsonify, request
from pyodide.ffi import run_sync
from workers import wsgi, fetch as worker_fetch, env as worker_env
from datetime import datetime, timedelta, timezone
import hashlib, hmac, secrets, uuid, json, io, zipfile, re
import xml.etree.ElementTree as ET

app=Flask(__name__)
def env(): return request.environ['workers.env']
def now(): return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00','Z')
def uid(): return str(uuid.uuid4())
def q(sql,*args): return run_sync(env().DB.prepare(sql).bind(*args).run())
def first(sql,*args): return run_sync(env().DB.prepare(sql).bind(*args).first())
def py(v):
    try: return v.to_py()
    except Exception: return v
def val(r,key,default=None):
    if r is None:return default
    try:return py(getattr(r,key))
    except Exception:
        try:return py(r[key])
        except Exception:return default
def rows(sql,*args):
    r=q(sql,*args); x=py(r.results)
    return [dict(py(i)) for i in x]
def body(): return request.get_json(silent=True) or {}
# Portable salted password KDF for Cloudflare Python Workers/Pyodide.
# hashlib.pbkdf2_hmac is not available in the deployed runtime, so use a
# deliberately repeated SHA-256 construction with a per-password random salt.
# The stored format is versioned so the KDF can be upgraded later.
_PASSWORD_ROUNDS=120000
def _portable_kdf(password,salt,rounds=_PASSWORD_ROUNDS):
    pwd=password.encode('utf-8'); salt_bytes=bytes.fromhex(salt)
    digest=hashlib.sha256(salt_bytes+b'\x00'+pwd).digest()
    for i in range(1,rounds):
        digest=hashlib.sha256(digest+salt_bytes+pwd+i.to_bytes(4,'big')).digest()
    return digest.hex()
def hash_password(p,salt=None):
    salt=salt or secrets.token_hex(16)
    return f'jworks_sha256_v1${_PASSWORD_ROUNDS}${salt}${_portable_kdf(p,salt,_PASSWORD_ROUNDS)}'
def verify_password(p,stored):
    try:
        scheme,n,salt,digest=stored.split('$',3)
        if scheme!='jworks_sha256_v1': return False
        got=_portable_kdf(p,salt,int(n))
        return hmac.compare_digest(got,digest)
    except Exception:return False
def current_user():
    sid=request.cookies.get('jworks_session');
    if not sid:return None
    if sid.startswith(_REYLEX_SID_PREFIX):
        cid=_reylex_session_company(sid)
        if not cid or not _reylex_binding():return None
        pinned=first("""SELECT u.id,u.username,s.csrf,s.expires_at,m.company_id,m.role,c.name AS company_name,
            c.login_code,c.logo_data_url,c.report_footer,c.status AS company_status,c.inactivity_minutes
            FROM sessions s JOIN users u ON u.id=s.user_id
            JOIN company_memberships m ON m.user_id=u.id AND m.company_id=?
            JOIN companies c ON c.id=m.company_id WHERE s.id=? AND s.expires_at>? AND """+_REYLEX_MEMBERSHIP,
            cid,sid,now())
        if not pinned:
            q('DELETE FROM sessions WHERE id=?',sid)
        return pinned
    r=first("SELECT u.id,u.username,s.csrf,s.expires_at,m.company_id,m.role,c.name AS company_name,c.login_code,c.logo_data_url,c.report_footer,c.status AS company_status,c.inactivity_minutes FROM sessions s JOIN users u ON u.id=s.user_id LEFT JOIN company_memberships m ON m.user_id=u.id AND m.status='active' LEFT JOIN companies c ON c.id=m.company_id WHERE s.id=? ORDER BY CASE m.role WHEN 'platform_owner' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END LIMIT 1",sid)
    if not r:return None
    if str(val(r,'expires_at',''))<now(): q('DELETE FROM sessions WHERE id=?',sid); return None
    return r
def require_user(csrf=False):
    u=current_user()
    if not u:return None,(jsonify(error='Authentication required'),401)
    if csrf and request.headers.get('X-CSRF-Token','')!=str(val(u,'csrf','')):return None,(jsonify(error='Security token expired. Refresh and try again.'),403)
    return u,None
def session_response(u,sid,csrf):
    m=first("SELECT m.company_id,m.role,c.name AS company_name,c.login_code,c.logo_data_url,c.report_footer FROM company_memberships m JOIN companies c ON c.id=m.company_id WHERE m.user_id=? AND m.status='active' ORDER BY CASE m.role WHEN 'platform_owner' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END LIMIT 1",str(getattr(u,'id','')))
    r=jsonify(authenticated=True,username=str(u.username),csrf=csrf,company_id=str(val(m,'company_id','')),company_name=str(val(m,'company_name','')),company_code=str(val(m,'login_code','')),role=str(val(m,'role','user')),company_logo=str(val(m,'logo_data_url','')),report_footer=str(val(m,'report_footer','Generated with JWorks')))
    r.set_cookie('jworks_session',sid,max_age=604800,httponly=True,secure=True,samesite='Lax',path='/')
    return r

def create_session(user_id,username):
    sid=secrets.token_urlsafe(32); csrf=secrets.token_urlsafe(24); exp=(datetime.now(timezone.utc)+timedelta(days=7)).replace(microsecond=0).isoformat().replace('+00:00','Z')
    q('INSERT INTO sessions(id,user_id,csrf,expires_at,created_at) VALUES(?,?,?,?,?)',sid,user_id,csrf,exp,now())
    class U: pass
    u=U();u.username=username;u.id=user_id
    return session_response(u,sid,csrf)

@app.get('/api/health')
def health():
    try: ok=bool(first('SELECT 1 AS ok'))
    except Exception as e:return jsonify(ok=False,database=False,error=str(e)),503
    return jsonify(ok=True,app='JWorks',version='12.2.0',database=ok,storage=False)
@app.get('/api/setup-needed')
def setup_needed():
    try:r=first('SELECT COUNT(*) AS n FROM users');return jsonify(needed=(first('SELECT id FROM users LIMIT 1') is None))
    except Exception:return jsonify(needed=True,error='D1 migrations are not complete'),503
@app.get('/api/session')
def session_status():
    u=current_user()
    return jsonify(authenticated=bool(u),username=(str(val(u,'username','')) if u else None),csrf=(str(val(u,'csrf','')) if u else None),company_id=(str(val(u,'company_id','')) if u else None),company_name=(str(val(u,'company_name','')) if u else None),company_code=(str(val(u,'login_code','')) if u else None),role=(str(val(u,'role','')) if u else None),company_logo=(str(val(u,'logo_data_url','')) if u else None),report_footer=(str(val(u,'report_footer','Generated with JWorks')) if u else None),inactivity_minutes=(int(val(u,'inactivity_minutes',10) or 10) if u else 10))
@app.post('/api/setup')
def setup():
    # First-run administrator creation. Keep each stage explicit so Cloudflare/D1
    # failures return a useful JSON error instead of an opaque HTTP 500.
    try:
        if first('SELECT id FROM users LIMIT 1') is not None:
            return jsonify(error='Administrator already exists'),409
    except Exception as e:
        return jsonify(error='Could not check administrator state',stage='check-users',detail=str(e)),500

    d=body(); username=str(d.get('username','')).strip(); password=str(d.get('password',''))
    if len(username)<3:return jsonify(error='Username must be at least 3 characters'),400
    if not password:return jsonify(error='Password is required'),400

    try:
        password_hash=hash_password(password)
    except Exception as e:
        return jsonify(error='Could not securely hash the password',stage='password-hash',detail=str(e)),500

    i=uid()
    try:
        q('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',i,username,password_hash,now())
        q("INSERT OR IGNORE INTO companies(id,login_code,name,status,plan,seat_limit,report_footer,created_at) VALUES(?,?,?,?,?,?,?,?)",'jworks-owner-company','JWORKS-OWNER','My JWorks Workspace','active','owner',999,'Generated with JWorks',now())
        q("INSERT INTO company_memberships(company_id,user_id,role,status,created_at) VALUES(?,?,?,?,?)",'jworks-owner-company',i,'platform_owner','active',now())
        q("INSERT OR IGNORE INTO subscriptions(id,company_id,status,plan,seat_limit,starts_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",'jworks-owner-subscription','jworks-owner-company','active','owner',999,now(),now(),now())
    except Exception as e:
        return jsonify(error='Could not save the administrator to D1',stage='insert-user',detail=str(e)),500

    try:
        return create_session(i,username)
    except Exception as e:
        # Do not leave a half-created administrator that prevents first-run setup.
        try:q('DELETE FROM sessions WHERE user_id=?',i)
        except Exception:pass
        try:q('DELETE FROM users WHERE id=?',i)
        except Exception:pass
        return jsonify(error='Administrator could not be signed in; setup was rolled back',stage='create-session',detail=str(e)),500
@app.post('/api/login')
def login():
    d=body(); code=str(d.get('company_id','')).strip().upper(); username=str(d.get('username','')).strip()
    if not code:return jsonify(error='Company ID is required'),400
    r=first("SELECT u.id,u.username,u.password_hash,c.status,m.status AS member_status FROM users u JOIN company_memberships m ON m.user_id=u.id JOIN companies c ON c.id=m.company_id WHERE UPPER(c.login_code)=? AND u.username=?",code,username)
    if not r or str(val(r,'status','')) not in ('active','trial') or str(val(r,'member_status',''))!='active' or not verify_password(str(d.get('password','')),str(val(r,'password_hash',''))):
        return jsonify(error='Invalid Company ID, username or password'),401
    return create_session(str(val(r,'id','')),str(val(r,'username','')))

@app.post('/api/trial')
def trial_signup():
    d=body(); company=str(d.get('company_name','')).strip(); username=str(d.get('username','')).strip(); password=str(d.get('password',''))
    if len(company)<2 or len(username)<3 or not password:return jsonify(error='Company name, username and password are required'),400
    cid=uid(); user_id=uid(); code=('JW-'+secrets.token_hex(4)).upper(); ts=now(); trial=(datetime.now(timezone.utc)+timedelta(days=14)).replace(microsecond=0).isoformat().replace('+00:00','Z')
    try:
        q('INSERT INTO companies(id,login_code,name,status,plan,seat_limit,trial_ends_at,report_footer,created_at) VALUES(?,?,?,?,?,?,?,?,?)',cid,code,company,'trial','trial',5,trial,'Generated with JWorks',ts)
        q('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',user_id,username,hash_password(password),ts)
        q('INSERT INTO company_memberships(company_id,user_id,role,status,created_at) VALUES(?,?,?,?,?)',cid,user_id,'admin','active',ts)
        q('INSERT INTO subscriptions(id,company_id,status,plan,seat_limit,starts_at,trial_ends_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)',uid(),cid,'trial','trial',5,ts,trial,ts,ts)
        return jsonify(ok=True,company_id=code,trial_ends_at=trial)
    except Exception as exc:return jsonify(error='Could not create trial workspace: '+str(exc)),400

@app.post('/api/forgot-password')
def forgot_password():
    d=body(); code=str(d.get('company_id','')).strip().upper(); username=str(d.get('username','')).strip()
    r=first("SELECT u.id,c.id AS company_id FROM users u JOIN company_memberships m ON m.user_id=u.id JOIN companies c ON c.id=m.company_id WHERE UPPER(c.login_code)=? AND u.username=?",code,username)
    # Always return the same response to avoid account enumeration. Email delivery is intentionally not faked.
    if r:
        token=secrets.token_urlsafe(32); q('INSERT INTO password_reset_tokens(id,company_id,user_id,token_hash,expires_at,created_at) VALUES(?,?,?,?,?,?)',uid(),str(val(r,'company_id','')),str(val(r,'id','')),hashlib.sha256(token.encode()).hexdigest(),(datetime.now(timezone.utc)+timedelta(minutes=30)).replace(microsecond=0).isoformat().replace('+00:00','Z'),now())
    return jsonify(ok=True,email_configured=False,message='Password reset request recorded. Email delivery is not configured yet; contact your company administrator.')

@app.post('/api/logout')
def logout():
    sid=request.cookies.get('jworks_session');
    if sid:q('DELETE FROM sessions WHERE id=?',sid)
    r=jsonify(ok=True);r.delete_cookie('jworks_session',path='/');return r



def openrouter_secret_state():
    # 10.3.3: read the binding through Cloudflare's documented Python Workers env
    # object. Keep diagnostics boolean-only so credentials can never be exposed.
    state={'secret_present':False,'secret_nonempty':False,'secret_is_text':False}
    try:
        raw=worker_env.OPENROUTER_API_KEY
        state['secret_present']=raw is not None
        try:
            key=str(raw).strip()
            state['secret_is_text']=isinstance(key,str)
            state['secret_nonempty']=bool(key)
        except Exception:
            key=''
        return key,state
    except Exception:
        return '',state

def openrouter_key():
    return openrouter_secret_state()[0]

def provider_error(raw,status=None):
    """Return a useful provider error without ever exposing credentials."""
    msg='OpenRouter rejected the request.'
    try:
        data=raw if isinstance(raw,dict) else json.loads(str(raw))
        er=data.get('error',data) if isinstance(data,dict) else {}
        if isinstance(er,dict): msg=str(er.get('message') or er.get('code') or msg)
        elif er: msg=str(er)
    except Exception:
        t=str(raw).strip()
        if t: msg=t[:500]
    return msg[:500]

def ai_service_call(path,payload,diagnostics=None):
    """Call the internal jworks-ai Worker. Credentials are owned by jworks-ai only."""
    if diagnostics is not None:
        diagnostics['ai_service_binding']=True
        diagnostics['transport']='JWorks Python -> jworks-ai -> native JavaScript fetch -> OpenRouter'
    try:
        svc=env().AI
    except Exception:
        raise RuntimeError('JWorks AI service binding is not configured.')
    resp=run_sync(svc.fetch('https://jworks-ai.internal/'+path.lstrip('/'),method='POST',
                            headers={'Content-Type':'application/json'},body=json.dumps(dict(payload or {}))))
    try:
        parsed=run_sync(resp.json()); raw=dict(parsed) if parsed is not None else {}
    except Exception:
        try:
            txt=run_sync(resp.text()); raw=json.loads(str(txt))
        except Exception:
            raw={'error':'JWorks AI service returned an unreadable response.'}
    if diagnostics is not None:
        diagnostics['ai_service_reached']=True; diagnostics['ai_service_status']=int(resp.status)
    if not resp.ok:
        raise RuntimeError(str(raw.get('error','JWorks AI service rejected the request.'))[:500])
    return raw

def openrouter_chat(messages,model='openrouter/free',temperature=0.2,diagnostics=None):
    raw=ai_service_call('/chat',{'model':model,'messages':messages,'temperature':temperature},diagnostics)
    if diagnostics is not None:
        diagnostics['openrouter_reached']=bool(raw.get('openrouter_reached',True))
        diagnostics['openrouter_authenticated']=bool(raw.get('authenticated',True))
    try:
        content=raw.get('content') or raw['data']['choices'][0]['message']['content']
        if not content: raise ValueError('empty response')
        return str(content),raw.get('data') or {'model':raw.get('model',model)}
    except Exception:
        raise RuntimeError('OpenRouter returned a response JWorks could not read.')

@app.get('/api/ai-status')
def ai_status():
    u,e=require_user()
    if e:return e
    try:
        d=ai_service_call('/diagnostics',{})
        configured=bool(d.get('ai_worker_secret_nonempty'))
        return jsonify(enabled=configured,configured=configured,provider='OpenRouter',model='openrouter/free',message=('OpenRouter secret is configured on jworks-ai.' if configured else 'OPENROUTER_API_KEY is not configured on jworks-ai.'))
    except Exception as exc:
        return jsonify(enabled=False,configured=False,provider='OpenRouter',model='openrouter/free',message=str(exc)),200

@app.get('/api/ai-config')
def ai_config():
    u,e=require_user()
    if e:return e
    try:d=ai_service_call('/diagnostics',{})
    except Exception as exc:d={'error':str(exc)}
    return jsonify(provider='OpenRouter',model='openrouter/free',configured=bool(d.get('ai_worker_secret_nonempty')),
        secret_location='jworks-ai Cloudflare Worker secret',transport=d.get('transport','JWorks Python -> jworks-ai -> native JavaScript fetch -> OpenRouter'),
        ai_worker_secret_present=bool(d.get('ai_worker_secret_present')),ai_worker_secret_nonempty=bool(d.get('ai_worker_secret_nonempty')),
        authorization_header_present=bool(d.get('authorization_header_present')),diagnostic_version='11.2.7')

def openrouter_key_validation(diag):
    try:
        raw=ai_service_call('/key-test',{},diag)
        diag['key_endpoint_reached']=bool(raw.get('openrouter_reached',True)); diag['key_endpoint_status']=int(raw.get('status',200)); diag['key_authenticated']=bool(raw.get('authenticated',False))
        diag['key_probe_working_method']=str(raw.get('working_method',''))
        diag['key_probe_attempts']=raw.get('attempts') if isinstance(raw.get('attempts'),list) else []
        if not diag['key_authenticated']:diag['key_error']=str(raw.get('error','Authentication failed'))[:300]
        return diag['key_authenticated']
    except Exception as exc:
        diag['key_endpoint_reached']=False;diag['key_authenticated']=False;diag['key_error']=str(exc)[:300];return False

@app.post('/api/ai-test')
def ai_test():
    u,e=require_user(True)
    if e:return e
    diag={'transport':'JWorks Python -> jworks-ai -> native JavaScript fetch -> OpenRouter','diagnostic_version':'11.2.7'}
    try:
        d=ai_service_call('/diagnostics',{},diag)
        diag['ai_worker_reached']=bool(d.get('ai_worker_reached',True));diag['ai_worker_secret_present']=bool(d.get('ai_worker_secret_present'));diag['ai_worker_secret_nonempty']=bool(d.get('ai_worker_secret_nonempty'));diag['authorization_header_present']=bool(d.get('authorization_header_present'))
        diag['key_format_openrouter']=bool(d.get('key_format_openrouter'))
        diag['key_length']=int(d.get('key_length',0) or 0)
        diag['outbound_header_style']=str(d.get('outbound_header_style',''))
        diag['auth_probe_authenticated']=bool(d.get('auth_probe_authenticated'))
        diag['auth_probe_working_method']=str(d.get('auth_probe_working_method',''))
        diag['auth_probe_attempts']=d.get('auth_probe_attempts') if isinstance(d.get('auth_probe_attempts'),list) else []
    except Exception as exc:
        return jsonify(error=str(exc),diagnostics=diag),503
    if not diag['ai_worker_secret_nonempty']:
        return jsonify(error='OPENROUTER_API_KEY is not configured on the jworks-ai Worker.',diagnostics=diag),503
    openrouter_key_validation(diag)
    try:
        answer,raw=openrouter_chat([{'role':'user','content':'Reply with exactly: JWorks AI connection successful'}],model='openrouter/free',temperature=0,diagnostics=diag)
        diag['openrouter_reached']=True;diag['openrouter_authenticated']=True
        return jsonify(ok=True,message='OpenRouter connection successful.',model=str(raw.get('model','openrouter/free')),response=answer[:160],diagnostics=diag)
    except Exception as exc:
        diag['openrouter_reached']=True;diag['openrouter_authenticated']=False
        return jsonify(error=str(exc),diagnostics=diag),502

@app.get('/api/system-status')
def system_status():
    u,e=require_user()
    if e:return e
    try:
        projects=int(val(first('SELECT COUNT(*) AS n FROM projects WHERE owner_id=?',str(u.id)),'n',0) or 0)
        tasks=int(val(first('SELECT COUNT(*) AS n FROM tasks WHERE owner_id=?',str(u.id)),'n',0) or 0)
        attachments=int(val(first('SELECT COUNT(*) AS n FROM attachments WHERE owner_id=?',str(u.id)),'n',0) or 0)
        return jsonify(database='D1 connected',database_size=0,upload_size=0,projects=projects,tasks=tasks,attachments=attachments,backup='Cloudflare D1 managed storage')
    except Exception as exc:return jsonify(error='Could not load system status: '+str(exc)),500

def company_user_ids(u):
    cid=user_company(u)
    if not cid:return [str(val(u,'id',''))]
    return [str(x.get('user_id')) for x in rows("SELECT user_id FROM company_memberships WHERE company_id=? AND status='active'",cid)]
def company_owns(u,table,idv):
    ids=company_user_ids(u)
    if not ids:return False
    marks=','.join(['?']*len(ids)); return bool(first(f'SELECT id FROM {table} WHERE id=? AND owner_id IN ({marks})',idv,*ids))

STATE_TABLES=['projects','tasks','checklist','milestones','attachments','activity','phases','costs','issues','baselines','inbox','notifications','meetings','changes','report_snapshots','saved_views','automation_rules','report_revisions','recurring_projects','decisions','procurement','field_reports','project_templates','approvals','scopes_of_work']
@app.get('/api/state')
def state():
    u,e=require_user();
    if e:return e
    out={}; ids=company_user_ids(u); marks=','.join(['?']*len(ids))
    for t in STATE_TABLES:
        try:out[t]=rows(f'SELECT * FROM {t} WHERE owner_id IN ({marks})',*ids)
        except Exception:out[t]=[]
    return jsonify(out)

PROJECT_FIELDS=['created_at','name','description','start_date','end_date','status','asset','contractor','po_number','estimated_cost','actual_cost','shutdown_required','commissioning','closeout','notes','project_code','forecast_cost','contingency']
TASK_FIELDS=['created_at','project_id','name','start_date','due_date','status','priority','notes','depends_on','recurring','recurring_from','progress','duration_days','dependency_type','phase_id','assignee','estimated_hours','actual_hours','tags']
def insert_named(table,owner,fields,d,defaults=None):
    defaults=defaults or {}; i=uid(); vals=[]; cols=['id','owner_id']
    for f in fields:
        if f in d or f in defaults: cols.append(f);vals.append(d.get(f,defaults.get(f)))
    q(f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join(['?']*len(cols))})",i,owner,*vals);return i
def patch_named(table,idv,owner,fields,d):
    use=[f for f in fields if f in d]
    if use:q(f"UPDATE {table} SET "+','.join(f'{f}=?' for f in use)+' WHERE id=? AND owner_id=?',*[d[f] for f in use],idv,owner)

@app.post('/api/projects')
def project_create():
    u,e=require_user(True);
    if e:return e
    d=body();
    if not str(d.get('name','')).strip():return jsonify(error='Project name is required'),400
    n=first('SELECT COUNT(*) AS n FROM projects WHERE owner_id=?',str(u.id)); code=f"JW-{int(n.n)+1:04d}"
    i=insert_named('projects',str(u.id),PROJECT_FIELDS,d,{'name':d['name'],'description':'','status':'active','commissioning':'not_started','project_code':code,'created_at':now()})
    return jsonify(id=i)
@app.patch('/api/projects/<idv>')
def project_patch(idv):
    u,e=require_user(True);
    if e:return e
    
    if not company_owns(u,'projects',idv):return jsonify(error='Project not found'),404
    d=body(); use=[f for f in PROJECT_FIELDS if f in d]
    if use:q('UPDATE projects SET '+','.join(f'{f}=?' for f in use)+' WHERE id=?',*[d[f] for f in use],idv)
    return jsonify(ok=True)
@app.delete('/api/projects/<idv>')
def project_delete(idv):
    u,e=require_user(True);
    if e:return e
    
    if not company_owns(u,'projects',idv):return jsonify(error='Project not found'),404
    q('DELETE FROM projects WHERE id=?',idv);return jsonify(ok=True)
@app.post('/api/tasks')
def task_create():
    u,e=require_user(True);
    if e:return e
    d=body();i=insert_named('tasks',str(u.id),TASK_FIELDS,d,{'name':d.get('name','Untitled task'),'status':'todo','priority':'medium','notes':'','recurring':'','progress':0,'duration_days':1,'dependency_type':'FS','created_at':now()});return jsonify(id=i)
@app.patch('/api/tasks/<idv>')
def task_patch(idv):
    u,e=require_user(True);
    if e:return e
    
    if not company_owns(u,'tasks',idv):return jsonify(error='Task not found'),404
    d=body(); use=[f for f in TASK_FIELDS if f in d]
    if use:q('UPDATE tasks SET '+','.join(f'{f}=?' for f in use)+' WHERE id=?',*[d[f] for f in use],idv)
    return jsonify(ok=True)
@app.delete('/api/tasks/<idv>')
def task_delete(idv):
    u,e=require_user(True);
    if e:return e
    
    if not company_owns(u,'tasks',idv):return jsonify(error='Task not found'),404
    q('DELETE FROM tasks WHERE id=?',idv);return jsonify(ok=True)

SIMPLE={
'checklist':('checklist',['task_id','title','done','sort_order']), 'milestones':('milestones',['project_id','title','due_date','done']),
'phases':('phases',['project_id','title','sort_order','start_date','end_date']),
'costs':('costs',['project_id','title','vendor','po_number','amount','status','cost_date','notes']), 'issues':('issues',['project_id','title','kind','severity','status','owner_name','due_date','notes']),
'inbox':('inbox',['title','notes']), 'meetings':('meetings',['project_id','title','meeting_date','attendees','notes','decisions']),
'changes':('changes',['project_id','title','description','cost_impact','schedule_days','status']), 'decisions':('decisions',['project_id','decision_no','title','decision','status','decided_by','decision_date']),
'procurement':('procurement',['project_id','item','vendor','status','rfq_date','po_number','delivery_date','amount','notes']), 'field-reports':('field_reports',['project_id','report_date','contractor','personnel','weather','work_completed','issues','safety','next_work'])}
@app.post('/api/<kind>')
def simple_create(kind):
    if kind not in SIMPLE:return jsonify(error='Not implemented in cloud yet'),503
    u,e=require_user(True);
    if e:return e
    table,fields=SIMPLE[kind];d=body();
    if kind=='decisions' and not d.get('decision_no'):
        r=first('SELECT COUNT(*) AS n FROM decisions WHERE project_id=? AND owner_id=?',str(d.get('project_id','')),str(u.id));d['decision_no']=f"DEC-{int(r.n)+1:03d}"
    if kind in ['costs','issues','inbox','meetings','changes','decisions','procurement','field-reports']:
        d['created_at']=now();fields=fields+['created_at']
    i=insert_named(table,str(u.id),fields,d);return jsonify(id=i)
@app.route('/api/<kind>/<idv>',methods=['PATCH','DELETE'])
def simple_change(kind,idv):
    if kind not in SIMPLE and kind!='notifications':return jsonify(error='Not implemented in cloud yet'),503
    u,e=require_user(True);
    if e:return e
    if kind=='notifications':
        if request.method=='PATCH':q('UPDATE notifications SET is_read=1 WHERE id=? AND owner_id=?',idv,str(u.id))
        return jsonify(ok=True)
    table,fields=SIMPLE[kind]
    if request.method=='DELETE':q(f'DELETE FROM {table} WHERE id=? AND owner_id=?',idv,str(u.id))
    else:patch_named(table,idv,str(u.id),fields,body())
    return jsonify(ok=True)

@app.post('/api/automation-rules')
def automation_rule_create_v131():
    u,e=require_user(True)
    if e:return e
    d=body(); title=str(d.get('title','')).strip()
    if not title:return jsonify(error='Rule name is required'),400
    i=uid(); q('INSERT INTO automation_rules(id,owner_id,title,trigger_type,condition_json,action_type,action_json,enabled,created_at) VALUES(?,?,?,?,?,?,?,?,?)',i,str(u.id),title,str(d.get('trigger_type','schedule')),json.dumps(d.get('condition') or {}),str(d.get('action_type','report')),json.dumps(d.get('action') or {}),1,now())
    return jsonify(id=i)

@app.route('/api/automation-rules/<idv>',methods=['PATCH','DELETE'])
def automation_rule_change_v131(idv):
    u,e=require_user(True)
    if e:return e
    if request.method=='DELETE':
        q('DELETE FROM automation_rules WHERE id=? AND owner_id=?',idv,str(u.id)); return jsonify(ok=True)
    d=body(); fields=[]; vals=[]
    if 'enabled' in d: fields.append('enabled=?'); vals.append(1 if d.get('enabled') else 0)
    if 'title' in d: fields.append('title=?'); vals.append(str(d.get('title','')))
    if 'condition' in d: fields.append('condition_json=?'); vals.append(json.dumps(d.get('condition') or {}))
    if 'action' in d: fields.append('action_json=?'); vals.append(json.dumps(d.get('action') or {}))
    if fields:q('UPDATE automation_rules SET '+','.join(fields)+' WHERE id=? AND owner_id=?',*vals,idv,str(u.id))
    return jsonify(ok=True)

@app.post('/api/scopes')
def sow_create():
    u,e=require_user(True);
    if e:return e
    d=body(); pid=str(d.get('project_id','')); p=first('SELECT id,name,description,asset FROM projects WHERE id=? AND owner_id=?',pid,str(u.id))
    if not p:return jsonify(error='Project not found'),404
    sections=d.get('sections') or default_sow_sections(p)
    i=uid();t=str(d.get('title') or f'{p.name} - Scope of Work');ts=now();q('INSERT INTO scopes_of_work(id,project_id,owner_id,title,status,revision,content_json,source_mode,ai_prompt,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',i,pid,str(u.id),t,'draft',0,json.dumps(sections),str(d.get('source_mode','manual')),str(d.get('ai_prompt','')),ts,ts);return jsonify(id=i)
@app.patch('/api/scopes/<idv>')
def sow_patch(idv):
    u,e=require_user(True);
    if e:return e
    d=body(); fields=[];vals=[]
    for f in ['title','status','source_mode','ai_prompt','document_project_code','revision_label','revision_date','revision_history_json']:
        if f in d:fields.append(f+'=?');vals.append(d[f])
    if 'sections' in d:fields.append('content_json=?');vals.append(json.dumps(d['sections']))
    if fields:fields.append('updated_at=?');vals.append(now());q('UPDATE scopes_of_work SET '+','.join(fields)+' WHERE id=? AND owner_id=?',*vals,idv,str(u.id))
    return jsonify(ok=True)
@app.delete('/api/scopes/<idv>')
def sow_delete(idv):
    u,e=require_user(True);
    if e:return e
    q('DELETE FROM scopes_of_work WHERE id=? AND owner_id=?',idv,str(u.id));return jsonify(ok=True)

def default_sow_sections(p):
    return [
      {'title':'1. Project Overview','body':str(getattr(p,'description','') or 'Describe the purpose, background, and desired outcome of the work.')},
      {'title':'2. Existing Conditions','body':'Document relevant existing site and equipment conditions.'},
      {'title':'3. Detailed Scope of Work','body':'Define the work the contractor shall provide, including labour, materials, equipment, supervision, and coordination.'},
      {'title':'4. Contractor Responsibilities','body':'Define contractor responsibilities, protection of existing facilities, housekeeping, and coordination.'},
      {'title':'5. Owner Responsibilities','body':'Define owner-furnished information, access, utilities, escorts, shutdown approvals, or materials.'},
      {'title':'6. Site Access & Work Restrictions','body':'Define permitted work hours, access routes, operational restrictions, security requirements, and required notices.'},
      {'title':'7. Safety, Permits & Compliance','body':'Identify applicable safety requirements, permits, codes, standards, and site-specific procedures.'},
      {'title':'8. Testing & Commissioning','body':'Define inspections, testing, startup, commissioning, acceptance criteria, and deficiency correction.'},
      {'title':'9. Submittals & Documentation','body':'List drawings, product data, procedures, schedules, reports, as-builts, O&M manuals, and closeout documents.'},
      {'title':'10. Schedule & Milestones','body':'Define required start/completion dates, sequencing, milestones, outage windows, and coordination requirements.'},
      {'title':'11. Cleanup & Restoration','body':'Define cleanup, disposal, restoration, and protection requirements.'},
      {'title':'12. Warranty','body':'Define required warranty period and warranty response obligations.'},
      {'title':'13. Bid / Pricing Requirements','body':'Define lump-sum or unit pricing, allowances, alternates, exclusions, taxes, and required bid breakdown.'},
      {'title':'14. Exclusions / Clarifications','body':'Record explicit exclusions, assumptions, owner-supplied items, and required bidder clarifications.'}
    ]

@app.post('/api/scopes/ai-draft')
def sow_ai():
    u,e=require_user(True);
    if e:return e
    d=body();prompt=str(d.get('prompt','')).strip();pid=str(d.get('project_id',''));p=first('SELECT name,description,asset,contractor,start_date,end_date FROM projects WHERE id=?',pid) if company_owns(u,'projects',pid) else None
    if not p:return jsonify(error='Project not found'),404
    try:
        system='You are a construction and maintenance scope-of-work drafting assistant. Produce contractor-bid-ready content. Never invent site facts. Mark unknowns as [TO CONFIRM] during drafting only; these markers are internal drafting flags and must be resolved before an approved-for-bid or issued contractor document is produced. Return ONLY JSON: {"title":"...","sections":[{"title":"...","body":"..."}],"review_flags":["..."]}. Include project overview, existing conditions, detailed scope, contractor and owner responsibilities, access/work restrictions, safety/permits/compliance, testing/commissioning, submittals, schedule/milestones, cleanup/restoration, warranty, bid/pricing requirements, exclusions/clarifications.'
        context=f"Project: {p.name}\nDescription: {p.description}\nAsset: {p.asset}\nStart: {p.start_date}\nTarget: {p.end_date}\nUser instructions: {prompt}"
        content,raw=openrouter_chat([{'role':'system','content':system},{'role':'user','content':context}],model='openrouter/free',temperature=0.2)
        content=content.strip().replace('```json','').replace('```','').strip()
        out=json.loads(content)
        if not isinstance(out.get('sections'),list):raise ValueError('AI response did not contain SOW sections.')
        return jsonify(out)
    except json.JSONDecodeError:
        return jsonify(error='OpenRouter responded, but the SOW was not valid structured JSON. Try Generate again.'),502
    except Exception as exc:return jsonify(error=str(exc)),502


def user_company(u): return str(val(u,'company_id',''))
def user_role(u): return str(val(u,'role','user'))
def platform_owner(u): return user_role(u)=='platform_owner'
def company_admin(u): return user_role(u) in ('platform_owner','admin')

@app.get('/api/company')
def company_get():
    u,e=require_user();
    if e:return e
    c=first('SELECT id,login_code,name,status,plan,seat_limit,trial_ends_at,logo_data_url,address,report_footer,accent_color,branding_mode,feature_flags,support_email,inactivity_minutes,document_branding,created_at FROM companies WHERE id=?',user_company(u))
    return jsonify(company={k:val(c,k,'') for k in ['id','login_code','name','status','plan','seat_limit','trial_ends_at','logo_data_url','address','report_footer','accent_color','branding_mode','feature_flags','support_email','inactivity_minutes','document_branding','created_at']},role=user_role(u))

@app.patch('/api/company')
def company_patch():
    u,e=require_user(True);
    if e:return e
    if not company_admin(u):return jsonify(error='Company administrator access required'),403
    d=body(); fields=[]; vals=[]
    for f in ['name','logo_data_url','address','report_footer','accent_color','branding_mode','feature_flags','support_email','inactivity_minutes','document_branding']:
        if f in d: fields.append(f+'=?'); vals.append(str(d[f]))
    if fields:q('UPDATE companies SET '+','.join(fields)+' WHERE id=?',*vals,user_company(u))
    return jsonify(ok=True)

@app.get('/api/company-users')
def company_users():
    u,e=require_user();
    if e:return e
    if not company_admin(u):return jsonify(error='Company administrator access required'),403
    return jsonify(users=rows("SELECT u.id,u.username,m.role,m.status,u.created_at FROM users u JOIN company_memberships m ON m.user_id=u.id WHERE m.company_id=? ORDER BY u.username",user_company(u)))

@app.post('/api/company-users')
def company_user_create():
    u,e=require_user(True);
    if e:return e
    if not company_admin(u):return jsonify(error='Company administrator access required'),403
    cid=user_company(u); c=first('SELECT seat_limit FROM companies WHERE id=?',cid); used=first("SELECT COUNT(*) AS n FROM company_memberships WHERE company_id=? AND status='active'",cid)
    if int(val(used,'n',0))>=int(val(c,'seat_limit',0)):return jsonify(error='No available licenses. Increase the company seat limit before adding another active user.'),409
    d=body(); username=str(d.get('username','')).strip(); password=str(d.get('password','')); role=str(d.get('role','user'))
    if role not in ('admin','manager','user','viewer'):role='user'
    if len(username)<3 or not password:return jsonify(error='Username and password are required'),400
    i=uid()
    try:q('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',i,username,hash_password(password),now());q('INSERT INTO company_memberships(company_id,user_id,role,status,created_at) VALUES(?,?,?,?,?)',cid,i,role,'active',now())
    except Exception as exc:return jsonify(error='Could not create user: '+str(exc)),400
    return jsonify(id=i)

@app.patch('/api/company-users/<idv>')
def company_user_update(idv):
    u,e=require_user(True)
    if e:return e
    if not company_admin(u):return jsonify(error='Company administrator access required'),403
    cid=user_company(u); d=body(); m=first('SELECT role,status FROM company_memberships WHERE company_id=? AND user_id=?',cid,idv)
    if not m:return jsonify(error='User not found in this company'),404
    role=str(d.get('role',val(m,'role','user'))); status=str(d.get('status',val(m,'status','active')))
    if role not in ('admin','manager','user','viewer'):return jsonify(error='Invalid role'),400
    if status not in ('active','disabled'):return jsonify(error='Invalid status'),400
    if status=='active' and str(val(m,'status',''))!='active':
        c=first('SELECT seat_limit FROM companies WHERE id=?',cid); used=first("SELECT COUNT(*) AS n FROM company_memberships WHERE company_id=? AND status='active'",cid)
        if int(val(used,'n',0))>=int(val(c,'seat_limit',0)):return jsonify(error='No available licenses.'),409
    q('UPDATE company_memberships SET role=?,status=? WHERE company_id=? AND user_id=?',role,status,cid,idv)
    if d.get('new_password'):
        q('UPDATE users SET password_hash=? WHERE id=?',hash_password(str(d['new_password'])),idv);q('DELETE FROM sessions WHERE user_id=?',idv)
    return jsonify(ok=True)

@app.get('/api/platform/companies')
def platform_companies():
    u,e=require_user();
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    return jsonify(companies=rows("SELECT c.id,c.login_code,c.name,c.status,c.plan,c.seat_limit,c.trial_ends_at,c.created_at,c.feature_flags,c.support_email,c.inactivity_minutes,c.document_branding,c.accent_color,(SELECT COUNT(*) FROM company_memberships m WHERE m.company_id=c.id AND m.status='active') AS seats_used,(SELECT COUNT(*) FROM projects p JOIN company_memberships mm ON mm.user_id=p.owner_id WHERE mm.company_id=c.id) AS projects FROM companies c ORDER BY c.created_at DESC"))

@app.post('/api/platform/companies')
def platform_company_create():
    u,e=require_user(True)
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    d=body(); name=str(d.get('name','')).strip(); seats=max(1,int(d.get('seat_limit',5) or 5)); plan=str(d.get('plan','professional')); code=str(d.get('login_code','')).strip().upper() or ('JW-'+secrets.token_hex(4)).upper()
    admin_username=str(d.get('admin_username','')).strip(); admin_password=str(d.get('admin_password',''))
    if not name:return jsonify(error='Company name is required'),400
    if len(admin_username)<3 or not admin_password:return jsonify(error='Initial administrator username and password are required'),400
    cid=uid(); aid=uid(); ts=now()
    try:
        q('INSERT INTO companies(id,login_code,name,status,plan,seat_limit,report_footer,created_at) VALUES(?,?,?,?,?,?,?,?)',cid,code,name,'active',plan,seats,'Generated with JWorks',ts)
        q('INSERT INTO subscriptions(id,company_id,status,plan,seat_limit,starts_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)',uid(),cid,'active',plan,seats,ts,ts,ts)
        q('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',aid,admin_username,hash_password(admin_password),ts)
        q('INSERT INTO company_memberships(company_id,user_id,role,status,created_at) VALUES(?,?,?,?,?)',cid,aid,'admin','active',ts)
    except Exception as exc:
        try:q('DELETE FROM companies WHERE id=?',cid)
        except Exception:pass
        try:q('DELETE FROM users WHERE id=?',aid)
        except Exception:pass
        return jsonify(error='Could not create company and administrator: '+str(exc)),400
    return jsonify(id=cid,company_id=code,admin_username=admin_username)

@app.get('/api/platform/companies/<idv>/users')
def platform_company_users(idv):
    u,e=require_user()
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    return jsonify(users=rows("SELECT u.id,u.username,m.role,m.status,u.created_at FROM users u JOIN company_memberships m ON m.user_id=u.id WHERE m.company_id=? ORDER BY u.username",idv))

@app.post('/api/platform/companies/<idv>/users')
def platform_company_user_create(idv):
    u,e=require_user(True)
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    c=first('SELECT seat_limit FROM companies WHERE id=?',idv)
    if not c:return jsonify(error='Company not found'),404
    used=first("SELECT COUNT(*) AS n FROM company_memberships WHERE company_id=? AND status='active'",idv)
    if int(val(used,'n',0))>=int(val(c,'seat_limit',0)):return jsonify(error='No available licenses. Increase the company seat limit first.'),409
    d=body(); username=str(d.get('username','')).strip(); password=str(d.get('password','')); role=str(d.get('role','user'))
    if role not in ('admin','manager','user','viewer'):role='user'
    if len(username)<3 or not password:return jsonify(error='Username and password are required'),400
    i=uid()
    try:q('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',i,username,hash_password(password),now());q('INSERT INTO company_memberships(company_id,user_id,role,status,created_at) VALUES(?,?,?,?,?)',idv,i,role,'active',now())
    except Exception as exc:return jsonify(error='Could not create user: '+str(exc)),400
    return jsonify(id=i)

@app.patch('/api/platform/companies/<idv>/users/<uidv>')
def platform_company_user_update(idv,uidv):
    u,e=require_user(True)
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    m=first('SELECT role,status FROM company_memberships WHERE company_id=? AND user_id=?',idv,uidv)
    if not m:return jsonify(error='User not found in this company'),404
    d=body(); role=str(d.get('role',val(m,'role','user'))); status=str(d.get('status',val(m,'status','active')))
    if role not in ('admin','manager','user','viewer') or status not in ('active','disabled'):return jsonify(error='Invalid role or status'),400
    if status=='active' and str(val(m,'status',''))!='active':
        c=first('SELECT seat_limit FROM companies WHERE id=?',idv); used=first("SELECT COUNT(*) AS n FROM company_memberships WHERE company_id=? AND status='active'",idv)
        if int(val(used,'n',0))>=int(val(c,'seat_limit',0)):return jsonify(error='No available licenses.'),409
    q('UPDATE company_memberships SET role=?,status=? WHERE company_id=? AND user_id=?',role,status,idv,uidv)
    if d.get('new_password'):
        q('UPDATE users SET password_hash=? WHERE id=?',hash_password(str(d['new_password'])),uidv);q('DELETE FROM sessions WHERE user_id=?',uidv)
    return jsonify(ok=True)

@app.patch('/api/platform/companies/<idv>')
def platform_company_patch(idv):
    u,e=require_user(True);
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    d=body(); fields=[];vals=[]
    for f in ['name','status','plan','seat_limit','logo_data_url','address','report_footer','feature_flags','support_email','inactivity_minutes','document_branding','accent_color']:
        if f in d:fields.append(f+'=?');vals.append(d[f])
    if fields:q('UPDATE companies SET '+','.join(fields)+' WHERE id=?',*vals,idv)
    if 'seat_limit' in d or 'plan' in d or 'status' in d:q('UPDATE subscriptions SET seat_limit=COALESCE(?,seat_limit),plan=COALESCE(?,plan),status=COALESCE(?,status),updated_at=? WHERE company_id=?',d.get('seat_limit'),d.get('plan'),d.get('status'),now(),idv)
    owner_audit('company.updated','company',idv,','.join(d.keys()))
    return jsonify(ok=True)

@app.get('/api/platform/overview')
def platform_overview_v132():
    u,e=require_user()
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    def count(sql,*args):
        r=first(sql,*args); return int(val(r,'n',0) or 0)
    return jsonify(
        companies=count("SELECT COUNT(*) n FROM companies WHERE login_code<>'JWORKS-OWNER'"),
        active_companies=count("SELECT COUNT(*) n FROM companies WHERE login_code<>'JWORKS-OWNER' AND status='active'"),
        trials=count("SELECT COUNT(*) n FROM companies WHERE login_code<>'JWORKS-OWNER' AND status='trial'"),
        active_users=count("SELECT COUNT(*) n FROM company_memberships m JOIN companies c ON c.id=m.company_id WHERE c.login_code<>'JWORKS-OWNER' AND m.status='active'"),
        projects=count("SELECT COUNT(*) n FROM projects"), tasks=count("SELECT COUNT(*) n FROM tasks"),
        reports=count("SELECT COUNT(*) n FROM report_snapshots"), tickets=count("SELECT COUNT(*) n FROM support_tickets WHERE status NOT IN ('closed','resolved')"))

@app.get('/api/platform/users')
def platform_users_v132():
    u,e=require_user()
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    return jsonify(users=rows("SELECT u.id,u.username,u.created_at,m.role,m.status,c.id company_id,c.name company_name,c.login_code FROM users u JOIN company_memberships m ON m.user_id=u.id JOIN companies c ON c.id=m.company_id ORDER BY c.name,u.username"))

@app.get('/api/platform/audit')
def platform_audit_v132():
    u,e=require_user()
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    return jsonify(items=rows("SELECT * FROM platform_audit ORDER BY created_at DESC LIMIT 200"))

def owner_audit(action,target_type='',target_id='',detail=''):
    try:q('INSERT INTO platform_audit(id,actor_user_id,action,target_type,target_id,detail,created_at) VALUES(?,?,?,?,?,?,?)',uid(),'platform-owner',action,target_type,target_id,str(detail)[:2000],now())
    except Exception:pass

@app.get('/api/platform/settings')
def platform_settings_v132():
    u,e=require_user()
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    return jsonify(settings={str(val(x,'key','')):str(val(x,'value','')) for x in rows('SELECT key,value FROM platform_settings')})

@app.patch('/api/platform/settings')
def platform_settings_patch_v132():
    u,e=require_user(True)
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    d=body(); allowed={'maintenance_mode','default_plan','default_seat_limit','trial_days','support_email','ai_enabled','reports_enabled','new_gantt_enabled'}
    for k,v in d.items():
        if k in allowed:q('INSERT INTO platform_settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',k,str(v),now())
    owner_audit('platform.settings.updated','platform','','; '.join(k+'='+str(v) for k,v in d.items() if k in allowed))
    return jsonify(ok=True)

@app.route('/api/<path:path>',methods=['GET','POST','PUT','PATCH','DELETE'])
def pending(path):return jsonify(error='This feature is still being converted to the JWorks cloud backend.',route=path),503
@app.get('/')
@app.get('/<path:path>')
def frontend(path=''):
    # Cloudflare ASSETS resolves against the request pathname. Using a synthetic
    # assets.local hostname caused deployed /static/* requests to return 404.
    a=env().ASSETS
    ap=path or 'index.html'
    origin=request.host_url.rstrip('/')
    r=run_sync(a.fetch(f'{origin}/{ap}'))
    if r.status==404 and '.' not in ap:
        r=run_sync(a.fetch(f'{origin}/index.html'))
    return Response(run_sync(r.bytes()),status=r.status,headers=r.headers)


def is_admin(u):
    try:
        r=first('SELECT id FROM users ORDER BY created_at ASC LIMIT 1')
        return bool(r and str(val(r,'id',''))==str(val(u,'id','')))
    except Exception:return False

@app.get('/api/users')
def users_list():
    u,e=require_user();
    if e:return e
    if not is_admin(u):return jsonify(error='Administrator access required'),403
    return jsonify(users=rows('SELECT id,username,created_at FROM users ORDER BY created_at ASC'),current_user_id=str(val(u,'id','')))

@app.post('/api/users')
def users_create():
    u,e=require_user(True);
    if e:return e
    if not is_admin(u):return jsonify(error='Administrator access required'),403
    d=body(); username=str(d.get('username','')).strip(); password=str(d.get('password',''))
    if len(username)<3:return jsonify(error='Username must be at least 3 characters'),400
    if not password:return jsonify(error='Password is required'),400
    try:q('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',uid(),username,hash_password(password),now())
    except Exception as exc:return jsonify(error='Could not create user: '+str(exc)),400
    return jsonify(ok=True)

@app.delete('/api/users/<idv>')
def users_delete(idv):
    u,e=require_user(True);
    if e:return e
    if not is_admin(u):return jsonify(error='Administrator access required'),403
    if idv==str(val(u,'id','')):return jsonify(error='You cannot delete the account you are currently using.'),400
    q('DELETE FROM users WHERE id=?',idv);return jsonify(ok=True)

@app.post('/api/change-password')
def change_password():
    u,e=require_user(True);
    if e:return e
    d=body(); current=str(d.get('current_password','')); new=str(d.get('new_password',''))
    if not new:return jsonify(error='New password is required'),400
    r=first('SELECT password_hash FROM users WHERE id=?',str(val(u,'id','')))
    if not r or not verify_password(current,str(val(r,'password_hash',''))):return jsonify(error='Current password is incorrect'),400
    q('UPDATE users SET password_hash=? WHERE id=?',hash_password(new),str(val(u,'id','')))
    q('DELETE FROM sessions WHERE user_id=? AND id<>?',str(val(u,'id','')),request.cookies.get('jworks_session',''))
    return jsonify(ok=True)

@app.get('/api/preferences')
def preferences_get():
    u,e=require_user()
    if e:return e
    r=first('SELECT config_json FROM user_preferences WHERE user_id=?',str(val(u,'id','')))
    try: cfg=json.loads(str(val(r,'config_json','{}') or '{}')) if r else {}
    except Exception: cfg={}
    r2=first('SELECT settings_json FROM user_preferences WHERE user_id=?',str(val(u,'id','')))
    try: settings=json.loads(str(val(r2,'settings_json','{}') or '{}')) if r2 else {}
    except Exception: settings={}
    return jsonify(config=cfg,settings=settings)

@app.post('/api/preferences')
def preferences_save():
    u,e=require_user(True)
    if e:return e
    cfg=body().get('config') or {}
    q('INSERT INTO user_preferences(user_id,config_json,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET config_json=excluded.config_json,updated_at=excluded.updated_at',str(val(u,'id','')),json.dumps(cfg),now())
    return jsonify(ok=True)

@app.get('/api/report-templates')
def report_templates_list():
    u,e=require_user();
    if e:return e
    return jsonify(items=rows('SELECT id,title,config_json,created_at FROM custom_report_templates WHERE owner_id=? ORDER BY created_at DESC',str(val(u,'id',''))))

@app.post('/api/report-templates')
def report_templates_create():
    u,e=require_user(True);
    if e:return e
    d=body(); title=str(d.get('title','')).strip()
    if not title:return jsonify(error='Report name is required'),400
    i=uid();q('INSERT INTO custom_report_templates(id,owner_id,title,config_json,created_at) VALUES(?,?,?,?,?)',i,str(val(u,'id','')),title,json.dumps(d.get('config') or {}),now());return jsonify(id=i)

@app.delete('/api/report-templates/<idv>')
def report_templates_delete(idv):
    u,e=require_user(True);
    if e:return e
    q('DELETE FROM custom_report_templates WHERE id=? AND owner_id=?',idv,str(val(u,'id','')));return jsonify(ok=True)


def _xlsx_rows(blob):
    """Small dependency-free XLSX reader for the JWorks import templates."""
    z=zipfile.ZipFile(io.BytesIO(blob)); ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main','r':'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}
    shared=[]
    if 'xl/sharedStrings.xml' in z.namelist():
        root=ET.fromstring(z.read('xl/sharedStrings.xml'))
        for si in root.findall('m:si',ns): shared.append(''.join(t.text or '' for t in si.iter('{%s}t'%ns['m'])))
    root=ET.fromstring(z.read('xl/worksheets/sheet1.xml')); out=[]
    for row in root.findall('.//m:sheetData/m:row',ns):
        vals={}
        for c in row.findall('m:c',ns):
            ref=c.attrib.get('r','A1'); col=re.match(r'[A-Z]+',ref).group(0); typ=c.attrib.get('t'); v=c.find('m:v',ns); inline=c.find('m:is',ns)
            value=''
            if typ=='inlineStr' and inline is not None:value=''.join(t.text or '' for t in inline.iter('{%s}t'%ns['m']))
            elif v is not None:
                value=v.text or ''
                if typ=='s': value=shared[int(value)] if value else ''
            vals[col]=value
        out.append(vals)
    def ci(col):
        n=0
        for ch in col:n=n*26+ord(ch)-64
        return n-1
    if not out:return []
    headers={k:str(v).strip() for k,v in out[0].items()}; result=[]
    for r in out[1:]:
        item={headers.get(k,k):str(v).strip() for k,v in r.items() if headers.get(k)}
        if any(item.values()):result.append(item)
    return result

def _norm_status(v,kind):
    x=str(v or '').strip().lower().replace(' ','_')
    if kind=='projects': return {'active':'active','planned':'upcoming','planning':'upcoming','upcoming':'upcoming','complete':'complete','completed':'complete','on_hold':'on_hold','on hold':'on_hold'}.get(x,x or 'active')
    return {'to_do':'todo','todo':'todo','not_started':'todo','in_progress':'doing','in progress':'doing','doing':'doing','done':'done','complete':'done','completed':'done'}.get(x,x or 'todo')

def _import_task_key(project_code, task_name):
    return (str(project_code or '').strip().casefold(),str(task_name or '').strip().casefold())

def _import_dep_key(raw, project_code):
    # Syntax PROJECT-CODE::TASK NAME for cross-project references; task name alone is local to the project.
    raw=str(raw or '').strip()
    if not raw:return None
    if '::' in raw:
        code,name=raw.split('::',1)
        return _import_task_key(code,name)
    return _import_task_key(project_code,raw)

# V13.4: data-safe task reconciliation; all changes are scoped to the signed-in company.
def _reconcile_tasks(u):
    owners=company_user_ids(u)
    return rows('SELECT t.*,p.project_code FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.owner_id IN ('+','.join(['?']*len(owners))+')',*owners)

def _reconcile_groups(u):
    groups={}
    for t in _reconcile_tasks(u):groups.setdefault(_import_task_key(t['project_code'],t['name']),[]).append(t)
    return groups

@app.get('/api/task-reconcile/duplicates')
def task_reconcile_duplicates():
    u,e=require_user()
    if e:return e
    out=[]
    for (code,name),ts in _reconcile_groups(u).items():
        if len(ts)<2:continue
        items=[]
        for t in ts:
            tid=t['id']; refs={}
            for table,col in [('tasks','depends_on'),('checklist','task_id'),('attachments','task_id')]:
                refs[table]=int(val(first('SELECT COUNT(*) AS n FROM '+table+' WHERE '+col+'=?',tid),'n',0) or 0)
            items.append({'id':tid,'name':t['name'],'created_at':t.get('created_at'),'status':t.get('status'),'due_date':t.get('due_date'),'notes':t.get('notes'),'assignee':t.get('assignee'),'depends_on':t.get('depends_on'),'external_import_id':t.get('external_import_id'),'references':refs})
        out.append({'project_code':code,'name':ts[0]['name'],'count':len(ts),'items':items})
    return jsonify(groups=out,total_groups=len(out),total_extra=sum(g['count']-1 for g in out))

@app.post('/api/task-reconcile/delete-empty-duplicate')
def task_reconcile_delete_empty_duplicate():
    u,e=require_user(True)
    if e:return e
    d=body();tid=str(d.get('delete_id',''));keep=str(d.get('keep_id',''))
    groups=_reconcile_groups(u);found=None
    for ts in groups.values():
        ids={x['id'] for x in ts}
        if len(ts)>1 and tid in ids and keep in ids and tid!=keep:found={x['id']:x for x in ts};break
    if not found:return jsonify(error='Both tasks must be duplicates in your company'),409
    t=found[tid];k=found[keep]
    for table,col in [('tasks','depends_on'),('checklist','task_id'),('attachments','task_id')]:
        if int(val(first('SELECT COUNT(*) AS n FROM '+table+' WHERE '+col+'=?',tid),'n',0) or 0):return jsonify(error='This task has linked records and cannot be deleted safely. Retain it for manual review.'),409
    meaningful=['status','priority','start_date','due_date','notes','assignee','estimated_hours','actual_hours','phase_id','depends_on','tags','progress','duration_days','recurring']
    if any(str(t.get(f) or '')!=str(k.get(f) or '') for f in meaningful):return jsonify(error='Task fields differ; refusing automatic deletion to avoid losing information.'),409
    if t.get('external_import_id'):return jsonify(error='Task has a stable import ID and cannot be removed through this cleanup.'),409
    q('DELETE FROM tasks WHERE id=? AND owner_id=?',tid,t['owner_id'])
    return jsonify(deleted=tid,retained=keep)

@app.post('/api/task-reconcile/preview')
def task_reconcile_preview():
    u,e=require_user(True)
    if e:return e
    f=request.files.get('file')
    if not f:return jsonify(error='Choose an XLSX file'),400
    try:raw=_xlsx_rows(f.read())
    except Exception:return jsonify(error='Unable to read XLSX'),400
    if len(raw)>2000:return jsonify(error='Maximum 2000 rows'),400
    groups=_reconcile_groups(u);external={}
    for ts in groups.values():
        for t in ts:
            if t.get('external_import_id'):external.setdefault(str(t['external_import_id']),[]).append(t)
    out=[];seen=set()
    for i,r in enumerate(raw,2):
        code=str(r.get('Project Code','')).strip();name=str(r.get('Task Name','')).strip();eid=str(r.get('Task ID') or r.get('External Task ID') or '').strip();label=str(r.get('Depends On','')).strip()
        key=_import_task_key(code,name);matches=external.get(eid,[]) if eid else groups.get(key,[])
        errors=[]
        if not name or not code:errors.append('Project Code and Task Name required')
        if eid and len(matches)==0:errors.append('External Task ID not found; no task will be created')
        if len(matches)==0:errors.append('Existing task not found')
        if len(matches)>1:errors.append('Choose the exact existing task')
        if key in seen:errors.append('Repeated task row in spreadsheet')
        seen.add(key)
        depkey=_import_dep_key(label,code)
        preds=groups.get(depkey,[]) if depkey else []
        if label and not preds:errors.append('Predecessor not found')
        if label and len(preds)>1:errors.append('Choose the exact predecessor')
        out.append({'row':i,'project_code':code,'name':name,'external_import_id':eid,'depends_on_label':label,'target_id':matches[0]['id'] if len(matches)==1 else '', 'predecessor_id':preds[0]['id'] if len(preds)==1 else '', 'target_options':[{'id':t['id'],'status':t.get('status'),'due_date':t.get('due_date'),'created_at':t.get('created_at')} for t in matches], 'predecessor_options':[{'id':t['id'],'status':t.get('status'),'due_date':t.get('due_date'),'created_at':t.get('created_at')} for t in preds], 'errors':errors})
    return jsonify(rows=out,dependency_count=sum(bool(x['depends_on_label']) for x in out),ambiguous=sum(bool(x['errors']) for x in out))

@app.post('/api/task-reconcile/commit')
def task_reconcile_commit():
    u,e=require_user(True)
    if e:return e
    d=body();items=d.get('rows') or []
    if not items or len(items)>2000:return jsonify(error='Invalid batch'),400
    groups=_reconcile_groups(u);alltasks={t['id']:t for ts in groups.values() for t in ts}
    changes={};external_updates={};seen=set()
    for x in items:
        key=_import_task_key(x.get('project_code'),x.get('name'));target=str(x.get('target_id') or '');dep=str(x.get('predecessor_id') or '');label=str(x.get('depends_on_label') or '').strip();eid=str(x.get('external_import_id') or '').strip()
        if key in seen:return jsonify(error='Duplicate spreadsheet row'),409
        seen.add(key)
        if target not in {t['id'] for t in groups.get(key,[])}:return jsonify(error='Target no longer matches spreadsheet: '+str(x.get('name'))),409
        if label:
            dk=_import_dep_key(label,x.get('project_code'))
            if dep not in {t['id'] for t in groups.get(dk,[])}:return jsonify(error='Predecessor selection invalid: '+label),409
            if dep==target:return jsonify(error='Self dependency detected'),409
        else:dep=None
        if eid:
            for t in alltasks.values():
                if t.get('external_import_id')==eid and t['id']!=target:return jsonify(error='External Task ID already assigned to a different task'),409
            if eid in external_updates and external_updates[eid]!=target:return jsonify(error='Duplicate external Task ID in spreadsheet'),409
            external_updates[eid]=target
        changes[target]=dep
    graph={tid:(changes[tid] if tid in changes else t.get('depends_on')) for tid,t in alltasks.items()}
    for tid in changes:
        seen_ids=set();cur=tid
        while cur:
            if cur in seen_ids:return jsonify(error='Circular dependency detected; no updates applied'),409
            seen_ids.add(cur);cur=graph.get(cur)
    # D1 batch: atomic all-or-nothing, including stable external IDs.
    stmts=[]
    for x in items:
        tid=str(x['target_id']);dep=changes[tid];eid=str(x.get('external_import_id') or '').strip()
        if eid:stmts.append(env().DB.prepare('UPDATE tasks SET depends_on=?,external_import_id=? WHERE id=? AND owner_id=?').bind(dep,eid,tid,alltasks[tid]['owner_id']))
        else:stmts.append(env().DB.prepare('UPDATE tasks SET depends_on=? WHERE id=? AND owner_id=?').bind(dep,tid,alltasks[tid]['owner_id']))
    run_sync(env().DB.batch(stmts))
    return jsonify(updated=len(items),dependencies=sum(bool(v) for v in changes.values()),created=0,deleted=0)

@app.post('/api/import-xlsx/preview')
def import_xlsx_preview():
    u,e=require_user(True)
    if e:return e
    kind=str(request.form.get('kind','')); f=request.files.get('file')
    if kind not in ('projects','tasks') or not f:return jsonify(error='Choose a valid JWorks Excel template.'),400
    try: raw=_xlsx_rows(f.read())
    except Exception as exc:return jsonify(error='Could not read this .xlsx file. Use the current JWorks import template. '+str(exc)),400
    owners=company_user_ids(u)
    codes={str(x.get('project_code') or '').casefold():x['id'] for x in rows('SELECT id,project_code FROM projects WHERE owner_id IN ('+','.join(['?']*len(owners))+')',*owners) if x.get('project_code')}
    existing=rows('SELECT t.id,t.name,p.project_code,t.depends_on FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.owner_id IN ('+','.join(['?']*len(owners))+')',*owners)
    existing_keys={}
    for t in existing:existing_keys.setdefault(_import_task_key(t['project_code'],t['name']),[]).append(t['id'])
    out=[]
    for idx,r in enumerate(raw,2):
        if kind=='projects':
            x={'row':idx,'name':r.get('Project Name',''),'project_code':r.get('Project Code',''),'description':r.get('Description',''),'status':_norm_status(r.get('Status'),kind),'priority':r.get('Priority',''),'start_date':r.get('Start Date',''),'end_date':r.get('Target Date',''),'estimated_cost':r.get('Budget','') or 0,'notes':r.get('Notes',''),'errors':[]}
            if not x['name']:x['errors'].append('Project Name is required')
            if x['project_code'] and x['project_code'].casefold() in codes:x['errors'].append('Project Code already exists')
        else:
            code=r.get('Project Code','')
            x={'row':idx,'name':r.get('Task Name',''),'project_code':code,'description':r.get('Description',''),'status':_norm_status(r.get('Status'),kind),'priority':str(r.get('Priority','medium') or 'medium').lower(),'start_date':r.get('Start Date',''),'due_date':r.get('Due Date',''),'notes':r.get('Notes',''),'assignee':r.get('Assignee',''),'estimated_hours':r.get('Estimated Hours','') or 0,'phase_name':r.get('Phase',''),'depends_on_label':r.get('Depends On',''),'project_id':codes.get(code.casefold()) if code else None,'errors':[]}
            if not x['name']:x['errors'].append('Task Name is required')
            if code and not x['project_id']:x['errors'].append('Project Code does not match an existing project')
        out.append(x)
    dep_count=0
    if kind=='tasks':
        incoming={}
        for x in out:incoming.setdefault(_import_task_key(x['project_code'],x['name']),[]).append(x)
        for x in out:
            k=_import_task_key(x['project_code'],x['name'])
            if len(incoming[k])>1:x['errors'].append('Duplicate task name in this project; use unique names')
            if len(existing_keys.get(k,[]))>1:x['errors'].append('Multiple existing tasks share this project and name')
            if len(existing_keys.get(k,[]))==1:x['existing_id']=existing_keys[k][0]
            dkey=_import_dep_key(x.get('depends_on_label'),x['project_code'])
            if dkey:
                dep_count+=1;x['dependency_key']=list(dkey)
                if dkey==k:x['errors'].append('Task cannot depend on itself')
                elif len(incoming.get(dkey,[])) + len(existing_keys.get(dkey,[]))==0:x['errors'].append('Predecessor not found: '+x['depends_on_label'])
                elif len(incoming.get(dkey,[]))>1 or len(existing_keys.get(dkey,[]))>1:x['errors'].append('Ambiguous predecessor: '+x['depends_on_label'])
        # Detect cycles in the incoming dependency graph, including existing tasks that will be updated.
        graph={_import_task_key(x['project_code'],x['name']):tuple(x['dependency_key']) for x in out if x.get('dependency_key')}
        def cycle(k,seen):
            if k in seen:return True
            return k in graph and cycle(graph[k],seen|{k})
        for x in out:
            k=_import_task_key(x['project_code'],x['name'])
            if cycle(k,set()):x['errors'].append('Circular dependency detected')
    return jsonify(kind=kind,rows=out,dependency_count=dep_count,valid_count=sum(not x['errors'] for x in out),error_count=sum(bool(x['errors']) for x in out))

@app.post('/api/import-xlsx/commit')
def import_xlsx_commit():
    u,e=require_user(True)
    if e:return e
    d=body();kind=d.get('kind');items=d.get('rows') or []
    if kind not in ('projects','tasks'):return jsonify(error='Invalid import type'),400
    if len(items)>2000:return jsonify(error='Import batches are limited to 2000 rows'),400
    if any(x.get('errors') for x in items):return jsonify(error='Resolve validation errors before importing'),400
    owners=company_user_ids(u)
    codes={str(x.get('project_code') or '').casefold():x['id'] for x in rows('SELECT id,project_code FROM projects WHERE owner_id IN ('+','.join(['?']*len(owners))+')',*owners) if x.get('project_code')}
    if kind=='projects':
        seen=set()
        for x in items:
            code=str(x.get('project_code') or '').casefold()
            if not x.get('name') or (code and (code in codes or code in seen)):return jsonify(error='Duplicate or invalid project code; preview again'),409
            seen.add(code)
        for x in items:
            data={k:x.get(k) for k in ['name','project_code','description','status','start_date','end_date','estimated_cost','notes']};data['created_at']=now();insert_named('projects',str(u.id),PROJECT_FIELDS,data)
        return jsonify(count=len(items),dependency_count=0)
    existing=rows('SELECT t.id,t.name,p.project_code,t.depends_on FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.owner_id IN ('+','.join(['?']*len(owners))+')',*owners)
    bykey={}
    for t in existing:bykey.setdefault(_import_task_key(t['project_code'],t['name']),[]).append(t['id'])
    incoming={}
    for x in items:
        k=_import_task_key(x.get('project_code'),x.get('name'))
        if not x.get('name') or not codes.get(k[0]) or k in incoming or len(bykey.get(k,[]))>1:return jsonify(error='Duplicate task, missing project, or ambiguous existing task; preview again'),409
        incoming[k]=x
    for k,x in incoming.items():
        dep=_import_dep_key(x.get('depends_on_label'),x.get('project_code'))
        if dep and dep not in incoming and len(bykey.get(dep,[]))!=1:return jsonify(error='Missing or ambiguous dependency for '+x['name']+'; preview again'),409
        if dep==k:return jsonify(error='Self dependency is not permitted'),409
    graph={k:_import_dep_key(x.get('depends_on_label'),x.get('project_code')) for k,x in incoming.items()}
    def cyclic(k,seen):
        if k in seen:return True
        nxt=graph.get(k)
        return bool(nxt and nxt in graph and cyclic(nxt,seen|{k}))
    if any(cyclic(k,set()) for k in graph):return jsonify(error='Circular dependency detected; no rows imported'),409
    ids={k:v[0] for k,v in bykey.items() if len(v)==1};created=0;updated=0
    for k,x in incoming.items():
        data={f:x.get(f) for f in ['name','start_date','due_date','status','priority','notes','assignee','estimated_hours']};data['project_id']=codes[k[0]]
        if k in ids:
            patch_named('tasks',ids[k],str(u.id),TASK_FIELDS,data);updated+=1
        else:
            data['created_at']=now();ids[k]=insert_named('tasks',str(u.id),TASK_FIELDS,data);created+=1
    linked=0
    for k,x in incoming.items():
        dep=graph[k]
        if dep:
            q('UPDATE tasks SET depends_on=? WHERE id=?',ids[dep],ids[k]);linked+=1
    return jsonify(count=created,updated=updated,dependency_count=linked)

@app.put('/api/preferences')
def preferences_put():
    u,e=require_user(True)
    if e:return e
    settings=body().get('settings') or {}
    q('INSERT INTO user_preferences(user_id,settings_json,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET settings_json=excluded.settings_json,updated_at=excluded.updated_at',str(val(u,'id','')),json.dumps(settings),now())
    return jsonify(ok=True)

@app.post('/api/public-inquiry')
def public_inquiry():
    d=body(); email=str(d.get('email','')).strip(); subject=str(d.get('subject','')).strip(); message=str(d.get('message','')).strip()
    if not email or not subject or not message:return jsonify(error='Email, subject and message are required'),400
    ident=uid(); number='WEB-'+datetime.now(timezone.utc).strftime('%y%m%d')+'-'+ident[:5].upper()
    q('INSERT INTO public_inquiries(id,inquiry_number,name,email,category,subject,message,status,created_at) VALUES(?,?,?,?,?,?,?,?,?)',ident,number,str(d.get('name','')),email,str(d.get('category','General')),subject,message,'open',now())
    sent=False
    try:
        owner=first("SELECT support_email FROM companies WHERE login_code='JWORKS-OWNER'"); dest=str(val(owner,'support_email','')).strip()
        if dest: sent=bool(ai_service_call('/support-email',{'to':dest,'subject':'JWorks Website '+number+' — '+subject,'text':'From: '+str(d.get('name',''))+' <'+email+'>\nCategory: '+str(d.get('category','General'))+'\n\n'+message}).get('ok'))
    except Exception: pass
    return jsonify(ok=True,inquiry_number=number,email_sent=sent)



# ===== JWorks V12.1 Growth + Implementation Center =====
@app.get('/api/implementations')
def implementations_get_v121():
    u,e=require_user()
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    return jsonify(items=rows('SELECT * FROM implementations ORDER BY updated_at DESC'))

@app.post('/api/implementations')
def implementations_post_v121():
    u,e=require_user(True)
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    d=body(); name=str(d.get('company_name','')).strip()
    if not name:return jsonify(error='Company name is required'),400
    ident=uid(); ts=now(); source=str(d.get('source_platform','excel'))
    q('INSERT INTO implementations(id,company_id,company_name,source_platform,status,progress,owner_notes,config_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',ident,str(d.get('company_id','')),name,source,'discovery',0,'','{}',ts,ts)
    steps=[('discovery','Discovery'),('configuration','Workspace Configuration'),('migration','Data Migration'),('users','User Setup'),('validation','Validation'),('training','Training'),('golive','Go-Live'),('review','30-Day Review')]
    for i,(k,t) in enumerate(steps):q('INSERT INTO implementation_steps(id,implementation_id,step_key,title,status,sort_order,updated_at) VALUES(?,?,?,?,?,?,?)',uid(),ident,k,t,'pending',i,ts)
    return jsonify(ok=True,id=ident)

@app.get('/api/implementations/<idv>')
def implementation_detail_v121(idv):
    u,e=require_user()
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    x=first('SELECT * FROM implementations WHERE id=?',idv)
    if not x:return jsonify(error='Implementation not found'),404
    return jsonify(item=x,steps=rows('SELECT * FROM implementation_steps WHERE implementation_id=? ORDER BY sort_order',idv),profiles=rows('SELECT * FROM migration_profiles WHERE implementation_id=? ORDER BY updated_at DESC',idv))

@app.patch('/api/implementations/<idv>/step/<stepid>')
def implementation_step_patch_v121(idv,stepid):
    u,e=require_user(True)
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    d=body(); st=str(d.get('status','pending')); q('UPDATE implementation_steps SET status=?,notes=?,updated_at=? WHERE id=? AND implementation_id=?',st,str(d.get('notes','')),now(),stepid,idv)
    allsteps=rows('SELECT status FROM implementation_steps WHERE implementation_id=?',idv); done=sum(1 for x in allsteps if x.get('status')=='done'); prog=round(done/max(1,len(allsteps))*100)
    q('UPDATE implementations SET progress=?,updated_at=? WHERE id=?',prog,now(),idv);return jsonify(ok=True,progress=prog)

@app.post('/api/migration-profile')
def migration_profile_post_v121():
    u,e=require_user(True)
    if e:return e
    if not platform_owner(u):return jsonify(error='JWorks Platform Owner access required'),403
    d=body(); ident=uid(); ts=now(); q('INSERT INTO migration_profiles(id,implementation_id,source_platform,name,mapping_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',ident,str(d.get('implementation_id','')),str(d.get('source_platform','excel')),str(d.get('name','Saved mapping')),json.dumps(d.get('mapping') or {}),ts,ts);return jsonify(ok=True,id=ident)



# ===== JWorks V12 support =====
@app.get('/api/support-tickets')
def support_tickets_get():
    u,e=require_user()
    if e:return e
    return jsonify(tickets=rows('SELECT id,ticket_number,subject,category,priority,status,created_at FROM support_tickets WHERE company_id=? ORDER BY created_at DESC LIMIT 100',user_company(u)))

@app.get('/api/support-tickets/<ticket_id>')
def support_ticket_detail_get(ticket_id):
    u,e=require_user()
    if e:return e
    ticket=first('SELECT id,ticket_number,subject,category,priority,status,description,created_at,updated_at FROM support_tickets WHERE id=? AND company_id=?',ticket_id,user_company(u))
    if not ticket:return jsonify(error='Ticket not found'),404
    return jsonify(ticket={k:val(ticket,k,'') for k in ['id','ticket_number','subject','category','priority','status','description','created_at','updated_at']})

@app.post('/api/support-tickets')
def support_tickets_post():
    u,e=require_user(True)
    if e:return e
    d=body(); subject=str(d.get('subject','')).strip(); desc=str(d.get('description','')).strip()
    if not subject or not desc:return jsonify(error='Subject and description are required'),400
    ts=now(); ident=uid(); number='JW-'+datetime.now(timezone.utc).strftime('%y%m%d')+'-'+ident[:5].upper()
    q('INSERT INTO support_tickets(id,ticket_number,company_id,user_id,subject,category,priority,description,diagnostics,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',ident,number,user_company(u),str(val(u,'id','')),subject,str(d.get('category','General')),str(d.get('priority','Normal')),desc,str(d.get('diagnostics','')),'open',ts,ts)
    email_sent=False
    try:
        c=first('SELECT support_email,name FROM companies WHERE id=?',user_company(u)); dest=str(val(c,'support_email','')).strip()
        if dest:
            er=ai_service_call('/support-email',{'to':dest,'subject':'JWorks Support '+number+' — '+subject,'text':'Company: '+str(val(c,'name',''))+'\nTicket: '+number+'\nPriority: '+str(d.get('priority','Normal'))+'\n\n'+desc})
            email_sent=bool(er.get('ok'))
    except Exception: pass
    return jsonify(ok=True,ticket_number=number,email_sent=email_sent)

# ===== JWorks V12.2.1 Project Lab + Demo Workspace =====
def _ensure_demo_table():
    q("CREATE TABLE IF NOT EXISTS demo_records (id TEXT PRIMARY KEY, company_id TEXT NOT NULL, owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, demo_set TEXT NOT NULL DEFAULT 'northstar-v1', created_at TEXT NOT NULL)")
    q("CREATE INDEX IF NOT EXISTS idx_demo_company ON demo_records(company_id,demo_set)")

def _demo_mark(company_id,owner_id,kind,eid):
    q('INSERT OR REPLACE INTO demo_records(id,company_id,owner_id,entity_type,entity_id,demo_set,created_at) VALUES(?,?,?,?,?,?,?)',uid(),company_id,owner_id,kind,eid,'northstar-v1',now())

def _clear_demo(company_id,owner_id):
    _ensure_demo_table()
    marks=rows('SELECT entity_type,entity_id FROM demo_records WHERE company_id=? AND owner_id=?',company_id,owner_id)
    order=['approvals','procurement','decisions','meetings','issues','costs','milestones','tasks','projects']
    allowed=set(order)
    for kind in order:
        for m in marks:
            if m['entity_type']==kind and kind in allowed:q(f'DELETE FROM {kind} WHERE id=? AND owner_id=?',m['entity_id'],owner_id)
    q('DELETE FROM demo_records WHERE company_id=? AND owner_id=?',company_id,owner_id)

def _seed_demo(u):
    _ensure_demo_table()
    owner=str(val(u,'id','')); company=user_company(u); _clear_demo(company,owner); ts=now()
    projects=[
      ('NS-101','North Campus Expansion','active','2026-06-01','2027-08-30',4800000,2180000,5050000,'Construction underway; vendor award is pressuring the mobilization path.'),
      ('NS-204','Warehouse Automation Upgrade','active','2026-08-15','2027-03-31',1250000,520000,1295000,'Controls and integration upgrade with staged validation.'),
      ('NS-310','ERP Modernization','active','2026-04-01','2027-05-15',780000,455000,865000,'Data migration dependency has slipped and requires recovery planning.'),
      ('NS-415','Regional Office Renovation','active','2026-09-01','2027-02-28',425000,126000,418000,'Renovation progressing within approved budget.'),
      ('NS-522','Production Line Expansion','planning','2026-11-01','2027-10-30',2100000,0,2100000,'Business case and capital approval in progress.'),
      ('NS-608','Energy Efficiency Program','active','2026-05-15','2027-01-31',650000,302000,628000,'Lighting and controls packages progressing ahead of plan.'),
      ('NS-714','Customer Portal Launch','active','2026-07-01','2026-12-18',310000,248000,352000,'Release is at risk due to unresolved acceptance defects.'),
      ('NS-088','Distribution Study','complete','2026-01-10','2026-06-20',185000,179500,179500,'Completed planning study used to prioritize future investments.')]
    pids={}
    for code,name,status,sd,ed,budget,actual,forecast,desc in projects:
        pid=uid();pids[code]=pid;q('INSERT INTO projects(id,owner_id,name,description,start_date,end_date,status,estimated_cost,actual_cost,created_at,project_code,forecast_cost,contingency,notes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',pid,owner,name,desc,sd,ed,status,budget,actual,ts,code,forecast,budget*.08,'DEMO · Northstar Industries');_demo_mark(company,owner,'projects',pid)
    tasksets={
      'NS-101':[('Finalize structural package','done',100,'2026-09-18','high'),('Award mechanical package','in_progress',70,'2026-10-09','critical'),('Mobilize mechanical contractor','todo',0,'2026-10-19','critical'),('Complete level 1 rough-in','todo',0,'2026-11-20','high')],
      'NS-204':[('Panel fabrication','done',100,'2026-09-25','high'),('PLC integration testing','in_progress',65,'2026-10-02','high'),('Site acceptance test','todo',0,'2026-10-23','high')],
      'NS-310':[('Clean legacy data','in_progress',55,'2026-09-30','critical'),('Migration rehearsal','todo',0,'2026-10-14','critical'),('Department validation','todo',0,'2026-10-28','high')],
      'NS-415':[('Demolition','done',100,'2026-09-22','medium'),('Interior framing','in_progress',80,'2026-10-12','medium'),('Electrical rough-in','in_progress',60,'2026-10-16','medium')],
      'NS-522':[('Finalize business case','in_progress',75,'2026-10-20','high'),('Capital approval','todo',0,'2026-11-03','high')],
      'NS-608':[('Lighting package','done',100,'2026-09-12','medium'),('Controls optimization','in_progress',85,'2026-10-16','medium')],
      'NS-714':[('UAT defect correction','in_progress',45,'2026-09-28','critical'),('Security acceptance','todo',0,'2026-10-15','high'),('Release readiness','todo',0,'2026-11-02','high')],
      'NS-088':[('Final study report','done',100,'2026-06-15','medium')]}
    for code,items in tasksets.items():
      prev=None
      for name,status,prog,due,pri in items:
        tid=uid();q('INSERT INTO tasks(id,project_id,owner_id,name,due_date,status,priority,notes,depends_on,created_at,progress,duration_days,dependency_type) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',tid,pids[code],owner,name,due,status,pri,'DEMO task',prev,ts,prog,5,'FS');_demo_mark(company,owner,'tasks',tid);prev=tid
    extras=[
      ('milestones','NS-101',('Mechanical mobilization','2026-10-19',0)),('milestones','NS-204',('Site acceptance','2026-10-23',0)),('milestones','NS-714',('Production release','2026-12-18',0)),
      ('issues','NS-101',('Vendor award threatens mobilization','risk','high','open','Procurement Lead','2026-10-09','Award must be complete to protect critical path.')),
      ('issues','NS-310',('Legacy data cleansing behind plan','issue','high','open','ERP Lead','2026-10-10','Migration rehearsal cannot start with current defect backlog.')),
      ('issues','NS-714',('Acceptance defect backlog','issue','critical','open','Product Lead','2026-10-12','Release confidence is falling.')),
      ('approvals','NS-101',('procurement','Mechanical package award','Approval required before contractor mobilization.','pending',640000,10)),
      ('procurement','NS-101',('Mechanical package','Apex Mechanical','evaluation','2026-09-15','', '2026-10-19',640000,'Three bids received; recommendation awaiting approval.')),
      ('meetings','NS-310',('ERP Recovery Meeting','2026-10-05','PM, Data Lead, Finance','Data cleansing remains behind plan. Owners agreed to daily defect burn-down.','Protect rehearsal date; add daily recovery huddle.')),
      ('decisions','NS-204',('D-014','Stage commissioning by zone','Commission zones independently to protect production availability.','approved','Steering Committee','2026-09-29'))]
    for kind,code,data in extras:
      eid=uid();pid=pids[code]
      if kind=='milestones':q('INSERT INTO milestones(id,project_id,owner_id,title,due_date,done) VALUES(?,?,?,?,?,?)',eid,pid,owner,*data)
      elif kind=='issues':q('INSERT INTO issues(id,project_id,owner_id,title,kind,severity,status,owner_name,due_date,notes,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',eid,pid,owner,*data,ts)
      elif kind=='approvals':q('INSERT INTO approvals(id,project_id,owner_id,kind,title,description,status,amount,schedule_days,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',eid,pid,owner,*data,ts)
      elif kind=='procurement':q('INSERT INTO procurement(id,project_id,owner_id,item,vendor,status,rfq_date,po_number,delivery_date,amount,notes,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',eid,pid,owner,*data,ts)
      elif kind=='meetings':q('INSERT INTO meetings(id,project_id,owner_id,title,meeting_date,attendees,notes,decisions,created_at) VALUES(?,?,?,?,?,?,?,?,?)',eid,pid,owner,*data,ts)
      elif kind=='decisions':q('INSERT INTO decisions(id,project_id,owner_id,decision_no,title,decision,status,decided_by,decision_date,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',eid,pid,owner,*data,ts)
      _demo_mark(company,owner,kind,eid)
    return len(projects)

@app.get('/api/demo-workspace')
def demo_workspace_status_v122():
    u,e=require_user()
    if e:return e
    _ensure_demo_table()
    n=first('SELECT COUNT(*) n FROM demo_records WHERE company_id=? AND owner_id=?',user_company(u),str(val(u,'id','')))
    return jsonify(loaded=int(val(n,'n',0))>0,records=int(val(n,'n',0)),demo_set='northstar-v1')

@app.post('/api/demo-workspace/load')
def demo_workspace_load_v122():
    u,e=require_user(True)
    if e:return e
    if str(val(u,'role','')) not in ('platform_owner','admin'):return jsonify(error='Admin access required'),403
    return jsonify(ok=True,projects=_seed_demo(u))

@app.post('/api/demo-workspace/reset')
def demo_workspace_reset_v122():
    u,e=require_user(True)
    if e:return e
    if str(val(u,'role','')) not in ('platform_owner','admin'):return jsonify(error='Admin access required'),403
    return jsonify(ok=True,projects=_seed_demo(u))

@app.post('/api/demo-workspace/clear')
def demo_workspace_clear_v122():
    u,e=require_user(True)
    if e:return e
    if str(val(u,'role','')) not in ('platform_owner','admin'):return jsonify(error='Admin access required'),403
    _clear_demo(user_company(u),str(val(u,'id','')));return jsonify(ok=True)

Default=wsgi.entrypoint(app)


# v14.2 field report attachments: small files stored in D1 as base64 text.
# Limits prevent unbounded database growth; future releases can migrate to R2.
@app.get('/api/field-report-files')
def jw142_files_list():
    u,e=require_user(True)
    if e:return e
    return jsonify(files=rows('SELECT f.id,f.report_id,f.name,f.mime,f.size,f.created_at FROM field_report_files f JOIN field_reports r ON r.id=f.report_id WHERE r.owner_id=? ORDER BY f.created_at DESC',str(u.id)))

@app.post('/api/field-report-files')
def jw142_files_create():
    import base64
    u,e=require_user(True)
    if e:return e
    d=body(); rid=str(d.get('report_id',''))
    report=first('SELECT id,project_id FROM field_reports WHERE id=? AND owner_id=?',rid,str(u.id))
    if not report:return jsonify(error='Report not found'),404
    name=str(d.get('name',''))[:180].strip();mime=str(d.get('mime',''))
    if not name or mime not in ('image/jpeg','image/png','image/webp','application/pdf','text/plain'):return jsonify(error='Unsupported file type'),400
    raw=str(d.get('data',''))
    if len(raw)>1400000:return jsonify(error='File exceeds 1 MB'),413
    try: decoded=base64.b64decode(raw,validate=True)
    except Exception:return jsonify(error='Invalid file data'),400
    if not decoded or len(decoded)>1048576:return jsonify(error='File exceeds 1 MB'),413
    signatures={'image/jpeg':decoded.startswith(b'\xff\xd8\xff'),'image/png':decoded.startswith(b'\x89PNG\r\n\x1a\n'),'image/webp':decoded.startswith(b'RIFF') and decoded[8:12]==b'WEBP','application/pdf':decoded.startswith(b'%PDF-'),'text/plain':b'\x00' not in decoded}
    if not signatures[mime]:return jsonify(error='File content does not match type'),400
    n=first('SELECT COUNT(*) AS n FROM field_report_files WHERE report_id=?',rid)
    if int(val(n,'n',0) or 0)>=5:return jsonify(error='Maximum 5 files per report'),409
    fid=uid();q('INSERT INTO field_report_files(id,report_id,owner_id,name,mime,size,data,created_at) VALUES(?,?,?,?,?,?,?,?)',fid,rid,str(u.id),name,mime,len(decoded),raw,now())
    return jsonify(id=fid)

@app.get('/api/field-report-files/<fid>')
def jw142_files_download(fid):
    u,e=require_user(True)
    if e:return e
    f=first('SELECT f.name,f.mime,f.data FROM field_report_files f JOIN field_reports r ON r.id=f.report_id WHERE f.id=? AND r.owner_id=?',fid,str(u.id))
    if not f:return jsonify(error='Attachment not found'),404
    return jsonify(name=val(f,'name'),mime=val(f,'mime'),data=val(f,'data'))


# Private REYLEX Company HQ adapter. This named entrypoint is not mounted on Flask
# or routable from the public internet. Bind only from the authenticated HQ Worker.
from workers import WorkerEntrypoint, Response as _HQResponse
from urllib.parse import urlsplit
from js import Array as _JSArray

_HQ_ROLES = ('admin', 'manager', 'user', 'viewer')
_HQ_ID = re.compile(r'[A-Za-z0-9_-]{2,64}\Z')
_HQ_EMAIL = re.compile(r'[^\s@]+@[^\s@]+\.[^\s@]+\Z')
_HQ_USERNAME = re.compile(r'[A-Za-z0-9._-]{3,64}\Z')

class _HQError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message

def _hq_str(d,key,minimum,maximum):
    raw=d.get(key)
    if not isinstance(raw,str) or not minimum<=len(raw.strip())<=maximum:
        raise _HQError(400,'Invalid '+key)
    return raw.strip()

def _hq_user(d,role):
    if not isinstance(d,dict):raise _HQError(400,'Invalid user')
    name=_hq_str(d,'name',1,120)
    username=_hq_str(d,'username',3,64)
    email=_hq_str(d,'email',3,254)
    if not _HQ_USERNAME.fullmatch(username) or not _HQ_EMAIL.fullmatch(email) or role not in _HQ_ROLES:
        raise _HQError(400,'Invalid username, email or role')
    return name,username,email,_hq_password(d.get('password'))

def _hq_password(raw):
    if not isinstance(raw,str) or not 12<=len(raw)<=128 or not raw.strip():
        raise _HQError(400,'Use a strong password of 12 to 128 characters')
    return hash_password(raw)

def _hq_company(d):
    name=_hq_str(d,'name',2,120); plan=_hq_str(d,'plan',1,64); seats=d.get('seat_limit')
    if type(seats) is not int or not 1<=seats<=10000:
        raise _HQError(400,'Seat limit must be a whole number between 1 and 10000')
    return name,plan,seats

def _hq_response(data,status=200):
    return _HQResponse(json.dumps(data),status=status,headers={'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'})

class _HQHandler:
    def __init__(self,env):
        self.env = env

    async def fetch(self, req):
        try:
            url=urlsplit(str(req.url)); actor=req.headers.get('X-Reylex-Actor')
            if (url.scheme,url.netloc)!=('https','jworks.hq.internal') or url.query or not isinstance(actor,str) or not 1<=len(actor)<=254:
                raise _HQError(404,'Not found')
            d={}
            method=str(req.method)
            if method in ('POST','PATCH'):
                ct=str(req.headers.get('Content-Type') or '').split(';',1)[0].strip().lower()
                if ct!='application/json':raise _HQError(415,'Provide a JSON body')
                try:
                    raw=await req.text()
                    if len(raw)>10000:raise _HQError(413,'Request too large')
                    d=json.loads(raw)
                    if not isinstance(d,dict):raise ValueError()
                except _HQError:raise
                except Exception:raise _HQError(400,'Invalid JSON body')
            data,status=await self._route(method,url.path,d,actor)
            return _hq_response(data,status)
        except _HQError as error:
            return _hq_response({'error':error.message},error.status)
        except Exception as exc:
            msg=str(exc)
            if 'UNIQUE constraint failed' in msg:
                return _hq_response({'error':'That company login code or username is already in use.'},409)
            if 'NOT NULL constraint failed: company_memberships.role' in msg or 'NOT NULL constraint failed: companies.name' in msg:
                return _hq_response({'error':'The requested change exceeds the available seats.'},409)
            if 'NOT NULL constraint failed: company_memberships.status' in msg:
                return _hq_response({'error':'Keep at least one active administrator in this company.'},409)
            if 'NOT NULL constraint failed: users.password_hash' in msg:
                return _hq_response({'error':'Reset this shared account in the JWorks owner console.'},409)
            return _hq_response({'error':'JWorks couldn’t complete this request.'},503)

    def _stmt(self,sql,*args):
        return self.env.DB.prepare(sql).bind(*args)

    async def _rows(self,sql,*args):
        r=await self._stmt(sql,*args).all()
        return [dict(py(v)) for v in py(r.results)]

    async def _one(self,sql,*args):
        return await self._stmt(sql,*args).first()

    async def _batch(self,*statements):
        arr=_JSArray.new()
        for sql,args in statements:
            arr.push(self._stmt(sql,*args))
        await self.env.DB.batch(arr)

    def _audit(self,actor,action,kind,idv):
        return ('INSERT INTO platform_audit(id,actor_user_id,action,target_type,target_id,detail,created_at) VALUES(?,?,?,?,?,?,?)',(uid(),'company-hq:'+actor,action,kind,idv,'REYLEX Company HQ',now()))

    def _profile(self,cid,uidv,name,email):
        return ('INSERT INTO company_hq_user_profiles(company_id,user_id,name,email) VALUES(?,?,?,?)',(cid,uidv,name,email))

    async def _route(self,method,path,d,actor):
        code_clause="WHERE c.login_code<>'JWORKS-OWNER'"
        if path=='/companies':
            if method=='GET':
                return {'companies':await self._rows("SELECT c.id,c.login_code,c.name,c.plan,c.seat_limit,(SELECT count(*) FROM company_memberships m WHERE m.company_id=c.id AND m.status='active') active_users FROM companies c "+code_clause+" ORDER BY c.name,c.id")},200
            if method=='POST':
                code=_hq_str(d,'id',2,64).upper()
                if not _HQ_ID.fullmatch(code) or code=='JWORKS-OWNER':
                    raise _HQError(400,'Invalid or reserved company login code')
                name,plan,seats=_hq_company(d)
                an,au,ae,aph=_hq_user(d.get('administrator'),'admin')
                cid,aid,ts=uid(),uid(),now()
                await self._batch(
                    ('INSERT INTO companies(id,login_code,name,status,plan,seat_limit,created_at) VALUES(?,?,?,?,?,?,?)',(cid,code,name,'active',plan,seats,ts)),
                    ('INSERT INTO subscriptions(id,company_id,status,plan,seat_limit,starts_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)',(uid(),cid,'active',plan,seats,ts,ts,ts)),
                    ('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',(aid,au,aph,ts)),
                    ('INSERT INTO company_memberships(company_id,user_id,role,status,created_at) VALUES(?,?,?,?,?)',(cid,aid,'admin','active',ts)),
                    self._profile(cid,aid,an,ae),self._audit(actor,'company.created','company',cid))
                return {'id':cid,'login_code':code,'user_id':aid},201
            raise _HQError(405,'Method not allowed')
        parts=path.split('/')
        if len(parts) not in (3,4,5) or parts[:2]!=['','companies'] or not _HQ_ID.fullmatch(parts[2]) or (len(parts)>3 and parts[3]!='users'):
            raise _HQError(404,'Not found')
        cid=parts[2]
        c=await self._one("SELECT id FROM companies WHERE id=? AND login_code<>'JWORKS-OWNER'",cid)
        if not c:raise _HQError(404,'Company not found')
        if len(parts)==3 and method=='PATCH':
            name,plan,seats=_hq_company(d)
            await self._batch(
                ("UPDATE companies SET name=CASE WHEN (SELECT count(*) FROM company_memberships WHERE company_id=? AND status='active') <= ? THEN ? ELSE NULL END,plan=?,seat_limit=? WHERE id=?", (cid,seats,name,plan,seats,cid)),
                ('UPDATE subscriptions SET plan=?,seat_limit=?,updated_at=? WHERE company_id=?',(plan,seats,now(),cid)),
                self._audit(actor,'company.updated','company',cid))
            return {'ok':True},200
        if len(parts)==4:
            if method=='GET':
                found=await self._rows("SELECT u.id,u.username,COALESCE(p.name,u.username) name,p.email,m.role,m.status FROM users u JOIN company_memberships m ON m.user_id=u.id LEFT JOIN company_hq_user_profiles p ON p.company_id=m.company_id AND p.user_id=m.user_id WHERE m.company_id=? ORDER BY u.username",cid)
                for item in found:item['active']=item.pop('status')=='active'
                return {'users':found},200
            if method=='POST':
                name,username,email,pw=_hq_user(d,d.get('role'))
                i,ts=uid(),now()
                await self._batch(
                    ('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',(i,username,pw,ts)),
                    ("INSERT INTO company_memberships(company_id,user_id,role,status,created_at) VALUES(?,?,CASE WHEN (SELECT count(*) FROM company_memberships WHERE company_id=? AND status='active') < (SELECT seat_limit FROM companies WHERE id=?) THEN ? ELSE NULL END,'active',?)",(cid,i,cid,cid,d['role'],ts)),
                    self._profile(cid,i,name,email),self._audit(actor,'user.created','user',i))
                return {'id':i},201
        if len(parts)==5 and method=='PATCH' and _HQ_ID.fullmatch(parts[4]):
            i=parts[4]; role=d.get('role'); active=d.get('active')
            if role not in _HQ_ROLES or not isinstance(active,bool):
                raise _HQError(400,'Invalid role or active status')
            m=await self._one('SELECT role,status FROM company_memberships WHERE company_id=? AND user_id=?',cid,i)
            if not m:raise _HQError(404,'User not found in this company')
            if str(val(m,'role','')) not in _HQ_ROLES:raise _HQError(403,'This protected account cannot be edited')
            extra=[]
            if 'password' in d:
                # JWorks credentials are global. Refuse to rotate a user from a
                # tenant dialog if they are also linked to another company.
                n=await self._one('SELECT count(*) AS n FROM company_memberships WHERE user_id=?',i)
                if int(val(n,'n',0))!=1:raise _HQError(409,'Reset this shared account in the JWorks owner console.')
                extra.append(('UPDATE users SET password_hash=CASE WHEN (SELECT count(*) FROM company_memberships WHERE user_id=?)=1 AND EXISTS(SELECT 1 FROM company_memberships WHERE company_id=? AND user_id=? AND role IN (\'admin\',\'manager\',\'user\',\'viewer\')) THEN ? ELSE NULL END WHERE id=?',(i,cid,i,_hq_password(d['password']),i)))
            await self._batch(
                ("""UPDATE company_memberships
                    SET role=CASE WHEN status<>'active' AND ?='active' AND (SELECT count(*) FROM company_memberships WHERE company_id=? AND status='active') >= (SELECT seat_limit FROM companies WHERE id=?) THEN NULL ELSE ? END,
                        status=CASE WHEN role='admin' AND status='active' AND (?<>'admin' OR ?<>'active') AND NOT EXISTS(SELECT 1 FROM company_memberships WHERE company_id=? AND user_id<>? AND role='admin' AND status='active') THEN NULL ELSE ? END
                    WHERE company_id=? AND user_id=? AND role IN ('admin','manager','user','viewer')""",
                    ('active' if active else 'disabled',cid,cid,role,role,'active' if active else 'disabled',cid,i,'active' if active else 'disabled',cid,i)),
                *extra,
                ('DELETE FROM sessions WHERE user_id=?',(i,)),
                self._audit(actor,'user.updated','user',i))
            return {'ok':True},200
        raise _HQError(405,'Method not allowed')

class CompanyHQ(WorkerEntrypoint):
    async def fetch(self, request):
        return await _HQHandler(self.env).fetch(request)


# Opt-in REYLEX ID pilot. The binding is intentionally absent in production.
# SSO sessions are pinned to one ordinary company for their entire lifetime.
_REYLEX_NONCE = re.compile(r'[A-Za-z0-9_-]{43}\Z')
_REYLEX_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z')
_REYLEX_SID_PREFIX = 'rxi1.'
_REYLEX_COOKIE = '__Host-jworks_reylex_verifier'
_REYLEX_LAUNCH = 'https://reylex-id.jeffmyall6.workers.dev/identity/launch'
_REYLEX_REDEEM = 'https://identity.jworks.internal/redeem'
_REYLEX_TTL_SECONDS = 30 * 60
_REYLEX_MEMBERSHIP = """
    m.status='active' AND m.role IN ('admin','manager','user','viewer')
    AND c.status IN ('active','trial') AND c.id<>'jworks-owner-company'
    AND UPPER(c.login_code)<>'JWORKS-OWNER'
    AND NOT EXISTS (SELECT 1 FROM company_memberships other
        WHERE other.user_id=m.user_id AND other.company_id<>m.company_id)
"""

def _reylex_session_company(sid):
    parts = sid.split('.')
    if len(parts) == 3 and _REYLEX_UUID.fullmatch(parts[1]) and _REYLEX_NONCE.fullmatch(parts[2]):
        return parts[1]
    return None

def _reylex_binding():
    try:
        return getattr(env(), 'REYLEX_ID', None)
    except Exception:
        return None

def _reylex_private(response,clear=False):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    if clear:
        response.delete_cookie(_REYLEX_COOKIE, path='/', secure=True, httponly=True, samesite='Lax')
    return response

def _reylex_unavailable():
    return _reylex_private(Response('REYLEX ID is not enabled in this workspace.', status=404))

def _reylex_denied():
    return _reylex_private(Response('Unable to sign in with REYLEX ID. Start again or use your JWorks login.', status=403), clear=True)

def _reylex_make_session(cid,user_id):
    sid=_REYLEX_SID_PREFIX+cid+'.'+secrets.token_urlsafe(32)
    csrf=secrets.token_urlsafe(24)
    exp=(datetime.now(timezone.utc)+timedelta(seconds=_REYLEX_TTL_SECONDS)).replace(microsecond=0).isoformat().replace('+00:00','Z')
    issued=q("""INSERT INTO sessions(id,user_id,csrf,expires_at,created_at)
        SELECT ?,u.id,?,?,? FROM users u
        JOIN company_memberships m ON m.user_id=u.id
        JOIN companies c ON c.id=m.company_id WHERE u.id=? AND c.id=? AND """+_REYLEX_MEMBERSHIP,
        sid,csrf,exp,now(),user_id,cid)
    if val(val(issued,'meta'), 'changes', 0) != 1:
        return None
    return sid

@app.get('/api/reylex/status')
def reylex_status():
    return _reylex_private(Response(json.dumps({'enabled': bool(_reylex_binding())}), mimetype='application/json'))

@app.get('/api/reylex/start')
def reylex_start():
    from base64 import urlsafe_b64encode
    if not _reylex_binding():return _reylex_unavailable()
    if request.method!='GET':return _reylex_denied()
    verifier=secrets.token_urlsafe(32)
    challenge=urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).decode('ascii').rstrip('=')
    r=Response(status=302,headers={'Location':_REYLEX_LAUNCH+'?product=jworks&challenge='+challenge})
    r.set_cookie(_REYLEX_COOKIE,verifier,max_age=300,httponly=True,secure=True,samesite='Lax',path='/')
    return _reylex_private(r)

@app.get('/api/reylex/callback')
def reylex_callback():
    binding=_reylex_binding()
    if not binding:return _reylex_unavailable()
    codes=request.args.getlist('code')
    verifier=request.cookies.get(_REYLEX_COOKIE,'')
    if request.method!='GET' or len(codes)!=1 or not _REYLEX_NONCE.fullmatch(codes[0]) or not _REYLEX_NONCE.fullmatch(verifier):
        return _reylex_denied()
    try:
        # Match the already deployed Python service-binding calling convention.
        response=run_sync(binding.fetch(_REYLEX_REDEEM,method='POST',redirect='error',
            headers={'Content-Type':'application/json','Accept':'application/json'},
            body=json.dumps({'code':codes[0],'verifier':verifier})))
        if response.status!=200:
            print("reylex_id_callback:broker_denied")
            return _reylex_denied()
        claims=json.loads(str(run_sync(response.text())))
        if not isinstance(claims,dict):return _reylex_denied()
        cid=claims.get('company_id'); user_id=claims.get('user_id')
        if not isinstance(cid,str) or not isinstance(user_id,str) or not _REYLEX_UUID.fullmatch(cid) or not _REYLEX_UUID.fullmatch(user_id):
            return _reylex_denied()
        sid=_reylex_make_session(cid,user_id)
        if not sid:return _reylex_denied()
    except Exception:
        print("reylex_id_callback:internal_failure")
        # Authentication errors must never expose assertion codes or verifier values.
        return _reylex_denied()
    r=Response(status=302,headers={'Location':'/'})
    r.set_cookie('jworks_session',sid,max_age=_REYLEX_TTL_SECONDS,httponly=True,secure=True,samesite='Lax',path='/')
    return _reylex_private(r,clear=True)
