import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from contextlib import redirect_stderr, redirect_stdout
from xml.etree import ElementTree as ET
from unittest.mock import patch


SCRIPT = next(path for directory in Path(__file__).resolve().parents
              for path in (directory / "1c-sync.py", directory / "scripts" / "1c-sync.py") if path.is_file())
sys.path.insert(0, str(SCRIPT.parent))
sync = runpy.run_path(str(SCRIPT))


class ChangePlanTests(unittest.TestCase):
    def test_classifies_changes_and_ignores_service_and_external_files(self):
        records = [
            {"status": "A", "path": "src/cf/Catalogs/New.xml"},
            {"status": "M", "path": "src/cf/Configuration.xml"},
            {"status": "D", "path": "src/cf/Old.xml"},
            {"status": "R", "old_path": "src/cf/OldName.xml", "path": "src/cf/NewName.xml"},
            {"status": "M", "path": "src/cf/ConfigDumpInfo.xml"},
            {"status": "M", "path": "README.md"},
        ]

        plan = sync["build_change_plan"](records, "src/cf")

        self.assertEqual(plan["added"], ["Catalogs/New.xml"])
        self.assertEqual(plan["modified"], ["Configuration.xml"])
        self.assertEqual(plan["deleted"], ["Old.xml"])
        self.assertEqual(plan["renamed"], [{"from": "OldName.xml", "to": "NewName.xml"}])
        self.assertTrue(plan["configuration_changed"])
        self.assertEqual(plan["load_files"], ["Catalogs/New.xml", "Configuration.xml", "NewName.xml"])
        self.assertEqual(plan["removals"], ["Old.xml", "OldName.xml"])
        self.assertEqual(plan["outside"], [{"status": "M", "path": "README.md"}])

    def test_rename_across_config_boundary_becomes_add_or_delete(self):
        records = [
            {"status": "R", "old_path": "src/cf/Removed.xml", "path": "docs/Removed.xml"},
            {"status": "R", "old_path": "docs/Added.xml", "path": "src/cf/Added.xml"},
        ]

        plan = sync["build_change_plan"](records, "src/cf")

        self.assertEqual(plan["added"], ["Added.xml"])
        self.assertEqual(plan["deleted"], ["Removed.xml"])
        self.assertEqual(plan["renamed"], [])

    def test_parser_handles_git_zero_terminated_rename_records(self):
        output = "R100\0src/cf/old.xml\0src/cf/new.xml\0M\0src/cf/other.xml\0"

        records = sync["parse_name_status"](output)

        self.assertEqual(records, [
            {"status": "R", "old_path": "src/cf/old.xml", "path": "src/cf/new.xml"},
            {"status": "M", "path": "src/cf/other.xml"},
        ])

    def test_classifies_copy_type_change_and_renames_of_service_files(self):
        records = [
            {"status": "C", "old_path": "src/cf/Old.xml", "path": "src/cf/New.xml"},
            {"status": "T", "path": "src/cf/Type.xml"},
            {"status": "R", "old_path": "src/cf/ConfigDumpInfo.xml", "path": "src/cf/Normal.xml"},
            {"status": "M", "path": "src/cf/Ext/ParentConfigurations.bin"},
        ]
        plan = sync["build_change_plan"](records, "src/cf")
        self.assertEqual(plan["added"], ["New.xml", "Normal.xml"])
        self.assertEqual(plan["type_changed"], ["Type.xml"])
        self.assertEqual(plan["support_changes"], ["Ext/ParentConfigurations.bin"])
        self.assertEqual(plan["load_files"], ["New.xml", "Normal.xml"])

    def test_configuration_summary(self):
        before = b"<MD><Configuration><Properties><Name>Old</Name></Properties><ChildObjects>"
        after = before.replace(b"Old", b"New")
        close = b"</ChildObjects></Configuration></MD>"
        summary = sync["configuration_summary"](before + b"<Catalog>A</Catalog>" + close,
                                                after + b"<Document>B</Document>" + close)
        self.assertEqual(summary, {"properties": ["Name"], "added_objects": ["Document.B"],
                                   "removed_objects": ["Catalog.A"]})


class StandardAttributeTests(unittest.TestCase):
    def setUp(self):
        self.name = "Catalogs/Test.xml"
        self.make_object("Catalog", {})

    def make_object(self, kind, options, read_xml=None):
        self.catalog = ET.Element(sync["MD"] + "MetaDataObject", version="2.20")
        props = ET.SubElement(ET.SubElement(self.catalog, sync["MD"] + kind), sync["MD"] + "Properties")
        ET.SubElement(props, sync["MD"] + "Name").text = "Test"
        for key, value in options.items():
            ET.SubElement(props, sync["MD"] + key).text = value
        self.attributes = ET.SubElement(props, sync["MD"] + "StandardAttributes")
        for key in sync["standard_names"](kind, props, read_xml):
            item = ET.SubElement(self.attributes, sync["XR"] + "StandardAttribute", name=key)
            for prop, value in sync["attribute_defaults"](kind, key).items():
                element = ET.SubElement(item, sync["XR"] + prop)
                if key.startswith("ExtDimension") and key[-1].isdigit() and "Type" not in key and prop == "LinkByType":
                    ET.SubElement(element, sync["XR"] + "DataPath").text = "AccountingRegister.Test.StandardAttribute.Account"
                    ET.SubElement(element, sync["XR"] + "LinkItem").text = key.removeprefix("ExtDimension")
                elif isinstance(value, dict):
                    element.attrib.update(value)
                else:
                    element.text = value
        ET.register_namespace("", sync["MD"][1:-1])
        ET.register_namespace("xr", sync["XR"][1:-1])
        self.full = self.xml()
        # Как в выгрузке, объявления пространств имён есть в обеих версиях.
        begin = self.full.rindex(b"\n", 0, self.full.index(b"<StandardAttributes>"))
        end = self.full.index(b"</StandardAttributes>") + len(b"</StandardAttributes>")
        self.implicit = self.full[:begin] + self.full[end:]

    def xml(self):
        ET.indent(self.catalog)
        return ET.tostring(self.catalog, encoding="utf-8")

    def test_defaults_are_for_database_exports_only(self):
        expected, actual = {self.name: self.implicit}, {self.name: self.full}
        self.assertFalse(any(sync["compare_trees"](expected, actual).values()))
        self.assertEqual(sync["compare_trees"](expected, actual, platform_defaults=False)["modified"], [self.name])

    def test_only_complete_catalog_defaults_match_an_omitted_block(self):
        self.assertTrue(sync["same_export"](self.name, self.implicit, self.full))
        self.assertTrue(sync["same_export"](self.name, self.full, self.implicit))
        self.assertFalse(sync["same_export"]("Documents/Test.xml", self.implicit, self.full))
        self.assertFalse(sync["same_export"](self.name, self.implicit, self.full.replace(b">Test<", b">Other<")))
        self.assertFalse(sync["same_export"](self.name, self.implicit, self.full.replace(b"2.20", b"2.21")))
        self.attributes.remove(self.attributes[0])
        self.assertFalse(sync["same_export"](self.name, self.implicit, self.xml()))

    def test_document_and_register_profiles_use_object_properties(self):
        cases = [
            ("Document", {}, "Posted Ref DeletionMark Date Number", "Date"),
            ("InformationRegister", {}, "Active LineNumber Recorder Period", "Period"),
            ("AccumulationRegister", {"RegisterType": "Balance"}, "RecordType Active LineNumber Recorder Period", "Period"),
            ("AccumulationRegister", {"RegisterType": "Turnovers"}, "Active LineNumber Recorder Period", "Period"),
            ("AccountingRegister", {"Correspondence": "true", "PeriodAdjustmentLength": "2"},
             "PeriodAdjustment Account Active LineNumber Recorder Period", "Period"),
            ("AccountingRegister", {"Correspondence": "false", "PeriodAdjustmentLength": "0"},
             "Account RecordType Active LineNumber Recorder Period", "Period"),
            ("CalculationRegister", {},
             "RegistrationPeriod ReversingEntry Active EndOfBasePeriod BegOfBasePeriod EndOfActionPeriod "
             "BegOfActionPeriod ActionPeriod CalculationType LineNumber Recorder",
             "RegistrationPeriod EndOfActionPeriod BegOfActionPeriod CalculationType"),
        ]
        for kind, properties, names, required in cases:
            with self.subTest(kind=kind, properties=properties):
                self.make_object(kind, properties)
                self.assertEqual([item.get("name") for item in self.attributes], names.split())
                actual = [a.get("name") for a in self.attributes if a.findtext("{*}FillChecking") == "ShowError"]
                self.assertEqual(actual, required.split())
                path = kind + "s/Test.xml"
                self.assertTrue(sync["same_export"](path, self.implicit, self.full))
                self.assertFalse(sync["same_export"](path, self.implicit, self.full.replace(b">ShowError<", b">DontCheck<")))
                self.assertFalse(sync["same_export"](path, self.implicit, self.full.replace(b'StandardAttribute name="',
                                                                                         b'StandardAttribute name="New', 1)))

    def test_accounting_register_links_depend_on_chart_and_register_name(self):
        chart = (b"<MD><ChartOfAccounts><Properties><Name>Chart</Name>"
                 b"<MaxExtDimensionCount>2</MaxExtDimensionCount></Properties></ChartOfAccounts></MD>")
        owner = "ChartsOfAccounts/Chart.xml"
        path = "AccountingRegisters/Test.xml"
        self.make_object("AccountingRegister", {"ChartOfAccounts": "ChartOfAccounts.Chart"},
                         read_xml={owner: chart}.get)
        self.assertEqual([a.get("name") for a in self.attributes][-4:],
                         ["ExtDimension1", "ExtDimensionType1", "ExtDimension2", "ExtDimensionType2"])
        left, right = {owner: chart, path: self.implicit}, {owner: chart, path: self.full}
        self.assertFalse(any(sync["compare_trees"](left, right).values()))
        self.assertFalse(sync["same_export"](path, self.implicit, self.full))
        self.assertIn(b"AccountingRegister.Test.StandardAttribute.Account", self.full)
        for old, new in ((b"AccountingRegister.Test.", b"AccountingRegister.Other."),
                         (b"<xr:LinkItem>2", b"<xr:LinkItem>1")):
            with self.subTest(key=old):
                changed = dict(right)
                changed[path] = self.full.replace(old, new)
                self.assertEqual(sync["compare_trees"](left, changed)["modified"], [path])
        self.attributes.remove(self.attributes[-1])
        warnings = []
        sync["check_standard_attributes"](self.catalog[0], path, warnings, left.get)
        self.assertIn("ExtDimensionType2", warnings[0])

    def test_all_known_owners_and_exchange_plan_warning(self):
        self.assertEqual(set(sync["STANDARD_NAMES"]) - {"TabularSection"},
                         set(sync["STANDARD_DIRS"].values()) - {"Report", "DataProcessor"})
        for directory, kind in sync["STANDARD_DIRS"].items():
            if kind in {"Report", "DataProcessor"}:
                continue
            with self.subTest(directory=directory):
                self.make_object(kind, {})
                path = directory + "/Test.xml"
                self.assertTrue(sync["same_export"](path, self.implicit, self.full))
                warnings = []
                sync["check_standard_attributes"](self.catalog[0], path, warnings)
                self.assertEqual(warnings, [])
        self.make_object("ExchangePlan", {})
        self.attributes.remove(self.attributes[0])
        warnings = []
        sync["check_standard_attributes"](self.catalog[0], "ExchangePlans/Test.xml", warnings)
        self.assertIn("ExchangeDate", warnings[0])
        self.assertFalse(sync["same_export"]("ExchangePlans/Test.xml", self.implicit, self.xml()))

    def test_tabular_sections_keep_owner_and_explicit_attributes(self):
        self.make_object("Document", {})
        children = ET.SubElement(self.catalog[0], sync["MD"] + "ChildObjects")
        for name in ("First", "Second"):
            section = ET.SubElement(children, sync["MD"] + "TabularSection")
            options = ET.SubElement(section, sync["MD"] + "Properties")
            ET.SubElement(options, sync["MD"] + "Name").text = name
            attrs = ET.SubElement(options, sync["MD"] + "StandardAttributes")
            item = ET.fromstring(ET.tostring(self.attributes[0]))
            item.set("name", "LineNumber")
            attrs.append(item)
        full = self.xml()
        prefix, section = full.rsplit(b"<StandardAttributes>", 1)
        missing = prefix.rstrip() + section.split(b"</StandardAttributes>", 1)[1]
        path = "Documents/Test.xml"
        self.assertTrue(sync["same_export"](path, missing, full))
        self.assertTrue(sync["same_export"](path, full, missing))
        self.assertFalse(sync["same_export"](path, missing, full.replace(b">ShowError<", b">DontCheck<")))
        self.assertFalse(sync["same_export"](path, missing, full.replace(b'name="LineNumber"', b'name="Other"')))
        self.assertFalse(sync["same_export"](path, missing, full.replace(b">Second<", b">Changed<")))
        both_implicit = missing.replace(self.full.partition(b"<Properties>")[2].partition(b"</Properties>")[0],
                                        self.implicit.partition(b"<Properties>")[2].partition(b"</Properties>")[0])
        self.assertTrue(sync["same_export"](path, both_implicit, full))
        self.assertFalse(sync["same_export"](path, both_implicit, full.replace(b">ShowError<", b">DontCheck<")))

    def test_non_default_standard_property_stays_visible(self):
        for old, new in ((b">ShowError<", b">DontCheck<"), (b'name="Owner"', b'name="Another"'),
                         (b'nil="true"', b'nil="false"'),
                         (b"<xr:ToolTip", b"<xr:Unexpected")):
            self.assertIn(old, self.full)
            with self.subTest(old=old):
                changed = self.full.replace(old, new, 1)
                for other in (self.implicit, self.full):
                    diff = sync["compare_trees"]({self.name: other}, {self.name: changed})
                    self.assertEqual(diff["modified"], [self.name])


class GitRepositoryTestCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        profile = TemporaryDirectory(prefix="1c-sync-home-")
        self.addCleanup(profile.cleanup)
        self.profile = Path(profile.name).resolve()
        environment = patch.dict(os.environ, ONEC_SYNC_HOME=str(self.profile))
        environment.start()
        self.addCleanup(environment.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Sync Test")
        self.git("config", "user.email", "sync@example.test")
        self.git("config", "core.autocrlf", "false")
        self.write(".gitignore", b"/.sync/\n/.v8-project.json\n/dump/\n")
        self.project = {
            "databases": [{"id": "test", "aliases": ["test-alias"], "path": "base", "configSrc": "src/cf"},
                          {"id": "other", "branches": ["feature/*"], "path": "base2", "configSrc": "src/cf"}],
            "default": "test", "v8path": "platform",
        }
        self.write(".v8-project.json", json.dumps(self.project).encode())
        self.write("src/cf/Configuration.xml", b"<MD><Configuration/></MD>\n")
        self.write("src/cf/ConfigDumpInfo.xml", b"initial")
        self.write("src/cf/Catalogs/Old.xml", b"Old content\n")
        self.write("src/cf/binary.bin", b"\0\r\n")
        self.first = self.commit("initial")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, stderr=subprocess.PIPE).decode().strip()

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def cli(self, *args, code=0, cwd=None, script=SCRIPT, answers=()):
        result = subprocess.run([sys.executable, "-B", str(script), *args], cwd=cwd or self.root,
                                input="".join(answer + "\n" for answer in answers), capture_output=True,
                                encoding="utf-8", timeout=45)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def dump(self):
        path = self.root / "dump"
        shutil.copytree(self.root / "src/cf", path)
        return str(path)

    def save_base(self, commit=None):
        sync["save_database_state"](self.root, "test", {"commit": commit or self.first, "branch": "main"})


class NewProjectTests(GitRepositoryTestCase):
    def setUp(self):
        super().setUp()
        # Не читать список запуска, настройки Git и пароли реального пользователя.
        space = TemporaryDirectory(prefix="1c-sync-onboard-")
        self.addCleanup(space.cleanup)
        self.space = Path(space.name).resolve()
        profile = self.space / "Дом"
        profile.mkdir()
        self.start = profile / ".1C/1CEStart"
        self.start.mkdir(parents=True)
        self.target = self.space / "ЗУП и кадры"
        self.file_base = self.space / "Копия ЗУП"
        self.file_base.mkdir()
        (self.file_base / "1Cv8.1CD").write_bytes(b"synthetic-database")
        env = patch.dict(os.environ, HOME=str(profile), USERPROFILE=str(profile), APPDATA=str(profile),
                         GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test",
                         GIT_AUTHOR_EMAIL="test@example.test", GIT_COMMITTER_NAME="Test",
                         GIT_COMMITTER_EMAIL="test@example.test")
        env.start()
        self.addCleanup(env.stop)
        self.skills = self.space / "Навыки 1С"
        self.skill = self.skills / "db-dump-xml/scripts/db-dump-xml.py"
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text(r'''
from pathlib import Path
import os, sys
args = sys.argv[1:]
def arg(key):
    return args[args.index(key)+1]
assert arg("-Mode") == "Full" and "-UpdateDB" not in args
assert not any("test-credential" in item for item in args)
if "-Password" in args:
    ref = arg("-Password")
    assert ref.startswith("secret://env/")
    assert os.environ[ref.split("/")[-1]] == "test-credential"
if "-InfoBasePath" in args:
    assert Path(arg("-InfoBasePath")).is_absolute()
else:
    assert arg("-InfoBaseServer") == "srv01:1541" and arg("-InfoBaseRef") == "ZUP_Test"
    assert arg("-UserName") == "Тестовый пользователь"
with (Path(__file__).parents[2] / "calls").open("a") as out:
    out.write("full\n")
destination = Path(arg("-ConfigDir"))
assert destination.is_dir() and not list(destination.iterdir())
(destination / "Configuration.xml").write_bytes(b"<MD><Configuration/></MD>")
service = b'<ConfigDumpInfo format="Hierarchical"><ConfigVersions><Metadata id="42" name="Configuration.Synthetic" configVersion="1"/></ConfigVersions></ConfigDumpInfo>'
(destination / "ConfigDumpInfo.xml").write_bytes(service)
part = destination / "CommonModules" / "Проверка" / "Ext"
part.mkdir(parents=True)
(part / "Module.bsl").write_bytes(b"// BSL\r\n")
''', encoding="utf-8")

    def wizard(self, *answers):
        return self.cli("menu", "--skills-dir", str(self.skills), cwd=self.space,
                        answers=["Н", *answers, "0"])

    def resulting_git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.target), *args], encoding="utf-8").strip()

    def manual(self):
        return ["+", "ЗУП — тест", "1", str(self.file_base / "1Cv8.1CD"), str(self.target), "", "", ""]

    def test_select_launcher_and_create_local_main_clean_and_registered(self):
        text = f'[Бухгалтерия]\r\nConnect=Srvr="sql";Ref="acc";\r\n[ЗУП тест]\r\nConnect=File="{self.file_base}";Pwd="not-imported";\r\n'
        (self.start / "ibases.v8i").write_text(text, encoding="utf-8-sig")
        listing = self.space / "Список запуска.v8i"
        listing.write_text(text, encoding="utf-8-sig")
        result = self.wizard("ф", str(listing), "2", str(self.target), "", "", "", "да", "status", "plan")
        self.assertIn("Проект создан", result.stdout)
        self.assertNotIn("not-imported", result.stdout + result.stderr)
        self.assertFalse(result.returncode)
        self.assertEqual(self.resulting_git("branch", "--show-current"), "main")
        self.assertEqual(self.resulting_git("rev-list", "--count", "HEAD"), "1")
        self.assertFalse(self.resulting_git("status", "--short", "--untracked-files=all"))
        self.assertFalse(self.resulting_git("remote"))
        self.assertEqual(self.resulting_git("ls-files", ".sync", ".v8-project.json"), "")
        self.assertEqual(self.resulting_git("ls-files", "src/cf/Configuration.xml"), "src/cf/Configuration.xml")
        self.assertIn("status ЗУП-и-кадры", self.resulting_git("show", "HEAD:AGENTS.md"))
        self.assertIn("ЗУП тест", result.stdout)
        self.assertNotIn(str(self.file_base), self.resulting_git("show", "HEAD:AGENTS.md"))
        settings = (self.target / ".v8-project.json").read_text(encoding="utf-8")
        self.assertNotIn("not-imported", settings)
        self.assertEqual(json.loads(settings)["databases"][0]["path"], str(self.file_base))
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full"])
        self.assertEqual(len(list((self.target / ".sync/snapshots").glob("*/xml/ConfigDumpInfo.xml"))), 1)
        plan = self.cli("plan", "ЗУП-и-кадры", "--json", "--project", "@ЗУП-и-кадры")
        self.assertEqual(json.loads(plan.stdout)["count"], 0)
        self.assertEqual(json.loads(plan.stdout)["base"], self.resulting_git("rev-parse", "HEAD"))
        self.assertEqual(len(sync["local_catalog"]().read()["projects"]), 1)

    def test_saved_login_reused_after_closing_menu_and_cancellation_does_not_save(self):
        vault = {}

        def store(key, password=None):
            if password is None:
                return vault[key]
            vault[key] = password

        runtime = sync["new_project"].__globals__
        answers = [*self.manual()[:-1], "Проверка", "да", ""]
        accepted = [*answers[:-1], "да"]
        with patch.dict(runtime, use_vault=store, hidden_password=lambda: "test-credential"), \
                patch("builtins.input", side_effect=[*answers, *accepted]), redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(sync["CancelSetup"]):
                sync["new_project"](self.skills)
            self.assertEqual(vault, {})
            self.assertFalse(self.target.exists())
            self.assertEqual(sync["new_project"](self.skills)[0], self.target)
            # Настройки перечитываются, пароль первой выгрузки уже удалён из памяти.
            stored = sync["read_project"](self.target)
            db = stored["databases"][0]
            self.assertTrue(db["password"].startswith("secret://keyring/"))
            self.assertFalse(sync["session_passwords"])
            destination = self.space / "Тест входа"
            destination.mkdir()
            sync["run_database_skill"](self.target, db, self.skills, "db-dump-xml",
                                       ["-Mode", "Full", "-ConfigDir", str(destination)])
        self.assertEqual(len(vault), 1)
        self.assertNotIn("test-credential", output.getvalue() + json.dumps(stored))
        self.assertNotIn("test-credential", self.resulting_git("log", "-p", "--all"))

    def test_unavailable_vault_can_keep_one_export_for_session_without_plaintext(self):
        def blocked(*args):
            raise sync["SyncError"]("Доступ к хранилищу закрыт")
        runtime = sync["new_project"].__globals__
        answers = [*self.manual()[:-1], "Проверка", "да", "да", "да"]
        with patch.dict(runtime, use_vault=blocked, hidden_password=lambda: "test-credential", session_passwords={}), \
                patch("builtins.input", side_effect=answers), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(sync["new_project"](self.skills)[0], self.target)
            db = sync["read_project"](self.target)["databases"][0]
            self.assertTrue(db["password"].startswith("secret://session/"))
            self.assertEqual(sync["access_password"](self.target, db), "test-credential")
        self.assertIn("Доступ к хранилищу закрыт", output.getvalue())
        self.assertNotIn("test-credential", output.getvalue() + json.dumps(db))
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full"])

    def test_manual_server_no_password_in_arguments_outputs_git_or_settings(self):
        self.target.mkdir()
        self.cli("projects", "add", "old-project", str(self.root))
        result = self.wizard("+", "Локальное имя", "2", "srv01:1541", "ZUP_Test", str(self.target),
                             "", "", "Тестовый пользователь", "test-credential", "", "да")
        self.assertIn("Проект создан", result.stdout)
        settings = (self.target / ".v8-project.json").read_text(encoding="utf-8")
        db = json.loads(settings)["databases"][0]
        self.assertEqual((db["type"], db["name"], db["server"], db["ref"], db["user"]),
                         ("server", "Локальное имя", "srv01:1541", "ZUP_Test", "Тестовый пользователь"))
        self.assertTrue(db["password"].startswith("secret://session/"))
        for content in [settings, result.stdout, result.stderr, sync["local_catalog"]().path.read_text(encoding="utf-8"),
                        self.resulting_git("log", "-p", "--all"), (self.target / ".sync/state.json").read_text()]:
            self.assertNotIn("test-credential", content)
        self.assertNotIn("srv01", self.resulting_git("log", "-p", "--all"))

    def test_cancel_or_platform_error_keeps_empty_folder_and_catalog(self):
        self.target.mkdir()
        self.wizard(*self.manual(), "")
        self.assertFalse((self.skills / "calls").exists())
        self.skill.write_text("raise SystemExit(4)", encoding="utf-8")
        failure = self.wizard(*self.manual(), "да")
        self.assertIn("db-dump-xml", failure.stderr)
        self.assertFalse(list(self.target.iterdir()))
        self.assertFalse(any(self.space.glob(".1c-sync-new-*")))
        self.assertFalse(sync["local_catalog"]().read()["projects"])

    def test_finder_metadata_stays_in_place_and_out_of_git(self):
        self.target.mkdir()
        finder = self.target / ".DS_Store"
        finder.write_bytes(b"synthetic finder settings")
        inode = finder.stat().st_ino
        result = self.wizard(*self.manual(), "да", "status", "plan")
        self.assertIn("Проект создан", result.stdout)
        self.assertNotIn("Очистить папку", result.stdout)
        self.assertEqual(finder.read_bytes(), b"synthetic finder settings")
        self.assertEqual(finder.stat().st_ino, inode)
        self.assertEqual(self.resulting_git("ls-files", ".DS_Store", ".v8-project.json", ".sync"), "")
        self.assertFalse(self.resulting_git("status", "--short", "--untracked-files=all"))
        self.assertEqual(self.resulting_git("rev-list", "--count", "HEAD"), "1")
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full"])

    def test_cleanup_requires_explicit_consent_before_export(self):
        self.target.mkdir()
        (self.target / ".DS_Store").write_bytes(b"finder")
        (self.target / ".env").write_bytes(b"keep")
        for answer in ("", "нет"):
            with self.subTest(answer=answer):
                result = self.wizard(*self.manual()[:-2], answer)
                self.assertIn("Очистить папку", result.stdout)
                self.assertIn(".env", result.stdout)
                self.assertIn("Указанный путь уже занят", result.stderr)
                self.assertEqual((self.target / ".env").read_bytes(), b"keep")
                self.assertEqual({p.name for p in self.target.iterdir()}, {".DS_Store", ".env"})
        self.assertFalse((self.skills / "calls").exists())
        self.assertFalse(sync["local_catalog"]().read()["projects"])

    def test_confirmed_cleanup_preserves_old_tree_outside_repository(self):
        self.target.mkdir()
        (self.target / ".DS_Store").write_bytes(b"finder")
        (self.target / ".env").write_bytes(b"private-synthetic-value")
        extra = self.target / "src"
        extra.mkdir()
        (extra / "Пример.txt").write_bytes(b"keep")
        result = self.wizard(*self.manual()[:-2], "да", "", "", "да")
        self.assertIn("Проект создан", result.stdout)
        backups = list(self.space.glob(self.target.name + " — до 1c-sync — *"))
        self.assertEqual(len(backups), 1)
        backup = backups[0]
        self.assertIn(backup.name.split(" — ")[-1], result.stdout)
        self.assertEqual((backup / ".env").read_bytes(), b"private-synthetic-value")
        self.assertEqual((backup / "src" / "Пример.txt").read_bytes(), b"keep")
        self.assertEqual((self.target / ".DS_Store").read_bytes(), b"finder")
        self.assertFalse((self.target / ".env").exists())
        self.assertFalse((self.target / "src/Пример.txt").exists())
        self.assertTrue((self.target / "src/cf/Configuration.xml").is_file())
        self.assertFalse(self.resulting_git("status", "--short", "--untracked-files=all"))
        self.assertNotIn("private-synthetic-value", self.resulting_git("log", "-p", "--all"))
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full"])

    def test_approved_cleanup_waits_for_confirmation_and_successful_export(self):
        self.target.mkdir()
        existing = self.target / "Сохранить.txt"
        existing.write_bytes(b"keep")
        self.wizard(*self.manual()[:-2], "да", "", "", "")
        self.assertFalse((self.skills / "calls").exists())
        self.skill.write_text("raise SystemExit(4)", encoding="utf-8")
        failure = self.wizard(*self.manual()[:-2], "да", "", "", "да")
        self.assertIn("db-dump-xml", failure.stderr)
        self.assertEqual(list(self.target.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertFalse(list(self.space.glob(self.target.name + " — до 1c-sync — *")))
        self.assertFalse(sync["local_catalog"]().read()["projects"])

    def test_protected_folders_never_offer_cleanup(self):
        self.target.mkdir()
        for name in (".git", ".v8-project.json", "1Cv8.1CD", ".sync"):
            with self.subTest(name=name):
                other = self.target / name
                if name in (".git", ".sync"):
                    other.mkdir()
                else:
                    other.write_bytes(b"keep")
                result = self.wizard(*self.manual()[:-2], "да")
                self.assertIn(name, result.stderr)
                self.assertNotIn("Очистить папку", result.stdout)
                if other.is_dir():
                    other.rmdir()
                else:
                    self.assertEqual(other.read_bytes(), b"keep")
                    other.unlink()
        self.assertFalse((self.skills / "calls").exists())

    def test_finder_filename_does_not_allow_a_directory_or_link(self):
        self.target.mkdir()
        finder = self.target / ".DS_Store"
        finder.mkdir()
        with self.assertRaises(sync["SyncError"]):
            sync["project_folder_contents"](self.target)
        if os.name != "nt":
            finder.rmdir()
            finder.symlink_to(self.file_base / "1Cv8.1CD")
            with self.assertRaises(sync["SyncError"]):
                sync["project_folder_contents"](self.target)

    def test_new_file_during_export_prevents_installation(self):
        self.target.mkdir()
        (self.target / ".DS_Store").write_bytes(b"finder")
        with self.skill.open("a", encoding="utf-8") as script:
            script.write(f"\n(Path({str(self.target)!r}) / 'Мой файл').write_bytes(b'keep')\n")
        result = self.wizard(*self.manual(), "да")
        self.assertIn("Содержимое папки изменилось", result.stderr)
        self.assertEqual((self.target / "Мой файл").read_bytes(), b"keep")
        self.assertEqual({p.name for p in self.target.iterdir()}, {".DS_Store", "Мой файл"})
        self.assertFalse(sync["local_catalog"]().read()["projects"])
        self.assertFalse(any(self.space.glob(".1c-sync-new-*")))


    def test_install_failure_restores_old_files_and_removes_partial_project(self):
        self.target.mkdir()
        (self.target / "src").mkdir()
        (self.target / "src/Документ").write_bytes(b"keep")
        (self.target / "AGENTS.md").write_bytes(b"previous")
        expected = sync["project_folder_contents"](self.target)
        staged = self.space / "staging"
        staged.mkdir()
        (staged / "src").mkdir()
        (staged / ".git").mkdir()
        (staged / "AGENTS.md").write_bytes(b"new")
        original_rename = Path.rename

        def fail_last(path, destination):
            if path == staged / ".git":
                raise OSError("Ошибка записи")
            return original_rename(path, destination)

        with patch.object(Path, "rename", fail_last), self.assertRaises(OSError):
            sync["install_project"](staged, self.target, expected)
        self.assertEqual((self.target / "src/Документ").read_bytes(), b"keep")
        self.assertEqual((self.target / "AGENTS.md").read_bytes(), b"previous")
        self.assertFalse((self.target / ".git").exists())
        self.assertEqual((staged / "AGENTS.md").read_bytes(), b"new")
        self.assertFalse(list(self.space.glob(self.target.name + " — до 1c-sync — *")))

    def test_source_parent_cannot_be_cleared_even_if_it_looks_like_an_ordinary_folder(self):
        directory = self.space / "Папка с базой"
        directory.mkdir()
        base = self.file_base.rename(directory / "Копия ЗУП")
        result = self.wizard("+", "Локальная копия", "1", str(base), str(directory), "да")
        self.assertIn("содержит выбранную базу", result.stderr)
        self.assertNotIn("Очистить папку", result.stdout)
        self.assertTrue((base / "1Cv8.1CD").exists())
        self.assertFalse((self.skills / "calls").exists())

    def test_existing_folder_source_and_nested_git_are_protected(self):
        self.target.mkdir()
        (self.target / "Мой файл").write_bytes(b"keep")
        for path in (self.target, self.root / "zup", self.file_base / "zup"):
            with self.subTest(path=path):
                result = self.wizard("+", "ЗУП", "1", str(self.file_base), str(path), "")
                self.assertIn("Ошибка", result.stderr)
                self.assertFalse((path / ".git").exists())
        self.assertFalse((self.skills / "calls").exists())
        self.assertEqual((self.target / "Мой файл").read_bytes(), b"keep")

    def test_invalid_export_and_ignored_private_file_block_commit(self):
        original = self.skill.read_text(encoding="utf-8")
        for suffix in ("(destination / 'Configuration.xml').write_bytes(b'broken')",
                       "(destination / '1Cv8.1CD').write_bytes(b'private')"):
            with self.subTest(script=suffix):
                self.skill.write_text(original + "\n" + suffix + "\n", encoding="utf-8")
                failed = self.wizard(*self.manual(), "да")
                self.assertIn("Ошибка", failed.stderr)
                if "private" in suffix:
                    self.assertIn("src/cf/1Cv8.1CD", failed.stderr)
                    self.assertIn(".gitignore", failed.stderr)
                    self.assertIn("Пропущено: 1", failed.stderr)
                self.assertFalse(self.target.exists())
                self.assertFalse(sync["local_catalog"]().read()["projects"])

    def test_1c_templates_and_modules_survive_common_and_personal_ignore_rules(self):
        ignore = self.space / "глобальные исключения"
        ignore.write_text("*.xml\n*.bsl\n*.bin\n*.zip\n*.7z\n*.rar\n*.tar.gz\n*.xz\nbuild/\n", encoding="utf-8")
        cases = ["CommonTemplates/ДанныеПоставщика/Ext/Template.zip",
                 "Reports/Начисления/Templates/Схема/Ext/Template.bin",
                 "DataProcessors/Backup/Ext/ObjectModule.bsl", "CommonModules/Build/Ext/Module.bsl",
                 "Catalogs/Архив.xml",
                 "Catalogs/ШаблоныПроцессов/Templates/Элементы/Ext/Template/Items/БлокРезолюция/Picture.zip",
                 "Tasks/ЗадачаПоОбработкеДокумента/Forms/МоиЗадачи/Ext/Form/Items/ДлительнаяОперацияКартинка/Picture.zip",
                 "Tasks/ЗадачаПоОбработкеДокумента/Forms/МоиЗадачиДляРабочегоСтола/Ext/Form/Items/ДлительнаяОперацияКартинка/Picture.zip",
                 "Архив.zip", "Вложения/Picture.zip", "Templates/Архив/Ext/Данные.ZIP",
                 "Reports/Архивы/Глубоко/Вложено/Данные.7z", "Ext/Вложения/Пример.tar.gz",
                 "Catalogs/Настройки/Данные.rar", "Ext/Данные.tar.xz"]
        with self.skill.open("a", encoding="utf-8") as script:
            script.write(f"\nfor part in {cases!r}:\n    out = destination / part\n"
                         "    out.parent.mkdir(parents=True, exist_ok=True)\n    out.write_bytes(b'1C\\0\\r\\n')\n")
        with patch.dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.excludesFile",
                       GIT_CONFIG_VALUE_0=str(ignore)):
            result = self.wizard(*self.manual(), "да")
        self.assertIn("Проект создан", result.stdout)
        for part in cases:
            self.assertEqual(self.resulting_git("show", "HEAD:src/cf/" + part), "1C\0")
        for private in ("src/cf/.env", "src/cf/.v8-project.json", "src/cf/.sync/Выгрузка.zip",
                        "src/cf/1Cv8.1CD.zip", "src/cf/.secrets/Учётные данные.7z",
                        "src/cf/Параметры/Файл.dt.zip", "src/cf/Параметры/Пароли.key",
                        "src/other/Picture.zip", "archive.tar.gz", "backup/Picture.zip", "db.7z",
                        "src/cf/CommonTemplates/ДанныеПоставщика/Ext/Template.1CD"):
            self.assertEqual(self.resulting_git("-c", "core.quotePath=false", "check-ignore", "--", private), private)
        self.assertEqual(self.resulting_git("rev-list", "--count", "HEAD"), "1")
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full"])

    def test_wizard_proposes_name_and_persists_edited_title_before_export(self):
        answers = self.manual()
        answers[-3] = "ЗУП КОРП"
        result = self.wizard(*answers, "да")
        self.assertIn("Имя проекта", result.stdout)
        self.assertIn("ЗУП КОРП", result.stdout)
        self.assertIn("@ЗУП-КОРП", result.stdout)
        self.assertLess(result.stdout.index("ЗУП КОРП"), result.stdout.index("1 из 3  ·  Готовлю Git"))
        record = sync["local_catalog"]().read()["projects"][0]
        self.assertEqual(record["id"], "ЗУП-КОРП")
        self.assertEqual(record["name"], "ЗУП КОРП")
        self.assertEqual(Path(record["path"]), self.target)
        settings = sync["read_project"](self.target)
        self.assertEqual(settings["default"], "ЗУП-КОРП")
        self.assertEqual(settings["databases"][0]["name"], "ЗУП — тест")
        self.assertIn("status ЗУП-КОРП", self.resulting_git("show", "HEAD:AGENTS.md"))
        self.assertIn("ЗУП КОРП", self.cli("projects").stdout)

    def start_project(self):
        answers = self.manual()
        answers[-3] = "ЗУП"
        self.assertIn("Проект создан", self.wizard(*answers, "да").stdout)
        self.copy = self.space / "Копия для отдела кадров"
        self.copy.mkdir()
        (self.copy / "1Cv8.1CD").write_bytes(b"copy")
        self.before = sync["read_project"](self.target)
        self.head = self.resulting_git("rev-parse", "HEAD")
        self.state = self.target / ".sync/state.json"
        self.before_state = self.state.read_bytes()
        self.second = ["+", "ЗУП проверка", "1", str(self.copy)]

    def test_same_project_path_can_attach_another_base_and_init_only_that_base(self):
        self.start_project()
        result = self.wizard(*self.second, str(self.target), "1", "qa", "", "", "да", "да", "status")
        self.assertIn("Такой проект уже есть", result.stdout)
        self.assertIn("База добавлена", result.stdout)
        self.assertIn("[qa]", result.stdout)
        project = sync["read_project"](self.target)
        self.assertEqual(project["default"], self.before["default"])
        self.assertEqual(project["databases"][0], self.before["databases"][0])
        self.assertEqual(project["databases"][1]["id"], "qa")
        self.assertEqual(project["databases"][1]["path"], str(self.copy))
        self.assertEqual(project["databases"][1]["configSrc"], "src/cf")
        old = json.loads(self.before_state)["databases"]["ЗУП"]
        points = json.loads(self.state.read_bytes())["databases"]
        self.assertEqual(points["ЗУП"], old)
        self.assertEqual(points["qa"]["commit"], self.head)
        self.assertEqual(len(list((self.target / ".sync/snapshots").glob("*/xml/Configuration.xml"))), 2)
        self.assertEqual(self.resulting_git("rev-parse", "HEAD"), self.head)
        self.assertFalse(self.resulting_git("status", "--short"))
        self.assertEqual(len(sync["local_catalog"]().read()["projects"]), 1)
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full", "full"])

    def test_same_name_in_another_folder_offers_attach_without_export_or_commit(self):
        self.start_project()
        separate = self.space / "Другой путь"
        result = self.wizard(*self.second, str(separate), "зуп", "1", "", "", "", "да", "")
        self.assertIn("Такой проект уже есть", result.stdout)
        self.assertIn("База добавлена", result.stdout)
        self.assertFalse(separate.exists())
        self.assertEqual(len(sync["read_project"](self.target)["databases"]), 2)
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full"])
        self.assertEqual(self.state.read_bytes(), self.before_state)
        self.assertEqual(self.resulting_git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.resulting_git("status", "--short"), "")

    def test_existing_git_and_xml_are_recognized_from_disk_without_catalog_record(self):
        self.start_project()
        self.cli("projects", "remove", "ЗУП")
        self.assertFalse(sync["local_catalog"]().read()["projects"])
        result = self.wizard(*self.second, str(self.target), "1", "qa", "", "", "да", "")
        self.assertIn("Такой проект уже есть", result.stdout)
        self.assertIn("База добавлена", result.stdout)
        self.assertNotIn("Очистить папку", result.stdout)
        alias = sync["local_catalog"]().read()["projects"][0]["id"]
        self.assertEqual(len(json.loads(self.cli("bases", "--project", "@" + alias, "--json").stdout)["databases"]), 2)
        self.assertEqual(self.resulting_git("rev-parse", "HEAD"), self.head)
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full"])

    def test_attachment_checks_aliases_and_keeps_settings_on_refusal(self):
        self.start_project()
        self.before["databases"][0]["aliases"] = ["check-qa"]
        self.before["custom"] = "untouched"
        path = self.target / ".v8-project.json"
        path.write_text(json.dumps(self.before), encoding="utf-8")
        original = path.read_bytes()
        result = self.wizard(*self.second, "@ЗУП", "1", "CHECK-QA", "qa", "", "", "нет")
        self.assertIn("уже используется", result.stdout)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.state.read_bytes(), self.before_state)
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full"])

    def test_existing_name_can_be_changed_to_make_a_separate_repository(self):
        self.start_project()
        separate = self.space / "Другой путь"
        result = self.wizard(*self.second, str(separate), "ЗУП", "2", "ЗУП Тест", "", "", "да")
        self.assertIn("Проект создан", result.stdout)
        self.assertEqual(sync["read_project"](separate)["default"], "ЗУП-Тест")
        self.assertEqual(sync["read_project"](self.target), self.before)
        self.assertEqual(self.resulting_git("rev-parse", "HEAD"), self.head)
        self.assertEqual(len(sync["local_catalog"]().read()["projects"]), 2)

    def test_same_path_can_switch_to_sibling_with_new_name(self):
        self.start_project()
        result = self.wizard(*self.second, str(self.target), "2", "Другая", "", "", "", "да")
        self.assertIn("Проект создан", result.stdout)
        self.assertEqual(sync["read_project"](self.space / "Другая")["default"], "Другая")
        self.assertEqual(sync["read_project"](self.target), self.before)

    def test_duplicate_address_rejected_and_cancel_preserves_original_project(self):
        self.start_project()
        repeat = self.wizard(*self.manual()[:4], "@ЗУП", "1")
        self.assertIn("уже подключена", repeat.stderr)
        self.assertIn("ЗУП", repeat.stderr)
        self.wizard(*self.second, str(self.target), "0")
        self.wizard(*self.second, "@ЗУП", "1", "qa", "", "", "")
        self.assertEqual(sync["read_project"](self.target), self.before)
        self.assertEqual(self.state.read_bytes(), self.before_state)
        self.assertEqual((self.skills / "calls").read_text().splitlines(), ["full"])

    def test_attach_different_configuration_does_not_replace_shared_sources_or_mark_synced(self):
        self.start_project()
        src = self.target / "src/cf/Configuration.xml"
        before_xml = src.read_bytes()
        with self.skill.open("a", encoding="utf-8") as script:
            script.write("\n(destination / 'Configuration.xml').write_bytes(b'<MD><Configuration name=\"other\"/></MD>')\n")
        result = self.wizard(*self.second, "@ЗУП", "1", "qa", "", "", "да", "да")
        self.assertIn("Расхождения выгрузки", result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.state.read_bytes(), self.before_state)
        self.assertEqual(src.read_bytes(), before_xml)
        self.assertEqual(self.resulting_git("rev-parse", "HEAD"), self.head)
        self.assertEqual(len(sync["read_project"](self.target)["databases"]), 2)
        self.assertFalse(self.resulting_git("status", "--short"))

    def test_first_sync_load_from_wizard_targets_new_copy_only(self):
        self.start_project()
        (self.copy / "Configuration.xml").write_bytes(b"<MD><Configuration old='1'/></MD>")
        with self.skill.open("a", encoding="utf-8") as script:
            script.write("""
(destination / "ConfigDumpInfo.xml").unlink()
copy = Path(arg("-InfoBasePath")) / "Configuration.xml"
(destination / "Configuration.xml").write_bytes(copy.read_bytes())
""")
        loader = self.skills / "db-load-xml/scripts/db-load-xml.py"
        loader.parent.mkdir(parents=True)
        loader.write_text("""
from pathlib import Path
import sys
args = sys.argv[1:]
assert args[args.index("-Mode") + 1] == "Full" and "-UpdateDB" not in args
config = Path(args[args.index("-ConfigDir") + 1]) / "Configuration.xml"
base = Path(args[args.index("-InfoBasePath") + 1])
(base / "Configuration.xml").write_bytes(config.read_bytes())
""", encoding="utf-8")
        result = self.wizard(*self.second, str(self.target), "1", "qa", "", "", "да", "да", "да qa")
        self.assertIn("F7", result.stdout)
        self.assertEqual((self.copy / "Configuration.xml").read_bytes(),
                         (self.target / "src/cf/Configuration.xml").read_bytes())
        self.assertFalse((self.file_base / "Configuration.xml").exists())
        self.assertEqual(sync["database_state"](self.target, "qa")["commit"], self.head)
        self.assertFalse(self.resulting_git("status", "--short"))

    def test_manual_file_path_and_empty_password(self):
        result = self.wizard(*self.manual(), "да")
        self.assertIn("Проект создан", result.stdout)
        db = sync["read_project"](self.target)["databases"][0]
        self.assertEqual(db["name"], "ЗУП — тест")
        self.assertNotIn("password", db)
        self.assertEqual(db["path"], str(self.file_base))
        self.assertEqual((self.file_base / "1Cv8.1CD").read_bytes(), b"synthetic-database")
        self.assertFalse((self.file_base / ".git").exists())

    def test_launcher_encoding_server_quotes_duplicates_and_unsupported_web(self):
        text = ('[ЗУП]\nConnect=Srvr="srv01:1541";Ref="ЗУП тест";Usr="user";Pwd="private";\n'
                '[ЗУП]\nConnect=File="/путь с ; и пробелом";\n'
                '[ЗУП]\nConnect=WS="https://invalid.example";\n'
                '[Другой]\nConnect=Srvr="server";Ref="bad";Ref="duplicate";\n')
        lists = []
        for codec in ("utf-8-sig", "cp1251", "utf-16"):
            name = self.space / (codec + ".v8i")
            name.write_text(text, encoding=codec)
            lists.append(name)
        self.assertEqual(sync["catalog"].launcher_bases(lists), [
            {"name": "ЗУП", "type": "server", "server": "srv01:1541", "ref": "ЗУП тест"},
            {"name": "ЗУП", "type": "file", "path": "/путь с ; и пробелом"},
        ])

    def test_launcher_locations_on_mac_windows_linux(self):
        home = self.space / "Дом"
        for system, location in (("darwin", home / ".1C/1CEStart"), ("linux", home / ".1C/1cestart"),
                                 ("win32", home / "AppData/Roaming/1C/1CEStart")):
            with self.subTest(system=system), patch.object(sys, "platform", system), \
                    patch.object(Path, "home", return_value=home), patch.dict(os.environ, APPDATA=str(home/"AppData/Roaming")):
                location.mkdir(parents=True, exist_ok=True)
                file = location / "ibases.v8i"
                file.touch()
                self.assertIn(file, sync["catalog"].launcher_files())


class LoginTests(GitRepositoryTestCase):
    def setUp(self):
        super().setUp()
        self.vault = {}
        self.db = self.project["databases"][0]
        self.db.update(user="Проверка")
        self.write("base/1Cv8.1CD", b"")
        self.write(".v8-project.json", json.dumps(self.project).encode())
        self.before = (self.root / ".v8-project.json").read_bytes()
        self.login = sync["edit_database"].__globals__

    def store(self, key, password=None):
        if password is None:
            return self.vault[key]
        self.vault[key] = password

    def edit_login(self, provider):
        answers = ["", "", "", "", "да", "", "", "", "", "*", "да", "да"]
        with patch.dict(self.login, use_vault=provider, hidden_password=lambda: "test-credential"), \
                patch("builtins.input", side_effect=answers):
            sync["edit_database"](self.root, self.project, "test")

    def test_set_password_for_one_base_and_open_again_using_only_its_reference(self):
        with redirect_stdout(io.StringIO()) as output:
            self.edit_login(self.store)
        saved = sync["read_project"](self.root)
        changed = saved["databases"][0]
        self.assertEqual(saved["databases"][1], self.project["databases"][1])
        self.assertTrue(changed["password"].startswith("secret://keyring/"))
        self.assertTrue(changed["secureCommandLine"])
        with patch.dict(self.login, use_vault=self.store):
            self.assertEqual(sync["access_password"](self.root, changed), "test-credential")
        for field in ("user", "path"):
            self.assertNotEqual(sync["credential_key"](self.root, changed),
                                sync["credential_key"](self.root, {**changed, field: "Другой"}))
        self.assertNotIn("test-credential", output.getvalue() + self.settings.read_text(encoding="utf-8"))
        self.assertFalse(self.git("status", "--short", "--", ".v8-project.json", ".sync"))

    @property
    def settings(self):
        return self.root / ".v8-project.json"

    def test_changed_address_asks_for_new_login_and_uses_project_platform(self):
        self.db.update(password="secret://keyring/" + "a" * 32)
        self.project["v8path"] = "ibcmd.exe"
        self.write("second/1Cv8.1CD", b"")
        self.write(".v8-project.json", json.dumps(self.project).encode())
        answers = ["", "", "second", "", "", "да", "да"]
        with patch.dict(self.login, use_vault=self.store, hidden_password=lambda: "new-credential"), \
                patch("builtins.input", side_effect=answers), redirect_stdout(io.StringIO()):
            sync["edit_database"](self.root, self.project, "test")
            changed = sync["read_project"](self.root)["databases"][0]
            self.assertNotEqual(changed["password"], self.db["password"])
            self.assertEqual(sync["access_password"](self.root, changed), "new-credential")
            self.assertFalse(changed["secureCommandLine"])

    def test_unavailable_vault_keeps_original_settings_and_hides_provider_details(self):
        def blocked(*args):
            raise sync["SyncError"]("Доступ к хранилищу закрыт")
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(sync["SyncError"]):
            self.edit_login(blocked)
        self.assertEqual(self.settings.read_bytes(), self.before)
        self.assertNotIn("test-credential", output.getvalue())

    def test_legacy_and_vault_variables_do_not_reach_argv_or_child_logs(self):
        self.write("base/1Cv8.1CD", b"")
        self.write("mock/db-dump-xml/scripts/db-dump-xml.py", b"""
import sys, os
ref = sys.argv[sys.argv.index('-Password') + 1]
assert ref.startswith("secret://env/") and "old-credential" not in repr(sys.argv)
print(os.environ[ref.split('/')[-1]])
print(os.environ[ref.split('/')[-1]], file=sys.stderr)
sys.exit(2)
""")
        for value in ("old-credential", "secret://keyring/" + "a" * 32):
            with self.subTest(value=value[:3]), patch.dict(self.login, use_vault=lambda key:"old-credential"), \
                    redirect_stderr(io.StringIO()) as log:
                with self.assertRaises(sync["SyncError"]):
                    sync["run_database_skill"](self.root, {**self.db, "password":value}, self.root / "mock",
                                               "db-dump-xml", [])
                self.assertIn("***", log.getvalue())
                self.assertNotIn("old-credential", log.getvalue())
        self.assertFalse(any(value == "old-credential" for value in os.environ.values()))

    def test_hidden_input_preserves_whitespace_and_aborts_if_terminal_echoes(self):
        import getpass
        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(getpass, "getpass", side_effect=["  пример ", getpass.GetPassWarning()]):
            self.assertEqual(sync["hidden_password"](), "  пример ")
            with self.assertRaises(sync["SyncError"]):
                sync["hidden_password"]()

    def test_secret_store_does_not_consult_an_untrusted_file_provider(self):
        import sync_credentials as vault
        from types import ModuleType
        for platform, backend, key in [("win32", "Windows", "WinVaultKeyring"),
                                       ("linux", "SecretService", "Keyring")]:
            module = ModuleType("keyring.backends." + backend)
            values = {}
            class Fake:
                def get_password(self, service, key):
                    return values.get((service, key))

                def set_password(self, service, key, value):
                    values[(service, key)] = value
            setattr(module, key, Fake)
            with self.subTest(backend=backend), patch.dict(sys.modules, {module.__name__:module}), \
                    patch.object(sys, "platform", platform):
                vault.vault("qa", "test-credential")
                self.assertEqual(vault.vault("qa"), "test-credential")
                with self.assertRaises(vault.StoreError):
                    vault.vault("missing")
        with patch.object(sys, "platform", "darwin"), patch.object(vault, "_mac_keychain", side_effect=[None, "pass"]):
            vault.vault("demo", "pass")
            self.assertEqual(vault.vault("demo"), "pass")
        with patch.object(sys, "platform", "darwin"), patch.object(vault, "_mac_keychain", side_effect=ValueError("private")):
            with self.assertRaises(vault.StoreError) as error:
                vault.vault("demo", "private")
            self.assertNotIn("private", str(error.exception))


class CatalogTests(GitRepositoryTestCase):
    def setUp(self):
        super().setUp()
        self.store = sync["local_catalog"]()
        self.empty_cwd = self.profile / "Запуск извне"
        self.empty_cwd.mkdir()

    def data(self, *args):
        return json.loads(self.cli(*args, "--json", cwd=self.empty_cwd).stdout)

    def saved(self):
        return self.store.path.read_text(encoding="utf-8")

    def second_project(self):
        root = self.profile / "Второй проект"
        shutil.copytree(self.root, root)
        data = {"databases": [
            {"id": "test", "name": "Учёт и склад", "type": "server", "server": "SRV-01:1541",
             "ref": "Склад_Тест", "user": "private-login", "password": "do-not-export", "configSrc": "src/cf"},
            {"id": "copy", "aliases": ["макет"], "path": str(self.root / "base"), "configSrc": "src/cf"},
        ]}
        (root / ".v8-project.json").write_text(json.dumps(data), encoding="utf-8")
        return root

    def test_documented_project_example_works_in_commands_and_help(self):
        self.data("projects", "add", "myBase", str(self.root))
        listing = self.data("--project", "@myBase", "bases")
        self.assertEqual(listing["project"], str(self.root))
        self.assertEqual(self.data("search", "myBase")["databases"][0]["project"], "myBase")
        for command in ("menu", "status", "run"):
            with self.subTest(command=command):
                self.assertIn("@myBase", self.cli(command, "--help").stdout)

    def test_catalog_persists_across_processes_project_override_and_branch_defaults(self):
        entry = self.data("projects", "add", "Учёт", str(self.root / "src"))
        self.assertEqual(entry["path"], str(self.root))
        self.assertEqual(self.data("projects")["projects"][0]["id"], "Учёт")
        self.assertEqual(self.data("status", "test-alias", "--project", "@УЧЁТ")["database"], "test")
        self.git("switch", "-qc", "feature/test")
        self.assertEqual(self.data("--project", "@учёт", "status")["database"], "other")
        self.assertEqual(len(self.data("bases", "--project", "@Учёт")["databases"]), 2)
        self.assertNotIn("base2", self.saved())
        self.assertFalse((self.root / ".sync/state.json").exists())
        self.assertFalse((self.root / self.store.path.name).exists())
        if os.name == "posix":
            self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        self.cli("status", "test", "--project", "@typo", code=2)
        self.cli("projects", "add", "другое", str(self.root), code=2)
        self.cli("projects", "add", "учёт", str(self.second_project()), code=2)
        self.assertEqual(len(self.data("projects")["projects"]), 1)

    def test_search_reads_both_projects_and_shows_all_links_without_storing_connections(self):
        second = self.second_project()
        self.data("projects", "add", "help", str(self.root))
        self.data("projects", "add", "erp", str(second))
        for query in ("УЧЁТ", "склад", "srv-01", "1541/СКЛАД", "ТЕСТ"):
            hits = self.data("search", query)["databases"]
            self.assertTrue(any(x["project"] == "erp" and x["id"] == "test" for x in hits))
        local = self.data("search", str(self.root / "base"))["databases"]
        self.assertEqual({x["project"] for x in local}, {"erp", "help"})
        self.assertEqual(self.data("search", "МАКЕТ")["databases"][0]["id"], "copy")
        self.assertFalse(self.data("search", "do-not-export")["databases"])
        output = self.cli("search", "").stdout + self.saved() + self.cli("search", "--json").stdout
        for secret in ("do-not-export", "private-login", "password"):
            self.assertNotIn(secret, output)
        settings = second / ".v8-project.json"
        data = json.loads(settings.read_text(encoding="utf-8"))
        data["databases"][0]["ref"] = "НоваяСсылка"
        settings.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(self.data("search", "новаяссылка")["databases"])
        self.assertFalse(self.data("search", "Склад_Тест")["databases"])
        settings.write_text("invalid", encoding="utf-8")
        error = self.data("search", "")
        self.assertEqual(error["problems"][0]["project"], "erp")
        self.assertEqual(len(error["databases"]), 2)

    def test_interactive_search_switch_tools_cancel_and_recent_order(self):
        self.data("projects", "add", "help", str(self.root))
        self.data("projects", "add", "erp", str(self.second_project()))
        result = self.cli("menu", cwd=self.empty_cwd, answers=["б", "склад", "1", "status", "11",
                                                               "cf", "", "12", "@help", "other", "status", "0"])
        self.assertIn("SRV-01:1541", result.stdout)
        self.assertIn("base2", result.stdout)
        self.assertIn("1c-sync", result.stdout)
        self.assertNotIn("Ошибка:", result.stderr)
        self.assertFalse((self.root / ".sync/exports").exists())
        projects = self.data("projects")["projects"]
        self.assertEqual([x["id"] for x in projects], ["help", "erp"])
        self.assertTrue(all(x["lastOpened"] for x in projects))
        result = self.cli("menu", cwd=self.empty_cwd, answers=["1", "", "0"])
        self.assertNotIn("HEAD:", result.stdout)
        self.assertNotIn("other", self.saved())
        self.assertNotIn("SRV-01", self.saved())

    def test_search_enter_returns_before_traversal_and_home_requires_explicit_consent(self):
        project = self.second_project().rename(self.empty_cwd / "Вложенный проект")
        with patch.dict(os.environ, HOME=str(self.empty_cwd), USERPROFILE=str(self.empty_cwd)):
            for path in ("", ".", "~", str(self.empty_cwd.parent)):
                with self.subTest(path=path):
                    replies = ["*", path, "0"] if not path else ["*", path, "", "0"]
                    result = self.cli("menu", cwd=self.empty_cwd, answers=replies)
                    self.assertEqual("Искать здесь" in result.stdout, bool(path))
                    self.assertNotIn("Ищу проекты", result.stdout)
                    self.assertNotIn(project.name, result.stdout)
                    self.assertIn("Путь к проекту", result.stdout.split(".v8-project.json")[-1])
                    self.assertFalse(self.store.path.exists())
            confirmed = self.cli("menu", cwd=self.empty_cwd, answers=["*", ".", "да", "", "0"])
            self.assertIn("Поиск завершён", confirmed.stdout)
            self.assertIn(project.name, confirmed.stdout)
            self.assertFalse(self.store.path.exists())

    def test_search_skips_home_services_but_allows_an_explicit_subfolder(self):
        for system, service in (("darwin", "Library"), ("win32", "AppData"), ("linux", ".cache")):
            home = self.empty_cwd / system
            project = home / "Документы" / "Проекты 1С"
            project.mkdir(parents=True)
            (project / ".v8-project.json").touch()
            with self.subTest(system=system), patch.object(Path, "home", return_value=home), \
                    patch.object(sys, "platform", system):
                folder = home / service / "Кэш"
                folder.mkdir(parents=True)
                (folder / ".v8-project.json").touch()
                visited = []
                discover = sync["catalog"].discover
                self.assertEqual(list(discover(home, on_visit=visited.append)), [project])
                self.assertIn(project, visited)
                self.assertNotIn(folder.parent, visited)
                self.assertEqual(list(discover(folder.parent)), [folder])

    def test_search_progress_and_interrupt_return_to_menu_without_registering_partial_results(self):
        output = io.StringIO()

        def interrupted(directory, *, on_visit):
            on_visit(directory)
            yield directory
            raise KeyboardInterrupt

        with patch.object(sync["catalog"], "discover", interrupted), \
                patch.object(sync["time"], "monotonic", side_effect=[0, 1.5]), \
                patch("builtins.input", return_value=str(self.root)), redirect_stdout(output):
            sync["scan_menu"]()
        self.assertIn("Ctrl+C", output.getvalue())
        self.assertIn("Проверено папок: 1", output.getvalue())
        self.assertIn("Поиск остановлен", output.getvalue())
        self.assertNotIn("Найденные проекты", output.getvalue())
        self.assertFalse(self.store.path.exists())

    def test_scan_is_read_only_then_connect_only_selected_projects(self):
        second = self.second_project()
        third = self.profile / "Учебный проект"
        shutil.copytree(second, third)
        found = self.data("projects", "scan", str(self.profile))["projects"]
        self.assertEqual({item["path"] for item in found}, {str(second), str(third)})
        self.assertFalse(self.store.path.exists())
        self.cli("menu", cwd=self.empty_cwd, answers=["*", str(self.profile), "1", "demo", "да", "0"])
        registered = self.data("projects")["projects"]
        self.assertEqual(len(registered), 1)
        self.assertEqual(registered[0]["id"], "demo")
        self.assertEqual(registered[0]["path"], found[0]["path"])

    def test_relink_moved_project_keeps_state_and_removal_keeps_data(self):
        second = self.second_project()
        self.data("projects", "add", "demo", str(second))
        self.cli("--project", "@demo", "init", "test", "--dump-dir", self.dump())
        self.cli("projects", "relink", "demo", str(self.root), code=2)
        moved = second.rename(self.profile / "Перемещённый проект")
        self.assertIn("relink", self.cli("status", "test", "--project", "@demo", code=2).stderr)
        self.assertIn("error", self.data("projects")["projects"][0])
        self.assertEqual(len(self.data("search")["problems"]), 1)
        self.data("projects", "relink", "demo", str(moved))
        status = self.data("status", "test", "--project", "@demo")
        self.assertEqual(status["base"], self.first)
        original = (moved / ".sync/state.json").read_bytes()
        self.data("projects", "remove", "demo")
        self.assertEqual(self.data("projects")["projects"], [])
        self.assertEqual((moved / ".sync/state.json").read_bytes(), original)
        self.assertTrue((moved / ".v8-project.json").is_file())
        self.assertTrue((moved / "src/cf/Configuration.xml").is_file())

    def test_exclude_local_data_on_connect_and_refuse_tracked_credentials(self):
        self.write(".gitignore", b"")
        self.data("projects", "add", "test", str(self.root))
        self.save_base()
        self.write(".sync/exports/private/Конфигурация.cf", b"private")
        self.assertFalse(self.git("status", "--short", "--", ".v8-project.json", ".sync"))
        self.git("add", "-f", ".v8-project.json")
        self.cli("projects", "add", "test", str(self.root), code=2)
        self.assertIn(".v8-project.json", self.git("ls-files", ".v8-project.json"))

    def test_corrupt_or_busy_catalog_is_preserved(self):
        self.store.path.write_bytes(b"bad")
        self.assertIn("JSON", self.cli("projects", "add", "demo", str(self.root), code=2).stderr)
        self.assertEqual(self.store.path.read_bytes(), b"bad")
        self.store.path.unlink()
        with self.store.edit() as data:
            self.cli("projects", "add", "demo", str(self.root), code=2)
            self.assertEqual(data["projects"], [])
        self.assertEqual(self.data("projects")["projects"], [])

    def test_settings_are_local_overridden_by_project_and_resettable(self):
        self.project.pop("v8path")
        self.write(".v8-project.json", json.dumps(self.project).encode())
        skills = self.profile / "Навыки 1С"
        platform = self.profile / "Платформа 1С"
        skills.mkdir()
        platform.mkdir()
        self.cli("settings", "--skills-dir", str(skills), "--v8path", str(platform))
        self.assertEqual(self.data("settings")["skillsDir"], str(skills))
        self.assertEqual(sync["resolve_database"](self.root, "test")["v8path"], str(platform))
        self.project["v8path"] = "Платформа проекта"
        self.write(".v8-project.json", json.dumps(self.project).encode())
        self.assertEqual(sync["resolve_database"](self.root, "test")["v8path"], "Платформа проекта")
        self.cli("settings", "--v8path", "-", "--skills-dir", "-")
        self.assertIsNone(self.data("settings")["skillsDir"])
        self.assertIsNone(self.data("settings")["v8path"])

    def test_custom_script_reuses_active_target_from_cli_and_menu_without_shell(self):
        self.data("projects", "add", "demo", str(self.root))
        script = self.profile / "Отчёт 1С & проверка.py"
        script.write_text("""
import json
import os
from pathlib import Path
import sys
assert len(sys.argv) == 1
assert Path.cwd() == Path(os.environ["ONEC_SYNC_PROJECT"])
assert Path(os.environ["ONEC_SYNC_CONFIG_SRC"]).is_dir()
Path("calls.json").write_text(json.dumps([os.environ["ONEC_SYNC_DATABASE"], os.environ["ONEC_SYNC_BRANCH"]]))
print("Пример")
""", encoding="utf-8")
        self.data("tools", "add", "show", str(script), "--name", "Проверка скрипта")
        self.assertFalse(self.data("run", "show", "other", "--project", "@demo")["executed"])
        self.assertFalse((self.root / "calls.json").exists())
        self.cli("run", "show", "--project", "@demo", code=2)
        result = self.data("run", "show", "test-alias", "--project", "@demo", "--execute")
        self.assertTrue(result["executed"])
        calls = self.root / "calls.json"
        self.assertEqual(json.loads(calls.read_bytes()), ["test", "main"])
        self.cli("menu", "--project", "@demo", answers=["other", "11", "show", "да test", "0"])
        self.assertEqual(json.loads(calls.read_bytes()), ["test", "main"])
        self.cli("menu", "--project", "@demo", answers=["other", "11", "show", "да other", "0"])
        self.assertEqual(json.loads(calls.read_bytes()), ["other", "main"])
        self.data("tools", "remove", "show")
        self.assertTrue(script.is_file())
        self.cli("run", "show", "test", "--project", "@demo", "--execute", code=2)

    def test_exports_use_distinct_ignored_paths_with_synthetic_1c_only(self):
        # Даже если на компьютере установлены навыки 1С, здесь запускаются только заглушки.
        original_env = patch.dict(os.environ)
        original_env.start()
        self.addCleanup(original_env.stop)
        for key in ("CC_1C_SKILLS_DIR", "CC_1C_SKILL_DB_DUMP_CF", "CC_1C_SKILL_DB_DUMP_DT", "CC_1C_SKILL_DB_DUMP_XML"):
            os.environ.pop(key, None)
        self.data("projects", "add", "demo", str(self.root))
        self.write("base/1Cv8.1CD", b"dummy")
        skills = self.profile / "Навыки 1С"
        fake = b"""
from pathlib import Path
import sys

args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
assert Path(args["-InfoBasePath"]) == Path.cwd() / "base"
assert args["-V8Path"] == str(Path.cwd() / "platform")
assert "-UpdateDB" not in args
if "-ConfigDir" in args:
    assert args["-Mode"] == "Full"
    output = Path(args["-ConfigDir"]) / "Configuration.xml"
else:
    output = Path(args["-OutputFile"])
output.write_bytes(b"synthetic")
"""
        for fmt in ("cf", "dt", "xml"):
            path = skills / f"db-dump-{fmt}/scripts/db-dump-{fmt}.py"
            path.parent.mkdir(parents=True)
            path.write_bytes(fake)
        self.cli("settings", "--skills-dir", str(skills))
        output = []
        for fmt in ("cf", "dt", "xml", "cf"):
            result = self.data("run", fmt, "test", "--execute", "--project", "@demo")
            path = Path(result["output"])
            self.assertIn(self.root / ".sync/exports", path.parents)
            file = path / "Configuration.xml" if fmt == "xml" else path
            self.assertEqual(file.read_bytes(), b"synthetic")
            output.append(path)
        self.assertEqual(len(set(output)), 4)
        self.assertFalse(self.git("status", "--short", "--", ".sync", "src/cf"))
        self.assertFalse((self.root / ".sync/state.json").exists())

    def test_default_profile_paths_on_three_systems_use_isolated_user_directories(self):
        module = sync["catalog"]
        home = self.empty_cwd
        options = {"ONEC_SYNC_HOME": "", "LOCALAPPDATA": str(home / "Local"),
                   "XDG_CONFIG_HOME": str(home / "Config")}
        for system, location in (("darwin", home / "Library/Application Support/1c-sync"),
                                 ("linux", home / "Config/1c-sync"), ("win32", home / "Local/1c-sync")):
            with self.subTest(system=system), patch.dict(os.environ, options), \
                    patch.object(sys, "platform", system), patch.object(Path, "home", return_value=home):
                self.assertEqual(module.profile_directory(), location.resolve())
                self.assertFalse(location.exists())
        with patch.dict(os.environ, ONEC_SYNC_HOME="relative"):
            with self.assertRaises(module.CatalogError):
                module.profile_directory()

    def test_registration_never_runs_discovered_files_and_script_drift_aborts(self):
        file = self.root / "script.py"
        file.write_bytes(b"from pathlib import Path\nPath('unexpected').touch()\n")
        self.cli("projects", "add", "safe", str(self.root))
        self.assertNotIn(str(file), self.cli("tools", "--json").stdout)
        self.cli("tools", "add", "demo", str(file))
        project = sync["read_project"](self.root)
        db = sync["select_database"](self.root, project, "test")
        tool = self.store.read()["tools"][0]

        def change_path(prompt):
            updated = json.loads(json.dumps(project))
            updated["databases"][0]["path"] = "другая копия"
            self.write(".v8-project.json", json.dumps(updated).encode())
            return "да test"

        with patch("builtins.input", side_effect=change_path), redirect_stdout(io.StringIO()):
            with self.assertRaises(sync["SyncError"]):
                sync["launch_tool"](self.root, db, project, tool, None, execute=False, interactive=True)
        self.assertFalse((self.root / "unexpected").exists())
        self.assertFalse((self.root / ".sync/operation.lock").exists())

    def test_installed_application_and_central_catalog_are_reused_by_both_launchers(self):
        folder = self.profile / "Программы 1С"
        folder.mkdir()
        (folder / "scripts").mkdir()
        for filename in ("1c-sync", "1c-sync.command", "1c-sync.cmd", "scripts/1c-sync.py", "scripts/sync_catalog.py"):
            shutil.copy2(SCRIPT.parents[1] / filename, folder / filename)
        self.cli("projects", "add", "demo", str(self.root))
        launcher = ["cmd", "/c", str(folder / "1c-sync.cmd")] if os.name == "nt" else ["sh", str(folder / "1c-sync")]
        for operation, extra in (("projects", []), ("bases", ["--project", "@demo"]),
                                 ("search", ["other"]), ("status", ["test", "--project", "@demo"])):
            result = subprocess.run([*launcher, operation, *extra, "--json"], cwd=self.empty_cwd,
                                    capture_output=True, encoding="utf-8", timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            response = json.loads(result.stdout)
            self.assertTrue(response)
            if operation == "status":
                self.assertEqual(response["database"], "test")

    def test_gitignore_excludes_private_data_and_keeps_source_and_examples(self):
        self.write(".gitignore", (SCRIPT.parents[1] / ".gitignore").read_bytes())
        private = ["1c-sync.local.json", "sub/.v8-project.json.bak", ".v8-project.json", ".sync/state.json",
                   ".sync/exports/a/Configuration.xml", "test.env.local.json", ".env.prod", "base/1Cv8.1CD",
                   "data/base.1cd", "private.CF", "private.cfe", "dump.DT", "log/test.log", "backup/source.xml",
                   "archive.zip", "archive.7z", "archive.tar.gz", "backup/Picture.zip",
                   "ibases.v8i", "test/list.V8I", "ibases.v8i.bak", "1CEStart.cfg", "1cestart.cfg",
                   ".git-credentials", ".netrc", ".npmrc", ".pypirc", ".ssh/id_ed25519",
                   "keys/client.p12", "keys/access.ppk", "vault.kdbx", "login.keychain-db",
                    "scripts/__pycache__/test.pyc", ".sync-load.txt", "local-data/credentials.txt"]
        public = ["src/cf/Configuration.xml", "src/cf/asset.zip", "src/cf/Items/example.7z",
                  "src/cf/A/B/C/data.tar.gz", "scripts/sync_catalog.py", "docs/demo.json", "README.md"]
        for file in private + public:
            self.write(file, b"example")
        self.git("add", "-A")
        indexed = self.git("ls-files").splitlines()
        for item in private:
            self.assertNotIn(item, indexed)
        for item in public:
            self.assertIn(item, indexed)

    def test_profile_override_inside_git_must_be_ignored_and_untracked(self):
        for folder in (".папка без исключений", ".sync/private"):
            with self.subTest(folder=folder), patch.dict(os.environ, ONEC_SYNC_HOME=str(self.root / folder)):
                if folder.startswith(".sync"):
                    self.cli("settings", "--skills-dir", str(self.empty_cwd))
                    self.assertTrue((self.root / folder / self.store.path.name).is_file())
                    self.assertFalse(self.git("status", "--short", "--", folder))
                else:
                    self.assertIn("ONEC_SYNC_HOME", self.cli("settings", "--skills-dir", str(self.empty_cwd),
                                                            code=2).stderr)
                    self.assertFalse((self.root / folder / self.store.path.name).exists())

    def test_fail_before_platform_if_settings_are_in_index_or_ignored_file_only(self):
        self.write(".gitignore", b"/.v8-project.json\n/.sync/state.json\n!/.sync/\n")
        self.write("base/1Cv8.1CD", b"")
        self.write("fake/db-dump-xml/scripts/db-dump-xml.py", b"""
from pathlib import Path
Path('launched').touch()
raise SystemExit(4)
""")
        result = self.cli("init", "test", "--skills-dir", "fake", code=2)
        self.assertIn(".gitignore", result.stderr)
        self.assertFalse((self.root / "launched").exists())
        self.write(".gitignore", b"/.v8-project.json\n/.sync/\n")
        self.git("add", "-f", ".v8-project.json")
        self.assertIn("Git", self.cli("init", "test", "--skills-dir", "fake", code=2).stderr)
        self.assertFalse((self.root / "launched").exists())

    def test_offline_menu_switches_project_and_forgets_last_target_after_restart(self):
        second = self.second_project()
        self.data("projects", "add", "first", str(self.root))
        self.data("projects", "add", "second", str(second))
        result = self.cli("menu", answers=["@first", "test", "12", "@second", "copy", "status", "0"])
        self.assertIn("@first", result.stdout)
        self.assertIn("@second", result.stdout)
        self.assertIn("copy", result.stdout)
        self.assertEqual(self.data("projects")["projects"][0]["id"], "second")
        self.data("status", "test", "--project", "@first")
        self.assertEqual(self.data("projects")["projects"][0]["id"], "first")
        result = self.cli("menu", cwd=self.empty_cwd, answers=["0"])
        self.assertNotIn("HEAD:", result.stdout)
        self.assertFalse((self.root / ".sync/state.json").is_file())
        self.assertFalse((second / ".sync/state.json").is_file())

    def test_context_switch_reaches_python_script_from_the_active_project(self):
        second = self.second_project()
        self.data("projects", "add", "first", str(self.root))
        self.data("projects", "add", "second", str(second))
        script = self.profile / "Контекст.py"
        script.write_text("""
from pathlib import Path
import os
import sys
assert len(sys.argv) == 1
assert all(value != 'do-not-export' for value in os.environ.values())
Path('selected.txt').write_text(os.environ['ONEC_SYNC_DATABASE'], encoding='utf-8')
""", encoding="utf-8")
        self.cli("tools", "add", "ctx", str(script))
        self.cli("menu", cwd=self.empty_cwd, answers=["@first", "test", "13", "склад", "1",
                                                       "11", "ctx", "да test", "0"])
        self.assertFalse((self.root / "selected.txt").exists())
        self.assertEqual((second / "selected.txt").read_text(encoding="utf-8"), "test")
        self.assertFalse((second / ".sync/state.json").exists())

    def test_tool_error_and_failed_export_release_locks_and_preserve_sources(self):
        self.write("base/1Cv8.1CD", b"")
        self.write("fake/db-dump-cf/scripts/db-dump-cf.py", b"raise SystemExit(16)")
        self.data("projects", "add", "demo", str(self.root))
        self.cli("run", "cf", "test", "--project", "@demo", "--skills-dir", "fake", "--execute", code=2)
        self.assertFalse(list((self.root / ".sync/exports").iterdir()))
        self.write("fake/use.py", b"raise SystemExit(7)")
        self.cli("tools", "add", "check", "fake/use.py")
        result = self.cli("run", "check", "test", "--project", "@demo", "--execute", code=2)
        self.assertIn("7", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((self.root / ".sync/operation.lock").exists())
        self.assertFalse(self.git("status", "--short", "--", "src/cf"))


class MenuTests(GitRepositoryTestCase):
    def setUp(self):
        super().setUp()
        self.settings = self.root / ".v8-project.json"

    def test_menu_groups_actions_and_keeps_results_visible_until_enter(self):
        with patch.dict(os.environ, COLUMNS="80"):
            result = self.cli("menu", answers=["test", "1", "", "status", "0"])
        self.assertEqual(result.stdout.count("Сверка и обмен"), 2)
        self.assertEqual(result.stdout.count("HEAD:"), 2)
        self.assertIn("Активная база", result.stdout)
        self.assertIn("Исходники XML", result.stdout)
        self.assertIn("\n\n  Управление\n", result.stdout)
        self.assertIn("Git → Конфигуратор", result.stdout)
        self.assertIn("Конфигуратор → файлы проекта", result.stdout)
        commands = ["status", "init", "plan", "compare", "load", "dump"]
        rows = [line.split() for line in result.stdout.splitlines() if line.endswith(tuple(" " + c for c in commands))]
        self.assertEqual([(row[0], row[-1]) for row in rows], [(str(i), cmd) for i, cmd in enumerate(commands, 1)] * 2)
        self.assertNotIn("\033[", result.stdout)
        self.assertNotIn("Введите номер от", result.stdout)
        self.assertNotIn("Сверка и обмен", result.stdout.rsplit("HEAD:", 1)[-1])
        self.assertIn("Enter — меню", result.stdout.rsplit("HEAD:", 1)[-1])
        self.assertNotIn("4 — сравнить", result.stdout.rsplit("HEAD:", 1)[-1])
        self.assertNotIn("номер действия", result.stdout.rsplit("HEAD:", 1)[-1])

    def test_narrow_menu_wraps_paths_and_switches_to_a_single_column(self):
        self.project["databases"][0]["path"] = "Копия базы для сверки/Учебная база"
        self.settings.write_text(json.dumps(self.project), encoding="utf-8")
        with patch.dict(os.environ, COLUMNS="42"):
            result = self.cli("menu", answers=["test", "0"])
        self.assertIn("Учебная база", result.stdout)
        self.assertTrue(all(len(line) <= 42 for line in result.stdout.splitlines()), result.stdout)
        self.assertFalse(any("Сменить базу" in line and "Скрипты" in line for line in result.stdout.splitlines()))
        self.assertNotIn("\033[", result.stdout)

    def test_menu_numbers_stay_contiguous_and_search_uses_13(self):
        with patch.dict(os.environ, COLUMNS="54"):
            result = self.cli("menu", answers=["test", "13", "нет-совпадений", "0"])
        first = result.stdout.split("Сверка и обмен", 1)[1].split("Номер или команда", 1)[0]
        self.assertEqual([line.split()[0] for line in first.splitlines() if line.strip() and line.split()[0].isdigit()],
                         [str(n) for n in range(1, 14)] + ["0"])
        self.assertIn("Поиск по всем базам", result.stdout)
        self.assertNotIn("Ошибка:", result.stderr)

    def test_no_color_disables_terminal_styling(self):
        output = io.StringIO()
        with patch.object(output, "isatty", return_value=True), patch.dict(os.environ, NO_COLOR="1"), \
                redirect_stdout(output):
            sync["heading"]("Поиск проектов")
            sync["option"](1, "Пункт меню")
        self.assertIn("Поиск проектов", output.getvalue())
        self.assertNotIn("\033[", output.getvalue())

    def test_first_start_add_file_and_server_switch_and_select_by_branch(self):
        self.settings.unlink()
        (self.root / ".gitignore").unlink()
        self.write("Копия базы/1Cv8.1CD", b"")
        self.git("mv", "src/cf", "src/Моя конфигурация")
        self.commit("XML with spaces")
        first = ["1", "demo", "Тестовая копия", "1", '"Копия базы/1Cv8.1CD"',
                 "src/Моя конфигурация", "", "да"]
        second = ["8", "srv", "База на сервере", "2", "srv01:1541", "Разработка",
                  "src/Моя конфигурация", "да", "макет, тест2", "feature/*", "Платформа 1С/1cv8",
                  "Пользователь Примера", "SYNC_PASS", "", "да"]
        result = self.cli(answers=["", *first, *second, "status", "7", "1", "status", "0"])
        self.assertIn("Копия базы", result.stdout)
        self.assertIn("srv01:1541/Разработка", result.stdout)
        self.assertNotIn("secret://", result.stdout + result.stderr)
        data = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(data["default"], "demo")
        file, server = data["databases"]
        self.assertEqual(file["path"], "Копия базы")
        self.assertEqual(file["configSrc"], "src/Моя конфигурация")
        self.assertEqual(server["password"], "secret://env/SYNC_PASS")
        self.assertEqual(server["aliases"], ["макет", "тест2"])
        self.assertEqual(server["branches"], ["feature/*"])
        listed = self.cli("bases", "--json").stdout
        self.assertEqual(len(json.loads(listed)["databases"]), 2)
        self.assertNotIn("SYNC_PASS", listed)
        self.assertNotIn("Пользователь Примера", listed)
        for item in (".sync/state.json", ".v8-project.json"):
            self.assertEqual(self.git("check-ignore", item), item)
        self.assertFalse((self.root / ".sync/state.json").exists())
        self.assertEqual(json.loads(self.cli("status", "--json").stdout)["database"], "demo")
        for alias in ("МАКЕТ", "База на сервере", "srv"):
            self.assertEqual(json.loads(self.cli("status", alias, "--json").stdout)["database"], "srv")
        self.git("switch", "-qc", "feature/test")
        self.assertEqual(json.loads(self.cli("status", "--json").stdout)["database"], "srv")
        self.assertEqual(json.loads(self.cli("status", "demo", "--json").stdout)["database"], "demo")

    def test_cancel_first_run_and_invalid_paths_leave_no_settings_or_state(self):
        self.settings.unlink()
        self.write("Копия/1Cv8.1CD", b"")
        result = self.cli("--project", str(self.root / "src"), answers=[
            "1", "demo", "", "", "missing", "Копия", "../", "src/cf", "", "", "0"])
        self.assertIn("1Cv8.1CD", result.stdout)
        self.assertIn("configSrc", result.stdout)
        self.assertFalse(self.settings.exists())
        self.assertFalse((self.root / ".sync").exists())

    def test_guided_edit_retains_unknown_settings_password_and_other_base(self):
        self.write("base/1Cv8.1CD", b"")
        self.project["extra"] = {"property": 15}
        self.project["databases"][0].update({"password": "do-not-show", "custom": ["value"]})
        self.write(".v8-project.json", json.dumps(self.project).encode())
        self.save_base()
        state = (self.root / ".sync/state.json").read_bytes()
        result = self.cli("menu", answers=["test-alias", "9", "Копия", "", "", "", "да",
                                           "", "", "", "", "", "да", "0"])
        self.assertNotIn("do-not-show", result.stdout + result.stderr)
        self.project["databases"][0]["name"] = "Копия"
        self.project["databases"][0]["type"] = "file"
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), self.project)
        self.assertEqual((self.root / ".sync/state.json").read_bytes(), state)

    def test_cancel_or_duplicate_id_preserves_existing_json_byte_for_byte(self):
        original = self.settings.read_bytes()
        result = self.cli("menu", answers=["test", "8", "TEST", ":q", "0"])
        self.assertIn("id", result.stdout)
        self.assertEqual(self.settings.read_bytes(), original)
        self.cli("menu", answers=["test", "9", "Другое имя"])
        self.assertEqual(self.settings.read_bytes(), original)

    def test_two_targets_require_explicit_selection_and_keep_separate_state(self):
        self.save_base()
        self.write("src/cf/Catalogs/Old.xml", b"changed")
        other = self.commit("second branch snapshot")
        self.cli("init", "other", "--dump-dir", self.dump())
        result = self.cli("menu", answers=["", "other", "status", "7", "test-alias", "plan", "0"])
        self.assertIn("base2", result.stdout)
        self.assertIn(self.first, result.stdout)
        self.assertIn(other, result.stdout)
        self.assertIn("Catalogs/Old.xml", result.stdout)
        self.assertEqual(json.loads(self.cli("status", "other", "--json").stdout)["pending"], 0)
        self.assertEqual(json.loads(self.cli("status", "test", "--json").stdout)["pending"], 1)

    def test_project_override_precedes_script_and_current_project(self):
        with TemporaryDirectory(prefix="Запуск извне ") as external:
            result = self.cli("--project", str(self.root / "src"), "status", "other", "--json", cwd=external)
            self.assertEqual(json.loads(result.stdout)["database"], "other")
            self.assertIn("test", self.cli("bases", "--project", str(self.root), cwd=external).stdout)
            self.assertIn("Git", self.cli("menu", "--project", external, code=2).stderr)

    def test_help_for_every_command_and_safe_parse_errors(self):
        for name in ("", "status", "init", "plan", "load", "dump", "menu", "bases"):
            result = self.cli(*([name] if name else []), "--help")
            self.assertIn("macOS", result.stdout)
            self.assertIn("Windows", result.stdout)
            self.assertIn("Linux", result.stdout)
            self.assertNotIn("для базы 1С", result.stdout)
            if name in {"load", "dump"}:
                self.assertIn("--apply", result.stdout)
                self.assertIn("просмотр", result.stdout)
        self.assertIn("--help", self.cli("loadd", code=2).stderr)
        self.assertIn("--help", self.cli("load", "test", "--app", code=2).stderr)

    def test_first_run_guide_identifies_missing_tools_without_connecting_or_saving(self):
        self.settings.unlink()
        self.write("Плагины/db-dump-xml/scripts/db-dump-xml.py", b"raise SystemExit(99)")
        result = self.cli("menu", "--skills-dir", "Плагины", answers=["", "2", "0"])
        self.assertIn("db-dump-xml.py", result.stdout)
        self.assertIn("db-load-xml", result.stdout)
        self.assertIn("--skills-dir", result.stdout)
        self.assertIn("git diff", result.stdout)
        self.assertFalse(self.settings.exists())
        self.assertFalse((self.root / ".sync").exists())

    def test_malformed_paths_do_not_trap_user_in_menu(self):
        self.project["databases"][0]["configSrc"] = "../вне проекта"
        self.write(".v8-project.json", json.dumps(self.project).encode())
        result = self.cli("menu", answers=["test", "7", "other", "status", "0"])
        self.assertIn("configSrc", result.stderr)
        self.assertIn("base2", result.stdout)
        self.assertIn(self.first, result.stdout)

    def test_wizard_protects_concurrent_changes_and_respects_gitignore(self):
        other = {**self.project, "custom": "other window"}
        self.write(".v8-project.json", json.dumps(other).encode())
        excludes = self.root / ".git/info/exclude"
        original = excludes.read_bytes() if excludes.is_file() else None
        with self.assertRaises(sync["SyncError"]):
            sync["save_project"](self.root, self.project, {"databases": []})
        self.assertEqual(sync["read_project"](self.root), other)
        sync["save_project"](self.root, other, self.project)
        self.assertEqual(excludes.read_bytes() if excludes.is_file() else None, original)
        self.assertFalse((self.root / ".sync/operation.lock").exists())

    def test_ambiguous_branch_and_alias_require_id_without_implicit_fallback(self):
        for db in self.project["databases"]:
            db.update({"branches": ["main"], "aliases": ["учёт"]})
        self.write(".v8-project.json", json.dumps(self.project).encode())
        self.assertIn("id", self.cli("status", "--json", code=2).stderr)
        self.assertIn("id", self.cli("status", "УЧЁТ", "--json", code=2).stderr)
        result = self.cli("menu", answers=["учёт", "2", "status", "0"])
        self.assertIn("base2", result.stdout)
        self.assertEqual(json.loads(self.cli("status", "other", "--json").stdout)["database"], "other")

    def test_existing_settings_with_bad_json_or_unknown_database_are_not_overwritten(self):
        self.assertIn("test", self.cli("status", "missing", code=2).stderr)
        self.write(".v8-project.json", b'{"databases": [')
        self.assertIn("JSON", self.cli("menu", code=2).stderr)
        self.assertEqual(self.settings.read_bytes(), b'{"databases": [')


class PortabilityTests(GitRepositoryTestCase):
    def test_native_paths_with_spaces_and_cyrillic_reach_skills_as_separate_arguments(self):
        self.write("Копия 1С/1Cv8.1CD", b"")
        db = {"id": "copy", "name": "Проверка 1С", "type": "file", "path": "Копия 1С",
              "user": "Демо Файловая", "configSrc": "src/cf"}
        server = {"id": "remote", "type": "server", "server": "test:1541", "ref": "Учётная база",
                  "user": "Демо", "configSrc": "src/cf"}
        self.write("Навыки 1С/db-dump-xml/scripts/db-dump-xml.py", """
from pathlib import Path
import json
import shutil
import sys

args = sys.argv[1:]
Path("received.json").write_text(json.dumps(args), encoding="utf-8")
shutil.copytree("src/cf", args[args.index("-ConfigDir") + 1], dirs_exist_ok=True)
print("Готово", file=sys.stderr)
""".encode("utf-8"))
        for system, executable in (("Windows", "bin/1cv8.exe"), ("Linux", "1cv8"),
                                   ("macOS", "1cv8.app/Contents/MacOS/1cv8")):
            with self.subTest(system=system):
                db["v8path"] = f"Платформа 1С/{system}/{executable}"
                self.write(db["v8path"], b"")
                executable_path = self.root / db["v8path"]
                if system == "macOS":
                    db["v8path"] = str(executable_path.parents[2])
                self.write(".v8-project.json", json.dumps({"databases": [db, server]}).encode())
                result = self.cli("init", "Проверка 1С", "--json", "--skills-dir", "Навыки 1С")
                self.assertIn("Готово", result.stderr)
                self.assertTrue(json.loads(result.stdout)["matched"])
                args = json.loads((self.root / "received.json").read_text(encoding="utf-8"))
                self.assertEqual(args[:6], ["-V8Path", str(executable_path),
                                           "-InfoBasePath", str(self.root / "Копия 1С"), "-UserName", "Демо Файловая"])
        self.cli("init", "remote", "--json", "--skills-dir", "Навыки 1С")
        args = json.loads((self.root / "received.json").read_text(encoding="utf-8"))
        self.assertEqual(args[:6], ["-InfoBaseServer", "test:1541", "-InfoBaseRef", "Учётная база",
                                    "-UserName", "Демо"])

    def test_merge_platform_selection_and_designer_call_without_launching_1c(self):
        from types import SimpleNamespace

        def fake_ibcmd(command, **options):
            folder = options["cwd"]
            self.assertEqual(command[0], str(ibcmd))
            self.assertIn(f"--import={staging}", command)
            self.assertNotIn("-UserName", command)
            (folder / "donor/1Cv8.1CD").touch()
            return subprocess.CompletedProcess(command, 0)

        def fake_dump(folder, donor, directory, skill, arguments):
            self.assertEqual(skill, "db-dump-cf")
            self.assertEqual(donor, {"path": str(folder / "donor"), "v8path": str(ibcmd)})
            Path(arguments[arguments.index("-OutputFile") + 1]).write_bytes(b"synthetic")

        def fake_designer(executable, arguments):
            self.assertEqual(executable, str(designer))
            self.assertEqual(arguments[:3], ["DESIGNER", "/S", '"srv:1541/Тестовая копия"'])
            self.assertIn("/MergeCfg", arguments)
            self.assertIn('"' + str(folder / "source.cf") + '"', arguments)
            self.assertNotIn("/UpdateDBCfg", arguments)
            (folder / "merge.log").touch()
            return subprocess.CompletedProcess(arguments, 0)

        skills = {
            "resolve_v8path": lambda path, db: path,
            "quote_text": lambda value: f'"{value}"',
            "resolve_secret": str,
            "SecretError": ValueError,
            "reject_secret_user": lambda *_: None,
            "secure_command_line_enabled": lambda _: False,
            "build_platform_launch": lambda path, command, *args: {"arguments": command},
            "run_v8": fake_designer,
            "remove_platform_launch": lambda launch: None,
        }
        for system, suffix in (("nt", ".exe"), ("posix", "")):
            with self.subTest(system=system):
                folder = self.root / f"Тест обмена {system}"
                staging = folder / "Снимок XML"
                staging.mkdir(parents=True)
                designer = folder / ("1cv8" + suffix)
                ibcmd = folder / ("ibcmd" + suffix)
                designer.touch()
                ibcmd.touch()
                db = {"type": "server", "server": "srv:1541", "ref": "Тестовая копия", "v8path": str(designer)}
                namespace = sync["prepare_merge"].__globals__
                with patch.dict(namespace, skill_script=lambda *_: folder / "stub.py", run_database_skill=fake_dump,
                                os=SimpleNamespace(name=system)), patch.object(runpy, "run_path", return_value=skills), \
                        patch.object(subprocess, "run", side_effect=fake_ibcmd):
                    merge = sync["prepare_merge"](self.root, db, staging, None)
                    merge(["Catalog.New"], [])
                self.assertTrue((folder / "settings.xml").is_file())

    def test_platform_arguments_and_git_paths_on_windows_and_posix(self):
        from pathlib import PureWindowsPath, PurePosixPath

        for style, directory, executable in (
            (PureWindowsPath, r"C:\Program Files\Платформа 1С\bin", "1cv8.exe"),
            (PureWindowsPath, r"\\файлы\Базы и программы\bin", "1cv8.exe"),
            (PurePosixPath, "/opt/1cv8/Тестовая версия", "1cv8"),
            (PurePosixPath, "/Applications/Платформа 1С.app/Contents/MacOS", "1cv8"),
        ):
            designer = style(directory) / executable
            source = style(directory) / "Проект с пробелами"
            db = {"v8path": str(designer), "server": "srv", "ref": "Тестовая база"}
            with self.subTest(directory=directory), patch.dict(sync["connection_arguments"].__globals__,
                                                               configured_path=lambda root, value: style(value)):
                args = sync["connection_arguments"](db, source)
                self.assertEqual(args[:2], ["-V8Path", str(designer)])
                self.assertEqual(args[2:], ["-InfoBaseServer", "srv", "-InfoBaseRef", "Тестовая база"])
                self.assertEqual((source / "src" / "Моя база").relative_to(source).as_posix(), "src/Моя база")

    def test_unix_launcher_from_outside_and_windows_script_path(self):
        directory = self.root / "Программы 1С"
        repository = SCRIPT.parents[1]
        shutil.copytree(repository / "scripts", directory / "scripts", ignore=shutil.ignore_patterns("tests", "__pycache__"))
        for launcher in ("1c-sync", "1c-sync.command", "1c-sync.cmd"):
            shutil.copy2(repository / launcher, directory / launcher)
        if os.name == "nt":
            launchers = [["cmd", "/c", str(directory / "1c-sync.cmd")]]
        else:
            launchers = [["sh", str(directory / name)] for name in ("1c-sync", "1c-sync.command")]
        for launcher in launchers:
            result = subprocess.run([*launcher, "status", "--project", str(self.root), "test", "--json"],
                                    cwd=self.root, capture_output=True, encoding="utf-8", timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["database"], "test")
        self.assertIn('"%~dp0scripts\\1c-sync.py" %*', (directory / "1c-sync.cmd").read_text(encoding="ascii"))
        self.assertNotIn(b"\r", (directory / "1c-sync").read_bytes())


class MergeTests(GitRepositoryTestCase):
    def config(self, *catalogs, prop=""):
        entries = "".join(f"<Catalog>{item}</Catalog>" for item in catalogs)
        self.write("src/cf/Configuration.xml", (
            f"<MD><Configuration><Properties>{prop}</Properties>"
            f"<ChildObjects>{entries}</ChildObjects></Configuration></MD>").encode())

    def catalog(self, name, uid):
        self.write(f"src/cf/Catalogs/{name}.xml", (
            f'<MD><Catalog uuid="{uid}"><Properties><Name>{name}</Name></Properties></Catalog></MD>').encode())
        self.write(f"src/cf/Catalogs/{name}/Ext/ObjectModule.bsl", b"module")

    def setUp(self):
        super().setUp()
        self.config("Old")
        self.catalog("Old", "uuid-1")
        self.save_base(self.commit("old catalog"))

    def plan(self):
        return json.loads(self.cli("plan", "test", "--json").stdout)

    def test_standard_attributes_checked_before_and_after_commit(self):
        self.catalog("New", "uuid-2")
        self.config("Old", "New")
        for stage in (False, True):
            if stage:
                self.git("add", "src/cf")
            report = json.loads(self.cli("status", "test", "--json").stdout)
            notices = [w for w in report["warnings"] if "StandardAttributes" in w]
            self.assertEqual(len(notices), 1)
            self.assertIn("Catalogs/New.xml", notices[0])
            self.assertIn("Description", notices[0])
        self.commit("add catalog without attributes")
        self.assertIn("StandardAttributes", self.cli("plan", "test").stdout)
        self.assertTrue(any("New.xml" in w for w in self.plan()["warnings"]))
        self.config()
        self.git("rm", "-r", "src/cf/Catalogs")
        self.commit("remove catalogs")
        self.assertFalse(any("StandardAttributes" in w for w in self.plan()["warnings"]))

    def test_new_section_in_existing_object_is_checked_in_status_and_plan(self):
        path = "src/cf/Catalogs/Old.xml"
        current = (self.root / path).read_bytes()
        section = (b"<ChildObjects><TabularSection><Properties><Name>Lines</Name>"
                   b"</Properties></TabularSection></ChildObjects>")
        self.write(path, current.replace(b"</Catalog>", section + b"</Catalog>"))
        status = json.loads(self.cli("status", "test", "--json").stdout)
        self.commit("add table without LineNumber")
        plan = self.plan()
        self.assertIsNone(plan["merge"])
        self.assertEqual(plan["load_files"], ["Catalogs/Old.xml"])
        for check in (status, plan):
            message, = [w for w in check["warnings"] if "StandardAttributes" in w]
            self.assertIn("Lines", message)
            self.assertIn("LineNumber", message)
            self.assertNotIn("Description", message)

    def test_clearing_last_predefined_item_uses_temporary_file_only(self):
        part = "Catalogs/Old/Ext/Predefined.xml"
        path = self.root / "src/cf" / part
        header = (b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8"?>\r\n'
                  b'<PredefinedData xmlns="http://v8.1c.ru/8.3/xcf/predef" '
                  b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
                  b'xsi:type="CatalogPredefinedItems" version="2.20">')
        original = header + b'\r\n\t<Item id="123"><Name>One</Name></Item>\r\n</PredefinedData>'
        self.write(f"src/cf/{part}", original)
        base = self.commit("first predefined item")
        add = self.plan()
        self.assertFalse(add["merge"])
        self.assertEqual(add["load_files"], [part])
        self.save_base(base)
        path.unlink()
        self.commit("remove last item")
        plan = self.plan()
        self.assertEqual(plan["clear_predefined"], [part])
        self.assertTrue(plan["deletion_verdicts"][0]["applied"])
        self.assertEqual(plan["load_files"], [part])
        self.cli("plan", "test", "--list-file", "list.txt", code=2)
        self.assertFalse((self.root / "list.txt").exists())

        def load(root, database, skills_dir, skill, arguments):
            self.assertEqual(skill, "db-load-xml")
            self.assertIn("Partial", arguments)
            staging = Path(arguments[arguments.index("-ConfigDir") + 1])
            self.assertEqual((staging / part).read_bytes(), header + b"\r\n</PredefinedData>")
            self.assertFalse(path.exists())

        head = sync["committed_config"](self.root, plan["head"], plan["configSrc"])
        args = sync["build_parser"]().parse_args(["load", "test", "--apply", "--json"])
        with patch.dict(sync["apply_load"].__globals__, run_database_skill=load):
            sync["apply_load"](self.root, plan, head, {}, args, sync["partial_load_list"](plan))
        self.assertNotIn(part, head)
        self.assertFalse(path.exists())
        self.assertFalse(self.git("status", "--short"))

    def test_removing_owner_with_predefined_items_needs_only_merge(self):
        self.write("src/cf/Catalogs/Old/Ext/Predefined.xml", b"owner-specific data")
        self.save_base(self.commit("with predefined items"))
        self.config()
        self.git("rm", "-r", "src/cf/Catalogs")
        self.commit("remove owner with predefined data")
        plan = self.plan()
        self.assertEqual(plan["merge"]["delete"], ["Catalog.Old"])
        self.assertFalse(plan["clear_predefined"])
        self.assertFalse(plan["load_files"])

    def test_predefined_clear_rejects_wrong_owner_format_or_unexpected_content(self):
        file = "Catalogs/Old/Ext/Predefined.xml"
        header = (b'<?xml version="1.0"?><PredefinedData xmlns="http://v8.1c.ru/8.3/xcf/predef" '
                  b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
                  b'xsi:type="CatalogPredefinedItems" version="2.20">')
        data = header + b'<Item id="1"/></PredefinedData>'
        for value in (b"bad xml", data.replace(b"2.20", b"2.21"), data.replace(b"Catalog", b"CalculationType"),
                      data.replace(b"<Item", b"<Extra")):
            with self.subTest(value=value), self.assertRaises(sync["SyncError"]):
                sync["empty_predefined"](file, value)

    def test_catalog_with_module_and_child_files_is_one_merge(self):
        self.catalog("New", "uuid-2")
        self.write("src/cf/Catalogs/New/Forms/Item.xml", b"form")
        self.config("Old", "New")
        self.commit("add catalog and form")
        plan = self.plan()
        self.assertEqual(plan["merge"], {"add": ["Catalog.New"], "delete": []})
        self.assertEqual(plan["load_files"], [])
        self.assertIn("/MergeCfg", self.cli("plan", "test").stdout)
        self.cli("plan", "test", "--list-file", "list.txt", code=2)
        self.assertFalse((self.root / "list.txt").exists())
        self.assertIsNone(json.loads(self.cli("plan", "test", "--format", "Plain", "--json").stdout)["merge"])

    def test_deleted_subtree_does_not_require_partial_deletion(self):
        self.config()
        self.git("rm", "-r", "src/cf/Catalogs")
        self.commit("delete catalog")
        plan = self.plan()
        self.assertEqual(plan["merge"], {"add": [], "delete": ["Catalog.Old"]})
        self.assertEqual(plan["load_files"], [])
        self.assertEqual(plan["deletion_verdicts"], [])
        self.assertEqual(sync["partial_load_list"](plan), b"")

    def test_renamed_object_or_other_root_changes_are_blocked(self):
        self.config("New")
        self.git("rm", "-r", "src/cf/Catalogs")
        self.catalog("New", "uuid-1")
        self.commit("rename with same UUID")
        self.assertIsNone(self.plan()["merge"])
        self.cli("load", "test", "--apply", code=2)
        self.config("New", prop="<Version>3</Version>")
        self.commit("also change version")
        plan = self.plan()
        self.assertIsNone(plan["merge"])
        self.assertEqual(plan["configuration_summary"]["properties"], ["Version"])
        self.assertIn("Configuration.xml", self.cli("load", "test", "--apply", code=2).stderr)

    def test_mixed_load_separates_existing_xml_and_checks_all_steps(self):
        self.config("New")
        self.git("rm", "-r", "src/cf/Catalogs")
        self.catalog("New", "uuid-2")
        self.write("src/cf/CommonModules/Existing.xml", b"new value")
        self.commit("add, edit, delete")
        plan = self.plan()
        self.assertEqual(plan["merge"], {"add": ["Catalog.New"], "delete": ["Catalog.Old"]})
        self.assertEqual(plan["load_files"], ["CommonModules/Existing.xml"])
        events = []

        def prepare(root, database, staging, skills_dir):
            self.assertIn(b"New", (staging / "Configuration.xml").read_bytes())
            self.assertFalse((staging / "Catalogs/Old.xml").exists())
            return lambda added, removed: events.append((added, removed))

        def load(root, database, skills_dir, skill, args):
            self.assertEqual(skill, "db-load-xml")
            self.assertEqual(args[args.index("-Mode") + 1], "Partial")
            self.assertNotIn("-UpdateDB", args)
            events.append(Path(args[args.index("-ListFile") + 1]).read_text(encoding="utf-8-sig").splitlines())

        head = sync["committed_config"](self.root, plan["head"], plan["configSrc"])
        args = sync["build_parser"]().parse_args(["load", "test", "--apply", "--json"])
        with patch.dict(sync["apply_load"].__globals__, prepare_merge=prepare, run_database_skill=load):
            sync["apply_load"](self.root, plan, head, {}, args, sync["partial_load_list"](plan))
        self.assertEqual(events, [(["Catalog.New"], []), ["CommonModules/Existing.xml"], ([], ["Catalog.Old"])])

    def test_merge_preview_and_failed_verification_preserve_baseline(self):
        self.catalog("New", "uuid-2")
        self.config("Old", "New")
        head = self.commit("add catalog")
        state = self.root / ".sync/state.json"
        previous = state.read_bytes()
        plan = self.plan()
        before = sync["committed_config"](self.root, plan["base"], plan["configSrc"])
        after = sync["committed_config"](self.root, head, plan["configSrc"])
        database = self.project["databases"][0]
        events = []

        def run(*options):
            args = sync["build_parser"]().parse_args(["load", "test", "--json", *options])
            args.project_snapshot = self.project
            output = io.StringIO()
            with redirect_stdout(output):
                code = sync["load_command"](self.root, database, args)
            return code, json.loads(output.getvalue())

        def prepare(root, db, staging, skills_dir):
            events.append(staging)
            return lambda added, removed: events.append(added)

        values = iter([before, before, before, before, before, before, after])
        with patch.dict(sync["load_command"].__globals__, prepare_merge=prepare,
                        checked_dump=lambda *_: next(values)):
            code, preview = run()
            self.assertEqual(code, 0)
            self.assertTrue(preview["preview"])
            self.assertFalse(events)
            code, mismatch = run("--apply")
            self.assertEqual(code, 1)
            self.assertFalse(mismatch["verified"])
            self.assertEqual(state.read_bytes(), previous)
            self.assertEqual(events[1], ["Catalog.New"])
            self.assertFalse(events[0].exists())
            code, verified = run("--apply")
            self.assertEqual(code, 0)
            self.assertTrue(verified["verified"])
        self.assertEqual(sync["database_state"](self.root, "test")["commit"], head)

    def test_rejects_missing_object_metadata_or_changed_child_order(self):
        self.config("Old", "Ghost")
        self.commit("missing descriptor")
        self.assertIsNone(self.plan()["merge"])
        self.assertIn("Configuration.xml", self.cli("load", "test", "--apply", code=2).stderr)
        before = b"<MD><Configuration><ChildObjects><Catalog>A</Catalog><Catalog>B</Catalog>"
        after = b"<MD><Configuration><ChildObjects><Catalog>B</Catalog><Catalog>C</Catalog><Catalog>A</Catalog>"
        close = b"</ChildObjects></Configuration></MD>"
        self.assertFalse(sync["membership_only"](before + close, after + close))

    def test_settings_deny_unselected_changes_and_scope_deletion(self):
        for added, deleted, key in [(["Catalog.New"], [], "fullNameInSecondConfiguration"),
                                    ([], ["Catalog.Old"], "fullName")]:
            tree = ET.fromstring(sync["merge_settings"](added, deleted))
            self.assertEqual(tree.findtext("{*}Parameters/{*}AllowMainConfigurationObjectDeletion"),
                             str(bool(deleted)).lower())
            self.assertEqual(tree.findtext("{*}Objects/{*}Configuration/{*}MergeRule"), "DoNotMerge")
            obj, = tree.findall("{*}Objects/{*}Object")
            self.assertEqual(obj.attrib, {key: (added or deleted)[0]})
            self.assertEqual(obj.findtext("{*}MergeRule"), "GetFromSecondConfiguration")
        with self.assertRaises(sync["SyncError"]):
            sync["merge_settings"]([], [])


class RepositoryTests(GitRepositoryTestCase):
    def test_init_matches_committed_snapshot_normalizing_text_and_preserves_other_state(self):
        sync["save_database_state"](self.root, "other", {"commit": self.first, "custom": 42})
        sync["save_database_state"](self.root, "test", {"commit": self.first, "custom": 100})
        dump = self.dump()
        self.write("dump/Configuration.xml", b"\xef\xbb\xbf<MD><Configuration/></MD>\r\n")
        self.write("dump/ConfigDumpInfo.xml", b"ignore contents")
        self.write("src/cf/.DS_Store", b"local junk")
        result = self.cli("init", "test-alias", "--dump-dir", dump, "--json")
        self.assertTrue(json.loads(result.stdout)["matched"])
        state = sync["read_state"](self.root)
        self.assertEqual(state["databases"]["test"]["commit"], self.first)
        self.assertEqual(state["databases"]["test"]["custom"], 100)
        self.assertNotIn("test-alias", state["databases"])
        self.assertEqual(state["databases"]["other"]["custom"], 42)

    def test_init_refuses_to_record_head_if_dump_only_matches_worktree(self):
        self.save_base()
        state = (self.root / ".sync/state.json").read_bytes()
        self.write("src/cf/Catalogs/Old.xml", b"new content")
        result = self.cli("init", "test", "--dump-dir", self.dump(), "--json", code=1)
        self.assertEqual(json.loads(result.stdout)["differences"]["HEAD"]["modified"], ["Catalogs/Old.xml"])
        self.assertEqual((self.root / ".sync/state.json").read_bytes(), state)

    def test_init_checks_worktree_and_preserves_binary_differences(self):
        dump = self.dump()
        self.write("dump/binary.bin", b"\0\n")
        self.write("src/cf/Catalogs/Old.xml", b"other content")
        result = self.cli("init", "--dump-dir", dump, "--json", code=1)
        differences = json.loads(result.stdout)["differences"]
        self.assertEqual(differences["HEAD"]["modified"], ["binary.bin"])
        self.assertEqual(differences["src/cf"]["modified"], ["Catalogs/Old.xml", "binary.bin"])
        self.assertFalse((self.root / ".sync/state.json").exists())

    def test_nested_layout_cyrillic_status_and_branch_default(self):
        nested_script = self.root / "scripts" / "variant" / "1c-sync.py"
        self.write(str(nested_script.relative_to(self.root)), SCRIPT.read_bytes())
        self.save_base()
        self.git("mv", "src/cf/Catalogs/Old.xml", "src/cf/Catalogs/Справочник.xml")
        result = self.cli("status", "--json", cwd=nested_script.parent, script=nested_script)
        status = json.loads(result.stdout)
        self.assertTrue(status["config_dirty"])
        self.assertIn({"status": "R ", "paths": ["src/cf/Catalogs/Old.xml", "src/cf/Catalogs/Справочник.xml"]},
                      status["working_tree_changes"])
        self.assertEqual(status["pending"], 0)
        self.git("switch", "-qc", "feature/test")
        self.assertEqual(json.loads(self.cli("status", "--json").stdout)["database"], "other")
        self.assertEqual(sync["resolve_database"](self.root, "test")["v8path"], "platform")

    def test_plan_compares_two_trees_after_switch_and_ignores_uncommitted_content(self):
        self.git("switch", "-qc", "feature")
        self.write("src/cf/Catalogs/Feature.xml", b"feature")
        self.save_base(self.commit("feature"))
        self.git("switch", "-q", "main")
        self.git("mv", "src/cf/Catalogs/Old.xml", "src/cf/Catalogs/New.xml")
        self.write("src/cf/ConfigDumpInfo.xml", b"different")
        self.commit("rename on main")
        self.write("src/cf/Catalogs/Uncommitted.xml", b"local")
        plan = json.loads(self.cli("plan", "test", "--json").stdout)
        self.assertEqual(plan["renamed"], [{"from": "Catalogs/Old.xml", "to": "Catalogs/New.xml"}])
        self.assertEqual(plan["deleted"], ["Catalogs/Feature.xml"])
        self.assertEqual(plan["count"], 2)
        self.assertTrue(plan["config_dirty"])

    def test_status_and_plan_detect_reassigned_database(self):
        sync["save_database_state"](self.root, "test", {"commit": self.first, "infobase": "/old/base"})
        result = json.loads(self.cli("status", "test", "--json").stdout)
        self.assertIsNone(result["pending"])
        self.assertFalse(result["compatible"])
        self.assertIn("infobase", self.cli("plan", "test", code=2).stderr)

    def test_configuration_and_deletion_verdicts_use_committed_owner(self):
        try:
            sync["skill_script"]("db-load-git")
        except sync["SyncError"]:
            self.skipTest("db-load-git is not installed")
        owner = b"<MD><Configuration><ChildObjects>\n  <Catalog>Old</Catalog>\n</ChildObjects></Configuration></MD>"
        self.write("src/cf/Configuration.xml", owner)
        self.save_base(self.commit("include catalog"))
        self.write("src/cf/Configuration.xml", owner.replace(b"  <Catalog>Old</Catalog>\n", b""))
        (self.root / "src/cf/Catalogs/Old.xml").unlink()
        self.commit("remove catalog")
        self.write("src/cf/Configuration.xml", owner)
        plan = json.loads(self.cli("plan", "test", "--json").stdout)
        self.assertTrue(plan["configuration_changed"])
        self.assertEqual(plan["configuration_summary"]["removed_objects"], ["Catalog.Old"])
        self.assertEqual(plan["load_files"], ["Configuration.xml"])
        self.assertTrue(plan["deletion_verdicts"][0]["applied"])
        plain = json.loads(self.cli("plan", "test", "--format", "Plain", "--json").stdout)
        self.assertFalse(plain["deletion_verdicts"][0]["applied"])

    def test_real_merge_squash_rebase_and_unrelated_commits(self):
        for operation in ("merge", "squash", "rebase", "orphan"):
            with self.subTest(operation=operation):
                self.git("switch", "-qc", operation + "-base", self.first)
                self.write(f"src/cf/{operation}-base.xml", b"base work")
                base = self.commit(operation + " base")
                self.git("switch", "-qc", operation + "-target", self.first)
                self.write(f"src/cf/{operation}-target.xml", b"target work")
                self.commit(operation + " target")
                if operation == "merge":
                    self.git("merge", "--no-ff", "--no-edit", base)
                elif operation == "squash":
                    self.git("merge", "--squash", base)
                    self.commit("squashed base work")
                elif operation == "rebase":
                    target_branch = self.git("branch", "--show-current")
                    self.git("switch", "-q", operation + "-base")
                    self.git("rebase", target_branch)
                    self.assertNotEqual(base, self.git("rev-parse", "HEAD^"))
                else:
                    self.git("switch", "--orphan", "unrelated")
                    self.write(f"src/cf/{operation}-target.xml", b"target work")
                    self.commit("unrelated tree")
                self.save_base(base)
                plan = json.loads(self.cli("plan", "test", "--json").stdout)
                self.assertEqual(plan["added"], [f"{operation}-target.xml"])
                self.assertEqual(any("общего предка" in w for w in plan["warnings"]), operation == "orphan")
                if operation != "orphan":
                    self.assertFalse(plan["deleted"])

    def test_plan_reuses_skill_helpers_and_writes_bom_list(self):
        try:
            skill = sync["skill_script"]("db-load-git")
        except sync["SyncError"]:
            self.skipTest("db-load-git is not installed")
        self.write("src/cf/Catalogs/Old/Ext/First.bsl", b"old code")
        self.write("src/cf/Catalogs/Old/Ext/Second.bsl", b"other code")
        self.save_base(self.commit("add modules"))
        self.write("src/cf/Catalogs/Old/Ext/First.bsl", b"new code")
        self.commit("modify module")
        args = ("plan", "test", "--skills-dir", str(skill.parents[2]), "--json")
        result = self.cli(*args, "--list-file", "load.txt")
        expected = ["Catalogs/Old.xml", "Catalogs/Old/Ext/First.bsl", "Catalogs/Old/Ext/Second.bsl"]
        self.assertEqual(json.loads(result.stdout)["load_files"], expected)
        self.assertEqual((self.root / "load.txt").read_bytes(), ("\n".join(expected) + "\n").encode("utf-8-sig"))
        (self.root / "src/cf/Catalogs/Old/Ext/First.bsl").unlink()
        self.commit("remove module")
        result = self.cli(*args)
        self.assertFalse(json.loads(result.stdout)["deletion_verdicts"][0]["applied"])
        self.assertIn("частичной загрузки", self.cli(*args, "--list-file", "blocked.txt", code=2).stderr)
        self.assertFalse((self.root / "blocked.txt").exists())

    def test_init_uses_skill_and_project_platform_in_temporary_directory(self):
        self.write("base/1Cv8.1CD", b"")
        source = self.root / "src/cf"
        script = f"""
from pathlib import Path
import shutil
import sys

def arg(name):
    return sys.argv[sys.argv.index(name) + 1]

assert arg('-Mode') == 'Full'
assert Path(arg('-V8Path')) == Path({str(self.root / 'platform')!r})
assert Path(arg('-InfoBasePath')) == Path({str(self.root / 'base')!r})
destination = Path(arg('-ConfigDir'))
assert not any(destination.iterdir())
assert destination != Path({str(source)!r})
shutil.copytree({str(source)!r}, destination, dirs_exist_ok=True)
print('fake dump completed')
"""
        self.write("skills/db-dump-xml/scripts/db-dump-xml.py", script.encode())
        result = self.cli("init", "test", "--skills-dir", "skills", "--json")
        self.assertTrue(json.loads(result.stdout)["matched"])
        self.assertIn("fake dump completed", result.stderr)

    def test_init_checks_head_before_dump(self):
        self.git("switch", "--orphan", "unborn")
        with patch.dict(sync["init_command"].__globals__, dump_database=lambda *_: self.fail("dump called")):
            args = sync["build_parser"]().parse_args(["init", "test"])
            with self.assertRaises(sync["SyncError"]), redirect_stdout(io.StringIO()):
                sync["init_command"](self.root, self.project["databases"][0], args)


class SyncCommandTests(GitRepositoryTestCase):
    def setUp(self):
        super().setUp()
        self.save_base()
        self.write("base/1Cv8.1CD", b"")
        shutil.copytree(self.root / "src/cf", self.root / "base/configuration")
        self.write("skills/db-dump-xml/scripts/db-dump-xml.py", b"""
from pathlib import Path
import shutil
import sys

args = sys.argv[1:]
assert args[args.index('-Mode') + 1] == 'Full'
base = Path(args[args.index('-InfoBasePath') + 1])
output = Path(args[args.index('-ConfigDir') + 1])
assert output.is_dir() and not any(output.iterdir())
with (base / 'calls').open('a') as log:
    log.write('dump\\n')
shutil.copytree(base / 'configuration', output, dirs_exist_ok=True)
""")
        self.write("skills/db-load-xml/scripts/db-load-xml.py", b"""
from pathlib import Path
import shutil
import sys

args = sys.argv[1:]
mode = args[args.index('-Mode') + 1]
assert args[args.index('-Format') + 1] == 'Hierarchical'
assert '-UpdateDB' not in args
base = Path(args[args.index('-InfoBasePath') + 1])
source = Path(args[args.index('-ConfigDir') + 1])
assert source.resolve() != Path('src/cf').resolve()
if mode == 'Full':
    assert '-ListFile' not in args and '-Files' not in args
    assert (source / 'Configuration.xml').is_file()
    with (base / 'calls').open('a') as log:
        log.write('full-load\\n')
    if (base / 'load-error').exists():
        raise SystemExit(17)
    shutil.rmtree(base / 'configuration')
    shutil.copytree(source, base / 'configuration')
    if (base / 'wrong-result').exists():
        (base / 'configuration/Extra.xml').write_bytes(b'unexpected')
    raise SystemExit(0)

assert mode == 'Partial'
payload = Path(args[args.index('-ListFile') + 1]).read_bytes()
assert payload.startswith(b'\\xef\\xbb\\xbf')
names = payload.decode('utf-8-sig').splitlines()
assert names == ['Catalogs/Old.xml'], names
assert (source / 'Configuration.xml').is_file()
(source / 'ConfigDumpInfo.xml').write_bytes(b'changed by loader')
with (base / 'calls').open('a') as log:
    log.write('load\\n')
if (base / 'load-error').exists():
    raise SystemExit(17)
for name in names:
    content = (source / name).read_bytes()
    if (base / 'wrong-result').exists():
        content = b'bad result'
    (base / 'configuration' / name).write_bytes(content)
""")
        self.state_path = self.root / ".sync/state.json"
        self.before_state = self.state_path.read_bytes()

    def command(self, name, *args, code=0):
        return self.cli(name, "test", "--skills-dir", "skills", *args, code=code)

    def calls(self):
        log = self.root / "base/calls"
        return log.read_text().splitlines() if log.exists() else []

    def commit_object_change(self):
        self.write("src/cf/Catalogs/Old.xml", b"new content\n")
        self.git("add", "src/cf")
        self.git("commit", "-qm", "change committed object")
        return self.git("rev-parse", "HEAD")

    def menu(self, *answers):
        return self.cli("menu", "--skills-dir", "skills", answers=("test", *answers, "0"))

    def prepare_first_sync(self):
        self.state_path.unlink()
        self.write("base/configuration/OnlyIn1C.xml", b"local")
        self.write("src/cf/OnlyInGit.xml", b"committed")
        return self.commit_object_change()

    def test_first_sync_loads_full_head_and_verifies_before_saving_only_selected_base(self):
        head = self.prepare_first_sync()
        sync["save_database_state"](self.root, "other", {"commit": self.first, "custom": 42})
        self.enable_incremental()
        result = self.menu("2", "да", "да test")
        self.assertNotIn("Ошибка:", result.stderr)
        self.assertIn("Добавлены:\n  OnlyInGit.xml", result.stdout)
        self.assertIn("Удалены:\n  OnlyIn1C.xml", result.stdout)
        self.assertIn("да test", result.stdout)
        self.assertIn(head, result.stdout)
        self.assertIn("F7", result.stdout)
        self.assertEqual(self.calls(), ["Full", "getChanges", "full-load", "Full"])
        self.assertEqual(sync["tree_files"](self.root / "base/configuration"),
                         sync["tree_files"](self.root / "src/cf"))
        self.assertFalse(self.git("status", "--short", "--", "src/cf"))
        self.assertEqual(sync["database_state"](self.root, "test")["commit"], head)
        self.assertEqual(sync["database_state"](self.root, "other"), {"commit": self.first, "custom": 42})
        self.assertEqual(json.loads(self.command("plan", "--json").stdout)["count"], 0)

    def test_first_sync_requires_explicit_id_and_stays_read_only_outside_menu(self):
        self.prepare_first_sync()
        for answer in ("", "да", "да other"):
            preview = self.menu("init", "да", answer)
            self.assertIn("Запись отменена", preview.stdout)
        self.command("init", "--full", code=1)
        result = json.loads(self.command("init", "--json", code=1).stdout)
        self.assertFalse(result["matched"])
        self.command("init", "--dump-dir", "base/configuration", code=1)
        self.assertEqual(self.calls(), ["dump"] * 5)
        self.assertFalse(self.state_path.exists())
        self.assertTrue((self.root / "base/configuration/OnlyIn1C.xml").exists())

    def test_init_has_no_full_load_for_matches_existing_points_or_dirty_config(self):
        self.state_path.unlink()
        self.assertNotIn("Для записи введите", self.menu("2", "да").stdout)
        saved = self.state_path.read_bytes()
        self.commit_object_change()
        self.assertNotIn("Для записи введите", self.menu("2", "да").stdout)
        self.assertEqual(self.state_path.read_bytes(), saved)
        self.state_path.unlink()
        self.write("src/cf/Local.bsl", b"unfinished")
        dirty = self.menu("2", "да")
        self.assertIn("Local.bsl", dirty.stderr)
        self.assertNotIn("Для записи введите", dirty.stdout)
        self.assertEqual(self.calls(), ["dump"] * 3)
        self.assertFalse(self.state_path.exists())

    def test_first_sync_blocks_database_drift_before_full_load(self):
        self.prepare_first_sync()
        self.enable_incremental()
        self.write("base/drift", b"")
        error = self.menu("2", "да", "да test")
        self.assertIn("изменилась", error.stderr)
        self.assertEqual(self.calls(), ["Full", "getChanges"])
        self.assertFalse(self.state_path.exists())

    def test_first_sync_rechecks_project_and_branch_even_when_commit_stays_the_same(self):
        self.prepare_first_sync()
        args = sync["build_parser"]().parse_args(["init", "test", "--skills-dir", str(self.root / "skills")])
        args.interactive = True
        args.project_snapshot = self.project
        db = sync["select_database"](self.root, self.project, "test")

        def switch_branch(_):
            self.git("switch", "-qc", "another")
            return "да test"

        def change_connection(_):
            changed = {**self.project, "v8path": "different-platform"}
            self.write(".v8-project.json", json.dumps(changed).encode())
            return "да test"

        for confirm, reason in ((switch_branch, "Ветка"), (change_connection, "Настройки")):
            with patch.dict(sync["init_command"].__globals__, prompt=confirm), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(sync["SyncError"], reason):
                    sync["init_command"](self.root, db, args)
        self.assertEqual(self.calls(), ["dump", "dump"])
        self.assertFalse(self.state_path.exists())

    def test_first_sync_requires_successful_loader_and_matching_full_export(self):
        self.prepare_first_sync()
        self.write("base/load-error", b"")
        failed = self.menu("2", "да", "да test")
        self.assertIn("db-load-xml", failed.stderr)
        self.assertEqual(self.calls(), ["dump", "dump", "full-load"])
        self.assertFalse(self.state_path.exists())
        (self.root / "base/load-error").unlink()
        self.write("base/wrong-result", b"")
        mismatch = self.menu("2", "да", "да test")
        self.assertIn("Extra.xml", mismatch.stdout)
        self.assertEqual(self.calls()[-4:], ["dump", "dump", "full-load", "dump"])
        self.assertFalse(self.state_path.exists())

    def enable_incremental(self):
        """Синтетический Конфигуратор меняет только затронутые файлы в папке выгрузки."""
        self.write("skills/db-dump-xml/scripts/db-dump-xml.py", b"""
from hashlib import sha256
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

args = sys.argv[1:]
def arg(name):
    return args[args.index(name) + 1]

base = Path(arg('-InfoBasePath'))
source = base / 'configuration'
output = Path(arg('-ConfigDir'))
info = 'ConfigDumpInfo.xml'
report = '-getChanges' in args
mode = 'getChanges' if report else arg('-Mode')
with (base / 'calls').open('a') as log:
    log.write(mode + '\\n')
xml = ET.Element('ConfigDumpInfo', format='Hierarchical', version='2.20')
records = ET.SubElement(xml, 'ConfigVersions')
content = {p.relative_to(source).as_posix():p.read_bytes() for p in source.rglob('*') if p.is_file() and p.name != info}
for name in sorted(content):
    ET.SubElement(records, 'Metadata', id=sha256(name.encode()).hexdigest(), name=name,
                  configVersion=sha256(content[name]).hexdigest())
versions = ET.tostring(xml, encoding='utf-8')
if report:
    assert '-AdditionalV8Arguments' in args and '-Mode' not in args
    assert not list(output.iterdir())
    versions_path = Path(arg('-configDumpInfoForChanges'))
    assert versions_path.name == info and versions_path.is_file()
    before = versions_path.read_bytes()
    report_path = Path(arg('-getChanges'))
    if (base / 'probe-error').exists():
        raise SystemExit(15)
    if (base / 'probe-missing').exists():
        raise SystemExit(0)
    if (base / 'probe-full').exists():
        report_path.write_bytes(b'FullDump\\r\\n')
    elif (base / 'probe-empty').exists():
        report_path.write_bytes(b'')
    elif (base / 'drift').exists() or before != versions:
        report_path.write_bytes(b'Modified: Catalogs.Old\\n')
    else:
        report_path.write_bytes(b'\\xef\\xbb\\xbf')
    raise SystemExit(0)

if mode == 'Full':
    assert not list(output.iterdir())
elif mode == 'Changes':
    assert (output / info).is_file()
    assert (output / 'Configuration.xml').is_file()
    if (base / 'partial-error').exists():
        (output / 'HalfWritten.xml').write_bytes(b'partial')
        raise SystemExit(18)
else:
    raise AssertionError(mode)
for name, data in content.items():
    path = output / name
    if not path.is_file() or path.read_bytes() != data:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
(output / info).write_bytes(versions)
""")

    def snapshot_path(self):
        return next((self.root / ".sync/snapshots").glob("*/xml"))

    def test_incremental_load_uses_version_check_and_verifies_real_result(self):
        self.enable_incremental()
        self.command("init", "--json")
        self.assertTrue((self.snapshot_path() / "ConfigDumpInfo.xml").is_file())
        self.commit_object_change()
        self.menu("5", "да test")
        self.assertEqual(self.calls(), ["Full", "Changes", "getChanges", "load", "Changes"])
        self.assertEqual(sync["database_state"](self.root, "test")["commit"], self.git("rev-parse", "HEAD"))
        self.assertEqual((self.root / "src/cf/ConfigDumpInfo.xml").read_bytes(), b"initial")
        self.assertFalse(self.git("status", "--short", "--untracked-files=all", "--", ".sync"))
        self.assertEqual(self.git("ls-files", "--", ".sync"), "")

    def test_cache_survives_dump_commit_and_init_but_not_address_change(self):
        self.enable_incremental()
        self.write("base/configuration/Catalogs/Old.xml", b"from 1C\n")
        self.menu("6", "да test")
        self.git("add", "src/cf")
        self.git("commit", "-qm", "import")
        self.cli("status", "test", "--json")
        self.command("plan", "--json")
        self.assertEqual(self.calls(), ["Full", "getChanges"])
        self.command("init", "--json")
        self.assertEqual(self.calls(), ["Full", "getChanges", "Changes"])
        self.assertEqual((self.snapshot_path() / "Catalogs/Old.xml").read_bytes(), b"from 1C\n")
        self.command("init", "--full")
        self.assertEqual(self.calls()[-1], "Full")
        shutil.copytree(self.root / "base", self.root / "new-copy")
        (self.root / "new-copy/calls").unlink()
        self.project["databases"][0]["path"] = "new-copy"
        self.write(".v8-project.json", json.dumps(self.project).encode())
        self.command("init", "--json")
        self.assertEqual((self.root / "new-copy/calls").read_text().splitlines(), ["Full"])

    def test_compare_does_not_replace_baseline_or_lose_unselected_database_edits(self):
        self.enable_incremental()
        self.command("init")
        saved = self.state_path.read_bytes()
        self.write("base/configuration/Example.bsl", b"// one\n")
        self.write("base/configuration/Other.bsl", b"// two\n")
        result = json.loads(self.command("compare", "--take", "Other.bsl", "--apply", "--json").stdout)
        self.assertTrue(result["applied"])
        self.assertIn("Example.bsl", result["remaining"]["added"])
        self.assertFalse((self.root / "src/cf/Example.bsl").exists())
        self.assertTrue((self.snapshot_path() / "Example.bsl").is_file())
        self.assertEqual(self.state_path.read_bytes(), saved)
        self.assertEqual(self.calls(), ["Full", "Changes", "getChanges"])

    def test_changes_during_confirmation_stop_writes_in_either_direction(self):
        self.enable_incremental()
        self.write("base/configuration/Catalogs/Old.xml", b"from Designer\n")
        self.write("base/drift", b"")
        for answers in (("4", "1", "да test"), ("6", "да test")):
            result = self.menu(*answers)
            self.assertIn("изменилась", result.stderr)
            self.assertFalse(self.git("status", "--porcelain", "--", "src/cf"))
        self.write("base/configuration/Catalogs/Old.xml", b"Old content\n")
        self.commit_object_change()
        blocked = self.menu("5", "да test")
        self.assertIn("изменилась", blocked.stderr)
        self.assertEqual(self.calls(), ["Full", "getChanges", "Changes", "getChanges", "Changes", "getChanges"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_probe_errors_missing_report_and_full_dump_never_allow_recording(self):
        self.enable_incremental()
        self.commit_object_change()
        for event in ("probe-error", "probe-missing", "probe-full"):
            with self.subTest(event=event):
                flag = self.root / "base" / event
                flag.touch()
                result = self.menu("5", "да test")
                self.assertIn("Ошибка:", result.stderr)
                self.assertEqual(self.calls()[-1], "getChanges")
                self.assertNotIn("load", self.calls())
                self.assertEqual(self.state_path.read_bytes(), self.before_state)
                flag.unlink()
        self.command("load")
        self.assertEqual(self.calls()[-1], "Full")

    def test_failed_or_interrupted_increment_rebuilds_an_empty_directory(self):
        self.enable_incremental()
        self.command("init")
        self.write("base/partial-error", b"")
        self.command("init")
        self.assertEqual(self.calls(), ["Full", "Changes", "Full"])
        self.assertFalse((self.snapshot_path() / "HalfWritten.xml").exists())
        directory = self.snapshot_path()
        (directory.parent / "verified.sha256").unlink()
        (directory / "Crash.xml").write_bytes(b"partial")
        self.command("init")
        self.assertEqual(self.calls()[-1], "Full")
        self.assertFalse((self.snapshot_path() / "Crash.xml").exists())

    def test_snapshot_invalidated_by_local_damage_or_missing_service_file(self):
        self.enable_incremental()
        self.command("init")
        for file in ("Catalogs/Old.xml", "ConfigDumpInfo.xml", "Configuration.xml"):
            with self.subTest(file=file):
                (self.snapshot_path() / file).unlink()
                self.command("init")
                self.assertEqual(self.calls()[-1], "Full")
        (self.snapshot_path() / "Catalogs/Old.xml").write_bytes(b"tampered\n")
        self.command("init")
        self.assertEqual(self.calls(), ["Full"] * 5)

    def test_disappearing_metadata_drops_stale_xml_before_dump(self):
        self.enable_incremental()
        self.command("init")
        (self.root / "base/configuration/Catalogs/Old.xml").rename(self.root / "base/configuration/Catalogs/New.xml")
        result = json.loads(self.command("dump", "--apply", "--json").stdout)
        self.assertEqual(result["differences"]["deleted"], ["Catalogs/Old.xml"])
        self.assertEqual(result["differences"]["added"], ["Catalogs/New.xml"])
        self.assertFalse((self.root / "src/cf/Catalogs/Old.xml").exists())
        self.assertFalse((self.snapshot_path() / "Catalogs/Old.xml").exists())
        self.assertEqual(self.calls(), ["Full", "Changes", "Full", "getChanges"])

    def test_snapshot_is_separate_per_id_and_offline_init_leaves_it_alone(self):
        self.enable_incremental()
        self.command("init")
        first = self.snapshot_path()
        shutil.copytree(self.root / "base/configuration", self.root / "base2/configuration")
        self.write("base2/1Cv8.1CD", b"")
        self.cli("init", "other", "--skills-dir", "skills")
        self.assertEqual((self.root / "base2/calls").read_text().splitlines(), ["Full"])
        self.assertEqual(len(list((self.root / ".sync/snapshots").glob("*/xml"))), 2)
        (first / "Example.bsl").write_bytes(b"// private\n")
        self.command("init", "--dump-dir", self.dump())
        self.assertTrue((first / "Example.bsl").exists())
        self.assertEqual(self.calls(), ["Full"])

    def test_incremental_verification_rejects_unexpected_result_after_load(self):
        self.enable_incremental()
        self.commit_object_change()
        self.write("base/wrong-result", b"")
        result = json.loads(self.command("load", "--apply", "--json", code=1).stdout)
        self.assertFalse(result["verified"])
        self.assertEqual(self.calls(), ["Full", "getChanges", "load", "Changes"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_ibcmd_rechecks_snapshot_without_designer_arguments(self):
        self.enable_incremental()
        self.project["v8path"] = "Платформа/ibcmd.exe"
        self.write(".v8-project.json", json.dumps(self.project).encode())
        self.commit_object_change()
        self.command("load", "--apply", "--json")
        self.assertEqual(self.calls(), ["Full", "Changes", "load", "Changes"])

    def test_empty_report_allows_apply_and_automation_rejects_drift(self):
        self.enable_incremental()
        self.write("base/configuration/Catalogs/Old.xml", b"from 1C\n")
        self.write("base/drift", b"")
        blocked = self.command("dump", "--apply", "--json", code=2)
        self.assertIn("изменилась", blocked.stderr)
        self.assertEqual(self.git("status", "--short", "--", "src/cf"), "")
        (self.root / "base/drift").unlink()
        self.write("base/probe-empty", b"")
        self.assertTrue(json.loads(self.command("dump", "--apply", "--json").stdout)["applied"])
        self.assertEqual(self.calls(), ["Full", "getChanges", "Changes", "getChanges"])

    def test_link_inside_local_snapshot_blocks_update_of_other_files(self):
        self.enable_incremental()
        self.command("init")
        path = self.snapshot_path() / "Catalogs/Old.xml"
        path.unlink()
        try:
            path.symlink_to(self.root / "src/cf/Catalogs/Old.xml")
        except OSError:
            self.skipTest("Создание символьных ссылок недоступно")
        self.assertIn("ссылка", self.command("init", code=2).stderr.lower())
        self.assertEqual(self.calls(), ["Full"])
        self.assertEqual((self.root / "src/cf/Catalogs/Old.xml").read_bytes(), b"Old content\n")

    def test_menu_previews_and_cancels_load_then_confirms_only_active_id(self):
        head = self.commit_object_change()
        reviewed = self.menu("plan", "5", "", "load", "да other")
        self.assertIn("Catalogs/Old.xml", reviewed.stdout)
        self.assertIn("да test", reviewed.stdout)
        self.assertEqual(self.calls(), ["dump", "dump"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)
        result = self.menu("load", "да test")
        self.assertNotIn("Ошибка:", result.stderr)
        self.assertEqual(self.calls()[-4:], ["dump", "dump", "load", "dump"])
        self.assertEqual(sync["database_state"](self.root, "test")["commit"], head)

    def test_menu_dump_cancellation_apply_and_commit_followed_by_init(self):
        self.write("base/configuration/Catalogs/Old.xml", b"From 1C\n")
        (self.root / "base/configuration/binary.bin").unlink()
        result = self.menu("dump", "")
        self.assertIn("binary.bin", result.stdout)
        self.assertTrue((self.root / "src/cf/binary.bin").is_file())
        self.assertFalse(self.git("status", "--short", "--", "src/cf"))
        self.menu("6", "да test")
        self.assertFalse((self.root / "src/cf/binary.bin").exists())
        self.assertEqual((self.root / "src/cf/Catalogs/Old.xml").read_bytes(), b"From 1C\n")
        self.assertEqual(self.state_path.read_bytes(), self.before_state)
        self.git("add", "src/cf")
        self.git("commit", "-qm", "import")
        result = self.menu("init", "", "init", "да", "status")
        self.assertNotIn("Ошибка:", result.stderr)
        self.assertEqual(sync["database_state"](self.root, "test")["commit"], self.git("rev-parse", "HEAD"))

    def test_menu_rechecks_export_before_writing_files(self):
        self.write("base/configuration/Catalogs/Old.xml", b"preview")
        fake = self.root / "skills/db-dump-xml/scripts/db-dump-xml.py"
        with fake.open("ab") as stream:
            stream.write(b"\n(base / 'configuration/Catalogs/Old.xml').write_bytes(b'drift')\n")
        result = self.menu("dump", "да test")
        self.assertIn("изменилась", result.stderr)
        self.assertEqual(self.calls(), ["dump", "dump"])
        self.assertFalse(self.git("status", "--short", "--", "src/cf"))

    def test_apply_rechecks_legacy_export_when_versions_are_unavailable(self):
        self.commit_object_change()
        fake = self.root / "skills/db-dump-xml/scripts/db-dump-xml.py"
        with fake.open("ab") as stream:
            stream.write(b"\n(base / 'configuration/Catalogs/Old.xml').write_bytes(b'drift')\n")
        result = self.command("load", "--apply", code=2)
        self.assertIn("изменилась", result.stderr)
        self.assertEqual(self.calls(), ["dump", "dump"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_menu_never_offers_apply_on_mismatch_or_dirty_files(self):
        self.commit_object_change()
        self.write("base/configuration/Catalogs/Old.xml", b"independent changes")
        result = self.menu("load", "да test")
        self.assertNotIn("Для записи введите", result.stdout)
        self.assertIn("Old.xml", result.stdout)
        self.write("src/cf/Правки.xml", b"local")
        result = self.menu("load", "да test")
        self.assertIn("Правки.xml", result.stderr)
        self.assertEqual(self.calls(), ["dump"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_load_preview_and_apply_verify_and_record_head(self):
        head = self.commit_object_change()
        preview = json.loads(self.command("load", "--json").stdout)
        self.assertTrue(preview["preview"])
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["load_files"], ["Catalogs/Old.xml"])
        self.assertEqual(self.calls(), ["dump"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

        result = json.loads(self.command("load", "--apply", "--json").stdout)
        self.assertTrue(result["applied"])
        self.assertTrue(result["verified"])
        self.assertEqual(self.calls(), ["dump", "dump", "dump", "load", "dump"])
        self.assertEqual(sync["database_state"](self.root, "test")["commit"], head)
        self.assertEqual((self.root / "src/cf/ConfigDumpInfo.xml").read_bytes(), b"initial")
        self.assertEqual(self.git("status", "--porcelain", "--", "src/cf"), "")

    def test_load_blocks_actual_database_drift(self):
        self.commit_object_change()
        self.write("base/configuration/Catalogs/Old.xml", b"changed in configurator")
        result = json.loads(self.command("load", "--apply", "--json", code=1).stdout)
        self.assertFalse(result["applied"])
        self.assertEqual(result["differences"]["modified"], ["Catalogs/Old.xml"])
        self.assertEqual(self.calls(), ["dump"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_non_configuration_commit_does_not_require_a_load(self):
        self.write("README.md", b"documentation")
        self.git("add", "README.md")
        self.git("commit", "-qm", "documentation only")
        dump = json.loads(self.command("dump", "--json").stdout)
        self.assertFalse(any(dump["differences"].values()))
        result = json.loads(self.command("load", "--apply", "--json").stdout)
        self.assertFalse(result["applied"])
        self.assertTrue(result["verified"])
        self.assertEqual(self.calls(), ["dump"] * 3)
        self.assertEqual(sync["database_state"](self.root, "test")["commit"], self.git("rev-parse", "HEAD"))

    def test_load_preserves_baseline_after_failed_or_unverified_load(self):
        self.commit_object_change()
        self.write("base/load-error", b"")
        self.assertIn("db-load-xml", self.command("load", "--apply", code=2).stderr)
        self.assertEqual(self.calls(), ["dump", "dump", "load"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

        (self.root / "base/load-error").unlink()
        self.write("base/wrong-result", b"")
        result = json.loads(self.command("load", "--apply", "--json", code=1).stdout)
        self.assertTrue(result["applied"])
        self.assertFalse(result["verified"])
        self.assertEqual(self.calls(), ["dump", "dump", "load", "dump", "dump", "load", "dump"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_load_blocks_configuration_xml_and_unassessed_deletions(self):
        self.write("src/cf/Configuration.xml", b"<MD><Configuration><Properties/></Configuration></MD>")
        self.git("commit", "-qam", "change configuration")
        self.assertIn("Configuration.xml", self.command("load", "--apply", code=2).stderr)
        self.git("checkout", self.first, "--", "src/cf/Configuration.xml")
        self.git("rm", "src/cf/Catalogs/Old.xml")
        self.git("commit", "-qm", "delete catalog")
        self.assertIn("удаления без оценки: Catalogs/Old.xml", self.command("load", "--apply", code=2).stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_both_commands_stop_on_dirty_config_before_accessing_database(self):
        self.write("src/cf/Catalogs/Local.xml", b"local")
        for name in ("load", "dump"):
            with self.subTest(name=name):
                result = self.command(name, "--apply", code=2)
                self.assertIn("Незакоммиченные изменения", result.stderr)
                self.assertIn("Catalogs/Local.xml", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_post_commit_only_runs_status_even_with_legacy_init_settings(self):
        hooks = self.root / ".git/hooks"
        hooks.mkdir(exist_ok=True)
        hook = hooks / "post-commit"
        shutil.copyfile(SCRIPT.parents[1] / "templates/post-commit", hook)
        hook.chmod(0o755)
        self.git("config", "--local", "core.hooksPath", str(hooks))
        app = SCRIPT.parents[1] / ("1c-sync.cmd" if os.name == "nt" else "1c-sync")
        self.git("config", "--local", "onecsync.executable", str(app))
        self.git("config", "--local", "onecsync.database", "test")
        self.git("config", "--local", "onecsync.initFor", "src/cf")
        self.git("switch", "-qc", "feature/different-default")

        def commit(file, data):
            self.write(file, data)
            self.git("add", "--", file)
            result = subprocess.run(["git", "commit", "-qm", "test post-commit"], cwd=self.root, timeout=30,
                                    capture_output=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(self.git("rev-parse", "HEAD"), result.stderr + result.stdout)
            self.assertIn("test", result.stderr + result.stdout)

        fake = self.root / "skills/db-dump-xml/scripts/db-dump-xml.py"
        with patch.dict(os.environ, CC_1C_SKILL_DB_DUMP_XML=str(fake)):
            commit("README.md", b"no XML changes")
            self.assertEqual(self.calls(), [])
            self.assertEqual(self.state_path.read_bytes(), self.before_state)
            commit("src/cf/Catalogs/Old.xml", b"only in Git\n")
            self.write("base/configuration/Catalogs/Old.xml", b"from designer\n")
            commit("src/cf/Catalogs/Old.xml", b"from designer\n")
            self.git("config", "--local", "onecsync.initFor", "always")
            commit("README.md", b"legacy setting")
            self.git("config", "--local", "--unset", "onecsync.initFor")
            commit("src/cf/Changed.xml", b"status only")
            self.assertEqual(self.calls(), [])
            self.assertEqual(self.state_path.read_bytes(), self.before_state)
            self.assertIsNone(sync["database_state"](self.root, "other"))

    def test_compare_shortcut_accepts_both_layouts_after_plan_and_in_menu(self):
        reviewed = self.menu("C", "с", "c", "С", "4", "compare")
        self.assertNotIn("Ошибка:", reviewed.stderr)
        self.assertEqual(self.calls(), ["dump"] * 6)
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_compare_full_export_after_deleted_branch_then_local_commit_and_init(self):
        self.git("switch", "-qc", "test/sync")
        module = "CommonModules/Помощник/Ext/Module.bsl"
        self.write(f"src/cf/{module}", b"// SYNC-TEST-1\n")
        self.write(f"base/configuration/{module}", b"// SYNC-TEST-1\n")
        self.git("add", "src/cf")
        self.git("commit", "-qm", "test comment")
        old = self.git("rev-parse", "HEAD")
        sync["save_database_state"](self.root, "test", {"commit": old, "branch": "test/sync"})
        self.git("switch", "-q", "main")
        self.git("branch", "-D", "test/sync")
        self.write("base/configuration/Catalogs/Old.xml", b"from designer\n")
        self.write("base/configuration/Catalogs/New.xml", b"new in designer\n")
        (self.root / "base/configuration/binary.bin").unlink()
        self.write("base/configuration/ConfigDumpInfo.xml", b"private")
        before = self.state_path.read_bytes()
        result = self.menu("3", "с", "д 1", "все", "да test")
        self.assertNotIn("Ошибка:", result.stderr)
        self.assertIn("4 (compare)", result.stdout)
        self.assertNotIn("6 (dump) для просмотра выгрузки", result.stdout)
        self.assertIn("test/sync", result.stdout)
        self.assertIn("Ветка", result.stdout)
        self.assertIn("УДАЛИТЬ", result.stdout)
        self.assertIn("После коммита", result.stdout)
        self.assertEqual(self.calls(), ["dump", "dump"])
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.first)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual((self.root / "src/cf/ConfigDumpInfo.xml").read_bytes(), b"initial")
        self.assertEqual(sync["tree_files"](self.root / "src/cf"), sync["tree_files"](self.root / "base/configuration"))
        self.git("add", "src/cf")
        self.git("commit", "-qm", "designer changes")
        self.assertTrue(json.loads(self.command("init", "--json").stdout)["matched"])
        status = json.loads(self.cli("status", "test", "--json").stdout)
        self.assertEqual(status["pending"], 0)
        self.assertEqual(status["warnings"], [])

    def test_compare_preview_and_selection_preserve_git_only_change(self):
        head = self.commit_object_change()
        self.write("base/configuration/Note.bsl", b"// new\n")
        self.write("base/configuration/Other.xml", b"added")
        self.write("base/configuration/Configuration.xml", b"<MD><Configuration name='test'/></MD>\n")
        preview = json.loads(self.command("compare", "--json", "--diff").stdout)
        self.assertEqual(preview["base"], self.first)
        self.assertEqual(preview["head"], head)
        self.assertFalse(preview["applied"])
        files = {f["path"]: f for f in preview["files"]}
        self.assertEqual(files["Catalogs/Old.xml"]["kind"], "git_only")
        self.assertEqual(files["Note.bsl"]["kind"], "database_only")
        self.assertIn("+// new", files["Note.bsl"]["diff"])
        self.assertFalse(self.git("status", "--porcelain", "--", "src/cf"))
        result = json.loads(self.command("compare", "--take", "Note.bsl", "--apply", "--json").stdout)
        self.assertTrue(result["applied"])
        self.assertEqual(result["differences"]["added"], ["Note.bsl"])
        self.assertEqual((self.root / "src/cf/Note.bsl").read_bytes(), b"// new\n")
        self.assertFalse((self.root / "src/cf/Other.xml").exists())
        self.assertEqual((self.root / "src/cf/Catalogs/Old.xml").read_bytes(), b"new content\n")
        self.assertEqual((self.root / "src/cf/Configuration.xml").read_bytes(), b"<MD><Configuration/></MD>\n")
        self.assertEqual(self.state_path.read_bytes(), self.before_state)
        self.assertEqual(self.calls(), ["dump"] * 3)

    def test_compare_via_dump_when_git_is_ahead_needs_explicit_selection(self):
        self.commit_object_change()
        self.write("base/configuration/New.xml", b"changed in 1C")
        result = self.menu("6", "д 2", "б", "да other", "6", "б", "да test")
        self.assertNotIn("Ошибка:", result.stderr)
        self.assertIn("Только в Git", result.stdout)
        self.assertIn("Только в 1С", result.stdout)
        self.assertIn("-Old content", result.stdout)
        self.assertIn("Запись отменена", result.stdout)
        self.assertIn("остаются различия", result.stdout)
        self.assertIn("Catalogs/Old.xml", result.stdout.split("остаются различия")[-1])
        self.assertEqual(self.calls(), ["dump"] * 3)
        self.assertEqual((self.root / "src/cf/New.xml").read_bytes(), b"changed in 1C")
        self.assertEqual((self.root / "src/cf/Catalogs/Old.xml").read_bytes(), b"new content\n")
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_compare_merges_independent_edits_in_one_module_and_preserves_encoding(self):
        name = "CommonModules/Test/Ext/Module.bsl"
        baseline = "// SYNC-TEST-1\nА = 1;\nБ = 2;\nВ = 3;\nГ = 4;\n"
        self.write("src/cf/" + name, baseline.encode())
        self.git("add", "src/cf")
        self.git("commit", "-qm", "base module")
        self.save_base(self.git("rev-parse", "HEAD"))
        before = self.state_path.read_bytes()
        git = baseline.split("\n", 1)[1].replace("\n", "\r\n")
        self.write("src/cf/" + name, git.encode("utf-8-sig"))
        self.git("add", "src/cf")
        self.git("commit", "-qm", "remove test comment")
        self.write("base/configuration/" + name, baseline.replace("Г = 4", "Г = 5").encode())
        result = self.menu("4", "д 1", "+1", "да test")
        self.assertNotIn("Ошибка:", result.stderr)
        self.assertIn("-// SYNC-TEST-1", result.stdout)
        self.assertIn("+Г = 5", result.stdout)
        self.assertEqual((self.root / "src/cf" / name).read_bytes(), git.replace("Г = 4", "Г = 5").encode("utf-8-sig"))
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual(self.calls(), ["dump", "dump"])

    def test_compare_rejects_overlapping_edits_until_a_side_is_selected(self):
        self.commit_object_change()
        self.write("base/configuration/Catalogs/Old.xml", b"other content\n")
        self.write("base/configuration/Unrelated.xml", b"another change")
        name = "Catalogs/Old.xml"
        conflict = self.command("compare", "--take", "Unrelated.xml", "--merge", name, "--apply", code=2)
        self.assertIn("Конфликт строк", conflict.stderr)
        self.assertFalse(self.git("status", "--porcelain", "--", "src/cf"))
        preview = json.loads(self.command("dump", "--json").stdout)
        self.assertEqual({entry["path"]: entry["kind"] for entry in preview["files"]}[name], "conflict")
        result = self.command("compare", "--take", name, "--apply", "--json")
        self.assertEqual(json.loads(result.stdout)["differences"]["modified"], [name])
        self.assertEqual((self.root / "src/cf" / name).read_bytes(), b"other content\n")
        self.assertFalse((self.root / "src/cf/Unrelated.xml").exists())
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_compare_rejects_invalid_selection_and_changed_local_files(self):
        self.command("compare", "--apply", code=2)
        self.assertEqual(self.calls(), [])
        self.write("base/configuration/Note.bsl", b"from designer")
        for choice in (["--take", "../README.md"], ["--take", "Note.bsl", "--merge", "Note.bsl"],
                       ["--take", "ConfigDumpInfo.xml"], ["--merge", "Note.bsl"]):
            with self.subTest(choice=choice):
                self.command("compare", *choice, "--apply", code=2)
                self.assertFalse(self.git("status", "--porcelain", "--", "src/cf"))
        self.write("src/cf/Catalogs/Old.xml", b"uncommitted")
        result = self.command("compare", "--take", "Note.bsl", "--apply", code=2)
        self.assertIn("Old.xml", result.stderr)
        self.assertEqual(self.calls(), ["dump"] * 4)
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_compare_unchanged_results_cancel_and_recheck_before_apply(self):
        self.commit_object_change()
        self.write("base/configuration/Catalogs/Old.xml", b"\xef\xbb\xbfnew content\r\n")
        (self.root / "base/configuration/binary.bin").unlink()
        report = json.loads(self.command("compare", "--json").stdout)
        self.assertEqual(report["files"][0]["take"], "deleted")
        self.assertEqual(report["files"][1]["kind"], "same")
        self.menu("4", "", "4", "1", "")
        self.assertTrue((self.root / "src/cf/binary.bin").is_file())
        fake = self.root / "skills/db-dump-xml/scripts/db-dump-xml.py"
        with fake.open("ab") as script:
            script.write(b"\n(base / 'configuration/Changed.xml').write_bytes(b'drift')\n")
        result = self.menu("4", "1", "да test")
        self.assertIn("изменилась", result.stderr)
        self.assertTrue((self.root / "src/cf/binary.bin").is_file())
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_compare_conflict_retries_without_another_preview_or_partial_write(self):
        self.commit_object_change()
        self.write("base/configuration/Catalogs/Old.xml", b"conflicting text")
        self.write("base/configuration/New.xml", b"new")
        result = self.menu("4", "б +2", "д 2", "1", "да test")
        self.assertNotIn("Ошибка:", result.stderr)
        self.assertIn("Конфликт строк", result.stdout)
        self.assertIn("+conflicting text", result.stdout)
        self.assertEqual((self.root / "src/cf/Catalogs/Old.xml").read_bytes(), b"new content\n")
        self.assertEqual((self.root / "src/cf/New.xml").read_bytes(), b"new")
        self.assertEqual(self.calls(), ["dump", "dump"])

    def test_compare_blocks_malformed_combined_xml_and_binary_merges(self):
        base = b"<root>\n<item>\n<name/>\n<value/>\n</item>\n</root>\n"
        with self.assertRaisesRegex(sync["SyncError"], "XML"):
            sync["merge_text"]("file.xml", base, base.replace(b"<item>", b"<item/>"),
                               base.replace(b"</item>", b"</item2>"))
        with self.assertRaisesRegex(sync["SyncError"], "двоичный"):
            sync["merge_text"]("file.bin", b"\x00", b"new", b"other")

    def test_compare_skips_database_on_dirty_config_and_unknown_baseline(self):
        self.write("src/cf/Work.bsl", b"uncommitted")
        self.assertIn("Work.bsl", self.command("compare", code=2).stderr)
        (self.root / "src/cf/Work.bsl").unlink()
        self.save_base("a" * 40)
        self.assertIn("init", self.command("compare", code=2).stderr)
        self.assertEqual(self.calls(), [])

    def test_compare_unchanged_head_and_1c_after_same_change_suggests_init(self):
        self.commit_object_change()
        self.write("base/configuration/Catalogs/Old.xml", b"new content\n")
        reviewed = self.menu("4")
        self.assertIn("init (2)", reviewed.stdout)
        self.assertNotIn("Для записи введите", reviewed.stdout)
        self.assertEqual(self.calls(), ["dump"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_compare_plan_guidance_without_git_changes_or_with_dirty_tree(self):
        plan = self.menu("3")
        self.assertIn("6 (dump)", plan.stdout)
        self.assertNotIn("4 (compare)", plan.stdout)
        self.commit_object_change()
        self.write("src/cf/Unsaved.xml", b"working")
        dirty = self.menu("3")
        self.assertNotIn("4 (compare)", dirty.stdout)
        self.assertIn("в коммите", dirty.stdout)
        self.assertEqual(self.calls(), [])

    def test_dump_blocks_pending_configuration_commits(self):
        self.commit_object_change()
        self.assertIn("незагруженные изменения", self.command("dump", "--apply", code=2).stderr)
        self.assertEqual(self.calls(), [])

    def test_dump_preview_apply_and_init_after_manual_commit(self):
        self.write("src/cf/Keep.xml", b"same\n")
        self.git("add", "src/cf")
        self.git("commit", "-qm", "track unchanged file")
        head = self.git("rev-parse", "HEAD")
        self.save_base(head)
        before_state = self.state_path.read_bytes()
        self.write("base/configuration/Keep.xml", b"\xef\xbb\xbfsame\r\n")
        self.write("base/configuration/Catalogs/New.xml", b"added")
        self.write("base/configuration/binary.bin", b"\0new")
        self.write("base/configuration/ConfigDumpInfo.xml", b"new service data")
        (self.root / "base/configuration/Catalogs/Old.xml").unlink()
        differences = {"added": ["Catalogs/New.xml"], "modified": ["binary.bin"], "deleted": ["Catalogs/Old.xml"]}
        preview = json.loads(self.command("dump", "--json").stdout)
        self.assertEqual(preview["differences"], differences)
        self.assertFalse(preview["applied"])
        self.assertEqual(self.git("status", "--porcelain", "--", "src/cf"), "")

        result = self.command("dump", "--apply", "--json")
        self.assertTrue(json.loads(result.stdout)["applied"])
        self.assertIn("Удалены:\n  Catalogs/Old.xml", result.stderr)
        self.assertFalse((self.root / "src/cf/Catalogs/Old.xml").exists())
        self.assertEqual((self.root / "src/cf/Catalogs/New.xml").read_bytes(), b"added")
        self.assertEqual((self.root / "src/cf/binary.bin").read_bytes(), b"\0new")
        self.assertEqual((self.root / "src/cf/Keep.xml").read_bytes(), b"same\n")
        self.assertEqual((self.root / "src/cf/ConfigDumpInfo.xml").read_bytes(), b"initial")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertEqual(self.state_path.read_bytes(), before_state)

        self.git("add", "src/cf")
        self.git("commit", "-qm", "commit exported configuration")
        self.assertTrue(json.loads(self.command("init", "--json").stdout)["matched"])
        self.assertEqual(sync["database_state"](self.root, "test")["commit"], self.git("rev-parse", "HEAD"))

    def test_dump_refuses_incomplete_export(self):
        (self.root / "base/configuration/Configuration.xml").unlink()
        self.assertIn("Configuration.xml", self.command("dump", "--apply", code=2).stderr)
        self.assertEqual(self.git("status", "--porcelain", "--", "src/cf"), "")
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

    def test_dump_rolls_back_on_write_failure(self):
        source = self.root / "src/cf"
        original = sync["tree_files"](source)
        exported = {**original, "Catalogs/Old.xml": b"modified", "New.xml": b"new"}
        del exported["binary.bin"]
        link = sync["os"].link

        def fail_second_write(staged, destination):
            if destination == source / "Catalogs/Old.xml":
                raise OSError("simulated write failure")
            link(staged, destination)

        with patch.object(sync["os"], "link", side_effect=fail_second_write):
            with self.assertRaisesRegex(OSError, "simulated write failure"):
                sync["apply_dump"](source, sync["tree_paths"](source), exported,
                                   sync["compare_trees"](original, exported))
        self.assertEqual(sync["tree_files"](source), original)


if __name__ == "__main__":
    unittest.main()
