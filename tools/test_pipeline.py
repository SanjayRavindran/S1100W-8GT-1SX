#!/usr/bin/env python3
"""Unit tests for CI/CD pipeline helper scripts under tools/."""

from __future__ import annotations

import email.message
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import check_upstream_release as cur  # noqa: E402
import generate_release_notes as grn  # noqa: E402


def _make_http_error(
    url: str, code: int, headers: dict[str, str] | None = None
) -> urllib.error.HTTPError:
    msg = email.message.Message()
    for key, val in (headers or {}).items():
        msg[key] = val
    return urllib.error.HTTPError(url, code, f"HTTP {code}", msg, None)


def _build_minimal_update_image(block3_payload: bytes) -> bytes:
    """Build a minimal valid Realtek UPDATE container accepted by tools/calcsum.py."""
    header_magic = 0x12345678
    header_reserved = 0x332255FF
    header_len = 20
    b1_len = 0x2FFE
    b2_len = 0x1000

    block1 = b"\x01" * b1_len
    block2 = b"\x02" * b2_len
    payload_sum = sum(block1) + sum(block2) + (0xFF * header_len) + sum(block3_payload)
    length_field = b1_len + b2_len + header_len + len(block3_payload)

    raw_zero_sum = struct.pack(">5I", header_magic, length_field, 0, payload_sum, header_reserved)
    header_sum = sum(raw_zero_sum)
    header = struct.pack(">5I", header_magic, length_field, header_sum, payload_sum, header_reserved)
    return header + block1 + block2 + header + block3_payload


class CheckUpstreamCompatibilityTests(unittest.TestCase):
    def test_modern_registry_direct_pcb(self) -> None:
        registry = json.dumps(
            [
                {
                    "machine": cur.DEFAULT_MACHINE,
                    "friendly_name": "Hasivo S1100WP-8GT-1SX-SE",
                    "pcb": "PCB_SWTG118AS_V2_0_16029",
                }
            ]
        ).encode("utf-8")

        def fake_fetch(url: str, method: str = "GET", **_: object) -> tuple[int, bytes]:
            if url.endswith("/installer/Makefile") and method == "HEAD":
                return 200, b""
            if url.endswith("/machine/machines.json"):
                return 200, registry
            if url.endswith("/machine/pcb/PCB_SWTG118AS_V2_0_16029.c"):
                return 200, b"#define MACHINE_CHIPSET RTL8373\nvoid init(void) {}\n"
            return 404, b""

        with mock.patch.object(cur, "fetch_url", side_effect=fake_fetch):
            ok, reason = cur.is_ref_compatible("logicog/RTLPlayground", "deadbeef")

        self.assertTrue(ok)
        self.assertIn("machine/machines.json", reason)
        self.assertIn("PCB_SWTG118AS_V2_0_16029", reason)

    def test_modern_registry_symlinked_pcb(self) -> None:
        registry = json.dumps(
            [
                {
                    "machine": cur.DEFAULT_MACHINE,
                    "friendly_name": "Hasivo S1100WP-8GT-1SX-SE",
                    "pcb": "S1100W_8GT_1SX_SE_V1_05",
                }
            ]
        ).encode("utf-8")

        def fake_fetch(url: str, method: str = "GET", **_: object) -> tuple[int, bytes]:
            if url.endswith("/installer/Makefile") and method == "HEAD":
                return 200, b""
            if url.endswith("/machine/machines.json"):
                return 200, registry
            if url.endswith("/machine/pcb/S1100W_8GT_1SX_SE_V1_05.c"):
                return 200, b"PCB_SWTG118AS_V2_0_16029.c"
            if url.endswith("/machine/pcb/PCB_SWTG118AS_V2_0_16029.c") and method == "HEAD":
                return 200, b""
            return 404, b""

        with mock.patch.object(cur, "fetch_url", side_effect=fake_fetch):
            ok, reason = cur.is_ref_compatible("logicog/RTLPlayground", "deadbeef")

        self.assertTrue(ok)
        self.assertIn("S1100W_8GT_1SX_SE_V1_05", reason)

    def test_modern_registry_broken_symlink(self) -> None:
        registry = json.dumps(
            [
                {
                    "machine": cur.DEFAULT_MACHINE,
                    "friendly_name": "Hasivo S1100WP-8GT-1SX-SE",
                    "pcb": "S1100W_8GT_1SX_SE_V1_05",
                }
            ]
        ).encode("utf-8")

        def fake_fetch(url: str, method: str = "GET", **_: object) -> tuple[int, bytes]:
            if url.endswith("/installer/Makefile") and method == "HEAD":
                return 200, b""
            if url.endswith("/machine/machines.json"):
                return 200, registry
            if url.endswith("/machine/pcb/S1100W_8GT_1SX_SE_V1_05.c"):
                return 200, b"MISSING_TARGET.c\n"
            return 404, b""

        with mock.patch.object(cur, "fetch_url", side_effect=fake_fetch):
            ok, reason = cur.is_ref_compatible("logicog/RTLPlayground", "deadbeef")

        self.assertFalse(ok)
        self.assertIn("broken symlink target", reason)

    def test_modern_registry_missing_machine_lists_related(self) -> None:
        registry = json.dumps(
            [
                {
                    "machine": "HASIVO_S1100P_8GT_1SX_S",
                    "friendly_name": "Hasivo S1100P",
                    "pcb": "S1100P",
                },
                {
                    "machine": "OTHER_VENDOR",
                    "friendly_name": "Other",
                    "pcb": "OTHER",
                },
            ]
        ).encode("utf-8")

        def fake_fetch(url: str, method: str = "GET", **_: object) -> tuple[int, bytes]:
            if url.endswith("/installer/Makefile") and method == "HEAD":
                return 200, b""
            if url.endswith("/machine/machines.json"):
                return 200, registry
            return 404, b""

        with mock.patch.object(cur, "fetch_url", side_effect=fake_fetch):
            ok, reason = cur.is_ref_compatible("logicog/RTLPlayground", "deadbeef")

        self.assertFalse(ok)
        self.assertIn("HASIVO_S1100P_8GT_1SX_S", reason)
        self.assertNotIn("OTHER_VENDOR", reason)

    def test_missing_installer_makefile(self) -> None:
        with mock.patch.object(cur, "fetch_url", return_value=(404, b"")):
            ok, reason = cur.is_ref_compatible("logicog/RTLPlayground", "deadbeef")

        self.assertFalse(ok)
        self.assertIn("installer/Makefile", reason)

    def test_legacy_header_fallback(self) -> None:
        def fake_fetch(url: str, method: str = "GET", **_: object) -> tuple[int, bytes]:
            if url.endswith("/installer/Makefile") and method == "HEAD":
                return 200, b""
            if url.endswith("/machine/machines.json"):
                return 404, b""
            if url.endswith(f"/machine/{cur.DEFAULT_MACHINE}.h") and method == "HEAD":
                return 200, b""
            return 404, b""

        with mock.patch.object(cur, "fetch_url", side_effect=fake_fetch):
            ok, reason = cur.is_ref_compatible("logicog/RTLPlayground", "deadbeef")

        self.assertTrue(ok)
        self.assertIn("legacy", reason)

    def test_invalid_registry_json(self) -> None:
        def fake_fetch(url: str, method: str = "GET", **_: object) -> tuple[int, bytes]:
            if url.endswith("/installer/Makefile") and method == "HEAD":
                return 200, b""
            if url.endswith("/machine/machines.json"):
                return 200, b"{not valid json"
            return 404, b""

        with mock.patch.object(cur, "fetch_url", side_effect=fake_fetch):
            ok, reason = cur.is_ref_compatible("logicog/RTLPlayground", "deadbeef")

        self.assertFalse(ok)
        self.assertIn("invalid JSON", reason)


class CheckUpstreamLogicTests(unittest.TestCase):
    def test_get_makefile_version_variants(self) -> None:
        for line in (
            "VERSION=0.1.0\n",
            "VERSION := 0.2.1 # upstream\n",
            "VERSION ?= 1.0.0\n",
        ):
            expected = line.split("=")[1].split("#")[0].strip()
            with mock.patch.object(
                cur, "fetch_url", return_value=(200, line.encode("utf-8"))
            ):
                self.assertEqual(cur.get_makefile_version("a/b", "1234567"), expected)

    def test_decide_build_events(self) -> None:
        with (
            mock.patch.object(
                cur,
                "resolve_upstream_commit",
                return_value=("abcdef1234567890", "2026-12-09T10:00:00Z", "Subject"),
            ),
            mock.patch.object(
                cur, "is_ref_compatible", return_value=(True, "compatible via machine/machines.json")
            ),
            mock.patch.object(cur, "get_makefile_version", return_value="0.1.0"),
            mock.patch.object(cur, "is_upstream_tag", return_value=False),
        ):
            # Push builds without publishing
            outputs, _ = cur.decide_build(
                event="push",
                target_ref="",
                upstream_branch="main",
                publish_release=True,
                force_build=False,
                repo="o/r",
                upstream="logicog/RTLPlayground",
                token="",
            )
            self.assertEqual(outputs["should_build"], "true")
            self.assertEqual(outputs["publish_release"], "false")
            self.assertEqual(outputs["machine"], cur.DEFAULT_MACHINE)

            # Schedule skips if release already exists
            with mock.patch.object(cur, "release_exists", return_value=True):
                outputs, _ = cur.decide_build(
                    event="schedule",
                    target_ref="",
                    upstream_branch="main",
                    publish_release=False,
                    force_build=False,
                    repo="o/r",
                    upstream="logicog/RTLPlayground",
                    token="",
                )
                self.assertEqual(outputs["should_build"], "false")

            # Schedule builds and publishes if release missing
            with mock.patch.object(cur, "release_exists", return_value=False):
                outputs, _ = cur.decide_build(
                    event="schedule",
                    target_ref="",
                    upstream_branch="main",
                    publish_release=False,
                    force_build=False,
                    repo="o/r",
                    upstream="logicog/RTLPlayground",
                    token="",
                )
                self.assertEqual(outputs["should_build"], "true")
                self.assertEqual(outputs["publish_release"], "true")
                self.assertEqual(outputs["release_tag"], "v0.1.0-abcdef1")

            # Manual dispatch with tag and force_build=True
            with (
                mock.patch.object(cur, "is_upstream_tag", return_value=True),
                mock.patch.object(cur, "release_exists", return_value=True),
            ):
                outputs, _ = cur.decide_build(
                    event="workflow_dispatch",
                    target_ref="v0.1.0",
                    upstream_branch="main",
                    publish_release=True,
                    force_build=True,
                    repo="o/r",
                    upstream="logicog/RTLPlayground",
                    token="",
                )
                self.assertEqual(outputs["should_build"], "true")
                self.assertEqual(outputs["release_tag"], "v0.1.0")
                self.assertEqual(outputs["publish_release"], "true")
                self.assertEqual(outputs["force_build"], "true")

    def test_write_github_outputs_and_multiline_rejection(self) -> None:
        with tempfile.NamedTemporaryFile("r+", encoding="utf-8", delete=False) as tf:
            tmp_path = tf.name
        try:
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": tmp_path}):
                cur.write_github_outputs({"a": "1", "b": "two"})
                with self.assertRaises(ValueError):
                    cur.write_github_outputs({"bad": "line1\nline2"})
            with open(tmp_path, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "a=1\nb=two\n")
        finally:
            os.remove(tmp_path)

    def test_fetch_url_retries_and_404(self) -> None:
        fake_resp = mock.MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = b"ok"
        fake_resp.__enter__.return_value = fake_resp

        calls = [
            TimeoutError("timed out"),
            _make_http_error("https://example.test", 503, {"Retry-After": "1"}),
            fake_resp,
        ]
        with (
            mock.patch.object(cur.urllib.request, "urlopen", side_effect=calls),
            mock.patch.object(cur.time, "sleep") as sleep_mock,
        ):
            status, body = cur.fetch_url("https://example.test", retries=3)
        self.assertEqual((status, body), (200, b"ok"))
        self.assertEqual(sleep_mock.call_count, 2)

        with mock.patch.object(
            cur.urllib.request,
            "urlopen",
            side_effect=_make_http_error("https://example.test", 404),
        ):
            status, body = cur.fetch_url("https://example.test", retries=3)
        self.assertEqual((status, body), (404, b""))


class ReleaseNotesAndCalcsumTests(unittest.TestCase):
    def test_parse_git_log_entries(self) -> None:
        raw = (
            "1111111aaaa\x1f1111111\x1f2026-12-01\x1f"
            "Merge pull request #1097 from user/branch\x1f\nUpdate machines.json\n\x1e"
            "2222222bbbb\x1f2222222\x1f2026-12-02\x1f"
            "Fix serdes lane swap (#1100)\x1f\x1e"
            "3333333cccc\x1f3333333\x1f2026-12-03\x1f"
            "Direct commit [WIP]\x1f\x1e"
        )
        entries = grn.parse_git_log_entries(raw)
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0].pr_number, "1097")
        self.assertEqual(entries[0].title, "Update machines.json")
        self.assertEqual(entries[1].pr_number, "1100")
        self.assertEqual(entries[1].title, "Fix serdes lane swap")
        self.assertIsNone(entries[2].pr_number)
        self.assertEqual(
            grn.escape_markdown_text(entries[2].title),
            "Direct commit \\[WIP\\]",
        )

    def test_categorize_and_format(self) -> None:
        self.assertEqual(
            grn.categorize_change("Fix S1100W reset GPIO"),
            "S1100W-Specific Changes",
        )
        self.assertEqual(
            grn.categorize_change("Add Keeplink KP-9000 support"),
            "Other Board & Hardware Support",
        )
        self.assertEqual(
            grn.categorize_change("docs: update install guide"),
            "Documentation, Tests & Build Tooling",
        )
        self.assertEqual(
            grn.categorize_change("PHY: remove duplicated mdi setup"),
            "Firmware, Networking & Web UI",
        )

        entry = grn.ChangeEntry("abcdef1234567", "abcdef1", "2026-12-08", "Fix [UI]", "42")
        bullet = grn.format_change_bullet(entry, "logicog/RTLPlayground")
        self.assertIn("[#42](https://github.com/logicog/RTLPlayground/pull/42)", bullet)
        self.assertIn("Fix \\[UI\\]", bullet)

    def test_calcsum_valid_and_corrupted_update_image(self) -> None:
        valid_bytes = _build_minimal_update_image(b"RTLPLAYGROUND_TEST_PAYLOAD" * 4)
        calcsum_path = TOOLS_DIR / "calcsum.py"

        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as tf:
            tf.write(valid_bytes)
            tmp_path = tf.name
        try:
            ok_proc = subprocess.run(
                [sys.executable, str(calcsum_path), tmp_path],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            self.assertIn("magic: 12345678", ok_proc.stdout)

            corrupted = bytearray(valid_bytes)
            corrupted[-1] ^= 0xFF
            with open(tmp_path, "wb") as fh:
                fh.write(corrupted)

            bad_proc = subprocess.run(
                [sys.executable, str(calcsum_path), tmp_path],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_proc.returncode, 0)
        finally:
            os.remove(tmp_path)


if __name__ == "__main__":
    unittest.main()
