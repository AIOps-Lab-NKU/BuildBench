"""Offline regression checks for the pinned-image log classifier patch."""
import os
from pathlib import Path
import sys
import tempfile
import unittest


from build_case.statuses import Status, classify_status, dependency_resolution_lines
from build_case.diagnostics import DiagnosticsState
from build_case.cli import _read_log_for_status


class ClassifierTests(unittest.TestCase):
    def classify(self, text, **changes):
        args = dict(patch_error=False, timed_out=False, infrastructure_error=False,
                    build_exit_code=0, log_text=text, finished_marker=True,
                    artifact_validation_passed=True)
        args.update(changes)
        return classify_status(**args)

    def test_test_names_are_not_resolver_failures(self):
        log = '[  160s]  40: Expansion error handling                        ok\n'
        self.assertEqual(dependency_resolution_lines(log), ())
        self.assertEqual(self.classify(log), Status.SUCCEEDED)

    def test_success_still_requires_exit_marker_and_artifacts(self):
        for change in [{'build_exit_code': 1}, {'build_exit_code': False},
                       {'finished_marker': False}, {'artifact_validation_passed': False}]:
            with self.subTest(change=change):
                self.assertEqual(self.classify('40: Expansion error handling ok', **change), Status.FAILED)

    def test_explicit_fatal_states_still_take_priority(self):
        for field, expected in [('patch_error', Status.INVALID_PATCH), ('timed_out', Status.TIMEOUT),
                                ('infrastructure_error', Status.INFRASTRUCTURE_ERROR)]:
            self.assertEqual(self.classify('normal output', **{field: True}), expected)

    def test_real_solver_evidence_is_preserved(self):
        for line in ['expansion error', '[  12s] expansion error',
                     '  nothing provides libpython3.10-stdlib = 3.10.4-3 needed by python3.10',
                     'E: Unable to correct problems, you have held broken packages.',
                     'preinstalls: conflict for providers of libcrypt1 >= 1:4.1.0 needed by perl-base',
                     'preinstall: have choice for libcrypt1 needed by perl-base',
                     ' - nothing provides python3', 'unresolvable',
                     "E: Package 'python3' has no installation candidate"]:
            with self.subTest(line=line):
                self.assertTrue(dependency_resolution_lines(line))
                self.assertEqual(self.classify(line, build_exit_code=1), Status.UNRESOLVABLE)

    def test_nonfatal_symbol_warnings_are_not_dependency_failures(self):
        line = 'dpkg-shlibdeps: warning: unresolvable reference to symbol test'
        self.assertFalse(dependency_resolution_lines(line))

    def test_missing_build_executable_is_not_real_compilation(self):
        state = DiagnosticsState('test', package_type='deb')
        state.inspect_log('[ 145s] /bin/sh: 1: dpkg-buildpackage: not found\n')
        self.assertFalse(state.reached_real_build)

    def test_real_build_markers_with_timestamps(self):
        for line in ['[ 1361s] dpkg-buildpackage: info: source package test',
                     '[ 1362s] dpkg-buildpackage: info: host architecture riscv64',
                     '[ 100s]    dh_auto_build --buildsystem=cmake', '[ 100s] dh_auto_test']:
            state = DiagnosticsState('test', package_type='deb')
            state.inspect_log(line)
            self.assertTrue(state.reached_real_build, line)

    def test_streaming_sample_keeps_actual_build_header(self):
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / 'build.log'
            header = '[ 100s] dpkg-buildpackage: info: source package test'
            log.write_text(('bootstrap\n' * 12000) + header + '\n' + ('compile output\n' * 12000)
                           + 'finished "build test.dsc"\n', encoding='utf-8')
            sample, marker = _read_log_for_status(log, 'finished "build test.dsc"')
            self.assertTrue(marker)
            self.assertIn(header, sample)
            state = DiagnosticsState('test', package_type='deb')
            state.inspect_log(sample)
            self.assertTrue(state.reached_real_build)


if __name__ == '__main__':
    unittest.main()
