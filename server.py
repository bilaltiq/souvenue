import os,json,sqlite3,secrets,hashlib,hmac,time,re,unicodedata,math,base64
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,urlsplit,unquote,parse_qs,quote
import urllib.request,urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from functools import lru_cache
ATTENDANCE_POINTS=100
GPS_RADIUS_METERS=500
GPS_MAX_ACCURACY_METERS=100
def hosted():return bool(os.environ.get('VERCEL') or os.environ.get('DATABASE_URL'))
def demo_checkins_enabled():return not hosted() and os.environ.get("SOUVENUE_DEMO_CHECKINS","1")=="1"
MAX_PHOTO_BYTES=2_000_000 if hosted() else 25_000_000
MAX_POST_PHOTO_BYTES=2_800_000 if hosted() else 100_000_000
MAX_FEED_REQUEST_BYTES=4*((MAX_POST_PHOTO_BYTES+2)//3)+100_000
MAX_REQUEST_BYTES=4*((MAX_PHOTO_BYTES+2)//3)+100_000
def photo_bytes(photo):
 encoded=photo.partition(',')[2]
 return len(encoded)*3//4-(len(encoded)-len(encoded.rstrip('=')))
def photo_too_large(photo):return photo_bytes(photo)>MAX_PHOTO_BYTES
# A photo at /api/media/... never changes (new photos are appended at new indexes), so the
# viewer's own browser may keep it for a year. 'private' keeps shared caches (Vercel's CDN)
# from storing it, because some photos are only visible to certain people.
PHOTO_CACHE='private, max-age=31536000, immutable'

# ---- Photo metadata stripping --------------------------------------------
# Phone photos carry GPS coordinates and other EXIF data. The browser re-saves
# photos before upload (which drops all metadata); this is the server-side
# backup for anything that arrives with metadata anyway. Pixels are untouched.
def _strip_jpeg(raw):
 out=bytearray(raw[:2]);i=2
 while i+4<=len(raw):
  if raw[i]!=0xFF:return raw
  marker=raw[i+1]
  if marker==0xFF:i+=1;continue
  if marker==0xDA or marker==0xD9:out+=raw[i:];return bytes(out)
  if 0xD0<=marker<=0xD7 or marker==0x01:out+=raw[i:i+2];i+=2;continue
  size=int.from_bytes(raw[i+2:i+4],'big')
  if size<2 or i+2+size>len(raw):return raw
  if marker not in (0xE1,0xED,0xFE):out+=raw[i:i+2+size]   # drop APP1 (Exif/XMP), APP13 (IPTC), comments
  i+=2+size
 return raw
def _strip_png(raw):
 out=bytearray(raw[:8]);i=8
 while i+12<=len(raw):
  size=int.from_bytes(raw[i:i+4],'big');kind=raw[i+4:i+8];end=i+12+size
  if end>len(raw):return raw
  if kind not in (b'eXIf',b'tEXt',b'zTXt',b'iTXt',b'tIME'):out+=raw[i:end]
  i=end
 return bytes(out) if i==len(raw) else raw
def _strip_webp(raw):
 chunks=[];i=12
 while i+8<=len(raw):
  kind=raw[i:i+4];size=int.from_bytes(raw[i+4:i+8],'little');end=i+8+size+(size&1)
  if end>len(raw):return raw
  if kind not in (b'EXIF',b'XMP '):
   chunk=bytearray(raw[i:end])
   if kind==b'VP8X':chunk[8]&=~0x0C&0xFF   # clear the EXIF/XMP flags
   chunks.append(bytes(chunk))
  i=end
 body=b'WEBP'+b''.join(chunks)
 return b'RIFF'+len(body).to_bytes(4,'little')+body
def image_mime(raw):
 if raw[:2]==b'\xff\xd8':return 'image/jpeg'
 if raw[:8]==b'\x89PNG\r\n\x1a\n':return 'image/png'
 if raw[:4]==b'RIFF' and raw[8:12]==b'WEBP':return 'image/webp'
 return None
def strip_image_bytes(raw):
 """Photo bytes without EXIF/XMP/text metadata; unchanged if the format is unknown or damaged."""
 strip={'image/jpeg':_strip_jpeg,'image/png':_strip_png,'image/webp':_strip_webp}.get(image_mime(raw))
 if not strip:return raw
 try:return strip(raw)
 except Exception:return raw
def strip_photo_metadata(photo):
 if not isinstance(photo,str) or not photo.startswith('data:image/') or ',' not in photo:return photo
 head,b64=photo.split(',',1)
 try:raw=base64.b64decode(b64,validate=True)
 except Exception:return photo
 clean=strip_image_bytes(raw)
 return photo if clean==raw else head+','+base64.b64encode(clean).decode()

# ---- Media storage (photos now, video later) -------------------------------
# Uploaded files live in Cloudflare R2 when the four R2_* variables are set
# (Vercel), or in ./uploads when running locally without them. The browser
# sends each file straight to storage with a short-lived signed link, so files
# never pass through Vercel's ~4.5 MB request limit. Posts store "media:<id>".
# Hosted without R2 configured, the app keeps the older inline photo upload.
R2_ENV=('R2_ACCOUNT_ID','R2_ACCESS_KEY_ID','R2_SECRET_ACCESS_KEY','R2_BUCKET')
UPLOADS=Path(os.environ.get('SOUVENUE_UPLOADS',str(Path(__file__).parent/'uploads')))
MEDIA_TYPES={'image/jpeg':'jpg','image/png':'png','image/webp':'webp','video/mp4':'mp4'}
IMAGE_TYPES=('image/jpeg','image/png','image/webp')
MAX_MEDIA_PHOTO_BYTES=15_000_000
# Videos are re-encoded in the browser to H.264 720p MP4 (~25-30 MB a minute) before upload.
MAX_MEDIA_VIDEO_BYTES=60_000_000
MAX_VIDEO_SECONDS=60
MAX_VIDEOS_PER_POST=2
def media_max_bytes(mime):return MAX_MEDIA_VIDEO_BYTES if mime=='video/mp4' else MAX_MEDIA_PHOTO_BYTES
MEDIA_UPLOADS_PER_HOUR=300
DATA_PHOTO_PREFIXES=('data:image/jpeg;base64,','data:image/png;base64,','data:image/webp;base64,')
def r2_configured():return all(os.environ.get(k,'').strip() for k in R2_ENV)
def media_store():return 'r2' if r2_configured() else (None if hosted() else 'local')
def r2_presign(method,key,expires=900,query=None):
 """A signed (AWS SigV4, query-string) R2 URL for one object; standard library only."""
 account,key_id,secret,bucket=(os.environ[k].strip() for k in R2_ENV)
 return sigv4_presign(method,f'{account}.r2.cloudflarestorage.com','/'+bucket+'/'+quote(key,safe='/-_.~'),key_id,secret,'auto',expires,time.strftime('%Y%m%dT%H%M%SZ',time.gmtime()),query)
def sigv4_presign(method,host,path,key_id,secret,region,expires,amz,query=None):
 scope=f'{amz[:8]}/{region}/s3/aws4_request'
 enc=lambda value:quote(str(value),safe='-_.~')
 params={'X-Amz-Algorithm':'AWS4-HMAC-SHA256','X-Amz-Credential':f'{key_id}/{scope}','X-Amz-Date':amz,'X-Amz-Expires':str(expires),'X-Amz-SignedHeaders':'host',**(query or {})}
 qs='&'.join(f'{enc(k)}={enc(v)}' for k,v in sorted(params.items()))
 canonical='\n'.join([method,path,qs,f'host:{host}\n','host','UNSIGNED-PAYLOAD'])
 to_sign='\n'.join(['AWS4-HMAC-SHA256',amz,scope,hashlib.sha256(canonical.encode()).hexdigest()])
 k=('AWS4'+secret).encode()
 for part in (amz[:8],region,'s3','aws4_request'):k=hmac.new(k,part.encode(),hashlib.sha256).digest()
 return f'https://{host}{path}?{qs}&X-Amz-Signature='+hmac.new(k,to_sign.encode(),hashlib.sha256).hexdigest()
def r2_call(method,key,body=None,headers=None):
 req=urllib.request.Request(r2_presign(method,key,300),data=body,method=method,headers=headers or {})
 try:
  with urllib.request.urlopen(req,timeout=30) as resp:return resp.status,resp.read(),resp.headers
 except urllib.error.HTTPError as error:return error.code,error.read(),error.headers
def local_media_path(key):
 path=(UPLOADS/key).resolve()
 if UPLOADS.resolve() not in path.parents:raise ValueError('Bad media key.')
 return path
def media_read(store,key):
 if store=='r2':
  status,body,_=r2_call('GET',key)
  return body if status==200 else None
 path=local_media_path(key)
 return path.read_bytes() if path.exists() else None
def media_write(store,key,raw,mime):
 if store=='r2':
  status,_,_=r2_call('PUT',key,raw,{'Content-Type':mime})
  if status!=200:raise RuntimeError(f'R2 upload failed ({status}).')
  return
 path=local_media_path(key);path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
def media_size(store,key):
 if store=='r2':
  status,_,headers=r2_call('HEAD',key)
  return int(headers.get('Content-Length') or 0) if status==200 else 0
 path=local_media_path(key)
 return path.stat().st_size if path.exists() else 0
def media_read_range(store,key,start,length):
 if store=='r2':
  status,body,_=r2_call('GET',key,headers={'Range':f'bytes={start}-{start+length-1}'})
  return body[:length] if status in (200,206) else b''
 with open(local_media_path(key),'rb') as f:f.seek(start);return f.read(length)
def check_video(store,key):
 """(error, seconds) for an uploaded MP4: H.264, at most a minute, no location tags.
 Reads only box headers and the moov box (the file's index), never the whole video."""
 size=media_size(store,key)
 if not size:return 'The video did not finish uploading. Try again.',0
 if size>MAX_MEDIA_VIDEO_BYTES:return f'Choose a video under {MAX_MEDIA_VIDEO_BYTES//1_000_000} MB.',0
 if media_read_range(store,key,0,16)[4:8]!=b'ftyp':return 'That file is not an MP4 video.',0
 offset=0;moov=None
 for _ in range(64):
  if offset+8>size:break
  head=media_read_range(store,key,offset,16);box=int.from_bytes(head[:4],'big');kind=head[4:8];header=8
  if box==1:box=int.from_bytes(head[8:16],'big');header=16
  elif box==0:box=size-offset
  if box<header:break
  if kind==b'moov':
   if box>16_000_000:break
   moov=media_read_range(store,key,offset,box);break
  offset+=box
 if not moov or b'mvhd' not in moov:return 'That video could not be read. Try another.',0
 j=moov.index(b'mvhd')+4;version=moov[j];p=j+4+(16 if version==1 else 8)
 timescale=int.from_bytes(moov[p:p+4],'big');duration=int.from_bytes(moov[p+4:p+(12 if version==1 else 8)],'big')
 seconds=duration/timescale if timescale else 0
 if not seconds or seconds>MAX_VIDEO_SECONDS+0.5:return f'Videos can be up to {MAX_VIDEO_SECONDS} seconds.',seconds
 if b'avc1' not in moov:return 'That video was not prepared for the web. Try again in an up-to-date browser.',seconds
 if b'\xa9xyz' in moov or b'ISO6709' in moov:return 'That video still has location data. Try again.',seconds
 return None,seconds
def media_delete(store,key):
 try:
  if store=='r2':r2_call('DELETE',key)
  else:local_media_path(key).unlink(missing_ok=True)
 except Exception:pass
def media_ref_id(image):
 return image[6:] if isinstance(image,str) and re.fullmatch(r'media:[0-9a-f]{32}',image) else None
def media_kind(c,u,item):
 """'photo' for an inline JPEG/PNG/WebP data URL or this user's finished photo upload,
 'video' for this user's finished video upload, otherwise None."""
 if isinstance(item,str) and item.startswith(DATA_PHOTO_PREFIXES):return 'photo'
 mid=media_ref_id(item)
 row=mid and u and c.execute("SELECT mime FROM media WHERE id=? AND owner=? AND status IN ('ready','attached')",(mid,u['id'])).fetchone()
 if not row:return None
 return 'video' if row['mime']=='video/mp4' else 'photo' if row['mime'] in IMAGE_TYPES else None
def photo_ok(c,u,image):return media_kind(c,u,image)=='photo'
def media_items_error(c,u,items):
 """Why a post's list of photos and videos can't be used, or None."""
 kinds=[media_kind(c,u,item) for item in items]
 if None in kinds:return 'Choose JPEG, PNG or WebP photos, or videos up to a minute.'
 if kinds.count('video')>MAX_VIDEOS_PER_POST:return f'A post can have {MAX_VIDEOS_PER_POST} videos.'
 return None
def attach_media(c,images):
 for image in images:
  mid=media_ref_id(image)
  if mid:
   c.execute("UPDATE media SET status='attached' WHERE id=?",(mid,))
   c.execute("UPDATE media SET status='attached' WHERE id=(SELECT poster FROM media WHERE id=?)",(mid,))
def media_display(c,base,items):
 """Image URLs for a post's items (a video shows as its cover image) and {index: video URL}."""
 urls=[f'{base}/{i}' for i in range(len(items))];refs={media_ref_id(x):i for i,x in enumerate(items) if media_ref_id(x)};videos={}
 if refs:
  for row in c.execute(f"SELECT id FROM media WHERE mime='video/mp4' AND id IN ({','.join('?'*len(refs))})",tuple(refs)).fetchall():
   i=refs[row['id']];videos[str(i)]=urls[i];urls[i]+='?poster=1'
 return urls,videos
GENERAL_TOPICS={'lounge','meetups','merch','bst','box-office','questions','outfits','views','stories','travel','city-crowds'}
POST_TAGS=('Merch','BST','Box Office','Questions','Outfits','Views','Stories')
ROOT=Path(__file__).parent
DB=Path(os.environ.get('SOUVENUE_DB',str(ROOT/'demo.sqlite3')))
class LocalConnection(sqlite3.Connection):
 def __exit__(self,*args):
  try:return super().__exit__(*args)
  finally:self.close()

def db():
 url=os.environ.get('DATABASE_URL')
 if url:
  from database import PostgresConnection
  return PostgresConnection(url)
 if os.environ.get('VERCEL'):raise RuntimeError('DATABASE_URL is required on Vercel; local SQLite is not persistent.')
 c=sqlite3.connect(DB,factory=LocalConnection);c.row_factory=sqlite3.Row;return c

def password_digest(password,salt):
 raw_password=password.encode();raw_salt=salt.encode()
 if hasattr(hashlib,'scrypt'):
  return 'scrypt$'+hashlib.scrypt(raw_password,salt=raw_salt,n=16384,r=8,p=1).hex()
 rounds=310000
 digest=hashlib.pbkdf2_hmac('sha256',raw_password,raw_salt,rounds).hex()
 return f'pbkdf2_sha256${rounds}${digest}'

def password_matches(password,stored,salt):
 raw_password=password.encode();raw_salt=salt.encode()
 if stored.startswith('pbkdf2_sha256$'):
  try:
   _,rounds,digest=stored.split('$',2)
   candidate=hashlib.pbkdf2_hmac('sha256',raw_password,raw_salt,int(rounds)).hex()
   return hmac.compare_digest(digest,candidate)
  except (ValueError,TypeError):return False
 if stored.startswith('scrypt$'):
  if not hasattr(hashlib,'scrypt'):return False
  stored=stored.split('$',1)[1]
 if not hasattr(hashlib,'scrypt'):return False
 candidate=hashlib.scrypt(raw_password,salt=raw_salt,n=16384,r=8,p=1).hex()
 return hmac.compare_digest(stored,candidate)

def strip_stored_photo_metadata(c):
 """One-time pass: remove GPS/EXIF from photos uploaded before stripping existed."""
 c.execute('CREATE TABLE IF NOT EXISTS maintenance(name TEXT PRIMARY KEY)')
 if c.execute("SELECT 1 FROM maintenance WHERE name='strip-photo-metadata-v1'").fetchone():return
 for row in c.execute('SELECT id,photo,extra_photos FROM feed_posts').fetchall():
  photo=strip_photo_metadata(row['photo']);extra=json.dumps([strip_photo_metadata(x) for x in json.loads(row['extra_photos'] or '[]')])
  if photo!=row['photo'] or extra!=(row['extra_photos'] or '[]'):c.execute('UPDATE feed_posts SET photo=?,extra_photos=? WHERE id=?',(photo,extra,row['id']))
 for row in c.execute("SELECT id,photo FROM posts WHERE photo IS NOT NULL AND photo!=''").fetchall():
  photo=strip_photo_metadata(row['photo'])
  if photo!=row['photo']:c.execute('UPDATE posts SET photo=? WHERE id=?',(photo,row['id']))
 c.execute("INSERT INTO maintenance(name) VALUES('strip-photo-metadata-v1')")
# One-time account removals requested by the site owner, matched by id AND exact name.
REMOVED_ACCOUNTS=[('acf92cbf56a731b4e15824589250f137','Gob')]   # duplicate of "gob" that differs only by case (Nov 2026)
def remove_requested_accounts(c):
 c.execute('CREATE TABLE IF NOT EXISTS maintenance(name TEXT PRIMARY KEY)')
 for uid,name in REMOVED_ACCOUNTS:
  marker='remove-account-'+uid
  if c.execute('SELECT 1 FROM maintenance WHERE name=?',(marker,)).fetchone():continue
  if c.execute('SELECT 1 FROM users WHERE id=? AND name=?',(uid,name)).fetchone():
   for table in ('sessions','email_tokens','attendance','concert_logs','feed_posts','posts','thread_replies','threads','community_messages','community_members'):
    c.execute(f'DELETE FROM {table} WHERE user=?',(uid,))
   c.execute('DELETE FROM friendships WHERE low=? OR high=?',(uid,uid))
   c.execute('DELETE FROM users WHERE id=?',(uid,))
  c.execute('INSERT INTO maintenance(name) VALUES(?)',(marker,))
AGREE_ERROR='To create an account, confirm you’re 13 or older and agree to the Terms.'
def delete_account(c,uid):
 """Remove an account and everything it added: posts, photos and videos (files too), threads, replies,
 messages, logs, check-ins, friendships, blocks and reports. Other people's replies in its threads go with them.
 Communities it started stay for their members. Moderator action records stay (they hold no personal data)."""
 for m in c.execute('SELECT store,key FROM media WHERE owner=?',(uid,)).fetchall():media_delete(m['store'],m['key'])
 c.execute('DELETE FROM media WHERE owner=?',(uid,))
 c.execute('DELETE FROM thread_replies WHERE thread IN (SELECT id FROM threads WHERE user=?)',(uid,))
 for table in ('sessions','email_tokens','attendance','concert_logs','feed_posts','posts','thread_replies','threads','community_messages','community_members'):
  c.execute(f'DELETE FROM {table} WHERE user=?',(uid,))
 c.execute('DELETE FROM friendships WHERE low=? OR high=?',(uid,uid))
 c.execute('DELETE FROM blocks WHERE blocker=? OR blocked=?',(uid,uid))
 c.execute('DELETE FROM reports WHERE reporter=? OR target_user=?',(uid,uid))
 c.execute('UPDATE communities SET creator=NULL WHERE creator=?',(uid,))
 c.execute('DELETE FROM users WHERE id=?',(uid,))
USERNAME_RE=re.compile(r'[a-z0-9._]{3,20}')
EMAIL_RE=re.compile(r'[^@\s]{1,64}@[^@\s.]+(\.[^@\s.]+)+')
def clean_username(value):return str(value or '').strip().lstrip('@').lower()
def clean_email(value):
 email=str(value or '').strip().lower()
 return email if len(email)<=254 and EMAIL_RE.fullmatch(email) else ''
# ---- Email: account addresses, reset and confirmation links ---------------------
# Only a hash of each link's token is stored. Reset links last an hour and work once; confirmation
# links last a day. Locally (no RESEND_API_KEY) emails are printed to the terminal instead of sent.
EMAIL_TOKEN_SECONDS={'reset':3600,'verify':86400}
EMAIL_REQUESTS_PER_HOUR=3
def add_email_accounts(c):
 cols=[r[1] for r in c.execute('PRAGMA table_info(users)')]
 if 'email' not in cols:c.execute('ALTER TABLE users ADD COLUMN email TEXT')
 if 'email_verified' not in cols:c.execute('ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 0')
 if 'google_sub' not in cols:c.execute('ALTER TABLE users ADD COLUMN google_sub TEXT')
 if 'terms_accepted' not in cols:c.execute('ALTER TABLE users ADD COLUMN terms_accepted REAL')   # when they confirmed 13+ and agreed to the Terms
 c.execute('CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users(email)')
 c.execute('CREATE UNIQUE INDEX IF NOT EXISTS users_google_sub ON users(google_sub)')
 c.execute('CREATE TABLE IF NOT EXISTS email_tokens(hash TEXT PRIMARY KEY,user TEXT,kind TEXT,email TEXT,created REAL,expires REAL,used REAL)')
def token_hash(token):return hashlib.sha256(str(token).encode()).hexdigest()
def site_url(host=''):
 """Links in emails point here. Never built from the Host header when hosted: a forged Host would
 send someone's reset link to another site."""
 configured=os.environ.get('SITE_URL','').strip().rstrip('/')
 if configured:return configured
 return 'https://souvenue.com' if hosted() else 'http://'+(host or '127.0.0.1:4173')
def send_email(to,subject,text):
 key=os.environ.get('RESEND_API_KEY','').strip()
 if not key:
  if hosted():print('Email not sent: RESEND_API_KEY is not set.',flush=True);return False
  print(f'\n--- Email to {to} ---\nSubject: {subject}\n\n{text}\n--- end of email ---\n',flush=True);return True
 body=json.dumps({'from':os.environ.get('EMAIL_FROM','Souvenue <hello@souvenue.com>'),'to':[to],'subject':subject,'text':text}).encode()
 req=urllib.request.Request('https://api.resend.com/emails',data=body,method='POST',headers={'Authorization':'Bearer '+key,'Content-Type':'application/json','User-Agent':'souvenue/1.0'})
 try:
  with urllib.request.urlopen(req,timeout=10) as r:return 200<=r.status<300
 except (urllib.error.URLError,TimeoutError,OSError) as err:
  print('Email not sent:',err,flush=True);return False
def email_link(c,uid,email,kind,host=''):
 """Make a reset or confirmation link and email it. Quietly does nothing past the hourly limit."""
 now=time.time()
 if c.execute('SELECT COUNT(*) FROM email_tokens WHERE user=? AND kind=? AND created>?',(uid,kind,now-3600)).fetchone()[0]>=EMAIL_REQUESTS_PER_HOUR:return False
 c.execute('DELETE FROM email_tokens WHERE expires<?',(now-86400,))
 token=secrets.token_urlsafe(32)
 c.execute('INSERT INTO email_tokens(hash,user,kind,email,created,expires,used) VALUES(?,?,?,?,?,?,NULL)',(token_hash(token),uid,kind,email,now,now+EMAIL_TOKEN_SECONDS[kind]))
 link=f"{site_url(host)}/{'reset' if kind=='reset' else 'verify'}#{token}"
 if kind=='reset':
  subject='Reset your Souvenue password'
  text=f'Someone asked to reset the password for your Souvenue account.\n\nChoose a new password here (the link works once, for the next hour):\n{link}\n\nIf it wasn’t you, ignore this email. Your password stays the same.'
 else:
  subject='Confirm your email for Souvenue'
  text=f'Confirm this is your email address so you can reset your password if you ever forget it:\n{link}\n\nThe link works for 24 hours. If you didn’t make a Souvenue account, ignore this email.'
 send_email(email,subject,text);return True
def use_email_token(c,token,kind):
 """The account a valid, unused link belongs to, marking the link used. None if it can't be used."""
 row=c.execute('SELECT * FROM email_tokens WHERE hash=? AND kind=?',(token_hash(token),kind)).fetchone()
 if not row or row['used'] or row['expires']<time.time():return None
 user=c.execute('SELECT * FROM users WHERE id=? AND banned=0',(row['user'],)).fetchone()
 if not user or user['email']!=row['email']:return None   # the address changed since the link was sent
 c.execute('UPDATE email_tokens SET used=? WHERE hash=?',(time.time(),row['hash']))
 c.execute('UPDATE users SET email_verified=1 WHERE id=?',(user['id'],))   # opening the link proves the inbox is theirs
 return user
# ---- Google sign-in -------------------------------------------------------------
# The browser gets an ID token from Google Identity Services; Google's tokeninfo endpoint checks
# its signature and expiry, and we check it was issued for our client ID.
def google_client_id():return os.environ.get('GOOGLE_CLIENT_ID','').strip()
def google_identity(credential):
 client=google_client_id()
 if not client or not isinstance(credential,str) or not 20<len(credential)<4096:return None
 try:
  with urllib.request.urlopen('https://oauth2.googleapis.com/tokeninfo?id_token='+quote(credential,safe=''),timeout=10) as r:claims=json.load(r)
 except (urllib.error.URLError,TimeoutError,OSError,ValueError):return None
 if claims.get('aud')!=client or claims.get('iss') not in ('accounts.google.com','https://accounts.google.com'):return None
 if str(claims.get('email_verified')).lower()!='true' or not claims.get('sub'):return None
 try:
  if float(claims.get('exp',0))<time.time():return None
 except ValueError:return None
 return {'sub':str(claims['sub']),'email':clean_email(claims.get('email')),'name':str(claims.get('name') or claims.get('given_name') or '').strip()}
def account_details(c,uid):
 """Sign-in details only the account owner sees (never on profiles or in search)."""
 r=c.execute('SELECT email,email_verified,google_sub,password FROM users WHERE id=?',(uid,)).fetchone()
 return {'email':r['email'] or '','email_verified':bool(r['email_verified']),'google':bool(r['google_sub']),'has_password':bool(r['password'])}
def unique_username(c,seed):
 base=re.sub(r'[^a-z0-9._]','',unicodedata.normalize('NFKD',str(seed or '')).encode('ascii','ignore').decode().lower())[:16].strip('.') or 'member'
 if len(base)<3:base=(base+'_fan')[:16]
 handle,n=base,1
 while c.execute('SELECT 1 FROM users WHERE username=?',(handle,)).fetchone():n+=1;handle=f'{base}{n}'
 return handle
# ---- Launch gate --------------------------------------------------------------
# Until launch, everyone but the accounts in GATE_USERNAMES (default: admin) is sent to /launch,
# the waitlist page from the pitch deck QR code. On by default when hosted, off locally;
# SOUVENUE_GATE=1 turns it on locally, SOUVENUE_GATE=0 opens the site.
GATE_OPEN_POSTS=('/api/waitlist','/api/login','/api/logout','/api/forgot-password','/api/reset-password','/api/verify-email','/api/google')
GATE_STATIC=('.js','.mjs','.css','.png','.svg','.jpg','.jpeg','.webp','.ico','.woff2')
def gate_on():
 flag=os.environ.get('SOUVENUE_GATE','').strip()
 return flag=='1' if flag else hosted()
def gate_usernames():return {clean_username(x) for x in os.environ.get('GATE_USERNAMES','admin').split(',') if x.strip()}
def gate_admits(u):return bool(u and clean_username(u.get('username')) in gate_usernames())
GATE_OPEN_PAGES=('/launch','/privacy','/terms','/reset','/verify')   # readable by everyone while the gate is on
def gate_covers_get(path):return path not in GATE_OPEN_PAGES and (path.startswith('/api/') or Path(path).suffix.lower() not in GATE_STATIC)
def add_usernames(c):
 """Give every account a unique @username, and let display names repeat."""
 if 'username' not in [r[1] for r in c.execute('PRAGMA table_info(users)')]:c.execute('ALTER TABLE users ADD COLUMN username TEXT')
 taken={r['username'] for r in c.execute('SELECT username FROM users WHERE username IS NOT NULL')}
 for r in c.execute('SELECT id,name FROM users WHERE username IS NULL ORDER BY id').fetchall():
  base=re.sub(r'[^a-z0-9._]','',unicodedata.normalize('NFKD',str(r['name'] or '')).encode('ascii','ignore').decode().lower().replace(' ','_'))[:16] or 'member'
  if len(base)<3:base=(base+'_fan')[:16]
  handle,n=base,1
  while handle in taken:n+=1;handle=f'{base}{n}'
  taken.add(handle);c.execute('UPDATE users SET username=? WHERE id=?',(handle,r['id']))
 c.execute('CREATE UNIQUE INDEX IF NOT EXISTS users_username ON users(username)')
 # Display names used to be unique (they were the sign-in name). Drop that rule.
 c.execute('CREATE TABLE IF NOT EXISTS maintenance(name TEXT PRIMARY KEY)')
 if c.execute("SELECT 1 FROM maintenance WHERE name='display-names-not-unique-v1'").fetchone():return
 if os.environ.get('DATABASE_URL'):c.execute('ALTER TABLE users DROP CONSTRAINT IF EXISTS users_name_key')
 else:
  sql=c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()[0]
  if re.search(r'name TEXT UNIQUE',sql):
   c.execute(re.sub(r'name TEXT UNIQUE','name TEXT',sql).replace('CREATE TABLE users','CREATE TABLE users_rebuild',1))
   c.execute('INSERT INTO users_rebuild SELECT * FROM users');c.execute('DROP TABLE users');c.execute('ALTER TABLE users_rebuild RENAME TO users')
   c.execute('CREATE UNIQUE INDEX IF NOT EXISTS users_username ON users(username)')
 c.execute("INSERT INTO maintenance(name) VALUES('display-names-not-unique-v1')")
def initialize():
 with db() as c:
  if os.environ.get('DATABASE_URL'):
   c.execute('SELECT pg_advisory_xact_lock(73118541)')
   c.execute('CREATE SCHEMA IF NOT EXISTS souvenue')
  c.executescript('''CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,name TEXT UNIQUE,password TEXT,salt TEXT);CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY,user TEXT,expires REAL);CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,artist TEXT,venue TEXT,city TEXT,date TEXT,image TEXT);CREATE TABLE IF NOT EXISTS attendance(user TEXT,event TEXT,created REAL,PRIMARY KEY(user,event));CREATE TABLE IF NOT EXISTS posts(id TEXT PRIMARY KEY,user TEXT,scope TEXT,body TEXT,photo TEXT,created REAL);''')
  if 'method' not in [r[1] for r in c.execute('PRAGMA table_info(attendance)')]:c.execute("ALTER TABLE attendance ADD COLUMN method TEXT NOT NULL DEFAULT 'demo'")
  if 'visibility' not in [r[1] for r in c.execute('PRAGMA table_info(users)')]:c.execute("ALTER TABLE users ADD COLUMN visibility TEXT NOT NULL DEFAULT 'public'")
  if 'leaderboard_opt_in' not in [r[1] for r in c.execute('PRAGMA table_info(users)')]:c.execute("ALTER TABLE users ADD COLUMN leaderboard_opt_in INTEGER NOT NULL DEFAULT 0")
  add_usernames(c)
  add_email_accounts(c)
  c.execute('DELETE FROM email_tokens WHERE expires<?',(time.time()-86400,))
  c.execute("CREATE TABLE IF NOT EXISTS concert_logs(id TEXT PRIMARY KEY,user TEXT,identity TEXT,event_id TEXT,artist TEXT,venue TEXT,city TEXT,date TEXT,created REAL,artists_seen TEXT DEFAULT 'null',UNIQUE(user,identity))")
  if 'artists_seen' not in [r[1] for r in c.execute('PRAGMA table_info(concert_logs)')]:c.execute("ALTER TABLE concert_logs ADD COLUMN artists_seen TEXT DEFAULT 'null'")
  if 'rating' not in [r[1] for r in c.execute('PRAGMA table_info(concert_logs)')]:c.execute("ALTER TABLE concert_logs ADD COLUMN rating REAL")
  log_cols=[r[1] for r in c.execute('PRAGMA table_info(concert_logs)')]
  if 'blurb' not in log_cols:c.execute("ALTER TABLE concert_logs ADD COLUMN blurb TEXT NOT NULL DEFAULT ''")
  if 'friends' not in log_cols:c.execute("ALTER TABLE concert_logs ADD COLUMN friends TEXT NOT NULL DEFAULT '[]'")
  if 'photo_post' not in log_cols:c.execute("ALTER TABLE concert_logs ADD COLUMN photo_post TEXT NOT NULL DEFAULT ''")
  c.execute("CREATE TABLE IF NOT EXISTS feed_posts(id TEXT PRIMARY KEY,user TEXT,body TEXT,photo TEXT,event_id TEXT,category TEXT,created REAL)")
  if 'extra_photos' not in [r[1] for r in c.execute('PRAGMA table_info(feed_posts)')]:c.execute("ALTER TABLE feed_posts ADD COLUMN extra_photos TEXT NOT NULL DEFAULT '[]'")
  if 'backdrop' not in [r[1] for r in c.execute('PRAGMA table_info(feed_posts)')]:c.execute("ALTER TABLE feed_posts ADD COLUMN backdrop TEXT NOT NULL DEFAULT ''")
  c.execute("UPDATE feed_posts SET category='general' WHERE category='merch'")  # Merch stand category removed
  if 'featured' not in [r[1] for r in c.execute('PRAGMA table_info(feed_posts)')]:c.execute("ALTER TABLE feed_posts ADD COLUMN featured INTEGER NOT NULL DEFAULT 0")
  c.execute('CREATE TABLE IF NOT EXISTS artist_profiles(slug TEXT PRIMARY KEY,data TEXT,fetched REAL)')
  # Uploaded files: status pending (link handed out) -> ready (checked) -> attached (used in a post).
  c.execute("CREATE TABLE IF NOT EXISTS media(id TEXT PRIMARY KEY,owner TEXT,store TEXT,key TEXT,mime TEXT,bytes INTEGER NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT 'pending',created REAL)")
  if 'poster' not in [r[1] for r in c.execute('PRAGMA table_info(media)')]:c.execute("ALTER TABLE media ADD COLUMN poster TEXT NOT NULL DEFAULT ''")   # a video's cover image (a media id)
  strip_stored_photo_metadata(c)
  remove_requested_accounts(c)
  c.executescript("""CREATE TABLE IF NOT EXISTS friendships(low TEXT,high TEXT,sender TEXT,status TEXT,created REAL,PRIMARY KEY(low,high));
  CREATE TABLE IF NOT EXISTS communities(id TEXT PRIMARY KEY,name TEXT,description TEXT,topic TEXT,creator TEXT,starter INTEGER,created REAL);
  CREATE TABLE IF NOT EXISTS community_members(community TEXT,user TEXT,joined REAL,PRIMARY KEY(community,user));
  CREATE TABLE IF NOT EXISTS community_messages(id TEXT PRIMARY KEY,community TEXT,user TEXT,body TEXT,created REAL);""")
  if 'category' not in [r[1] for r in c.execute('PRAGMA table_info(communities)')]:
   c.execute("ALTER TABLE communities ADD COLUMN category TEXT NOT NULL DEFAULT 'general'")
   c.execute("UPDATE communities SET category='artists' WHERE topic='Artist fans'")
  c.executescript("CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY,scope TEXT,user TEXT,title TEXT,body TEXT,created REAL);CREATE TABLE IF NOT EXISTS thread_replies(id TEXT PRIMARY KEY,thread TEXT,user TEXT,body TEXT,created REAL);")
  if 'subcategory' not in [r[1] for r in c.execute('PRAGMA table_info(communities)')]:
   c.execute("ALTER TABLE communities ADD COLUMN subcategory TEXT NOT NULL DEFAULT 'lounge'")
   c.execute("UPDATE communities SET subcategory='city-crowds' WHERE topic='City'")
  starters=[('concert-crowd','The concert crowd','Find people who live for live music.','Concerts'),('new-york-crowd','New York nights','Meet the crowd around New York shows.','City'),('boston-crowd','Boston nights','Talk shows and meet concert fans around Boston.','City')]
  starters += [(slug+'-fans',name+' fans','An independent place for '+name+' fans to talk music and shows.','Artist fans') for slug,name in [('olivia-rodrigo','Olivia Rodrigo'),('noah-kahan','Noah Kahan'),('sombr','sombr'),('phoebe-bridgers','Phoebe Bridgers'),('gracie-abrams','Gracie Abrams'),('charli-xcx','Charli XCX')]]
  c.executemany('INSERT OR IGNORE INTO communities(id,name,description,topic,creator,starter,created) VALUES(?,?,?,?,?,?,?)',[(cid,name,desc,topic,None,1,0) for cid,name,desc,topic in starters])
  c.execute("UPDATE communities SET category='artists' WHERE starter=1 AND topic='Artist fans'")
  c.execute("UPDATE communities SET subcategory='city-crowds' WHERE starter=1 AND topic='City'")
  if 'category' not in [r[1] for r in c.execute('PRAGMA table_info(posts)')]:c.execute("ALTER TABLE posts ADD COLUMN category TEXT NOT NULL DEFAULT 'general'")
  if 'tags' not in [r[1] for r in c.execute('PRAGMA table_info(posts)')]:
   c.execute("ALTER TABLE posts ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'")
   c.execute("UPDATE posts SET tags='[\"Merch\"]' WHERE category='merch'")
  c.execute("UPDATE posts SET category='general' WHERE category='merch'")  # Merch stand category removed; their Merch tag stays
  if 'metadata' not in [r[1] for r in c.execute('PRAGMA table_info(events)')]:c.execute("ALTER TABLE events ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}'")
  c.executemany('INSERT OR IGNORE INTO events(id,artist,venue,city,date,image) VALUES(?,?,?,?,?,?)', [('noah-kahan','Noah Kahan','Citi Field (unconfirmed)','New York','July 18 · year unconfirmed','forest'),('olivia-rodrigo','Olivia Rodrigo','Venue to confirm','Boston','October 18 · year unconfirmed','violet')])
  for snapshot in source_snapshots():
   # Refresh one artist without unlisting other artists' shows.
   c.execute("UPDATE events SET metadata=json_set(metadata,'$.listed',0) WHERE json_extract(metadata,'$.source')='Ticketmaster' AND json_extract(metadata,'$.artist_slug')=?",(snapshot['slug'],))
   for event in snapshot['events']:
    metadata={**event,'imported_at':snapshot['imported_at'],'listed':True}
    c.execute('INSERT INTO events(id,artist,venue,city,date,image,metadata) VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET artist=excluded.artist,venue=excluded.venue,city=excluded.city,date=excluded.date,image=excluded.image,metadata=excluded.metadata',(event['id'],event['artist'],event['venue'],event['city'],event['date'],event['image'],json.dumps(metadata)))
  seed_more_communities(c)
  add_moderation(c)
  add_notifications(c)
  # Launch waitlist: emails left on /launch (the pitch deck QR code). One row per address.
  c.execute('CREATE TABLE IF NOT EXISTS waitlist(email TEXT PRIMARY KEY,created REAL,source TEXT)')

# ---- Moderation --------------------------------------------------------------
# Reports and blocks, a hidden flag on everything people write, and admin/banned
# flags on users. Hidden content stays stored so a moderator can restore it.
# Each reportable kind maps to its table and the column holding its text.
REPORT_TARGETS={'feed_post':('feed_posts','body'),'post':('posts','body'),'thread':('threads','title'),'reply':('thread_replies','body'),'message':('community_messages','body'),'user':('users','name')}
REPORT_REASONS=('spam','harassment','hate','sexual','violence','other')
CONTENT_TABLES=('feed_posts','posts','threads','thread_replies','community_messages')
def add_moderation(c):
 c.executescript("""CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY,reporter TEXT,target_type TEXT,target_id TEXT,target_user TEXT,reason TEXT,note TEXT,created REAL,status TEXT NOT NULL DEFAULT 'open',resolved_by TEXT,resolved_at REAL,UNIQUE(reporter,target_type,target_id));
 CREATE TABLE IF NOT EXISTS blocks(blocker TEXT,blocked TEXT,created REAL,PRIMARY KEY(blocker,blocked));
 CREATE TABLE IF NOT EXISTS mod_actions(id TEXT PRIMARY KEY,moderator TEXT,action TEXT,target_type TEXT,target_id TEXT,reason TEXT,created REAL);""")
 for table in CONTENT_TABLES:
  if 'hidden' not in [r[1] for r in c.execute(f'PRAGMA table_info({table})')]:c.execute(f'ALTER TABLE {table} ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0')
 user_cols=[r[1] for r in c.execute('PRAGMA table_info(users)')]
 if 'is_admin' not in user_cols:c.execute('ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0')
 if 'banned' not in user_cols:c.execute('ALTER TABLE users ADD COLUMN banned INTEGER NOT NULL DEFAULT 0')
 if 'created' not in user_cols:c.execute('ALTER TABLE users ADD COLUMN created REAL')   # NULL for accounts made before this existed
 # ADMIN_USERNAMES (comma-separated @usernames) promotes accounts to admin; it never demotes anyone.
 for handle in [clean_username(x) for x in os.environ.get('ADMIN_USERNAMES','').split(',') if x.strip()]:
  c.execute('UPDATE users SET is_admin=1 WHERE username=?',(handle,))
# ---- Notifications ------------------------------------------------------------
# The header bell. Built from friendships (no separate table): a pending request
# someone sent you, and a request you sent that was accepted (friendships.accepted).
# users.notifications_seen is when the bell panel was last opened; newer ones are unread.
NOTIFICATION_LIMIT=20
ACCEPTED_NOTICE_SECONDS=30*86400
def add_notifications(c):
 if 'accepted' not in [r[1] for r in c.execute('PRAGMA table_info(friendships)')]:c.execute('ALTER TABLE friendships ADD COLUMN accepted REAL')
 if 'notifications_seen' not in [r[1] for r in c.execute('PRAGMA table_info(users)')]:c.execute('ALTER TABLE users ADD COLUMN notifications_seen REAL')
def notifications(c,uid):
 seen=(c.execute('SELECT notifications_seen FROM users WHERE id=?',(uid,)).fetchone() or [None])[0] or 0
 other="CASE WHEN friendships.low=? THEN friendships.high ELSE friendships.low END"
 found=rows(c,f'''SELECT n.kind,n.happened,users.id,users.name,users.username FROM (
  SELECT 'request' AS kind,{other} AS other,friendships.created AS happened FROM friendships WHERE status='pending' AND sender!=? AND (low=? OR high=?)
  UNION ALL
  SELECT 'accepted' AS kind,{other} AS other,friendships.accepted AS happened FROM friendships WHERE status='accepted' AND sender=? AND accepted IS NOT NULL AND accepted>? AND (low=? OR high=?)
 ) n JOIN users ON users.id=n.other WHERE users.banned=0 AND NOT EXISTS(SELECT 1 FROM blocks WHERE (blocker=? AND blocked=users.id) OR (blocker=users.id AND blocked=?))
 ORDER BY n.happened DESC LIMIT {NOTIFICATION_LIMIT}''',(uid,uid,uid,uid,uid,uid,time.time()-ACCEPTED_NOTICE_SECONDS,uid,uid,uid,uid))
 items=[{'kind':r['kind'],'user':{'id':r['id'],'name':r['name'],'username':r['username']},'created':r['happened'],'unread':bool(r['happened'] and r['happened']>seen)} for r in found]
 return {'items':items,'unread':sum(i['unread'] for i in items)}
def blocked_between(c,a,b):
 return bool(a and b and a!=b and c.execute('SELECT 1 FROM blocks WHERE (blocker=? AND blocked=?) OR (blocker=? AND blocked=?)',(a,b,b,a)).fetchone())
def visible_sql(table,viewer):
 """SQL that keeps hidden posts, banned authors and blocked people (either direction) out of a read. The query must JOIN users."""
 return (f" {table}.hidden=0 AND users.banned=0 AND NOT EXISTS(SELECT 1 FROM blocks WHERE (blocks.blocker=? AND blocks.blocked={table}.user) OR (blocks.blocker={table}.user AND blocks.blocked=?)) ",(viewer,viewer))
LINK_RE=re.compile(r'https?://|www\.|\b[a-z0-9-]+\.(com|net|org|io|co|ly|gg|xyz|link|me)\b',re.I)
NEW_ACCOUNT_SECONDS=86400
def posting_limit(c,uid,text=''):
 """Rate limits for anything a person writes. Returns an error message, or None when they may post."""
 row=c.execute('SELECT created FROM users WHERE id=?',(uid,)).fetchone()
 new=bool(row and row['created'] and time.time()-row['created']<NEW_ACCOUNT_SECONDS)
 if new and text and LINK_RE.search(text):return 'New accounts can post links after their first day.'
 since=time.time()-60
 recent=sum(c.execute(f'SELECT COUNT(*) FROM {table} WHERE user=? AND created>?',(uid,since)).fetchone()[0] for table in CONTENT_TABLES)
 if recent>=(8 if new else 20):return 'You’re posting very quickly. Wait a minute and try again.'
 return None

def seed_more_communities(c):
 def add(cid,name,description,category,subcategory='lounge'):
  c.execute('INSERT OR IGNORE INTO communities(id,name,description,topic,creator,starter,created,category,subcategory) VALUES(?,?,?,?,NULL,1,0,?,?)',(cid,name,description,category.title(),category,subcategory))
 for snapshot in source_snapshots():
  add(snapshot['slug']+'-fans',snapshot['artist']+' fans','An independent space for '+snapshot['artist']+' fans to talk music and shows.','artists')
  label=snapshot.get('tour_label','')
  if snapshot['events'] and label and not label.startswith('Upcoming'):
   add('tour-'+snapshot['slug'],snapshot['artist']+' · '+label,'Follow the tour across dates and cities. Share plans, favorite moments, and tour talk with other fans.','tours')
 venues={}
 for event in event_records(c):
  if event['source']!='Ticketmaster' or not event.get('listed'):continue
  group=venues.setdefault(event['venue_key'],{'event':event,'count':0});group['count']+=1
 for key,group in sorted(venues.items(),key=lambda pair:(-pair[1]['count'],pair[1]['event']['venue']))[:30]:
  event=group['event'];add('venue-'+key,event['venue']+' · '+event['city'],'Meet venue regulars and share entrances, transport, seating tips, and memories from '+event['venue']+'.','venues')
 topics=[('meetups','Concert buddies','Find people to share your next night out.'),('meetups','Going solo','Meet other solo concertgoers and make plans.'),('merch','Merch stand discoveries','Talk displays, designs, and concert keepsakes.'),('merch','Collectors corner','Share your favorite music and tour collectibles.'),('bst','Buy, sell & trade','Discuss swaps and connect with fellow fans.'),('bst','Trade wishlists','Share what you collect and what you would love to trade.'),('box-office','Box office talk','Compare box office experiences and ask ticket questions.'),('box-office','Last-minute plans','Talk day-of-show plans with the crowd.'),('questions','First concert questions','No question is too small when it is your first show.'),('questions','Ask the crowd','Get advice from people who love live music.'),('outfits','Concert outfit ideas','Share the look you are planning for your next show.'),('outfits','Make it yourself','Talk custom shirts, bracelets, and creative concert looks.'),('views','Seat views & sightlines','Compare the view from different sections.'),('views','Photo & camera tips','Swap tips for capturing your favorite moments.'),('stories','You had to be there','Tell the concert story you keep coming back to.'),('stories','Favorite live moments','Share the final song, surprise guest, or moment that stayed with you.'),('travel','Getting to the show','Talk transport, parking, and travel plans.'),('travel','Concert road trips','Plan nights out beyond your own city.'),('city-crowds','Local music discoveries','Share the local shows and scenes you love.')]
 for index,(subcategory,name,description) in enumerate(topics):add('general-'+subcategory+'-'+str(index),name,description,'general',subcategory)

def source_snapshots():
 paths=[ROOT/'ticketmaster-events.json',*sorted((ROOT/'imports').glob('*.json'))]
 return [json.loads(path.read_text(encoding='utf-8')) for path in paths if path.exists()]

# ---- Open-data artist profiles ---------------------------------------------
# Facts, official links and a freely licensed photo from MusicBrainz (CC0),
# Wikidata (CC0) and Wikimedia Commons (per-photo licence, credited). Fetched once per artist, cached, refreshed about monthly.
OPEN_DATA_UA='Souvenue/0.1 ( https://souvenue.com )'
PROFILE_TTL=30*86400
PROFILE_RETRY_TTL=86400
_musicbrainz_last=[0.0]
def open_get(url,musicbrainz=False,tries=3):
 for attempt in range(tries):
  if musicbrainz:  # MusicBrainz asks for at most one request per second
   wait=1.1-(time.time()-_musicbrainz_last[0])
   if wait>0:time.sleep(wait)
   _musicbrainz_last[0]=time.time()
  try:
   request=urllib.request.Request(url,headers={'User-Agent':OPEN_DATA_UA,'Accept':'application/json'})
   with urllib.request.urlopen(request,timeout=12) as response:return json.loads(response.read())
  except urllib.error.HTTPError as error:
   if error.code in (429,502,503,504) and attempt<tries-1:time.sleep(1.5*(attempt+1));continue
   if error.code==404:return None
   raise
  except (urllib.error.URLError,TimeoutError,OSError):  # slow or dropped connection: retry, then give up
   if attempt<tries-1:time.sleep(1.5*(attempt+1));continue
   raise
 return None
def _plain(text):return re.sub(r'\s+',' ',re.sub(r'<[^>]+>','',str(text or ''))).strip()
def _norm_name(value):return re.sub(r'[^a-z0-9]','',unicodedata.normalize('NFKD',str(value)).encode('ascii','ignore').decode().lower())
LINK_LABELS=[('instagram.com','Instagram'),('tiktok.com','TikTok'),('youtube.com','YouTube'),('open.spotify.com','Spotify'),('music.apple.com','Apple Music'),('soundcloud.com','SoundCloud'),('twitter.com','X'),('x.com','X'),('facebook.com','Facebook')]
def _link_label(url):
 host=(urlsplit(url).hostname or '').lower()
 return next((l for d,l in LINK_LABELS if host==d or host.endswith('.'+d)),None)
LINK_ORDER=['Official site','Spotify','Apple Music','YouTube','SoundCloud','Instagram','TikTok','X','Facebook']
def fetch_artist_profile(name,mbid=None,photo=True):
 if not mbid:
  found=open_get('https://musicbrainz.org/ws/2/artist/?query='+quote(f'artist:"{name}"')+'&fmt=json&limit=5',musicbrainz=True) or {}
  candidates=[a for a in found.get('artists',[]) if a.get('score',0)>=90]
  exact=[a for a in candidates if _norm_name(a.get('name'))==_norm_name(name) or any(_norm_name(alias.get('name'))==_norm_name(name) for alias in a.get('aliases',[]))]
  pick=(exact or candidates or [None])[0]
  if not pick:return {'found':False}
  mbid=pick['id']
 artist=open_get(f'https://musicbrainz.org/ws/2/artist/{mbid}?inc=url-rels+artist-rels+genres&fmt=json',musicbrainz=True)
 if not artist:return {'found':False}
 name=artist.get('name',name)
 relations=artist.get('relations',[])
 links,seen,wikidata=[],set(),None
 for rel in relations:
  url=(rel.get('url') or {}).get('resource','')
  if not url or rel.get('ended'):continue
  if rel.get('type')=='wikidata':wikidata=url.rstrip('/').rsplit('/',1)[-1];continue
  label='Official site' if rel.get('type')=='official homepage' else _link_label(url)
  if label and label not in seen:seen.add(label);links.append({'label':label,'url':url})
 members=[rel['artist']['name'] for rel in relations if rel.get('type')=='member of band' and rel.get('direction')=='backward' and not rel.get('ended') and rel.get('artist')]
 genres=[g['name'] for g in sorted(artist.get('genres',[]),key=lambda g:-g.get('count',0))][:4]
 profile={'found':True,'mbid':mbid,'name':artist.get('name',name),'type':artist.get('type'),
  'origin':(artist.get('begin-area') or artist.get('area') or {}).get('name'),'country':artist.get('country'),
  'active_since':((artist.get('life-span') or {}).get('begin') or '')[:4] or None if artist.get('type')=='Group' else None,
  'members':list(dict.fromkeys(members))[:8],'genres':genres,'links':sorted(links,key=lambda l:LINK_ORDER.index(l['label']) if l['label'] in LINK_ORDER else len(LINK_ORDER))[:8],'photo':None,
  'sources':{'musicbrainz':f'https://musicbrainz.org/artist/{mbid}'}}
 if wikidata:
  entity=((open_get(f'https://www.wikidata.org/wiki/Special:EntityData/{wikidata}.json') or {}).get('entities') or {}).get(wikidata) or {}
  profile['sources']['wikidata']=f'https://www.wikidata.org/wiki/{wikidata}'
  image=next((claim['mainsnak']['datavalue']['value'] for claim in (entity.get('claims') or {}).get('P18',[]) if claim.get('mainsnak',{}).get('datavalue')),None)
  if image and photo:
   info=open_get('https://commons.wikimedia.org/w/api.php?action=query&format=json&prop=imageinfo&iiprop=url|extmetadata&iiurlwidth=900&titles='+quote('File:'+image,safe=''))
   page=next(iter(((info or {}).get('query') or {}).get('pages',{}).values()),{})
   meta=(page.get('imageinfo') or [{}])[0]
   ext=meta.get('extmetadata') or {}
   licence=_plain((ext.get('LicenseShortName') or {}).get('value'))
   if meta.get('thumburl') and licence and 'non-free' not in licence.lower():
    profile['photo']={'url':meta['thumburl'],'page':meta.get('descriptionurl'),'author':_plain((ext.get('Artist') or {}).get('value'))[:120] or 'Wikimedia Commons','license':licence,'license_url':_plain((ext.get('LicenseUrl') or {}).get('value')) or None}
 return profile
def artist_profile(c,slug,name,mbid=None):  # mbid given: a searched artist (no photo lookup)
 row=c.execute('SELECT data,fetched FROM artist_profiles WHERE slug=?',(slug,)).fetchone()
 if row:
  data=json.loads(row['data']);age=time.time()-row['fetched']
  if age<(PROFILE_TTL if data.get('found') else PROFILE_RETRY_TTL):return data
 try:data=fetch_artist_profile(name,mbid,photo=not mbid)
 except Exception:
  if row:return json.loads(row['data'])
  return {'found':False,'unavailable':True}  # a failed lookup is not cached as "not found"
 data['fetched_at']=int(time.time())
 c.execute('DELETE FROM artist_profiles WHERE slug=?',(slug,))
 c.execute('INSERT INTO artist_profiles(slug,data,fetched) VALUES(?,?,?)',(slug,json.dumps(data),time.time() if data.get('found') else time.time()))
 return data

# ---- Search any artist ------------------------------------------------------
# The artists page lists a curated set; the search box also suggests any artist in
# MusicBrainz (about 2 million). Searched artists are not added to the list: they get
# a page at /artist/mb/<id> with open-data details and the shows fans have logged.
MBID_RE=re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
_artist_search_cache={}
_listens_this_year={}
def listen_post(url,payload):
 request=urllib.request.Request(url,data=json.dumps(payload).encode(),headers={'User-Agent':OPEN_DATA_UA,'Accept':'application/json','Content-Type':'application/json'})
 with urllib.request.urlopen(request,timeout=8) as response:return json.loads(response.read())
def listens_this_year(mbid):
 hit=_listens_this_year.get(mbid)
 if hit and time.time()-hit[0]<86400:return hit[1]
 try:data=(open_get(f'https://api.listenbrainz.org/1/stats/artist/{mbid}/listeners?range=this_year',tries=1) or {}).get('payload') or {}
 except Exception:return None
 count=data.get('total_listen_count') or 0
 if len(_listens_this_year)>20000:_listens_this_year.clear()
 _listens_this_year[mbid]=(time.time(),count)
 return count
def search_artists(query):
 query=re.sub(r'\s+',' ',str(query or '')).strip()[:80]
 words=[re.sub(r'([+\-!(){}\[\]^"~*?:\\/&|])',r'\\\1',w) for w in query.split(' ') if w]
 if len(query)<2 or not words:return []
 key=query.casefold();hit=_artist_search_cache.get(key)
 if hit and time.time()-hit[0]<86400:return hit[1]
 phrase=' '.join(words)
 lucene=f'artist:"{phrase}"^4 OR alias:"{phrase}"^2 OR ('+' AND '.join(f'artist:{w}' for w in words[:-1])+(' AND ' if words[:-1] else '')+f'artist:{words[-1]}*)'
 found=open_get('https://musicbrainz.org/ws/2/artist/?query='+quote(lucene)+'&fmt=json&limit=50',musicbrainz=True) or {}
 typed=[_norm_name(w) for w in query.split(' ') if _norm_name(w)]
 def matches(a):  # every typed word appears in the name or an alias (drops fuzzy look-alikes)
  names=[_norm_name(a.get('name'))]+[_norm_name(x.get('name')) for x in a.get('aliases') or []]
  return a.get('score',0)==100 or any(all(w in n for w in typed) for n in names)
 people=[a for a in found.get('artists',[]) if a.get('score',0)>=50 and a.get('type') not in ('Character','Choir','Orchestra') and matches(a)]
 # Popularity from ListenBrainz (MetaBrainz's open listening data): all-time listens for every
 # match, then this year's listens for the leaders, so current artists beat old ones.
 popularity={}
 try:popularity={p['artist_mbid']:p.get('total_listen_count') or 0 for p in listen_post('https://api.listenbrainz.org/1/popularity/artist',{'artist_mbids':[a['id'] for a in people]}) or []}
 except Exception:pass
 if popularity:
  leaders=sorted(people,key=lambda a:-popularity.get(a['id'],0))[:10]
  with ThreadPoolExecutor(max_workers=10) as pool:recent=dict(zip([a['id'] for a in leaders],pool.map(listens_this_year,[a['id'] for a in leaders])))
  score=lambda a:2*math.log10(1+(recent.get(a['id']) or 0))+math.log10(1+popularity.get(a['id'],0))
  people.sort(key=lambda a:(-score(a),-a.get('score',0)))
 else:
  people.sort(key=lambda a:(-(a.get('score',0)>=95),-min(len(a.get('tags') or []),12),-a.get('score',0)))
 results=[{'mbid':a['id'],'name':a.get('name',''),'disambiguation':a.get('disambiguation',''),'country':a.get('country',''),'type':a.get('type','')} for a in people[:8]]
 if len(_artist_search_cache)>2000:_artist_search_cache.clear()
 _artist_search_cache[key]=(time.time(),results)
 return results
def fan_logged_shows(c,name):
 target=artist_identity(name);shows={}
 for log in rows(c,'SELECT artist,venue,city,date,artists_seen FROM concert_logs'):
  try:seen=json.loads(log.get('artists_seen') or 'null') or []
  except (TypeError,ValueError):seen=[]
  if artist_identity(log['artist'])!=target and not any(artist_identity(x.get('artist',''))==target for x in seen if isinstance(x,dict)):continue
  key=concert_identity(log['artist'],log['venue'],log['city'],log['date'])
  show=shows.setdefault(key,{'headliner':log['artist'],'venue':log['venue'],'city':log['city'],'date':log['date'],'fans':0});show['fans']+=1
 return sorted(shows.values(),key=lambda x:x['date'],reverse=True)[:100]

# ---- Artist photo picker (local Demo studio only) ---------------------------
# Candidates come from the artist's Wikimedia Commons category and Openverse,
# limited to licences that allow any use. A chosen photo is downloaded, resized
# with macOS `sips`, saved to public/artists/<slug>.jpg, and credited in
# artist-photo-choices.json; both ship with the site.
PHOTO_CHOICES=ROOT/'artist-photo-choices.json'
FREE_LICENSES=('cc0','public domain','pdm','cc by','cc-by','by','by-sa')
def photo_choices():
 try:return json.loads(PHOTO_CHOICES.read_text(encoding='utf-8'))
 except (OSError,ValueError):return {}
def _free_license(name):
 n=(name or '').lower().replace('-',' ').strip()
 if not n or 'nc' in n.split() or 'nd' in n.split() or 'non commercial' in n or 'noncommercial' in n or 'no derivatives' in n:return False
 return n.startswith(('cc0','public domain','pdm','cc by','by'))
NOT_A_PHOTO=re.compile(r'logo|logotipo|signature|firma|\bsig\b|cover|album|poster|flag|\bmap\b|tracklist|screenshot|ticket',re.I)
def _commons_files(params):
 data=open_get('https://commons.wikimedia.org/w/api.php?action=query&format=json&prop=imageinfo&iiprop=url|size|mime|extmetadata&iiurlwidth=640&'+params) or {}
 return ((data.get('query') or {}).get('pages') or {}).values()
def photo_candidates(name,profile):
 out,seen=[],set()
 def key(url):return unquote(url.rsplit('/',1)[-1]).lower().replace(' ','_')
 def add(c):
  if re.search(r'getty|associated press|\breuters\b|\bafp\b',c.get('author') or '',re.I):return  # agency photos are often mislabelled uploads
  keys={key(c['url']),re.sub(r'^\d+px-','',key(c['url'])),_norm_name(re.sub(r'\.(jpe?g|png)$','',c['title'] or '',flags=re.I))}
  if keys&seen or NOT_A_PHOTO.search(c['title'] or ''):return
  seen.update(keys);out.append(c)
 def from_commons(page,pinned=False):
  info=(page.get('imageinfo') or [{}])[0];ext=info.get('extmetadata') or {}
  licence=_plain((ext.get('LicenseShortName') or {}).get('value'))
  if info.get('mime')!='image/jpeg' or min(info.get('width',0),info.get('height',0))<600 or not _free_license(licence):return
  add({'source':'Wikimedia Commons','thumb':info.get('thumburl') or info['url'],'url':info['url'],'page':info.get('descriptionurl'),'title':page.get('title','').replace('File:',''),'pinned':pinned,
   'author':_plain((ext.get('Artist') or {}).get('value'))[:120] or 'Wikimedia Commons','license':licence,'license_url':_plain((ext.get('LicenseUrl') or {}).get('value')) or None,'width':info.get('width'),'height':info.get('height')})
 qid=((profile or {}).get('sources') or {}).get('wikidata','').rstrip('/').rsplit('/',1)[-1]
 claims={}
 if qid:claims=((((open_get(f'https://www.wikidata.org/wiki/Special:EntityData/{qid}.json') or {}).get('entities') or {}).get(qid) or {}).get('claims') or {})
 value=lambda prop:next((c['mainsnak']['datavalue']['value'] for c in claims.get(prop,[]) if c.get('mainsnak',{}).get('datavalue')),None)
 main,category=value('P18'),value('P373')
 if main:
  for page in _commons_files('titles='+quote('File:'+main,safe='')):from_commons(page,pinned=True)
 categories=['Category:'+category] if category else []
 if category:
  subs=open_get('https://commons.wikimedia.org/w/api.php?action=query&format=json&list=categorymembers&cmtype=subcat&cmlimit=20&cmtitle='+quote('Category:'+category,safe='')) or {}
  categories+=[m['title'] for m in ((subs.get('query') or {}).get('categorymembers') or [])][:8]
 for cat in categories:
  for page in _commons_files('generator=categorymembers&gcmtype=file&gcmlimit=50&gcmtitle='+quote(cat,safe='')):from_commons(page)
 # Commons full-text search finds photos filed outside the artist's category.
 for page in _commons_files('generator=search&gsrnamespace=6&gsrlimit=30&gsrsearch='+quote(f'"{name}" filetype:bitmap')):
  if _norm_name(name) in _norm_name(page.get('title','')):from_commons(page)
 try:data=open_get('https://api.openverse.org/v1/images/?license_type=commercial&page_size=20&q='+quote(name)) or {}  # anonymous limit: 20 per page
 except Exception:data={}  # Openverse is optional
 for r in data.get('results',[]):
  if _norm_name(name) not in _norm_name(r.get('title','')) or not str(r.get('url','')).lower().endswith(('.jpg','.jpeg')):continue
  licence=f"CC {r.get('license','').upper()} {r.get('license_version','')}".replace('CC CC0','CC0').replace('CC PDM','Public domain').strip()
  if not _free_license(licence) or min(r.get('width') or 0,r.get('height') or 0)<600:continue
  add({'source':'Flickr' if r.get('source')=='flickr' else 'Wikimedia Commons' if r.get('source')=='wikimedia' else (r.get('source') or 'Openverse').title(),
   'thumb':r.get('thumbnail') or r.get('url'),'url':r.get('url'),'page':r.get('foreign_landing_url'),'title':r.get('title',''),'pinned':False,
   'author':(r.get('creator') or 'Unknown')[:120],'license':licence,'license_url':r.get('license_url'),'width':r.get('width'),'height':r.get('height')})
 # The main Wikidata photo first, then portrait-ish and larger photos (they crop best).
 out.sort(key=lambda c:(-int(c['pinned']),-(1 if 0.55<=(c['width'] or 1)/(c['height'] or 1)<=1.1 else 0),-((c['width'] or 0)*(c['height'] or 0))))
 return out[:24]
def save_photo_choice(slug,choice):
 import subprocess,tempfile
 url=str(choice.get('url',''))
 if not url.startswith('https://'):raise ValueError('Choose a photo from the list.')
 request=urllib.request.Request(url,headers={'User-Agent':OPEN_DATA_UA})
 with urllib.request.urlopen(request,timeout=30) as response:
  if not (response.headers.get('Content-Type') or '').startswith('image/'):raise ValueError('That link is not an image.')
  raw=response.read(30_000_000)
 target=ROOT/'public'/'artists'/f'{slug}.jpg'
 with tempfile.TemporaryDirectory() as tmp:
  src=Path(tmp)/'src';src.write_bytes(raw);out=Path(tmp)/'out.jpg'
  subprocess.run(['sips','-s','format','jpeg','-s','formatOptions','82','-Z','1200',str(src),'--out',str(out)],check=True,capture_output=True)
  target.write_bytes(out.read_bytes())
 choices=photo_choices()
 choices[slug]={'path':f'/artists/{slug}.jpg?v={int(time.time())}','source':choice.get('source'),'page':choice.get('page'),'author':choice.get('author'),'license':choice.get('license'),'license_url':choice.get('license_url'),'chosen':time.strftime('%Y-%m-%d')}
 PHOTO_CHOICES.write_text(json.dumps(choices,indent=1,ensure_ascii=False)+'\n',encoding='utf-8')
 return choices[slug]
# Polaroid frame choices (the border around the photo). Listed in backdrops.json,
# which ships with the server: plain colours, or patterned images that live in
# public/backdrops/. Locally, image entries whose file is missing are left out so
# the picker never shows a broken swatch. '' means the default white frame.
def backdrops():
 path=ROOT/'backdrops.json'
 items=json.loads(path.read_text(encoding='utf-8')) if path.exists() else []
 folder=ROOT/'public'/'backdrops'
 out=[]
 for b in items:
  if b.get('color'):out.append({'id':b['id'],'name':b['name'],'color':b['color'],'dark':bool(b.get('dark'))})
  elif b.get('file') and (not folder.is_dir() or (folder/b['file']).is_file()):out.append({'id':b['id'],'name':b['name'],'url':'/backdrops/'+b['file']})
 return out
def valid_backdrop(value):return isinstance(value,str) and (value=='' or any(b['id']==value for b in backdrops()))
def artist_records(c):
 photo_file=ROOT/'artist-photos.json';photos=json.loads(photo_file.read_text(encoding='utf-8')) if photo_file.exists() else {}
 genre_file=ROOT/'artist-genres.json';genres=json.loads(genre_file.read_text(encoding='utf-8')) if genre_file.exists() else {}
 catalog={s['slug']:{'artist_slug':s['slug'],'id':s['slug'],'artist':s['artist'],'source':'Ticketmaster','source_url':s['source_url'],'imported_at':s['imported_at'],'image':s.get('image','violet'),'tour_label':s.get('tour_label','Upcoming shows & appearances')} for s in source_snapshots()}
 for event in event_records(c):
  if event['artist_slug'] not in catalog:catalog[event['artist_slug']]=event
 choices=photo_choices()
 marks_file=ROOT/'artist-marks.json';marks=set(json.loads(marks_file.read_text(encoding='utf-8'))) if marks_file.exists() else set()  # drawn by scripts/crayon_marks.py
 for slug,artist in catalog.items():
  mark=slug in marks
  photo=None  # no artist photos anywhere on the site (Sofia, 2026-11-27); crayon marks or the initial letter stand in
  artist['artist_photo']=photo['path'] if photo else ''
  artist['photo_credit']={k:photo.get(k) for k in ('author','license','license_url','page')} if photo else None
  artist['artist_mark']=f'/marks/{slug}.svg' if mark else ''  # crayon symbol, drawn by scripts/crayon_marks.py
  artist['genres']=[category['name'] for category in genres.get(slug,{}).get('categories',[])]
 return list(catalog.values())

def venue_key(event):
 def normalized(value):return re.sub(r'[^a-z0-9]','',unicodedata.normalize('NFKD',str(value)).encode('ascii','ignore').decode().casefold())
 name=normalized(event['venue'])
 if not name or any(word in name for word in ('unconfirmed','toconfirm','tobeannounced')):return 'unconfirmed-'+event['id']
 identity='|'.join(normalized(event.get(field,'')) for field in ('venue','city','region','country'))
 return hashlib.sha256(identity.encode()).hexdigest()[:32]

@lru_cache(maxsize=1)
def read_venue_locations(version):
 return json.loads((ROOT/'venue-locations.json').read_text(encoding='utf-8'))
def venue_locations():
 path=ROOT/'venue-locations.json'
 return read_venue_locations(path.stat().st_mtime_ns) if path.exists() else {}
def gps_policy(event,now=None):
 now=time.time() if now is None else now
 policy={'configured':False,'available':False,'radius_m':GPS_RADIUS_METERS,'max_accuracy_m':GPS_MAX_ACCURACY_METERS}
 location=venue_locations().get(event.get('venue_key') or venue_key(event))
 if not location:return {**policy,'reason':'Location check-in is not set up for this venue yet.'}
 try:
  zone=ZoneInfo(event['timezone']);day=datetime.strptime(event['start_date'],'%Y-%m-%d')
  if event.get('local_time'):
   start=datetime.combine(day.date(),datetime.strptime(event['local_time'],'%H:%M').time(),zone);opens=start-timedelta(hours=4);closes=start+timedelta(hours=8)
  else:
   opens=day.replace(hour=6,tzinfo=zone);closes=opens+timedelta(days=1)
 except (KeyError,ValueError,TypeError):return {**policy,'reason':'This show needs a confirmed date and venue time zone before location check-in opens.'}
 if event.get('status') in ('Cancelled','Postponed'):return {**policy,'reason':'Location check-in is unavailable for cancelled or postponed shows.'}
 policy.update(configured=True,latitude=location['latitude'],longitude=location['longitude'],opens_at=opens.isoformat(),closes_at=closes.isoformat())
 if now<opens.timestamp():return {**policy,'reason':'Location check-in opens closer to showtime.'}
 if now>closes.timestamp():return {**policy,'reason':'Location check-in has closed. You can still log this concert manually.'}
 return {**policy,'available':True,'reason':'Location check-in is open. Be within 500 metres of the venue.'}
def distance_meters(lat,lon,venue_lat,venue_lon):
 a,b=math.radians(lat),math.radians(venue_lat);dlat=b-a;dlon=math.radians(venue_lon-lon)
 h=math.sin(dlat/2)**2+math.cos(a)*math.cos(b)*math.sin(dlon/2)**2
 return 6371000*2*math.asin(math.sqrt(min(1,max(0,h))))
def validate_gps(event,data,now=None):
 now=time.time() if now is None else now;policy=gps_policy(event,now)
 if not policy['available']:return policy['reason']
 fields=[data.get(k) for k in ('latitude','longitude','accuracy','timestamp')]
 if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in fields):return 'A fresh, accurate device location is required. Try again.'
 lat,lon,accuracy,timestamp=fields
 if not -90<=lat<=90 or not -180<=lon<=180 or accuracy<=0:return 'The device returned an invalid location. Try again.'
 if not -5<=now-timestamp/1000<=60:return 'That location reading expired. Try checking in again.'
 if accuracy>GPS_MAX_ACCURACY_METERS:return 'Your location is too approximate. Enable precise location, move outdoors, and try again.'
 distance=distance_meters(lat,lon,policy['latitude'],policy['longitude'])
 if distance+accuracy>GPS_RADIUS_METERS:return 'You need to be closer to the venue to check in. Move within 500 metres and try again.'
 return None

# ---- Past shows from photos --------------------------------------------------------------
# The browser reads when and where each picked photo was taken and groups them into nights
# (date + one point). Only those nights come here, are matched, and are not stored.
PHOTO_VENUE_RADIUS_METERS=500  # Ticketmaster venues (they carry the shows)
OPEN_VENUE_RADIUS_METERS=300   # Overture venues: denser, so a tighter circle
CORE_VENUE_TYPES={'music_venue','stadium_arena','football_stadium','baseball_stadium','soccer_stadium','stadium','theatre_venue','performing_arts_venue','amphitheater','concert_hall','auditorium','opera_and_ballet','jazz_and_blues_venue','band_orchestra_symphony'}
@lru_cache(maxsize=1)
def read_open_venues(version):
 data=json.loads((ROOT/'overture-venues.json').read_text(encoding='utf-8'));grid={}
 for v in data['venues']:grid.setdefault((math.floor(v[3]*100),math.floor(v[4]*100)),[]).append(v)
 return grid
def open_venues_near(lat,lng,radius=OPEN_VENUE_RADIUS_METERS):
 """Overture venues within `radius`, best first (concert venues beat bars at a similar distance)."""
 path=ROOT/'overture-venues.json'
 if not path.exists():return []
 grid=read_open_venues(path.stat().st_mtime_ns);cy,cx=math.floor(lat*100),math.floor(lng*100);found=[]
 for dy in (-1,0,1):
  for dx in (-1,0,1):
   for v in grid.get((cy+dy,cx+dx),[]):
    d=distance_meters(lat,lng,v[3],v[4])
    if d<=radius:found.append(((d+25)*(1 if v[5] in CORE_VENUE_TYPES else 1.6)*(1.6-min(1,v[7] if len(v)>7 else .5)),d,v))  # concert venues and surer places first
 found.sort(key=lambda x:x[0])
 return [{'venue':v[0],'city':v[1],'region':v[2],'country':'US','distance_m':round(d),'source':'Overture'} for _,d,v in found]
def place_key(venue,city):
 return '|'.join(artist_identity(x) for x in (venue,city))
def photo_show_matches(c,nights,uid=''):
 today=datetime.now(ZoneInfo('America/New_York')).date().isoformat()
 venues=list(venue_locations().values())
 by_place={}
 for e in event_records(c):
  day=e.get('start_date') or ''
  if day and day<=today:by_place.setdefault((place_key(e['venue'],e['city']),day),[]).append({'event_id':e['id'],'artist':e['artist'],'artist_slug':e.get('artist_slug',''),'venue':e['venue'],'city':e['city'],'date':day})
 for a in historical_catalog().get('artists',{}).values():
  for e in a.get('events',[]):
   day=e.get('start_date') or ''
   if day and day<=today:by_place.setdefault((place_key(e['venue'],e['city']),day),[]).append({'event_id':e['id'],'artist':e['artist'],'artist_slug':e.get('artist_slug',''),'venue':e['venue'],'city':e['city'],'date':day})
 for log in rows(c,'SELECT artist,venue,city,date FROM concert_logs'):
  by_place.setdefault((place_key(log['venue'],log['city']),log['date']),[]).append({'event_id':'','artist':log['artist'],'artist_slug':'','venue':log['venue'],'city':log['city'],'date':log['date']})
 mine={r['identity'] for r in rows(c,'SELECT identity FROM concert_logs WHERE user=?',(uid,))} if uid else set()
 results=[]
 for night in nights:
  day=night['date'];lat,lng=night.get('lat'),night.get('lng');venue=None;nearby=[]
  if lat is not None and lng is not None:
   near=sorted(((distance_meters(lat,lng,v['latitude'],v['longitude']),v) for v in venues),key=lambda x:x[0])
   if near and near[0][0]<=PHOTO_VENUE_RADIUS_METERS:
    v=near[0][1];venue={'venue':v['venue'],'city':v['city'],'region':v.get('region',''),'country':v.get('country',''),'distance_m':round(near[0][0]),'source':'Ticketmaster'}
   nearby=open_venues_near(lat,lng)
   if not venue and nearby:
    # A venue fans have logged a show at on this date wins; otherwise the closest concert venue.
    venue=next((n for n in nearby if (place_key(n['venue'],n['city']),day) in by_place),nearby[0])
  nearby=[n for n in nearby if not venue or place_key(n['venue'],n['city'])!=place_key(venue['venue'],venue['city'])][:4]
  shows=[];seen=set()
  for show in (by_place.get((place_key(venue['venue'],venue['city']),day),[]) if venue else []):
   key=artist_identity(show['artist'])
   if key in seen:continue
   seen.add(key);shows.append({**show,'logged':concert_identity(show['artist'],show['venue'],show['city'],day) in mine})
  results.append({'date':day,'venue':venue,'nearby':nearby,'shows':shows[:6]})
 return results
def clean_photo_nights(raw):
 if not isinstance(raw,list) or not 1<=len(raw)<=100:return None
 nights=[]
 for n in raw:
  if not isinstance(n,dict):return None
  day=str(n.get('date',''))
  try:datetime.strptime(day,'%Y-%m-%d')
  except ValueError:return None
  lat,lng=n.get('lat'),n.get('lng')
  if lat is None or lng is None:lat=lng=None
  elif any(isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x) for x in (lat,lng)) or not (-90<=lat<=90 and -180<=lng<=180):return None
  nights.append({'date':day,'lat':lat,'lng':lng})
 return nights

def event_records(c):
 result=[]
 for r in rows(c,'SELECT * FROM events'):
  metadata=json.loads(r.pop('metadata'))
  event={'source':'Demo','artist_slug':r['id'],**r,**metadata};event['venue_key']=venue_key(event);policy=gps_policy(event);event['gps_checkin']={k:v for k,v in policy.items() if k not in ('latitude','longitude')};result.append(event)
 return result

def rows(c,q,args=()):return [dict(x) for x in c.execute(q,args)]
def can_view_profile(c,owner,viewer):
 row=c.execute('SELECT visibility FROM users WHERE id=?',(owner,)).fetchone()
 if not row:return False
 if owner==viewer:return True
 if blocked_between(c,owner,viewer):return False
 if row['visibility']=='public':return True
 return bool(viewer and c.execute("SELECT 1 FROM friendships WHERE status='accepted' AND ((low=? AND high=?) OR (low=? AND high=?))",(owner,viewer,viewer,owner)).fetchone())
def feed_records(c,where='',args=(),viewer=''):
 privacy="(users.visibility='public' OR users.id=? OR EXISTS(SELECT 1 FROM friendships WHERE status='accepted' AND ((low=users.id AND high=?) OR (high=users.id AND low=?))))"
 hide,hide_args=visible_sql('feed_posts',viewer)
 where+=(" AND " if where else " WHERE ")+privacy+" AND"+hide
 records=rows(c,"""SELECT feed_posts.*,users.name,COALESCE(events.artist,logs.artist) AS artist,COALESCE(events.venue,logs.venue) AS venue,COALESCE(events.city,logs.city) AS city,COALESCE(events.date,logs.date) AS date,
 EXISTS(SELECT 1 FROM attendance WHERE attendance.user=feed_posts.user AND attendance.event=feed_posts.event_id) AS attended
 FROM feed_posts JOIN users ON users.id=feed_posts.user LEFT JOIN events ON events.id=feed_posts.event_id LEFT JOIN concert_logs AS logs ON logs.photo_post=feed_posts.id AND logs.user=feed_posts.user """+where+' ORDER BY feed_posts.created DESC,feed_posts.id DESC LIMIT 50',(*args,viewer,viewer,viewer,*hide_args))
 for post in records:
  post['photos']=[post['photo'],*json.loads(post.pop('extra_photos'))]
  post['videos']={}
  if hosted() or any(media_ref_id(x) for x in post['photos']):
   post['photos'],post['videos']=media_display(c,'/api/media/feed/'+post['id'],post['photos'])
   post['photo']=post['photos'][0]
 return records

def historical_catalog():
 path=ROOT/'past-events.json'
 return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'artists':{}}
def concert_identity(artist,venue,city,date):
 def norm(value):return re.sub(r'[^a-z0-9]','',unicodedata.normalize('NFKD',str(value)).encode('ascii','ignore').decode().lower())
 return '|'.join(norm(x) for x in (artist,venue,city,date))
def artist_identity(artist):
 return re.sub(r'[^a-z0-9]','',unicodedata.normalize('NFKD',str(artist)).encode('ascii','ignore').decode().lower())
def logged_artist_count(history):
 return len({artist_identity(person.get('artist','')) for log in history for person in log.get('artists_seen',[]) if person.get('artist')})
def concert_history(c,uid):
 if not uid:return []
 history={}
 for log in rows(c,'SELECT * FROM concert_logs WHERE user=? ORDER BY created',(uid,)):
  try:seen=json.loads(log.get('artists_seen')) if log.get('artists_seen') is not None else None
  except (TypeError,ValueError):seen=None
  if seen is None:seen=[{'artist':log['artist'],'artist_slug':''}]
  try:friend_ids=json.loads(log.get('friends') or '[]')
  except (TypeError,ValueError):friend_ids=[]
  friends=[r['name'] for fid in friend_ids if isinstance(fid,str) for r in [c.execute('SELECT name FROM users WHERE id=?',(fid,)).fetchone()] if r]
  photos=[];videos={}
  if log.get('photo_post'):
   post=c.execute('SELECT photo,extra_photos,backdrop FROM feed_posts WHERE id=?',(log['photo_post'],)).fetchone()
   if post:log['backdrop']=post['backdrop'] or ''
   if post:photos,videos=media_display(c,'/api/media/feed/'+log['photo_post'],[post['photo'],*json.loads(post['extra_photos'] or '[]')])
  history[log['identity']]={**log,'videos':videos,'artists_seen':seen,'checked_in':False,'points':0,'start_date':log['date'],'blurb':log.get('blurb') or '','friends':friends,'friend_ids':[f for f in friend_ids if isinstance(f,str)],'photos':photos}
 events={e['id']:e for e in event_records(c)}
 for attendance in rows(c,'SELECT * FROM attendance WHERE user=?',(uid,)):
  e=events.get(attendance['event'])
  if not e:continue
  day=e.get('start_date') or e['date'];key=concert_identity(e['artist'],e['venue'],e['city'],day)
  prior=next((log for log in history.values() if log.get('event_id')==e['id'] or concert_identity(log.get('artist',''),log.get('venue',''),log.get('city',''),log.get('start_date',''))==key),None)
  # An explicitly selected event always upgrades the same manual entry.
  for k,log in list(history.items()):
   if log.get('event_id')==e['id']:del history[k]
  seen=prior.get('artists_seen') if prior else [{'artist':e['artist'],'artist_slug':e.get('artist_slug','')}]
  history[key]={**e,'artists_seen':seen,**({k:prior.get(k) for k in ('rating','blurb','friends','friend_ids','photos','videos','photo_post','backdrop')} if prior else {}),'id':'checkin-'+e['id'],'event_id':e['id'],'checked_in':True,'checkin_method':attendance['method'],'points':ATTENDANCE_POINTS,'created':attendance['created'],'start_date':day}
 return sorted(history.values(),key=lambda e:(e['start_date'],e['created']),reverse=True)

class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def gate_passed(self):
  with db() as c:return gate_admits(self.user(c))
 def gate_reply(self):return self.reply(403,{'error':'Souvenue isn’t open yet.','gated':True})
 def reply(self,status,data):
  b=json.dumps(data).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
 def user(self,c):
  token=next((v.strip()[8:] for v in self.headers.get('Cookie','').split(';') if v.strip().startswith('session=')), '')
  r=c.execute('SELECT users.id,users.name,users.username,users.visibility,users.leaderboard_opt_in,users.is_admin FROM sessions JOIN users ON users.id=sessions.user WHERE token=? AND expires>? AND users.banned=0',(token,time.time())).fetchone();return dict(r) if r else None
 def local_upload(self):
  """Local stand-in for R2's signed upload link: the raw file bytes, saved under ./uploads."""
  size=int(self.headers.get('Content-Length',0))
  if size>MAX_MEDIA_VIDEO_BYTES:return self.reply(413,{'error':'That file is too large.'})
  with db() as c:
   u=self.user(c)
   row=c.execute("SELECT * FROM media WHERE id=? AND owner=? AND status='pending' AND store='local'",(urlparse(self.path).path.split('/')[3],u['id'] if u else '')).fetchone()
   if not row:return self.reply(404,{'error':'That upload was not found. Try again.'})
   if size>media_max_bytes(row['mime']):return self.reply(413,{'error':'That file is too large.'})
   media_write('local',row['key'],self.rfile.read(size),row['mime'])
  return self.reply(200,{'ok':True})
 def media_reply(self,c,mid,poster=False,cors=False):
  row=c.execute("SELECT store,key,mime,poster FROM media WHERE id=? AND status IN ('ready','attached')",(mid,)).fetchone()
  if not row:return self.reply(404,{'error':'Photo unavailable.'})
  if poster:
   if not row['poster']:return self.reply(404,{'error':'Photo unavailable.'})
   return self.media_reply(c,row['poster'],cors=cors)
  if row['store']=='r2':
   if not r2_configured():return self.reply(404,{'error':'Photo unavailable.'})
   # Permission was checked by the caller; hand the browser a link that works for an hour.
   # The redirect itself may be reused for 50 minutes, never by shared caches.
   # ?cors=1 (the WebGL home carousel) gets its own signed link: a copy an ordinary <img> cached
   # without CORS headers would otherwise be reused and refused, leaving a grey tile.
   url=r2_presign('GET',row['key'],3600,{'response-content-type':row['mime'],'response-cache-control':PHOTO_CACHE,**({'response-content-disposition':'inline'} if cors else {})})
   self.send_response(302);self.send_header('Location',url);self.send_header('Cache-Control','private, max-age=3000');self.send_header('Content-Length','0');self.end_headers();return
  try:content=media_read('local',row['key'])
  except ValueError:content=None
  if not content:return self.reply(404,{'error':'Photo unavailable.'})
  self.send_response(200);self.send_header('Content-Type',row['mime']);self.send_header('Cache-Control',PHOTO_CACHE);self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(content)));self.end_headers();self.wfile.write(content)
 def do_GET(self):
  p=urlparse(self.path).path
  if hosted() and p=='/studio':return self.reply(404,{'error':'Not found'})
  if gate_on() and gate_covers_get(p) and not self.gate_passed():
   if p.startswith('/api/'):return self.gate_reply()
   self.send_response(302);self.send_header('Location','/launch');self.send_header('Cache-Control','no-store');self.send_header('Content-Length','0');self.end_headers();return
  if p in GATE_OPEN_PAGES:  # standalone pages: /launch is the waitlist (email form + team sign-in), /privacy and /terms the policies
   b=(ROOT/'templates'/(p[1:]+'.html')).read_bytes();self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Cache-Control','no-cache');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
  if p.startswith('/api/'):
   with db() as c:
    u=self.user(c)
    if p.startswith('/api/media/'):
     parts=p.split('/')
     photo=None
     if len(parts)==6 and parts[3]=='feed' and parts[5].isdigit():
      record=c.execute('SELECT * FROM feed_posts WHERE id=?',(parts[4],)).fetchone()
      if record and (u and u.get('is_admin') or (not record['hidden'] and can_view_profile(c,record['user'],u['id'] if u else ''))):
       photos=[record['photo'],*json.loads(record['extra_photos'])];index=int(parts[5])
       if index<len(photos):photo=photos[index]
     elif len(parts)==5 and parts[3]=='post':
      record=c.execute('SELECT * FROM posts WHERE id=?',(parts[4],)).fetchone()
      if record and (u and u.get('is_admin') or (not record['hidden'] and self.allowed(c,u,record['scope']))):photo=record['photo']
     if not photo:return self.reply(404,{'error':'Photo unavailable.'})
     if media_ref_id(photo):
      query=parse_qs(urlparse(self.path).query)
      return self.media_reply(c,media_ref_id(photo),poster='poster' in query,cors='cors' in query)
     try:
      mime=photo.split(';',1)[0].removeprefix('data:');content=base64.b64decode(photo.partition(',')[2],validate=True)
     except (ValueError,TypeError):return self.reply(404,{'error':'Photo unavailable.'})
     if mime not in ('image/jpeg','image/png','image/webp'):return self.reply(404,{'error':'Photo unavailable.'})
     self.send_response(200);self.send_header('Content-Type',mime);self.send_header('Cache-Control',PHOTO_CACHE);self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(content)));self.end_headers();self.wfile.write(content);return
    if p=='/api/past-events':return self.reply(200,historical_catalog())
    if p=='/api/state':return self.reply(200,{'demo_checkins_enabled':demo_checkins_enabled(),'hosted':hosted(),'media_uploads':bool(media_store()),'max_video_bytes':MAX_MEDIA_VIDEO_BYTES,'max_video_seconds':MAX_VIDEO_SECONDS,'max_videos_per_post':MAX_VIDEOS_PER_POST,'max_photo_bytes':MAX_MEDIA_PHOTO_BYTES if media_store() else MAX_PHOTO_BYTES,'max_post_photo_bytes':10*MAX_MEDIA_PHOTO_BYTES if media_store() else MAX_POST_PHOTO_BYTES,'backdrops':backdrops(),'concert_history':concert_history(c,u['id']) if u else [],'artists_seen_count':logged_artist_count(concert_history(c,u['id'])) if u else 0,'user':u,'account':account_details(c,u['id']) if u else None,'google_client_id':google_client_id(),'today':datetime.now(ZoneInfo('America/New_York')).date().isoformat(),'events':event_records(c),'artists':artist_records(c),'points':c.execute('SELECT COUNT(*) FROM attendance WHERE user=?',(u['id'],)).fetchone()[0]*ATTENDANCE_POINTS if u else 0,'points_per_checkin':ATTENDANCE_POINTS,'attendance':rows(c,'SELECT event,created,method,100 AS points FROM attendance WHERE user=? ORDER BY created DESC',(u['id'],)) if u else []})
    if p=='/api/leaderboards':
     options=parse_qs(urlparse(self.path).query);period=options.get('period',['all'])[0];scope=options.get('scope',['all'])[0]
     if period not in ('all','month') or scope not in ('all','friends'):return self.reply(400,{'error':'Choose a valid leaderboard filter.'})
     if scope=='friends' and not u:return self.reply(401,{'error':'Sign in to see your friends leaderboard.'})
     now=datetime.now(ZoneInfo('America/New_York'));cutoff=now.replace(day=1,hour=0,minute=0,second=0,microsecond=0).timestamp() if period=='month' else 0
     board=rows(c,'SELECT users.id,users.name,COUNT(attendance.event) AS concerts FROM users JOIN attendance ON attendance.user=users.id WHERE users.leaderboard_opt_in=1 AND users.banned=0 AND attendance.created>=? GROUP BY users.id ORDER BY concerts DESC,users.name COLLATE NOCASE,users.id',(cutoff,))
     if scope=='friends':
      friends={r['low'] if r['high']==u['id'] else r['high'] for r in rows(c,"SELECT low,high FROM friendships WHERE status='accepted' AND (low=? OR high=?)",(u['id'],u['id']))};friends.add(u['id']);board=[row for row in board if row['id'] in friends]
     previous=None;rank=0
     for index,row in enumerate(board):
      if row['concerts']!=previous:rank=index+1
      previous=row['concerts'];row['rank']=rank;row['points']=row['concerts']*ATTENDANCE_POINTS
     mine=next((row for row in board if u and row['id']==u['id']),None)
     # Podium: each of the top three gets their latest photo the viewer is allowed to see.
     for row in board[:3]:
      latest=feed_records(c,'WHERE feed_posts.user=?',(row['id'],),viewer=u['id'] if u else '')
      row['photo']=latest[0]['photo'] if latest else None
     return self.reply(200,{'entries':board[:100],'participants':len(board),'mine':mine,'period':period,'scope':scope,'points_per_checkin':ATTENDANCE_POINTS})
    if p.startswith('/api/threads/'):
     scope=unquote(p[len('/api/threads/'):])
     if not self.readable(c,u,scope):return self.reply(403,{'error':'This chat is not available to your account.'})
     hide,hide_args=visible_sql('threads',u['id'] if u else '')
     return self.reply(200,rows(c,'SELECT threads.*,users.name,(SELECT COUNT(*) FROM thread_replies WHERE thread=threads.id AND thread_replies.hidden=0) AS replies FROM threads JOIN users ON users.id=threads.user WHERE scope=? AND'+hide+'ORDER BY created DESC',(scope,*hide_args)))
    if p.startswith('/api/thread/'):
     tid=p[len('/api/thread/'):];hide,hide_args=visible_sql('threads',u['id'] if u else '');thread=c.execute('SELECT threads.*,users.name FROM threads JOIN users ON users.id=threads.user WHERE threads.id=? AND'+hide,(tid,*hide_args)).fetchone()
     if not thread:return self.reply(404,{'error':'Thread not found.'})
     if not self.readable(c,u,thread['scope']):return self.reply(403,{'error':'Join or unlock this chat to open its threads.'})
     return self.reply(200,{'thread':dict(thread),'replies':rows(c,'SELECT thread_replies.*,users.name FROM thread_replies JOIN users ON users.id=thread_replies.user WHERE thread=? AND'+visible_sql('thread_replies','')[0]+'ORDER BY created,id',(tid,*visible_sql('thread_replies',u['id'] if u else '')[1]))})
    if p=='/api/people':
     if not u:return self.reply(401,{'error':'Sign in to find friends.'})
     people=rows(c,'SELECT id,name,username FROM users WHERE id!=? AND banned=0 AND NOT EXISTS(SELECT 1 FROM blocks WHERE (blocker=? AND blocked=users.id) OR (blocker=users.id AND blocked=?)) ORDER BY name COLLATE NOCASE',(u['id'],u['id'],u['id']))
     relations=rows(c,'SELECT * FROM friendships WHERE low=? OR high=?',(u['id'],u['id']))
     for person in people:
      rel=next((r for r in relations if person['id'] in (r['low'],r['high'])),None)
      person['relationship']='friend' if rel and rel['status']=='accepted' else ('sent' if rel['sender']==u['id'] else 'received') if rel else 'none'
     return self.reply(200,people)
    if p=='/api/notifications':
     if not u:return self.reply(401,{'error':'Sign in to see notifications.'})
     return self.reply(200,notifications(c,u['id']))
    if p=='/api/communities':
     return self.reply(200,rows(c,"SELECT communities.*, (SELECT COUNT(*) FROM community_members WHERE community=communities.id) AS members,EXISTS(SELECT 1 FROM community_members WHERE community=communities.id AND user=?) AS joined FROM communities ORDER BY starter DESC,name COLLATE NOCASE",(u['id'] if u else '',)))
    if p.startswith('/api/community/'):
     cid=p[len('/api/community/'):];community=c.execute('SELECT * FROM communities WHERE id=?',(cid,)).fetchone()
     if not community:return self.reply(404,{'error':'Community not found.'})
     joined=bool(u and c.execute('SELECT 1 FROM community_members WHERE community=? AND user=?',(cid,u['id'])).fetchone())
     hide,hide_args=visible_sql('community_messages',u['id'] if u else '')
     messages=rows(c,'SELECT community_messages.*,users.name FROM community_messages JOIN users ON users.id=community_messages.user WHERE community=? AND'+hide+'ORDER BY created DESC,id DESC LIMIT 300',(cid,*hide_args))
     return self.reply(200,{'community':dict(community),'joined':joined,'members':c.execute('SELECT COUNT(*) FROM community_members WHERE community=?',(cid,)).fetchone()[0],'messages':list(reversed(messages))})
    if p.startswith('/api/photo-post/'):
     pid=p[len('/api/photo-post/'):]
     visible=feed_records(c,'WHERE feed_posts.id=?',(pid,),viewer=u['id'] if u else '')
     return self.reply(200,visible[0]) if visible else self.reply(404,{'error':'This post is unavailable or belongs to a private profile.'})
    if p.startswith('/api/studio/photo-candidates/'):
     if hosted():return self.reply(403,{'error':'The photo picker only runs locally.'})
     slug=unquote(p[len('/api/studio/photo-candidates/'):])
     artist=next((a for a in artist_records(c) if a['artist_slug']==slug),None)
     if not artist:return self.reply(404,{'error':'Artist not found.'})
     try:return self.reply(200,{'candidates':photo_candidates(artist['artist'],artist_profile(c,slug,artist['artist']))})
     except Exception as error:return self.reply(502,{'error':'Could not reach the photo sources. Try again.'})
    if p=='/api/artist-search':
     query=(parse_qs(urlparse(self.path).query).get('q') or [''])[0]
     try:return self.reply(200,{'results':search_artists(query)})
     except Exception:return self.reply(502,{'error':'Artist search is unavailable right now. Try again in a moment.'})
    if p.startswith('/api/mb-artist/'):
     mbid=p[len('/api/mb-artist/'):]
     if not MBID_RE.match(mbid):return self.reply(404,{'error':'Artist not found.'})
     profile=artist_profile(c,'mb:'+mbid,'',mbid)
     if profile.get('unavailable'):return self.reply(502,{'error':'We couldn’t load this artist right now. Try again in a moment.'})
     if not profile.get('found'):return self.reply(404,{'error':'Artist not found.'})
     local=next((a['artist_slug'] for a in artist_records(c) if artist_identity(a['artist'])==artist_identity(profile['name'])),None)
     return self.reply(200,{**profile,'slug':local,'shows':fan_logged_shows(c,profile['name'])})
    if p.startswith('/api/artist-profile/'):
     slug=unquote(p[len('/api/artist-profile/'):])
     artist=next((a for a in artist_records(c) if a['artist_slug']==slug),None)
     if not artist:return self.reply(404,{'error':'Artist not found.'})
     return self.reply(200,artist_profile(c,slug,artist['artist']))
    if p=='/api/featured-photos':
     posts=feed_records(c,"WHERE feed_posts.featured=1 AND users.visibility='public'",(),viewer='')[:12]
     cors=lambda url:url+('&' if '?' in url else '?')+'cors=1' if url.startswith('/api/media/') else url
     return self.reply(200,[{'id':x['id'],'photo':cors(x['photo']),'name':x['name'],'artist':x.get('artist'),'venue':x.get('venue'),'city':x.get('city')} for x in posts])
    if p=='/api/admin/reports':
     if not (u and u.get('is_admin')):return self.reply(403,{'error':'Only moderators can open the review queue.'})
     closed=(parse_qs(urlparse(self.path).query).get('status') or ['open'])[0]=='closed'
     groups=rows(c,"SELECT target_type,target_id,target_user,COUNT(*) AS reports,MAX(created) AS latest,MAX(status) AS status FROM reports WHERE "+("status!='open'" if closed else "status='open'")+" GROUP BY target_type,target_id,target_user ORDER BY "+("latest DESC LIMIT 50" if closed else "reports DESC,latest DESC LIMIT 200"))
     for g in groups:
      g['reasons']=rows(c,'SELECT reports.reason,reports.note,reports.created,users.name AS reporter FROM reports LEFT JOIN users ON users.id=reports.reporter WHERE target_type=? AND target_id=? ORDER BY reports.created DESC',(g['target_type'],g['target_id']))
      author=c.execute('SELECT id,name,username,banned FROM users WHERE id=?',(g['target_user'],)).fetchone()
      g['author']=dict(author) if author else None
      table,_=REPORT_TARGETS[g['target_type']]
      item=c.execute(f'SELECT * FROM {table} WHERE id=?',(g['target_id'],)).fetchone()
      item=dict(item) if item else None
      g['exists']=bool(item);g['hidden']=bool(item and item.get('hidden'));g['photo']=None;g['link']=None
      kind=g['target_type']
      g['text']=(item['title']+'\n\n'+item['body']) if item and kind=='thread' else (item.get('body') if item and kind!='user' else '')
      if item and kind=='feed_post':g['photo']='/api/media/feed/'+item['id']+'/0';g['link']='/post/'+item['id']
      if item and kind=='post' and item.get('photo'):g['photo']='/api/media/post/'+item['id']
      if item and kind=='post' and item['scope'].split(':')[0] in ('show','chat'):g['link']='/event/'+item['scope'].split(':',1)[1]
      if item and kind=='thread':g['link']='/thread/'+item['id']
      if item and kind=='reply':g['link']='/thread/'+item['thread']
      if item and kind=='message':g['link']='/community/'+item['community']
      if kind=='user':g['link']='/profile/'+g['target_id']
     return self.reply(200,{'items':groups,'status':'closed' if closed else 'open'})
    if p=='/api/feed':return self.reply(200,feed_records(c,viewer=u['id'] if u else ''))
    if p.startswith('/api/feed/'):
     uid=p[len('/api/feed/'):]
     return self.reply(200,feed_records(c,'WHERE feed_posts.user=?',(uid,),viewer=u['id'] if u else ''))
    if p.startswith('/api/profile/'):
     uid=p[len('/api/profile/'):];person=c.execute('SELECT id,name,username,visibility,banned FROM users WHERE id=?',(uid,)).fetchone()
     if not person or (person['banned'] and not (u and u.get('is_admin'))):return self.reply(404,{'error':'Profile not found.'})
     result=dict(person);result.pop('banned');result['can_view']=can_view_profile(c,uid,u['id'] if u else '')
     if result['can_view']:   # same rule as their photos: public profiles, accepted friends, and yourself
      history=concert_history(c,uid);checkins=c.execute('SELECT COUNT(*) FROM attendance WHERE user=?',(uid,)).fetchone()[0]
      result['stats']={'events':len(history),'artists':logged_artist_count(history),'points':checkins*ATTENDANCE_POINTS,'checkins':checkins}
     result['blocked']=bool(u and c.execute('SELECT 1 FROM blocks WHERE blocker=? AND blocked=?',(u['id'],uid)).fetchone())
     rel=c.execute('SELECT sender,status FROM friendships WHERE (low=? AND high=?) OR (low=? AND high=?)',(uid,u['id'],u['id'],uid)).fetchone() if u else None
     result['relationship']='self' if u and u['id']==uid else 'friend' if rel and rel['status']=='accepted' else ('sent' if rel['sender']==u['id'] else 'received') if rel else 'none'
     return self.reply(200,result)
    if p.startswith('/api/event-feed/'):
     eid=p[len('/api/event-feed/'):]
     return self.reply(200,feed_records(c,'WHERE feed_posts.event_id=?',(eid,),viewer=u['id'] if u else ''))
    if p.startswith('/api/posts/'):
     scope=unquote(p[len('/api/posts/'):])
     if not self.allowed(c,u,scope):return self.reply(403,{'error':'Check into this event to open its attendee chat.'})
     hide,hide_args=visible_sql('posts',u['id'] if u else '')
     posts=rows(c,'''SELECT posts.*,users.name,EXISTS(SELECT 1 FROM attendance WHERE attendance.user=posts.user AND attendance.event=?) AS attended FROM posts JOIN users ON users.id=posts.user WHERE scope=? AND'''+hide+'''ORDER BY created''',(scope.split(':')[-1] if ':' in scope else '',scope,*hide_args))
     for post in posts:
      post['tags']=json.loads(post['tags'])
      if post['photo'] and (hosted() or media_ref_id(post['photo'])):post['photo']='/api/media/post/'+post['id']
     return self.reply(200,posts)
   return self.reply(404,{'error':'Not found'})
  if p in ('/souvenue-logo.svg','/souvenue-wordmark-art.svg','/souvenue-logo-header.png','/favicon-32.png','/favicon-64.png','/apple-touch-icon.png'):
   b=(ROOT/'public'/Path(p).name).read_bytes();self.send_response(200);self.send_header('Content-Type',{'.png':'image/png','.webp':'image/webp'}.get(Path(p).suffix,'image/svg+xml'));self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
  if p.startswith('/posters/'):
   file=ROOT/'public'/'posters'/Path(p).name
   if not file.is_file() or file.suffix!='.jpg':return self.reply(404,{'error':'Poster not found.'})
   b=file.read_bytes();self.send_response(200);self.send_header('Content-Type','image/jpeg');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
  if p.startswith('/marks/'):
   file=ROOT/'public'/'marks'/Path(p).name
   if not file.is_file() or file.suffix not in ('.svg','.webp'):return self.reply(404,{'error':'Mark not found.'})
   b=file.read_bytes();self.send_response(200);self.send_header('Content-Type','image/webp' if file.suffix=='.webp' else 'image/svg+xml');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
  if p.startswith('/stamps/'):
   file=ROOT/'public'/'stamps'/Path(p).name
   if not file.is_file() or file.suffix!='.png':return self.reply(404,{'error':'Stamp not found.'})
   b=file.read_bytes();self.send_response(200);self.send_header('Content-Type','image/png');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
  if p.startswith('/backdrops/'):
   file=ROOT/'public'/'backdrops'/Path(p).name
   if not file.is_file() or file.suffix not in ('.jpg','.png','.webp'):return self.reply(404,{'error':'Background not found.'})
   b=file.read_bytes();self.send_response(200);self.send_header('Content-Type',{'.png':'image/png','.webp':'image/webp'}.get(file.suffix,'image/jpeg'));self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
  if p.startswith('/artists/'):
   file=ROOT/'public'/'artists'/Path(p).name
   if not file.is_file() or file.suffix!='.jpg':return self.reply(404,{'error':'Photo not found.'})
   b=file.read_bytes();self.send_response(200);self.send_header('Content-Type','image/jpeg');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
  # Vercel serves public/ from its CDN and omits it from the Python bundle.
  # Page navigation must read a template that ships with the server instead.
  file=ROOT/'public'/p.lstrip('/') if p in ('/app.js','/style.css','/flex-carousel.js','/tear-ticket.js','/confetti-floor.js','/stage-lights.js','/vendor/mediabunny.min.mjs') else ROOT/'templates'/'index.html'
  b=file.read_bytes();self.send_response(200);self.send_header('Content-Type','text/javascript' if file.suffix in ('.js','.mjs') else 'text/css' if file.suffix=='.css' else 'text/html');self.send_header('Cache-Control','no-cache');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)  # no-cache: always pick up edited CSS/JS locally
 def readable(self,c,u,scope):
  if scope.startswith('community:'):return bool(c.execute('SELECT 1 FROM communities WHERE id=?',(scope[10:],)).fetchone())
  return self.allowed(c,u,scope)
 def allowed(self,c,u,scope):
  if scope.startswith('community:'):return bool(u and c.execute('SELECT 1 FROM community_members WHERE community=? AND user=?',(scope[10:],u['id'])).fetchone())
  if scope.startswith('venue:'):return scope[6:] in {event['venue_key'] for event in event_records(c)}
  if scope.startswith('city:'):return scope[5:] in [r[0] for r in c.execute('SELECT DISTINCT city FROM events')]
  if ':' not in scope:return False
  kind,event=scope.split(':',1)
  if not c.execute('SELECT 1 FROM events WHERE id=?',(event,)).fetchone():return False
  return kind=='show' or (kind=='chat' and u and c.execute('SELECT 1 FROM attendance WHERE user=? AND event=?',(u['id'],event)).fetchone() is not None)
 def do_POST(self):
  try:
   origin=self.headers.get('Origin')
   allowed={('https://' if hosted() else 'http://')+self.headers.get('Host','')}
   allowed.update(x.strip().rstrip('/') for x in os.environ.get('ALLOWED_ORIGINS','').split(',') if x.strip())
   if origin and origin not in allowed:return self.reply(403,{'error':'Request origin is not allowed.'})
   if gate_on() and urlparse(self.path).path not in GATE_OPEN_POSTS and not self.gate_passed():return self.gate_reply()
   if re.fullmatch(r'/api/uploads/[0-9a-f]{32}/file',urlparse(self.path).path):return self.local_upload()
   request_limit=MAX_FEED_REQUEST_BYTES if urlparse(self.path).path=='/api/feed-post' else MAX_REQUEST_BYTES
   if int(self.headers.get('Content-Length',0))>request_limit:return self.reply(413,{'error':'Use smaller photos within the upload limits shown in the app.'})
   data=json.loads(self.rfile.read(int(self.headers.get('Content-Length',0))) or '{}');p=urlparse(self.path).path
   with db() as c:
    u=self.user(c)
    if p=='/api/waitlist':
     if str(data.get('website','')).strip():return self.reply(200,{'ok':True})   # hidden field only bots fill in
     email=str(data.get('email','')).strip().lower()
     if len(email)>254 or not EMAIL_RE.fullmatch(email):return self.reply(400,{'error':'Enter an email address like name@example.com.'})
     c.execute('INSERT OR IGNORE INTO waitlist(email,created,source) VALUES(?,?,?)',(email,time.time(),'launch'));return self.reply(200,{'ok':True})
    if p=='/api/register':
     name=str(data.get('name','')).strip();handle=clean_username(data.get('username'));pw=str(data.get('password',''))
     if not 2<=len(name)<=40:return self.reply(400,{'error':'Use a display name of 2–40 characters.'})
     if not USERNAME_RE.fullmatch(handle):return self.reply(400,{'error':'Usernames are 3–20 characters: letters, numbers, dots and underscores.'})
     if len(pw)<8:return self.reply(400,{'error':'Use a password of at least 8 characters.'})
     email=clean_email(data.get('email'))
     if not email:return self.reply(400,{'error':'Enter an email address like name@example.com. It’s how you reset your password.'})
     if data.get('agree') is not True:return self.reply(400,{'error':AGREE_ERROR})
     if c.execute('SELECT 1 FROM users WHERE username=?',(handle,)).fetchone():return self.reply(409,{'error':'That username is taken. Try another.'})
     if c.execute('SELECT 1 FROM users WHERE email=?',(email,)).fetchone():return self.reply(409,{'error':'That email already has an account. Sign in, or reset your password.'})
     salt=secrets.token_hex(16);uid=secrets.token_hex(16);digest=password_digest(pw,salt);c.execute('INSERT INTO users(id,name,username,password,salt,created,email,terms_accepted) VALUES(?,?,?,?,?,?,?,?)',(uid,name,handle,digest,salt,time.time(),email,time.time()))
     email_link(c,uid,email,'verify',self.headers.get('Host',''))
    if p=='/api/login':
     typed=str(data.get('username',data.get('name',''))).strip();pw=str(data.get('password',''))
     r=c.execute('SELECT * FROM users WHERE email=?',(typed.lower(),)).fetchone() if '@' in typed.strip('@') else c.execute('SELECT * FROM users WHERE username=?',(clean_username(typed),)).fetchone()
     if not r:  # accounts from before usernames can still sign in with their display name
      same=c.execute('SELECT * FROM users WHERE lower(name)=lower(?) LIMIT 2',(typed,)).fetchall()
      r=same[0] if len(same)==1 else None
     if not r or not r['password'] or not password_matches(pw,r['password'],r['salt']):return self.reply(401,{'error':'Username or password is incorrect.'})
     if r['banned']:return self.reply(403,{'error':'This account has been suspended for breaking the community guidelines.'})
     if gate_on() and not gate_admits({'username':r['username']}):return self.reply(403,{'error':'Souvenue isn’t open yet. Leave your email above and we’ll tell you when it launches.'})
     uid=r['id']
    if p=='/api/forgot-password':
     # Same answer whether or not the address has an account, so the form can't be used to look people up.
     email=clean_email(data.get('email'))
     if not email:return self.reply(400,{'error':'Enter the email address on your account.'})
     r=c.execute('SELECT id FROM users WHERE email=? AND banned=0',(email,)).fetchone()
     if r:email_link(c,r['id'],email,'reset',self.headers.get('Host',''))
     return self.reply(200,{'ok':True})
    if p=='/api/reset-password':
     pw=str(data.get('password',''))
     if len(pw)<8:return self.reply(400,{'error':'Use a password of at least 8 characters.'})
     r=use_email_token(c,data.get('token',''),'reset')
     if not r:return self.reply(400,{'error':'This reset link has expired or was already used. Ask for a new one.'})
     salt=secrets.token_hex(16);c.execute('UPDATE users SET password=?,salt=? WHERE id=?',(password_digest(pw,salt),salt,r['id']))
     c.execute('DELETE FROM sessions WHERE user=?',(r['id'],))   # sign out everywhere else
     if gate_on() and not gate_admits({'username':r['username']}):c.commit();return self.reply(200,{'ok':True,'signed_in':False})
     uid=r['id']
    if p=='/api/verify-email':
     if not use_email_token(c,data.get('token',''),'verify'):return self.reply(400,{'error':'This link has expired or was already used. Send a new one from Settings.'})
     return self.reply(200,{'ok':True})
    if p=='/api/google':
     g=google_identity(data.get('credential'))
     if not g:return self.reply(400 if google_client_id() else 503,{'error':'Google sign-in didn’t work. Try again, or use your username and password.'})
     r=c.execute('SELECT * FROM users WHERE google_sub=?',(g['sub'],)).fetchone()
     if u:  # signed in already: connect Google to this account
      if r and r['id']!=u['id']:return self.reply(409,{'error':'That Google account is connected to a different Souvenue account.'})
      c.execute('UPDATE users SET google_sub=? WHERE id=?',(g['sub'],u['id']))
      mine=c.execute('SELECT email,email_verified FROM users WHERE id=?',(u['id'],)).fetchone()
      if not mine['email'] and g['email'] and not c.execute('SELECT 1 FROM users WHERE email=?',(g['email'],)).fetchone():c.execute('UPDATE users SET email=?,email_verified=1 WHERE id=?',(g['email'],u['id']))
      elif mine['email']==g['email']:c.execute('UPDATE users SET email_verified=1 WHERE id=?',(u['id'],))
      return self.reply(200,{'ok':True,'connected':True})
     if not r and g['email']:
      same=c.execute('SELECT * FROM users WHERE email=?',(g['email'],)).fetchone()
      if same and same['email_verified']:  # their confirmed Souvenue account: link it
       c.execute('UPDATE users SET google_sub=? WHERE id=?',(g['sub'],same['id']));r=c.execute('SELECT * FROM users WHERE id=?',(same['id'],)).fetchone()
      elif same:  # an unconfirmed claim on this address; Google just proved who owns it
       c.execute('UPDATE users SET email=NULL WHERE id=?',(same['id'],));c.execute("DELETE FROM email_tokens WHERE user=?",(same['id'],))
     if r and r['banned']:return self.reply(403,{'error':'This account has been suspended for breaking the community guidelines.'})
     if gate_on() and not (r and gate_admits({'username':r['username']})):return self.reply(403,{'error':'Souvenue isn’t open yet. Leave your email above and we’ll tell you when it launches.'})
     if not r:
      if not g['email']:return self.reply(400,{'error':'Google didn’t share an email address. Create an account with a username instead.'})
      if data.get('agree') is not True:return self.reply(400,{'error':AGREE_ERROR,'needs_agree':True})
      name=g['name'][:40] if len(g['name'])>=2 else g['email'].split('@')[0][:40]
      if len(name)<2:name='Souvenue fan'
      uid=secrets.token_hex(16);c.execute('INSERT INTO users(id,name,username,password,salt,created,email,email_verified,google_sub,terms_accepted) VALUES(?,?,?,?,?,?,?,1,?,?)',(uid,name,unique_username(c,g['email'].split('@')[0]),None,secrets.token_hex(16),time.time(),g['email'],g['sub'],time.time()))
     else:uid=r['id']
    if p in ['/api/register','/api/login','/api/reset-password','/api/google']:
     token=secrets.token_urlsafe(32);c.execute('INSERT INTO sessions VALUES(?,?,?)',(token,uid,time.time()+86400*7));c.commit();self.send_response(200);self.send_header('Set-Cookie',f'session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=604800'+('; Secure' if hosted() else ''));self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(b'{}');return
    if p=='/api/logout':
     token=next((v.strip()[8:] for v in self.headers.get('Cookie','').split(';') if v.strip().startswith('session=')), '');c.execute('DELETE FROM sessions WHERE token=?',(token,));return self.reply(200,{})
    if p in ('/api/studio/photo-choice','/api/studio/photo-clear'):
     if hosted():return self.reply(403,{'error':'The photo picker only runs locally.'})
     slug=str(data.get('slug',''))
     if not any(a['artist_slug']==slug for a in artist_records(c)):return self.reply(404,{'error':'Artist not found.'})
     if p=='/api/studio/photo-clear':
      choices=photo_choices();choices.pop(slug,None);PHOTO_CHOICES.write_text(json.dumps(choices,indent=1,ensure_ascii=False)+'\n',encoding='utf-8');return self.reply(200,{'ok':True})
     try:return self.reply(200,save_photo_choice(slug,data.get('choice') or {}))
     except Exception as error:return self.reply(400,{'error':str(error) if isinstance(error,ValueError) else 'Could not save that photo. Try another.'})
    if p=='/api/photo-shows':
     nights=clean_photo_nights(data.get('nights'))
     if nights is None:return self.reply(400,{'error':'Choose up to 100 nights of photos with valid dates.'})
     return self.reply(200,{'nights':photo_show_matches(c,nights,u['id'] if u else '')})
    if not u:return self.reply(401,{'error':'Sign in to continue.'})
    if p=='/api/uploads':
     store=media_store();mime=data.get('type');size=data.get('size')
     if not store:return self.reply(503,{'error':'Photo uploads are not set up yet.'})
     if mime not in MEDIA_TYPES:return self.reply(400,{'error':'Choose a JPEG, PNG or WebP photo, or an MP4 video.'})
     if isinstance(size,bool) or not isinstance(size,int) or not 0<size<=media_max_bytes(mime):return self.reply(413,{'error':f"Choose a {'video' if mime=='video/mp4' else 'photo'} under {media_max_bytes(mime)//1_000_000} MB."})
     if c.execute('SELECT COUNT(*) AS n FROM media WHERE owner=? AND created>?',(u['id'],time.time()-3600)).fetchone()['n']>=MEDIA_UPLOADS_PER_HOUR:return self.reply(429,{'error':'That is a lot of uploads. Try again in an hour.'})
     mid=secrets.token_hex(16);key=f"media/{u['id']}/{mid}.{MEDIA_TYPES[mime]}"
     c.execute('INSERT INTO media(id,owner,store,key,mime,bytes,status,created) VALUES(?,?,?,?,?,?,?,?)',(mid,u['id'],store,key,mime,0,'pending',time.time()))
     upload={'url':r2_presign('PUT',key,600),'method':'PUT'} if store=='r2' else {'url':f'/api/uploads/{mid}/file','method':'POST'}
     return self.reply(200,{'id':mid,'upload':{**upload,'headers':{'Content-Type':mime}}})
    if re.fullmatch(r'/api/uploads/[0-9a-f]{32}/complete',p):
     # Check what actually arrived: size, real image type, and no GPS/EXIF metadata.
     row=c.execute("SELECT * FROM media WHERE id=? AND owner=? AND status='pending'",(p.split('/')[3],u['id'])).fetchone()
     if not row:return self.reply(404,{'error':'That upload was not found. Try again.'})
     if row['mime']=='video/mp4':
      # A video needs its cover image (uploaded first as a photo) and passes check_video.
      poster=media_ref_id(data.get('poster'))
      if not poster or not c.execute("SELECT 1 FROM media WHERE id=? AND owner=? AND status='ready' AND mime IN ('image/jpeg','image/png','image/webp')",(poster,u['id'])).fetchone():return self.reply(400,{'error':'Add a cover image for the video.'})
      try:error,seconds=check_video(row['store'],row['key'])
      except Exception:return self.reply(502,{'error':'Could not reach video storage. Try again.'})
      if error:
       media_delete(row['store'],row['key']);c.execute("UPDATE media SET status='rejected' WHERE id=?",(row['id'],))
       return self.reply(400,{'error':error})
      c.execute("UPDATE media SET status='ready',bytes=?,poster=? WHERE id=?",(media_size(row['store'],row['key']),poster,row['id']))
      return self.reply(200,{'id':row['id'],'ref':'media:'+row['id'],'seconds':round(seconds,1)})
     try:raw=media_read(row['store'],row['key'])
     except Exception:return self.reply(502,{'error':'Could not reach photo storage. Try again.'})
     if not raw:return self.reply(400,{'error':'The photo did not finish uploading. Try again.'})
     mime=image_mime(raw)
     if len(raw)>MAX_MEDIA_PHOTO_BYTES or mime not in MEDIA_TYPES:
      media_delete(row['store'],row['key']);c.execute("UPDATE media SET status='rejected' WHERE id=?",(row['id'],))
      return self.reply(400 if mime not in MEDIA_TYPES else 413,{'error':'That file is not a JPEG, PNG, or WebP photo.' if mime not in MEDIA_TYPES else f'Choose a photo under {MAX_MEDIA_PHOTO_BYTES//1_000_000} MB.'})
     clean=strip_image_bytes(raw)
     if clean!=raw:
      try:media_write(row['store'],row['key'],clean,mime)
      except Exception:return self.reply(502,{'error':'Could not reach photo storage. Try again.'})
     c.execute("UPDATE media SET status='ready',mime=?,bytes=? WHERE id=?",(mime,len(clean),row['id']))
     return self.reply(200,{'id':row['id'],'ref':'media:'+row['id']})
    if p=='/api/concert-log':
     event_id=data.get('event_id','');event=None
     if event_id:
      event=next((e for e in event_records(c) if e['id']==event_id),None)
      if not event:event=next((e for a in historical_catalog()['artists'].values() for e in a['events'] if e['id']==event_id),None)
      if not event:return self.reply(404,{'error':'Show not found.'})
     artist=str(event['artist'] if event else data.get('artist','')).strip();venue=str(event['venue'] if event else data.get('venue','')).strip();city=str(event['city'] if event else data.get('city','')).strip();day=str((event.get('start_date') or '') if event else data.get('date',''))
     if not all(1<=len(x)<=160 for x in (artist,venue,city)):return self.reply(400,{'error':'Enter an artist, venue, and city (up to 160 characters each).'})
     try:parsed=datetime.strptime(day,'%Y-%m-%d').date()
     except ValueError:return self.reply(400,{'error':'Choose a valid concert date.'})
     if parsed>datetime.now(ZoneInfo('America/New_York')).date():return self.reply(400,{'error':'Only shows on or before today can be logged.'})
     identity=concert_identity(artist,venue,city,day)
     artists_seen=data.get('artists_seen')
     if artists_seen is not None and (not isinstance(artists_seen,list) or len(artists_seen)>30):return self.reply(400,{'error':'Choose up to 30 performers for this show.'})
     normalized=[];seen_keys=set()
     for person in (artists_seen if artists_seen is not None else [{'artist':artist,'artist_slug':event.get('artist_slug','') if event else ''}]):
      if isinstance(person,str):person={'artist':person,'artist_slug':''}
      if not isinstance(person,dict):continue
      name=str(person.get('artist','')).strip()[:160];slug=str(person.get('artist_slug','')).strip()[:160]
      key=slug or artist_identity(name)
      if not name or not key or key in seen_keys:continue
      seen_keys.add(key);normalized.append({'artist':name,'artist_slug':slug})
     # Optional star rating: 0.5-5 in half-star steps; null/0 clears it; omitted keeps the saved one.
     has_rating='rating' in data;rating=data.get('rating')
     if rating in (None,0):rating=None
     elif isinstance(rating,bool) or not isinstance(rating,(int,float)) or not 0.5<=rating<=5 or rating*2!=int(rating*2):return self.reply(400,{'error':'Rate the show from half a star to 5 stars.'})
     else:rating=float(rating)
     # Optional blurb, tagged friends (accepted friends only) and photos; omitted keeps what was saved.
     blurb=data.get('blurb')
     if blurb is not None and (not isinstance(blurb,str) or len(blurb.strip())>2000):return self.reply(400,{'error':'Keep your note under 2,000 characters.'})
     friends=data.get('friends')
     if friends is not None:
      if not isinstance(friends,list) or len(friends)>30 or any(not isinstance(f,str) for f in friends):return self.reply(400,{'error':'Tag up to 30 friends.'})
      friends=list(dict.fromkeys(friends))
      for fid in friends:
       low,high=sorted([u['id'],fid])
       if not c.execute("SELECT 1 FROM friendships WHERE low=? AND high=? AND status='accepted'",(low,high)).fetchone():return self.reply(400,{'error':'You can only tag your friends.'})
     photos=data.get('photos') or []
     if isinstance(photos,list) and len(photos)<=10 and media_items_error(c,u,photos):return self.reply(400,{'error':media_items_error(c,u,photos)})
     if not isinstance(photos,list) or len(photos)>10 or any(not media_kind(c,u,image) for image in photos):return self.reply(400,{'error':'Choose up to 10 JPEG, PNG, or WebP photos.'})
     if any(photo_too_large(image) for image in photos):return self.reply(413,{'error':'A photo exceeds the deployment upload limit.'})
     if sum(photo_bytes(image) for image in photos)>MAX_POST_PHOTO_BYTES:return self.reply(413,{'error':'The photos exceed the deployment total upload limit.'})
     backdrop=data.get('backdrop')
     if backdrop is not None and not valid_backdrop(backdrop):return self.reply(400,{'error':'Choose one of the backgrounds.'})
     log=c.execute('SELECT id,rating,blurb,friends,photo_post FROM concert_logs WHERE user=? AND identity=?',(u['id'],identity)).fetchone()
     log_id=log['id'] if log else secrets.token_hex(16)
     if not has_rating:rating=log['rating'] if log else None
     blurb=blurb.strip() if blurb is not None else (log['blurb'] if log else '')
     friends_json=json.dumps(friends) if friends is not None else (log['friends'] if log else '[]')
     photo_post=log['photo_post'] if log else ''
     existing=c.execute('SELECT extra_photos FROM feed_posts WHERE id=? AND user=?',(photo_post,u['id'])).fetchone() if photo_post else None
     if photos:
      photos=[strip_photo_metadata(image) for image in photos];attach_media(c,photos)
      if existing:
       # Adding photos later appends them to the show's existing photo post (10 at most).
       extra=json.loads(existing['extra_photos'] or '[]')
       if 1+len(extra)+len(photos)>10:return self.reply(400,{'error':f'A show can have 10 photos. You can add {max(0,9-len(extra))} more.'})
       c.execute('UPDATE feed_posts SET extra_photos=? WHERE id=?',(json.dumps(extra+photos),photo_post))
      else:
       # Photos become a post on the user's profile, tagged to the show when it is a listed event.
       photo_post=secrets.token_hex(16)
       tagged=event_id if event_id and c.execute('SELECT 1 FROM events WHERE id=?',(event_id,)).fetchone() else None
       c.execute('INSERT INTO feed_posts(id,user,body,photo,event_id,category,created,extra_photos,featured,backdrop) VALUES(?,?,?,?,?,?,?,?,?,?)',(photo_post,u['id'],blurb,photos[0],tagged,'general',time.time(),json.dumps(photos[1:]),0,backdrop or ''))
     if existing and backdrop is not None:c.execute('UPDATE feed_posts SET backdrop=? WHERE id=?',(backdrop,photo_post))
     if existing and data.get('blurb') is not None:c.execute('UPDATE feed_posts SET body=? WHERE id=?',(blurb,photo_post))  # the photo post's caption follows the blurb
     if not log:c.execute('INSERT INTO concert_logs(id,user,identity,event_id,artist,venue,city,date,created,artists_seen,rating,blurb,friends,photo_post) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(log_id,u['id'],identity,event_id,artist,venue,city,day,time.time(),json.dumps(normalized),rating,blurb,friends_json,photo_post))
     else:c.execute('UPDATE concert_logs SET artists_seen=?,rating=?,blurb=?,friends=?,photo_post=? WHERE id=? AND user=?',(json.dumps(normalized),rating,blurb,friends_json,photo_post,log_id,u['id']))
     return self.reply(200,{'ok':True,'artists_seen':normalized,'rating':rating,'blurb':blurb,'photo_post':photo_post})
    if p=='/api/concert-log-delete':
     c.execute('DELETE FROM concert_logs WHERE id=? AND user=?',(str(data.get('id','')),u['id']))
     return self.reply(200,{'ok':True})
    if p in ('/api/checkin','/api/checkin-gps'):
     event_id=data.get('event')
     if not isinstance(event_id,str):return self.reply(400,{'error':'Choose a show.'})
     event=next((e for e in event_records(c) if e['id']==event_id),None)
     if not event:return self.reply(404,{'error':'Unknown event.'})
     method='gps' if p=='/api/checkin-gps' else 'demo'
     if method=='demo' and not demo_checkins_enabled():return self.reply(403,{'error':'Simulated check-ins are disabled. Use location check-in at the venue.'})
     if method=='gps':
      error=validate_gps(event,data)
      if error:return self.reply(403,{'error':error})
     result=c.execute('INSERT OR IGNORE INTO attendance(user,event,created,method) VALUES(?,?,?,?)',(u['id'],event_id,time.time(),method))
     return self.reply(200,{'ok':True,'method':method,'points_awarded':ATTENDANCE_POINTS if result.rowcount else 0,'total_points':c.execute('SELECT COUNT(*) FROM attendance WHERE user=?',(u['id'],)).fetchone()[0]*ATTENDANCE_POINTS})
    if p in ('/api/thread-delete','/api/thread-reply-delete'):
     target=data.get('id')
     if not isinstance(target,str):return self.reply(400,{'error':'Choose an item to delete.'})
     table='threads' if p=='/api/thread-delete' else 'thread_replies'
     record=c.execute('SELECT * FROM '+table+' WHERE id=?',(target,)).fetchone()
     if not record:return self.reply(404,{'error':'This item was already deleted or could not be found.'})
     if record['user']!=u['id']:return self.reply(403,{'error':'You can only delete your own threads and comments.'})
     if table=='threads':c.execute('DELETE FROM thread_replies WHERE thread=?',(target,))
     c.execute('DELETE FROM '+table+' WHERE id=?',(target,));return self.reply(200,{'ok':True})
    if p=='/api/thread-create':
     scope=str(data.get('scope',''));title=str(data.get('title','')).strip();body=str(data.get('body','')).strip()
     if not self.allowed(c,u,scope):return self.reply(403,{'error':'Join or unlock this chat before starting a thread.'})
     if not 3<=len(title)<=120 or not 1<=len(body)<=5000:return self.reply(400,{'error':'Use a title of 3–120 characters and a post of 1–5,000 characters.'})
     limit=posting_limit(c,u['id'],title+' '+body)
     if limit:return self.reply(429,{'error':limit})
     tid=secrets.token_hex(16);c.execute('INSERT INTO threads(id,scope,user,title,body,created) VALUES(?,?,?,?,?,?)',(tid,scope,u['id'],title,body,time.time()));return self.reply(200,{'id':tid})
    if p=='/api/thread-reply':
     tid=data.get('thread');body=str(data.get('body','')).strip()
     if not isinstance(tid,str):return self.reply(400,{'error':'Choose a thread.'})
     thread=c.execute('SELECT scope FROM threads WHERE id=?',(tid,)).fetchone()
     if not thread:return self.reply(404,{'error':'Thread not found.'})
     if not self.allowed(c,u,thread['scope']):return self.reply(403,{'error':'Join or unlock this chat before commenting.'})
     if not 1<=len(body)<=2000:return self.reply(400,{'error':'Write a comment of 1–2,000 characters.'})
     limit=posting_limit(c,u['id'],body)
     if limit:return self.reply(429,{'error':limit})
     c.execute('INSERT INTO thread_replies(id,thread,user,body,created) VALUES(?,?,?,?,?)',(secrets.token_hex(16),tid,u['id'],body,time.time()));return self.reply(200,{'ok':True})
    if p=='/api/leaderboard-preference':
     enabled=data.get('enabled')
     if not isinstance(enabled,bool):return self.reply(400,{'error':'Choose whether to appear on leaderboards.'})
     c.execute('UPDATE users SET leaderboard_opt_in=? WHERE id=?',(int(enabled),u['id']));return self.reply(200,{'enabled':enabled})
    if p=='/api/account-email':
     if not u:return self.reply(401,{'error':'Sign in to change your email.'})
     email=clean_email(data.get('email'))
     if not email:return self.reply(400,{'error':'Enter an email address like name@example.com.'})
     me=c.execute('SELECT email,email_verified,password,salt FROM users WHERE id=?',(u['id'],)).fetchone()
     if email==me['email']:
      if me['email_verified']:return self.reply(200,{'email':email,'email_verified':True})
      sent=email_link(c,u['id'],email,'verify',self.headers.get('Host',''))
      return self.reply(429 if not sent else 200,{'error':'Too many emails sent. Try again in an hour.'} if not sent else {'email':email,'email_verified':False})
     if me['password'] and not password_matches(str(data.get('password','')),me['password'],me['salt']):return self.reply(401,{'error':'Enter your current password to change your email.'})
     if c.execute('SELECT 1 FROM users WHERE email=? AND id!=?',(email,u['id'])).fetchone():return self.reply(409,{'error':'That email is on another account.'})
     c.execute('UPDATE users SET email=?,email_verified=0 WHERE id=?',(email,u['id']))
     email_link(c,u['id'],email,'verify',self.headers.get('Host',''))
     return self.reply(200,{'email':email,'email_verified':False})
    if p=='/api/account-delete':
     me=c.execute('SELECT username,password,salt FROM users WHERE id=?',(u['id'],)).fetchone()
     if me['password']:
      if not password_matches(str(data.get('password','')),me['password'],me['salt']):return self.reply(401,{'error':'Enter your current password to delete your account.'})
     elif clean_username(data.get('confirm'))!=clean_username(me['username']):return self.reply(400,{'error':'Type your username to confirm.'})
     if gate_on() and gate_admits({'username':me['username']}):return self.reply(403,{'error':'This team account can’t be deleted while the launch gate is on.'})
     delete_account(c,u['id']);c.commit()
     self.send_response(200);self.send_header('Set-Cookie','session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0'+('; Secure' if hosted() else ''));self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(b'{"ok":true}');return
    if p=='/api/privacy':
     visibility=data.get('visibility')
     if visibility not in ('public','private'):return self.reply(400,{'error':'Choose Public or Private.'})
     c.execute('UPDATE users SET visibility=? WHERE id=?',(visibility,u['id']));return self.reply(200,{'visibility':visibility})
    if p=='/api/notifications-seen':
     c.execute('UPDATE users SET notifications_seen=? WHERE id=?',(time.time(),u['id']));return self.reply(200,{'unread':0})
    if p=='/api/friend':
     target=data.get('user');action=data.get('action')
     if not isinstance(target,str) or target==u['id'] or not c.execute('SELECT 1 FROM users WHERE id=?',(target,)).fetchone():return self.reply(400,{'error':'Choose another member.'})
     low,high=sorted([u['id'],target]);rel=c.execute('SELECT * FROM friendships WHERE low=? AND high=?',(low,high)).fetchone()
     if action=='request' and blocked_between(c,u['id'],target):return self.reply(403,{'error':'You can’t send a friend request to this member.'})
     if action=='request':
      if not rel:c.execute('INSERT INTO friendships(low,high,sender,status,created) VALUES(?,?,?,?,?)',(low,high,u['id'],'pending',time.time()))
     elif action=='accept':
      if not rel or rel['status']!='pending' or rel['sender']==u['id']:return self.reply(403,{'error':'Only the recipient can accept a request.'})
      c.execute("UPDATE friendships SET status='accepted',accepted=? WHERE low=? AND high=?",(time.time(),low,high))
     elif action in ('decline','cancel','remove'):
      if not rel:return self.reply(200,{})
      if (action=='decline' and (rel['status']!='pending' or rel['sender']==u['id'])) or (action=='cancel' and (rel['status']!='pending' or rel['sender']!=u['id'])) or (action=='remove' and rel['status']!='accepted'):return self.reply(403,{'error':'This action is not available.'})
      c.execute('DELETE FROM friendships WHERE low=? AND high=?',(low,high))
     else:return self.reply(400,{'error':'Unknown friend action.'})
     return self.reply(200,{'ok':True})
    if p=='/api/community-create':
     name=str(data.get('name','')).strip();description=str(data.get('description','')).strip()
     if not 3<=len(name)<=70 or not 5<=len(description)<=300:return self.reply(400,{'error':'Use a name of 3–70 characters and a description of 5–300 characters.'})
     category=data.get('category','general')
     if category not in ('artists','venues','tours','general'):return self.reply(400,{'error':'Choose Artists, Venues, Tours, or General.'})
     subcategory=data.get('subcategory','lounge') if category=='general' else 'lounge'
     if subcategory not in GENERAL_TOPICS:return self.reply(400,{'error':'Choose a General topic from the list.'})
     cid=secrets.token_hex(16);c.execute('INSERT INTO communities(id,name,description,topic,creator,starter,created,category,subcategory) VALUES(?,?,?,?,?,?,?,?,?)',(cid,name,description,category.title(),u['id'],0,time.time(),category,subcategory));c.execute('INSERT INTO community_members VALUES(?,?,?)',(cid,u['id'],time.time()))
     return self.reply(200,{'id':cid})
    if p in ('/api/community-join','/api/community-leave','/api/community-message'):
     cid=data.get('community')
     if not isinstance(cid,str) or not c.execute('SELECT 1 FROM communities WHERE id=?',(cid,)).fetchone():return self.reply(404,{'error':'Community not found.'})
     if p=='/api/community-join':c.execute('INSERT OR IGNORE INTO community_members VALUES(?,?,?)',(cid,u['id'],time.time()));return self.reply(200,{'ok':True})
     if p=='/api/community-leave':c.execute('DELETE FROM community_members WHERE community=? AND user=?',(cid,u['id']));return self.reply(200,{'ok':True})
     if not c.execute('SELECT 1 FROM community_members WHERE community=? AND user=?',(cid,u['id'])).fetchone():return self.reply(403,{'error':'Join the community before posting.'})
     body=str(data.get('body','')).strip()
     if not 1<=len(body)<=2000:return self.reply(400,{'error':'Write 1–2,000 characters.'})
     limit=posting_limit(c,u['id'],body)
     if limit:return self.reply(429,{'error':limit})
     c.execute('INSERT INTO community_messages(id,community,user,body,created) VALUES(?,?,?,?,?)',(secrets.token_hex(16),cid,u['id'],body,time.time()));return self.reply(200,{'ok':True})
    if p=='/api/feed-post':
     body=str(data.get('body','')).strip();photo=str(data.get('photo',''));event=data.get('event_id') or None;category=data.get('category','general')
     photos=data.get('photos',[photo])
     if isinstance(photos,list) and 1<=len(photos)<=10 and media_items_error(c,u,photos):return self.reply(400,{'error':media_items_error(c,u,photos)})
     if not isinstance(photos,list) or not 1<=len(photos)<=10 or any(not media_kind(c,u,image) for image in photos):return self.reply(400,{'error':'Choose 1–10 JPEG, PNG, or WebP photos.'})
     if any(photo_too_large(image) for image in photos):return self.reply(413,{'error':'A photo exceeds the deployment upload limit.'})
     if sum(photo_bytes(image) for image in photos)>MAX_POST_PHOTO_BYTES:return self.reply(413,{'error':'The photos exceed the deployment total upload limit.'})
     photos=[strip_photo_metadata(image) for image in photos];photo=photos[0]
     if len(body)>2000:return self.reply(400,{'error':'Keep your caption under 2,000 characters.'})
     if event is not None and not isinstance(event,str):return self.reply(400,{'error':'Choose a valid show.'})
     if event and not c.execute('SELECT 1 FROM events WHERE id=?',(event,)).fetchone():return self.reply(400,{'error':'Choose a show from the event list.'})
     category='general'  # the Merch stand photo category was removed (2026-11-27)
     postid=secrets.token_hex(16);featured=1 if data.get('featured') is True else 0
     backdrop=data.get('backdrop') or ''
     if not valid_backdrop(backdrop):return self.reply(400,{'error':'Choose one of the backgrounds.'})
     limit=posting_limit(c,u['id'],body)
     if limit:return self.reply(429,{'error':limit})
     attach_media(c,photos)
     c.execute('INSERT INTO feed_posts(id,user,body,photo,event_id,category,created,extra_photos,featured,backdrop) VALUES(?,?,?,?,?,?,?,?,?,?)',(postid,u['id'],body,photo,event,category,time.time(),json.dumps(photos[1:]),featured,backdrop))
     return self.reply(200,{'id':postid})
    if p=='/api/feed-post-feature':
     pid=data.get('id');on=data.get('featured')
     if not isinstance(pid,str) or not isinstance(on,bool):return self.reply(400,{'error':'Choose a photo post.'})
     if not c.execute('SELECT 1 FROM feed_posts WHERE id=? AND user=?',(pid,u['id'])).fetchone():return self.reply(404,{'error':'Only the person who posted this photo can change that.'})
     c.execute('UPDATE feed_posts SET featured=? WHERE id=? AND user=?',(1 if on else 0,pid,u['id']))
     return self.reply(200,{'ok':True,'featured':on})
    if p=='/api/post':
     scope=str(data.get('scope',''));body=str(data.get('body','')).strip();photo=str(data.get('photo',''))
     if photo_too_large(photo):return self.reply(413,{'error':'A photo exceeds the deployment upload limit.'})
     if not self.allowed(c,u,scope):return self.reply(403,{'error':'This discussion is locked.'})
     if not body or len(body)>2000:return self.reply(400,{'error':'Write 1–2,000 characters.'})
     if photo and not photo_ok(c,u,photo):return self.reply(400,{'error':'Use a JPEG, PNG or WebP photo.'})
     category='general'  # the Merch stand photo category was removed (2026-11-27)
     tags=data.get('tags',[])
     if not isinstance(tags,list) or len(tags)>len(POST_TAGS) or any(not isinstance(tag,str) or tag not in POST_TAGS for tag in tags):return self.reply(400,{'error':'Choose tags from the available show topics.'})
     if tags and not scope.startswith(('show:','chat:')):return self.reply(400,{'error':'Tags belong to show-night discussions.'})
     tags=list(dict.fromkeys(tags))
     limit=posting_limit(c,u['id'],body)
     if limit:return self.reply(429,{'error':limit})
     attach_media(c,[photo])
     c.execute('INSERT INTO posts(id,user,scope,body,photo,created,category,tags) VALUES(?,?,?,?,?,?,?,?)',(secrets.token_hex(16),u['id'],scope,body,strip_photo_metadata(photo),time.time(),category,json.dumps(tags)));return self.reply(200,{'ok':True})
    if p=='/api/report':
     kind=data.get('target_type');target=data.get('target_id');reason=data.get('reason');note=str(data.get('note') or '').strip()
     if kind not in REPORT_TARGETS or not isinstance(target,str):return self.reply(400,{'error':'Choose something to report.'})
     if reason not in REPORT_REASONS:return self.reply(400,{'error':'Choose a reason for the report.'})
     if len(note)>500:return self.reply(400,{'error':'Keep the note under 500 characters.'})
     table,_=REPORT_TARGETS[kind]
     row=c.execute(f"SELECT {'id' if kind=='user' else 'user'} AS owner FROM {table} WHERE id=?",(target,)).fetchone()
     if not row:return self.reply(404,{'error':'That item was already removed.'})
     if row['owner']==u['id']:return self.reply(400,{'error':'You can’t report yourself.'})
     if c.execute('SELECT COUNT(*) FROM reports WHERE reporter=? AND created>?',(u['id'],time.time()-3600)).fetchone()[0]>=20:return self.reply(429,{'error':'You’ve sent a lot of reports this hour. Try again later.'})
     c.execute('INSERT OR IGNORE INTO reports(id,reporter,target_type,target_id,target_user,reason,note,created,status) VALUES(?,?,?,?,?,?,?,?,?)',(secrets.token_hex(16),u['id'],kind,target,row['owner'],reason,note,time.time(),'open'))
     return self.reply(200,{'ok':True})
    if p=='/api/block':
     target=data.get('user');on=data.get('blocked')
     if not isinstance(target,str) or not isinstance(on,bool) or target==u['id'] or not c.execute('SELECT 1 FROM users WHERE id=?',(target,)).fetchone():return self.reply(400,{'error':'Choose another member.'})
     if on:
      c.execute('INSERT OR IGNORE INTO blocks(blocker,blocked,created) VALUES(?,?,?)',(u['id'],target,time.time()))
      low,high=sorted([u['id'],target]);c.execute('DELETE FROM friendships WHERE low=? AND high=?',(low,high))   # blocking also ends a friendship or request
     else:c.execute('DELETE FROM blocks WHERE blocker=? AND blocked=?',(u['id'],target))
     return self.reply(200,{'ok':True,'blocked':on})
    if p=='/api/admin/action':
     if not u.get('is_admin'):return self.reply(403,{'error':'Only moderators can do that.'})
     action=data.get('action');kind=data.get('target_type');target=data.get('target_id');reason=str(data.get('reason') or '').strip()[:300]
     if kind not in REPORT_TARGETS or not isinstance(target,str):return self.reply(400,{'error':'Choose something to moderate.'})
     table,_=REPORT_TARGETS[kind]
     row=c.execute(f"SELECT {'id' if kind=='user' else 'user'} AS owner FROM {table} WHERE id=?",(target,)).fetchone()
     if not row:return self.reply(404,{'error':'That item no longer exists.'})
     if action in ('hide','unhide'):
      if kind=='user':return self.reply(400,{'error':'Ban an account instead of hiding it.'})
      c.execute(f'UPDATE {table} SET hidden=? WHERE id=?',(1 if action=='hide' else 0,target))
     elif action in ('ban','unban'):
      if row['owner']==u['id']:return self.reply(400,{'error':'You can’t ban your own account.'})
      c.execute('UPDATE users SET banned=? WHERE id=?',(1 if action=='ban' else 0,row['owner']))
      if action=='ban':c.execute('DELETE FROM sessions WHERE user=?',(row['owner'],))
     elif action!='dismiss':return self.reply(400,{'error':'Unknown moderation action.'})
     if action in ('hide','ban','dismiss'):
      c.execute("UPDATE reports SET status=?,resolved_by=?,resolved_at=? WHERE target_type=? AND target_id=? AND status='open'",('dismissed' if action=='dismiss' else 'resolved',u['id'],time.time(),kind,target))
     c.execute('INSERT INTO mod_actions(id,moderator,action,target_type,target_id,reason,created) VALUES(?,?,?,?,?,?,?)',(secrets.token_hex(16),u['id'],action,kind,target,reason,time.time()))
     return self.reply(200,{'ok':True})
    if p=='/api/event':
     if hosted():return self.reply(403,{'error':'The local event editor is disabled on hosted deployments.'})
     # Local founder tool only; production requires a separate administrator role.
     record=c.execute('SELECT metadata FROM events WHERE id=?',(data.get('id'),)).fetchone()
     if record and json.loads(record[0]).get('source')=='Ticketmaster':return self.reply(403,{'error':'Imported events are updated from their source, not the demo editor.'})
     vals=[str(data.get(k,'')).strip() for k in ['artist','venue','city','date','image']]
     if any(not v or len(v)>160 for v in vals[:4]):return self.reply(400,{'error':'Complete every field (maximum 160 characters each).'})
     if photo_too_large(vals[4]):return self.reply(413,{'error':'Choose an image up to 25 MB.'})
     if vals[4] not in ('forest','violet','amber') and not vals[4].startswith(('data:image/jpeg;base64,','data:image/png;base64,','data:image/webp;base64,')):return self.reply(400,{'error':'Choose a poster style.'})
     c.execute('UPDATE events SET artist=?,venue=?,city=?,date=?,image=? WHERE id=?',(*vals,data.get('id')));return self.reply(200,{'ok':True})
    return self.reply(404,{'error':'Not found'})
  except (ValueError,TypeError):return self.reply(400,{'error':'Invalid request.'})
if __name__=='__main__':
 initialize();port=int(os.environ.get('PORT',4173));print(f'Souvenue is ready at http://127.0.0.1:{port}',flush=True);ThreadingHTTPServer((os.environ.get('HOST','127.0.0.1'),port),Handler).serve_forever()
