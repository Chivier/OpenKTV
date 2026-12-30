import runpy
import unittest
from pathlib import Path

ENGINE = str(Path(__file__).resolve().parents[1] / 'ktv-tools/app/lyric_engine.py')


class LyricsDisplayTest(unittest.TestCase):
    def test_repairs_english_spacing_and_adds_japanese_romaji(self):
        parse = runpy.run_path(ENGINE)['parse_lrc']
        lines = parse("[00:01]I  don ' t  know !\n[00:02]こんにちは")
        self.assertEqual(lines[0]['text'], "I don't know!")
        self.assertEqual(lines[1]['romaji'], 'konnichiha')

    def test_ass_romaji_above_lyrics_restores_karaoke_style(self):
        build = runpy.run_path(ENGINE)['build_ass']
        line = {'t': 1, 'text': 'あい', '_sweep': (1, 3)}
        plain = build([line], '', '').split('Dialogue: ')[1]
        annotated = build([{**line, 'romaji': 'ai'}], '', '').split('Dialogue: ')[1]
        self.assertEqual(annotated, plain.replace(r'{\kf', r'{\fs30\kf0}ai\N{\rKTV}{\kf', 1))
