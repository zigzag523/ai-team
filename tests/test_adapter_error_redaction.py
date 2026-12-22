import unittest

from ai_team.provider_platform import AdapterError


class AdapterErrorRedactionTests(unittest.TestCase):
    def test_secret_shaped_message_is_replaced_wholesale(self):
        secret = "sk-abcdefghijklmnopqrstuvwxyz123456"
        error = AdapterError(f"provider failed with {secret} and Bearer abcdefghijklmnop",
                             category="network")
        self.assertNotIn(secret, str(error))
        self.assertNotIn("abcdefghijklmnop", str(error))
        self.assertEqual(str(error), "Provider operation failed with a redacted diagnostic.")

    def test_diagnostics_are_bounded_and_free_of_message_text(self):
        error = AdapterError(
            "boom",
            provider_name="p" * 500,
            error_type="e" * 500,
            provider_code="c" * 500,
            generation_id="g" * 500,
        )
        self.assertLessEqual(len(error.provider_name or ""), 80)
        self.assertLessEqual(len(error.error_type or ""), 80)
        self.assertLessEqual(len(error.provider_code or ""), 40)
        self.assertLessEqual(len(error.generation_id or ""), 80)
        # Diagnostic blobs must not be echoed into the message.
        self.assertNotIn("p" * 100, str(error))
        self.assertNotIn("e" * 100, str(error))

    def test_uncertain_error_flag_is_normalized(self):
        self.assertTrue(AdapterError("timeout", uncertain_result=True).uncertain_result)
        self.assertFalse(AdapterError("timeout", uncertain_result="yes").uncertain_result)


if __name__ == "__main__":
    unittest.main()