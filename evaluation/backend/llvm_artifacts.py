"""Host-side formal DEB acceptance; no extraction, execution or network access."""
from __future__ import annotations

import hashlib
import ctypes
from functools import lru_cache
import json
import os
from pathlib import Path, PurePosixPath
import signal
import struct
import subprocess
import tarfile
import threading

from backend.development_validation_artifacts import (
    ArtifactIdentityError,
    ArtifactPolicyError,
    verify_artifact_identity,
)


class FormalArtifactInfrastructureError(RuntimeError):
    """Organizer evidence, tools or supported inspection policy are incomplete."""


MAX_MEMBERS = 100_000
MAX_EXPANDED_BYTES = 2 * 1024**3
MAX_METADATA_BYTES = 1024**2
MAX_TOTAL_METADATA_BYTES = 64 * 1024**2
MAX_JSON_BYTES = 1024**2
STREAM_CHUNK = 64 * 1024
WATCHDOG_SECONDS = 60
REAP_SECONDS = 5
MAX_STATIC_ARCHIVE_BYTES = MAX_EXPANDED_BYTES
MAX_AR_DEPTH = 16
POLICY_ID = "formal-deb-elf64-le-llvm-target-v3"
MACHINES = {"amd64": 62, "arm64": 183, "riscv64": 243}
ALIASES = {"x86_64": "amd64", "aarch64": "arm64"}
_AR_FORMATS = {0x70000: "ar", 0x70001: "gnu-ar", 0x70002: "bsd-ar"}
_AR_METADATA = {
    "/": "gnu-symbol-table", "//": "gnu-string-table", "/SYM64/": "gnu-symbol-table-64",
    "__.SYMDEF": "bsd-symbol-table", "__.SYMDEF SORTED": "bsd-sorted-symbol-table",
    "__.SYMDEF_64": "bsd-symbol-table-64", "__.SYMDEF_64 SORTED": "bsd-sorted-symbol-table-64",
}
_AR_READ = ctypes.CFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.POINTER(ctypes.c_void_p))


def _policy():
    return {
        "id": POLICY_ID,
        "scope": "direct-tar-members-and-recursive-gnu-bsd-ar-objects",
        "foreign_elf_exclusions": [],
        "foreign_elf_policy": "reject-without-implicit-fixture-exceptions",
        "links": "counted-not-followed; all-regular-members-inspected",
        "nested_containers": "non-ar-containers-reported-not-recursively-inspected",
        "static_archives": "libarchive-gnu-bsd-ar; recursively-inspect-nested-ar; ELF64-LE-or-parsed-LLVM64-LE-target",
        "thin_archives": "unsupported; external-references-forbidden",
        "llvm_bitcode": "LLVM-18-parser; explicit-target-triple-and-64-bit-little-endian-data-layout; never-executed",
        "unknown_objects": "unsupported; Case-preflight-required",
        "sparse_and_special_files": "not-accepted",
    }


def _identity_error(message):
    error = ArtifactIdentityError(message)
    error.formal_artifact_policy = _policy()
    return error


def _infrastructure(message):
    error = FormalArtifactInfrastructureError(message)
    error.formal_artifact_policy = _policy()
    return error


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON field")
        value[key] = item
    return value


def _read_json(path, label):
    try:
        if (path.is_symlink() or any(parent.is_symlink() for parent in path.parents)
                or not path.is_file() or path.stat().st_size > MAX_JSON_BYTES):
            raise _infrastructure(label + " is not a bounded regular file.")
        with path.open("rb") as stream:
            data = stream.read(MAX_JSON_BYTES + 1)
        if len(data) > MAX_JSON_BYTES:
            raise _infrastructure(label + " exceeds its size limit.")
        value = json.loads(data, object_pairs_hook=_unique_object)
        if not isinstance(value, dict):
            raise _infrastructure(label + " must contain an object.")
        return value
    except (OSError, ValueError) as error:
        raise _infrastructure(label + " could not be read (" + type(error).__name__ + ").") from None


def _success_gate(baseline, output, result, boundary):
    if not isinstance(result, dict) or not isinstance(boundary, dict):
        raise _infrastructure("Result and boundary must be organizer evidence objects.")
    if (result.get("status") != "succeeded"
            or type(result.get("build_exit_code")) is not int or result["build_exit_code"] != 0
            or result.get("timed_out") is True
            or result.get("artifact_validation_passed") is not True
            or type(boundary.get("exit_code")) is not int or boundary["exit_code"] != 0
            or boundary.get("container_removed") is not True):
        raise _infrastructure("Final success lacks consistent build, artifact or container evidence.")
    artifacts = result.get("artifacts")
    if not isinstance(artifacts, list) or not all(isinstance(item, dict) for item in artifacts):
        raise _infrastructure("Artifact evidence must be a list of record objects.")
    binaries = [item for item in artifacts if item.get("kind") == "binary"]
    if not binaries:
        raise _infrastructure("Successful build has no binary artifact evidence.")
    manifest = _read_json(baseline / "manifest.json", "Official manifest")
    if manifest.get("package_type") != "deb":
        raise _infrastructure("Formal artifact policy supports Debian packages only.")
    build = manifest.get("build")
    if not isinstance(build, dict):
        raise _infrastructure("Official build metadata is missing.")
    if not isinstance(build.get("architecture"), str):
        raise _infrastructure("Official target ISA is missing or malformed.")
    target = ALIASES.get(build["architecture"], build["architecture"])
    if target not in MACHINES:
        raise _infrastructure("Official target ISA is unsupported.")
    diagnostics = _read_json(output / "build-diagnostics.json", "Build diagnostics")
    execution = diagnostics.get("execution")
    if (not isinstance(execution, dict) or execution.get("launched") is not True
            or execution.get("reached_real_build") is not True):
        raise _infrastructure("Build diagnostics do not prove a launched real build.")
    return target, binaries


class _BoundedTarInfo(tarfile.TarInfo):
    # Bound hidden PAX/GNU headers before tarfile buffers or recursively parses them.
    def _proc_member(self, archive):
        archive.formal_headers = getattr(archive, "formal_headers", 0) + 1
        depth = getattr(archive, "formal_depth", 0)
        if archive.formal_headers > MAX_MEMBERS or depth >= 16:
            raise _identity_error("DEB payload exceeds the member/header or nesting limit.")
        if self.size < 0 or self.size > MAX_EXPANDED_BYTES:
            raise _identity_error("DEB payload member exceeds the expanded byte limit.")
        if self.type == tarfile.GNUTYPE_SPARSE:
            raise _identity_error("Sparse DEB members are excluded by the explicit inspection policy.")
        if self.type in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE,
                         tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK):
            total = getattr(archive, "formal_metadata_bytes", 0) + self.size
            if self.size > MAX_METADATA_BYTES or total > MAX_TOTAL_METADATA_BYTES:
                raise _identity_error("DEB extended metadata exceeds the inspection limit.")
            archive.formal_metadata_bytes = total
        archive.formal_depth = depth + 1
        try:
            return super()._proc_member(archive)
        finally:
            archive.formal_depth = depth

    def _proc_gnusparse_00(self, *args):
        raise _identity_error("Sparse DEB members are excluded by the explicit inspection policy.")

    _proc_gnusparse_01 = _proc_gnusparse_00
    _proc_gnusparse_10 = _proc_gnusparse_00


class _BoundedReader:
    def __init__(self, pipe, expired):
        self.pipe = pipe
        self.expired = expired
        self.total = 0

    def read(self, size):
        if self.expired.is_set():
            raise _infrastructure("Payload inspector exceeded its watchdog deadline.")
        if size < 0:
            raise _infrastructure("Unbounded payload stream read was requested.")
        block = self.pipe.read(min(size, STREAM_CHUNK))
        self.total += len(block)
        budget = (MAX_EXPANDED_BYTES + MAX_MEMBERS * 1024
                  + MAX_TOTAL_METADATA_BYTES + STREAM_CHUNK)
        if self.total > budget:
            raise _identity_error("DEB tar stream exceeds its bounded payload budget.")
        return block


def _member_name(name):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\x00" in name:
        raise _identity_error("DEB payload contains an unsafe member path.")
    return path.as_posix()


def _container_format(header):
    for magic, label in ((b"!<arch>\n", "ar"), (b"!<thin>\n", "thin-ar"),
                         (b"\x1f\x8b", "gzip"), (b"BZh", "bzip2"),
                         (b"\xfd7zXZ\x00", "xz"), (b"\x28\xb5\x2f\xfd", "zstd"),
                         (b"PK\x03\x04", "zip")):
        if header.startswith(magic):
            return label
    return None


def _elf_machine(header, architecture):
    if not header.startswith(b"\x7fELF"):
        return None
    if (len(header) < 64 or header[4:7] != b"\x02\x01\x01"
            or struct.unpack_from("<I", header, 20)[0] != 1
            or struct.unpack_from("<H", header, 52)[0] != 64):
        raise _identity_error("DEB contains an invalid, non-64-bit or non-little-endian ELF header.")
    machine = struct.unpack_from("<H", header, 18)[0]
    if architecture == "all":
        raise _identity_error("Architecture all package contains native ELF content.")
    if machine != MACHINES[architecture]:
        raise _identity_error("DEB ELF ISA differs from its official target; no fixture exclusion is approved.")
    return machine


@lru_cache(maxsize=1)
def _libarchive_api():
    """Load the organizer's system parser lazily; script-only packages need none."""
    name = os.environ.get("BB_FORMAL_ARTIFACT_LIBARCHIVE")
    if name is not None and not Path(name).is_absolute():
        raise _infrastructure("Configured libarchive must be an absolute trusted library path.")
    name = name or ("archive.dll" if os.name == "nt" else "libarchive.so.13")
    directory = None
    try:
        if os.name == "nt" and Path(name).is_absolute():
            directory = os.add_dll_directory(str(Path(name).parent))
        library = ctypes.CDLL(name)
        pointer, size = ctypes.c_void_p, ctypes.c_size_t
        mode = ctypes.c_ushort if os.name == "nt" else ctypes.c_uint
        signatures = {
            "archive_version_string": (ctypes.c_char_p, []),
            "archive_read_new": (pointer, []),
            "archive_read_support_format_ar": (ctypes.c_int, [pointer]),
            "archive_read_support_filter_none": (ctypes.c_int, [pointer]),
            "archive_read_open": (ctypes.c_int, [pointer, pointer, pointer, _AR_READ, pointer]),
            "archive_read_next_header": (ctypes.c_int, [pointer, ctypes.POINTER(pointer)]),
            "archive_read_data": (ctypes.c_ssize_t, [pointer, pointer, size]),
            "archive_filter_bytes": (ctypes.c_int64, [pointer, ctypes.c_int]),
            "archive_format": (ctypes.c_int, [pointer]),
            "archive_entry_pathname": (ctypes.c_char_p, [pointer]),
            "archive_entry_size": (ctypes.c_int64, [pointer]),
            "archive_entry_filetype": (mode, [pointer]),
            "archive_read_free": (ctypes.c_int, [pointer]),
        }
        for symbol, (result, arguments) in signatures.items():
            function = getattr(library, symbol)
            function.restype, function.argtypes = result, arguments
        return library
    except (OSError, AttributeError) as error:
        raise _infrastructure("Trusted libarchive ar reader is unavailable (" + type(error).__name__ + ").") from None
    finally:
        if directory is not None:
            directory.close()


def _bitcode(header):
    return header.startswith((b"BC\xc0\xde", b"\xde\xc0\x17\x0b"))


@lru_cache(maxsize=1)
def _llvm_api():
    library = ctypes.CDLL('/usr/lib/llvm-18/lib/libLLVM.so.1')
    pointer = ctypes.c_void_p
    signatures = {
        'LLVMCreateMemoryBufferWithMemoryRangeCopy': (pointer, [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p]),
        'LLVMParseBitcode2': (ctypes.c_int, [pointer, ctypes.POINTER(pointer)]),
        'LLVMGetTarget': (ctypes.c_char_p, [pointer]),
        'LLVMGetDataLayoutStr': (ctypes.c_char_p, [pointer]),
        'LLVMGetModuleDataLayout': (pointer, [pointer]),
        'LLVMPointerSize': (ctypes.c_uint, [pointer]),
        'LLVMByteOrder': (ctypes.c_int, [pointer]),
        'LLVMDisposeModule': (None, [pointer]),
        'LLVMDisposeMemoryBuffer': (None, [pointer]),
    }
    for symbol, (result, arguments) in signatures.items():
        function = getattr(library, symbol)
        function.restype, function.argtypes = result, arguments
    return library


def _inspect_bitcode(stream, prefix, architecture, expired):
    payload = bytearray(prefix)
    while block := stream.read(STREAM_CHUNK):
        if expired.is_set():
            raise _infrastructure('LLVM inspection exceeded the payload watchdog deadline.')
        payload.extend(block)
        if len(payload) > MAX_STATIC_ARCHIVE_BYTES:
            raise _identity_error('LLVM object exceeds the accepted payload byte limit.')
    library = _llvm_api()
    buffer = library.LLVMCreateMemoryBufferWithMemoryRangeCopy(bytes(payload), len(payload), b'formal-artifact-review')
    module = ctypes.c_void_p()
    try:
        if library.LLVMParseBitcode2(buffer, ctypes.byref(module)) != 0:
            raise _identity_error('LLVM parser rejected malformed bitcode.')
        target = (library.LLVMGetTarget(module) or b'').decode('ascii')
        layout = library.LLVMGetDataLayoutStr(module) or b''
        target_arch = {'x86_64': 'amd64', 'aarch64': 'arm64', 'riscv64': 'riscv64'}.get(target.split('-')[0])
        if architecture == 'all' or target_arch != architecture:
            raise _identity_error('LLVM object target differs from its official target architecture.')
        data_layout = library.LLVMGetModuleDataLayout(module)
        if not layout or library.LLVMPointerSize(data_layout) != 8 or library.LLVMByteOrder(data_layout) != 1:
            raise _identity_error('LLVM object does not declare a 64-bit little-endian data layout.')
        return target
    finally:
        if module.value:
            library.LLVMDisposeModule(module)
        library.LLVMDisposeMemoryBuffer(buffer)


def _inspect_ar(stream, prefix, length, architecture, expired, member_budget, depth=1):
    if prefix.startswith(b"!<thin>\n"):
        raise _infrastructure("Thin ar is unsupported; external object references are forbidden.")
    if length > MAX_STATIC_ARCHIVE_BYTES:
        raise _infrastructure("Static archive exceeds the accepted payload byte limit.")
    if depth > MAX_AR_DEPTH:
        raise _infrastructure("Static archive nesting exceeds the supported inspection depth.")
    library = _libarchive_api()
    buffer = ctypes.create_string_buffer(STREAM_CHUNK)
    callback_error = []
    pending = prefix
    supplied = 0

    @_AR_READ
    def read_callback(_archive, _client, destination):
        nonlocal pending, supplied
        try:
            if expired.is_set():
                raise _infrastructure("Static archive inspection exceeded the payload watchdog deadline.")
            block = pending if pending else stream.read(STREAM_CHUNK)
            pending = b""
            supplied += len(block)
            if supplied > length or len(block) > STREAM_CHUNK:
                raise _identity_error("Static archive input exceeded its declared stream bounds.")
            ctypes.memmove(buffer, block, len(block))
            destination[0] = ctypes.cast(buffer, ctypes.c_void_p)
            return len(block)
        except BaseException as error:
            # Never let Python exceptions escape through a C callback ABI.
            if not callback_error:
                callback_error.append(error)
            return -1

    def check(code):
        if callback_error:
            raise callback_error[0]
        if expired.is_set():
            raise _infrastructure("Static archive inspection exceeded the payload watchdog deadline.")
        if code < 0:
            raise _identity_error("libarchive rejected malformed or truncated ar content.")
        return code

    archive = library.archive_read_new()
    if not archive:
        raise _infrastructure("libarchive could not allocate its ar reader.")
    count = objects = elf_count = 0
    metadata = {}
    machines = set()
    data_buffer = ctypes.create_string_buffer(STREAM_CHUNK)
    nested_archives = 0
    bitcode_count = 0
    bitcode_targets = set()

    class MemberReader:
        def __init__(self, size):
            self.remaining = size

        def read(self, request):
            request = min(request, self.remaining, STREAM_CHUNK)
            if request == 0:
                return b""
            amount = check(library.archive_read_data(archive, data_buffer, request))
            if amount == 0:
                raise _identity_error("Static archive member data is truncated.")
            if amount > request:
                raise _infrastructure("libarchive exceeded its bounded data buffer.")
            self.remaining -= amount
            return data_buffer.raw[:amount]

    try:
        for setup in (library.archive_read_support_filter_none, library.archive_read_support_format_ar):
            if setup(archive) != 0:
                raise _infrastructure("libarchive ar-only reader initialization failed.")
        check(library.archive_read_open(archive, None, None, read_callback, None))
        entry = ctypes.c_void_p()
        while True:
            status = check(library.archive_read_next_header(archive, ctypes.byref(entry)))
            if status == 1:
                break
            if status != 0 or not entry:
                raise _identity_error("libarchive returned an invalid ar member header.")
            count += 1
            if count > member_budget:
                raise _identity_error("DEB payload and static archive objects exceed the combined member limit.")
            raw_name = library.archive_entry_pathname(entry)
            size = library.archive_entry_size(entry)
            if raw_name is None or size < 0 or size > length:
                raise _identity_error("Static archive member identity or size is invalid.")
            name = raw_name.decode("utf-8", errors="surrogateescape")
            metadata_type = _AR_METADATA.get(name)
            if metadata_type:
                metadata[metadata_type] = metadata.get(metadata_type, 0) + 1
            else:
                _member_name(name)
                if library.archive_entry_filetype(entry) not in (0, 0o100000):
                    raise _identity_error("Static archive has a nonregular real object member.")
            member_stream = MemberReader(size)
            header = bytearray()
            while len(header) < min(64, size):
                header.extend(member_stream.read(64 - len(header)))
            if not metadata_type and header.startswith((b"!<arch>\n", b"!<thin>\n")):
                child = _inspect_ar(member_stream, bytes(header), size, architecture, expired,
                                    member_budget - count, depth + 1)
                count += child["visible_entries"]
                objects += child["object_members"]
                elf_count += child["elf_count"]
                machines.update(child["e_machines"])
                nested_archives += 1 + child["nested_archive_count"]
                bitcode_count += child['bitcode_count']
                bitcode_targets.update(child['bitcode_targets'])
            elif not metadata_type:
                objects += 1
                if _bitcode(header):
                    bitcode_targets.add(_inspect_bitcode(member_stream, header, architecture, expired))
                    bitcode_count += 1
                else:
                    machine = _elf_machine(header, architecture)
                    if machine is None:
                        raise _infrastructure("Unknown non-ELF real ar object is unsupported; Case preflight required.")
                    elf_count += 1
                    machines.add(machine)
            while member_stream.read(STREAM_CHUNK):
                pass
        if library.archive_format(archive) not in _AR_FORMATS:
            raise _identity_error("Static library did not decode as GNU/BSD ar.")
        # libarchive may report EOF before a short trailing header: require exact consumption.
        if library.archive_filter_bytes(archive, 0) != length or supplied != length:
            raise _identity_error("Static archive contains unconsumed or truncated trailing data.")
        return {"format": _AR_FORMATS[library.archive_format(archive)],
                "parser": library.archive_version_string().decode("ascii", errors="replace")[:128],
                "visible_entries": count, "object_members": objects, "elf_count": elf_count,
                "nested_archive_count": nested_archives,
                "bitcode_count": bitcode_count, "bitcode_targets": sorted(bitcode_targets),
                "e_machines": sorted(machines), "metadata_entries_skipped": metadata,
                "parser_metadata_policy": "GNU-symbol/string-tables-consumed-by-libarchive; BSD/SYM64-entries-explicitly-typed"}
    finally:
        if library.archive_read_free(archive) != 0:
            raise _infrastructure("libarchive ar reader cleanup could not be confirmed.")


def _walk_payload(reader, architecture):
    seen = set()
    expanded = files = links = elf_count = container_count = 0
    machines = set()
    containers = []
    ar_count = ar_elf_count = ar_members = direct_elf_count = 0
    static_archives = []
    bitcode_count = 0
    bitcode_targets = set()
    with tarfile.open(fileobj=reader, mode="r|", bufsize=STREAM_CHUNK,
                      tarinfo=_BoundedTarInfo) as archive:
        while (member := archive.next()) is not None:
            archive.members.clear()
            name = _member_name(member.name)
            if name in seen:
                raise _identity_error("DEB contains duplicate payload paths.")
            seen.add(name)
            if getattr(archive, "formal_headers", 0) + ar_members > MAX_MEMBERS or member.sparse is not None:
                raise _identity_error("DEB member count or sparse policy was violated.")
            if member.isdir() or member.issym() or member.islnk():
                if member.size:
                    raise _identity_error("DEB link/directory unexpectedly carries payload bytes.")
                links += int(member.issym() or member.islnk())
                continue
            if not member.isreg():
                raise _identity_error("Special DEB members require a separately reviewed policy.")
            files += 1
            expanded += member.size
            if member.size < 0 or expanded > MAX_EXPANDED_BYTES:
                raise _identity_error("DEB payload exceeds the cumulative expanded byte limit.")
            with archive.extractfile(member) as stream:
                header = stream.read(min(member.size, 64))
                if _bitcode(header):
                    bitcode_targets.add(_inspect_bitcode(stream, header, architecture, reader.expired))
                    bitcode_count += 1
                machine = _elf_machine(header, architecture)
                if machine is not None:
                    elf_count += 1
                    direct_elf_count += 1
                    machines.add(machine)
                kind = _container_format(header)
                if kind in {"ar", "thin-ar"}:
                    checked = _inspect_ar(stream, header, member.size, architecture, reader.expired,
                                          MAX_MEMBERS - getattr(archive, "formal_headers", 0) - ar_members)
                    ar_count += 1
                    ar_elf_count += checked["elf_count"]
                    ar_members += checked["visible_entries"]
                    elf_count += checked["elf_count"]
                    machines.update(checked["e_machines"])
                    bitcode_count += checked['bitcode_count']
                    bitcode_targets.update(checked['bitcode_targets'])
                    if len(static_archives) < 32:
                        static_archives.append({**checked, "member": name[:256],
                                                "member_name_truncated": len(name) > 256,
                                                "member_path_sha256": hashlib.sha256(
                                                    name.encode("utf-8", errors="surrogatepass")).hexdigest()})
                elif kind:
                    container_count += 1
                    if len(containers) < 32:
                        containers.append({"member": name[:256], "format": kind,
                                           "member_name_truncated": len(name) > 256,
                                           "member_path_sha256": hashlib.sha256(
                                               name.encode("utf-8", errors="surrogatepass")).hexdigest(),
                                           "policy": "not-recursively-inspected; not-ISA-certified"})
                while stream.read(STREAM_CHUNK):
                    pass
        # Consume even buffered tar padding so dpkg cannot stay blocked on stdout.
        padding = 0
        while block := archive.fileobj.read(STREAM_CHUNK):
            if any(block):
                raise _identity_error("DEB payload has nonzero content after its tar terminator.")
            padding += len(block)
        if padding < tarfile.BLOCKSIZE:
            raise _identity_error("DEB tar terminator is truncated.")
        headers = getattr(archive, "formal_headers", 0)
    return {
        "mode": "elf-and-llvm-targets" if bitcode_count else ("elf-headers" if elf_count else "metadata-only"),
        "bitcode_count": bitcode_count,
        "bitcode_targets": sorted(bitcode_targets),
        "architecture": architecture,
        "elf_class": 64 if elf_count else None,
        "endianness": "little" if elf_count else None,
        "e_machines": sorted(machines),
        "elf_count": elf_count,
        "direct_elf_count": direct_elf_count,
        "static_archive_count": ar_count,
        "static_archive_elf_count": ar_elf_count,
        "static_archive_visible_members": ar_members,
        "static_archive_samples": static_archives,
        "static_archive_samples_truncated": ar_count > len(static_archives),
        "regular_files": files,
        "tar_headers": headers,
        "links_not_followed": links,
        "expanded_bytes": expanded,
        "nested_container_count": container_count,
        "nested_container_samples": containers,
        "nested_container_samples_truncated": container_count > len(containers),
        "policy": _policy(),
    }


def _kill(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        process.kill()
    except OSError:
        pass


def _inspect_payload(path, architecture):
    expired = threading.Event()
    try:
        process = subprocess.Popen(
            ["dpkg-deb", "--fsys-tarfile", str(path)], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
            start_new_session=(os.name == "posix"), shell=False,
        )
    except OSError as error:
        raise _infrastructure("Payload inspector could not start (" + type(error).__name__ + ").") from None

    def timeout():
        expired.set()
        _kill(process)

    watchdog = threading.Timer(WATCHDOG_SECONDS, timeout)
    watchdog.daemon = True
    try:
        watchdog.start()
        if process.stdout is None:
            raise _infrastructure("Payload inspector did not provide its stdout pipe.")
        evidence = _walk_payload(_BoundedReader(process.stdout, expired), architecture)
        code = process.wait(timeout=REAP_SECONDS)
        if expired.is_set():
            raise _infrastructure("Payload inspector exceeded its watchdog deadline.")
        if code != 0:
            raise _identity_error("dpkg-deb could not decode the binary payload.")
        return evidence
    except (ArtifactIdentityError, FormalArtifactInfrastructureError):
        if expired.is_set():
            raise _infrastructure("Payload inspector exceeded its watchdog deadline.") from None
        raise
    except (OSError, ValueError, tarfile.TarError, EOFError, subprocess.SubprocessError) as error:
        if expired.is_set() or isinstance(error, subprocess.TimeoutExpired):
            raise _infrastructure("Payload inspector timed out or could not be reaped.") from None
        if isinstance(error, OSError):
            raise _infrastructure("Payload inspection I/O failed (" + type(error).__name__ + ").") from None
        raise _identity_error("Binary payload is not a valid bounded tar stream.") from None
    except RuntimeError as error:
        raise _infrastructure("Payload inspector could not run (" + type(error).__name__ + ").") from None
    finally:
        watchdog.cancel()
        _kill(process)
        try:
            process.wait(timeout=REAP_SECONDS)
        except (OSError, subprocess.SubprocessError):
            raise _infrastructure("Payload inspector cleanup could not be confirmed.") from None
        finally:
            if process.stdout is not None:
                process.stdout.close()
            if watchdog.ident is not None:
                watchdog.join(timeout=REAP_SECONDS)
        if watchdog.is_alive():
            raise _infrastructure("Payload watchdog cleanup could not be confirmed.")


def verify_formal_artifacts(baseline, output, result, boundary) -> list[dict]:
    """Accept only consistent organizer success and official-identity DEB payloads.

    Call only after the build container is gone. Returned policy/evidence is
    private scoring evidence, not participant-visible feedback or a build API.
    """
    try:
        baseline, output = Path(baseline), Path(output)
    except (TypeError, ValueError):
        raise _infrastructure("Official artifact roots must be filesystem paths.") from None
    target, binaries = _success_gate(baseline, output, result, boundary)
    try:
        identities = verify_artifact_identity(baseline, output, result)
    except ArtifactIdentityError:
        raise
    except (ArtifactPolicyError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise _infrastructure("Official identity could not be checked (" + type(error).__name__ + ").") from None
    if (not isinstance(identities, list) or len(identities) != len(binaries)
            or not identities or not all(isinstance(item, dict) for item in identities)):
        raise _infrastructure("Identity verifier returned incomplete binary evidence.")
    accepted, seen = [], set()
    for record, identity in zip(binaries, identities):
        if (not isinstance(record.get("path"), str)
                or identity.get("architecture") not in {target, "all"}
                or identity.get("sha256") != record.get("sha256")):
            raise _infrastructure("Binary evidence contradicts the official identity verifier.")
        path = output / record["path"]
        if path.resolve() in seen:
            raise _infrastructure("Successful result repeats the same binary artifact.")
        seen.add(path.resolve())
        evidence = _inspect_payload(path, identity["architecture"])
        try:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != identity["sha256"] or path.stat().st_size != record.get("size_bytes"):
                raise _identity_error("Binary artifact changed during payload inspection.")
        except OSError as error:
            raise _infrastructure("Binary artifact could not be reread (" + type(error).__name__ + ").") from None
        accepted.append({**identity, "artifact_path": record["path"],
                         "elf_count": evidence["elf_count"], "isa_evidence": evidence})
    return accepted
