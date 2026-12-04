"""Disposable test: run python tests/reylex_identity_smoke.py (no Flask or D1 credentials required)."""
import hashlib, json, re, secrets, sqlite3, sys
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

class App:
 def get(self,route):return lambda f:f
app=App()
class Response:
 def __init__(self,data='',status=200,headers=None,mimetype=None):
  self.data,self.status,self.headers=data,status,dict(headers or {})
  self.cookies={};self.cleared=set();self.mimetype=mimetype
 def set_cookie(self,name,value,**opts):self.cookies[name]=(value,opts)
 def delete_cookie(self,name,**opts): self.cleared.add(name);assert opts['secure'] and opts['path']=='/'
class Request:
 method='GET'
 cookies={}
 args=SimpleNamespace(getlist=lambda key:[])
request=Request()
conn=sqlite3.connect(':memory:')
conn.row_factory=sqlite3.Row
state=SimpleNamespace()
def env():return state
def now():return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00','Z')
def first(sql,*args):return conn.execute(sql,args).fetchone()
def q(sql,*args):
 with conn:r=conn.execute(sql,args)
 return {'meta':{'changes':r.rowcount}}
def val(r,key,default=None):
 try:return r[key]
 except (TypeError,KeyError,IndexError):return default
def run_sync(x):return x
sys.modules['js']=SimpleNamespace(Object=SimpleNamespace(fromEntries=None),Request=SimpleNamespace(new=lambda u,o:(u,o)))
sys.modules['pyodide.ffi']=SimpleNamespace(to_js=lambda o,**k:o)
a='a'*8+'-aaaa-aaaa-aaaa-'+'a'*12
b='b'*8+'-bbbb-bbbb-bbbb-'+'b'*12
u='c'*8+'-cccc-cccc-cccc-'+'c'*12

class Binding:
 def __init__(self):
  self.claims={'company_id':a,'user_id':u}; self.code=secrets.token_urlsafe(32);self.expected=None;self.used=False
 def fetch(self,req):
  url,options=req
  assert url=='https://identity.jworks.internal/redeem' and options['redirect']=='error' and options['method']=='POST'
  sent=json.loads(options['body'])
  if self.used or sent!={'code':self.code,'verifier':self.expected}:return SimpleNamespace(status=403)
  self.used=True
  return SimpleNamespace(status=200,text=lambda:json.dumps(self.claims))
def fixture():
 conn.executescript("""
 CREATE TABLE users(id TEXT PRIMARY KEY,username TEXT NOT NULL);
 CREATE TABLE companies(id TEXT PRIMARY KEY,login_code TEXT NOT NULL,name TEXT NOT NULL,status TEXT NOT NULL,logo_data_url TEXT,report_footer TEXT,inactivity_minutes INTEGER);
 CREATE TABLE company_memberships(user_id TEXT NOT NULL,company_id TEXT NOT NULL,status TEXT NOT NULL,role TEXT NOT NULL,PRIMARY KEY(user_id,company_id));
 CREATE TABLE sessions(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,csrf TEXT NOT NULL,expires_at TEXT NOT NULL,created_at TEXT NOT NULL);
 """)
 q('INSERT INTO users VALUES (?,?)',u,'fixture-user')
 for i,c in [(a,'FIX-A'),(b,'FIX-B')]:q('INSERT INTO companies VALUES (?,?,?, ?,NULL,NULL,10)',i,c,'Fixture','active')
 q('INSERT INTO company_memberships VALUES (?,?,?,?)',u,a,'active','user')

def start_and_callback():
 state.REYLEX_ID=Binding()
 request.cookies={}
 r=reylex_start()
 assert r.status==302 and r.headers['Cache-Control']=='no-store'
 assert r.headers['Referrer-Policy']=='no-referrer'
 verifier,opts=r.cookies[_REYLEX_COOKIE]
 assert opts==dict(max_age=300,httponly=True,secure=True,samesite='Lax',path='/')
 ch=urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
 assert r.headers['Location']=='https://reylex-id.jeffmyall6.workers.dev/identity/launch?product=jworks&challenge='+ch
 state.REYLEX_ID.expected=verifier
 request.args=SimpleNamespace(getlist=lambda key:[state.REYLEX_ID.code])
 request.cookies={_REYLEX_COOKIE:verifier}
 return reylex_callback()

def test():
 fixture()
 assert reylex_start().status==404
 assert json.loads(reylex_status().data)=={'enabled':False}
 q('INSERT INTO sessions VALUES (?,?,?,?,?)','legacy-session',u,'legacy-csrf','2099-01-01T00:00:00Z',now())
 request.cookies={'jworks_session':'legacy-session'}
 assert current_user()['company_id']==a
 r=start_and_callback()
 assert json.loads(reylex_status().data)=={'enabled':True}
 assert reylex_status().headers['Cache-Control']=='no-store'
 assert r.status==302 and r.headers['Location']=='/' and _REYLEX_COOKIE in r.cleared
 assert reylex_callback().status==403
 sid,opts=r.cookies['jworks_session']
 assert opts==dict(max_age=1800,httponly=True,secure=True,samesite='Lax',path='/')
 assert sid.startswith('rxi1.'+a+'.')
 assert first('SELECT count(*) AS n FROM sessions')['n']==2
 request.cookies={'jworks_session':sid}
 assert current_user()['company_id']==a
 q('UPDATE companies SET status=? WHERE id=?','disabled',a)
 assert current_user() is None
 assert start_and_callback().status==403
 q('UPDATE companies SET status=? WHERE id=?','trial',a)
 request.cookies={'jworks_session':sid}
 assert current_user() is None  # observed access loss revoked the old session permanently
 sid=start_and_callback().cookies['jworks_session'][0]
 request.cookies={'jworks_session':sid}
 assert current_user()['company_id']==a
 q('INSERT INTO company_memberships VALUES (?,?,?,?)',u,b,'disabled','user')
 assert current_user() is None
 assert start_and_callback().status==403
 q('DELETE FROM company_memberships WHERE company_id=?',b)
 request.cookies={'jworks_session':sid}
 q('UPDATE company_memberships SET role=? WHERE user_id=?','platform_owner',u)
 assert current_user() is None and start_and_callback().status==403
 q('UPDATE company_memberships SET role=? WHERE user_id=?','manager',u)
 q('UPDATE company_memberships SET status=? WHERE user_id=?','disabled',u)
 assert start_and_callback().status==403
 q('UPDATE company_memberships SET status=? WHERE user_id=?','active',u)
 q('UPDATE sessions SET expires_at=? WHERE id=?','2000-01-01T00:00:00Z',sid)
 request.cookies={'jworks_session':sid}
 assert current_user() is None
 state.REYLEX_ID.claims['company_id']=b
 assert _reylex_make_session(b,u) is None
 del state.REYLEX_ID
 request.cookies={'jworks_session':'legacy-session'}
 assert current_user()['csrf']=='legacy-csrf'
 print('PASS: challenge, host-only verifier, one-use broker, 30-minute native tenant-pinned session, revocation, isolation, legacy login session')

def run_source(source):
 compile(source,'src/worker.py','exec')
 exec(source[source.index('def current_user():'):source.index('def require_user(')],globals())
 exec(source[source.index('# Opt-in REYLEX ID pilot.'):],globals())
 test()

if __name__=='__main__':
 run_source((Path(__file__).resolve().parents[1]/'src'/'worker.py').read_text(encoding='utf-8'))
