import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.core.billing.checkout import create_durable_checkout

pytestmark = pytest.mark.usefixtures("reset_db")


class StripeRecord(dict):
    @property
    def id(self):
        return self["id"]


@pytest.mark.parametrize("scenario", [
    "verified", "lost_response", "paid_invoice", "wrong_customer", "second_subscription",
    "provider_changed", "too_close_to_trial_end", "canceled_paid", "used_key", "audit_only",
])
async def test_exhausted_bound_trial_checkout_keeps_one_customer_and_fails_closed(repo, sample_org, scenario):
    org_id = sample_org["id"]
    trial_end = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)
    if scenario == "too_close_to_trial_end":
        trial_end = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=1)
    intent_id = uuid.uuid4()
    customer_id, old_subscription, old_session = "cus_retirement_test", "sub_retirement_test", "cs_retirement_test"
    await repo.update_organization_billing(org_id, {
        "stripe_customer_id": customer_id, "subscription_id": old_subscription,
        "subscription_status": "canceled" if scenario in {"canceled_paid", "audit_only"} else "trialing",
        "trial_end": trial_end,
        "messages_limit": 150, "messages_used_this_period": 150,
    })
    frozen = {
        "trial_end_unix": int(trial_end.timestamp()),
        "stripe_customer_id": customer_id,
        "_subscription_id": old_subscription, "_resolution": "completed", "_resolved": True,
    }
    if scenario == "canceled_paid":
        frozen["_paid_period_initialized"] = True
    await repo.pool.execute("""
        INSERT INTO billing_checkout_intents(id, organization_id, request_key, payload_hash, payload,
            session_id, expires_at) VALUES($1,$2,$3,'historical',$4::jsonb,$5,now())
    """, intent_id, org_id, "explicit-paid-after-trial" if scenario == "used_key" else "older-trial-intent",
        json.dumps(frozen), old_session)
    if scenario == "audit_only":
        await repo.pool.execute("""
            INSERT INTO audit_log(organization_id, action, details)
            VALUES($1,'billing.stripe_trial_cancel_verified',$2::jsonb),
                  ($1,'billing.webhook.subscription_activated',$2::jsonb)
        """, org_id, json.dumps({"subscription_id": old_subscription}))
    stripe = SimpleNamespace(
        api_key="sk_test_synthetic",
        Subscription=SimpleNamespace(retrieve="get_sub", cancel="cancel", list="subscriptions"),
        Invoice=SimpleNamespace(list="invoices"),
        InvoiceItem=SimpleNamespace(list="pending_invoice_items"),
        checkout=SimpleNamespace(Session=SimpleNamespace(retrieve="get_session", create="create")),
    )
    subscription = StripeRecord(
        id=old_subscription, customer="cus_wrong" if scenario == "wrong_customer" else customer_id,
        livemode=False, status="trialing", trial_end=frozen["trial_end_unix"],
        metadata={"checkout_intent_id": str(intent_id)}, default_payment_method="pm_attached",
    )
    calls = []

    async def provider(method, *args, **kwargs):
        calls.append(method)
        if method == "get_sub":
            assert args == (old_subscription,)
            if scenario == "audit_only":
                raise TimeoutError
            if scenario == "provider_changed" and calls.count("get_sub") > 1:
                return StripeRecord(subscription, status="active")
            return StripeRecord(subscription)
        if method == "get_session":
            assert args == (old_session,)
            return {"id": old_session, "mode": "subscription", "status": "complete", "payment_status": "no_payment_required",
                    "amount_total": 0, "customer": customer_id, "subscription": old_subscription,
                    "client_reference_id": str(org_id), "livemode": False}
        if method == "invoices":
            assert kwargs["customer"] == customer_id and kwargs["subscription"] == old_subscription
            return {"has_more": False, "data": [{
                "status": "paid", "customer": customer_id, "subscription": old_subscription, "livemode": False,
                "amount_paid": 100 if scenario == "paid_invoice" else 0,
                "amount_due": 0, "amount_remaining": 0, "total": 0, "subtotal": 0,
            }]}
        if method == "pending_invoice_items":
            return {"has_more": False, "data": []}
        if method == "subscriptions":
            return {"has_more": False, "data": [dict(subscription)] + (
                [{"id": "sub_elsewhere", "status": "active"}] if scenario == "second_subscription" else []
            )}
        if method == "cancel":
            assert args == (old_subscription,) and kwargs == {"invoice_now": False, "prorate": False}
            subscription.update(status="canceled", canceled_at=int(datetime.now(timezone.utc).timestamp()))
            if scenario == "lost_response":
                raise TimeoutError
            return subscription
        assert method == "create" and kwargs["customer"] == customer_id
        assert kwargs["payment_method_collection"] == "always"
        assert "trial_end" not in kwargs["subscription_data"]
        return SimpleNamespace(id="cs_paid_only", url="https://checkout.stripe.test/explicit")

    payload = {"price_id": "price_retirement_test", "plan": "starter",
               "success_url": "https://app.example.test/app/", "cancel_url": "https://app.example.test/app/"}

    async def checkout():
        return await create_durable_checkout(repo, org_id, "explicit-paid-after-trial", payload, stripe, provider)

    if scenario == "used_key":
        with pytest.raises(HTTPException, match="Checkout key was used") as blocked:
            await checkout()
        assert blocked.value.status_code == 409
        assert not calls
        return
    if scenario == "canceled_paid":
        assert (await checkout())["url"] == "https://checkout.stripe.test/explicit"
        assert calls == ["create"]
        return
    if scenario != "verified":
        with pytest.raises(HTTPException, match="requires reconciliation") as blocked:
            await checkout()
        assert blocked.value.status_code == 503
        assert "create" not in calls
        state = await repo.get_organization_billing(org_id)
        if scenario == "audit_only":
            assert state["subscription_status"] == "canceled"
            assert calls == ["get_sub"]
            return
        assert state["subscription_status"] == "trialing"
        assert state["messages_used_this_period"] == 150
        if scenario != "lost_response":
            assert "cancel" not in calls
            return

    assert (await checkout())["url"] == "https://checkout.stripe.test/explicit"
    assert calls.count("cancel") == 1
    assert calls.count("create") == 1
    assert (await checkout())["url"] == "https://checkout.stripe.test/explicit"
    assert calls.count("create") == 1
    state = await repo.get_organization_billing(org_id)
    assert state["stripe_customer_id"] == customer_id and state["subscription_id"] == old_subscription
    assert state["subscription_status"] == "canceled"
    assert state["messages_used_this_period"] == 150
    assert await repo.pool.fetchval("""
        SELECT COUNT(*) FROM audit_log WHERE organization_id=$1 AND action='billing.stripe_trial_cancel_verified'
    """, org_id) == 1
    assert int(await repo.pool.fetchval("""
        SELECT payload->>'_trial_cancel_verified_at' FROM billing_checkout_intents WHERE id=$1 AND organization_id=$2
    """, intent_id, org_id)) == subscription["canceled_at"]
