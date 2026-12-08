"""Read-only network history and an explicit opt-in switch."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QSignalBlocker, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame, QGridLayout,
                               QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QScrollArea,
                               QSizePolicy, QSpinBox, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget, QHeaderView)

from .network_diagnostics import AGENTS
from .network_active import report as active_report
from .network_active_view import ActivePanel, internet_text, result_label, services_text
from .network_local import diagnostic_snapshot
from .network_pulse import Pulse, TRANSPORT, timestamp
from .network_service import (HOURLY_DAYS, RAW_DAYS, history, local_interface_names,
                              read_antigravity_log, read_config, write_config)
from .network_system_view import REASONS, SCOPE_REASONS, SystemPage, health_text, interpretation, source_name
from .qt_theme import build_stylesheet
from .toggle_switch import ToggleSwitch
from . import claude_telemetry, provider_settings

AGENT_NAMES = dict(zip(AGENTS, ("Claude", "Codex", "Grok", "Antigravity")))
SOURCE_NAMES = {
    "claude_desktop_main": "Claude Desktop", "claude_code": "Claude Code",
    "codex_logs_2": "Codex", "codex_technical": "Codex", "grok_unified_log": "Grok Build",
    "grok_technical": "Grok Build", "antigravity_main": "Antigravity Desktop", "antigravity_cli": "Antigravity CLI",
}
STATUS = {
    "disabled": "Выключен", "waiting": "Ожидает первого замера",
    "collecting": "Есть свежий замер", "stale": "Данные устарели",
    "read_error": "Ошибка чтения", "ok": "Полный снимок", "partial": "Частично",
    "available": "Доступен", "unavailable": "Недоступен", "not_configured": "Не подключен",
    "unsupported_format": "Формат не поддержан", "unsupported_schema": "Схема не поддержана",
    "clock_mismatch": "Расхождение времени",
    "recent": "Недавние записи",
    "partial_tail": "Прочитан конец журнала", "unsupported": "Нет поддержки",
    "sample_unavailable": "Замер недоступен",
    "no_events": "Нет новых ошибок", "inactive": "Неактивен", "client_stopped": "Не запущен",
    "new_session": "Нужна новая сессия", "waiting_first_event": "Ожидает первое событие",
    "receiver_unavailable": "Приемник недоступен", "invalid_config": "Ошибка настройки",
}
CATEGORIES = {
    "dns": "DNS", "timeout": "Таймаут", "connection_reset": "Сброс соединения",
    "connection_refused": "Отказ в соединении", "tls": "TLS",
    "disconnected": "Разрыв соединения", "reconnect": "Переподключение",
    "request_ok": "Успешный запрос", "request_error": "Ошибка без категории",
    "http_error": "Ошибка HTTP", "retries_exhausted": "Попытки исчерпаны",
}
for code in (401, 403, 429, 500, 502, 503, 504, 529):
    CATEGORIES[f"http_{code}"] = f"HTTP {code}"

PULSE_LABELS = {
    "disabled": "Сбор выключен", "waiting": "Недостаточно данных",
    "stale": "Данные устарели", "read_error": "История недоступна",
    "partial": "Частичное покрытие", "coverage": "Недостаточно данных",
    "sample_unavailable": "Замер недоступен",
    "clear": "Без обнаруженных проблем",
    "internet_ok": "Интернет · Норма",
    "internet_slow": "Интернет · Высокая задержка",
    "internet_dns": "Интернет · Ошибка DNS",
    "internet_unreachable": "Интернет · Внешние пробы недоступны",
    "internet_pending": "Интернет · Проверка выполняется",
}
LEVEL_LABELS = {"gray": "Недостаточно данных", "green": "Норма", "yellow": "Предупреждение", "red": "Серьезная проблема"}
LEVEL_COLORS = {"gray": "#a8b1c0", "green": "#72cc8c", "yellow": "#edbf66", "red": "#f57980"}
SOURCE_HELP = {
    "no_safe_claude_log": "Штатный безопасный журнал транспортных ошибок не обнаружен.",
    "cli_transport_only": "CLI работает. Читаются только распознанные строки транспортных компонентов.",
    "old_log": "Нет свежих записей. Проверь выбранный профиль и активность клиента.",
    "no_running_client": "Клиент не запущен или его журнал не обновляется.",
    "missing_log": "Технический журнал отсутствует. Проверь каталог профиля клиента.",
    "unknown_log_format": "Формат журнала не распознан.",
    "cannot_read_log": "Проверь доступ к выбранному профилю.",
    "bounded_coverage": "Доступен только ограниченный участок журнала.",
    "log_clock": "Время записей отличается от системного.",
    "cli_selected_components": "Распознаны технические записи выбранных компонентов.",
    "missing_cli_log": "В профиле CLI пока нет технического журнала.",
    "disabled_in_settings": "Сбор отключен в настройках.",
    "not_configured": "Для Claude Code требуется включить локальную диагностику.",
    "new_session": "Приемник запущен. Для экспорта открой новую сессию с указанной командой.",
    "waiting_first_event": "Получены служебные записи. Запрос к модели еще не наблюдался.",
    "receiver_unavailable": "Проверь, что сборщик запущен, сбор включен и порт 43189 свободен.",
    "invalid_config": "Файл настройки приемника поврежден или содержит неожиданные параметры.",
    "no_transport_events": "В выбранном окне нет распознанных ошибок.",
}
SOURCE_DETAILS = {
    "claude_code": ("OpenTelemetry (технические события) через локальный приемник",
                    "Запросы, результаты, длительность, коды HTTP, транспортные ошибки и повторные попытки",
                    "Успешные HTTP-коды и категории, которых нет в событиях клиента", "Запросы и ошибки",
                    "Включи приемник и запусти новую обычную сессию с локальными настройками."),
    "claude_desktop_main": ("Основной технический журнал Claude Desktop",
                            "Выбранные транспортные ошибки, коды HTTP 401, 403, 429 и 5xx",
                            "Успешные запросы и полный цикл повторов", "Выборочные ошибки",
                            "При отсутствии данных проверь, запущен ли Claude Desktop."),
    "codex_technical": ("Технический журнал SQLite, чтение выбранных компонентов",
                        "Транспортные ошибки, ограничение запросов, авторизация и ошибки сервиса при наличии записи",
                        "Успешные запросы и полный цикл повторов", "Выборочные ошибки",
                        "При отсутствии данных проверь профиль Codex."),
    "grok_technical": ("Локальный структурированный журнал Grok Build",
                       "Транспортные ошибки, ограничение запросов, авторизация и ошибки сервиса при наличии записи",
                       "Успешные запросы и полный цикл повторов", "Выборочные ошибки",
                       "При отсутствии данных проверь профиль Grok Build."),
    "antigravity_cli": ("Технические журналы CLI и ACP (связь с редактором)",
                        "Транспортные ошибки, таймауты и ошибки, явно записанные выбранными компонентами",
                        "Успешные запросы, полный цикл повторов и полное покрытие кодов HTTP", "Частичное",
                        "Проверь профиль CLI или укажи технический файл, заданный через --log-file."),
    "antigravity_main": ("Основной технический журнал настольного Antigravity",
                         "Выбранные транспортные ошибки и явно указанные коды HTTP",
                         "Успешные запросы и полное покрытие запросов к моделям", "Выборочные ошибки",
                         "Проверь работу настольного Antigravity и каталог его профиля."),
}
SOURCE_DETAILS["codex_logs_2"] = SOURCE_DETAILS["codex_technical"]
SOURCE_DETAILS["grok_unified_log"] = SOURCE_DETAILS["grok_technical"]


def _category_label(category):
    if category.startswith("http_") and category[5:].isdigit():
        return "HTTP " + category[5:]
    return CATEGORIES.get(category, category)


def _source_state(row):
    status = row.get("connection", row["status"])
    if status in {"available", "partial"}:
        return "Подключен, есть события" if row.get("matched") or row["source"] == "claude_code" else "Подключен"
    if status == "not_configured":
        return "Требуется настройка"
    if status == "no_events" and row["source"] == "claude_code":
        return "Подключен, нет новых событий"
    return STATUS.get(status, status)


def pulse_caption(pulse: Pulse) -> str:
    if pulse.reason == "link_clear":
        return "Интернет · Интерфейс в норме"
    if pulse.origin == "system" or pulse.reason in {"system_coverage", "system_pending"}:
        return REASONS.get(pulse.reason, "Общесистемная проблема")
    if pulse.reason == "clear":
        return "Без обнаруженных проблем"
    if pulse.reason in PULSE_LABELS:
        return PULSE_LABELS[pulse.reason] + (f" · {pulse.events} событий" if pulse.events else "")
    count = f"{pulse.events} за {pulse.minutes} мин"
    if pulse.agent:
        name = AGENT_NAMES.get(pulse.agent, pulse.agent)
        category = CATEGORIES.get(pulse.category, "сетевые события")
        return f"{name}: {category.lower()}, {count}"
    return f"Сетевые события: {count}"


def pulse_tooltip(pulse: Pulse) -> str:
    caption = (health_text(pulse.details) if pulse.origin == "system" and pulse.details and pulse.reason != "link_clear"
               else pulse_caption(pulse))
    if pulse.level in {"red", "yellow"}:
        severity = "Серьезная проблема" if pulse.level == "red" else "Предупреждение"
        caption = f"{severity} · {caption}"
    details = interpretation(pulse.details or {}) if pulse.origin == "system" else ""
    if pulse.origin == "agents" and pulse.level in {"red", "yellow"}:
        threshold = "6 однотипных у агента или по 3 у двух" if pulse.level == "red" else "3 однотипных у агента"
        details = f"Подтверждено журналом агента. Порог за 15 мин: {threshold}."
    lines = [caption]
    if pulse.origin == "active":
        if (pulse.details or {}).get("ms") is not None:
            lines.append(f'Ответ на внешние пробы: {pulse.details["ms"]} мс')
        lines.append("Измерены общедоступные ресурсы через сетевые правила Windows.")
    if details:
        lines.append(details)
    if pulse.internet_scope:
        scope_note = SCOPE_REASONS.get(pulse.internet_scope.get("reason"))
        if scope_note:
            lines.append(scope_note)
    if pulse.observed_at:
        lines.append(f"Последний замер: {_local_time(pulse.observed_at)}")
    return "\n".join(lines)


def _label(text, name=""):
    label = QLabel(text)
    if name:
        label.setObjectName(name)
    return label


def _card(title=None):
    frame = QFrame()
    frame.setObjectName("ContentPanel")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(14, 11, 14, 11)
    layout.setSpacing(8)
    if title:
        layout.addWidget(_label(title, "NetworkCardTitle"))
    return frame, layout


def _scroll(widget):
    scroll = QScrollArea()
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setWidgetResizable(True)
    scroll.setWidget(widget)
    return scroll


def _event_type(category):
    if category in TRANSPORT:
        return "Транспорт"
    if category == "http_429":
        return "Лимит запросов"
    if category in {"http_401", "http_403"}:
        return "Доступ"
    return {"request_ok": "Успех", "request_error": "Причина неизвестна",
            "retries_exhausted": "Повторные попытки"}.get(category, "Ответ сервиса")


def _value(value):
    return "нет данных" if value is None else str(value)


def _local_time(value, pattern="%d.%m %H:%M:%S"):
    if not value:
        return "нет данных"
    try:
        return datetime.fromisoformat(value).astimezone().strftime(pattern)
    except (ValueError, TypeError):
        return "нет данных"


def _established(family):
    return family["states"].get("established", 0) if family is not None else None


def _fill(table, rows):
    table.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            item = QTableWidgetItem(_value(value))
            item.setToolTip(item.text())
            table.setItem(r, c, item)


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
    """Hourly means for the selected address family, with gaps for missing samples."""
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(196)
        self.rows = []
        self.family = "ipv4"

    def set_rows(self, rows):
        self.rows = rows
        self.update()

    def set_family(self, family):
        self.family = family
        self.update()

    def paintEvent(self, event):
        from PySide6.QtCore import QPointF, QRectF, Qt
        from PySide6.QtGui import QColor, QPainter, QPen
        from .qt_theme import COLORS
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = painter.font()
        font.setPointSizeF(8.5)
        painter.setFont(font)
        painter.fillRect(self.rect(), QColor(COLORS["panel"]))
        rows = [r for r in self.rows if r["family"] == self.family]
        known = [r for r in rows if r["known"]]
        if not known:
            painter.setPen(QColor(COLORS["muted"]))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Нет почасовых данных")
            return
        times = sorted({datetime.fromisoformat(r["hour"]).timestamp() for r in rows})
        first, last = times[0], times[-1]
        span = max(3600, last-first)
        peak = max(1, max(r["established_sum"]/r["known"] for r in known))
        area = QRectF(42, 12, max(1,self.width()-60), max(1,self.height()-55))
        for step in range(5):
            ratio = step / 4
            y = area.bottom() - area.height() * ratio
            painter.setPen(QPen(QColor(COLORS["border_soft"]), 1))
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            painter.setPen(QColor(COLORS["muted"]))
            painter.drawText(QPointF(4, y + 4), f"{peak * ratio:.1f}".removesuffix(".0"))
        colors = ("#4d9dff", "#72cc8c", "#b58cff", "#efad69")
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
        label_width = painter.fontMetrics().horizontalAdvance("00.00 00:00")
        count = max(2, int(area.width() // (label_width + 25)))
        for index in range(count if last > first else 1):
            ratio = index / (count - 1)
            stamp = first + (last - first) * ratio
            label = datetime.fromtimestamp(stamp).strftime("%d.%m %H:%M")
            label_width = painter.fontMetrics().horizontalAdvance(label)
            x = max(area.left(), min(area.left() + area.width() * ratio - label_width / 2,
                                     self.width() - label_width))
            painter.drawText(QPointF(x, area.bottom()+17), label)


class NetworkDialog(QDialog):
    state_loaded = Signal(object)

    def __init__(self, folder: Path, parent=None, *, history_fn=history, diagnostic_fn=diagnostic_snapshot):
        super().__init__(parent)
        self.folder = folder
        self.history_fn = history_fn
        self.diagnostic_fn = diagnostic_fn
        self._worker = None
        self._diagnostic_worker = None
        self._data = {}
        self._diagnostics = None
        self._events = []
        self._overview_rows = []
        self._source_rows = []
        self._event_until = None
        self.setWindowTitle("Сеть - AI Limits Monitor")
        self.resize(1220, 800)
        self.setObjectName("NetworkPage")
        self.setStyleSheet(build_stylesheet() + """
            QDialog#NetworkPage, QWidget#NetworkPage { background: #11151d; }
            QLabel#NetworkCardTitle { font-size: 13pt; font-weight: 650; }
            QLabel#MetricValue { font-size: 13pt; }
            QPushButton#NetworkPrimary { background: #2866b1; border-color: #347acf; }
            QPushButton#NetworkPrimary:hover { background: #347acf; }
            QPushButton#NetworkPrimary:disabled { background: #26323e; }
            QScrollArea { background: transparent; }
            QSpinBox { background: #222d38; border: 1px solid #374553; border-radius: 5px; padding: 4px; }
            QTabWidget::pane { border: 0; border-top: 1px solid #374553; }
            QTabBar::tab { background: transparent; padding: 7px 12px; margin-right: 3px; }
            QTabBar::tab:selected { background: #224b78; border-bottom: 2px solid #4d9dff; border-radius: 4px; }
            QTabBar::tab:hover:!selected { background: #222f3e; }
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(12)
        header = QHBoxLayout()
        header.setSpacing(16)
        heading = QVBoxLayout()
        title = _label("Сетевая диагностика", "AppTitle")
        title.setWordWrap(True)
        heading.addWidget(title)
        subtitle = _label("Локальная история соединений и ошибок из технических журналов.", "Subtitle")
        subtitle.setWordWrap(True)
        heading.addWidget(subtitle)
        actions = QHBoxLayout()
        self.diag_button = QPushButton("Запустить диагностику")
        self.diag_button.setAccessibleName("Запустить диагностику")
        self.diag_button.setObjectName("NetworkPrimary")
        self.diag_button.clicked.connect(self._diagnose)
        actions.addWidget(self.diag_button)
        self.export_button = QPushButton("Экспорт отчета")
        self.export_button.setAccessibleName("Экспорт отчета")
        self.export_button.clicked.connect(self._export)
        actions.addWidget(self.export_button)
        actions.addStretch()
        heading.addLayout(actions)
        header.addLayout(heading, 2)

        switch_card, switch_layout = _card()
        switch_row = QHBoxLayout()
        switch_row.addWidget(_label("Пассивный сбор", "NetworkCardTitle"), 1)
        config = read_config(folder)
        self.enabled = ToggleSwitch(config["enabled"])
        self.enabled.setAccessibleName("Пассивный сбор")
        self.enabled.toggled.connect(self._toggle)
        switch_row.addWidget(self.enabled)
        switch_layout.addLayout(switch_row)
        hint = _label("Данные хранятся на этом компьютере.", "Muted")
        hint.setWordWrap(True)
        switch_layout.addWidget(hint)
        header.addWidget(switch_card, 1)
        root.addLayout(header)

        self.metric_grid = QGridLayout()
        self.metric_grid.setSpacing(10)
        self.metric_cards = []
        self.metrics = {}
        for key, title in (("state", "Интернет и агенты"), ("collector", "Сборщик"),
                           ("sources", "Покрытие журналов"), ("last", "Последний успешный замер")):
            card, layout = _card()
            label = _label(title, "MetricLabel")
            label.setWordWrap(True)
            layout.addWidget(label)
            value = _label("нет данных", "MetricValue")
            value.setWordWrap(True)
            layout.addWidget(value)
            self.metric_cards.append(card)
            self.metrics[key] = value
        root.addLayout(self.metric_grid)
        self.status = _label("", "StatusText")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.reason = _label("", "StatusText")
        self.reason.setWordWrap(True)
        self.reason.hide()
        root.addWidget(self.reason)
        self.internet_route = _label("Ожидается замер маршрута.", "StatusText")
        self.internet_route.setTextFormat(Qt.TextFormat.PlainText)
        self.internet_route.setWordWrap(True)
        root.addWidget(self.internet_route)
        self._interface_names = {}

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        overview = QWidget()
        self.overview_layout = QGridLayout(overview)
        self.overview_layout.setContentsMargins(0, 12, 0, 0)
        self.overview_layout.setSpacing(12)
        self.overview_left = QWidget()
        left = QVBoxLayout(self.overview_left)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(12)
        report_card, report = _card("Текущая диагностика")
        self.findings = QTableWidget(0, 3)
        self.findings.setHorizontalHeaderLabels(("Уровень", "Причина", "Измерение"))
        self.findings.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.findings.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.findings.verticalHeader().hide()
        self.findings.setMinimumHeight(205)
        self.findings.cellDoubleClicked.connect(self._open_finding)
        self._findings = ()
        report.addWidget(self.findings)
        report.addWidget(_label("Двойное нажатие открывает отчет по строке.", "Muted"))
        self.advice = _label("", "Muted")
        self.advice.setWordWrap(True)
        report.addWidget(self.advice)
        details_button = QPushButton("Как оценено состояние")
        details_button.setCheckable(True)
        self.report_details = _label("", "Muted")
        self.report_details.setWordWrap(True)
        self.report_details.hide()
        details_button.toggled.connect(self.report_details.setVisible)
        report.addWidget(details_button)
        report.addWidget(self.report_details)
        left.addWidget(report_card)

        chart_card, layout = _card()
        chart_header = QHBoxLayout()
        chart_title = _label("TCP-соединения по агентам", "NetworkCardTitle")
        chart_title.setWordWrap(True)
        chart_header.addWidget(chart_title, 1)
        self.period = QComboBox()
        for title, minutes in (("1 час", 60), ("24 часа", 1440), ("7 дней", 10080)):
            self.period.addItem(title, minutes)
        self.period.setCurrentIndex(1)
        self.period.setAccessibleName("Период истории и событий")
        self.period.currentIndexChanged.connect(self.refresh)
        chart_header.addWidget(self.period)
        layout.addLayout(chart_header)
        chart_options = QHBoxLayout()
        chart_hint = _label("Почасовое среднее установленных соединений", "Muted")
        chart_hint.setWordWrap(True)
        chart_options.addWidget(chart_hint, 1)
        family = QComboBox()
        family.setAccessibleName("Версия интернет-протокола")
        family.addItem("IPv4", "ipv4")
        family.addItem("IPv6", "ipv6")
        chart_options.addWidget(family)
        layout.addLayout(chart_options)
        self.trend = _Trend()
        family.currentIndexChanged.connect(lambda: self.trend.set_family(family.currentData()))
        layout.addWidget(self.trend, 1)
        left.addWidget(chart_card, 2)

        recent_card, layout = _card()
        recent_header = QHBoxLayout()
        recent_header.addWidget(_label("Последние события", "NetworkCardTitle"), 1)
        all_events = QPushButton("Все события")
        all_events.clicked.connect(lambda: self.tabs.setCurrentWidget(self.event_page))
        recent_header.addWidget(all_events)
        layout.addLayout(recent_header)
        self.recent = _table(("Время", "Агент", "Категория", "Тип"))
        self.recent.setMinimumHeight(200)
        self.recent.cellDoubleClicked.connect(self._open_recent)
        layout.addWidget(self.recent, 1)
        left.addWidget(recent_card, 1)

        self.overview_right = QWidget()
        right = QVBoxLayout(self.overview_right)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(12)
        source_card, layout = _card("Покрытие источников")
        self.coverage_summary = _table(("Источник", "Состояние"))
        self.coverage_summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.coverage_summary)
        right.addWidget(source_card)
        settings_card, layout = _card("Конфигурация")
        form = QFormLayout()
        self.interval = QSpinBox()
        self.interval.setRange(15, 300)
        self.interval.setSuffix(" сек")
        self.interval.setValue(config["interval_seconds"])
        self.interval.editingFinished.connect(self._save_interval)
        form.addRow("Интервал сбора", self.interval)
        form.addRow("Замеры и события", QLabel(f"{RAW_DAYS} дней"))
        form.addRow("Почасовые агрегаты", QLabel(f"{HOURLY_DAYS} дней"))
        layout.addLayout(form)
        right.addWidget(settings_card)
        info_card, layout = _card("Что сохраняется")
        info = _label("Замеры интернет-интерфейсов и категории событий агентов. "
                      "Маршруты и соединения хранятся как обезличенные итоги.", "Muted")
        info.setWordWrap(True)
        layout.addWidget(info)
        right.addWidget(info_card)
        right.addStretch()
        self.overview_scroll = _scroll(overview)
        self.tabs.addTab(self.overview_scroll, "Обзор")
        self._overview_stacked = None
        self._reflow()

        hourly = QWidget()
        layout = QVBoxLayout(hourly)
        layout.addWidget(_label("Почасовые наблюдения", "PageTitle"))
        self.history_status = _label("", "Muted")
        layout.addWidget(self.history_status)
        self.hourly = _table(("Час", "Агент", "Протокол", "Замеры", "Известно", "Среднее", "Мин.", "Макс."))
        self.hourly.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.hourly)
        self.tabs.addTab(hourly, "История")

        sources = QWidget()
        layout = QVBoxLayout(sources)
        layout.addWidget(QLabel("Источники диагностических событий"))
        self.coverage = _table(("Источник", "Подключение", "Последняя запись", "Покрытие"))
        self.coverage.setMinimumHeight(190)
        self.coverage.currentCellChanged.connect(self._show_source_detail)
        layout.addWidget(self.coverage)
        self.source_notes = _label("", "Muted")
        self.source_notes.setTextFormat(Qt.TextFormat.PlainText)
        self.source_notes.setWordWrap(True)
        layout.addWidget(self.source_notes)
        source_actions = QHBoxLayout()
        self.claude_diagnostics = QPushButton()
        self.claude_diagnostics.clicked.connect(self._toggle_claude_diagnostics)
        self.copy_claude_launch = QPushButton("Скопировать команду запуска")
        self.copy_claude_launch.clicked.connect(self._copy_claude_launch)
        self.pick_antigravity_log = QPushButton("Выбрать журнал CLI")
        self.pick_antigravity_log.clicked.connect(self._pick_antigravity_log)
        self.clear_antigravity_log = QPushButton("Использовать журнал профиля")
        self.clear_antigravity_log.clicked.connect(lambda: self._save_antigravity_log(""))
        for action in (self.claude_diagnostics, self.copy_claude_launch,
                       self.pick_antigravity_log, self.clear_antigravity_log):
            source_actions.addWidget(action)
        source_actions.addStretch()
        layout.addLayout(source_actions)
        self.source_feedback = _label("", "Muted")
        self.source_feedback.setTextFormat(Qt.TextFormat.PlainText)
        self.source_feedback.setWordWrap(True)
        layout.addWidget(self.source_feedback)
        layout.addWidget(QLabel("Последний снимок TCP-соединений"))
        self.agents = _table(("Агент", "Процессы", "IPv4 установлено", "IPv6 установлено", "IPv4 loopback"))
        layout.addWidget(self.agents)

        incidents = QWidget()
        self.event_page = incidents
        layout = QVBoxLayout(incidents)
        line = QHBoxLayout()
        line.addWidget(QLabel("Агент"))
        self.agent_filter = QComboBox()
        self.agent_filter.addItem("Все", "")
        for key, name in AGENT_NAMES.items():
            self.agent_filter.addItem(name, key)
        self.agent_filter.currentIndexChanged.connect(self._change_event_filter)
        line.addWidget(self.agent_filter)
        line.addWidget(QLabel("Категория"))
        self.category_filter = QComboBox()
        self.category_filter.addItem("Все", "")
        for key, name in CATEGORIES.items():
            self.category_filter.addItem(name, key)
        self.category_filter.currentIndexChanged.connect(self._change_event_filter)
        line.addWidget(self.category_filter)
        line.addWidget(QLabel("Период"))
        self.event_period = QComboBox()
        self.event_period.addItem("15 минут", 15)
        self.event_period.addItem("20 минут", 20)
        for index in range(self.period.count()):
            self.event_period.addItem(self.period.itemText(index), self.period.itemData(index))
        self.event_period.setCurrentIndex(self.event_period.findData(self.period.currentData()))
        self.event_period.currentIndexChanged.connect(self._change_event_filter)
        line.addWidget(self.event_period)
        line.addStretch()
        layout.addLayout(line)
        self.event_status = _label("", "Muted")
        layout.addWidget(self.event_status)
        self.events = _table(("Время", "Агент", "Событие", "Тип", "Количество"))
        self.events.currentCellChanged.connect(self._show_event_detail)
        layout.addWidget(self.events)
        self.event_detail = _label("Выбери событие, чтобы посмотреть детали.", "Muted")
        self.event_detail.setWordWrap(True)
        layout.addWidget(self.event_detail)
        self.tabs.addTab(incidents, "События")
        self.tabs.addTab(_scroll(sources), "Источники")

        diagnostics = QWidget()
        self.diagnostic_page = diagnostics
        layout = QVBoxLayout(diagnostics)
        self.diag_text = QPlainTextEdit()
        self.diag_text.setReadOnly(True)
        self.diag_text.setPlaceholderText("Запусти диагностику, чтобы посмотреть локальные счетчики, маршруты и соединения.")
        layout.addWidget(self.diag_text)
        self.tabs.addTab(diagnostics, "Дополнительно")
        self.system_page = SystemPage()
        self.active_internet = result_label()
        self.system_page.widget().layout().insertWidget(0, self.active_internet)
        self.system_page.period_changed.connect(self._system_period_changed)
        self.tabs.addTab(self.system_page, "Интернет")
        self.active_panel = ActivePanel(folder, self.refresh)
        self.tabs.addTab(self.active_panel, "Сетевая безопасность")
        self.service_status = result_label()
        service_page = QWidget()
        service_layout = QVBoxLayout(service_page)
        service_layout.addWidget(self.service_status)
        service_layout.addStretch()
        self.tabs.addTab(_scroll(service_page), "ИИ-сервисы")
        self.timer = QTimer(self)
        self.timer.setInterval(10000)
        self.timer.timeout.connect(self.refresh)

    def _reflow(self):
        stacked = self.width() < 850
        if self._overview_stacked == stacked:
            return
        self._overview_stacked = stacked
        self.diag_button.setText("Диагностика" if stacked else "Запустить диагностику")
        self.export_button.setText("Экспорт" if stacked else "Экспорт отчета")
        self.tabs.setStyleSheet("QTabBar::tab { padding: 7px 6px; }" if stacked else "")
        for column in range(2):
            self.overview_layout.setColumnStretch(column, 0)
        self.overview_layout.addWidget(self.overview_left, 0, 0)
        self.overview_layout.addWidget(self.overview_right, int(stacked), int(not stacked))
        self.overview_layout.setColumnStretch(0, 3)
        self.overview_layout.setColumnStretch(1, 0 if stacked else 2)
        columns = 2 if stacked else 4
        for column in range(4):
            self.metric_grid.setColumnStretch(column, int(column < columns))
        for index, card in enumerate(self.metric_cards):
            self.metric_grid.addWidget(card, index // columns, index % columns)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reflow()

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()
        self.refresh()

    def closeEvent(self, event):
        self.timer.stop()
        super().closeEvent(event)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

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

    def _save_interval(self):
        interval = self.interval.value()
        config = read_config(self.folder)
        if interval == config["interval_seconds"]:
            return
        try:
            write_config(self.folder, config["enabled"], interval_seconds=interval)
        except (OSError, ValueError):
            self.interval.setValue(config["interval_seconds"])
            self.status.setText("Не удалось сохранить интервал.")
        self.refresh()

    def _toggle_claude_diagnostics(self):
        active = claude_telemetry.read_config(self.folder)
        try:
            if active:
                claude_telemetry.disable(self.folder)
                message = "Локальный экспорт отключен. Запускай следующие сессии обычной командой."
            else:
                claude_telemetry.check_settings(provider_settings.provider_profile("claude"), Path.cwd())
                claude_telemetry.configure(self.folder)
                message = "Настройки готовы. Скопируй команду и открой новую рабочую сессию из терминала."
        except ValueError as exc:
            if str(exc) == "receiver_proxy_conflict":
                message = "У действующего прокси нет обхода для 127.0.0.1. Приемник не настроен."
            else:
                message = "Обнаружена действующая настройка телеметрии или управляемая политика Claude Code."
        except OSError:
            message = "Не удалось изменить файл локальной диагностики Claude Code."
        self.source_feedback.setText(message)
        self._show_source_detail(self.coverage.currentRow())
        self.refresh()

    def _copy_claude_launch(self):
        path = str(self.folder / claude_telemetry.CLAUDE_SETTINGS).replace("'", "''")
        QApplication.clipboard().setText(f"claude --settings '{path}'")
        self.source_feedback.setText("Команда для PowerShell скопирована.")

    def _pick_antigravity_log(self):
        path, _ = QFileDialog.getOpenFileName(self, "Выбрать технический журнал Antigravity CLI", "",
                                             "Технический журнал (*.log)")
        if path:
            self._save_antigravity_log(path)

    def _save_antigravity_log(self, path):
        try:
            write_config(self.folder, read_config(self.folder)["enabled"], antigravity_cli_log=path)
            self.source_feedback.setText("Путь сохранен. Сборщик применит настройку при чтении журналов.")
        except (OSError, ValueError):
            self.source_feedback.setText("Не удалось сохранить путь к техническому журналу.")
        self._show_source_detail(self.coverage.currentRow())
        self.refresh()

    def _show_source_detail(self, row, *_args):
        source = self._source_rows[row] if 0 <= row < len(self._source_rows) else {}
        key = source.get("source")
        claude = key == "claude_code"
        agy = key == "antigravity_cli"
        configured = claude and bool(claude_telemetry.read_config(self.folder))
        self.claude_diagnostics.setText("Выключить приемник" if configured else "Настроить приемник")
        self.claude_diagnostics.setVisible(claude)
        self.copy_claude_launch.setVisible(configured)
        self.pick_antigravity_log.setVisible(agy)
        self.clear_antigravity_log.setVisible(agy and read_antigravity_log(self.folder) is not None)
        details = SOURCE_DETAILS.get(key)
        if details is None:
            self.source_notes.setText("")
            return
        method, observed, missing, _, action = details
        reason = SOURCE_HELP.get(source.get("reason"), "")
        if configured:
            action = ""
        self.source_notes.setText("\n".join(filter(None, (
            method, f"Наблюдается: {observed}.", f"Вне покрытия: {missing}.", reason, action))))

    def _change_event_filter(self):
        self._event_until = None
        self.refresh()

    def _system_period_changed(self):
        self.timer.setInterval(60000 if self.system_page.period.currentData() > 720 else 10000)
        self.refresh()

    def focus_pulse(self, pulse, *, until=None):
        if pulse.origin == "active":
            self.tabs.setCurrentWidget(self.system_page)
            self.system_page.verticalScrollBar().setValue(0)
            self.refresh()
            return
        if pulse.origin == "system":
            self.system_page.focus(pulse.details)
            self.tabs.setCurrentWidget(self.system_page)
            self.refresh()
            return
        if pulse.origin == "sources":
            if pulse.internet_scope and pulse.reason in {"system_coverage", "system_pending", "internet_pending"}:
                self.tabs.setCurrentWidget(self.system_page)
                self.refresh()
                return
            self.tabs.setCurrentIndex(3)
            self.refresh()
            return
        self._event_until = until
        with QSignalBlocker(self.agent_filter), QSignalBlocker(self.category_filter), QSignalBlocker(self.event_period):
            self.agent_filter.setCurrentIndex(max(0, self.agent_filter.findData(pulse.agent or "")))
            self.category_filter.setCurrentIndex(max(0, self.category_filter.findData(pulse.category or "")))
            self.event_period.setCurrentIndex(max(0, self.event_period.findData(pulse.minutes)))
        self.tabs.setCurrentWidget(self.event_page)
        self.refresh()

    def _open_finding(self, row, _column):
        if not 0 <= row < len(self._findings):
            return
        item = self._findings[row]
        self.focus_pulse(Pulse(
            item["level"], item["reason"], item.get("events", 0), item.get("agent"), item.get("category"),
            item.get("minutes", 15), item["origin"], details=item,
        ))

    def _finding_label(self, item):
        if item["origin"] == "system":
            label = {"red": "Серьезный", "yellow": "Предупреждение", "gray": "Наблюдение"}[item["level"]]
            reasons = {"retransmissions": ("Повторы TCP", "retransmitted_segments"),
                       "connection_resets": ("Сбросы соединений", "established_resets"),
                       "connection_failures": ("Ошибки соединения", "connection_attempt_failures"),
                       "interface_rx": ("Ошибки приема", "rx_error"), "interface_tx": ("Ошибки отправки", "tx_error")}
            name, metric = reasons.get(item["reason"], (REASONS.get(item["reason"], item["reason"]), ""))
            values = item.get("evidence") or {}
            count = values.get(metric)
            if metric in {"rx_error", "tx_error"}:
                count = (count or 0) + values.get(metric.replace("error", "drop"), 0)
            scope = self._interface_names.get(item.get("source")) or source_name(item.get("source"), item.get("kind"))
            return label, f"{name} · {scope}", f"{count} за 5 мин" if count is not None else "Данные в отчете"
        category = CATEGORIES.get(item.get("category"), item.get("category", "Событие"))
        label = {"quota": "Ограничение", "access": "Доступ", "service": "Ответ сервиса",
                 "transport": LEVEL_LABELS[item["level"]]}.get(item["reason"], "Событие")
        agent = AGENT_NAMES.get(item.get("agent"), item.get("agent", ""))
        return label, f"{agent} · {category}", f'{item.get("events", 0)} за {item.get("minutes", 15)} мин'

    def render_state(self, pulse):
        last = getattr(self, "_state", None)
        previous_time = timestamp(last.evaluated_at) if last else None
        current_time = timestamp(pulse.evaluated_at)
        if previous_time and current_time and previous_time > current_time:
            return
        self._state = pulse
        title = {"gray": "Мало данных", "red": "Проблема"}.get(pulse.level, LEVEL_LABELS[pulse.level])
        if pulse.origin == "system" and pulse.level == "gray":
            title = "Наблюдение"
        self.metrics["state"].setText(title)
        self.metrics["state"].setStyleSheet(f"color: {LEVEL_COLORS[pulse.level]};")
        collector = {"collecting": "Активен", "disabled": "Выключен", "stale": "Нет свежего замера",
                     "waiting": "Ожидает замера"}.get(pulse.collector_status, "Данные недоступны")
        self.metrics["collector"].setText(collector)
        main_text = pulse_caption(pulse)
        if pulse.origin == "system" and pulse.details and pulse.reason != "link_clear":
            main_text = health_text(pulse.details, label=self._interface_names.get(pulse.details.get("source")))
        self.reason.setText(main_text)
        self.reason.setVisible(pulse.level != "green" or pulse.origin in {"system", "active"})
        scope = pulse.internet_scope or {}
        names = [self._interface_names.get(row["id"]) or source_name(row["id"], row["kind"])
                 for row in scope.get("interfaces", []) if row["included"]]
        if names:
            text = "Маршрут: " + ", ".join(names)
            direct = sum(row["direct"] for row in scope.get("agents", {}).values())
            text += f" · Прямых соединений агентов: {direct}"
            if scope.get("status") != "known":
                text += " · " + SCOPE_REASONS.get(scope.get("reason"), "Покрытие ограничено.")
        else:
            text = SCOPE_REASONS.get(scope.get("reason"), "Ожидается замер маршрута.")
        self.internet_route.setText(text)
        self._findings = pulse.findings
        _fill(self.findings, [self._finding_label(item) for item in self._findings]
              or [("", "Подтвержденных проблем нет", "")])
        detail = pulse_tooltip(pulse)
        if pulse.details and pulse.details.get("detected_at"):
            detail += f'\nОбнаружено: {_local_time(pulse.details["detected_at"])}.'
        advice = interpretation(pulse.details) if pulse.origin == "system" and pulse.details else ""
        if pulse.origin == "agents" and pulse.level in {"red", "yellow"}:
            advice = "Открой события, чтобы увидеть время ошибок и соседние замеры."
        if pulse.origin == "sources" and pulse.level == "gray":
            advice = "Открой источники, чтобы проверить покрытие и время последнего замера."
        self.advice.setText(advice)
        self.advice.setVisible(bool(advice))
        self.report_details.setText(detail)

    def _query(self):
        return (self.period.currentData(), self.event_period.currentData(),
                self.agent_filter.currentData(), self.category_filter.currentData(), self._event_until,
                self.system_page.period.currentData(), self.system_page.archive_button.isChecked())

    def _load_history(self, query):
        overview_minutes, event_minutes, agent, category, until, system_hours, archived = query
        overview = self.history_fn(self.folder, hours=overview_minutes // 60, system_hours=system_hours,
                                   archived_system=archived)
        overview["_local_names"] = local_interface_names(self.folder)
        overview["_active_local"] = active_report(self.folder, details=True)
        if event_minutes == overview_minutes and not agent and not category and until is None:
            return query, overview, overview
        filtered = self.history_fn(self.folder, hours=(event_minutes + 59) // 60,
                                   minutes=event_minutes, agent=agent, category=category, now=until,
                                   include_system=False)
        return query, overview, filtered

    @Slot()
    def refresh(self):
        if self._worker is not None:
            return
        query = self._query()
        self._worker = _Task(lambda: self._load_history(query))
        self._worker.signals.finished.connect(self._loaded)
        QThreadPool.globalInstance().start(self._worker)

    @Slot(object)
    def _loaded(self, result):
        self._worker = None
        ok, value = result
        if not ok:
            self.status.setText("История недоступна: " + value)
            return
        query, data, filtered = value
        if query != self._query():
            if self.isVisible():
                self.refresh()
            return
        self.render_history(data, filtered)

    def render_history(self, data, filtered=None):
        filtered = data if filtered is None else filtered
        self._interface_names = data.get("_local_names", {})
        active = data.get("_active_local")
        if active is not None:
            self.active_panel.render(active, data["enabled"])
            self.active_internet.setText(internet_text(active))
            agent_events = {}
            for event in data["incidents"]:
                agent = event.get("agent")
                if not agent:
                    continue
                entries = agent_events.setdefault(agent, [])
                if len(entries) < 3:
                    category = _category_label(event.get("category", "Сетевое событие"))
                    source = SOURCE_NAMES.get(event.get("source"), AGENT_NAMES.get(agent, agent))
                    entries.append(f'{_local_time(event.get("observed_at"))} · {source} · {category}')
            scope = (data.get("diagnostic") or {}).get("internet_scope") or {}
            self.service_status.setText(services_text(active, agent_events, scope.get("agents")))
        data = {key: value for key, value in data.items() if key not in {"_local_names", "_active_local"}}
        self._data = {"overview": data, "filtered_events": filtered["incidents"]}
        if report := data.get("diagnostic"):
            state = Pulse(**report)
            self.render_state(state)
            self.state_loaded.emit(state)
        self.system_page.render(data.get("system"), enabled=data["enabled"],
                                stale=data["status"] in {"stale", "read_error"}, aliases=self._interface_names)
        with QSignalBlocker(self.enabled):
            self.enabled.setChecked(data["enabled"])
        latest = data.get("latest") or {}
        status = data["status"]
        scan = data.get("incident_scan") or {}
        coverage = scan.get("coverage", [])
        self.metrics["sources"].setText(
            f'С последней записью: {sum(bool(c.get("last")) for c in coverage)}' if coverage else "Нет сведений"
        )
        self.metrics["last"].setText(_local_time(data.get("last_success")))
        self.status.setText({
            "disabled": "Показана сохраненная история.",
            "waiting": "История появится после первого замера.",
            "stale": "Показана история до последнего полученного замера.",
            "read_error": "Не удалось прочитать локальную базу.",
            "sample_unavailable": "Последний замер завершился без данных.",
        }.get(status, ""))
        self.status.setVisible(bool(self.status.text()))
        rows = []
        for name in AGENTS:
            agent = latest.get("agents", {}).get(name, {})
            v4, v6 = agent.get("ipv4"), agent.get("ipv6")
            rows.append((AGENT_NAMES[name], agent.get("processes"), _established(v4),
                         _established(v6), v4["remote_scope"]["loopback"] if v4 is not None else None))
        _fill(self.agents, rows)
        index = self.coverage.currentRow()
        selection = self._source_rows[index]["source"] if 0 <= index < len(self._source_rows) else "claude_code"
        self._source_rows = coverage
        with QSignalBlocker(self.coverage):
            _fill(self.coverage, [
                (SOURCE_NAMES.get(c["source"], c["source"]), _source_state(c), _local_time(c.get("last")),
                 SOURCE_DETAILS.get(c["source"], ("", "", "", "Нет сведений"))[3])
                for c in coverage
            ])
            index = next((i for i, c in enumerate(coverage) if c["source"] == selection), 0)
            if coverage:
                self.coverage.selectRow(index)
        self.coverage.resizeRowsToContents()
        height = sum(self.coverage.rowHeight(i) for i in range(len(coverage)))
        self.coverage.setFixedHeight(max(90, self.coverage.horizontalHeader().sizeHint().height() + height + 4))
        self._show_source_detail(index)
        _fill(self.coverage_summary, [
            (SOURCE_NAMES.get(c["source"], c["source"]), _source_state(c)) for c in coverage
        ] or [("Технические журналы", "Нет замеров")])
        for index, source in enumerate(coverage):
            color = {"available": "#72cc8c", "no_events": "#72cc8c", "partial": "#edbf66", "unavailable": "#a8b1c0"}
            self.coverage_summary.item(index, 1).setForeground(QColor(color.get(source["status"], "#a8b1c0")))
        visible_sources = max(1, len(coverage))
        self.coverage_summary.ensurePolished()
        self.coverage_summary.resizeRowsToContents()
        header = self.coverage_summary.horizontalHeader().sizeHint().height()
        rows_height = sum(self.coverage_summary.rowHeight(index) for index in range(visible_sources))
        self.coverage_summary.setFixedHeight(header + rows_height + 6)
        self.trend.set_rows(data["hourly"])
        self.history_status.setText(f'Замеров за период: {data["samples"]}')
        _fill(self.hourly, [
            (_local_time(r["hour"], "%d.%m %H:%M"), AGENT_NAMES.get(r["agent"], r["agent"]), r["family"],
             r["samples"], r["known"], round(r["established_sum"]/r["known"], 1) if r["known"] else None,
             r["established_min"], r["established_max"])
            for r in reversed(data["hourly"])
        ])
        self._overview_rows = data["incidents"][:5]
        _fill(self.recent, [self._event_row(item) for item in self._overview_rows])
        self._events = filtered["incidents"]
        row = self.events.currentRow()
        selected = self._event_key(self.events.item(row, 0)) if row >= 0 else None
        with QSignalBlocker(self.events):
            _fill(self.events, [(*self._event_row(item), item["occurrences"]) for item in self._events])
            self.events.clearSelection()
            self.events.setCurrentCell(-1, -1)
            for index, item in enumerate(self._events):
                key = (item["observed_at"], item["agent"], item["category"], item.get("source"))
                self.events.item(index, 0).setData(Qt.ItemDataRole.UserRole, list(key))
                if key == selected:
                    self.events.selectRow(index)
        count = filtered.get("event_count", len(self._events))
        event_status = (
            f"Записей в таблице: {len(self._events)} · Событий: {count}" if self._events
            else "За выбранный период подходящих событий нет."
        )
        if self._event_until:
            event_status += f" · До {self._event_until.astimezone():%d.%m %H:%M}"
        self.event_status.setText(event_status)
        self._show_event_detail(self.events.currentRow())

    @staticmethod
    def _event_row(item):
        agent = AGENT_NAMES.get(item["agent"], item["agent"])
        return (_local_time(item["observed_at"]), SOURCE_NAMES.get(item.get("source"), agent),
                _category_label(item["category"]), _event_type(item["category"]))

    @staticmethod
    def _event_key(item):
        return tuple(item.data(Qt.ItemDataRole.UserRole) or []) if item else None

    def _open_recent(self, row, _column):
        event = self._overview_rows[row]
        self.focus_pulse(Pulse("gray", "", agent=event["agent"], category=event["category"],
                               minutes=self.period.currentData()))

    def _show_event_detail(self, row, *_args):
        if row < 0 or row >= len(self._events):
            self.event_detail.setText("Выбери событие, чтобы посмотреть детали.")
            return
        item = self._events[row]
        observations = item.get("network_observations", {})
        source = item.get("source", "")
        lines = [f'{SOURCE_NAMES.get(source, source)} · {self._event_row(item)[2]}']
        for field, label in (("duration_ms", "Длительность, мс"), ("http_status", "Код HTTP"),
                             ("attempt", "Номер попытки")):
            if item.get(field) is not None:
                lines.append(f"{label}: {item[field]}")
        for key, label in (("before", "До события"), ("after", "После события")):
            observed = observations.get(key)
            if not observed:
                lines.append(f"{label}: нет соседнего замера")
                continue
            lines.append(f'{label}: {_local_time(observed.get("observed_at"))}, '
                         f'IPv4: {_value(observed.get("ipv4_established"))}, '
                         f'IPv6: {_value(observed.get("ipv6_established"))}')
        self.event_detail.setText("\n".join(lines))

    def _export(self):
        filename, _ = QFileDialog.getSaveFileName(
            self, "Сохранить обезличенный отчет", "network-report.json", "JSON (*.json)"
        )
        if not filename:
            return
        try:
            content = {**self._data, "local_diagnostics": self._diagnostics}
            Path(filename).write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            self.status.setText("Не удалось сохранить отчет.")
        else:
            self.status.setText("Отчет сохранен.")
        self.status.show()

    @Slot()
    def _diagnose(self):
        if self._diagnostic_worker is not None:
            return
        self.diag_button.setEnabled(False)
        self.tabs.setCurrentWidget(self.diagnostic_page)
        self.diag_text.setPlainText("Читаю локальные счетчики и конфигурацию Windows...")
        self._diagnostic_worker = _Task(self.diagnostic_fn)
        self._diagnostic_worker.signals.finished.connect(self._diagnosed)
        QThreadPool.globalInstance().start(self._diagnostic_worker)

    @Slot(object)
    def _diagnosed(self, result):
        self._diagnostic_worker = None
        self.diag_button.setEnabled(True)
        ok, value = result
        self._diagnostics = value if ok else None
        self.diag_text.setPlainText(self._format_diagnostics(value) if ok
                                    else "Диагностика недоступна: " + value)

    @staticmethod
    def _format_diagnostics(report):
        config = report.get("configuration", {})
        tcp = report.get("system_tcp_counters", {})
        lines = ["Счетчики TCP по системе"]
        for key, name in (("ipv4", "IPv4"), ("ipv6", "IPv6")):
            values = tcp.get(key) or {}
            lines.append(f'{name}: повторные передачи {_value(values.get("retransmitted_segments"))}, '
                         f'ошибки соединения {_value(values.get("connection_attempt_failures"))}')
        lines.extend(("", "Сетевые адаптеры"))
        interfaces = report.get("system_interfaces")
        for key, interface in (interfaces or {}).items():
            values = interface["counters"]
            lines.append(f'{source_name(key, interface["kind"])}: '
                         f'ошибки приема / отправки {values["rx_error"]} / {values["tx_error"]}, '
                         f'отброшено {values["rx_drop"]} / {values["tx_drop"]}')
        if not interfaces:
            lines.append("Нет показаний интерфейсов")
        lines.extend(("", "Локальная конфигурация"))
        for key, label in (
            ("connected_interfaces", "Подключенные интерфейсы"),
            ("ipv4_default_routes", "Маршруты по умолчанию IPv4"),
            ("ipv6_default_routes", "Маршруты по умолчанию IPv6"),
            ("ipv4_dns_servers", "Серверы DNS для IPv4"), ("ipv6_dns_servers", "Серверы DNS для IPv6"),
        ):
            lines.append(f"{label}: {_value(config.get(key))}")
        for key, label in (("wininet_proxy_enabled", "Прокси WinINet включен"),
                           ("pac_value_present", "Сценарий настройки прокси задан")):
            value = config.get(key)
            lines.append(f"{label}: {_value({True: 'да', False: 'нет'}.get(value))}")
        snapshot = report.get("tcp_snapshot", {})
        if snapshot.get("agents"):
            lines.extend(("", "Установленные соединения по агентам (IPv4 / IPv6)"))
            for name, agent in snapshot["agents"].items():
                counts = [_value(_established(agent.get(family))) for family in ("ipv4", "ipv6")]
                lines.append(f"{AGENT_NAMES.get(name, name)}: {' / '.join(counts)}")
        lines.extend(("", report.get("interpretation", "")))
        return "\n".join(lines)
