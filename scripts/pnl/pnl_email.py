"""Render the Marketing Net report as a subject, HTML and plain text."""

from datetime import date

import email_shell as E
from pnl_email_chart import chart_block, chart_text
from pnl_money import Amount, SourceValue, format_delta_usd, format_usd, headline
from pnl_telegram import report_notes

TITLE = "Marketing net"
PLAY_NOTE = (
    "Play Store revenue is an estimate based on reported sales and the share "
    "of sales paid out in the last settled month."
)


def _shown(value: SourceValue) -> str:
    return format_usd(value.usd) if isinstance(value, Amount) else "unavailable"


def _march(delta: SourceValue) -> tuple[str, str]:
    """Subject wording and corresponding stat colour for the benchmark gap."""
    if not isinstance(delta, Amount):
        return "March comparison unavailable", E.INK
    if delta.usd < 0:
        return f"{format_usd(-delta.usd)} below March", E.RED
    if delta.usd > 0:
        return f"{format_usd(delta.usd)} above March", E.GREEN
    return "level with March", E.INK


def render(report: dict, chart_data: dict, today: date) -> tuple[str, str, str]:
    totals = headline(report)
    comparison = report["comparison"]
    label, delta = comparison["label"], comparison["value"]
    net = _shown(totals.net)
    partial = totals.partial
    net_label = "Partial net" if partial else "Net"
    gap = format_delta_usd(delta.usd) if isinstance(delta, Amount) else "unavailable"
    wording, colour = _march(delta)
    prefix = f"{TITLE} · {today:%a, %d %b} — "
    summary = "Net unavailable"
    subject = prefix + summary
    if isinstance(totals.net, Amount):
        headline_text = f"{net_label} {net}" if partial else net
        summary = f"{headline_text}, {wording}"
        subject = prefix + summary
        if report.get("benchmark_exclusions") and isinstance(delta, Amount):
            full = headline_text if partial else f"{net} net"
            comparable = comparison["current_net"].usd
            basis = f"Comparable net {format_usd(comparable)}"
            summary = f"{full} · {basis}, {wording}"
            # Keep the March difference beside the amount it measures.
            if totals.net.usd != comparable:
                stamp = f"{today:%a} {today.day} {today:%b}"
                subject = f"{TITLE} {stamp} {headline_text} ({format_usd(comparable)}—{wording})"

    # Keep the amount cards short enough for the shell's fixed-width mobile row.
    grid = E.stat_grid([
        (net if isinstance(totals.net, Amount) else "—", net_label, E.INK),
        (gap if isinstance(delta, Amount) else "—", label, colour),
    ])
    # stat_grid assigns the neutral heading colour to both amounts in dark
    # mode. Use the shell's semantic dark text colour on the signed gap only.
    hook = {E.GREEN: "badge-positive-dm", E.RED: "badge-critical-dm"}.get(colour)
    if hook:
        grid = grid.replace(f'color:{colour};" class="stat-value heading-dm"',
                            f'color:{colour};" class="stat-value {hook}"', 1)
    window = report["month_label"]
    body = [
        E.masthead(window, TITLE),
        E.section_open(),
        E.cell(grid),
        chart_block(chart_data),
    ]
    text = [f"{TITLE} · {window} {label}", summary, "", chart_text(chart_data)]

    for title, sources, total in (
        ("Revenue", totals.revenue, totals.revenue_total),
        ("Spend", totals.spend, totals.spend_total),
    ):
        rows = [(name, _shown(value)) for name, value in sources.items()]
        rows.append(("Total", _shown(total)))
        body.append(E.cell(E.table([title, "USD"], rows, aligns=["left", "right"])))
        text.extend(["", title])
        text.extend(f"{name}: {value}" for name, value in rows)

    notes = [*report_notes(report), PLAY_NOTE]
    body.extend(E.cell(E.small(note)) for note in notes)
    text.extend(["", *notes])
    warnings = report.get("warnings")
    if warnings:
        body.append(E.cell(E.callout("warning", "Warnings", " · ".join(warnings))))
        text.extend(["", "Warnings", *warnings])

    body.extend([E.section_close(), E.spacer()])
    html = E.document(subject, f"{window} · {summary}", "".join(body), "")
    return subject, html, "\n".join(text)
