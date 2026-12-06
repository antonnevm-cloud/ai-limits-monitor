import os
import pathlib

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from claude_usage_manager.database import Database
from claude_usage_manager.network_pulse import Pulse
import claude_usage_manager.unified_monitor as unified_monitor


def qapp():
    return QApplication.instance() or QApplication([])


def stop_window(window):
    window.timer.stop()
    window._quit = True
    if hasattr(window, "tray"):
        window.tray.hide()
    window.close()


def test_manual_refresh_requests_backend_and_display_poll_is_fast(tmp_path, monkeypatch):
    app = qapp()
    db = Database(tmp_path / "ui.sqlite")
    calls = []
    monkeypatch.setattr(unified_monitor, "request_backend_refresh", lambda: calls.append("request"))
    monkeypatch.setattr(unified_monitor, "read_monitor_data", lambda _db: calls.append("read") or (None, True))
    worker = unified_monitor.BackendRefreshWorker(db, request_update=True)
    worker.run()
    assert calls == ["request", "read"]
    window = unified_monitor.UnifiedMonitorWindow(db, auto_refresh=False)
    assert window.timer.interval() == unified_monitor.DISPLAY_REFRESH_MS
    stop_window(window)
    app.processEvents()
    db.close()


def test_unified_monitor_reuses_one_analytics_window(tmp_path, monkeypatch):
    app = qapp()
    db = Database(tmp_path / "ui.sqlite")
    calls = {"created": 0, "opened": 0, "reloaded": 0, "closed": 0}

    class FakeAnalytics(QWidget):
        def __init__(self, incoming_db):
            super().__init__()
            assert incoming_db is db
            self.visible = False
            calls["created"] += 1

        def open_and_refresh(self):
            self.visible = True
            calls["opened"] += 1

        def isVisible(self):
            return self.visible

        def reload_cached_quotas(self):
            calls["reloaded"] += 1

        def close(self):
            self.visible = False
            calls["closed"] += 1

    monkeypatch.setattr(unified_monitor, "IntegratedAnalyticsWindow", FakeAnalytics)
    window = unified_monitor.UnifiedMonitorWindow(db, auto_refresh=False)
    window.timer.stop()
    window.show()
    app.processEvents()

    QTest.mouseClick(window.analytics_button, Qt.MouseButton.LeftButton)
    first = window._analytics_window
    QTest.keyClick(window.analytics_button, Qt.Key.Key_Space)
    assert window._analytics_window is first
    assert calls["created"] == 1
    assert calls["opened"] == 2

    window._done(window.data)
    assert calls["reloaded"] == 1

    first.close()
    window._done(window.data)
    assert calls["reloaded"] == 1

    window.open_detail()
    assert window._analytics_window is first
    assert calls["opened"] == 3
    window._done(window.data)
    assert calls["reloaded"] == 2

    window.quit_monitor()
    app.processEvents()
    assert calls["closed"] == 2
    db.close()


def test_tray_has_separate_limits_and_usage_actions(tmp_path):
    app = qapp()
    db = Database(tmp_path / "ui.sqlite")
    window = unified_monitor.UnifiedMonitorWindow(db, auto_refresh=False)
    window.timer.stop()
    assert window.menu_button.menu() is window.tray.contextMenu()
    texts = [action.text() for action in window.menu_button.menu().actions()]
    assert texts.count("Настроить вид") == 1
    assert "Подробно по лимитам" in texts
    assert "Детальная аналитика" in texts
    assert texts.index("Подробно по лимитам") < texts.index("Детальная аналитика")
    if os.name == "nt":
        assert texts.index("Детальная аналитика") < texts.index("Сеть") < texts.index("Выход")
    stop_window(window)
    app.processEvents()
    db.close()


def test_network_notification_is_debounced_and_opens_relevant_period(tmp_path, monkeypatch):
    app = qapp()
    db = Database(tmp_path / "ui.sqlite")
    window = unified_monitor.UnifiedMonitorWindow(db, auto_refresh=False)
    alerts = []
    opened = []
    monkeypatch.setattr(unified_monitor.QSystemTrayIcon, "supportsMessages", lambda: True)
    monkeypatch.setattr(window.tray, "isVisible", lambda: True)
    monkeypatch.setattr(window.tray, "showMessage", lambda *args: alerts.append(args))
    monkeypatch.setattr(window, "open_network", lambda **kwargs: opened.append(kwargs))
    warning = Pulse("red", "concentration", 6, "codex", "timeout")
    try:
        window._notify_pulse(warning)
        window._notify_pulse(warning)
        assert len(alerts) == 1 and not opened
        window._open_notice()
        assert opened[0]["pulse"] == warning and opened[0]["until"] is not None
        window.set_network_notifications(False)
        db.set_setting(unified_monitor.PULSE_LAST_NOTICE_SETTING, "")
        window._notify_pulse(warning)
        assert len(alerts) == 1
    finally:
        stop_window(window)
        db.close()


def test_help_from_shared_menu_and_keyboard_reuses_one_window(tmp_path):
    app = qapp()
    db = Database(tmp_path / "ui.sqlite")
    window = unified_monitor.UnifiedMonitorWindow(db, auto_refresh=False)
    try:
        window.show()
        menu = window.menu_button.menu()
        assert menu is window.tray.contextMenu()
        action, = [item for item in menu.actions() if item.text() == "Справка"]
        assert action.shortcut().toString() == "F1"
        action.trigger()
        dialog = window._help_dialog
        assert dialog.isVisible() and not dialog.isModal()
        dialog.close()
        window.activateWindow()
        app.processEvents()
        QTest.keyClick(window, Qt.Key.Key_F1)
        app.processEvents()
        assert window._help_dialog is dialog and dialog.isVisible()
    finally:
        stop_window(window)
        db.close()


def test_widget_shows_author_and_opens_github_only_on_activation(tmp_path, monkeypatch):
    app = qapp()
    db = Database(tmp_path / "ui.sqlite")
    db.set_setting("monitor_width", "316")
    db.set_setting("monitor_thread_view", '{"font": "2"}')
    websites = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: websites.append(url.toString()))
    window = unified_monitor.UnifiedMonitorWindow(db, auto_refresh=False)
    try:
        window.show()
        app.processEvents()
        author = window.findChild(QLabel, "WidgetAuthor")
        link = window.findChild(QPushButton, "WidgetAuthorLink")
        assert author.isVisible() and author.text() == "by onetone"
        assert link.isVisible() and link.text() == "GitHub"
        assert window.width() == 316
        QTest.mouseClick(author, Qt.MouseButton.LeftButton)
        assert websites == []
        QTest.mouseClick(link, Qt.MouseButton.LeftButton)
        link.setFocus()
        QTest.keyClick(link, Qt.Key.Key_Return)
        assert websites == ["https://github.com/antonnevm-cloud/ai-limits-monitor"] * 2
    finally:
        stop_window(window)
        db.close()


def test_unified_monitor_reuses_one_limits_window(tmp_path, monkeypatch):
    app = qapp()
    db = Database(tmp_path / "ui.sqlite")
    calls = {"created": 0, "stopped": 0, "rendered": 0, "closed": 0}

    class FakeTimer:
        def stop(self):
            calls["stopped"] += 1

    class FakeLimits(QWidget):
        def __init__(self, incoming_db, *, auto_refresh=True, refresh_handler=None):
            super().__init__()
            assert incoming_db is db
            assert auto_refresh is False
            assert refresh_handler is not None
            calls["created"] += 1
            self.timer = FakeTimer()
            self.states = {}
            self.rows = {}
            self.topmost = False
            self.scroll = None

        def setStyleSheet(self, _style):
            pass

        def _render(self):
            calls["rendered"] += 1

        def close(self):
            super().close()
            calls["closed"] += 1

    monkeypatch.setattr(unified_monitor, "DetailedLimitsWindow", FakeLimits)
    monkeypatch.setattr(unified_monitor, "apply_windows_dark_frame", lambda _window: None)
    window = unified_monitor.UnifiedMonitorWindow(db, auto_refresh=False)
    window.timer.stop()

    window.open_limits_detail()
    first = window._limits_window
    assert first.states is window.states
    window.open_limits_detail()
    assert window._limits_window is first
    assert calls["created"] == 1
    assert calls["stopped"] == 1
    assert window._dashboard.stack.currentWidget() is first
    assert calls["rendered"] >= 2

    window.quit_monitor()
    app.processEvents()
    assert calls["closed"] == 1
    db.close()


def test_unchanged_limits_do_not_rebuild_details_on_each_poll(tmp_path):
    app = qapp()
    db = Database(tmp_path / "ui.sqlite")
    window = unified_monitor.UnifiedMonitorWindow(db, auto_refresh=False)
    window.timer.stop()
    class Details:
        states = None
        rows = None
        calls = 0
        def _render(self): self.calls += 1
        def close(self): pass
    details = Details()
    window._limits_window = details
    window._reload_limits_window()
    window._reload_limits_window()
    window._done(window.data)
    assert details.calls == 1
    window.quit_monitor(); app.processEvents(); db.close()


def test_quit_waits_for_usage_and_forecast_across_multiple_polls(tmp_path, monkeypatch):
    app = qapp()
    db = Database(tmp_path / "ui.sqlite")
    window = unified_monitor.UnifiedMonitorWindow(db, auto_refresh=False)
    callbacks = []
    exits = []

    class Timer:
        @staticmethod
        def singleShot(delay, callback):
            assert delay == 50
            callbacks.append(callback)

    monkeypatch.setattr(unified_monitor, "QTimer", Timer)
    monkeypatch.setattr(app, "quit", lambda: exits.append(True))
    window._usage_worker = object()
    window._forecast_workers["claude"] = object()
    try:
        window._finish_quit()
        callbacks.pop(0)()
        window._usage_worker = None
        callbacks.pop(0)()
        assert not exits
        window._forecast_workers.clear()
        callbacks.pop(0)()
        assert exits == [True] and not callbacks
    finally:
        stop_window(window)
        db.close()


def test_monitor_entry_point_uses_unified_process():
    source = pathlib.Path("monitor.py").read_text(encoding="utf-8")
    assert "claude_usage_manager.unified_monitor import main" in source


def test_detailed_style_is_scoped_to_details_window():
    source = pathlib.Path("claude_usage_manager/unified_monitor.py").read_text(encoding="utf-8")
    assert "self._limits_window.setStyleSheet(DETAILED_STYLE)" in source
    assert "app.setStyleSheet(build_stylesheet() + STYLE + DETAILED_STYLE)" not in source
    assert "app.setStyleSheet(build_stylesheet() + STYLE)" in source


def test_detailed_limits_window_has_clean_cyrillic():
    source = pathlib.Path("claude_usage_manager/quota_monitor_detailed.py").read_text(encoding="utf-8")
    assert "class MonitorWindow" in source
    for expected in (
        "Обновить",
        "Настройки",
        "Агент / модель",
        "Короткий / день",
        "Долгий / неделя",
        "сброс не указан",
    ):
        assert expected in source
    assert "�" not in source
    assert not any(0x2500 <= ord(char) <= 0x259F for char in source)


def test_legacy_runtime_surface_is_removed():
    for obsolete in (
        # Установка только штатным установщиком: прежние запускалки требовали несуществующую .venv.
        "install.ps1",
        "Run AI Limits Monitor.cmd",
        "Run AI Limits Monitor Debug.cmd",
        "app.py",
        "monitor_detail.py",
        "legacy_reference.py",
        "DESIGN_REVIEW.md",
        "BUILD_REPORT.md",
        "claude_usage_manager/gui.py",
        "claude_usage_manager/tray.py",
    ):
        assert not pathlib.Path(obsolete).exists()
    requirements = pathlib.Path("requirements.txt").read_text(encoding="utf-8").casefold()
    assert "pystray" not in requirements
    windows_ui = pathlib.Path("claude_usage_manager/windows_ui.py").read_text(encoding="utf-8").casefold()
    assert "tkinter" not in windows_ui

def test_codex_native_app_server_is_live_in_unified_widget(tmp_path, monkeypatch):
    import io
    import json
    from claude_usage_manager import backend_client
    from claude_usage_manager.models import QuotaSnapshot, QuotaWindow

    db = Database(tmp_path / "usage.db")
    snapshot = QuotaSnapshot(
        provider="codex", source="codex-app-server:account/rateLimits/read",
        main_window_id="primary",
        windows=[QuotaWindow("primary", "Weekly", 3.0, window_minutes=10080, role="primary")],
    )
    assert db.record_quota(snapshot)
    response = {"schema_version": 1, "providers": {
        "codex": {"source_state": "live", "source": snapshot.source},
    }}
    monkeypatch.setattr(
        backend_client, "_open",
        lambda *_args, **_kwargs: io.BytesIO(json.dumps(response).encode("utf-8")),
    )
    result, connected = backend_client.read_monitor_data(db)
    assert connected
    assert result.states["codex"].live
    assert result.states["codex"].snapshot.source == snapshot.source
    assert result.states["codex"].snapshot.weekly == 3.0
    db.close()
