"""Set a new password for one account, typed at a hidden prompt (there's no reset flow in the app yet).

Local database:   python3 scripts/set_password.py sof
Live site:        DATABASE_URL='<the Postgres URL from Vercel>' python3 scripts/set_password.py sof

Signs that account out everywhere, so the new password is needed on every device.
"""
import getpass
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server

if len(sys.argv) != 2:
    raise SystemExit('Usage: python3 scripts/set_password.py <username>')
username = server.clean_username(sys.argv[1])
where = 'the live Postgres database' if os.environ.get('DATABASE_URL') else f'the local database ({server.DB.name})'

with server.db() as c:
    user = c.execute('SELECT id, name FROM users WHERE username=?', (username,)).fetchone()
    if not user:
        raise SystemExit(f'No account with the username @{username} in {where}.')
    print(f'Setting a new password for @{username} ({user["name"]}) in {where}.')
    password = getpass.getpass('New password (at least 8 characters): ')
    if len(password) < 8:
        raise SystemExit('Use a password of at least 8 characters. Nothing was changed.')
    if getpass.getpass('Type it again: ') != password:
        raise SystemExit('The two passwords didn’t match. Nothing was changed.')
    salt = secrets.token_hex(16)
    c.execute('UPDATE users SET password=?, salt=? WHERE id=?', (server.password_digest(password, salt), salt, user['id']))
    c.execute('DELETE FROM sessions WHERE user=?', (user['id'],))
print('Done. Sign in with the new password.')
