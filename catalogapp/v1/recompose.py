"""Global recomposition for the hdn-components v1 protocol.

Endpoints answer with the solutions of the *components* of the mother query
(``catalogapp/hdn_components.py`` is the contract). Central

1. merges the contributions of the sites component by component, according to
   the ``merge_mode`` of the plan (``merge_sites``);
2. rebuilds the relation of every BGP by joining its components on the shared
   variables, multiplying the multiplicities (``bgp_relation``);
3. evaluates the rest of the algebra of the mother (FILTER, BIND, OPTIONAL,
   sub-queries, aggregates, DISTINCT, ORDER BY, slice) on those relations
   (``evaluate``), with the SPARQL semantics of RDFLib; a single BGP under
   filters, aggregates and DISTINCT is evaluated on weighted rows instead of
   expanded copies (``weighted``).

Nothing is truncated: when a limit would be exceeded the evaluation stops with
``TooLarge`` instead of dropping rows.

Every step records what it did (sizes, join order, timings) so that the
inspector can show it like the plan of a DBMS.
"""
import contextlib
import time
from collections import Counter

from rdflib import BNode, Graph, Literal, URIRef, Variable
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.evaluate import evalQuery
from rdflib.plugins.sparql.parser import parseQuery
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.processor import SPARQLResult

from .. import hdn_components as hc
from . import weighted

DEFAULT_MAX_JOIN_ROWS = 2_000_000       # distinct rows produced by one join
DEFAULT_MAX_EXPANDED_ROWS = 1_000_000   # rows handed to the SPARQL evaluator


class TooLarge(Exception):
    """A configured limit would have been exceeded: no partial result is given."""


# --- merge between sites ------------------------------------------------------

def _size(relation):
    return {"bindings": len(relation), "multiplicity": sum(relation.values())}


def merge_sites(plan, contributions):
    """Merge the contributions of the sites.

    ``contributions`` is a list of ``(site_name, Decoded)`` whose plans agree.
    Returns ``(relations, report)``: ``relations`` maps each component id to a
    ``Counter`` of bindings; ``report`` has one entry per component with the
    size contributed by each site and the size after the merge.

    ``site_unique_bag``: the multiplicities of equal bindings add up across
    sites. ``global_witness_set``: copies of the same witness, identified by
    the complete RDF terms, count once.
    """
    relations, report = {}, []
    for comp in plan["components"]:
        cid = comp["id"]
        merged = Counter()
        per_site = {}
        for name, dec in contributions:
            rel = dec.relations.get(cid, Counter())
            per_site[name] = _size(rel)
            if comp["merge_mode"] == "site_unique_bag":
                merged.update(rel)
            else:
                for binding in rel:
                    merged[binding] = 1
        relations[cid] = merged
        report.append({"component": cid, "merge_mode": comp["merge_mode"], "vars": comp["vars"],
                       "per_site": per_site, "merged": _size(merged)})
    return relations, report


# --- join of the components of a BGP -----------------------------------------

def _hash_join(rel_a, vars_a, rel_b, vars_b, max_rows):
    shared = [v for v in vars_a if v in vars_b]
    vars_out = vars_a + [v for v in vars_b if v not in vars_a]
    ia = [vars_a.index(v) for v in shared]
    ib = [vars_b.index(v) for v in shared]
    extra = [i for i, v in enumerate(vars_b) if v not in vars_a]
    index = {}
    for rb, nb in rel_b.items():
        index.setdefault(tuple(rb[i] for i in ib), []).append((rb, nb))
    out = Counter()
    for ra, na in rel_a.items():
        for rb, nb in index.get(tuple(ra[i] for i in ia), ()):
            out[ra + tuple(rb[i] for i in extra)] += na * nb
        if len(out) > max_rows:
            raise TooLarge(f"a join produced more than {max_rows} distinct rows")
    return out, vars_out, shared


def _marginalise(rel, vars_, keep_vars):
    """``rel`` without the variables not in ``keep_vars``: equal rows merge and their multiplicities add up."""
    if len(keep_vars) == len(vars_):
        return rel, vars_
    idx = [vars_.index(v) for v in keep_vars]
    out = Counter()
    for row, n in rel.items():
        out[tuple(row[i] for i in idx)] += n
    return out, keep_vars


def bgp_relation(plan, relations, bgp_id, max_rows=DEFAULT_MAX_JOIN_ROWS, needed=None):
    """``(relation, vars, steps)`` of a BGP: the join of its components.

    A BGP without components is the unit relation (one empty solution); a
    component without variables holds the unit vector with its multiplicity,
    so it scales the others without adding columns. Components are joined
    smallest first, always preferring one that shares a variable with what is
    already joined (a cross product only when nothing is connected).
    """
    comps = [c for c in plan["components"] if c["bgp_id"] == bgp_id]
    pending = [(c["id"], list(c["vars"]), relations[c["id"]]) for c in comps]
    steps = []
    if needed is not None:
        # variables used by no one else than their own component are not needed: add their rows up before the join
        reduced = []
        for i, (cid, vars_, rel) in enumerate(pending):
            others = {v for j, (_c, vs, _r) in enumerate(pending) if j != i for v in vs}
            keep = [v for v in vars_ if v in needed or v in others]
            rel2, vars2 = _marginalise(rel, vars_, keep)
            if len(vars2) != len(vars_):
                steps.append({"marginalise": cid, "dropped": [v for v in vars_ if v not in vars2],
                              "rows": len(rel2), "from_rows": len(rel)})
            reduced.append((cid, vars2, rel2))
        pending = reduced
    if not pending:
        return Counter({(): 1}), [], steps
    pending.sort(key=lambda x: len(x[2]))
    cid, vars_, rel = pending.pop(0)
    joined = [cid]

    def eliminate(rel, vars_):
        """Drop the variables nobody needs any more (not above the BGP, not in a component still to join)."""
        if needed is None:
            return rel, vars_
        later = {v for _c, vs, _r in pending for v in vs}
        keep = [v for v in vars_ if v in needed or v in later]
        rel2, vars2 = _marginalise(rel, vars_, keep)
        if len(vars2) != len(vars_):
            steps.append({"marginalise": "+".join(joined), "dropped": [v for v in vars_ if v not in vars2],
                          "rows": len(rel2), "from_rows": len(rel)})
        return rel2, vars2

    rel, vars_ = eliminate(rel, vars_)
    while pending:
        connected = [i for i, (_, v, _r) in enumerate(pending) if set(v) & set(vars_)]
        if needed is not None and connected:
            # fewest new variables first (a component that adds none only filters), then the smallest
            pick = min(connected, key=lambda i: (len(set(pending[i][1]) - set(vars_)), len(pending[i][2])))
        else:
            pick = connected[0] if connected else 0
        ncid, nvars, nrel = pending.pop(pick)
        rel, new_vars, shared = _hash_join(rel, vars_, nrel, nvars, max_rows)
        joined = joined + [ncid]
        steps.append({"join": joined, "with": ncid, "on": shared,
                      "kind": "hash join" if shared else "cross product",
                      "rows": len(rel), "multiplicity": sum(rel.values())})
        rel, vars_ = eliminate(rel, new_vars)
    return rel, vars_, steps


# --- evaluation of the rest of the algebra ------------------------------------

def term_json(t):
    """SPARQL Results JSON form of an RDF term (``None`` stays ``None``)."""
    if t is None:
        return None
    if isinstance(t, URIRef):
        return {"type": "uri", "value": str(t)}
    if isinstance(t, BNode):
        return {"type": "bnode", "value": str(t)}
    if isinstance(t, Literal):
        out = {"type": "literal", "value": str(t)}
        if t.language:
            out["xml:lang"] = t.language
        elif t.datatype:
            out["datatype"] = str(t.datatype)
        return out
    return {"type": "literal", "value": str(t)}


def _result_rows(result, carried=False):
    """Group consecutive identical rows of a SELECT: ``[{"cells": [...], "count": n}]``.

    With ``carried`` every row has its multiplicity in the hidden variable of the weighted evaluation.
    """
    vars_ = list(result.vars)
    shown = [v for v in vars_ if v != weighted.WEIGHT]
    rows = []
    for r in result:
        cells = [term_json(r[v]) for v in shown]
        n = weighted.row_weight(r, vars_) if carried else 1
        if rows and rows[-1]["cells"] == cells:
            rows[-1]["count"] += n
        else:
            rows.append({"cells": cells, "count": n})
    return rows


def _left_hash_join(rel_a, vars_a, rel_b, vars_b, max_rows):
    """``rel_a`` with the matching rows of ``rel_b`` (OPTIONAL): rows without a match stay, the new variables unbound."""
    shared = [v for v in vars_a if v in vars_b]
    extra = [i for i, v in enumerate(vars_b) if v not in vars_a]
    ia = [vars_a.index(v) for v in shared]
    ib = [vars_b.index(v) for v in shared]
    index = {}
    for rb, nb in rel_b.items():
        index.setdefault(tuple(rb[i] for i in ib), []).append((rb, nb))
    out = Counter()
    pad = (None,) * len(extra)
    for ra, na in rel_a.items():
        matches = index.get(tuple(ra[i] for i in ia))
        if matches:
            for rb, nb in matches:
                out[ra + tuple(rb[i] for i in extra)] += na * nb
        else:
            out[ra + pad] += na
        if len(out) > max_rows:
            raise TooLarge(f"a join produced more than {max_rows} distinct rows")
    return out, vars_a + [vars_b[i] for i in extra], shared


def _fold_joins(algebra, leaves, max_rows):
    """Relations of the JOIN and OPTIONAL nodes whose operands are relations, by hash join.

    RDFLib joins by comparing every pair of rows: with tens of thousands of rows on each side that is minutes. ``leaves`` maps
    ``id(BGP node)`` to ``(relation, vars, nullable)``; the result maps ``id(node)`` to the same for every node that could be
    folded: a ``Join`` of two relations, a ``LeftJoin`` of two relations without a condition. Variables that may be unbound on one
    side (the optional part of an inner OPTIONAL) and appear on the other are not joined here: that is left to RDFLib.
    """
    folded = dict(leaves)
    trace = []

    def walk(n):
        if isinstance(n, list):
            for x in n:
                walk(x)
            return
        if not isinstance(n, CompValue) or n.name == "BGP":
            return
        for k in sorted(k for k in n.keys() if k not in hc._SKIP_KEYS):
            walk(n[k])
        if n.name not in ("Join", "LeftJoin"):
            return
        a, b = folded.get(id(n.get("p1"))), folded.get(id(n.get("p2")))
        if a is None or b is None:
            return
        (ra, va, na), (rb, vb, nb) = a, b
        shared = [v for v in va if v in vb]
        if any(v in na or v in nb for v in shared):
            return
        if n.name == "Join":
            out, vars_, _ = _hash_join(ra, va, rb, vb, max_rows)
            nullable = set(na) | set(nb)
        else:
            if n.get("expr") is not None and n["expr"].name != "TrueFilter":
                return
            out, vars_, _ = _left_hash_join(ra, va, rb, vb, max_rows)
            nullable = set(na) | {v for v in vb if v not in va}
        folded[id(n)] = (out, vars_, nullable)
        trace.append({"op": n.name, "on": shared, "rows": len(out), "multiplicity": sum(out.values())})

    walk(algebra)
    return folded, trace


def evaluate(plan, relations, max_join_rows=DEFAULT_MAX_JOIN_ROWS,
             max_expanded_rows=DEFAULT_MAX_EXPANDED_ROWS, use_weights=True):
    """Result of the mother query from the merged component relations.

    Every BGP node of the algebra of ``plan["evaluation_query"]`` is replaced
    by the relation rebuilt from its components; the surrounding operators are
    then evaluated by RDFLib. Returns ``(result, trace)``; ``result`` is
    ``{"form", "vars", "rows", "boolean", "total_rows"}``.

    When the algebra is a single BGP under FILTER / BIND / GROUP BY / aggregates /
    ORDER BY / DISTINCT (``weighted.supported``) the multiplicities are not expanded:
    each binding is handed to the evaluator once, with its multiplicity, and the
    counting operators use it (see ``weighted``). Any other shape expands the copies
    as before. ``use_weights=False`` forces the expansion (the reference path).
    """
    t0 = time.monotonic()
    q = translateQuery(parseQuery(plan["evaluation_query"]))
    nodes = {tuple(path): node for path, node in hc.bgp_nodes(q.algebra)}
    use_weights = use_weights and weighted.supported(q.algebra, len(plan["bgps"]))
    needed = weighted.vars_above(q.algebra) if use_weights else None
    carried = weighted.prepare(q.algebra) if use_weights else False
    trace = {"bgps": [], "expanded_rows": 0, "weighted": use_weights}
    expanded = 0
    leaves = {}
    for b in plan["bgps"]:
        t1 = time.monotonic()
        rel, vars_, steps = bgp_relation(plan, relations, b["id"], max_join_rows, needed)
        trace["bgps"].append({"bgp": b["id"], "vars": vars_, "steps": steps,
                              "rows": len(rel), "multiplicity": sum(rel.values()),
                              "ms": round((time.monotonic() - t1) * 1000, 1)})
        leaves[id(nodes[tuple(b["path"])])] = (rel, vars_, set())
    folded = leaves
    if not use_weights and len(leaves) > 1:
        folded, trace["folded"] = _fold_joins(q.algebra, leaves, max_join_rows)

    def to_rows(rel, vars_):
        nonlocal expanded
        rows = []
        for binding, n in rel.items():
            row = {Variable(v): t for v, t in zip(vars_, binding) if t is not None}
            if use_weights:
                row[weighted.WEIGHT] = weighted.literal_weight(n)
                expanded += 1
                if expanded > max_expanded_rows:
                    raise TooLarge(f"the rebuilt relations exceed {max_expanded_rows} rows")
                rows.append(row)
                continue
            expanded += n
            if expanded > max_expanded_rows:
                raise TooLarge(f"the rebuilt relations exceed {max_expanded_rows} rows "
                               "(multiplicities included)")
            rows += [row] * n
        return rows

    def replace(n):
        """Turn the largest folded subtrees into value tables."""
        if isinstance(n, list):
            for x in n:
                replace(x)
        elif isinstance(n, CompValue):
            if id(n) in folded:
                rel, vars_, _ = folded[id(n)]
                rows = to_rows(rel, vars_)
                n.clear()
                n.name = "ToMultiSet"
                n["p"] = CompValue("values", res=rows)
                return
            for k in sorted(k for k in n.keys() if k not in hc._SKIP_KEYS):
                replace(n[k])

    replace(q.algebra)
    trace["expanded_rows"] = expanded
    t2 = time.monotonic()
    # the evaluation is lazy: the rows must be read while the weighted aggregates are in force
    with weighted.evaluating_weighted() if use_weights else contextlib.nullcontext():
        res = SPARQLResult(evalQuery(Graph(), q, {}, None))
        if res.type == "ASK":
            result = {"form": "ASK", "vars": [], "rows": [], "boolean": bool(res.askAnswer), "total_rows": 1}
        else:
            rows = _result_rows(res, carried)
            result = {"form": "SELECT", "vars": [str(v) for v in res.vars if v != weighted.WEIGHT], "rows": rows,
                      "boolean": None, "total_rows": sum(r["count"] for r in rows)}
    trace["algebra_ms"] = round((time.monotonic() - t2) * 1000, 1)
    trace["total_ms"] = round((time.monotonic() - t0) * 1000, 1)
    return result, trace


# --- reading the algebra, for the inspector ------------------------------------

_SHOWN = {"SelectQuery": "SELECT", "AskQuery": "ASK", "Project": "Project", "Distinct": "Distinct",
          "Reduced": "Reduced", "Slice": "Slice", "OrderBy": "OrderBy", "Group": "Group",
          "AggregateJoin": "AggregateJoin", "Extend": "Extend (BIND)", "Filter": "Filter",
          "LeftJoin": "LeftJoin (OPTIONAL)", "Join": "Join", "Union": "Union", "Minus": "Minus",
          "ToMultiSet": "SubSelect", "BGP": "BGP"}


def algebra_outline(plan):
    """The operators of the mother's algebra, indented, with the BGPs marked.

    Returns ``[{"depth", "op", "detail"}]``. Only pattern-level operators are
    listed; expressions inside FILTER/BIND/aggregates are not expanded.
    """
    algebra = hc.algebra_of(plan["evaluation_query"])
    by_path = {tuple(b["path"]): b["id"] for b in plan["bgps"]}
    out = []

    def detail(node, path):
        if node.name == "BGP":
            return by_path.get(tuple(path), "")
        if node.name == "Project":
            return " ".join("?" + str(v) for v in node.get("PV", []))
        if node.name == "Extend":
            return "?" + str(node.get("var"))
        if node.name == "Slice":
            return f"offset {node.get('start') or 0}, limit {node.get('length')}"
        return ""

    def walk(node, path, depth):
        if isinstance(node, CompValue):
            shown = node.name in _SHOWN
            if shown:
                out.append({"depth": depth, "op": _SHOWN[node.name], "detail": detail(node, path)})
            if node.name == "BGP":
                return
            for key in sorted(k for k in node.keys() if k not in hc._SKIP_KEYS):
                walk(node[key], path + [key], depth + (1 if shown else 0))
        elif isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, path + [i], depth)

    walk(algebra, [], 0)
    return out


def has_non_monotone(plan):
    """True if the algebra has OPTIONAL or MINUS: a missing site can change rows already produced."""
    return any(o["op"].startswith(("LeftJoin", "Minus")) for o in algebra_outline(plan))


def fmt_term(t):
    """Human form of a term of the plan (variable, IRI or literal)."""
    if t["type"] == "var":
        return "?" + t["value"]
    if t["type"] == "uri":
        return "<" + t["value"] + ">"
    s = '"' + t["value"] + '"'
    if t.get("xml:lang"):
        return s + "@" + t["xml:lang"]
    if t.get("datatype"):
        return s + "^^<" + t["datatype"] + ">"
    return s


def fmt_atom(atom):
    return " ".join(fmt_term(t) for t in atom["pattern"])
