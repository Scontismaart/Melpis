import os
import asyncio
import logging
import uuid
from dataclasses import replace
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from src.api.routes.common import get_billing_snapshot
from src.core.auth.dependencies import require_ruolo, require_mfa
from src.core.billing.plans import PLANS
from src.core.recovery_diagnostics import record_failure
from src.core.billing.webhook_handler import handle_stripe_webhook

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/billing", tags=["billing"])


class CheckoutSessionRequest(BaseModel):
    plan: str
    success_url: str
    cancel_url: str
    interval: str = "monthly"


class ProviderEvidenceAttestations(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_account_and_request_verified: StrictBool
    terminal_outcome_verified: StrictBool
    metrics_verified: StrictBool


class ProviderEvidenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    evidence_object_id: str = Field(pattern=r"^a03e_[0-9a-f]{32}$")
    evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    attestations: ProviderEvidenceAttestations


class ProviderEvidenceApprovalRequest(ProviderEvidenceRequest):
    proposal_version: StrictInt = Field(ge=1)


@router.get("/provider-attempts/recovery")
async def list_provider_attempt_recovery(
    request: Request,
    user: dict = Depends(require_ruolo("owner", "manager")),
):
    """Expose only the current tenant's unresolved accounting attempts."""
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Provider accounting recovery unavailable")
    billing_repo = getattr(repo, "billing_repo", repo)
    try:
        attempts = await billing_repo.list_provider_attempt_recovery(user["organization_id"])
    except Exception:
        raise HTTPException(status_code=503, detail="Provider accounting recovery unavailable") from None
    return {"attempts": attempts}


@router.post(
    "/provider-attempts/{attempt_id}/recover",
    description=(
        "Fence an expired A03 worker and reconcile only proven pre-dispatch or provider-verified usage. "
        "One active owner/manager with fresh MFA may trigger the deterministic recovery; no metrics are accepted."
    ),
)
async def recover_provider_attempt(
    attempt_id: str,
    request: Request,
    user: dict = Depends(require_ruolo("owner", "manager")),
    mfa_user: dict = Depends(require_mfa()),
):
    """Reconcile one tenant's expired A03 attempt without clearing unknown spend."""
    try:
        attempt_uuid = uuid.UUID(attempt_id)
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Invalid provider attempt") from None
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Provider accounting recovery unavailable")
    billing_repo = getattr(repo, "billing_repo", repo)
    actor = user.get("auth_user_id")
    aal = mfa_user.get("aal")
    mfa_verified_at = mfa_user.get("mfa_verified_at")
    permit = getattr(request.app.state, "openrouter_paid_test", None)
    trace = None
    phase = "claim"
    try:
        # Keep each request independent. A replay or a rejected competing claim
        # must not overwrite the original lookup in the operator's report.
        paid_test = replace(permit) if permit is not None else None
        trace = paid_test.lookup_diagnostics if paid_test is not None else None
        test_scope = {"paid_test": paid_test} if paid_test is not None else {}
        result = await billing_repo.recover_provider_attempt(
            user["organization_id"], attempt_uuid,
            actor_auth_user_id=actor, aal=aal, auth_time=mfa_verified_at, **test_scope,
        )
        if result.get("state") == "lookup_required":
            from src.core.provider_recovery import (
                OpenRouterCostConflict, ProviderReconciliationUnavailable,
                configured_openrouter_key, fetch_openrouter_generation,
                verify_openrouter_generation,
            )
            from hmac import compare_digest
            from src.core.provider_evidence import openrouter_key_binding

            phase = "binding"
            free_route = result.get("free_route")
            paid_route = result.get("paid_route")
            api_key = paid_test.api_key if paid_route is not None else configured_openrouter_key()
            contract_route = paid_route or free_route
            if contract_route is not None and not compare_digest(
                contract_route["key_binding"], openrouter_key_binding(api_key, result["attempt_id"]),
            ):
                if trace is not None:
                    trace.update(stage=phase, reason="credential_binding_mismatch")
                raise ProviderReconciliationUnavailable
            gateway = {"gateway": paid_route["gateway"]} if paid_route is not None else {}
            text_cost = paid_route is not None and paid_test.receipt_policy in ("text-cost-v1", "text-cost-v2")
            if text_cost:
                gateway["single_get"] = True
            if paid_route is not None and "endpoint_id" in paid_route:
                gateway["diagnostics"] = paid_test.lookup_diagnostics
            phase = "lookup"
            raw = await fetch_openrouter_generation(api_key, result["generation_id"], **gateway)
            phase = "verify"
            try:
                evidence = verify_openrouter_generation(
                    raw, generation_id=result["generation_id"],
                    attempt_id=result["attempt_id"], requested_model=result["requested_model"],
                    attempt_created_at=result["attempt_created_at"],
                    expected_request_id=result["provider_request_id"], free_route=free_route,
                    **({"observed_cost": result.get("observed_cost"),
                        "reviewed_test": paid_test.receipt_policy == "text-cost-v2"} if text_cost else {}),
                    **({"paid_route": paid_route, "chat_tier": result.get("chat_tier"),
                        "text_cost": text_cost, "diagnostics": gateway.get("diagnostics")}
                       if paid_route is not None else {}),
                )
            except OpenRouterCostConflict as conflict:
                # The transactional boundary preserves a correlated discrepant
                # amount, without treating it as authorized usage.
                evidence = conflict.evidence
            if text_cost:
                paid_test.lookup_diagnostics["receipt_verified"] = (
                    getattr(evidence, "receipt_policy", None) == paid_test.receipt_policy
                )
            phase = "finalize"
            reconciled = await billing_repo.finalize_openrouter_recovery(
                user["organization_id"], attempt_uuid,
                actor_auth_user_id=actor, aal=aal, auth_time=mfa_verified_at,
                recovery_worker_id=result["recovery_worker_id"],
                lease_epoch=result["lease_epoch"], evidence=evidence,
                **test_scope,
            )
            if reconciled:
                if trace is not None:
                    trace.update(stage="committed", transaction="committed")
                return {"state": "verified", "provider": "openrouter"}
            raise HTTPException(
                status_code=409,
                detail="Provider evidence changed or could not safely reconcile; accounting remains blocked",
            )
        if result.get("state") in {"not_sent", "verified"}:
            return {"state": result["state"]}
        if result.get("state") == "worker_active":
            raise HTTPException(status_code=409, detail="Provider worker lease is still active")
        if result.get("state") == "lookup_required":
            raise HTTPException(status_code=409, detail="Provider evidence is not available")
        if result.get("state") in {"uncertain", "raced"}:
            raise HTTPException(
                status_code=409,
                detail="Provider outcome is still uncertain; no verified evidence can clear the accounting hold",
            )
        return {"state": result.get("state", "unavailable")}
    except HTTPException:
        raise
    except asyncio.CancelledError:
        if trace is not None:
            trace.setdefault("stage", phase)
            trace.setdefault("reason", "cancelled")
            trace["cancelled"] = True
        raise
    except Exception as exc:
        record_failure(trace, phase, exc)
        if isinstance(exc, PermissionError):
            raise HTTPException(status_code=403, detail="Recent administrator MFA is required") from None
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=409, detail="Provider evidence does not match this attempt") from None
        raise HTTPException(
            status_code=503,
            detail="Provider reconciliation is unavailable; accounting remains blocked",
        ) from None
    finally:
        if trace and trace.get("stage") and permit is not None:
            prior = permit.lookup_diagnostics
            if not prior or prior.get("stage") == "claim":
                prior.clear()
                prior.update(trace)
            elif trace.get("statuses"):
                # Surface any extra lookup to the idempotence check.
                prior.setdefault("statuses", []).extend(trace["statuses"])


async def _verify_provider_evidence(request: Request, req: ProviderEvidenceRequest, user: dict):
    from src.core.provider_evidence import EvidenceUnavailable, verify_provider_evidence

    store = getattr(request.app.state, "provider_evidence_store", None)
    try:
        return await verify_provider_evidence(
            store, uuid.UUID(str(user["organization_id"])), req.evidence_object_id,
            req.evidence_sha256, uuid.UUID(req.attempt_id),
        )
    except EvidenceUnavailable:
        raise HTTPException(
            status_code=503,
            detail=(
                "Immutable provider evidence or trusted account configuration is unavailable; "
                "accounting remains blocked"
            ),
        ) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Immutable provider evidence could not be verified; accounting remains blocked",
        ) from None


def _get_stripe():
    import stripe

    key = os.getenv("STRIPE_SECRET_KEY")
    if not key:
        raise HTTPException(status_code=503, detail="Stripe not configured")
    profile = os.getenv("LAUNCH_PROFILE", "").strip().lower()
    sandbox_only = os.getenv("SANDBOX_ONLY", "true").strip().lower()
    app_env = os.getenv("APP_ENV", os.getenv("ENVIRONMENT", "development")).lower()
    if profile == "commercial_bootstrap":
        if (
            app_env != "production"
            or sandbox_only != "false"
            or not key.startswith("sk_live_")
        ):
            raise HTTPException(
                status_code=503,
                detail="Commercial bootstrap requires production Stripe live mode",
            )
    elif profile == "sandbox":
        if sandbox_only != "true" or not key.startswith("sk_test_"):
            raise HTTPException(
                status_code=503, detail="Sandbox requires Stripe test mode"
            )
    elif not key.startswith("sk_test_"):
        raise HTTPException(
            status_code=503,
            detail="Stripe live mode requires the explicit commercial_bootstrap profile",
        )
    stripe.api_key = key
    return stripe


async def _stripe_call(call, *args, **kwargs):
    return await asyncio.to_thread(call, *args, **kwargs)


@router.post("/create-checkout-session")
async def create_checkout_session(
    req: CheckoutSessionRequest,
    request: Request,
    user: dict = Depends(require_ruolo("owner")),
    _mfa: dict = Depends(require_mfa()),
):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")

    if req.plan not in PLANS:
        raise HTTPException(status_code=400, detail=f"Invalid plan: {req.plan}")

    if req.interval != "monthly":
        raise HTTPException(status_code=400, detail="Il checkout V1 accetta solo piani mensili.")
    org_id = user["organization_id"]
    price_id = PLANS[req.plan].stripe_price_id
    if not price_id:
        raise HTTPException(
            status_code=503,
            detail=f"Stripe price ID ({req.interval}) non configurato per: {req.plan}",
        )

    from src.core.billing.checkout import create_durable_checkout, validate_redirect_url
    base = (os.getenv("APP_BASE_URL") or os.getenv("PUBLIC_APP_URL") or "https://app.melpis.it").strip()
    return await create_durable_checkout(repo, org_id, request.headers.get("Idempotency-Key"), {
        "price_id": price_id, "plan": req.plan, "interval": req.interval,
        "success_url": validate_redirect_url(req.success_url, base),
        "cancel_url": validate_redirect_url(req.cancel_url, base),
    }, _get_stripe(), _stripe_call)


@router.post("/create-portal-session")
async def create_portal_session(
    request: Request,
    user: dict = Depends(require_ruolo("owner")),
    _mfa: dict = Depends(require_mfa()),
):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")

    org_id = user["organization_id"]
    org = await repo.get_organization_billing(org_id)
    customer_id = org.get("stripe_customer_id")
    if not customer_id:
        raise HTTPException(status_code=400, detail="No Stripe customer found")
    if org.get("subscription_status") == "trialing" or not org.get("subscription_id"):
        raise HTTPException(status_code=409, detail="An existing non-trial subscription is required to open the billing portal")

    st = _get_stripe()
    base = (os.getenv("APP_BASE_URL") or os.getenv("PUBLIC_APP_URL") or "https://app.melpis.it").strip().rstrip("/")
    return_url = os.getenv("STRIPE_RETURN_URL", f"{base}/app/")
    session = await _stripe_call(
        st.billing_portal.Session.create,
        customer=customer_id,
        return_url=return_url,
    )

    from src.api.routes.common import audit_event
    await audit_event(request, user, "billing.portal_session_created", "organizations", str(org_id))

    return {"url": session.url}


@router.post(
    "/provider-attempts/reconciliation/proposals",
    description=(
        "Propose tenant-scoped A03 recovery using an immutable evidence artifact. "
        "Proposal does not resolve the attempt; a different active owner/manager must approve with AAL2."
    ),
)
async def propose_provider_attempt_reconciliation(
    req: ProviderEvidenceRequest,
    request: Request,
    user: dict = Depends(require_ruolo("owner", "manager")),
    mfa_user: dict = Depends(require_mfa()),
):
    """Create a proposal only; provider-attempt holds remain in force."""
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    billing_repo = getattr(repo, "billing_repo", repo)
    try:
        evidence = await _verify_provider_evidence(request, req, user)
        version = await billing_repo.propose_provider_reconciliation(
            user["organization_id"], req.attempt_id,
            actor_auth_user_id=user.get("auth_user_id"), aal=mfa_user.get("aal"),
            evidence=evidence, attestations=req.attestations.model_dump(),
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="Administrator MFA and tenant access are required") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Provider accounting recovery is unavailable") from None
    if version is None:
        raise HTTPException(status_code=409, detail="Attempt is unavailable, non-terminal, or already proposed")
    return {"proposed": True, "proposal_version": version, "independent_approval_required": True}


@router.post(
    "/provider-attempts/reconciliation/approvals",
    description=(
        "Approve one existing proposal using the same immutable artifact. "
        "The approver must be a different active owner/manager with AAL2."
    ),
)
async def approve_provider_attempt_reconciliation(
    req: ProviderEvidenceApprovalRequest,
    request: Request,
    user: dict = Depends(require_ruolo("owner", "manager")),
    mfa_user: dict = Depends(require_mfa()),
):
    """Approve terminal evidence atomically; never reconciles in_flight rows."""
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    billing_repo = getattr(repo, "billing_repo", repo)
    try:
        evidence = await _verify_provider_evidence(request, req, user)
        reconciled = await billing_repo.approve_provider_reconciliation(
            user["organization_id"], req.attempt_id,
            actor_auth_user_id=user.get("auth_user_id"), aal=mfa_user.get("aal"),
            proposal_version=req.proposal_version, evidence=evidence,
            attestations=req.attestations.model_dump(),
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="Administrator MFA and tenant access are required") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Provider accounting recovery is unavailable") from None
    if not reconciled:
        raise HTTPException(status_code=409, detail="Proposal is stale, non-terminal, mismatched, or already approved")
    return {"reconciled": True, "proposal_version": req.proposal_version}


@router.get("/subscription")
async def get_subscription(
    request: Request,
    user: dict = Depends(require_ruolo("owner", "manager", "staff")),
):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")

    org_id = user["organization_id"]
    billing = await get_billing_snapshot(repo, org_id)
    if not billing:
        raise HTTPException(status_code=503, detail="Billing state unavailable")
    return {
        "plan": billing.get("plan"),
        "subscription_status": billing.get("subscription_status"),
        "messages_limit": billing.get("messages_limit"),
        "users_limit": billing.get("users_limit"),
        "whatsapp_numbers_limit": billing.get("whatsapp_numbers_limit"),
        "messages_used_this_period": billing.get("messages_used_this_period"),
        "current_period_start": billing.get("current_period_start"),
        "current_period_end": billing.get("current_period_end"),
        "trial_start": billing.get("trial_start"),
        "trial_end": billing.get("trial_end"),
    }


@router.get("/usage")
async def get_usage(
    request: Request,
    user: dict = Depends(require_ruolo("owner", "manager", "staff")),
):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")

    org_id = user["organization_id"]
    billing = await get_billing_snapshot(repo, org_id)
    if not billing:
        raise HTTPException(status_code=503, detail="Billing state unavailable")
    limit = billing.get("messages_limit")
    used = billing.get("messages_used_this_period")

    return {
        "messages_used": used,
        "messages_limit": limit,
        "percentage": round(used / limit * 100, 2) if used is not None and limit and limit > 0 else None,
    }


@router.post("/webhook")
async def billing_webhook(request: Request):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")

    body = await request.body()
    sig_header = request.headers.get("Stripe-Signature", "")
    secret = os.getenv("STRIPE_WEBHOOK_SECRET", "")

    import stripe
    try:
        event = stripe.Webhook.construct_event(body, sig_header, secret)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid payload")
    except stripe.error.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid signature")

    trial_days = request.app.state.billing_config.stripe_trial_days
    result = await handle_stripe_webhook(event.to_dict_recursive(), repo, trial_days)
    if result is None:
        return {"status": "ignored"}
    # Audit is committed atomically by the handler, not duplicated here.
    return result
