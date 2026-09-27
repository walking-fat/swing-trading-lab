"""Exercise actual recovery exposure policy with aged anchors and negative evidence."""
import contextlib,io,json,runpy,sys,unittest
from datetime import datetime,timedelta,timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

SCRIPT=Path(__file__).with_name('recovery_exposure_check.py')

class ExposureTests(unittest.TestCase):
    def run_proof(self,broken=None):
        now=datetime.now(timezone.utc);anchor=now-timedelta(hours=2)
        proof={'observed_at':now.isoformat(),'regular_session_closed':True,
               'positions':[{'symbol':'ABC','quantity':'10','stop':'90','protective_order_id':'protect'}],
               'terminal_order_window_after':anchor.isoformat(),'terminal_order_identities':[]}
        row={'status':'CLEAR','discrepancy_codes':[], 'expected_positions':{'ABC':'10'},
             'actual_positions':{'ABC':'10'},'broker_observed_at':now-timedelta(hours=1),
             'known_terminal_recent_orders_observed_after':anchor,'portfolio_id':'portfolio',
             'position_snapshot_id':'snapshot'}
        entry=N(outstanding_dispatches=[],execution=N(state=N(value='FILLED'),protected_quantity=Decimal(10),filled_quantity=Decimal(10)))
        exit=N(phase=N(value='INITIAL_PROTECTION'),pending_command_id=None,pending_runner_stop=None,
               pending_full_exit_kind=None,discrepancy_codes=[],frozen_entry_quantity=Decimal(10),
               first_reduction_filled_quantity=Decimal(0),symbol='ABC')
        work=N(plan=N(symbol='ABC'),exit=exit,transition=N(commands=[],discrepancy_codes=[]),outstanding_dispatches=[])
        known=N(complete=True,identities=[N(symbol='ABC',quantity=Decimal(10),stop_price=Decimal(90),broker_order_id='protect')])
        terminal=N(complete=True,identities=())
        if broken=='holdings':proof['positions'][0]['quantity']='9'
        if broken=='protection':proof['positions'][0]['stop']='89'
        if broken=='dispatch':entry.outstanding_dispatches=['unresolved']
        if broken=='discrepancy':row['discrepancy_codes']=['UNKNOWN_ORDER']
        if broken=='stale_broker':proof['observed_at']=(now-timedelta(seconds=10)).isoformat()
        if broken=='terminal_incomplete':terminal.complete=False
        if broken=='terminal_changed':terminal.identities=(N(client_order_id='unseen'),)
        if broken=='pending_exit':exit.pending_command_id='command'
        class Session:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def execute(self,query,*args):
                sql=str(query);assert sql.startswith(('SET TRANSACTION','\n      SELECT','\n      SELECT'))
                return N(mappings=lambda:N(one=lambda:row),all=lambda:[N(symbol='ABC',quantity=Decimal(10))])
        factory=N(begin=lambda:Session())
        repo=N(list_known_terminal_recent_orders=lambda **kw:terminal,list_known_open_orders=lambda **kw:known,list_recoverable_paper_work=lambda **kw:[entry])
        output=io.StringIO()
        with patch('swing_trading_assistant.config.Settings.from_env',return_value=N(live_execution_enabled=False)),patch('swing_trading_assistant.database.build_session_factory',return_value=factory),patch('swing_trading_assistant.persistence.paper_execution.PostgresPaperExecutionRepository',return_value=repo),patch('swing_trading_assistant.persistence.paper_exit.PostgresPaperExitJournal',return_value=N(list_recoverable_exits=lambda **kw:[work])),patch('swing_trading_assistant.paper_exit_observation.PostgresEmergencyExitStateSource',return_value=N(emergency_exit_required=lambda **kw:broken=='emergency')),patch.object(sys,'argv',['proof',json.dumps(proof)]),contextlib.redirect_stdout(output):
            runpy.run_path(str(SCRIPT),run_name='__main__')
        return json.loads(output.getvalue())
    def test_aged_checkpoint_requires_fresh_complete_matching_proof(self):
        result=self.run_proof();self.assertEqual(result['status'],'PASS');self.assertGreater(result['checkpoint_anchor_age_seconds'],120)
    def test_changed_or_incomplete_evidence_remains_blocked(self):
        for broken in ('holdings','protection','dispatch','discrepancy','stale_broker','terminal_incomplete','terminal_changed','pending_exit','emergency'):
            with self.subTest(broken=broken),self.assertRaises(AssertionError):self.run_proof(broken)

if __name__=='__main__':unittest.main()
