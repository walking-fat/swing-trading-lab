"""Candidate integration against an isolated restored Paper DB; no providers."""
import json,os,threading,time
from datetime import datetime,UTC,date,timedelta
from decimal import Decimal as D
from sqlalchemy import create_engine,text
from sqlalchemy.orm import sessionmaker
from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy.conditional_hold_activation import activate_conditional_hold_research
from swing_trading_assistant.strategy.activation import PostgresPaperStrategyAuthority
from swing_trading_assistant.persistence.champion import PostgresChampionRepository
from swing_trading_assistant.persistence.paper_execution import _portfolio_commitment_from_session
from swing_trading_assistant.ingestion import MarketSession,normalize_massive_daily_bars
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.champion_v1 import Evaluation,Regime,SignalCandidate
from swing_trading_assistant.planning import PortfolioSnapshot,build_paper_trade_plan
url=os.environ['DATABASE_URL'];assert '@127.0.0.1:5432/' in url
engine=create_engine(url,connect_args={'options':'-c lock_timeout=10000 -c statement_timeout=20000'})
f=sessionmaker(bind=engine)
old=PostgresPaperStrategyAuthority(f).active_release()
with f() as s:
 cp=s.execute(text("SELECT * FROM paper_broker_checkpoints ORDER BY broker_observed_at DESC,id DESC LIMIT 1")).mappings().one()
 now=cp['broker_observed_at']+timedelta(seconds=1)
 before=s.execute(text("SELECT id,decision_hash,state,decision_snapshot FROM trade_plans ORDER BY id")).all()
 commitment=_portfolio_commitment_from_session(s,portfolio_id=cp['portfolio_id'])
assert commitment.complete and len(commitment.positions)==11
request=dict(now=now,approval_reference='owner-conditional-hold-v1:mixed-fixture-20260928',expected_base_version=promotion.RESEARCH_VERSION,expected_base_parameter_hash=promotion.RESEARCH_PARAMETERS.parameter_hash,preserve_existing_contracts=True)
assert activate_conditional_hold_research(f,**request).status=='READY'
assert activate_conditional_hold_research(f,**{**request,'now':now+timedelta(seconds=121)}).status=='WAITING_SAFE_WINDOW'
assert activate_conditional_hold_research(f,**{**request,'preserve_existing_contracts':False}).status=='WAITING_SAFE_WINDOW'
# Actual repository publication waits on the same activation transaction, then
# rejects its obsolete release after the activation commits. No fake DB/locks.
sessions=tuple(MarketSession(date(2055,1,1)+timedelta(days=i),datetime(2055,1,1,14,30,tzinfo=UTC)+timedelta(days=i),datetime(2055,1,1,21,tzinfo=UTC)+timedelta(days=i)) for i in range(252))
observed=sessions[-1].close_at+timedelta(hours=1)
raw=tuple({'t':int(x.close_at.timestamp()*1000),'o':99,'h':101,'l':98,'c':100,'v':1000000} for x in sessions)
response=MassiveDailyBarsResponse('MIXFIX','OK',raw,{'status':'OK','results':list(raw)})
values=dict(symbol='MIXFIX',sessions=sessions,bars=normalize_massive_daily_bars(response,expected_sessions=sessions,ingested_at=observed),provider_response=response,evaluation=Evaluation(None,('NO_SETUP',),{}),regime=Regime.GREEN,evaluation_status='REJECTED',plan=None,recorded_at=observed)
errors=[];started=threading.Event()
def publish_old():
 started.set()
 try:PostgresChampionRepository(f,release=old).persist_outcome(**values)
 except ValueError as e:errors.append(str(e))
with engine.connect() as connection:
 tx=connection.begin();connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('paper-strategy-activation',0))"))
 thread=threading.Thread(target=publish_old);thread.start();assert started.wait(2)
 time.sleep(.3);assert thread.is_alive()
 inner=sessionmaker(bind=connection,join_transaction_mode='create_savepoint')
 assert activate_conditional_hold_research(inner,execute=True,**request).status=='COMPLETE'
 tx.commit();thread.join(10);assert not thread.is_alive()
assert errors==['Promoted Paper strategy authority does not match its release.'],errors
new=PostgresPaperStrategyAuthority(f).active_release();assert new.version=='research-conditional-hold-v1'
assert new.parameters.changed_fields(old.parameters)==('exit_policy',)
with f() as s:
 assert s.execute(text("SELECT id,decision_hash,state,decision_snapshot FROM trade_plans ORDER BY id")).all()==before
 after=_portfolio_commitment_from_session(s,portfolio_id=cp['portfolio_id'])
 assert after==commitment
 assert promotion._switch_safety_reasons(s,now=now)
assert activate_conditional_hold_research(f,execute=True,**request).status=='IDLE'
assert PostgresChampionRepository(f,release=new).persist_outcome(**values).created_evaluation
candidate=SignalCandidate(pivot_session=date(2025,3,6),signal_session=date(2025,3,7),pivot_high=D('100'),pullback_low=D('95'),pullback_depth=D('.05'),atr14=D('2'),confirmation_count=3,confirmation_predicates=(True,True,True),entry_trigger=D('99.01'),maximum_entry=D('100'),initial_stop=D('94.50'))
activation=tuple(MarketSession(date(2025,3,d),datetime(2025,3,d,13,30,tzinfo=UTC),datetime(2025,3,d,20,tzinfo=UTC)) for d in (10,11))
plan=build_paper_trade_plan(symbol='TEST',candidate=candidate,regime=Regime.GREEN,portfolio=PortfolioSnapshot(D(20000),D(20000)),activation_sessions=activation,release=new)
assert plan and plan.exit_lifecycle.exit_policy=='conditional-hold-v1' and plan.strategy_version==new.version
print(json.dumps({'status':'PASS','restored_positions':11,'old_all_plan_rows_unchanged':True,'risk_commitment_unchanged':True,'old_publisher_blocked_then_rejected':True,'new_authority_planner_persistence':True,'new_generated_plan_conditional':True,'generic_flat_gate_unchanged':True,'explicit_activation_idempotent':True}))
engine.dispose()
