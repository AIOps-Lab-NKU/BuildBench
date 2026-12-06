"""Offline tar/control fixtures; no DEB build, Docker, model or server calls."""
from __future__ import annotations

from copy import deepcopy
import ctypes
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


EXTRA = Path(__file__).resolve().parents[1]
from backend import development_validation_artifacts as identity_module
from backend import formal_artifacts as formal


def elf(machine, *, elf_class=2, endian=1, elf_type=3):
    header = bytearray(64)
    header[:7] = b"\x7fELF" + bytes((elf_class, endian, 1))
    struct.pack_into("<HHI", header, 16, elf_type, machine, 1)
    struct.pack_into("<H", header, 52, 64)
    return bytes(header)


def payload(entries, *, format=tarfile.USTAR_FORMAT):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=format) as archive:
        for name, content in entries:
            if isinstance(name, tarfile.TarInfo):
                item = name
            else:
                item = tarfile.TarInfo(name)
                item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
    return buffer.getvalue()


def static_archive(entries, *, format="gnu"):
    """Create inert in-memory fixtures with libarchive's real GNU/BSD writer."""
    library = formal._libarchive_api()
    pointer, size = ctypes.c_void_p, ctypes.c_size_t
    mode = ctypes.c_ushort if os.name == "nt" else ctypes.c_uint
    signatures = {
        "archive_write_new": (pointer, []),
        "archive_write_set_format_ar_svr4": (ctypes.c_int, [pointer]),
        "archive_write_set_format_ar_bsd": (ctypes.c_int, [pointer]),
        "archive_write_set_bytes_per_block": (ctypes.c_int, [pointer, ctypes.c_int]),
        "archive_write_open_memory": (ctypes.c_int, [pointer, pointer, size, ctypes.POINTER(size)]),
        "archive_entry_new": (pointer, []),
        "archive_entry_set_pathname": (None, [pointer, ctypes.c_char_p]),
        "archive_entry_set_size": (None, [pointer, ctypes.c_int64]),
        "archive_entry_set_filetype": (None, [pointer, ctypes.c_uint]),
        "archive_entry_set_perm": (None, [pointer, mode]),
        "archive_entry_free": (None, [pointer]),
        "archive_write_header": (ctypes.c_int, [pointer, pointer]),
        "archive_write_data": (ctypes.c_ssize_t, [pointer, pointer, size]),
        "archive_write_close": (ctypes.c_int, [pointer]),
        "archive_write_free": (ctypes.c_int, [pointer]),
    }
    for symbol, (result, arguments) in signatures.items():
        function = getattr(library, symbol)
        function.restype, function.argtypes = result, arguments
    archive = library.archive_write_new()
    buffer = ctypes.create_string_buffer(2 * 1024**2)
    used = size()
    try:
        setup = library.archive_write_set_format_ar_svr4 if format == "gnu" else library.archive_write_set_format_ar_bsd
        assert setup(archive) == 0
        assert library.archive_write_set_bytes_per_block(archive, 0) == 0
        assert library.archive_write_open_memory(archive, buffer, len(buffer), ctypes.byref(used)) == 0
        for name, content in entries:
            entry = library.archive_entry_new()
            try:
                library.archive_entry_set_pathname(entry, name.encode())
                library.archive_entry_set_size(entry, len(content))
                library.archive_entry_set_filetype(entry, 0o100000)
                library.archive_entry_set_perm(entry, 0o644)
                assert library.archive_write_header(archive, entry) == 0, "libarchive fixture header failed"
                assert library.archive_write_data(archive, content, len(content)) == len(content)
            finally:
                library.archive_entry_free(entry)
        assert library.archive_write_close(archive) == 0
        return buffer.raw[:used.value]
    finally:
        library.archive_write_free(archive)


class BoundedPipe(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.requests = []

    def read(self, size=-1):
        if size < 0 or size > formal.STREAM_CHUNK:
            raise AssertionError("Payload stdout must never be read unbounded or in oversized chunks.")
        self.requests.append(size)
        return super().read(size)


class FakeProcess:
    def __init__(self, data, code=0, *, stdout=None):
        self.stdout = stdout if stdout is not None else BoundedPipe(data)
        self.code = code
        self.pid = 123456789
        self.kills = 0
        self.waits = 0

    def kill(self):
        self.kills += 1

    def wait(self, timeout=None):
        self.waits += 1
        return self.code


class FormalArtifactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = EXTRA / "test-scratch"
        cls.created_scratch = not cls.scratch.exists()
        if cls.scratch.is_symlink():
            raise RuntimeError("Private test scratch must not be a symlink.")
        cls.scratch.mkdir(exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        if cls.created_scratch:
            cls.scratch.rmdir()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=self.scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.baseline = self.root / "official"
        (self.baseline / "input").mkdir(parents=True)
        self.output = self.root / "output"
        (self.output / "artifacts").mkdir(parents=True)
        self.manifest = {"package_type": "deb", "build": {
            "recipe": "input/original.dsc", "architecture": "aarch64"}}
        self.write_manifest()
        self.write_dsc()
        self.diagnostics = {"execution": {"launched": True, "reached_real_build": True}}
        self.write_diagnostics()
        self.result = {"status": "succeeded", "build_exit_code": 0,
                       "artifact_validation_passed": True, "artifacts": []}
        self.boundary = {"exit_code": 0, "container_removed": True}
        self.controls = {}
        self.payloads = {}
        self.processes = []
        self.control_calls = []
        self.spawn_calls = []
        self.artifact = self.add_binary("example", "arm64", [("usr/lib/example.so", elf(183))])
        query = patch.object(identity_module.subprocess, "run", side_effect=self.control_query)
        spawn = patch.object(formal.subprocess, "Popen", side_effect=self.spawn)
        # Prevent a fake PID from ever reaching a real process-group syscall on Linux.
        killpg = patch.object(formal.os, "killpg", create=True, side_effect=ProcessLookupError())
        for patcher in (killpg, query, spawn):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_manifest(self):
        (self.baseline / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def write_dsc(self):
        (self.baseline / "input/original.dsc").write_text(
            "Source: example\nVersion: 1:1.0-1\nPackage-List:\n"
            " example deb misc optional arch=any\n example-data deb misc optional arch=all\n",
            encoding="utf-8")

    def write_diagnostics(self):
        (self.output / "build-diagnostics.json").write_text(json.dumps(self.diagnostics), encoding="utf-8")

    def add_binary(self, package, architecture, entries):
        name = f"{package}_1.0-1_{architecture}.deb"
        path = self.output / "artifacts" / name
        data = b"offline-control-fixture:" + name.encode()
        path.write_bytes(data)
        self.controls[str(path)] = (
            f"Package: {package}\nSource: example\nVersion: 1:1.0-1\nArchitecture: {architecture}\n")
        self.payloads[str(path)] = payload(entries)
        self.result["artifacts"].append({"kind": "binary", "path": "artifacts/" + name,
            "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        return path

    def control_query(self, command, **kwargs):
        self.control_calls.append((command, kwargs))
        self.assertEqual(command[:2], ["dpkg-deb", "--field"])
        return subprocess.CompletedProcess(command, 0, stdout=self.controls[command[2]], stderr="")

    def spawn(self, command, **kwargs):
        self.spawn_calls.append((command, kwargs))
        self.assertEqual(command[:2], ["dpkg-deb", "--fsys-tarfile"])
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["start_new_session"], os.name == "posix")
        process = FakeProcess(self.payloads[command[2]])
        self.processes.append(process)
        return process

    def verify(self):
        return formal.verify_formal_artifacts(self.baseline, self.output, self.result, self.boundary)

    def assert_reaped(self):
        self.assertTrue(self.processes)
        for process in self.processes:
            self.assertGreaterEqual(process.kills, 1)
            self.assertGreaterEqual(process.waits, 1)
            self.assertTrue(process.stdout.closed)

    def test_each_target_isa_returns_trusted_identity_and_elf_evidence(self):
        for target, architecture, machine in [("aarch64", "arm64", 183),
                ("x86_64", "amd64", 62), ("riscv64", "riscv64", 243)]:
            with self.subTest(target=target):
                self.result["artifacts"] = []
                self.manifest["build"]["architecture"] = target
                self.write_manifest()
                self.add_binary("example", architecture, [("usr/bin/example", elf(machine))])
                records = self.verify()
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["version"], "1:1.0-1")
                self.assertEqual(records[0]["elf_count"], 1)
                self.assertEqual(records[0]["isa_evidence"]["e_machines"], [machine])
                self.assertEqual(records[0]["isa_evidence"]["endianness"], "little")
                self.assertEqual(records[0]["isa_evidence"]["policy"]["foreign_elf_exclusions"], [])
        self.assertEqual(len(self.control_calls), 3)
        self.assert_reaped()

    def test_success_gate_strictly_rejects_missing_false_boolean_and_nonzero_evidence(self):
        for key, values in {"status": [None, "failed"], "build_exit_code": [None, False, True, "0", 1, -1],
                "artifact_validation_passed": [None, False, 1, "true"]}.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    saved = self.result
                    self.result = {**saved, key: value}
                    with self.assertRaises(formal.FormalArtifactInfrastructureError):
                        self.verify()
                    self.result = saved
        self.assertEqual(self.control_calls, [])
        self.assertEqual(self.spawn_calls, [])

    def test_boundary_requires_strict_integer_zero_and_true_cleanup(self):
        for boundary in [{}, {"exit_code": False, "container_removed": True},
                {"exit_code": "0", "container_removed": True}, {"exit_code": 1, "container_removed": True},
                {"exit_code": 0, "container_removed": 1}, {"exit_code": 0, "container_removed": False}]:
            with self.subTest(boundary=boundary):
                self.boundary = boundary
                with self.assertRaises(formal.FormalArtifactInfrastructureError):
                    self.verify()
        self.assertFalse(self.processes)

    def test_timed_out_success_is_contradictory_evidence(self):
        self.result["timed_out"] = True
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            self.verify()

    def test_empty_nonbinary_and_malformed_artifact_receipts_are_infrastructure(self):
        for records in [None, {}, [], [None], [{"kind": "source"}]]:
            with self.subTest(records=records):
                self.result["artifacts"] = records
                with self.assertRaises(formal.FormalArtifactInfrastructureError):
                    self.verify()

    def test_launched_and_reached_real_build_are_both_strict_booleans(self):
        for key in ["launched", "reached_real_build"]:
            for value in [None, False, 1, "true"]:
                with self.subTest(key=key, value=value):
                    self.diagnostics = {"execution": {"launched": True, "reached_real_build": True, key: value}}
                    self.write_diagnostics()
                    with self.assertRaises(formal.FormalArtifactInfrastructureError):
                        self.verify()

    def test_missing_malformed_and_oversized_diagnostics_are_infrastructure(self):
        path = self.output / "build-diagnostics.json"
        path.unlink()
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            self.verify()
        for content in ["{", "[]", '{"execution": []}', '{"execution": {}}']:
            path.write_text(content, encoding="utf-8")
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()
        path.write_bytes(b" " * (formal.MAX_JSON_BYTES + 1))
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            self.verify()

    def test_duplicate_diagnostic_fields_are_contradictory_evidence(self):
        (self.output / "build-diagnostics.json").write_text(
            '{"execution":{"launched":false,"launched":true,"reached_real_build":true}}', encoding="utf-8")
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            self.verify()

    def test_deb_only_missing_manifest_and_unknown_target_fail_closed(self):
        for kind in [None, "rpm"]:
            self.manifest["package_type"] = kind
            self.write_manifest()
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()
        self.manifest["package_type"] = "deb"
        for architecture in [None, [], "ppc64el"]:
            self.manifest["build"]["architecture"] = architecture
            self.write_manifest()
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()
        (self.baseline / "manifest.json").unlink()
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            self.verify()

    def test_missing_official_dsc_and_inspector_are_infrastructure(self):
        (self.baseline / "input/original.dsc").unlink()
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            self.verify()
        self.write_dsc()
        with patch.object(identity_module.subprocess, "run", side_effect=FileNotFoundError("sensitive details")):
            with self.assertRaises(formal.FormalArtifactInfrastructureError) as caught:
                self.verify()
        self.assertNotIn("sensitive details", str(caught.exception))

    def test_identity_tool_timeout_is_infrastructure(self):
        with patch.object(identity_module.subprocess, "run", side_effect=subprocess.TimeoutExpired("tool", 30)):
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()

    def test_official_policy_exception_maps_to_infrastructure(self):
        with patch.object(formal, "verify_artifact_identity", side_effect=identity_module.ArtifactPolicyError("bad official policy")):
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()

    def test_wrong_package_version_source_or_architecture_remains_identity_error(self):
        control = self.controls[str(self.artifact)]
        for old, new in [("Package: example", "Package: foreign"), ("Version: 1:1.0-1", "Version: 2.0"),
                ("Source: example", "Source: foreign"), ("Architecture: arm64", "Architecture: amd64")]:
            with self.subTest(field=old):
                self.controls[str(self.artifact)] = control.replace(old, new)
                with self.assertRaises(identity_module.ArtifactIdentityError):
                    self.verify()
        self.assertFalse(self.processes)

    def test_changed_deb_hash_is_identity_error(self):
        self.artifact.write_bytes(b"different bytes")
        with self.assertRaises(identity_module.ArtifactIdentityError):
            self.verify()

    def test_all_package_with_native_elf_is_identity_error(self):
        self.result["artifacts"] = []
        self.add_binary("example-data", "all", [("usr/share/example/fixture", elf(183))])
        with self.assertRaises(identity_module.ArtifactIdentityError):
            self.verify()
        self.assert_reaped()

    def test_foreign_elf_fixture_is_not_silently_excluded(self):
        self.payloads[str(self.artifact)] = payload([("usr/share/tests/foreign-fixture", elf(62))])
        with self.assertRaises(identity_module.ArtifactIdentityError) as caught:
            self.verify()
        self.assertEqual(caught.exception.formal_artifact_policy["foreign_elf_exclusions"], [])
        self.assertIn("no fixture exclusion", str(caught.exception))
        self.assert_reaped()

    def test_wrong_elf_class_endian_and_truncated_header_are_identity_errors(self):
        for content in [elf(183, elf_class=1), elf(183, endian=2), b"\x7fELF", elf(243)]:
            with self.subTest(content=content[:7]):
                self.payloads[str(self.artifact)] = payload([("usr/lib/example.so", content)])
                with self.assertRaises(identity_module.ArtifactIdentityError):
                    self.verify()
        self.assert_reaped()

    def test_script_data_and_empty_packages_have_explicit_metadata_only_evidence(self):
        for entries in [[("usr/bin/script", b"#!/bin/sh\nexit 0\n")], [("usr/share/data", b"data")], []]:
            for package, architecture in [("example", "arm64"), ("example-data", "all")]:
                with self.subTest(entries=entries, architecture=architecture):
                    self.result["artifacts"] = []
                    self.add_binary(package, architecture, entries)
                    record = self.verify()[0]
                    self.assertEqual(record["elf_count"], 0)
                    self.assertEqual(record["isa_evidence"]["mode"], "metadata-only")
                    self.assertEqual(record["isa_evidence"]["e_machines"], [])
                    self.assertIsNone(record["isa_evidence"]["elf_class"])

    def test_multiple_packages_inspected_individually_with_no_host_extraction(self):
        self.add_binary("example-data", "all", [("usr/share/example/data", b"payload")])
        with patch.object(tarfile.TarFile, "extract", side_effect=AssertionError("host extraction forbidden")), patch.object(
                tarfile.TarFile, "extractall", side_effect=AssertionError("host extraction forbidden")):
            records = self.verify()
        self.assertEqual([record["elf_count"] for record in records], [1, 0])
        self.assertFalse((self.output / "usr").exists())
        self.assert_reaped()

    def test_late_foreign_elf_is_seen_after_large_nonelf_file(self):
        self.payloads[str(self.artifact)] = payload([("usr/share/large", b"a" * (4 * formal.STREAM_CHUNK)),
            ("usr/lib/wrong.so", elf(62))])
        with self.assertRaises(identity_module.ArtifactIdentityError):
            self.verify()
        self.assertGreater(len(self.processes[0].stdout.requests), 4)
        self.assert_reaped()

    def test_member_limit_and_cumulative_expanded_limit_fail_closed(self):
        self.payloads[str(self.artifact)] = payload([("one", b"1234"), ("two", b"5678")])
        for constant, limit in [("MAX_MEMBERS", 1), ("MAX_EXPANDED_BYTES", 7)]:
            with self.subTest(limit=constant), patch.object(formal, constant, limit):
                with self.assertRaises(identity_module.ArtifactIdentityError):
                    self.verify()
        self.assert_reaped()

    def test_expansion_budget_is_per_package_not_shared_between_packages(self):
        self.payloads[str(self.artifact)] = payload([("one", b"1234")])
        self.add_binary("example-data", "all", [("two", b"5678")])
        with patch.object(formal, "MAX_EXPANDED_BYTES", 4):
            self.assertEqual(len(self.verify()), 2)

    def test_symlink_hardlink_and_directory_are_counted_without_following(self):
        directory = tarfile.TarInfo("usr/lib")
        directory.type = tarfile.DIRTYPE
        link = tarfile.TarInfo("usr/lib/example-link")
        link.type, link.linkname = tarfile.SYMTYPE, "/outside/never-opened"
        hardlink = tarfile.TarInfo("usr/lib/example-hardlink")
        hardlink.type, hardlink.linkname = tarfile.LNKTYPE, "usr/lib/example.so"
        self.payloads[str(self.artifact)] = payload([(directory, b""), ("usr/lib/example.so", elf(183)),
            (link, b""), (hardlink, b"")])
        record = self.verify()[0]
        self.assertEqual(record["elf_count"], 1)
        self.assertEqual(record["isa_evidence"]["links_not_followed"], 2)

    def test_duplicate_traversal_and_special_members_are_rejected(self):
        fifo = tarfile.TarInfo("fifo")
        fifo.type = tarfile.FIFOTYPE
        for entries in [[("../outside", b"x")], [("same", b"a"), ("same", b"b")], [(fifo, b"")]]:
            with self.subTest(entries=entries):
                self.payloads[str(self.artifact)] = payload(entries)
                with self.assertRaises(identity_module.ArtifactIdentityError):
                    self.verify()

    def test_gnu_longname_and_bounded_pax_headers_are_supported(self):
        name = "usr/share/" + "long/" * 30 + "example.so"
        for format in [tarfile.GNU_FORMAT, tarfile.PAX_FORMAT]:
            with self.subTest(format=format):
                self.payloads[str(self.artifact)] = payload([(name, elf(183))], format=format)
                self.assertEqual(self.verify()[0]["elf_count"], 1)

    def test_oversized_extended_header_is_rejected_before_buffering(self):
        header = tarfile.TarInfo("pax")
        header.type, header.size = tarfile.XHDTYPE, formal.MAX_METADATA_BYTES + 1
        self.payloads[str(self.artifact)] = header.tobuf() + b"\0" * 1024
        with self.assertRaises(identity_module.ArtifactIdentityError):
            self.verify()
        self.assertLessEqual(max(self.processes[0].stdout.requests), formal.STREAM_CHUNK)

    def test_sparse_payload_requires_explicit_review_instead_of_skipping(self):
        header = tarfile.TarInfo("sparse")
        header.type = tarfile.GNUTYPE_SPARSE
        self.payloads[str(self.artifact)] = header.tobuf(format=tarfile.GNU_FORMAT) + b"\0" * 1024
        with self.assertRaises(identity_module.ArtifactIdentityError):
            self.verify()

    def test_real_gnu_and_bsd_archives_support_all_three_target_isas(self):
        for format in ["gnu", "bsd"]:
            for target, architecture, machine in [("aarch64", "arm64", 183),
                    ("x86_64", "amd64", 62), ("riscv64", "riscv64", 243)]:
                with self.subTest(format=format, architecture=architecture):
                    self.manifest["build"]["architecture"] = target
                    self.write_manifest()
                    self.result["artifacts"] = []
                    ar = static_archive([("one.o", elf(machine, elf_type=1)),
                                         ("two.o", elf(machine, elf_type=1))], format=format)
                    self.add_binary("example", architecture, [("usr/lib/libexample.a", ar)])
                    evidence = self.verify()[0]["isa_evidence"]
                    self.assertEqual(evidence["static_archive_elf_count"], 2)
                    self.assertEqual(evidence["direct_elf_count"], 0)
                    self.assertEqual(evidence["elf_count"], 2)
                    self.assertEqual(evidence["e_machines"], [machine])
                    self.assertEqual(evidence["mode"], "elf-headers")
                    self.assertTrue(evidence["static_archive_samples"][0]["parser"].startswith("libarchive "))
        self.assert_reaped()

    def test_gnu_longname_and_format_metadata_are_parsed_by_real_libarchive(self):
        name = "a-very-long-object-file-name.o"
        ar = static_archive([("/", b"\0" * 8), ("//", name.encode() + b"/\n"),
                             (name, elf(183, elf_type=1))])
        self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
        item = self.verify()[0]["isa_evidence"]["static_archive_samples"][0]
        self.assertEqual(item["format"], "gnu-ar")
        self.assertEqual(item["object_members"], 1)
        self.assertIn("GNU-symbol/string-tables-consumed-by-libarchive", item["parser_metadata_policy"])

    def test_bsd_longname_and_symbol_table_have_explicit_metadata_types(self):
        name = "a-very-long-bsd-object-name.o"
        ar = static_archive([("__.SYMDEF SORTED", b"\0" * 8), (name, elf(183, elf_type=1))], format="bsd")
        self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
        item = self.verify()[0]["isa_evidence"]["static_archive_samples"][0]
        self.assertEqual(item["format"], "bsd-ar")
        self.assertEqual(item["metadata_entries_skipped"], {"bsd-sorted-symbol-table": 1})
        self.assertEqual(item["elf_count"], 1)

    def test_gnu_sym64_and_all_bsd_symbol_index_names_are_explicit_metadata(self):
        cases = [("gnu", "/SYM64/", "gnu-symbol-table-64"),
                 ("bsd", "__.SYMDEF", "bsd-symbol-table"),
                 ("bsd", "__.SYMDEF_64", "bsd-symbol-table-64"),
                 ("bsd", "__.SYMDEF_64 SORTED", "bsd-sorted-symbol-table-64")]
        for format, name, kind in cases:
            with self.subTest(format=format, name=name):
                ar = static_archive([(name, b"\0" * 8), ("one.o", elf(183, elf_type=1))], format=format)
                self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
                evidence = self.verify()[0]["isa_evidence"]["static_archive_samples"][0]
                self.assertEqual(evidence["metadata_entries_skipped"], {kind: 1})
                self.assertEqual(evidence["elf_count"], 1)

    def test_symbol_name_prefix_is_not_a_metadata_exclusion(self):
        ar = static_archive([("__.SYMDEF-extra.o", b"unknown")], format="bsd")
        self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            self.verify()

    def test_empty_ar_is_explicit_metadata_only_not_verified_native_code(self):
        self.payloads[str(self.artifact)] = payload([("usr/lib/empty.a", b"!<arch>\n")])
        evidence = self.verify()[0]["isa_evidence"]
        self.assertEqual(evidence["mode"], "metadata-only")
        self.assertEqual(evidence["static_archive_count"], 1)
        self.assertEqual(evidence["static_archive_elf_count"], 0)

    def test_duplicate_ar_names_are_all_checked_not_only_the_first_member(self):
        for second, accepted in [(183, True), (62, False)]:
            with self.subTest(second=second):
                ar = static_archive([("same.o", elf(183, elf_type=1)), ("same.o", elf(second, elf_type=1))])
                self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
                if accepted:
                    self.assertEqual(self.verify()[0]["elf_count"], 2)
                else:
                    with self.assertRaises(identity_module.ArtifactIdentityError):
                        self.verify()

    def test_ar_foreign_class_endian_and_truncated_elf_are_identity_errors(self):
        for content in [elf(62), elf(183, elf_class=1), elf(183, endian=2), b"\x7fELF"]:
            with self.subTest(content=content[:7]):
                ar = static_archive([("one.o", content)])
                self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
                with self.assertRaises(identity_module.ArtifactIdentityError):
                    self.verify()
        self.assert_reaped()

    def test_architecture_all_cannot_hide_native_elf_inside_ar(self):
        self.result["artifacts"] = []
        ar = static_archive([("one.o", elf(183, elf_type=1))])
        self.add_binary("example-data", "all", [("usr/share/fixture.a", ar)])
        with self.assertRaises(identity_module.ArtifactIdentityError):
            self.verify()

    def test_thin_ar_external_references_are_rejected_without_loading_or_opening_them(self):
        self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", b"!<thin>\n")])
        with patch.object(formal, "_libarchive_api", side_effect=AssertionError("thin archive must not be opened")):
            with self.assertRaises(formal.FormalArtifactInfrastructureError) as caught:
                self.verify()
        self.assertIn("external-references-forbidden", caught.exception.formal_artifact_policy["thin_archives"])

    def test_llvm_raw_wrapped_and_unknown_real_objects_are_explicitly_unsupported(self):
        for content in [b"BC\xc0\xde" + b"bitcode", b"\xde\xc0\x17\x0bwrapped-bitcode", b"unknown object", b""]:
            with self.subTest(content=content[:4]):
                ar = static_archive([("one.o", content)])
                self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
                with self.assertRaises(formal.FormalArtifactInfrastructureError) as caught:
                    self.verify()
                self.assertIn("Case-preflight-required", caught.exception.formal_artifact_policy["llvm_bitcode_and_unknown_objects"])

    def test_direct_bitcode_is_not_misclassified_as_metadata_only_data(self):
        self.payloads[str(self.artifact)] = payload([("usr/lib/one.bc", b"BC\xc0\xdecode")])
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            self.verify()

    def test_ar_member_and_byte_limits_are_checked_before_acceptance(self):
        ar = static_archive([("one.o", elf(183)), ("two.o", elf(183))])
        self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
        with patch.object(formal, "MAX_MEMBERS", 2):
            with self.assertRaises(identity_module.ArtifactIdentityError):
                self.verify()
        with patch.object(formal, "MAX_STATIC_ARCHIVE_BYTES", 8):
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()

    def test_tar_extension_headers_and_ar_objects_share_the_member_budget(self):
        ar = static_archive([("one.o", elf(183, elf_type=1))])
        name = "usr/lib/" + "long/" * 25 + "libexample.a"
        self.payloads[str(self.artifact)] = payload([(name, ar)], format=tarfile.PAX_FORMAT)
        with patch.object(formal, "MAX_MEMBERS", 2):
            with self.assertRaises(identity_module.ArtifactIdentityError):
                self.verify()
        with patch.object(formal, "MAX_MEMBERS", 3):
            self.assertEqual(self.verify()[0]["elf_count"], 1)

    def test_malformed_truncated_and_trailing_ar_data_are_identity_errors(self):
        ar = static_archive([("one.o", elf(183, elf_type=1))])
        for data in [b"!<arch>\ninvalid", ar[:-1], ar + b"junk"]:
            with self.subTest(size=len(data)):
                self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", data)])
                with self.assertRaises(identity_module.ArtifactIdentityError):
                    self.verify()

    def test_script_only_package_does_not_load_ar_parser_or_require_native_output(self):
        self.result["artifacts"] = []
        self.add_binary("example-data", "all", [("usr/bin/script", b"#!/bin/sh\necho script\n")])
        with patch.object(formal, "_libarchive_api", side_effect=AssertionError("script packages need no ar parser")):
            evidence = self.verify()[0]["isa_evidence"]
        self.assertEqual(evidence["mode"], "metadata-only")
        self.assertEqual(evidence["static_archive_count"], 0)

    def test_static_member_stream_is_bounded_and_watchdog_errors_cross_ffi_safely(self):
        ar = static_archive([("one.o", elf(183, elf_type=1))])
        stream = BoundedPipe(ar[64:])
        evidence = formal._inspect_ar(stream, ar[:64], len(ar), "arm64", threading.Event(), 100)
        self.assertEqual(evidence["elf_count"], 1)
        self.assertLessEqual(max(stream.requests), formal.STREAM_CHUNK)
        expired = threading.Event()
        expired.set()
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            formal._inspect_ar(BoundedPipe(ar[64:]), ar[:64], len(ar), "arm64", expired, 100)

    def test_static_archive_adds_no_host_files_and_uses_no_tar_extraction(self):
        ar = static_archive([("one.o", elf(183, elf_type=1))])
        self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
        before = {path.relative_to(self.root) for path in self.root.rglob("*")}
        with patch.object(tarfile.TarFile, "extract", side_effect=AssertionError("no host extraction")), patch.object(
                tarfile.TarFile, "extractall", side_effect=AssertionError("no host extraction")):
            self.assertEqual(self.verify()[0]["elf_count"], 1)
        self.assertEqual(before, {path.relative_to(self.root) for path in self.root.rglob("*")})

    def test_missing_static_parser_is_infrastructure_not_an_unverified_success(self):
        ar = static_archive([("one.o", elf(183, elf_type=1))])
        self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
        with patch.object(formal, "_libarchive_api", side_effect=formal.FormalArtifactInfrastructureError("parser unavailable")):
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()

    def test_ar_cleanup_runs_on_success_and_foreign_elf_rejection(self):
        library = formal._libarchive_api()

        class TrackingApi:
            def __init__(self):
                self.freed = 0

            def __getattr__(self, name):
                return getattr(library, name)

            def archive_read_free(self, archive):
                self.freed += 1
                return library.archive_read_free(archive)

        for machine in [183, 62]:
            tracker = TrackingApi()
            ar = static_archive([("one.o", elf(machine, elf_type=1))])
            self.payloads[str(self.artifact)] = payload([("usr/lib/libexample.a", ar)])
            with patch.object(formal, "_libarchive_api", return_value=tracker):
                if machine == 183:
                    self.verify()
                else:
                    with self.assertRaises(identity_module.ArtifactIdentityError):
                        self.verify()
            self.assertEqual(tracker.freed, 1)

    def test_compressed_data_has_explicit_uninspected_container_policy_record(self):
        self.payloads[str(self.artifact)] = payload([("usr/share/doc/data.gz", b"\x1f\x8bopaque-data")])
        evidence = self.verify()[0]["isa_evidence"]
        self.assertEqual(evidence["mode"], "metadata-only")
        self.assertEqual(evidence["nested_container_count"], 1)
        self.assertEqual(evidence["nested_container_samples"][0]["format"], "gzip")
        self.assertIn("not-ISA-certified", evidence["nested_container_samples"][0]["policy"])

    def test_corrupt_truncated_and_trailing_payload_are_identity_errors(self):
        valid = self.payloads[str(self.artifact)]
        for data in [b"not a tar", valid[:600], valid + b"unexamined archive"]:
            with self.subTest(size=len(data)):
                self.payloads[str(self.artifact)] = data
                with self.assertRaises(identity_module.ArtifactIdentityError):
                    self.verify()
        self.assert_reaped()

    def test_nonzero_dpkg_exit_rejects_even_a_valid_tar(self):
        process = FakeProcess(self.payloads[str(self.artifact)], code=2)
        with patch.object(formal.subprocess, "Popen", return_value=process):
            with self.assertRaises(identity_module.ArtifactIdentityError):
                self.verify()
        self.assertGreaterEqual(process.kills, 1)
        self.assertGreaterEqual(process.waits, 2)
        self.assertTrue(process.stdout.closed)

    def test_short_serial_stdout_reads_do_not_hide_elf(self):
        class ShortPipe(BoundedPipe):
            def read(self, size=-1):
                return super().read(min(size, 17))

        process = FakeProcess(b"", stdout=ShortPipe(self.payloads[str(self.artifact)]))
        with patch.object(formal.subprocess, "Popen", return_value=process):
            self.assertEqual(self.verify()[0]["elf_count"], 1)
        self.assertGreaterEqual(process.kills, 1)
        self.assertTrue(process.stdout.closed)

    def test_changed_artifact_after_identity_check_is_not_accepted(self):
        def changed(command, **kwargs):
            process = self.spawn(command, **kwargs)
            self.artifact.write_bytes(b"changed while inspector starts")
            return process

        with patch.object(formal.subprocess, "Popen", side_effect=changed):
            with self.assertRaises(identity_module.ArtifactIdentityError):
                self.verify()
        self.assert_reaped()

    def test_watchdog_start_failure_still_kills_and_waits(self):
        with patch.object(formal.threading.Timer, "start", side_effect=RuntimeError("thread limit")):
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()
        self.assert_reaped()

    def test_spawn_error_is_safe_infrastructure_error(self):
        with patch.object(formal.subprocess, "Popen", side_effect=FileNotFoundError("private tool args")):
            with self.assertRaises(formal.FormalArtifactInfrastructureError) as caught:
                self.verify()
        self.assertNotIn("private tool args", str(caught.exception))

    def test_watchdog_interrupts_blocked_stdout_and_reaps(self):
        killed = threading.Event()

        class BlockingPipe(BoundedPipe):
            def read(self, size=-1):
                killed.wait(timeout=2)
                return b""

        process = FakeProcess(b"", stdout=BlockingPipe(b""))

        def kill():
            process.kills += 1
            killed.set()

        process.kill = kill
        started = time.monotonic()
        with patch.object(formal, "WATCHDOG_SECONDS", 0.03), patch.object(formal.subprocess, "Popen", return_value=process):
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertTrue(killed.is_set())
        self.assertGreaterEqual(process.waits, 1)
        self.assertTrue(process.stdout.closed)

    def test_wait_timeout_and_cleanup_failure_are_infrastructure(self):
        process = FakeProcess(self.payloads[str(self.artifact)])
        process.wait = lambda timeout=None: (_ for _ in ()).throw(subprocess.TimeoutExpired("tool", timeout))
        with patch.object(formal.subprocess, "Popen", return_value=process):
            with self.assertRaises(formal.FormalArtifactInfrastructureError):
                self.verify()
        self.assertTrue(process.stdout.closed)

    def test_incomplete_or_duplicate_identity_receipts_are_infrastructure(self):
        for checked in [[], None, [{}]]:
            with self.subTest(checked=checked), patch.object(formal, "verify_artifact_identity", return_value=checked):
                with self.assertRaises(formal.FormalArtifactInfrastructureError):
                    self.verify()
        self.result["artifacts"].append(deepcopy(self.result["artifacts"][0]))
        with self.assertRaises(formal.FormalArtifactInfrastructureError):
            self.verify()

    def test_unchanged_official_materials_and_no_result_mutation(self):
        result = deepcopy(self.result)
        boundary = deepcopy(self.boundary)
        before = {path.relative_to(self.root): path.read_bytes()
                  for path in self.root.rglob("*") if path.is_file()}
        self.verify()
        after = {path.relative_to(self.root): path.read_bytes()
                 for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(result, self.result)
        self.assertEqual(boundary, self.boundary)


if __name__ == "__main__":
    unittest.main()
