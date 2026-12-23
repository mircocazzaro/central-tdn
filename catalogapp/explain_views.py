"""Query plan inspector and the rendering shared by every page that runs v1.

``render_run`` turns a finished ``V1Run`` into the two HTML fragments the pages
embed: the result (with coverage and per-endpoint views) and the query plan.
``explain_page`` / ``explain_run`` are a page of their own where any SPARQL
query can be run and inspected, like EXPLAIN ANALYZE in a DBMS: the protocol has
no plan-only mode, so the endpoints do execute the components.
"""
import json

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.views.decorators.http import require_POST

from .v1 import explain, run_v1

MAX_QUERY_CHARS = 20000
SHOWN_ROWS = 1000          # rows drawn in a table; the result itself is never cut


def execution_modes():
    return ("v1", "legacy")


def default_mode():
    mode = getattr(settings, "HDN_DEFAULT_EXECUTION", "legacy")
    return mode if mode in execution_modes() else "legacy"


def requested_mode(value):
    """The execution path asked for by a form or request body; anything unknown is the default."""
    return value if value in execution_modes() else default_mode()


def _prepare(result):
    """A copy of ``result`` ready for the table partial (rows capped for display only)."""
    if result is None:
        return None
    rows = result["rows"]
    return {**result, "shown": rows[:SHOWN_ROWS], "truncated": len(rows) > SHOWN_ROWS,
            "rows_total": len(rows)}


def render_run(request, run):
    """``(result_html, explain_html)`` for a ``V1Run``."""
    ex = run.explain
    ctx = {
        "ex": ex,
        "res": _prepare(run.result),
        "locals": [{"name": n, "res": _prepare(r)} for n, r in run.local.items()]
        if len(run.usable) > 1 else [],
        "explain_text": explain.render_text(ex),
        "ex_json": json.dumps(ex, ensure_ascii=False),
    }
    return (render_to_string("catalogapp/_v1_result.html", ctx, request),
            render_to_string("catalogapp/_v1_explain.html", ctx, request))


def mode_context():
    """Template context for the execution-path selector."""
    return {"default_mode": default_mode()}


@login_required
def explain_page(request):
    return render(request, "catalogapp/explain.html", mode_context())


@login_required
@require_POST
def explain_run(request):
    try:
        sparql = str(json.loads(request.body.decode("utf-8")).get("sparql", ""))
    except (UnicodeDecodeError, ValueError, AttributeError):
        sparql = ""
    if not sparql.strip() or len(sparql) > MAX_QUERY_CHARS:
        return JsonResponse({"error": "Write a query first."}, status=400)
    run = run_v1(sparql)
    result_html, explain_html = render_run(request, run)
    return JsonResponse({"result_html": result_html, "explain_html": explain_html,
                         "error": run.error, "explain": run.explain})
