"""Local restore probe using only the disposable integration fixture."""
import sqlite3
import sys
import unittest

from run import CONTROLLERS, GateContract


class RestoreProbe(GateContract):
    implementation = 'python'

    def test_restore(self):
        self.publish_v2()
        receipt = self.gate('apply', *self.make(), reason='runtime_verified')
        before = self.gate('status', reason='status_ok')
        self.assertEqual(before['high_water'], 1)
        self.assertIsNone(before['unresolved_request_id'])
        self.assertEqual(before['latest_receipt']['request_id'], receipt['request_id'])
        runtime = self.identity()
        restored = self.files / 'restore'
        restored.mkdir(mode=0o700)
        with sqlite3.connect(self.db_path) as source, sqlite3.connect(restored / 'gate.sqlite') as copy:
            source.backup(copy)
            self.assertEqual(copy.execute('PRAGMA integrity_check').fetchone(), ('ok',))
        self.prefix[-1] = restored
        after = self.gate('status', reason='status_ok')
        for field in ('installation_id', 'high_water', 'unresolved_request_id'):
            self.assertEqual(before[field], after[field])
        result = self.gate('reconcile', reason='runtime_verified')
        self.assertEqual(result['health'], 'passed')
        self.assertEqual(result['observed_image_id'], receipt['observed_image_id'])
        self.assertEqual(self.identity(), runtime)
        print('integrity_check=ok; high_water=1; unresolved=null; health=passed; runtime unchanged')


if __name__ == '__main__':
    CONTROLLERS['python'] = [sys.executable, '-B', '-m', 'release_gate']
    names = ('test_interruption_after_exact_image', 'test_interruption_after_ambiguous_image',
             'test_wrong_runtime_and_operator_decision', 'test_restore')
    suite = unittest.TestSuite(RestoreProbe(name) for name in names)
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
