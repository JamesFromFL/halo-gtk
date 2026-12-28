"""Keep desktop recovery receipts isolated from the developer's sign-in state."""

from uuid import uuid4

import pytest


@pytest.fixture(autouse=True)
def isolated_account_recovery(monkeypatch, tmp_path_factory):
    from halo_gtk import account_recovery

    monkeypatch.setattr(
        account_recovery, "_state", tmp_path_factory.getbasetemp() / "account" / uuid4().hex
    )
    monkeypatch.setattr(account_recovery, "_clearing", False)
    monkeypatch.setattr(account_recovery, "_last_connection", None)
