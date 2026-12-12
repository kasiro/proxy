#!/usr/bin/env python3
"""
Launcher для uvicorn-процессов kasiro-proxy (максимум два процесса).

Запускает:
  - proxy: uvicorn на 0.0.0.0:5000 (test_proxy:app из корня проекта) — всегда
  - dashboard: uvicorn на localhost:5001 (dashboard:app) — только с флагом --dashboard

Оба процесса работают в фоне, лаунчер ждёт их завершения.
При Ctrl+C лаунчер завершается мгновенно, НЕ убивая дочерние процессы (они остаются работать).
Полный вывод процессов пишется в proxy_launcher.log; в консоль попадают только значимые
строки (см. PROXY_CONSOLE_FILTERS / DASHBOARD_CONSOLE_FILTERS) и любые ошибки.

Использование:
    python proxy_launcher.py                                 # proxy на 0.0.0.0:5000
    python proxy_launcher.py --proxy-app custom:app          # кастомное proxy приложение
    python proxy_launcher.py --dashboard                     # запустить также dashboard на порту 5001
    python proxy_launcher.py --dashboard --dashboard-port 8080  # dashboard на кастомном порту
"""

import argparse
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path


# Маркеры ошибок: строки с ними показываются в консоли ВСЕГДА, минуя фильтр.
ERROR_MARKERS = ("ERROR", "CRITICAL", "Traceback", "Exception", "Error")

# Что из обычного (не ошибочного) вывода proxy показывать в консоли.
# Остальное (uvicorn access-логи, debug-поток запросов) — только в лог-файл.
PROXY_CONSOLE_FILTERS = (
    "[retry]",
    "[banned]",
    "[ban_check]",
    "[stats]",
    "Uvicorn running on",
    "Started server process",
    "Application startup complete",
    "Waiting for application startup",
    "Shutting down",
    "Application shutdown complete",
    "Finished server process",
    "Reloading...",
)

# Что из вывода dashboard показывать в консоли (старт/остановка uvicorn + ошибки).
# Access-логи `INFO: 127.0.0.1 - "GET /api/stats"` в консоль не идут.
DASHBOARD_CONSOLE_FILTERS = (
    "Uvicorn running on",
    "Started server process",
    "Application startup complete",
    "Waiting for application startup",
    "Shutting down",
    "Application shutdown complete",
    "Finished server process",
    "Reloading...",
)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Запуск uvicorn-процессов proxy (и опционально dashboard)"
    )
    parser.add_argument(
        "--proxy-app",
        type=str,
        default="test_proxy:app",
        help="Uvicorn приложение для proxy в формате module:app (по умолчанию: test_proxy:app)"
    )
    parser.add_argument(
        "--proxy-port",
        type=int,
        default=5000,
        help="Порт для proxy (по умолчанию: 5000)"
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Включить hot-reload для uvicorn"
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Включить debug логи proxy (запросы/ответы)"
    )
    parser.add_argument(
        "--dashboard",
        action="store_true",
        help="Запустить dashboard вместе с proxy"
    )
    parser.add_argument(
        "--dashboard-port",
        type=int,
        default=5001,
        help="Порт для dashboard (по умолчанию: 5001)"
    )
    return parser.parse_args()


def create_process(name, cmd, env=None, cwd=None, logger=None):
    """Создаёт дочерний процесс и возвращает объект Popen."""
    if logger:
        # Команда и рабочая директория — в лог-файл (DEBUG), чтобы не засорять консоль.
        logger.debug("[%s] Запуск: %s", name, " ".join(cmd))
        if cwd:
            logger.debug("[%s] Рабочая директория: %s", name, cwd)
    else:
        print(f"[{name}] Запуск: {' '.join(cmd)}")
        if cwd:
            print(f"[{name}] Рабочая директория: {cwd}")
    process = subprocess.Popen(
        cmd,
        env=env,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,  # Line buffered
    )
    return process


def matches_filter(line, filters):
    """
    Проверяет, подходит ли строка под один из шаблонов показа в консоли.

    Args:
        line: строка вывода процесса
        filters: None — показывать всё (фильтрация выключена);
                 str — подстрока;
                 последовательность строк — любая из подстрок;
                 callable(str) -> bool — собственный предикат.
    """
    if filters is None:
        return True
    if callable(filters):
        try:
            return bool(filters(line))
        except Exception:
            # Сбой фильтра не должен молча съедать вывод.
            return True
    if isinstance(filters, str):
        return filters in line
    return any(str(pattern) in line for pattern in filters)


def stream_output(
    process,
    prefix,
    logger,
    output_to_console=True,
    console_filter=None,
    console_patterns=None,
):
    """
    Поток для чтения вывода процесса.
    Читает пока процесс жив или пока есть данные в буфере.
    Пишет в лог и (опционально) на консоль без блокировки основного цикла.

    Строки с ERROR/CRITICAL/Traceback/Exception/Error, а также продолжения
    traceback'а выводятся в консоль всегда — фильтр на них не действует.

    Args:
        process: subprocess.Popen объект
        prefix: префикс для логов
        logger: logger объект
        output_to_console: если True — выводить на консоль, если False — только в файл
        console_filter: устаревший одиночный фильтр (строка/предикат); сохранён
                        для обратной совместимости, используется только если
                        console_patterns не задан
        console_patterns: список подстрок (например PROXY_CONSOLE_FILTERS) —
                          что пускать в консоль; None — показывать всё
    """
    # console_patterns приоритетнее одиночного console_filter.
    effective_filter = console_patterns if console_patterns is not None else console_filter
    in_traceback = False
    try:
        for line in process.stdout:
            if not line:
                continue
            line_stripped = line.rstrip()
            if logger:
                logger.debug("[%s] %s", prefix, line_stripped)

            if output_to_console:
                is_error = any(marker in line_stripped for marker in ERROR_MARKERS)
                if is_error or in_traceback or matches_filter(line_stripped, effective_filter):
                    print(f"[{prefix}] {line_stripped}", flush=True)

            # Первая строка traceback'а включает «режим продолжения»: тела,
            # которые сами по себе не матчатся фильтром, тоже попадут в консоль.
            # Строка без отступа = класс исключения: печатается и закрывает режим.
            if "Traceback (most recent call last)" in line_stripped:
                in_traceback = True
            elif in_traceback and line_stripped[:1] not in (" ", "\t"):
                in_traceback = False
    except Exception as e:
        if logger:
            logger.debug("[%s] Ошибка чтения вывода: %s", prefix, e)


class UnbufferedFileHandler(logging.FileHandler):
    """FileHandler с принудительным flush после каждой записи."""
    def emit(self, record):
        super().emit(record)
        self.flush()


def setup_logging(workdir):
    """Настраивает логирование в файл и консоль. Возвращает (logger, log_file)."""
    log_file = workdir / "proxy_launcher.log"
    
    # Создаём logger
    logger = logging.getLogger("Launcher")
    logger.setLevel(logging.DEBUG)
    
    # Очищаем старые handlers (если были)
    logger.handlers.clear()
    
    # Формат: [YYYY-MM-DD HH:MM:SS] [источник] сообщение
    formatter = logging.Formatter(
        fmt="[{asctime}] [{name}] {message}",
        style="{",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    
    # FileHandler - append mode, без буферизации
    file_handler = UnbufferedFileHandler(log_file, mode="a", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    
    # StreamHandler - консоль
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)
    
    return logger, log_file


def main():
    args = parse_args()
    
    # Определяем рабочую директорию
    workdir = Path(__file__).parent.resolve()
    os.chdir(workdir)
    
    # Настраиваем логирование
    logger, log_file = setup_logging(workdir)

    # Определяем путь к venv. Proxy и dashboard запускаются из одного окружения.
    # Логируем пути ДО проверки существования: строка должна быть видна всегда,
    # в том числе когда venv отсутствует и лаунчер завершается с ошибкой.
    proxy_venv = workdir / ".venv"
    dashboard_venv = proxy_venv
    logger.info("Proxy venv: %s", proxy_venv)
    logger.info(
        "Dashboard venv: %s%s",
        dashboard_venv,
        "" if args.dashboard else " (dashboard не запрошен)",
    )

    # Проверяем существование venv
    if not proxy_venv.exists():
        logger.error("venv не найден: %s (создайте окружение: uv sync)", proxy_venv)
        sys.exit(1)

    # Запускаем uvicorn как модуль: python -m uvicorn, а НЕ .venv/bin/uvicorn.
    # Причина: venv переносили (Документы -> Documents), и shebang в консольных
    # скриптах venv остался старым — прямой запуск падает с ENOENT («bad interpreter»).
    # Интерпретатор venv при этом работает, поэтому модульный запуск надёжнее.
    proxy_python = proxy_venv / "bin" / "python"
    dashboard_python = dashboard_venv / "bin" / "python"

    if not proxy_python.exists():
        logger.error("python не найден в venv: %s (выполните: uv sync)", proxy_python)
        sys.exit(1)

    proxy_cmd = [
        str(proxy_python), "-m", "uvicorn",
        args.proxy_app,
        "--host", "0.0.0.0",
        "--port", str(args.proxy_port),
    ]
    if args.reload:
        proxy_cmd.append("--reload")
    
    # Передать флаг debug в окружение для test_proxy.py
    proxy_env = os.environ.copy()
    if args.debug:
        proxy_env["PROXY_DEBUG"] = "1"

    # В debug-режиме консоль не фильтруем — нужен полный поток запросов/ответов.
    # В обычном режиме в консоль идут только значимые строки и все ошибки.
    debug_console = proxy_env.get("PROXY_DEBUG") == "1"
    proxy_console_patterns = None if debug_console else PROXY_CONSOLE_FILTERS
    
    # Создаём процессы
    proxy_process = create_process("proxy", proxy_cmd, env=proxy_env, logger=logger)
    
    # Создаём процесс dashboard если запрошено
    dashboard_process = None
    dashboard_thread = None
    if args.dashboard:
        dashboard_cmd = [
            str(dashboard_python), "-m", "uvicorn",
            "dashboard:app",
            "--host", "localhost",
            "--port", str(args.dashboard_port),
        ]
        if args.reload:
            dashboard_cmd.append("--reload")
        
        dashboard_process = create_process(
            "dashboard",
            dashboard_cmd,
            env=os.environ.copy(),
            logger=logger
        )
    
    # Компактный баннер: что запущено, на каких портах, PID, лог, как остановить.
    separator = "=" * 68
    banner = [
        "",
        separator,
        " kasiro-proxy",
        f" {'proxy':<9} : app={args.proxy_app}  port={args.proxy_port}  pid={proxy_process.pid}",
    ]
    if dashboard_process:
        banner.append(
            f" {'dashboard':<9} : app=dashboard:app  port={args.dashboard_port}  "
            f"pid={dashboard_process.pid}"
        )
    else:
        banner.append(f" {'dashboard':<9} : off")
    if debug_console:
        banner.append(f" {'debug':<9} : в консоль идёт весь вывод proxy")
    banner.append(f" {'log file':<9} : {log_file}")
    banner.append(" Ctrl+C — выйти, процессы остаются в фоне")
    banner.append(separator)
    logger.info("\n".join(banner))

    # Потоки для чтения вывода каждого процесса (daemon=True закроются вместе с программой).
    # В консоль идёт только значимое: PROXY_CONSOLE_FILTERS (в debug-режиме фильтр снят)
    # плюс любые строки с ошибками. Полный поток всегда пишется в лог-файл.
    proxy_thread = threading.Thread(
        target=stream_output,
        kwargs={
            "process": proxy_process,
            "prefix": "proxy",
            "logger": logger,
            "output_to_console": True,
            "console_patterns": proxy_console_patterns,
        },
        daemon=True,
        name="proxy-output",
    )

    proxy_thread.start()

    if dashboard_process:
        dashboard_thread = threading.Thread(
            target=stream_output,
            kwargs={
                "process": dashboard_process,
                "prefix": "dashboard",
                "logger": logger,
                "output_to_console": True,
                "console_patterns": DASHBOARD_CONSOLE_FILTERS,
            },
            daemon=True,
            name="dashboard-output",
        )
        dashboard_thread.start()
    
    # Основной цикл: только ждёт завершения процессов
    try:
        while True:
            # Проверяем, живы ли процессы
            proxy_alive = proxy_process.poll() is None
            dashboard_alive = dashboard_process is not None and dashboard_process.poll() is None
            
            if not proxy_alive and not dashboard_alive:
                exited = [f"proxy (код {proxy_process.returncode})"]
                if dashboard_process is not None:
                    exited.append(f"dashboard (код {dashboard_process.returncode})")
                logger.info("Все процессы завершились: %s", ", ".join(exited))
                break
            
            # Небольшая пауза чтобы не грузить CPU
            time.sleep(0.1)
    
    except KeyboardInterrupt:
        # Выходим сразу, НЕ завершая дочерние процессы
        pids = [str(proxy_process.pid)]
        if dashboard_process is not None:
            pids.append(str(dashboard_process.pid))
        print(f"\n🛑 Лаунчер остановлен. Процессы продолжают работать (PID: {', '.join(pids)})", flush=True)
        print(f"   Остановить вручную: kill {' '.join(pids)}", flush=True)
        print(f"   Полный лог: {log_file}", flush=True)
        os._exit(0)
    
    finally:
        # Потоки закроются автоматически (daemon=True)
        proxy_thread.join(timeout=0.1)
        if dashboard_thread:
            dashboard_thread.join(timeout=0.1)


if __name__ == "__main__":
    main()
