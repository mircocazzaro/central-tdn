"""Evaluation of the mother's algebra on weighted rows, without expanding the multiplicities.

The relation rebuilt from the components is a bag: a binding with multiplicity ``n`` stands for ``n`` identical solutions.
Handing ``n`` copies to the SPARQL evaluator costs a Python step per copy, and for a query that ends in DISTINCT or an
aggregate the copies are the bulk of the work: 130,000 copies for a 4-row answer. Here every binding is handed over
once, with its multiplicity in a hidden variable (``?__m``), and the operators that count rows use it:

* ``COUNT(*)`` / ``COUNT(?x)``  add the multiplicity instead of 1;
* ``SUM(e)``                    adds ``e`` times the multiplicity; ``AVG(e)`` is that sum over the sum of multiplicities;
* ``DISTINCT`` variants, ``MIN``, ``MAX``, ``SAMPLE`` ignore it, as they do on copies;
* ``DISTINCT`` over a projection drops it (the projection leaves the hidden variable out);
* a SELECT without DISTINCT keeps it through the projection and reports it as the count of each result row.

The shape handled is the one of a single BGP under FILTER / BIND / GROUP BY / aggregates / HAVING / ORDER BY / PROJECT /
DISTINCT / ASK. Anything else (UNION, OPTIONAL, MINUS, sub-queries, a slice, GROUP_CONCAT, several BGPs) is not
supported here and the caller falls back to expanding the copies, which is always right.

The aggregates of RDFLib are replaced by weighted ones only while a weighted evaluation runs (a thread-local flag): the
module patches ``rdflib.plugins.sparql.evaluate.evalAggregateJoin`` once, and the patch delegates to the original when the
flag is off, so nothing else in the process changes behaviour.
"""
import collections
import threading

from rdflib import Literal, Variable
from rdflib.plugins.sparql import aggregates as _ag
from rdflib.plugins.sparql import evaluate as _ev
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import NotBoundError, SPARQLTypeError

WEIGHT = Variable("__m")

_local = threading.local()

# the pattern-level operators the weighted evaluation understands (expressions inside them are left to RDFLib)
_ALLOWED = {"SelectQuery", "AskQuery", "Project", "Distinct", "Extend", "Filter", "OrderBy", "AggregateJoin", "Group",
            "BGP"}
_SUPPORTED_AGGREGATES = {"Aggregate_Count", "Aggregate_Sum", "Aggregate_Avg", "Aggregate_Min", "Aggregate_Max",
                         "Aggregate_Sample"}


def _weight(row):
    w = row.get(WEIGHT) if hasattr(row, "get") else None
    return 1 if w is None else int(w)


class _Counter(_ag.Counter):
    def update(self, row, aggregator):
        try:
            val = self.eval_row(row)
        except NotBoundError:
            return
        self.value += 1 if self.distinct else _weight(row)
        if self.distinct:
            self.seen.add(val)


class _Sum(_ag.Sum):
    def update(self, row, aggregator):
        try:
            value = _ag._eval(self.expr, row)
            dt = self.datatype
            dt = value.datatype if dt is None else _ag.type_promotion(dt, value.datatype)
            self.datatype = dt
            w = 1 if self.distinct else _weight(row)
            self.value = sum(_ag.type_safe_numbers(self.value, _ag.numeric(value) * w))
            if self.distinct:
                self.seen.add(value)
        except NotBoundError:
            pass


class _Average(_ag.Average):
    def update(self, row, aggregator):
        try:
            value = _ag._eval(self.expr, row)
            dt = self.datatype
            w = 1 if self.distinct else _weight(row)
            self.sum = sum(_ag.type_safe_numbers(self.sum, _ag.numeric(value) * w))
            dt = value.datatype if dt is None else _ag.type_promotion(dt, value.datatype)
            self.datatype = dt
            if self.distinct:
                self.seen.add(value)
            self.counter += w
        except (NotBoundError, SPARQLTypeError):
            pass


class _Aggregator(_ag.Aggregator):
    accumulator_classes = {**_ag.Aggregator.accumulator_classes, "Aggregate_Count": _Counter, "Aggregate_Sum": _Sum,
                           "Aggregate_Avg": _Average}


_original_eval_aggregate_join = _ev.evalAggregateJoin


def _eval_aggregate_join(ctx, agg):
    if not getattr(_local, "weighted", False):
        return _original_eval_aggregate_join(ctx, agg)
    return _weighted_aggregate_join(ctx, agg)


def _weighted_aggregate_join(ctx, agg):
    """``evalAggregateJoin`` of RDFLib 7, with the weighted aggregator."""
    p = _ev.evalPart(ctx, agg.p)
    group_expr = agg.p.expr
    res = collections.defaultdict(lambda: _Aggregator(aggregations=agg.A))
    if group_expr is None:
        aggregator = res[True]
        for row in p:
            aggregator.update(row)
    else:
        for row in p:
            k = tuple(_ev._eval(e, row, False) for e in group_expr)
            res[k].update(row)
    for aggregator in res.values():
        yield _ev.FrozenBindings(ctx, aggregator.get_bindings())
    if len(res) == 0:
        yield _ev.FrozenBindings(ctx)


_ev.evalAggregateJoin = _eval_aggregate_join


class evaluating_weighted:
    """Context manager: aggregates evaluated inside it are the weighted ones."""

    def __enter__(self):
        _local.weighted = True

    def __exit__(self, *exc):
        _local.weighted = False


def supported(algebra, bgp_count):
    """True if ``algebra`` (the translated mother) has the shape this module evaluates."""
    if bgp_count != 1:
        return False
    node = algebra
    while isinstance(node, CompValue):
        if node.name not in _ALLOWED:
            return False
        if node.name == "AggregateJoin":
            if any(a.name not in _SUPPORTED_AGGREGATES for a in node.get("A", [])):
                return False
        if node.name == "BGP":
            return True
        node = node.get("p")
    return False


def prepare(algebra):
    """Make the projections carry the weight; returns True if result rows must be read with their weight.

    Under a DISTINCT the projection must not carry it (rows equal but for the weight would stay apart).
    """
    top = algebra.get("p")
    if isinstance(top, CompValue) and top.name == "Distinct":
        return False
    node = algebra
    carried = False
    while isinstance(node, CompValue):
        if node.name == "Project":
            node["PV"] = list(node["PV"]) + [WEIGHT]
            carried = True
        node = node.get("p")
    if carried:
        algebra["PV"] = list(algebra["PV"]) + [WEIGHT]
    return carried


def row_weight(result_row, vars_):
    """Multiplicity of a result row: its hidden variable, 1 when it has none (aggregated rows)."""
    if WEIGHT not in vars_:
        return 1
    w = result_row[WEIGHT]
    return 1 if w is None else int(w)


def literal_weight(n):
    return Literal(n)


def vars_above(algebra):
    """Names of the variables used by the operators above the BGP (projection, filters, BIND, grouping, aggregates, order).

    A variable of the BGP that is not in this set and is not a join key between components is not needed to build the
    result: ``recompose.bgp_relation`` drops it from its component before the join, adding up the multiplicities.
    Conservative: every variable that appears anywhere outside the BGP counts as needed.
    """
    out = set()

    def walk(n):
        if isinstance(n, Variable):
            out.add(str(n))
        elif isinstance(n, CompValue):
            if n.name == "BGP":
                return
            for k, v in n.items():
                if k not in ("_vars", "datasetClause"):
                    walk(v)
        elif isinstance(n, dict):
            for v in n.values():
                walk(v)
        elif isinstance(n, (list, tuple, set)):
            for x in n:
                walk(x)

    walk(algebra)
    return out
