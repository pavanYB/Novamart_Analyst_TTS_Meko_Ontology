# NovaMart: Ontology-grounded text-to-SQL on YugabyteDB with NVIDIA Auto Ontology

This demo shows how an ontology makes text-to-SQL correct and consistent. A chatbot answers
English questions about a retail database. Each question goes through two paths:

* **Without ontology**: NVIDIA Nemotron sees only the raw schema.
* **With ontology**: the answer is grounded in the ontology that **NVIDIA Auto Ontology** builds from
  **YugabyteDB**, plus definitions that domain experts certify.

Every question runs several times per side. The UI shows how many distinct SQL statements and
distinct answers each side produced. It also scores each run against the governed answer.

```
 YugabyteDB (local, :5433)                   NVIDIA Auto Ontology (podman compose, :3000)
 novamart schema, 16 tables, ~540k rows ───▶ ingest catalog → profile data → terms, joins,
         ▲                                    column descriptions (Nemotron) → + certified metrics
         │ SQL                                          │ REST /api/chat/completions, export
 ┌───────┴──────────────────────────────────────────────▼─────┐
 │ app/ chatbot (FastAPI, :8080)                               │
 │  left : Nemotron + schema only            (inconsistent)    │
 │  right: Auto Ontology agent  -or-  Nemotron + ontology      │
 └─────────────────────────────────────────────────────────────┘
```

## Layout

| Path | What |
|---|---|
| `yugabyte-2026.1.3.2/`, `ybdata/` | YugabyteDB binary and the single-node data directory |
| `db/schema.sql` | 16-table retail schema (`novamart`) |
| `db/generate_data.py` | Deterministic data generator (8k customers, 80k orders, 181k lines, 94k payments, 52k inventory snapshots, …) |
| `ontology/business_definitions.yaml` | What the experts certify: term rules, the semantic model (measures, mandatory filters, dimensions, join paths, calendar rules), acronyms, and 11 golden questions with reference SQL |
| `ontology/semantic.py` | Compiles ontology concepts into SQL. Also generates the certified SQL attributes pushed to Auto Ontology |
| `ontology/build_ontology.py` | Drives Auto Ontology: `register`, `compile`, `certify`, `export` (writes `novamart_ontology.yaml`, `ontology_snapshot.json`, `semantic_model.json`) |
| `ontology/ao_client.py` | Auto Ontology REST client |
| `app/server.py`, `app/static/index.html` | Comparison chatbot |

## Traps built into the data

These are the details a schema-only LLM gets wrong, and they are what the ontology encodes:

* `sales_order.total_amt` is in **local currency** (8 currencies, including JPY and INR) and **includes tax and shipping**.
  Revenue is line amounts converted with `fx_rate` on the order date, minus refunds.
* Only orders with status **SHIPPED, DELIVERED or RETURNED** count. CANCELLED, PENDING and PAID orders don't.
* 2% of customers are **QA test accounts** (`is_test_acct`) with very large baskets.
* `payment` includes **FAILED retries and VOIDED** authorizations.
* An **active customer** means "ordered in the last 90 days", not `cust_status = 'A'`.
* The **fiscal year starts Feb 1**.
* Inventory comes as **monthly snapshots**. Never sum them across dates.
* An order's sales region is its **ship-to** region (`ship_region_id`), not the customer's home region.
* Categories form a **two-level hierarchy**.

Example: "What was our total revenue in 2025?"
Without the ontology, the LLM writes `SUM(total_amt)` and gets **885,032,920**.
The governed answer is **24,511,485.70 USD**.

## Run it

```bash
cd ~/Demos/Novamart_Analyst_TTS_Meko_Ontology
./start.sh                                     # YugabyteDB + chatbot → http://localhost:8080
```

Build the ontology. This is a one-time step and is already partly done:

```bash
.venv/bin/python db/generate_data.py           # (re)load YugabyteDB
.venv/bin/python ontology/build_ontology.py register   # add YugabyteDB to Auto Ontology CONNECTION_STRINGS + restart
.venv/bin/python ontology/build_ontology.py compile    # Auto Ontology drafts the ontology (~75 s)
# mint an API token: http://localhost:3000 → user menu → API Tokens → put it in .env as AUTO_ONTOLOGY_API_TOKEN
.venv/bin/python ontology/build_ontology.py certify    # expert certification: rules, metrics, acronyms
.venv/bin/python ontology/build_ontology.py export     # ontology_snapshot.json + novamart_ontology.yaml
```

Restart the chatbot after `export` so that it picks up the snapshot. The compiled engine reloads
`semantic_model.json` on its own.

## Demo script

1. Open http://localhost:8080 and click **"What was our total revenue in 2025?"** (3 runs).
   The left side is consistently wrong: it sums `total_amt` in mixed currencies.
2. Ask **"How many active customers do we have?"** On the left, the runs disagree with each other.
3. Ask **"Who are our top 5 customers by revenue?"** On the left, QA test accounts come out on top.
4. On the right, the answers reuse the certified Net Revenue and Active Customer definitions.
   They are the same across runs and match the governed answer.
5. Open http://localhost:3000 (Auto Ontology) to show the generated terms, the join graph, and the
   certified SQL attributes for the `novamart` database.

The engine selector on the right offers three modes:

* **SQL compiled from the ontology** (default): the same LLM as the left side only maps the question
  to certified concepts, as a JSON plan (measure, dimensions, filters, period). `ontology/semantic.py`
  then compiles the SQL from the ontology. A measure always carries its mandatory filters, joins
  follow certified many-to-one paths only, and the calendar rules decide fiscal vs calendar periods.
  The LLM never writes SQL, so it can't drop a filter or invent a join. A question the ontology
  can't answer (for example "revenue by warehouse") is refused, not approximated. A measure is only
  compiled if Auto Ontology holds its SQL attribute as certified.
* **Compiled from the ontology + MEKO memory**: the same compiled path, plus MEKO agent context
  memory (`app/meko_memory.py`, datapack `MEKO-YDB-Ontology-Demo`). Before planning, the question is
  searched in MEKO and the matching memories are given to the planner: team conventions and jargon
  ("big accounts" = the B2B segment, "lately" = last 28 days), plans users confirmed with
  **Remember this plan** (the plan, never SQL), and corrections. Questions the ontology refuses are
  saved to MEKO as gaps and classified: a **concept gap** (the ontology lacks a measure, dimension or
  relationship: experts certify it in Auto Ontology, no code) or a **shape gap** (the concepts exist but
  the compiler can't build that kind of query, such as growth vs last year or top N per group: a compiler
  feature). The MEKO panel shows both as a backlog ranked by how often each question was asked
  (`GET /api/meko/gaps`), and a refused answer says which kind of gap it hit. MEKO's search ranks by similarity, so one temperature-0 LLM check keeps only
  the memories that apply to this question (an exact repeat of a confirmed question skips that check).
  When a confirmed plan applies, it is reused and **the planner is skipped**: the plan is compiled
  against the current ontology (if it no longer validates, the planner runs instead). Conventions
  alone still go to the planner as context. Memory guides what the user *means*; it can't change what a certified concept
  means, because the SQL is still compiled from the ontology. Teach, list and forget memories in the
  MEKO panel at the top of the page. To compare, set the left side to "compiled from ontology, no memory".
* **Auto Ontology agent**: NVIDIA's own agent, called through REST. It retrieves the same certified
  definitions but writes the final SQL itself, so it can still drift (for example, by dropping a
  measure's filters when it adds a date range).
* **Same LLM + exported ontology**: a controlled A/B test, where the only difference from the left side is the ontology.

Settings in `.env`: `LLM_MODEL` and `LLM_TEMPERATURE` (default 0.7, the same for both sides), and
`MEKO_MCP_URL`, `MEKO_API_KEY`, `MEKO_DATAPACK_ID`, `MEKO_AGENT_ID` for MEKO.
