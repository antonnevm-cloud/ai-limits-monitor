import datetime as dt
import sys

import pytest
from PySide6.QtWidgets import QApplication

from claude_usage_manager import network_diagnostics as nd
from claude_usage_manager import network_service as ns
from claude_usage_manager.network_dialog import NetworkDialog


def test_network_dialog_defaults_off_and_renders_known_zero(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = NetworkDialog(tmp_path)
    assert not window.enabled.isChecked()
    assert not (tmp_path / ns.CONFIG_NAME).exists()
    now = dt.datetime.now(dt.timezone.utc)
    sample = nd.collect(lambda: {1: "claude"}, lambda _: [])
    ns.store_retained(tmp_path, sample, now=now)
    window.render_history(ns.history(tmp_path, now=now))
    assert window.agents.item(0, 2).text() == "0"
    assert window.hourly.rowCount() == 8
    window.trend.resize(700, 180)
    assert not window.trend.grab().isNull()
    assert not window.enabled.isChecked()
    assert not (tmp_path / ns.CONFIG_NAME).exists()
    window.enabled.setChecked(True)
    assert ns.read_config(tmp_path)["enabled"] is True
    window.enabled.setChecked(False)
    assert ns.read_config(tmp_path)["enabled"] is False
    window.close()
