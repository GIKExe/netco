#!/usr/bin/env python3
"""DuckDNS IP-updater.

Отслеживает внешний (белый) IP и отправляет запрос на обновление
в DuckDNS только тогда, когда IP действительно изменился.

Запуск:
    python main.py          — разовая проверка
    python main.py --loop   — бесконечный цикл (интервал в INTERVAL_SEC)

Для тихого фона без окна консоли: pythonw.exe main.py --loop
"""

from __future__ import annotations

import json
import logging
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Final

BASE_DIR: Final[Path] = Path(__file__).resolve().parent

# === НАСТРОЙКИ ===
DOMAIN: Final[str] = "exehost"          # только имя, без .duckdns.org
TOKEN_FILE: Final[Path] = BASE_DIR / "duckdns.token"  # файл с токеном (в .gitignore)
# ===================

INTERVAL_SEC: Final[int] = 300          # период проверки, сек (300 = 5 минут)
IP_TIMEOUT_SEC: Final[float] = 10.0     # таймаут запроса к сервисам определения IP
DUCKDNS_TIMEOUT_SEC: Final[float] = 15.0
LOG_FILE: Final[Path] = BASE_DIR / "main.log"
CACHE_FILE: Final[Path] = BASE_DIR / ".last_ip"
MAX_LOG_LINES: Final[int] = 500

# Сервисы определения внешнего IP. Перебираются по очереди:
# если один недоступен или вернул мусор — пробуем следующий.
IP_SERVICES: Final[tuple[str, ...]] = (
    "https://api.ipify.org?format=text",
    "https://ifconfig.me/ip",
    "https://checkip.amazonaws.com/",
    "https://icanhazip.com/",
)

UPDATE_URL_TEMPLATE: Final[str] = (
    "https://www.duckdns.org/update?domains={domain}&token={token}&ip={ip}"
)

logger: Final[logging.Logger] = logging.getLogger("duckdns")


def setup_logging() -> None:
    """Настраивает логирование в файл и консоль."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.FileHandler(LOG_FILE, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )


def http_get(url: str, timeout: float) -> str:
    """Выполняет GET-запрос и возвращает текст ответа.

    Бросает исключение при сетевой ошибке или не-200 ответе.
    """
    request: urllib.request.Request = urllib.request.Request(
        url, method="GET", headers={"User-Agent": "duckdns-updater/2.0"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        charset: str = response.headers.get_content_charset() or "utf-8"
        raw: bytes = response.read()
        text: str = raw.decode(charset, errors="replace")
        return text.strip()


def get_public_ip() -> str:
    """Определяет внешний (белый) IP, перебирая сервисы по очереди.

    Raises:
        RuntimeError: если ни один сервис не отдал валидный IP.
    """
    errors: list[str] = []
    for url in IP_SERVICES:
        try:
            ip: str = http_get(url, IP_TIMEOUT_SEC)
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            errors.append(f"{url} -> {exc}")
            continue
        # Простейшая проверка: IP должен состоять из цифр, точек и двоеточий
        if ip and all(c.isdigit() or c in ".:" for c in ip):
            logger.debug("IP получен из %s: %s", url, ip)
            return ip
        errors.append(f"{url} -> невалидный ответ: {ip!r}")
    raise RuntimeError("Не удалось определить внешний IP: " + "; ".join(errors))


def load_cached_ip() -> str | None:
    """Читает последний сохранённый IP. None, если файла нет или он битый."""
    try:
        data: str = CACHE_FILE.read_text(encoding="utf-8").strip()
        return data or None
    except OSError:
        return None


def save_cached_ip(ip: str) -> None:
    """Сохраняет IP в кэш-файл."""
    try:
        CACHE_FILE.write_text(ip, encoding="utf-8")
    except OSError as exc:
        logger.warning("Не удалось сохранить кэш IP: %s", exc)


def send_update(ip: str, token: str) -> str:
    """Отправляет запрос на обновление IP в DuckDNS, возвращает ответ."""
    url: str = UPDATE_URL_TEMPLATE.format(domain=DOMAIN, token=token, ip=ip)
    try:
        return http_get(url, DUCKDNS_TIMEOUT_SEC)
    except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
        return f"ошибка запроса: {exc}"


def trim_log() -> None:
    """Обрезает лог-файл, если он разросся."""
    try:
        lines: list[str] = LOG_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_LOG_LINES:
            LOG_FILE.write_text("\n".join(lines[-100:]), encoding="utf-8")
    except OSError:
        pass


def check_once(token: str) -> None:
    """Одна проверка: получить IP, сравнить с кэшем, обновить при изменении."""
    try:
        current_ip: str = get_public_ip()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return

    cached_ip: str | None = load_cached_ip()

    if cached_ip == current_ip:
        logger.info("IP не изменился (%s), запрос не отправляется", current_ip)
        return

    logger.info("IP изменился: %s -> %s, отправляю обновление", cached_ip, current_ip)
    answer: str = send_update(current_ip, token)
    logger.info("ответ DuckDNS: %s", answer)

    # Сохраняем в кэш только при успешном ответе (good/nochg/OK),
    # иначе при следующей проверке повторим попытку.
    if answer in ("good", "nochg", "OK"):
        save_cached_ip(current_ip)
    else:
        logger.warning("Обновление не подтверждено, кэш не сохранён")


def load_token() -> str:
    """Читает токен DuckDNS из файла.

    Raises:
        FileNotFoundError: если файл не найден.
        ValueError: если файл пустой.
    """
    if not TOKEN_FILE.exists():
        raise FileNotFoundError(
            f"Файл с токеном не найден: {TOKEN_FILE}\n"
            f"Создай его и впиши токен с duckdns.org (одна строка, без пробелов)."
        )
    token: str = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"Файл {TOKEN_FILE} пустой — впиши туда токен")
    return token


def main() -> None:
    setup_logging()

    try:
        token: str = load_token()
    except (FileNotFoundError, ValueError) as exc:
        logger.error("%s", exc)
        sys.exit(1)

    if "--loop" in sys.argv:
        logger.info("Запущен цикл проверки, интервал %d сек", INTERVAL_SEC)
        try:
            while True:
                check_once(token)
                trim_log()
                time.sleep(INTERVAL_SEC)
        except KeyboardInterrupt:
            logger.info("Получен сигнал остановки (Ctrl+C), завершаюсь...")
    else:
        check_once(token)
        trim_log()


if __name__ == "__main__":
    main()
