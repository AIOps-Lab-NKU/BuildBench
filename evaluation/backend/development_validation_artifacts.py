"""Audit public Debian artifact rules against organizer-owned DSC metadata."""
from __future__ import annotations

import copy
import fnmatch
import re
import hashlib
import json
import subprocess
from email.parser import Parser
from pathlib import Path

from backend.development_validation_source import control


class ArtifactPolicyError(ValueError):
    pass


def linux_arch_matches(target: str, pattern: str) -> bool:
    # The hidden set adds riscv64 to the two public development targets.
    if target not in {'amd64', 'arm64', 'riscv64'}:
        raise ArtifactPolicyError(f'Unsupported audit target: {target}')
    if pattern in {'any', 'all', 'linux-any', target, f'any-{target}', f'linux-{target}'}:
        return True
    if re.fullmatch(r'[a-z0-9]+', pattern):
        return False
    if re.fullmatch(r'(any|linux|hurd|kfreebsd)-[a-z0-9]+', pattern):
        return False
    raise ArtifactPolicyError(f'Unsupported architecture restriction: {pattern}')


def audit_artifact_policy(case_root: Path, manifest: dict) -> dict:
    if manifest.get('package_type') != 'deb':
        raise ArtifactPolicyError('Only Debian cases are supported by this audit.')
    recipe = (case_root / manifest['build']['recipe']).resolve()
    recipe.relative_to(case_root.resolve())
    fields = control(recipe)
    target = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(
        manifest['build']['architecture'], manifest['build']['architecture'])
    if not fields.get('package-list') or not fields.get('binary'):
        raise ArtifactPolicyError('Official DSC must include Package-List and Binary.')
    version = fields['version'].split(':', 1)[-1]
    packages = []
    for line in fields['package-list'].splitlines():
        parts = line.split()
        if len(parts) < 5:
            raise ArtifactPolicyError('Invalid official Package-List entry.')
        name, kind = parts[:2]
        if kind not in {'deb', 'udeb'} or not re.fullmatch(r'[a-z0-9][a-z0-9+.-]+', name):
            raise ArtifactPolicyError('Unsupported binary package declaration.')
        options = dict(item.split('=', 1) for item in parts[4:] if '=' in item)
        arches = options.get('arch', '').split(',')
        if not all(arches):
            raise ArtifactPolicyError('Official binary package has no architecture.')
        if not any(linux_arch_matches(target, arch) for arch in arches):
            continue
        arch = 'all' if arches == ['all'] else target
        packages.append({'name': name, 'architecture': arch, 'kind': kind,
                         'conditional': 'profile' in options,
                         'filename': f'{name}_{version}_{arch}.{kind}'})
    names = [item['filename'] for item in packages]
    source_name = f"{fields['source']}_{version}.dsc"
    expected = manifest['expected_artifacts']
    invalid = {
        kind: [pattern for pattern in expected[kind]
               if not any(fnmatch.fnmatchcase(name, pattern) for name in candidates)]
        for kind, candidates in [('binary', names), ('source', [source_name])]
    }
    if not expected['binary'] or not expected['source']:
        raise ArtifactPolicyError('Artifact expectations must not be empty.')
    replacement = copy.deepcopy(expected)
    anchor = None
    if invalid['binary']:
        order = [name.strip() for name in fields['binary'].replace('\n', ' ').split(',')]
        eligible = [item for item in packages if not item['conditional'] and item['kind'] == 'deb']
        eligible.sort(key=lambda item: (item['architecture'] == 'all',
                                       order.index(item['name']) if item['name'] in order else len(order)))
        if not eligible:
            raise ArtifactPolicyError('No unconditional target binary can replace the invalid rule.')
        anchor = eligible[0]
        pattern = f"{anchor['name']}_*_{anchor['architecture']}.deb"
        replacement['binary'] = list(dict.fromkeys(
            pattern if old in invalid['binary'] else old for old in expected['binary']))
    if invalid['source']:
        replacement['source'] = list(dict.fromkeys(
            f"{fields['source']}_*.dsc" if old in invalid['source'] else old
            for old in expected['source']))
    return {'case_id': manifest['case_id'], 'target_arch': target,
            'official_source': fields['source'], 'official_version': fields['version'],
            'eligible_binary_count': len(packages), 'invalid': invalid,
            'before': expected, 'after': replacement, 'anchor': anchor,
            'changed': replacement != expected}


class ArtifactIdentityError(ValueError):
    """Readable build products do not match the official Case identity."""


def verify_artifact_identity(baseline: Path, output: Path, result: dict) -> list[dict]:
    """Check final products against organizer metadata, never submitted metadata."""
    manifest = json.loads((baseline / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('package_type') != 'deb':
        return []
    recipe = (baseline / manifest['build']['recipe']).resolve()
    recipe.relative_to(baseline.resolve())
    official = control(recipe)
    target = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(
        manifest['build']['architecture'], manifest['build']['architecture'])
    allowed = {}
    for line in official.get('package-list', '').splitlines():
        parts = line.split()
        if len(parts) < 5:
            raise ArtifactPolicyError('Official Package-List is incomplete.')
        options = dict(item.split('=', 1) for item in parts[4:] if '=' in item)
        arches = options.get('arch', '').split(',')
        if any(linux_arch_matches(target, arch) for arch in arches):
            allowed[parts[0]] = ('all' if arches == ['all'] else target, parts[1])
    if not allowed or not official.get('source') or not official.get('version'):
        raise ArtifactPolicyError('Official artifact identity is incomplete.')
    records = result.get('artifacts', [])
    binaries = [record for record in records if record.get('kind') == 'binary']
    if not binaries:
        raise ArtifactIdentityError('No binary artifact was reported.')
    checked = []
    for record in binaries:
        path = output / str(record.get('path', ''))
        resolved = path.resolve()
        if path.is_symlink() or not resolved.is_relative_to(output.resolve()) or not path.is_file():
            raise ArtifactIdentityError('Binary artifact path is invalid.')
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != record.get('sha256') or path.stat().st_size != record.get('size_bytes'):
            raise ArtifactIdentityError('Binary artifact checksum or size changed.')
        queried = subprocess.run(['dpkg-deb', '--field', str(path)],
                                 capture_output=True, text=True, timeout=30, check=False)
        if queried.returncode:
            raise ArtifactIdentityError('Binary artifact metadata cannot be read.')
        fields = Parser().parsestr(queried.stdout, headersonly=True)
        package, version, arch = (fields.get(key, '').strip()
                                  for key in ('Package', 'Version', 'Architecture'))
        source_parts = fields.get('Source', package).split()
        source = source_parts[0] if source_parts else ''
        if any(len(fields.get_all(key, [])) != 1 for key in ('Package', 'Version', 'Architecture')):
            raise ArtifactIdentityError('Binary artifact identity fields are missing or duplicated.')
        identity = allowed.get(package)
        # debhelper emits a dbgsym companion without a separate DSC Binary entry.
        if identity is None and package.endswith('-dbgsym') and fields.get('Auto-Built-Package') == 'debug-symbols':
            base = allowed.get(package.removesuffix('-dbgsym'))
            if base and base[0] != 'all':
                identity = (base[0], 'deb')
        suffix_kind = path.suffix.removeprefix('.')
        if suffix_kind == 'ddeb' and fields.get('Auto-Built-Package') == 'debug-symbols':
            suffix_kind = 'deb'
        if (identity != (arch, suffix_kind) or version != official['version']
                or source != official['source']):
            raise ArtifactIdentityError(f'Binary artifact {path.name} does not match the official package, version or target architecture.')
        if path.name != f"{package}_{version.split(':', 1)[-1]}_{arch}{path.suffix}":
            raise ArtifactIdentityError('Binary filename disagrees with its internal metadata.')
        checked.append({'package': package, 'version': version, 'architecture': arch, 'sha256': digest})
    return checked
