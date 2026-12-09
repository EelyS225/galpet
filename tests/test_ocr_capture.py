import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from galpet.ocr import Dialogue, DialogueLayout, Region
from galpet.ocr_capture import _dialogue_groups, _read_zzz_dotted_name, recognize_dialogue


class DialogueCropTests(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(layout=DialogueLayout.load('zzz'), profile='zzz', min_score=.75)
        self.image = Image.new('RGB', (2559, 1439))
        self.addCleanup(self.image.close)

    def recognize(self, rows):
        with patch('PIL.ImageStat.Stat', return_value=SimpleNamespace(stddev=[30])), \
                patch('galpet.ocr_capture.ocr_rows', return_value=rows) as reader:
            result = recognize_dialogue(None, self.image, self.args)
        return result, reader.call_args.args[1].size

    def test_quoted_name_and_two_body_lines_have_top_clearance(self):
        # Measured boxes rebased to the narrower crop: just 7 px above the old top.
        rows = [('「挽昼」', (680 / 1484, 11 / 259, 805 / 1484, 62 / 259)),
                ('在那之后的很长一段时间里……', (108 / 1484, 139 / 259, 1379 / 1484, 181 / 259)),
                ('如何控制自己那些身为以骸的本能，如何……', (105 / 1484, 189 / 259, 918 / 1484, 235 / 259))]
        dialogue, size = self.recognize(rows)
        self.assertEqual(size, (1484, 259))
        self.assertEqual(dialogue, Dialogue('「挽昼」', rows[1][0] + '\n' + rows[2][0]))

    def test_actual_cropped_edges_are_still_rejected(self):
        # Before padding the detected name began one pixel below a 252 px crop top.
        rows = [('「挽昼」', (.458, 1 / 252, .542, 57 / 252)),
                ('完整的正文。', (.07, .52, .93, .90))]
        self.assertEqual(_dialogue_groups(rows), [])

    def test_manual_selection_keeps_its_exact_bounds(self):
        self.args.capture_region = Region(.21, .725, .79, .90)
        _, size = self.recognize([])
        self.assertEqual(size, (1484, 252))

    def test_padding_does_not_expand_valid_speaker_positions(self):
        rows = [('「挽昼」', (.458, .006, .542, .03)),
                ('完整的正文。', (.07, .6, .93, .8))]
        dialogue, _ = self.recognize(rows)
        self.assertIsNone(dialogue)


class DottedNameChecks(unittest.TestCase):
    def setUp(self):
        self.image = Image.new('RGB', (2559, 1439))
        self.addCleanup(self.image.close)
        self.draw = ImageDraw.Draw(self.image)
        self.layout = DialogueLayout.load('zzz')
        self.region = Region(.21, .72, .79, .90)
        # The two supported dot pairs and a simple synthetic name between them.
        for x in (1190, 1206, 1348, 1364):
            self.draw.ellipse((x, 1150, x + 5, 1156), fill='white')
        for x in (1252, 1282):
            self.draw.rectangle((x, 1140, x + 25, 1161), fill='white')
        self.draw.line([(1231, 1151), (1231, 1139), (1240, 1139)], fill='white', width=3)
        self.draw.line([(1319, 1165), (1328, 1165), (1328, 1153)], fill='white', width=3)
        self.engine = Mock()
        self.engine.use_det = True
        self.engine.return_value = SimpleNamespace(txts=('「测试」',), scores=(.95,))

    def read(self):
        return _read_zzz_dotted_name(self.engine, self.image, self.layout, self.region, .75)

    def test_only_the_name_is_reread_and_detection_mode_is_restored(self):
        name = self.read()
        self.assertIsNotNone(name)
        self.assertEqual(name[0], '「测试」')
        crop = self.engine.call_args.args[0]
        self.assertLess(crop.width, 200)
        self.assertLess(crop.height, 100)
        self.engine.update_params.assert_called_once_with(use_det=True)

    def test_missing_dot_does_not_trigger_recognition(self):
        self.draw.rectangle((1190, 1150, 1195, 1156), fill='black')
        self.assertIsNone(self.read())
        self.engine.assert_not_called()

    def test_other_special_symbols_are_still_rejected(self):
        self.engine.return_value = SimpleNamespace(txts=('『测试』',), scores=(.95,))
        self.assertIsNone(self.read())

    def test_low_confidence_name_is_rejected(self):
        self.engine.return_value = SimpleNamespace(txts=('「测试」',), scores=(.70,))
        self.assertIsNone(self.read())


if __name__ == '__main__':
    unittest.main()
