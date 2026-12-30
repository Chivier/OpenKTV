"""Offline worker integration checks. Run with python3 tests/test_pipeline.py."""

import io
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

# Only the HTTP decorators and unrelated search/lyrics modules need stubs.
api = Mock()
api.get = api.post = lambda path: lambda fn: fn
with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, LIBRARY_DIR=root), patch.dict(sys.modules, {
    "fastapi": SimpleNamespace(FastAPI=lambda **kw: api, HTTPException=Exception, Response=object),
    "pydantic": SimpleNamespace(BaseModel=object),
    "app.bilibili": Mock(), "app.lyric_engine": Mock(),
}), patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "ktv-tools"), *sys.path]):
    # Other test suites import app.main with both workers disabled.
    import importlib.util
    spec = importlib.util.spec_from_file_location('app.pipeline_main', Path(__file__).resolve().parents[1] / 'ktv-tools/app/main.py')
    main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main)


def wait_for(condition):
    deadline = time.monotonic() + 5
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"worker timeout: {main.list_tasks()}")
        time.sleep(0.005)


class PipelineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.library = Path(temp.name) / "library"
        self.library.mkdir()
        self.stage = Path(temp.name) / "stage"
        self.stage.mkdir()
        (self.stage / "unrelated").write_text("keep")
        self.downloads = []
        self.separations = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        mocks = patch.multiple(main, LIBRARY_DIR=self.library, STAGING_DIR=self.stage,
                               AUTO_SEPARATE=True, AUTO_LYRICS=False,
                               subprocess=Mock(Popen=self.popen), _run_ffmpeg=self.merge,
                               _probe_audio_tracks=lambda file: 2 if file.suffix == '.mkv' else 1)
        mocks.start()
        self.addCleanup(mocks.stop)

    def popen(self, cmd, **kwargs):
        proc = Mock(returncode=0, stderr=io.StringIO("simulated failure"))
        proc.poll.return_value = proc.wait.return_value = 0
        if cmd[0] == "yt-dlp":
            song = cmd[-1].split('/')[-1]
            self.downloads.append(song)
            out = Path(cmd[cmd.index('-o') + 1].replace('%(ext)s', 'mp4'))
            self.assertEqual(out.parent, Path(kwargs['cwd']))
            out.write_text(song)
            proc.stdout = ['PROG 100%']
            if song == 'bad-download':
                proc.returncode = 1
            return proc
        self.assertEqual(cmd[2], 'app.demucs_sep')
        src, instrumental, vocals = map(Path, (cmd[3], cmd[4], cmd[6]))
        song = src.read_text()
        self.separations.append(song)
        instrumental.write_text(song)
        vocals.write_text(song)
        proc.stdout = ['[sep]|50']
        if song == 'first':
            self.entered.set()
            self.assertTrue(self.release.wait(8))
        if song == 'bad-separation':
            proc.wait.return_value = 1
        return proc

    def merge(self, args, timeout):
        song = Path(args[3]).read_text()
        self.assertEqual(Path(args[5]).read_text(), song)
        Path(args[-1]).write_text(song)

    def submit(self, song):
        return main._register(dict(title=song, artist='', quality='720', url=f'https://test.invalid/{song}'))

    def drain(self):
        wait_for(lambda: main._task_q.unfinished_tasks == 0)
        self.assertEqual(list(self.stage.iterdir()), [self.stage / 'unrelated'])

    def check_song(self, tid, song):
        task = main.get_task(tid)
        self.assertEqual((task['status'], task['progress']), ('done', 100), task)
        self.assertEqual(task['result']['filename'], song + '.mkv')
        for suffix in ('.mkv', '.vocals.m4a'):
            self.assertEqual((self.library / (song + suffix)).read_text(), song)

    def test_overlap_and_one_song_limit(self):
        first = self.submit('first')
        try:
            self.assertTrue(self.entered.wait(5))
            second = self.submit('second')
            third = self.submit('third')
            wait_for(lambda: main._ready.full())
            self.assertEqual(main.get_task(first)['status'], 'separating')
            self.assertEqual(main.get_task(second)['status'], 'queued')
            self.assertEqual(main.get_task(second)['progress'], 95)
            self.assertEqual(main.get_task(third)['progress'], 0)
            self.assertEqual(main._task_q.qsize(), 1)
            self.assertEqual(self.downloads, ['first', 'second'])
            self.assertEqual(self.separations, ['first'])
            self.assertEqual((self.stage / first / 'instrumental.m4a').read_text(), 'first')
            self.assertEqual((self.stage / second / 'dl.mp4').read_text(), 'second')
        finally:
            self.release.set()
            self.drain()
        self.assertEqual(self.separations, ['first', 'second', 'third'])
        for tid, song in zip((first, second, third), self.separations):
            self.check_song(tid, song)

    def test_stalled_download_is_reaped_before_cleanup(self):
        proc = Mock(pid=123, stdout=[])
        proc.poll.return_value = None
        main.subprocess.TimeoutExpired = TimeoutError
        def wait(timeout=None):
            if timeout is not None:
                raise TimeoutError()
            self.assertEqual(len(list(self.stage.glob('*/'))), 1)
            return -9

        proc.wait.side_effect = wait
        fake_os = SimpleNamespace(environ={'DOWNLOAD_STALL_TIMEOUT': '-1'}, killpg=Mock())
        with patch.object(main, 'os', fake_os), patch.object(main, 'time', SimpleNamespace(
                time=time.time, sleep=lambda _: None)), patch.object(main.subprocess, 'Popen', return_value=proc):
            tid = self.submit('stalled')
            self.drain()
        self.assertEqual([c.args for c in fake_os.killpg.call_args_list], [(123, 15), (123, 9)])
        self.assertEqual(proc.wait.call_count, 2)
        self.assertEqual(main.get_task(tid)['status'], 'failed')
        self.assertIn('下载停滞', main.get_task(tid)['error'])
        last = self.submit('recovered')
        self.drain()
        self.check_song(last, 'recovered')

    def test_failures_keep_fifo_and_clean_staging(self):
        (self.library / 'manual.mp4').write_text('manual')
        bad_dl = self.submit('bad-download')
        bad_sep = self.submit('bad-separation')
        manual = main._register(dict(kind='separate', file='manual.mp4'))
        last = self.submit('last')
        self.drain()
        for tid, message in ((bad_dl, 'yt-dlp'), (bad_sep, 'Demucs')):
            task = main.get_task(tid)
            self.assertEqual(task['status'], 'failed')
            self.assertIn(message, task['error'])
        self.assertFalse((self.library / 'bad-download.mp4').exists())
        self.assertEqual(self.separations, ['bad-separation', 'manual', 'last'])
        self.check_song(manual, 'manual')
        self.check_song(last, 'last')


if __name__ == '__main__':
    unittest.main()
