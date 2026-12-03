"""Verify and retire a bound historical Stripe trial before a paid checkout."""

import asyncio
import json
from datetime import datetime, timedelta

from fastapi import HTTPException

from src.core.billing.plans import TRIAL_MESSAGES_LIMIT
from src.core.billing.suspension import trial_end_unix_timestamp

_CANCEL_BEFORE_TRIAL_END = timedelta(minutes=5)


def _requires_reconciliation():
    return HTTPException(503, "Stripe trial cancellation requires reconciliation")


async def _check_unused_checkout_key(conn, org_id, request_key):
    if await conn.fetchval("""
        SELECT EXISTS (SELECT 1 FROM billing_checkout_intents
            WHERE organization_id = $1::uuid
              AND (request_key = $2 OR payload->'_resolved' IS DISTINCT FROM 'true'::jsonb))
    """, str(org_id), request_key):
        raise HTTPException(409, "Checkout key was used or another checkout needs resolution")


async def _verify_free_trial(stripe, stripe_call, *, org_id, customer_id, subscription, intent):
    subscription_id = subscription.id
    status = subscription.get("status")
    if status not in {"trialing", "canceled"} or subscription.get("schedule") or subscription.get("pending_update"):
        raise _requires_reconciliation()
    session = await stripe_call(stripe.checkout.Session.retrieve, intent["session_id"])
    if (
        session.get("id") != intent["session_id"]
        or session.get("mode") != "subscription"
        or session.get("status") != "complete"
        or session.get("payment_status") not in {"no_payment_required", "paid"}
        or session.get("amount_total") != 0
        or session.get("customer") != customer_id
        or session.get("subscription") != subscription_id
        or session.get("client_reference_id") != str(org_id)
        or session.get("livemode") != subscription.get("livemode")
    ):
        raise _requires_reconciliation()
    invoices = await stripe_call(stripe.Invoice.list, customer=customer_id, subscription=subscription_id, limit=100)
    if invoices.get("has_more") is not False or not invoices.get("data"):
        raise _requires_reconciliation()
    for invoice in invoices["data"]:
        if (
            invoice.get("customer") != customer_id
            or invoice.get("subscription") != subscription_id
            or invoice.get("livemode") != subscription.get("livemode")
            or invoice.get("status") != "paid"
            or any(invoice.get(field) != 0 for field in ("subtotal", "total", "amount_due", "amount_paid", "amount_remaining"))
        ):
            raise _requires_reconciliation()
    pending = await stripe_call(stripe.InvoiceItem.list, customer=customer_id, pending=True, limit=1)
    if pending.get("data") != [] or pending.get("has_more") is not False:
        raise _requires_reconciliation()
    subscriptions = await stripe_call(stripe.Subscription.list, customer=customer_id, status="all", limit=100)
    if subscriptions.get("has_more") is not False or any(
        item.get("id") != subscription_id and item.get("status") not in {"canceled", "incomplete_expired"}
        for item in subscriptions.get("data", [])
    ):
        raise _requires_reconciliation()


async def retire_stripe_trial(repo, org_id, request_key, stripe, stripe_call, current_time):
    """Run only for explicit checkout, using the existing completed trial intent."""
    async with repo.pool.acquire() as conn:
        org = await conn.fetchrow("SELECT * FROM organizations WHERE id = $1::uuid", str(org_id))
        if not org or not org.get("subscription_id") or org.get("subscription_status") not in {"trialing", "canceled"}:
            return
        customer_id = org.get("stripe_customer_id")
        subscription_id = org["subscription_id"]
        intent = await conn.fetchrow("""
            SELECT id, session_id, payload FROM billing_checkout_intents
            WHERE organization_id = $1::uuid AND payload->>'stripe_customer_id' = $2
              AND payload->>'_subscription_id' = $3 AND payload->>'_resolution' = 'completed'
              AND jsonb_typeof(payload->'trial_end_unix') = 'number' AND session_id IS NOT NULL
            LIMIT 1
        """, str(org_id), customer_id, subscription_id)
        if not intent:
            if org["subscription_status"] == "trialing" or (
                org.get("trial_end") is not None and org.get("current_period_end") == org["trial_end"]
            ):
                raise _requires_reconciliation()
            return
        frozen = intent["payload"]
        if isinstance(frozen, str):
            frozen = json.loads(frozen)
        if frozen.get("_paid_period_initialized") is True:
            if org["subscription_status"] == "canceled":
                return
            raise _requires_reconciliation()
        verified_at = frozen.get("_trial_cancel_verified_at")
        if type(verified_at) is int and verified_at > 0:
            if org["subscription_status"] != "canceled":
                raise _requires_reconciliation()
            return
        await _check_unused_checkout_key(conn, org_id, request_key)
    now = current_time()
    used = org.get("messages_used_this_period")
    if not isinstance(org.get("trial_end"), datetime):
        raise _requires_reconciliation()
    if trial_end_unix_timestamp(org.get("trial_end"), now=now) and (type(used) is not int or used < TRIAL_MESSAGES_LIMIT):
        raise HTTPException(409, "Stripe trial still active")
    try:
        subscription = await stripe_call(stripe.Subscription.retrieve, subscription_id)
        live_key = stripe.api_key.startswith("sk_live_")
        if (
            subscription.get("id") != subscription_id
            or subscription.get("customer") != customer_id
            or subscription.get("livemode") is not live_key
            or subscription.get("trial_end") != frozen["trial_end_unix"]
            or (subscription.get("metadata") or {}).get("checkout_intent_id") != str(intent["id"])
        ):
            raise _requires_reconciliation()
        await _verify_free_trial(stripe, stripe_call, org_id=org_id, customer_id=customer_id, subscription=subscription, intent=intent)
        if subscription.get("status") == "trialing":
            # Stripe has no conditional cancel. Do not issue it near the
            # provider's automatic transition or on a changed snapshot.
            async with repo.pool.acquire() as conn:
                async with conn.transaction():
                    current = await conn.fetchrow("""
                        SELECT stripe_customer_id, subscription_id, subscription_status, trial_end,
                               messages_used_this_period
                        FROM organizations WHERE id=$1::uuid FOR UPDATE
                    """, str(org_id))
                    if not current or any(current[key] != org[key] for key in current.keys()):
                        raise _requires_reconciliation()
                    await _check_unused_checkout_key(conn, org_id, request_key)
                    async with asyncio.timeout(12):
                        subscription = await stripe_call(stripe.Subscription.retrieve, subscription_id)
                        if (
                            subscription.get("id") != subscription_id
                            or subscription.get("customer") != customer_id
                            or subscription.get("livemode") is not live_key
                            or subscription.get("status") not in {"trialing", "canceled"}
                            or subscription.get("trial_end") != frozen["trial_end_unix"]
                            or (subscription.get("metadata") or {}).get("checkout_intent_id") != str(intent["id"])
                            or subscription.get("schedule") or subscription.get("pending_update")
                        ):
                            raise _requires_reconciliation()
                        if subscription.get("status") == "trialing":
                            if subscription["trial_end"] <= (current_time() + _CANCEL_BEFORE_TRIAL_END).timestamp():
                                raise _requires_reconciliation()
                            await stripe_call(stripe.Subscription.cancel, subscription_id, invoice_now=False, prorate=False)
            # A lost response leaves the same Stripe Subscription held for
            # a subsequent authenticated read. No Checkout Session was sent.
            subscription = await stripe_call(stripe.Subscription.retrieve, subscription_id)
        if (
            subscription.get("id") != subscription_id or subscription.get("customer") != customer_id
            or subscription.get("livemode") is not live_key or subscription.get("status") != "canceled"
            or type(subscription.get("canceled_at")) is not int or subscription["canceled_at"] <= 0
        ):
            raise _requires_reconciliation()
        await _verify_free_trial(stripe, stripe_call, org_id=org_id, customer_id=customer_id, subscription=subscription, intent=intent)
    except HTTPException:
        raise
    except Exception:
        raise _requires_reconciliation() from None

    async with repo.pool.acquire() as conn:
        async with conn.transaction():
            canceled = await conn.fetchval("""
                UPDATE organizations SET subscription_status = 'canceled'
                WHERE id = $1::uuid AND stripe_customer_id = $2 AND subscription_id = $3
                  AND subscription_status IN ('trialing', 'canceled')
                RETURNING id
            """, str(org_id), customer_id, subscription_id)
            if not canceled:
                raise _requires_reconciliation()
            marked = await conn.fetchval("""
                UPDATE billing_checkout_intents
                SET payload = jsonb_set(payload, '{_trial_cancel_verified_at}', to_jsonb($5::bigint))
                WHERE id = $1 AND organization_id = $2::uuid
                  AND payload->>'stripe_customer_id' = $3
                  AND payload->>'_subscription_id' = $4
                  AND payload->>'_resolution' = 'completed'
                  AND payload->'_paid_period_initialized' IS DISTINCT FROM 'true'::jsonb
                  AND NOT (payload ? '_trial_cancel_verified_at')
                RETURNING id
            """, intent["id"], str(org_id), customer_id, subscription_id, subscription["canceled_at"])
            if not marked:
                raise _requires_reconciliation()
            await conn.execute("""
                INSERT INTO audit_log(organization_id, action, details)
                VALUES ($1::uuid, 'billing.stripe_trial_cancel_verified', $2::jsonb)
            """, str(org_id), json.dumps({
                "subscription_id": subscription_id, "canceled_at": subscription["canceled_at"],
            }))
