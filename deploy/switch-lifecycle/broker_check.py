"""Bounded GET-only Paper holdings/protection check; never submits or repairs."""
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlparse

import httpx
from swing_trading_assistant.config import Settings

settings = Settings.from_env()
assert not settings.live_execution_enabled
assert urlparse(settings.alpaca_trading_base_url).hostname == 'paper-api.alpaca.markets'
with httpx.Client(base_url=settings.alpaca_trading_base_url,
                  headers={'APCA-API-KEY-ID': settings.alpaca_paper_api_key,
                           'APCA-API-SECRET-KEY': settings.alpaca_paper_api_secret},
                  timeout=15) as client:
    clock_response = client.get('/v2/clock')
    clock_response.raise_for_status()
    clock = clock_response.json()
    received_at = datetime.now(UTC)
    assert isinstance(clock, dict) and isinstance(clock.get('is_open'), bool)
    assert isinstance(clock.get('timestamp'), str) and isinstance(clock.get('next_open'), str)
    clock_at = datetime.fromisoformat(clock['timestamp'].replace('Z', '+00:00'))
    next_open = datetime.fromisoformat(clock['next_open'].replace('Z', '+00:00'))
    assert all(t.tzinfo is not None and t.utcoffset() is not None for t in (clock_at, next_open))
    assert timedelta(0) <= received_at - clock_at <= timedelta(seconds=5)
    if not clock['is_open']:
        assert timedelta(minutes=5) < next_open - received_at <= timedelta(days=10)
    proof_started = datetime.now(UTC)
    positions_response = client.get('/v2/positions')
    positions_response.raise_for_status()
    orders_response = client.get('/v2/orders', params={'status': 'open', 'limit': 500, 'nested': 'true'})
    orders_response.raise_for_status()
    positions, orders = positions_response.json(), orders_response.json()
    assert isinstance(positions, list) and isinstance(orders, list) and len(orders) < 500
    assert len({p['symbol'] for p in positions}) == len(positions)
    assert len({o['id'] for o in orders}) == len(orders)
    assert len(positions) == len(orders), 'Unexpected order/position population; require diagnosis'
    proof = []
    for position in positions:
        symbol = position['symbol']
        quantity = Decimal(position['qty'])
        assert quantity > 0 and position.get('side') == 'long'
        matches = [o for o in orders if o['symbol'] == symbol]
        assert len(matches) == 1
        order = matches[0]
        assert order['side'] == 'sell' and order['type'] == 'stop'
        assert order['status'] == 'new' and order['time_in_force'] == 'gtc'
        assert Decimal(order['qty']) == quantity and Decimal(order['filled_qty']) == 0
        assert Decimal(order['stop_price']) > 0 and not order.get('legs')
        proof.append({'symbol': symbol, 'quantity': str(quantity),
                      'stop': order['stop_price'], 'protective_order_id': order['id']})
    assert datetime.now(UTC) - proof_started <= timedelta(seconds=5)
    print(json.dumps({'observed_at': datetime.now(UTC).isoformat(), 'live_enabled': False,
                      'positions': proof, 'open_entry_orders': 0,
                      'full_protection_verified': True, 'regular_session_closed': not clock['is_open'],
                      'clock_received_at': received_at.isoformat(),
                      'next_open': next_open.isoformat()}), flush=True)
