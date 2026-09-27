"""Read-only verify fresh recorded broker semantics against the corrected journal window."""
import json, sys
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import text
from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.persistence.paper_execution import PostgresPaperExecutionRepository
from swing_trading_assistant.brokers import PaperOrderSemanticIdentity, PaperOrderSide
factory=build_session_factory(Settings.from_env())
with factory.begin() as s:
    s.execute(text('SET TRANSACTION READ ONLY'))
    row=s.execute(text('SELECT * FROM paper_broker_checkpoints ORDER BY recorded_at DESC LIMIT 1')).mappings().one()
assert 0 <= (datetime.now(timezone.utc)-row['broker_observed_at']).total_seconds() <= 180
assert row['broker_observed_at'] >= datetime.fromisoformat(sys.argv[1].replace('Z','+00:00'))
assert row['status'] == 'CLEAR'
proof=PostgresPaperExecutionRepository(factory).list_known_terminal_recent_orders(
    portfolio_id=row['portfolio_id'], observed_after=row['known_terminal_recent_orders_observed_after'],
    observed_through=row['broker_observed_at'])
assert proof.complete
actual=[]
for item in row['recent_order_semantic_snapshot']:
    item=dict(item)
    for field in ('quantity','filled_quantity','limit_price','stop_price'):
        item[field]=Decimal(str(item[field])) if item[field] is not None else None
    item['side']=PaperOrderSide(item['side'])
    actual.append(PaperOrderSemanticIdentity(**item))
assert tuple(sorted(actual,key=lambda i:i.client_order_id)) == proof.identities
print(json.dumps({'observed_at':str(row['broker_observed_at']),'stored_checkpoint_status':row['status'],
                  'recomputed_recent_order_match':True,'known_count':len(proof.identities)}))
