import copy
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from lxml import etree

import declaration_engine as d
from draft_store import DraftStore, json_bytes, parse_xml, worksheet_values, load_schema
from test_declaration_engine import BASE, bridge, credit, esv_states


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "exports"
        self.store = DraftStore(self.root)
        patcher = patch("declaration_engine.local_day", return_value=date(2027, 1, 22))
        patcher.start()
        self.addCleanup(patcher.stop)
        a, ac = credit("a", "10000", "2026-09-10")
        b, bc = credit("b", "20000", "2026-12-10")
        self.sheet = d.prepare(bridge([a, b]), confirmed=[ac, bc],
                               **{**BASE, "esv_months": esv_states(False)})

    def templates(self):
        # Deliberately synthetic fixtures, not a representation of official DПС tags.
        dest = self.root / "templates"
        dest.mkdir(mode=0o700)
        dest = dest / "synthetic"
        dest.mkdir(mode=0o700)
        forms = worksheet_values(self.sheet, export=True)
        manifest = {}
        for form, values in forms.items():
            root = etree.Element("DECLAR")
            head = etree.SubElement(root, "DECLARHEAD")
            for k, v in {"C_DOC": form[:3], "C_DOC_SUB": form[3:6], "C_DOC_VER": form[6:],
                         "PERIOD_MONTH": "12", "PERIOD_TYPE": "5", "PERIOD_YEAR": "2026",
                         "C_DOC_STAN": "1", "C_DOC_TYPE": "0", "TIN": "0000000000"}.items():
                etree.SubElement(head, k).text = v
            body = etree.SubElement(root, "DECLARBODY")
            mapping = {}
            entries = []
            for index, (key, val) in enumerate(values.items()):
                if val is None:
                    continue
                tag = "SYNTHETIC_" + str(index)
                etree.SubElement(body, tag).text = "0"
                mapping[key] = {"tag": tag}
                entries.append(f'<xs:element name="{tag}" type="xs:decimal"/>')
            name = "00000000000000" + form + "0000000000000.XML"
            (dest / name).write_bytes(etree.tostring(root, xml_declaration=True))
            schema = ('<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
                      '<xs:element name="DECLAR"><xs:complexType><xs:sequence>'
                      '<xs:element name="DECLARHEAD" type="xs:anyType"/>'
                      '<xs:element name="DECLARBODY"><xs:complexType><xs:sequence>'
                      + "".join(entries) + '</xs:sequence></xs:complexType></xs:element>'
                      '</xs:sequence></xs:complexType></xs:element></xs:schema>')
            (dest / (form + ".xsd")).write_text(schema)
            manifest[form] = {"filename": name, "fields": mapping}
        (dest / "manifest.json").write_bytes(json_bytes(manifest))
        return dest, manifest

    def test_private_round_trip_and_validation(self):
        saved = self.store.save(self.sheet)
        path = Path(saved["path"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.templates()
        output = self.store.export(saved["draft_id"], "synthetic")
        self.assertEqual(output["file_count"], 2)
        self.assertTrue(self.store.validate(output["bundle_id"])["xsd_valid"])
        # Tampering with a valid decimal must fail, even if XSD would accept it.
        xml = next(Path(output["path"]).glob("*.XML"))
        tree = etree.parse(str(xml))
        tree.getroot().find("DECLARBODY")[0].text = "999.00"
        tree.write(str(xml), xml_declaration=True, encoding="windows-1251")
        with self.assertRaises(ValueError):
            self.store.validate(output["bundle_id"])

    def test_incomplete_save_export_refused(self):
        preview = copy.deepcopy(self.sheet)
        preview["status"] = "INCOMPLETE_PREVIEW_DO_NOT_FILE"
        preview["blockers"] = ["reporting_period_not_closed"]
        saved = self.store.save(preview)
        with self.assertRaisesRegex(ValueError, "Export blocked"):
            self.store.export(saved["draft_id"], "synthetic")

    def test_bad_arithmetic_refused(self):
        self.sheet["rows"]["11"]["uah"] = "0.00"
        saved = self.store.save(self.sheet)
        with self.assertRaisesRegex(ValueError, "arithmetic"):
            self.store.export(saved["draft_id"], "synthetic")

    def test_pre_year_cutoff_refused(self):
        saved = self.store.save(self.sheet)
        with patch("declaration_engine.local_day", return_value=date(2026, 12, 26)):
            with self.assertRaises(ValueError):
                self.store.export(saved["draft_id"], "synthetic")

    def test_xsd_failure_and_mapping_failure(self):
        saved = self.store.save(self.sheet)
        dest, manifest = self.templates()
        form = d.FORM
        original = (dest / (form + ".xsd")).read_text()
        (dest / (form + ".xsd")).write_text(original.replace('xs:decimal', 'xs:date'))
        with self.assertRaisesRegex(ValueError, "failed local XSD"):
            self.store.export(saved["draft_id"], "synthetic")
        (dest / (form + ".xsd")).write_text(original)
        manifest[form]["fields"].pop("row.06")
        (dest / "manifest.json").write_bytes(json_bytes(manifest))
        with self.assertRaisesRegex(ValueError, "Map every"):
            self.store.export(saved["draft_id"], "synthetic")

    def test_path_traversal_dtd_and_remote_include(self):
        saved = self.store.save(self.sheet)
        with self.assertRaises(ValueError):
            self.store.export("../bad", "synthetic")
        dest, _ = self.templates()
        with self.assertRaises(ValueError):
            self.store.export(saved["draft_id"], "../bad")
        with self.assertRaises(ValueError):
            parse_xml(b'<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><x>&e;</x>')
        (dest / (d.FORM + ".xsd")).write_text(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            '<xs:include schemaLocation="https://example.com/external.xsd"/></xs:schema>')
        with self.assertRaises(ValueError):
            load_schema(dest, d.FORM)

    def test_local_schema_include(self):
        dest = Path(self.temp.name)
        (dest / "Common_types.xsd").write_text(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            '<xs:simpleType name="money"><xs:restriction base="xs:decimal"/></xs:simpleType></xs:schema>')
        (dest / (d.FORM + ".xsd")).write_text(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            '<xs:include schemaLocation="Common_types.xsd"/><xs:element name="x" type="money"/></xs:schema>')
        self.assertTrue(load_schema(dest, d.FORM).validate(etree.fromstring(b"<x>1.00</x>")))
