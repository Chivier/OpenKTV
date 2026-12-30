"""Run with python -m unittest discover -s tests (FastAPI, requests, httpx)."""

import os
import queue
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ktv-tools'))
with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, LIBRARY_DIR=root), \
        patch.object(threading.Thread, 'start'):
    from app import main


BV = 'https://www.bilibili.com/video/BV17x411w7KC/'
AV = 'https://m.bilibili.com/video/av170001?p=1&share_source=copy'
YT = 'https://youtu.be/jNQXAC9IVRw?t=5'


class Downloads(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        settings = patch.multiple(main, LIBRARY_DIR=root, TASK_DB_PATH=root / 'downloads.db',
                                  STAGING_DIR=root / 'stage', AUTO_SEPARATE=True, AUTO_LYRICS=False,
                                  tasks={}, _downloads={}, _task_q=queue.Queue())
        settings.start()
        self.addCleanup(settings.stop)
        main._restore_downloads()

    def restart(self):
        main.tasks.clear()
        main._downloads.clear()
        main._task_q = queue.Queue()
        main._restore_downloads()

    def submit(self, url=BV):
        return main.download(main.DownloadBody(url=url, title='测试'))

    def test_concurrent_http(self):
        urls = [YT, 'https://music.youtube.com/watch?v=jNQXAC9IVRw&list=x',
                'https://youtube.com/shorts/jNQXAC9IVRw', 'https://youtube.com/embed/jNQXAC9IVRw']
        with TestClient(main.app) as client, ThreadPoolExecutor(max_workers=16) as pool:
            barrier = threading.Barrier(16)

            def post(i):
                barrier.wait(timeout=10)
                response = client.post('/download', json={'url': urls[i % 4], 'title': str(i)})
                response.raise_for_status()
                return response.json()

            results = list(pool.map(post, range(16)))
            tid = results[0]['task_id']
            self.assertEqual({r['task_id'] for r in results}, {tid})
            self.assertEqual(sum(not r['reused'] for r in results), 1)
            self.assertEqual(main._task_q.qsize(), 1)
            for status in ('queued', 'downloading', 'moving', 'separating', 'merging', 'lyrics'):
                main.tasks[tid]['status'] = status
                self.assertEqual(self.submit(YT), {'task_id': tid, 'reused': True})
                self.assertEqual(client.get('/tasks/' + tid).json()['status'], status)
            self.assertEqual(main._task_q.qsize(), 1)

    def test_platforms_and_pages(self):
        first = self.submit()['task_id']
        self.assertEqual(self.submit(AV)['task_id'], first)
        second = self.submit(BV + '?p=2')['task_id']
        other = self.submit(YT)['task_id']
        foreign = self.submit('https://example.org/video/BV17x411w7KC/')['task_id']
        self.assertEqual(len({first, second, other, foreign}), 4)
        with patch('app.video_identity.requests.Session') as session:
            get = session.return_value.__enter__.return_value.get
            headers = get.return_value.__enter__.return_value.headers = {'Location': BV + '?p=2&share=1'}
            self.assertEqual(self.submit('https://b23.tv/demo')['task_id'], second)
            self.assertFalse(get.call_args.kwargs['allow_redirects'])
            headers['Location'] = 'https://localhost/video/BV17x411w7KC/'
            with self.assertRaises(main.HTTPException):
                self.submit('https://b23.tv/demo')
        self.assertEqual(main._task_q.qsize(), 4)

    def run_one(self):
        # 只消费一项，再从队列退出，保留真实 worker 的异常处理和清理。
        tid = main._task_q.get_nowait()
        with patch.object(main._task_q, 'get', side_effect=[tid, StopIteration]), self.assertRaises(StopIteration):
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
        return main.get_task(tid)

    @patch.object(main, '_probe_audio_tracks', return_value=1)
    @patch.object(main, '_separate_and_merge')
    @patch.object(main, '_ytdlp_download')
    def test_retry_restart_and_deletion(self, download, separate, probe):
        first = self.submit()['task_id']
        self.restart()
        self.assertEqual(self.submit(AV)['task_id'], first)
        self.assertEqual(main._task_q.qsize(), 1)
        download.return_value = main.LIBRARY_DIR / 'source.mp4'
        download.return_value.touch()
        separate.side_effect = RuntimeError('模拟分离失败')
        self.assertEqual(self.run_one()['status'], 'failed')
        self.restart()
        self.assertTrue(main._task_q.empty())
        retry = self.submit()['task_id']
        self.assertNotEqual(first, retry)
        self.restart()

        def merge(src, task):
            self.assertTrue(src.is_file())
            task['status'] = 'separating'
            self.assertEqual(self.submit(AV)['task_id'], retry)
            target = src.with_suffix('.mkv')
            src.rename(target)
            return {'filename': target.name, 'audio_tracks': 2}

        separate.side_effect = merge
        done = self.run_one()
        self.assertEqual(done['status'], 'done')
        self.assertEqual(done['result']['filename'], '测试.mkv')
        self.restart()
        self.assertEqual(self.submit(AV), {'task_id': retry, 'reused': True})
        self.assertEqual(main.get_task(retry), done)
        self.assertTrue(main._task_q.empty())
        self.assertEqual(download.call_count, 1)
        self.assertEqual(separate.call_count, 2)
        (main.LIBRARY_DIR / '测试.mkv').unlink()
        self.assertNotEqual(self.submit()['task_id'], retry)
        self.assertEqual(main._task_q.qsize(), 1)

    @patch.object(main, '_probe_audio_tracks', return_value=2)
    def test_deleted_path_reoccupied_by_another_page(self, probe):
        source = main.LIBRARY_DIR / 'source.mkv'
        with patch.object(main, '_ytdlp_download', return_value=source):
            for page in (1, 2, 3):
                source.write_text(str(page))
                self.submit(BV + f'?p={page}')
                output = main.LIBRARY_DIR / self.run_one()['result']['filename']
                if page == 1:
                    output.unlink()
                elif page == 2:
                    second = output
            self.assertEqual(second.read_text(), '2')
            self.assertEqual(output.read_text(), '3')
        self.restart()
        self.assertFalse(self.submit()['reused'])
        self.assertTrue(self.submit(BV + '?p=2')['reused'])

    def test_download_failure(self):
        tid = self.submit()['task_id']
        with patch.object(main, '_ytdlp_download', side_effect=RuntimeError('offline')):
            self.assertEqual(self.run_one()['status'], 'failed')
        self.assertNotEqual(self.submit()['task_id'], tid)
        self.assertEqual(main._task_q.qsize(), 1)
