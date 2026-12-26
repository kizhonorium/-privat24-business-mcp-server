import base64
from datetime import date
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import urllib.parse
import zipfile

import report_client as c
import report_upload as u
from draft_store import json_bytes, write_file
import test_draft_store as fixtures


LATER = date(2027, 1, 22)


class Response(io.BytesIO):
    def geturl(self):
        return c.UPLOAD_URL


def xml(form="F0103309", tin="0000000000"):
    return (f'<DECLAR><DECLARHEAD><C_DOC>{form[:3]}</C_DOC>'
            f'<C_DOC_SUB>{form[3:6]}</C_DOC_SUB><C_DOC_VER>{form[6:]}</C_DOC_VER>'
            f'<TIN>{tin}</TIN><PERIOD_YEAR>2026</PERIOD_YEAR><PERIOD_MONTH>12</PERIOD_MONTH>'
            '<PERIOD_TYPE>5</PERIOD_TYPE><C_DOC_STAN>1</C_DOC_STAN><C_DOC_TYPE>0</C_DOC_TYPE>'
            '</DECLARHEAD><DECLARBODY/></DECLAR>').encode()


def file(form):
    return "00000000000000" + form + "0000000000000.XML"


def payload(*forms):
    return {"documents": {file(form): base64.b64encode(xml(form)).decode() for form in forms}}


class ClientTests(unittest.TestCase):
    def test_fixed_post_zip_no_overwrite(self):
        p = payload("F0103309", "F0133109")
        opener = Mock()
        opener.open.return_value = Response(json.dumps({"result": "success",
            "documents": [{"id": "secret-test-identifier", "result": "success"}] * 2}).encode())
        result = c.fetch(p, "synthetic-test-token", opener, today=LATER)
        req = opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://acp.privatbank.ua/api/proxy/eo/documents/create-b64")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Token"), "synthetic-test-token")
        fields = urllib.parse.parse_qs(req.data.decode())
        self.assertEqual(fields["duplicate"], ["error"])
        self.assertEqual(fields["uploadedFileName"], [Path(file("F0103309")).with_suffix(".zip").name])
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(fields["uploadedFileB64"][0]))) as z:
            self.assertEqual(z.namelist(), [file("F0103309"), file("F0133109")])
            self.assertEqual(z.read(file("F0133109")), xml("F0133109"))
        self.assertTrue(result["bank_upload_acknowledged"])
        self.assertNotIn("secret-test-identifier", str(result))
        self.assertFalse(result["sign_or_send_requested"])

    def test_single_xml_and_closed_period(self):
        p = payload("F0103309")
        body, n = c.request_fields(p, today=LATER)
        self.assertEqual(n, 1)
        self.assertEqual(base64.b64decode(body["uploadedFileB64"]), xml())
        with self.assertRaises(ValueError):
            c.request_fields(p, today=date(2026, 12, 26))
        with self.assertRaises(ValueError):
            c.request_fields(payload("F0133109"), today=LATER)
        with self.assertRaises(ValueError):
            c.request_fields({**p, "duplicate": "remove"}, today=LATER)

    def test_reject_path_and_signed_or_mismatch(self):
        for name, data in (
                ("../" + file("F0103309"), xml()),
                (file("F0103309"), b"<!DOCTYPE x>" + xml()),
                (file("F0103309"), xml().replace(b"<DECLARBODY/>", b"<DECLARBODY><Signature/></DECLARBODY>")),
                (file("F0103309"), xml("F0133109"))):
            with self.subTest(name=name), self.assertRaises(ValueError):
                c.validate_document(name, data, today=LATER)
        p = payload("F0103309", "F0133109")
        p["documents"][file("F0133109")] = base64.b64encode(xml("F0133109", "1111111111")).decode()
        with self.assertRaises(ValueError):
            c.request_fields(p, today=LATER)

    def test_no_retry_and_redacted_error(self):
        opener = Mock()
        opener.open.side_effect = TimeoutError("secret-test-token")
        with self.assertRaisesRegex(RuntimeError, "not confirmed") as cm:
            c.fetch(payload("F0103309"), "secret-test-token", opener, today=LATER)
        self.assertNotIn("secret-test-token", str(cm.exception))
        self.assertEqual(opener.open.call_count, 1)
        opener.open.side_effect = None
        opener.open.return_value = Response(b'{"result":"success","documents":[{"result":"error"}]}')
        with self.assertRaises(RuntimeError):
            c.fetch(payload("F0103309"), "test-token", opener, today=LATER)


# Reuse synthetic *local* fixtures, not actual taxpayer data.
class UploadTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DraftTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        saved = self.store.save(self.fixture.sheet)
        self.fixture.templates()
        exported = self.store.export(saved["draft_id"], "synthetic")
        self.bundle_id = exported["bundle_id"]
        self.folder = Path(exported["path"])
        patcher = patch("report_upload.request_fields", side_effect=lambda p: c.request_fields(p, today=LATER))
        patcher.start()
        self.addCleanup(patcher.stop)
        helper = Path(self.fixture.temp.name) / "agent-token"
        helper.write_text("#!/bin/sh\nexit 1\n")
        helper.chmod(0o700)
        self.uploader = u.ReportUploader(helper)
        self.uploader.send = Mock(return_value={"bank_upload_acknowledged": True, "document_count": 2,
                                                "sign_or_send_requested": False, "verify_bank_status_manually": True})

    def approval(self, age=0, digest=None):
        preview = self.uploader.preview(self.store, self.bundle_id)
        write_file(self.folder / "upload_approval.json", json_bytes({"bundle_id": self.bundle_id,
            "digest": digest or preview["approval_digest"], "approved_at": int(time.time()) - age}))

    def test_human_approval_and_one_shot(self):
        with self.assertRaisesRegex(ValueError, "approval"):
            self.uploader.upload(self.store, self.bundle_id)
        self.uploader.send.assert_not_called()
        self.approval()
        self.assertTrue(self.uploader.upload(self.store, self.bundle_id)["bank_upload_acknowledged"])
        with self.assertRaisesRegex(ValueError, "already attempted"):
            self.uploader.upload(self.store, self.bundle_id)
        self.uploader.send.assert_called_once()
        self.assertEqual((self.folder / "upload_attempt.json").stat().st_mode & 0o777, 0o600)

    def test_expired_approval(self):
        self.approval(age=901)
        with self.assertRaisesRegex(ValueError, "expired"):
            self.uploader.upload(self.store, self.bundle_id)
        self.uploader.send.assert_not_called()

    def test_changed_digest(self):
        self.approval(digest="0" * 64)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.uploader.upload(self.store, self.bundle_id)
        self.uploader.send.assert_not_called()

    def test_failed_attempt_cannot_retry(self):
        self.approval()
        self.uploader.send.side_effect = RuntimeError("unconfirmed")
        with self.assertRaises(RuntimeError):
            self.uploader.upload(self.store, self.bundle_id)
        with self.assertRaisesRegex(ValueError, "already attempted"):
            self.uploader.upload(self.store, self.bundle_id)
        self.uploader.send.assert_called_once()

    def test_cli_refuses_non_tty(self):
        with patch("sys.stdin.isatty", return_value=False), self.assertRaises(RuntimeError):
            u.approve(self.store, self.bundle_id)
        self.assertFalse((self.folder / "upload_approval.json").exists())

    def test_reject_inherited_read_or_report_token(self):
        for name in (u.READ_TOKEN_ENV, u.TOKEN_ENV):
            with patch.dict(os.environ, {name: "synthetic"}), self.assertRaises(RuntimeError):
                self.uploader.preview(self.store, self.bundle_id)

    def test_isolated_subprocess(self):
        uploader = u.ReportUploader(self.uploader.helper)
        p = {"documents": {"synthetic": "test"}}  # subprocess mocked, no bank call
        response = {"bank_upload_acknowledged": True, "document_count": 1,
                    "sign_or_send_requested": False, "verify_bank_status_manually": True}
        with patch("report_upload.subprocess.run", return_value=Mock(returncode=0,
                stdout=json.dumps({"ok": True, "data": response}))) as run:
            self.assertEqual(uploader.send(p), response)
        args, kwargs = run.call_args
        self.assertEqual(args[0][1:3], ["run", "PRIVAT24_REPORTS_TOKEN"])
        self.assertNotIn("PRIVAT24_BUSINESS_TOKEN", kwargs["env"])
        self.assertNotIn("PRIVAT24_REPORTS_TOKEN", kwargs["env"])
