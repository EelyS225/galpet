import threading
import unittest

from galpet.voice.tts_server import _install_inference_lock


class InferenceSerializationTests(unittest.TestCase):
    def test_generator_holds_lock_until_closed(self):
        entered = threading.Event()

        class TTS:
            def run(self, label):
                if label == 'second':
                    entered.set()
                yield label

        _install_inference_lock(TTS)
        tts = TTS()
        first = tts.run('first')
        self.assertEqual(next(first), 'first')
        attempted = threading.Event()
        result = []

        def second():
            attempted.set()
            stream = tts.run('second')
            try:
                result.append(next(stream))
            finally:
                stream.close()

        thread = threading.Thread(target=second, daemon=True)
        thread.start()
        self.assertTrue(attempted.wait(1))
        self.assertFalse(entered.wait(.05))
        first.close()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, ['second'])

    def test_exception_releases_inference_lock(self):
        class TTS:
            def run(self, fail):
                if fail:
                    raise RuntimeError('test')
                yield 'ok'

        _install_inference_lock(TTS)
        tts = TTS()
        with self.assertRaises(RuntimeError):
            next(tts.run(True))
        stream = tts.run(False)
        self.assertEqual(next(stream), 'ok')
        stream.close()
