"""Token identity by address, and the send guard (pure checks; the on-chain variants are in integration/)."""

from __future__ import annotations

import pytest

from arbbot.config import BASE_CHAIN_ID, LIVE_OPT_IN_PHRASE, LOCAL_CHAIN_ID, load_settings
from arbbot.execution.sender import SendGuardError, allowed_signing_chain_id, live_enabled
from arbbot.tokens import Token, TokenRegistry

USDC = Token("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "USDC", 6)
WETH = Token("0x4200000000000000000000000000000000000006", "WETH", 18)
REG = TokenRegistry([USDC, WETH])
LOCAL = "http://127.0.0.1:8545"


# ------------------------------------------------------------------ tokens
def test_identify_uses_address_not_symbol() -> None:
    impostor = "0x" + "77" * 20
    assert REG.identify(impostor, "USDC") is None  # calls itself USDC, is not USDC
    assert REG.identify(USDC.address.lower(), "NOT_USDC") == USDC  # odd symbol, right address
    assert REG.identify(USDC.address, None) == USDC
    assert REG.resolve(impostor) is None


def test_require_and_display_lookup() -> None:
    with pytest.raises(KeyError):
        REG.require("0x" + "77" * 20)
    dup = TokenRegistry([USDC, Token("0x" + "77" * 20, "USDC", 6)])
    with pytest.raises(KeyError, match="matches 2"):
        dup.by_symbol_for_display("USDC")  # ambiguous symbols are never silently resolved


# ------------------------------------------------------------------ send guard
@pytest.mark.parametrize("mode", ["scenario", "fork", "live"])
def test_guard_refuses_real_chain_ids(mode: str) -> None:
    s = load_settings(mode=mode)
    for chain_id in (BASE_CHAIN_ID, 84532, 1, 42161, 10):
        with pytest.raises(SendGuardError):
            allowed_signing_chain_id(s, chain_id, LOCAL)


def test_guard_allows_only_loopback_31337_by_default() -> None:
    s = load_settings(mode="scenario")
    assert allowed_signing_chain_id(s, LOCAL_CHAIN_ID, LOCAL) == LOCAL_CHAIN_ID
    assert allowed_signing_chain_id(s, LOCAL_CHAIN_ID, "http://localhost:9999") == LOCAL_CHAIN_ID
    assert allowed_signing_chain_id(s, LOCAL_CHAIN_ID, [LOCAL, "http://[::1]:8545"]) == LOCAL_CHAIN_ID
    for url in ("https://mainnet.base.org", "http://10.0.0.5:8545", "http://anvil.example.com:8545"):
        with pytest.raises(SendGuardError, match="loopback"):
            allowed_signing_chain_id(s, LOCAL_CHAIN_ID, url)
    # one remote endpoint in a failover list is enough to refuse
    with pytest.raises(SendGuardError, match="loopback"):
        allowed_signing_chain_id(s, LOCAL_CHAIN_ID, [LOCAL, "https://mainnet.base.org"])


def test_paper_mode_never_signs() -> None:
    s = load_settings(mode="paper", live=LIVE_OPT_IN_PHRASE)
    for chain_id in (LOCAL_CHAIN_ID, BASE_CHAIN_ID):
        with pytest.raises(SendGuardError, match="paper"):
            allowed_signing_chain_id(s, chain_id, LOCAL)


def test_live_requires_both_mode_and_exact_phrase() -> None:
    assert not live_enabled(load_settings(mode="live"))
    assert not live_enabled(load_settings(mode="live", live="yes"))
    assert not live_enabled(load_settings(mode="live", live=LIVE_OPT_IN_PHRASE.lower()))
    assert not live_enabled(load_settings(mode="fork", live=LIVE_OPT_IN_PHRASE))
    # with the phrase but the wrong mode, real chains are still refused
    with pytest.raises(SendGuardError):
        allowed_signing_chain_id(load_settings(mode="fork", live=LIVE_OPT_IN_PHRASE), BASE_CHAIN_ID, LOCAL)
    # the live path only ever targets Base: a local chain is refused in live mode
    with pytest.raises(SendGuardError, match="only targets Base"):
        allowed_signing_chain_id(load_settings(mode="live", live=LIVE_OPT_IN_PHRASE), LOCAL_CHAIN_ID, LOCAL)


def test_live_is_off_by_default() -> None:
    s = load_settings()
    assert s.mode == "paper"
    assert s.live is None
    assert not live_enabled(s)
    assert s.max_loss_usd > 0 and s.max_borrow_usd > 0
