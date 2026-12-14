from unittest.mock import MagicMock

from migrator.wrapped_source import MonitorWrappedSource


def test_monitor_revert_changes_nothing():
    api = MagicMock()
    MonitorWrappedSource(api, [{}, {}], {}, [], "1.2.3").revert()
    assert api.mock_calls == []
