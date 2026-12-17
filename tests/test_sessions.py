import tempfile
import unittest
from pathlib import Path

from assistant.sessions import SessionStore, conversation_key


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "nested" / "sessions.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_crud_and_persistence(self):
        store = SessionStore(self.db)
        key = conversation_key("C1", "111.222")
        self.assertEqual(key, "C1:111.222")
        self.assertIsNone(store.get(key))
        self.assertFalse(store.has(key))

        store.set(key, "session-1")
        self.assertEqual(store.get(key), "session-1")
        self.assertTrue(store.has(key))
        self.assertEqual(store.count(), 1)

        store.set(key, "session-2")
        self.assertEqual(store.get(key), "session-2")
        self.assertEqual(store.count(), 1)

        other = conversation_key("D1", "333.444")
        store.set(other, "session-3")
        self.assertEqual(store.count(), 2)
        self.assertTrue(store.delete(other))
        self.assertFalse(store.delete(other))
        self.assertFalse(store.has(other))
        store.close()

        reopened = SessionStore(self.db)
        self.assertEqual(reopened.get(key), "session-2")
        self.assertFalse(reopened.has(other))
        reopened.close()


if __name__ == "__main__":
    unittest.main()
