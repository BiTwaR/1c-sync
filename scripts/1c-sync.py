#!/usr/bin/env python3
"""Синхронизация Git с основной конфигурацией 1С без обновления конфигурации БД."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack, nullcontext, redirect_stdout
from datetime import datetime
import errno
from fnmatch import fnmatchcase
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable, Iterable
from unicodedata import normalize
from xml.etree import ElementTree as ET


SERVICE_FILE = "ConfigDumpInfo.xml"
IGNORED_FILES = {SERVICE_FILE, ".DS_Store"}
CONFIGURATION = "Configuration.xml"
SUPPORT_FILE = "ParentConfigurations.bin"
STATE_VERSION = 1
TOOL_VERSION = "1c-sync/1.1"


class SyncError(RuntimeError):
    """Ошибка, которую можно показать пользователю без traceback."""


def project_root() -> Path:
    for start in (Path.cwd(), Path(__file__).resolve().parent):
        for directory in (start, *start.parents):
            if (directory / ".v8-project.json").is_file():
                return directory
    raise SyncError("Не найден .v8-project.json в каталоге запуска или рядом со скриптом.")


def read_project(root: Path) -> dict[str, Any]:
    project_file = root / ".v8-project.json"
    try:
        project = json.loads(project_file.read_text(encoding="utf-8-sig"))
        if not isinstance(project, dict) or not isinstance(project.get("databases"), list):
            raise SyncError(f"Некорректный список databases в {project_file}")
        for database in project["databases"]:
            if not isinstance(database, dict) or not isinstance(database.get("id"), str) or not database["id"]:
                raise SyncError(f"У каждой базы в {project_file} должен быть строковый id.")
            for field in ("aliases", "branches"):
                values = database.get(field, [])
                if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                    raise SyncError(f"{database['id']}.{field}: ожидается список строк в {project_file}")
        return project
    except FileNotFoundError as error:
        raise SyncError(f"Не найден файл проекта: {project_file}") from error
    except json.JSONDecodeError as error:
        raise SyncError(f"Некорректный JSON в {project_file}: {error}") from error


def resolve_database(root: Path, database_id: str | None) -> dict[str, Any]:
    project = read_project(root)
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
            raise SyncError("Укажите id базы или настройте branches/default в .v8-project.json.")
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
        database["v8path"] = database.get("v8path") or project.get("v8path")
        return database

    available = [str(database.get("id", "")) for database in databases]
    suffix = f" Доступные базы: {', '.join(available)}." if available else ""
    raise SyncError(f"База {database_id!r} не найдена в .v8-project.json.{suffix}")


def configured_path(root: Path, value: str) -> Path:
    return (root / Path(value).expanduser()).resolve()


def config_source(root: Path, database: dict[str, Any]) -> Path:
    source = database.get("configSrc")
    if not source:
        raise SyncError(f"Для базы {database.get('id', '?')} не задан configSrc")
    path = configured_path(root, source)
    if root not in path.parents:
        raise SyncError("configSrc должен быть подкаталогом проекта.")
    return path


def run_git(root: Path, arguments: list[str]) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    stdout = result.stdout.decode("utf-8", errors="surrogateescape")
    stderr = result.stderr.decode("utf-8", errors="replace").strip()
    if result.returncode != 0:
        detail = f": {stderr}" if stderr else ""
        raise SyncError(f"Команда git завершилась с ошибкой{detail}")
    return stdout


def git_branch(root: Path) -> str:
    return run_git(root, ["branch", "--show-current"]).strip() or "(detached HEAD)"


def git_head(root: Path) -> str:
    return run_git(root, ["rev-parse", "--verify", "HEAD^{commit}"]).strip()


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
        candidates.append(Path(skills_root) / relative)
    for directory in (".config/opencode/skills", ".claude/skills", ".agents/skills"):
        candidates.append(Path.home() / directory / relative)
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    searched = ", ".join(str(candidate) for candidate in candidates)
    raise SyncError(f"Не найден скрипт навыка {name}. Проверены пути: {searched}")


def connection_arguments(database: dict[str, Any], root: Path) -> list[str]:
    arguments: list[str] = []
    if database.get("v8path"):
        arguments.extend(["-V8Path", str(configured_path(root, database["v8path"]))])
    kind = database.get("type", "file" if database.get("path") else "server").casefold()
    if kind == "file":
        if not database.get("path"):
            raise SyncError(f"Для файловой базы {database.get('id', '?')} не задан path")
        path = configured_path(root, database["path"])
        if not (path / "1Cv8.1CD").is_file():
            raise SyncError(f"Не найдена файловая база: {path / '1Cv8.1CD'}")
        arguments.extend(["-InfoBasePath", str(path)])
    elif kind == "server":
        for key, option in (("server", "-InfoBaseServer"), ("ref", "-InfoBaseRef")):
            if not database.get(key):
                raise SyncError(f"Для серверной базы не задан параметр {key}")
            arguments.extend([option, str(database[key])])
    else:
        raise SyncError(f"Неизвестный тип базы: {kind}")
    if database.get("user"):
        arguments.extend(["-UserName", str(database["user"])])
    if database.get("password") is not None:
        arguments.extend(["-Password", str(database["password"])])
    return arguments


def run_database_skill(root: Path, database: dict[str, Any], skills_dir: Path | None,
                       name: str, arguments: list[str]) -> None:
    command = [sys.executable, str(skill_script(name, skills_dir))]
    command.extend(connection_arguments(database, root))
    result = subprocess.run(command + arguments, cwd=root, stdout=sys.stderr, check=False)
    if result.returncode != 0:
        raise SyncError(f"{name} завершился с кодом {result.returncode}")


def dump_database(root: Path, database: dict[str, Any], output: Path, skills_dir: Path | None) -> None:
    run_database_skill(root, database, skills_dir, "db-dump-xml", ["-ConfigDir", str(output), "-Mode", "Full"])


def checked_dump(root: Path, database: dict[str, Any], skills_dir: Path | None) -> dict[str, bytes]:
    with tempfile.TemporaryDirectory(prefix="1c-sync-dump-") as temporary:
        directory = Path(temporary)
        dump_database(root, database, directory, skills_dir)
        files = tree_files(directory)
    try:
        cover = ET.fromstring(files.get(CONFIGURATION, b""))
    except ET.ParseError as error:
        raise SyncError(f"Выгрузка не содержит корректного {CONFIGURATION}: {error}") from error
    if cover.find("{*}Configuration") is None:
        raise SyncError(f"В выгруженном {CONFIGURATION} отсутствует элемент Configuration.")
    return files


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
    if database.get("path"):
        infobase = str(configured_path(root, database["path"]))
    else:
        infobase = f"{database.get('server', '')}/{database.get('ref', '')}"
    return {"configSrc": source, "infobase": infobase}


def save_sync_point(root: Path, database_id: str, head: str, branch: str, location: dict[str, str]) -> None:
    save_database_state(root, database_id, {
        "commit": head, "branch": branch, **location,
        "syncedAt": datetime.now().astimezone().isoformat(timespec="seconds"), "tool": TOOL_VERSION,
    })


def init_command(root: Path, database: dict[str, Any], args: argparse.Namespace) -> int:
    head = git_head(root)
    db_id = database["id"]
    location = target(root, database)
    source = location["configSrc"]
    read_state(root)
    snapshot = committed_config(root, head, source)
    if not (root / source).is_dir():
        raise SyncError(f"Не найден рабочий каталог {source}.")
    if args.dump_dir:
        dump = tree_files(args.dump_dir.expanduser())
    else:
        dump = checked_dump(root, database, args.skills_dir)
    differences = {
        "HEAD": compare_trees(snapshot, dump),
        source: compare_trees(tree_files(root / source), dump),
    }
    branch = git_branch(root)
    if git_head(root) != head:
        raise SyncError("HEAD изменился во время проверки. Повторите init.")
    matched = not any(any(diff.values()) for diff in differences.values())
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
                print_tree_difference(diff)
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
    print(f"База: {result['database']}\nВетка: {result['branch']}")
    print(f"HEAD: {result['head']} {result['head_subject']}")
    print(f"Последний синхронизированный коммит: {result['base'] or 'нет состояния'}")
    pending = result["pending"]
    print(f"Ожидают загрузки: {pending if pending is not None else 'не определено'}")
    changes = result["working_tree_changes"]
    print(f"Незакоммиченные изменения: {'есть' if changes else 'нет'}")
    print(f"Незакоммиченные изменения в {result['configSrc']}: {'есть' if result['config_dirty'] else 'нет'}")
    for change in changes:
        print(f"  {change['status']} {' -> '.join(change['paths'])}")
    for warning in result["warnings"]:
        print(f"Внимание: {warning}")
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
                connect.append("/P" + quote(skill["resolve_secret"](database["password"])))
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


def apply_load(root: Path, plan: dict[str, Any], head: dict[str, bytes], database: dict[str, Any],
               args: argparse.Namespace, load_list: bytes | None) -> None:
    with tempfile.TemporaryDirectory(prefix="1c-sync-load-") as temporary:
        staging = Path(temporary) / "config"
        for name, data in head.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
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
    applied = False
    if args.apply:
        if plan["count"]:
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


def dump_command(root: Path, database: dict[str, Any], args: argparse.Namespace) -> int:
    plan = pending_plan(root, database, args.rename_threshold)
    if plan["count"]:
        raise SyncError(f"В HEAD есть незагруженные изменения конфигурации ({plan['count']}). Проверьте командой plan.")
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
        elif not args.apply:
            print("Предварительный просмотр. Для переноса файлов укажите --apply.")
    elif args.apply and any(differences.values()):
        print(f"Выгрузка базы {database['id']} → {source}", file=sys.stderr)
        print_tree_difference(differences, file=sys.stderr)
    applied = args.apply and any(differences.values())
    if applied:
        sys.stdout.flush()
        sys.stderr.flush()
        apply_dump(root / source, current, exported, differences)
    if args.json:
        print_json({"database": database["id"], "head": plan["head"], "configSrc": source,
                    "applied": applied, "preview": not args.apply, "differences": differences})
    elif applied:
        print(f"Проверьте и закоммитьте изменения, затем выполните init {database['id']}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Синхронизация Git и исходников конфигурации 1С")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "status", "plan", "load", "dump"):
        subparser = subparsers.add_parser(command, help=f"{command} для базы 1С")
        subparser.add_argument("database", nargs="?", help="id, имя или alias базы из .v8-project.json")
        subparser.add_argument("--json", action="store_true", help="вывести результат в JSON")
        if command != "status":
            subparser.add_argument("--skills-dir", type=Path, help="каталог установленных cc-1c-skills")
        if command != "init":
            subparser.add_argument("--rename-threshold", type=int, choices=range(1, 101), metavar="1..100", default=50)
        if command == "init":
            subparser.add_argument("--dump-dir", type=Path, help="проверить существующую выгрузку без подключения к 1С")
        if command in {"plan", "load"}:
            subparser.add_argument("--format", choices=("Hierarchical", "Plain"), default="Hierarchical")
        if command == "plan":
            subparser.add_argument("--list-file", type=Path, help="создать файл для db-load-xml -ListFile")
        if command in {"load", "dump"}:
            subparser.add_argument("--apply", action="store_true", help="выполнить операцию; по умолчанию предварительный просмотр")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        root = project_root()
        database = resolve_database(root, args.database)
        commands = {"init": init_command, "status": status_command, "plan": plan_command,
                    "load": load_command, "dump": dump_command}
        operation = sync_operation(root) if args.command == "init" or getattr(args, "apply", False) else nullcontext()
        with operation:
            return commands[args.command](root, database, args)
    except (SyncError, OSError, UnicodeError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
