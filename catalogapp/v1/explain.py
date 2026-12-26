"""Text form of the query plan, in the style of a DBMS ``EXPLAIN ANALYZE``.

The data comes from ``run.build_explain``: the operators of the mother's
algebra as a tree, and under every BGP its components, the rows each site
contributed, the merged size and the joins that rebuild the BGP.
"""


def _short(digest):
    return digest[:8] if digest else "-"


def _mult(size):
    return f"{size['bindings']} bindings" + (f" x{size['multiplicity']}" if size["multiplicity"] != size["bindings"] else "")


def render_text(ex):
    lines = ["QUERY PLAN  (hdn-components v1)"]
    used, total = len(ex["used"]), len(ex["endpoints"])
    lines.append(f"  mother sha256 {_short(ex['query_sha256'])}   endpoints used {used}/{total}")
    for e in ex["endpoints"]:
        extra = (f"  {e['bytes']} B  tuples {e['tuples']}  memberships {e['memberships']}"
                 if e["status"] != "unreachable" else "")
        note = f"  ({e['detail']})" if e["detail"] else ""
        lines.append(f"    {e['name']:<24} {e['status']:<17} {e['elapsed_ms']:>6} ms{extra}{note}")
    if ex.get("context"):
        c = ex["context"]
        lines.append(f"  context  catalog {_short(c['catalog_sha256'])}  ontology {_short(c['ontology_sha256'])}"
                     f"  profile {_short(c['profile_sha256'])}  planner v{c['planner_version']}")
    plan = ex.get("plan")
    if plan is None:
        lines.append("  plan     none (" + (ex.get("error") or "no usable endpoint") + ")")
        return "\n".join(lines)
    lines.append(f"  plan     {_short(plan['plan_sha256'])}  {plan['algebra_version']}")
    bgps = {b["id"]: b for b in plan["bgps"]}
    merge = {m["component"]: m for m in ex["merge"]}
    joins = {j["bgp"]: j for j in ex["joins"]}
    lines.append("")
    lines.append("  Central evaluates the algebra of the mother over the rebuilt relations:")
    for op in ex["algebra"]:
        pad = "    " + "  " * op["depth"]
        if op["op"] != "BGP":
            lines.append(f"{pad}-> {op['op']}" + (f" {op['detail']}" if op["detail"] else ""))
            continue
        b = bgps.get(op["detail"])
        if b is None:
            continue
        j = joins.get(b["id"])
        head = f"{pad}-> BGP {b['id']}"
        if j:
            head += f"   rebuilt: {j['rows']} rows, multiplicity {j['multiplicity']}, {j['ms']} ms"
        lines.append(head)
        for comp in b["components"]:
            m = merge.get(comp["id"])
            lines.append(f"{pad}       component {comp['id']}  [{comp['merge_mode']}]  vars "
                         + (" ".join("?" + v for v in comp["vars"]) or "(none: unit tuple)"))
            for a in comp["atoms"]:
                lines.append(f"{pad}         {a['id']}  {a['text']}")
            if m:
                parts = ", ".join(f"{s}: {_mult(sz)}" for s, sz in m["per_site"].items()) or "no endpoint"
                lines.append(f"{pad}         from sites  {parts}")
                lines.append(f"{pad}         merged      {_mult(m['merged'])}")
        if j:
            for st in j["steps"]:
                if "marginalise" in st:
                    lines.append(f"{pad}       drop {' '.join('?' + v for v in st['dropped'])} from {st['marginalise']}"
                                 f" before the join (multiplicities added): {st['from_rows']} -> {st['rows']} rows")
                    continue
                on = " ".join("?" + v for v in st["on"]) or "-"
                lines.append(f"{pad}       {st['kind']} + {st['with']} on {on} -> {st['rows']} rows"
                             f" (multiplicity {st['multiplicity']})")
    t = ex["timings"]
    lines.append("")
    parts = [f"dispatch {t.get('dispatch_ms', 0)} ms"]
    for key, label in (("merge_ms", "merge"), ("algebra_ms", "algebra")):
        if key in t:
            parts.append(f"{label} {t[key]} ms")
    parts.append(f"total {t.get('total_ms', 0)} ms")
    if "expanded_rows" in t:
        parts.append(f"rows given to the evaluator {t['expanded_rows']}" + (" (weighted: multiplicities kept as counts)" if t.get("weighted") else ""))
    lines.append("  timing   " + "   ".join(parts))
    if ex.get("result"):
        r = ex["result"]
        lines.append(f"  result   {r['form']}  {r['total_rows']} row{'s' if r['total_rows'] != 1 else ''}"
                     + (f" in {r['distinct_rows']} groups of identical rows" if r['distinct_rows'] != r['total_rows'] else ""))
    for c in ex.get("caveats", []):
        lines.append(f"  note     {c}")
    if ex.get("error"):
        lines.append(f"  error    {ex['error']}")
    return "\n".join(lines)
