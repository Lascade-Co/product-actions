#!/usr/bin/env python3
"""Stripe API layer for the revenue digest. Never logs amounts or charge IDs."""


class NonUSDPresentment(ValueError):
    """The Travel Animator digest cannot sum non-USD amounts."""


def fetch_charges(api_key, since_unix, until_unix, *, strict=False):
    """Return succeeded charges in [since_unix, until_unix)."""
    return _fetch("charges", api_key, since_unix, until_unix, strict)


def fetch_refunds(api_key, since_unix, until_unix, *, strict=False):
    """Return refunds with status in [since_unix, until_unix)."""
    return _fetch("refunds", api_key, since_unix, until_unix, strict)


def _fetch(endpoint, api_key, since_unix, until_unix, strict):
    """Strict reads require USD and return None if any page is unavailable."""
    import requests

    items = []
    params = {"limit": 100, "created[gte]": since_unix, "created[lt]": until_unix}
    if endpoint == "charges":
        params["expand[]"] = "data.payment_intent"
    while True:
        try:
            resp = requests.get(
                f"https://api.stripe.com/v1/{endpoint}",
                params=params,
                auth=(api_key, ""),
                timeout=30,
            )
            if resp.status_code != 200:
                print(f"stripe {endpoint}: HTTP {resp.status_code}")
                return None if strict else items
            body = resp.json()
        except (requests.RequestException, ValueError):
            if not strict:
                raise
            return None

        if strict and (not isinstance(body, dict) or not isinstance(body.get("data"), list)
                       or not isinstance(body.get("has_more"), bool)):
            return None
        data = body.get("data", [])
        if not data:
            # After has_more, an empty page cannot confirm completion.
            if strict and ("starting_after" in params or body["has_more"]):
                return None
            return items
        for row in data:
            if strict:
                if (not isinstance(row, dict) or not isinstance(row.get("status"), str)
                        or not row["status"] or not row.get("currency")
                        or type(row.get("amount")) is not int or type(row.get("created")) is not int):
                    return None
                if row["currency"] != "usd":
                    raise NonUSDPresentment("Travel Animator requires USD presentment")
            if endpoint == "charges" and row.get("status") != "succeeded":
                continue
            if not since_unix <= row["created"] < until_unix:
                continue
            amount = row["amount"]
            if strict and endpoint == "charges":
                # A succeeded authorization can still be uncaptured or partially captured.
                amount = row.get("amount_captured")
                if type(amount) is not int:
                    return None
                if amount <= 0:
                    continue
            item = {
                "amount_cents": amount,
                "currency": row.get("currency", "usd"),
                "created": row["created"],
            }
            if endpoint == "charges":
                meta = row.get("metadata", {})
                pi = row.get("payment_intent")
                if strict and not isinstance(meta, dict):
                    return None
                if isinstance(pi, dict):
                    if strict and not isinstance(pi.get("metadata", {}), dict):
                        return None
                    meta = {**pi.get("metadata", {}), **meta}
                item["metadata"] = meta
            else:
                item["status"] = row.get("status")
            items.append(item)
        if not body.get("has_more"):
            return items
        if strict and (not data[-1].get("id") or data[-1]["id"] == params.get("starting_after")):
            return None
        params = {**params, "starting_after": data[-1]["id"]}
