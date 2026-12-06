"""System-counter tab in the native network dashboard."""
from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QPointF, QRectF, Qt, QSignalBlocker, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QComboBox, QFrame, QHeaderView, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .network_system import measurements
from .qt_theme import COLORS

REASONS = {
    "retransmissions": "Рост повторных передач TCP",
    "connection_failures": "Учащенные ошибки установления соединений",
    "connection_resets": "Повышенное число сбросов",
    "interface_rx": "Ошибки или отбрасывания при приеме",
    "interface_tx": "Ошибки или отбрасывания при отправке",
    "system_coverage": "Недостаточно системных данных",
    "system_pending": "Ожидается повторное подтверждение",
    "clear": "Без обнаруженных проблем",
    "condition_cleared": "Предупреждение завершено",
}
KINDS = {"physical": "Физический", "virtual": "Виртуальный", "tunnel": "Туннель", "loopback": "Локальный"}
OPERATIONS = {None: "Отсутствует", 1: "Работает", 2: "Отключен", 3: "Проверка",
              4: "Неизвестно", 5: "Ожидание", 6: "Не присутствует", 7: "Нижний уровень недоступен"}
TCP_FIELDS = {
    "transmitted_segments": "Отправка и повторы, сумма", "retransmitted_segments": "Повторные передачи",
    "retransmission_ratio": "Индекс повторов", "connection_attempt_failures": "Ошибки соединения",
    "established_resets": "Сбросы соединений",
}
INTERFACE_FIELDS = {
    "rx_packets": "Пакетов принято", "tx_packets": "Пакетов отправлено", "rx_error": "Ошибки приема",
    "tx_error": "Ошибки отправки", "rx_drop": "Входящих отброшено", "tx_drop": "Исходящих отброшено",
    "rx_discard_ratio": "Доля отброшенных при приеме",
}
PLOT_COLORS = ("#4d9dff", "#72cc8c", "#e7ae6a", "#b58cff")
ROUTE_REASONS = {
    "default_route": "Выход по умолчанию", "broad_route": "Полный маршрут через сеть",
    "agent_socket": "Маршрут соединения агента",
    "observed_internet_path": "Относится к интернет-подключению",
    "no_matching_internet_route": "Маршрут интернета не использует интерфейс",
    "fallback_default": "Запасной маршрут",
    "equal_route_metrics": "Несколько маршрутов с одинаковой метрикой",
    "inactive": "Интерфейс неактивен", "loopback": "Локальный обмен",
}
SCOPE_REASONS = {
    "agent_path_unresolved": "Путь части соединений агентов не установлен. Возможен локальный обмен или прокси.",
    "route_coverage_limited": "Таблица не подтверждает единственный маршрут для всей области наблюдения.",
    "no_direct_agent_socket": "Есть маршрут выхода. Прямых установленных соединений агентов пока не видно.",
    "routing_unavailable": "Таблица маршрутов Windows недоступна.",
    "no_observed_route": "Маршрут выхода в интернет не определен.",
    "observed_internet_path": "Маршрут подтвержден текущей таблицей и наблюдаемыми соединениями.",
}


def source_name(key, kind=None):
    if key in {"ipv4", "ipv6"}:
        return "IPv" + key[-1]
    return f"{KINDS.get(kind, 'Интерфейс')} · {key[:6]}" if key else "Недостаточно данных"


def display_number(value, name):
    if value is None:
        return "нет данных"
    if name.endswith("_ratio"):
        return f"{value:.2%}".replace(".", ",")
    return f"{value:,}".replace(",", " ")


def health_text(health, *, label=None):
    reason = REASONS.get(health.get("reason"), REASONS["system_coverage"])
    source = health.get("source")
    if not source:
        return reason
    fields = TCP_FIELDS if health.get("kind") == "tcp" else INTERFACE_FIELDS
    metric_names = {
        "retransmissions": ("retransmitted_segments", "retransmission_ratio"),
        "connection_failures": ("connection_attempt_failures",),
        "connection_resets": ("established_resets",),
        "interface_rx": ("rx_error", "rx_drop"), "interface_tx": ("tx_error", "tx_drop"),
    }
    counts = health.get("evidence") or {}
    values = " · ".join(f"{fields[name]}: {display_number(counts.get(name), name)}"
                        for name in metric_names.get(health["reason"], ()))
    suffix = " · Проверяем восстановление" if health.get("recovering") else ""
    seconds = health.get("seconds")
    duration = f" ({seconds:.1f} с)".replace(".", ",") if seconds else ""
    name = label or source_name(source, health.get("kind"))
    return f"{reason} · {name} · За 5 мин{duration}: {values}{suffix}"


def interpretation(health):
    if health.get("confidence") in {"counter_only", "baseline_deviation"}:
        profile = health.get("profile") or {}
        detail = "Причина и процесс по системному счетчику не определяются."
        conclusion = ("Повышенная активность счетчика. Влияние на связь не подтверждено."
                      if health["confidence"] == "counter_only" else
                      "Показатель устойчиво выше обычного уровня. Влияние на связь не подтверждено.")
        if profile.get("ready"):
            reference = (f'Обычно {profile["median"]:.2f} на 1000 исходных сегментов, '
                         f'верхняя граница {profile["upper"]:.2f}.').replace(".", ",", 2)
        else:
            reference = f'Для обычного диапазона пока мало истории. Сопоставимых окон: {profile.get("samples", 0)}.'
        density = health.get("density")
        observed = f"Измерено {density:.2f} на 1000 исходных сегментов. ".replace(".", ",", 1) if density else ""
        evidence = health.get("evidence") or {}
        context = (f'Ошибок установления: {display_number(evidence.get("connection_attempt_failures"), "")}. '
                   f'Индекс повторов: {display_number(evidence.get("retransmission_ratio"), "retransmission_ratio")}.')
        return " ".join((conclusion, "Область измерения: весь компьютер.", detail, observed + reference, context,
                          "Если приложения теряют связь, сравни время с журналом событий."))
    if health.get("confidence") == "confirmed_metric":
        limit = health.get("threshold")
        scope = ("Весь компьютер." if health.get("kind") == "tcp" else
                 "Счетчики наблюдаемого интернет-интерфейса." if health.get("scope_mode") == "internet" else
                 "Один сетевой интерфейс.")
        return (f"{scope} Отклонение держится в двух окнах. Порог в каждом: {limit}. "
                "Сравни соседние интервалы и события приложений. Конкретный процесс по этому замеру не определен.")
    return ""


def _table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    table.setAlternatingRowColors(True)
    table.verticalHeader().hide()
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    return table


def _fill(table, rows):
    table.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            item = QTableWidgetItem(str(value))
            item.setToolTip(item.text())
            table.setItem(r, c, item)


class SystemTrend(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(190)
        self.rows = []
        self.fields = {}
        self.bucket_hours = 1

    def set_series(self, rows, key, bucket_hours):
        self.rows = [(datetime.fromisoformat(r["observed_at"]), r["sources"].get(key)) for r in rows]
        self.fields = ({
            "retransmitted_segments": "Повторные передачи", "connection_attempt_failures": "Ошибки",
            "established_resets": "Сбросы",
        } if key in {"ipv4", "ipv6"} else {
            "rx_error": "Ошибки приема", "tx_error": "Ошибки отправки",
            "rx_drop": "Отброшено на входе", "tx_drop": "Отброшено на выходе",
        })
        self.bucket_hours = bucket_hours
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = painter.font()
        font.setPointSizeF(8.5)
        painter.setFont(font)
        painter.fillRect(self.rect(), QColor(COLORS["panel"]))
        painter.setPen(QColor(COLORS["muted"]))
        known = [r for _, r in self.rows if r]
        if not known:
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "За этот период данных нет")
            return
        first, last = self.rows[0][0], self.rows[-1][0]
        span = max(1, self.bucket_hours * 3600, (last - first).total_seconds())
        peak = max(1, max(row["counts"].get(field, 0) for row in known for field in self.fields))
        area = QRectF(56, 13, max(1, self.width() - 70), max(1, self.height() - 48))
        for factor in (0, 0.5, 1):
            y = area.bottom() - area.height() * factor
            painter.setPen(QColor(COLORS["border_soft"]))
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            painter.setPen(QColor(COLORS["muted"]))
            painter.drawText(QPointF(3, y + 3), f"{peak * factor:.0f}")
        for color, field in zip(PLOT_COLORS, self.fields):
            painter.setPen(QPen(QColor(color), 2))
            previous = None
            for when, row in self.rows:
                if row is None:
                    previous = None
                    continue
                x = area.left() + area.width() * (when - first).total_seconds() / span
                y = area.bottom() - area.height() * row["counts"].get(field, 0) / peak
                point = QPointF(x, y)
                complete = row["seconds"] >= self.bucket_hours * 3420
                gap = (when - previous[0]).total_seconds() if previous else 0
                adjacent = gap == self.bucket_hours * 3600 if self.bucket_hours else abs(gap - row["seconds"]) <= 3
                if complete and previous and adjacent:
                    painter.drawLine(previous[1], point)
                painter.drawEllipse(point, 2, 2)
                previous = (when, point) if complete else None
        painter.setPen(QColor(COLORS["muted"]))
        painter.drawText(QPointF(area.left(), area.bottom() + 19), first.astimezone().strftime("%d.%m %H:%M"))
        end = last.astimezone().strftime("%d.%m %H:%M")
        if first != last:
            painter.drawText(QPointF(area.right() - painter.fontMetrics().horizontalAdvance(end),
                                     area.bottom() + 19), end)


class SystemPage(QScrollArea):
    period_changed = Signal()

    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        root = QWidget()
        self.setWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)
        self.data = {}
        self.aliases = {}
        self.selected = None
        self.status = QLabel()
        self.status.setObjectName("PageTitle")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.evidence = QLabel()
        self.evidence.setObjectName("Muted")
        self.evidence.setWordWrap(True)
        layout.addWidget(self.evidence)
        self.controls = QHBoxLayout()
        self.interface = QComboBox()
        self.interface.setAccessibleName("Интерфейс или семейство TCP")
        self.interface.currentIndexChanged.connect(self._display)
        self.controls.addWidget(self.interface, 1)
        self.period = QComboBox()
        for title, hours in (("1 час", 1), ("24 часа", 24), ("7 дней", 168), ("30 дней", 720), ("365 дней", 8760)):
            self.period.addItem(title, hours)
        self.period.setCurrentIndex(1)
        self.period.setAccessibleName("Период системы")
        self.period.currentIndexChanged.connect(lambda: self.period_changed.emit())
        self.controls.addWidget(self.period)
        self.window_selector = QComboBox()
        for value in (5, 15, 60):
            self.window_selector.addItem(f"{value} мин", str(value))
        self.window_selector.setAccessibleName("Интервал сравнения")
        self.window_selector.currentIndexChanged.connect(self._display)
        self.controls.addWidget(self.window_selector)
        self.metric_selector = QComboBox()
        self.metric_selector.setAccessibleName("Метрика графика")
        self.metric_selector.currentIndexChanged.connect(self._display)
        self.controls.addWidget(self.metric_selector)
        layout.addLayout(self.controls)
        self.trend = SystemTrend()
        layout.addWidget(self.trend)
        self.legend = QLabel()
        self.legend.setWordWrap(True)
        layout.addWidget(self.legend)
        self.coverage = QLabel()
        self.coverage.setObjectName("Muted")
        self.coverage.setWordWrap(True)
        layout.addWidget(self.coverage)
        self.metrics = _table(("Показатель", "Текущий период", "Предыдущий", "В минуту"))
        self.metrics.setMinimumHeight(190)
        layout.addWidget(self.metrics)
        layout.addWidget(QLabel("Интерфейсы и недавние изменения"))
        self.changes = _table(("Время", "Интерфейс", "Состояние", "Изменение"))
        self.changes.setMinimumHeight(150)
        layout.addWidget(self.changes)
        layout.addWidget(QLabel("Предупреждения о подключении"))
        self.alerts = _table(("Время", "Уровень", "Причина", "Источник"))
        self.alerts.setMinimumHeight(130)
        layout.addWidget(self.alerts)
        scope_button = QPushButton("Как выбраны интерфейсы")
        scope_button.setCheckable(True)
        self.scope_table = _table(("Интерфейс", "Наблюдение", "Основание"))
        self.scope_table.setMinimumHeight(170)
        self.scope_table.hide()
        scope_button.toggled.connect(self.scope_table.setVisible)
        layout.addWidget(scope_button)
        layout.addWidget(self.scope_table)
        self.archive_button = QPushButton("История прежней области")
        self.archive_button.setCheckable(True)
        self.archive_button.toggled.connect(lambda: self.period_changed.emit())
        layout.addWidget(self.archive_button)

    def local_name(self, key, kind=None):
        return self.aliases.get(key) or source_name(key, kind)

    def focus(self, details):
        if self.archive_button.isChecked():
            self.archive_button.setChecked(False)
        self.selected = (details or {}).get("source")
        if self.selected:
            self.period.setCurrentIndex(0)
        self.window_selector.setCurrentIndex(0)
        if self.selected:
            option = self.interface.findData(self.selected)
            if option != -1:
                self.interface.setCurrentIndex(option)
        self._selected_reason = (details or {}).get("reason")
        self._display()
        if self.selected and self.selected != self.interface.currentData():
            self._selected_reason = (details or {}).get("reason")

    def render(self, data, *, enabled, stale=False, aliases=None):
        self.data = data or {}
        self.aliases = aliases or {}
        scope = self.data.get("scope") or {}
        archived = self.archive_button.isChecked()
        health = self.data.get("health") or {}
        self.evidence.hide()
        if archived:
            self.status.setText("Справочно: история прежней области мониторинга")
        elif not scope:
            self.status.setText("Ожидается замер интернет-маршрута.")
        elif not enabled:
            self.status.setText("Сбор выключен. Показана сохраненная история.")
        elif stale:
            self.status.setText("Системные данные устарели. Показана сохраненная история.")
        else:
            summary = health_text(health)
            if health.get("source"):
                name = self.local_name(health["source"], health.get("kind"))
                severity = {"red": "Серьезная проблема", "yellow": "Предупреждение",
                            "gray": "Наблюдение"}.get(health["level"], "Состояние")
                self.status.setText(f"{severity} · {name}")
                self.evidence.setText(health_text(health, label=name) + "\n" + interpretation(health))
                self.evidence.show()
            else:
                self.status.setText(SCOPE_REASONS.get(scope.get("reason"), summary)
                                    if health.get("level") == "gray" else summary)
        name = self.selected or self.interface.currentData() or "ipv4"
        if archived:
            self.display_series = self.data.get("previous_area", []) if scope else self.data.get("series", [])
            sources = {"ipv4": "tcp", "ipv6": "tcp"}
        else:
            self.display_series = self.data.get("series", []) if scope else []
            sources = {row["id"]: row["kind"] for row in self.data.get("interfaces", [])} if scope else {}
        for entry in self.display_series:
            for key, source in entry["sources"].items():
                sources.setdefault(key, source["kind"])
        with QSignalBlocker(self.interface):
            self.interface.clear()
            for key, kind in sources.items():
                self.interface.addItem(self.local_name(key, kind), key)
            self.interface.setCurrentIndex(max(0, self.interface.findData(name)))
        self.selected = None
        self._display()
        changes = [
            (self._time(item["observed_at"]), self.local_name(item["interface"], item["kind"]),
             OPERATIONS.get(item["after"], "Неизвестно"), OPERATIONS.get(item["before"], "Неизвестно"))
            for item in self.data.get("changes", []) if archived or item["interface"] in sources
        ]
        changes.extend(("последний замер", self.local_name(item["id"], item["kind"]),
                        OPERATIONS.get(item["status"], "Неизвестно"), "") for item in self.data.get("interfaces", []))
        _fill(self.changes, changes)
        _fill(self.alerts, [(self._time(item["observed_at"]),
                             {"green": "Восстановление", "yellow": "Предупреждение", "red": "Серьезная проблема"}[item["level"]],
                             REASONS.get(item.get("cleared", item["reason"]), item["reason"])
                             + (" · прежняя область" if item.get("scope_mode") != "internet" else ""),
                             self.local_name(item.get("source"), item.get("kind"))
                             if item.get("source") else "")
                            for item in self.data.get("alerts", []) if archived or item.get("scope_mode") == "internet"])
        _fill(self.scope_table, [
            (self.local_name(row["id"], row["kind"]), "Включен" if row["included"] else "Исключен",
             ", ".join(ROUTE_REASONS[reason] for reason in row["evidence"])
             if row["included"] else ROUTE_REASONS.get(row["reason"], "Маршрут не подтвержден"))
            for row in scope.get("interfaces", [])
        ])

    @staticmethod
    def _time(stamp):
        return datetime.fromisoformat(stamp).astimezone().strftime("%d.%m %H:%M:%S")

    def _display(self):
        key = self.interface.currentData()
        archived = self.archive_button.isChecked()
        self.trend.set_series(getattr(self, "display_series", []), key,
                              1 if archived else self.data.get("series_hours", 1))
        selection = getattr(self, "_selected_reason", None)
        selected = {
            "retransmissions": "retransmitted_segments", "connection_resets": "established_resets",
            "connection_failures": "connection_attempt_failures", "interface_rx": "rx_error", "interface_tx": "tx_error",
        }.get(selection, self.metric_selector.currentData())
        self._selected_reason = None
        with QSignalBlocker(self.metric_selector):
            self.metric_selector.clear()
            self.metric_selector.addItem("Все показатели", "")
            for name, label in self.trend.fields.items():
                self.metric_selector.addItem(label, name)
            self.metric_selector.setCurrentIndex(max(0, self.metric_selector.findData(selected)))
        if self.metric_selector.currentData() in self.trend.fields:
            name = self.metric_selector.currentData()
            self.trend.fields = {name: self.trend.fields[name]}
        self.legend.setText(" · ".join(f'<span style="color:{color}">{label}</span>'
                                     for color, label in zip(PLOT_COLORS, self.trend.fields.values())))
        pair = {} if archived else self.data.get("windows", {}).get(self.window_selector.currentData(), {})
        current = pair.get("current", {}).get(key)
        previous = pair.get("previous", {}).get(key)
        values = measurements(current) if current else {}
        past = measurements(previous) if previous else {}
        fields = TCP_FIELDS if key in {"ipv4", "ipv6"} else INTERFACE_FIELDS
        self.coverage.setText(
            f'В текущем интервале измерено {current["seconds"] / 60:.1f} мин. '
            "Пробелы на графике означают пропущенные измерения." if current else "В текущем интервале нет замера."
        )
        _fill(self.metrics, [
            (label, display_number(values.get(name), name), display_number(past.get(name), name),
             f'{values[name] * 60 / current["seconds"]:.1f}'.replace(".", ",")
             if current and current["seconds"] and name in values and not name.endswith("_ratio") else "—")
            for name, label in fields.items()
        ])
