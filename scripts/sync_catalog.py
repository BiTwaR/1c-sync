"""Локальный каталог 1c-sync. Подключения к 1С и пароли остаются в проектах."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable, Iterator
from unicodedata import normalize


class CatalogError(RuntimeError):
    pass


def launcher_files() -> list[Path]:
    """Проверяем только известные адреса списка текущего пользователя."""
    home = Path.home()
    if sys.platform == "win32":
        folders = [Path(os.getenv("APPDATA") or home / "AppData/Roaming") / "1C"]
    else:
        folders = [home / ".1C"]
        if sys.platform == "darwin":
            folders.append(home / "Library/Application Support/1C")
    return [folder / sub / "ibases.v8i" for folder in folders
            for sub in ("1CEStart", "1cestart") if (folder / sub / "ibases.v8i").is_file()]


def parse_connection(value: str) -> dict[str, str] | None:
    """Из строки Connect нужны только File либо Srvr и Ref. Прочие ключи отбрасываем."""
    parts = {}
    while value:
        match = re.match(r'\s*(\w+)\s*=\s*(?:"((?:[^"]|"")*)"|([^";]*))\s*(?:;|$)', value)
        if not match:
            return None
        key, quoted, plain = match.groups()
        key = key.casefold()
        if key in {"file", "srvr", "ref", "ws"}:
            if key in parts:
                return None
            parts[key] = quoted.replace('""', '"') if quoted is not None else plain.strip()
        value = value[match.end():].strip()
    if "ws" in parts:
        return None
    if parts.get("file") and len(parts) == 1:
        return {"type": "file", "path": parts["file"]}
    if parts.get("srvr") and parts.get("ref") and len(parts) == 2:
        return {"type": "server", "server": parts["srvr"], "ref": parts["ref"]}
    return None


def launcher_bases(paths: list[Path]) -> list[dict[str, str]]:
    """В .v8i могут повторяться названия. Не сливаем разные адреса по имени."""
    bases = []
    seen = set()
    for path in paths:
        raw = path.read_bytes()
        try:
            encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
            lines = raw.decode(encoding).splitlines()
        except UnicodeDecodeError:
            lines = raw.decode("cp1251").splitlines()
        name = ""
        for line in lines:
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                name = line[1:-1].strip()
                continue
            key, _, connect = line.partition("=")
            if not name or key.strip().casefold() != "connect":
                continue
            connection = parse_connection(connect.strip())
            if connection and not any(ord(ch) < 32 for ch in name + "".join(connection.values())):
                identity = (name, *connection.values())
                if identity not in seen:
                    bases.append({"name": name, **connection})
                    seen.add(identity)
            name = ""
    return bases


def profile_directory() -> Path:
    override = os.environ.get("ONEC_SYNC_HOME")
    if override:
        directory = Path(override).expanduser()
        if not directory.is_absolute():
            raise CatalogError("ONEC_SYNC_HOME должен содержать абсолютный путь к локальной папке.")
        return directory.resolve()
    if sys.platform == "win32":
        base = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    return (base / "1c-sync").resolve()


def key(value: str) -> str:
    return normalize("NFC", value).casefold()


def validate_id(value: str) -> str:
    value = normalize("NFC", value.strip().removeprefix("@"))
    if not re.fullmatch(r"[\w][\w.-]*", value) or value.isdecimal():
        raise CatalogError("Для короткого имени используйте буквы, цифры, точку, дефис или _. Пример: myBase.")
    return value


def lookup(records: list[dict[str, Any]], name: str) -> dict[str, Any]:
    for record in records:
        if key(record["id"]) == key(name.removeprefix("@")):
            return record
    raise CatalogError(f"Имя {name!r} не зарегистрировано. Проверьте списки projects и tools.")


def by_path(records: list[dict[str, Any]], path: Path) -> dict[str, Any] | None:
    return next((entry for entry in records if Path(entry["path"]) == path), None)


def register(records: list[dict[str, Any]], name: str, path: Path, *, move: bool = False) -> dict[str, Any]:
    name = validate_id(name)
    existing = by_path(records, path)
    if existing is not None and key(existing["id"]) != key(name):
        raise CatalogError(f"Путь уже сохранён под именем {existing['id']}.")
    if move:
        record = lookup(records, name)
        record["path"] = str(path)
        return record
    if existing:
        return existing
    if any(key(item["id"]) == key(name) for item in records):
        raise CatalogError(f"Имя {name!r} уже занято. Для перемещённого проекта используйте projects relink.")
    record = {"id": name, "path": str(path)}
    records.append(record)
    return record


def mark_open(record: dict[str, Any]) -> None:
    record["lastOpened"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")


def recent(data: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted(data["projects"], key=lambda entry: entry.get("lastOpened", ""), reverse=True)


class Catalog:
    def __init__(self) -> None:
        self.directory = profile_directory()
        self.path = self.directory / "1c-sync.local.json"

    def read(self) -> dict[str, Any]:
        if self.path.is_symlink():
            raise CatalogError(f"Проверьте ссылку на файл каталога: {self.path}")
        if not self.path.exists():
            return {"version": 1, "projects": [], "tools": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, UnicodeError) as error:
            raise CatalogError(f"Повреждён локальный каталог {self.path}. Проверьте JSON и кодировку UTF-8.") from error
        if not isinstance(data, dict) or data.get("version") != 1:
            raise CatalogError(f"Проверьте версию локального каталога {self.path}.")
        for group in ("projects", "tools"):
            entries = data.get(group)
            if not isinstance(entries, list):
                raise CatalogError(f"Ожидается список {group} в {self.path}.")
            ids = set()
            paths = set()
            for item in entries:
                if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("path", "id")):
                    raise CatalogError(f"В {group} нужны строковые id и path в {self.path}.")
                name = key(validate_id(item["id"]))
                path = Path(item["path"])
                if (name in ids or path in paths or not path.is_absolute() or "\0" in str(path)
                        or not isinstance(item.get("lastOpened", ""), str)):
                    raise CatalogError(f"Проверьте имя и путь {item['id']!r} в {self.path}.")
                if group == "tools" and (not isinstance(item.get("name"), str) or name in {"xml", "cf", "dt"}):
                    raise CatalogError(f"Проверьте название и id скрипта {item['id']!r} в {self.path}.")
                if item.get("lastOpened"):
                    try:
                        datetime.fromisoformat(item["lastOpened"])
                    except ValueError as error:
                        raise CatalogError(f"Проверьте дату lastOpened у {item['id']!r} в {self.path}.") from error
                ids.add(name)
                paths.add(path)
        for option in ("skillsDir", "v8path"):
            if option in data and (not isinstance(data[option], str) or not Path(data[option]).is_absolute()):
                raise CatalogError(f"Для {option} нужен абсолютный путь в {self.path}.")
        return data

    @contextmanager
    def edit(self) -> Iterator[dict[str, Any]]:
        # Например, ONEC_SYNC_HOME может случайно оказаться внутри Git-проекта.
        # Записывать можно только в исключённую целиком и неотслеживаемую папку.
        for root in (self.directory, *self.directory.parents):
            if not (root / ".git").exists():
                continue
            relative = self.directory.relative_to(root).as_posix()
            git = ["git", "-C", str(root)]
            ignored = subprocess.run([*git, "check-ignore", "-q", "--", relative + "/"], capture_output=True)
            tracked = subprocess.run([*git, "--literal-pathspecs", "ls-files", "--", relative], capture_output=True)
            if ignored.returncode or tracked.returncode or tracked.stdout:
                raise CatalogError("Папка локального каталога доступна для добавления в Git. "
                                   "Задайте ONEC_SYNC_HOME вне репозитория или исключите всю папку.")
            break
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = self.directory / "1c-sync.local.json.lock"
        try:
            lock.mkdir(mode=0o700)
        except FileExistsError as error:
            raise CatalogError(f"Каталог занят: {lock}. Повторите после завершения другой записи.") from error
        try:
            data = self.read()
            yield data
            # Временный файл на том же диске. При ошибке исходный JSON остаётся целым.
            with tempfile.TemporaryDirectory(prefix=".1c-sync-", dir=self.directory) as folder:
                tmp = Path(folder) / self.path.name
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                tmp.chmod(0o600)
                os.replace(tmp, self.path)
        finally:
            lock.rmdir()


def discover(directory: Path, *, on_visit: Callable[[Path], None] | None = None) -> Iterator[Path]:
    """Ищем локальные настройки без перехода по ссылкам и чтения файлов баз."""
    directory = directory.expanduser().resolve()
    if not directory.is_dir():
        raise CatalogError(f"Укажите папку с проектами: {directory}")
    home = Path.home().resolve()
    skipped = {".git", ".sync", ".venv", "node_modules", "__pycache__", ".cache", ".trash"}
    # При поиске из домашней папки обходим стороной системные данные и кэши.
    # Путь внутри Library или AppData можно указать явно.
    home_services = {"win32": {"appdata"}, "darwin": {"library"}}.get(sys.platform, set())
    for parent, directories, files in os.walk(directory, followlinks=False):
        root = Path(parent)
        if on_visit:
            on_visit(root)
        excluded = skipped | home_services if root == home else skipped
        directories[:] = sorted(name for name in directories if name.casefold() not in excluded)
        if ".v8-project.json" in files and not (root / ".v8-project.json").is_symlink():
            yield root
