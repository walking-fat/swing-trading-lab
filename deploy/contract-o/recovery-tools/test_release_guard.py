"""Isolated process tests, also run unchanged on the target after installation."""
import fcntl
import importlib.util
import json
import multiprocessing as mp
import os
from pathlib import Path
import signal
import tempfile
import time
import unittest

spec = importlib.util.spec_from_file_location('guard', Path(__file__).with_name('release_guard.py'))
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)


def launch(root, run_id, entered, release, fail=False):
    state = Path(root)
    def work():
        entered.set()
        if not release.wait(10):
            raise RuntimeError('test timeout')
        if fail:
            raise RuntimeError('fixture exception')
        return {'accepted': True}
    g.execute(state, run_id, {'schema': '1'}, lambda: {'schema': '1'}, work, binding={})


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='swing-guard-test-')
        self.state = Path(self.temp.name).resolve()
        (self.state/'runs').mkdir(mode=0o700)
        (self.state/'mutex').touch(mode=0o600)

    def tearDown(self):
        self.temp.cleanup()

    def inventory(self):
        return {str(p.relative_to(self.state)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.state.rglob('*') if p.is_file()}

    def run_once(self, run='normal', collect=lambda: {'schema': '1'}, work=lambda: {'accepted': True}, recovery=None):
        return g.execute(self.state, run, {'schema': '1'}, collect, work,
                         binding={'manifest': 'fixture'}, recovery_of=recovery)

    def test_two_launchers_busy_zero_writes_and_acceptance_covered(self):
        ctx = mp.get_context('spawn')
        entered, release = ctx.Event(), ctx.Event()
        process = ctx.Process(target=launch, args=(str(self.state), 'first', entered, release))
        process.start()
        try:
            self.assertTrue(entered.wait(8))
            before = self.inventory()
            start = time.monotonic()
            with self.assertRaisesRegex(g.Refused, 'BUSY'):
                self.run_once('second', work=lambda: self.fail('busy callback'))
            self.assertLess(time.monotonic()-start, 1)
            self.assertEqual(before, self.inventory())
        finally:
            release.set()
            process.join(10)
            if process.is_alive():
                process.kill()
                process.join()
        self.assertEqual(process.exitcode, 0)
        self.run_once('second')

    def test_drift_after_acquisition_no_state_or_operation_write(self):
        def drift():
            # Prove the final collector runs only while the shared lock is held.
            with (self.state/'mutex').open() as stream:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return {'schema': '2'}
        before = self.inventory()
        with self.assertRaisesRegex(g.Refused, 'BASELINE_DRIFT'):
            self.run_once(collect=drift, work=lambda: self.fail('drift callback'))
        self.assertEqual(before, self.inventory())

    def test_exception_and_explicit_recovery_share_lock(self):
        def crash():
            raise RuntimeError('fixture failure')
        with self.assertRaisesRegex(RuntimeError, 'fixture failure'):
            self.run_once(work=crash)
        before = self.inventory()
        with self.assertRaisesRegex(g.Refused, 'RECOVERY_REQUIRED'):
            self.run_once('next')
        self.assertEqual(before, self.inventory())
        def recover():
            with self.assertRaisesRegex(g.Refused, 'BUSY'):
                self.run_once('competitor')
            return {'accepted': True}
        self.run_once('recovery', work=recover, recovery='normal')
        self.run_once('next')

    def test_process_death_no_age_takeover(self):
        ctx = mp.get_context('spawn')
        entered, release = ctx.Event(), ctx.Event()
        process = ctx.Process(target=launch, args=(str(self.state), 'dead', entered, release))
        process.start()
        try:
            self.assertTrue(entered.wait(8))
            os.kill(process.pid, signal.SIGKILL)
        finally:
            process.join(10)
            if process.is_alive():
                process.kill()
                process.join()
        active = g.read_json(self.state/'active.json')
        active['started_at'] = 0
        g.atomic(self.state/'active.json', active)
        before = self.inventory()
        with self.assertRaisesRegex(g.Refused, 'RECOVERY_REQUIRED'):
            self.run_once()
        self.assertEqual(before, self.inventory())
        self.run_once('recover-dead', recovery='dead')

    def test_unverified_acceptance_stays_unresolved(self):
        with self.assertRaisesRegex(g.Refused, 'Acceptance'):
            self.run_once(work=lambda: None)
        with self.assertRaisesRegex(g.Refused, 'RECOVERY_REQUIRED'):
            self.run_once('next')

    def test_unknown_state_and_reused_id_fail_closed(self):
        g.atomic(self.state/'active.json', {'unit':g.UNIT, 'status':'unknown'})
        with self.assertRaisesRegex(g.Refused, 'Unknown'):
            self.run_once()
        (self.state/'active.json').unlink()
        self.run_once()
        with self.assertRaisesRegex(g.Refused, 'already used'):
            self.run_once()

    def test_corrupt_active_records_never_collect_or_mutate(self):
        self.run_once()
        good = g.read_json(self.state/'active.json')
        variants = []
        for status in ('accepted', 'unresolved'):
            record = dict(good, status=status)
            if status == 'unresolved':
                record.pop('finished_at')
            for key in record:
                incomplete = dict(record)
                incomplete.pop(key)
                variants.append(incomplete)
            for key, value in [('run_id', None), ('run_id', ''), ('owner', {}),
                               ('started_at', float('nan')), ('binding', []),
                               ('recovery_of', 'bad/name')]:
                variants.append(dict(record, **{key:value}))
        for record in variants:
            with self.subTest(record=record):
                g.atomic(self.state/'active.json', record)
                before = self.inventory()
                with self.assertRaisesRegex(g.Refused, 'Unknown durable'):
                    self.run_once('next', collect=lambda: self.fail('corrupt state collection'),
                                  work=lambda: self.fail('corrupt state callback'))
                self.assertEqual(before, self.inventory())

    def test_exit_zero_without_acceptance_is_failure(self):
        def exit_zero():
            raise SystemExit(0)
        with self.assertRaisesRegex(g.Refused, 'exited without acceptance'):
            self.run_once(work=exit_zero)
        with self.assertRaisesRegex(g.Refused, 'RECOVERY_REQUIRED'):
            self.run_once('next')

    def test_symlink_lock_refused(self):
        (self.state/'mutex').rename(self.state/'other')
        (self.state/'mutex').symlink_to(self.state/'other')
        with self.assertRaisesRegex(g.Refused, 'Symlink'):
            self.run_once()

    def test_failed_recovery_remains_unresolved(self):
        with self.assertRaises(g.Refused):
            self.run_once(work=lambda: None)
        with self.assertRaises(g.Refused):
            self.run_once('recovery', recovery='normal', work=lambda: None)
        with self.assertRaisesRegex(g.Refused, 'RECOVERY_REQUIRED'):
            self.run_once('other-recovery', recovery='normal')
        self.run_once('final-recovery', recovery='recovery')


if __name__ == '__main__':
    unittest.main(verbosity=2)
