"""Read-only exact active authority and immutable existing contracts."""
import json
from sqlalchemy import text
from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.strategy.activation import PostgresPaperStrategyAuthority
from swing_trading_assistant.persistence.paper_exit import EXIT_PLAN_SQL,_hydrate_verified_plan
from swing_trading_assistant.persistence.paper_execution import _portfolio_commitment_from_session
f=build_session_factory(Settings.from_env());release=PostgresPaperStrategyAuthority(f).active_release()
with f.begin() as s:
 s.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
 plans=[]
 for h,state in s.execute(text("SELECT decision_hash,state FROM trade_plans WHERE portfolio='CHAMPION_PAPER' AND state IN ('ACTIVE','PUBLISHED_NO_SUBMISSION') ORDER BY decision_hash")):
  row=s.execute(text(EXIT_PLAN_SQL.replace('FOR SHARE','')),{'decision_hash':h}).mappings().one()
  p=_hydrate_verified_plan(row)
  plans.append({'decision_hash':h,'state':state,'exit_policy':p.exit_lifecycle.exit_policy,'strategy_version':p.strategy_version})
 portfolio=s.execute(text("SELECT id FROM portfolios WHERE portfolio_key='CHAMPION_PAPER'")).scalar_one()
 c=_portfolio_commitment_from_session(s,portfolio_id=portfolio);assert c.complete
 print(json.dumps({'version':release.version,'parameter_hash':release.parameter_hash,'exit_policy':release.parameters.exit_policy,'plans':plans,'commitment_hash':c.snapshot_hash,'active_plan_count':c.active_plan_count,'planned_risk':str(c.planned_risk),'maximum_notional':str(c.maximum_notional),'activation':s.execute(text('SELECT action FROM paper_strategy_activation_events ORDER BY occurred_at DESC,id DESC LIMIT 1')).scalar_one()}))
