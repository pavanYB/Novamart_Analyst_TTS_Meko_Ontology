"""Compile ontology concepts into SQL.

The LLM never writes SQL on this path. It reads the question and returns a plan that names
concepts from the certified semantic model (ontology/business_definitions.yaml -> semantic_model):

    {"measure": "net_revenue_usd", "group_by": ["sales_channel"],
     "filters": [{"dimension": "ticket_priority", "values": ["P1"]}],
     "time": {"calendar": "calendar", "year": 2025}, "time_grain": null,
     "order": "desc", "limit": 5}

SemanticModel.compile() turns that plan into SQL using only the ontology's definitions:
  * the measure's expression and its mandatory filters (always applied, never optional),
  * certified join paths, walked from the measure's anchor table along many-to-one joins only
    (so a dimension can never fan out a measure),
  * the measure's time attribution and the certified calendar rules.
Anything the ontology does not define, or a combination it cannot join, raises PlanError.
"""
from __future__ import annotations

import datetime as dt
import json
import re

GRAINS = ("year", "quarter", "month")


SHAPES = ("several measures in one answer", "a comparison between periods (growth, year over year)",
          "a ratio between two different measures", "a ranking within each group (top N per group)",
          "a list of individual rows instead of a total", "a filter on an aggregated result")


class PlanError(ValueError):
    """A plan the ontology can't compile. gap says why, for the gap backlog:
    'concept' = the ontology lacks a measure, dimension or relationship (experts certify it, no code);
    'shape'   = the concepts exist but the compiler can't combine them that way (a compiler feature);
    None      = the planner made a mistake (the repair attempt handles it)."""

    def __init__(self, message: str, gap: str | None = None, missing: str | None = None):
        super().__init__(message)
        self.gap, self.missing = gap, missing


def _quote(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def _alias(col: str) -> str:
    return col.split(".", 1)[0].strip()


def _add_months(d: dt.date, n: int) -> dt.date:
    m = d.month - 1 + n
    return dt.date(d.year + m // 12, m % 12 + 1, 1)


class SemanticModel:
    def __init__(self, model: dict):
        self.m = model
        self.schema = model.get("schema", "novamart")
        self.tables = model["tables"]
        self.measures = model["measures"]
        self.filters = model["filters"]
        self.dimensions = model["dimensions"]
        self.time = model.get("time") or {}
        self.edges: dict[str, list[dict]] = {}
        for j in model["joins"]:
            self.edges.setdefault(j["from"], []).append(j)

    # ------------------------------------------------------------------ join graph
    def _tree(self, anchor: str, allow_fan_out: set[str]) -> tuple[dict, list[str]]:
        """BFS over many-to-one joins from the anchor. Returns alias -> join used, and visit order."""
        parent: dict[str, dict | None] = {anchor: None}
        order, queue = [anchor], [anchor]
        while queue:
            a = queue.pop(0)
            for j in self.edges.get(a, []):
                b = j["to"]
                if b in parent or (j.get("fan_out") and b not in allow_fan_out):
                    continue
                parent[b] = j
                order.append(b)
                queue.append(b)
        return parent, order

    def _from_clause(self, anchor: str, need: set[str], allow_fan_out: set[str], what: dict[str, str]) -> str:
        parent, order = self._tree(anchor, allow_fan_out)
        used: set[str] = set()
        for a in need:
            if a not in parent:
                raise PlanError(f"{what.get(a, a)} cannot be combined with this measure: the ontology has no "
                                f"many-to-one path from {self.tables[anchor].get('table')} to it", gap="concept",
                                missing=f"a relationship from {self.tables[anchor].get('table')} to {what.get(a, a)}")
            while a is not None and a != anchor:
                used.add(a)
                a = parent[a]["from"]
        left: dict[str, bool] = {anchor: False}
        lines = [f"FROM {self._table_sql(anchor)}"]
        for a in order:
            if a == anchor:
                continue
            j = parent[a]
            left[a] = j.get("type") == "left" or left[j["from"]]
            if a in used:
                lines.append(f"{'LEFT JOIN' if left[a] else 'JOIN'} {self._table_sql(a)} ON {j['condition']}")
        return "\n".join(lines)

    def _table_sql(self, alias: str) -> str:
        t = self.tables[alias]
        src = t["sql"].strip() if t.get("sql") else f"{self.schema}.{t['table']}"
        return f"{src} {alias}"

    def reachable_dimensions(self, mkey: str) -> list[str]:
        m = self.measures[mkey]
        parent, _ = self._tree(m["anchor"], set(m.get("needs", [])))
        return [k for k, d in self.dimensions.items()
                if all(_alias(c) in parent for c in d["columns"])]

    # ------------------------------------------------------------------ plan validation
    def _resolve(self, value, catalog: dict, kind: str) -> str:
        if value in catalog:
            return value
        norm = re.sub(r"[^a-z0-9]", "", str(value).lower())
        for k, v in catalog.items():
            names = [k, v.get("name", "")] + list(v.get("synonyms") or [])
            if norm in {re.sub(r"[^a-z0-9]", "", n.lower()) for n in names}:
                return k
        raise PlanError(f"unknown {kind} {value!r}; the ontology defines: {', '.join(catalog)}",
                        gap="concept", missing=f"{kind} {value!r}")

    def validate(self, plan: dict) -> dict:
        if not isinstance(plan, dict):
            raise PlanError("plan must be a JSON object")
        if isinstance(plan.get("measure"), list):
            raise PlanError("the compiler builds one measure per answer", gap="shape", missing=SHAPES[0])
        if not plan.get("measure"):
            gap = plan.get("gap") if plan.get("gap") in ("concept", "shape") else None
            raise PlanError(plan.get("reason") or "the question does not map to a certified measure",
                            gap=gap, missing=(str(plan.get("missing") or "").strip() or None))
        mkey = self._resolve(plan["measure"], self.measures, "measure")
        if self.measures[mkey].get("certified") is False:
            raise PlanError(f"measure {self.measures[mkey]['name']!r} is not certified in Auto Ontology")
        group_by = [self._resolve(d, self.dimensions, "dimension") for d in plan.get("group_by") or []]
        filters = []
        for f in plan.get("filters") or []:
            if not isinstance(f, dict) or "dimension" not in f:
                raise PlanError("each filter needs a dimension and values")
            vals = f.get("values", f.get("value"))
            vals = vals if isinstance(vals, list) else [vals]
            if not vals or len(vals) > 50 or not all(isinstance(v, (str, int, float, bool)) for v in vals):
                raise PlanError(f"filter on {f['dimension']!r} needs 1-50 scalar values")
            filters.append({"dimension": self._resolve(f["dimension"], self.dimensions, "dimension"), "values": vals})
        t = plan.get("time") or None
        if t is not None:
            if not isinstance(t, dict):
                raise PlanError("time must be an object or null")
            t = {k: v for k, v in t.items() if v not in (None, "", [])}
            t = t if set(t) - {"calendar"} else None
        if t:
            if t.get("calendar", "calendar") not in ("calendar", "fiscal"):
                raise PlanError("time.calendar must be 'calendar' or 'fiscal'")
            for k in ("year", "quarter", "month", "last_n_days"):
                if k in t and not isinstance(t[k], int):
                    raise PlanError(f"time.{k} must be an integer")
            for k in ("start_date", "end_date"):
                if k in t:
                    try:
                        dt.date.fromisoformat(str(t[k]))
                    except ValueError:
                        raise PlanError(f"time.{k} must be YYYY-MM-DD") from None
        grain = plan.get("time_grain") or None
        if grain and grain not in GRAINS:
            raise PlanError(f"time_grain must be one of {GRAINS}")
        if grain and t and "year" in t:
            # A breakdown no finer than the period has a single bucket: it changes the shape, not the answer.
            span = "month" if "month" in t else "quarter" if "quarter" in t else "year"
            same_cal = t.get("calendar", "calendar") == (plan.get("time_calendar") or t.get("calendar", "calendar"))
            if same_cal and GRAINS.index(grain) <= GRAINS.index(span):
                grain = None
        order = (plan.get("order") or None)
        if order and str(order).lower() not in ("asc", "desc"):
            raise PlanError("order must be 'asc', 'desc' or null")
        limit = plan.get("limit")
        if limit is not None and (not isinstance(limit, int) or not 1 <= limit <= 1000):
            raise PlanError("limit must be an integer 1-1000 or null")
        return {"measure": mkey, "group_by": group_by, "filters": filters, "time": t,
                "time_grain": grain, "time_calendar": (t or {}).get("calendar", plan.get("time_calendar") or "calendar"),
                "order": order.lower() if order else None, "limit": limit}

    # ------------------------------------------------------------------ time
    def period(self, t: dict) -> tuple[str, str] | str:
        """Half-open [start, end) date range, or a SQL lower bound for trailing windows."""
        if "last_n_days" in t:
            return f"CURRENT_DATE - {int(t['last_n_days'])}"
        if "start_date" in t or "end_date" in t:
            lo = t.get("start_date", "1900-01-01")
            hi = (dt.date.fromisoformat(t["end_date"]) + dt.timedelta(days=1)).isoformat() if "end_date" in t else "9999-01-01"
            return lo, hi
        if "year" not in t:
            raise PlanError("a period needs a year, a date range or last_n_days")
        fiscal = t.get("calendar") == "fiscal"
        start = dt.date(t["year"], int(self.time.get("fiscal_year_start_month", 1)) if fiscal else 1, 1)
        if "month" in t:
            if fiscal:
                raise PlanError("the ontology defines fiscal years and quarters, not fiscal months")
            if not 1 <= t["month"] <= 12:
                raise PlanError("month must be 1-12")
            lo = dt.date(t["year"], t["month"], 1)
            return lo.isoformat(), _add_months(lo, 1).isoformat()
        if "quarter" in t:
            if not 1 <= t["quarter"] <= 4:
                raise PlanError("quarter must be 1-4")
            lo = _add_months(start, 3 * (t["quarter"] - 1))
            return lo.isoformat(), _add_months(lo, 3).isoformat()
        return start.isoformat(), _add_months(start, 12).isoformat()

    def _grain_columns(self, col: str, grain: str, calendar: str) -> list[str]:
        if calendar == "fiscal":
            shift = int(self.time.get("fiscal_year_start_month", 1)) - 1
            base = f"{col} - INTERVAL '{shift} month'" if shift else col
            out = [f"EXTRACT(YEAR FROM {base})::int AS fiscal_year"]
            if grain == "quarter":
                out.append(f"EXTRACT(QUARTER FROM {base})::int AS fiscal_quarter")
            elif grain == "month":
                out.append(f"DATE_TRUNC('month', {col})::date AS month")
            return out
        if grain == "year":
            return [f"EXTRACT(YEAR FROM {col})::int AS year"]
        if grain == "quarter":
            return [f"EXTRACT(YEAR FROM {col})::int AS year", f"EXTRACT(QUARTER FROM {col})::int AS quarter"]
        return [f"DATE_TRUNC('month', {col})::date AS month"]

    # ------------------------------------------------------------------ compile
    def compile(self, plan: dict) -> tuple[str, list[str]]:
        """Plan -> (SQL, notes). Notes explain ontology rules that shaped the query."""
        p = self.validate(plan)
        mkey = p["measure"]
        m = self.measures[mkey]
        anchor = m["anchor"]
        need = set(m.get("needs") or [])
        what: dict[str, str] = {}
        where, notes = [], []

        for fk in m.get("filters") or []:
            f = self.filters[fk]
            if f["anchor"] != anchor:
                need.add(f["anchor"])
            need |= set(f.get("needs") or [])
            where.append(" ".join(f["sql"].split()))
            notes.append(f"always applies certified filter '{f['name']}'")

        select, group = [], []
        for dk in p["group_by"]:
            d = self.dimensions[dk]
            cols = d["columns"]
            for c in cols:
                need.add(_alias(c))
                what[_alias(c)] = f"dimension '{d['name']}'"
                label = dk if len(cols) == 1 else c.split(".", 1)[1]
                select.append(f"{c} AS {label}")
                group.append(c)

        for f in p["filters"]:
            d = self.dimensions[f["dimension"]]
            col = d.get("filter_column") or d["columns"][0]
            need.add(_alias(col))
            what[_alias(col)] = f"dimension '{d['name']}'"
            vals = f["values"]
            where.append(f"{col} = {_quote(vals[0])}" if len(vals) == 1
                         else f"{col} IN ({', '.join(_quote(v) for v in vals)})")

        tcol = m.get("time")
        if p["time"] or p["time_grain"]:
            if not tcol:
                notes.append(f"'{m['name']}' has no time attribution in the ontology, so the period was not applied")
            else:
                need.add(_alias(tcol))
                if p["time"]:
                    rng = self.period(p["time"])
                    if isinstance(rng, str):
                        where.append(f"{tcol} >= {rng}")
                    else:
                        where.append(f"{tcol} >= '{rng[0]}' AND {tcol} < '{rng[1]}'")
                        notes.append(f"{p['time'].get('calendar', 'calendar')} period {rng[0]} .. {rng[1]} (exclusive) on {tcol}")
                if p["time_grain"]:
                    cols = self._grain_columns(tcol, p["time_grain"], p["time_calendar"])
                    select = cols + select
                    group = [re.sub(r"\s+AS\s+\w+$", "", c) for c in cols] + group

        need.discard(anchor)
        from_sql = self._from_clause(anchor, need, set(m.get("needs") or []), what)
        expr = " ".join(m["sql"].split())
        if m.get("round") is not None:
            expr = f"ROUND({expr}, {int(m['round'])})"
        select.append(f"{expr} AS {mkey}")

        sql = "SELECT " + ",\n       ".join(select) + "\n" + from_sql
        if where:
            sql += "\nWHERE " + "\n  AND ".join(where)
        if group:
            sql += "\nGROUP BY " + ", ".join(group)
        if p["order"]:
            sql += f"\nORDER BY {mkey} {p['order'].upper()} NULLS LAST"
        elif group:
            sql += "\nORDER BY " + ", ".join(group)
        if p["limit"]:
            sql += f"\nLIMIT {p['limit']}"
        return sql, notes

    def filter_sql(self, fkey: str) -> str:
        """A certified filter as a standalone query (what certify pushes to Auto Ontology)."""
        f = self.filters[fkey]
        from_sql = self._from_clause(f["anchor"], set(f.get("needs") or []), set(), {})
        return f"SELECT {f['anchor']}.*\n{from_sql}\nWHERE {' '.join(f['sql'].split())}"

    # ------------------------------------------------------------------ planner prompt
    def catalog(self, dim_values: dict[str, list] | None = None) -> str:
        dim_values = dim_values or {}
        out = ["MEASURES (pick exactly one):"]
        for k, m in self.measures.items():
            if m.get("certified") is False:
                continue
            syn = f" Synonyms: {', '.join(m['synonyms'])}." if m.get("synonyms") else ""
            period = "accepts a period" if m.get("time") else "takes NO period"
            out.append(f"- {k}: {m['name']}. {' '.join(m['description'].split())}{syn} "
                       f"[{period}; groupable by: {', '.join(self.reachable_dimensions(k)) or 'nothing'}]")
        out.append("\nDIMENSIONS (for group_by and filters):")
        for k, d in self.dimensions.items():
            vals = dim_values.get(k)
            v = f" Values: {', '.join(map(str, vals))}." if vals else ""
            out.append(f"- {k}: {d['name']}. {d['description']}.{v}")
        out.append("\nTIME RULES: " + " ".join(self.time.get("rules", "").split()))
        return "\n".join(out)

    def describe(self, plan: dict) -> str:
        p = self.validate(plan)
        parts = [f"Measure: {self.measures[p['measure']]['name']}"]
        if p["time"]:
            t = p["time"]
            if "year" in t:
                cal = "FY" if t.get("calendar") == "fiscal" else "calendar"
                s = f"{cal} {t['year']}"
                s += f" Q{t['quarter']}" if "quarter" in t else ""
                s += f" month {t['month']}" if "month" in t else ""
            elif "last_n_days" in t:
                s = f"last {t['last_n_days']} days"
            else:
                s = f"{t.get('start_date', '…')} to {t.get('end_date', '…')}"
            parts.append(f"Period: {s}")
        if p["group_by"]:
            parts.append("By: " + ", ".join(self.dimensions[d]["name"] for d in p["group_by"]))
        if p["time_grain"]:
            parts.append(f"Per {p['time_calendar'] + ' ' if p['time_calendar'] == 'fiscal' else ''}{p['time_grain']}")
        for f in p["filters"]:
            parts.append(f"{self.dimensions[f['dimension']]['name']} = {', '.join(map(str, f['values']))}")
        if p["order"]:
            parts.append(f"{'Top' if p['order'] == 'desc' else 'Bottom'}{' ' + str(p['limit']) if p['limit'] else ''}")
        return " · ".join(parts)


PLAN_FORMAT = """Return ONLY a JSON object in a ```json code block, with these keys:
{
  "measure": "<measure key>",                     // or null: see "If the ontology can't answer" below
  "group_by": ["<dimension key>", ...],           // [] for a single total
  "filters": [{"dimension": "<key>", "values": ["<value>", ...]}],
  "time": null | {"calendar": "calendar" | "fiscal", "year": 2025, "quarter": null | 1-4, "month": null | 1-12}
              | {"start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD"} | {"last_n_days": 30},
  "time_grain": null | "year" | "quarter" | "month",  // a trend over time
  "time_calendar": "calendar" | "fiscal",             // only with time_grain
  "order": null | "desc" | "asc",                     // ranking ("top N" = desc)
  "limit": null | <integer>
}
If the ontology can't answer the question as asked, return instead:
{"measure": null, "gap": "concept" | "shape", "missing": "<what is missing, a few words>", "reason": "<one sentence>"}
- "concept": the question needs a measure, dimension or relationship the catalog does not define
  (e.g. revenue by warehouse, payment amounts by payment method).
- "shape": every concept exists, but the question needs a kind of query a single plan can't express:
  """ + "; ".join(SHAPES) + """.
Never substitute a different measure, dimension or question."""


def extract_plan(text: str) -> dict:
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    raw = m.group(1) if m else None
    if raw is None:
        s, e = (text or "").find("{"), (text or "").rfind("}")
        raw = text[s:e + 1] if s >= 0 and e > s else ""
    raw = re.sub(r"//[^\n]*", "", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise PlanError(f"plan is not valid JSON: {e}") from None
