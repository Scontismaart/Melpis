"""Private USD ceiling over A03 evidence. No provider, grants or second ledger.

Only invoked after the route has been independently verified. An opt-in
rehearsal can add these ceilings to the isolated Test contract, never turn
that contract into a production route. Scope is the UTC dispatch month.
"""
import os
from uuid import UUID

from src.core.provider_evidence import parse_stored_provider_usd


class SpendDenied(RuntimeError):
    def __init__(self):
        super().__init__("AI spend unavailable")


# No customer data leaves PostgreSQL. Count detached history globally too.
# A hold from a previous month remains outstanding until verified. A receipt
# alone cannot release funds: require the matching final A03 transition.
_ROOM = """
WITH dispatch AS (
    SELECT d.id, d.organization_id, d.attempt_id, d.details, d.details->>'budget_month' AS budget_month,
           (d.details->>'budget_hold_usd')::numeric AS held
      FROM public.provider_attempt_evidence d
     WHERE d.event_type='dispatch_authorized' AND d.details ? 'budget_hold_usd'
), receipts AS (
    SELECT d.organization_id, d.attempt_id, d.budget_month, d.held,
           CASE WHEN count(e.id)=1 THEN min((e.details->>'provider_cost_usd')::numeric) END AS amount
      FROM dispatch d
      LEFT JOIN (
          SELECT e.* FROM public.provider_attempt_evidence e
            JOIN public.provider_attempt_runtime r
              ON r.attempt_id=e.attempt_id AND r.organization_id IS NOT DISTINCT FROM e.organization_id
             AND r.dispatch_state='verified' AND r.lease_epoch=e.lease_epoch
             AND r.generation_id=e.details->>'generation_id'
           WHERE e.event_type='openrouter_generation_verified'
             AND e.details->>'cost_currency'='USD'
             AND EXISTS (SELECT 1 FROM public.provider_attempt_evidence a
                          WHERE a.organization_id IS NOT DISTINCT FROM e.organization_id AND a.attempt_id=e.attempt_id
                            AND a.worker_id=e.worker_id AND a.lease_epoch=e.lease_epoch
                            AND a.event_type='attempt_reconciled'
                            AND a.details->>'source'='openrouter_generation_api')
      ) e ON e.attempt_id=d.attempt_id AND e.organization_id IS NOT DISTINCT FROM d.organization_id
         AND e.details->>'upstream'=d.details->>'budget_upstream'
         AND e.details->>'model'=d.details->>'budget_model'
     GROUP BY d.id, d.organization_id, d.attempt_id, d.budget_month, d.held
), charges AS (
    SELECT organization_id, attempt_id,
           CASE WHEN amount>0 AND amount<=held THEN amount ELSE held END AS billed,
           held, amount
      FROM receipts
     WHERE budget_month IS NOT DISTINCT FROM to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM')
        OR amount IS NULL OR amount<=0 OR amount>held
)
SELECT CASE WHEN COALESCE(sum(billed),0)+$3::numeric <= $4::numeric
   AND COALESCE(sum(billed) FILTER (WHERE organization_id=$1),0)+$3::numeric <= $5::numeric
   AND NOT EXISTS (SELECT 1 FROM dispatch WHERE attempt_id=$2)
   AND NOT EXISTS (SELECT 1 FROM charges WHERE held IS NULL OR held<=0
                     OR held='NaN'::numeric OR amount>held)
   AND NOT EXISTS (
       SELECT 1 FROM public.provider_attempt_evidence c
         JOIN dispatch d2
           ON d2.attempt_id=c.attempt_id
          AND d2.organization_id IS NOT DISTINCT FROM c.organization_id
        WHERE c.event_type IN ('provider_failure_uncertain','openrouter_generation_verified')
          AND GREATEST((c.details->>'provider_cost_usd')::numeric,
                       (c.details->>'observed_provider_cost_usd')::numeric) > d2.held
   )
THEN to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM') END
FROM charges
"""


async def reserve_dispatch(conn, organization_id: UUID, attempt_id: UUID, route: dict) -> dict:
    """Hold the hard bound (not the prompt estimate) through dispatch commit.

    Caller appends returned details to dispatch_authorized in this transaction.
    Missing/zero caps disable dispatch. One operator-managed policy per VM,
    changed only with all dispatchers drained. No user-supplied configuration.
    """
    if not conn.is_in_transaction() or not organization_id or not attempt_id:
        raise SpendDenied()
    try:
        cap = parse_stored_provider_usd(os.environ["MELPIS_AI_GLOBAL_USD"])
        tenant_key = "MELPIS_AI_TENANT_USD_" + organization_id.hex.upper()
        tenant_raw = os.environ.get(tenant_key)
        if tenant_raw is None:
            tenant_raw = os.environ.get("MELPIS_AI_DEFAULT_TENANT_USD")
        if tenant_raw is None:
            raise SpendDenied()
        tenant = parse_stored_provider_usd(tenant_raw)
        hold = parse_stored_provider_usd(route["max_cost_usd"])
        estimated = parse_stored_provider_usd(route["reserved_cost_usd"])
        if not 0 < estimated <= hold <= min(cap, tenant):
            raise SpendDenied()
        if not await conn.fetchval(
            """SELECT current_setting('transaction_isolation')='read committed'
                  AND NOT pg_catalog.row_security_active('public.provider_attempt_evidence'::regclass)
                  AND NOT pg_catalog.row_security_active('public.provider_attempt_runtime'::regclass)"""
        ):
            raise SpendDenied()
        # Separate statements are necessary for the post-wait snapshot.
        await conn.execute("SELECT pg_advisory_xact_lock(101, 121)")
        month = await conn.fetchval(_ROOM, organization_id, attempt_id, hold, cap, tenant)
        if not month:
            raise SpendDenied()
        return {"budget_month": month, "budget_hold_usd": format(hold, "f"), "budget_model": route["model"],
                "budget_upstream": route["upstream"]}
    except Exception:
        raise SpendDenied() from None
