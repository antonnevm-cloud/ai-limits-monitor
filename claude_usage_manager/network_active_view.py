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
    "policy_unknown": "Маршрут ограничен: применимая политика не подтверждена",
    "policy_restricted": "Действующая политика ограничивает проверку",
    "ipv6_no_route": "Локальный внешний маршрут IPv6 отсутствует",
    "ipv6_no_address": "У подходящего маршрута нет активного адреса IPv6",
    "ipv6_no_route_address": "У интерфейса внешнего маршрута нет подходящего адреса IPv6",
    "ipv6_route_unknown": "Не удалось прочитать маршруты IPv6",
    "ipv6_direct_unavailable": "Прямой маршрут IPv6 неприменим",
    "partial": "Неполный результат", "no_observation": "Сервер не увидел подтвержденных запросов",
    "no_external_candidate": "Внешний кандидат STUN не получен",
    "invalid_response": "Ответ не распознан", "no_records": "Записей нет",
    "nxdomain": "Имя отсутствует", "listed": "Есть совпадение", "no_match": "Совпадение не найдено",
}
ROUTES = {"windows_direct": "Windows выбрала прямой HTTPS-маршрут", "windows_proxy": "Windows выбрала прокси для HTTPS"}
POLICY = {
    "pac_raw_route": "Сценарий автоматической настройки известен для веб-запросов. Для прямого протокола маршрут не подтвержден.",
    "environment_proxy": "Задан прокси в окружении. Для этой проверки его маршрут не подтвержден.",
    "configured_proxy": "Задан системный прокси. Разрешение на прямой запрос не подтверждено.",
    "proxy_autodetection": "Включено автообнаружение прокси. Разрешение на прямой запрос не подтверждено.",
    "policy_read": "Не удалось прочитать применимые настройки Windows.",
    "windows_https_route": "Windows не вернула решение о маршруте этого веб-запроса.",
    "browser_udp": "Политика браузера запрещает обычную отправку UDP вне прокси.",
    "browser_policy": "Применимые правила выбранного браузера не удалось подтвердить.",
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
EXTRA_CONSENT = ("При включении DroneBL получит DNS-запрос с IPv4-адресом. Данные Spamhaus DROP загружаются "
                 "раз в сутки, совпадения проверяются на этом компьютере. ident.me при необходимости "
                 "получит HTTPS-запрос на проверку IPv6. Серверы видят адрес обращения.")


def _stamp(value):
    return datetime.fromtimestamp(value).strftime("%d.%m %H:%M:%S") if value else "нет замера"


def _status(value):
    return STATUS.get(value, "Нет данных")


def _measurement(row):
    code = f' ({row["code"]})' if "code" in row else ""
    timing = f', {row["ms"]} мс' if row.get("ms") is not None else ""
    return _status(row.get("status")) + code + timing


def _route(row):
    return ROUTES.get(row.get("route")) or POLICY.get(row.get("reason"))


def internet_text(report):
    settings = report["settings"]
    row = report["jobs"].get("internet")
    if not settings["enabled"] or not settings["categories"]["internet"]:
        return "Активные интернет-пробы выключены. Ниже показаны пассивные счетчики."
    if not row:
        return "Ожидается первая внешняя проба на текущем маршруте."
    lines = [f'{_measurement(row)}. Проверено {_stamp(row["at"])}. Следующая проба {_stamp(row["next_at"])}.']
    if report.get("last_internet_success"):
        lines.append(f'Последняя успешная проба {_stamp(report["last_internet_success"])}.')
    for source, value in row.get("targets", {}).items():
        lines.append(f"{source}  {_measurement(value)}")
        if route := _route(value):
            lines.append(f"  {route}")
        stat = report.get("quality", {}).get(source)
        if stat and stat["requests"]:
            rate = stat["failed"] / stat["requests"] * 100
            variation = stat["variation_ms"]
            lines.append(f'  Неуспешные запросы {stat["failed"]} из {stat["requests"]} ({rate:.1f}%). '
                         + (f'Изменчивость между соседними ответами {variation} мс.' if variation is not None else ""))
            if stat.get("mean_ms") is not None:
                lines.append(f'  Среднее {stat["mean_ms"]} мс. Медиана {stat["median_ms"]} мс. '
                             f'95-й процентиль {stat["p95_ms"]} мс.')
    lines.append("Задержка измерена до ответа HTTPS. Доля неуспешных запросов относится к этим пробам.")
    for outage in report.get("outages", ())[:8]:
        until = _stamp(outage["end"]) if outage["end"] else "восстановление еще не зафиксировано"
        lines.append(f'Недоступность проб с {_stamp(outage["start"])} до {until}, '
                     f'подтверждено не менее {outage["minimum_seconds"]} с.')
    if direct := report["jobs"].get("direct"):
        lines.append(f'Прямые пробы к {direct["source"]}  {_status(direct["status"])}. {_stamp(direct["at"])}.')
        if reason := _route(direct):
            lines.append(f"  {reason}")
        if "tcp" in direct:
            lines.append(f'  Установка TCP: {_measurement(direct["tcp"])}.')
            icmp = direct["icmp"]
            if icmp["sent"]:
                missed = icmp["sent"] - icmp["received"]
                lines.append(f'  Эхо-запросы ICMP: {icmp["received"]} ответов, {missed} без ответа. '
                             "Результат относится к этой цели и может зависеть от фильтрации.")
                if times := icmp.get("rtt_ms"):
                    lines.append("  Время ответа ICMP: " + ", ".join(str(ms) for ms in times) + " мс.")
    if len(report.get("timeline", ())) > 1:
        lines.append("Последние замеры")
        lines.extend(f'  {_stamp(item["at"])}  {_measurement(item)}' for item in report["timeline"][:6])
    return "\n".join(lines)


def services_text(report, agent_events=None, agent_routes=None):
    lines = ["Проверяется публичный сетевой путь процесса диагностики. "
             'События рабочих подключений открываются во вкладке "События".']
    for job in ("claude", "codex", "grok", "antigravity"):
        observed = (agent_routes or {}).get(job)
        route_text = (f'  Рабочие соединения: подтвержденный интерфейс {observed["direct"]}, '
                      f'локальный или внутренний участок {observed["local_or_proxy"]}, '
                      f'маршрут не установлен {observed["unknown"]}.') if observed else (
                          "  Рабочие соединения в последнем замере не наблюдались."
                      )
        row = report["jobs"].get(job)
        if not row:
            lines.append(f"{NAMES[job]}  Нет актуального замера")
            lines.append(route_text)
            lines.extend(f"  Рабочий агент: {event}" for event in (agent_events or {}).get(job, ()))
            continue
        official = row["official"]
        lines.append(f'{NAMES[job]}  {_stamp(row["at"])}. Следующая проверка {_stamp(row["next_at"])}.')
        lines.append(f'  {row["public"]["source"]}  {_measurement(row["public"])}.')
        if route := _route(row["public"]):
            lines.append(f"  {route}")
        indicator = INCIDENTS.get(official.get("indicator"))
        if official["source"]:
            lines.append(f'  {official["source"]}  {indicator or _measurement(official)}.')
        else:
            lines.append("  Отдельная публичная лента инцидентов не подключена.")
        lines.append(route_text)
        for item in report.get("recent", {}).get(job, ())[1:]:
            if item.get("status") != "ok" or item.get("official", {}).get("indicator") in {
                "minor", "major", "critical", "maintenance"
            }:
                lines.append(f'  {_stamp(item["at"])}  {_measurement(item["public"])}')
        lines.extend(f"  Рабочий агент: {event}" for event in (agent_events or {}).get(job, ()))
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
        if route := _route(row):
            lines.append(f"  {route}")
        if row.get("address"):
            lines.append(f'  Адрес {row["address"]}.')
        if job == "ipv6" and "checks" in row:
            lines.append("  Поддержка IPv6 системой: " + ("есть." if row["system_support"] else "отсутствует."))
            for domain, check in row["checks"].items():
                local = check["local"]
                count = local.get("addresses")
                count_text = str(count) if count is not None else "не установлено"
                timing = f', {check["dns_ms"]} мс' if check.get("dns_ms") is not None else ""
                connection = ROUTES.get(check.get("transport_route"), "маршрут HTTPS не подтвержден")
                lines.append(f'  {domain}: AAAA {_status(check["aaaa"])}{timing}. Нелокальных адресов {count_text}.')
                lines.append(f'  {_status(local["status"])}. {connection}. HTTPS: {_status(check["transport"])}.')
        if job.startswith("ownership"):
            asns = ", ".join("AS" + item for item in row["asns"]) or "нет сведений"
            operator = row["operator"] or "нет сведений"
            countries = ", ".join(row["countries"]) or "нет сведений"
            ptr = ", ".join(item for item in row["ptr"] if item) or _status(row["ptr_status"])
            lines.extend((f"  Автономные системы {asns}. Оператор сети по реестру {operator}.",
                          f"  Страна регистрации {countries}. Обратная запись PTR {ptr}."))
        if job.startswith("reputation"):
            for entry in row.get("lists", ()):
                label = entry.get("name", entry["source"])
                families = ", ".join("IPv" + str(item) for item in entry.get("families", (4,)))
                lines.append(f'  {label} ({families}). {entry["purpose"]}. {_status(entry["status"])}'
                             + (f' ({entry["match"]}).' if entry.get("match") else ".")
                             + f' Проверено {_stamp(entry.get("checked_at", row["at"]))}.')
                if entry.get("dataset_at") and entry.get("credit"):
                    lines.append(f'  Данные на {_stamp(entry["dataset_at"])}. {entry["credit"]}.')
            history = report.get("recent", {}).get(job, ())[1:]
            lines.extend(f'  {_stamp(item["at"])}  {item["address"]}  {_status(item["status"])}'
                         for item in history)
            lines.append("  Почтовые списки и список диапазонов имеют разные назначения. Доступ к ИИ проверяется отдельно.")
        if job == "dns":
            configured = ", ".join(row["configured"]) or "нет данных"
            lines.append(f"  Настроенные резолверы подключенных интерфейсов Windows {configured}.")
            for domain, value in row["checks"].items():
                lines.append(f"  {domain}  {_measurement(value)}")
            observed = ", ".join(row["observed_resolver"]) or _status(row["resolver_status"])
            lines.append(f'  Выход рекурсивного резолвера по данным Akamai ({row["resolver_source"]}): {observed}.')
            lines.append("  DNS выбранного браузера измеряется при запуске браузерной проверки.")
    for family, changes in report.get("address_history", {}).items():
        if len(changes) > 1:
            lines.append(f"История смены адреса {NAMES[family]}")
            lines.extend(f'  {_stamp(entry["at"])}  {entry["address"]}' for entry in changes[:12])
    modes = report.get("browser_modes") or ({"local": report["browser"]} if report.get("browser") else {})
    for mode, browser in modes.items():
        mode_name = "расширенная проверка" if mode == "external" else "локальная проверка"
        lines.append(f'Браузер, {mode_name}  {_stamp(browser["at"])}. WebRTC: {_status(browser["status"])}.')
        for family in ("ipv4", "ipv6"):
            lines.append(f'  {NAMES[family]} через HTTPS: {browser[family] or _status(browser.get(family + "_state"))}.')
        for candidate in browser["candidates"]:
            kind = {"host": "локальный кандидат", "srflx": "адрес, видимый серверу",
                    "prflx": "адрес, видимый участнику", "relay": "адрес ретранслятора"}[candidate["type"]]
            lines.append(f'  {kind}: {candidate.get("address", "имя mDNS")}.')
        if stun := browser.get("stun"):
            lines.append(f'  STUN {stun["source"]}: {_status(stun["status"])}.')
            if reason := POLICY.get(stun.get("reason")):
                lines.append(f"  {reason}")
        if observed := browser.get("dns"):
            lines.append(f'  DNS браузера по данным {observed["source"]}: {_status(observed["status"])}. '
                         f'Подтверждено имен {observed["observed"]} из {observed["requested"]}.')
            for resolver in observed["resolvers"]:
                label = f' ({resolver["operator"]})' if resolver.get("operator") else ""
                lines.append(f'  Рекурсивный сервер {resolver["address"]}{label}.')
            lines.append("  Способ передачи запроса от браузера к резолверу, в том числе DNS через HTTPS, не виден.")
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
        self.extra_sources = QCheckBox("Дополнительные источники репутации и IPv6")
        self.extra_sources.setChecked(settings["extra_sources"])
        self.extra_sources.setToolTip(EXTRA_CONSENT)
        options_layout.addWidget(self.extra_sources)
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
        extra_sources = self.extra_sources.isChecked()
        if enabled and extra_sources and (not previous["extra_sources"] or not previous["enabled"]):
            if QMessageBox.question(self, "Подключить дополнительные источники?", EXTRA_CONSENT) != QMessageBox.StandardButton.Yes:
                self.extra_sources.setChecked(False)
                return
        try:
            save_settings(self.folder, {"enabled": enabled, "requested_at": previous["requested_at"],
                          "extra_sources": extra_sources,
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
