"""Token allowlist. Tokens are identified by ADDRESS only - never by symbol.

A token whose address is not in the registry is unknown and is never traded, even if its ``symbol()``
returns "USDC". (The old bot keyed pairs by symbol strings, which a spoofed token can collide with.)
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from arbbot.chain import checksum


@dataclass(frozen=True)
class Token:
    address: str  # checksummed
    symbol: str  # display only
    decimals: int
    flash_loanable: bool = True

    @property
    def key(self) -> str:
        return self.address.lower()

    def to_units(self, amount: float) -> int:
        return int(round(amount * 10**self.decimals))

    def from_units(self, amount: int) -> float:
        return amount / 10**self.decimals


class TokenRegistry:
    def __init__(self, tokens: Iterable[Token]) -> None:
        self._by_address: dict[str, Token] = {}
        for t in tokens:
            self._by_address[token_key(t.address)] = t

    def __iter__(self) -> Iterator[Token]:
        return iter(self._by_address.values())

    def __len__(self) -> int:
        return len(self._by_address)

    def resolve(self, address: str) -> Token | None:
        """Return the allowlisted token at ``address``, or ``None`` if the address is not allowlisted."""
        return self._by_address.get(token_key(address))

    def identify(self, address: str, onchain_symbol: str | None = None) -> Token | None:
        """Identity check at the discovery boundary, where a pool's token address and its self-reported
        ``symbol()`` are both known. Identity is the address alone: ``onchain_symbol`` is accepted only so it
        can be logged and is deliberately NOT used - a token that calls itself "USDC" is not USDC."""
        return self.resolve(address)

    def require(self, address: str) -> Token:
        t = self.resolve(address)
        if t is None:
            raise KeyError(f"token {address} is not in the allowlist")
        return t

    def by_symbol_for_display(self, symbol: str) -> Token:
        """Convenience for CLI/tests. Ambiguous symbols raise; never use this for trading decisions."""
        matches = [t for t in self if t.symbol == symbol]
        if len(matches) != 1:
            raise KeyError(f"symbol {symbol!r} matches {len(matches)} allowlisted tokens")
        return matches[0]


def token_key(address: str) -> str:
    """Identity of a token: its lower-cased address."""
    return checksum(address).lower()
