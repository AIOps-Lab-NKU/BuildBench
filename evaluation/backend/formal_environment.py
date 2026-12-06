"""Verify and select immutable organizer-built dependency environments."""
import json
from pathlib import Path
import re
import subprocess

from backend.runtime_baseline import physical_path, sha256_file
from backend.runtime_validator import digest_json


def dsc_environment(path):
    path = physical_path(path, directory=False)
    if path.suffix != '.dsc' or path.stat().st_size > 2 * 1024**2:
        raise ValueError('Bounded Debian source descriptor required')
    # Match the template builder's descriptor encoding, including the leading
    # space of an empty field followed by a Debian control continuation.
    fields = {}
    current = None
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.startswith('-----BEGIN PGP SIGNATURE-----'):
            break
        if line.startswith((' ', '\t')) and current:
            fields[current] += ' ' + line.strip()
        elif ':' in line and not line.startswith('-----'):
            name, value = line.split(':', 1)
            current = name.lower()
            if current in fields:
                raise ValueError('Duplicate Debian source descriptor field')
            fields[current] = value.strip()
        else:
            current = None
    fields = {k: v for k, v in fields.items()
              if k not in ('files', 'hash') and not k.startswith('checksums-')}
    if not {'source', 'format', 'version'} <= fields.keys():
        raise ValueError('Incomplete Debian source environment identity')
    return fields


def _recipe(root, build):
    relative = Path(build['recipe'])
    if relative.is_absolute() or '..' in relative.parts or relative.parts[0] != 'input':
        raise ValueError('Debian source descriptor must be inside the Case input')
    return root / relative


def _image_layers(images):
    result = subprocess.run(['docker', 'image', 'inspect', *sorted(images)],
                            capture_output=True, text=True, check=True, timeout=90)
    rows = json.loads(result.stdout)
    return {r['Id']: r['RootFS']['Layers'] for r in rows}


class EnvironmentTemplates:
    def __init__(self, registry, cases, parent_image, *, image_layers=_image_layers):
        if registry.get('protocol') != 'buildbench-validated-environment-images-v1':
            raise ValueError('Unknown dependency environment registry')
        by_id = {case.case_id: case for case in cases}
        entries = registry['entries']
        if entries.keys() != by_id.keys():
            raise ValueError('Every formal Case requires a prepared environment')
        self.entries = {}
        parents = {}
        for case_id, case in by_id.items():
            entry = entries[case_id]
            warm = entry['warm_image']
            case_parent = getattr(case, 'validator_image', None) or parent_image
            if entry['cold_parent_image'] != case_parent or not re.fullmatch(r'sha256:[a-f0-9]{64}', warm):
                raise ValueError(f'Template parent or image does not match the formal runtime: {case_id}')
            evidence = physical_path(Path(entry['acceptance_report']), directory=False)
            if evidence.stat().st_size > 2 * 1024**2 or sha256_file(evidence) != entry['acceptance_sha256']:
                raise ValueError(f'Template acceptance receipt changed: {case_id}')
            receipt = json.loads(evidence.read_text(encoding='utf-8'))
            if (receipt.get('case_id') != case_id or receipt.get('model_requests') != 0
                    or receipt.get('template_unchanged') is not True):
                raise ValueError(f'Template has no valid organizer-only acceptance receipt: {case_id}')
            descriptor = entry['descriptor']
            inputs = descriptor['inputs']
            build = json.loads((case.root / 'manifest.json').read_text(encoding='utf-8'))['build']
            original_recipe = _recipe(case.root, build)
            if receipt.get('status') == 'prepared_and_entry_checked':
                if (receipt.get('descriptor') != descriptor or receipt.get('warm_image') != warm
                        or receipt.get('cold_parent_image') != case_parent
                        or receipt.get('original_source_descriptor_sha256') != sha256_file(original_recipe)
                        or receipt.get('clean_replay_verified') is not True
                        or receipt.get('roundtrip_verified') is not True
                        or receipt.get('template_image_payload_verified') is not True
                        or receipt.get('agent_started') is not False
                        or receipt.get('target_source_builds') != 0
                        or receipt.get('validator_container_entry', {}).get('image') != warm):
                    raise ValueError(f'Replay template preparation evidence is incomplete: {case_id}')
                source_environment = inputs['dsc_environment']
            elif receipt.get('status') == 'passed':
                source_environment = dsc_environment(original_recipe)
            else:
                raise ValueError(f'Template acceptance status is invalid: {case_id}')
            lock_path = case.root / 'dependencies.snapshot-lock.json'
            lock = json.loads(lock_path.read_text(encoding='utf-8'))
            expected = {
                'case_id': case_id,
                'build': build,
                'buildconfig_sha256': sha256_file(case.root / build['buildconfig']),
                'dependency_lock_sha256': sha256_file(lock_path),
                'packages': sorted(
                    ({'path': p['path'], 'sha256': p['sha256']} for p in lock['packages']),
                    key=lambda p: p['path']),
                'dsc_environment': source_environment,
                'protocol': 'buildbench-dependency-template-v1',
                'vm_policy': 'isolated-chroot-no-network',
            }
            if descriptor['key'] != digest_json(inputs) or any(inputs.get(k) != v for k, v in expected.items()):
                raise ValueError(f'Template differs from the frozen Case environment: {case_id}')
            fallback = entry.get('cold_fallback_image')
            if fallback is not None:
                if (not re.fullmatch(r'sha256:[a-f0-9]{64}', fallback)
                        or fallback in (case_parent, warm)):
                    raise ValueError(f'Invalid cold environment fallback: {case_id}')
                parents[fallback] = case_parent
            parents[warm] = fallback or case_parent
            self.entries[case_id] = (warm, fallback, build, expected['dsc_environment'])
        layers = image_layers(set(parents) | set(parents.values()))
        for image, parent in parents.items():
            parent_layers = layers[parent]
            chain = layers.get(image)
            if not chain or len(chain) <= len(parent_layers) or chain[:len(parent_layers)] != parent_layers:
                raise ValueError('A prepared environment is absent or is not derived from the accepted Validator')

    def select(self, baseline, assembled):
        case_id = json.loads((baseline / 'manifest.json').read_text(encoding='utf-8'))['case_id']
        warm, fallback, build, expected = self.entries[case_id]
        actual = dsc_environment(_recipe(assembled, build))
        if actual != expected:
            return fallback, 'environment_identity_changed'
        return warm, 'validated_template'
