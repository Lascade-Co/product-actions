#!/usr/bin/env python3
"""Stripe revenue digests built on the shared email shell."""
import email_shell as shell
from revenue_model import format_money

STRIPE_DASHBOARD = "https://dashboard.stripe.com/payments"


def _money(amount, prefix=""):
    return "unavailable" if amount is None else f"{prefix}${format_money(amount)}"


def render(model, *, travelanimator=False):
    """Return the metric tail and HTML body; the caller composes the subject."""
    m = model
    brand = "Travel Animator" if travelanimator else "MarineRadar"
    title = f"{brand} web revenue"
    if m["today_total"] is None:
        tail = "Revenue unavailable"
    else:
        tail = (f"{_money(m['today_total'])} "
                f"({m['today_count']} purchase{'s' if m['today_count'] != 1 else ''})")
        if m["today_refund_total"] is None or m["month_net"] is None:
            tail += " · Stripe data incomplete"
    preheader = f"{tail} · {_money(m['month_total'])} month to date"
    body = shell.masthead(
        "Daily revenue digest", title,
        lead=f"{m['date_str']} · Since {m['cutoff_str']}",
    )
    body += shell.section_open()
    body += shell.cell(shell.h2("Revenue at a Glance"), "32px 40px 0 40px")
    revenue = "Revenue unavailable" if m["today_total"] is None else f"{_money(m['today_total'])} revenue"
    refunds = ("Refunds unavailable" if m["today_refund_total"] is None
               else f"{_money(m['today_refund_total'])} refunded")
    summary = shell.p(f"{revenue} · {refunds}").replace("Margin:0;", "Margin:0 0 20px 0;", 1).replace(
        "color:#222222;", "color:#222222; text-align:left;", 1
    )
    stats = shell.stat_grid([
        ("—" if value is None else value, label, color)
        for value, label, color in [
            (m["today_count"], "Purchases", shell.GREEN),
            (m["today_refund_count"], "Refunds", shell.RED),
            (m["month_count"], "MTD sales", shell.INK),
            (m["month_refund_count"], "MTD refunds", shell.RED),
        ]
    ])
    # The reference places zero font size and centering on the body cell,
    # directly around the four-column MSO ghost table and metric cards.
    stats = stats.removeprefix('<div style="font-size:0; text-align:center;">\n')
    stats = stats.removesuffix('</div>\n')
    stats = stats.replace('\n<![endif]-->\n<!--[if mso]>\n', '\n')
    body += (
        '<tr><td style="padding:16px 40px 0 40px; font-size:0; text-align:center;" '
        'class="body-cell">' + summary + stats + '</td></tr>\n'
    )
    if m["packs"]:
        heading = "Purchases by Price" if travelanimator else "Credit Pack Breakdown"
        body += shell.cell(shell.h2(heading), "32px 40px 0 40px")
        body += shell.cell(shell.table(
            ["Price" if travelanimator else "Pack", "Count", "Total"],
            [[f"${pack['amount']}", pack["count"], f"${format_money(pack['total'])}"]
             for pack in m["packs"]],
            aligns=["left", "right", "right"],
        ))
    if m.get("sources"):
        body += shell.cell(shell.h2("Purchase Source"), "32px 40px 0 40px")
        body += shell.cell(shell.table(
            ["Source", "Count", "Total"],
            [[src["source"], src["count"], f"${format_money(src['total'])}"]
             for src in m["sources"]],
            aligns=["left", "right", "right"],
        ))
    body += shell.cell(shell.h2("Month to Date"), "32px 40px 0 40px")
    body += shell.cell(shell.small(m["month_label"]))
    body += shell.cell(shell.table(
        ["Metric", "Amount"],
        [["Total Revenue", _money(m["month_total"])],
         ["Total Refunded", _money(m["month_refund_total"], "−")],
         ["Net Revenue", _money(m["month_net"])]],
        aligns=["left", "right"],
    ))
    description = "Daily credit-pack purchases and refunds from Stripe."
    if travelanimator:
        description = "Daily web purchases and completed refunds from Stripe."
        body += shell.cell(shell.h2("Notes"), "32px 40px 0 40px")
        body += shell.cell(shell.small(
            "Only the dedicated Travel Animator Stripe account is included. "
            "Sales on the shared Lascade account are excluded. "
            "Net revenue is USD sales less completed refunds, before Stripe fees."
        ))
        body += shell.cell(shell.small(
            "We group charges and refunds by creation time. Those that complete after "
            "the 5:00 AM cutoff may be missed by both daily editions. "
            "We do not reconcile late completions."
        ))
        if m["today_total"] is None or m["today_refund_total"] is None or m["month_net"] is None:
            body += shell.cell(shell.small("Some Stripe reads failed. A dash means the count is unavailable."))
    body += shell.cell(shell.button("View in Stripe", STRIPE_DASHBOARD))
    body += shell.section_close() + shell.spacer()
    return tail, shell.document(
        title, preheader, body,
        shell.footer(
            f"{brand} revenue digest",
            [description, "Sent automatically by Lascade"],
            links=[("Stripe dashboard", STRIPE_DASHBOARD)],
        ),
    )
