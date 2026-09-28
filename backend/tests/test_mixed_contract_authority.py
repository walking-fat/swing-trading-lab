"""The entry exception must remain bound to the exact authorized transition."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from swing_trading_assistant.paper_worker_runtime import _preserved_mixed_contract_authority
from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy.conditional_hold_activation import VERSION


def row():
    parameters = replace(promotion.RESEARCH_PARAMETERS, exit_policy='conditional-hold-v1')
    request = dict(approval_reference='owner-conditional-hold-v1:test',
        base_strategy_version=promotion.RESEARCH_VERSION,
        base_parameter_hash=promotion.RESEARCH_PARAMETERS.parameter_hash,
        target_strategy_version=VERSION, target_parameter_hash=parameters.parameter_hash,
        parameters=parameters.as_json_value(),
        qualification='UNPROVEN_OWNER_AUTHORIZED_RESEARCH',
        paper_authority=False, live_authority=False,
        transition_contract='paper-exit-policy-only-mixed-v1',
        existing_contracts='PRESERVE_IMMUTABLE')
    digest = promotion._hash_json(request)
    prior = uuid4()
    now = datetime.now(UTC)
    return dict(authority_contract_provenance={
            **request, 'request_hash': digest, 'status': 'COMPLETE', 'paper_authority': True},
        authority_idempotency_key='paper-strategy-experimental:'+digest,
        authority_action='EXPERIMENTAL',paper_authority=True,live_authority=False,
        strategy_version_id=prior,authority_prior_strategy_version_id=prior,
        strategy_version=promotion.RESEARCH_VERSION,
        parameter_hash=promotion.RESEARCH_PARAMETERS.parameter_hash,
        authority_target_version=VERSION,authority_target_parameter_hash=parameters.parameter_hash,
        published_at=now-timedelta(days=1),authority_occurred_at=now)


def test_exact_authorized_old_plan_retains_authority():
    assert _preserved_mixed_contract_authority(row())


@pytest.mark.parametrize('field,value',[
    ('authority_prior_strategy_version_id',uuid4()),('strategy_version','unknown'),
    ('parameter_hash','0'*64),('authority_target_version','other'),
    ('authority_target_parameter_hash','0'*64),('authority_action','PROMOTED'),
    ('paper_authority',False),('live_authority',True),('authority_idempotency_key','other'),
    ('authority_contract_provenance',None),('published_at',datetime(2099,1,1,tzinfo=UTC)),
])
def test_other_authorities_fail_closed(field,value):
    value_row = row()
    value_row[field] = value
    assert not _preserved_mixed_contract_authority(value_row)


@pytest.mark.parametrize('field,value',[
    ('existing_contracts','REWRITE'),('transition_contract','unknown'),
    ('status','WAITING'),('paper_authority',False),('request_hash','0'*64),
])
def test_altered_audit_fails_closed(field,value):
    value_row = row()
    value_row['authority_contract_provenance'][field] = value
    assert not _preserved_mixed_contract_authority(value_row)
