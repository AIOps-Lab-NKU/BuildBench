"""Trusted container CLI. Reuses DV source logic; never runs debian/rules."""
from pathlib import Path
import json
import shutil
import sys
from development_validation_source import (
    SourceInputError, SourceAssemblyError, inspect_source_input, assemble, _run,
)


def prepare(baseline, output):
    spec = inspect_source_input(baseline, baseline, verify_hashes=True)
    if spec.get('format') not in {'1.0', '3.0 (quilt)', '3.0 (native)'}:
        raise SourceAssemblyError('Unsupported official Debian source format for normalized worktree')
    work = output / 'work'
    work.mkdir()
    _run(['dpkg-source', '--no-check', '-x', str(baseline / spec['recipe']), str(work / 'source')],
         work, organizer=True)
    shutil.copytree(work / 'source', output / 'input', symlinks=True,
                    ignore=shutil.ignore_patterns('.pc', '.git', '__pycache__'))
    submitted = output / 'view'
    submitted.mkdir()
    (submitted / 'input').symlink_to(output / 'input', target_is_directory=True)
    # Existing DV identity/layout checks are the authority, not inferred paths.
    check = inspect_source_input(baseline, submitted, verify_hashes=True)
    shutil.rmtree(submitted)
    shutil.rmtree(work)
    return {**check, 'source_root': '/workspace/work/repo/input', 'source_layout': 'unpacked-debian-source',
            'ignored_bookkeeping': ['.pc', '.git', '__pycache__'], 'participant_code_executed': False}


def main():
    operation = sys.argv[1]
    baseline, output = Path('/baseline'), Path('/output')
    try:
        if operation == 'prepare': result = prepare(baseline, output)
        elif operation == 'assemble': result = assemble(baseline, Path('/submitted'), output, restore_executable_modes=False)
        else: raise SourceAssemblyError('Unknown trusted source operation')
        (output / 'operation-result.json').write_text(json.dumps({'status': 'succeeded', 'result': result}) + '\n')
        return 0
    except Exception as error:
        status = 'invalid_patch' if isinstance(error, SourceInputError) and operation == 'assemble' else 'infrastructure_error'
        (output / 'operation-result.json').write_text(json.dumps({'status': status, 'error_type': type(error).__name__,
                                                                'message': str(error)[:1000]}) + '\n')
        return 2 if status == 'invalid_patch' else 1


if __name__ == '__main__': raise SystemExit(main())
