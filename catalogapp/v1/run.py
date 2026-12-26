"""Run a mother query through the hdn-components v1 protocol.

``run_v1`` sends the mother to every endpoint, sorts the answers into the ones
that can feed the v1 computation and the ones that cannot (and says why),
checks that the usable endpoints agree on context and plan, rebuilds the global
result with ``recompose`` and returns everything the inspector shows.

Why an answer is not used (``status`` of an endpoint):

``usable``            valid v1 answer, same context and plan as the reference.
``legacy-format``     the historic SPARQL JSON answer (endpoint not on v1).
``invalid``           v1 envelope that fails validation (digest, indices, counts...).
``no-plan``           valid answer with ``plan: null``: the endpoint cannot plan the query.
``context-mismatch``  other catalog, ontology, profile or planner version than the reference.
``plan-mismatch``     same context but a different plan.
``unreachable``       timeout, connection error, HTTP error or a body that is not JSON.
"""
import re
import time
from collections import Counter
from dataclasses import dataclass, field

from django.conf import settings
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery
from rdflib.plugins.sparql.parserutils import CompValue

from .. import hdn_components as hc
from ..dispatch import dispatch_detailed
from ..queries import PROLOGUE
from . import recompose

USABLE = "usable"

# Statuses that mean "this endpoint was left out of the computation".
STATUS_TEXT = {
    "usable": "used",
    "legacy-format": "answers in the historic format: not used by v1",
    "invalid": "invalid v1 answer",
    "no-plan": "cannot plan this query",
    "context-mismatch": "different catalog, ontology or profile",
    "plan-mismatch": "different plan",
    "unreachable": "no answer",
}


@dataclass
class EndpointReport:
    name: str
    url: str = ""
    logo_url: str = ""
    status: str = "unreachable"
    detail: str = ""
    elapsed_ms: int = 0
    bytes: int = 0                   # size of the answer: what the endpoint sent to Central
    tuples: int = 0
    memberships: int = 0
    components: dict = field(default_factory=dict)   # component id -> bindings, multiplicity

    def to_dict(self):
        return {"name": self.name, "url": self.url, "logo_url": self.logo_url, "status": self.status,
                "status_text": STATUS_TEXT[self.status], "detail": self.detail,
                "elapsed_ms": self.elapsed_ms, "bytes": self.bytes, "tuples": self.tuples,
                "memberships": self.memberships, "components": self.components}


@dataclass
class V1Run:
    mother: str
    endpoints: list
    result: object = None            # recompose.evaluate result, None when not computed
    local: dict = field(default_factory=dict)   # endpoint name -> result on its own contribution
    error: str = ""                  # why there is no result
    explain: dict = field(default_factory=dict)

    @property
    def usable(self):
        return [e for e in self.endpoints if e.status == USABLE]


def _limits():
    return (getattr(settings, "HDN_V1_MAX_JOIN_ROWS", recompose.DEFAULT_MAX_JOIN_ROWS),
            getattr(settings, "HDN_V1_MAX_EXPANDED_ROWS", recompose.DEFAULT_MAX_EXPANDED_ROWS))


def same_query(mother, evaluation_query):
    """True if ``evaluation_query`` is the mother, possibly with the catalog prologue added.

    The endpoint evaluates the mother as received, or with the prologue of the
    catalog when the mother has no prefixes. Compared by algebra, so that the
    spelling of prefixes does not matter.
    """
    try:
        target = _algebra_repr(evaluation_query)
        for candidate in (mother, PROLOGUE + mother):
            try:
                if _algebra_repr(candidate) == target:
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


_BNODE_LABEL = re.compile(r"BNode\('([^']*)'\)")


def _canonical(node):
    """A structure of the algebra that does not depend on the process: scope metadata (``_vars``, a set) is left out."""
    if isinstance(node, CompValue):
        return (node.name, tuple((k, _canonical(v)) for k, v in sorted(node.items()) if k not in ("_vars", "datasetClause")))
    if isinstance(node, (list, tuple)):
        return tuple(_canonical(x) for x in node)
    if isinstance(node, (set, frozenset)):
        return tuple(sorted(repr(x) for x in node))
    return repr(node)


def _algebra_repr(text):
    """The translated algebra of ``text`` as a string in which blank node labels and set orders do not matter.

    RDFLib labels the blank nodes of a query at random on every translation: they are renamed after their order of appearance.
    """
    out = repr(_canonical(translateQuery(parseQuery(text)).algebra))
    names = {}
    return _BNODE_LABEL.sub(lambda m: "BNode(%d)" % names.setdefault(m.group(1), len(names)), out)


def _looks_historic(data):
    return isinstance(data, dict) and ("results" in data or "boolean" in data) and "protocol" not in data


def _report(reply):
    ep = reply.endpoint
    return EndpointReport(name=ep.name, url=ep.url, logo_url=getattr(ep, "logo_url", "") or "",
                          elapsed_ms=reply.elapsed_ms, bytes=getattr(reply, "bytes", 0))


def _classify(mother, replies):
    """``[(EndpointReport, Decoded | None)]`` before the agreement between endpoints."""
    out = []
    for reply in replies:
        rep = _report(reply)
        dec = None
        if reply.error:
            rep.status = "unreachable"
            rep.detail = reply.error + (f" (HTTP {reply.http_status})" if reply.http_status else "")
        elif _looks_historic(reply.data):
            rep.status = "legacy-format"
        else:
            try:
                dec = hc.decode(reply.data, mother)
            except hc.InvalidResponse as exc:
                rep.status, rep.detail = "invalid", str(exc)
            else:
                rep.tuples = len(reply.data["tuple_pool"])
                rep.memberships = len(reply.data["memberships"])
                if dec.plan is None:
                    rep.status = "no-plan"
                    rep.detail = "plan is null: the query is outside the supported fragment"
                    dec = None
                elif not same_query(mother, dec.plan["evaluation_query"]):
                    rep.status, rep.detail = "invalid", "evaluation_query is not the query that was sent"
                    dec = None
                else:
                    rep.components = {cid: recompose._size(rel) for cid, rel in dec.relations.items()}
        out.append((rep, dec))
    return out


def _agree(classified):
    """Mark the endpoints that disagree with the reference plan and context.

    Endpoints that answered validly compute the plan from the same query and
    the same shared metadata, so they must produce the same context and plan.
    The reference is the group most endpoints agree on (the first one on a
    tie); the others are left out and reported.
    """
    valid = [(r, d) for r, d in classified if d is not None]
    if not valid:
        return None
    groups = Counter((d.envelope["plan_sha256"], hc.canonical_json(d.envelope["context"])) for _, d in valid)
    best = max(groups.values())
    ref_key = next(k for k in ((d.envelope["plan_sha256"], hc.canonical_json(d.envelope["context"]))
                               for _, d in valid) if groups[k] == best)
    ref = next(d for _, d in valid
               if (d.envelope["plan_sha256"], hc.canonical_json(d.envelope["context"])) == ref_key)
    for rep, dec in valid:
        key = (dec.envelope["plan_sha256"], hc.canonical_json(dec.envelope["context"]))
        if key == ref_key:
            rep.status = USABLE
        elif hc.canonical_json(dec.envelope["context"]) != ref_key[1]:
            rep.status = "context-mismatch"
            differing = [k for k in ref.envelope["context"]
                         if ref.envelope["context"][k] != dec.envelope["context"][k]]
            rep.detail = "differs in " + ", ".join(differing)
        else:
            rep.status, rep.detail = "plan-mismatch", "same context, different plan digest"
    return ref


def run_v1(mother, local_views=True, dispatch=None):
    """Execute ``mother`` on the federation with the v1 protocol. Never raises on bad answers."""
    mother = mother.strip()
    t0 = time.monotonic()
    replies = (dispatch or dispatch_detailed)({"query": mother}, accept="application/json")
    t_dispatch = time.monotonic()
    classified = _classify(mother, replies)
    ref = _agree(classified)
    run = V1Run(mother=mother, endpoints=[r for r, _ in classified])
    contributions = [(r.name, d) for r, d in classified if r.status == USABLE]
    timings = {"dispatch_ms": int((t_dispatch - t0) * 1000)}
    merge_report = []
    trace = None
    if ref is None:
        run.error = ("No endpoint returned a plan for this query: it is outside the fragment the "
                     "endpoints can plan, or no endpoint answered in the v1 format.")
    else:
        plan = ref.plan
        max_join, max_expanded = _limits()
        try:
            t1 = time.monotonic()
            relations, merge_report = recompose.merge_sites(plan, contributions)
            timings["merge_ms"] = int((time.monotonic() - t1) * 1000)
            run.result, trace = recompose.evaluate(plan, relations, max_join, max_expanded)
            if local_views and len(contributions) > 1:
                for name, dec in contributions:
                    rel, _ = recompose.merge_sites(plan, [(name, dec)])
                    run.local[name] = recompose.evaluate(plan, rel, max_join, max_expanded)[0]
            elif local_views:
                run.local = {name: run.result for name, _ in contributions}
        except recompose.TooLarge as exc:
            run.error = f"Result not computed: {exc}."
        except Exception as exc:   # an answer that validated but cannot be evaluated
            run.error = f"Result not computed: {type(exc).__name__}: {str(exc)[:200]}"
    timings["total_ms"] = int((time.monotonic() - t0) * 1000)
    run.explain = build_explain(run, ref, merge_report, trace, timings)
    return run


def build_explain(run, ref, merge_report, trace, timings):
    """The inspector's data: request, endpoints, plan, merge, joins, algebra, timings."""
    ex = {"protocol": {"name": hc.PROTOCOL, "version": hc.VERSION},
          "mother": run.mother, "query_sha256": hc.query_digest(run.mother),
          "endpoints": [e.to_dict() for e in run.endpoints],
          "used": [e.name for e in run.usable],
          "left_out": [{"name": e.name, "status": e.status, "why": e.detail or STATUS_TEXT[e.status]}
                       for e in run.endpoints if e.status != USABLE],
          "plan": None, "merge": merge_report, "joins": [], "algebra": [], "timings": timings,
          "caveats": [], "error": run.error}
    if ref is not None:
        plan = ref.plan
        atoms = {a["id"]: a for b in plan["bgps"] for a in b["atoms"]}
        ex["context"] = ref.envelope["context"]
        ex["plan"] = {
            "evaluation_query": plan["evaluation_query"], "algebra_version": plan["algebra_version"],
            "plan_sha256": ref.envelope["plan_sha256"],
            "bgps": [{"id": b["id"], "path": b["path"],
                      "components": [{"id": c["id"], "vars": c["vars"], "merge_mode": c["merge_mode"],
                                      "atoms": [{"id": aid, "text": recompose.fmt_atom(atoms[aid])}
                                                for aid in c["atom_ids"]]}
                                     for c in plan["components"] if c["bgp_id"] == b["id"]]}
                     for b in plan["bgps"]]}
        ex["algebra"] = recompose.algebra_outline(plan)
        if recompose.has_non_monotone(plan) and len(run.usable) < len(run.endpoints):
            ex["caveats"].append(
                "The query uses OPTIONAL or MINUS: leaving an endpoint out can change rows that "
                "other endpoints already produce, not only add or remove rows.")
    if trace is not None:
        ex["joins"] = trace["bgps"]
        ex["timings"].update(algebra_ms=trace["algebra_ms"], expanded_rows=trace["expanded_rows"],
                              weighted=trace.get("weighted", False))
    if run.result is not None:
        ex["result"] = {"form": run.result["form"], "total_rows": run.result["total_rows"],
                        "distinct_rows": len(run.result["rows"])}
    return ex
