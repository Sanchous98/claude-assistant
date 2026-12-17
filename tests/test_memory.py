import tempfile
import unittest
from pathlib import Path

from assistant.memory import MemoryStore


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_read_update_and_persistence(self):
        saved = self.store.save("Deploy checklist", "1. build\n2. deploy\n3. rollback check", tags=["deploy", "ops"])
        self.assertEqual(saved["id"], "deploy-checklist")
        self.assertEqual(saved["tags"], ["deploy", "ops"])
        path = Path(self.tmp.name) / "deploy-checklist.md"
        self.assertTrue(path.exists())
        raw = path.read_text(encoding="utf-8")
        self.assertTrue(raw.startswith("---\n"))
        self.assertIn('title: "Deploy checklist"', raw)

        read = self.store.read("deploy-checklist")
        self.assertIsNotNone(read)
        self.assertEqual(read["content"], "1. build\n2. deploy\n3. rollback check")
        created = read["created_at"]

        updated = self.store.save("Deploy checklist", "updated body", tags=["deploy"])
        self.assertEqual(updated["created_at"], created)
        self.assertEqual(self.store.read("deploy-checklist")["content"], "updated body")
        self.assertEqual(self.store.read("deploy-checklist")["tags"], ["deploy"])

        # New store instance reads persisted file.
        reopened = MemoryStore(self.tmp.name)
        self.assertEqual(reopened.read("deploy-checklist")["title"], "Deploy checklist")

    def test_search_and_list(self):
        self.store.save("Splunk error query", "index=main level=ERROR | stats count by host", tags=["splunk"])
        self.store.save("Инцидент 17 декабря", "Был сбой оплаты, откатили релиз", tags=["incident"])
        self.store.save("Contacts", "On-call: Ivan", tags=["team"])

        results = self.store.search("откатили")
        self.assertEqual(len(results), 1)
        self.assertIn("Инцидент", results[0]["title"])
        self.assertIn("snippet", results[0])

        tag_results = self.store.search("splunk")
        self.assertTrue(any(r["id"] == "splunk-error-query" for r in tag_results))

        listed = self.store.list(limit=10)
        self.assertEqual(len(listed), 3)
        self.assertIn("preview", listed[0])
        only_splunk = self.store.list(tag="splunk")
        self.assertEqual([n["id"] for n in only_splunk], ["splunk-error-query"])

    def test_unicode_slug_is_ascii_and_safe(self):
        saved = self.store.save("Инцидент 17 декабря", "текст")
        self.assertTrue(saved["id"].isascii())
        self.assertEqual(saved["id"], "intsident-17-dekabrya")
        self.store.search("текст")

    def test_explicit_id_and_delete(self):
        saved = self.store.save("Title", "body", note_id="my-note")
        self.assertEqual(saved["id"], "my-note")
        self.assertTrue(self.store.delete("my-note"))
        self.assertFalse(self.store.delete("my-note"))
        self.assertIsNone(self.store.read("my-note"))

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            self.store.save("", "body")
        with self.assertRaises(ValueError):
            self.store.read("../secret")
        with self.assertRaises(ValueError):
            self.store.save("title", "body", note_id="Bad/ID")
        self.assertEqual(self.store.search("   "), [])

    def test_tolerates_manual_markdown_without_frontmatter(self):
        (Path(self.tmp.name) / "manual.md").write_text("# Manual note\nsome text\n", encoding="utf-8")
        results = self.store.search("some text")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Manual note")


if __name__ == "__main__":
    unittest.main()
