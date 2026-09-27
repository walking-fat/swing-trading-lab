"""Recovery proof: historical CLEAR anchor plus fresh complete broker/journal reconciliation."""
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import text
from swing_trading_assistant.brokers import PaperOrderSemanticIdentity, PaperOrderSide
from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.paper_exit_observation import PostgresEmergencyExitStateSource
from swing_trading_assistant.persistence.paper_execution import PostgresPaperExecutionRepository
from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal

broker = json.loads(sys.argv[1])
now = datetime.now(timezone.utc)
assert 0 <= (now-datetime.fromisoformat(broker['observed_at'])).total_seconds() <= 5, 'O_BROKER_FRESHNESS'
# Neither scheduled event nor day10 15:45 cutoff may be crossed during this rollout.
local = now.astimezone(ZoneInfo('America/New_York'))
assert broker['regular_session_closed'] or (local.hour,local.minute) < (15,40)
settings = Settings.from_env()
assert not settings.live_execution_enabled
factory = build_session_factory(settings)
expected = {p['symbol']:Decimal(p['quantity']) for p in broker['positions']}
with factory.begin() as session:
    session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
    row = session.execute(text("""
      SELECT c.* FROM paper_broker_checkpoints c JOIN portfolios p ON p.id=c.portfolio_id
      WHERE p.portfolio_key='CHAMPION_PAPER'
      ORDER BY c.recorded_at DESC,c.id DESC LIMIT 1
    """)).mappings().one()
    assert row['status']=='CLEAR' and not row['discrepancy_codes']
    assert row['expected_positions']==row['actual_positions']
    anchor_age=(now-row['broker_observed_at']).total_seconds()
    assert anchor_age>=0
    assert datetime.fromisoformat(broker['terminal_order_window_after'])==row['known_terminal_recent_orders_observed_after']
    positions = session.execute(text("""
      SELECT i.symbol,p.quantity FROM paper_position_snapshot_items p
      JOIN instruments i ON i.id=p.instrument_id WHERE p.snapshot_id=:id
    """),{'id':row['position_snapshot_id']}).all()
    assert len({p.symbol for p in positions})==len(positions)
    assert {p.symbol:p.quantity for p in positions if p.quantity}==expected
repository = PostgresPaperExecutionRepository(factory)
terminal=repository.list_known_terminal_recent_orders(portfolio_id=row['portfolio_id'],
    observed_after=row['known_terminal_recent_orders_observed_after'],
    observed_through=datetime.fromisoformat(broker['observed_at']))
assert terminal.complete
actual=[]
for item in broker['terminal_order_identities']:
    item=dict(item)
    for field in ('quantity','filled_quantity','limit_price','stop_price'):
        item[field]=Decimal(str(item[field])) if item[field] is not None else None
    item['side']=PaperOrderSide(item['side'])
    actual.append(PaperOrderSemanticIdentity(**item))
assert len(actual)<500 and len({i.client_order_id for i in actual})==len(actual)
assert tuple(sorted(actual,key=lambda i:i.client_order_id))==terminal.identities
known = repository.list_known_open_orders(portfolio_id=row['portfolio_id'],observed_through=now)
assert known.complete
assert sorted((o.symbol,str(o.quantity.normalize()),str(o.stop_price.normalize()),o.broker_order_id)
              for o in known.identities if o.stop_price is not None)==sorted(
    (p['symbol'],str(Decimal(p['quantity']).normalize()),str(Decimal(p['stop']).normalize()),
     p['protective_order_id']) for p in broker['positions'])
assert len(known.identities)==len(expected)
entries = repository.list_recoverable_paper_work(limit=100)
assert len(entries)<100
for item in entries:
    assert not item.outstanding_dispatches
    assert item.execution.state.value in {'FILLED','CANCELED'}
    assert item.execution.protected_quantity==item.execution.filled_quantity
exits = PostgresPaperExitJournal(factory).list_recoverable_exits(limit=100)
assert len(exits)<100 and {w.plan.symbol for w in exits}==set(expected)
assert len(exits)==len(expected)
emergency = PostgresEmergencyExitStateSource(factory)
for work in exits:
    e=work.exit
    assert e.phase.value in {'INITIAL_PROTECTION','RUNNER'}
    assert e.pending_command_id is None and e.pending_runner_stop is None
    assert e.pending_full_exit_kind is None and not e.discrepancy_codes
    assert not work.transition.commands and not work.transition.discrepancy_codes
    assert not work.outstanding_dispatches
    assert e.frozen_entry_quantity-e.first_reduction_filled_quantity==expected[e.symbol]
    assert emergency.emergency_exit_required(plan=work.plan,now=now) is False
print(json.dumps({'status':'PASS','positions':len(expected),'checkpoint_clear':True,
                  'pending_commands_or_dispatches':False,'emergency':False,
                  'fresh_terminal_order_match':True,'checkpoint_anchor_age_seconds':anchor_age}))
