"""The provider flow hints the ledger stores, re-exported for `ledger/models.py`.

`models.py` may import only its own app's `domain/` (docs/architecture.md section 3),
so the schema reaches the provider-neutral enum through here.
"""

from connections.domain.hints import FlowHint

__all__ = ["FlowHint"]
