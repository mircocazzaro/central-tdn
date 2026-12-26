"""hdn-components v1 on the Central side.

The fixtures in ``fixtures/hdn_components`` hold, for each case, the mother
query, the answers the sites gave (produced by the endpoint's real service on
small RDFLib graphs) and the expected result: the mother evaluated on the union
of the site graphs. Central must rebuild that result from the answers alone,
with no access to the endpoint's backend or code.
Regenerate them with ``experiments/gen_central_v1_fixtures.py``.
"""
import copy
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from catalogapp import hdn_components as hc
from catalogapp.dispatch import Reply
from catalogapp.v1 import analytics, explain, recompose, run_v1
from catalogapp.v1.run import same_query

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "hdn_components"


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def ep(name):
    return SimpleNamespace(name=name, url=f"http://{name.lower()}.example", logo_url="")


def fake_dispatch(responses, down=(), historic=()):
    """A dispatch that answers with ``responses`` ({name: envelope}); ``down`` do not answer."""
    def dispatch(fields, accept=None):
        out = []
        for name, env in responses.items():
            if name in down:
                out.append(Reply(ep(name), error="ConnectTimeout"))
            elif name in historic:
                out.append(Reply(ep(name), data={"head": {"vars": []}, "results": {"bindings": []}}))
            else:
                out.append(Reply(ep(name), data=env, elapsed_ms=5))
        return out
    return dispatch


def rows_of(result):
    """Result of ``run_v1`` as the serialised expected form: ``{(n3 cells...): count}``."""
    if result["form"] == "ASK":
        return Counter({("ASK", result["boolean"]): 1})
    out = Counter()
    for row in result["rows"]:
        key = tuple(None if c is None else hc.decode_term(c).n3() for c in row["cells"])
        out[key] += row["count"]
    return out


def expected_of(doc):
    return Counter({tuple(e["row"]): e["count"] for e in doc["expected"]})


NAMES = sorted(p.stem for p in FIXTURES.glob("*.json"))


class FixtureTests(SimpleTestCase):
    def test_fixtures_exist(self):
        self.assertGreaterEqual(len(NAMES), 10)

    def test_every_case_rebuilds_the_expected_result(self):
        for name in NAMES:
            doc = load(name)
            with self.subTest(name):
                run = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
                if doc["expected"] is None:
                    self.assertIsNone(run.result)
                    self.assertTrue(run.error)
                    self.assertEqual({e.status for e in run.endpoints}, {"no-plan"})
                    continue
                self.assertEqual(run.error, "")
                self.assertEqual(rows_of(run.result), expected_of(doc))
                self.assertEqual({e.status for e in run.endpoints}, {"usable"})

    def test_c9orf72_in_a_sod1_in_b_no_site_has_the_answer(self):
        doc = load("two_sites_c9orf72_sod1")
        both = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
        self.assertEqual(rows_of(both.result), Counter({("<urn:riluzole>",): 1}))
        # Each site alone gives nothing: the join is across sites.
        for name, local in both.local.items():
            self.assertEqual(local["rows"], [], name)
        # With one site missing the answer disappears, and Central says who was left out.
        only_a = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"], down=("B",)))
        self.assertEqual(only_a.result["rows"], [])
        self.assertEqual(only_a.explain["left_out"][0]["name"], "B")

    def test_two_by_three_witnesses_make_six(self):
        doc = load("count_six")
        run = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
        self.assertEqual(run.result["rows"][0]["cells"][0]["value"], "6")

    def test_replicated_fact_counts_once_and_site_facts_add(self):
        doc = load("replicated_public_fact")
        run = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
        modes = {m["component"]: m["merge_mode"] for m in run.explain["merge"]}
        self.assertEqual(sorted(modes.values()), ["global_witness_set", "site_unique_bag"])
        self.assertEqual(run.result["rows"][0]["cells"][1]["value"], "2")


class AgreementTests(SimpleTestCase):
    def setUp(self):
        self.doc = load("two_sites_c9orf72_sod1")
        self.responses = copy.deepcopy(self.doc["responses"])

    def run_with(self, **kw):
        return run_v1(self.doc["query"], dispatch=fake_dispatch(self.responses, **kw))

    def status(self, run):
        return {e.name: e.status for e in run.endpoints}

    def test_historic_format_is_left_out_not_misread(self):
        run = self.run_with(historic=("B",))
        self.assertEqual(self.status(run), {"A": "usable", "B": "legacy-format"})
        self.assertEqual(run.result["rows"], [])          # only A: the join needs B

    def test_unreachable_endpoint_is_reported(self):
        run = self.run_with(down=("A",))
        self.assertEqual(self.status(run), {"A": "unreachable", "B": "usable"})
        self.assertIn("ConnectTimeout", run.endpoints[0].detail)

    def test_invalid_answers_are_left_out(self):
        def bad(mutate, expect="invalid"):
            self.responses = copy.deepcopy(self.doc["responses"])
            mutate(self.responses["B"])
            run = self.run_with()
            self.assertEqual(self.status(run)["B"], expect)
            self.assertEqual(self.status(run)["A"], "usable")
            return run

        bad(lambda r: r.update(version=2))
        bad(lambda r: r.update(protocol="other"))
        bad(lambda r: r.update(query_sha256="0" * 64))
        bad(lambda r: r.update(plan_sha256="0" * 64))
        bad(lambda r: r["memberships"].append({"component_id": "b0.c0", "tuple_index": 99,
                                               "column_indices": [0], "multiplicity": "1"}))
        bad(lambda r: r["memberships"].__setitem__(0, dict(r["memberships"][0], multiplicity="0")))
        bad(lambda r: r["memberships"].__setitem__(0, dict(r["memberships"][0], multiplicity=1)))
        bad(lambda r: r["memberships"].__setitem__(0, dict(r["memberships"][0], column_indices=[0, 1])))
        run = bad(lambda r: r.pop("tuple_pool"))
        self.assertTrue(run.endpoints[1].detail)

    def test_plan_for_another_query_is_rejected(self):
        # A valid, self-consistent answer whose plan evaluates a different query.
        other = load("count_six")
        self.responses["B"] = other["responses"]["A"]
        run = self.run_with()
        self.assertEqual(self.status(run)["B"], "invalid")     # query_sha256 differs

    def test_context_and_plan_must_agree(self):
        self.responses["B"] = copy.deepcopy(self.responses["B"])
        self.responses["B"]["context"]["profile_sha256"] = "1" * 64
        run = self.run_with()
        # one each: the first wins the tie and the other is reported
        self.assertEqual(sorted(self.status(run).values()), ["context-mismatch", "usable"])
        left = [e for e in run.endpoints if e.status == "context-mismatch"][0]
        self.assertEqual(left.detail, "differs in profile_sha256")

    def test_majority_decides_the_reference(self):
        responses = {"A": self.responses["A"], "B": self.responses["B"], "C": self.responses["B"]}
        responses["A"] = copy.deepcopy(responses["A"])
        responses["A"]["context"]["catalog_sha256"] = "2" * 64
        run = run_v1(self.doc["query"], dispatch=fake_dispatch(responses))
        self.assertEqual({e.name: e.status for e in run.endpoints},
                         {"A": "context-mismatch", "B": "usable", "C": "usable"})

    def test_evaluation_query_must_be_the_one_sent(self):
        self.assertTrue(same_query("SELECT ?x WHERE { ?x a <urn:A> }",
                                   "SELECT ?x WHERE { ?x a <urn:A> }"))
        self.assertFalse(same_query("SELECT ?x WHERE { ?x a <urn:A> }",
                                    "SELECT ?x WHERE { ?x a <urn:B> }"))
        self.assertFalse(same_query("SELECT ?x WHERE { ?x a <urn:A> }", "not sparql"))
        # the catalog prologue may be added by the endpoint
        self.assertTrue(same_query("SELECT ?p WHERE { ?p a bto:Patient }",
                                   "PREFIX bto: <https://w3id.org/brainteaser/ontology/schema/>\n"
                                   "SELECT ?p WHERE { ?p a bto:Patient }"))

    def test_a_site_below_its_level_still_gives_a_valid_empty_contribution(self):
        doc = load("site_below_level")
        run = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
        self.assertEqual({e.status for e in run.endpoints}, {"usable"})
        self.assertEqual(rows_of(run.result), expected_of(doc))
        b = next(e for e in run.endpoints if e.name == "B")
        self.assertEqual(b.tuples, 0)

    def test_no_endpoint_at_all(self):
        run = run_v1(self.doc["query"], dispatch=fake_dispatch({}))
        self.assertIsNone(run.result)
        self.assertTrue(run.error)


class LimitsTests(SimpleTestCase):
    def test_nothing_is_truncated_when_a_limit_is_hit(self):
        doc = load("count_six")
        # the count is evaluated on weighted rows (one per binding): a limit below one row still stops it
        with override_settings(HDN_V1_MAX_EXPANDED_ROWS=0):
            run = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
        self.assertIsNone(run.result)
        self.assertIn("exceed", run.error)
        with override_settings(HDN_V1_MAX_JOIN_ROWS=0):
            run = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
        self.assertIsNone(run.result)
        self.assertIn("join", run.error)


class SameQueryTests(SimpleTestCase):
    def test_blank_node_labels_do_not_make_two_translations_differ(self):
        q = "PREFIX t: <urn:t:> SELECT ?x WHERE { ?x t:a [ t:b ?y ] . ?x t:c [] }"
        self.assertTrue(same_query(q, q))
        self.assertTrue(same_query(q, q.replace("SELECT", "SELECT  ")))
        self.assertFalse(same_query(q, q.replace("t:c", "t:d")))


class MergeAndJoinTests(SimpleTestCase):
    def test_hash_join_multiplies_multiplicities_and_keeps_unit_components(self):
        from rdflib import Literal, URIRef
        u = lambda s: URIRef("urn:" + s)    # noqa: E731
        a = Counter({(u("p1"), u("d")): 2})
        b = Counter({(u("q1"), u("d")): 3, (u("q2"), u("e")): 5})
        out, vars_, shared = recompose._hash_join(a, ["p", "d"], b, ["q", "d"], 100)
        self.assertEqual((vars_, shared), (["p", "d", "q"], ["d"]))
        self.assertEqual(out, Counter({(u("p1"), u("d"), u("q1")): 6}))
        # a component without variables multiplies, adds no column
        unit = Counter({(): 4})
        out, vars_, _ = recompose._hash_join(a, ["p", "d"], unit, [], 100)
        self.assertEqual((vars_, out), (["p", "d"], Counter({(u("p1"), u("d")): 8})))
        # literals join by term, datatype included
        x = Counter({(Literal(1),): 1})
        y = Counter({(Literal("1"),): 1})
        self.assertEqual(recompose._hash_join(x, ["v"], y, ["v"], 10)[0], Counter())


class ExplainTests(SimpleTestCase):
    def test_text_plan_shows_endpoints_components_sites_joins_and_timing(self):
        doc = load("two_sites_c9orf72_sod1")
        run = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"], historic=("B",)))
        text = explain.render_text(run.explain)
        for needle in ("QUERY PLAN", "legacy-format", "component b0.c0", "[site_unique_bag]",
                       "from sites", "merged", "Distinct", "BGP b0", "timing", "endpoints used 1/2"):
            self.assertIn(needle, text)

    def test_text_plan_with_join_steps_and_all_sites(self):
        doc = load("two_sites_c9orf72_sod1")
        run = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
        text = explain.render_text(run.explain)
        self.assertIn("hash join + b0.c1 on ?d", text)
        self.assertIn("A: 1 bindings", text)
        self.assertEqual(run.explain["plan"]["bgps"][0]["components"][0]["id"], "b0.c0")
        json.dumps(run.explain)         # the inspector data is plain JSON

    def test_optional_with_a_site_left_out_carries_a_warning(self):
        doc = load("optional_match_in_other_site")
        full = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
        self.assertEqual(full.explain["caveats"], [])
        part = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"], down=("A",)))
        self.assertTrue(part.explain["caveats"])
        self.assertIn("OPTIONAL", part.explain["caveats"][0])

    def test_no_plan_is_explained(self):
        doc = load("unplannable_exists")
        run = run_v1(doc["query"], dispatch=fake_dispatch(doc["responses"]))
        text = explain.render_text(run.explain)
        self.assertIn("no-plan", text)
        self.assertIn("plan     none", text)


class AnalyticsTests(SimpleTestCase):
    def result(self, vars_, rows):
        return {"form": "SELECT", "vars": vars_, "boolean": None,
                "rows": [{"cells": [{"type": "literal", "value": str(v)} for v in r], "count": n}
                         for r, n in rows], "total_rows": sum(n for _, n in rows)}

    def test_age_distribution_reads_bracket_and_count(self):
        res = self.result(["bracket", "n"], [(("<40", 3), 1), (("40-60", 7), 1)])
        res["rows"] = [{"cells": [{"type": "literal", "value": b}, {"type": "literal", "value": str(n)}],
                        "count": 1} for b, n in (("<40", 3), ("40-60", 7))]
        self.assertEqual(analytics.age_distribution(res),
                         [{"bracket": "<40", "n": "3"}, {"bracket": "40-60", "n": "7"}])
        self.assertEqual(analytics.age_distribution(self.result(["x"], [])), [])

    def test_kl_divergence_matches_a_direct_computation(self):
        import numpy as np
        true, false = [40, 50, 55, 60, 62], [30, 35, 70, 75]
        rows = [((a, "true"), 1) for a in true] + [((a, "false"), 1) for a in false]
        res = self.result(["ageOn", "b"], rows)
        got = analytics.kl_divergence(res)
        bins = np.linspace(30, 75, 11)
        p, _ = np.histogram(true, bins=bins)
        q, _ = np.histogram(false, bins=bins)
        eps = 1e-9
        tot = (p + q + 2 * eps).sum()
        pp, qq = (p + eps) / tot, (q + eps) / tot
        self.assertAlmostEqual(got["kl_divergence"], float((pp * np.log(pp / qq)).sum()))
        self.assertEqual(len(got["distribution_true"]), 10)
        self.assertIsNone(analytics.kl_divergence(self.result(["ageOn", "b"], []))["kl_divergence"])

    def test_multiplicity_counts_in_the_distribution(self):
        one = analytics.kl_divergence(self.result(["ageOn", "b"], [((40, "true"), 3), ((60, "false"), 1)]))
        three = analytics.kl_divergence(self.result(
            ["ageOn", "b"], [((40, "true"), 1)] * 3 + [((60, "false"), 1)]))
        self.assertAlmostEqual(one["kl_divergence"], three["kl_divergence"])


class SharedContractTests(SimpleTestCase):
    def test_hdn_components_is_the_endpoints_copy(self):
        """When the endpoint's repository is next to Central, the contract module must be identical."""
        theirs = Path(__file__).resolve().parents[3] / "myapp" / "hdn_components.py"
        if not theirs.is_file():
            self.skipTest("endpoint repository not found next to Central")
        ours = Path(hc.__file__)
        self.assertEqual(ours.read_bytes().replace(b"\r\n", b"\n"), theirs.read_bytes().replace(b"\r\n", b"\n"))


class DispatchMeasureTests(SimpleTestCase):
    """The size of each answer and the choice of endpoints, used by the experiments."""

    def test_reply_records_the_size_of_the_answer_and_dispatch_can_be_restricted(self):
        from unittest import mock

        from catalogapp import dispatch as d

        class Resp:
            status_code = 200
            content = b'{"boolean": true}'

            def raise_for_status(self):
                pass

            def json(self):
                return {"boolean": True}

        eps = [SimpleNamespace(name="A", url="http://a"), SimpleNamespace(name="B", url="http://b")]
        with mock.patch("catalogapp.dispatch.requests.post", return_value=Resp()) as post:
            replies = d.dispatch_detailed({"query": "ASK {}"}, endpoints=eps[:1])
        self.assertEqual([r.endpoint.name for r in replies], ["A"])
        self.assertEqual(replies[0].bytes, len(Resp.content))
        self.assertEqual(post.call_count, 1)

    def test_the_inspector_reports_bytes(self):
        doc = load("two_sites_c9orf72_sod1")

        def dispatch(fields, accept=None):
            return [Reply(ep(n), data=env, elapsed_ms=5, bytes=1234) for n, env in doc["responses"].items()]
        run = run_v1(doc["query"], dispatch=dispatch)
        self.assertEqual([e["bytes"] for e in run.explain["endpoints"]], [1234, 1234])
        self.assertIn("1234 B", explain.render_text(run.explain))
