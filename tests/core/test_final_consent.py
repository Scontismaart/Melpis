from unittest.mock import AsyncMock

import pytest

from tests.core.test_phase_a_closure_postgres import (
    _block_external_network, _create_inbound_msg, _make_inbound_service,
    _set_v2_flags, _setup_org,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("orchestrator", [True, False])
@pytest.mark.parametrize("text", ["STOP, grazie", "Stop alle promozioni", "STOP! Grazie mille", "Basta messaggi promozionali"])
async def test_v2_revocation_at_quota_and_replay(pg_pool, monkeypatch, orchestrator, text):
    _block_external_network(monkeypatch)
    _set_v2_flags(monkeypatch)
    _, service = _make_inbound_service(pg_pool, use_orchestrator=orchestrator)
    org_id, _ = await _setup_org(pg_pool, limit=1)
    await pg_pool.execute(
        "UPDATE organizations SET messages_used_this_period=1 WHERE id=$1", org_id,
    )
    msg = await _create_inbound_msg(pg_pool, org_id, text)
    contact_id = msg["contact_id"]
    await pg_pool.execute(
        """UPDATE contacts SET consent_status='granted', marketing_opt_out=false
           WHERE id=$1 AND organization_id=$2""", contact_id, org_id,
    )
    for _ in range(2):
        result = await service.process_message(dict(msg))
        assert result.handling_type == "opt_out"

    assert await pg_pool.fetchval(
        """SELECT count(*) FROM contact_consent_log WHERE contact_id=$1
           AND triggering_message_id=$2 AND event_type='opt_out'""", contact_id, msg["id"],
    ) == 1
    assert await pg_pool.fetchval(
        """SELECT count(*) FROM audit_log WHERE organization_id=$1
           AND target_id=$2 AND action='consent.opt_out'""", org_id, contact_id,
    ) == 1
    assert await pg_pool.fetchval(
        """SELECT marketing_opt_out AND consent_status='withdrawn' FROM contacts
           WHERE id=$1 AND organization_id=$2""", contact_id, org_id,
    )
    wa = service.service
    meta = AsyncMock()
    with pytest.raises(wa.MessageBlockedByOptOut):
        await wa.send_whatsapp_message(
            org_id, msg["content"]["from"], {"type": "text"}, "marketing", meta, None,
        )
    assert not meta.mock_calls
