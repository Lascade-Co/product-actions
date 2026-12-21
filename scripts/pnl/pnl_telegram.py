"""Rendering and delivery.

Rendering only; Telegram transport (retries, token redaction) is notify.py.
Three ways this silently failed to send, each hit in practice: an unescaped
exception string ("400 can't parse entities" — nothing delivered, on exactly the
day a source broke); a message over 4096 characters; and a truncation landing
mid-entity.
"""

from __future__ import annotations

from notify import escape
from pnl_money import (
    Amount,
    SourceValue,
    Unavailable,
    format_delta_usd,
    format_usd,
    headline,
    spend_label,
)

_LIMIT = 4096


def truncate(text: str, limit: int = _LIMIT) -> str:
    """Cut on a line boundary — never mid-entity, which would emit a half
    written ``&am`` and reproduce the failure being defended against.

    Warnings are appended after the table, so they are the first thing lost.
    The marker keeps that visible: a silently shortened warning list reads as a
    complete one.
    """
    if len(text) <= limit:
        return text
    marker = "\n… truncated"
    kept = []
    for line in text.split("\n"):
        candidate = "\n".join(kept + [line])
        if len(candidate) + len(marker) > limit:
            break
        kept.append(line)
    if not kept:
        return marker.lstrip("\n")
    return "\n".join(kept) + marker


def _shown(value: SourceValue) -> str:
    return format_usd(value.usd) if isinstance(value, Amount) else "unavailable"


def _line(label: str, value: SourceValue) -> str:
    return f"{escape(label)} · {escape(_shown(value))}"


def report_notes(report: dict) -> list[str]:
    """Use the same comparison and scope disclosures on the card and in text."""
    notes = []
    if report["spend"].get("Influencer") == Unavailable("outside PNL’s current month"):
        notes.append(f"Influencer spend is missing for {report['month_label']}.")
    dropped = report.get("comparison", {}).get("dropped", ())
    excluded = sorted(set(report.get("benchmark_exclusions", ())).union(dropped))
    if excluded:
        notes.append(f"Comparison excludes {', '.join(excluded)} from both periods.")
    if "apple_scope_adjustment" in report:
        adjustment = report["apple_scope_adjustment"]
        app = report["apple_scope_adam_id"]
        if isinstance(adjustment, Amount):
            notes.append(f"Apple Ads includes ${adjustment.usd:,.2f} for app {app} outside Metrics.")
        else:
            notes.append(f"Apple Ads spend outside Metrics for app {app} is unavailable.")
    cutoffs = report.get("cutoffs") or {}
    coverage = [
        f"{label} through {cutoffs[label]:%b %-d}."
        for label in (*report["revenue"], *report["spend"]) if label in cutoffs
    ]
    # Two dated sources fit on one line of the PNG card.
    notes.extend(" ".join(coverage[i:i + 2]) for i in range(0, len(coverage), 2))
    if "Play Store" in report["revenue"]:
        notes.append("Play Store gives no completion signal. We omit its latest sales day.")
    return notes


def render(report: dict) -> str:
    figures = headline(report)

    # Tags are structure and must not be escaped; everything interpolated into
    # them must be. Each part is its own line, and no tag spans a line, so
    # line-boundary truncation can never split one.
    parts = [
        f"<b>Marketing net</b> · {escape(report['month_label'])}",
        "",
        f"<b>Revenue · {escape(_shown(figures.revenue_total))}</b>",
    ]
    parts += [_line(label, value) for label, value in figures.revenue.items()]
    parts += ["", f"<b>Spend · {escape(_shown(figures.spend_total))}</b>"]
    parts += [_line(spend_label(report, label), value) for label, value in figures.spend.items()]
    net_label = "Partial net" if figures.partial else "Net"
    parts += ["", f"<b>{net_label} · {escape(_shown(figures.net))}</b>"]

    comparison = report.get("comparison")
    if comparison:
        value = comparison["value"]
        shown = format_delta_usd(value.usd) if isinstance(value, Amount) else "unavailable"
        parts.append(f"<b>{escape(comparison['label'])} · {escape(shown)}</b>")

    parts.extend(f"<i>{escape(note)}</i>" for note in report_notes(report))

    warnings = report.get("warnings") or []
    if warnings:
        parts.append("")
        parts += [f"⚠️ {escape(w)}" for w in warnings]

    return truncate("\n".join(parts))
