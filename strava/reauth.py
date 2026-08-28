# reauth.py
# Run this once to get a token with the correct scopes.
# It will open your browser, you approve, then paste the redirect URL back here.
# To run: python reauth.py

import json
import sys
import time
import webbrowser
from pathlib import Path

import requests

# ── Console encoding ───────────────────────────────────────────
# Windows consoles default to cp1252, which cannot encode the box-drawing and
# status characters (─ ✓ ⚠) these scripts print — every entry point would die
# with UnicodeEncodeError on its first print(), before doing any work.
# Every entry point in this package imports this module, so fixing it here
# covers all of them. errors="replace" so an exotic console degrades instead
# of crashing.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


_HERE = Path(__file__).resolve().parent
SECRETS_FILE = _HERE.parent / "secrets.json"
TOKENS_FILE = _HERE.parent / "tokens.json"

# Add activity:read_all if you also want private activities
SCOPES = "read,activity:read_all,profile:read_all"

with open(SECRETS_FILE) as f:
    secrets = json.load(f)

client_id = secrets["client_id"]
client_secret = secrets["client_secret"]

auth_url = (
    f"https://www.strava.com/oauth/authorize"
    f"?client_id={client_id}"
    f"&redirect_uri=http://localhost"
    f"&response_type=code"
    f"&approval_prompt=force"
    f"&scope={SCOPES}"
)

print("Opening browser for Strava authorization...")
print(f"\nIf it doesn't open, visit:\n  {auth_url}\n")
webbrowser.open(auth_url)

redirected = input("Paste the full redirect URL here: ").strip()

# Pull the code out of the URL
# e.g. http://localhost/?state=&code=abc123&scope=read,activity:read
if "code=" not in redirected:
    raise ValueError("No 'code' found in that URL — did you copy the full address bar?")

code = redirected.split("code=")[1].split("&")[0]

resp = requests.post(
    "https://www.strava.com/oauth/token",
    data={
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "grant_type": "authorization_code",
    },
)
resp.raise_for_status()
data = resp.json()

tokens = {
    "access_token": data["access_token"],
    "refresh_token": data["refresh_token"],
    "expires_at": data["expires_at"],
}

with open(TOKENS_FILE, "w") as f:
    json.dump(tokens, f, indent=4)

granted = data.get("scope", "unknown")
print(f"\nSuccess! Scopes granted : {granted}")
print(f"Token expires at        : {time.ctime(data['expires_at'])}")
print(f"Saved to {TOKENS_FILE} — you can now run main.py")
