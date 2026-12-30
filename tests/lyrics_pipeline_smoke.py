"""Run inside the tools image with PYTHONPATH=/srv. Synthetic media only."""
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch, Mock

with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(LIBRARY_DIR=tmp, AUTO_LYRICS='1')
    from app import main
    root = Path(tmp)
    main.STAGING_DIR = root / 'stage'
    source = root / 'source.mkv'
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'color=size=320x180:duration=7', '-f', 'lavfi', '-i',
                    'anullsrc=d=7', '-map', '0:v', '-map', '1:a', '-map', '1:a',
                    '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
    lrc = '\n'.join(f'[00:0{i}.00]繁體轉換測試 {i}' for i in range(6))
    def get(url, **kwargs):
        if 'lrclib.net' not in url:
            return Mock(json=Mock(return_value={}))
        assert kwargs['params']['q'] == '测试 乙'
        return Mock(json=Mock(return_value=[
            dict(trackName='测试其他', artistName='乙', syncedLyrics=lrc),
            dict(trackName='測試', artistName='乙', syncedLyrics=lrc)]))

    with patch('requests.Session.get', side_effect=get):
        tid = 'test'
        task = dict(id=tid, title='测试（《视频', artist='甲&乙', status='queued',
                    stage_started_at=time.time(), stage_seconds={})
        main._run_download_task(task, source)
    result = task['result']
    assert result['lyrics'] == 'burned', result
    assert result['lyric_source'] == 'LRCLIB · 乙《测试》'
    ass = (main.STAGING_DIR / tid / 'lyric.ass').read_text()
    assert '繁体转换测试' in re.sub(r'\{[^}]+\}', '', ass)
    file = root / result['filename']
    assert main._probe_audio_tracks(file) == 2 and Path(str(file)+'.ktv-ok').exists()
    print('OK: fallback, exact match, simplified ASS, ffmpeg burn, dual audio')
