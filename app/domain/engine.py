from collections import Counter
from dataclasses import dataclass
from bisect import bisect_right

from .measurements import (Interval, canonical_text, coverage, day, fixed_text,
                           integer, symbol, to_fixed, unit)


def viable(row, requested, due, tolerance, max_days):
    if type(row.get("paused")) is not bool:
        raise ValueError("证书状态无效")
    if row["paused"]:
        return "paused", None
    if day(row["until"]) < due:
        return "scope_expired", None
    lead = integer(row["lead_days"], 0, 365)
    if lead > max_days:
        return "lead_days", None
    error = integer(row["uncertainty"], 1, 100000)
    if error > tolerance:
        return "uncertainty", None
    span = next((span for span in coverage(row) if span.contains(requested)), None)
    if span is None:
        return "range_gap", None
    return None, span


def evaluate(query, records, policy, context):
    method = query.get("method")
    if method not in ("pressure", "force"):
        raise ValueError("请输入校准方法")
    model = symbol(query.get("model", ""))
    prior = symbol(query.get("prior_lab", ""))
    requested = Interval.measure(query.get("low"), query.get("high"), unit(query.get("unit"), method))
    due = day(query.get("due"))
    tolerance = integer(query.get("max_uncertainty"), 1, 100000)
    max_days = integer(query.get("max_days", policy["max_days"]), 1, 365)
    limit = integer(query.get("limit", policy["limit"]), 1, policy["limit"])
    holds = Counter()
    candidates = []
    for row in records:
        if row.get("method") != method:
            continue
        try:
            channels = ["method"]
            if model and model in {symbol(term) for term in row["catalog"]}:
                channels.append("model")
            if prior and prior == symbol(row["lab"]):
                channels.append("prior_lab")
            reason, span = viable(row, requested, due, tolerance, max_days)
            if reason:
                holds[reason] += 1
                continue
            score = sum(policy["weights"][channel] for channel in channels)
            margin = min(requested.start - span.start, span.stop - requested.stop)
            item = {"id": row["id"], "lab": row["lab"], "certificate": row["ticket"], "channels": channels,
                    "deadline": row["until"], "lead_days": row["lead_days"], "uncertainty": row["uncertainty"],
                    "scope": [canonical_text(span.start), canonical_text(span.stop)],
                    "minimum_margin": canonical_text(margin)}
            candidates.append((-score, row["lead_days"], row["uncertainty"], -margin, row["id"], item))
        except (KeyError, TypeError, ValueError):
            holds["malformed_scope"] += 1
    candidates.sort(key=lambda row: row[:-1])
    return {"items": [row[-1] for row in candidates[:limit]], "excluded": dict(holds), "method": method,
            "input_interval": [canonical_text(requested.start), canonical_text(requested.stop)],
            "policy_revision": policy["revision"]}


@dataclass(frozen=True, order=True)
class FixedSpan:
    start: int
    stop: int

    def contains(self, other):
        return self.start <= other.start <= other.stop <= self.stop


@dataclass(frozen=True)
class CompiledRecord:
    row: dict
    catalog_symbols: frozenset
    catalog_error: bool
    lab_symbol: str
    lab_error: bool
    paused_valid: bool
    until_date: object
    until_error: bool
    lead_days: object
    lead_error: bool
    uncertainty: object
    uncertainty_error: bool
    spans: tuple
    span_starts: tuple
    scope_error: bool


def _compile_spans(row):
    factor = unit(row["unit"], row["method"])
    bands = row["bands"]
    if not isinstance(bands, list) or not 1 <= len(bands) <= 100:
        raise ValueError("证书的量程列表无效")
    ranges = []
    for lo, hi in bands:
        bounds = Interval.measure(lo, hi, factor)
        ranges.append(FixedSpan(to_fixed(bounds.start), to_fixed(bounds.stop)))
    ranges.sort()
    merged = []
    for span in ranges:
        if merged and span.start <= merged[-1].stop:
            previous = merged.pop()
            span = FixedSpan(previous.start, max(previous.stop, span.stop))
        merged.append(span)
    return tuple(merged)


def compile_records(records):
    """Compile a pinned generation snapshot once for batch replay.

    Expensive decimal parsing and scope merging happen a single time per
    certificate; the per-inquiry loop then uses exact integer fixed point.
    """
    compiled = []
    for row in records:
        catalog_symbols = frozenset()
        catalog_error = False
        try:
            catalog_symbols = frozenset(symbol(term) for term in row["catalog"])
        except (KeyError, TypeError, ValueError):
            catalog_error = True
        lab_symbol, lab_error = "", False
        try:
            lab_symbol = symbol(row["lab"])
        except (KeyError, TypeError, ValueError):
            lab_error = True
        paused_valid = type(row.get("paused")) is bool
        until_date, until_error = None, False
        try:
            until_date = day(row["until"])
        except (KeyError, TypeError, ValueError):
            until_error = True
        lead_days, lead_error = None, False
        try:
            lead_days = integer(row["lead_days"], 0, 365)
        except (KeyError, TypeError, ValueError):
            lead_error = True
        uncertainty, uncertainty_error = None, False
        try:
            uncertainty = integer(row["uncertainty"], 1, 100000)
        except (KeyError, TypeError, ValueError):
            uncertainty_error = True
        spans, scope_error = (), False
        try:
            spans = _compile_spans(row)
        except (KeyError, TypeError, ValueError):
            scope_error = True
        span_starts = tuple(span.start for span in spans)
        compiled.append(CompiledRecord(row, catalog_symbols, catalog_error, lab_symbol, lab_error,
                                       paused_valid, until_date, until_error, lead_days, lead_error,
                                       uncertainty, uncertainty_error, spans, span_starts,
                                       scope_error))
    return compiled


def _covers(comp, requested):
    """Return the merged span covering requested, or None.

    Merged spans are sorted and disjoint; the last span whose start is not past
    the requested start is the only possible cover (its stop must reach the
    requested stop).
    """
    index = bisect_right(comp.span_starts, requested.start) - 1
    if index >= 0 and comp.spans[index].stop >= requested.stop:
        return comp.spans[index]
    return None


def _viable_compiled(comp, requested, due, tolerance, max_days):
    row = comp.row
    if not comp.paused_valid:
        raise ValueError("证书状态无效")
    if row["paused"]:
        return "paused", None
    if comp.until_error:
        raise ValueError("证书有效期无效")
    if comp.until_date < due:
        return "scope_expired", None
    if comp.lead_error:
        raise ValueError("证书交期无效")
    if comp.lead_days > max_days:
        return "lead_days", None
    if comp.uncertainty_error:
        raise ValueError("证书不确定度无效")
    if comp.uncertainty > tolerance:
        return "uncertainty", None
    if comp.scope_error:
        raise ValueError("证书的量程列表无效")
    span = _covers(comp, requested)
    if span is None:
        return "range_gap", None
    return None, span


def evaluate_compiled(query, compiled, policy):
    """Same rules as :func:`evaluate` over :func:`compile_records` output.

    ``query`` is the canonical normalized inquiry produced by
    :func:`app.replay.canonical_inquiry` (base-unit decimal strings).
    """
    method = query.get("method")
    if method not in ("pressure", "force"):
        raise ValueError("请输入校准方法")
    model = query.get("model", "") or ""
    prior = query.get("prior_lab", "") or ""
    requested_interval = Interval.measure(query.get("low"), query.get("high"),
                                         unit(query.get("unit"), method))
    requested = FixedSpan(to_fixed(requested_interval.start), to_fixed(requested_interval.stop))
    due = day(query.get("due"))
    tolerance = integer(query.get("max_uncertainty"), 1, 100000)
    max_days = integer(query.get("max_days", policy["max_days"]), 1, 365)
    limit = integer(query.get("limit", policy["limit"]), 1, policy["limit"])
    holds = Counter()
    ranked = []
    for comp in compiled:
        row = comp.row
        if row.get("method") != method:
            continue
        try:
            channels = ["method"]
            if model:
                if comp.catalog_error:
                    raise ValueError("证书目录无效")
                if model in comp.catalog_symbols:
                    channels.append("model")
            if prior:
                if comp.lab_error:
                    raise ValueError("实验室名称无效")
                if prior == comp.lab_symbol:
                    channels.append("prior_lab")
            reason, span = _viable_compiled(comp, requested, due, tolerance, max_days)
            if reason:
                holds[reason] += 1
                continue
            score = sum(policy["weights"][channel] for channel in channels)
            margin = min(requested.start - span.start, span.stop - requested.stop)
            # Cheap total-order key identical to the raw engine's sort key;
            # item wording is materialized only for the returned top limit.
            key = (-score, comp.lead_days, comp.uncertainty, -margin, row["id"])
            ranked.append((key, comp, span, margin, channels))
        except (KeyError, TypeError, ValueError):
            holds["malformed_scope"] += 1
    ranked.sort(key=lambda entry: entry[0])
    items = []
    for key, comp, span, margin, channels in ranked[:limit]:
        row = comp.row
        items.append({"id": row["id"], "lab": row["lab"], "certificate": row["ticket"],
                      "channels": channels, "deadline": row["until"],
                      "lead_days": comp.lead_days, "uncertainty": comp.uncertainty,
                      "scope": [fixed_text(span.start), fixed_text(span.stop)],
                      "minimum_margin": fixed_text(margin)})
    return {"items": items, "excluded": dict(holds), "method": method,
            "input_interval": [fixed_text(requested.start), fixed_text(requested.stop)],
            "policy_revision": policy["revision"]}
