#!/usr/bin/env python3
"""ctl.py - manage shopgoodwill-mcp's single login and its OAuth grants. Runs on the host (stdlib only).

  ctl.py init            set the password and create a new TOTP secret (prints it once)
  ctl.py set-password    change the password (existing grants stay valid; add revoke-all if needed)
  ctl.py rotate-totp     new TOTP secret (re-enrol the authenticator app)
  ctl.py clients         list registered OAuth clients and their live tokens
  ctl.py revoke-all [--forget-clients]
                         revoke every access/refresh token now (every client must sign in again)
  ctl.py status          show whether login is configured

The secrets file is re-read on every sign-in, so none of these needs a container restart.
"""

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authcore  # noqa: E402

def _config_dir() -> Path:
    """MCP_BASE, else SGW_CONFIG_DIR from deploy/.env (the same file compose reads)."""
    if os.environ.get("MCP_BASE"):
        return Path(os.environ["MCP_BASE"])
    env = Path(__file__).resolve().parent.parent / "deploy" / ".env"
    if env.is_file():
        for line in env.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "SGW_CONFIG_DIR" and v.split("#")[0].strip():
                return Path(v.split("#")[0].strip())
    sys.exit("Set MCP_BASE or SGW_CONFIG_DIR in deploy/.env (the directory holding secrets/ and state/).")


BASE = _config_dir()
SECRETS = Path(os.environ.get("MCP_SECRETS_HOST", BASE / "secrets" / "auth.env"))
STORE = Path(os.environ.get("MCP_STORE_HOST", BASE / "state" / "auth.db"))


def ask_password() -> str:
    while True:
        a = getpass.getpass("New password (min 14 chars): ")
        if len(a) < 14:
            print("Too short.")
            continue
        if a != getpass.getpass("Repeat: "):
            print("Did not match.")
            continue
        return a


def show_totp(secret: str) -> None:
    uri = authcore.otpauth_uri(secret)
    print("\nAdd this to your authenticator app (shown once, also stored in the secrets file):")
    print(f"  secret: {secret}")
    print(f"  uri:    {uri}")
    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-t", "ANSIUTF8", uri], check=False)
    print("Save both the password and the TOTP secret in your password manager.\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["init", "set-password", "rotate-totp", "clients", "revoke-all", "status"])
    ap.add_argument("--forget-clients", action="store_true")
    a = ap.parse_args()
    s = authcore.read_secrets(SECRETS)

    if a.cmd == "init":
        if s.get("MCP_PASSWORD_HASH") and input("Login already configured. Replace both? [y/N] ").lower() != "y":
            return 1
        s["MCP_PASSWORD_HASH"] = authcore.hash_password(ask_password())
        s["MCP_TOTP_SECRET"] = authcore.new_totp_secret()
        authcore.write_secrets(SECRETS, s)
        show_totp(s["MCP_TOTP_SECRET"])
        code = input("Enter the 6-digit code from the app to confirm: ")
        print("TOTP OK." if authcore.verify_totp(s["MCP_TOTP_SECRET"], code) else
              "Code did NOT match - check the phone's clock, or run rotate-totp.")
    elif a.cmd == "set-password":
        s["MCP_PASSWORD_HASH"] = authcore.hash_password(ask_password())
        authcore.write_secrets(SECRETS, s)
        print("Password changed.")
    elif a.cmd == "rotate-totp":
        s["MCP_TOTP_SECRET"] = authcore.new_totp_secret()
        authcore.write_secrets(SECRETS, s)
        show_totp(s["MCP_TOTP_SECRET"])
    elif a.cmd == "clients":
        print(json.dumps(authcore.list_clients(authcore.open_store(STORE)), indent=2))
    elif a.cmd == "revoke-all":
        print(json.dumps(authcore.revoke_all(authcore.open_store(STORE), a.forget_clients)))
    elif a.cmd == "status":
        print(f"secrets file: {SECRETS} ({'present' if SECRETS.exists() else 'MISSING'})")
        if SECRETS.exists():
            print(f"  mode: {oct(SECRETS.stat().st_mode & 0o777)}")
        print(f"password set: {bool(s.get('MCP_PASSWORD_HASH'))}  totp set: {bool(s.get('MCP_TOTP_SECRET'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
