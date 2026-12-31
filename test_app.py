import base64
"""Exercise real request handlers and database without needing a network port."""
import unittest,tempfile,io,json
import re
from pathlib import Path
import server
class Response:
 def __init__(self,method,path,data=None,cookie=''):
  if path=='/api/register' and data and 'username' not in data:  # most tests only care about the display name
   data={**data,'username':(re.sub(r'[^a-z0-9]+','_',str(data.get('name','')).lower()).strip('_')+'_fan')[:20]}
  if path=='/api/register' and data and 'email' not in data:data={**data,'email':re.sub(r'[^a-z0-9._]','',str(data.get('username','x')).lower())+'@example.com'}
  if path in ('/api/register','/api/google') and data is not None and 'agree' not in data:data={**data,'agree':True}   # sign-up asks for 13+ and the Terms
  h=object.__new__(server.Handler);raw=json.dumps(data or {}).encode();h.path=path;h.headers={'Content-Length':str(len(raw)),'Cookie':cookie};h.rfile=io.BytesIO(raw);h.wfile=io.BytesIO();self.status=None;self.headers={}
  h.send_response=lambda status:setattr(self,'status',status)
  h.send_header=lambda k,v:self.headers.update({k:v})
  h.end_headers=lambda:None
  getattr(h,'do_'+method)();self.data=json.loads(h.wfile.getvalue()) if path.startswith('/api/') else h.wfile.getvalue()
class Flow(unittest.TestCase):
 def setUp(self):
  from unittest.mock import patch
  self.sent=[];mail=patch.object(server,'send_email',side_effect=lambda to,subject,text:self.sent.append((to,subject,text)) or True);mail.start();self.addCleanup(mail.stop)
 def link_token(self,kind):
  return re.search(r'/'+kind+r'#([\w-]+)',self.sent[-1][2]).group(1)
 def test_email_required_and_confirmed(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   reg=lambda **kw:Response('POST','/api/register',{'name':'Lindsay','username':'lindsay','password':'demo-pass-123',**kw})
   self.assertEqual(reg(email='').status,400)
   self.assertEqual(reg(email='not-an-email').status,400)
   r=reg(email=' Lindsay@Example.com ');self.assertEqual(r.status,200)
   self.assertEqual(self.sent[-1][0],'lindsay@example.com');self.assertIn('/verify#',self.sent[-1][2])
   self.assertEqual(Response('POST','/api/register',{'name':'Other','username':'other','password':'demo-pass-123','email':'LINDSAY@example.com'}).status,409)
   cookie=r.headers['Set-Cookie'].split(';')[0]
   self.assertEqual(Response('GET','/api/state',cookie=cookie).data['account'],{'email':'lindsay@example.com','email_verified':False,'google':False,'has_password':True})
   token=self.link_token('verify')
   self.assertEqual(Response('POST','/api/verify-email',{'token':token}).status,200)
   self.assertEqual(Response('POST','/api/verify-email',{'token':token}).status,400)  # works once
   self.assertTrue(Response('GET','/api/state',cookie=cookie).data['account']['email_verified'])
   self.assertEqual(Response('POST','/api/login',{'username':'Lindsay@example.com','password':'demo-pass-123'}).status,200)  # sign in by email
   # Emails stay private: not in the public people list or the user object
   other=Response('POST','/api/register',{'name':'Tobias','username':'tobias','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   self.assertNotIn('example.com',json.dumps(Response('GET','/api/people',cookie=other).data))
   self.assertNotIn('email',Response('GET','/api/state',cookie=other).data['user'])
 def test_sign_up_needs_13_and_terms(self):
  from unittest.mock import patch
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   base={'name':'Lucille','username':'lucille','password':'demo-pass-123','email':'lucille@example.com'}
   for agree in (False,'on',None):
    r=Response('POST','/api/register',{**base,'agree':agree});self.assertEqual(r.status,400);self.assertIn('13 or older',r.data['error'])
   with server.db() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM users').fetchone()[0],0)
   self.assertEqual(Response('POST','/api/register',{**base,'agree':True}).status,200)
   with server.db() as c:self.assertIsNotNone(c.execute("SELECT terms_accepted FROM users WHERE username='lucille'").fetchone()[0])
   # A brand-new Google account needs the same agreement; an existing one signs in without it
   with patch.object(server,'google_identity',return_value={'sub':'g-7','email':'kitty@example.com','name':'Kitty Sanchez'}):
    r=Response('POST','/api/google',{'credential':'x','agree':False});self.assertEqual(r.status,400);self.assertTrue(r.data['needs_agree'])
    self.assertEqual(Response('POST','/api/google',{'credential':'x','agree':True}).status,200)
    self.assertEqual(Response('POST','/api/google',{'credential':'x','agree':False}).status,200)
   for page in ('/terms','/privacy'):
    with patch.dict('os.environ',{'SOUVENUE_GATE':'1'}):r=Response('GET',page)
    self.assertEqual(r.status,200)
   self.assertIn(b'Copyright complaints',Response('GET','/terms').data)
 def test_delete_account(self):
  from unittest.mock import patch
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   reg=lambda name:Response('POST','/api/register',{'name':name,'username':name.lower(),'password':'demo-pass-123','email':name.lower()+'@example.com'}).headers['Set-Cookie'].split(';')[0]
   me,other=reg('Gene'),reg('Kitty')
   with server.db() as c:
    uid=c.execute("SELECT id FROM users WHERE username='gene'").fetchone()[0];oid=c.execute("SELECT id FROM users WHERE username='kitty'").fetchone()[0]
    c.execute("INSERT INTO threads(id,scope,user,title,body,created) VALUES('t1','show:x',?,'Setlist?','',0)",(uid,))
    c.execute("INSERT INTO thread_replies(id,thread,user,body,created) VALUES('r1','t1',?,'Same',0)",(oid,))
    c.execute("INSERT INTO thread_replies(id,thread,user,body,created) VALUES('r2','t-other',?,'Hi',0)",(uid,))
    c.execute("INSERT INTO feed_posts(id,user,body,photo,event_id,category,created) VALUES('f1',?,'','x','e','show',0)",(uid,))
    c.execute("INSERT INTO media(id,owner,store,key,mime,bytes,status,created) VALUES('m1',?,'local','media/k.jpg','image/jpeg',1,'ready',0)",(uid,))
    c.execute("INSERT INTO communities(id,name,description,topic,creator,starter,created) VALUES('c1','Fans','','music',?,0,0)",(uid,))
    c.execute("INSERT INTO friendships(low,high,sender,status,created) VALUES(?,?,?,'accepted',0)",tuple(sorted([uid,oid]))+(uid,))
    c.execute("INSERT INTO blocks(blocker,blocked,created) VALUES(?,?,0)",(oid,uid))
    c.execute("INSERT INTO reports(id,reporter,target_type,target_id,target_user,reason,created) VALUES('p1',?,'user',?,?,'spam',0)",(oid,uid,uid))
    c.commit()
   self.assertEqual(Response('POST','/api/account-delete',{}).status,401)   # signed out
   self.assertEqual(Response('POST','/api/account-delete',{'password':'wrong-pass'},cookie=me).status,401)
   with patch.object(server,'media_delete') as removed:
    r=Response('POST','/api/account-delete',{'password':'demo-pass-123'},cookie=me)
   self.assertEqual(r.status,200);self.assertIn('Max-Age=0',r.headers['Set-Cookie'])
   removed.assert_called_once_with('local','media/k.jpg')
   self.assertIsNone(Response('GET','/api/state',cookie=me).data['user'])
   self.assertEqual(Response('POST','/api/login',{'username':'gene','password':'demo-pass-123'}).status,401)
   with server.db() as c:
    for table,col in (('users','id'),('threads','user'),('thread_replies','user'),('feed_posts','user'),('media','owner'),('sessions','user')):
     self.assertEqual(c.execute(f'SELECT COUNT(*) FROM {table} WHERE {col}=?',(uid,)).fetchone()[0],0,table)
    self.assertIsNone(c.execute("SELECT 1 FROM thread_replies WHERE id='r1'").fetchone())   # replies in their thread go too
    self.assertEqual(c.execute('SELECT COUNT(*) FROM friendships').fetchone()[0]+c.execute('SELECT COUNT(*) FROM blocks').fetchone()[0]+c.execute('SELECT COUNT(*) FROM reports').fetchone()[0],0)
    self.assertIsNone(c.execute("SELECT creator FROM communities WHERE id='c1'").fetchone()[0])   # the community stays
   self.assertIsNotNone(Response('GET','/api/state',cookie=other).data['user'])
   # Google-only accounts confirm with their username; the team account survives while the gate is on
   with patch.object(server,'google_identity',return_value={'sub':'g-8','email':'admin@example.com','name':'Admin'}):g=Response('POST','/api/google',{'credential':'x'}).headers['Set-Cookie'].split(';')[0]
   self.assertEqual(Response('POST','/api/account-delete',{'confirm':'nope'},cookie=g).status,400)
   with patch.dict('os.environ',{'SOUVENUE_GATE':'1'}):self.assertEqual(Response('POST','/api/account-delete',{'confirm':'@Admin'},cookie=g).status,403)
   self.assertEqual(Response('POST','/api/account-delete',{'confirm':'@Admin'},cookie=g).status,200)
 def test_password_reset(self):
  import time
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   old=Response('POST','/api/register',{'name':'Buster','username':'buster','password':'old-pass-123','email':'buster@example.com'}).headers['Set-Cookie'].split(';')[0]
   self.sent.clear()
   self.assertEqual(Response('POST','/api/forgot-password',{'email':'nobody@example.com'}).status,200)  # same answer, nothing sent
   self.assertEqual(self.sent,[])
   self.assertEqual(Response('POST','/api/forgot-password',{'email':'Buster@Example.com'}).status,200)
   self.assertEqual(self.sent[-1][0],'buster@example.com');token=self.link_token('reset')
   self.assertTrue(self.sent[-1][2].count('http://')==1)
   self.assertEqual(Response('POST','/api/reset-password',{'token':token,'password':'short'}).status,400)
   self.assertEqual(Response('POST','/api/reset-password',{'token':'made-up-token','password':'new-pass-123'}).status,400)
   r=Response('POST','/api/reset-password',{'token':token,'password':'new-pass-123'});self.assertEqual(r.status,200)
   self.assertIn('session=',r.headers['Set-Cookie'])
   self.assertIsNone(Response('GET','/api/state',cookie=old).data['user'])  # other sessions signed out
   self.assertEqual(Response('POST','/api/reset-password',{'token':token,'password':'again-pass-123'}).status,400)  # works once
   self.assertEqual(Response('POST','/api/login',{'username':'buster','password':'old-pass-123'}).status,401)
   self.assertEqual(Response('POST','/api/login',{'username':'buster','password':'new-pass-123'}).status,200)
   with server.db() as c:self.assertEqual(c.execute("SELECT email_verified FROM users WHERE username='buster'").fetchone()[0],1)  # the link proved the inbox
   with server.db() as c:self.assertFalse(c.execute('SELECT 1 FROM email_tokens WHERE hash=?',(token,)).fetchone())  # only hashes stored
   # Expired links don't work
   Response('POST','/api/forgot-password',{'email':'buster@example.com'});token=self.link_token('reset')
   with server.db() as c:c.execute('UPDATE email_tokens SET expires=? WHERE hash=?',(time.time()-1,server.token_hash(token)))
   self.assertEqual(Response('POST','/api/reset-password',{'token':token,'password':'new-pass-456'}).status,400)
   # At most 3 reset emails an hour per account
   self.sent.clear()
   for _ in range(5):Response('POST','/api/forgot-password',{'email':'buster@example.com'})
   self.assertEqual(len(self.sent),1)  # 2 were already sent this hour
 def test_reset_link_after_email_change(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   cookie=Response('POST','/api/register',{'name':'Lucille','username':'lucille','password':'demo-pass-123','email':'lucille@example.com'}).headers['Set-Cookie'].split(';')[0]
   Response('POST','/api/forgot-password',{'email':'lucille@example.com'});token=self.link_token('reset')
   self.assertEqual(Response('POST','/api/account-email',{'email':'new@example.com','password':'wrong-pass'},cookie=cookie).status,401)
   r=Response('POST','/api/account-email',{'email':'new@example.com','password':'demo-pass-123'},cookie=cookie);self.assertEqual(r.status,200)
   self.assertEqual(r.data,{'email':'new@example.com','email_verified':False});self.assertEqual(self.sent[-1][0],'new@example.com')
   self.assertEqual(Response('POST','/api/reset-password',{'token':token,'password':'new-pass-123'}).status,400)  # sent to the old address
   Response('POST','/api/register',{'name':'Kitty','username':'kitty','password':'demo-pass-123','email':'kitty@example.com'})
   self.assertEqual(Response('POST','/api/account-email',{'email':'kitty@example.com','password':'demo-pass-123'},cookie=cookie).status,409)
 def test_reset_link_uses_site_url_not_host(self):
  from unittest.mock import patch
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   Response('POST','/api/register',{'name':'Maeby','username':'maeby','password':'demo-pass-123','email':'maeby@example.com'})
   with patch.dict('os.environ',{'VERCEL':'1','DATABASE_URL':''}),patch.object(server,'db',server.db),patch.object(server,'hosted',lambda:True):
    self.assertEqual(server.site_url('evil.example'),'https://souvenue.com')
 def test_google_sign_in(self):
  from unittest.mock import patch
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   ident=lambda sub,email,name='George Bluth':patch.object(server,'google_identity',return_value={'sub':sub,'email':email,'name':name})
   with patch.object(server,'google_identity',return_value=None):self.assertIn(Response('POST','/api/google',{'credential':'bad'}).status,(400,503))
   with ident('g-1','george@example.com'):r=Response('POST','/api/google',{'credential':'x'})
   self.assertEqual(r.status,200);cookie=r.headers['Set-Cookie'].split(';')[0]
   state=Response('GET','/api/state',cookie=cookie).data
   self.assertEqual((state['user']['name'],state['user']['username']),('George Bluth','george'))
   self.assertEqual(state['account'],{'email':'george@example.com','email_verified':True,'google':True,'has_password':False})
   self.assertEqual(Response('POST','/api/login',{'username':'george','password':''}).status,401)  # no password set
   with ident('g-1','george@example.com'):self.assertEqual(Response('POST','/api/google',{'credential':'x'}).status,200)
   with server.db() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM users').fetchone()[0],1)  # same account again
   # A Google-only account can set a password with a reset link
   Response('POST','/api/forgot-password',{'email':'george@example.com'})
   self.assertEqual(Response('POST','/api/reset-password',{'token':self.link_token('reset'),'password':'new-pass-123'}).status,200)
   self.assertEqual(Response('POST','/api/login',{'username':'george','password':'new-pass-123'}).status,200)
   # Confirmed email account: Google links to it
   Response('POST','/api/register',{'name':'Oscar','username':'oscar','password':'demo-pass-123','email':'oscar@example.com'})
   Response('POST','/api/verify-email',{'token':self.link_token('verify')})
   with ident('g-2','oscar@example.com'):self.assertEqual(Response('GET','/api/state',cookie=Response('POST','/api/google',{'credential':'x'}).headers['Set-Cookie'].split(';')[0]).data['user']['username'],'oscar')
   # Unconfirmed claim on an address: Google's owner gets a fresh account, the claim is dropped
   Response('POST','/api/register',{'name':'Squatter','username':'squatter','password':'demo-pass-123','email':'ann@example.com'})
   with ident('g-3','ann@example.com','Ann Veal'):r=Response('POST','/api/google',{'credential':'x'})
   self.assertEqual(Response('GET','/api/state',cookie=r.headers['Set-Cookie'].split(';')[0]).data['user']['username'],'ann')
   with server.db() as c:self.assertIsNone(c.execute("SELECT email FROM users WHERE username='squatter'").fetchone()[0])
   # Signed in: connect Google to this account
   me=Response('POST','/api/register',{'name':'Gob','username':'gob','password':'demo-pass-123','email':'gob@example.com'}).headers['Set-Cookie'].split(';')[0]
   with ident('g-1','george@example.com'):self.assertEqual(Response('POST','/api/google',{'credential':'x'},cookie=me).status,409)  # someone else's
   with ident('g-4','gob@example.com'):self.assertEqual(Response('POST','/api/google',{'credential':'x'},cookie=me).data,{'ok':True,'connected':True})
   self.assertEqual(Response('GET','/api/state',cookie=me).data['account'],{'email':'gob@example.com','email_verified':True,'google':True,'has_password':True})
 def test_reset_pages_open_behind_gate(self):
  from unittest.mock import patch
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   with patch.dict('os.environ',{'SOUVENUE_GATE':'1'}):
    for page in ('/reset','/verify'):
     r=Response('GET',page);self.assertEqual(r.status,200);self.assertIn(b'<form',r.data)
    self.assertEqual(Response('POST','/api/forgot-password',{'email':'a@example.com'}).status,200)
    with patch.object(server,'google_identity',return_value={'sub':'g-9','email':'new@example.com','name':'New Person'}):
     self.assertEqual(Response('POST','/api/google',{'credential':'x'}).status,403)  # no new accounts before launch
    with server.db() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM users').fetchone()[0],0)
 def test_gps_checkin(self):
  from unittest.mock import patch
  from datetime import datetime,timedelta
  from zoneinfo import ZoneInfo
  import time,math
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   cookie=Response('POST','/api/register',{'name':'Location fan','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   now=time.time();start=datetime.fromtimestamp(now,ZoneInfo('UTC'))
   venue={'venue':'GPS Test Arena','city':'Boston','region':'MA','country':'US'}
   key=server.venue_key(venue);locations={key:{'latitude':42.3662,'longitude':-71.0621}}
   meta={'start_date':start.date().isoformat(),'local_time':start.strftime('%H:%M'),'timezone':'UTC','region':'MA','country':'US','status':'Scheduled'}
   with server.db() as c:
    for eid,changes in [('gps-test',{}),('gps-next-night',{'start_date':(start+timedelta(days=1)).date().isoformat()}),('gps-cancelled',{'status':'Cancelled'}),('gps-no-zone',{'timezone':''}),('gps-date-only',{'local_time':''})]:
     c.execute('INSERT INTO events(id,artist,venue,city,date,image,metadata) VALUES(?,?,?,?,?,?,?)',(eid,'GPS Artist',venue['venue'],venue['city'],meta['start_date'],'violet',json.dumps({**meta,**changes})))
   payload={'event':'gps-test','latitude':42.3662,'longitude':-71.0621,'accuracy':12,'timestamp':now*1000}
   with patch.object(server,'venue_locations',return_value=locations),patch.object(server.time,'time',return_value=now):
    self.assertEqual(Response('POST','/api/checkin-gps',payload).status,401)
    for changes in [{'latitude':0},{'accuracy':1000},{'accuracy':0},{'latitude':True},{'longitude':float('nan')},{'latitude':91},{'timestamp':(now-120)*1000},{'timestamp':(now+120)*1000},{'event':'gps-next-night'},{'event':'gps-cancelled'},{'event':'gps-no-zone'}]:
     self.assertEqual(Response('POST','/api/checkin-gps',{**payload,**changes},cookie).status,403)
    self.assertEqual(Response('GET','/api/posts/chat:gps-test',cookie=cookie).status,403)
    r=Response('POST','/api/checkin-gps',payload,cookie);self.assertEqual(r.status,200);self.assertEqual(r.data['points_awarded'],100)
    self.assertEqual(Response('POST','/api/checkin-gps',payload,cookie).data['points_awarded'],0)
    self.assertEqual(Response('GET','/api/posts/chat:gps-test',cookie=cookie).status,200)
    self.assertEqual(Response('GET','/api/posts/chat:gps-next-night',cookie=cookie).status,403)
    state=Response('GET','/api/state',cookie=cookie).data;self.assertEqual(state['attendance'][0]['method'],'gps');self.assertTrue(state['concert_history'][0]['checked_in']);self.assertEqual(state['points'],100)
    with server.db() as c:
     self.assertNotIn('latitude',[r[1] for r in c.execute('PRAGMA table_info(attendance)')])
    event=next(e for e in state['events'] if e['id']=='gps-test')
    opening=datetime.fromisoformat(event['gps_checkin']['opens_at']).timestamp();closing=datetime.fromisoformat(event['gps_checkin']['closes_at']).timestamp()
    self.assertFalse(server.gps_policy(event,opening-1)['available']);self.assertTrue(server.gps_policy(event,opening)['available']);self.assertFalse(server.gps_policy(event,closing+1)['available'])
    self.assertFalse(server.gps_policy({**event,'venue':'Unknown','venue_key':'unknown'},now)['configured'])
    with patch.dict(server.os.environ,{'SOUVENUE_DEMO_CHECKINS':'0'}):
     self.assertEqual(Response('POST','/api/checkin',{'event':'gps-next-night'},cookie).status,403)
     self.assertFalse(Response('GET','/api/state',cookie=cookie).data['demo_checkins_enabled'])
    with server.db() as c:
     old=c.execute('SELECT method FROM attendance WHERE user=?',(state['user']['id'],)).fetchone()[0];self.assertEqual(old,'gps')
 def test_photo_show_matching(self):
  from unittest.mock import patch
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   locations={'v1':{'venue':'Photo Hall','city':'Brooklyn','region':'NY','country':'US','latitude':40.7215,'longitude':-73.9502}}
   catalog={'artists':{'past-band':{'events':[{'id':'past-photo-1','artist':'Past Band','artist_slug':'past-band','venue':'Photo Hall','city':'Brooklyn','start_date':'2022-05-03'}]}}}
   fan=Response('POST','/api/register',{'name':'Photo fan','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   self.assertEqual(Response('POST','/api/concert-log',{'artist':'Fan Logged Act','venue':'Photo Hall','city':'Brooklyn','date':'2023-09-09'},fan).status,200)
   me=Response('POST','/api/register',{'name':'Photo me','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   def open_near(lat,lng,radius=300):
    return [{'venue':'Corner Bar','city':'Harlem','region':'NY','country':'US','distance_m':40,'source':'Overture'},{'venue':'Uptown Hall','city':'Harlem','region':'NY','country':'US','distance_m':90,'source':'Overture'}] if lat>40.79 else []
   with patch.object(server,'venue_locations',return_value=locations),patch.object(server,'historical_catalog',return_value=catalog),patch.object(server,'open_venues_near',side_effect=open_near):
    self.assertEqual(Response('POST','/api/concert-log',{'artist':'Uptown Act','venue':'Uptown Hall','city':'Harlem','date':'2022-05-03'},fan).status,200)
    for bad in [None,[],[{'date':'May 3'}],[{'date':'2022-05-03','lat':True,'lng':1}],[{'date':'2022-05-03','lat':95,'lng':0}],[{'date':'2022-05-03'}]*101]:
     self.assertEqual(Response('POST','/api/photo-shows',{'nights':bad}).status,400)
    nights=[{'date':'2022-05-03','lat':40.7217,'lng':-73.9500},{'date':'2023-09-09','lat':40.7214,'lng':-73.9505},{'date':'2022-05-03','lat':40.80,'lng':-73.95},{'date':'2021-01-01','lat':None,'lng':None}]
    r=Response('POST','/api/photo-shows',{'nights':nights},me);self.assertEqual(r.status,200);out=r.data['nights']
    self.assertEqual(out[0]['venue']['venue'],'Photo Hall');self.assertEqual(out[0]['shows'][0]['event_id'],'past-photo-1');self.assertFalse(out[0]['shows'][0]['logged'])
    self.assertEqual(out[1]['shows'][0]['artist'],'Fan Logged Act');self.assertEqual(out[1]['shows'][0]['event_id'],'')
    self.assertEqual(out[2]['venue']['venue'],'Uptown Hall');self.assertEqual(out[2]['shows'][0]['artist'],'Uptown Act');self.assertEqual([v['venue'] for v in out[2]['nearby']],['Corner Bar'])
    self.assertIsNone(out[3]['venue'])
    self.assertEqual(Response('POST','/api/concert-log',{'event_id':'past-photo-1'},me).status,200)
    self.assertTrue(Response('POST','/api/photo-shows',{'nights':nights[:1]},me).data['nights'][0]['shows'][0]['logged'])
    self.assertEqual(Response('POST','/api/photo-shows',{'nights':nights[:1]}).status,200)
 def test_launch_waitlist(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   page=Response('GET','/launch');self.assertEqual(page.status,200)
   self.assertIn(b'launch-form',page.data);links=re.findall(rb'<a [^>]*>',page.data);self.assertEqual(links[:3],[b'<a href="mailto:hello@souvenue.com">',b'<a href="/terms">',b'<a href="/privacy">']);self.assertEqual([re.search(rb'aria-label="Souvenue on ([^"]+)"',l).group(1) for l in links[3:]],[b'Instagram',b'TikTok',b'X',b'Reddit',b'LinkedIn']);self.assertTrue(all(b'target="_blank" rel="noopener"' in l for l in links[3:]));self.assertIn(b'id="launch-login"',page.data)   # no links out but the contact email, the Terms, the privacy policy and the social accounts; the team signs in right here
   for bad in ['', 'not-an-email', 'a@b', 'two@@at.com', 'space @x.com', 'x'*250+'@x.com']:
    self.assertEqual(Response('POST','/api/waitlist',{'email':bad}).status,400)
   self.assertEqual(Response('POST','/api/waitlist',{'email':'  Fan@Example.com '}).status,200)
   self.assertEqual(Response('POST','/api/waitlist',{'email':'fan@example.com'}).status,200)   # signing up twice is fine
   self.assertEqual(Response('POST','/api/waitlist',{'email':'bot@example.com','website':'spam.example'}).status,200)
   with server.db() as c:
    self.assertEqual([r[0] for r in c.execute('SELECT email FROM waitlist')],['fan@example.com'])
 def test_launch_gate(self):
  from unittest.mock import patch
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   fan=Response('POST','/api/register',{'name':'Fan','username':'fan_one','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   Response('POST','/api/register',{'name':'Admin','username':'admin','password':'demo-pass-123'})
   with patch.dict(server.os.environ,{'SOUVENUE_GATE':'1'}):
    for path in ['/','/artists','/event/x','/tap/x','/log']:
     r=Response('GET',path);self.assertEqual(r.status,302);self.assertEqual(r.headers['Location'],'/launch')
    self.assertEqual(Response('GET','/launch').status,200)
    r=Response('GET','/privacy');self.assertEqual(r.status,200);self.assertIn(b'Privacy policy',r.data)   # readable before launch
    self.assertEqual(Response('GET','/style.css').status,200)
    self.assertEqual(Response('GET','/api/state').status,403)
    self.assertEqual(Response('GET','/api/state',cookie=fan).status,403)   # an older session from another account stays out
    self.assertEqual(Response('POST','/api/register',{'name':'New','username':'new_fan','password':'demo-pass-123'}).status,403)
    self.assertEqual(Response('POST','/api/concert-log',{'artist':'A','venue':'B','city':'C','date':'2024-01-01'},fan).status,403)
    self.assertEqual(Response('POST','/api/waitlist',{'email':'fan@example.com'}).status,200)
    self.assertEqual(Response('POST','/api/login',{'username':'fan_one','password':'demo-pass-123'}).status,403)
    self.assertEqual(Response('POST','/api/login',{'username':'admin','password':'wrong-pass-123'}).status,401)
    r=Response('POST','/api/login',{'username':'admin','password':'demo-pass-123'});self.assertEqual(r.status,200)
    admin=r.headers['Set-Cookie'].split(';')[0]
    self.assertEqual(Response('GET','/',cookie=admin).status,200)
    self.assertEqual(Response('GET','/api/state',cookie=admin).status,200)
   with patch.dict(server.os.environ,{'SOUVENUE_GATE':'0'}):
    self.assertEqual(Response('GET','/api/state',cookie=fan).status,200)
 def test_manual_concert_log(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   a=Response('POST','/api/register',{'name':'Logger','password':'demo-pass-123'});cookie=a.headers['Set-Cookie'].split(';')[0]
   other=Response('POST','/api/register',{'name':'Other logger','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   payload={'artist':'Tame Impala','venue':'TD Garden','city':'Boston','date':'2026-07-28','checked_in':True,'points':99999}
   self.assertEqual(Response('POST','/api/concert-log',payload).status,401)
   for _ in range(2):self.assertEqual(Response('POST','/api/concert-log',payload,cookie).status,200)
   state=Response('GET','/api/state',cookie=cookie).data
   self.assertEqual(len(state['concert_history']),1);self.assertFalse(state['concert_history'][0]['checked_in']);self.assertEqual(state['points'],0);self.assertEqual(state['attendance'],[])
   self.assertEqual(Response('GET','/api/posts/chat:noah-kahan',cookie=cookie).status,403)
   self.assertEqual(Response('POST','/api/concert-log',{**payload,'date':'2099-01-01'},cookie).status,400)
   self.assertEqual(Response('POST','/api/concert-log',{**payload,'date':'2026-02-30'},cookie).status,400)
   self.assertEqual(Response('POST','/api/concert-log',{**payload,'artist':''},cookie).status,400)
   lid=state['concert_history'][0]['id'];Response('POST','/api/concert-log-delete',{'id':lid},other)
   self.assertEqual(len(Response('GET','/api/state',cookie=cookie).data['concert_history']),1)
   with server.db() as c:
    c.execute("INSERT INTO events(id,artist,venue,city,date,image,metadata) VALUES(?,?,?,?,?,?,?)",('past-test','Tame Impala','TD Garden','Boston','Jul 28, 2026','violet',json.dumps({'start_date':'2026-07-28'})))
   Response('POST','/api/checkin',{'event':'past-test'},cookie)
   state=Response('GET','/api/state',cookie=cookie).data
   self.assertEqual(len(state['concert_history']),1);self.assertTrue(state['concert_history'][0]['checked_in']);self.assertEqual(state['points'],100)
   self.assertEqual(Response('POST','/api/concert-log',{**payload,'event_id':'past-test'},cookie).status,200)
   archive=Response('GET','/api/past-events').data
   past=next(e for a in archive['artists'].values() for e in a['events'])
   self.assertEqual(Response('POST','/api/concert-log',{'event_id':past['id']},other).status,200)
   self.assertEqual(Response('GET','/api/state',cookie=other).data['points'],0)
   server.initialize();self.assertEqual(len(Response('GET','/api/state',cookie=other).data['concert_history']),1)
   self.assertEqual(Response('GET','/api/state').data['concert_history'],[])
 def test_photo_metadata_is_stripped(self):
  # A tiny JPEG: SOI, an Exif block holding fake GPS text, APP0, then image data.
  exif=b'Exif\x00\x00GPSLatitude=40.7504'
  app1=b'\xff\xe1'+(len(exif)+2).to_bytes(2,'big')+exif
  app0=b'\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
  scan=b'\xff\xda\x00\x08\x01\x01\x00\x00?\x00PIXELS\xff\xd9'
  jpeg=b'\xff\xd8'+app1+app0+scan
  url='data:image/jpeg;base64,'+base64.b64encode(jpeg).decode()
  clean=base64.b64decode(server.strip_photo_metadata(url).split(',',1)[1])
  self.assertNotIn(b'GPSLatitude',clean);self.assertIn(b'JFIF',clean);self.assertTrue(clean.endswith(b'PIXELS\xff\xd9'))
  # PNG eXIf chunk and WebP EXIF chunk are removed too.
  chunk=lambda kind,data:len(data).to_bytes(4,'big')+kind+data+b'\0\0\0\0'
  png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',b'x'*13)+chunk(b'eXIf',b'GPS!')+chunk(b'IDAT',b'pix')+chunk(b'IEND',b'')
  self.assertNotIn(b'GPS!',base64.b64decode(server.strip_photo_metadata('data:image/png;base64,'+base64.b64encode(png).decode()).split(',',1)[1]))
  body=b'WEBP'+b'VP8 '+(4).to_bytes(4,'little')+b'pixs'+b'EXIF'+(4).to_bytes(4,'little')+b'GPS!'
  webp=base64.b64decode(server.strip_photo_metadata('data:image/webp;base64,'+base64.b64encode(b'RIFF'+len(body).to_bytes(4,'little')+body).decode()).split(',',1)[1])
  self.assertNotIn(b'GPS!',webp);self.assertEqual(int.from_bytes(webp[4:8],'little'),len(webp)-8)
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   cookie=Response('POST','/api/register',{'name':'Gps','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   pid=Response('POST','/api/feed-post',{'photos':[url,url]},cookie).data['id']
   post=Response('GET','/api/photo-post/'+pid,cookie=cookie).data
   for photo in post['photos']:self.assertNotIn(b'GPSLatitude',base64.b64decode(photo.split(',',1)[1]))
   # Photos stored before stripping existed are cleaned once on startup.
   with server.db() as c:
    c.execute("UPDATE feed_posts SET photo=? WHERE id=?",(url,pid));c.execute("DELETE FROM maintenance")
   server.initialize()
   with server.db() as c:stored=c.execute('SELECT photo FROM feed_posts WHERE id=?',(pid,)).fetchone()[0]
   self.assertNotIn(b'GPSLatitude',base64.b64decode(stored.split(',',1)[1]))
 def test_usernames(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   reg=lambda name,user,pw='demo-pass-123':Response('POST','/api/register',{'name':name,'username':user,'password':pw})
   self.assertEqual(reg('Gob Bluth','@Gob.Bluth').status,200)  # stored lowercase, @ dropped
   self.assertEqual(reg('Someone','gob.bluth').status,409)
   self.assertEqual(reg('Someone','GOB.BLUTH').status,409)
   for bad in ('ab','has space','way_too_long_for_a_username','émile'):self.assertEqual(reg('Someone',bad).status,400)
   self.assertEqual(reg('Gob Bluth','gob_two').status,200)  # display names can repeat
   for typed in ('gob.bluth','@Gob.Bluth','GOB.BLUTH'):self.assertEqual(Response('POST','/api/login',{'username':typed,'password':'demo-pass-123'}).status,200)
   self.assertEqual(Response('POST','/api/login',{'username':'gob.bluth','password':'wrong-pass-1'}).status,401)
   self.assertEqual(Response('POST','/api/login',{'username':'Gob Bluth','password':'demo-pass-123'}).status,401)  # shared display name is ambiguous
   cookie=Response('POST','/api/login',{'username':'gob_two','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   self.assertEqual(Response('GET','/api/state',cookie=cookie).data['user']['username'],'gob_two')
   people=Response('GET','/api/people',cookie=cookie).data
   self.assertEqual([(x['name'],x['username']) for x in people],[('Gob Bluth','gob.bluth')])
 def test_existing_accounts_get_usernames(self):
  import sqlite3
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3'
   old=sqlite3.connect(server.DB);old.execute('CREATE TABLE users(id TEXT PRIMARY KEY,name TEXT UNIQUE,password TEXT,salt TEXT)')
   salt='abc';digest=server.password_digest('demo-pass-123',salt)
   old.executemany('INSERT INTO users VALUES(?,?,?,?)',[('a','Sofía S',digest,salt),('b','sofia s!',digest,salt),('c','Jo',digest,salt)]);old.commit();old.close()
   server.initialize();server.initialize()  # runs twice safely
   with server.db() as c:handles=dict(c.execute('SELECT id,username FROM users').fetchall())
   self.assertEqual(handles,{'a':'sofia_s','b':'sofia_s2','c':'jo_fan'})
   self.assertEqual(Response('POST','/api/login',{'username':'Jo','password':'demo-pass-123'}).status,200)  # old display-name sign-in still works
   self.assertEqual(Response('POST','/api/register',{'name':'Jo','username':'jo2','password':'demo-pass-123'}).status,200)  # no longer unique
 def test_requested_account_removal(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   uid,name=server.REMOVED_ACCOUNTS[0]
   with server.db() as c:
    c.execute('DELETE FROM maintenance')
    c.execute("INSERT INTO users(id,name,password,salt) VALUES(?,?,'x','y')",(uid,name))
    c.execute("INSERT INTO users(id,name,password,salt) VALUES('keep','gob','x','y')")
    c.execute("INSERT INTO users(id,name,password,salt) VALUES('same-name-other-id','Gob2','x','y')")
    c.execute("INSERT INTO sessions VALUES('t1',?,9e9)",(uid,))
    c.execute("INSERT INTO friendships(low,high,sender,status,created) VALUES(?,?,?,'accepted',0)",('keep',uid,uid))
   server.initialize()
   with server.db() as c:
    self.assertIsNone(c.execute('SELECT 1 FROM users WHERE id=?',(uid,)).fetchone())
    self.assertIsNotNone(c.execute("SELECT 1 FROM users WHERE id='keep'").fetchone())
    self.assertIsNotNone(c.execute("SELECT 1 FROM users WHERE id='same-name-other-id'").fetchone())
    self.assertIsNone(c.execute('SELECT 1 FROM sessions WHERE user=?',(uid,)).fetchone())
    self.assertIsNone(c.execute('SELECT 1 FROM friendships WHERE low=? OR high=?',(uid,uid)).fetchone())
   # Runs once: a new account reusing the id later is not touched.
   with server.db() as c:c.execute("INSERT INTO users(id,name,password,salt) VALUES(?,?,'x','y')",(uid,name))
   server.initialize()
   with server.db() as c:self.assertIsNotNone(c.execute('SELECT 1 FROM users WHERE id=?',(uid,)).fetchone())
 def test_artist_profile_cache(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   calls=[];real=server.fetch_artist_profile
   server.fetch_artist_profile=lambda name,*a,**k:(calls.append(name),{'found':True,'name':name,'genres':['pop'],'links':[],'albums':[],'sources':{'musicbrainz':'https://musicbrainz.org/artist/x'}})[1]
   try:
    slug=Response('GET','/api/state').data['artists'][0]['artist_slug']
    first=Response('GET','/api/artist-profile/'+slug).data;second=Response('GET','/api/artist-profile/'+slug).data
    self.assertTrue(first['found']);self.assertEqual(first['genres'],['pop']);self.assertEqual(len(calls),1)  # cached after the first fetch
    self.assertEqual(Response('GET','/api/artist-profile/not-a-real-artist').status,404)
    server.fetch_artist_profile=lambda name,*a,**k:(_ for _ in ()).throw(OSError('offline'))
    with server.db() as c:c.execute('UPDATE artist_profiles SET fetched=0')
    self.assertEqual(Response('GET','/api/artist-profile/'+slug).data['genres'],['pop'])  # stale copy survives an outage
   finally:server.fetch_artist_profile=real
 def test_search_any_artist(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize();server._artist_search_cache.clear()
   mbid='3ceeddbd-fba5-4bdb-99f7-2d028ed5afda';urls=[];real_get,real_fetch=server.open_get,server.fetch_artist_profile
   tribute='00000000-0000-0000-0000-000000000001';real_post=server.listen_post;server._listens_this_year.clear()
   def fake_get(url,**k):
    if 'listenbrainz' in url:return {'payload':{'total_listen_count':9000 if mbid in url else 5}}
    urls.append(url);return {'artists':[{'id':tribute,'name':'Boygenius tribute','score':100,'tags':[{}]*9},{'id':mbid,'name':'boygenius','score':90,'country':'US'}]}
   server.open_get=fake_get
   server.listen_post=lambda url,payload:[{'artist_mbid':mbid,'total_listen_count':50000},{'artist_mbid':tribute,'total_listen_count':40}]
   server.fetch_artist_profile=lambda name,mbid=None,photo=True:{'found':True,'mbid':mbid,'name':'boygenius','genres':['indie rock'],'links':[],'members':[],'sources':{'musicbrainz':'https://musicbrainz.org/artist/'+mbid}}
   try:
    found=Response('GET','/api/artist-search?q=boyg').data['results']
    self.assertEqual(found[0]['name'],'boygenius')  # the more-listened artist ranks first
    Response('GET','/api/artist-search?q=BOYG');self.assertEqual(len(urls),1)  # cached, case-insensitive
    self.assertEqual(Response('GET','/api/artist-search?q=b').data['results'],[])
    cookie=Response('POST','/api/register',{'name':'Ana','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
    Response('POST','/api/concert-log',{'artist':'boygenius','venue':'Forest Hills Stadium','city':'Queens','date':'2023-07-01','artists_seen':[{'artist':'boygenius'}]},cookie)
    page=Response('GET','/api/mb-artist/'+mbid).data
    self.assertEqual(page['name'],'boygenius');self.assertIsNone(page['slug'])
    self.assertEqual([(x['venue'],x['fans']) for x in page['shows']],[('Forest Hills Stadium',1)])
    self.assertEqual(Response('GET','/api/mb-artist/not-an-id').status,404)
   finally:server.open_get,server.fetch_artist_profile,server.listen_post=real_get,real_fetch,real_post
 def test_artist_marks_listed(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   artists=Response('GET','/api/state').data['artists']
   self.assertTrue(artists and all(a['artist_mark']==f"/marks/{a['artist_slug']}.svg" for a in artists))
   for a in artists:self.assertTrue((Path(server.ROOT)/'public'/a['artist_mark'].lstrip('/')).exists())
 def test_profile_with_missing_details(self):
  real=server.open_get
  server.open_get=lambda url,**k:{'id':'f8c0e145-2d97-4c6f-a746-2fe8b33582eb','name':'Mimicking Mars','type':'Group','life-span':{'begin':None},'begin-area':None,'relations':[],'genres':[]}
  try:
   profile=server.fetch_artist_profile('',mbid='f8c0e145-2d97-4c6f-a746-2fe8b33582eb',photo=False)
   self.assertTrue(profile['found']);self.assertIsNone(profile['active_since'])  # small bands often have no start year
  finally:server.open_get=real
 def test_featured_photos(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   pix='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
   def account(name):return Response('POST','/api/register',{'name':name,'password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   ana,ben=account('Ana'),account('Ben')
   post=lambda cookie,featured:Response('POST','/api/feed-post',{'photos':[pix],'featured':featured},cookie).data['id']
   shown,hidden=post(ana,True),post(ana,False)
   featured=lambda:[x['id'] for x in Response('GET','/api/featured-photos').data]
   self.assertEqual(featured(),[shown])
   self.assertEqual(Response('POST','/api/feed-post-feature',{'id':shown,'featured':False},ben).status,404)
   self.assertEqual(featured(),[shown])
   self.assertEqual(Response('POST','/api/feed-post-feature',{'id':hidden,'featured':True},ana).status,200)
   self.assertEqual(sorted(featured()),sorted([shown,hidden]))
   Response('POST','/api/privacy',{'visibility':'private'},ana)
   self.assertEqual(featured(),[])
   self.assertEqual(Response('POST','/api/feed-post-feature',{'id':shown,'featured':'yes'},ana).status,400)
 def test_concert_rating(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   cookie=Response('POST','/api/register',{'name':'Rater','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   payload={'artist':'Tame Impala','venue':'TD Garden','city':'Boston','date':'2026-07-28'}
   rating=lambda:Response('GET','/api/state',cookie=cookie).data['concert_history'][0].get('rating')
   self.assertEqual(Response('POST','/api/concert-log',{**payload,'rating':3.5},cookie).status,200);self.assertEqual(rating(),3.5)
   for bad in (0.25,5.5,-1,'4',True,[4]):self.assertEqual(Response('POST','/api/concert-log',{**payload,'rating':bad},cookie).status,400)
   self.assertEqual(rating(),3.5)
   Response('POST','/api/concert-log',{**payload,'artists_seen':[{'artist':'Tame Impala'},{'artist':'Opener'}]},cookie);self.assertEqual(rating(),3.5)
   Response('POST','/api/concert-log',{**payload,'rating':5},cookie);self.assertEqual(rating(),5)
   Response('POST','/api/concert-log',{**payload,'rating':None},cookie);self.assertIsNone(rating())
   Response('POST','/api/concert-log',{**payload,'rating':0.5},cookie)
   with server.db() as c:
    c.execute("INSERT INTO events(id,artist,venue,city,date,image,metadata) VALUES(?,?,?,?,?,?,?)",('past-rated','Tame Impala','TD Garden','Boston','Jul 28, 2026','violet',json.dumps({'start_date':'2026-07-28'})))
   Response('POST','/api/checkin',{'event':'past-rated'},cookie);self.assertEqual(rating(),0.5)
 def test_complete_journey(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   self.assertEqual(Response('GET','/api/posts/show:noah-kahan').status,200)
   self.assertEqual(Response('GET','/api/posts/city:New%20York').status,200)
   self.assertEqual(Response('GET','/api/posts/chat:noah-kahan').status,403)
   self.assertEqual(Response('POST','/api/checkin',{'event':'noah-kahan'}).status,401)
   a=Response('POST','/api/register',{'name':'Founder','password':'demo-pass-123'});self.assertEqual(a.status,200);cookie=a.headers['Set-Cookie'].split(';')[0]
   self.assertIn('HttpOnly',a.headers['Set-Cookie'])
   self.assertEqual(Response('POST','/api/post',{'scope':'show:olivia-rodrigo','body':'Public without attendance'},cookie).status,200)
   self.assertEqual(Response('POST','/api/post',{'scope':'chat:olivia-rodrigo','body':'Denied'},cookie).status,403)
   for _ in range(2):self.assertEqual(Response('POST','/api/checkin',{'event':'noah-kahan'},cookie).status,200)
   state=Response('GET','/api/state',cookie=cookie).data;self.assertEqual(len(state['attendance']),1)
   # A check-in with no manual log still counts its headliner as an artist seen
   self.assertEqual(state['concert_history'][0]['artists_seen'][0]['artist'],'Noah Kahan');self.assertEqual(state['artists_seen_count'],1)
   self.assertEqual(Response('GET','/api/posts/chat:noah-kahan',cookie=cookie).status,200)
   self.assertEqual(Response('GET','/api/posts/chat:olivia-rodrigo',cookie=cookie).status,403)
   self.assertEqual(Response('POST','/api/post',{'scope':'show:noah-kahan','body':'Hello!','photo':'data:image/png;base64,abcd'},cookie).status,200)
   self.assertEqual(Response('GET','/api/posts/show:noah-kahan').data[0]['attended'],1)
   # The Merch stand category is gone: an old client sending it just makes a normal post.
   self.assertEqual(Response('POST','/api/post',{'scope':'show:noah-kahan','body':'Merch stand display','photo':'data:image/png;base64,abcd','category':'merch'},cookie).status,200)
   self.assertEqual(Response('GET','/api/posts/show:noah-kahan').data[-1]['category'],'general')
   self.assertEqual(Response('GET','/api/posts/show:olivia-rodrigo').data[0]['attended'],0)
   self.assertEqual(Response('POST','/api/checkin',{'event':'missing'},cookie).status,404)
   data=dict(next(event for event in state['events'] if event['id']=='noah-kahan'));data['artist']='Editable artist';self.assertEqual(Response('POST','/api/event',data,cookie).status,200)
   updated=next(event for event in Response('GET','/api/state',cookie=cookie).data['events'] if event['id']==data['id'])
   self.assertEqual(updated['artist'],'Editable artist')
   tagged={'scope':'show:noah-kahan','body':'Where is the merch stand?','tags':['Merch','Questions','Merch']}
   self.assertEqual(Response('POST','/api/post',tagged,cookie).status,200)
   saved=Response('GET','/api/posts/show:noah-kahan').data[-1]
   self.assertEqual(saved['tags'],['Merch','Questions'])
   self.assertEqual(Response('POST','/api/post',{**tagged,'tags':['Invalid']},cookie).status,400)
   self.assertEqual(Response('POST','/api/post',{**tagged,'tags':'Merch'},cookie).status,400)
   self.assertEqual(Response('POST','/api/post',{**tagged,'scope':'chat:olivia-rodrigo'},cookie).status,403)
   self.assertFalse(any(p['body']==tagged['body'] for p in Response('GET','/api/posts/show:olivia-rodrigo').data))
   self.assertFalse([p for p in Response('GET','/api/posts/show:noah-kahan').data if p['category']=='merch'])
   self.assertEqual(Response('POST','/api/post',{**tagged,'scope':'chat:noah-kahan','tags':['Stories']},cookie).status,200)
   self.assertEqual(Response('GET','/api/posts/chat:noah-kahan',cookie=cookie).data[-1]['tags'],['Stories'])
   imported=[e for e in state['events'] if e['source']=='Ticketmaster']
   self.assertGreater(len(imported),0)
   first,second=imported[:2]
   self.assertEqual(Response('GET','/api/posts/show:'+first['id']).status,200)
   self.assertEqual(Response('POST','/api/checkin',{'event':first['id']},cookie).status,200)
   self.assertEqual(Response('GET','/api/posts/chat:'+first['id'],cookie=cookie).status,200)
   self.assertEqual(Response('GET','/api/posts/chat:'+second['id'],cookie=cookie).status,403)
   self.assertEqual(Response('POST','/api/event',first,cookie).status,403)
   server.initialize()
   self.assertEqual(len(Response('GET','/api/state').data['events']),len(state['events']))
   self.assertEqual(Response('POST','/api/logout',{},cookie).status,200)
   self.assertIsNone(Response('GET','/api/state',cookie=cookie).data['user'])
   self.assertEqual(Response('POST','/api/login',{'name':'Founder','password':'incorrect'}).status,401)
   self.assertEqual(Response('POST','/api/login',{'name':'Founder','password':'demo-pass-123'}).status,200)
 def test_import_quality(self):
  snapshot=json.loads((Path(__file__).parent/'ticketmaster-events.json').read_text())
  events=snapshot['events'];self.assertEqual(len(events),len(set(e['id'] for e in events)))
  self.assertFalse(any('PREMIUM PACKAGES' in e['title'].upper() or 'PRESTATION' in e['title'].upper() for e in events))
  upcoming=[e for e in events if e['start_date']>='2026-10-30']
  self.assertEqual(len([e for e in upcoming if e['city']=='Amsterdam']),4)
  self.assertEqual(len([e for e in upcoming if e['city']=='Nanterre']),2)
  self.assertEqual(upcoming[0]['start_date'],'2026-10-30')
  self.assertEqual(upcoming[0]['venue'],'Schottenstein Center')
  self.assertEqual(upcoming[-1]['start_date'],'2027-05-10')
  self.assertTrue(all(e['source_url'].startswith('https://') for e in events))
 def test_multiartist_catalog(self):
  snapshots=server.source_snapshots()
  self.assertTrue({'olivia-rodrigo','noah-kahan','sombr','phoebe-bridgers','gracie-abrams','charli-xcx','tame-impala'}.issubset({s['slug'] for s in snapshots}))
  self.assertEqual(len(snapshots),50)
  events=[e for snapshot in snapshots for e in snapshot['events']]
  self.assertEqual(len(events),len({e['id'] for e in events}))
  for snapshot in snapshots:
   self.assertGreaterEqual(snapshot['source_count'],len(snapshot['events']))
   self.assertTrue(snapshot['source_url'].startswith('https://www.ticketmaster.com/'+snapshot['slug']))
   self.assertTrue(all(e['artist_slug']==snapshot['slug'] for e in snapshot['events']))
   self.assertFalse(any(any(word in e['title'].upper() for word in ['VINYL ROOM','SHUTTLE','FAST TRACK','BISTRONOMY']) for e in snapshot['events']))
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'catalog.sqlite3';server.initialize()
   state=Response('GET','/api/state').data
   self.assertEqual(len(state['artists']),50)
   self.assertTrue(all(isinstance(a['genres'],list) for a in state['artists']))
   self.assertIn('Pop',next(a for a in state['artists'] if a['artist_slug']=='olivia-rodrigo')['genres'])
   self.assertEqual(len([e for e in state['events'] if e['source']=='Demo']),2)
   self.assertTrue(any(e['artist_slug']=='noah-kahan' and e['source']=='Ticketmaster' for e in state['events']))
   before={e['id'] for e in state['events']};server.initialize()
   self.assertEqual(before,{e['id'] for e in Response('GET','/api/state').data['events']})
 def test_personal_photo_feeds(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'feeds.sqlite3';server.initialize()
   def account(name):
    r=Response('POST','/api/register',{'name':name,'password':'test-password-123'})
    cookie=r.headers['Set-Cookie'].split(';')[0]
    return cookie,Response('GET','/api/state',cookie=cookie).data['user']['id']
   alice,alice_id=account('Alice');bob,bob_id=account('Bob')
   image='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6RUAAAAAASUVORK5CYII='
   payload={'body':'My night <3','photo':image,'event_id':'noah-kahan','user':bob_id}
   self.assertEqual(Response('POST','/api/feed-post',payload).status,401)
   self.assertEqual(Response('POST','/api/feed-post',payload,alice).status,200)
   self.assertEqual(Response('POST','/api/feed-post',{'body':'No event needed','photo':image},bob).status,200)
   global_posts=Response('GET','/api/feed').data
   self.assertEqual(len(global_posts),2)
   own=Response('GET','/api/feed/'+alice_id).data
   self.assertEqual(len(own),1);self.assertEqual(own[0]['user'],alice_id)
   self.assertEqual(own[0]['artist'],'Noah Kahan');self.assertEqual(own[0]['attended'],0)
   self.assertEqual(len(Response('GET','/api/event-feed/noah-kahan').data),1)
   self.assertEqual(Response('GET','/api/event-feed/olivia-rodrigo').data,[])
   self.assertEqual(Response('GET','/api/posts/show:noah-kahan').data,[])
   self.assertEqual(Response('GET','/api/state',cookie=alice).data['attendance'],[])
   self.assertEqual(Response('GET','/api/posts/chat:noah-kahan',cookie=alice).status,403)
   self.assertEqual(set(Response('GET','/api/profile/'+alice_id).data),{'id','name','username','visibility','can_view','relationship','blocked','stats'})
   self.assertEqual(Response('GET','/api/profile/unknown').status,404)
   self.assertEqual(Response('POST','/api/feed-post',{**payload,'event_id':'unknown'},alice).status,400)
   self.assertEqual(Response('POST','/api/feed-post',{**payload,'photo':''},alice).status,400)
   self.assertEqual(Response('POST','/api/feed-post',{**payload,'category':'merch'},alice).status,200)  # category ignored now
   self.assertEqual(Response('POST','/api/checkin',{'event':'noah-kahan'},alice).status,200)
   self.assertTrue(all(p['attended'] for p in Response('GET','/api/feed/'+alice_id).data))
   self.assertFalse(Response('GET','/api/feed/'+bob_id).data[0]['attended'])
   server.initialize();self.assertEqual(len(Response('GET','/api/feed').data),3)
 def test_notifications(self):
  import time
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'bell.sqlite3';server.initialize()
   def account(name):
    cookie=Response('POST','/api/register',{'name':name,'password':'password-test-123'}).headers['Set-Cookie'].split(';')[0]
    return cookie,Response('GET','/api/state',cookie=cookie).data['user']['id']
   maya,mid=account('Maya');leo,lid=account('Leo');troll,tid=account('Troll')
   self.assertEqual(Response('GET','/api/notifications').status,401)
   self.assertEqual(Response('POST','/api/notifications-seen').status,401)
   self.assertEqual(Response('GET','/api/notifications',cookie=leo).data,{'items':[],'unread':0})
   # A request shows up for the recipient only, unread
   Response('POST','/api/friend',{'user':lid,'action':'request'},maya)
   bell=Response('GET','/api/notifications',cookie=leo).data
   self.assertEqual(bell['unread'],1);self.assertEqual([(i['kind'],i['user']['id'],i['unread']) for i in bell['items']],[('request',mid,True)])
   self.assertNotIn('password',bell['items'][0]['user'])
   self.assertEqual(Response('GET','/api/notifications',cookie=maya).data['items'],[])
   # Opening the panel marks everything seen; the request stays listed so it can be answered
   self.assertEqual(Response('POST','/api/notifications-seen',{},leo).status,200)
   bell=Response('GET','/api/notifications',cookie=leo).data
   self.assertEqual(bell['unread'],0);self.assertEqual(len(bell['items']),1);self.assertFalse(bell['items'][0]['unread'])
   # Accepting tells the sender and clears the request for the recipient
   time.sleep(0.01);Response('POST','/api/friend',{'user':mid,'action':'accept'},leo)
   self.assertEqual(Response('GET','/api/notifications',cookie=leo).data['items'],[])
   bell=Response('GET','/api/notifications',cookie=maya).data
   self.assertEqual(bell['unread'],1);self.assertEqual([(i['kind'],i['user']['name']) for i in bell['items']],[('accepted','Leo')])
   # A declined request disappears
   Response('POST','/api/friend',{'user':lid,'action':'request'},troll)
   self.assertEqual(Response('GET','/api/notifications',cookie=leo).data['unread'],1)
   Response('POST','/api/friend',{'user':tid,'action':'decline'},leo)
   self.assertEqual(Response('GET','/api/notifications',cookie=leo).data['items'],[])
   # Blocked people (either direction) produce no notifications
   Response('POST','/api/block',{'user':tid,'blocked':True},leo)
   self.assertEqual(Response('POST','/api/friend',{'user':lid,'action':'request'},troll).status,403)
   with server.db() as c:
    low,high=sorted([lid,tid]);c.execute("INSERT INTO friendships(low,high,sender,status,created) VALUES(?,?,?,'pending',?)",(low,high,tid,time.time()))
   self.assertEqual(Response('GET','/api/notifications',cookie=leo).data,{'items':[],'unread':0})
   Response('POST','/api/block',{'user':tid,'blocked':False},leo)
   self.assertEqual(Response('GET','/api/notifications',cookie=leo).data['unread'],1)
   Response('POST','/api/block',{'user':lid,'blocked':True},troll)
   with server.db() as c:c.execute("INSERT INTO friendships(low,high,sender,status,created) VALUES(?,?,?,'pending',?)",(low,high,tid,time.time()))
   self.assertEqual(Response('GET','/api/notifications',cookie=leo).data['items'],[])
 def test_profile_stats_visibility(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'stats.sqlite3';server.initialize()
   def account(name):
    cookie=Response('POST','/api/register',{'name':name,'password':'password-test-123'}).headers['Set-Cookie'].split(';')[0]
    return cookie,Response('GET','/api/state',cookie=cookie).data['user']['id']
   owner,uid=account('Owner');friend,fid=account('Friend');stranger,sid=account('Stranger')
   Response('POST','/api/checkin',{'event':'noah-kahan'},owner)
   stats=Response('GET','/api/profile/'+uid,cookie=stranger).data['stats']   # public: anyone sees them
   self.assertEqual((stats['events'],stats['points'],stats['checkins']),(1,100,1))
   self.assertIn('stats',Response('GET','/api/profile/'+uid).data)
   Response('POST','/api/privacy',{'visibility':'private'},owner)
   for cookie in ('',stranger,friend):self.assertNotIn('stats',Response('GET','/api/profile/'+uid,cookie=cookie).data)
   Response('POST','/api/friend',{'user':uid,'action':'request'},friend);Response('POST','/api/friend',{'user':fid,'action':'accept'},owner)
   self.assertEqual(Response('GET','/api/profile/'+uid,cookie=friend).data['stats']['checkins'],1)
   self.assertNotIn('stats',Response('GET','/api/profile/'+uid,cookie=stranger).data)
   Response('POST','/api/privacy',{'visibility':'public'},owner);Response('POST','/api/block',{'user':sid,'blocked':True},owner)
   self.assertNotIn('stats',Response('GET','/api/profile/'+uid,cookie=stranger).data)
 def test_friends_and_communities(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'social.sqlite3';server.initialize()
   def account(name):
    response=Response('POST','/api/register',{'name':name,'password':'password-test-123'})
    cookie=response.headers['Set-Cookie'].split(';')[0]
    return cookie,Response('GET','/api/state',cookie=cookie).data['user']['id']
   alice,aid=account('Alice');bob,bid=account('Bob');eve,eid=account('Eve')
   self.assertEqual(Response('GET','/api/people').status,401)
   self.assertEqual(Response('POST','/api/friend',{'user':bid,'action':'request'},alice).status,200)
   self.assertEqual(Response('POST','/api/friend',{'user':bid,'action':'request'},alice).status,200)
   self.assertEqual(next(p for p in Response('GET','/api/people',cookie=bob).data if p['id']==aid)['relationship'],'received')
   self.assertEqual(Response('POST','/api/friend',{'user':bid,'action':'accept'},alice).status,403)
   self.assertEqual(Response('POST','/api/friend',{'user':aid,'action':'accept'},bob).status,200)
   self.assertEqual(next(p for p in Response('GET','/api/people',cookie=alice).data if p['id']==bid)['relationship'],'friend')
   self.assertEqual(next(p for p in Response('GET','/api/people',cookie=eve).data if p['id']==bid)['relationship'],'none')
   self.assertEqual(Response('POST','/api/friend',{'user':aid,'action':'request'},alice).status,400)
   self.assertEqual(Response('POST','/api/friend',{'user':bid,'action':'remove'},alice).status,200)
   self.assertEqual(Response('POST','/api/friend',{'user':bid,'action':'request'},alice).status,200)
   self.assertEqual(Response('POST','/api/friend',{'user':aid,'action':'decline'},bob).status,200)
   rooms=Response('GET','/api/communities').data;baseline_count=len(rooms);self.assertGreaterEqual(baseline_count,100);self.assertTrue(all(r['members']==0 for r in rooms))
   cid=rooms[0]['id']
   self.assertEqual(Response('GET','/api/community/'+cid,cookie=alice).status,200)
   self.assertEqual(Response('POST','/api/community-message',{'community':cid,'body':'No access'},eve).status,403)
   for _ in range(2):self.assertEqual(Response('POST','/api/community-join',{'community':cid},alice).status,200)
   self.assertEqual(Response('GET','/api/community/'+cid,cookie=alice).data['members'],1)
   self.assertEqual(Response('POST','/api/community-message',{'community':cid,'body':'Hello crowd'},alice).status,200)
   self.assertEqual(Response('GET','/api/community/'+cid,cookie=eve).status,200)
   Response('POST','/api/community-join',{'community':cid},bob)
   self.assertEqual(Response('GET','/api/community/'+cid,cookie=bob).data['messages'][0]['body'],'Hello crowd')
   Response('POST','/api/community-leave',{'community':cid},alice)
   self.assertEqual(Response('GET','/api/community/'+cid,cookie=alice).status,200)
   custom=Response('POST','/api/community-create',{'name':'Our concert group','description':'A group for our next night out','category':'venues'},alice)
   self.assertEqual(custom.status,200)
   self.assertEqual(Response('GET','/api/community/'+custom.data['id'],cookie=alice).data['community']['category'],'venues')
   self.assertEqual(Response('POST','/api/community-create',{'name':'Invalid category','description':'Some description here','category':'unknown'},alice).status,400)
   categorized=Response('GET','/api/communities').data
   self.assertEqual(len([r for r in categorized if r['category']=='artists']),50)
   self.assertEqual(len([r for r in categorized if r['category']=='venues']),31)
   self.assertGreater(len([r for r in categorized if r['category']=='tours']),5)
   self.assertTrue(server.GENERAL_TOPICS.issubset({r['subcategory'] for r in categorized if r['category']=='general'}))
   self.assertEqual(Response('GET','/api/community/'+custom.data['id'],cookie=alice).data['members'],1)
   self.assertEqual(Response('GET','/api/community/'+custom.data['id'],cookie=bob).status,200)
   server.initialize();self.assertEqual(len(Response('GET','/api/communities').data),baseline_count+1)
   general=Response('POST','/api/community-create',{'name':'Outfit ideas','description':'Planning what to wear','category':'general','subcategory':'outfits'},alice)
   self.assertEqual(general.status,200)
   self.assertEqual(Response('GET','/api/community/'+general.data['id'],cookie=alice).data['community']['subcategory'],'outfits')
   self.assertEqual(Response('POST','/api/community-create',{'name':'Invalid topic','description':'A description','category':'general','subcategory':'invalid'},alice).status,400)
 def test_profile_privacy(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'privacy.sqlite3';server.initialize()
   def account(name):
    r=Response('POST','/api/register',{'name':name,'password':'test-password-123'})
    cookie=r.headers['Set-Cookie'].split(';')[0]
    return cookie,Response('GET','/api/state',cookie=cookie).data['user']['id']
   owner,uid=account('Owner');friend,fid=account('Friend');stranger,sid=account('Stranger')
   Response('POST','/api/feed-post',{'body':'Private memory','photo':'data:image/png;base64,test','event_id':'noah-kahan'},owner)
   self.assertEqual(len(Response('GET','/api/feed').data),1)
   self.assertEqual(Response('POST','/api/privacy',{'visibility':'private'}).status,401)
   self.assertEqual(Response('POST','/api/privacy',{'visibility':'invalid'},owner).status,400)
   self.assertEqual(Response('POST','/api/privacy',{'visibility':'private','user':sid},owner).status,200)
   self.assertEqual(Response('GET','/api/state',cookie=owner).data['user']['visibility'],'private')
   self.assertEqual(Response('GET','/api/state',cookie=stranger).data['user']['visibility'],'public')
   for cookie in ('',friend,stranger):
    self.assertFalse(Response('GET','/api/profile/'+uid,cookie=cookie).data['can_view'])
    for route in ('/api/feed','/api/feed/'+uid,'/api/event-feed/noah-kahan'):
     self.assertEqual(Response('GET',route,cookie=cookie).data,[])
   self.assertEqual(len(Response('GET','/api/feed/'+uid,cookie=owner).data),1)
   Response('POST','/api/friend',{'user':uid,'action':'request'},friend)
   self.assertEqual(Response('GET','/api/feed/'+uid,cookie=friend).data,[])
   Response('POST','/api/friend',{'user':fid,'action':'accept'},owner)
   self.assertTrue(Response('GET','/api/profile/'+uid,cookie=friend).data['can_view'])
   for route in ('/api/feed','/api/feed/'+uid,'/api/event-feed/noah-kahan'):
    self.assertEqual(len(Response('GET',route,cookie=friend).data),1)
   self.assertEqual(Response('GET','/api/feed',cookie=stranger).data,[])
   Response('POST','/api/friend',{'user':fid,'action':'remove'},owner)
   self.assertEqual(Response('GET','/api/feed/'+uid,cookie=friend).data,[])
   Response('POST','/api/post',{'scope':'show:noah-kahan','body':'Public discussion'},owner)
   self.assertEqual(len(Response('GET','/api/posts/show:noah-kahan').data),1)
   server.initialize();self.assertEqual(Response('GET','/api/state',cookie=owner).data['user']['visibility'],'private')
   Response('POST','/api/privacy',{'visibility':'public'},owner)
   self.assertEqual(len(Response('GET','/api/feed').data),1)
 def test_shared_venue_chat(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'venues.sqlite3';server.initialize()
   with server.db() as c:
    for eid,artist,venue,city in [('night-1','Olivia Rodrigo','TD Garden','Boston'),('night-2','Olivia Rodrigo','TD Garden','Boston'),('night-3','Olivia Rodrigo','TD Garden','Boston'),('other-artist','Another artist','TD Garden','Boston'),('other-venue','Olivia Rodrigo','Another venue','Boston'),('other-city','Olivia Rodrigo','TD Garden','Another city')]:
     c.execute('INSERT INTO events(id,artist,venue,city,date,image) VALUES(?,?,?,?,?,?)',(eid,artist,venue,city,'Test date','violet'))
   events={e['id']:e for e in Response('GET','/api/state').data['events']}
   key=events['night-1']['venue_key']
   self.assertTrue(all(events[eid]['venue_key']==key for eid in ['night-2','night-3','other-artist']))
   self.assertNotEqual(events['other-venue']['venue_key'],key)
   self.assertNotEqual(events['other-city']['venue_key'],key)
   scope='venue:'+key
   self.assertEqual(Response('GET','/api/posts/'+scope).status,200)
   reg=Response('POST','/api/register',{'name':'Venue fan','password':'test-password-123'});cookie=reg.headers['Set-Cookie'].split(';')[0]
   self.assertEqual(Response('POST','/api/post',{'scope':scope,'body':'Which entrance is best?'},cookie).status,200)
   for eid in ['night-1','night-2','night-3','other-artist']:
    posts=Response('GET','/api/posts/venue:'+events[eid]['venue_key']).data
    self.assertEqual(posts[0]['body'],'Which entrance is best?')
   self.assertEqual(Response('GET','/api/posts/venue:'+events['other-venue']['venue_key']).data,[])
   self.assertEqual(Response('GET','/api/posts/venue:unknown').status,403)
   self.assertEqual(Response('GET','/api/state',cookie=cookie).data['attendance'],[])
   Response('POST','/api/checkin',{'event':'night-1'},cookie)
   self.assertEqual(Response('GET','/api/posts/chat:night-2',cookie=cookie).status,403)
 def test_chat_threads(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'threads.sqlite3';server.initialize()
   def account(name):
    r=Response('POST','/api/register',{'name':name,'password':'test-password-123'})
    return r.headers['Set-Cookie'].split(';')[0]
   owner=account('Thread starter');reader=account('Reader')
   payload={'scope':'show:noah-kahan','title':'Meetup before the show','body':'Where should we meet?'}
   self.assertEqual(Response('POST','/api/thread-create',payload).status,401)
   public=Response('POST','/api/thread-create',payload,owner);self.assertEqual(public.status,200);tid=public.data['id']
   self.assertEqual(Response('GET','/api/thread/'+tid).status,200)
   self.assertEqual(len(Response('GET','/api/threads/show%3Anoah-kahan').data),1)
   self.assertEqual(Response('GET','/api/threads/show%3Aolivia-rodrigo').data,[])
   self.assertEqual(Response('POST','/api/thread-reply',{'thread':tid,'body':'I am in!'},reader).status,200)
   self.assertEqual(Response('GET','/api/thread/'+tid).data['replies'][0]['body'],'I am in!')
   self.assertEqual(Response('GET','/api/threads/show:noah-kahan').data[0]['replies'],1)
   self.assertEqual(Response('POST','/api/thread-create',{**payload,'scope':'chat:noah-kahan'},owner).status,403)
   Response('POST','/api/checkin',{'event':'noah-kahan'},owner)
   private=Response('POST','/api/thread-create',{**payload,'scope':'chat:noah-kahan'},owner).data['id']
   self.assertEqual(Response('GET','/api/thread/'+private,cookie=reader).status,403)
   self.assertEqual(Response('POST','/api/thread-reply',{'thread':private,'body':'No access'},reader).status,403)
   cid='charli-xcx-fans';Response('POST','/api/community-join',{'community':cid},owner)
   group=Response('POST','/api/thread-create',{**payload,'scope':'community:'+cid},owner).data['id']
   self.assertEqual(Response('GET','/api/threads/community:'+cid,cookie=reader).status,200)
   self.assertEqual(Response('GET','/api/thread/'+group,cookie=reader).status,200)
   self.assertEqual(Response('POST','/api/thread-reply',{'thread':group,'body':'Must join first'},reader).status,403)
   Response('POST','/api/community-join',{'community':cid},reader)
   self.assertEqual(Response('GET','/api/thread/'+group,cookie=reader).status,200)
   Response('POST','/api/community-leave',{'community':cid},reader)
   self.assertEqual(Response('GET','/api/thread/'+group,cookie=reader).status,200)
   self.assertEqual(Response('POST','/api/thread-reply',{'thread':tid,'body':''},reader).status,400)
   self.assertEqual(Response('GET','/api/thread/unknown').status,404)
   self.assertEqual(Response('GET','/api/posts/show:noah-kahan').data,[])
   server.initialize();self.assertEqual(Response('GET','/api/thread/'+tid).data['thread']['title'],payload['title'])
   replyid=Response('GET','/api/thread/'+tid).data['replies'][0]['id']
   self.assertEqual(Response('POST','/api/thread-reply-delete',{'id':replyid},owner).status,403)
   self.assertEqual(Response('POST','/api/thread-delete',{'id':tid},reader).status,403)
   self.assertEqual(Response('POST','/api/thread-reply-delete',{'id':replyid}).status,401)
   self.assertEqual(Response('POST','/api/thread-reply-delete',{'id':replyid},reader).status,200)
   self.assertEqual(Response('GET','/api/thread/'+tid).data['replies'],[])
   self.assertEqual(Response('GET','/api/threads/show:noah-kahan').data[0]['replies'],0)
   Response('POST','/api/thread-reply',{'thread':tid,'body':'Another comment'},reader)
   self.assertEqual(Response('POST','/api/thread-delete',{'id':tid},owner).status,200)
   self.assertEqual(Response('GET','/api/thread/'+tid).status,404)
   self.assertEqual(Response('GET','/api/threads/show:noah-kahan').data,[])
   self.assertEqual(Response('POST','/api/thread-reply',{'thread':tid,'body':'Too late'},reader).status,404)
   with server.db() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM thread_replies WHERE thread=?',(tid,)).fetchone()[0],0)

 def test_carousel_posts(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'carousels.sqlite3';server.initialize()
   r=Response('POST','/api/register',{'name':'Photo fan','password':'test-password-123'});cookie=r.headers['Set-Cookie'].split(';')[0]
   uid=Response('GET','/api/state',cookie=cookie).data['user']['id']
   photos=['data:image/png;base64,AAAA','data:image/jpeg;base64,BBBB','data:image/webp;base64,CCCC']
   payload={'photos':photos,'body':'Our night in three photos','event_id':'noah-kahan'}
   created=Response('POST','/api/feed-post',payload,cookie);self.assertEqual(created.status,200);pid=created.data['id']
   self.assertEqual(Response('GET','/api/photo-post/'+pid).data['photos'],photos)
   self.assertEqual(Response('GET','/api/photo-post/unknown').status,404)
   for route in ['/api/feed','/api/feed/'+uid,'/api/event-feed/noah-kahan']:
    post=Response('GET',route).data[0];self.assertEqual(post['photos'],photos);self.assertEqual(post['photo'],photos[0])
   for invalid in [[],photos*4,'not a list',['data:text/html;base64,AAAA']]:
    self.assertEqual(Response('POST','/api/feed-post',{**payload,'photos':invalid},cookie).status,400)
   Response('POST','/api/privacy',{'visibility':'private'},cookie)
   self.assertEqual(Response('GET','/api/event-feed/noah-kahan').data,[])
   self.assertEqual(Response('GET','/api/photo-post/'+pid).status,404)
   self.assertEqual(Response('GET','/api/photo-post/'+pid,cookie=cookie).data['photos'],photos)
   self.assertEqual(Response('GET','/api/feed/'+uid,cookie=cookie).data[0]['photos'],photos)
   server.initialize();self.assertEqual(Response('GET','/api/feed/'+uid,cookie=cookie).data[0]['photos'],photos)
 def test_points_and_leaderboards(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'points.sqlite3';server.initialize()
   def account(name):
    r=Response('POST','/api/register',{'name':name,'password':'test-password-123'})
    cookie=r.headers['Set-Cookie'].split(';')[0]
    return cookie,Response('GET','/api/state',cookie=cookie).data['user']['id']
   alice,aid=account('Alice');bob,bid=account('Bob');private,pid=account('Private member')
   first=Response('POST','/api/checkin',{'event':'noah-kahan','points':999999},alice).data
   self.assertEqual(first['points_awarded'],100)
   repeat=Response('POST','/api/checkin',{'event':'noah-kahan'},alice).data
   self.assertEqual(repeat['points_awarded'],0);self.assertEqual(repeat['total_points'],100)
   Response('POST','/api/checkin',{'event':'olivia-rodrigo'},alice)
   Response('POST','/api/checkin',{'event':'noah-kahan'},bob)
   Response('POST','/api/checkin',{'event':'noah-kahan'},private)
   Response('POST','/api/privacy',{'visibility':'private'},private)
   self.assertEqual(Response('GET','/api/state',cookie=alice).data['points'],200)
   self.assertEqual(Response('GET','/api/leaderboards').data['entries'],[])
   self.assertEqual(Response('POST','/api/leaderboard-preference',{'enabled':True}).status,401)
   self.assertEqual(Response('POST','/api/leaderboard-preference',{'enabled':'yes'},alice).status,400)
   for cookie in [alice,bob]:Response('POST','/api/leaderboard-preference',{'enabled':True},cookie)
   board=Response('GET','/api/leaderboards').data
   self.assertEqual([p['id'] for p in board['entries']],[aid,bid]);self.assertEqual(board['entries'][0]['points'],200)
   self.assertNotIn(pid,[p['id'] for p in board['entries']])
   self.assertEqual(Response('GET','/api/leaderboards?scope=friends').status,401)
   self.assertEqual(len(Response('GET','/api/leaderboards?scope=friends',cookie=alice).data['entries']),1)
   Response('POST','/api/friend',{'user':bid,'action':'request'},alice);Response('POST','/api/friend',{'user':aid,'action':'accept'},bob)
   self.assertEqual(len(Response('GET','/api/leaderboards?scope=friends',cookie=alice).data['entries']),2)
   cutoff=server.datetime.now(server.ZoneInfo('America/New_York')).replace(day=1,hour=0,minute=0,second=0,microsecond=0).timestamp()
   with server.db() as c:c.execute('UPDATE attendance SET created=? WHERE user=? AND event=?',(cutoff-60,aid,'olivia-rodrigo'))
   monthly=Response('GET','/api/leaderboards?period=month').data['entries']
   self.assertEqual([p['points'] for p in monthly],[100,100]);self.assertEqual([p['rank'] for p in monthly],[1,1])
   self.assertEqual(Response('GET','/api/state',cookie=alice).data['points'],200)
   Response('POST','/api/leaderboard-preference',{'enabled':False},alice)
   self.assertNotIn(aid,[p['id'] for p in Response('GET','/api/leaderboards').data['entries']])
   server.initialize();self.assertEqual(Response('GET','/api/state',cookie=bob).data['points'],100)
 def test_log_photos_blurb_and_friends(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'log-details.sqlite3';server.initialize()
   def account(name):
    cookie=Response('POST','/api/register',{'name':name,'password':'password-test-123'}).headers['Set-Cookie'].split(';')[0]
    return cookie,Response('GET','/api/state',cookie=cookie).data['user']['id']
   alice,aid=account('Alice');bob,bid=account('Bob');eve,eid=account('Eve')
   Response('POST','/api/friend',{'user':bid,'action':'request'},alice);Response('POST','/api/friend',{'user':aid,'action':'accept'},bob)
   pix='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
   show={'artist':'boygenius','venue':'Forest Hills Stadium','city':'Queens','date':'2023-07-01'}
   self.assertEqual(Response('POST','/api/concert-log',{**show,'friends':[eid]},alice).status,400)  # not a friend
   self.assertEqual(Response('POST','/api/concert-log',{**show,'blurb':'x'*2001},alice).status,400)
   self.assertEqual(Response('POST','/api/concert-log',{**show,'photos':['not a photo']},alice).status,400)
   r=Response('POST','/api/concert-log',{**show,'rating':4.5,'blurb':' Best night. ','friends':[bid],'photos':[pix,pix]},alice);self.assertEqual(r.status,200)
   log=Response('GET','/api/state',cookie=alice).data['concert_history'][0]
   self.assertEqual((log['rating'],log['blurb'],log['friends'],len(log['photos'])),(4.5,'Best night.',['Bob'],2))
   self.assertTrue(all(src.startswith('/api/media/feed/') for src in log['photos']))
   post=next(x for x in Response('GET','/api/feed').data if x['id']==log['photo_post'])
   self.assertEqual((post['artist'],post['city'],post['body']),('boygenius','Queens','Best night.'))
   # Saving again without the new fields keeps them; skipping photos keeps the earlier ones.
   self.assertEqual(Response('POST','/api/concert-log',show,alice).status,200)
   log=Response('GET','/api/state',cookie=alice).data['concert_history'][0]
   self.assertEqual((log['blurb'],log['friends'],len(log['photos'])),('Best night.',['Bob'],2))
   # Editing later: new photos join the same post, the caption follows the blurb, and the cap is 10.
   self.assertEqual(log['friend_ids'],[bid])
   self.assertEqual(Response('POST','/api/concert-log',{**show,'blurb':'Still thinking about it.','photos':[pix]},alice).status,200)
   log2=Response('GET','/api/state',cookie=alice).data['concert_history'][0]
   self.assertEqual((log2['photo_post'],len(log2['photos']),log2['blurb']),(log['photo_post'],3,'Still thinking about it.'))
   self.assertEqual(next(x for x in Response('GET','/api/feed').data if x['id']==log['photo_post'])['body'],'Still thinking about it.')
   self.assertEqual(Response('POST','/api/concert-log',{**show,'photos':[pix]*8},alice).status,400)
   # Polaroid background: only listed backgrounds are accepted, and it is saved on the photo post.
   from unittest.mock import patch
   self.assertEqual(Response('POST','/api/concert-log',{**show,'backdrop':'nope'},alice).status,400)
   with patch.object(server,'backdrops',return_value=[{'id':'disco-balls','name':'Disco balls','url':'/backdrops/disco-balls.jpg'}]):
    self.assertEqual(Response('POST','/api/concert-log',{**show,'backdrop':'disco-balls'},alice).status,200)
    self.assertEqual(Response('GET','/api/state',cookie=alice).data['concert_history'][0]['backdrop'],'disco-balls')
    self.assertEqual(next(x for x in Response('GET','/api/feed').data if x['id']==log['photo_post'])['backdrop'],'disco-balls')
    self.assertEqual(Response('POST','/api/feed-post',{'photos':[pix],'backdrop':'disco-balls'},bob).status,200)
    self.assertEqual(Response('POST','/api/feed-post',{'photos':[pix],'backdrop':'../etc'},bob).status,400)
 def test_moderation(self):
  from unittest.mock import patch
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'mod.sqlite3';server.initialize()
   def account(name):
    response=Response('POST','/api/register',{'name':name,'password':'password-test-123'})
    cookie=response.headers['Set-Cookie'].split(';')[0]
    return cookie,Response('GET','/api/state',cookie=cookie).data['user']['id']
   alice,aid=account('Alice');troll,tid=account('Troll');mod,mid=account('Mod')
   # accounts made before this feature (created is NULL) count as established
   with server.db() as c:c.execute('UPDATE users SET created=NULL')
   with patch.dict(server.os.environ,{'ADMIN_USERNAMES':'@Mod_fan, nobody'}):server.initialize()
   self.assertEqual(Response('GET','/api/state',cookie=mod).data['user']['is_admin'],1)
   self.assertEqual(Response('GET','/api/state',cookie=alice).data['user']['is_admin'],0)
   cid=Response('GET','/api/communities').data[0]['id']
   for who in (alice,troll):Response('POST','/api/community-join',{'community':cid},who)
   self.assertEqual(Response('POST','/api/community-message',{'community':cid,'body':'you are awful'},troll).status,200)
   msg=Response('GET','/api/community/'+cid,cookie=alice).data['messages'][0]['id']
   # reports: validated, one per person per item, never your own
   self.assertEqual(Response('POST','/api/report',{'target_type':'message','target_id':msg,'reason':'harassment'}).status,401)
   self.assertEqual(Response('POST','/api/report',{'target_type':'message','target_id':msg,'reason':'meh'},alice).status,400)
   self.assertEqual(Response('POST','/api/report',{'target_type':'nope','target_id':msg,'reason':'spam'},alice).status,400)
   self.assertEqual(Response('POST','/api/report',{'target_type':'message','target_id':'missing','reason':'spam'},alice).status,404)
   self.assertEqual(Response('POST','/api/report',{'target_type':'message','target_id':msg,'reason':'spam'},troll).status,400)
   for _ in range(2):self.assertEqual(Response('POST','/api/report',{'target_type':'message','target_id':msg,'reason':'harassment','note':'rude'},alice).status,200)
   self.assertEqual(Response('POST','/api/report',{'target_type':'user','target_id':tid,'reason':'harassment'},alice).status,200)
   # only admins see the queue
   self.assertEqual(Response('GET','/api/admin/reports',cookie=alice).status,403)
   self.assertEqual(Response('GET','/api/admin/reports').status,403)
   queue=Response('GET','/api/admin/reports',cookie=mod).data['items']
   item=next(g for g in queue if g['target_type']=='message');self.assertEqual(item['reports'],1);self.assertEqual(item['text'],'you are awful');self.assertEqual(item['author']['id'],tid);self.assertEqual(item['reasons'][0]['note'],'rude')
   self.assertEqual(Response('POST','/api/admin/action',{'action':'hide','target_type':'message','target_id':msg},alice).status,403)
   # hiding removes it for everyone and closes its reports; unhiding brings it back
   self.assertEqual(Response('POST','/api/admin/action',{'action':'hide','target_type':'message','target_id':msg},mod).status,200)
   self.assertEqual(Response('GET','/api/community/'+cid,cookie=alice).data['messages'],[])
   self.assertFalse(any(g['target_type']=='message' for g in Response('GET','/api/admin/reports',cookie=mod).data['items']))
   self.assertTrue(any(g['target_id']==msg and g['hidden'] for g in Response('GET','/api/admin/reports?status=closed',cookie=mod).data['items']))
   self.assertEqual(Response('POST','/api/admin/action',{'action':'unhide','target_type':'message','target_id':msg},mod).status,200)
   self.assertEqual(len(Response('GET','/api/community/'+cid,cookie=alice).data['messages']),1)
   # blocking hides each other's messages and profiles, ends friendships, stops requests
   Response('POST','/api/friend',{'user':tid,'action':'request'},alice)
   self.assertEqual(Response('POST','/api/block',{'user':aid,'blocked':True},alice).status,400)
   self.assertEqual(Response('POST','/api/block',{'user':tid,'blocked':True},alice).status,200)
   self.assertEqual(Response('GET','/api/community/'+cid,cookie=alice).data['messages'],[])
   self.assertEqual(len(Response('GET','/api/community/'+cid,cookie=mod).data['messages']),1)
   self.assertTrue(Response('GET','/api/profile/'+tid,cookie=alice).data['blocked'])
   self.assertFalse(Response('GET','/api/profile/'+aid,cookie=troll).data['can_view'])
   self.assertFalse(Response('GET','/api/profile/'+aid,cookie=troll).data['blocked'])   # they aren't told they were blocked
   self.assertEqual(Response('POST','/api/friend',{'user':aid,'action':'request'},troll).status,403)
   self.assertNotIn(tid,[p['id'] for p in Response('GET','/api/people',cookie=alice).data])
   self.assertEqual(Response('GET','/api/profile/'+tid,cookie=alice).data['relationship'],'none')   # the pending request was cleared
   self.assertEqual(Response('POST','/api/block',{'user':tid,'blocked':False},alice).status,200)
   self.assertEqual(len(Response('GET','/api/community/'+cid,cookie=alice).data['messages']),1)
   # banning signs them out, blocks sign-in, hides their posts, and can be undone
   self.assertEqual(Response('POST','/api/admin/action',{'action':'ban','target_type':'user','target_id':mid},mod).status,400)
   self.assertEqual(Response('POST','/api/admin/action',{'action':'ban','target_type':'message','target_id':msg},mod).status,200)
   self.assertIsNone(Response('GET','/api/state',cookie=troll).data['user'])
   self.assertEqual(Response('POST','/api/login',{'username':'troll_fan','password':'password-test-123'}).status,403)
   self.assertEqual(Response('GET','/api/community/'+cid,cookie=alice).data['messages'],[])
   self.assertEqual(Response('GET','/api/profile/'+tid,cookie=alice).status,404)
   self.assertFalse(any(g['target_type']=='message' for g in Response('GET','/api/admin/reports',cookie=mod).data['items']))
   self.assertEqual(Response('POST','/api/admin/action',{'action':'unban','target_type':'user','target_id':tid},mod).status,200)
   self.assertEqual(Response('POST','/api/login',{'username':'troll_fan','password':'password-test-123'}).status,200)
   with server.db() as c:
    self.assertEqual([r['action'] for r in c.execute('SELECT action FROM mod_actions ORDER BY created')],['hide','unhide','ban','unban'])
 def test_posting_limits(self):
  with tempfile.TemporaryDirectory() as tmp:
   server.DB=Path(tmp)/'limits.sqlite3';server.initialize()
   cookie=Response('POST','/api/register',{'name':'Newbie','password':'password-test-123'}).headers['Set-Cookie'].split(';')[0]
   cid=Response('GET','/api/communities').data[0]['id'];Response('POST','/api/community-join',{'community':cid},cookie)
   # brand-new accounts can't post links on day one
   self.assertEqual(Response('POST','/api/community-message',{'community':cid,'body':'cheap tix at scam.com'},cookie).status,429)
   self.assertEqual(Response('POST','/api/community-message',{'community':cid,'body':'see https://x.io'},cookie).status,429)
   # and they can send 8 messages a minute
   for i in range(8):self.assertEqual(Response('POST','/api/community-message',{'community':cid,'body':f'hi {i}'},cookie).status,200)
   self.assertEqual(Response('POST','/api/community-message',{'community':cid,'body':'one more'},cookie).status,429)
   with server.db() as c:c.execute('UPDATE users SET created=?',(server.time.time()-2*86400,))
   self.assertEqual(Response('POST','/api/community-message',{'community':cid,'body':'tickets at https://example.com'},cookie).status,200)
 def test_sql_has_no_bare_percent_for_postgres(self):
  # psycopg treats '%' as a placeholder, so a literal one (e.g. LIKE 'image/%') breaks only on the live site.
  import ast,database
  tree=ast.parse(Path(server.__file__).read_text(encoding='utf-8'))
  queries=[n.value for n in ast.walk(tree) if isinstance(n,ast.Constant) and isinstance(n.value,str) and n.value.lstrip().startswith(('SELECT','INSERT','UPDATE','DELETE','CREATE'))]
  self.assertGreater(len(queries),100)
  for query in queries:self.assertNotIn('%',database.postgres_sql(query).replace('%s',''),query)
 def test_sigv4_presign_matches_aws_example(self):
  # AWS's published S3 query-string signing example (GET /test.txt, 2013-05-24, us-east-1).
  url=server.sigv4_presign('GET','examplebucket.s3.amazonaws.com','/test.txt','AKIAIOSFODNN7EXAMPLE','wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY','us-east-1',86400,'20130524T000000Z')
  self.assertTrue(url.endswith('X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404'))
 def test_media_uploads(self):
  from unittest.mock import patch
  def raw(method,path,body=b'',cookie=''):
   h=object.__new__(server.Handler);h.path=path;h.headers={'Content-Length':str(len(body)),'Cookie':cookie,'Content-Type':'image/jpeg'};h.rfile=io.BytesIO(body);h.wfile=io.BytesIO();out={'headers':{}}
   h.send_response=lambda status:out.update(status=status);h.send_header=lambda k,v:out['headers'].update({k:v});h.end_headers=lambda:None
   getattr(h,'do_'+method)();out['body']=h.wfile.getvalue();return out
  exif=b'Exif\x00\x00GPSLatitude=40.7504'
  jpeg=b'\xff\xd8'+b'\xff\xe1'+(len(exif)+2).to_bytes(2,'big')+exif+b'\xff\xda\x00\x08\x01\x01\x00\x00?\x00PIXELS\xff\xd9'
  with tempfile.TemporaryDirectory() as tmp,patch.object(server,'r2_configured',return_value=False),patch.object(server,'UPLOADS',Path(tmp)/'uploads'):
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   cookie=Response('POST','/api/register',{'name':'Uploader','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   other=Response('POST','/api/register',{'name':'Someone else','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   state=Response('GET','/api/state',cookie=cookie).data
   self.assertTrue(state['media_uploads']);self.assertEqual(state['max_photo_bytes'],server.MAX_MEDIA_PHOTO_BYTES)
   self.assertEqual(Response('POST','/api/uploads',{'type':'image/jpeg','size':10}).status,401)
   self.assertEqual(Response('POST','/api/uploads',{'type':'image/gif','size':10},cookie).status,400)
   self.assertEqual(Response('POST','/api/uploads',{'type':'image/jpeg','size':server.MAX_MEDIA_PHOTO_BYTES+1},cookie).status,413)
   start=Response('POST','/api/uploads',{'type':'image/jpeg','size':len(jpeg)},cookie).data
   self.assertEqual(start['upload'],{'url':f"/api/uploads/{start['id']}/file",'method':'POST','headers':{'Content-Type':'image/jpeg'}})
   self.assertEqual(raw('POST',start['upload']['url'],jpeg,other)['status'],404)   # only the uploader can fill the slot
   self.assertEqual(raw('POST',start['upload']['url'],jpeg,cookie)['status'],200)
   self.assertEqual(Response('POST',f"/api/uploads/{start['id']}/complete",{},other).status,404)
   done=Response('POST',f"/api/uploads/{start['id']}/complete",{},cookie);self.assertEqual(done.status,200);ref=done.data['ref']
   self.assertEqual(Response('POST',f"/api/uploads/{start['id']}/complete",{},cookie).status,404)   # finished once
   stored=next((Path(tmp)/'uploads').rglob('*.jpg')).read_bytes()
   self.assertNotIn(b'GPSLatitude',stored);self.assertTrue(stored.endswith(b'PIXELS\xff\xd9'))
   # Someone else can't post your upload; you can, and it is served through the permission-checked route.
   self.assertEqual(Response('POST','/api/feed-post',{'photos':[ref]},other).status,400)
   self.assertEqual(Response('POST','/api/feed-post',{'photos':['media:'+'0'*32]},cookie).status,400)
   post=Response('POST','/api/feed-post',{'photos':[ref],'body':'R2 day'},cookie);self.assertEqual(post.status,200)
   with server.db() as c:self.assertEqual(c.execute('SELECT status FROM media WHERE id=?',(start['id'],)).fetchone()[0],'attached')
   served=raw('GET',f"/api/media/feed/{post.data['id']}/0",cookie=cookie)
   self.assertEqual(served['status'],200);self.assertEqual(served['body'],stored);self.assertEqual(served['headers']['Content-Type'],'image/jpeg')
   with server.db() as c:records=server.feed_records(c,'WHERE feed_posts.id=?',(post.data['id'],),viewer='')
   self.assertEqual(records[0]['photo'],f"/api/media/feed/{post.data['id']}/0")
   # A file that isn't a real image is rejected and removed.
   bad=Response('POST','/api/uploads',{'type':'image/png','size':12},cookie).data
   raw('POST',bad['upload']['url'],b'<html>hi</html>',cookie)
   self.assertEqual(Response('POST',f"/api/uploads/{bad['id']}/complete",{},cookie).status,400)
   self.assertEqual(len(list((Path(tmp)/'uploads').rglob('*.png'))),0)
   self.assertEqual(Response('POST','/api/feed-post',{'photos':['media:'+bad['id']]},cookie).status,400)
   # With R2 configured, the browser gets a signed R2 link and photos redirect to signed R2 reads.
   env={'R2_ACCOUNT_ID':'acct','R2_ACCESS_KEY_ID':'key','R2_SECRET_ACCESS_KEY':'secret','R2_BUCKET':'souvenue-media-preview'}
   with patch.object(server,'r2_configured',return_value=True),patch.dict(server.os.environ,env):
    up=Response('POST','/api/uploads',{'type':'image/webp','size':100},cookie).data
    self.assertEqual(up['upload']['method'],'PUT');self.assertTrue(up['upload']['url'].startswith('https://acct.r2.cloudflarestorage.com/souvenue-media-preview/media/'))
    with server.db() as c:c.execute("UPDATE media SET status='ready' WHERE id=?",(up['id'],))
    r2post=Response('POST','/api/feed-post',{'photos':['media:'+up['id']]},cookie).data['id']
    redirect=raw('GET',f'/api/media/feed/{r2post}/0',cookie=cookie)
    self.assertEqual(redirect['status'],302);self.assertIn('response-content-type=image%2Fwebp',redirect['headers']['Location']);self.assertIn('private',redirect['headers']['Cache-Control'])
    # The WebGL home carousel loads with CORS, so it gets a separate signed link (never a copy cached without CORS headers).
    self.assertNotIn('response-content-disposition',redirect['headers']['Location'])
    cors=raw('GET',f'/api/media/feed/{r2post}/0?cors=1',cookie=cookie)
    self.assertEqual(cors['status'],302);self.assertIn('response-content-disposition=inline',cors['headers']['Location'])
    Response('POST','/api/feed-post-feature',{'id':r2post,'featured':True},cookie)
    self.assertEqual(Response('GET','/api/featured-photos').data[0]['photo'],f'/api/media/feed/{r2post}/0?cors=1')
 def test_video_uploads(self):
  from unittest.mock import patch
  def raw(method,path,body=b'',cookie=''):
   h=object.__new__(server.Handler);h.path=path;h.headers={'Content-Length':str(len(body)),'Cookie':cookie};h.rfile=io.BytesIO(body);h.wfile=io.BytesIO();out={'headers':{}}
   h.send_response=lambda status:out.update(status=status);h.send_header=lambda k,v:out['headers'].update({k:v});h.end_headers=lambda:None
   getattr(h,'do_'+method)();out['body']=h.wfile.getvalue();return out
  box=lambda kind,data:(8+len(data)).to_bytes(4,'big')+kind+data
  def mp4(seconds=30,codec=b'avc1',extra=b'',moov_last=False):
   mvhd=box(b'mvhd',b'\0\0\0\0'+b'\0'*8+(1000).to_bytes(4,'big')+int(seconds*1000).to_bytes(4,'big')+b'\0'*80)
   moov=box(b'moov',mvhd+box(b'trak',box(b'stsd',codec+b'\0'*20))+extra)
   parts=[box(b'ftyp',b'isom\0\0\0\0isomavc1'),box(b'mdat',b'frames'*50)]
   return b''.join([parts[0],parts[1],moov] if moov_last else [parts[0],moov,parts[1]])
  jpeg=b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x08\x01\x01\x00\x00?\x00COVER\xff\xd9'
  with tempfile.TemporaryDirectory() as tmp,patch.object(server,'r2_configured',return_value=False),patch.object(server,'UPLOADS',Path(tmp)/'uploads'):
   server.DB=Path(tmp)/'test.sqlite3';server.initialize()
   cookie=Response('POST','/api/register',{'name':'Filmer','password':'demo-pass-123'}).headers['Set-Cookie'].split(';')[0]
   def upload(body,mime,done=None):
    start=Response('POST','/api/uploads',{'type':mime,'size':len(body)},cookie);self.assertEqual(start.status,200,start.data)
    self.assertEqual(raw('POST',start.data['upload']['url'],body,cookie)['status'],200)
    return Response('POST',f"/api/uploads/{start.data['id']}/complete",done or {},cookie)
   self.assertEqual(Response('GET','/api/state',cookie=cookie).data['max_video_seconds'],60)
   self.assertEqual(Response('POST','/api/uploads',{'type':'video/mp4','size':server.MAX_MEDIA_VIDEO_BYTES+1},cookie).status,413)
   poster=lambda:upload(jpeg,'image/jpeg').data['ref']
   self.assertEqual(upload(mp4(),'video/mp4').status,400)   # a video needs its cover image
   video=upload(mp4(moov_last=True),'video/mp4',{'poster':poster()});self.assertEqual(video.status,200,video.data);self.assertEqual(video.data['seconds'],30)
   for bad,why in [(mp4(seconds=75),'60 seconds'),(mp4(codec=b'hvc1'),'prepared for the web'),(mp4(extra=box(b'udta',box(b'\xa9xyz',b'+40.75-073.99/'))),'location'),(b'not a video at all','MP4')]:
    r=upload(bad,'video/mp4',{'poster':poster()});self.assertEqual(r.status,400);self.assertIn(why,r.data['error'])
   self.assertEqual(len(list((Path(tmp)/'uploads').rglob('*.mp4'))),2)   # rejected videos are deleted (the cover-less one can still be completed)
   # A post mixes photos and videos (2 videos at most); discussions take photos only.
   photo=poster();extra=[upload(mp4(),'video/mp4',{'poster':poster()}).data['ref'] for _ in range(2)]
   self.assertIn('2 videos',Response('POST','/api/feed-post',{'photos':[video.data['ref'],*extra]},cookie).data['error'])
   post=Response('POST','/api/feed-post',{'photos':[video.data['ref'],photo],'body':'Encore'},cookie);self.assertEqual(post.status,200)
   with server.db() as c:record=server.feed_records(c,'WHERE feed_posts.id=?',(post.data['id'],),viewer='')[0]
   base=f"/api/media/feed/{post.data['id']}"
   self.assertEqual(record['photos'],[base+'/0?poster=1',base+'/1']);self.assertEqual(record['videos'],{'0':base+'/0'});self.assertEqual(record['photo'],base+'/0?poster=1')
   played=raw('GET',base+'/0',cookie=cookie);self.assertEqual(played['headers']['Content-Type'],'video/mp4');self.assertEqual(played['body'],mp4(moov_last=True))
   cover=raw('GET',base+'/0?poster=1',cookie=cookie);self.assertEqual(cover['headers']['Content-Type'],'image/jpeg');self.assertTrue(cover['body'].endswith(b'COVER\xff\xd9'))
   self.assertEqual(raw('GET',base+'/1?poster=1',cookie=cookie)['status'],404)   # photos have no cover
   with server.db() as c:self.assertEqual({r[0] for r in c.execute("SELECT status FROM media WHERE id=(SELECT poster FROM media WHERE id=?)",(video.data['ref'][6:],))},{'attached'})
   self.assertEqual(Response('POST','/api/post',{'scope':'city:Boston','body':'hi','photo':extra[0]},cookie).status in (400,403),True)
if __name__=='__main__':unittest.main()
