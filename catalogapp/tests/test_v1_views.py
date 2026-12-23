"""Pages and endpoints that run queries on the v1 protocol, and the legacy path beside it.

The fake endpoints build real v1 answers with the shared contract module
(``catalogapp/hdn_components.py``): one component with all the variables of the
query and the rows the test gives.
"""
import json
import re
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings

from catalogapp import hdn_components as hc
from catalogapp import network
from catalogapp.dispatch import Reply
from catalogapp.queries import PROLOGUE
from catalogapp.rewriting import service

CTX = hc.context("a" * 64, "b" * 64, "c" * 64)
ONE_COMPONENT = lambda bid, atoms: [(list(range(len(atoms))), "site_unique_bag")]    # noqa: E731


def uri(v):
    return {"type": "uri", "value": v}


def lit(v, datatype=None):
    d = {"type": "literal", "value": str(v)}
    if datatype:
        d["datatype"] = datatype
    return d


def answer(query, rows):
    """The v1 answer of a site whose single component has ``rows`` (dicts: variable -> term)."""
    q = query.strip()
    try:
        plan = hc.build_plan(q, ONE_COMPONENT)
    except hc.Unplannable:
        plan = hc.build_plan(PROLOGUE + q, ONE_COMPONENT)
    comp = plan["components"][0]
    pool = hc.PoolBuilder()
    for row in rows:
        pool.add(comp["id"], range(len(comp["vars"])), [row[v] for v in comp["vars"]], 1)
    return hc.envelope(q, CTX, plan, pool.pool, pool.memberships())


def fake_dispatch(rows_by_site, record=None, historic=()):
    def dispatch(fields, accept=None):
        if record is not None:
            record.append(fields)
        out = []
        for name, rows in rows_by_site.items():
            ep = SimpleNamespace(name=name, url=f"http://{name}.example", logo_url="")
            if name in historic:
                out.append(Reply(ep, data={"head": {"vars": []}, "results": {"bindings": []}}))
            else:
                out.append(Reply(ep, data=answer(fields["query"], rows), elapsed_ms=3))
        return out
    return dispatch


def patch_v1(rows_by_site, **kw):
    return mock.patch("catalogapp.v1.run.dispatch_detailed", fake_dispatch(rows_by_site, **kw))


class Base(TestCase):
    def setUp(self):
        self.c = Client()
        User.objects.create_user("u", password="pw-123456")
        self.c.login(username="u", password="pw-123456")


PATIENTS = {"A": [{"pat": uri("urn:A:1")}, {"pat": uri("urn:A:2")}], "B": [{"pat": uri("urn:B:1")}]}


class CatalogQueryTests(Base):
    def test_catalog_page_offers_the_choice_and_defaults_to_legacy(self):
        html = self.c.get("/catalog/").content.decode()
        self.assertEqual(len(re.findall(r'name="mode" id="(?:query|analytics)-mode-v1"', html)), 2)
        self.assertRegex(html, r'id="query-mode-legacy" value="legacy" checked')
        with override_settings(HDN_DEFAULT_EXECUTION="v1"):
            html = self.c.get("/catalog/").content.decode()
        self.assertRegex(html, r'id="query-mode-v1" value="v1" checked')

    def test_v1_query_rebuilds_the_global_result_and_shows_the_plan(self):
        sent = []
        with patch_v1(PATIENTS, record=sent):
            r = self.c.post("/catalog/query/", {"id": "q02_L1", "disease": "NCIT:C34373", "mode": "v1"})
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn("2/2", html)                       # both endpoints used
        self.assertIn("protocol v1", html)
        self.assertRegex(html, r"<td[^>]*>3</td>")       # COUNT(DISTINCT ?pat) over the federation
        for needle in ("Query plan", "component b0.c0", "from sites", "Download plan (JSON)"):
            self.assertIn(needle, html)
        # the whole query is sent once, with no per-endpoint rewriting
        self.assertEqual(len(sent), 1)
        self.assertIn("COUNT(DISTINCT ?pat)", sent[0]["query"])
        self.assertNotIn("analytics_key", sent[0])

    def test_v1_leaves_out_endpoints_that_answer_in_the_historic_format(self):
        with patch_v1(PATIENTS, historic=("B",)):
            html = self.c.post("/catalog/query/", {"id": "q02_L1", "disease": "NCIT:C34373",
                                                   "mode": "v1"}).content.decode()
        self.assertIn("1/2", html)
        self.assertIn("answers in the historic format", html)
        self.assertRegex(html, r"<td[^>]*>2</td>")        # only A's two patients

    def test_invalid_parameters_are_refused_in_both_paths(self):
        for mode in ("v1", "legacy"):
            with patch_v1(PATIENTS):
                r = self.c.post("/catalog/query/", {"id": "q02_L1", "disease": "not-a-disease", "mode": mode})
            self.assertEqual(r.status_code, 400)

    def test_unknown_mode_falls_back_to_the_default(self):
        with patch_v1(PATIENTS), mock.patch("catalogapp.views.dispatch", return_value=([], [])) as legacy:
            self.c.post("/catalog/query/", {"id": "q02_L1", "disease": "NCIT:C34373", "mode": "bogus"})
        legacy.assert_called_once()

    def test_legacy_path_is_unchanged_and_hints_at_v1_endpoints(self):
        ep = SimpleNamespace(name="A", logo_url="")
        env = answer("ASK {}", [])
        with mock.patch("catalogapp.views.dispatch", return_value=([(ep, env)], [])):
            html = self.c.post("/catalog/query/", {"id": "q02_L1", "disease": "NCIT:C34373",
                                                   "mode": "legacy"}).content.decode()
        self.assertIn("answered in the v1 format", html)
        self.assertNotIn("protocol v1", html)
        # a normal historic answer still works
        hist = {"head": {"vars": ["n"]},
                "results": {"bindings": [{"n": {"type": "literal", "value": "7"}}]}}
        with mock.patch("catalogapp.views.dispatch", return_value=([(ep, hist)], [])):
            html = self.c.post("/catalog/query/", {"id": "q02_L1", "disease": "NCIT:C34373",
                                                   "mode": "legacy"}).content.decode()
        self.assertIn("1/1", html)
        self.assertIn(">7<", html)


class AnalyticsTests(Base):
    def test_age_distribution_from_v1(self):
        def onset(site, i, age):
            return {"pat": uri(f"urn:{site}:{i}"), "ev": uri(f"urn:{site}:ev{i}"),
                    "ageOn": lit(age, "http://www.w3.org/2001/XMLSchema#float")}
        rows = {"A": [onset("A", 1, 30), onset("A", 2, 50)], "B": [onset("B", 1, 70), onset("B", 2, 90)]}
        with patch_v1(rows):
            r = self.c.post("/catalog/run_analytics/", {
                "query_key": "ageDist", "disease": "NCIT:C34373", "age1": "40", "age2": "60", "age3": "80",
                "mode": "v1"})
        j = r.json()
        self.assertEqual(j["mode"], "v1")
        self.assertEqual({x["name"] for x in j["responders"]}, {"A", "B"})
        self.assertEqual(j["failed"], [])
        got = {x["bracket"]: x["n"] for x in j["results"]}
        self.assertEqual(sorted(got.values()), ["1", "1", "1", "1"])    # four brackets, one patient each
        self.assertEqual(len(got), 4)
        self.assertIn("Query plan", j["explain_html"])

    def test_kl_divergence_from_v1_gives_each_endpoint_and_the_federation(self):
        def onset(site, i, age, b):
            return {"pat": uri(f"urn:{site}:{i}"), "ev": uri(f"urn:{site}:ev{i}"),
                    "ageOn": lit(age, "http://www.w3.org/2001/XMLSchema#float"),
                    "b": lit(b, "http://www.w3.org/2001/XMLSchema#boolean")}
        rows = {"A": [onset("A", i, 40 + i, "true") for i in range(5)] +
                     [onset("A", 10 + i, 60 + i, "false") for i in range(5)],
                "B": [onset("B", i, 50 + i, "true") for i in range(4)] +
                     [onset("B", 10 + i, 55 + i, "false") for i in range(4)]}
        with patch_v1(rows):
            j = self.c.post("/catalog/run_analytics/", {"query_key": "klDiv", "disease": "NCIT:C34373",
                                                        "mode": "v1"}).json()
        names = [x["endpoint"] for x in j["results"]]
        self.assertEqual(names, ["A", "B", "All endpoints"])
        self.assertTrue(all(isinstance(x["kl_divergence"], float) for x in j["results"]))

    def test_v1_analytics_without_a_usable_endpoint_explains_why(self):
        with patch_v1({"A": [], "B": []}, historic=("A", "B")):
            j = self.c.post("/catalog/run_analytics/", {"query_key": "klDiv", "disease": "NCIT:C34373",
                                                        "mode": "v1"}).json()
        self.assertEqual(j["results"], [])
        self.assertEqual(sorted(j["failed"]), ["A", "B"])
        self.assertTrue(j["error"])

    def test_legacy_analytics_still_goes_through_the_endpoints_own_answer(self):
        ep = SimpleNamespace(name="A", logo_url="")
        sent = {}

        def legacy(fields, accept=None):
            sent.update(fields)
            return [(ep, {"kl_divergence": 0.5})], []
        with mock.patch("catalogapp.views.dispatch", legacy):
            j = self.c.post("/catalog/run_analytics/", {"query_key": "klDiv", "disease": "NCIT:C34373",
                                                        "mode": "legacy"}).json()
        self.assertEqual(sent["analytics_key"], "klDiv")
        self.assertEqual(j["results"], [{"endpoint": "A", "kl_divergence": 0.5}])


class ComposeTests(Base):
    Q = "SELECT ?p WHERE { ?p a bto:Patient ; bto:hasDisease NCIT:C34373 }"

    def setUp(self):
        super().setUp()
        service._cache["version"] = None
        network.current_catalog_release()

    def post(self, sparql, mode):
        return self.c.post("/catalog/compose/run/", json.dumps({"sparql": sparql, "mode": mode}),
                           content_type="application/json")

    def test_v1_sends_the_whole_query_and_shows_the_received_plan(self):
        sent = []
        with patch_v1({"A": [{"p": uri("urn:A:1")}], "B": [{"p": uri("urn:B:1")}, {"p": uri("urn:B:2")}]},
                      record=sent):
            r = self.post(self.Q, "v1")
        self.assertEqual(r.status_code, 200)
        j = r.json()
        self.assertEqual(j["mode"], "v1")
        self.assertIsInstance(j["level"], int)       # level of the catalog rewriting (preview)
        self.assertIn("2/2", j["result_html"])
        self.assertIn("component b0.c0", j["explain_html"])
        self.assertEqual([f["query"] for f in sent], [self.Q])       # the user's text, once

    def test_v1_refuses_what_the_catalog_cannot_answer_with_the_reasons(self):
        with patch_v1({"A": []}):
            r = self.post("SELECT ?p WHERE { ?p a bto:Patient ; bto:deathDate ?d }", "v1")
        self.assertEqual(r.status_code, 422)
        self.assertTrue(any("deathDate" in x for x in r.json()["reasons"]))

    def test_v1_needs_a_published_catalog_and_a_query(self):
        from catalogapp.models import CatalogRelease
        self.assertEqual(self.post("", "v1").status_code, 400)
        CatalogRelease.objects.all().delete()
        service._cache["version"] = None
        self.assertEqual(self.post(self.Q, "v1").status_code, 409)

    def test_legacy_compose_is_unchanged(self):
        from catalogapp.rewriting import mediator
        from .test_rewriting import EPS, FakeNetwork
        net = FakeNetwork(EPS)
        real = mediator.execute
        with mock.patch("catalogapp.compose_views.mediator.execute", lambda p: real(p, dispatch=net.dispatch)):
            j = self.post(self.Q, "legacy").json()
        self.assertNotIn("mode", j)
        self.assertIn("plan", j)


class ExplainPageTests(Base):
    def test_requires_login(self):
        self.assertEqual(Client().get("/catalog/explain/").status_code, 302)
        self.assertEqual(Client().post("/catalog/explain/run/", "{}", content_type="application/json").status_code, 302)

    def test_page_and_navigation(self):
        html = self.c.get("/catalog/explain/").content.decode()
        self.assertIn("EXPLAIN ANALYZE", html)
        self.assertIn('href="/catalog/explain/"', self.c.get("/catalog/").content.decode())

    def test_run_returns_plan_result_and_machine_readable_data(self):
        q = "SELECT ?p WHERE { ?p a bto:Patient ; bto:hasDisease NCIT:C34373 }"
        with patch_v1(PATIENTS | {"A": [{"p": uri("urn:A:1")}], "B": []}):
            r = self.c.post("/catalog/explain/run/", json.dumps({"sparql": q}), content_type="application/json")
        j = r.json()
        self.assertIn("Query plan", j["explain_html"])
        self.assertIn("urn:A:1", j["result_html"])
        self.assertEqual(j["explain"]["used"], ["A", "B"])
        self.assertEqual(j["explain"]["plan"]["bgps"][0]["components"][0]["id"], "b0.c0")

    def test_empty_or_huge_query_is_refused(self):
        for body in ("", "x" * 20001):
            r = self.c.post("/catalog/explain/run/", json.dumps({"sparql": body}), content_type="application/json")
            self.assertEqual(r.status_code, 400)

    def test_untrusted_text_is_escaped(self):
        q = "SELECT ?p WHERE { ?p a bto:Patient ; bto:hasDisease NCIT:C34373 }"
        ep = SimpleNamespace(name="<script>alert(1)</script>", url="http://x", logo_url="")
        with mock.patch("catalogapp.v1.run.dispatch_detailed",
                        lambda f, accept=None: [Reply(ep, data=answer(f["query"], [{"p": uri("urn:<b>x</b>")}]))]):
            j = self.c.post("/catalog/explain/run/", json.dumps({"sparql": q}),
                            content_type="application/json").json()
        for html in (j["result_html"], j["explain_html"]):
            self.assertNotIn("<script>alert", html)
            self.assertNotIn("<b>x</b>", html)
