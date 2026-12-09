import json
import unittest
from unittest.mock import Mock

from galpet.config import MemorySettings
from galpet.llm.client import LLMError
from galpet.memory.retention import MemoryRetention, _validate_summary


class RetentionValidationTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.retention_candidates.return_value = [('facts', {'id': 1, 'subject': '测试', 'kind': 'plot', 'content': '已读内容'})]
        self.store.important_characters.return_value = set()
        self.store._related_character_names.return_value = set()
        self.store.latest_summary.return_value = None
        self.store.cursor.return_value = (10, 10)
        self.store.commit_retention.return_value = True
        self.fields = {'plot': '剧情', 'characters': '人物', 'facts': '事实', 'threads': '', 'associations': ''}

    def test_oversized_plot_is_compressed_separately_before_commit(self):
        long = {**self.fields, 'plot': '剧情' * 650}
        llm = Mock()
        llm.chat.side_effect = [json.dumps(long), json.dumps({'text': '保留主线因果的简述'})]
        retention = MemoryRetention(self.store, llm, MemorySettings())
        self.assertTrue(retention.maintain('zzz', 'main'))
        self.assertEqual(llm.chat.call_count, 2)
        self.assertEqual(llm.chat.call_args.args[1], long['plot'])
        saved = self.store.commit_retention.call_args.args[5]
        self.assertEqual(saved['plot'], '保留主线因果的简述')
        for key in self.fields.keys() - {'plot'}:
            self.assertEqual(saved[key], self.fields[key])

    def test_invalid_output_never_commits_and_retries_are_bounded(self):
        llm = Mock()
        llm.chat.return_value = json.dumps({**self.fields, 'plot': []})
        retention = MemoryRetention(self.store, llm, MemorySettings())
        self.assertFalse(retention.maintain('zzz', 'main'))
        self.assertEqual(llm.chat.call_count, 3)
        self.store.commit_retention.assert_not_called()

    def test_validator_reports_actual_overflow_field(self):
        with self.assertRaisesRegex(LLMError, 'plot has 1201 characters'):
            _validate_summary({**self.fields, 'plot': '字' * 1201}, {})

    def test_required_character_updates_cannot_be_omitted(self):
        with self.assertRaisesRegex(LLMError, 'important character updates missing'):
            _validate_summary(self.fields, {'角色': {'profile': '旧档案'}})
