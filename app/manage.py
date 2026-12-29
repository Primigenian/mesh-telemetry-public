"""Server-side admin tasks. Run inside the web container, e.g.:

    docker compose run --rm web python -m app.manage set-admin
    docker compose run --rm web python -m app.manage revoke-sessions
"""
import getpass
import sys

import pyotp
import qrcode

from app import crypto, db
from app.web.auth import ph


def set_admin():
    db.init()
    conn = db.connect()
    row = conn.execute("SELECT username FROM admin WHERE id=1").fetchone()
    current = row["username"] if row else "admin"
    username = input(f"Admin username [{current}]: ").strip()[:100] or current
    print("Set the admin password (min 12 characters). Nothing shows as you type.")
    while True:
        pw = getpass.getpass("New admin password: ")
        if len(pw) < 12:
            print("  too short")
            continue
        if getpass.getpass("Again: ") != pw:
            print("  didn't match")
            continue
        break
    secret = pyotp.random_base32()
    uri = pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name="Mesh Telemetry")
    print("\nScan this with your authenticator app (Google Authenticator etc.):\n")
    qr = qrcode.QRCode(border=2)
    qr.add_data(uri)
    qr.print_ascii(invert=True)
    print(f"\nOr type this key in manually: {secret}\n")
    totp = pyotp.TOTP(secret)
    for _ in range(3):
        code = input("Enter the 6-digit code the app shows now: ").strip()
        if totp.verify(code, valid_window=1):
            break
        print("  that code didn't match - try again")
    else:
        sys.exit("Not saved. Run set-admin again.")
    conn.execute("INSERT INTO admin(id,username,pw_hash,totp_enc) VALUES(1,?,?,?) "
                 "ON CONFLICT(id) DO UPDATE SET username=excluded.username, "
                 "pw_hash=excluded.pw_hash, totp_enc=excluded.totp_enc",
                 (username, ph.hash(pw), crypto.encrypt(secret)))
    conn.execute("DELETE FROM sessions WHERE kind='admin'")
    conn.execute("DELETE FROM pending_logins")
    print("Saved. Any old admin logins have been signed out.")


def revoke_sessions():
    db.init()
    conn = db.connect()
    n = conn.execute("DELETE FROM sessions").rowcount
    conn.execute("DELETE FROM pending_logins")
    print(f"Signed out {n} session(s).")


COMMANDS = {"set-admin": set_admin, "revoke-sessions": revoke_sessions}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        sys.exit("usage: python -m app.manage [" + "|".join(COMMANDS) + "]")
    COMMANDS[sys.argv[1]]()
