"""Read-only proc fixtures; never allocate RAM or change a real cgroup."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_linux_memory import MIB, linux_available_memory_mb, linux_memory_diagnostics


def fixture(member='/jobs/one', root='/', point='/sys/fs/cgroup/memory'):
    return {
        '/proc/meminfo': 'MemAvailable: 1048576 kB\n',
        '/proc/self/cgroup': '2:memory:' + member + '\n',
        '/proc/self/mountinfo': f'1 2 0:3 {root} {point} rw - cgroup cgroup rw,memory\n',
    }


def bounded(files, node, limit, usage):
    files[node + '/memory.limit_in_bytes'] = str(limit)
    files[node + '/memory.usage_in_bytes'] = str(usage)


def reader(files):
    def read(path):
        value = files.get(path, FileNotFoundError(path))
        if isinstance(value, Exception):
            raise value
        return value
    return read


class LinuxMemoryV1Tests(unittest.TestCase):
    def tree(self):
        files = fixture()
        bounded(files, '/sys/fs/cgroup/memory/jobs/one', 16*MIB, 10*MIB)
        bounded(files, '/sys/fs/cgroup/memory/jobs', 20*MIB, 17*MIB)
        bounded(files, '/sys/fs/cgroup/memory', 100*MIB, 20*MIB)
        return files

    def test_actual_leaf_and_parent_usage_win_over_host_and_mount_root(self):
        self.assertEqual(linux_available_memory_mb(reader(self.tree())), 3)

    def test_unlimited_numeric_leaf_still_observes_parent_and_host(self):
        files = self.tree()
        bounded(files, '/sys/fs/cgroup/memory/jobs/one', 9223372036854771712, 0)
        self.assertEqual(linux_available_memory_mb(reader(files)), 3)
        for node in ('/sys/fs/cgroup/memory/jobs', '/sys/fs/cgroup/memory'):
            bounded(files, node, 9223372036854771712, 0)
        self.assertEqual(linux_available_memory_mb(reader(files)), 1024)

    def test_subtree_and_escaped_mount_do_not_guess_hidden_ancestors(self):
        files = fixture('/delegated/one', '/delegated', '/private/cg\\040space')
        bounded(files, '/private/cg space/one', 16*MIB, 8*MIB)
        bounded(files, '/private/cg space', 10*MIB, 7*MIB)
        self.assertEqual(linux_available_memory_mb(reader(files)), 3)

    def test_widest_mount_keeps_visible_parent_constraints(self):
        files = self.tree()
        files['/proc/self/mountinfo'] = (
            '3 2 0:3 /jobs /narrow rw - cgroup cgroup rw,memory\n'
            + files['/proc/self/mountinfo'])
        bounded(files, '/narrow/one', 16*MIB, 0)
        self.assertEqual(linux_available_memory_mb(reader(files)), 3)

    def test_hybrid_and_comounted_controllers_use_v1_memory(self):
        files = self.tree()
        files['/proc/self/cgroup'] = '0::/\n2:cpu,memory:/jobs/one\n'
        files['/proc/self/mountinfo'] += '4 2 0:4 / /unified rw - cgroup2 cgroup rw\n'
        files['/unified/memory.max'] = str(512*MIB)
        files['/unified/memory.current'] = '0'
        self.assertEqual(linux_available_memory_mb(reader(files)), 3)

    def test_missing_denied_or_malformed_counters_stay_unknown(self):
        path = '/sys/fs/cgroup/memory/jobs/one/memory.usage_in_bytes'
        for value in (FileNotFoundError(path), PermissionError(path), '-1', '1.5', 'max'):
            files = self.tree()
            files[path] = value
            self.assertIsNone(linux_available_memory_mb(reader(files)))
        files = self.tree()
        del files['/sys/fs/cgroup/memory/memory.limit_in_bytes']
        self.assertIsNone(linux_available_memory_mb(reader(files)))

    def test_unmapped_deleted_or_ambiguous_membership_cannot_credit_host_ram(self):
        for member in ('/jobs/../one', '/gone (deleted)', 'relative'):
            files = self.tree()
            files['/proc/self/cgroup'] = '2:memory:' + member + '\n'
            self.assertIsNone(linux_available_memory_mb(reader(files)))
        files = self.tree()
        files['/proc/self/cgroup'] += '3:memory:/other\n'
        self.assertIsNone(linux_available_memory_mb(reader(files)))
        files = self.tree()
        files['/proc/self/mountinfo'] = '1 2 0:3 /other /memory rw - cgroup cgroup rw,memory\n'
        self.assertIsNone(linux_available_memory_mb(reader(files)))

    def test_over_limit_clamps_to_zero_without_using_swap_or_cache(self):
        files = self.tree()
        bounded(files, '/sys/fs/cgroup/memory/jobs/one', 16*MIB, 17*MIB)
        files['/sys/fs/cgroup/memory/jobs/one/memory.stat'] = f'cache {15*MIB}\n'
        self.assertEqual(linux_available_memory_mb(reader(files)), 0)

    def test_membership_migration_remains_unknown(self):
        files = self.tree()
        calls = 0
        def read(path):
            nonlocal calls
            if path == '/proc/self/cgroup':
                calls += 1
                return files[path] if calls == 1 else '2:memory:/other\n'
            return reader(files)(path)
        self.assertIsNone(linux_available_memory_mb(read))

    def test_diagnostics_explain_actual_v1_levels_without_reclaim_credit(self):
        out = linux_memory_diagnostics(reader(self.tree()))
        self.assertEqual(out['status'], 'OBSERVED')
        self.assertEqual(out['admission_available_mb'], 3)
        self.assertEqual(out['host_mem_available_mb'], 1024)
        self.assertEqual([x['raw_headroom_mb'] for x in out['cgroups']], [6, 3, 80])
        self.assertTrue(all(x['controller'] == 'v1' for x in out['cgroups']))
        self.assertTrue(all(x['cache_adjusted_headroom_estimate_mb'] is None
                            for x in out['cgroups']))


if __name__ == '__main__':
    unittest.main()
