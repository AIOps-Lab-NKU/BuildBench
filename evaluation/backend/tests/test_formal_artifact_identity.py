import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from backend.formal_artifacts import ArtifactIdentityError, FormalArtifactInfrastructureError
from backend.runtime_validator import FrozenEnvironmentValidator
from backend.single_host_validator import SandboxConfig


class FormalArtifactIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.case = self.root / 'official'
        self.case.mkdir()
        self.output = self.root / 'result'
        self.output.mkdir()
        self.guard = Mock()
        self.boundary = {'exit_code': 0, 'container_removed': True}
        (self.root / 'result.boundary.json').write_text(json.dumps(self.boundary), encoding='utf-8')
        self.validator = FrozenEnvironmentValidator(
            SandboxConfig('sha256:' + 'a' * 64), self.case, self.guard, 'b' * 64)

    def run_check(self, payload, identity=None, error=None):
        with patch('backend.runtime_validator.verify_metadata_view'), patch(
                'backend.single_host_validator.SandboxValidator.validate', return_value=payload), patch(
                'backend.runtime_validator.verify_formal_artifacts', return_value=identity, side_effect=error) as check:
            result = self.validator.validate(self.case, None, self.output)
        self.assertEqual(self.guard.verify.call_count, 2)
        return result, check

    def test_success_requires_official_identity(self):
        result, check = self.run_check({'status': 'succeeded'}, identity=[{'package': 'test'}])
        self.assertEqual(result['status'], 'succeeded')
        check.assert_called_once_with(self.case, self.output, {'status': 'succeeded'}, self.boundary)
        self.assertTrue(json.loads((self.root / 'result.artifact-identity.json').read_text())['verified'])

    def test_warm_template_path_reaches_validator_and_checks_artifacts(self):
        warm = 'sha256:' + 'c' * 64
        self.validator.templates = Mock()
        self.validator.templates.select.return_value = (warm, 'validated_template')
        with patch('backend.runtime_validator.verify_metadata_view'), patch(
                'backend.single_host_validator.SandboxValidator.validate', autospec=True,
                return_value={'status': 'succeeded'}) as build, patch(
                'backend.runtime_validator.verify_formal_artifacts', return_value=[]) as artifacts:
            result = self.validator.validate(self.case, None, self.output)
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(build.call_args.args[0].config.image, warm)
        artifacts.assert_called_once()
        receipt = json.loads((self.root / 'result.environment-cache.json').read_text())
        self.assertEqual(receipt['selected_image'], warm)

    def test_wrong_package_version_or_isa_cannot_score(self):
        result, _ = self.run_check({'status': 'succeeded'}, error=ArtifactIdentityError('wrong ISA'))
        self.assertEqual(result['status'], 'failed')
        self.assertFalse(result['artifact_validation_passed'])
        self.assertEqual(json.loads((self.output / 'build-result.json').read_text()), result)

    def test_official_policy_problem_is_infrastructure(self):
        result, _ = self.run_check({'status': 'succeeded'}, error=FormalArtifactInfrastructureError('missing official list'))
        self.assertEqual(result['status'], 'infrastructure_error')
        self.assertFalse(json.loads((self.root / 'result.artifact-identity.json').read_text())['verified'])

    def test_missing_host_cleanup_receipt_cannot_score(self):
        (self.root / 'result.boundary.json').unlink()
        result, check = self.run_check({'status': 'succeeded'})
        self.assertEqual(result['status'], 'infrastructure_error')
        check.assert_not_called()
        self.assertEqual(json.loads((self.output / 'build-result.json').read_text()), result)

    def test_inspection_policy_error_is_preserved(self):
        error = ArtifactIdentityError('foreign ELF')
        error.formal_artifact_policy = {'id': 'test-policy'}
        result, _ = self.run_check({'status': 'succeeded'}, error=error)
        self.assertEqual(result['formal_artifact_policy'], {'id': 'test-policy'})

    def test_failed_build_does_not_parse_incomplete_products(self):
        result, check = self.run_check({'status': 'failed'})
        self.assertEqual(result['status'], 'failed')
        check.assert_not_called()

    def test_frozen_guard_runs_even_if_verification_crashes(self):
        with self.assertRaises(RuntimeError):
            self.run_check({'status': 'succeeded'}, error=RuntimeError('unexpected'))
        self.assertEqual(self.guard.verify.call_count, 2)


if __name__ == '__main__':
    unittest.main()
