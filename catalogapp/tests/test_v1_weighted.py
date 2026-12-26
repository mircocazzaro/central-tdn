"""Weighted evaluation of the rebuilt relations (``catalogapp/v1/weighted.py``).

Handing each binding to the SPARQL evaluator once, with its multiplicity, must give exactly the result of handing it
as many copies: the property is checked on random relations for the shapes the weighted path supports, and the shapes
it does not support must fall back to the copies.
"""
import random
from collections import Counter

from django.test import SimpleTestCase

from catalogapp import hdn_components as hc
from catalogapp.v1 import recompose

P = "PREFIX : <urn:t#>\n"
PATTERN = "?a :p ?c . ?a :d ?d . ?b :q ?c ."

# (name, query body; the pattern above is inserted at {W})
SUPPORTED = [
    ("distinct", "SELECT DISTINCT ?c WHERE { {W} }"),
    ("bag", "SELECT ?c WHERE { {W} }"),
    ("bag two vars", "SELECT ?a ?b WHERE { {W} }"),
    ("count star", "SELECT (COUNT(*) AS ?n) WHERE { {W} }"),
    ("count per group", "SELECT ?c (COUNT(*) AS ?n) WHERE { {W} } GROUP BY ?c"),
    ("count var", "SELECT ?c (COUNT(?d) AS ?n) WHERE { {W} } GROUP BY ?c"),
    ("count distinct", "SELECT ?c (COUNT(DISTINCT ?a) AS ?n) WHERE { {W} } GROUP BY ?c"),
    ("sum", "SELECT ?c (SUM(?d) AS ?s) WHERE { {W} } GROUP BY ?c"),
    ("sum expression", "SELECT (SUM(?d * 2) AS ?s) WHERE { {W} }"),
    ("sum distinct", "SELECT (SUM(DISTINCT ?d) AS ?s) WHERE { {W} }"),
    ("avg", "SELECT (AVG(?d) AS ?m) WHERE { {W} }"),
    ("avg per group", "SELECT ?c (AVG(?d) AS ?m) WHERE { {W} } GROUP BY ?c"),
    ("min max", "SELECT ?c (MIN(?d) AS ?lo) (MAX(?d) AS ?hi) WHERE { {W} } GROUP BY ?c"),
    ("having", "SELECT ?c (COUNT(*) AS ?n) WHERE { {W} } GROUP BY ?c HAVING (COUNT(*) > 3)"),
    ("filter then count", "SELECT ?c (COUNT(*) AS ?n) WHERE { {W} FILTER(?d > 2) } GROUP BY ?c"),
    ("filter bag", "SELECT ?a ?d WHERE { {W} FILTER(?d > 2) }"),
    ("bind", "SELECT ?c (SUM(?e) AS ?s) WHERE { {W} BIND(?d + 1 AS ?e) } GROUP BY ?c"),
    ("order by bag", "SELECT ?a ?c WHERE { {W} } ORDER BY ?a ?c"),
    ("order by distinct", "SELECT DISTINCT ?a WHERE { {W} } ORDER BY DESC(?a)"),
    ("ask", "ASK { {W} }"),
    ("ask filter", "ASK { {W} FILTER(?d > 100) }"),
]
FALLBACK = [
    ("limit", "SELECT ?a WHERE { {W} } ORDER BY ?a LIMIT 7"),
    ("group concat", "SELECT (GROUP_CONCAT(?d) AS ?g) WHERE { {W} }"),
    ("union", "SELECT ?c WHERE { { {W} } UNION { ?x :p ?c . ?x :d ?d . ?y :q ?c } }"),
    ("optional", "SELECT ?c ?z WHERE { {W} OPTIONAL { ?c :z ?z } }"),
]


def u(s):
    from rdflib import URIRef
    return URIRef("urn:t#" + s)


def lit(n):
    from rdflib import Literal
    return Literal(n)


def build(body, rels):
    """A plan whose only BGP has two components, and the relations of its components."""
    query = P + body.replace("{W}", PATTERN)
    alg = hc.algebra_of(query)
    nodes = hc.bgp_nodes(alg)
    bgps = [{"id": f"b{i}", "path": path} for i, (path, _n) in enumerate(nodes)]
    comps = []
    relations = {}
    for b in bgps:
        for i, (vars_, rel) in enumerate(rels):
            cid = f"{b['id']}.c{i}"
            comps.append({"id": cid, "bgp_id": b["id"], "vars": vars_, "merge_mode": "site_unique_bag"})
            relations[cid] = rel
    return {"evaluation_query": query, "bgps": bgps, "components": comps}, relations


def random_relations(rng, rows_a, rows_b, companies):
    comp = [u(f"c{i}") for i in range(companies)]
    a = Counter()
    for i in range(rows_a):
        a[(u(f"w{i}"), rng.choice(comp), lit(rng.randint(1, 9)))] += rng.randint(1, 4)
    b = Counter()
    for i in range(rows_b):
        b[(u(f"v{i}"), rng.choice(comp))] += rng.randint(1, 3)
    return [(["a", "c", "d"], a), (["b", "c"], b)]


def canon(result):
    if result["form"] == "ASK":
        return ("ASK", result["boolean"])
    out = Counter()
    for r in result["rows"]:
        out[tuple(None if c is None else tuple(sorted(c.items())) for c in r["cells"])] += r["count"]
    return result["vars"], out, result["total_rows"]


def canon_ordered(result):
    """The sequence of rows with the count of every consecutive run, expanded to a flat list."""
    if result["form"] == "ASK":
        return ("ASK", result["boolean"])
    flat = []
    for r in result["rows"]:
        flat += [tuple(None if c is None else tuple(sorted(c.items())) for c in r["cells"])] * r["count"]
    return result["vars"], flat


class WeightedEquivalenceTests(SimpleTestCase):
    def check(self, name, body, rels, ordered=False, expect_weighted=True):
        plan, relations = build(body, rels)
        fast, trace = recompose.evaluate(plan, relations)
        slow, slow_trace = recompose.evaluate(plan, relations, use_weights=False)
        self.assertEqual(trace["weighted"], expect_weighted, name)
        self.assertFalse(slow_trace["weighted"])
        f = canon_ordered if ordered else canon
        self.assertEqual(f(fast), f(slow), name)
        return trace, slow_trace

    def test_supported_shapes_equal_the_copies_on_random_relations(self):
        for seed in range(8):
            rng = random.Random(seed)
            rels = random_relations(rng, rng.randint(1, 25), rng.randint(1, 25), rng.randint(1, 4))
            for name, body in SUPPORTED:
                self.check(f"{name} seed {seed}", body, rels, ordered="order" in name)

    def test_empty_relations(self):
        rels = [(["a", "c", "d"], Counter()), (["b", "c"], Counter())]
        for name, body in SUPPORTED:
            self.check(f"{name} empty", body, rels)

    def test_unsupported_shapes_fall_back_to_the_copies(self):
        rels = random_relations(random.Random(5), 10, 10, 3)
        for name, body in FALLBACK:
            plan, relations = build(body, rels)
            try:
                _, trace = recompose.evaluate(plan, relations)
            except Exception:      # the fixture plan of an unplannable shape may not evaluate: only the flag matters
                continue
            self.assertFalse(trace["weighted"], name)

    def test_the_weighted_path_hands_over_the_bindings_not_the_copies(self):
        rels = random_relations(random.Random(1), 20, 20, 2)
        trace, slow = self.check("count", "SELECT (COUNT(*) AS ?n) WHERE { {W} }", rels)
        self.assertEqual(trace["expanded_rows"], trace["bgps"][0]["rows"])
        self.assertEqual(slow["expanded_rows"], trace["bgps"][0]["multiplicity"])
        self.assertLess(trace["expanded_rows"], slow["expanded_rows"])

    def test_a_distinct_projection_does_not_keep_equal_rows_apart(self):
        a = Counter({(u("w1"), u("c1"), lit(3)): 2, (u("w2"), u("c1"), lit(4)): 5})
        b = Counter({(u("v1"), u("c1")): 3})
        plan, relations = build("SELECT DISTINCT ?c WHERE { {W} }", [(["a", "c", "d"], a), (["b", "c"], b)])
        result, trace = recompose.evaluate(plan, relations)
        self.assertTrue(trace["weighted"])
        self.assertEqual(result["total_rows"], 1)

    def test_the_expansion_limit_still_applies_to_the_rows_handed_over(self):
        rels = random_relations(random.Random(2), 20, 20, 2)
        plan, relations = build("SELECT ?a ?b WHERE { {W} }", rels)
        with self.assertRaises(recompose.TooLarge):
            recompose.evaluate(plan, relations, max_expanded_rows=3)


class PushdownTests(SimpleTestCase):
    def test_variables_used_by_no_one_else_are_added_up_before_the_join(self):
        a = Counter({(u("w1"), u("c1"), lit(3)): 2, (u("w2"), u("c1"), lit(4)): 5, (u("w3"), u("c2"), lit(4)): 1})
        b = Counter({(u("v1"), u("c1")): 3, (u("v2"), u("c1")): 1, (u("v3"), u("c2")): 7})
        plan, relations = build("SELECT ?c (COUNT(*) AS ?n) WHERE { {W} } GROUP BY ?c", [(["a", "c", "d"], a), (["b", "c"], b)])
        result, trace = recompose.evaluate(plan, relations)
        steps = trace["bgps"][0]["steps"]
        dropped = sorted(v for st in steps if "marginalise" in st for v in st["dropped"])
        self.assertEqual(dropped, ["a", "b", "d"])
        self.assertEqual(trace["expanded_rows"], 2)      # one row per company, not one per pair of wellbores
        slow, _ = recompose.evaluate(plan, relations, use_weights=False)
        self.assertEqual(canon(result), canon(slow))

    def test_a_variable_used_above_the_bgp_is_kept(self):
        a = Counter({(u("w1"), u("c1"), lit(3)): 2, (u("w2"), u("c1"), lit(4)): 5})
        b = Counter({(u("v1"), u("c1")): 3})
        plan, relations = build("SELECT ?c (SUM(?d) AS ?s) WHERE { {W} } GROUP BY ?c", [(["a", "c", "d"], a), (["b", "c"], b)])
        _, trace = recompose.evaluate(plan, relations)
        dropped = sorted(v for st in trace["bgps"][0]["steps"] if "marginalise" in st for v in st["dropped"])
        self.assertEqual(dropped, ["a", "b"])            # ?d feeds the SUM: it stays


class EliminationOrderTests(SimpleTestCase):
    """Three groups of components that meet only on ?c (the shape of three wellbores of one operator)."""
    BODY = ("SELECT DISTINCT ?c WHERE { ?a :t :X . ?a :o ?c . ?b :t :Y . ?b :o ?c . ?e :t :Z . ?e :o ?c . }")

    def relations(self, rng, n, companies):
        comp = [u(f"c{i}") for i in range(companies)]
        rels = []
        for v in "abe":
            ids = [u(f"{v}{i}") for i in range(n)]
            typed = Counter({(i,): rng.randint(1, 3) for i in ids if rng.random() < 0.8})
            op = Counter({(i, rng.choice(comp)): rng.randint(1, 2) for i in ids})
            rels += [([v], typed), ([v, "c"], op)]
        return rels

    def test_equal_to_the_copies_and_the_wellbore_variables_do_not_survive_the_join(self):
        for seed in range(6):
            rels = self.relations(random.Random(seed), 12, 3)
            plan, relations = build(self.BODY, rels)
            fast, trace = recompose.evaluate(plan, relations)
            slow, _ = recompose.evaluate(plan, relations, use_weights=False)
            self.assertEqual(canon(fast), canon(slow), seed)
            self.assertTrue(trace["weighted"])
            # the join never holds a row per combination of three wellbores
            self.assertLessEqual(max(st.get("rows", 0) for st in trace["bgps"][0]["steps"]), 12 * 3 * 2)

    def test_a_large_instance_stays_small(self):
        rels = self.relations(random.Random(9), 300, 5)
        plan, relations = build(self.BODY, rels)
        result, trace = recompose.evaluate(plan, relations)       # the copies of this one are 300^3 per company
        self.assertTrue(trace["weighted"])
        self.assertLessEqual(trace["expanded_rows"], 5)
        self.assertGreater(result["total_rows"], 0)


class BlankNodeTests(SimpleTestCase):
    """A plan made of a query with ``[ ]`` (the NPD benchmark uses it a lot) is rebuilt like any other."""

    def test_the_anonymous_variable_is_not_needed_and_the_multiplicities_are_kept(self):
        query = P + "SELECT ?x ?d WHERE { ?x :v ?v . [] :takes ?d . }"
        plan = hc.build_plan(query, lambda bid, atoms: [([i], "site_unique_bag", True) for i in range(len(atoms))])
        self.assertEqual(sorted(tuple(c["vars"]) for c in plan["components"]), [("d",), ("x",)])
        comp_d = next(c["id"] for c in plan["components"] if c["vars"] == ["d"])
        comp_x = next(c["id"] for c in plan["components"] if c["vars"] == ["x"])
        relations = {comp_d: Counter({(u("r"),): 2, (u("s"),): 1}), comp_x: Counter({(u("a"),): 1, (u("b"),): 3})}
        fast, trace = recompose.evaluate(plan, relations)
        slow, _ = recompose.evaluate(plan, relations, use_weights=False)
        self.assertTrue(trace["weighted"])
        self.assertEqual(canon(fast), canon(slow))
        self.assertEqual(fast["total_rows"], (2 + 1) * (1 + 3))


class FoldedJoinTests(SimpleTestCase):
    """JOIN and OPTIONAL of two BGPs are done by hash join on the relations; the result is the one RDFLib gives."""

    def plan_of(self, body, comps):
        query = P + body
        alg = hc.algebra_of(query)
        nodes = hc.bgp_nodes(alg)
        bgps = [{"id": f"b{i}", "path": path} for i, (path, _n) in enumerate(nodes)]
        components, relations = [], {}
        for i, (vars_, rel) in enumerate(comps):
            cid = f"b{i}.c0"
            components.append({"id": cid, "bgp_id": f"b{i}", "vars": vars_, "merge_mode": "site_unique_bag"})
            relations[cid] = rel
        return {"evaluation_query": query, "bgps": bgps, "components": components}, relations

    def reference(self, plan, relations):
        """The same query evaluated by RDFLib alone: no folding (the BGPs only become value tables)."""
        original = recompose._fold_joins
        recompose._fold_joins = lambda algebra, leaves, max_rows: (dict(leaves), [])
        try:
            return recompose.evaluate(plan, relations, use_weights=False)[0]
        finally:
            recompose._fold_joins = original

    def rels(self, rng):
        a = Counter({(u(f"w{i}"), u(f"c{rng.randint(0, 4)}")): rng.randint(1, 3) for i in range(30)})
        b = Counter({(u(f"w{i}"), lit(rng.randint(1, 9))): rng.randint(1, 2) for i in range(0, 40, 2)})
        c = Counter({(u(f"w{i}"), lit(rng.randint(1, 9))): 1 for i in range(0, 40, 3)})
        return a, b, c

    def test_join_of_two_bgps(self):
        for seed in range(6):
            a, b, _c = self.rels(random.Random(seed))
            plan, relations = self.plan_of("SELECT ?w ?c ?d WHERE { { ?w :p ?c } { ?w :q ?d } FILTER(?d > 2) }",
                                           [(["w", "c"], a), (["w", "d"], b)])
            fast, trace = recompose.evaluate(plan, relations, use_weights=False)
            self.assertTrue(any(f["op"] == "Join" for f in trace.get("folded", [])), trace)
            self.assertEqual(canon(fast), canon(self.reference(plan, relations)), seed)

    def test_optional_and_chained_optionals(self):
        for seed in range(6):
            a, b, c = self.rels(random.Random(seed))
            plan, relations = self.plan_of(
                "SELECT ?w ?c ?d ?e WHERE { ?w :p ?c . OPTIONAL { ?w :q ?d } OPTIONAL { ?w :r ?e } }",
                [(["w", "c"], a), (["w", "d"], b), (["w", "e"], c)])
            fast, trace = recompose.evaluate(plan, relations, use_weights=False)
            self.assertEqual([f["op"] for f in trace["folded"]], ["LeftJoin", "LeftJoin"])
            self.assertEqual(canon(fast), canon(self.reference(plan, relations)), seed)

    def test_an_optional_with_a_condition_is_left_to_rdflib(self):
        a, b, _c = self.rels(random.Random(1))
        plan, relations = self.plan_of("SELECT ?w ?c ?d WHERE { ?w :p ?c . OPTIONAL { ?w :q ?d FILTER(?d > 5) } }",
                                       [(["w", "c"], a), (["w", "d"], b)])
        fast, trace = recompose.evaluate(plan, relations, use_weights=False)
        self.assertFalse([f for f in trace.get("folded", []) if f["op"] == "LeftJoin"])
        self.assertEqual(canon(fast), canon(self.reference(plan, relations)))
