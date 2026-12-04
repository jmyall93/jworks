
import asyncio, hashlib, hmac, json, re, secrets, sqlite3, sys, types, uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit
from types import SimpleNamespace

class Worker:
 pass
class Response:
 def __init__(self, data, status, headers):
  self.data=json.loads(data); self.status=status
class Array(list):
 @classmethod
 def new(cls): return cls()
 def push(self,item): self.append(item)
sys.modules['workers']=SimpleNamespace(WorkerEntrypoint=Worker,Response=Response)
sys.modules['js']=SimpleNamespace(Array=Array)
def uid(): return str(uuid.uuid4())
def now(): return datetime.now(timezone.utc).isoformat()
def py(v): return v
def val(r,key,default=None): return dict(r).get(key,default)
class Req:
 def __init__(self,m,p,d=None,actor='owner@example.invalid',host='jworks.hq.internal'):
  self.method=m; self.url='https://'+host+p; self.headers={'Content-Type':'application/json'}; self.d=d
  if actor:self.headers['X-Reylex-Actor']=actor
 async def text(self):return json.dumps(self.d)
class Stmt:
 def __init__(self,db,sql,params=()):self.db,self.sql,self.params=db,sql,params
 def bind(self,*params):return Stmt(self.db,self.sql,params)
 async def all(self):return SimpleNamespace(results=self.db.execute(self.sql,self.params).fetchall())
 async def first(self):return self.db.execute(self.sql,self.params).fetchone()
class Db:
 def __init__(self):
  self.conn=sqlite3.connect(':memory:'); self.conn.row_factory=sqlite3.Row
 def prepare(self,sql):return Stmt(self.conn,sql)
 async def batch(self,arr):
  with self.conn:
   for s in arr:self.conn.execute(s.sql,s.params)

async def run():
 db=Db()
 db.conn.executescript("""
 PRAGMA foreign_keys = ON;
 CREATE TABLE users(id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL);
 CREATE TABLE sessions(id TEXT PRIMARY KEY,user_id TEXT NOT NULL REFERENCES users(id));
 """+MIGRATIONS)
 w=CompanyHQ();w.env=SimpleNamespace(DB=db)
 async def q(m,p,d=None,status=200,**kwargs):
  r=await w.fetch(Req(m,p,d,**kwargs));assert r.status==status,(r.status,r.data);return r.data
 await q('GET','/companies',actor=None,status=404)
 await q('GET','/companies',host='example.invalid',status=404)
 assert (await q('GET','/companies'))['companies']==[]
 user=dict(name='Local Fixture',email='fixture@example.invalid',username='fixture-admin',password='fixture-long-not-a-real-password')
 company=dict(id='test-co',name='Fixture Company',plan='professional',seat_limit=1,administrator=user)
 await q('POST','/companies',dict(company,id='jworks-owner'),status=400)
 r=await q('POST','/companies',company,status=201); cid=r['id']; admin=r['user_id'];base='/companies/'+cid
 assert r['login_code']=='TEST-CO'
 assert (await q('GET','/companies'))['companies'][0]['active_users']==1
 assert (await q('GET',base+'/users'))['users'][0]['email']==user['email']
 assert db.conn.execute("SELECT seat_limit FROM subscriptions WHERE company_id=?",(cid,)).fetchone()[0]==1
 assert verify_password(user['password'],db.conn.execute('SELECT password_hash FROM users WHERE id=?',(admin,)).fetchone()[0])
 await q('POST','/companies',company,status=409)
 await q('POST',base+'/users',dict(user,username='second-user',role='user'),status=409)
 assert db.conn.execute("SELECT count(*) FROM users").fetchone()[0]==1
 await q('PATCH',base+'/users/'+admin,dict(role='viewer',active=True),status=409)
 await q('PATCH',base,dict(name='Fixture Company Updated',plan='premium',seat_limit=2))
 r=await q('POST',base+'/users',dict(user,username='second-user',role='user'),status=201); i=r['id']
 await q('PATCH',base,dict(name='Fixture Company Updated',plan='premium',seat_limit=1),status=409)
 assert db.conn.execute("SELECT seat_limit FROM subscriptions WHERE company_id=?",(cid,)).fetchone()[0]==2
 db.conn.execute('INSERT INTO sessions(id,user_id) VALUES(?,?)',('disposable-session',i));db.conn.commit()
 await q('PATCH',base+'/users/'+i,dict(role='viewer',active=False,password='new fixture password not real'))
 assert db.conn.execute("SELECT count(*) FROM sessions WHERE user_id=?",(i,)).fetchone()[0]==0
 stored=db.conn.execute('SELECT password_hash FROM users WHERE id=?',(i,)).fetchone()[0]
 assert verify_password('new fixture password not real',stored) and not verify_password(user['password'],stored)
 assert (await q('GET',base+'/users'))['users'][1]['active'] is False
 await q('PATCH',base,dict(name='Fixture Company Updated',plan='premium',seat_limit=1))
 await q('PATCH',base+'/users/'+i,dict(role='user',active=True),status=409)
 cid2=(await q('POST','/companies',dict(company,id='other-co',administrator=dict(user,username='other-admin')),status=201))['id']
 await q('PATCH','/companies/'+cid2+'/users/'+i,dict(role='user',active=True),status=404)
 assert db.conn.execute("SELECT count(*) FROM platform_audit WHERE actor_user_id='company-hq:owner@example.invalid'").fetchone()[0]>=5
 print('PASS: D1-shaped adapter using actual JWorks migrations, unauthorized and scoped requests, company/admin atomicity, native seats, roles and password-session revocation')

if __name__=='__main__':
 from pathlib import Path
 root=Path(__file__).resolve().parents[1]
 source=(root/'src'/'worker.py').read_text(encoding='utf-8')
 compile(source,'src/worker.py','exec')
 exec(source[source.index('_PASSWORD_ROUNDS='):source.index('def current_user():')])
 # This fixture imports only the private HQ adapter, not Flask routes that follow it.
 start=source.index('# Private REYLEX Company HQ adapter.')
 end=source.find('# Opt-in REYLEX ID pilot.',start)
 exec(source[start:end if end!=-1 else len(source)])
 migrations=['0005_v11_multicompany.sql','0012_v13_2_owner_control_plane.sql','0015_company_hq_profiles.sql']
 MIGRATIONS='\n'.join((root/'migrations'/p).read_text(encoding='utf-8') for p in migrations)
 asyncio.run(run())
