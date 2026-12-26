"""Local, human-approved, one-shot uploader for validated declaration bundles."""
import argparse
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from bank_client import TOKEN_ENV as READ_TOKEN_ENV
from draft_store import DraftStore, json_bytes, json_read, write_file
from report_client import TOKEN_ENV, MAX_INPUT, request_fields

ROOT = Path(__file__).resolve().parent


def require_no_tokens():
    if READ_TOKEN_ENV in os.environ or TOKEN_ENV in os.environ:
        raise RuntimeError("Start the MCP and approval CLI without bank tokens.")


def checked_payload(store, bundle_id):
    require_no_tokens()
    docs = store.validated_documents(bundle_id)
    # Hash exact bytes and filenames by canonical serialized payload.
    payload = {"documents": {name: base64.b64encode(data).decode("ascii")
                              for name, data in sorted(docs.items())}}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    if len(canonical) > MAX_INPUT:
        raise ValueError("Bundle exceeds the supported upload size.")
    request_fields(payload)  # enforce isolated client's restrictions before approval
    return payload, sha256(canonical).hexdigest()


class ReportUploader:
    def __init__(self, helper, client=ROOT / "report_client.py"):
        if not helper.is_absolute():
            raise ValueError("agent-token path must be absolute.")
        self.helper = helper.resolve(strict=True)
        self.client = client.resolve(strict=True)
        if not all(p.is_file() and os.access(p, os.X_OK) for p in (self.helper, self.client)):
            raise ValueError("Trusted report client or Keychain helper unavailable.")

    def send(self, payload):
        require_no_tokens()
        env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG") if k in os.environ}
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        try:
            proc = subprocess.run([str(self.helper), "run", TOKEN_ENV, str(self.client)],
                input=json.dumps(payload), text=True, encoding="utf-8",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=str(self.helper.parent),
                env=env, timeout=60, check=False)
            if proc.returncode != 0 or len(proc.stdout) > 4096:
                raise ValueError()
            result = json.loads(proc.stdout)
            data = result.get("data")
            count = len(payload["documents"])
            expected = {"bank_upload_acknowledged": True, "document_count": count,
                        "sign_or_send_requested": False, "verify_bank_status_manually": True}
            if result.get("ok") is not True or data != expected:
                raise ValueError()
            return expected
        except Exception:
            raise RuntimeError("Upload status unconfirmed. Inspect Privat24; do not retry automatically.") from None

    def preview(self, store, bundle_id):
        _, digest = checked_payload(store, bundle_id)
        folder = store._item(bundle_id)
        return {"bundle_id": bundle_id, "approval_digest": digest, "upload_attempted":
                (folder / "upload_attempt.json").exists(), "manual_approval_required": True,
                "bank_access": "upload_only", "sign_or_send_requested": False}

    def upload(self, store, bundle_id):
        payload, digest = checked_payload(store, bundle_id)
        folder = store._item(bundle_id)
        approval_path = folder / "upload_approval.json"
        if not approval_path.is_file():
            raise ValueError("Manual local approval is required before upload.")
        approval = json_read(approval_path)
        if (approval.get("digest") != digest or approval.get("bundle_id") != bundle_id
                or type(approval.get("approved_at")) is not int
                or not 0 <= time.time() - approval["approved_at"] <= 900):
            raise ValueError("Approval expired or bundle changed; manually inspect and approve a new bundle.")
        # Atomic, permanent one-attempt reservation; even failed/ambiguous POSTs
        # cannot trigger blind retries. No token, XML or bank response recorded.
        try:
            write_file(folder / "upload_attempt.json", json_bytes({"digest": digest,
                "attempted_at": int(time.time()), "status": "attempt_reserved_check_bank"}))
        except FileExistsError:
            raise ValueError("Upload already attempted; inspect Privat24 before doing anything else.") from None
        result = self.send(payload)
        write_file(folder / "upload_ack.json", json_bytes(result))
        return result


def approve(store, bundle_id):
    """Only the local human CLI may create the approval; no MCP approval tool."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise RuntimeError("Approval requires a local interactive terminal.")
    _, digest = checked_payload(store, bundle_id)
    folder = store._item(bundle_id)
    if (folder / "upload_attempt.json").exists():
        raise ValueError("This bundle has already been attempted. Check Privat24.")
    print("Review all XML files in this local folder before approving:", folder)
    print("Upload only to Privat24 electronic reporting; no sign/send, duplicate=error.")
    print("Approval expires in 15 minutes. Bundle SHA-256:", digest)
    if input("Type the full SHA-256 to approve this exact bundle: ").strip() != digest:
        raise ValueError("Approval not granted.")
    # Permit renewing an expired, unused approval only by removing the old local
    # file manually. No automatic overwrite.
    write_file(folder / "upload_approval.json", json_bytes({"bundle_id": bundle_id,
               "digest": digest, "approved_at": int(time.time())}))
    print("Local approval recorded. No bank request has been made.")


def main():
    parser = argparse.ArgumentParser(description="Approve a verified XML bundle for one bank upload.")
    parser.add_argument("--draft-dir", type=Path, default=ROOT / "exports")
    parser.add_argument("command", choices=["approve"])
    parser.add_argument("bundle_id")
    args = parser.parse_args()
    if not args.draft_dir.is_absolute():
        parser.error("--draft-dir must be absolute")
    try:
        approve(DraftStore(args.draft_dir), args.bundle_id)
    except (ValueError, RuntimeError, OSError, EOFError):
        raise SystemExit("Approval not recorded. Check local bundle, files, period, and terminal.") from None


if __name__ == "__main__":
    main()
