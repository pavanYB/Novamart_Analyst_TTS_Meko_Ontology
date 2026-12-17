"""MEKO as the planner's agent context memory.

The certified ontology says what a concept MEANS. MEKO remembers what THIS organization means when
it asks: team conventions and jargon ("big accounts" = the B2B segment), plans users confirmed for
recurring questions, corrections, and questions the ontology could not answer (gaps). Memories are
recalled before the LLM maps a question to ontology concepts; they never reach the SQL directly.
The compiler still builds every query from certified definitions, so a memory cannot change what
a measure means.

Every record this app writes starts with a header line so it can be told apart from anything else
in the datapack:

    NOVAMART_SQL | kind=<convention|confirmed_plan|correction|gap> | at=<iso time>
    <body>
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import re
from contextlib import asynccontextmanager

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

HEADER_RE = re.compile(r"^NOVAMART_SQL \| kind=(\w+) \| at=(\S+)\n", re.S)
PLANNING_KINDS = ("convention", "confirmed_plan", "correction")


class MekoError(RuntimeError):
    pass


def enabled() -> bool:
    return all(os.environ.get(k) for k in ("MEKO_API_KEY", "MEKO_MCP_URL", "MEKO_DATAPACK_ID"))


def _parse(text: str) -> dict | None:
    m = HEADER_RE.match(text or "")
    return {"kind": m.group(1), "at": m.group(2), "body": text[m.end():].strip()} if m else None


class Meko:
    def __init__(self):
        self.url = os.environ.get("MEKO_MCP_URL", "https://mcp.mekodata.ai/mcp")
        self.key = os.environ.get("MEKO_API_KEY", "")
        self.datapack_id = os.environ.get("MEKO_DATAPACK_ID", "")
        self.agent_id = os.environ.get("MEKO_AGENT_ID", "novamart-sql-planner")
        self._conversation_id: str | None = None
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _session(self):
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {self.key}"})
        async with http, streamable_http_client(self.url, http_client=http) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            yield s

    async def _call(self, s: ClientSession, tool: str, **args):
        res = await s.call_tool(tool, args)
        text = "\n".join(getattr(c, "text", "") for c in res.content)
        if res.is_error:
            raise MekoError(f"MEKO {tool} failed: {text[:300]}")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text}
        if isinstance(data, dict) and isinstance(data.get("error"), str):
            raise MekoError(f"MEKO {tool} failed: {data['error']}")
        return data

    async def _conv(self, s: ClientSession) -> str:
        """One MEKO conversation per server process: it only nests the traces of our calls."""
        async with self._lock:
            if not self._conversation_id:
                c = await self._call(s, "conversation_create", title="NovaMart text-to-SQL planner",
                                     agent_id=self.agent_id)
                self._conversation_id = c["id"]
            return self._conversation_id

    def _base(self, conv: str) -> dict:
        return {"conversation_id": conv, "agent_id": self.agent_id, "datapack_id": self.datapack_id}

    # ------------------------------------------------------------------ read
    async def recall(self, question: str, limit: int = 8) -> list[dict]:
        """Memories that can help map this question to ontology concepts (gaps excluded)."""
        async with self._session() as s:
            conv = await self._conv(s)
            res = await self._call(s, "memory_search", query=question, limit=limit, **self._base(conv))
        out = []
        for r in res.get("results", []) if isinstance(res, dict) else []:
            rec = _parse(r.get("memory") or r.get("data") or "")
            if rec and rec["kind"] in PLANNING_KINDS:
                out.append({**rec, "id": r.get("id"), "score": round(float(r.get("score") or 0), 3)})
        return out

    async def list_all(self) -> list[dict]:
        async with self._session() as s:
            conv = await self._conv(s)
            out, page = [], 1
            while True:
                res = await self._call(s, "memory_get_all", page=page, **self._base(conv))
                for r in res.get("memories", []):
                    rec = _parse(r.get("memory") or r.get("data") or "")
                    if rec:
                        out.append({**rec, "id": r.get("id")})
                if page >= int(res.get("total_pages") or 1):
                    break
                page += 1
        return sorted(out, key=lambda m: m["at"], reverse=True)

    # ------------------------------------------------------------------ write
    async def remember(self, kind: str, body: str, metadata: dict | None = None) -> str | None:
        at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        text = f"NOVAMART_SQL | kind={kind} | at={at}\n{body.strip()}"
        async with self._session() as s:
            conv = await self._conv(s)
            res = await self._call(s, "memory_add", text=text, metadata=json.dumps({"kind": kind, **(metadata or {})}),
                                   **self._base(conv))
        rows = res.get("results", []) if isinstance(res, dict) else []
        return rows[0].get("id") if rows else None

    async def forget(self, memory_id: str) -> None:
        async with self._session() as s:
            conv = await self._conv(s)
            await self._call(s, "memory_delete_by_id", memory_id=memory_id, **self._base(conv))


def planner_context(memories: list[dict]) -> str:
    """The recalled memories as a section of the planner prompt."""
    if not memories:
        return ""
    label = {"convention": "Team convention", "confirmed_plan": "Plan a user confirmed",
             "correction": "Correction from a reviewer"}
    lines = ["REMEMBERED CONTEXT (from MEKO, this organization's agent memory). Use it to decide what "
             "the user MEANS: their jargon, conventions and earlier confirmed plans. It never changes "
             "what a certified measure, filter or dimension means; if a memory conflicts with the "
             "ontology, follow the ontology. A confirmed plan applies only if it is the same question."]
    for m in memories:
        lines.append(f"- {label.get(m['kind'], m['kind'])}: {m['body']}")
    return "\n".join(lines)
