"""Count-only durable acceptance; never export report/request/position payloads."""
import json
from sqlalchemy import text
from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
factory=build_session_factory(Settings.from_env())
with factory.begin() as session:
    session.execute(text('SET TRANSACTION READ ONLY'))
    result={}
    for table in ('strategy_hypotheses','strategy_trials','advisor_reports','input_token_results'):
        result[table]=session.execute(text('SELECT count(*) FROM '+table)).scalar_one()
    result['attempts']=[dict(r) for r in session.execute(text("""
      SELECT action,count(*) AS count FROM audit_events
      WHERE action IN ('STRATEGY_RESEARCH_ATTEMPT_RESERVED','MODEL_GENERATION_RESERVED',
                       'MODEL_GENERATION_FINISHED','CONDITIONAL_HOLD_WAITING_SAFE_WINDOW',
                       'CONDITIONAL_HOLD_RESEARCH_AUTHORIZED') GROUP BY action ORDER BY action
    """)).mappings()]
    result['recent_reports']=[dict(r) for r in session.execute(text("""
      SELECT signal_session,created_at,model,prompt_version,input_tokens,output_tokens,
        report->'input_budget'->>'status' AS input_budget_status,
        report->'learning_health'->>'schema_version' AS learning_health_schema,
        report->'learning_health'->>'status' AS learning_status
      FROM advisor_reports ORDER BY created_at DESC LIMIT 3
    """)).mappings()]
print(json.dumps(result,sort_keys=True,default=str))
