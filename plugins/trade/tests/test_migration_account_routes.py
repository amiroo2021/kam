"""Migration account-boundary regressions. No service, credentials or network required."""
from pathlib import Path
from unittest.mock import patch

import pytest

from plugins.trade.agents import x_aftermath_agent as aftermath, x_reya_agent as reya


@pytest.mark.parametrize('foreign', [{'accountId':7}, {}])
def test_reya_foreign_or_unattributable_position_cannot_size_a_close(foreign):
    creds = {'owner':'wallet', 'account':'selected', 'signer':'fixture'}
    catalog = [{'type':'OTHER','accountId':7}, {'type':'MAINPERP','accountId':8}]
    pos = dict(foreign, symbol='ETH', qty='10', side='B')
    market = {'symbol':'ETH','marketId':1,'markPrice':'10'}
    with patch.object(reya, '_need_creds', return_value=(creds,None)), patch.object(reya,'_resolve_market',return_value=market), patch.object(reya,'_get',side_effect=lambda p:catalog if p.endswith('/accounts') else [pos]), patch.object(reya,'_create_limit') as submit:
        r = reya._close_position('selected', {'symbol':'ETH'})
        submit.assert_not_called()
        assert not r.success


def test_backend_unit_uses_service_user_default_profile():
    root = Path(__file__).resolve().parents[3]
    text = (root / 'installer/systemd/kam-trade-backend.service').read_text()
    assert 'Environment=HERMES_HOME=%h/.hermes' in text.splitlines()
    assert 'EnvironmentFile=' not in text


@pytest.mark.parametrize('venue', ['apex', 'hibachi'])
def test_backend_profile_restores_only_complete_accounts(venue, tmp_path, monkeypatch):
    import importlib
    agent = importlib.import_module(f'plugins.trade.agents.x_{venue}_agent')
    suffixes = getattr(agent, venue.upper() + '_REQUIRED_SUFFIXES')
    profile = tmp_path / '.hermes'
    profile.mkdir()
    lines = []
    for alias, ident in [('FIRST', 123), ('SECOND', 456), ('PARTIAL', 789)]:
        for field in suffixes if alias != 'PARTIAL' else ['ACCOUNTID']:
            value = str(ident) if field == 'ACCOUNTID' else f'fixture-{alias}-{field}'
            lines.append(f'{venue.upper()}_{alias}_{field}={value}')
    (profile / '.env').write_text('\n'.join(lines))
    monkeypatch.setattr('os.environ', {})
    assert not agent.list_accounts()
    text = (Path(__file__).resolve().parents[3] / 'installer/systemd/kam-trade-backend.service').read_text()
    home = next(s.split('=',2)[2] for s in text.splitlines() if s.startswith('Environment=HERMES_HOME='))
    monkeypatch.setenv('HERMES_HOME', home.replace('%h', str(tmp_path)))
    assert {a.upper() for a in agent.list_accounts()} == {'FIRST', 'SECOND'}
    assert [agent._lookup_credentials(a)['account_id'] for a in ('FIRST', 'SECOND')] == ['123', '456']
    assert agent._lookup_credentials('PARTIAL') is None


@pytest.mark.parametrize('endpoint', ['positions', 'openOrders'])
def test_reya_wallet_rows_filter_foreign_and_preserve_selected(endpoint):
    catalog = [{'type':'MAINPERP', 'accountId':8}, {'type':'OTHER', 'accountId':7}]
    foreign, expected = {'accountId':7}, {'accountId':8}
    with patch.object(reya, '_get', side_effect=lambda p:catalog if p.endswith('/accounts') else [foreign,expected]):
        assert reya._wallet_book_rows({'owner':'wallet'}, endpoint) == [expected]


@pytest.mark.parametrize('ids,good', [(['707n'], False), (['808n',808], False),
                                    (['707n','808n'], True), ([808,'707n'], True)])
def test_aftermath_requires_unique_requested_row(ids, good):
    creds = {'account_id':'808'}
    rows = [{'accountId':i, 'fixture_index':n} for n,i in enumerate(ids)]
    with patch.object(aftermath, '_post_json', return_value={'accounts':rows}) as read:
        if good:
            assert aftermath._account_positions(creds)['accountId'] in (808, '808n')
        else:
            with pytest.raises(RuntimeError, match='configured account'):
                aftermath._account_positions(creds)
        read.assert_called_once_with(creds, '/api/perpetuals/accounts/positions', {'accountIds':['808n']})


@pytest.mark.parametrize('accounts,balances,summaries,good', [
    ([('MAINPERP',8)], [7], [8], False),
    ([('MAINPERP',8)], [8], [7], False),
    ([('OTHER',7)], [7], [7], False),
    ([('MAINPERP',7),('MAINPERP',8)], [7,8], [7,8], False),
    ([('MAINPERP',8)], [8], [8,8], False),
    ([('OTHER',7),('MAINPERP',8)], [7,8], [7,8], True),
])
def test_reya_never_relabels_another_accounts_balance(accounts, balances, summaries, good):
    owner = {'owner':'fixture', 'account':'selected','signer':'fixture'}
    payloads = {'accounts':[{'type':t,'accountId':i} for t,i in accounts],
                'accountBalances':[{'accountId':i,'realBalance':str(i)} for i in balances],
                'accountSummaries':[{'accountId':i,'equity':str(i)} for i in summaries]}
    with patch.object(reya, '_need_creds', return_value=(owner,None)), patch.object(reya, '_get', side_effect=lambda p:payloads[p.rsplit('/',1)[1]]):
        r = reya.execute({'operation':'balance','account':'selected'})
    assert r.success is good
    if good:
        assert r.balance.value == '8.00' and r.portfolio_summary.account_value == '8.00'
        assert r.data['account_id'] == 8
    else:
        assert r.balance is None and r.error.code == 'BALANCE_UNAVAILABLE'
