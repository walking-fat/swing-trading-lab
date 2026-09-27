"""Read-only candidate lifecycle observation; no activation request or writes."""
import json
from datetime import datetime,timezone
from sqlalchemy import create_engine,text
from sqlalchemy.orm import Session
from swing_trading_assistant.config import Settings
from swing_trading_assistant.strategy.promotion import _switch_safety_reasons
from swing_trading_assistant.persistence.paper_exit import EXIT_PLAN_SQL,_hydrate_verified_plan,_latest_exit_event,_hydrate_exit,_verify_exit_event_chain
engine=create_engine(Settings.from_env().database_url)
with Session(engine) as s,s.begin():
 s.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'))
 now=datetime.now(timezone.utc)
 reasons=_switch_safety_reasons(s,now=now)
 closed=s.execute(text("SELECT decision_hash FROM trade_plans WHERE portfolio='CHAMPION_PAPER' AND state='CLOSED' AND EXISTS (SELECT 1 FROM order_intents i WHERE i.trade_plan_id=trade_plans.id AND i.purpose='ENTRY' AND COALESCE((SELECT e.state FROM order_intent_events e WHERE e.order_intent_id=i.id ORDER BY e.event_version DESC LIMIT 1),i.state)='FILLED')")).scalars().all()
 verified=0
 for decision in closed:
  row=s.execute(text(EXIT_PLAN_SQL.replace('FOR SHARE','')),{'decision_hash':decision}).mappings().one()
  plan=_hydrate_verified_plan(row);latest=_latest_exit_event(s,row['id']);exit=_hydrate_exit(latest['exit_snapshot'],latest['exit_hash'],plan)
  _verify_exit_event_chain(s,row['id'],plan)
  assert exit.phase.value=='CLOSED' and exit.last_broker_position_quantity==0 and exit.pending_command_id is None
  assert exit.frozen_entry_quantity==plan.quantity and not exit.discrepancy_codes
  verified+=1
 assert len(closed)==3, 'Observed closed plan baseline changed'
 print(json.dumps({'observed_at':now.isoformat(),'switch_reasons':reasons,'closed_filled_plans':len(closed),'verified_closed_exit_chains':verified}))
engine.dispose()
