#!/usr/bin/env python3
"""Синхронизация Git с основной конфигурацией 1С без обновления конфигурации БД."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack, nullcontext, redirect_stdout
from datetime import datetime
from difflib import unified_diff
import errno
import getpass
import hashlib
from fnmatch import fnmatchcase
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import runpy
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from typing import Any, Callable, Iterable, Mapping
from unicodedata import normalize
from xml.etree import ElementTree as ET

try:
    import sync_catalog as catalog
except ModuleNotFoundError as error:
    # Старые установки с одним файлом по-прежнему поддерживают команды обмена по пути.
    if error.name != "sync_catalog" or Path(__file__).with_name("sync_catalog.py").is_file():
        raise
    catalog = None


SERVICE_FILE = "ConfigDumpInfo.xml"
IGNORED_FILES = {SERVICE_FILE, ".DS_Store"}
CONFIGURATION = "Configuration.xml"
SUPPORT_FILE = "ParentConfigurations.bin"
STATE_VERSION = 1
TOOL_VERSION = "1c-sync/1.4"


AppError = catalog.CatalogError if catalog else RuntimeError


class SyncError(AppError):
    """Ошибка, которую можно показать пользователю без traceback."""


def project_root() -> Path:
    for start in (Path.cwd(), Path(__file__).resolve().parent):
        for directory in (start, *start.parents):
            if (directory / ".v8-project.json").is_file():
                return directory
    raise SyncError("Не найден .v8-project.json. Откройте меню 1c-sync и укажите папку Git-проекта с XML.")


def read_project(root: Path) -> dict[str, Any]:
    project_file = root / ".v8-project.json"
    try:
        project = json.loads(project_file.read_text(encoding="utf-8-sig"))
        if not isinstance(project, dict) or not isinstance(project.get("databases"), list):
            raise SyncError(f"Некорректный список databases в {project_file}")
        if project.get("v8path") is not None and not isinstance(project["v8path"], str):
            raise SyncError(f"v8path: ожидается строка с путём в {project_file}")
        seen = set()
        for database in project["databases"]:
            if not isinstance(database, dict) or not isinstance(database.get("id"), str) or not database["id"]:
                raise SyncError(f"У каждой базы в {project_file} должен быть строковый id.")
            key = database["id"].casefold()
            if key in seen:
                raise SyncError(f"Повторяется id {database['id']!r} в {project_file}. Задайте уникальные id.")
            seen.add(key)
            for field in ("type", "path", "configSrc", "v8path", "name", "server", "ref", "user", "password"):
                if database.get(field) is not None and not isinstance(database[field], str):
                    raise SyncError(f"{database['id']}.{field}: ожидается строка в {project_file}")
            for field in ("aliases", "branches"):
                values = database.get(field, [])
                if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                    raise SyncError(f"{database['id']}.{field}: ожидается список строк в {project_file}")
        return project
    except FileNotFoundError as error:
        raise SyncError(f"Не найден файл проекта: {project_file}. Откройте menu и добавьте базу.") from error
    except json.JSONDecodeError as error:
        raise SyncError(f"Некорректный JSON в {project_file}: {error}. "
                        "Проверьте запятые, кавычки и пути. В JSON можно использовать прямой слеш /.") from error


def select_database(root: Path, project: dict[str, Any], database_id: str | None) -> dict[str, Any]:
    databases = project["databases"]
    if not database_id:
        branch = git_branch(root)
        matches = [db for db in databases if branch != "(detached HEAD)" and any(
            fnmatchcase(branch, pattern) for pattern in db.get("branches", [])
        )]
        if len(matches) > 1:
            raise SyncError(f"Ветке {branch} соответствуют несколько баз. Укажите id базы.")
        database_id = matches[0]["id"] if matches else project.get("default")
        if not isinstance(database_id, str) or not database_id:
            raise SyncError("Укажите id базы из команды bases или настройте branches/default в .v8-project.json.")
    requested = database_id.casefold()
    matches = [db for db in databases if db.get("id", "").casefold() == requested]
    if not matches:
        matches = [db for db in databases if requested in {alias.casefold() for alias in db.get("aliases", [])}]
    if not matches:
        matches = [db for db in databases if str(db.get("name", "")).casefold() == requested]
    if len(matches) > 1:
        raise SyncError(f"Неоднозначное имя базы {database_id!r}. Укажите уникальный id.")
    if matches:
        database = matches[0].copy()
        database["v8path"] = database.get("v8path") or project.get("v8path") or profile_option("v8path")
        return database

    available = [str(database.get("id", "")) for database in databases]
    suffix = f" Доступные базы: {', '.join(available)}." if available else ""
    raise SyncError(f"База {database_id!r} не найдена в .v8-project.json.{suffix}")


def resolve_database(root: Path, database_id: str | None) -> dict[str, Any]:
    return select_database(root, read_project(root), database_id)


def configured_path(root: Path, value: str) -> Path:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise SyncError("Укажите непустой путь к файлу или каталогу.")
    if os.name != "nt" and PureWindowsPath(value).drive:
        raise SyncError(f"Путь Windows {value!r} недоступен в этой системе. Укажите местный путь.")
    try:
        return (root / Path(value).expanduser()).resolve()
    except RuntimeError as error:
        raise SyncError(f"Проверьте домашний каталог и ссылки в пути {value!r}.") from error


def config_source(root: Path, database: dict[str, Any]) -> Path:
    source = database.get("configSrc")
    if not source:
        raise SyncError(f"Для базы {database.get('id', '?')} не задан configSrc")
    path = configured_path(root, source)
    if root not in path.parents or path.relative_to(root).parts[0].casefold() in {".git", ".sync"}:
        raise SyncError("configSrc должен быть подкаталогом проекта с Configuration.xml вне .git и .sync.")
    return path


def run_git(root: Path, arguments: list[str], *, allowed: tuple[int, ...] = (0,),
            stdin: bytes | None = None) -> str:
    if not shutil.which("git"):
        raise SyncError("Не найден Git. Установите Git, проверьте git --version и заново откройте терминал.")
    result = subprocess.run(
        ["git", "-C", str(root), *arguments],
        input=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    stdout = result.stdout.decode("utf-8", errors="surrogateescape")
    stderr = result.stderr.decode("utf-8", errors="replace").strip()
    if result.returncode not in allowed:
        detail = f": {stderr}" if stderr else ""
        raise SyncError(f"Команда git завершилась с ошибкой{detail}")
    return stdout


def git_branch(root: Path) -> str:
    return run_git(root, ["branch", "--show-current"]).strip() or "(detached HEAD)"


def git_head(root: Path) -> str:
    try:
        return run_git(root, ["rev-parse", "--verify", "HEAD^{commit}"]).strip()
    except SyncError as error:
        raise SyncError(f"Проверьте проект и создайте первый коммит с XML конфигурации. {error}") from error


def state_file(root: Path) -> Path:
    return root / ".sync" / "state.json"


def read_state(root: Path) -> dict[str, Any]:
    path = state_file(root)
    if not path.exists():
        return {"version": STATE_VERSION, "databases": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise SyncError(f"Некорректный JSON в {path}: {error}") from error
    if (not isinstance(state, dict) or state.get("version", STATE_VERSION) != STATE_VERSION
            or not isinstance(state.get("databases"), dict)):
        raise SyncError(f"Некорректный формат файла состояния: {path}")
    for entry in state["databases"].values():
        if (not isinstance(entry, dict) or not isinstance(entry.get("commit"), str)
                or not re.fullmatch(r"[a-fA-F0-9]{40}([a-fA-F0-9]{24})?", entry["commit"])):
            raise SyncError(f"Некорректный коммит в {path}")
    return state


def database_state(root: Path, database_id: str) -> dict[str, Any] | None:
    return read_state(root).get("databases", {}).get(database_id)


@contextmanager
def sync_operation(root: Path):
    lock = state_file(root).with_name("operation.lock")
    if lock.parent.resolve() != lock.parent:
        raise SyncError("Для состояния нужна локальная папка .sync в проекте. Проверьте путь и ссылки.")
    exclude_settings(root)
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise SyncError(f"Другая операция синхронизации уже выполняется ({lock}).") from error
    try:
        yield
    finally:
        lock.rmdir()


def save_database_state(root: Path, database_id: str, value: dict[str, Any]) -> None:
    directory = state_file(root).parent
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / "state.lock"
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise SyncError(f"Состояние занято ({lock}). Повторите init, когда завершится другая запись.") from error
    try:
        state = read_state(root)
        state["version"] = STATE_VERSION
        records = state["databases"]
        records[database_id] = {**records.get(database_id, {}), **value}
        with tempfile.TemporaryDirectory(prefix="state-", dir=directory) as temporary:
            path = Path(temporary) / "state.json"
            path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            path.chmod(0o600)
            os.replace(path, state_file(root))
    finally:
        lock.rmdir()


def skill_script(name: str, skills_dir: Path | None = None) -> Path:
    relative = Path(name) / "scripts" / f"{name}.py"
    if skills_dir:
        script = skills_dir.expanduser().resolve() / relative
        if not script.is_file():
            raise SyncError(f"Не найден скрипт навыка: {script}")
        return script
    explicit = os.environ.get("CC_1C_SKILL_" + name.upper().replace("-", "_"))
    candidates = [Path(explicit)] if explicit else []
    skills_root = os.environ.get("CC_1C_SKILLS_DIR")
    if skills_root:
        candidates.append(Path(skills_root).expanduser() / relative)
    saved = profile_option("skillsDir")
    if saved:
        candidates.append(Path(saved) / relative)
    for directory in (".config/opencode/skills", ".claude/skills", ".agents/skills", ".codex/skills"):
        candidates.append(Path.home() / directory / relative)
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    searched = ", ".join(str(candidate) for candidate in candidates)
    raise SyncError(f"Не найден скрипт навыка {name}. Укажите папку cc-1c-skills через --skills-dir "
                    f"или CC_1C_SKILLS_DIR. Проверены пути: {searched}")


def platform_path(root: Path, value: str) -> Path:
    path = configured_path(root, value)
    if path.suffix.casefold() == ".app" and path.is_dir():
        path = path / "Contents" / "MacOS" / "1cv8"
        if not path.is_file():
            raise SyncError(f"В пакете не найден {path}. В настройках укажите полный путь к 1cv8.")
    return path


def connection_arguments(database: dict[str, Any], root: Path) -> list[str]:
    arguments: list[str] = []
    if database.get("v8path"):
        arguments.extend(["-V8Path", str(platform_path(root, database["v8path"]))])
    kind = (database.get("type") or ("file" if database.get("path") else "server")).casefold()
    if kind == "file":
        if not database.get("path"):
            raise SyncError(f"Для файловой базы {database.get('id', '?')} не задан path")
        path = configured_path(root, database["path"])
        if not (path / "1Cv8.1CD").is_file():
            raise SyncError(f"Не найдена файловая база: {path / '1Cv8.1CD'}. "
                            "В настройках базы укажите каталог, содержащий 1Cv8.1CD.")
        arguments.extend(["-InfoBasePath", str(path)])
    elif kind == "server":
        if database.get("v8path") and Path(database["v8path"]).stem.casefold() == "ibcmd":
            raise SyncError("Для серверной базы укажите путь к 1cv8 в настройках платформы.")
        for key, option in (("server", "-InfoBaseServer"), ("ref", "-InfoBaseRef")):
            if not database.get(key):
                raise SyncError(f"Для серверной базы не задан параметр {key}")
            arguments.extend([option, str(database[key])])
    else:
        raise SyncError(f"Неизвестный тип базы: {kind}")
    if database.get("user"):
        arguments.extend(["-UserName", str(database["user"])])
    return arguments


VAULT = "secret://keyring/"
SESSION = "secret://session/"
# Заполняется только при явном выборе ввода на сеанс. В дочерние процессы
# передаётся только пароль выбранной базы и только на время вызова навыка.
session_passwords: dict[str, str] = {}


def hidden_password() -> str:
    label = "Пароль 1С (ввод скрыт, Enter — пустой пароль): "
    if not sys.stdin.isatty():
        return input(label)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(label)
        except getpass.GetPassWarning:
            raise SyncError("Терминал не поддерживает скрытый ввод. Запустите 1c-sync в обычном терминале.") from None


def credential_key(root: Path, db: dict[str, Any]) -> str:
    """Запись одного пользователя нельзя применить к изменённому адресу подключения."""
    token = db["password"].rsplit("/", 1)[-1]
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise SyncError("Некорректная ссылка на пароль. Настройте доступ в пункте 9.")
    identity = [db["id"], address(root, db), db.get("user") or ""]
    return token + "-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]


def use_vault(key: str, password: str | None = None) -> str:
    try:
        import sync_credentials
    except ModuleNotFoundError:
        raise SyncError("Для системного хранилища скопируйте scripts/sync_credentials.py.") from None
    try:
        return sync_credentials.vault(key, password)
    except sync_credentials.StoreError as error:
        raise SyncError(str(error)) from None


def remember_password(root: Path, db: dict[str, Any], password: str) -> None:
    key = credential_key(root, db)
    if db["password"].startswith(VAULT):
        use_vault(key, password)
    else:
        session_passwords[key] = password


def access_password(root: Path, db: dict[str, Any]) -> str:
    ref = db.get("password") or ""
    if ref.startswith(VAULT):
        return use_vault(credential_key(root, db))
    if ref.startswith(SESSION):
        key = credential_key(root, db)
        if key not in session_passwords:
            if not sys.stdin.isatty():
                raise SyncError("Для пароля на сеанс откройте терминал или настройте хранилище в пункте 9.")
            value = hidden_password()
            if not value:
                raise SyncError("Вход в базу отменён. Пароль на сеанс не задан.")
            session_passwords[key] = value
        return session_passwords[key]
    return ref


def run_database_skill(root: Path, database: dict[str, Any], skills_dir: Path | None,
                       name: str, arguments: list[str], *, quiet: bool = False) -> None:
    command = [sys.executable, str(skill_script(name, skills_dir))]
    command.extend(connection_arguments(database, root))
    environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    password = access_password(root, database)
    if password:
        if not password.startswith("secret://") or database.get("password", "").startswith((VAULT, SESSION)):
            variable = "ONEC_SYNC_AUTH_" + secrets.token_hex(16)
            environment[variable] = password
            password = "secret://env/" + variable
        command.extend(["-Password", password])
    capture = bool(password) or quiet
    result = subprocess.run(command + arguments, cwd=root, stdout=subprocess.PIPE if capture else sys.stderr,
                            stderr=subprocess.STDOUT if password else None, check=False, env=environment)
    if result.stdout and (not quiet or result.returncode):
        output = result.stdout.decode("utf-8", errors="replace")
        if password.startswith("secret://env/"):
            key = password.removeprefix("secret://env/")
            if environment.get(key):
                output = output.replace(environment[key], "***")
        print(output.rstrip(), file=sys.stderr)
    if result.returncode != 0:
        raise SyncError(f"{name} завершился с кодом {result.returncode}. "
                        "Проверьте путь v8path, параметры доступа и сообщение платформы выше.")


def dump_database(root: Path, database: dict[str, Any], output: Path, skills_dir: Path | None) -> None:
    run_database_skill(root, database, skills_dir, "db-dump-xml", ["-ConfigDir", str(output), "-Mode", "Full"])


def validate_export(files: dict[str, bytes]) -> None:
    try:
        cover = ET.fromstring(files.get(CONFIGURATION, b""))
    except ET.ParseError as error:
        raise SyncError(f"Выгрузка не содержит корректного {CONFIGURATION}: {error}") from error
    if cover.find("{*}Configuration") is None:
        raise SyncError(f"В выгруженном {CONFIGURATION} отсутствует элемент Configuration.")


def snapshot_folder(root: Path, database: dict[str, Any]) -> Path:
    """Один служебный каталог на id в проекте. Значение id никогда не становится путём."""
    key = hashlib.sha256(database["id"].casefold().encode("utf-8")).hexdigest()[:20]
    directory = state_file(root).parent / "snapshots" / key
    for folder in (directory.parent, directory, directory / "xml"):
        if folder.is_symlink() or folder.resolve() != folder:
            raise SyncError(f"Ссылка в пути снимка 1С: {folder}. Проверьте локальный каталог .sync.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def snapshot_digest(root: Path, database: dict[str, Any], info: bytes,
                    files: Mapping[str, bytes | Path]) -> str:
    """Снимок привязан к подключению и формату. Пароли в его описании не нужны."""
    identity = [1, database["id"], target(root, database), database.get("v8path"), database.get("user"),
                "Hierarchical"]
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8"))
    digest.update(hashlib.sha256(info).digest())
    for name in sorted(files):
        digest.update(name.encode("utf-8") + b"\0")
        content = files[name]
        if isinstance(content, Path):
            if content.stat().st_nlink > 1:
                raise SyncError(f"Файл снимка имеет жёсткие ссылки: {content}. Пересоздайте снимок через init --full.")
            content = content.read_bytes()
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def dump_versions(info: bytes) -> dict[str, str] | None:
    """Ключи используются только для распознавания исчезнувших и переименованных объектов."""
    try:
        node = ET.fromstring(info)
    except (ET.ParseError, LookupError, ValueError):
        return None
    if node.tag.rsplit("}", 1)[-1] != "ConfigDumpInfo" or node.get("format", "Hierarchical") != "Hierarchical":
        return None
    objects = node.find("{*}ConfigVersions")
    if objects is None:
        return None
    versions = {item.attrib["id"]: item.attrib["name"] for item in objects.iterfind(".//{*}Metadata")
                if item.get("id") and item.get("name")}
    return versions or None


def read_snapshot(root: Path, database: dict[str, Any], directory: Path,
                  preview: dict[str, bytes] | None = None) -> bytes | None:
    """Отсутствие отметки после сбоя запрещает продолжать незавершённое обновление."""
    marker = directory / "verified.sha256"
    source = directory / "xml"
    service = source / SERVICE_FILE
    if marker.is_symlink() or service.is_symlink():
        raise SyncError("Ссылка в служебных файлах снимка. Проверьте .sync/snapshots.")
    if not marker.is_file() or not service.is_file():
        return None
    if service.stat().st_nlink > 1:
        return None
    expected = marker.read_text(encoding="ascii", errors="replace").strip()
    info = service.read_bytes()
    if not re.fullmatch(r"[a-f0-9]{64}", expected):
        return None
    # При подтверждении сверяем именно просмотренные байты со служебным файлом.
    # Перед -update проверяем и содержимое локальной копии, включая модули и макеты.
    # Для ERP не держим в памяти целое дополнительное дерево XML перед обновлением.
    files = preview if preview is not None else tree_paths(source)
    if snapshot_digest(root, database, info, files) != expected:
        return None
    return info


def fresh_snapshot(root: Path, database: dict[str, Any], skills_dir: Path | None,
                   directory: Path) -> dict[str, bytes]:
    """Полная выгрузка всегда начинается с пустой папки, без файлов прежних объектов."""
    marker = directory / "verified.sha256"
    output = directory / "xml"
    marker.unlink(missing_ok=True)
    print("1С · Полная выгрузка XML в локальный снимок…", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="full-", dir=directory) as tmp:
        staging = Path(tmp) / "xml"
        staging.mkdir()
        dump_database(root, database, staging, skills_dir)
        files = tree_files(staging)
        validate_export(files)
        version = staging / SERVICE_FILE
        info = version.read_bytes() if version.is_file() else b""
        if dump_versions(info) is None:
            print("Выгрузка без пригодного ConfigDumpInfo.xml. Следующая проверка будет полной.", file=sys.stderr)
            return files
        if output.exists():
            shutil.rmtree(output)
        os.replace(staging, output)
        marker.write_text(snapshot_digest(root, database, info, files), encoding="ascii")
        return files


def checked_dump(root: Path, database: dict[str, Any], skills_dir: Path | None,
                 *, full: bool = False) -> dict[str, bytes]:
    """Всегда читаем текущее состояние 1С. Снимок ускоряет повторные обращения."""
    directory = snapshot_folder(root, database)
    old_info = None if full else read_snapshot(root, database, directory)
    if old_info is not None:
        output = directory / "xml"
        marker = directory / "verified.sha256"
        # Блокировка проекта удерживается до завершения команды. При обрыве или
        # частичной записи незавершённый снимок больше не может стать основанием сверки.
        marker.unlink()
        try:
            print("1С · Обновление снимка XML по версиям объектов…", file=sys.stderr)
            run_database_skill(root, database, skills_dir, "db-dump-xml",
                               ["-ConfigDir", str(output), "-Mode", "Changes"])
            files = tree_files(output)
            validate_export(files)
            info = (output / SERVICE_FILE).read_bytes()
            old, new = dump_versions(old_info), dump_versions(info)
            if old is not None and new is not None and old.items() <= new.items():
                marker.write_text(snapshot_digest(root, database, info, files), encoding="ascii")
                return files
            # При FullDump платформа может оставить в каталоге файлы удалённых объектов.
            reason = "изменился состав или формат выгрузки"
        except (SyncError, OSError) as error:
            reason = str(error)
        print(f"Не удалось обновить снимок ({reason}). Выполняется полная выгрузка в чистую папку.",
              file=sys.stderr)
    return fresh_snapshot(root, database, skills_dir, directory)


def verify_preview(root: Path, database: dict[str, Any], skills_dir: Path | None,
                   preview: dict[str, bytes]) -> None:
    """Непосредственно перед записью проверяем версии относительно просмотренного снимка."""
    directory = snapshot_folder(root, database)
    info = read_snapshot(root, database, directory, preview)
    ibcmd = Path(database.get("v8path") or "").stem.casefold() == "ibcmd"
    if info is None or ibcmd:
        # Старые выгрузки без версий и ibcmd без ключа Конфигуратора -getChanges.
        if checked_dump(root, database, skills_dir) == preview:
            return
    else:
        # Навык делит дополнительные параметры по запятым. Пути проекта и
        # имени базы в эти параметры не подставляем. Передаём копию файла версий.
        with tempfile.TemporaryDirectory(prefix="1c-sync-check-") as tmp:
            if "," in tmp:
                raise SyncError("Для проверки -getChanges задайте временную папку без запятых в пути.")
            versions = Path(tmp) / SERVICE_FILE
            versions.write_bytes(info)
            check = Path(tmp) / "report"
            check.mkdir()
            report = check / "changes.txt"
            # В пустом каталоге навык объявляет полную выгрузку даже при
            # -getChanges. Конфигуратор в этом режиме создаёт только отчёт.
            print("Проверка изменений в Конфигураторе (-getChanges)…", file=sys.stderr)
            run_database_skill(root, database, skills_dir, "db-dump-xml", [
                "-ConfigDir", str(check), "-AdditionalV8Arguments", "-getChanges", str(report),
                "-configDumpInfoForChanges", str(versions),
            ], quiet=True)
            if report.is_symlink() or not report.is_file():
                raise SyncError("Конфигуратор не создал отчёт -getChanges. Запись остановлена.")
            changes = report.read_text(encoding="utf-8-sig").strip()
            if not changes:
                return
            if changes == "FullDump":
                (directory / "verified.sha256").unlink(missing_ok=True)
    raise SyncError("Выгрузка 1С изменилась после просмотра. Проверьте различия и повторите просмотр.")


def tree_paths(directory: Path) -> dict[str, Path]:
    if directory.is_symlink() or not directory.is_dir():
        raise SyncError(f"Каталог конфигурации не найден: {directory}")

    def walk_error(error: OSError) -> None:
        raise error

    result = {}
    for parent, dirs, files in os.walk(directory, onerror=walk_error):
        for name in dirs + files:
            path = Path(parent) / name
            if path.is_symlink():
                raise SyncError(f"Символьная ссылка в каталоге конфигурации: {path}")
        for name in files:
            if name in IGNORED_FILES:
                continue
            path = Path(parent) / name
            if not path.is_file():
                raise SyncError(f"Неподдерживаемый тип файла: {path}")
            relative = normalize("NFC", path.relative_to(directory).as_posix())
            if relative in result:
                raise SyncError(f"Неоднозначное имя файла: {relative}")
            result[relative] = path
    return result


def tree_files(directory: Path) -> dict[str, bytes]:
    return {name: path.read_bytes() for name, path in tree_paths(directory).items()}


def git_files(root: Path, commit: str, source: str, *, strict: bool = False,
              include_dump_info: bool = False) -> dict[str, str]:
    """Вернуть соответствие относительных путей и Git blob без checkout."""
    entries = run_git(root, ["--literal-pathspecs", "ls-tree", "-rz", commit, "--", source])
    files = {}
    for entry in entries.split("\0")[:-1]:
        header, name = entry.split("\t", 1)
        mode, kind, oid = header.split()
        if PurePosixPath(name).name in IGNORED_FILES and not (include_dump_info and name == f"{source}/{SERVICE_FILE}"):
            continue
        if kind != "blob" or mode == "120000":
            if strict:
                raise SyncError(f"Неподдерживаемый тип файла в конфигурации: {name}")
            continue
        relative = normalize("NFC", name.removeprefix(source + "/"))
        if relative in files:
            raise SyncError(f"Неоднозначное имя файла в Git: {relative}")
        files[relative] = oid
    return files


def read_blobs(root: Path, files: dict[str, str]) -> dict[str, bytes]:
    entries = iter(files.items())
    contents = {}
    while batch := list(islice(entries, 128)):
        contents.update(read_blob_batch(root, batch))
    return contents


def read_blob_batch(root: Path, batch: list[tuple[str, str]]) -> dict[str, bytes]:
    result = subprocess.run(
        ["git", "cat-file", "--batch"], cwd=root, input="".join(f"{oid}\n" for _, oid in batch).encode(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if result.returncode:
        raise SyncError(result.stderr.decode(errors="replace"))
    data = result.stdout
    offset = 0
    contents = {}
    for path, oid in batch:
        end = data.find(b"\n", offset)
        if end < 0:
            raise SyncError(f"Неполный ответ Git для {path}")
        header = data[offset:end].split()
        if len(header) != 3 or header[:2] != [oid.encode(), b"blob"]:
            raise SyncError(f"Не удалось прочитать {path} из Git")
        offset = end + 1
        size = int(header[2])
        contents[path] = data[offset:offset + size]
        offset += size
        if data[offset:offset + 1] != b"\n":
            raise SyncError(f"Неполный ответ Git для {path}")
        offset += 1
    return contents


def comparable(name: str, data: bytes) -> bytes:
    if PurePosixPath(name).suffix.lower() not in {".xml", ".bsl", ".txt", ".html", ".htm", ".json", ".css", ".js"}:
        return data
    if b"\0" in data:
        return data
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    return data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")


# Умолчания из контрольных выгрузок XML 2.20. При изменении схемы сравнение остаётся строгим.
MD = "{http://v8.1c.ru/8.3/MDClasses}"
XR = "{http://v8.1c.ru/8.3/xcf/readable}"
NIL = {"{http://www.w3.org/2001/XMLSchema-instance}nil": "true"}
STANDARD_DEFAULTS = {
    "LinkByType": None, "FillChecking": "DontCheck", "MultiLine": "false",
    "FillFromFillingValue": "false", "CreateOnInput": "Auto", "TypeReductionMode": "TransformValues",
    "MaxValue": NIL, "ToolTip": None, "ExtendedEdit": "false", "Format": None, "ChoiceForm": None,
    "QuickChoice": "Auto", "ChoiceHistoryOnInput": "Auto", "EditFormat": None,
    "PasswordMode": "false", "DataHistory": "Use", "MarkNegatives": "false", "MinValue": NIL,
    "Synonym": None, "Comment": None, "FullTextSearch": "Use", "ChoiceParameterLinks": None,
    "FillValue": NIL, "Mask": None, "ChoiceParameters": None,
}
# Порядок и значения из выгрузки 1С 8.3.27 после /MergeCfg с пропущенным блоком.
STANDARD_NAMES = {
    "TabularSection": ["LineNumber"],
    "Catalog": "PredefinedDataName Predefined Ref DeletionMark IsFolder Owner Parent Description Code".split(),
    "Document": "Posted Ref DeletionMark Date Number".split(),
    "DocumentJournal": "Type Ref Date Posted DeletionMark Number".split(),
    "Enum": "Order Ref".split(),
    "ExchangePlan": "ExchangeDate ThisNode ReceivedNo SentNo Ref DeletionMark Description Code".split(),
    "ChartOfCharacteristicTypes": (
        "PredefinedDataName ValueType Description Code IsFolder Parent Predefined DeletionMark Ref"
    ).split(),
    "ChartOfAccounts": (
        "PredefinedDataName Order OffBalance Type Description Code Parent Predefined DeletionMark Ref"
    ).split(),
    "ChartOfCalculationTypes": (
        "PredefinedDataName Predefined Ref DeletionMark ActionPeriodIsBasic Description Code"
    ).split(),
    "InformationRegister": "Active LineNumber Recorder Period".split(),
    "AccumulationRegister": "RecordType Active LineNumber Recorder Period".split(),
    "AccountingRegister": "Account RecordType Active LineNumber Recorder Period".split(),
    "CalculationRegister": (
        "RegistrationPeriod ReversingEntry Active EndOfBasePeriod BegOfBasePeriod "
        "EndOfActionPeriod BegOfActionPeriod ActionPeriod CalculationType LineNumber Recorder"
    ).split(),
    "BusinessProcess": "Started HeadTask Completed Ref DeletionMark Date Number".split(),
    "Task": "Executed Description RoutePoint BusinessProcess Ref DeletionMark Date Number".split(),
}
STANDARD_DIRS = {
    "Reports": "Report",
    "DataProcessors": "DataProcessor",
    "Catalogs": "Catalog",
    "Documents": "Document",
    "DocumentJournals": "DocumentJournal",
    "Enums": "Enum",
    "ExchangePlans": "ExchangePlan",
    "ChartsOfCharacteristicTypes": "ChartOfCharacteristicTypes",
    "ChartsOfAccounts": "ChartOfAccounts",
    "ChartsOfCalculationTypes": "ChartOfCalculationTypes",
    "InformationRegisters": "InformationRegister",
    "AccumulationRegisters": "AccumulationRegister",
    "AccountingRegisters": "AccountingRegister",
    "CalculationRegisters": "CalculationRegister",
    "BusinessProcesses": "BusinessProcess",
    "Tasks": "Task",
}

REQUIRED_FIELDS = {
    "Catalog": {"Owner", "Description"},
    "Document": {"Date"},
    "ExchangePlan": {"Description", "Code"},
    "ChartOfCharacteristicTypes": {"Description"},
    "ChartOfAccounts": {"Description", "Code"},
    "ChartOfCalculationTypes": {"Description"},
    "InformationRegister": {"Period"},
    "AccumulationRegister": {"Period"},
    "AccountingRegister": {"Period"},
    "CalculationRegister": {"RegistrationPeriod", "EndOfActionPeriod", "BegOfActionPeriod", "CalculationType"},
    "BusinessProcess": {"Date"},
    "Task": {"Description"},
}


ReadXML = Callable[[str], bytes | None]


def dimension_count(props: ET.Element, read_xml: ReadXML | None) -> int:
    """Количество субконто задаётся связанным планом счетов."""
    reference = props.findtext("{*}ChartOfAccounts") or ""
    kind, _, name = reference.partition(".")
    if read_xml is None or kind != "ChartOfAccounts" or not name.isidentifier():
        return 0
    data = read_xml(f"ChartsOfAccounts/{name}.xml")
    if not data:
        return 0
    chart = ET.fromstring(data).find("{*}ChartOfAccounts/{*}Properties")
    if chart is None or chart.findtext("{*}Name") != name:
        return 0
    length = chart.findtext("{*}MaxExtDimensionCount", "0")
    return int(length) if re.fullmatch(r"[0-9]{1,2}", length) else 0


def standard_names(kind: str, props: ET.Element, read_xml: ReadXML | None = None) -> list[str]:
    names = STANDARD_NAMES[kind].copy()
    if kind == "AccumulationRegister" and props.findtext("{*}RegisterType") == "Turnovers":
        names.remove("RecordType")
    if kind == "AccountingRegister":
        if props.findtext("{*}Correspondence") == "true":
            names.remove("RecordType")
        if props.findtext("{*}PeriodAdjustmentLength", "0") != "0":
            names.insert(0, "PeriodAdjustment")
        for i in range(1, dimension_count(props, read_xml) + 1):
            names.extend((f"ExtDimension{i}", f"ExtDimensionType{i}"))
    return names


def attribute_defaults(kind: str, name: str) -> dict[str, Any]:
    properties = STANDARD_DEFAULTS.copy()
    if name in REQUIRED_FIELDS.get(kind, ()):
        properties["FillChecking"] = "ShowError"
    if name in {"Parent", "Owner"}:
        properties["FillFromFillingValue"] = "true"
    if name == "Owner":
        properties["TypeReductionMode"] = "Deny"
    return properties


def default_dimension_link(link: ET.Element, owner: str, index: str) -> bool:
    expected = ((XR + "DataPath", f"AccountingRegister.{owner}.StandardAttribute.Account"),
                (XR + "LinkItem", index))
    return (len(link) == 2 and not link.attrib and not (link.text or "").strip()
            and all(child.tag == tag and child.text == value and not child.attrib
                    and not len(child) and not (child.tail or "").strip()
                    for child, (tag, value) in zip(link, expected)))


def default_standard_attributes(kind: str, props: ET.Element, block: ET.Element, read_xml: ReadXML | None) -> bool:
    if kind not in STANDARD_NAMES:
        return False
    names = standard_names(kind, props, read_xml)
    if block.attrib or (block.text or "").strip() or len(block) != len(names):
        return False
    for attr, name in zip(block, names):
        if (attr.tag != XR + "StandardAttribute" or attr.attrib != {"name": name}
                or (attr.text or "").strip() or (attr.tail or "").strip() or len(attr) != len(STANDARD_DEFAULTS)):
            return False
        for prop, (key, value) in zip(attr, attribute_defaults(kind, name).items()):
            if prop.tag != XR + key or (prop.tail or "").strip():
                return False
            if key == "LinkByType" and re.fullmatch(r"ExtDimension[0-9]+", name):
                owner = props.findtext(MD + "Name")
                if not owner or not default_dimension_link(prop, owner, name.removeprefix("ExtDimension")):
                    return False
            elif len(prop) or (prop.attrib, prop.text) != ((NIL, None) if value == NIL else ({}, value)):
                return False
    return True


def same_export(name: str, expected: bytes, actual: bytes, read_xml: ReadXML | None = None) -> bool:
    left, right = comparable(name, expected), comparable(name, actual)
    if left == right:
        return True
    folder, _, filename = name.partition("/")
    kind = STANDARD_DIRS.get(folder)
    if not kind or "/" in filename or not filename.endswith(".xml"):
        return False

    # Блоки встречаются и у владельца, и у каждой табличной части. Две явные
    # версии сравниваем побайтово, включая настройки и порядок всех реквизитов.
    marker = b"<StandardAttributes>"
    if left.count(marker) == right.count(marker):
        return False
    if left.count(marker) > right.count(marker):
        left, right = right, left
    try:
        roots = [ET.fromstring(side) for side in (left, right)]
        for root in roots:
            if (root.tag != MD + "MetaDataObject" or root.get("version") != "2.20"
                    or len(root) != 1 or root[0].tag != MD + kind):
                return False
        groups = [[root[0], *root[0].findall(f"{MD}ChildObjects/{MD}TabularSection")] for root in roots]
        if len(groups[0]) != len(groups[1]):
            return False
        omitted = set()
        for before, after in zip(*groups):
            props = after.find(MD + "Properties")
            if props is None or before.find(MD + "Properties") is None:
                return False
            block = props.find(MD + "StandardAttributes")
            if block is None or before.find(f"{MD}Properties/{MD}StandardAttributes") is not None:
                continue
            if not default_standard_attributes(after.tag.removeprefix(MD), props, block, read_xml):
                return False
            omitted.add(block)
    except ET.ParseError:
        return False
    # Убираем лишь соответствующие диапазоны. Сериализация ET изменила бы и остальной XML.
    blocks = list(roots[1].iter(MD + "StandardAttributes"))
    spans = list(re.finditer(rb"(?ms)^[ \t]*<StandardAttributes>.*?</StandardAttributes>\n", right))
    if not omitted or len(spans) != len(blocks):
        return False
    for block, span in reversed(list(zip(blocks, spans))):
        if block in omitted:
            right = right[:span.start()] + right[span.end():]
    return left == right


def compare_trees(expected: dict[str, bytes], actual: dict[str, bytes],
                  *, platform_defaults: bool = True) -> dict[str, list[str]]:
    def equal(name: str) -> bool:
        left, right = expected[name], actual[name]
        if platform_defaults:
            return same_export(name, left, right, expected.get)
        return comparable(name, left) == comparable(name, right)

    return {
        "added": sorted(actual.keys() - expected.keys()),
        "deleted": sorted(expected.keys() - actual.keys()),
        "modified": sorted(name for name in expected.keys() & actual.keys()
                           if not equal(name)),
    }


def print_tree_difference(difference: dict[str, list[str]], *, file=None) -> None:
    for key, label in (("added", "Добавлены"), ("modified", "Изменены"), ("deleted", "Удалены")):
        if difference[key]:
            print(f"{label}:", file=file)
            for value in difference[key]:
                print(f"  {value}", file=file)


def target(root: Path, database: dict[str, Any]) -> dict[str, str]:
    source = config_source(root, database).relative_to(root).as_posix()
    return {"configSrc": source, "infobase": address(root, database)}


def save_sync_point(root: Path, database_id: str, head: str, branch: str, location: dict[str, str]) -> None:
    save_database_state(root, database_id, {
        "commit": head, "branch": branch, **location,
        "syncedAt": datetime.now().astimezone().isoformat(timespec="seconds"), "tool": TOOL_VERSION,
    })


def show_init_difference(diff: dict[str, list[str]], brief: bool) -> None:
    if brief:
        print(f"  Добавлено: {len(diff['added'])}, изменено: {len(diff['modified'])}, "
              f"удалено: {len(diff['deleted'])}.")
        for entry in islice((path for files in diff.values() for path in files), 3):
            print(f"    {entry}")
    else:
        print_tree_difference(diff)


def init_command(root: Path, database: dict[str, Any], args: argparse.Namespace, *, brief: bool = False) -> int:
    head = git_head(root)
    db_id = database["id"]
    location = target(root, database)
    source = location["configSrc"]
    first_sync = database_state(root, db_id) is None
    snapshot = committed_config(root, head, source)
    if not (root / source).is_dir():
        raise SyncError(f"Не найден рабочий каталог {source}.")
    if args.dump_dir:
        dump = tree_files(args.dump_dir.expanduser())
    else:
        dump = checked_dump(root, database, args.skills_dir, full=getattr(args, "full", False))
    differences = {
        "HEAD": compare_trees(snapshot, dump),
        source: compare_trees(tree_files(root / source), dump),
    }
    branch = git_branch(root)
    if git_head(root) != head:
        raise SyncError("HEAD изменился во время проверки. Повторите init.")
    matched = not any(any(diff.values()) for diff in differences.values())
    if (first_sync and getattr(args, "interactive", False) and not args.dump_dir and not args.json
            and any(differences["HEAD"].values())):
        plan = {"database": db_id, "head": head, "branch": branch, "base": None, **location}
        return initial_load(root, database, args, plan, snapshot, dump, differences["HEAD"], brief)
    if matched:
        save_sync_point(root, db_id, head, branch, location)
    if args.json:
        print_json({"database": db_id, "head": head, "matched": matched, "differences": differences})
    elif matched:
        print(f"Конфигурация совпадает с {source} и HEAD. Сохранено состояние {head}.")
    else:
        for name, diff in differences.items():
            if any(diff.values()):
                print(f"Расхождения выгрузки относительно {name}:")
                show_init_difference(diff, brief)
        print("Состояние синхронизации не изменено.")
    return 0 if matched else 1


def working_tree_changes(root: Path, source: str | None = None) -> list[dict[str, Any]]:
    scope = ["--", source] if source else []
    output = run_git(root, ["--literal-pathspecs", "status", "--porcelain=v1", "-z", "--untracked-files=all", *scope])
    entries = iter(output.split("\0")[:-1])
    changes = []
    for entry in entries:
        status = entry[:2]
        paths = [entry[3:]]
        if "R" in status or "C" in status:
            paths.insert(0, next(entries))
        changes.append({"status": status, "paths": paths})
    return changes


def parse_name_status(data: str) -> list[dict[str, str]]:
    """Разобрать вывод git diff --name-status -z, включая Rxxx old new."""
    fields = data.split("\0")
    records: list[dict[str, str]] = []
    index = 0
    while index < len(fields) and fields[index]:
        status = fields[index]
        index += 1
        if status[:1] in {"R", "C"}:
            if index + 1 >= len(fields) or not fields[index] or not fields[index + 1]:
                raise SyncError("Git вернул неполную запись переименования")
            records.append({"status": status[:1], "old_path": fields[index], "path": fields[index + 1]})
            index += 2
        else:
            if index >= len(fields) or not fields[index]:
                raise SyncError("Git вернул неполную запись изменения файла")
            records.append({"status": status[:1], "path": fields[index]})
            index += 1
    return records


def normalized_path(value: str) -> str:
    return normalize("NFC", value)


def in_config_source(path: str, source: str) -> bool:
    path = normalized_path(path)
    source = normalized_path(source)
    return path.startswith(source + "/")


def config_relative(path: str, source: str) -> str:
    path = normalized_path(path)
    source = normalized_path(source)
    prefix = source + "/"
    return path[len(prefix):] if path.startswith(prefix) else path


def build_change_plan(records: Iterable[dict[str, str]], source: str) -> dict[str, Any]:
    """Сформировать план по записям name-status; функция не запускает Git и 1С."""
    added: set[str] = set()
    modified: set[str] = set()
    deleted: set[str] = set()
    type_changed: set[str] = set()
    outside = []
    renamed: list[dict[str, str]] = []

    def include(path: str) -> bool:
        return in_config_source(path, source) and PurePosixPath(path).name not in IGNORED_FILES

    def add_path(collection: set[str], path: str) -> None:
        if include(path):
            collection.add(config_relative(path, source))

    for record in records:
        status = record["status"]
        path = record["path"]
        paths = [record["old_path"], path] if status == "R" else [path]
        if all(not in_config_source(p, source) and PurePosixPath(p).name not in IGNORED_FILES for p in paths):
            outside.append(record)
        if status == "R":
            old_path = record["old_path"]
            old_inside = include(old_path)
            new_inside = include(path)
            if old_inside and new_inside:
                renamed.append(
                    {"from": config_relative(old_path, source), "to": config_relative(path, source)}
                )
            elif old_inside:
                add_path(deleted, old_path)
            elif new_inside:
                add_path(added, path)
        elif status in {"A", "C"}:
            add_path(added, path)
        elif status == "D":
            add_path(deleted, path)
        elif status == "T":
            add_path(type_changed, path)
        elif status == "M":
            add_path(modified, path)
        else:
            raise SyncError(f"Неизвестный статус Git: {status}")

    renamed.sort(key=lambda item: (item["from"], item["to"]))
    removed = deleted | {item["from"] for item in renamed}
    candidates = added | modified | {item["to"] for item in renamed}
    changed = candidates | removed | type_changed
    return {
        "added": sorted(added),
        "modified": sorted(modified),
        "deleted": sorted(deleted),
        "renamed": renamed,
        "type_changed": sorted(type_changed),
        "outside": outside,
        "count": len(added) + len(modified) + len(deleted) + len(renamed) + len(type_changed),
        "configuration_changed": CONFIGURATION in changed,
        "support_changes": sorted(path for path in changed if PurePosixPath(path).name == SUPPORT_FILE),
        "removals": sorted(removed),
        "load_files": sorted(path for path in candidates if PurePosixPath(path).name != SUPPORT_FILE),
    }


def git_change_records(root: Path, base_commit: str, head: str, threshold: int) -> list[dict[str, str]]:
    exists = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{base_commit}^{{commit}}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if exists.returncode != 0:
        raise SyncError(
            f"Синхронизированный коммит {base_commit} недоступен. "
            "Восстановите этот коммит или повторно проверьте базу командой init."
        )
    output = run_git(
        root,
        ["diff", "--name-status", f"--find-renames={threshold}%", "-z", base_commit, head, "--"],
    )
    return parse_name_status(output)


def configuration_summary(before: bytes, after: bytes) -> dict[str, list[str]]:
    def sections(content: bytes) -> tuple[dict[str, bytes], set[str]]:
        if not content:
            return {}, set()
        config = ET.fromstring(content.replace(b"\r\n", b"\n")).find("{*}Configuration")
        if config is None:
            raise ValueError("элемент Configuration отсутствует")
        properties = {}
        for prop in config.findall("{*}Properties/*"):
            prop.tail = None
            properties[prop.tag.split("}")[-1]] = ET.tostring(prop)
        children = {f"{node.tag.split('}')[-1]}.{node.text}" for node in config.findall("{*}ChildObjects/*")}
        return properties, children

    old_props, old_children = sections(before)
    new_props, new_children = sections(after)
    return {
        "properties": sorted(key for key in old_props.keys() | new_props.keys()
                             if old_props.get(key) != new_props.get(key)),
        "added_objects": sorted(new_children - old_children),
        "removed_objects": sorted(old_children - new_children),
    }


def membership_only(before: bytes, after: bytes) -> bool:
    """Разрешаем только добавление/удаление элементов ChildObjects, включая проверку порядка остальных."""
    def split(data: bytes):
        root = ET.fromstring(data.replace(b"\r\n", b"\n"))
        children = root.find("{*}Configuration/{*}ChildObjects")
        if children is None:
            raise ValueError("нет состава ChildObjects")
        entries = [(node.tag, node.text) for node in children]
        if len(set(entries)) != len(entries) or any(not node.text or node.attrib or len(node) for node in children):
            raise ValueError("неоднозначный состав ChildObjects")
        children[:] = []
        children.text = None
        return ET.tostring(root), entries

    old, left = split(before)
    new, right = split(after)
    common = set(left) & set(right)
    return old == new and [n for n in left if n in common] == [n for n in right if n in common]


def check_standard_attributes(obj: ET.Element, path: str, warnings: list[str],
                              read_xml: ReadXML | None = None) -> None:
    kind = obj.tag.split("}")[-1]
    if kind not in STANDARD_NAMES:
        return
    props = obj.find("{*}Properties")
    if props is None:
        warnings.append(f"{path}: отсутствует Properties, проверьте StandardAttributes.")
        return
    given = {attr.get("name") for attr in props.findall("{*}StandardAttributes/{*}StandardAttribute")}
    missing = [key for key in standard_names(kind, props, read_xml) if key not in given]
    if missing:
        warnings.append(f"{path}: в StandardAttributes отсутствуют {', '.join(missing)}. "
                        "Проверьте XML перед загрузкой.")


def attribute_source(name: str) -> bool:
    path = PurePosixPath(name)
    return len(path.parts) == 2 and path.parts[0] in STANDARD_DIRS and path.suffix == ".xml"


def check_source_xml(name: str, data: bytes, added: bool, warnings: list[str], read_xml: ReadXML) -> None:
    if not added and b"<TabularSection" not in data:
        return
    root = ET.fromstring(data)
    if len(root) != 1:
        return
    if added:
        check_standard_attributes(root[0], name, warnings, read_xml)
    for section in root[0].findall("{*}ChildObjects/{*}TabularSection"):
        title = section.findtext("{*}Properties/{*}Name", "?")
        check_standard_attributes(section, f"{name}, табличная часть {title}", warnings)


def check_new_sources(root: Path, status: dict[str, Any]) -> None:
    """До коммита проверяем новые объекты и табличные части в рабочем каталоге."""
    source = root / status["configSrc"]

    def read_source(name: str) -> bytes | None:
        path = source / name
        if path.is_file() and path.resolve().is_relative_to(source.resolve()):
            return path.read_bytes()
        return None

    for change in status["working_tree_changes"]:
        path = root / change["paths"][-1]
        if not path.is_relative_to(source):
            continue
        name = path.relative_to(source).as_posix()
        if not attribute_source(name):
            continue
        try:
            data = read_source(name)
            if data is not None:
                added = change["status"] == "??" or change["status"].startswith("A")
                check_source_xml(name, data, added, status["warnings"], read_source)
        except (ET.ParseError, OSError) as error:
            status["warnings"].append(f"{name}: ошибка чтения XML: {error}")


def check_planned_sources(root: Path, plan: dict[str, Any], files: dict[str, str]) -> None:
    def read_source(name: str) -> bytes | None:
        return read_blobs(root, {name: files[name]})[name] if name in files else None

    added = set(plan["added"])
    owners = {name: files[name] for name in plan["load_files"] if name in files and attribute_source(name)}
    for name, data in read_blobs(root, owners).items():
        try:
            check_source_xml(name, data, name in added, plan["warnings"], read_source)
        except ET.ParseError as error:
            plan["warnings"].append(f"{name}: ошибка чтения XML: {error}")


def object_paths(root: Path, objects: list[str], present: dict[str, str],
                 absent: dict[str, str]) -> tuple[set[str], set[str]]:
    """Связываем запись ChildObjects с реальным XML объекта в снимке Git."""
    names = {name.split(".", 1)[1] for name in objects}
    candidates = {path: present[path] for path in present.keys() - absent.keys()
                  if path.count("/") == 1 and path.endswith(".xml") and PurePosixPath(path).stem in names}
    result = {}
    ids = set()
    for path, data in read_blobs(root, candidates).items():
        metadata = ET.fromstring(data)
        if len(metadata) != 1:
            raise ValueError(f"неоднозначное описание {path}")
        obj = metadata[0]
        name = obj.findtext("{*}Properties/{*}Name")
        full_name = f"{obj.tag.split('}')[-1]}.{name}"
        if full_name not in objects:
            continue
        if not name or not name.isidentifier() or name != PurePosixPath(path).stem or full_name in result:
            raise ValueError(f"неоднозначное имя объекта в {path}")
        uid = obj.get("uuid", "").casefold()
        if not uid or uid in ids:
            raise ValueError(f"неоднозначный UUID объекта в {path}")
        ids.add(uid)
        result[full_name] = path

    missing = set(objects) - result.keys()
    if missing:
        raise ValueError("не найдены XML объектов: " + ", ".join(sorted(missing)))
    return set(result.values()), ids


def plan_merge(root: Path, plan: dict[str, Any], old: dict[str, str], new: dict[str, str],
               before: bytes, after: bytes) -> set[str]:
    summary = plan["configuration_summary"]
    added, removed = summary["added_objects"], summary["removed_objects"]
    if not added and not removed:
        return set()
    if summary["properties"] or not membership_only(before, after):
        raise ValueError("помимо состава изменились свойства, порядок или служебные данные конфигурации")
    create, new_ids = object_paths(root, added, new, old)
    delete, old_ids = object_paths(root, removed, old, new)
    owners = create | delete
    if new_ids & old_ids or {path.casefold() for path in create} & {path.casefold() for path in delete}:
        raise ValueError("переименование объекта требует ручной проверки")
    prefixes = tuple(name[:-4] + "/" for name in owners)
    handled = {name for name in plan["load_files"] + plan["removals"]
               if name == CONFIGURATION or name in owners or name.startswith(prefixes)}
    plan["merge"] = {"add": added, "delete": removed}
    plan["load_files"] = [name for name in plan["load_files"] if name not in handled]
    return handled


PREDEFINED_TYPES = {
    "Catalogs": "CatalogPredefinedItems",
    "ChartsOfAccounts": "ChartOfAccountsPredefinedItems",
    "ChartsOfCharacteristicTypes": "PlanOfCharacteristicKindPredefinedItems",
    "ChartsOfCalculationTypes": "CalculationTypePredefinedItems",
}


def empty_predefined(path: str, original: bytes) -> bytes:
    # Конфигуратор 8.3.27 аварийно завершается при замене префиксов пространств имён
    # через ET.tostring. Оставляем исходный заголовок 1С и удаляем только элементы.
    namespace = "{http://v8.1c.ru/8.3/xcf/predef}"
    xsi_type = "{http://www.w3.org/2001/XMLSchema-instance}type"
    kind = PREDEFINED_TYPES[PurePosixPath(path).parts[0]]
    header = re.match(rb'(?:\xef\xbb\xbf)?<\?xml [^>]+\?>\s*<PredefinedData\s+[^>]+>', original)
    try:
        root = ET.fromstring(original)
        if (header and root.tag == namespace + "PredefinedData" and len(root)
                and root.attrib == {xsi_type: kind, "version": "2.20"}
                and all(child.tag == namespace + "Item" for child in root)):
            data = header.group() + b"\r\n</PredefinedData>"
            if ET.fromstring(data).attrib == root.attrib:
                return data
    except ET.ParseError:
        pass
    raise SyncError(f"{path}: для очистки требуется исходный PredefinedData формата 2.20 с типом {kind}.")


def plan_predefined_removals(root: Path, plan: dict[str, Any], files: dict[str, str],
                             removals: list[str]) -> list[str]:
    """При удалении всего объекта файлы его Ext уже обработаны через /MergeCfg."""
    if plan["format"] != "Hierarchical":
        return []
    clear = []
    for name in removals:
        parts = name.split("/")
        if (len(parts) == 4 and parts[0] in PREDEFINED_TYPES and parts[2:] == ["Ext", "Predefined.xml"]
                and f"{parts[0]}/{parts[1]}.xml" in files and name not in files):
            clear.append(name)
    if clear:
        old = git_files(root, plan["base"], plan["configSrc"], strict=True)
        for name, data in read_blobs(root, {name: old[name] for name in clear}).items():
            empty_predefined(name, data)
            plan["deletion_verdicts"].append({"path": name, "applied": True,
                                              "reason": "пустой список предопределённых значений во временном XML"})
    return clear


def detail_plan(root: Path, plan: dict[str, Any], args: argparse.Namespace) -> None:
    """Подготовить список загрузки и передать оценку удалений штатному навыку."""
    plan.update(format=args.format, deletion_verdicts=[], clear_predefined=[], unassessed_removals=[],
                configuration_summary=None, merge=None, unmapped=[])
    if not plan["count"]:
        return
    files = git_files(root, plan["head"], plan["configSrc"])
    check_planned_sources(root, plan, files)
    merged_paths: set[str] = set()
    if plan["configuration_changed"]:
        old_files = git_files(root, plan["base"], plan["configSrc"])
        before = read_blobs(root, {CONFIGURATION: old_files[CONFIGURATION]}) if CONFIGURATION in old_files else {}
        after = read_blobs(root, {CONFIGURATION: files[CONFIGURATION]}) if CONFIGURATION in files else {}
        try:
            plan["configuration_summary"] = configuration_summary(before.get(CONFIGURATION, b""), after.get(CONFIGURATION, b""))
            if args.format == "Hierarchical" and not plan["support_changes"] and not plan["type_changed"]:
                merged_paths = plan_merge(root, plan, old_files, files, before.get(CONFIGURATION, b""), after.get(CONFIGURATION, b""))
        except (ET.ParseError, ValueError) as error:
            plan["warnings"].append(f"Невозможно выбрать /MergeCfg для {CONFIGURATION}: {error}")

    if plan["support_changes"]:
        plan["warnings"].append(f"{SUPPORT_FILE} применяется только при полной загрузке.")
    if plan["type_changed"]:
        plan["warnings"].append("Изменения типа файлов требуют проверки перед загрузкой.")
    if args.format == "Plain":
        plan["warnings"].append("Для формата Plain список частичной загрузки требует ручной проверки.")
    requested = set(plan["load_files"])
    removals = [name for name in plan["removals"] if name not in merged_paths and PurePosixPath(name).name != SUPPORT_FILE]
    load = {name for name in requested if name.lower().endswith(".xml") and name in files}
    plan["clear_predefined"] = plan_predefined_removals(root, plan, files, removals)
    load.update(plan["clear_predefined"])
    removals = [name for name in removals if name not in plan["clear_predefined"]]
    parts = (requested - load) | {name for name in removals if not name.lower().endswith(".xml")}
    plan["load_files"] = sorted(load)
    if not parts and not removals:
        return
    try:
        skill = runpy.run_path(str(skill_script("db-load-git", args.skills_dir)))
        owner_for = skill["get_object_xml_from_subfile"]
        assess_deletions = skill["get_deletion_verdicts"]
    except (SyncError, KeyError) as error:
        plan["warnings"].append(f"Недоступна оценка частичной загрузки через db-load-git: {error}")
        plan["unmapped"] = sorted(parts & requested)
        plan["unassessed_removals"] = removals
        plan["load_files"] = sorted(load)
        return

    for name in parts:
        if name in requested and name not in files:
            plan["unmapped"].append(name)
            continue
        owner = owner_for(name)
        if owner not in files:
            if name in requested:
                plan["unmapped"].append(name)
            continue
        load.add(owner)
        if name in files:
            load.add(name)
        ext = owner.removesuffix(".xml") + "/Ext/"
        load.update(path for path in files if path.startswith(ext) and PurePosixPath(path).name != SUPPORT_FILE)
    plan["load_files"] = sorted(load)
    if removals:
        # Навык читает состав владельцев с диска. Даем ему XML из HEAD,
        # чтобы локальные правки не могли изменить вердикт.
        xml = read_blobs(root, {name: files[name] for name in load if name in files and name.lower().endswith(".xml")})
        with tempfile.TemporaryDirectory(prefix="1c-sync-plan-") as directory:
            for name, data in xml.items():
                path = Path(directory) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            plan["deletion_verdicts"].extend(assess_deletions(removals, sorted(load), directory, args.format))
        if any(not entry["applied"] for entry in plan["deletion_verdicts"]):
            plan["warnings"].append("Часть удалений не применяется частичной загрузкой; проверьте необходимость полной загрузки.")
        judged = {entry["path"] for entry in plan["deletion_verdicts"]}
        plan["unassessed_removals"] = sorted(set(removals) - judged)
    plan["unmapped"].sort()


def print_json(data: dict[str, Any]) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2)
    print(text.encode("utf-8", errors="backslashreplace").decode("utf-8"))


def sync_context(root: Path, database: dict[str, Any]) -> dict[str, Any]:
    head = git_head(root)
    branch = git_branch(root)
    location = target(root, database)
    state = database_state(root, database["id"])
    warnings = []
    compatible = bool(state)
    if state:
        if state.get("branch") and state["branch"] != branch:
            warnings.append(f"Ветка при синхронизации: {state['branch']}; текущая: {branch}.")
        for key in ("configSrc", "infobase"):
            if state.get(key) and state[key] != location[key]:
                warnings.append(f"Параметр {key} изменился с момента синхронизации. Повторите init.")
                compatible = False
    changes = working_tree_changes(root)
    config_dirty = any(in_config_source(path, location["configSrc"]) and PurePosixPath(path).name not in IGNORED_FILES
                       for change in changes for path in change["paths"])
    return {
        "database": database["id"], "head": head, "branch": branch, **location,
        "base": state["commit"] if state else None, "compatible": compatible,
        "working_tree_changes": changes, "config_dirty": config_dirty, "warnings": warnings,
    }


def status_command(root: Path, database: dict[str, Any], args: argparse.Namespace) -> int:
    result = sync_context(root, database)
    check_new_sources(root, result)
    result["head_subject"] = run_git(root, ["show", "-s", "--format=%s", result["head"]]).rstrip("\n")
    result["pending"] = None
    if result["compatible"]:
        try:
            records = git_change_records(root, result["base"], result["head"], args.rename_threshold)
            result["pending"] = build_change_plan(records, result["configSrc"])["count"]
        except SyncError as error:
            result["warnings"].append(str(error))
    if args.json:
        print_json(result)
        return 0
    pending = result["pending"]
    changes = result["working_tree_changes"]
    interactive = getattr(args, "interactive", False)
    if interactive:
        field("База", f"[{result['database']}]  {result['infobase']}")
        field("Ветка", result["branch"])
        field("HEAD", result["head"])
        ui_line(result["head_subject"], 4, style="2")
        field("Сверка с 1С", result["base"] or "ещё не проводилась")
        section("Изменения")
        field("Правки Git", str(pending) if pending is not None else "нужна сверка")
        field("Без коммита", "есть изменения" if changes else "нет изменений")
        field("Правки XML", f"{'есть' if result['config_dirty'] else 'нет'}  ·  {result['configSrc']}")
    else:
        print(f"База: {result['database']}  {result['infobase']}\nВетка: {result['branch']}")
        print(f"HEAD: {result['head']} {result['head_subject']}")
        print(f"Последний синхронизированный коммит: {result['base'] or 'нет состояния'}")
        print(f"Изменения Git с последней сверки: {pending if pending is not None else 'не определено'}")
        print(f"Незакоммиченные изменения: {'есть' if changes else 'нет'}")
        print(f"Незакоммиченные изменения в {result['configSrc']}: {'есть' if result['config_dirty'] else 'нет'}")
    for change in changes:
        print(f"  {change['status']} {' -> '.join(change['paths'])}")
    for warning in result["warnings"]:
        print(f"Внимание: {warning}")
    advice = None
    if result["config_dirty"]:
        advice = "Проверьте git diff и git status. Сохраните нужные изменения в коммите перед обменом."
    elif not result["compatible"]:
        advice = f"Начните со сверки init {result['database']}. При совпадении сохранится исходный коммит."
    elif pending:
        advice = f"Далее выполните plan {result['database']}, чтобы увидеть состав загрузки из Git."
    elif pending == 0:
        advice = f"Если работали в Конфигураторе, посмотрите изменения через dump {result['database']}."
    if advice and interactive:
        print()
        ui_line(advice, style="1")
    elif advice:
        print(advice)
    return 0


def print_change_plan(plan: dict[str, Any]) -> None:
    print(f"План для базы {plan['database']}: {plan['base']} → {plan['head']} ({plan['branch']})")
    for warning in plan["warnings"]:
        print(f"Внимание: {warning}")
    print_tree_difference(plan)
    sections = (
        ("Переименованы", [f"{item['from']} -> {item['to']}" for item in plan["renamed"]]),
        ("Изменён тип", plan["type_changed"]),
        ("Изменения вне configSrc", [f"{item['status']} " + (item["old_path"] + " -> " if "old_path" in item else "")
                                    + item["path"] for item in plan["outside"]]),
        ("Удаления, включая прежние имена", plan["removals"]),
        ("Удаления по оценке db-load-git", [f"{entry['path']}: "
         f"{'применится' if entry['applied'] else 'не применится'} ({entry['reason']})"
         for entry in plan["deletion_verdicts"]]),
        ("Удаления без отдельной оценки", plan["unassessed_removals"]),
        ("Файлы для загрузки", plan["load_files"]),
        ("Файлы без определённого владельца", plan["unmapped"]),
    )
    print(f"Изменение {CONFIGURATION}: {'да' if plan['configuration_changed'] else 'нет'}")
    if plan["merge"]:
        print("Объекты верхнего уровня: /MergeCfg")
    elif plan["configuration_changed"]:
        if CONFIGURATION in plan["removals"] and CONFIGURATION not in plan["load_files"]:
            print(f"В HEAD отсутствует {CONFIGURATION}. Проверьте состав выгрузки перед загрузкой.")
        else:
            print(f"Изменения {CONFIGURATION} требуют ручной проверки.")
    summary = plan["configuration_summary"]
    if summary:
        sections += (
            ("Изменённые свойства конфигурации", summary["properties"]),
            ("Добавлены в состав", summary["added_objects"]),
            ("Удалены из состава", summary["removed_objects"]),
        )
    for title, entries in sections:
        if entries:
            print(f"{title}:")
            for entry in entries:
                print(f"  {entry}")
    if not plan["count"]:
        print("Изменений конфигурации нет.")
    if plan.get("list_file"):
        print(f"Список загрузки: {plan['list_file']}")


def pending_plan(root: Path, database: dict[str, Any], threshold: int) -> dict[str, Any]:
    plan = sync_context(root, database)
    if not plan["base"]:
        raise SyncError(f"Для базы {plan['database']} нет состояния. Сначала выполните init {plan['database']}.")
    if not plan["compatible"]:
        raise SyncError(" ".join(plan["warnings"]))
    records = git_change_records(root, plan["base"], plan["head"], threshold)
    plan.update(build_change_plan(records, plan["configSrc"]))
    return plan


def partial_load_list(plan: dict[str, Any]) -> bytes:
    blockers = []
    names = plan["load_files"]
    if (plan["configuration_changed"] and not plan["merge"]) or any(name.casefold() == CONFIGURATION.casefold() for name in names):
        blockers.append(f"изменился {CONFIGURATION} или он входит в список загрузки")
    for key, label in (
        ("support_changes", "изменилось состояние поддержки"),
        ("type_changed", "изменился тип файлов"),
        ("unmapped", "не определены файлы для загрузки"),
        ("unassessed_removals", "удаления без оценки"),
    ):
        if plan[key]:
            blockers.append(f"{label}: {', '.join(plan[key])}")
    for entry in plan["deletion_verdicts"]:
        if not entry["applied"]:
            blockers.append(f"{entry['path']}: {entry['reason']}")
    if plan["config_dirty"]:
        blockers.append(f"есть незакоммиченные изменения в {plan['configSrc']}")
    if plan["format"] == "Plain":
        blockers.append("формат Plain требует ручной проверки")
    if not names and not plan["merge"]:
        blockers.append("нет файлов для загрузки")
    if any(name != name.strip() or any(char in name for char in "\r\n\\") for name in names):
        blockers.append("имена файлов нельзя передать через -ListFile")
    if blockers:
        raise SyncError("Невозможно составить список для частичной загрузки:\n  " + "\n  ".join(blockers))
    if not names:
        return b""
    return ("\n".join(names) + "\n").encode("utf-8-sig")


def plan_command(root: Path, database: dict[str, Any], args: argparse.Namespace) -> int:
    plan = pending_plan(root, database, args.rename_threshold)
    ancestry = subprocess.run(["git", "merge-base", plan["base"], plan["head"]], cwd=root,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if ancestry.returncode == 1:
        plan["warnings"].append("У коммитов нет общего предка; сравниваются их снимки.")
    elif ancestry.returncode != 0:
        raise SyncError(ancestry.stderr.decode(errors="replace"))
    if plan["config_dirty"]:
        plan["warnings"].append("В configSrc есть локальные изменения. План рассчитан по коммитам.")
    detail_plan(root, plan, args)
    if args.list_file:
        content = partial_load_list(plan)
        if plan["clear_predefined"]:
            raise SyncError("Для очистки предопределённых элементов нужен временный XML, который создаёт load --apply.")
        if not content:
            raise SyncError("Для плана только с /MergeCfg файл -ListFile не нужен.")
        destination = args.list_file.expanduser().resolve()
        protected = (root / plan["configSrc"], root / ".sync", root / ".git")
        if any(directory in destination.parents for directory in protected):
            raise SyncError("Список загрузки следует сохранить вне configSrc, .sync и .git.")
        with destination.open("xb") as output:
            output.write(content)
        plan["list_file"] = str(destination)
    if args.json:
        print_json(plan)
    else:
        print_change_plan(plan)
        if plan["config_dirty"]:
            print("Сначала сохраните локальные изменения конфигурации в коммите и повторите план.")
        elif plan["count"]:
            print("Если правили и в Конфигураторе, выберите 4 (compare) для сравнения и выбора файлов.")
            print("Если меняли только Git, проверьте загрузку через 5 (load).")
        else:
            print("Если работали в Конфигураторе, выберите 6 (dump) для просмотра выгрузки.")
    return 0


def committed_config(root: Path, commit: str, source: str) -> dict[str, bytes]:
    files = read_blobs(root, git_files(root, commit, source, strict=True))
    if CONFIGURATION not in files:
        raise SyncError(f"В коммите {commit} не найден {source}/{CONFIGURATION}.")
    return files


def clean_config_paths(root: Path, plan: dict[str, Any], snapshot: dict[str, bytes]) -> dict[str, Path]:
    source = plan["configSrc"]
    if git_head(root) != plan["head"] or git_branch(root) != plan["branch"]:
        raise SyncError("HEAD или ветка изменились во время операции. Проверьте состояние и повторите команду.")
    changes = working_tree_changes(root, source)
    if changes:
        names = sorted({path for change in changes for path in change["paths"]})
        raise SyncError(f"Незакоммиченные изменения в {source}:\n  " + "\n  ".join(names))
    directory = root / source
    if directory.resolve() != directory:
        raise SyncError(f"Путь к {source} изменился во время операции.")
    paths = tree_paths(directory)
    differences = compare_trees(snapshot, {name: path.read_bytes() for name, path in paths.items()}, platform_defaults=False)
    if any(differences.values()):
        names = sorted(name for group in differences.values() for name in group)
        raise SyncError(f"Содержимое {source} отличается от HEAD:\n  " + "\n  ".join(names))
    return paths


def load_mismatch(plan: dict[str, Any], differences: dict[str, list[str]], args: argparse.Namespace,
                  *, after_load: bool) -> int:
    expected = "HEAD после загрузки" if after_load else "последнему синхронизированному коммиту"
    message = f"Конфигурация базы не соответствует {expected}. Состояние синхронизации не изменено."
    if args.json:
        print_json({**plan, "applied": after_load, "verified": False, "message": message, "differences": differences})
    else:
        print(message)
        print_tree_difference(differences)
    return 1


def merge_settings(added: list[str], removed: list[str]) -> bytes:
    """Запрет на корне, явные исключения только для объектов текущего шага."""
    if not (added or removed) or set(added) & set(removed):
        raise SyncError("Некорректный состав объединения.")
    settings = ET.Element("Settings", xmlns="http://v8.1c.ru/8.3/config/merge/settings",
                          version="1.2", platformVersion="8.3.11")
    parameters = ET.SubElement(settings, "Parameters")
    ET.SubElement(parameters, "AllowMainConfigurationObjectDeletion").text = "true" if removed else "false"
    objects = ET.SubElement(settings, "Objects")
    ET.SubElement(ET.SubElement(objects, "Configuration"), "MergeRule").text = "DoNotMerge"
    for key, names in (("fullNameInSecondConfiguration", added), ("fullName", removed)):
        for name in names:
            obj = ET.SubElement(objects, "Object", {key: name})
            ET.SubElement(obj, "MergeRule").text = "GetFromSecondConfiguration"
    ET.indent(settings, space="\t")
    return b"\xef\xbb\xbf" + ET.tostring(settings, encoding="utf-8", xml_declaration=True)


def build_merge_source(staging: Path, folder: Path, designer: Path, skills_dir: Path | None) -> Path:
    """Единственный импорт корня — создание новой файловой базы во временном каталоге."""
    suffix = ".exe" if os.name == "nt" else ""
    ibcmd = designer.with_name("ibcmd" + suffix)
    if not designer.is_file() or not ibcmd.is_file():
        raise SyncError(f"Для /MergeCfg нужны Конфигуратор и ibcmd в {designer.parent}.")
    donor = folder / "donor"
    donor.mkdir()
    cf = folder / "source.cf"
    command = [str(ibcmd), "infobase", "create", f"--db-path={donor}", "--create-database",
               f"--import={staging}", f"--data={folder / 'data'}"]
    result = subprocess.run(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=sys.stderr)
    if result.returncode or not (donor / "1Cv8.1CD").is_file():
        raise SyncError(f"Не удалось собрать временную конфигурацию из HEAD (ibcmd: {result.returncode}).")
    # У новой базы нет пользователей, учётные данные целевой базы сюда не передаются.
    run_database_skill(folder, {"path": str(donor), "v8path": str(ibcmd)}, skills_dir,
                       "db-dump-cf", ["-OutputFile", str(cf)])
    if not cf.is_file() or not cf.stat().st_size:
        raise SyncError("db-dump-cf не создал непустой source.cf.")
    return cf


def prepare_merge(root: Path, database: dict[str, Any], staging: Path,
                  skills_dir: Path | None) -> Callable[[list[str], list[str]], None]:
    # У cc-1c-skills нет отдельной команды объединения. Повторно используем
    # выбор версии, secret://, экранирование и защищённый запуск Конфигуратора.
    skill = runpy.run_path(str(skill_script("db-load-xml", skills_dir)))
    required = {"resolve_v8path", "quote_text", "resolve_secret", "SecretError", "reject_secret_user",
                "secure_command_line_enabled", "build_platform_launch", "run_v8", "remove_platform_launch"}
    if not required <= skill.keys():
        raise SyncError("Для /MergeCfg нужна актуальная версия навыка db-load-xml.")
    args = connection_arguments(database, root)
    options = dict(zip(args[::2], args[1::2]))
    connection = argparse.Namespace(InfoBasePath=options.get("-InfoBasePath"),
                                    InfoBaseServer=database.get("server"), InfoBaseRef=database.get("ref"))
    try:
        with redirect_stdout(sys.stderr):
            path = Path(skill["resolve_v8path"](options.get("-V8Path", ""), connection))
            if path.stem.lower() == "ibcmd":
                path = path.with_name("1cv8" + path.suffix)
            quote = skill["quote_text"]
            if connection.InfoBasePath:
                connect = ["/F", quote(connection.InfoBasePath)]
            else:
                connect = ["/S", quote(f"{connection.InfoBaseServer}/{connection.InfoBaseRef}")]
            if database.get("user"):
                skill["reject_secret_user"]("-UserName", database["user"])
                connect.append("/N" + quote(database["user"]))
            if database.get("password"):
                password = access_password(root, database)
                if not database["password"].startswith((VAULT, SESSION)):
                    password = skill["resolve_secret"](password)
                connect.append("/P" + quote(password))
            secure = skill["secure_command_line_enabled"](connection) or bool(database.get("password"))
    except (SystemExit, KeyError) as error:
        raise SyncError("Не удалось подготовить /MergeCfg. Проверьте платформу и версию db-load-xml.") from error
    except skill["SecretError"] as error:
        raise SyncError("Не удалось получить пароль для /MergeCfg.") from error

    folder = staging.parent
    cf = build_merge_source(staging, folder, path, skills_dir)

    def merge(added: list[str], removed: list[str]) -> None:
        settings = folder / "settings.xml"
        settings.write_bytes(merge_settings(added, removed))
        log = folder / "merge.log"
        log.unlink(missing_ok=True)
        cmd = ["DESIGNER", *connect, "/MergeCfg", quote(cf), "-Settings", quote(settings),
               "/Out", quote(log), "/DisableStartupDialogs", "/DisableStartupMessages"]
        try:
            with redirect_stdout(sys.stderr):
                launch = skill["build_platform_launch"](str(path), cmd, "1cv8", secure)
            try:
                result = skill["run_v8"](str(path), launch["arguments"])
            finally:
                skill["remove_platform_launch"](launch)
        except SystemExit as error:
            raise SyncError("Ошибка подготовки запуска /MergeCfg.") from error
        if not log.is_file():
            raise SyncError(f"Конфигуратор не создал журнал /MergeCfg (код {result.returncode}).")
        if result.returncode:
            report = log.read_text(encoding="utf-8-sig", errors="replace").strip()
            raise SyncError(f"/MergeCfg завершился с кодом {result.returncode}. {report}")

    return merge


def stage_config(folder: Path, snapshot: dict[str, bytes]) -> Path:
    """Навык может менять файлы, поэтому загружаем XML из коммита во временной папке."""
    staging = folder / "config"
    for name, data in snapshot.items():
        path = staging / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return staging


def initial_load(root: Path, database: dict[str, Any], args: argparse.Namespace, plan: dict[str, Any],
                 head: dict[str, bytes], preview: dict[str, bytes], diff: dict[str, list[str]], brief: bool) -> int:
    validate_export(head)
    clean_config_paths(root, plan, head)
    check_exchange_target(root, database, args, plan)
    heading("Первая сверка · Git → тестовая база 1С")
    print("Расхождения выгрузки с Git. Изменения в 1С при полной загрузке:")
    # Для init выгрузка сравнивается с HEAD. Для записи направление обратное.
    show_init_difference({"added": diff["deleted"], "modified": diff["modified"], "deleted": diff["added"]}, brief)
    ui_line("Продолжайте только для тестовой базы с резервной копией. "
            "Все доработки, которые есть только в 1С, будут потеряны.", style="1;33")
    ui_line("Обновление конфигурации БД выполняется вручную после успешной сверки.")
    effect = "Полностью заменить основную конфигурацию тестовой базы версией из Git"
    if not ask_exchange(root, database, plan, effect):
        return 1

    with tempfile.TemporaryDirectory(prefix="1c-sync-load-") as temporary:
        staging = stage_config(Path(temporary), head)
        recheck_exchange(root, database, args, plan, preview)
        clean_config_paths(root, plan, head)
        check_exchange_target(root, database, args, plan)
        (snapshot_folder(root, database) / "verified.sha256").unlink(missing_ok=True)
        run_database_skill(root, database, args.skills_dir, "db-load-xml", [
            "-ConfigDir", str(staging), "-Mode", "Full", "-Format", "Hierarchical",
        ])

    print("Проверяю основную конфигурацию после полной загрузки…")
    result = checked_dump(root, database, args.skills_dir, full=True)
    differences = compare_trees(head, result)
    if any(differences.values()):
        return load_mismatch(plan, differences, args, after_load=True)
    clean_config_paths(root, plan, head)
    check_exchange_target(root, database, args, plan)
    save_sync_point(root, database["id"], plan["head"], plan["branch"], target(root, database))
    print(f"Основная конфигурация совпадает с Git. Сохранена точка сверки {plan['head']}.")
    print("Откройте тестовую базу в Конфигураторе и обновите конфигурацию БД вручную (F7).")
    return 0


def apply_load(root: Path, plan: dict[str, Any], head: dict[str, bytes], database: dict[str, Any],
               args: argparse.Namespace, load_list: bytes | None) -> None:
    with tempfile.TemporaryDirectory(prefix="1c-sync-load-") as temporary:
        staging = stage_config(Path(temporary), head)
        merge = plan["merge"]
        if merge:
            execute_merge = prepare_merge(root, database, staging, args.skills_dir)
        if load_list:
            if plan["clear_predefined"]:
                old = git_files(root, plan["base"], plan["configSrc"], strict=True)
                previous = read_blobs(root, {name: old[name] for name in plan["clear_predefined"]})
                for name, data in previous.items():
                    path = staging / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(empty_predefined(name, data))
            # Навык может обновлять ConfigDumpInfo.xml: только на временной копии.
            entries = git_files(root, plan["head"], plan["configSrc"], strict=True, include_dump_info=True)
            if SERVICE_FILE in entries:
                (staging / SERVICE_FILE).write_bytes(read_blobs(root, {SERVICE_FILE: entries[SERVICE_FILE]})[SERVICE_FILE])
            list_file = Path(temporary) / "load.txt"
            list_file.write_bytes(load_list)
        clean_config_paths(root, plan, head)
        if not args.json:
            print_change_plan(plan)
        sys.stdout.flush()
        # Сначала вводим новые объекты, затем меняем ссылки, в конце удаляем прежние.
        if merge and merge["add"]:
            execute_merge(merge["add"], [])
        if load_list:
            run_database_skill(root, database, args.skills_dir, "db-load-xml", [
                "-ConfigDir", str(staging), "-Mode", "Partial", "-Format", args.format, "-ListFile", str(list_file),
            ])
        if merge and merge["delete"]:
            execute_merge([], merge["delete"])


def load_command(root: Path, database: dict[str, Any], args: argparse.Namespace) -> int:
    plan = pending_plan(root, database, args.rename_threshold)
    source = plan["configSrc"]
    head = committed_config(root, plan["head"], source)
    clean_config_paths(root, plan, head)
    detail_plan(root, plan, args)
    load_list = partial_load_list(plan) if plan["count"] else None
    base = head if plan["base"] == plan["head"] else committed_config(root, plan["base"], source)
    before = checked_dump(root, database, args.skills_dir)
    differences = compare_trees(base, before)
    if any(differences.values()):
        return load_mismatch(plan, differences, args, after_load=False)
    if getattr(args, "interactive", False):
        clean_config_paths(root, plan, head)
        print_change_plan(plan)
        if not plan["count"] and plan["head"] == plan["base"]:
            return 0
        action = ("Загрузить изменения в основную конфигурацию 1С" if plan["count"]
                  else "Подтвердить новый коммит в локальном состоянии")
        if not confirm_exchange(root, database, args, plan, before, action):
            return 0
        clean_config_paths(root, plan, head)
        args.apply = True
    applied = False
    if args.apply:
        if not getattr(args, "interactive", False) and plan["head"] != plan["base"]:
            recheck_exchange(root, database, args, plan, before)
            clean_config_paths(root, plan, head)
        if plan["count"]:
            del before, base
            apply_load(root, plan, head, database, args, load_list)
            applied = True
            after = checked_dump(root, database, args.skills_dir)
        else:
            after = before
        differences = compare_trees(head, after)
        if any(differences.values()):
            return load_mismatch(plan, differences, args, after_load=applied)
        clean_config_paths(root, plan, head)
        if plan["head"] != plan["base"]:
            location = {key: plan[key] for key in ("configSrc", "infobase")}
            save_sync_point(root, database["id"], plan["head"], plan["branch"], location)
    else:
        clean_config_paths(root, plan, head)
        if not args.json:
            print_change_plan(plan)
    if args.json:
        print_json({**plan, "applied": applied, "verified": args.apply, "preview": not args.apply})
    elif not args.apply and plan["count"]:
        print("Предварительный просмотр. Для загрузки укажите --apply.")
    elif args.apply:
        print(f"Конфигурация соответствует HEAD {plan['head']}. Конфигурация БД не обновлялась.")
    return 0


def apply_dump(source: Path, current: dict[str, Path], exported: dict[str, bytes],
               differences: dict[str, list[str]]) -> None:
    """Заменить только изменённые файлы; восстановить прежние при ошибке записи."""
    temporary = Path(tempfile.mkdtemp(prefix=".1c-sync-", dir=source.parent))
    undo = ExitStack()
    keep_backups = False
    try:
        writes = {}
        for index, name in enumerate(differences["added"] + differences["modified"]):
            staged = temporary / f"new-{index}"
            staged.write_bytes(exported[name])
            if name in current:
                shutil.copymode(current[name], staged)
            writes[current.get(name, source / name)] = staged

        empty_candidates = set()
        for index, name in enumerate(differences["modified"] + differences["deleted"]):
            path = current[name]
            backup = temporary / f"old-{index}"
            os.replace(path, backup)
            undo.callback(os.replace, backup, path)
            if name in differences["deleted"]:
                empty_candidates.update(parent for parent in path.parents if source in parent.parents)

        for directory in sorted(empty_candidates, key=lambda path: len(path.parts), reverse=True):
            try:
                directory.rmdir()
            except OSError as error:
                if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                    raise
            else:
                undo.callback(directory.mkdir)

        for path, staged in writes.items():
            missing_parents = [p for p in path.parents if source in p.parents and not p.is_dir()]
            for parent in reversed(missing_parents):
                parent.mkdir()
                undo.callback(parent.rmdir)
            os.link(staged, path)
            undo.callback(path.unlink)

        if any(compare_trees(exported, tree_files(source), platform_defaults=False).values()):
            raise SyncError("После записи исходники не совпали с выгрузкой.")
    except BaseException:
        try:
            undo.close()
        except OSError as error:
            keep_backups = True
            raise SyncError(f"Не удалось восстановить исходники: {error}. Резервные файлы: {temporary}") from error
        raise
    finally:
        if not keep_backups:
            shutil.rmtree(temporary)


def compare_versions(base: dict[str, bytes], head: dict[str, bytes],
                     exported: dict[str, bytes]) -> list[dict[str, str]]:
    """Два независимых набора правок от точки сверки и результат выбора версии 1С."""
    def changes(before: dict[str, bytes], after: dict[str, bytes], *, defaults: bool = True) -> dict[str, str]:
        diff = compare_trees(before, after, platform_defaults=defaults)
        return {name: action for action, paths in diff.items() for name in paths}

    database = changes(base, exported)
    git = {} if base is head else changes(base, head, defaults=False)
    transfer = database if base is head else changes(head, exported)
    entries = []
    for name in git.keys() | database.keys() | transfer.keys():
        if name not in transfer:
            kind = "same"
        elif name not in git:
            kind = "database_only"
        elif name not in database:
            kind = "git_only"
        else:
            kind = "conflict"
        entries.append({"path": name, "kind": kind, "git": git.get(name, "unchanged"),
                        "database": database.get(name, "unchanged"), "take": transfer.get(name, "unchanged")})
    return sorted(entries, key=lambda entry: (COMPARISON_ORDER.index(entry["kind"]), entry["path"]))


def text_difference(name: str, before: bytes | None, after: bytes | None, left: str, right: str) -> str:
    def lines(content: bytes | None) -> list[str]:
        data = comparable(name, content or b"")
        if b"\0" in data:
            raise ValueError
        return data.decode("utf-8-sig").splitlines(keepends=True)

    try:
        old, new = lines(before), lines(after)
    except ValueError:
        def size(data):
            return f"{len(data)} байт" if data is not None else "отсутствует"
        return f"{name} — двоичный файл. {left}: {size(before)}, {right}: {size(after)}."
    diff = unified_diff(old, new, f"{left}/{name}", f"{right}/{name}")
    return "\n".join(line.rstrip("\n") for line in diff) or f"{name} — изменилось наличие файла или кодировка."


def merge_text(name: str, base: bytes, head: bytes, exported: bytes) -> bytes:
    """Трёхстороннее слияние в изоляции. Результат с конфликтами никогда не записывается."""
    versions = [comparable(name, data) for data in (head, base, exported)]
    if any(b"\0" in data for data in versions):
        raise SyncError(f"{name} — двоичный файл. Выберите одну версию целиком.")
    with tempfile.TemporaryDirectory(prefix="1c-sync-merge-") as folder:
        for label, content in zip(("head", "base", "export"), versions):
            try:
                content.decode("utf-8-sig")
            except UnicodeDecodeError as error:
                raise SyncError(f"Файл {name} не в UTF-8. Выберите версию целиком.") from error
            (Path(folder) / label).write_bytes(content)
        result = subprocess.run(["git", "merge-file", "-p", "head", "base", "export"], cwd=folder,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        if 0 < result.returncode < 128:
            raise SyncError(f"Конфликт строк в {name}. Выберите версию целиком или пропустите файл.")
        raise SyncError(f"Не удалось объединить {name}. " + result.stderr.decode(errors="replace").strip())
    merged = result.stdout
    if head.startswith(b"\xef\xbb\xbf") and not merged.startswith(b"\xef\xbb\xbf"):
        merged = b"\xef\xbb\xbf" + merged
    if b"\r\n" in head and b"\r\n" not in merged and b"\n" not in head.replace(b"\r\n", b""):
        merged = merged.replace(b"\n", b"\r\n")
    if name.lower().endswith(".xml"):
        try:
            ET.fromstring(merged)
        except ET.ParseError as error:
            raise SyncError(f"После объединения {name} получился некорректный XML: {error}") from error
    return merged


def selected_config(base: dict[str, bytes], head: dict[str, bytes], exported: dict[str, bytes],
                    files: list[dict[str, str]], take: list[str], merge: list[str]) -> dict[str, bytes]:
    """Менять только точные пути из просмотренного списка, включая явный выбор удаления."""
    available = {entry["path"]: entry["kind"] for entry in files if entry["kind"] != "same"}
    result = head.copy()
    seen = set()
    merge_names = set(merge)
    for name in take + merge:
        if name not in available:
            raise SyncError(f"В списке различий между Git и 1С нет файла {name}. Повторите compare.")
        if name in seen:
            raise SyncError(f"Файл выбран дважды: {name}. Укажите одну версию.")
        seen.add(name)
        if name in merge_names:
            if available[name] != "conflict" or name not in base or name not in head or name not in exported:
                raise SyncError(f"Для объединения {name} нужны правки существующего файла с обеих сторон.")
            result[name] = merge_text(name, base[name], head[name], exported[name])
        elif name in exported:
            result[name] = exported[name]
        else:
            del result[name]
    return result


COMPARISON_GROUPS = {"database_only": "Только в 1С", "conflict": "Разные правки с обеих сторон",
                     "git_only": "Только в Git", "same": "Одинаковые изменения в Git и 1С"}
COMPARISON_ORDER = tuple(COMPARISON_GROUPS)


def show_comparison(plan: dict[str, Any], files: list[dict[str, str]]) -> None:
    print(f"База {plan['database']} · сверка {plan['base'][:12]} · Git {plan['branch']} {plan['head'][:12]}")
    for warning in plan["warnings"]:
        print(f"Внимание: {warning}")
    actions = {"added": "добавить", "modified": "заменить", "deleted": "УДАЛИТЬ"}
    for kind, title in COMPARISON_GROUPS.items():
        group = [(i, f) for i, f in enumerate(files, 1) if f["kind"] == kind]
        if not group:
            continue
        section(title)
        for number, item in group:
            action = actions.get(item["take"], "совпадает")
            ui_line(f"{item['path']}  ·  {action}", prefix=f"{number}. ")
    if not any(item["kind"] != "same" for item in files):
        print("Git и 1С совпадают. Для подтверждения текущего коммита выполните init (2).")
    else:
        ui_line("Для каждого выбранного номера будет взята версия 1С. Остальные файлы сохранят версию Git.")
        if CONFIGURATION in {item["path"] for item in files if item["kind"] != "same"}:
            ui_line("Меняется состав или свойства конфигурации. Проверьте Configuration.xml "
                    "вместе с XML объектов, их формами и модулями.", style="1;33")


def choose_changes(files: list[dict[str, str]], base: dict[str, bytes], head: dict[str, bytes],
                   exported: dict[str, bytes]) -> tuple[list[str], list[str]]:
    section("Выбор файлов")
    ui_line("д 1 — сравнить строки файла 1. Введите номера через пробел, чтобы взять файлы из 1С целиком.")
    ui_line("б — все правки из группы «Только в 1С». +2 — объединить независимые правки текста в файле 2. "
            "Можно сочетать, например б +2.")
    ui_line("все — привести файлы к версии 1С, включая удаления и замену правок Git.", style="1;33")
    while True:
        answer = prompt("Номера или команда [Enter — отмена]").casefold()
        if answer in {"", "0"}:
            print("Выбор отменён.")
            return [], []
        if answer in {"все", "всё"}:
            return [f["path"] for f in files if f["kind"] != "same"], []
        detail = re.fullmatch(r"[дd]\s*(\d+)", answer)
        if detail:
            item = numbered_item(files, detail[1])
            if not item:
                print("Укажите номер из списка.")
                continue
            name = item["path"]
            if item["git"] != "unchanged":
                print(text_difference(name, base.get(name), head.get(name), "Сверка", "Git"))
            if item["database"] != "unchanged":
                print(text_difference(name, base.get(name), exported.get(name), "Сверка", "1С"))
            continue
        take, merge = [], []
        for word in answer.replace(",", " ").split():
            if word == "б":
                take.extend(f["path"] for f in files if f["kind"] == "database_only")
                continue
            item = numbered_item(files, word.removeprefix("+"))
            if not item or item["kind"] == "same":
                print(f"Проверьте номер {word}. Выберите файл с различиями.")
                break
            (merge if word.startswith("+") else take).append(item["path"])
        else:
            if take or merge:
                return take, merge
            print("Выберите хотя бы один файл с различиями.")


def compare_command(root: Path, database: dict[str, Any], args: argparse.Namespace,
                    *, plan: dict[str, Any] | None = None) -> int:
    """Сверить точку обмена, HEAD и свежую выгрузку. Назначение записи — только configSrc."""
    interactive = getattr(args, "interactive", False)
    take = [normalized_path(name) for name in getattr(args, "take", [])]
    merge = [normalized_path(name) for name in getattr(args, "merge", [])]
    if args.apply and not (take or merge):
        raise SyncError("Для compare --apply выберите файлы через --take или --merge.")
    if plan is None:
        plan = pending_plan(root, database, args.rename_threshold)
    source = plan["configSrc"]
    head = committed_config(root, plan["head"], source)
    clean_config_paths(root, plan, head)
    base = head if plan["base"] == plan["head"] else committed_config(root, plan["base"], source)
    exported = checked_dump(root, database, args.skills_dir)
    clean_config_paths(root, plan, head)
    files = compare_versions(base, head, exported)
    different = any(f["kind"] != "same" for f in files)
    if not args.json:
        show_comparison(plan, files)
    if interactive and not different:
        return 0
    while True:
        if interactive:
            take, merge = choose_changes(files, base, head, exported)
            if not (take or merge):
                return 0
        try:
            result = selected_config(base, head, exported, files, take, merge)
            break
        except SyncError as error:
            if not interactive:
                raise
            print(error)
    changes = compare_trees(head, result, platform_defaults=False)
    remaining = compare_trees(result, exported)
    if getattr(args, "diff", False):
        for entry in files:
            name = entry["path"]
            if (take or merge) and name not in take and name not in merge:
                continue
            if entry["kind"] == "same":
                continue
            proposed = result if name in merge else exported
            entry["diff"] = text_difference(name, head.get(name), proposed.get(name),
                                            "Git", "Результат" if name in merge else "1С")
            if not args.json:
                print(entry["diff"])
    if (take or merge) and not args.json:
        section(f"Выбрано для записи в {source}")
        print_tree_difference(changes)
        if interactive:
            for name in merge:
                print(text_difference(name, head[name], result[name], "Git", "Объединено"))
            if any(remaining.values()):
                section("Останутся различия с 1С")
                for names in remaining.values():
                    for name in names:
                        ui_line(name)
            else:
                print("После записи файлы проекта будут соответствовать выгрузке 1С.")
    if interactive and any(changes.values()):
        if not confirm_exchange(root, database, args, plan, exported, "Перенести выбранные изменения в файлы проекта"):
            return 0
        args.apply = True
    applied = args.apply and any(changes.values())
    if applied:
        if not interactive:
            recheck_exchange(root, database, args, plan, exported)
        current = clean_config_paths(root, plan, head)
        apply_dump(root / source, current, result, changes)
    if args.json:
        print_json({**{key: plan[key] for key in ("database", "branch", "base", "head", "configSrc", "warnings")},
                    "files": files, "take": take, "merge": merge, "differences": changes, "remaining": remaining,
                    "applied": applied, "preview": not args.apply})
    elif applied:
        print(f"Проверьте Changes в GitHub Desktop и создайте коммит в текущей ветке {plan['branch']}.")
        if any(remaining.values()):
            print("После выбора остаются различия с 1С. Для совпадения с базой в проекте понадобятся такие правки:")
            print_tree_difference(remaining)
        else:
            print(f"После коммита выполните init {database['id']} (2), затем status (1).")
    elif not interactive and different:
        print("Предварительный просмотр. Используйте compare с --take ПУТЬ или --merge ПУТЬ, для записи добавьте --apply.")
    return 0


def dump_command(root: Path, database: dict[str, Any], args: argparse.Namespace) -> int:
    plan = pending_plan(root, database, args.rename_threshold)
    if plan["count"]:
        if args.apply:
            raise SyncError(f"В HEAD есть незагруженные изменения конфигурации ({plan['count']}). "
                            f"Выберите файлы через compare {database['id']} (пункт 4 в меню обмена).")
        return compare_command(root, database, args, plan=plan)
    source = plan["configSrc"]
    head = committed_config(root, plan["head"], source)
    clean_config_paths(root, plan, head)
    exported = checked_dump(root, database, args.skills_dir)
    current = clean_config_paths(root, plan, head)
    differences = compare_trees(head, exported)
    if not args.json:
        print(f"Выгрузка базы {database['id']} → {source}")
        print_tree_difference(differences)
        if not any(differences.values()):
            print("Изменений конфигурации нет.")
        elif not args.apply and not getattr(args, "interactive", False):
            print("Предварительный просмотр. Для переноса файлов укажите --apply.")
    elif args.apply and any(differences.values()):
        print(f"Выгрузка базы {database['id']} → {source}", file=sys.stderr)
        print_tree_difference(differences, file=sys.stderr)
    if getattr(args, "interactive", False) and any(differences.values()):
        if not confirm_exchange(root, database, args, plan, exported, "Заменить файлы XML и удалить отсутствующие в 1С"):
            return 0
        current = clean_config_paths(root, plan, head)
        args.apply = True
    applied = args.apply and any(differences.values())
    if applied:
        if not getattr(args, "interactive", False):
            recheck_exchange(root, database, args, plan, exported)
            current = clean_config_paths(root, plan, head)
        sys.stdout.flush()
        sys.stderr.flush()
        apply_dump(root / source, current, exported, differences)
    if args.json:
        print_json({"database": database["id"], "head": plan["head"], "configSrc": source,
                    "applied": applied, "preview": not args.apply, "differences": differences})
    elif applied:
        print(f"Проверьте и закоммитьте изменения, затем выполните init {database['id']}.")
    return 0


def git_project(directory: Path) -> Path:
    directory = configured_path(Path.cwd(), str(directory))
    if not directory.is_dir():
        raise SyncError(f"Папка проекта не найдена: {directory}. Выберите папку с исходниками XML.")
    try:
        top = run_git(directory, ["rev-parse", "--show-toplevel"]).rstrip("\r\n")
    except SyncError as error:
        raise SyncError(f"Выберите локальный Git-репозиторий с выгрузкой XML. {error}") from error
    return Path(top).resolve()


def local_catalog() -> catalog.Catalog:
    if catalog is None:
        raise SyncError("Для общего каталога скопируйте папку scripts целиком, включая sync_catalog.py.")
    return catalog.Catalog()


def profile_option(name: str) -> str | None:
    return local_catalog().read().get(name) if catalog else None


def registered_root(entry: dict[str, Any]) -> Path:
    """У удалённого проекта не подставлять родительский Git-репозиторий."""
    path = Path(entry["path"])
    if not (path / ".git").exists() or git_project(path) != path:
        raise SyncError(f"Проект @{entry['id']} недоступен: {path}. "
                        f"Укажите новую папку через projects relink {entry['id']} ПУТЬ.")
    return path


def project_argument(value: str) -> Path:
    if value.startswith("@") and "/" not in value and "\\" not in value:
        with local_catalog().edit() as data:
            record = catalog.lookup(data["projects"], value)
            root = registered_root(record)
            catalog.mark_open(record)
            return root
    return git_project(Path(value))


def valid_destination(root: Path) -> None:
    if (root / ".v8-project.json").is_file():
        project_settings(root)
    elif not any((root / p / CONFIGURATION).is_file() for p in ("src/cf", "src/config", "src", "cf")):
        print("При первом открытии укажите папку XML и подключите базу в меню.", file=sys.stderr)


def register_project(name: str, folder: Path, *, move: bool = False) -> dict[str, Any]:
    root = git_project(folder)
    valid_destination(root)
    profile = local_catalog()
    with profile.edit() as data:
        projects = data["projects"]
        if move:
            previous = Path(catalog.lookup(projects, name)["path"])
            if previous != root and previous.is_dir() and (previous / ".v8-project.json").exists():
                raise SyncError("Старый проект доступен. Для второго проекта выберите другое короткое имя.")
        record = catalog.register(projects, name, root, move=move)
        exclude_settings(root)
    return record


def short_id(title: str) -> str:
    base = re.sub(r"[^\w.-]+", "-", normalize("NFC", title)).strip("-.") or "project"
    return "project-" + base if base.isdecimal() else base


def unique_id(base: str, reserved: set[str]) -> str:
    name = base
    index = 2
    while catalog.key(name) in reserved:
        name = f"{base}-{index}"
        index += 1
    return name


def available_project_id(entries: list[dict[str, Any]], root: Path) -> str:
    return unique_id(short_id(root.name), {catalog.key(e["id"]) for e in entries})


def remember_open(root: Path) -> str:
    """Запоминаем только открытый проект. Выбор базы принадлежит текущему сеансу."""
    profile = local_catalog()
    with profile.edit() as data:
        entries = data["projects"]
        entry = catalog.by_path(entries, root)
        if entry is None:
            entry = catalog.register(entries, available_project_id(entries, root), root)
            exclude_settings(root)
        catalog.mark_open(entry)
        return entry["id"]


def project_summaries(data: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    for record in catalog.recent(data):
        row = {key: record.get(key) for key in ("id", "path", "lastOpened")}
        if record.get("name"):
            row["name"] = record["name"]
        try:
            root = registered_root(record)
            row["count"] = len(project_settings(root)["databases"])
            row["branch"] = git_branch(root)
        except (AppError, OSError, UnicodeError) as error:
            row["error"] = str(error)
        result.append(row)
    return result


# Оформление меню. Для перенаправленных потоков и старых консолей Windows — простой текст.
def ui_width() -> int:
    return max(28, min(88, shutil.get_terminal_size().columns - 2))


def styled(value: str, style: str) -> str:
    if (not sys.stdout.isatty() or "NO_COLOR" in os.environ or os.getenv("TERM") == "dumb"
            or (os.name == "nt" and not any(os.getenv(key) for key in ("WT_SESSION", "ANSICON", "TERM")))):
        return value
    return f"\033[{style}m{value}\033[0m"


def heading(title: str) -> None:
    print()
    if len(title) + 16 <= ui_width():
        print(f"  {styled('1c-sync', '1;36')}   /   {styled(title, '1')}")
    else:
        print("  " + styled("1c-sync", "1;36"))
        ui_line(title, style="1")
    print("  " + styled("─" * (ui_width() - 3), "2"))


def section(title: str) -> None:
    print()
    ui_line(title, style="1;36")


def ui_line(text: str, indent: int = 2, *, prefix: str = "", style: str = "") -> None:
    """По возможности переносим по пробелам и границам папок, сохраняя имена файлов."""
    width = ui_width()
    start = " " * indent + prefix
    if len(start) > width // 2:
        print(start.rstrip())
        start = " " * (indent + 2)
    available = width - len(start)
    while text:
        cut = available
        if len(text) > available:
            boundary = max(text.rfind(char, 0, available) for char in " /\\")
            if boundary > 0:
                cut = boundary + 1
        line = start + text[:cut].rstrip()
        print(styled(line, style) if style else line)
        text = text[cut:].lstrip()
        start = " " * len(start)


def field(name: str, value: str | Path, *, highlight: bool = False) -> None:
    label = (name + ": ").ljust(16 if ui_width() >= 58 else 14)
    ui_line(str(value), prefix=label, style="1" if highlight else "")


def option(key: int | str, label: str, *, command: str = "") -> None:
    prefix = f"{key!s:>2}   "
    if command:
        width = min(40, ui_width() - len(command) - 8)
        if len(label) < width:
            label = label.ljust(width) + command
        else:
            label = f"{label}  ({command})"
    if len(prefix) + len(label) + 2 <= ui_width():
        print(f"  {styled(prefix, '1;36')}{label}")
    else:
        ui_line(label, prefix=prefix)


def actions(*items: tuple[int | str, str]) -> None:
    """При достаточной ширине размещаем короткие действия в две колонки."""
    half = (len(items) + 1) // 2
    column = (ui_width() - 2) // 2
    if column < 32 or any(len(title) + 8 > column for _, title in items):
        for key, title in items:
            option(key, title)
        return
    for index, (key, title) in enumerate(items[:half]):
        left = f"  {styled(f'{key!s:>2}', '1;36')}   {title:<{column - 5}}"
        if index + half < len(items):
            other, label = items[index + half]
            left += f"{styled(f'{other!s:>2}', '1;36')}   {label}"
        print(left.rstrip())


def prompt(label: str) -> str:
    """Пустая строка отделяет ввод от меню. При вводе из файла эха терминала нет."""
    print()
    if len(label) + 6 > ui_width():
        ui_line(label, style="1")
        label = ""
    answer = input("  " + (styled(label, "1") + "  " if label else "") + "> ").strip()
    if not sys.stdin.isatty():
        print()
    return answer


def menu_help(text: str) -> None:
    for block in text.split("\n\n"):
        title, _, lines = block.partition("\n")
        section(title)
        ui_line(" ".join(lines.split()), 4)


def display_projects(entries: list[dict[str, Any]]) -> None:
    heading("Мои проекты")
    if not entries:
        print("  Укажите папку Git-проекта или найдите проекты с уже настроенными базами.")
    for number, item in enumerate(entries, 1):
        info = item.get("error")
        if not info:
            date = item.get("lastOpened")
            stamp = datetime.fromisoformat(date).astimezone().strftime("%d.%m.%Y %H:%M") if date else "ещё не открывали"
            info = f"баз: {item['count']}  |  {item['branch']}  |  {stamp}"
        print()
        label = f"@{item['id']}"
        option(number, f"{item['name']}  ·  {label}" if item.get("name") else label)
        ui_line(str(info), 7, style="2")
        ui_line(item["path"], 7)


def scan_projects(directory: Path, *, on_visit: Callable[[Path], None] | None = None) -> list[dict[str, Any]]:
    data = local_catalog().read()
    rows = []
    for root in catalog.discover(directory, on_visit=on_visit):
        if not (root / ".git").exists():
            continue
        try:
            if git_project(root) != root:
                continue
            count = len(project_settings(root)["databases"])
            saved = catalog.by_path(data["projects"], root)
            rows.append({"path": str(root), "count": count, "id": saved["id"] if saved else None})
        except (AppError, OSError, UnicodeError) as error:
            rows.append({"path": str(root), "error": str(error)})
    return rows


def database_search(query: str) -> dict[str, Any]:
    """Адреса всегда читаем из исходного проекта. Кэш реквизитов не создаётся."""
    hits, problems = [], []
    needle = catalog.key(query.strip()).replace("\\", "/")
    for record in catalog.recent(local_catalog().read()):
        try:
            root = registered_root(record)
            project = project_settings(root)
            for db in project["databases"]:
                try:
                    location = address(root, db)
                except (SyncError, OSError) as error:
                    problems.append({"project": record["id"], "error": f"{db['id']}: {error}"})
                    continue
                fields = [record["id"], db["id"], db.get("name") or "", location, db.get("path") or "",
                          *db.get("aliases", [])]
                if any(needle in catalog.key(value).replace("\\", "/") for value in fields):
                    hits.append({"project": record["id"], "projectPath": str(root), "id": db["id"],
                                 "name": db.get("name") or db["id"],
                                 "infobase": location, "configSrc": db.get("configSrc")})
        except (AppError, OSError, UnicodeError) as error:
            problems.append({"project": record["id"], "error": str(error)})
    return {"databases": hits, "problems": problems}


def print_matches(result: dict[str, Any]) -> None:
    for problem in result["problems"]:
        print(f"Проверьте @{problem['project']}: {problem['error']}", file=sys.stderr)
    heading("Результаты поиска")
    for index, item in enumerate(result["databases"], 1):
        print()
        option(index, f"{item['name']}  [{item['id']}]   ·   @{item['project']}")
        ui_line(item["infobase"], 7)
        ui_line(item["configSrc"] or "?", 7, prefix="XML: ", style="2")
    if not result["databases"]:
        print("Баз по запросу нет. Проверьте имя, адрес и список подключённых проектов.")


def projects_command(args: argparse.Namespace) -> int:
    store = local_catalog()
    if args.action == "scan":
        rows = scan_projects(Path(args.path))
        if args.json:
            print_json({"projects": rows})
        else:
            for index, row in enumerate(rows, 1):
                print(f"{index}. {row['path']}  {row.get('error') or row.get('id') or 'доступен для подключения'}")
            print("Чтобы подключить проект, выполните projects add ИМЯ ПУТЬ или выберите поиск папок в меню.")
    elif args.action in {"add", "relink"}:
        entry = register_project(args.alias, Path(args.path), move=args.action == "relink")
        if args.json:
            print_json(entry)
        else:
            print(f"Сохранён проект @{entry['id']}: {entry['path']}")
    elif args.action == "remove":
        with store.edit() as data:
            entries = data["projects"]
            entries.remove(catalog.lookup(entries, args.alias))
        if args.json:
            print_json({"removed": args.alias})
        else:
            print("Ссылка убрана из каталога. Папка проекта и точки сверки сохранены.")
    else:
        entries = project_summaries(store.read())
        if args.json:
            print_json({"catalog": str(store.path), "projects": entries})
        else:
            display_projects(entries)
            print(f"Локальный каталог: {store.path}")
    return 0


def unquote_path(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def choose_project(skills: Path | None = None) -> tuple[Path, str | None] | None:
    if not shutil.which("git"):
        raise SyncError("Установите Git и проверьте git --version в новом терминале.")
    directory = Path.cwd()
    if any((path / ".v8-project.json").is_file() for path in (directory, *directory.parents)):
        project = git_project(directory)
        if (project / ".v8-project.json").is_file():
            return project, None
    heading("Первый запуск")
    print()
    ui_line("Есть база 1С? Введите Н. Есть готовый Git-проект с XML? Укажите путь к его корневой папке.")
    print()
    field("Текущая папка", directory)
    while True:
        section("Другие действия")
        option("Н", "Создать проект из базы 1С")
        option("*", "Найти проекты в общей папке")
        option("!", "Настроить скрипты и платформу")
        option(0, "Выйти")
        answer = prompt("Путь к проекту или действие [Enter — текущая папка]")
        if answer.casefold() in {"*", "!", "н", "n", "h", "new"}:
            try:
                if answer.casefold() in ("н", "n", "h", "new"):
                    return new_project(skills)
                if answer == "!":
                    tools_menu()
                else:
                    scan_menu()
                    if local_catalog().read()["projects"]:
                        return None
                continue
            except CancelSetup:
                continue
            except (AppError, OSError, UnicodeError) as error:
                print(f"Ошибка: {error}", file=sys.stderr)
                continue
        if answer == "0":
            return None
        try:
            return git_project(Path(unquote_path(answer))), None
        except (SyncError, OSError) as error:
            print(f"Ошибка: {error}")


def project_settings(root: Path) -> dict[str, Any]:
    path = root / ".v8-project.json"
    if path.is_symlink():
        raise SyncError(f"Для настройки выберите проект с обычным файлом {path}.")
    return read_project(root) if path.exists() else {"databases": []}


def exclude_settings(root: Path) -> None:
    items = (".v8-project.json", ".sync/")
    if run_git(root, ["ls-files", "--", items[0], ".sync"]).strip():
        raise SyncError("Git уже отслеживает .v8-project.json или .sync. Проверьте git ls-files "
                        "и исключите личные данные из индекса перед сохранением.")
    ignored = run_git(root, ["check-ignore", "--", *items], allowed=(0, 1)).splitlines()
    if set(items) <= set(ignored):
        return
    # Локальные исключения действуют только в данном клоне и не требуют коммита.
    excludes = root / run_git(root, ["rev-parse", "--git-path", "info/exclude"]).rstrip("\r\n")
    excludes.parent.mkdir(parents=True, exist_ok=True)
    if excludes.is_symlink():
        raise SyncError(f"Проверьте ссылку {excludes} и добавьте исключения вручную.")
    rules = [b"/.v8-project.json", b"/.sync/"]
    existing = excludes.read_bytes().splitlines() if excludes.exists() else []
    missing = [line for line in rules if line not in existing]
    if missing:
        with excludes.open("ab") as stream:
            stream.write(b"\n" + b"\n".join(missing) + b"\n")
    ignored = run_git(root, ["check-ignore", "--", *items], allowed=(0, 1)).splitlines()
    if not set(items) <= set(ignored):
        raise SyncError("Добавьте /.v8-project.json и /.sync/ в конец .gitignore и повторите настройку.")


def save_project(root: Path, previous: dict[str, Any], updated: dict[str, Any],
                 *, login: tuple[dict[str, Any], str] | None = None) -> None:
    path = root / ".v8-project.json"
    with sync_operation(root):
        if project_settings(root) != previous:
            raise SyncError("Настройки изменились в другом окне. Откройте меню заново.")
        with tempfile.TemporaryDirectory(prefix="project-", dir=root / ".sync") as directory:
            tmp = Path(directory) / path.name
            tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.chmod(0o600)
            if login:
                # Сначала проверяем индекс, блокировку и версию проекта. При
                # отказе хранилища исходная запись остаётся на месте.
                remember_password(root, *login)
            os.replace(tmp, path)


def address(root: Path, db: dict[str, Any]) -> str:
    if (db.get("type") or "").casefold() == "server" or not db.get("path"):
        return f"{db.get('server') or '?'}/{db.get('ref') or '?'}"
    return str(configured_path(root, db["path"]))


def show_database(root: Path, db: dict[str, Any], *, draft: bool = False, relative_xml: bool = False) -> None:
    label = "Проверьте параметры базы" if draft else "Активная база"
    name = db.get("name") or db["id"]
    title = f"{name}   [{db['id']}]" if name != db["id"] else f"[{db['id']}]"
    field(label, title, highlight=True)
    field("Адрес 1С", address(root, db))
    if db.get("configSrc"):
        source = config_source(root, db)
        field("Исходники XML", source.relative_to(root) if relative_xml else source)
    else:
        ui_line("Укажите папку XML (configSrc) в настройках базы.")
    if db.get("v8path"):
        field("Платформа", db["v8path"])


def list_bases(root: Path, project: dict[str, Any], as_json: bool = False) -> int:
    entries = []
    for db in project["databases"]:
        entry = {key: db.get(key) for key in ("id", "name", "aliases", "branches", "configSrc")}
        try:
            entry["infobase"] = address(root, db)
        except (SyncError, OSError) as error:
            entry["infobase"] = f"Проверьте путь: {error}"
        entries.append(entry)
    if as_json:
        print_json({"project": str(root), "default": project.get("default"), "databases": entries})
        return 0
    heading("Выбор базы")
    field("Проект", root)
    for index, entry in enumerate(entries, 1):
        default = "  ·  по умолчанию" if entry["id"] == project.get("default") else ""
        print()
        title = f"{entry['name']}  [{entry['id']}]" if entry["name"] else f"[{entry['id']}]"
        option(index, title + default)
        ui_line(entry["infobase"], 7)
        ui_line(entry["configSrc"] or "укажите в настройках", 7, prefix="XML: ", style="2")
    if not entries:
        print("Баз пока нет. Откройте menu и добавьте первую базу.")
    return 0


class CancelSetup(Exception):
    pass


def ask(label: str, default: str = "", *, required: bool = False) -> str:
    while True:
        hint = f" [{default}]" if default else ""
        value = prompt(label + hint)
        if value == ":q":
            raise CancelSetup
        if not value:
            value = default
        if not required or value:
            return value
        print("Заполните поле или введите :q для отмены.")


def ask_yes(label: str) -> bool:
    return ask(label + " (да / Enter — нет)").casefold() in {"да", "yes", "y"}


def ask_path(root: Path, label: str, default: str, filename: str) -> str:
    while True:
        try:
            raw = unquote_path(ask(label, default, required=True))
            path = configured_path(root, raw)
            if path.name.casefold() == filename.casefold() and path.is_file():
                path = path.parent
            if filename == CONFIGURATION:
                path = config_source(root, {"configSrc": str(path)})
            if (path / filename).is_file():
                return path.relative_to(root).as_posix() if root in path.parents else str(path)
            print(f"Проверьте путь. В выбранной папке нужен файл {filename}: {path}")
        except (SyncError, OSError) as error:
            print(f"Ошибка: {error}")


def protect_platform_args(db: dict[str, Any], project_platform: str | None = None) -> None:
    # 1cv8 поддерживает защищённую командную строку /@. ibcmd её не принимает.
    platform = db.get("v8path") or project_platform or profile_option("v8path") or ""
    db["secureCommandLine"] = Path(platform).stem.casefold() != "ibcmd"


def platform_field(root: Path, db: dict[str, Any], *, immediate: bool = False) -> None:
    platform = unquote_path(ask("Путь к 1cv8 или каталогу платформы (Enter — общая настройка или автопоиск)",
                                db.get("v8path") or ""))
    if platform == "-":
        db.pop("v8path", None)
    elif platform:
        executable = platform_path(root, platform)
        if not executable.exists():
            if immediate:
                raise SyncError(f"Путь к платформе недоступен: {executable}. Проверьте путь к 1cv8.")
            print(f"Путь к платформе пока недоступен: {executable}. Перед сверкой проверьте его в пункте 9.")
        db["v8path"] = str(configured_path(root, platform)) if immediate else platform


def new_password(db: dict[str, Any]) -> str:
    password = hidden_password()
    if password:
        if password == ":q":
            raise CancelSetup
        prefix = VAULT if ask_yes("Запомнить пароль в системном хранилище этого компьютера") else SESSION
        db["password"] = prefix + secrets.token_hex(16)
        print("Пароль сохранится в хранилище ОС." if prefix == VAULT else "Пароль действует до выхода из программы.")
    else:
        db.pop("password", None)
    return password


def advanced_fields(root: Path, db: dict[str, Any]) -> str:
    section("Дополнительные параметры")
    ui_line("Enter сохраняет значение, знак - очищает поле. Пути считаются от папки проекта.")
    for key, label in (("aliases", "Псевдонимы через запятую"),
                       ("branches", "Ветки через запятую, например main, feature/*")):
        values = ask(label, ", ".join(db.get(key, [])))
        if values == "-":
            db.pop(key, None)
        elif values:
            db[key] = [value.strip() for value in values.split(",") if value.strip()]
    platform_field(root, db)
    user = ask("Пользователь 1С", db.get("user") or "")
    if user == "-":
        db.pop("user", None)
    elif user:
        db["user"] = user
    ui_line("Введите * для скрытого ввода пароля или имя переменной окружения, например TEST_1C_PASSWORD.")
    if "password" in db:
        print("Пароль уже настроен. Enter сохранит его.")
    while True:
        variable = ask("Звёздочка, имя переменной или Enter")
        if variable == "*":
            return new_password(db)
        if variable == "-":
            db.pop("password", None)
        elif variable:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", variable):
                print("Допустимы латинские буквы, цифры и _. Начните с буквы или _.")
                continue
            db["password"] = "secret://env/" + variable
        return ""


def connection_fields(root: Path, db: dict[str, Any]) -> None:
    file_base = (db.get("type") or ("file" if db.get("path") else "server")).casefold() == "file"
    kind = ask("Тип подключения: 1 — файловая база, 2 — серверная", "1" if file_base or "type" not in db else "2")
    while kind not in ("1", "2"):
        kind = ask("Введите 1 или 2", required=True)
    if kind == "1":
        db["type"] = "file"
        db["path"] = ask_path(root, "Папка файловой базы с 1Cv8.1CD", db.get("path") or "", "1Cv8.1CD")
        db.pop("server", None)
        db.pop("ref", None)
    else:
        db["type"] = "server"
        db["server"] = ask("Сервер 1С, например srv01:1541", db.get("server") or "", required=True)
        db["ref"] = ask("Имя базы на сервере", db.get("ref") or "", required=True)
        db.pop("path", None)


def edit_database(root: Path, project: dict[str, Any], active: str | None = None) -> str | None:
    """Сформировать черновик, не трогая неизвестные поля реестра и состояние других баз."""
    heading("Настройка базы" if active else "Новая база")
    ui_line("Enter принимает предложенное значение. Для отмены введите :q.")
    password = ""
    entries = project["databases"].copy()
    if active:
        index = next(i for i, db in enumerate(entries) if db["id"] == active)
        db = entries[index].copy()
        print(f"Постоянный id: {active}. После смены адреса или XML выполните init.")
    else:
        index = len(entries)
        db = {"id": database_id_prompt(entries)}
        entries.append(db)
    entries[index] = db
    db["name"] = ask("Название базы", db.get("name") or db["id"], required=True)
    connection_fields(root, db)
    suggested = db.get("configSrc") or xml_folder_hint(root)
    db["configSrc"] = ask_path(root, "Папка XML с Configuration.xml внутри проекта", suggested, CONFIGURATION)
    if ask_yes("Настроить пользователя, платформу, псевдонимы и ветки"):
        password = advanced_fields(root, db)
    if active and (db.get("password") or "").startswith(VAULT) and not password:
        if credential_key(root, db) != credential_key(root, project["databases"][index]):
            ui_line("Вы сменили адрес или пользователя 1С. Введите пароль для нового подключения.")
            password = new_password(db)
    updated = {**project, "databases": entries}
    if not active and len(entries) == 1 and not project.get("default"):
        updated["default"] = db["id"]
    elif project.get("default") != db["id"] and ask_yes("Сделать базой по умолчанию для команд без id"):
        updated["default"] = db["id"]
    section("Перед сохранением")
    field("Проект", root)
    show_database(root, {**db, "v8path": db.get("v8path") or project.get("v8path")}, draft=True)
    if db.get("aliases"):
        field("Псевдонимы", ", ".join(db["aliases"]))
    if db.get("branches"):
        field("Ветки Git", ", ".join(db["branches"]))
    field("По умолчанию", updated.get("default") or "не задано")
    print()
    ui_line("Сохранить параметры в .v8-project.json и локально исключить его и .sync/ из Git?")
    if not ask_yes("Сохранить"):
        raise CancelSetup
    if (db.get("password") or "").startswith((VAULT, SESSION)):
        protect_platform_args(db, project.get("v8path"))
    save_project(root, project, updated, login=(db, password) if password else None)
    print("Параметры сохранены. Для начала проверьте состояние (status).")
    return db["id"]


def select_source() -> dict[str, Any]:
    """Базу выбирают явно, даже когда в списке осталась одна строка."""
    heading("Новый проект из базы 1С")
    ui_line("1 из 3  ·  Выберите источник. Для проверки используйте тестовую копию.")
    ui_line("На любом шаге :q отменяет настройку.")
    paths = catalog.launcher_files()
    while True:
        try:
            bases = catalog.launcher_bases(paths)
        except (OSError, UnicodeError):
            ui_line("Список 1С не читается. Выберите другой .v8i или введите параметры вручную.")
            bases = []
        if bases:
            section("Список запуска 1С")
            for number, item in enumerate(bases, 1):
                option(number, item["name"])
                ui_line(item.get("path") or address(Path.cwd(), item), 7)
        else:
            print("  В списке запуска нет доступных файловых и серверных подключений.")
        actions(("+", "Ввести базу вручную"), ("Ф", "Другой список .v8i"), (0, "Отмена"))
        answer = ask("Номер базы или действие", required=True).casefold()
        if answer == "0":
            raise CancelSetup
        if answer in ("ф", "f"):
            path = configured_path(Path.cwd(), unquote_path(ask("Путь к .v8i", required=True)))
            if path.suffix.casefold() != ".v8i" or not path.is_file():
                print("Укажите файл списка баз с расширением .v8i.")
                continue
            paths = [path]
            continue
        if answer == "+":
            db = {"name": ask("Наименование базы в 1c-sync", required=True)}
            connection_fields(Path.cwd(), db)
            if db.get("path"):
                db["path"] = str(configured_path(Path.cwd(), db["path"]))
            return db
        db = numbered_item(bases, answer)
        if db:
            if "path" in db:
                if not Path(db["path"]).expanduser().is_absolute():
                    raise SyncError("В списке задан относительный путь. Выберите + и введите путь к базе вручную.")
                db["path"] = str(configured_path(Path.cwd(), db["path"]))
            return db
        print("Выберите номер базы или введите + для ручного подключения.")


FolderContents = dict[str, tuple[int, ...]]


def project_folder_contents(path: Path) -> FolderContents:
    """Снимок верхнего уровня без чтения пользовательских файлов и обхода вложенных каталогов."""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise SyncError(f"Выберите новую или пустую папку. Указанный путь уже занят: {path}")
    if path == Path.home().resolve() or path in Path(__file__).resolve().parents or path == path.parent:
        raise SyncError("Укажите отдельную папку, предназначенную для этого проекта.")
    if any((parent / ".git").exists() or (parent / ".v8-project.json").exists() for parent in path.parents):
        raise SyncError("Выберите папку вне других проектов Git и 1c-sync.")
    if any((parent / "1Cv8.1CD").is_file() for parent in path.parents):
        raise SyncError("Создайте проект отдельно от папки файловой базы 1С.")
    profile = local_catalog().directory
    if profile == path or path in profile.parents:
        raise SyncError("Каталог настроек 1c-sync должен находиться вне нового проекта.")
    items = {}
    if path.is_dir():
        for entry in path.iterdir():
            if entry.name == ".DS_Store" and not entry.is_symlink() and entry.is_file():
                continue
            if entry.name.casefold() in {".git", ".v8-project.json", ".sync", "1cv8.1cd", ".ds_store"}:
                raise SyncError(f"В папке есть «{entry.name}». Выберите отдельную папку для нового проекта.")
            info = entry.lstat()
            items[entry.name] = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)
    return items


def confirm_project_folder(root: Path) -> FolderContents:
    items = project_folder_contents(root)
    if items:
        section("Папка проекта не пустая")
        field("Папка", root)
        field("Всего элементов", str(len(items)))
        for name in sorted(items)[:6]:
            ui_line(f"• {name!r}")
        if len(items) > 6:
            ui_line(f"Ещё {len(items) - 6}.")
        ui_line("После выгрузки и сверки мастер перенесёт все файлы и подпапки в резервную папку "
                "рядом с проектом. Скрытые файлы тоже будут перенесены. Путь к копии появится на экране.")
        if not ask_yes("Очистить папку проекта с сохранением прежних файлов"):
            raise SyncError(f"Выберите новую или пустую папку. Указанный путь уже занят: {root}")
    return items


def verify_project_folder(root: Path, expected: FolderContents) -> None:
    if project_folder_contents(root) != expected:
        raise SyncError(f"Содержимое папки изменилось. Проверьте её и запустите мастер заново: {root}")


def install_project(project: Path, root: Path, expected: FolderContents) -> Path | None:
    """Оставляем настройки Finder на месте. До конца переноса каждое действие можно отменить."""
    verify_project_folder(root, expected)
    if not root.exists():
        project.rename(root)
        return None

    backup = None
    with ExitStack() as undo:
        if expected:
            backup = Path(tempfile.mkdtemp(prefix=f"{root.name} — до 1c-sync — ", dir=root.parent))
            undo.callback(backup.rmdir)
            for name in expected:
                original = root / name
                saved = original.rename(backup / name)
                undo.callback(saved.rename, original)
            verify_project_folder(root, {})

        # Установка по частям сохраняет сам каталог и .DS_Store. Git появляется последним.
        for item in sorted(project.iterdir(), key=lambda p: (p.name == ".git", p.name)):
            if item.name == ".DS_Store":
                continue
            dest = root / item.name
            if dest.exists() or dest.is_symlink():
                raise SyncError(f"В папке проекта появился новый файл или каталог: {dest}")
            item.rename(dest)
            undo.callback(dest.rename, item)
        undo.pop_all()
    return backup


def write_project_templates(root: Path, database_id: str) -> None:
    app = Path(__file__).resolve().parents[1]
    ignore = app / ".gitignore"
    instructions = app / "templates/AGENTS.example.md"
    if not ignore.is_file() or not instructions.is_file():
        raise SyncError("Скопируйте 1c-sync целиком, включая .gitignore и templates/AGENTS.example.md.")
    shutil.copyfile(ignore, root / ".gitignore")
    template = instructions.read_text(encoding="utf-8-sig")
    rules = re.sub(r"\bdemo\b", database_id, template)
    rules = rules.replace("тестовую копию с id", "базу с id")
    (root / "AGENTS.md").write_text(rules, encoding="utf-8")
    (root / ".gitattributes").write_text("src/cf/** -text\n", encoding="ascii")


def verify_first_index(project: Path, expected: set[str]) -> None:
    """Сверяем полный список, даже если Git успешно добавил только часть дерева."""
    indexed = run_git(project, ["ls-files", "-z"]).split("\0")[:-1]
    actual = {normalize("NFC", path) for path in indexed}
    if actual == expected and len(indexed) == len(expected):
        return
    lines = [f"Состав индекса отличается от выгрузки. Ожидалось файлов: {len(expected)}, "
             f"в индексе: {len(indexed)}. Коммит отменён."]
    missing = expected - actual
    if missing:
        lines.append(f"Пропущено: {len(missing)}. Примеры:")
        for name in sorted(missing)[:5]:
            reason = run_git(project, ["check-ignore", "--no-index", "-vz", "--stdin"], allowed=(0, 1),
                             stdin=os.fsencode(name) + b"\0")
            detail = reason.split("\0")
            hint = ""
            if len(detail) >= 4 and detail[2] and not detail[2].startswith("!"):
                hint = f" — правило {detail[2]!r} в {Path(detail[0]).name}, строка {detail[1]}"
            lines.append(f"  {name}{hint}")
    extra = actual - expected
    if extra:
        lines.append(f"Лишних файлов: {len(extra)}. Примеры:")
        lines.extend("  " + name for name in sorted(extra)[:5])
    if len(actual) != len(indexed):
        lines.append("Проверьте совпадающие имена файлов в разных представлениях Unicode.")
    lines.append("Проверьте указанные пути и правила Git. Повторите создание проекта после исправления.")
    raise SyncError("\n".join(lines))


def first_commit(project: Path, db: dict[str, Any], exported: dict[str, bytes]) -> None:
    """Индексируем только дерево проверенной выгрузки и явный список шаблонов."""
    source = db["configSrc"]
    folder = project / source
    for name, content in exported.items():
        relative = PurePosixPath(name)
        if any(part.casefold() in {".git", ".gitattributes", ".gitignore", ".gitmodules"} for part in relative.parts):
            raise SyncError(f"Выгрузка содержит служебный файл Git: {name}. Проверьте источник.")
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(content)

    ui_line(f"Создаю первый локальный коммит. Файлов конфигурации: {len(exported)}.")
    public = [".gitignore", ".gitattributes", "AGENTS.md"]
    run_git(project, ["add", "--", *public, source])
    expected = {*public, *(source + "/" + name for name in exported)}
    verify_first_index(project, expected)
    run_git(project, ["commit", "--quiet", "-m", "Первая выгрузка основной конфигурации 1С"])
    head = git_head(project)
    if run_git(project, ["status", "--porcelain"]).strip():
        raise SyncError("После первого коммита остались изменения. Сверка остановлена.")
    if any(compare_trees(committed_config(project, head, source), exported, platform_defaults=False).values()):
        raise SyncError("XML в первом коммите отличается от выгрузки. Проверьте фильтры Git.")
    save_sync_point(project, db["id"], head, git_branch(project), target(project, db))


def create_repository(root: Path, db: dict[str, Any], skills: Path | None, password: str,
                      expected: FolderContents, title: str) -> Path | None:
    """Собираем в закрытой соседней папке. Одна выгрузка служит снимком и источником коммита."""
    if any(os.getenv(v) for v in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                                  "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")):
        raise SyncError("Для нового проекта запустите 1c-sync в отдельном терминале вне обработчиков Git.")
    verify_project_folder(root, expected)
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".1c-sync-new-", dir=root.parent) as tmp:
        project = Path(tmp).resolve() / "project"
        project.mkdir(mode=0o700)
        print("1 из 3  ·  Готовлю Git и инструкции OpenCode…", flush=True)
        run_git(project, ["init", "-q", "--template=", "-b", "main"])
        if not run_git(project, ["var", "GIT_AUTHOR_IDENT"], allowed=(0, 128)).strip():
            ui_line("Для первого коммита Git нужны имя автора и почта. Настройки будут локальными.")
            for key, label in (("user.name", "Имя автора Git"), ("user.email", "Почта автора Git")):
                run_git(project, ["config", "--local", key, ask(label, required=True)])
        write_project_templates(project, db["id"])
        settings = {"default": db["id"], "databases": [db]}
        save_project(project, {"databases": []}, settings)

        print("2 из 3  ·  Получаю конфигурацию из 1С. Для ЗУП и ERP это может занять время…", flush=True)
        database = select_database(project, settings, db["id"])
        if password:
            # До успешной сверки пароль есть только в памяти этого запуска.
            database["password"] = SESSION + secrets.token_hex(16)
            remember_password(project, database, password)
        try:
            exported = checked_dump(project, database, skills, full=True)
        finally:
            if password:
                session_passwords.pop(credential_key(project, database), None)
        print("3 из 3  ·  Сверяю XML и сохраняю первую версию…", flush=True)
        first_commit(project, database, exported)

        verify_project_folder(root, expected)
        if password:
            try:
                remember_password(root, db, password)
            except SyncError as error:
                if not db["password"].startswith(VAULT):
                    raise
                ui_line(f"Не удалось запомнить пароль. {error}", style="1;33")
                ui_line("Выгрузка готова. Для следующего запуска можно настроить хранилище в пункте 9.")
                if not ask_yes("Сохранить проект и использовать пароль до выхода из программы"):
                    raise CancelSetup
                session = {**db, "password": SESSION + secrets.token_hex(16)}
                save_project(project, settings, {**settings, "databases": [session]}, login=(session, password))
        with local_catalog().edit() as data:
            entry = catalog.register(data["projects"], db["id"], root)
            if title != db["id"]:
                entry["name"] = title
            return install_project(project, root, expected)


def xml_folder_hint(root: Path) -> str:
    return next((part for part in ("src/cf", "src/config", "src", "cf")
                 if (root / part / CONFIGURATION).is_file()), "")


def wizard_destination(value: str) -> Path:
    raw = unquote_path(value)
    if Path(raw).expanduser().is_symlink():
        raise SyncError("Для проекта нужна обычная папка. Проверьте ссылку.")
    return configured_path(Path.cwd(), raw)


def choose_destination(db: dict[str, Any]) -> tuple[Path, str, str, bool]:
    """Проверяем и каталог на диске, и имена в профиле до обращения к 1С."""
    entries = local_catalog().read()["projects"]
    ui_line("Введите папку проекта или @имя для подключения ещё одной базы.")
    raw = ask("Папка проекта, например ~/Проекты/ZUP", required=True)
    if raw.startswith("@") and "/" not in raw and "\\" not in raw:
        root = Path(catalog.lookup(entries, raw)["path"])
    else:
        root = wizard_destination(raw)
    title = ""
    while True:
        registered = catalog.by_path(entries, root)
        on_disk = (root / ".git").exists() and ((root / ".v8-project.json").is_file() or xml_folder_hint(root))
        if registered or on_disk:
            alias = registered["id"] if registered else available_project_id(entries, root)
            title = (registered or {}).get("name") or alias
            existing = registered or {"id": alias, "path": str(root)}
        else:
            if not title:
                title = normalize("NFC", ask("Имя проекта", root.name, required=True))
            alias = short_id(title)
            if alias != title:
                field("Имя для команд", "@" + alias)
            existing = next((entry for entry in entries
                             if catalog.key(entry["id"]) == catalog.key(alias)), None)
            if existing is None:
                return root, title, alias, False

        section("Такой проект уже есть")
        field("Проект", existing.get("name") or f"@{existing['id']}")
        if existing.get("name"):
            field("Имя для команд", "@" + existing["id"])
        folder = Path(existing["path"])
        field("Папка проекта", folder)
        field("Выбранная база", db["name"])
        if folder != root:
            field("Указанный путь", root)
        option(1, "Добавить базу в существующий проект")
        option(2, "Изменить имя и создать отдельный проект")
        option(0, "Отмена")
        answer = ask("Выберите действие (Enter — отмена)")
        while answer not in ("", "0", "1", "2"):
            answer = ask("Введите 1, 2 или 0")
        if answer == "1":
            project = registered_root(existing)
            return project, existing.get("name") or existing["id"], existing["id"], True
        if answer in ("", "0"):
            raise CancelSetup
        reserved = {catalog.key(entry["id"]) for entry in entries}
        reserved.add(catalog.key(existing["id"]))
        proposed = unique_id(existing["id"], reserved)
        title = normalize("NFC", ask("Новое имя проекта", proposed, required=True))
        if registered or on_disk:
            sibling = root.with_name(short_id(title))
            root = wizard_destination(ask("Папка отдельного проекта", str(sibling), required=True))


def database_id_prompt(entries: list[dict[str, Any]], default: str = "") -> str:
    reserved = {catalog.key(name) for entry in entries
                for name in (entry["id"], entry.get("name") or "", *entry.get("aliases", []))}
    if default:
        default = unique_id(default, reserved)
    while True:
        value = normalize("NFC", ask("Короткий id базы для команд", default, required=True))
        if not re.fullmatch(r"[\w][\w.-]*", value) or value == "0":
            print("Начните с буквы или цифры. Допустимы также _, точка и дефис. 0 — выход.")
        elif catalog.key(value) in reserved:
            print("Этот id, псевдоним или имя уже используется. Выберите другой id.")
        else:
            return value


def extra_database(root: Path, project: dict[str, Any], db: dict[str, Any]) -> None:
    entries = project["databases"]
    for entry in entries:
        if entry.get("path") and db.get("path"):
            duplicate = configured_path(root, entry["path"]) == configured_path(root, db["path"])
        else:
            duplicate = (not entry.get("path") and not db.get("path")
                         and catalog.key(address(root, entry)) == catalog.key(address(root, db)))
        if duplicate:
            raise SyncError(f"Эта база уже подключена с id {entry['id']}. Выберите её в пункте 7.")

    sources = list(dict.fromkeys(item["configSrc"] for item in entries if item.get("configSrc")))
    if len(sources) == 1 and (config_source(root, {"configSrc": sources[0]}) / CONFIGURATION).is_file():
        source = sources[0]
    else:
        if sources:
            field("Каталоги XML", ", ".join(sources))
        source = ask_path(root, "Папка XML этого проекта", xml_folder_hint(root), CONFIGURATION)
    proposed = db.get("ref") or (Path(db["path"]).name if db.get("path") else db["name"])
    db.update(id=database_id_prompt(entries, short_id(proposed)), configSrc=source)
    if any(catalog.key(db["name"]) == catalog.key(item.get("name") or item["id"]) for item in entries):
        db["name"] = f"{db['name']} ({db['id']})"


def attach_database(root: Path, alias: str, project: dict[str, Any], db: dict[str, Any],
                    password: str, skills: Path | None) -> None:
    updated = {**project, "databases": [*project["databases"], db]}
    if not project["databases"] and not project.get("default"):
        updated["default"] = db["id"]
    ui_line("Добавится подключение в локальный .v8-project.json. У базы будет свой снимок и точка сверки.")
    ui_line("Общие XML, коммиты и выбор базы по умолчанию сохранятся.")
    if not ask_yes("Добавить базу в этот проект"):
        raise CancelSetup
    with local_catalog().edit() as data:
        catalog.register(data["projects"], alias, root)
        save_project(root, project, updated, login=(db, password) if password else None)
    heading("База добавлена")
    field("Проект", f"@{alias}")
    field("Новая база", db["id"])
    ui_line("Для первой сверки init прочитает конфигурацию 1С в отдельный снимок и сравнит с Git и XML.")
    if not ask_yes("Сверить новую базу сейчас"):
        ui_line("Для первой сверки выберите 2 — init.")
        return
    try:
        with sync_operation(root):
            if read_project(root) != updated:
                raise SyncError("Параметры подключения изменились. Проверьте их перед сверкой.")
            selected = select_database(root, updated, db["id"])
            args = argparse.Namespace(skills_dir=skills, dump_dir=None, json=False,
                                      interactive=True, project_snapshot=updated)
            if init_command(root, selected, args, brief=True):
                ui_line("Точка сверки пока не установлена. Для полного списка отличий выберите 2 — init.")
                ui_line("Если это другая конфигурация, создайте отдельный проект.")
    except (AppError, OSError, UnicodeError) as error:
        ui_line(f"Подключение сохранено. Сверка не завершена: {error}", style="1;33")
        ui_line("Проверьте параметры в пункте 9 и повторите 2 — init.")


def new_project(skills: Path | None) -> tuple[Path, str]:
    db = select_source()
    section("2 из 3  ·  Папка проекта и вход в 1С")
    root, title, alias, attach = choose_destination(db)
    entries = local_catalog().read()["projects"]
    if any(root in Path(entry["path"]).parents for entry in entries):
        raise SyncError("Внутри уже есть подключённый проект. Укажите отдельную папку.")
    if db.get("path") and root in Path(db["path"]).resolve().parents:
        raise SyncError("Папка проекта содержит выбранную базу 1С. Укажите отдельную папку.")
    project = project_settings(root) if attach else {}
    if attach:
        extra_database(root, project, db)
    else:
        expected = confirm_project_folder(root)
        db.update(id=alias, configSrc="src/cf")
    if any(char in str(db.get(key, "")) for key in ("server", "ref") for char in '";\r\n'):
        raise SyncError("Введите адрес сервера и имя базы в отдельных полях без строки подключения.")
    if not attach:
        skill_script("db-dump-xml", skills)
    if project.get("v8path"):
        field("Платформа проекта", project["v8path"])
    platform_field(Path.cwd(), db, immediate=True)
    user = ask("Пользователь 1С (Enter — автоматически)")
    password = ""
    if user:
        db["user"] = user
        password = new_password(db)
        if password:
            protect_platform_args(db, project.get("v8path"))
    selected = {**db, "v8path": db.get("v8path") or project.get("v8path") or profile_option("v8path")}
    connection_arguments(selected, root)

    section("3 из 3  ·  Проверьте проект и подключение")
    show_database(root, selected, draft=True)
    field("Папка проекта", root)
    field("Вход в 1С", db.get("user") or "автоматически")
    field("Имя проекта", f"{title}  ·  @{alias}" if title != alias else f"@{alias}")
    if attach:
        attach_database(root, alias, project, db, password, skills)
        return root, db["id"]

    if expected:
        field("Очистка", f"Будет перенесено в резервную папку рядом с проектом: {len(expected)}")
    field("Git", "Ветка main, локальный коммит с XML, .gitignore, .gitattributes и AGENTS.md")
    ui_line("1С → файлы проекта. Будет прочитана основная конфигурация. Данные и расширения в проект не входят.")
    ui_line("Настройки подключения и служебный снимок останутся на этом компьютере.")
    if not ask_yes("Выгрузить XML и создать локальный проект"):
        raise CancelSetup

    backup = create_repository(root, db, skills, password, expected, title)
    print()
    heading("Проект создан")
    field("Каталог", root)
    if backup:
        field("Прежние файлы", backup)
    field("Точка сверки", git_head(root)[:12])
    ui_line("В GitHub Desktop выберите File → Add Local Repository и укажите папку проекта.")
    ui_line("Для OpenCode откройте эту же папку и введите opencode в терминале.")
    return root, db["id"]


def pick_database(root: Path, project: dict[str, Any]) -> str | None:
    list_bases(root, project)
    while True:
        answer = prompt("Номер или имя базы  ·  :п — проекты  ·  0 — выход")
        if answer.casefold() in {":п", ":p", ":projects"}:
            return ""
        if answer == "0":
            return None
        if not answer:
            print("Выберите базу явно. Для добавления базы откройте настройки после выбора.")
            continue
        if answer.isdecimal() and len(answer) <= 8 and 1 <= int(answer) <= len(project["databases"]):
            return project["databases"][int(answer) - 1]["id"]
        try:
            return select_database(root, project, answer)["id"]
        except SyncError as error:
            print(f"Ошибка: {error}")


EXPORTS = {
    "xml": ("XML — отдельная копия исходников", "db-dump-xml"),
    "cf": ("CF — основная конфигурация", "db-dump-cf"),
    "dt": ("DT — вся база вместе с данными", "db-dump-dt"),
}


def tool_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    items = [{"id": name, "name": label, "skill": skill} for name, (label, skill) in EXPORTS.items()]
    return items + data["tools"]


def print_tools(data: dict[str, Any]) -> None:
    heading("Скрипты и выгрузки")
    for number, item in enumerate(tool_entries(data), 1):
        if number == 1:
            section("Выгрузки 1С")
        if number == len(EXPORTS) + 1:
            section("Мои скрипты")
        option(number, f"{item['name']}  [{item['id']}]")
        if "path" in item:
            ui_line(item["path"], 7, style="2")


def change_tool(name: str, path: str | None, title: str | None = None) -> None:
    name = catalog.validate_id(name)
    if catalog.key(name) in EXPORTS:
        raise SyncError("Имя встроенной выгрузки занято. Выберите другое имя.")
    with local_catalog().edit() as data:
        if path is None:
            data["tools"].remove(catalog.lookup(data["tools"], name))
            return
        script = configured_path(Path.cwd(), path)
        if script.suffix.casefold() != ".py" or not script.is_file():
            raise SyncError("Укажите имеющийся файл Python с расширением .py.")
        entry = catalog.register(data["tools"], name, script)
        entry["name"] = title or entry.get("name") or script.stem


def configure_tools(skills: str | None, platform: str | None) -> dict[str, Any]:
    store = local_catalog()
    if skills is not None or platform is not None:
        with store.edit() as data:
            for field, raw in (("skillsDir", skills), ("v8path", platform)):
                if raw is None:
                    continue
                if raw == "-":
                    data.pop(field, None)
                    continue
                path = configured_path(Path.cwd(), raw)
                if field == "skillsDir" and not path.is_dir():
                    raise SyncError(f"Не найдена папка с навыками: {path}")
                if field == "v8path" and not platform_path(Path.cwd(), raw).exists():
                    raise SyncError(f"Не найдена платформа: {path}")
                data[field] = str(path)
    data = store.read()
    return {"catalog": str(store.path), "skillsDir": data.get("skillsDir"), "v8path": data.get("v8path")}


def settings_menu() -> None:
    current = configure_tools(None, None)
    heading("Общие настройки")
    field("Параметры", current["catalog"])
    print()
    ui_line("Enter оставляет значение, знак - включает автоматический поиск. :q — отмена.")
    skills = unquote_path(ask("Папка с навыками 1С", current["skillsDir"] or ""))
    platform = unquote_path(ask("Общая платформа 1С", current["v8path"] or ""))
    if ask_yes("Сохранить общие пути"):
        configure_tools(skills or None, platform or None)
        print("Пути сохранены. Индивидуальные настройки платформы в проекте имеют приоритет.")


def export_copy(root: Path, database: dict[str, Any], skills: Path | None, kind: str) -> Path:
    """Каждой выгрузке отводится новый каталог вне исходников и индекса Git."""
    directory = root / ".sync/exports"
    if directory.resolve() != directory:
        raise SyncError("Для выгрузок нужна обычная папка .sync/exports в проекте.")
    directory.mkdir(mode=0o700, exist_ok=True)
    tag = re.sub(r"[^\w.-]", "_", database["id"])[:48]
    prefix = datetime.now().strftime("%Y%m%d-%H%M%S-") + tag + "-"
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=directory))
    try:
        if kind == "xml":
            output = folder / "xml"
            output.mkdir()
            dump_database(root, database, output, skills)
            artifact = output / CONFIGURATION
        else:
            output = folder / f"export.{kind}"
            run_database_skill(root, database, skills, EXPORTS[kind][1], ["-OutputFile", str(output)])
            artifact = output
        if not artifact.is_file() or not artifact.stat().st_size:
            raise SyncError(f"Не создана полная выгрузка. Проверьте сообщение 1С и {artifact}.")
        return output
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def launch_tool(root: Path, db: dict[str, Any], project: dict[str, Any], item: dict[str, Any],
                skills: Path | None, *, execute: bool, as_json: bool = False, interactive: bool = False) -> int:
    source = config_source(root, db)
    location = target(root, db)
    payload = {"project": str(root), "database": db["id"], "tool": item["id"], **location}
    script = Path(item["path"]) if "path" in item else None
    if not as_json:
        print(f"\nПроект: {root}  |  Ветка: {git_branch(root)}")
        show_database(root, db)
        print(f"Задача: {item['name']}")
        if script:
            print(f"Запускаемый Python-скрипт: {script}")
        else:
            print(f"Результат сохранится в новой папке {root / '.sync/exports'}.")
    if interactive:
        phrase = f"да {db['id']}"
        execute = prompt(f"Для запуска введите «{phrase}» [Enter — отмена]") == phrase
    if not execute:
        if as_json:
            print_json({**payload, "executed": False})
        else:
            print("Запуск отменён." if interactive else "Предварительный просмотр. Для запуска укажите --execute.")
        return 0
    with sync_operation(root):
        if read_project(root) != project or resolve_database(root, db["id"]) != db or target(root, db) != location:
            raise SyncError("Настройки базы изменились. Проверьте адрес и повторите выбор.")
        if script is not None:
            current = catalog.lookup(local_catalog().read()["tools"], item["id"])
            if current != item or not script.is_file() or script.suffix.casefold() != ".py":
                raise SyncError("Проверьте путь к скрипту в разделе tools и повторите выбор.")
            environment = {
                **os.environ, "ONEC_SYNC_PROJECT": str(root), "ONEC_SYNC_DATABASE": db["id"],
                "ONEC_SYNC_CONFIG_SRC": str(source), "ONEC_SYNC_BRANCH": git_branch(root),
                "ONEC_SYNC_V8PATH": str(platform_path(root, db["v8path"])) if db.get("v8path") else "",
                "ONEC_SYNC_SKILLS_DIR": str(skills or os.getenv("CC_1C_SKILLS_DIR") or profile_option("skillsDir") or ""),
            }
            result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(script)], cwd=root,
                                    env=environment, stdout=sys.stderr if as_json else None)
            if result.returncode:
                raise SyncError(f"Скрипт {item['id']} завершился с кодом {result.returncode}.")
        else:
            output = export_copy(root, db, skills, item["id"])
            payload["output"] = str(output)
            if not as_json:
                print(f"Сохранено: {output}")
    if as_json:
        print_json({**payload, "executed": True})
    elif script is not None:
        print(f"Готово: {item['name']}.")
    return 0


def tools_menu(root: Path | None = None, database: dict[str, Any] | None = None,
               project: dict[str, Any] | None = None, skills: Path | None = None) -> None:
    while True:
        data = local_catalog().read()
        items = tool_entries(data)
        print_tools(data)
        if database is not None:
            print()
            field("База", f"{database.get('name') or database['id']}  [{database['id']}]")
            field("Адрес 1С", address(root, database))
        section("Управление")
        actions(("+", "Подключить .py"), ("-", "Убрать из списка"), ("П", "Общие пути"), (0, "Назад"))
        print()
        field("Мои скрипты", local_catalog().directory / "scripts")
        choice = ask("Скрипт или действие")
        if choice == "0":
            return
        if choice == "+":
            name = ask("Короткое имя скрипта", required=True)
            file = unquote_path(ask("Путь к доверенному файлу .py", required=True))
            title = ask("Название для меню", Path(file).stem)
            if ask_yes(f"Подключить {file} под именем {name}"):
                change_tool(name, file, title)
        elif choice == "-":
            name = ask("Короткое имя подключённого скрипта", required=True)
            if ask_yes(f"Убрать {name} из меню, сохранив сам файл"):
                change_tool(name, None)
        elif choice.casefold() in {"п", "p"}:
            settings_menu()
        elif database is None:
            print("Для запуска откройте проект и выберите базу, затем пункт 11.")
        else:
            item = numbered_item(items, choice) or catalog.lookup(items, choice)
            launch_tool(root, database, project, item, skills, execute=False, interactive=True)
            return


def ask_exchange(root: Path, database: dict[str, Any], plan: dict[str, Any], effect: str) -> bool:
    heading("Подтверждение записи")
    ui_line(effect + ".", style="1;33")
    print()
    show_database(root, database)
    field("Ветка", plan["branch"])
    field("Коммит", plan["head"])
    phrase = f"да {database['id']}"
    if prompt(f"Для записи введите «{phrase}» [Enter — отмена]") != phrase:
        print("Запись отменена.")
        return False
    print("Повторная проверка перед записью…")
    return True


def confirm_exchange(root: Path, database: dict[str, Any], args: argparse.Namespace,
                     plan: dict[str, Any], preview: dict[str, bytes], effect: str) -> bool:
    if not ask_exchange(root, database, plan, effect):
        return False
    recheck_exchange(root, database, args, plan, preview)
    return True


def check_exchange_target(root: Path, database: dict[str, Any], args: argparse.Namespace,
                          plan: dict[str, Any]) -> None:
    if read_project(root) != args.project_snapshot or target(root, database) != {
            key: plan[key] for key in ("configSrc", "infobase")}:
        raise SyncError("Настройки изменились. Проверьте проект и заново выберите базу.")
    state = database_state(root, database["id"])
    if (state["commit"] if state else None) != plan["base"]:
        raise SyncError("Точка синхронизации изменилась. Повторите просмотр.")
    if git_head(root) != plan["head"] or git_branch(root) != plan["branch"]:
        raise SyncError("Ветка или коммит изменились. Повторите просмотр.")


def recheck_exchange(root: Path, database: dict[str, Any], args: argparse.Namespace,
                     plan: dict[str, Any], preview: dict[str, bytes]) -> None:
    check_exchange_target(root, database, args, plan)
    verify_preview(root, database, args.skills_dir, preview)
    if read_project(root) != args.project_snapshot:
        raise SyncError("Настройки изменились при проверке. Выберите базу заново.")


def menu_operation(root: Path, database: dict[str, Any], project: dict[str, Any],
                   parser: argparse.ArgumentParser, command: str, skills: Path | None) -> None:
    args = parser.parse_args([command, "--", database["id"]])
    args.skills_dir = skills
    args.project_snapshot = project
    args.interactive = True
    heading(f"{MENU_LABELS[command]}   ({command})")
    ui_line(TITLES[command])
    print()
    if command == "init":
        ui_line("Сверка прочитает основную конфигурацию 1С и при совпадении запишет локальную точку отсчёта.")
        if not ask_yes("Начать сверку"):
            print("Сверка отменена.")
            return
    if command in {"load", "dump", "compare"}:
        ui_line("Предварительный просмотр. Платформа обновит локальный снимок XML базы.")
    operation = sync_operation(root) if command in {"init", "load", "dump", "compare"} else nullcontext()
    with operation:
        if read_project(root) != project:
            raise SyncError("Настройки изменились. Заново выберите базу.")
        result = COMMANDS[command](root, database, args)
    if result == 1 and command == "init" and database_state(root, database["id"]) is None:
        print("Проверьте адрес базы, ветку и отличия. Для повторной сверки выберите 2 (init).")
    elif result == 1:
        print("Проверьте адрес базы, ветку и точку сверки. Для сравнения с 1С выберите 4 (compare).")
    elif command == "init":
        print("Далее проверьте состояние (1) и посмотрите план (3).")


def show_guide(skills: Path | None) -> None:
    heading("Порядок работы")
    menu_help(GUIDE)
    section("Проверка установки")
    field("Python", sys.version.split()[0])
    field("Git", shutil.which("git") or "Установите Git")
    for name, purpose in (("db-dump-xml", "сверка и просмотр"), ("db-load-git", "анализ удалений"),
                          ("db-load-xml", "частичная запись"), ("db-dump-cf", "объединение и CF"),
                          ("db-dump-dt", "выгрузка всей базы в DT")):
        try:
            path = skill_script(name, skills)
            field(name, f"{purpose}  ·  {path}")
        except SyncError:
            field(name, f"{purpose}  ·  укажите папку навыков через menu --skills-dir «путь»")
    section("Навигация после выбора базы")
    ui_line("Пункт 11 → П сохраняет общие пути к платформе и скриптам. Пункт 9 открывает настройки базы.")
    ui_line("12 открывает каталог проектов. Введите Б в каталоге или 13 в проекте для поиска базы по адресу.")


def numbered_item(entries: list[Any], value: str) -> Any:
    if value.isdecimal() and len(value) <= 8 and 1 <= int(value) <= len(entries):
        return entries[int(value) - 1]
    return None


def connect_project(folder: Path) -> Path:
    root = git_project(folder)
    old = catalog.by_path(local_catalog().read()["projects"], root)
    if old:
        return registered_root(old)
    print(f"Проект: {root}")
    alias = ask("Короткое имя для команд, например myBase", required=True)
    if not ask_yes(f"Сохранить @{alias} и исключить параметры и .sync/ из Git локально"):
        raise CancelSetup
    register_project(alias, root)
    return root


def scan_menu() -> None:
    heading("Поиск проектов")
    print()
    ui_line("Укажите общую папку с проектами, например ~/Documents/Проекты 1С.")
    ui_line("Точка (.) — искать в текущей папке. Enter — вернуться без поиска.")
    field("Текущая папка", Path.cwd())
    answer = ask("В какой папке искать .v8-project.json")
    if not answer:
        return
    base = configured_path(Path.cwd(), unquote_path(answer))
    home = Path.home().resolve()
    if base == home or base in home.parents or base == base.parent:
        ui_line(f"Поиск во всех подпапках {base} может занять много времени.", style="1;33")
        if not ask_yes("Искать здесь"):
            return

    visited = 0
    last_update = time.monotonic()

    def progress(folder: Path) -> None:
        nonlocal visited, last_update
        visited += 1
        now = time.monotonic()
        if now - last_update >= 1:
            label = f"  Проверено папок: {visited}  ·  "
            width = ui_width()
            path = str(folder)
            if len(label) + len(path) > width:
                path = "…" + path[-max(1, width - len(label) - 1):]
            if sys.stdout.isatty():
                print("\r" + (label + path).ljust(width), end="", flush=True)
            else:
                print(label + path, flush=True)
            last_update = now

    print()
    ui_line("Ctrl+C — остановить поиск и вернуться в меню.")
    ui_line(f"Ищу проекты в {base}…")
    sys.stdout.flush()
    try:
        found = scan_projects(base, on_visit=progress)
    except KeyboardInterrupt:
        print(f"\nПоиск остановлен. Проверено папок: {visited}.")
        return
    print(f"\n  Поиск завершён. Проверено папок: {visited}.")
    if not found:
        ui_line("Настроенные Git-проекты не найдены. Укажите путь к проекту, чтобы создать настройки.")
        return
    section("Найденные проекты")
    for index, row in enumerate(found, 1):
        info = row.get("error") or (f"@{row['id']}" if row.get("id") else f"баз: {row['count']}")
        print()
        option(index, row["path"])
        ui_line(info, 7, style="2")
    selected = ask("Номера через запятую, * — все доступные, Enter — назад")
    if not selected:
        return
    choices = found if selected == "*" else [numbered_item(found, value.strip()) for value in selected.split(",")]
    if not all(choices):
        raise SyncError("Проверьте номера найденных проектов.")
    for row in choices:
        if not row.get("error") and not row.get("id"):
            connect_project(Path(row["path"]))


def search_menu() -> tuple[Path, str] | None:
    heading("Поиск по всем базам")
    text = ask("Имя базы, псевдоним или часть адреса [Enter — все базы]")
    result = database_search(text)
    print_matches(result)
    if not result["databases"]:
        return None
    answer = ask("Номер найденной базы [Enter — назад]")
    if not answer or answer == "0":
        return None
    selected = numbered_item(result["databases"], answer)
    if not selected:
        raise SyncError("Проверьте номер базы в списке результатов.")
    project = catalog.lookup(local_catalog().read()["projects"], selected["project"])
    root = registered_root(project)
    db = resolve_database(root, selected["id"])
    if (str(root) != selected["projectPath"] or db["id"] != selected["id"] or address(root, db) != selected["infobase"]
            or db.get("configSrc") != selected["configSrc"]):
        raise SyncError("Адрес или папка исходников изменились. Повторите поиск.")
    return root, db["id"]


def project_hub(skills: Path | None) -> tuple[Path, str | None] | None:
    while True:
        entries = project_summaries(local_catalog().read())
        display_projects(entries)
        section("Открыть")
        actions(("Н", "Создать проект из базы 1С"), ("+", "Подключить проект"), ("С", "Найти проекты в папке"),
                ("Б", "Поиск по всем базам"), ("И", "Скрипты и настройки"))
        section("Управление")
        actions(("П", "Исправить путь"), ("-", "Убрать из списка"), (9, "Помощь"), (0, "Выход"))
        choice = ask("Номер, @имя или действие")
        value = choice.casefold()
        if value in ("0", "выход", "exit"):
            return None
        if not value:
            print("Выберите проект явно, например 1, либо введите Б для поиска базы.")
            continue
        if value in ("н", "n", "h", "new"):
            return new_project(skills)
        if value == "+":
            path = unquote_path(ask("Путь к Git-проекту с XML", required=True))
            return connect_project(Path(path)), None
        if value in ("с", "c", "scan"):
            scan_menu()
        elif value in ("б", "b", "search"):
            result = search_menu()
            if result:
                return result
        elif value in ("и", "t", "tools"):
            tools_menu()
        elif value in ("9", "help", "?"):
            show_guide(skills)
        elif value in ("п", "r", "relink", "-"):
            answer = ask("Номер или @имя проекта", required=True)
            selected = numbered_item(entries, answer) or catalog.lookup(entries, answer)
            alias = selected["id"]
            if value == "-":
                if ask_yes(f"Убрать только ссылку @{alias} из каталога"):
                    with local_catalog().edit() as data:
                        item = catalog.lookup(data["projects"], alias)
                        if item["path"] != selected["path"]:
                            raise SyncError("Путь уже изменился. Повторите выбор.")
                        data["projects"].remove(item)
            else:
                print(f"Старый путь: {selected['path']}")
                path = Path(unquote_path(ask("Новая папка проекта", required=True)))
                if ask_yes(f"Связать @{alias} с {path}"):
                    register_project(alias, path, move=True)
        else:
            record = numbered_item(entries, choice) or catalog.lookup(entries, choice)
            return registered_root(record), None


def interactive_menu(parser: argparse.ArgumentParser, directory: str | None, skills: Path | None) -> int:
    store = local_catalog()
    root = project_argument(directory) if directory else None
    active = None
    if root is None and (Path.cwd() / ".v8-project.json").is_file() and len(store.read()["projects"]) < 2:
        root = git_project(Path.cwd())
    if root is None and not store.read()["projects"]:
        first = choose_project(skills)
        if first:
            root, active = first
        if root is None and not store.read()["projects"]:
            return 0
    while True:
        try:
            if root is None:
                selection = project_hub(skills)
                if selection is None:
                    return 0
                root, active = selection
            if not project_menu(parser, root, skills, active):
                return 0
        except CancelSetup:
            print("Настройка отменена.")
        except (AppError, OSError, UnicodeError) as error:
            if directory or not store.read()["projects"]:
                raise
            print(f"Ошибка: {error}", file=sys.stderr)
        directory, root = None, None


def exchange_menu(root: Path, alias: str, database: dict[str, Any]) -> str:
    heading("Обмен с 1С")
    field("Проект", f"@{alias}   ·   ветка {git_branch(root)}")
    field("Папка проекта", root)
    print()
    try:
        show_database(root, database, relative_xml=True)
        state = database_state(root, database["id"])
        if not state:
            hint = "Начните с проверки состояния (1), затем выполните сверку (2)."
        elif any(state.get(k) and state[k] != v for k, v in target(root, database).items()):
            hint = "Адрес или папка XML изменились. Проведите новую сверку (2)."
        else:
            hint = f"Сверка с {state['commit'][:12]}. Для изменений Git начните с плана (3)."
        print()
        ui_line(hint, style="1")
    except (AppError, OSError, UnicodeError) as error:
        print(f"Проверьте настройки базы (9) и локальное состояние. {error}", file=sys.stderr)

    section("Сверка и обмен")
    for key, command in MENU_KEYS.items():
        option(key, MENU_LABELS[command], command=command)
    section("Управление")
    actions((7, "Сменить базу"), (8, "Добавить базу"), (9, "Настроить базу"), (10, "Порядок работы"),
            (11, "Скрипты и выгрузки"), (12, "Сменить проект"), (13, "Поиск по всем базам"), (0, "Выход"))
    return prompt("Номер или команда").casefold()


def project_menu(parser: argparse.ArgumentParser, root: Path, skills: Path | None, active: str | None) -> bool:
    """Вернуть True для перехода к каталогу, False для завершения сеанса."""
    project = project_settings(root)
    alias = None
    after_operation = False
    while True:
        latest = project_settings(root)
        if latest != project:
            print("Файл проекта изменился. Проверьте выбор базы.")
            project, active = latest, None
            after_operation = False
        entries = project["databases"]
        if entries and alias is None:
            alias = remember_open(root)

        try:
            if not entries:
                heading("Подключение базы")
                field("Проект", root)
                section("Начните с тестовой копии для сверки с Git")
                option(1, "Добавить базу")
                option(2, "Порядок работы и проверка установки")
                option(3, "Скрипты и настройки")
                option(4, "Сменить проект")
                option(0, "Выход")
                choice = prompt("Выберите пункт")
                if choice == "0":
                    return False
                if choice == "2":
                    show_guide(skills)
                    continue
                if choice == "4":
                    return True
                if choice == "3":
                    tools_menu()
                    continue
                if choice != "1":
                    print("Выберите один из пунктов меню.")
                    continue
                active = edit_database(root, project)
                project = read_project(root)
                continue
            if active is None:
                active = entries[0]["id"] if len(entries) == 1 else pick_database(root, project)
                if not active:
                    return active == ""
            database = select_database(root, project, active)
            if after_operation:
                # Оставляем результат на экране и принимаем следующую команду без лишнего Enter.
                print()
                ui_line(f"@{alias}   /   база [{active}]", style="1;36")
                choice = prompt("Enter — меню   ·   0 — выход").casefold()
                after_operation = False
                if not choice:
                    continue
            else:
                choice = exchange_menu(root, alias, database)
            if choice in {"0", "выход", "exit"}:
                return False
            if choice == "11":
                tools_menu(root, database, project, skills)
            elif choice in {"12", "projects"}:
                return True
            elif choice in {"13", "search"}:
                selected = search_menu()
                if selected:
                    root, active = selected
                    alias = remember_open(root)
                    project = read_project(root)
                continue
            elif choice == "7":
                active = pick_database(root, project)
                if not active:
                    return active == ""
            elif choice in ("8", "9"):
                active = edit_database(root, project, active if choice == "9" else None)
                project = read_project(root)
            elif choice in {"10", "help", "?"}:
                show_guide(skills)
                after_operation = True
            else:
                command = MENU_SHORTCUTS.get(choice, choice)
                if command not in COMMANDS:
                    print("Введите номер действия или команду, например plan.")
                    continue
                after_operation = True
                menu_operation(root, database, project, parser, command, skills)
        except CancelSetup:
            print("Настройка отменена.")
        except (AppError, OSError, UnicodeError) as error:
            print(f"Ошибка: {error}", file=sys.stderr)
            print("Проверьте выбранную базу (7), её настройки (9) или порядок работы (10).")


# Подсказки общие для меню и командной строки.
COMMANDS = {"status": status_command, "init": init_command, "plan": plan_command,
            "compare": compare_command, "load": load_command, "dump": dump_command}
MENU_KEYS = {str(number): command for number, command in enumerate(COMMANDS, 1)}
MENU_SHORTCUTS = {**MENU_KEYS, "с": "compare", "c": "compare"}
MENU_LABELS = {
    "status": "Проверить состояние Git",
    "init": "Сверить базу и файлы с Git",
    "plan": "Посмотреть план изменений",
    "compare": "Сравнить Git и 1С, выбрать файлы",
    "load": "Git → Конфигуратор",
    "dump": "Конфигуратор → файлы проекта",
}
TITLES = {
    "menu": "Выбрать проект и базу, открыть меню обмена и общие скрипты.",
    "bases": "Показать базы проекта и их адреса без подключения к 1С.",
    "status": "Проверить ветку, последний обмен и локальные правки в Git.",
    "init": "Сверить 1С, файлы и последний коммит. При совпадении запомнить коммит.",
    "plan": "Посмотреть изменения Git для загрузки в 1С без обращения к базе.",
    "compare": "Сравнить Git и 1С с последней сверкой. Перенести выбранные правки в файлы проекта.",
    "load": "Git → Конфигуратор. Сверить базу и показать план загрузки.",
    "dump": "Конфигуратор → файлы проекта. Показать изменения и удаления.",
}
GUIDE = """Первый запуск
  Для нового проекта нажмите Н в каталоге. Введите + для ручного ввода базы.
  Для готового Git-проекта выберите его папку. Проверьте адрес и папку XML.
  status показывает состояние Git. init сверяет три версии и сохраняет точку
  отсчёта для выбранной базы только при совпадении.
  При первой сверке (2) можно загрузить всю конфигурацию из Git в тестовую базу.
  Обновите конфигурацию БД вручную после успешной загрузки (F7).

Если правили исходники в Git
  Сделайте коммит → plan → load. Проверьте файлы, удаления и адрес базы.
  Запись меняет основную конфигурацию в Конфигураторе. Обновление БД отдельно.

Если правили в Конфигураторе
  dump покажет, какие файлы будут созданы, заменены или удалены. После записи
  проверьте git diff и git status, сделайте коммит и снова выполните init.

Если меняли и Git, и Конфигуратор
  Сохраните правки Git в коммите. Введите 4 (compare), посмотрите разницу
  и выберите файлы из 1С. Проверьте результат в GitHub Desktop. Выполните
  init, когда база, файлы и коммит совпадут.
  У каждой базы свой исходный коммит. Для смены базы выберите её заново."""
DETAILS = {
    "menu": "Н — создать проект из базы 1С, Б — поиск баз. 11 — запуск скрипта, 12 — смена проекта.",
    "bases": "Выберите id из списка для status или откройте menu, чтобы добавить базу.",
    "status": "Работает без запуска 1С. При первом запуске перейдите к init. Если есть изменения в Git, откройте plan.",
    "init": "В меню при первом расхождении можно загрузить конфигурацию Git в тестовую базу. "
            "После совпадения выполните status и plan.",
    "plan": "Сравнивает сохранённый коммит с HEAD. Если правили также в 1С, выполните compare.",
    "load": "Сначала выполните plan. Без --apply команда читает базу и показывает состав загрузки. "
            "С --apply меняет основную конфигурацию и сверяет результат. Обновление БД выполняется отдельно.",
    "dump": "При изменениях в Git открывает сравнение. Полный перенос с --apply доступен, когда в Git "
            "нет ожидающих загрузки правок конфигурации. Для выбора файлов используйте compare.",
    "compare": "По умолчанию просмотр. Для записи выберите файлы относительно configSrc и укажите --apply. "
               "Меняются только рабочие файлы. Проверьте результат в GitHub Desktop перед коммитом.",
}
EXAMPLES = {
    "menu": "menu --project '@myBase'",
    "bases": "bases --json",
    "status": 'status demo --project "@myBase" --json',
    "init": 'init demo --dump-dir "Снимок XML"',
    "plan": "plan demo --json",
    "load": "load demo",
    "dump": "dump demo",
    "compare": "compare demo --diff",
}


class RussianParser(argparse.ArgumentParser):
    def __init__(self, **options):
        super().__init__(**options, add_help=False, allow_abbrev=False,
                         formatter_class=argparse.RawDescriptionHelpFormatter)
        self.add_argument("-h", "--help", action="help", help="показать эту справку")
        self._positionals.title = "Аргументы"
        self._optionals.title = "Параметры"

    def format_help(self) -> str:
        return super().format_help().replace("usage: ", "Запуск: ", 1)

    def error(self, message: str) -> None:
        message = message.replace("unrecognized arguments:", "неизвестные параметры:")
        message = message.replace("invalid choice:", "неизвестная команда или значение:")
        message = message.replace("choose from", "варианты").replace("expected one argument", "укажите значение")
        message = message.replace("invalid int value:", "ожидается целое число:")
        self.exit(2, f"Ошибка: {message}\nСправка: {self.prog} --help\n")


def examples(command: str) -> str:
    sample = EXAMPLES[command]
    return (f"Примеры из папки 1c-sync (замените путь и имя базы своими)\n"
            f"  macOS и Linux: ./1c-sync {sample}\n"
            f"  Windows:       .\\1c-sync.cmd {sample}")


def add_hub_commands(subparsers: Any, project_help: str) -> None:
    def section(name: str, summary: str, sample: str) -> argparse.ArgumentParser:
        sub = subparsers.add_parser(name, help=summary, description=summary,
                                    epilog=f"Пример: ./1c-sync {sample}\nWindows: .\\1c-sync.cmd {sample}")
        sub.add_argument("--json", action="store_true", help="получить JSON")
        return sub

    def action(parent: argparse.ArgumentParser, name: str, title: str) -> argparse.ArgumentParser:
        child = parent.add_parser(name, description=title, help=title)
        child.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="получить JSON")
        return child

    projects = section("projects", "Каталог проектов и восстановление путей.", 'projects add demo "../Учёт"')
    actions = projects.add_subparsers(dest="action", title="Действия", metavar="ДЕЙСТВИЕ")
    action(actions, "list", "Показать подключённые проекты, сначала недавние.")
    for verb, prompt in (("add", "Подключить Git-проект."), ("scan", "Найти проекты в папке без сохранения."),
                         ("relink", "Исправить путь после переноса."), ("remove", "Забыть только ссылку на проект.")):
        sub = action(actions, verb, prompt)
        if verb != "scan":
            sub.add_argument("alias", metavar="ИМЯ", help="короткое имя, например myBase")
        if verb != "remove":
            sub.add_argument("path", metavar="ПУТЬ", help="папка проекта или общая папка для поиска")

    search = section("search", "Найти базу во всех сохранённых проектах.", 'search "учёт"')
    search.add_argument("query", nargs="?", default="", metavar="ТЕКСТ", help="часть имени, псевдонима, пути или адреса")
    tools = section("tools", "Управлять списком общих скриптов.", 'tools add report "Мои скрипты/Сводка.py"')
    actions = tools.add_subparsers(dest="action", title="Действия", metavar="ДЕЙСТВИЕ")
    action(actions, "list", "Показать общий список скриптов.")
    add = action(actions, "add", "Подключить доверенный Python-скрипт по пути.")
    add.add_argument("alias", metavar="ИМЯ")
    add.add_argument("path", metavar="ФАЙЛ")
    add.add_argument("--name", metavar="НАЗВАНИЕ", help="подпись в меню")
    remove = action(actions, "remove", "Убрать скрипт из списка, сохранив файл.")
    remove.add_argument("alias", metavar="ИМЯ")
    settings = section("settings", "Показать или сохранить общие пути.", 'settings --skills-dir "Навыки 1С"')
    settings.add_argument("--skills-dir", metavar="ПАПКА", help="общая папка cc-1c-skills, - для сброса")
    settings.add_argument("--v8path", metavar="ПУТЬ", help="общий путь к платформе, - для сброса")
    run = section("run", "Открыть задачу для явно заданной базы.", "run cf demo --project '@myBase'")
    run.add_argument("tool", metavar="СКРИПТ", help="имя из tools, например xml, cf или dt")
    run.add_argument("database", metavar="БАЗА", help="обязательный id, имя или псевдоним базы")
    run.add_argument("--project", default=argparse.SUPPRESS, metavar="ПУТЬ", help=project_help)
    run.add_argument("--skills-dir", type=Path, metavar="ПАПКА", help="папка с навыками cc-1c-skills")
    run.add_argument("--execute", action="store_true", help="выполнить сразу, по умолчанию просмотр")


def hub_command(args: argparse.Namespace) -> int:
    if args.command == "projects":
        return projects_command(args)
    if args.command == "search":
        result = database_search(args.query)
        if args.json:
            print_json(result)
        else:
            print_matches(result)
    elif args.command == "tools":
        if args.action == "add":
            change_tool(args.alias, args.path, args.name)
        elif args.action == "remove":
            change_tool(args.alias, None)
        data = local_catalog().read()
        if args.json:
            print_json({"tools": tool_entries(data)})
        else:
            print_tools(data)
    elif args.command == "settings":
        options = configure_tools(args.skills_dir, args.v8path)
        if args.json:
            print_json(options)
        else:
            print(f"Локальный каталог: {options['catalog']}")
            print(f"Скрипты 1С: {options['skillsDir'] or 'автоматический поиск'}")
            print(f"Платформа: {options['v8path'] or 'автоматический поиск'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = RussianParser(prog="1c-sync", description="Синхронизация Git и основной конфигурации 1С.\n"
                           "Запустите без команды, чтобы открыть меню.",
                           epilog=GUIDE + "\n\n" + examples("menu") +
                           "\n  Все проекты: 1c-sync projects     Все базы: 1c-sync search"
                           "\n  Скрипты: 1c-sync tools     Общие пути: 1c-sync settings"
                           "\n  Подробности по команде: 1c-sync load --help")
    project_help = "папка Git-проекта с XML или @имя из каталога, например @myBase"
    parser.add_argument("--project", metavar="ПУТЬ", help=project_help)
    subparsers = parser.add_subparsers(dest="command", title="Команды", metavar="КОМАНДА")
    add_hub_commands(subparsers, project_help)
    for command, summary in TITLES.items():
        sub = subparsers.add_parser(command, help=summary, description=f"{summary}\n{DETAILS[command]}",
                                    epilog=examples(command))
        sub.add_argument("--project", metavar="ПУТЬ", default=argparse.SUPPRESS, help=project_help)
        if command not in {"menu", "bases"}:
            sub.add_argument("database", nargs="?", metavar="БАЗА",
                             help="id, псевдоним или имя в кавычках. Без аргумента — ветка, затем default")
        if command != "menu":
            sub.add_argument("--json", action="store_true", help="вывести результат в JSON для автоматизации")
        if command not in {"status", "bases"}:
            sub.add_argument("--skills-dir", type=Path, metavar="ПУТЬ", help="папка с навыками cc-1c-skills")
        if command in {"menu", "bases"}:
            continue
        if command != "init":
            sub.add_argument("--rename-threshold", type=int, choices=range(1, 101), metavar="1..100", default=50,
                             help="минимальный процент сходства для переименования (по умолчанию 50)")
        if command == "init":
            mode = sub.add_mutually_exclusive_group()
            mode.add_argument("--full", action="store_true", help="пересоздать локальный снимок XML полностью")
            mode.add_argument("--dump-dir", type=Path, metavar="ПУТЬ",
                             help="сверить готовую XML-выгрузку без подключения к 1С")
        if command in {"plan", "load"}:
            sub.add_argument("--format", choices=("Hierarchical", "Plain"), default="Hierarchical",
                             help="формат XML. Частичная загрузка поддерживает Hierarchical")
        if command == "plan":
            sub.add_argument("--list-file", type=Path, metavar="ФАЙЛ", help="создать новый список для db-load-xml -ListFile")
        if command == "compare":
            sub.add_argument("--diff", action="store_true", help="показать различия строк в текстовых файлах")
            sub.add_argument("--take", action="append", default=[], metavar="ФАЙЛ",
                             help="взять версию 1С целиком, включая удаление. Повторите для каждого файла")
            sub.add_argument("--merge", action="append", default=[], metavar="ФАЙЛ",
                             help="объединить независимые правки текста из Git и 1С. Можно повторять")
        if command in {"load", "dump", "compare"}:
            effect = "загрузить в Конфигуратор" if command == "load" else "перенести изменения в файлы проекта"
            sub.add_argument("--apply", action="store_true", help=f"{effect} сразу, без вопроса. По умолчанию просмотр")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command in (None, "menu"):
            return interactive_menu(parser, args.project, getattr(args, "skills_dir", None))
        if args.command in {"projects", "search", "tools", "settings"}:
            local_catalog()
            return hub_command(args)
        root = project_argument(args.project) if args.project else project_root()
        if args.command == "run":
            local_catalog()
            project = read_project(root)
            if not args.database.strip():
                raise SyncError("Для запуска скрипта укажите базу явно.")
            database = select_database(root, project, args.database)
            item = catalog.lookup(tool_entries(local_catalog().read()), args.tool)
            return launch_tool(root, database, project, item, args.skills_dir,
                               execute=args.execute, as_json=args.json)
        if args.command == "bases":
            return list_bases(root, read_project(root), args.json)
        args.project_snapshot = read_project(root)
        database = select_database(root, args.project_snapshot, args.database)
        accesses_snapshot = args.command in {"init", "load", "dump", "compare"}
        with sync_operation(root) if accesses_snapshot else nullcontext():
            if accesses_snapshot and resolve_database(root, args.database) != database:
                raise SyncError("Настройки изменились. Проверьте выбор базы и повторите команду.")
            if not args.json and args.command != "status":
                show_database(root, database)
            return COMMANDS[args.command](root, database, args)
    except EOFError:
        print("\nВвод завершён. Выход из меню.")
        return 0
    except KeyboardInterrupt:
        print("\nОперация прервана. Перед повтором проверьте файлы и состояние Конфигуратора.", file=sys.stderr)
        return 130
    except (AppError, OSError, UnicodeError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2
    finally:
        session_passwords.clear()


if __name__ == "__main__":
    # В Windows для перенаправленных потоков Python по умолчанию использует системную кодировку.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
