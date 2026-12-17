"""Small client for the NVIDIA Auto Ontology REST API (via the Next.js gateway on :3000).

Authentication: mint an API token in the Auto Ontology UI (user menu -> API Tokens)
and put it in ~/Demos/Novamart_Analyst_TTS_Meko_Ontology/.env as AUTO_ONTOLOGY_API_TOKEN.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

BASE = os.environ.get("AUTO_ONTOLOGY_URL", "http://localhost:3000").rstrip("/")


def token() -> str:
    t = os.environ.get("AUTO_ONTOLOGY_API_TOKEN", "").strip()
    if not t:
        raise SystemExit(
            "AUTO_ONTOLOGY_API_TOKEN is empty. In the Auto Ontology UI (http://localhost:3000) open "
            "the user menu -> API Tokens, mint a token, and paste it into ~/Demos/Novamart_Analyst_TTS_Meko_Ontology/.env")
    return t


def client(timeout: float = 60) -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=timeout, headers={"x-api-key": token()})


def unwrap(resp: httpx.Response):
    resp.raise_for_status()
    body = resp.json()
    return body["data"] if isinstance(body, dict) and "data" in body else body


def ask(question: str, timeout: float = 900, on_event=None) -> dict:
    """Ask Auto Ontology's ontology-grounded agent. Returns the final `answer` dict
    (response, sql_code, sql_response_from_db, thoughts)."""
    final, err = None, None
    with client(timeout).stream("POST", "/api/chat/completions", json={"question": question}) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            ev = json.loads(payload)
            if on_event:
                on_event(ev)
            if ev.get("type") == "result":
                final = ev["answer"]
            elif ev.get("type") == "error":
                err = ev.get("message")
    if final is None:
        raise RuntimeError(err or "no result from Auto Ontology")
    return final
