# auth.py

import json
import time
from pathlib import Path

import requests

# Credentials live at the repo root, not in whatever CWD you run from.
_HERE = Path(__file__).resolve().parent
SECRETS_FILE = _HERE.parent / "secrets.json"
TOKENS_FILE = _HERE.parent / "tokens.json"


def _load_secrets() -> dict:
    with open(SECRETS_FILE) as f:
        return json.load(f)


def _load_tokens() -> dict:
    with open(TOKENS_FILE) as f:
        return json.load(f)


def _save_tokens(data: dict) -> None:
    with open(TOKENS_FILE, "w") as f:
        json.dump(data, f, indent=4)


def get_access_token() -> str:
    """Return a valid access token, refreshing and persisting if expired."""
    secrets = _load_secrets()
    tokens = _load_tokens()

    if time.time() < tokens["expires_at"] - 60:
        return tokens["access_token"]

    resp = requests.post(
        "https://www.strava.com/oauth/token",
        data={
            "client_id": secrets["client_id"],
            "client_secret": secrets["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
        },
    )
    resp.raise_for_status()
    data = resp.json()

    tokens["access_token"] = data["access_token"]
    tokens["refresh_token"] = data.get("refresh_token", tokens["refresh_token"])
    tokens["expires_at"] = data["expires_at"]
    _save_tokens(tokens)

    print(f"Token refreshed — expires at {time.ctime(data['expires_at'])}")
    return tokens["access_token"]
