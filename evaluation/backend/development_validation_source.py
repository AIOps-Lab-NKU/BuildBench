"""Preflight and loss-checked Debian source assembly for development uploads.

The CLI runs in an offline, unprivileged packaging container. It never runs
debian/rules, installs dependencies, or compiles participant code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from email.parser import Parser
from pathlib import Path, PurePosixPath


class SourceInputError(ValueError):
    """The participant input cannot be assembled without losing changes."""


class SourceAssemblyError(RuntimeError):
    """Organizer materials or packaging tools are unavailable."""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def control(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding='utf-8')
        if text.startswith('-----BEGIN PGP SIGNED MESSAGE-----'):
            text = text.split('\n\n', 1)[1].split('\n-----BEGIN PGP SIGNATURE-----', 1)[0]
            text = '\n'.join(line[2:] if line.startswith('- ') else line for line in text.splitlines())
    except (OSError, UnicodeError, IndexError) as error:
        raise SourceInputError('The Debian source control file is missing or not readable UTF-8 text.') from error
    message = Parser().parsestr(text.strip() + '\n')
    if len(message.keys()) != len(set(key.lower() for key in message.keys())):
        raise SourceInputError('Source control contains duplicate fields.')
    return {key.lower(): str(value).strip() for key, value in message.items()}


def source_files(dsc: Path, *, verify_hashes: bool) -> dict[str, dict[str, object]]:
    fields = control(dsc)
    result = {}
    for line in fields.get('checksums-sha256', '').splitlines():
        parts = line.split()
        if len(parts) != 3:
            raise SourceInputError('The .dsc has an invalid Checksums-Sha256 entry.')
        digest, size, name = parts
        if (not re.fullmatch(r'[0-9a-fA-F]{64}', digest)
                or not size.isdigit() or name in {'.', '..'}
                or PurePosixPath(name).name != name or '\\' in name
                or ':' in name or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.+~_-]*', name)):
            raise SourceInputError('The .dsc has an unsafe or invalid source file entry.')
        path = dsc.parent / name
        if name in result or path.is_symlink() or not path.is_file():
            raise SourceInputError(f'Required source package file is missing or invalid: input/{name}. Include every file referenced by the .dsc.')
        if path.stat().st_size != int(size) or (verify_hashes and sha256(path) != digest.lower()):
            raise SourceInputError(f'Source package checksum or size mismatch: input/{name}. Rebuild the .dsc after changing its companion archives, or upload the unpacked repaired source tree.')
        result[name] = {'sha256': digest.lower(), 'bytes': int(size)}
    if not result:
        raise SourceInputError('The .dsc must declare Checksums-Sha256 for its source archives.')
    files_names = {line.split()[-1] for line in fields.get('files', '').splitlines() if line.split()}
    if files_names != set(result):
        raise SourceInputError('The .dsc Files and Checksums-Sha256 entries disagree.')
    return result


def inspect_source_input(baseline: Path, submitted: Path, *, verify_hashes: bool = False) -> dict:
    manifest_path = baseline / 'manifest.json'
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else {}
        recipe = manifest.get('build', {}).get('recipe', '')
    except (OSError, ValueError, AttributeError) as error:
        raise SourceAssemblyError('The official Case manifest is unavailable.') from error
    if not recipe.endswith('.dsc'):
        return {'mode': 'source-package', 'recipe': recipe}
    if len(PurePosixPath(recipe).parts) != 2 or not recipe.startswith('input/') or '\\' in recipe:
        raise SourceAssemblyError('The official Debian build recipe is invalid.')
    original = baseline / recipe
    try:
        fields = control(original)
        source_files(original, verify_hashes=verify_hashes)
    except (OSError, ValueError, IndexError) as error:
        raise SourceAssemblyError('The official Debian source package is incomplete or invalid.') from error
    identity = {'package': fields.get('source'), 'version': fields.get('version'), 'format': fields.get('format')}
    if not identity['package'] or not identity['version']:
        raise SourceAssemblyError('The official Debian source identity is missing.')
    inp = submitted / 'input'
    dscs = list(inp.glob('*.dsc'))
    if dscs:
        if (inp / 'debian').exists():
            raise SourceInputError('Do not mix a .dsc source package with an unpacked debian/ tree in worktree/input/. Choose one input format.')
        uploaded = submitted / recipe
        if len(dscs) != 1 or not uploaded.is_file() or uploaded.is_symlink():
            raise SourceInputError(f'Expected exactly one source recipe: {recipe}. Alternatively submit the complete unpacked source with debian/ directly inside worktree/input/.')
        uploaded_fields = control(uploaded)
        if any(uploaded_fields.get(key) != fields.get(key) for key in ('source', 'version', 'format')):
            raise SourceInputError('Preserve the official source package name, version and source format when preparing this Case.')
        source_files(uploaded, verify_hashes=verify_hashes)
        return {'mode': 'source-package', 'recipe': recipe, **identity}
    for name in ('control', 'changelog', 'rules'):
        path = inp / 'debian' / name
        if not path.is_file() or path.is_symlink():
            raise SourceInputError(f'worktree/input/ must contain either the complete .dsc source package or an unpacked source tree with debian/control, debian/changelog and debian/rules directly inside it. Missing: debian/{name}. Do not add an extra package folder.')
    try:
        uploaded_fields = control(inp / 'debian/control')
        first = (inp / 'debian/changelog').read_text(encoding='utf-8').splitlines()[0]
        match = re.match(r'^(\S+)\s+\(([^)]+)\)', first)
        if (not match or match.groups() != (identity['package'], identity['version'])
                or uploaded_fields.get('source') != identity['package']):
            raise SourceInputError('Preserve the official package name and version in debian/control and debian/changelog.')
        format_path = inp / 'debian/source/format'
        if format_path.exists() and format_path.read_text(encoding='utf-8').strip() != identity['format']:
            raise SourceInputError('Preserve the official debian/source/format for this Case.')
    except (OSError, UnicodeError, IndexError) as error:
        raise SourceInputError('The uploaded Debian control or changelog is not readable UTF-8 text.') from error
    if identity['format'] not in {'1.0', '3.0 (quilt)', '3.0 (native)'}:
        raise SourceInputError('This source format requires a complete .dsc package upload; automatic tree packaging is not available for it.')
    return {'mode': 'unpacked-source', 'recipe': recipe, **identity}


def _run(args: list[str], cwd: Path, *, organizer: bool = False) -> None:
    completed = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace', timeout=600)
    print(completed.stdout, flush=True)
    if completed.returncode:
        error = SourceAssemblyError if organizer else SourceInputError
        raise error('Debian source packaging failed before target compilation. See the source assembly log for details.')


def tree_files(root: Path) -> dict[str, tuple[str, bool]]:
    result = {}
    for path in sorted(root.rglob('*')):
        relative = path.relative_to(root).as_posix()
        if relative == '.pc' or relative.startswith('.pc/'):
            continue
        if path.is_symlink():
            result[relative] = ('symlink:' + os.readlink(path), False)
        elif path.is_file():
            result[relative] = (sha256(path), bool(path.stat().st_mode & 0o111))
    return result


def assemble(baseline: Path, submitted: Path, output: Path, *, restore_executable_modes: bool = True) -> dict:
    spec = inspect_source_input(baseline, submitted, verify_hashes=True)
    if spec['mode'] != 'unpacked-source':
        raise SourceInputError('Source assembly expects an unpacked source tree.')
    work = output / 'work'
    work.mkdir()
    original_tree = work / 'original'
    original_dsc = baseline / spec['recipe']
    _run(['dpkg-source', '--no-check', '-x', str(original_dsc), str(original_tree)], work, organizer=True)
    tree = work / 'repaired'
    shutil.copytree(submitted / 'input', tree, symlinks=True, ignore=shutil.ignore_patterns('.pc'))
    expected = tree_files(tree)
    original_files = tree_files(original_tree)
    # ZIP creators sometimes discard executable bits. Restore only official
    # executable paths; never replace uploaded file contents with the baseline.
    restored_modes = []
    uniform_executable_zip = bool(expected) and all(mode for _, mode in expected.values())
    for relative, (_, executable) in original_files.items():
        target = tree / relative
        if target.is_file() and not target.is_symlink():
            current = bool(target.stat().st_mode & 0o111)
            if restore_executable_modes and current != executable and (executable or uniform_executable_zip):
                target.chmod((target.stat().st_mode & ~0o111) | (0o111 if executable else 0))
                restored_modes.append(relative)
    expected = tree_files(tree)
    changes = sorted(key for key in expected.keys() | original_files.keys() if expected.get(key) != original_files.get(key))
    if not changes:
        raise SourceInputError('Agent made no allowed input change.')
    if spec['format'] == '3.0 (quilt)' and (original_tree / '.pc').is_dir():
        shutil.copytree(original_tree / '.pc', tree / '.pc', symlinks=True)
    for name in source_files(original_dsc, verify_hashes=False):
        if '.orig' in name:
            shutil.copy2(original_dsc.parent / name, work / name)
    args = ['dpkg-source', '--format=' + spec['format'], '-Zgzip', '-z1', r'--diff-ignore=(^|/)\.pc(/|$)']
    if spec['format'] == '3.0 (quilt)':
        args += ['--auto-commit', '--include-binaries', '--include-removal']
    args += ['-b', str(tree)]
    _run(args, work)
    generated_dsc = work / Path(spec['recipe']).name
    if not generated_dsc.is_file():
        raise SourceInputError('Packaging changed the expected source recipe name. Preserve the official package name and version.')
    files = source_files(generated_dsc, verify_hashes=True)
    unpacked = work / 'roundtrip'
    _run(['dpkg-source', '--no-check', '-x', str(generated_dsc), str(unpacked)], work)
    actual = tree_files(unpacked)
    # Quilt records direct edits as a generated patch. Only these packaging
    # bookkeeping differences may be added; all other uploaded bytes must match.
    generated_patch = 'debian/patches/debian-changes-' + spec['version'].split(':')[-1]
    allowed = {'debian/source/local-options', 'debian/source/local-patch-header'}
    generated = []
    for relative in ('debian/patches/series', generated_patch, 'debian/source/include-binaries', 'debian/source/format'):
        if expected.get(relative) != actual.get(relative):
            generated.append(relative)
            allowed.add(relative)
    mismatches = sorted(key for key in expected.keys() | actual.keys() if key not in allowed and expected.get(key) != actual.get(key))
    # The generated packaging metadata must be exactly what dpkg-source wrote,
    # not an unexplained extraction change or an omitted participant file.
    packaged = tree_files(tree)
    mismatches += [key for key in generated if packaged.get(key) != actual.get(key)]
    if mismatches:
        raise SourceInputError('Source round-trip verification would lose or change uploaded files: ' + ', '.join(mismatches[:12]) + '. Submit a rebuilt .dsc package or correct the source tree; the target build was not started.')
    target = output / 'input'
    target.mkdir()
    for name in [generated_dsc.name, *files]:
        shutil.copy2(work / name, target / name)
    result = {
        **spec, 'roundtrip_verified': True, 'modified_files': len(changes),
        'repair_size_bytes': sum((tree / key).stat().st_size for key in changes if (tree / key).is_file()),
        'changed_paths': changes, 'restored_executable_paths': restored_modes,
        'uniform_executable_zip': uniform_executable_zip,
        'generated_metadata_paths': generated,
        'artifacts': {name: {'sha256': sha256(target / name), 'bytes': (target / name).stat().st_size} for name in [generated_dsc.name, *files]},
    }
    (output / 'assembly.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    shutil.rmtree(work)
    return result


if __name__ == '__main__':
    output = Path(sys.argv[3])
    try:
        assemble(Path(sys.argv[1]), Path(sys.argv[2]), output)
    except Exception as error:
        kind = 'invalid_worktree' if isinstance(error, SourceInputError) else 'infrastructure_error'
        (output / 'assembly-error.json').write_text(json.dumps({'status': kind, 'message': str(error)}) + '\n', encoding='utf-8')
        print(f'{kind}: {error}', flush=True)
        sys.exit(2 if kind == 'invalid_worktree' else 1)
