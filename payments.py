"""Buying time with Stripe Checkout.

The card form is Stripe's own page, so card details never reach this server.
Time is added only after asking Stripe whether the payment went through, and
only once per payment, however many times we hear about it.
"""

import os
import threading
import time

import stripe

import accounts
from accounts import Problem

KEY = os.environ.get("TOAST_STRIPE_KEY", "")
WEBHOOK_SECRET = os.environ.get("TOAST_STRIPE_WEBHOOK_SECRET", "")
_cache, _cache_lock = {"at": 0.0, "packs": []}, threading.Lock()


def _parse_packs(text):
    """TOAST_STRIPE_PRICES=price_abc:10,price_def:50  (Stripe price ID : hours)"""
    packs = {}
    for part in filter(None, (p.strip() for p in text.split(","))):
        price, _, hours = part.partition(":")
        packs[price.strip()] = float(hours)
    if any(h <= 0 for h in packs.values()):
        raise ValueError("hours must be more than 0")
    return packs


HOURS = _parse_packs(os.environ.get("TOAST_STRIPE_PRICES", ""))


def ready():
    return bool(KEY and HOURS)


def key_problem():
    """Only the release account's restricted key. One of those can't change
    prices, products, payouts or settings, so neither can this server."""
    if KEY and not KEY.startswith("rk_live_") and not os.environ.get("TOAST_STRIPE_API"):
        return "TOAST_STRIPE_KEY must be a live restricted key (rk_live_...), not a full or test key"
    return None


def test_mode():
    return "_test_" in KEY


def _client():
    base = os.environ.get("TOAST_STRIPE_API")  # tests only
    return stripe.StripeClient(KEY, max_network_retries=2, **({"base_addresses": {"api": base}} if base else {}))


def packs():
    """What's for sale, with the amounts read from Stripe so they can't disagree."""
    if not ready():
        return []
    with _cache_lock:
        if time.time() - _cache["at"] > 600:
            found = []
            try:
                for price_id, hours in HOURS.items():
                    p = _client().v1.prices.retrieve(price_id)
                    if p.active and p.type == "one_time" and p.unit_amount:
                        found.append({"price": price_id, "hours": hours, "amount": p.unit_amount, "currency": p.currency,
                                      "label": money(p.unit_amount, p.currency)})
                    else:
                        print(f"[stripe] {price_id} skipped: it must be an active one-time price", flush=True)
            except stripe.StripeError as e:
                print(f"[stripe] prices: {type(e).__name__}", flush=True)
                return _cache["packs"]
            _cache.update(at=time.time(), packs=found)
        return _cache["packs"]


NO_CENTS = {"bif", "clp", "djf", "gnf", "jpy", "kmf", "krw", "mga", "pyg", "rwf", "vnd", "vuv", "xaf", "xof", "xpf"}


def money(amount, currency):
    text = f"{amount:,}" if currency in NO_CENTS else f"{amount / 100:,.2f}"
    return f"${text}" if currency == "usd" else f"{text} {currency.upper()}"


def checkout(user, price, origin):
    """Start a payment and return the address of Stripe's page."""
    pack = next((p for p in packs() if p["price"] == price), None)
    if not pack:
        raise Problem("That isn't for sale.", 404)
    try:
        s = _client().v1.checkout.sessions.create(params={
            "mode": "payment",
            "line_items": [{"price": price, "quantity": 1}],
            "customer_email": user["email"],
            "client_reference_id": str(user["id"]),
            # So buyers recognize the charge on their card statement.
            "payment_intent_data": {"statement_descriptor_suffix": "BYTESWAMP"},
            "success_url": origin + "/time?paid={CHECKOUT_SESSION_ID}",
            "cancel_url": origin + "/time",
        })
    except stripe.StripeError as e:
        print(f"[stripe] checkout: {type(e).__name__}", flush=True)
        raise Problem("Stripe isn't answering. Nothing was charged. Try again soon.", 502)
    accounts.run("INSERT INTO payments (id,user_id,price,seconds,created) VALUES (?,?,?,?,?)",
                 s.id, user["id"], price, int(pack["hours"] * 3600), time.time())
    return s.url


def settle(checkout_id):
    """Ask Stripe about one payment, and add its time if it's paid."""
    row = accounts.one("SELECT * FROM payments WHERE id=?", checkout_id)
    if not row or row["status"] != "pending":
        return row["status"] if row else None
    s = _client().v1.checkout.sessions.retrieve(checkout_id)
    if s.payment_status != "paid":
        if s.status == "expired":
            accounts.run("UPDATE payments SET status='expired' WHERE id=? AND status='pending'", checkout_id)
        return s.status
    with accounts.tx() as c:
        if c.execute("UPDATE payments SET status='paid', intent=?, amount=?, currency=? WHERE id=? AND status='pending'",
                     (s.payment_intent, s.amount_total, s.currency, checkout_id)).rowcount and row["user_id"]:
            accounts.post(c, row["user_id"], row["seconds"], "purchase", "pay:" + checkout_id)
    return "paid"


def settle_pending():
    """Catches payments whose buyer closed the tab and whose webhook never came."""
    if not ready():
        return
    for row in accounts.rows("SELECT id FROM payments WHERE status='pending' AND created > ?", time.time() - 8 * accounts.DAY):
        try:
            settle(row["id"])
        except stripe.StripeError as e:
            print(f"[stripe] {type(e).__name__}", flush=True)


def take_back(intent, refunded, total):
    """After a refund or dispute, remove the same share of the time. The balance can
    go below zero, so time that was already in use is still owed."""
    row = accounts.one("SELECT * FROM payments WHERE intent=? AND status='paid'", intent)
    if not row or not total:
        return
    with accounts.tx() as c:
        row = c.execute("SELECT * FROM payments WHERE id=?", (row["id"],)).fetchone()
        target = int(row["seconds"] * min(refunded / total, 1))
        extra = target - row["reversed"]
        if extra <= 0:
            return
        c.execute("UPDATE payments SET reversed=? WHERE id=?", (target, row["id"]))
        if row["user_id"]:
            accounts.post(c, row["user_id"], -extra, "refund", f"refund:{row['id']}:{target}")


def webhook(payload, signature):
    if not (KEY and WEBHOOK_SECRET):
        raise Problem("Not set up.", 404)
    try:
        event = stripe.Webhook.construct_event(payload, signature, WEBHOOK_SECRET)
    except (ValueError, stripe.SignatureVerificationError):
        raise Problem("Bad signature.", 400)
    if not getattr(event, "livemode", False) and not test_mode():
        raise Problem("Test events aren't accepted.", 400)
    thing = event.data.object
    if event.type in ("checkout.session.completed", "checkout.session.async_payment_succeeded", "checkout.session.expired"):
        settle(thing.id)
    elif event.type == "charge.refunded":
        # A refund can arrive before we recorded the payment it belongs to.
        settle_pending()
        take_back(thing.payment_intent, thing.amount_refunded, thing.amount)
    elif event.type == "charge.dispute.created":
        settle_pending()
        take_back(thing.payment_intent, 1, 1)
