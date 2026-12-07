"""Qt panels for public diagnostics and local-only results."""
from __future__ import annotations

from datetime import datetime
import time

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QFormLayout, QGridLayout, QLabel, QMessageBox,
                               QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget)

from .network_active import INTERVALS, MINIMUMS, read_settings, save_settings
from .network_browser import start_browser_check


NAMES = {"internet": "Доступность интернета", "ipv4": "Внешний IPv4", "ipv6": "Внешний IPv6",
         "dns": "Системный DNS", "stun": "Проверка UDP через STUN", "ownership": "Владелец и страна по реестру",
         "direct": "Прямые пробы TCP и ICMP",
         "reputation": "Репутация адреса", "services": "Ресурсы ИИ-сервисов",
         "claude": "Claude", "codex": "Codex / OpenAI", "grok": "Grok", "antigravity": "Antigravity"}
STATUS = {
    "ok": "Доступно", "slow": "Высокая задержка", "all_failed": "Внешние пробы не ответили",
    "dns": "Ошибка разрешения имени", "proxy_dns": "Имя прокси не разрешилось", "tcp": "Ошибка соединения",
    "tls": "Ошибка защищенного соединения", "timeout": "Истекло время ожидания",
    "connection_closed": "Соединение прервано", "proxy_auth": "Прокси запросил авторизацию",
    "authorization": "Ресурс ответил отказом в доступе", "rate_limit": "Ресурс ограничил частоту обращений",
    "http": "Ресурс вернул ошибку", "remote_error": "Есть ответ, но ресурсы вернули ошибки",
    "redirect": "Ресурс перенаправил запрос",
    "proxy_policy": "Прямая проба пропущена из-за правил прокси",
    "udp_timeout": "Ответ UDP не получен", "udp_error": "Ошибка UDP",
    "unsupported": "Нет доступной проверки", "unavailable": "Нет результата",
    "invalid_response": "Ответ не распознан", "no_records": "Записей нет",
    "nxdomain": "Имя отсутствует", "listed": "Есть совпадение", "no_match": "Совпадение не найдено",
}
INCIDENTS = {"none": "о публичных инцидентах не сообщается", "minor": "частичное нарушение",
             "major": "серьезный инцидент", "critical": "критический инцидент", "maintenance": "обслуживание"}
CONSENT = (
    "Проверки обращаются к фиксированному набору внешних ресурсов. Они видят адрес этого запроса и его время. "
    "RIPEstat получит внешний адрес для справки о сети. Системный DNS получит имена целей, обратную запись "
    "адреса и запросы к SpamCop и Akamai. Проверка UDP использует STUN Cloudflare. "
    "Публичные ресурсы Anthropic, OpenAI, xAI и Google проверяются без входа в аккаунт. "
    "История хранится локально 14 дней. Браузерная проверка запускается отдельно."
)


def _stamp(value):
    return datetime.fromtimestamp(value).strftime("%d.%m %H:%M:%S") if value else "нет замера"


def _status(value):
    return STATUS.get(value, "Нет данных")


def _measurement(row):
    code = f' ({row["code"]})' if "code" in row else ""
    timing = f', {row["ms"]} мс' if row.get("ms") is not None else ""
    return _status(row.get("status")) + code + timing


def internet_text(report):
    settings = report["settings"]
    row = report["jobs"].get("internet")
    if not settings["enabled"] or not settings["categories"]["internet"]:
        return "Активные интернет-пробы выключены. Ниже показаны пассивные счетчики."
    if not row:
        return "Ожидается первая внешняя проба на текущем маршруте."
    lines = [f'{_measurement(row)}. Проверено {_stamp(row["at"])}. Следующая проба {_stamp(row["next_at"])}.']
    for source, value in row.get("targets", {}).items():
        lines.append(f"{source}  {_measurement(value)}")
        stat = report.get("quality", {}).get(source)
        if stat and stat["requests"]:
            rate = stat["failed"] / stat["requests"] * 100
            variation = stat["variation_ms"]
            lines.append(f'  Неуспешные запросы {stat["failed"]} из {stat["requests"]} ({rate:.1f}%). '
                         + (f'Изменчивость между соседними ответами {variation} мс.' if variation is not None else ""))
    lines.append("Задержка измерена до ответа HTTPS. Доля неуспешных запросов относится к этим пробам.")
    for outage in report.get("outages", ())[:8]:
        until = _stamp(outage["end"]) if outage["end"] else "восстановление еще не зафиксировано"
        lines.append(f'Недоступность проб с {_stamp(outage["start"])} до {until}, '
                     f'подтверждено не менее {outage["minimum_seconds"]} с.')
    if direct := report["jobs"].get("direct"):
        lines.append(f'Прямые пробы к {direct["source"]}  {_status(direct["status"])}. {_stamp(direct["at"])}.')
        if "tcp" in direct:
            lines.append(f'  Установка TCP: {_measurement(direct["tcp"])}.')
            icmp = direct["icmp"]
            if icmp["sent"]:
                lines.append(f'  Ответы ICMP: {icmp["received"]} из {icmp["sent"]}. Возможна фильтрация запросов.')
    return "\n".join(lines)


def services_text(report):
    lines = ["Проверяется публичный сетевой путь процесса диагностики. "
             'События рабочих подключений открываются во вкладке "События".']
    for job in ("claude", "codex", "grok", "antigravity"):
        row = report["jobs"].get(job)
        if not row:
            lines.append(f"{NAMES[job]}  Нет актуального замера")
            continue
        official = row["official"]
        lines.append(f'{NAMES[job]}  {_stamp(row["at"])}. Следующая проверка {_stamp(row["next_at"])}.')
        lines.append(f'  {row["public"]["source"]}  {_measurement(row["public"])}.')
        indicator = INCIDENTS.get(official.get("indicator"))
        if official["source"]:
            lines.append(f'  {official["source"]}  {indicator or _measurement(official)}.')
        else:
            lines.append("  Отдельная публичная лента инцидентов не подключена.")
        for item in report.get("recent", {}).get(job, ())[1:]:
            if item.get("status") != "ok" or item.get("official", {}).get("indicator") in {
                "minor", "major", "critical", "maintenance"
            }:
                lines.append(f'  {_stamp(item["at"])}  {_measurement(item["public"])}')
    return "\n".join(lines)


def security_text(report):
    lines = ["Адреса HTTPS относятся к процессу AI Limits Monitor. Адреса браузера показаны отдельно."]
    jobs = report["jobs"]
    for job in ("ipv4", "ipv6", "dns", "stun", "ownership4", "ownership6", "reputation4", "reputation6"):
        row = jobs.get(job)
        if not row:
            continue
        name = NAMES.get(job) or f'{NAMES[job[:-1]]} IPv{job[-1]}'
        lines.append(f'{name}  {_measurement(row)}. {_stamp(row["at"])}. Далее {_stamp(row["next_at"])}.')
        if row.get("source"):
            lines.append(f'  Источник {row["source"]}.')
        if row.get("address"):
            lines.append(f'  Адрес {row["address"]}.')
        if job.startswith("ownership"):
            asns = ", ".join("AS" + item for item in row["asns"]) or "нет сведений"
            operator = row["operator"] or "нет сведений"
            countries = ", ".join(row["countries"]) or "нет сведений"
            ptr = ", ".join(item for item in row["ptr"] if item) or _status(row["ptr_status"])
            lines.extend((f"  Автономные системы {asns}. Оператор сети по реестру {operator}.",
                          f"  Страна регистрации {countries}. Обратная запись PTR {ptr}."))
        if job.startswith("reputation"):
            for entry in row.get("lists", ()):
                lines.append(f'  {entry["source"]}. {entry["purpose"]}. {_status(entry["status"])}'
                             + (f' ({entry["match"]}).' if entry.get("match") else "."))
            history = report.get("recent", {}).get(job, ())[1:]
            lines.extend(f'  {_stamp(item["at"])}  {item["address"]}  {_status(item["status"])}'
                         for item in history)
            lines.append("  Этот почтовый список показывает только сведения о рассылках. Доступ к ИИ проверяется отдельно.")
        if job == "dns":
            configured = ", ".join(row["configured"]) or "нет данных"
            lines.append(f"  Настроенные резолверы подключенных интерфейсов Windows {configured}.")
            for domain, value in row["checks"].items():
                lines.append(f"  {domain}  {_measurement(value)}")
            observed = ", ".join(row["observed_resolver"]) or _status(row["resolver_status"])
            lines.append(f'  Выход рекурсивного резолвера по данным Akamai ({row["resolver_source"]}): {observed}.')
            lines.append("  Выход DNS браузера и использование DNS через HTTPS из этой проверки не видны.")
    for family, changes in report.get("address_history", {}).items():
        if len(changes) > 1:
            lines.append(f"История смены адреса {NAMES[family]}")
            lines.extend(f'  {_stamp(entry["at"])}  {entry["address"]}' for entry in changes[:12])
    browser = report.get("browser")
    if browser:
        lines.append(f'Браузер  {_stamp(browser["at"])}. WebRTC: {_status(browser["status"])}.')
        for family in ("ipv4", "ipv6"):
            lines.append(f'  {NAMES[family]} через HTTPS: {browser[family] or "нет результата"}.')
        for candidate in browser["candidates"]:
            kind = {"host": "локальный кандидат", "srflx": "адрес, видимый серверу",
                    "prflx": "адрес, видимый участнику", "relay": "адрес ретранслятора"}[candidate["type"]]
            lines.append(f'  {kind}: {candidate.get("address", "имя mDNS")}.')
        lines.append("Измерены кандидаты WebRTC без внешнего STUN. Ожидаемый маршрут задается за пределами приложения.")
    return "\n".join(lines)


def result_label():
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setWordWrap(True)
    return label


class ActivePanel(QScrollArea):
    def __init__(self, folder, refresh):
        super().__init__()
        self.folder = folder
        self.refresh = refresh
        self._browser_done = None
        self._browser_until = 0
        self.setWidgetResizable(True)
        root = QWidget()
        self.setWidget(root)
        layout = QVBoxLayout(root)
        self.enabled = QCheckBox("Активная диагностика")
        layout.addWidget(self.enabled)
        self.categories = {}
        self.intervals = {}
        has_config = (folder / "network-active.json").is_file()
        settings = read_settings(folder)
        self.enabled.setChecked(settings["enabled"])
        actions = QGridLayout()
        layout.addLayout(actions)
        save = QPushButton("Сохранить настройки")
        save.clicked.connect(self._save)
        actions.addWidget(save, 0, 0)
        self.run = QPushButton("Проверить сейчас")
        self.run.clicked.connect(self._run)
        actions.addWidget(self.run, 0, 1)
        self.browser = QPushButton("Проверить в браузере")
        self.browser.clicked.connect(self._browser)
        actions.addWidget(self.browser, 1, 0)
        category_button = QPushButton("Категории и интервалы")
        category_button.setCheckable(True)
        category_button.setChecked(not settings["enabled"])
        actions.addWidget(category_button, 1, 1)
        actions.setColumnStretch(2, 1)
        self.notice = result_label()
        layout.addWidget(self.notice)
        options = QWidget()
        options_layout = QVBoxLayout(options)
        options_layout.setContentsMargins(0, 0, 0, 0)
        consent = result_label()
        consent.setText(CONSENT)
        options_layout.addWidget(consent)
        form = QFormLayout()
        options_layout.addLayout(form)
        layout.addWidget(options)
        options.setVisible(category_button.isChecked())
        category_button.toggled.connect(options.setVisible)
        for name in INTERVALS:
            check = QCheckBox(NAMES[name])
            check.setChecked(settings["categories"][name] if has_config else name not in {"stun", "reputation", "direct"})
            interval = QSpinBox()
            interval.setRange(MINIMUMS[name], 7 * 86400)
            interval.setValue(settings["intervals"][name])
            interval.setSuffix(" с")
            interval.setAccessibleName(f"Интервал проверки {NAMES[name]}")
            form.addRow(check, interval)
            self.categories[name] = check
            self.intervals[name] = interval
        self.results = result_label()
        layout.addWidget(self.results)
        layout.addStretch()

    def render(self, report, passive_enabled):
        settings = report["settings"]
        enabled = settings["enabled"] and passive_enabled
        self.run.setEnabled(enabled)
        pending = self._browser_done and not self._browser_done.is_set() and time.monotonic() < self._browser_until
        self.browser.setEnabled(enabled and not pending)
        if settings["enabled"] and not passive_enabled:
            self.notice.setText("Включи пассивный сбор, чтобы фоновый сборщик мог запустить проверки.")
        self.results.setText(security_text(report))

    def _save(self):
        previous = read_settings(self.folder)
        enabled = self.enabled.isChecked()
        if enabled and not previous["enabled"]:
            if QMessageBox.question(self, "Включить внешние сетевые проверки?", CONSENT) != QMessageBox.StandardButton.Yes:
                self.enabled.setChecked(False)
                return
        try:
            save_settings(self.folder, {"enabled": enabled, "requested_at": previous["requested_at"],
                          "categories": {name: check.isChecked() for name, check in self.categories.items()},
                          "intervals": {name: interval.value() for name, interval in self.intervals.items()}})
        except OSError:
            self.notice.setText("Настройки не сохранены.")
            return
        self.notice.setText("Настройки сохранены.")
        self.refresh()

    def _run(self):
        settings = read_settings(self.folder)
        now = int(time.time())
        if now - settings["requested_at"] < 45:
            self.notice.setText("Недавний запрос уже передан сборщику.")
            return
        try:
            save_settings(self.folder, {**settings, "requested_at": now})
        except OSError:
            self.notice.setText("Не удалось передать запрос сборщику.")
            return
        self.notice.setText("Запрошены пробы. Минимальные интервалы и паузы после ошибок учитываются.")
        self.refresh()

    def _browser(self):
        try:
            url, self._browser_done = start_browser_check(self.folder)
        except (OSError, ValueError):
            self.notice.setText("Проверка браузера недоступна. Дождись первого замера текущего подключения.")
            return
        self._browser_until = time.monotonic() + 180
        self.browser.setEnabled(False)
        if not QDesktopServices.openUrl(QUrl(url)):
            self._browser_done.set()
            self.notice.setText("Не удалось открыть браузер.")
        else:
            self.notice.setText("Подтверди запуск на открывшейся странице. Результат появится здесь.")
