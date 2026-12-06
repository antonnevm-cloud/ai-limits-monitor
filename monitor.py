"""Entry point for the unified AI Limits Monitor application."""
# Compatibility note for tests/docs: the legacy entry point used "quota_monitor import main".
import sys


def _use_parent_console():
    """Показать вывод служебного режима в терминале, из которого запущена программа.

    Программа для Windows собрана без собственной консоли, иначе виджет открывал бы окно терминала.
    Потоки, которые передал вызывающий процесс, остаются как есть.
    """
    if sys.platform != "win32" or sys.stdout is not None:
        return
    import ctypes

    if not ctypes.windll.kernel32.AttachConsole(-1):  # ATTACH_PARENT_PROCESS
        return
    try:
        sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
    except OSError:
        return
    if sys.stderr is None:
        sys.stderr = sys.stdout


def _run(args):
    if args == ["--version"]:
        _use_parent_console()
        from claude_usage_manager import APP_NAME, APP_VERSION
        print(f"{APP_NAME} {APP_VERSION}")
        return 0
    if args == ["--smoke-test"]:
        _use_parent_console()
        from claude_usage_manager.smoke import run
    elif args[:1] == ["--claude-statusline"]:
        from claude_usage_manager.claude_local import statusline_main as run
        return run(args[1:])
    elif args[:1] == ["--antigravity-statusline"]:
        from claude_usage_manager.antigravity_quota import antigravity_statusline_main
        return antigravity_statusline_main(args[1:])
    elif args and args[0] in ("--network-snapshot", "--network-pilot"):
        _use_parent_console()
        from claude_usage_manager.network_diagnostics import main as network_main
        return network_main(args[1:])
    elif args[:1] == ["--network-incidents"]:
        _use_parent_console()
        from claude_usage_manager.network_incidents import main as incidents_main
        return incidents_main(args[1:])
    elif args == ["--backend"]:
        from claude_usage_manager.backend import main as run
    elif args == ["--uninstall"]:
        # Деинсталлятор: вернуть прежние строки состояния клиентов и снять автозапуск.
        from claude_usage_manager.integrations import uninstall_main as run
    elif args == ["--autostart"]:
        # Запуск при входе в Windows: окно появляется без перехвата клавиатуры.
        from claude_usage_manager.unified_monitor import main

        return main(autostart=True)
    else:
        from claude_usage_manager.unified_monitor import main as run
    return run()


def main():
    try:
        from claude_usage_manager.process_utils import reset_inherited_dll_directory

        reset_inherited_dll_directory()
        return _run(sys.argv[1:])
    except Exception:
        # Программа без консоли показала бы окно с ошибкой, в том числе при каждом вызове строки состояния.
        if sys.stderr is not None:
            import traceback
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
