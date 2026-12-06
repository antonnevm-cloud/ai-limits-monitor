"""Native application window. The compact widget continues to own collection."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QFrame, QGridLayout, QHBoxLayout,
                               QLabel, QMainWindow, QPushButton, QScrollArea, QStackedWidget,
                               QSizePolicy, QVBoxLayout, QWidget)

from . import APP_NAME, APP_VERSION
from .icon import brand_svg
from .network_dialog import pulse_caption
from .qt_theme import build_stylesheet
from .quota_monitor import _command_icon

SECTIONS = (
    ("overview", "Обзор"), ("limits", "Лимиты"), ("analytics", "Аналитика"),
    ("network", "Сеть"), ("settings", "Настройки"),
)


class Dashboard(QMainWindow):
    def __init__(self, monitor, *, network_supported: bool):
        super().__init__()
        self.monitor = monitor
        self.setWindowIcon(monitor.windowIcon())
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self.setMinimumSize(780, 520)
        self.resize(1380, 860)
        self.setStyleSheet(build_stylesheet() + """
            QFrame#DashboardRail { background: #171d26; border-right: 1px solid #2a3642; }
            QPushButton#NavSection {
                text-align: left; background: transparent; border: 1px solid transparent;
                padding: 8px; min-height: 28px;
            }
            QPushButton#NavSection:hover { background: #222f3e; }
            QPushButton#NavSection:checked { background: #224b78; border-color: #315d8a; }
            QLabel#DashboardBrand { font-size: 13pt; font-weight: 650; }
        """)
        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        rail = QFrame()
        rail.setObjectName("DashboardRail")
        rail.setMaximumWidth(185)
        navigation = QVBoxLayout(rail)
        navigation.setContentsMargins(10, 15, 10, 10)
        navigation.setSpacing(5)
        brand_line = QHBoxLayout()
        icon = QSvgWidget(str(brand_svg()))
        icon.setFixedSize(21, 21)
        brand_line.addWidget(icon)
        brand = QLabel(APP_NAME)
        brand.setObjectName("DashboardBrand")
        brand.setWordWrap(True)
        brand_line.addWidget(brand, 1)
        navigation.addLayout(brand_line)
        navigation.addSpacing(10)
        self.stack = QStackedWidget()
        self.pages = {}
        self.buttons = {}
        self.group = QButtonGroup(self)
        actions = {
            "overview": monitor.open_overview,
            "limits": monitor.open_limits_detail,
            "analytics": monitor.open_detail,
            "network": monitor.open_network,
            "settings": monitor.open_dashboard_settings,
        }
        for key, title in SECTIONS:
            button = QPushButton(title)
            button.setObjectName("NavSection")
            button.setCheckable(True)
            button.setIcon(_command_icon(key))
            button.clicked.connect(actions[key])
            if key == "network" and not network_supported:
                button.setEnabled(False)
                button.setToolTip("Сетевой сбор доступен в Windows.")
            navigation.addWidget(button)
            self.group.addButton(button)
            self.buttons[key] = button
        navigation.addStretch()
        widget = QPushButton("Виджет")
        widget.setToolTip("Показать компактный виджет")
        widget.clicked.connect(monitor.show_normal)
        navigation.addWidget(widget)
        layout.addWidget(rail)
        layout.addWidget(self.stack, 1)
        self.add_page("overview", self._overview())
        self.add_page("settings", self._settings(network_supported))

    def add_page(self, name, widget):
        page = widget
        if name == "analytics":
            page = QScrollArea()
            page.setFrameShape(QFrame.Shape.NoFrame)
            page.setWidgetResizable(True)
            page.setWidget(widget)
        self.stack.addWidget(page)
        self.pages[name] = page

    def display(self, name):
        self.stack.setCurrentWidget(self.pages[name])
        self.buttons[name].setChecked(True)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint,
                           name == "limits" and self.pages[name].topmost)
        self.show()
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()

    def _page(self, heading):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(14)
        title = QLabel(heading)
        title.setObjectName("AppTitle")
        layout.addWidget(title)
        return widget, layout

    def _overview(self):
        widget, layout = self._page("Обзор")
        cards = QGridLayout()
        cards.setSpacing(12)
        self.overview_values = {}
        for column, (key, title, action) in enumerate((
            ("limits", "Данные о лимитах", self.monitor.open_limits_detail),
            ("analytics", "Аналитика использования", self.monitor.open_detail),
            ("network", "Сетевой мониторинг", self.monitor.open_network),
        )):
            card = QFrame()
            card.setObjectName("MetricCard")
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            body = QVBoxLayout(card)
            body.setContentsMargins(14, 14, 14, 14)
            label = QLabel(title)
            label.setObjectName("MetricLabel")
            body.addWidget(label)
            value = QLabel()
            value.setObjectName("MetricValue")
            value.setWordWrap(True)
            self.overview_values[key] = value
            body.addWidget(value, 1)
            button = QPushButton(self.buttons[key].text())
            button.clicked.connect(action)
            button.setEnabled(self.buttons[key].isEnabled())
            body.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)
            cards.addWidget(card, 0, column)
            cards.setColumnStretch(column, 1)
        layout.addLayout(cards)
        layout.addStretch(1)
        return widget

    def _settings(self, network_supported):
        widget, layout = self._page("Настройки")
        cards = QGridLayout()
        cards.setSpacing(12)
        for index, (heading, detail, title, action) in enumerate((
            ("Виджет", "Период опроса, прозрачность, показ агентов и оплата подписок.",
             "Настроить виджет", self.monitor.open_settings),
            ("Источники квот", "Настройки локальных клиентов и способов подключения.",
             "Подключения и вход", self.monitor.open_connections),
            ("Сетевая диагностика", "Пассивный сбор, интервал замеров и локальный отчет.",
             "Открыть настройки сети", self.monitor.open_network),
        )):
            card = QFrame()
            card.setObjectName("ContentPanel")
            panel = QVBoxLayout(card)
            panel.setContentsMargins(14, 14, 14, 14)
            label = QLabel(heading)
            label.setObjectName("PageTitle")
            panel.addWidget(label)
            text = QLabel(detail)
            text.setObjectName("Muted")
            text.setWordWrap(True)
            panel.addWidget(text)
            button = QPushButton(title)
            button.clicked.connect(action)
            button.setEnabled(index != 2 or network_supported)
            panel.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)
            cards.addWidget(card, index // 2, index % 2)
            cards.setColumnStretch(index % 2, 1)
        layout.addLayout(cards)
        if network_supported:
            notifications = QCheckBox("Уведомлять о серьезных сетевых проблемах")
            notifications.setChecked(self.monitor.network_notifications_enabled())
            notifications.toggled.connect(self.monitor.set_network_notifications)
            layout.addWidget(notifications)
        layout.addStretch()
        return widget

    def update_overview(self, states, pulse):
        reports = [state for state in states.values() if state.snapshot.has_data()]
        live = sum(state.live for state in reports)
        self.overview_values["limits"].setText(
            f"С данными: {len(reports)} · онлайн: {live}" if reports else "Нет снимков"
        )
        self.overview_values["analytics"].setText("Треды, проекты и модели")
        self.overview_values["network"].setText(
            pulse_caption(pulse) if self.buttons["network"].isEnabled() else "Доступно в Windows"
        )
