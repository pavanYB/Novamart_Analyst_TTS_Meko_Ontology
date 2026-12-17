"""NovaMart text-to-SQL chatbot: WITH vs WITHOUT ontology, on YugabyteDB.

Run:  .venv/bin/uvicorn app.server:app --port 8080   (from ~/Demos/Novamart_Analyst_TTS_Meko_Ontology)

Both sides use the same NVIDIA Nemotron model and the same sampling settings.
  - baseline ("without ontology"): the model sees only the raw schema (tables, columns, types, keys).
  - ontology ("with ontology"), two engines:
      * auto_ontology    -> NVIDIA Auto Ontology's own agent (REST /api/chat/completions), which
                            retrieves terms, certified SQL attributes and join paths from the ontology.
      * ontology_prompt  -> the same LLM/prompt as the baseline, plus the ontology exported from
                            Auto Ontology (ontology/ontology_snapshot.json). A controlled A/B.
      * ontology_compiled-> the same LLM only maps the question to ontology concepts (a JSON plan:
                            measure, dimensions, filters, period); the SQL is compiled from the
                            certified semantic model (ontology/semantic.py), never written by the LLM.
      * ontology_meko    -> ontology_compiled, plus MEKO agent context memory: team conventions,
                            confirmed plans and corrections are recalled before planning
                            (app/meko_memory.py). Memory guides what the user means; the ontology
                            still decides what every concept means and compiles the SQL.
Each question is asked N times per side so you can see (in)consistency, and answers are scored
against the governed answer when the question is one of the golden questions.
"""
from __future__ import annotations

import asyncio
import collections
import datetime as dt
import decimal
import json
import os
import re
import sys
import time
from pathlib import Path

import psycopg
import yaml
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import FileResponse
from openai import AsyncOpenAI
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT / "ontology"))
sys.path.insert(0, str(ROOT / "app"))
import ao_client  # noqa: E402
import meko_memory  # noqa: E402
from semantic import PLAN_FORMAT, PlanError, SemanticModel, extract_plan  # noqa: E402

YB_DSN = os.environ["YB_DSN"]
MODEL = os.environ.get("LLM_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b")
TEMPERATURE = float(os.environ.get("LLM_TEMPERATURE", "0.7"))
llm = AsyncOpenAI(base_url=os.environ["NVIDIA_BASE_URL"], api_key=os.environ["NVIDIA_API_KEY"])
meko = meko_memory.Meko() if meko_memory.enabled() else None

DEFS = yaml.safe_load((ROOT / "ontology" / "business_definitions.yaml").read_text())
GOLDEN = {q["question"].strip().lower(): q for q in DEFS["golden_questions"]}
SNAPSHOT_FILE = ROOT / "ontology" / "ontology_snapshot.json"
SEMANTIC_FILE = ROOT / "ontology" / "semantic_model.json"

app = FastAPI(title="NovaMart ontology demo")


# ------------------------------------------------------------------ context builders
def schema_context() -> str:
    """What a typical text-to-SQL setup gives the model: DDL-like schema, nothing more."""
    with psycopg.connect(YB_DSN) as c:
        cols = c.execute("""
            SELECT table_name, column_name, data_type FROM information_schema.columns
            WHERE table_schema = 'novamart' ORDER BY table_name, ordinal_position""").fetchall()
        fks = c.execute("""
            SELECT tc.table_name, kcu.column_name, ccu.table_name, ccu.column_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu ON kcu.constraint_name = tc.constraint_name AND kcu.table_schema = tc.table_schema
            JOIN information_schema.constraint_column_usage ccu ON ccu.constraint_name = tc.constraint_name AND ccu.table_schema = tc.table_schema
            WHERE tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = 'novamart'""").fetchall()
    fk = {(t, col): f"{rt}.{rc}" for t, col, rt, rc in fks}
    out, cur = [], None
    for t, col, typ in cols:
        if t != cur:
            out.append(f"\nTABLE novamart.{t} (")
            cur = t
        ref = f"  -- FK -> novamart.{fk[(t, col)]}" if (t, col) in fk else ""
        out.append(f"  {col} {typ}{ref}")
    return "\n".join(out)


def ontology_context() -> str | None:
    if not SNAPSHOT_FILE.exists():
        return None
    snap = json.loads(SNAPSHOT_FILE.read_text())
    parts = []
    for t in snap:
        lines = [f"## Term: {t['term']}  (tables: {', '.join(t['tables'])}; certification: {t.get('certification')})"]
        if t.get("synonyms"):
            lines.append(f"Synonyms: {', '.join(t['synonyms'])}")
        if t.get("description"):
            lines.append(f"Definition: {t['description']}")
        if t.get("related_terms"):
            lines.append(f"Related terms (join paths): {', '.join(x for x in t['related_terms'] if x)}")
        for s in t.get("sql_attributes") or []:
            tag = "CERTIFIED" if s.get("certified") else "draft"
            lines.append(f"- {tag} SQL attribute '{s['name']}': {s.get('description') or ''}\n```sql\n{(s.get('expression') or '').strip()}\n```")
        for col in (t.get("columns") or [])[:40]:
            if col.get("description"):
                lines.append(f"  * {col.get('column') or col.get('name')}: {col['description'][:160]}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


_semantic: dict = {}


def semantic_model() -> tuple[SemanticModel, str] | None:
    """The certified semantic model exported from Auto Ontology, plus its planner catalog.
    Reloaded when `build_ontology.py export` rewrites the file, so no restart is needed."""
    if not SEMANTIC_FILE.exists():
        return None
    mtime = SEMANTIC_FILE.stat().st_mtime
    if _semantic.get("mtime") != mtime:
        model = SemanticModel(json.loads(SEMANTIC_FILE.read_text()))
        values = {}
        with psycopg.connect(YB_DSN) as c:  # profile low-cardinality dimensions so the planner uses real values
            for k, d in model.dimensions.items():
                t = model.tables[d["columns"][0].split(".")[0]]
                if d.get("profile") and t.get("table"):
                    col = d["columns"][0].split(".", 1)[1]
                    rows = c.execute(f"SELECT DISTINCT {col} FROM {model.schema}.{t['table']} "
                                     f"WHERE {col} IS NOT NULL ORDER BY 1 LIMIT 21").fetchall()
                    if len(rows) <= 20:
                        values[k] = [r[0] for r in rows]
        _semantic.update(mtime=mtime, model=model, catalog=model.catalog(values))
    return _semantic["model"], _semantic["catalog"]


PLANNER = (
    "You map questions about NovaMart's business to concepts in its certified ontology. You do NOT "
    "write SQL: SQL is compiled from the ontology. Today's date is {today}. Use only the measure and "
    "dimension keys listed below, and follow the time rules exactly. If the question needs something the "
    "ontology does not define (or a dimension not listed as groupable for that measure), return measure null "
    "with a reason instead of approximating.\n\n{catalog}\n\n" + PLAN_FORMAT
)


SCHEMA_CTX = schema_context()
SYSTEM = (
    "You are a text-to-SQL assistant for NovaMart's YugabyteDB database (PostgreSQL-compatible SQL). "
    "Today's date is {today}. Answer the user's question with exactly one read-only SQL query. "
    "Always schema-qualify tables with novamart. Return only the SQL inside a ```sql code block."
)


def build_messages(question: str, with_ontology: bool) -> list[dict]:
    ctx = f"Database schema:\n{SCHEMA_CTX}"
    if with_ontology:
        ctx += ("\n\nBusiness ontology (generated by NVIDIA Auto Ontology and certified by domain experts). "
                "When a CERTIFIED SQL attribute or definition covers a concept in the question, you MUST reuse "
                "its logic exactly (filters, joins, currency conversion) and only add the question's grouping, "
                "date range and ordering:\n\n" + (ontology_context() or ""))
    return [{"role": "system", "content": SYSTEM.format(today=dt.date.today().isoformat())},
            {"role": "user", "content": f"{ctx}\n\nQuestion: {question}"}]


# ------------------------------------------------------------------ execution + scoring
def extract_sql(text: str) -> str:
    m = re.search(r"```(?:sql)?\s*(.*?)```", text or "", re.S | re.I)
    sql = (m.group(1) if m else text or "").strip().rstrip(";").strip()
    return sql


def jsonable(v):
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    return v


def run_sql(sql: str, limit: int = 200) -> dict:
    if not re.match(r"^\s*(select|with)\b", sql, re.I):
        return {"error": "only SELECT/WITH queries are allowed"}
    try:
        with psycopg.connect(YB_DSN, autocommit=False) as c:
            c.execute("SET TRANSACTION READ ONLY")
            c.execute("SET LOCAL statement_timeout = '30s'")
            cur = c.execute(sql)
            cols = [d.name for d in cur.description]
            rows = [[jsonable(v) for v in r] for r in cur.fetchmany(limit)]
            c.rollback()
            return {"columns": cols, "rows": rows}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e).split("\n")[0][:300]}


def numbers(row) -> list[float]:
    return [float(v) for v in row if isinstance(v, (int, float)) and not isinstance(v, bool)]


def close(a: float, b: float) -> bool:
    for x in (b, b * 100, b / 100):  # tolerate fraction vs percent
        if abs(a - x) <= max(0.005 * abs(a), 0.011):
            return True
    return False


def matches(golden: dict, cand: dict) -> bool:
    if "rows" not in cand or not cand["rows"]:
        return False
    g_rows, c_rows = golden["rows"], cand["rows"]
    if len(g_rows) != len(c_rows):
        return False
    pool = [numbers(r) for r in c_rows]
    for gr in g_rows:
        g_nums = numbers(gr)
        hit = next((i for i, cn in enumerate(pool) if all(any(close(g, c) for c in cn) for g in g_nums)), None)
        if hit is None:
            return False
        pool.pop(hit)
    return True


def signature(res: dict) -> str:
    if "error" in res:
        return "ERROR"
    norm = sorted(json.dumps([round(v, 2) if isinstance(v, float) else v for v in r], default=str) for r in res["rows"])
    return json.dumps(norm)


def norm_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", (sql or "").strip().lower())


# ------------------------------------------------------------------ engines
async def llm_sql(question: str, with_ontology: bool) -> dict:
    t0 = time.time()
    msgs = build_messages(question, with_ontology)
    try:
        r = await llm.chat.completions.create(model=MODEL, messages=msgs, temperature=TEMPERATURE,
                                              top_p=0.95, max_tokens=6000)
        sql = extract_sql(r.choices[0].message.content)
        res = await asyncio.to_thread(run_sql, sql)
        if "error" in res:  # one self-repair attempt, same for both sides
            msgs += [{"role": "assistant", "content": f"```sql\n{sql}\n```"},
                     {"role": "user", "content": f"That query failed: {res['error']}\nReturn a corrected query."}]
            r = await llm.chat.completions.create(model=MODEL, messages=msgs, temperature=TEMPERATURE,
                                                  top_p=0.95, max_tokens=6000)
            sql = extract_sql(r.choices[0].message.content)
            res = await asyncio.to_thread(run_sql, sql)
    except Exception as e:  # noqa: BLE001
        sql, res = "", {"error": f"LLM error: {e}"[:300]}
    return {"sql": sql, **res, "elapsed": round(time.time() - t0, 1)}


async def remembered_plan_sql(plan: dict) -> dict:
    """A plan confirmed earlier and recalled from MEKO: no LLM call. The SQL is still compiled
    from the current ontology, so a changed definition applies to remembered questions too."""
    t0 = time.time()
    model = semantic_model()[0]
    sql, _ = model.compile(plan)
    res = await asyncio.to_thread(run_sql, sql)
    return {"sql": sql, **res, "elapsed": round(time.time() - t0, 1), "plan_source": "meko",
            "answer": "Plan (reused from MEKO memory, planner skipped): " + model.describe(plan),
            "plan": model.validate(plan)}


async def compiled_sql(question: str, memory_ctx: str = "") -> dict:
    """LLM -> JSON plan of ontology concepts -> SQL compiled from the certified semantic model.
    memory_ctx: MEKO memories recalled for this question (helps decide what the user means)."""
    t0 = time.time()
    sm = semantic_model()
    if not sm:
        return {"sql": "", "error": "no ontology/semantic_model.json: run build_ontology.py export", "elapsed": 0}
    model, catalog = sm
    system = PLANNER.replace("{today}", dt.date.today().isoformat()).replace("{catalog}", catalog)
    if memory_ctx:
        system += "\n\n" + memory_ctx
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": question}]
    sql, plan, res, gap = "", None, None, None
    try:
        for attempt in range(2):  # one repair attempt, as on the other paths
            r = await llm.chat.completions.create(model=MODEL, messages=msgs, temperature=TEMPERATURE,
                                                  top_p=0.95, max_tokens=6000)
            text = r.choices[0].message.content
            try:
                gap = None
                plan = extract_plan(text)
                sql, notes = model.compile(plan)
                res = await asyncio.to_thread(run_sql, sql)
                if "error" not in res:
                    break
                err = f"the compiled SQL failed: {res['error']}"
            except PlanError as e:
                err, res = str(e), {"error": f"Not answerable from the ontology: {e}"}
                if e.gap:  # concept gap (experts certify it) or shape gap (a compiler feature)
                    gap = {"type": e.gap, "missing": e.missing or "", "reason": str(e)}
                if isinstance(plan, dict) and not plan.get("measure"):
                    break  # the model itself says the ontology does not cover the question
            msgs += [{"role": "assistant", "content": text},
                     {"role": "user", "content": f"{err}\nReturn a corrected plan for the SAME question. If the "
                      "ontology cannot answer it as asked, return {\"measure\": null, \"reason\": \"...\"}: never "
                      "substitute a different measure or dimension."}]
    except Exception as e:  # noqa: BLE001
        res = {"error": f"LLM error: {e}"[:300]}
    out = {"sql": sql, **(res or {}), "elapsed": round(time.time() - t0, 1)}
    if plan is not None and sql:
        out["answer"] = "Plan: " + model.describe(plan)
        out["plan"] = model.validate(plan)
        out["plan_source"] = "planner"
    elif isinstance(plan, dict) and not plan.get("measure"):
        out["refused"] = True
    if gap and not sql:
        out["gap"] = gap
    return out


async def auto_ontology_sql(question: str) -> dict:
    t0 = time.time()
    try:
        ans = await asyncio.to_thread(ao_client.ask, question)
        sql = (ans.get("sql_code") or "").strip().rstrip(";")
        res = await asyncio.to_thread(run_sql, sql) if sql else {"error": "no SQL returned"}
        return {"sql": sql, **res, "answer": ans.get("response"), "elapsed": round(time.time() - t0, 1)}
    except BaseException as e:  # noqa: BLE001  (SystemExit when no token configured)
        return {"sql": "", "error": f"Auto Ontology: {e}"[:400], "elapsed": round(time.time() - t0, 1)}


# ------------------------------------------------------------------ API
class AskReq(BaseModel):
    question: str
    side: str                 # baseline | ontology
    runs: int = 3
    engine: str = "auto_ontology"   # side=ontology: auto_ontology | ontology_prompt | ontology_compiled | ontology_meko


@app.get("/")
def index():
    return FileResponse(ROOT / "app" / "static" / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/meta")
def meta():
    return {"model": MODEL, "temperature": TEMPERATURE,
            "questions": [q["question"] for q in DEFS["golden_questions"]],
            "ontology_snapshot": SNAPSHOT_FILE.exists(),
            "semantic_model": SEMANTIC_FILE.exists(),
            "auto_ontology_token": bool(os.environ.get("AUTO_ONTOLOGY_API_TOKEN")),
            "meko": meko is not None}


@app.get("/api/golden")
async def golden(question: str):
    g = GOLDEN.get(question.strip().lower())
    if not g:
        return {"golden": None}
    return {"golden": {"sql": g["sql"].strip(), **await asyncio.to_thread(run_sql, g["sql"])}}


RELEVANCE = """You decide which remembered notes apply to a user's question to a retail analytics assistant.
A note applies only if it changes how THIS question should be interpreted:
- a convention applies only if the question uses its term or phrase (or an obvious variant of it);
- a confirmed plan applies only if the question asks the same thing as the plan's question (a paraphrase),
  not merely the same measure or a similar topic.
Return JSON only: {"apply": [<numbers of the notes that apply>]}. Return {"apply": []} if none apply."""


def _norm_q(q: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", q.lower()).split())


def stored_plan(mem: dict) -> tuple[str | None, dict | None]:
    """(question, plan) from a confirmed_plan memory body written by /api/meko/remember_plan."""
    m = re.match(r'For the question "(.*?)" use this plan: ', mem.get("body", ""), re.S)
    if not m:
        return None, None
    try:
        plan, _ = json.JSONDecoder().raw_decode(mem["body"][m.end():])
        return m.group(1), plan
    except ValueError:
        return m.group(1), None


async def relevant_memories(question: str, candidates: list[dict]) -> list[dict]:
    """MEKO search ranks memories by similarity; similarity alone is not relevance. One deterministic
    LLM check (temperature 0) keeps only the memories that change how this question is read."""
    if not candidates:
        return []
    key = _norm_q(question)
    if any(_norm_q(stored_plan(c)[0] or "") == key for c in candidates if c["kind"] == "confirmed_plan"):
        # the same question was asked and confirmed before: no LLM call needed to decide relevance
        return [{**c, "applies": c["kind"] == "confirmed_plan" and _norm_q(stored_plan(c)[0] or "") == key,
                 "match": "exact"} for c in candidates]
    notes = "\n".join(f"{i + 1}. [{m['kind']}] {m['body']}" for i, m in enumerate(candidates))
    r = await llm.chat.completions.create(
        model=MODEL, temperature=0, max_tokens=2000,
        messages=[{"role": "system", "content": RELEVANCE},
                  {"role": "user", "content": f"Question: {question}\n\nNotes:\n{notes}"}])
    text = r.choices[0].message.content or ""
    m = re.search(r"\{.*\}", text, re.S)
    keep = set(json.loads(m.group(0)).get("apply", [])) if m else set()
    return [{**c, "applies": (i + 1) in keep} for i, c in enumerate(candidates)]


@app.post("/api/ask")
async def ask(req: AskReq):
    n = max(1, min(req.runs, 5))
    recalled, meko_error = None, None
    if req.side == "baseline":
        coros = [llm_sql(req.question, False) for _ in range(n)]
    elif req.engine == "ontology_compiled":
        coros = [compiled_sql(req.question) for _ in range(n)]
    elif req.engine == "ontology_meko":
        recalled = []
        if meko:  # recall once per question, so every run plans with the same memories
            try:
                recalled = await relevant_memories(req.question, await meko.recall(req.question))
            except Exception as e:  # noqa: BLE001  (memory is an aid: plan without it rather than fail)
                recalled, meko_error = [], f"MEKO recall failed: {e}"[:300]
        applied = [m for m in recalled if m.get("applies")]
        reuse = None
        for m in applied:  # a confirmed plan for this question: compile it, skip the planner
            _, plan = stored_plan(m) if m["kind"] == "confirmed_plan" else (None, None)
            try:
                reuse = semantic_model()[0].validate(plan) if plan else None
            except PlanError:  # the ontology changed since it was confirmed: plan afresh
                reuse = None
            if reuse:
                break
        if reuse:
            coros = [remembered_plan_sql(reuse) for _ in range(n)]
        else:
            coros = [compiled_sql(req.question, meko_memory.planner_context(applied)) for _ in range(n)]
    elif req.engine == "ontology_prompt":
        coros = [llm_sql(req.question, True) for _ in range(n)]
    else:
        coros = [auto_ontology_sql(req.question) for _ in range(n)]
    runs = await asyncio.gather(*coros)

    g = GOLDEN.get(req.question.strip().lower())
    gres = await asyncio.to_thread(run_sql, g["sql"]) if g else None
    sigs = {signature(r) for r in runs}
    for r in runs:
        r["correct"] = matches(gres, r) if gres and "rows" in gres else None
        r["rows"] = r.get("rows", [])[:25]
    gap = None
    if req.engine in ("ontology_meko", "ontology_compiled") and runs and all(r.get("refused") or "error" in r for r in runs):
        gaps = [r["gap"] for r in runs if r.get("gap")]
        if gaps:
            kind = collections.Counter(g["type"] for g in gaps).most_common(1)[0][0]
            gap = next(g for g in gaps if g["type"] == kind)
        else:
            reason = next((r["error"] for r in runs if r.get("error")), "")
            gap = {"type": "unclassified", "missing": "", "reason": reason}
        if req.engine == "ontology_meko" and meko:
            asyncio.create_task(_log_gap(req.question, gap))  # the ontology could not answer: remember the gap
    out = {
        "runs": runs,
        "distinct_sql": len({norm_sql(r["sql"]) for r in runs}),
        "distinct_answers": len(sigs),
        "correct": sum(1 for r in runs if r["correct"]) if gres else None,
    }
    if recalled is not None:
        out["memories"] = recalled
    if gap:
        out["gap"] = gap
    if meko_error:
        out["meko_error"] = meko_error
    return out


async def _log_gap(question: str, gap: dict):
    try:
        await meko.remember("gap", f"Question the ontology could not answer: {question}\nGap: {gap['type']}\n"
                            f"Missing: {gap.get('missing') or '-'}\nReason: {gap.get('reason') or '-'}",
                            {"question": question, "gap": gap["type"]})
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ MEKO memory API
class TeachReq(BaseModel):
    text: str


class RememberPlanReq(BaseModel):
    question: str
    plan: dict


GAP_RE = re.compile(r"Question the ontology could not answer: (?P<q>.*?)\n(?:Gap: (?P<type>\w+)\nMissing: "
                    r"(?P<missing>.*?)\n)?Reason: (?P<reason>.*)", re.S)


@app.get("/api/meko/gaps")
async def meko_gaps():
    """MEKO's gap memories as a backlog: one row per question, ranked by how often it was asked.
    Concept gaps go to the experts (certify in Auto Ontology); shape gaps go to the compiler."""
    if not meko:
        return {"enabled": False}
    rows: dict[str, dict] = {}
    for m in await meko.list_all():
        g = GAP_RE.match(m["body"]) if m["kind"] == "gap" else None
        if not g:
            continue
        key = _norm_q(g["q"])
        r = rows.setdefault(key, {"question": g["q"].strip(), "asked": 0, "last": m["at"], "ids": [],
                                  "type": g["type"] or "unclassified", "missing": "", "reason": ""})
        r["asked"] += 1
        r["ids"].append(m["id"])
        if m["at"] >= r["last"] or not r["missing"]:  # keep the latest classification
            r.update(last=max(r["last"], m["at"]), type=g["type"] or r["type"],
                     missing=(g["missing"] or "").strip("- ").strip() or r["missing"], reason=g["reason"].strip())
    out = {"enabled": True, "concept": [], "shape": [], "unclassified": []}
    for r in sorted(rows.values(), key=lambda r: (r["asked"], r["last"]), reverse=True):  # most asked, then newest
        out.setdefault(r["type"], []).append(r)
    return out


@app.get("/api/meko/memories")
async def meko_memories():
    if not meko:
        return {"enabled": False, "memories": []}
    return {"enabled": True, "memories": await meko.list_all()}


@app.post("/api/meko/teach")
async def meko_teach(req: TeachReq):
    """A team convention or jargon, in plain English (e.g. 'Big accounts means the B2B segment')."""
    text = req.text.strip()
    if not meko or not text:
        return {"ok": False}
    return {"ok": True, "id": await meko.remember("convention", text)}


@app.post("/api/meko/remember_plan")
async def meko_remember_plan(req: RememberPlanReq):
    """A user confirmed this plan for this question. Stores the PLAN (concepts), never SQL: the SQL is
    compiled from the current ontology every time, so a definition change still applies."""
    sm = semantic_model()
    if not meko or not sm:
        return {"ok": False}
    try:
        plan = sm[0].validate(req.plan)
    except PlanError as e:
        return {"ok": False, "error": str(e)}
    body = (f"For the question \"{req.question.strip()}\" use this plan: "
            f"{json.dumps(plan, separators=(',', ':'))} ({sm[0].describe(plan)})")
    return {"ok": True, "id": await meko.remember("confirmed_plan", body, {"question": req.question.strip()})}


@app.delete("/api/meko/memories/{memory_id}")
async def meko_forget(memory_id: str):
    if not meko:
        return {"ok": False}
    await meko.forget(memory_id)
    return {"ok": True}
