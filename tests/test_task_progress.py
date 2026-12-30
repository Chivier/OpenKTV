import queue
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ktv-tools'))
# Keep the worker offline. Drive the in-memory queue explicitly below.
import tempfile, os
with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, LIBRARY_DIR=root), patch('threading.Thread.start'):
    from app import main


class TaskProgressTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.enterContext(patch.object(main, 'tasks', {}))
        self.enterContext(patch.object(main, '_task_q', queue.Queue()))
        self.clock = self.enterContext(patch.object(main, 'time')).time
        self.clock.return_value = 100

    def register(self):
        return main._register({'title': '模拟任务', 'url': 'private'})

    def detail(self, tid):
        return self.client.get('/tasks/' + tid).json()

    def test_multiple_tasks(self):
        first, second, third = [self.register() for _ in range(3)]
        self.clock.return_value = 103
        main._stage(main.tasks[first], 'downloading')
        self.clock.return_value = 108
        rows = self.client.get('/tasks').json()
        self.assertEqual([r['queue_ahead'] for r in rows], [2, 1, 0])
        self.assertEqual(rows[0], self.detail(third))
        self.assertNotIn('url', rows[0])
        self.assertIsNone(rows[0]['eta_seconds'])
        self.assertEqual(rows[-1]['stage_seconds'], {'queued': 3, 'downloading': 5})
        main._stage(main.tasks[first], 'failed', error='模拟失败')
        self.clock.return_value = 120
        failed = self.detail(first)
        self.assertEqual(failed['failed_stage'], 'downloading')
        self.assertEqual(failed['error'], '模拟失败')
        self.assertEqual(failed['elapsed_seconds'], 8)
        self.assertIsNone(failed['eta_seconds'])
        self.assertEqual(self.detail(second)['queue_ahead'], 0)
        self.assertEqual(self.detail(third)['queue_ahead'], 1)
        self.assertEqual(self.client.get('/tasks/missing').status_code, 404)

    def test_estimate_excludes_historical_wait_and_includes_current_queue(self):
        for _ in range(2):
            task = main.tasks[self.register()]
            self.clock.return_value += 30
            main._stage(task, 'downloading')
            self.clock.return_value += 10
            main._stage(task, 'moving')
            self.clock.return_value += 4
            main._stage(task, 'done', 100)
        first, second = self.register(), self.register()
        main._stage(main.tasks[first], 'downloading')
        self.clock.return_value += 5
        self.assertEqual(self.detail(first)['eta_seconds'], 9)
        self.assertEqual(self.detail(second)['eta_seconds'], 23)
        self.assertEqual(self.detail(task['id'])['elapsed_seconds'], 44)
        self.assertEqual(self.detail(task['id'])['eta_seconds'], 0)
        self.clock.return_value += 10
        self.assertIsNone(self.detail(second)['eta_seconds'])
        main._stage(main.tasks[first], 'moving')
        self.assertEqual(self.detail(second)['eta_seconds'], 18)

    def test_history_limit_and_mixed_queue(self):
        for i in range(51):
            tid = self.register()
            if i == 0:
                oldest = tid
            main._stage(main.tasks[tid], 'downloading')
            self.clock.return_value += 12
            main._stage(main.tasks[tid], 'done', 100)
        self.assertEqual(len(self.client.get('/tasks').json()), 50)
        self.assertEqual(self.detail(oldest)['elapsed_seconds'], 12)
        separate = main._register({'kind': 'separate', 'title': '分离'})
        download = self.register()
        self.assertIsNone(self.detail(separate)['eta_seconds'])
        self.assertIsNone(self.detail(download)['eta_seconds'])
        main._stage(main.tasks[separate], 'preparing')
        main._stage(main.tasks[separate], 'failed', error='missing')
        self.assertEqual(self.detail(download)['eta_seconds'], 12)

    def test_worker_failure_then_success_in_long_queue(self):
        ids = [self.register() for _ in range(52)]
        def download(task):
            if task['id'] == ids[0]:
                raise RuntimeError('offline')
            rows = self.client.get('/tasks').json()
            self.assertEqual(len(rows), 52)
            self.assertEqual(rows[-1]['status'], 'failed')
            self.assertEqual(rows[-2]['status'], 'downloading')
            return 'mock'

        with patch.object(main._task_q, 'get', side_effect=[*ids[:2], StopIteration]), \
             patch.object(main, '_ytdlp_download', download), \
             patch.object(main, '_finalize', return_value={'filename': 'mock'}), \
             patch.object(main, '_cleanup_staging'), self.assertRaises(StopIteration):
            # Drain both queues synchronously at the download-to-processor handoff.
            def handoff(item):
                put(item)
                item = main._ready.get_nowait()
                with patch.object(main._ready, 'get', side_effect=[item, StopIteration]), self.assertRaises(StopIteration):
                    main._worker()
                self.assertTrue(item[2].is_set())
            put = main._ready.put
            with patch.object(main._ready, 'put', handoff):
                main._download_worker()
        self.assertEqual(self.detail(ids[0])['error'], 'offline')
        self.assertEqual(self.detail(ids[1])['status'], 'done')
        self.assertEqual(self.detail(ids[-1])['queue_ahead'], 49)
