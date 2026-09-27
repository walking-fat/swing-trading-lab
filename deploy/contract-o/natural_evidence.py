"""Read-only bounded metadata; no provider/model/mail or protected payload export."""
import json
from datetime import datetime, timezone
from sqlalchemy import text
from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.opportunities import PostgresOpportunityRepository
from swing_trading_assistant.owner_opportunities import qualification
settings=Settings.from_env()
factory=build_session_factory(settings)
now=datetime.now(timezone.utc)
snapshot=PostgresOpportunityRepository(factory).latest(now=now)
with factory.begin() as session:
    session.execute(text('SET TRANSACTION READ ONLY'))
    result={'observed_at':now.isoformat(), 'owner_email_enabled':settings.notification_email_enabled,
            'signal_status':snapshot.status,'signal_count':len(snapshot.items),
            'qualification':qualification(session,snapshot,now),
            'manual_entry_eligible_count':0,
            'market_behavior':'NOT_VERIFIED_CLOSED_SESSION'}
    for table in ('strategy_hypotheses','strategy_trials','advisor_reports',
                  'owner_reference_allocations','owner_manual_feedback'):
        result[table]=session.execute(text('SELECT count(*) FROM '+table)).scalar_one()
    result['owner_outbox']=[dict(x) for x in session.execute(text(
        "SELECT source_type,state,count(*) AS count FROM notification_outbox "
        "WHERE source_type='OWNER_REFERENCE' GROUP BY source_type,state")).mappings()]
    result['learning']=[dict(x) for x in session.execute(text("""
        SELECT created_at, report->'learning_health'->>'schema_version' AS schema,
          report->'learning_health'->'reason_codes' AS reason_codes,
          report->'learning_health'->'wait_reasons' AS wait_reasons,
          report->'learning_health'->'prerequisite_research_eligible' AS prerequisite_research_eligible,
          report->'learning_health'->'authoritative_gate_status' AS authoritative_gate_status,
          jsonb_typeof(report->'learning_health'->'next_condition') AS next_condition_type,
          jsonb_typeof(report->'learning_health'->'next_conditions') AS next_conditions_type
        FROM advisor_reports ORDER BY created_at DESC LIMIT 1
    """)).mappings()]
    result['conditional_request']=[dict(x) for x in session.execute(text("""
        SELECT action,occurred_at FROM audit_events WHERE action IN
        ('CONDITIONAL_HOLD_WAITING_SAFE_WINDOW','CONDITIONAL_HOLD_RESEARCH_AUTHORIZED')
        ORDER BY occurred_at DESC LIMIT 1
    """)).mappings()]
    result['newest_activation']=[dict(x) for x in session.execute(text(
        "SELECT action,occurred_at FROM paper_strategy_activation_events "
        "ORDER BY occurred_at DESC,id DESC LIMIT 1")).mappings()]
    result['ui_permissions']=[dict(x) for x in session.execute(text("""
       SELECT rolname,rolsuper,rolcreatedb,rolcreaterole,rolbypassrls FROM pg_roles
       WHERE rolname='swing_ui_reader'
    """)).mappings()]
    result['ui_owner_tables_writable']=session.execute(text("""
       SELECT has_table_privilege('swing_ui_reader','owner_reference_allocations','INSERT,UPDATE,DELETE')
         OR has_table_privilege('swing_ui_reader','owner_manual_feedback','INSERT,UPDATE,DELETE')
    """)).scalar_one()
    assert not result['ui_owner_tables_writable']
result['manual_entry_eligible_count']=len(snapshot.items) if result['qualification'][0] else 0
result['natural_mail']='OBSERVED' if any(x['state']=='SENT' and x['count'] for x in result['owner_outbox']) else 'NOT_OBSERVED'
print(json.dumps(result,sort_keys=True,default=str))
