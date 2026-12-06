import datetime as dt
import json
import sys

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog

from claude_usage_manager import network_diagnostics as nd
from claude_usage_manager import network_service as ns
from claude_usage_manager.network_dialog import NetworkDialog
from claude_usage_manager.network_pulse import Pulse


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


def test_network_event_filter_export_and_passive_interval(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    window = NetworkDialog(tmp_path)
    monkeypatch.setattr(window, "refresh", lambda: None)
    window.interval.setValue(42)
    window.interval.editingFinished.emit()
    assert ns.read_config(tmp_path) == {"enabled": False, "interval_seconds": 42}
    now = dt.datetime.now(dt.timezone.utc)
    ns.store_retained(tmp_path, nd.collect(lambda: {}, lambda _: []), now=now)
    observed = (now - dt.timedelta(minutes=1)).isoformat(timespec="milliseconds")
    ns.retain_incidents(tmp_path, {"incidents": [
        {"observed_at": observed, "agent": key, "category": category,
         "source": "fixture", "severity": "warning"}
        for key, category in (("codex", "timeout"), ("claude", "http_429"))
    ]})
    window.focus_pulse(Pulse("yellow", "repeated", 3, "codex", "timeout"), until=now)
    query, overview, filtered = window._load_history(window._query())
    assert query == (1440, 15, "codex", "timeout", now, 24, False)
    window.render_history(overview, filtered)
    assert window.recent.rowCount() == 2 and window.events.rowCount() == 1
    window.events.selectRow(0)
    assert "соседнего замера" in window.event_detail.text()
    dest = tmp_path / "report.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args: (str(dest), "JSON"))
    window.export_button.click()
    report = json.loads(dest.read_text(encoding="utf-8"))
    assert "filtered_events" in report and len(report["filtered_events"]) == 1
    assert str(tmp_path) not in dest.read_text(encoding="utf-8")
    window.close()


def test_system_pulse_opens_system_tab_and_source_gap_opens_sources(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    window = NetworkDialog(tmp_path)
    monkeypatch.setattr(window, "refresh", lambda: None)
    system = Pulse("red", "interface_rx", origin="system", details={"source": "synthetic"})
    window.focus_pulse(system)
    assert window.tabs.currentWidget() is window.system_page
    window.system_page.render({"scope": {"mode": "internet"},
                               "interfaces": [{"id": "synthetic", "kind": "physical", "status": 1}]}, enabled=True)
    assert window.system_page.interface.currentData() == "synthetic"
    window.focus_pulse(Pulse("gray", "system_coverage", origin="sources"))
    assert window.tabs.tabText(window.tabs.currentIndex()) == "Источники"
    window.close()
