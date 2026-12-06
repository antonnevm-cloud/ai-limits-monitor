"""Существующий мини-виджет с отдельным фоновым сервисом квот."""
from __future__ import annotations

import ctypes
from datetime import datetime, timedelta, timezone
import logging
import sys
import traceback

from PySide6.QtCore import QRunnable, Qt, QTimer, Slot
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QPushButton,
                               QSizePolicy, QSystemTrayIcon)

from .database import Database
from .backend import BackendService
from .integrated_analytics import IntegratedAnalyticsWindow
from .backend_client import existing_backend_available, read_monitor_data, request_backend_refresh
from .dashboard import Dashboard
from .network_dialog import AGENT_NAMES, NetworkDialog, _Task, pulse_caption, pulse_tooltip
from .network_pulse import Pulse, timestamp
from .network_service import read_pulse
from .qt_gui import apply_windows_dark_frame
from .quota_monitor import MONITOR_NAME, MONITOR_VERSION, STYLE, MonitorWindow, WorkerSignals, _mutex
from .quota_monitor_detailed import MonitorWindow as DetailedLimitsWindow
from .quota_monitor_detailed import STYLE as DETAILED_STYLE
from .quota_monitor_model import MonitorData, build_compact_rows, build_rows
from .qt_theme import build_stylesheet
from .utils import data_dir, database_path, get_logger, now_local, setup_logging
from .windows_ui import enable_per_monitor_dpi_awareness
from .widget_ipc import bring_to_front, open_show_event, request_show, show_requested
from .toggle_switch import ToggleSwitch

DISPLAY_REFRESH_MS = 5000
PULSE_REFRESH_MS = 15000
PULSE_VISIBLE_SETTING = "monitor_network_pulse_visible"
PULSE_NOTIFICATIONS_SETTING = "monitor_network_notifications"
PULSE_LAST_NOTICE_SETTING = "monitor_network_last_notice"
PULSE_COLORS = {"green": "#72cc8c", "yellow": "#edbf66", "red": "#f57980", "gray": "#a8b1c0"}


class PulseButton(QPushButton):
    def __init__(self):
        super().__init__()
        self.setObjectName("WidgetCommand")
        self.setFlat(True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setStyleSheet("text-align: left; padding: 1px 5px;")
        self._caption = ""
        self._short_caption = ""

    def set_pulse(self, pulse):
        prefix = "Сеть" if pulse.agent or pulse.origin == "agents" and pulse.events else "Интернет"
        self._caption = f"{prefix} · {pulse_caption(pulse)}"
        self._short_caption = self._caption
        if pulse.events:
            agent = AGENT_NAMES.get(pulse.agent, pulse.agent)
            details = f"{pulse.events} за {pulse.minutes} мин"
            self._short_caption = f"Сеть · {agent}: {details}" if agent else f"Сеть · {details}"
        if pulse.origin == "system":
            short = {"retransmissions": "Рост повторов TCP", "interface_rx": "Ошибки интерфейса",
                     "interface_tx": "Ошибки интерфейса", "connection_resets": "Повышены сбросы",
                     "connection_failures": "Ошибки соединения"}
            self._short_caption = "Интернет · " + short.get(pulse.reason, "Ухудшение соединения")
        elif pulse.level == "green":
            self._short_caption = "Интернет · Без проблем"
        elif pulse.level == "gray" and prefix == "Интернет":
            self._short_caption = "Интернет · Мало данных"
        detail = pulse_tooltip(pulse)
        self.setToolTip(detail)
        self.setAccessibleName(detail.split("\n", 1)[0])
        pixmap = QPixmap(12, 12)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(PULSE_COLORS[pulse.level]))
        painter.drawEllipse(2, 2, 8, 8)
        painter.end()
        self.setIcon(QIcon(pixmap))
        self._update_text()

    def _update_text(self):
        metrics = self.fontMetrics()
        width = max(0, self.width() - 34)
        caption = self._caption if metrics.horizontalAdvance(self._caption) <= width else self._short_caption
        self.setText(metrics.elidedText(caption, Qt.TextElideMode.ElideRight, width))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_text()


class BackendRefreshWorker(QRunnable):
    def __init__(self, db, request_update=False, collector=None):
        super().__init__()
        self.db = db
        self.request_update = request_update
        self.collector = collector
        self.signals = WorkerSignals()

    @Slot()
    def run(self):
        try:
            if self.collector is not None:
                if self.request_update:
                    self.collector.request_refresh()
                states = self.collector.states()
                compact, selected = build_compact_rows(self.db, states)
                self.signals.finished.emit(MonitorData(states, build_rows(states), compact, selected))
                return
            if self.request_update:
                request_backend_refresh()
            self.signals.finished.emit(read_monitor_data(self.db))
        except Exception:
            self.signals.failed.emit(traceback.format_exc())


class UnifiedMonitorWindow(MonitorWindow):
    """Compact limits window that owns detailed limits and AI Usage windows."""

    def __init__(self, db: Database, *, auto_refresh: bool = True, collector=None) -> None:
        self.collector = collector
        self._polling = auto_refresh
        self._analytics_window: IntegratedAnalyticsWindow | None = None
        self._limits_window: DetailedLimitsWindow | None = None
        self._network_window = None
        self._dashboard = None
        self._pulse = Pulse("gray", "waiting")
        self._pulse_worker = None
        self._notice_pulse = None
        self._limits_render_key = None
        self._shutdown_poll_scheduled = False
        self._refresh_requested = False
        super().__init__(db, auto_refresh=False, cache_scan=auto_refresh)
        self.timer.setInterval(DISPLAY_REFRESH_MS)
        self.pulse_timer = QTimer(self)
        self.pulse_timer.timeout.connect(self._refresh_pulse)
        if auto_refresh and sys.platform == "win32":
            self.pulse_timer.start(PULSE_REFRESH_MS)
            QTimer.singleShot(100, self._refresh_pulse)
        if auto_refresh:
            QTimer.singleShot(250, self.refresh)
            QTimer.singleShot(5000, self.refresh)

    def _build(self):
        super()._build()
        if sys.platform != "win32":
            return
        self.pulse_button = PulseButton()
        self.pulse_button.set_pulse(self._pulse)
        self.pulse_button.clicked.connect(self._open_pulse)
        self.pulse_button.setVisible(self.db.get_setting(PULSE_VISIBLE_SETTING, "1") != "0")
        layout = self.centralWidget().layout()
        layout.insertWidget(layout.indexOf(self.footer), self.pulse_button)
        body = self.drawer.findChild(QFrame, "ThreadDrawer").layout()
        row = QHBoxLayout()
        label = QLabel("Показывать пульс сети")
        label.setObjectName("DrawerLabel")
        pulse_switch = ToggleSwitch(not self.pulse_button.isHidden())
        pulse_switch.setAccessibleName(label.text())
        pulse_switch.toggled.connect(self._set_pulse_visible)
        row.addWidget(label, 1)
        row.addWidget(pulse_switch)
        body.insertLayout(body.count() - 1, row)

    def _set_pulse_visible(self, visible):
        self.db.set_setting(PULSE_VISIBLE_SETTING, "1" if visible else "0")
        self.pulse_button.setVisible(visible)
        self._fit_after_change()

    def network_notifications_enabled(self):
        return self.db.get_setting(PULSE_NOTIFICATIONS_SETTING, "1") == "1"

    def set_network_notifications(self, enabled):
        self.db.set_setting(PULSE_NOTIFICATIONS_SETTING, "1" if enabled else "0")

    def _refresh_pulse(self):
        if self._quit or self._pulse_worker is not None:
            return
        if self.pulse_button.isHidden() and not self.network_notifications_enabled() and (
            self._dashboard is None or not self._dashboard.isVisible()
        ):
            return
        self._pulse_worker = _Task(lambda: read_pulse(data_dir()))
        self._pulse_worker.signals.finished.connect(self._pulse_loaded)
        self.pool.start(self._pulse_worker)

    @Slot(object)
    def _pulse_loaded(self, result):
        self._pulse_worker = None
        ok, value = result
        self._accept_pulse(value if ok else Pulse("gray", "read_error"))

    @Slot(object)
    def _accept_pulse(self, pulse):
        if self._quit:
            return
        previous = self._pulse
        previous_time = timestamp(previous.evaluated_at)
        next_time = timestamp(pulse.evaluated_at)
        if previous_time and next_time and previous_time > next_time:
            return
        self._pulse = pulse
        if previous != pulse:
            if hasattr(self, "pulse_button"):
                self.pulse_button.set_pulse(pulse)
            if self._dashboard is not None:
                self._dashboard.update_overview(self.states, pulse)
            if self._network_window is not None:
                self._network_window.render_state(pulse)
        if previous.level != "red" and pulse.level == "red":
            self._notify_pulse(pulse)

    def _notify_pulse(self, pulse):
        if not (self.network_notifications_enabled() and self.tray.isVisible()
                and QSystemTrayIcon.supportsMessages()):
            return
        now = datetime.now(timezone.utc)
        last = timestamp(self.db.get_setting(PULSE_LAST_NOTICE_SETTING))
        if last and timedelta() <= now - last < timedelta(minutes=30):
            return
        self.db.set_setting(PULSE_LAST_NOTICE_SETTING, now.isoformat())
        self._notice_pulse = (pulse, now)
        self.tray.showMessage("AI Limits Monitor · Сеть", pulse_caption(pulse),
                              QSystemTrayIcon.MessageIcon.Warning)

    def _open_notice(self):
        if self._notice_pulse is not None:
            pulse, until = self._notice_pulse
            self.open_network(pulse=pulse, until=until)
            self._notice_pulse = None

    def _open_pulse(self):
        pulse = self._pulse if self._pulse.events or self._pulse.origin in {"system", "sources"} else None
        self.open_network(pulse=pulse)

    def open_settings(self) -> None:
        super().open_settings()
        self.timer.setInterval(DISPLAY_REFRESH_MS)
        # Новый интервал опроса действует сразу, а не после текущего ожидания сборщика.
        self.refresh_now()

    def open_connections(self) -> None:
        super().open_connections()
        # Выбранные пути и отключение источников применяются внутри этого виджета.
        if self._polling and self.collector is None and not existing_backend_available():
            self.collector = BackendService(serve_http=False)
            self.collector.start()
            self.refresh_now()

    def refresh(self) -> None:
        if self.worker or self._quit:
            return
        if self._polling and self.collector is None and not existing_backend_available():
            # Отдельный сборщик остановлен: виджет возвращается к собственному сбору.
            self.collector = BackendService(serve_http=False)
            self.collector.start()
        worker =BackendRefreshWorker(self.db, request_update=self._refresh_requested, collector=self.collector)
        worker.generation = self._connection_generation
        self._refresh_requested = False
        worker.signals.finished.connect(self._done)
        worker.signals.failed.connect(self._failed)
        self.worker = worker
        self.pool.start(worker)

    def refresh_now(self) -> None:
        self._refresh_requested = True
        self.refresh()

    def _build_tray(self) -> None:
        super()._build_tray()
        menu = self.tray.contextMenu()
        if menu is None:
            return
        analytics_action = next(
            (action for action in menu.actions() if action.text() == "Детальная аналитика"),
            None,
        )
        overview_action = QAction("Обзор приложения", self)
        overview_action.triggered.connect(self.open_overview)
        limits_action = QAction("Подробно по лимитам", self)
        limits_action.triggered.connect(self.open_limits_detail)
        if analytics_action is not None:
            menu.insertAction(analytics_action, overview_action)
            menu.insertAction(analytics_action, limits_action)
        else:
            menu.addAction(overview_action)
            menu.addAction(limits_action)
        if sys.platform == 'win32':
            network_action = QAction('Сеть', self)
            network_action.triggered.connect(self.open_network)
            actions = menu.actions()
            next_action = actions[actions.index(analytics_action) + 1] if analytics_action else actions[-1]
            menu.insertAction(next_action, network_action)
            self.tray.messageClicked.connect(self._open_notice)

    def _main_window(self):
        if self._dashboard is None:
            self._dashboard = Dashboard(self, network_supported=sys.platform == "win32")
            apply_windows_dark_frame(self._dashboard)
        return self._dashboard

    def open_overview(self):
        dashboard = self._main_window()
        dashboard.update_overview(self.states, self._pulse)
        dashboard.display("overview")

    def open_dashboard_settings(self):
        self._main_window().display("settings")

    def open_network(self, *, pulse=None, until=None):
        dashboard = self._main_window()
        if self._network_window is None:
            self._network_window = NetworkDialog(data_dir())
            self._network_window.state_loaded.connect(self._accept_pulse)
            dashboard.add_page("network", self._network_window)
        self._network_window.render_state(self._pulse)
        dashboard.display("network")
        if pulse is not None:
            self._network_window.focus_pulse(pulse, until=until)

    def open_detail(self) -> None:
        """Open full usage analytics (threads, projects, tokens and models)."""
        try:
            dashboard = self._main_window()
            if self._analytics_window is None:
                self._analytics_window = IntegratedAnalyticsWindow(self.db)
                dashboard.add_page("analytics", self._analytics_window)
            dashboard.display("analytics")
            self._analytics_window.open_and_refresh()
        except Exception:
            get_logger().error(
                "Failed to open detailed analytics: %s",
                traceback.format_exc(),
            )
            self.footer.setText("ошибка открытия аналитики")

    def _reload_limits_window(self, *, force: bool = False) -> None:
        if self._limits_window is None:
            return
        rows = build_rows(self.states)
        # Время последнего замера и текущая дата входят в ключ: от них зависят "Обновлено" и "сброс завтра".
        latest = max((state.snapshot.updated_at for state in self.states.values()
                      if state.snapshot.updated_at is not None), default=None)
        key = (rows, latest, now_local().date(),
               tuple((provider, state.live, state.error, state.snapshot.fallback_source,
                      state.snapshot.login_method, state.snapshot.manual_resets)
                     for provider, state in sorted(self.states.items())))
        self._limits_window.states = self.states
        self._limits_window.rows = rows
        if not force and key == self._limits_render_key:
            return
        self._limits_render_key = key
        window = self._limits_window
        scroll = getattr(window, "scroll", None)
        position = scroll.verticalScrollBar().value() if scroll is not None else None
        if hasattr(window, "setUpdatesEnabled"): window.setUpdatesEnabled(False)
        try:
            window._render()
            if position is not None: scroll.verticalScrollBar().setValue(position)
        finally:
            if hasattr(window, "setUpdatesEnabled"): window.setUpdatesEnabled(True)

    def open_limits_detail(self) -> None:
        """Open provider/model quota details without starting another process."""
        try:
            dashboard = self._main_window()
            if self._limits_window is None:
                # "Обновить" в окне лимитов идет через сборщик виджета, а не отдельным опросом мимо него.
                self._limits_window = DetailedLimitsWindow(self.db, auto_refresh=False, refresh_handler=self.refresh_now)
                self._limits_window.timer.stop()
                self._limits_window.setStyleSheet(DETAILED_STYLE)
                dashboard.add_page("limits", self._limits_window)
            self._reload_limits_window(force=True)
            dashboard.display("limits")
        except Exception:
            get_logger().error(
                "Failed to open detailed limits: %s",
                traceback.format_exc(),
            )
            self.footer.setText("ошибка открытия подробных лимитов")

    def _done(self, data) -> None:
        if not self._quit and getattr(self.worker, "generation", self._connection_generation) != self._connection_generation:
            self.worker = None
            self.refresh_now()
            return
        connected = True
        if isinstance(data, tuple):
            data, connected = data
        super()._done(data)
        if self._quit:
            return
        if self._refresh_requested:
            self.refresh()
        if self._analytics_window is not None and self._analytics_window.isVisible():
            self._analytics_window.reload_cached_quotas()
        self._reload_limits_window()
        if self._dashboard is not None:
            self._dashboard.update_overview(self.states, self._pulse)
        if not connected:
            self.footer.setText("Нет связи · кэш")

    def _has_active_workers(self) -> bool:
        if (self.worker is not None or self._cache_worker is not None
                or self._usage_worker is not None or self._forecast_workers or self._pulse_worker is not None):
            return True
        if self._network_window is not None and self._network_window.has_active_workers():
            return True
        for window in (self._analytics_window, self._limits_window):
            if window is None:
                continue
            if getattr(window, "worker", None) is not None:
                return True
            if getattr(window, "_worker", None) is not None:
                return True
            if getattr(window, "_quota_worker", None) is not None:
                return True
            if getattr(window, "_quota_queue", None):
                return True
        return False

    def _finish_quit(self) -> None:
        if self._has_active_workers():
            if not self._shutdown_poll_scheduled:
                self._shutdown_poll_scheduled = True
                QTimer.singleShot(50, self._poll_shutdown)
            return
        self._shutdown_poll_scheduled = False
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _poll_shutdown(self):
        self._shutdown_poll_scheduled = False
        self._finish_quit()

    def quit_monitor(self) -> None:
        self.pulse_timer.stop()
        if self._dashboard is not None:
            self._dashboard.close()
        if self._network_window is not None:
            self._network_window.close()
        if self._limits_window is not None:
            self._limits_window.close()
        if self._analytics_window is not None:
            self._analytics_window.close()
        super().quit_monitor()


def _release(handle) -> None:
    if sys.platform == "win32" and handle not in (None, True):
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


def run_monitor(autostart: bool = False) -> int:
    setup_logging(logging.INFO)
    dpi_mode = enable_per_monitor_dpi_awareness()
    mutex = _mutex()
    if mutex is None:
        if not autostart:
            request_show()
        return 0

    first_launch = not database_path().exists()
    db = Database()
    db.migrate_profile_keys()
    app = QApplication.instance() or QApplication(sys.argv)
    font = app.font()
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    app.setFont(font)
    app.setApplicationName(MONITOR_NAME)
    app.setApplicationVersion(MONITOR_VERSION)
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")
    app.setStyleSheet(build_stylesheet() + STYLE)
    get_logger().info(
        "AI Limits Monitor unified mode, DPI awareness=%s, screen DPR=%.2f",
        dpi_mode,
        float(app.primaryScreen().devicePixelRatio() if app.primaryScreen() else 1.0),
    )
    collector = None if existing_backend_available() else BackendService(serve_http=False)
    window = UnifiedMonitorWindow(db, collector=collector)
    if collector is not None:
        collector.start()
    if autostart:
        # При входе в Windows пользователь уже работает в другой программе: окно не забирает клавиатуру.
        window.show_without_activation()
    else:
        bring_to_front(window)
    if sys.platform == "darwin":
        # Событий показа Windows здесь нет: щелчок по значку в Dock при спрятанных окнах возвращает виджет.
        def _reactivated(state) -> None:
            if (state == Qt.ApplicationState.ApplicationActive and not window._quit
                    and not any(widget.isVisible() for widget in app.topLevelWidgets())):
                window.show_normal()

        app.applicationStateChanged.connect(_reactivated)
    show_event = open_show_event()
    show_timer = QTimer(window)
    show_timer.setInterval(150)
    show_timer.timeout.connect(lambda: bring_to_front(window) if show_requested(show_event) else None)
    if show_event:
        show_timer.start()
    # Завершение сеанса Windows и закрытие программы установщиком через Restart Manager:
    # окно не должно отклонять выход, даже если открыты другие окна программы.
    app.commitDataRequest.connect(lambda _manager: window.prepare_for_session_end())
    if first_launch:
        QTimer.singleShot(0, window.open_connections)
    try:
        return app.exec()
    finally:
        show_timer.stop()
        # Повторный запуск во время остановки сборщика должен открыть новое окно, а не звать уходящее.
        if show_event:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(show_event))
        _release(mutex)
        if window.collector is not None:
            window.collector.stop()
        db.close()


def _show_fatal_error() -> None:
    from .utils import log_path

    message = ("AI Limits Monitor не удалось запустить.\n\n"
               f"Подробности записаны в журнал:\n{log_path()}")
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, message, "AI Limits Monitor", 0x10)
        return
    try:
        from PySide6.QtWidgets import QMessageBox

        if QApplication.instance() is not None:
            QMessageBox.critical(None, "AI Limits Monitor", message)
    except Exception:  # noqa: BLE001
        pass


def main(autostart: bool = False) -> int:
    try:
        return run_monitor(autostart=autostart)
    except Exception:
        get_logger().error(
            "AI Limits Monitor unified fatal: %s",
            traceback.format_exc(),
        )
        # Без окна с ошибкой программа без консоли исчезала молча.
        _show_fatal_error()
        return 1
