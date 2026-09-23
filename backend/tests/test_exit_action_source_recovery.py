"""Production observation assembler recognizes only durable recovered sell identities."""

from dataclasses import replace
from decimal import Decimal

import pytest
from test_paper_exit_observation import NOW, Broker, Events, Market, _fill, _order, _plan, _source

from swing_trading_assistant.brokers import PaperOrderSide, client_order_id_for
from swing_trading_assistant.execution import PaperExitPhase, new_paper_exit
from swing_trading_assistant.execution.paper_exit import PriorProtection
from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot


@pytest.mark.parametrize("kind", ["FIRST_REDUCTION", "TIME_EXIT", "EVENT_EXIT", "EMERGENCY_EXIT"])
@pytest.mark.parametrize("filled", [0, 1])
@pytest.mark.parametrize("restored", [False, True])
def test_actual_source_keeps_exact_historical_market_fills(kind, filled, restored):
    plan = _plan()
    broker, market = Broker(plan), Market()
    broker.clock = lambda: {"is_open": True, "timestamp": NOW.isoformat()}
    market.exit_snapshot = lambda symbol: AlpacaExitSnapshot(
        symbol, "sip", Decimal("105"), Decimal("105.01"), None, NOW, None, (), ()
    )
    quantity = 2 if kind == "FIRST_REDUCTION" else 4
    command = client_order_id_for(
        f"paper-exit:{plan.decision_hash}:{kind}:{quantity}:{quantity}:none"
    )
    old_stop = broker.orders[1]
    context = PriorProtection(
        command, Decimal("94"), 4, old_stop.client_order_id, old_stop.broker_order_id, kind, command
    )
    restore_id = client_order_id_for("test-approved-restoration")
    restored_stop = replace(
        old_stop,
        broker_order_id="restored-stop",
        client_order_id=restore_id,
        quantity=Decimal(4 - filled),
    )
    sell = _order(
        broker_id="failed-sell",
        client_id=command,
        side=PaperOrderSide.SELL,
        quantity=str(quantity),
        filled=str(filled),
        order_type="market",
        time_in_force="day",
        status="canceled" if filled else "rejected",
    )
    broker.orders = (broker.orders[0], replace(old_stop, status="canceled"), restored_stop, sell)
    broker.positions = (replace(broker.positions[0], quantity=Decimal(4 - filled)),)
    if filled:
        broker.fills += (
            _fill(
                broker_id=sell.broker_order_id,
                activity_id="sell-fill",
                side=PaperOrderSide.SELL,
                quantity="1",
                leaves=str(quantity - 1),
                order_status="partially_filled",
            ),
        )
    exit = replace(
        new_paper_exit(plan),
        phase=PaperExitPhase.INITIAL_PROTECTION
        if restored
        else PaperExitPhase.PROTECTION_RESTORE_PENDING,
        pending_command_id=None if restored else restore_id,
        pending_runner_stop=None if restored else Decimal("94"),
        first_reduction_quantity=2 if kind == "FIRST_REDUCTION" and filled else None,
        first_reduction_filled_quantity=filled if kind == "FIRST_REDUCTION" else 0,
        restore_context=None if restored else context,
        restored_actions=((kind, command, restore_id, command),) if restored else (),
    )
    source = _source(broker, market, Events(), clock=lambda: NOW)
    result = source.refresh_action_facts(plan=plan, exit=exit, now=NOW)
    assert result is not None
    assert result[0].position_quantity == 4 - filled
    assert result[0].aggregate_open_sell_quantity == 4 - filled
    # No generalized acceptance of unrelated market sells from this plan.
    broker.orders = (
        *broker.orders[:-1],
        replace(sell, client_order_id=client_order_id_for("unknown")),
    )
    assert source.refresh_action_facts(plan=plan, exit=exit, now=NOW) is None
