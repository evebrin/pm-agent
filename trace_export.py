"""Trace exporter for the Agent Process view: a finished run as an ordered list of events.

    python trace_export.py --run-id <id>            # writes ui/traces/<id>.json and refreshes ui/traces/index.json
    python trace_export.py --run-id <id> --sample   # also writes ui/traces/sample.js (works from file://, no PDI)
    python trace_export.py --check <id>             # validate the trace and compare its counts with reports/<id>.json

Inputs, all local and read-only: runs/<id>.json (the run context: every gate decision with its time),
runs/<id>_answer_key.json (for the detection drill-down's answer-key toggle and scoring only) and
reports/<id>.json (the numbers the Reporting Agent computed from the PDI). The 60-day incident history for
the detection drill-down is rebuilt from the run's seed with the Synthetic Data Agent's own plan; the rebuild is
accepted only if it reproduces every answer-key incident number. No PDI call, no credential, no write
outside ui/traces/.

Timestamps: gate decisions, articles, implementation and verification carry the times the run recorded
(`exact: true`). The run does not record when the agents themselves ran (detection, analysis, drafting, the
report), so those events are placed just before the decision they led to and marked `exact: false`.
"""
import argparse
import json
import random
import sys
from datetime import datetime, timedelta, timezone

import config
import synthetic_data_agent as sda

UI = config.ROOT / "ui"
TRACES = UI / "traces"
REPORTS = config.ROOT / "reports"
SCHEMA = "pm-agent-trace/1"

# node id -> static description for the node detail panel (what it does, its inputs and outputs, tables, method)
NODES = [
    {"id": "synthetic", "kind": "step", "label": "Synthetic Data", "agent": "synthetic_data_agent",
     "does": "Seeds groups, users, CIs and ~200 incidents over 60 days: four planted recurring patterns (a-d), "
             "one red herring (e) and background noise. Writes the hidden answer key.",
     "inputs": "seed", "outputs": "tagged records on the PDI; runs/<id>_answer_key.json",
     "reads": [], "writes": ["sys_user_group", "sys_user", "sys_user_grmember", "cmdb_ci_*", "incident"],
     "method": "seeded random plan (random.Random(seed)); runs as admin for seeding"},
    {"id": "detect", "kind": "step", "label": "Problem Detection", "agent": "detection_agent",
     "does": "Groups the run's incidents by CI or service, keeps groups with enough incidents in a short window, "
             "clusters each group by text and scores the clusters into problem candidates.",
     "inputs": "the run's incidents", "outputs": "candidates with confidence, score and incidents",
     "reads": ["incident", "cmdb_ci"], "writes": [],
     "method": f"{config.DETECT_MIN_INCIDENTS}+ incidents in {config.DETECT_WINDOW_DAYS} days on one CI or service; "
               f"TF-IDF cosine to the cluster centroid (members below {config.DETECT_MIN_SIMILARITY} dropped); "
               "confidence from cohesion and purity; score = frequency, impact, affected users"},
    {"id": "gate1", "kind": "gate", "label": "Gate 1: is this a problem?", "agent": "human",
     "does": "A person approves, rejects, merges or edits each candidate. Approved candidates become problem "
             "records with their incidents linked.",
     "inputs": "candidate, score, incidents", "outputs": "problem (PRB), incident.parent links",
     "reads": [], "writes": ["problem", "incident (parent; closed incidents via admin)"],
     "choices": ["approve", "reject", "merge into", "edit"]},
    {"id": "rca", "kind": "step", "label": "Root Cause Analysis", "agent": "rca_agent",
     "does": "Gathers evidence (linked incidents and work notes, CI attributes, similar CIs, changes on the CI, "
             "time profile) and proposes a root cause and workaround with a confidence.",
     "inputs": "problem and its linked incidents", "outputs": "root cause, workaround, evidence, confidence",
     "reads": ["incident", "cmdb_ci", "change_request"], "writes": [],
     "method": "5 Whys, or Kepner-Tregoe is / is not when the evidence spans categories; LLM with a "
               "rule-based fallback; citations checked against the linked incidents"},
    {"id": "gate2", "kind": "gate", "label": "Gate 2: accept root cause?", "agent": "human",
     "does": "A person accepts, edits, sends back or rejects each analysis. Accepted causes are written to the "
             "problem, which moves New → Assess → Root Cause Analysis.",
     "inputs": "the analysis", "outputs": "cause_notes, workaround, problem state",
     "reads": [], "writes": ["problem (via the state API)"], "choices": ["accept", "edit", "send back", "reject"]},
    {"id": "knowledge", "kind": "step", "label": "Known Error & KB", "agent": "knowledge_agent",
     "does": "Writes a Known Error article from the accepted cause and workaround only, publishes it, marks the "
             "problem as a known error and posts the workaround on its open incidents.",
     "inputs": "accepted cause notes and workaround", "outputs": "published KB article",
     "reads": ["problem", "kb_knowledge_base"], "writes": ["kb_knowledge (Known Error template)", "problem", "incident"],
     "method": "LLM rewording with a template fallback; no gate (it restates what Gate 2 accepted)"},
    {"id": "change", "kind": "step", "label": "Change Request", "agent": "change_agent",
     "does": "Drafts a Normal change for the permanent fix. The change is not created until Gate 3 approves it.",
     "inputs": "problem with a known error", "outputs": "change draft (fix, plans, risk)",
     "reads": ["problem", "cmdb_ci"], "writes": [], "method": "LLM draft with a template fallback"},
    {"id": "gate3", "kind": "gate", "label": "Gate 3: approve change?", "agent": "human",
     "does": "A person approves, edits or rejects the draft. Approval creates the change, links it to the problem "
             "(Fix in Progress) and records the decision on the change's approval rows.",
     "inputs": "change draft", "outputs": "change (CHG), approvals",
     "reads": [], "writes": ["change_request", "problem (rfc, fix notes)", "sysapproval_approver (admin)"],
     "choices": ["approve and create", "edit", "reject"]},
    {"id": "implement", "kind": "step", "label": "Implement", "agent": "change_agent",
     "does": "Simulates implementation: Scheduled → Implement → Review → Closed (Successful).",
     "inputs": "approved change", "outputs": "change closed successful", "reads": ["change_request"],
     "writes": ["change_request"], "method": "part of the change step in the code; shown on its own here"},
    {"id": "verify", "kind": "step", "label": "Verification window", "agent": "change_agent + synthetic_data_agent",
     "does": "Seeds the incidents of a post-change window, then checks each problem for recurrence: new "
             "incidents on its CI or service, in its main subcategories, textually similar to its own.",
     "inputs": "changed problems", "outputs": "clean or recurred, with the similar incidents",
     "reads": ["incident"], "writes": ["incident (window seeding)"],
     "method": "window covers at least 14 days and the pattern's next expected occurrence; TF-IDF similarity"},
    {"id": "gate4", "kind": "gate", "label": "Gate 4: close problem?", "agent": "human",
     "does": "A person closes the problem (Resolved → Closed, open incidents resolved) or keeps it open. Closing "
             "despite a recurrence is recorded as an override.",
     "inputs": "verification result", "outputs": "problem closed or kept open",
     "reads": [], "writes": ["problem", "incident"], "choices": ["close", "close (override)", "edit notes", "keep open"]},
    {"id": "report", "kind": "step", "label": "Reporting", "agent": "reporting_agent",
     "does": "Recomputes every number from the PDI and scores the run against the answer key.",
     "inputs": "the run tag, the answer key", "outputs": "reports/<id>.md and reports/<id>.json",
     "reads": ["problem", "incident", "kb_knowledge", "change_request", "sys_audit (admin, read-only)"], "writes": [],
     "method": "detection precision and recall, RCA accuracy, time in state"},
]
ORDER = [n["id"] for n in NODES]
# edges: (from, to, label, kind) kind = main | alt (a conditional path)
EDGES = [("synthetic", "detect", "", "main"), ("detect", "gate1", "candidates", "main"),
         ("gate1", "rca", "approve", "main"), ("gate1", "end_rejected", "reject", "alt"),
         ("gate1", "gate1", "merge", "alt"),
         ("rca", "gate2", "analysis", "main"), ("gate2", "knowledge", "accept", "main"),
         ("gate2", "rca", "send back", "alt"), ("gate2", "end_rejected", "reject", "alt"),
         ("knowledge", "change", "known error", "main"), ("change", "gate3", "draft", "main"),
         ("gate3", "implement", "approve", "main"), ("gate3", "end_rejected", "reject", "alt"),
         ("implement", "verify", "", "main"), ("verify", "gate4", "", "main"),
         ("gate4", "report", "close", "main"), ("gate4", "end_open", "keep open", "alt")]


def _t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _iso(t):
    return t.astimezone(timezone.utc).isoformat()


def history(ctx, key):
    """The 60-day incident history rebuilt from the seed: [{number, ci, day, date, pattern}], plus the `now` used.

    The seeding time is not stored; it is a few minutes after the run id's time. A candidate `now` is accepted
    only if the plan numbers every answer-key incident exactly as the PDI did."""
    start = datetime.strptime(ctx["run_id"], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    want = {p: v["incidents"] for p, v in key["patterns"].items()}
    ci_names = {c[0]: c[2] for c in sda.CIS}
    for s in range(0, 900, 15):
        now = start + timedelta(seconds=s)
        plan = sda._plan(random.Random(ctx["seed"]), now)
        nums = [f"INC{10000 + n:07d}" for n in range(1, len(plan) + 1)]
        got = {}
        for n, it in zip(nums, plan):
            got.setdefault(it["pattern"], []).append(n)
        if all(got.get(p) == v for p, v in want.items()):
            break
    else:
        raise SystemExit("[trace] the seed does not reproduce the answer key's incident numbers; cannot rebuild the history")
    first = now - timedelta(days=sda.DAYS)
    rows = []
    for n, it in zip(nums, plan):
        p = it["pattern"]
        ci = (sda.PATTERNS[p]["ci"] if p in sda.PATTERNS else "sp_web_01" if p == "e" else sda.NOISE[it["noise"]][2])
        rows.append({"number": n, "ci": ci_names.get(ci, "") if ci else "", "day": (it["opened"] - first).days,
                     "date": it["opened"].strftime("%Y-%m-%d"), "pattern": p})
    return rows, now, first


def export(run_id):
    ctx = config.load_context(run_id)
    key = json.loads((config.RUNS_DIR / f"{run_id}_answer_key.json").read_text())
    rep_path = REPORTS / f"{run_id}.json"
    report = json.loads(rep_path.read_text()) if rep_path.exists() else {}
    det = ctx.get("detection", {})
    cands = {c["id"]: c for c in det.get("candidates", [])}
    prb_of = {p["candidate"]: p["number"] for p in det.get("problems", [])}
    cand_of = {v: k for k, v in prb_of.items()}
    pattern_of = {v["problem"]: k for k, v in (report.get("detection", {}).get("patterns") or {}).items() if v.get("problem")}
    log = ctx.get("log", [])
    events = []

    def ev(t, node, agent, case, decision, records, summary, exact=True, **details):
        events.append({"timestamp": _iso(t), "exact": exact, "node": node, "agent": agent, "case_id": case,
                       "decision": decision, "records": [r for r in records if r.get("number")], "summary": summary,
                       "details": details})

    def inc(nums):
        return [{"table": "incident", "number": n} for n in nums]

    run_start = datetime.strptime(run_id, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    syn = ctx.get("synthetic", {})
    counts = syn.get("counts", {})
    ev(run_start, "synthetic", "synthetic_data_agent", None, "seeded", [],
       f"Seeded {counts.get('incident', 0)} incidents, {counts.get('sys_user', 0)} users, "
       f"{sum(v for k, v in counts.items() if k.startswith('cmdb_ci'))} CIs (seed {ctx['seed']}).",
       counts=counts, pattern_sizes=syn.get("pattern_sizes", {}))

    g1 = [e for e in log if str(e.get("gate")) == "1"]
    t_detect = min((_t(e["at"]) for e in g1), default=run_start) - timedelta(seconds=30)
    for c in cands.values():
        ev(t_detect, "detect", "detection_agent", c["id"], f"candidate · {c['confidence']}", inc(c["incidents"]),
           f"{c['id']}: {c['incident_count']} incidents on {c['where']}, peak {c['peak_14d']} in 14 days, "
           f"confidence {c['confidence']}, score {c['score']:.2f}.", exact=False,
           title=c["title"], where=c["where"], cohesion=c["cohesion"], purity=c["purity"], score=c["score"],
           score_parts=c.get("score_parts"), peak_14d=c["peak_14d"], affected_users=c.get("affected_users"))

    def gate_agent(e):
        return f"human: {e['by']}" + (" (auto-approve rehearsal)" if e.get("auto") else "")

    for e in log:
        gate, at = str(e.get("gate", "")), _t(e["at"]) if e.get("at") else run_start
        prb = e.get("problem")
        case = e.get("candidate") or cand_of.get(prb)
        if gate == "1":
            c = cands.get(e["candidate"], {})
            recs = ([{"table": "problem", "number": prb}] + inc(c.get("incidents", []))) if prb else []
            ev(at, "gate1", gate_agent(e), case, e["decision"], recs,
               f"Gate 1 {e['decision']} {e['candidate']}" + (f": problem {prb} opened, "
               f"{sum((e.get('linked') or {}).values())} incidents linked." if prb else ": no problem opened."),
               linked=e.get("linked"), edits=e.get("changes"), reason=e.get("reason", ""))
        elif gate == "2":
            r = ctx.get("rca", {}).get("results", {}).get(prb, {})
            ev(at - timedelta(seconds=1), "rca", "rca_agent", case, f"analysed · {e.get('confidence')}",
               [{"table": "problem", "number": prb}] + inc(r.get("evidence", [])),
               f"{prb}: {r.get('method')} ({r.get('engine', e.get('engine'))}), confidence {r.get('confidence')}. "
               f"{(r.get('root_cause') or '')[:220]}", exact=False, method=r.get("method"),
               method_reason=r.get("method_reason"), root_cause=r.get("root_cause"), workaround=r.get("workaround"),
               whys=r.get("whys"), is_is_not=r.get("is_is_not"), confidence_reason=r.get("confidence_reason"))
            ev(at, "gate2", gate_agent(e), case, e["decision"], [{"table": "problem", "number": prb}],
               f"Gate 2 {e['decision'].replace('_', ' ')} for {prb}" + (f": problem moved to {e['states'][-1]}." if e.get("states") else "."),
               confidence=e.get("confidence"), engine=e.get("engine"), edits=e.get("changes"), reason=e.get("reason", ""))
        elif e.get("article"):
            ev(at, "knowledge", e.get("by", "knowledge_agent"), case, "published" if e.get("published") else "draft",
               [{"table": "kb_knowledge", "number": e["article"]}, {"table": "problem", "number": prb}],
               f"Known error article {e['article']} {'published' if e.get('published') else 'left in draft'} for {prb}.",
               open_incidents_noted=(ctx.get("knowledge", {}).get("articles", {}).get(prb, {}) or {}).get("open_incidents_noted"))
        elif gate == "3":
            ch = ctx.get("change", {}).get("problems", {}).get(prb, {})
            ev(at - timedelta(seconds=1), "change", "change_agent", case, f"draft · risk {ch.get('risk')}",
               [{"table": "problem", "number": prb}],
               f"Change draft for {prb}: {(ch.get('fix_summary') or '')[:200]}", exact=False,
               fix_summary=ch.get("fix_summary"), risk=ch.get("risk"), engine=ch.get("engine"))
            ev(at, "gate3", gate_agent(e), case, e["decision"],
               [{"table": "change_request", "number": e.get("change")}, {"table": "problem", "number": prb}],
               f"Gate 3 {e['decision']} for {prb}" + (f": change {e['change']} created; approval rounds "
               + ", ".join(f"{a['round']} ({a.get('approver')})" for a in e.get("approvals") or []) + "." if e.get("change") else "."),
               approvals=e.get("approvals"), edits=e.get("changes"), reason=e.get("reason", ""))
            if ch.get("work_start"):
                ev(_t(ch["work_start"]), "implement", "change_agent", case, "closed successful",
                   [{"table": "change_request", "number": ch.get("change")}],
                   f"{ch.get('change')} implemented: Scheduled → Implement → Review → Closed (Successful).",
                   work_start=ch.get("work_start"), work_end=ch.get("work_end"))
        elif gate == "4":
            cl = ctx.get("closure", {}).get("problems", {}).get(prb, {})
            v = cl.get("verification") or {}
            similar = [s["number"] for s in v.get("similar") or []]
            ev(_t(v["start"]) if v.get("start") else at - timedelta(seconds=1), "verify", "change_agent", case,
               "clean" if v.get("clean") else "recurred", [{"table": "problem", "number": prb}] + inc(similar),
               f"{prb}: {v.get('window_incidents', '?')} incidents in the window "
               f"{(v.get('start') or '')[:10]} to {(v.get('end') or '')[:10]}; "
               + ("none similar." if v.get("clean") else f"similar: {', '.join(similar) or 'see details'}."),
               similar=v.get("similar"), on_ci_or_service=v.get("on_ci_or_service"), window_end=v.get("end"))
            decision = "close (override)" if e.get("override") else e["decision"]
            ev(at, "gate4", gate_agent(e), case, decision,
               [{"table": "problem", "number": prb}] + inc(e.get("incidents_resolved") or []),
               f"Gate 4 {decision.replace('_', ' ')} for {prb}" + (f": {e['override']}" if e.get("override") else "")
               + (f"; {len(e['incidents_resolved'])} open incidents resolved." if e.get("incidents_resolved") else "."),
               close_notes=e.get("close_notes"), override=e.get("override"), reason=e.get("reason", ""), clean=e.get("clean"))

    last = max((_t(e["timestamp"]) for e in events), default=run_start)
    if report:
        ev(last + timedelta(seconds=30), "report", "reporting_agent", None, "written", [],
           f"Report: {report.get('known_errors')} known errors, {report.get('changes', {}).get('closed_successful')} changes "
           f"closed successful, {report.get('closure', {}).get('closed')} problems closed.", exact=False)

    # order: time, then the workflow's stage order (events placed at the same estimated time)
    events.sort(key=lambda e: (e["timestamp"], ORDER.index(e["node"])))
    prev = {}
    for i, e in enumerate(events, 1):
        e["seq"] = i
        e["from_node"] = prev.get(e["case_id"]) if e["case_id"] else None
        if e["case_id"]:
            prev[e["case_id"]] = e["node"]

    cases = []
    for cid, c in cands.items():
        prb = prb_of.get(cid)
        mine = [e for e in events if e["case_id"] == cid]
        last_dec = mine[-1] if mine else {}
        outcome = {"gate1": "rejected at Gate 1", "gate2": "stopped at Gate 2", "gate3": "stopped at Gate 3"}.get(last_dec.get("node"))
        if last_dec.get("node") == "gate4":
            outcome = "kept open" if last_dec["decision"] == "keep_open" else (
                "closed (override)" if "override" in last_dec["decision"] else "closed")
        chain = []
        for e in mine:
            for r in e["records"]:
                if r["table"] != "incident" and r not in chain:
                    chain.append(r)
        cases.append({"id": cid, "where": c["where"], "ci": c["where"].split(" / ")[0], "title": c["title"],
                      "problem": prb, "pattern": pattern_of.get(prb), "incidents": c["incidents"],
                      "chain": chain, "outcome": outcome or "in progress"})

    rows, seeded_at, first = history(ctx, key)
    in_cand = {n: cid for cid, c in cands.items() for n in c["incidents"]}
    for r in rows:
        r["candidate"] = in_cand.get(r["number"])
    pats = (report.get("detection") or {}).get("patterns") or {}
    planted = [p for p in pats.values() if p.get("planted")]
    summary = {
        "incidents_analyzed": report.get("incidents_total", counts.get("incident")),
        "problems_opened": len(det.get("problems", [])),
        "precision": round(sum(p["precision"] for p in planted) / len(planted), 2) if planted else None,
        "recall": round(sum(p["recall"] for p in planted) / len(planted), 2) if planted else None,
        "planted_found": f"{(report.get('detection') or {}).get('planted_found')}/{(report.get('detection') or {}).get('planted_total')}",
        "decoy_raised": (report.get("detection") or {}).get("decoy_raised"),
        "rca_accuracy": f"{(report.get('rca') or {}).get('matched')}/{(report.get('rca') or {}).get('planted_total')}",
        "kb_articles": (report.get("articles") or {}).get("published"),
        "changes": (report.get("changes") or {}).get("raised"),
        "changes_closed_successful": (report.get("changes") or {}).get("closed_successful"),
        "problems_closed": (report.get("closure") or {}).get("closed"),
        "problems_open": (report.get("closure") or {}).get("open"),
        "source": f"reports/{run_id}.json (computed from the PDI by the Reporting Agent)" if report else "run file only",
    }
    return {
        "schema": SCHEMA, "run_id": run_id, "tag": ctx["tag"], "seed": ctx["seed"],
        "exported_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "nodes": NODES, "edges": [{"from": a, "to": b, "label": lab, "kind": k} for a, b, lab, k in EDGES],
        "events": events, "cases": cases, "summary": summary,
        "detection": {"min_incidents": config.DETECT_MIN_INCIDENTS, "window_days": config.DETECT_WINDOW_DAYS,
                      "first_day": first.strftime("%Y-%m-%d"), "days": sda.DAYS, "seeded_at": _iso(seeded_at),
                      "incidents": rows,
                      "answer_key": {p: {"title": v["title"], "ci": v["ci"], "expect_problem": v["expect_problem"]}
                                     for p, v in key["patterns"].items()}},
    }


REQUIRED = ("seq", "timestamp", "node", "agent", "case_id", "decision", "records", "summary")


def check(trace, report):
    """Problems found in the trace; an empty list passes."""
    bad = []
    ids = {n["id"] for n in trace["nodes"]}
    seqs = [e["seq"] for e in trace["events"]]
    if seqs != list(range(1, len(seqs) + 1)):
        bad.append("seq is not 1..n")
    for e in trace["events"]:
        if any(k not in e for k in REQUIRED):
            bad.append(f"event {e.get('seq')} misses {[k for k in REQUIRED if k not in e]}")
        if e["node"] not in ids:
            bad.append(f"event {e['seq']}: unknown node {e['node']}")
        if any(set(r) != {"table", "number"} for r in e["records"]):
            bad.append(f"event {e['seq']}: malformed record")
    ts = [e["timestamp"] for e in trace["events"]]
    if ts != sorted(ts):
        bad.append("events are not in time order")
    if not report:
        return bad + ["no reports/<id>.json to compare counts with"]
    ev = trace["events"]
    n = lambda node, pred=lambda e: True: sum(1 for e in ev if e["node"] == node and pred(e))  # noqa: E731
    pairs = [
        ("problems opened", n("gate1", lambda e: e["decision"] == "approve"), len(report.get("problems", []))),
        ("KB articles published", n("knowledge", lambda e: e["decision"] == "published"), report["articles"]["published"]),
        ("changes raised", n("gate3", lambda e: e["decision"] == "approve"), report["changes"]["raised"]),
        ("changes implemented", n("implement"), report["changes"]["closed_successful"]),
        ("problems closed", n("gate4", lambda e: e["decision"].startswith("close")), report["closure"]["closed"]),
        ("problems kept open", n("gate4", lambda e: e["decision"] == "keep_open"), report["closure"]["open"]),
        ("history + window incidents", len(trace["detection"]["incidents"])
         + len(config.load_context(trace["run_id"])["synthetic"]["post_change"]["incidents"]), report["incidents_total"]),
    ]
    for p in report.get("problems", []):
        chain = next((c["chain"] for c in trace["cases"] if c["problem"] == p["number"]), [])
        nums = {r["number"] for r in chain}
        for k in ("article", "change"):
            if p.get(k) and p[k] not in nums:
                bad.append(f"{p['number']}: {k} {p[k]} missing from its chain")
    for what, got, want in pairs:
        if got != want:
            bad.append(f"{what}: trace {got}, report {want}")
    return bad, pairs


def write(run_id, sample=False):
    trace = export(run_id)
    TRACES.mkdir(parents=True, exist_ok=True)
    (TRACES / f"{run_id}.json").write_text(json.dumps(trace, indent=1))
    index = sorted(p.stem for p in TRACES.glob("*.json") if p.stem != "index")
    (TRACES / "index.json").write_text(json.dumps({"traces": index}, indent=1))
    if sample:   # loadable with a <script> tag, so the page works when opened straight from disk
        (TRACES / "sample.js").write_text("window.SAMPLE_TRACE = " + json.dumps(trace) + ";\n")
    return trace


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run-id")
    g.add_argument("--check", metavar="RUN_ID")
    ap.add_argument("--sample", action="store_true", help="also write ui/traces/sample.js")
    a = ap.parse_args()
    run_id = a.run_id or a.check
    if a.run_id:
        t = write(run_id, a.sample)
        print(f"[trace] ui/traces/{run_id}.json: {len(t['events'])} events, {len(t['cases'])} cases, "
              f"{len(t['detection']['incidents'])} history incidents")
    path = TRACES / f"{run_id}.json"
    if not path.exists():
        sys.exit(f"[trace] no {path.relative_to(config.ROOT)}; run --run-id first")
    trace = json.loads(path.read_text())
    rep = REPORTS / f"{run_id}.json"
    result = check(trace, json.loads(rep.read_text()) if rep.exists() else {})
    bad, pairs = result if isinstance(result, tuple) else (result, [])
    for what, got, want in pairs:
        print(f"  {what:28} trace {got:>4}   report {want:>4}   {'OK' if got == want else 'MISMATCH'}")
    print(f"[trace] {'TRACE OK' if not bad else 'TRACE FAILED: ' + '; '.join(bad)}")
    sys.exit(0 if not bad else 1)


if __name__ == "__main__":
    main()
