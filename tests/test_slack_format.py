import unittest

from assistant.slack_format import split_slack_message, tail_truncate, to_slack_mrkdwn


class SlackFormatTests(unittest.TestCase):
    def test_markdown_conversion(self):
        text = (
            "# Header\n"
            "**bold** and __also bold__ and ~~gone~~ and [link](https://example.com)\n"
            "* bullet one\n"
            "`**not bold**`\n"
            "```python\n"
            "# code comment\n"
            "**not bold either**\n"
            "```\n"
            "**after**"
        )
        result = to_slack_mrkdwn(text)
        self.assertIn("*Header*", result)
        self.assertIn("*bold* and *also bold* and ~gone~ and <https://example.com|link>", result)
        self.assertIn("- bullet one", result)
        self.assertIn("`**not bold**`", result)
        self.assertIn("# code comment", result)
        self.assertIn("**not bold either**", result)
        self.assertTrue(result.endswith("*after*"))

    def test_split_short_and_empty(self):
        self.assertEqual(split_slack_message(""), [])
        self.assertEqual(split_slack_message("hello"), ["hello"])
        self.assertEqual(split_slack_message("a" * 50, limit=50), ["a" * 50])

    def test_split_long_text_respects_limit(self):
        lines = [f"line {i}: " + "x" * 40 for i in range(200)]
        text = "\n".join(lines)
        chunks = split_slack_message(text, limit=300)
        self.assertGreater(len(chunks), 5)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 300)
        self.assertIn("line 0:", chunks[0])
        self.assertIn("line 199:", chunks[-1])
        # All original lines preserved in order.
        rejoined = "\n".join(chunks)
        for i in (0, 50, 100, 199):
            self.assertIn(f"line {i}:", rejoined)

    def test_split_long_single_line(self):
        text = "y" * 1000
        chunks = split_slack_message(text, limit=120)
        self.assertTrue(all(len(c) <= 120 for c in chunks))
        self.assertEqual("".join(chunks), text)

    def test_split_code_fence_balances_chunks(self):
        code_lines = [f"print({i})  # " + "z" * 30 for i in range(60)]
        text = "before\n```python\n" + "\n".join(code_lines) + "\n```\nafter"
        chunks = split_slack_message(text, limit=250)
        self.assertGreater(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 250)
            self.assertEqual(chunk.count("```") % 2, 0, chunk)
        self.assertIn("before", chunks[0])
        self.assertTrue(any("after" in chunk for chunk in chunks))

    def test_tail_truncate(self):
        self.assertEqual(tail_truncate("short", 10), "short")
        self.assertEqual(tail_truncate("abcdef", 4), "…def")
        self.assertEqual(tail_truncate("abc", 0), "")


if __name__ == "__main__":
    unittest.main()
