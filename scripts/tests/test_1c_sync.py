from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree as ET
from unittest.mock import patch


SCRIPT = next(path for directory in Path(__file__).resolve().parents
              for path in (directory / "1c-sync.py", directory / "scripts" / "1c-sync.py") if path.is_file())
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

    def cli(self, *args, code=0, cwd=None, script=SCRIPT):
        result = subprocess.run([sys.executable, "-B", str(script), *args], cwd=cwd or self.root,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def dump(self):
        path = self.root / "dump"
        shutil.copytree(self.root / "src/cf", path)
        return str(path)

    def save_base(self, commit=None):
        sync["save_database_state"](self.root, "test", {"commit": commit or self.first, "branch": "main"})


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
            output = io.StringIO()
            with redirect_stdout(output):
                code = sync["load_command"](self.root, database, args)
            return code, json.loads(output.getvalue())

        def prepare(root, db, staging, skills_dir):
            events.append(staging)
            return lambda added, removed: events.append(added)

        values = iter([before, before, before, before, after])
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
import sys

args = sys.argv[1:]
assert args[args.index('-Mode') + 1] == 'Partial'
assert args[args.index('-Format') + 1] == 'Hierarchical'
assert '-UpdateDB' not in args
base = Path(args[args.index('-InfoBasePath') + 1])
source = Path(args[args.index('-ConfigDir') + 1])
assert source.resolve() != Path('src/cf').resolve()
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
        self.assertEqual(self.calls(), ["dump", "dump", "load", "dump"])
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
        self.assertEqual(self.calls(), ["dump", "dump"])
        self.assertEqual(sync["database_state"](self.root, "test")["commit"], self.git("rev-parse", "HEAD"))

    def test_load_preserves_baseline_after_failed_or_unverified_load(self):
        self.commit_object_change()
        self.write("base/load-error", b"")
        self.assertIn("db-load-xml", self.command("load", "--apply", code=2).stderr)
        self.assertEqual(self.calls(), ["dump", "load"])
        self.assertEqual(self.state_path.read_bytes(), self.before_state)

        (self.root / "base/load-error").unlink()
        self.write("base/wrong-result", b"")
        result = json.loads(self.command("load", "--apply", "--json", code=1).stdout)
        self.assertTrue(result["applied"])
        self.assertFalse(result["verified"])
        self.assertEqual(self.calls(), ["dump", "load", "dump", "load", "dump"])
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
