"""W5-fix B8: the clean_db teardown retry warning (extracted helper, capsys).

The retry loop itself lives in the integration ``clean_db`` fixture and is
covered by the W1 stress runs; the warning call is extracted into
``_log_teardown_retry`` so this unit test can assert the event and its fields
without a database.
"""

from __future__ import annotations

import pytest


def test_clean_db_teardown_retry_warning(capsys: pytest.CaptureFixture[str]) -> None:
    from tests.integration.conftest import _log_teardown_retry

    _log_teardown_retry(1, "40P01")
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "clean_db_teardown_retry" in text
    assert "attempt" in text
    assert "40P01" in text
