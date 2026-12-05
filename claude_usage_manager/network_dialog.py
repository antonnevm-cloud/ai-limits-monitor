"""Read-only network history and an explicit opt-in switch."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QSignalBlocker, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel,
                               QPlainTextEdit, QPushButton, QTabWidget, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget, QHeaderView)

from .network_diagnostics import AGENTS
from .network_local import diagnostic_snapshot
from .network_service import history, read_config, write_config

AGENT_NAMES = dict(zip(AGENTS, ("Claude", "Codex", "Grok", "Antigravity")))
STATUS = {
    "disabled": "Выключен", "waiting": "Ожидает первого замера",
    "collecting": "Есть свежий замер", "stale": "Данные устарели",
    "read_error": "Ошибка чтения", "ok": "Полный снимок", "partial": "Частично",
    "available": "Доступен", "unavailable": "Недоступен", "not_configured": "Не подключен",
    "unsupported_format": "Формат не поддержан", "unsupported_schema": "Схема не поддержана",
    "clock_mismatch": "Расхождение времени",
}
CATEGORIES = {
    "dns": "DNS", "timeout": "Таймаут", "connection_reset": "Сброс соединения",
    "connection_refused": "Отказ в соединении", "tls": "TLS",
    "disconnected": "Разрыв соединения", "reconnect": "Переподключение",
}


def _value(value):
    return "нет данных" if value is None else str(value)


def _local_time(value):
    if not value:
        return "нет данных"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%d.%m %H:%M:%S")
    except (ValueError, TypeError):
        return "нет данных"


def _established(family):
    return family["states"].get("established", 0) if family is not None else None


def _fill(table, rows):
    table.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            table.setItem(r, c, QTableWidgetItem(_value(value)))


def _table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    table.setAlternatingRowColors(True)
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.verticalHeader().setVisible(False)
    return table


class _Signals(QObject):
    finished = Signal(object)


class _Task(QRunnable):
    def __init__(self, func):
        super().__init__()
        self.func = func
        self.signals = _Signals()

    @Slot()
    def run(self):
        try:
            result = (True, self.func())
        except Exception as exc:
            result = (False, type(exc).__name__)
        self.signals.finished.emit(result)



class _Trend(QWidget):
    """Hourly mean established IPv4 counts; missing hours remain gaps."""
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(160)
        self.rows = []

    def set_rows(self, rows):
        self.rows = [r for r in rows if r["family"] == "ipv4"]
        self.update()

    def paintEvent(self, event):
        from PySide6.QtCore import QPointF, QRectF, Qt
        from PySide6.QtGui import QColor, QPainter, QPen
        from .qt_theme import COLORS
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(COLORS["panel"]))
        known = [r for r in self.rows if r["known"]]
        if not known:
            painter.setPen(QColor(COLORS["muted"]))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Нет почасовых данных")
            return
        times = sorted({datetime.fromisoformat(r["hour"]).timestamp() for r in self.rows})
        first, last = times[0], times[-1]
        span = max(3600, last-first)
        peak = max(1, max(r["established_sum"]/r["known"] for r in known))
        area = QRectF(42, 12, max(1,self.width()-60), max(1,self.height()-55))
        painter.setPen(QPen(QColor(COLORS["border"]), 1))
        painter.drawLine(area.bottomLeft(), area.bottomRight())
        painter.setPen(QColor(COLORS["muted"]))
        painter.drawText(QPointF(4, area.top()+11), f"{peak:.0f}")
        painter.drawText(QPointF(4, area.bottom()), "0")
        colors = ("#D6A675", "#79B8D1", "#A8BE86", "#C7A2D5")
        for index, agent in enumerate(AGENTS):
            painter.setPen(QPen(QColor(colors[index]), 2))
            painter.drawText(QPointF(42+index*max(80, (self.width()-42)/4), self.height()-8), AGENT_NAMES[agent])
            previous = None
            for row in sorted((r for r in known if r["agent"] == agent), key=lambda r:r["hour"]):
                ts = datetime.fromisoformat(row["hour"]).timestamp()
                point = QPointF(area.left()+area.width()*(ts-first)/span,
                                area.bottom()-area.height()*(row["established_sum"]/row["known"])/peak)
                if previous is not None and ts-previous[0] <= 3601:
                    painter.drawLine(previous[1], point)
                painter.drawEllipse(point, 2, 2)
                previous = (ts, point)
        painter.setPen(QColor(COLORS["muted"]))
        ticks = [(first, area.left())]
        if last > first:
            ticks.append((last, max(area.left(), area.right()-100)))
        for ts, x in ticks:
            painter.drawText(QPointF(x, area.bottom()+17), datetime.fromtimestamp(ts).strftime("%d.%m %H:%M"))


class NetworkDialog(QDialog):
    def __init__(self, folder: Path, parent=None, *, history_fn=history, diagnostic_fn=diagnostic_snapshot):
        super().__init__(parent)
        self.folder = folder
        self.history_fn = history_fn
        self.diagnostic_fn = diagnostic_fn
        self._worker = None
        self._diagnostic_worker = None
        self.setWindowTitle("Сеть - AI Limits Monitor")
        self.resize(930, 650)
        root = QVBoxLayout(self)
        header = QHBoxLayout()
        self.enabled = QCheckBox("Включить пассивный сбор")
        self.enabled.setChecked(read_config(folder)["enabled"])
        self.enabled.toggled.connect(self._toggle)
        self.period = QComboBox()
        for label, hours in (("1 час", 1), ("24 часа", 24), ("7 дней", 168)):
            self.period.addItem(label, hours)
        self.period.setCurrentIndex(1)
        self.period.currentIndexChanged.connect(self.refresh)
        self.refresh_button = QPushButton("Обновить")
        self.refresh_button.clicked.connect(self.refresh)
        header.addWidget(self.enabled)
        header.addStretch()
        header.addWidget(QLabel("Период"))
        header.addWidget(self.period)
        header.addWidget(self.refresh_button)
        root.addLayout(header)
        self.status = QLabel("Пассивное наблюдение. Без запросов к провайдерам.")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        tabs = QTabWidget()
        root.addWidget(tabs, 1)
        overview = QWidget()
        layout = QVBoxLayout(overview)
        layout.addWidget(QLabel("Последний снимок TCP-соединений"))
        self.agents = _table(("Агент", "Процессы", "IPv4 установлено", "IPv6 установлено", "IPv4 loopback"))
        layout.addWidget(self.agents)
        layout.addWidget(QLabel("Покрытие источников диагностических журналов"))
        self.coverage = _table(("Источник", "Состояние", "Последняя запись", "Совпадения"))
        layout.addWidget(self.coverage)
        tabs.addTab(overview, "Обзор")
        hourly = QWidget()
        layout = QVBoxLayout(hourly)
        layout.addWidget(QLabel("Почасовые наблюдения. Среднее только по известным снимкам."))
        layout.addWidget(QLabel("IPv4: среднее число установленных соединений по часам"))
        self.trend = _Trend()
        layout.addWidget(self.trend)
        self.hourly = _table(("Час", "Агент", "Протокол", "Замеры", "Известно", "Среднее", "Мин.", "Макс."))
        layout.addWidget(self.hourly)
        tabs.addTab(hourly, "История")
        incidents = QWidget()
        layout = QVBoxLayout(incidents)
        line = QHBoxLayout()
        line.addWidget(QLabel("Агент"))
        self.agent_filter = QComboBox()
        self.agent_filter.addItem("Все", "")
        for key, name in AGENT_NAMES.items():
            self.agent_filter.addItem(name, key)
        self.agent_filter.currentIndexChanged.connect(self._render_incidents)
        line.addWidget(self.agent_filter)
        line.addStretch()
        layout.addLayout(line)
        layout.addWidget(QLabel("Сигналы журналов, а не число отказов. Совпадение по времени не доказывает причину."))
        self.events = _table(("Время", "Агент", "Событие", "Количество", "TCP до / после"))
        layout.addWidget(self.events)
        tabs.addTab(incidents, "События")
        self._events = []
        diagnostics = QWidget()
        layout = QVBoxLayout(diagnostics)
        self.diag_button = QPushButton("Локальный диагностический снимок")
        self.diag_button.clicked.connect(self._diagnose)
        layout.addWidget(self.diag_button)
        self.diag_text = QPlainTextEdit()
        self.diag_text.setReadOnly(True)
        self.diag_text.setPlaceholderText("По запросу: количество маршрутов, DNS-серверов, признаки прокси и текущие TCP-соединения. Без внешних запросов.")
        layout.addWidget(self.diag_text)
        tabs.addTab(diagnostics, "Диагностика")
        self.timer = QTimer(self)
        self.timer.setInterval(10000)
        self.timer.timeout.connect(self.refresh)

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()
        self.refresh()

    def closeEvent(self, event):
        self.timer.stop()
        super().closeEvent(event)

    def has_active_workers(self):
        return self._worker is not None or self._diagnostic_worker is not None

    @Slot(bool)
    def _toggle(self, enabled):
        try:
            write_config(self.folder, enabled)
            self.status.setText("Настройка сохранена. Сборщик применит ее в своем рабочем цикле.")
        except (OSError, ValueError):
            with QSignalBlocker(self.enabled):
                self.enabled.setChecked(read_config(self.folder)["enabled"])
            self.status.setText("Не удалось сохранить настройку.")
        self.refresh()

    @Slot()
    def refresh(self):
        if self._worker is not None:
            return
        hours = self.period.currentData()
        self._worker = _Task(lambda: (hours, self.history_fn(self.folder, hours=hours)))
        self._worker.signals.finished.connect(self._loaded)
        QThreadPool.globalInstance().start(self._worker)

    @Slot(object)
    def _loaded(self, result):
        self._worker = None
        ok, value = result
        if not ok:
            self.status.setText("История недоступна: " + value)
            return
        hours, data = value
        if hours != self.period.currentData():
            if self.isVisible():
                self.refresh()
            return
        self.render_history(data)

    def render_history(self, data):
        with QSignalBlocker(self.enabled):
            self.enabled.setChecked(data["enabled"])
        latest = data.get("latest") or {}
        self.status.setText(
            f'{STATUS.get(data["status"], data["status"])} | '
            f'Замеры за период: {data["samples"]} | Последний: {_local_time(latest.get("observed_at"))}. '
            "Соединение не означает доступность сервиса."
        )
        rows = []
        for name in AGENTS:
            agent = latest.get("agents", {}).get(name, {})
            v4, v6 = agent.get("ipv4"), agent.get("ipv6")
            rows.append((AGENT_NAMES[name], agent.get("processes"), _established(v4),
                         _established(v6), v4["remote_scope"]["loopback"] if v4 is not None else None))
        _fill(self.agents, rows)
        scan = data.get("incident_scan") or {}
        _fill(self.coverage, [
            (c["source"], STATUS.get(c["status"], c["status"]), _local_time(c.get("last")), c.get("matched"))
            for c in scan.get("coverage", [])
        ])
        self.trend.set_rows(data["hourly"])
        _fill(self.hourly, [
            (_local_time(r["hour"]), AGENT_NAMES.get(r["agent"], r["agent"]), r["family"],
             r["samples"], r["known"], round(r["established_sum"]/r["known"], 1) if r["known"] else None,
             r["established_min"], r["established_max"])
            for r in reversed(data["hourly"])
        ])
        self._events = data["incidents"]
        self._render_incidents()

    @Slot()
    def _render_incidents(self):
        agent = self.agent_filter.currentData()
        rows = []
        for item in self._events:
            if agent and item["agent"] != agent:
                continue
            obs = item.get("network_observations", {})
            parts = []
            for name in ("before", "after"):
                if name in obs:
                    parts.append(_value(obs[name]["ipv4_established"]))
                else:
                    parts.append("нет данных")
            rows.append((_local_time(item["observed_at"]), AGENT_NAMES.get(item["agent"], item["agent"]),
                         CATEGORIES.get(item["category"], item["category"]), item["occurrences"], " / ".join(parts)))
        _fill(self.events, rows)

    @Slot()
    def _diagnose(self):
        if self._diagnostic_worker is not None:
            return
        self.diag_button.setEnabled(False)
        self._diagnostic_worker = _Task(self.diagnostic_fn)
        self._diagnostic_worker.signals.finished.connect(self._diagnosed)
        QThreadPool.globalInstance().start(self._diagnostic_worker)

    @Slot(object)
    def _diagnosed(self, result):
        self._diagnostic_worker = None
        self.diag_button.setEnabled(True)
        ok, value = result
        self.diag_text.setPlainText(json.dumps(value, ensure_ascii=False, indent=2) if ok
                                    else "Диагностика недоступна: " + value)
