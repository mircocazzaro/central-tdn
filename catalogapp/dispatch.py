"""Fan-out of a query to every registered endpoint, in parallel."""
import logging
import os
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import requests

from .models import Endpoint

log = logging.getLogger(__name__)

# Central must wait longer than the endpoints: their backend (Ontop) gets
# 10 s, and an endpoint in Galois mode first refills its tables from an LLM,
# which can take minutes. Endpoints are queried in parallel, so the wait is
# bounded by the slowest one. HDN_ENDPOINT_TIMEOUT overrides it.
ENDPOINT_TIMEOUT = int(os.getenv('HDN_ENDPOINT_TIMEOUT', '240'))
MAX_WORKERS = 16


@dataclass
class Reply:
    """What one endpoint did with a request: its JSON answer or the reason it has none."""
    endpoint: object
    data: object = None
    error: str = ''            # exception type name when there is no JSON answer
    elapsed_ms: int = 0
    http_status: int = 0
    bytes: int = 0             # size of the response body: what the endpoint sent out


def _post_timed(ep, fields, accept):
    t0 = time.monotonic()
    reply = Reply(ep)
    try:
        url = ep.url.rstrip('/') + '/sparql-protected/'
        resp = requests.post(
            url,
            data=urllib.parse.urlencode(fields, quote_via=urllib.parse.quote, safe=''),
            headers={
                'Accept': accept,
                'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8',
            },
            timeout=ENDPOINT_TIMEOUT,
        )
        reply.http_status = resp.status_code
        reply.bytes = len(resp.content)
        resp.raise_for_status()
        reply.data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        reply.error = type(exc).__name__
        log.warning("endpoint %s (%s) failed: %s", ep.name, ep.url, reply.error)
    reply.elapsed_ms = int((time.monotonic() - t0) * 1000)
    return reply


def dispatch_detailed(fields, accept='application/sparql-results+json', endpoints=None):
    """POST ``fields`` to the endpoints concurrently; one ``Reply`` per endpoint, in table order.

    Unlike ``dispatch`` it keeps the elapsed time, the size of the answer and the failure reason of each
    endpoint, which the query-plan inspector and the experiments show. ``endpoints`` restricts the request to
    those endpoints (default: all of them).
    """
    endpoints = list(Endpoint.objects.all()) if endpoints is None else list(endpoints)
    if not endpoints:
        return []
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(endpoints))) as pool:
        futures = [pool.submit(_post_timed, ep, fields, accept) for ep in endpoints]
        return [f.result() for f in futures]


def dispatch(fields, accept='application/sparql-results+json'):
    """POST ``fields`` to all endpoints concurrently.

    Returns a list of ``(endpoint, data)`` for the endpoints that answered with
    JSON, and the list of endpoints that did not (timeout, connection or HTTP
    error, non-JSON body). Order follows the endpoint table.
    """
    answered, failed = [], []
    for reply in dispatch_detailed(fields, accept):
        if reply.error:
            failed.append(reply.endpoint)
        else:
            answered.append((reply.endpoint, reply.data))
    return answered, failed


PROBE_TIMEOUT = 3


def _probe(ep):
    """True if the endpoint's server answers.

    Any HTTP answer below 500 counts as online, including 404: the endpoint
    replies 405 to a GET today, but Central should not depend on that exact
    status. Connection errors and timeouts, and 5xx answers, count as offline.
    """
    url = ep.url.rstrip('/') + '/sparql-protected/'
    try:
        resp = requests.get(url, timeout=PROBE_TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return False
    return resp.status_code < 500


def probe_all(endpoints):
    """Online flag for each endpoint, probed concurrently, in input order."""
    if not endpoints:
        return []
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(endpoints))) as pool:
        return list(pool.map(_probe, endpoints))
