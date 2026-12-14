"""Offline checks for access, workspace isolation, and attachment handling."""

import io
import secrets
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from customer360.dingtalk_agent.dingtalk_files import FileTransferError, _download_url
from customer360.dingtalk_agent.file_service import _image_input
from customer360.dingtalk_agent.intelligence_client import RetrievalAccess
from customer360.dingtalk_agent.runtime_trace import sanitize
from customer360.dingtalk_agent.runtime_workspace import RuntimeWorkspace
from customer360.dingtalk_agent.workspace_files import (
    WorkspaceFileError,
    read_workspace_file,
    store_attachment,
    write_workspace_file,
)
from customer360.intelligence_service.access import AccessGrant
from customer360.intelligence_service.config import IntelligenceServiceSettings
from customer360.intelligence_service.database import service_token_matches


class AccessTests(unittest.TestCase):
    def test_permissions_are_explicit(self):
        grant = AccessGrant("demo", "agent", frozenset({"calls.read"}), False)
        grant.require("calls.read")
        for permission in ("customers.read", "memory.read", "access.manage"):
            with self.subTest(permission=permission), self.assertRaises(PermissionError):
                grant.require(permission)

    def test_service_credentials_and_defaults(self):
        value = secrets.token_hex(24)
        settings = IntelligenceServiceSettings("unused", value)
        self.assertFalse(settings.access_ui_test_mode)
        self.assertTrue(service_token_matches(value, value))
        self.assertFalse(service_token_matches(value, secrets.token_hex(24)))
        with self.assertRaises(ValueError):
            IntelligenceServiceSettings("unused", "").validate()

    def test_trace_redacts_nested_credentials(self):
        value = secrets.token_hex(24)
        event = {"name": "sample", "headers": [{"Authorization": value}],
                 "access_token": value, "downloadCode": value}
        result = sanitize(event)
        self.assertEqual(result["name"], "sample")
        self.assertNotIn(value, str(result))


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)

    def test_independent_workspaces(self):
        workspace = RuntimeWorkspace(self.root)
        roots = []
        for name, role in (("one", "agent"), ("two", "agent"), ("group:one", "group")):
            access = RetrievalAccess(name, role, secrets.token_hex(), "2099-01-01T00:00:00Z")
            runtime = workspace.for_access(access)
            self.assertEqual(workspace.for_access(access).cwd, runtime.cwd)
            self.assertFalse(runtime.sandbox_policy["networkAccess"])
            self.assertEqual(runtime.sandbox_policy["writableRoots"], [str(runtime.cwd)])
            write_workspace_file(runtime.cwd, "sample.txt", name.encode())
            roots.append(runtime.cwd)
        self.assertEqual(len(set(roots)), 3)
        self.assertEqual(
            [read_workspace_file(p, "sample.txt", max_bytes=32)[1] for p in roots],
            [b"one", b"two", b"group:one"],
        )

    def test_existing_artifact_is_preserved(self):
        write_workspace_file(self.root, "result.txt", b"first")
        with self.assertRaises(WorkspaceFileError):
            write_workspace_file(self.root, "result.txt", b"second")
        self.assertEqual((self.root / "result.txt").read_bytes(), b"first")

    def test_incomplete_upload_is_not_published(self):
        with self.assertRaises(WorkspaceFileError):
            store_attachment(self.root, ("uploads",), "sample.txt", io.BytesIO(b"abc"), max_bytes=2)
        self.assertEqual(list((self.root / "uploads").iterdir()), [])


class AttachmentTests(unittest.TestCase):
    def test_only_approved_media_hosts(self):
        url = "https://media.dingtalk.com/file"
        self.assertEqual(_download_url(url), url)
        with self.assertRaises(FileTransferError):
            _download_url("https://example.invalid/file")

    def test_supported_image_formats(self):
        for fmt in ("PNG", "JPEG", "GIF", "WEBP"):
            with self.subTest(fmt=fmt), io.BytesIO() as data:
                with Image.new("RGB", (8, 8)) as image:
                    image.save(data, format=fmt)
                result = _image_input(data.getvalue())
                self.assertEqual(result["type"], "image")
                self.assertTrue(result["url"].startswith(f"data:image/{fmt.lower()};base64,"))


if __name__ == "__main__":
    unittest.main()
