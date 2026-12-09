import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock

from galpet.recording import PreparedPlayback, consume_intro_request, load_intro, request_intro


class PreparedIntroTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / 'recordings' / 'fairy'
        self.folder.mkdir(parents=True)
        with wave.open(str(self.folder / 'one.wav'), 'wb') as sound:
            sound.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            sound.writeframes(b'\0' * 4800)
        self.manifest = {'character': 'fairy', 'lines': [{'say': '自我介绍', 'audio': 'one.wav', 'emotion': 'neutral'}]}
        self.save()

    def save(self):
        (self.folder / 'intro.json').write_text(json.dumps(self.manifest), encoding='utf-8')

    def test_playback_uses_prefetched_audio_after_file_is_removed(self):
        prepared = load_intro(self.root, 'fairy')
        (self.folder / 'one.wav').unlink()
        sink, player = Mock(), Mock()
        sink.display.side_effect = lambda utterance: setattr(utterance, 'ui_displayed', True)
        player.play.return_value = True
        playback = PreparedPlayback(prepared, sink, player, countdown=0, gap=0).start()
        self.assertTrue(playback.done.wait(1))
        self.assertIsNone(playback.error)
        self.assertTrue(player.play.call_args.args[0].startswith(b'RIFF'))

    def test_cancel_during_countdown_never_starts_audio(self):
        sink, player = Mock(), Mock()
        playback = PreparedPlayback(load_intro(self.root, 'fairy'), sink, player, countdown=30).start()
        playback.cancel()
        self.assertTrue(playback.done.wait(1))
        sink.display.assert_not_called()
        player.play.assert_not_called()

    def test_manifest_cannot_read_audio_outside_recording_folder(self):
        self.manifest['lines'][0]['audio'] = '../../outside.wav'
        self.save()
        with self.assertRaisesRegex(ValueError, '路径无效'):
            load_intro(self.root, 'fairy')

    def test_request_is_consumed_once(self):
        request_intro(self.root)
        self.assertTrue(consume_intro_request(self.root))
        self.assertFalse(consume_intro_request(self.root))
