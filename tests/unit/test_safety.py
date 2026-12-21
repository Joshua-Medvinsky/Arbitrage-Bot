"""Token identity by address, and the send guard (pure checks; the on-chain variants are in integration/)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from arbbot.chain import Chain, redact_url
from arbbot.config import BASE_CHAIN_ID, LIVE_OPT_IN_PHRASE, LOCAL_CHAIN_ID, load_settings
from arbbot.execution import sender as sender_mod
from arbbot.execution.sender import (
    Sender,
    SendGuardError,
    TradeCapError,
    allowed_signing_chain_id,
    check_live_caps,
    live_enabled,
)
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


# ------------------------------------------------------------------ live caps (pure checks: nothing is signed)
def test_live_caps_refuse_oversized_unpriced_and_losing() -> None:
    s = load_settings(live_max_borrow_usd=1_000, max_loss_usd=25)
    check_live_caps(s, 1_000.0, -24.99)  # inside every limit
    with pytest.raises(TradeCapError, match="exceeds live_max_borrow_usd"):
        check_live_caps(s, 1_000.01, 0.0)
    with pytest.raises(TradeCapError, match="no USD price"):
        check_live_caps(s, None, 0.0)
    with pytest.raises(SendGuardError, match="kill switch"):
        check_live_caps(s, 10.0, -25.0)


def test_sender_applies_live_caps_to_anything_that_is_not_local_anvil(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caps must be wired into send(), before signing. The account and RPC here refuse to be used."""
    sender = Sender.__new__(Sender)
    sender.settings = load_settings(live_max_borrow_usd=1_000, max_loss_usd=25)
    sender.sign_chain_id = BASE_CHAIN_ID
    sender.chain = SimpleNamespace(chain_id=BASE_CHAIN_ID, rpc_urls=("http://unused.invalid",))  # type: ignore[assignment]
    monkeypatch.setattr(sender_mod, "allowed_signing_chain_id", lambda *a: BASE_CHAIN_ID)
    for borrow, pnl, why in ((5_000.0, 0.0, "exceeds"), (10.0, -30.0, "kill switch"), (None, 0.0, "no USD")):
        with pytest.raises((SendGuardError, TradeCapError), match=why):
            sender.send("0x" + "11" * 20, b"", 21_000, 1, borrow_usd=borrow, cumulative_pnl_usd=pnl)


def test_live_sizing_never_exceeds_the_live_cap() -> None:
    assert load_settings(mode="live").borrow_cap_usd == load_settings().live_max_borrow_usd == 1_000
    assert load_settings(mode="fork").borrow_cap_usd == load_settings().max_borrow_usd


# ------------------------------------------------------------------ settings really come from where .env.example says
def test_dotenv_and_unprefixed_rpc_names_are_honoured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k in ("BASE_RPC_URL", "BASE_RPC_URLS", "ARBBOT_RPC_URL", "ARBBOT_RPC_URLS", "ARBBOT_DB_PATH"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    assert load_settings().rpc_url is None and len(load_settings().rpc_urls) == 5
    (tmp_path / ".env").write_text(
        "BASE_RPC_URL=http://one\nBASE_RPC_URLS=http://a, http://b\nARBBOT_DB_PATH=/x/y.sqlite\n"
        "ARBBOT_FORK_BLOCK=123\nARBBOT_EXECUTOR_ADDRESS=0xabc\n"
    )
    s = load_settings()
    assert (s.rpc_url, s.rpc_urls) == ("http://one", ["http://a", "http://b"])
    assert (str(s.db_path), s.fork_block, s.executor_address) == ("/x/y.sqlite", 123, "0xabc")
    assert load_settings(rpc_url="http://explicit").rpc_url == "http://explicit"
    monkeypatch.setenv("ARBBOT_RPC_URLS", '["http://json"]')
    assert load_settings().rpc_urls == ["http://json"]


# ------------------------------------------------------------------ secrets in errors
@pytest.mark.parametrize(
    "url",
    [
        "https://base-mainnet.example.com/v2/SECRETSECRETSECRET",
        "https://rpc.example.com/?apikey=SECRETSECRETSECRET",
        "https://user:SECRETSECRETSECRET@rpc.example.com/",
    ],
)
def test_errors_never_carry_an_rpc_key(url: str) -> None:
    """The engine stores its last error, and the dashboard shows it."""
    chain = Chain(url, "0x" + "11" * 20)
    path = url.split("example.com")[1]
    for err in (
        f"429 Client Error: Too Many Requests for url: {url}",
        f"HTTPSConnectionPool(host='x', port=443): Max retries exceeded with url: {path} (Caused by ...)",
    ):
        assert "SECRET" not in chain.scrub(err)
    assert "SECRET" not in redact_url(url)
    s = load_settings(mode="fork")
    with pytest.raises(SendGuardError) as exc:
        allowed_signing_chain_id(s, LOCAL_CHAIN_ID, url)
    assert "SECRET" not in str(exc.value)
