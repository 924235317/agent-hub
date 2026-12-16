"""角色回复格式（templates/*.schema.json）必须能被 codex 的严格模式接受。

审核任务会被换给 codex（比如 agy 额度不足时由 big 接手），codex 以 strict 模式使用
--output-schema：每个 object 都必须写 "additionalProperties": false，并且 required 要列出全部属性。
"""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def strict_problems(node, path='$'):
  problems = []
  if isinstance(node, dict):
    if node.get('type') == 'object':
      if node.get('additionalProperties') is not False:
        problems.append('%s: additionalProperties must be false' % path)
      props = set((node.get('properties') or {}).keys())
      if set(node.get('required') or []) != props:
        problems.append('%s: required must list every property' % path)
    for key, value in node.items():
      problems += strict_problems(value, '%s.%s' % (path, key))
  elif isinstance(node, list):
    for i, value in enumerate(node):
      problems += strict_problems(value, '%s[%d]' % (path, i))
  return problems


class SchemaStrictTest(unittest.TestCase):
  def test_role_schemas_are_codex_strict(self):
    files = sorted((ROOT / 'templates').glob('*.schema.json'))
    self.assertTrue(files)
    for f in files:
      with self.subTest(schema=f.name):
        self.assertEqual(strict_problems(json.loads(f.read_text(encoding='utf-8'))), [])


if __name__ == '__main__':
  unittest.main()
