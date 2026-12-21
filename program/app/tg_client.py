"""Standalone Telegram client, acct17 only. No Muse tg.py dependency.
Credentials: env TG_API_ID/TG_API_HASH/TG_PHONE or data/secrets.env (chmod 600).
Login once: python -m app.telegram_reader login
"""
import os, getpass
from pathlib import Path
BASE=Path(__file__).resolve().parent.parent
DATA=BASE/"data"; DATA.mkdir(exist_ok=True)
SECRETS=DATA/"secrets.env"; SESSION=str(DATA/"acct17")

def _load():
    vals={}
    if SECRETS.exists():
        for line in SECRETS.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k,v=line.split("=",1); vals[k.strip()]=v.strip()
    for k in ("TG_API_ID","TG_API_HASH","TG_PHONE"):
        if os.environ.get(k): vals[k]=os.environ[k]
    return vals

def _save(vals):
    SECRETS.write_text("".join(f"{k}={vals[k]}\n" for k in ("TG_API_ID","TG_API_HASH","TG_PHONE") if vals.get(k)))
    os.chmod(SECRETS,0o600)

def get_client(interactive=False):
    from telethon import TelegramClient
    vals=_load()
    if interactive:
        if not vals.get("TG_API_ID"): vals["TG_API_ID"]=input("TG_API_ID: ").strip()
        if not vals.get("TG_API_HASH"): vals["TG_API_HASH"]=getpass.getpass("TG_API_HASH: ").strip()
        if not vals.get("TG_PHONE"): vals["TG_PHONE"]=input("Phone acct17 (+20...17): ").strip()
        _save(vals)
    if not vals.get("TG_API_ID") or not vals.get("TG_API_HASH"):
        raise SystemExit("Run first: python -m app.telegram_reader login")
    return TelegramClient(SESSION,int(vals["TG_API_ID"]),vals["TG_API_HASH"],
        device_model="Samsung",system_version="Android",app_version="Telegram",lang_code="ar")

async def login():
    vals=_load(); client=get_client(interactive=True); vals=_load()
    await client.connect()
    try:
        if not await client.is_user_authorized():
            await client.send_code_request(vals["TG_PHONE"])
            code=input("Telegram code: ").strip()
            try:
                await client.sign_in(vals["TG_PHONE"],code)
            except Exception as e:
                if "password" in type(e).__name__.lower() or "SessionPasswordNeeded" in type(e).__name__:
                    await client.sign_in(password=getpass.getpass("2FA password: "))
                else: raise
        me=await client.get_me()
        print("LOGGED_IN", getattr(me,"first_name",""), "phone ends", str(getattr(me,"phone",""))[-2:])
    finally:
        await client.disconnect()
