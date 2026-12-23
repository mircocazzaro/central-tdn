"""Central side of the hdn-components v1 protocol (see HDN_protocollo_componenti_v1.md).

``recompose``  merge of the sites' contributions, join of the components, global algebra.
``run``        dispatch, classification of the answers, agreement on plan, inspector data.
``explain``    text form of the query plan.
``analytics``  adapters from a v1 result to the analytics answers.
"""
from .run import run_v1  # noqa: F401
