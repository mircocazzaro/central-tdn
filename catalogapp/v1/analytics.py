"""Adapters from a v1 result to the answers the analytics pages consume.

Until now each endpoint computed its own analytics answer (``analytics_key``).
With v1 the endpoints only export components; Central rebuilds the result of
the catalog query and derives the analytics from it. The pages keep reading
the same JSON shape.
"""
import numpy as np


def _col(result, name):
    try:
        return result["vars"].index(name)
    except ValueError:
        return None


def _value(cell):
    return None if cell is None else cell["value"]


def age_distribution(result):
    """``[{"bracket", "n"}]`` from the rows of the age-bracket query (columns ``bracket`` and ``n``).

    The query already groups by bracket over the whole federation, so no
    per-endpoint sum is needed.
    """
    ib, i_n = _col(result, "bracket"), _col(result, "n")
    if ib is None or i_n is None:
        return []
    out = []
    for row in result["rows"]:
        out.append({"bracket": _value(row["cells"][ib]), "n": _value(row["cells"][i_n])})
    return out


def kl_divergence(result):
    """KL divergence between the age-at-onset distributions of bulbar and non-bulbar onset.

    Same computation as the endpoints' historic ``klDiv`` answer, on the rows
    ``ageOn`` and ``b`` of ``result``: ten bins over the range of all ages,
    additive smoothing, ``KL(P || Q)`` with P the bulbar distribution. Returns
    ``{"kl_divergence", "distribution_true", "distribution_false"}``; the
    divergence is ``None`` when there are no rows.
    """
    ia, ib = _col(result, "ageOn"), _col(result, "b")
    if ia is None or ib is None:
        return {"kl_divergence": None, "distribution_true": [], "distribution_false": []}
    ages_true, ages_false = [], []
    for row in result["rows"]:
        try:
            age = float(_value(row["cells"][ia]))
        except (TypeError, ValueError):
            continue
        bucket = ages_true if str(_value(row["cells"][ib])).lower() == "true" else ages_false
        bucket.extend([age] * row["count"])
    if not (ages_true or ages_false):
        return {"kl_divergence": None, "distribution_true": [], "distribution_false": []}
    all_ages = ages_true + ages_false
    bins = np.linspace(min(all_ages), max(all_ages), num=11)
    p_counts, _ = np.histogram(ages_true, bins=bins)
    q_counts, edges = np.histogram(ages_false, bins=bins)
    eps = 1e-9
    total = (p_counts + q_counts + 2 * eps).sum()
    p = (p_counts + eps) / total
    q = (q_counts + eps) / total
    kl = float((p * np.log(p / q)).sum())
    rng = lambda i: f"{edges[i]:.0f}–{edges[i + 1]:.0f}"   # noqa: E731
    return {"kl_divergence": kl,
            "distribution_true": [{"range": rng(i), "p": float(p[i])} for i in range(len(p))],
            "distribution_false": [{"range": rng(i), "p": float(q[i])} for i in range(len(q))]}
