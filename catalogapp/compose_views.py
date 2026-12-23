"""Compose a query: visual builder and SPARQL editor answered by rewriting.

The user's query never reaches the endpoints. Central rewrites it into
catalog templates (see catalogapp/rewriting), runs those and computes the
rest itself.
"""
import json

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST
from rdflib import URIRef, Variable
from rdflib.namespace import RDF

from .forms import DISEASE_CHOICES, QUESTION_CHOICES
from .queries import PREFIXES_FOR_BUILDER
from . import explain_views
from .rewriting import admission, ir, mediator, minicon, service
from .v1 import run_v1

MAX_QUERY_CHARS = 20000


@login_required
def compose_page(request):
    release, templates = service.published_templates()
    return render(request, "catalogapp/compose.html", {
        "release": release,
        "n_templates": len(templates),
        "n_derived": sum(t.derived for t in templates),
        "prologue": PREFIXES_FOR_BUILDER,
        **explain_views.mode_context(),
    })


def vocabulary(templates):
    """Classes, and per class the properties seen in catalog patterns.

    A property target is another class, a value (literal or IRI), or a
    parameter (a constant the user must choose, with its grammar).
    """
    classes = {}

    def cls_of(var, triples):
        for s, p, o in triples:
            if s == var and p == RDF.type and isinstance(o, URIRef):
                return o
        return None

    for t in templates:
        for s, p, o in t.triples:
            if not isinstance(s, Variable) or isinstance(p, Variable) or p == RDF.type:
                continue
            c = cls_of(s, t.triples)
            if c is None:
                continue
            props = classes.setdefault(str(c), {})
            entry = props.setdefault(str(p), {"iri": str(p), "label": ir.render_iri(p),
                                              "classes": set(), "value": False, "params": set(),
                                              "constants": set()})
            if isinstance(o, Variable) and str(o).startswith(ir.PARAM_PREFIX):
                slot = t.slots.get(str(o)[len(ir.PARAM_PREFIX):])
                if slot:
                    entry["params"].add((slot.kind, slot.wire, slot.prefix, slot.suffix))
            elif isinstance(o, Variable):
                oc = cls_of(o, t.triples)
                if oc is not None:
                    entry["classes"].add(str(oc))
                else:
                    entry["value"] = True
            else:
                entry["constants"].add(ir.render_term(o))
    for t in templates:
        for s, p, o in t.triples:
            if p == RDF.type and isinstance(o, URIRef):
                classes.setdefault(str(o), {})
    out = []
    for c, props in sorted(classes.items()):
        out.append({"iri": c, "label": ir.render_iri(URIRef(c)), "properties": [
            {**{k: v for k, v in e.items() if k not in ("classes", "params", "constants")},
             "classes": sorted(e["classes"]),
             "params": [{"kind": k, "wire": w, "prefix": pr, "suffix": su}
                        for k, w, pr, su in sorted(e["params"], key=str)],
             "constants": sorted(e["constants"])}
            for _, e in sorted(props.items())]})
    return out


@login_required
@require_GET
def compose_vocabulary(request):
    _, templates = service.published_templates()
    return JsonResponse({
        "classes": vocabulary(templates),
        "choices": {"disease": DISEASE_CHOICES, "alsfrs_question": QUESTION_CHOICES},
    })


def _body(request):
    try:
        body = json.loads(request.body.decode("utf-8"))
        return body if isinstance(body, dict) else {}
    except (UnicodeDecodeError, ValueError):
        return {}


def _sparql(request):
    return str(_body(request).get("sparql", ""))[:MAX_QUERY_CHARS + 1]


def _planned(request):
    release, templates = service.published_templates()
    if release is None:
        return None, JsonResponse({"error": "No catalog has been published yet: publish it from "
                                            "the Endpoints page first."}, status=409)
    sparql = _sparql(request)
    if not sparql.strip() or len(sparql) > MAX_QUERY_CHARS:
        return None, JsonResponse({"error": "Write a query first."}, status=400)
    try:
        p, _ = service.plan(sparql, templates)
    except ir.Unsupported as exc:
        return None, JsonResponse({"error": f"Not supported: {exc}.", "reasons": []}, status=400)
    except minicon.NoRewriting as exc:
        return None, JsonResponse({"error": "The catalog cannot answer this query.",
                                   "reasons": exc.reasons}, status=422)
    return p, None


@login_required
@require_POST
def compose_plan(request):
    p, err = _planned(request)
    if err:
        return err
    return JsonResponse({"plan": service.describe(p)})


def _compose_run_v1(request):
    """v1: the whole query goes to the endpoints, which plan it and answer with components.

    Central keeps its own rewriting check as a preview: a query that no catalog
    query can answer would only come back empty, so it is refused here with the
    reasons. A query outside the rewriting fragment can still be an exact
    instance of a catalog query, which the endpoints accept, so it is sent.
    """
    release, templates = service.published_templates()
    if release is None:
        return JsonResponse({"error": "No catalog has been published yet: publish it from "
                                      "the Endpoints page first."}, status=409)
    sparql = _sparql(request)
    if not sparql.strip() or len(sparql) > MAX_QUERY_CHARS:
        return JsonResponse({"error": "Write a query first."}, status=400)
    level, note = None, ""
    try:
        p, _ = service.plan(sparql, templates)
        level = admission.plan_level(p)
    except ir.Unsupported as exc:
        note = (f"Outside the rewriting fragment ({exc}): the endpoints accept it only as an "
                "exact instance of a catalog query.")
    except minicon.NoRewriting as exc:
        return JsonResponse({"error": "The catalog cannot answer this query.",
                             "reasons": exc.reasons}, status=422)
    run = run_v1(sparql)
    result_html, explain_html = explain_views.render_run(request, run)
    return JsonResponse({"mode": "v1", "level": level, "note": note, "error": run.error,
                         "result_html": result_html, "explain_html": explain_html})


@login_required
@require_POST
def compose_run(request):
    if explain_views.requested_mode(_body(request).get("mode")) == "v1":
        return _compose_run_v1(request)
    p, err = _planned(request)
    if err:
        return err
    res = mediator.execute(p)
    return JsonResponse({
        "plan": service.describe(p),
        "columns": res.columns,
        "rows": res.rows,
        "boolean": res.boolean,
        "calls": res.calls,
        "responders": res.responders,
        "failed": res.failed,
    })
