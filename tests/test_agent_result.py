import json
import unittest

from ai_team.agent_result import AgentResult, ResultStatus


class AgentResultTests(unittest.TestCase):
    def test_roundtrip_all_statuses(self):
        for status in ResultStatus:
            with self.subTest(status=status):
                result = AgentResult(status, data={"items": [1, True, None]})
                restored = AgentResult.from_dict(json.loads(json.dumps(result.to_dict())))
                self.assertEqual(restored, result)
                self.assertEqual(result.is_success, status is ResultStatus.SUCCESS)
                self.assertFalse(result.can_retry)

    def test_retry_is_bounded(self):
        self.assertTrue(AgentResult(ResultStatus.RETRY, max_attempts=2).can_retry)
        self.assertFalse(AgentResult(ResultStatus.RETRY, attempt=2, max_attempts=2).can_retry)
        for status in (ResultStatus.WAIT, ResultStatus.BLOCKED, ResultStatus.NEEDS_APPROVAL):
            result = AgentResult(status, max_attempts=3)
            self.assertFalse(result.can_retry)
            self.assertFalse(result.is_success)

    def test_invalid_fields(self):
        for kwargs in ({"attempt": 0}, {"attempt": True}, {"max_attempts": 101},
                       {"attempt": 2}, {"schema_version": 2}, {"message": 1},
                       {"data": float("nan")}, {"data": {1: "bad"}},
                       {"retry_after_seconds": 1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                AgentResult(ResultStatus.SUCCESS, **kwargs)
        with self.assertRaises(ValueError):
            AgentResult("success")
        with self.assertRaises(ValueError):
            AgentResult(ResultStatus.RETRY, retry_after_seconds=-1)

    def test_strict_decode(self):
        valid = AgentResult(ResultStatus.SUCCESS).to_dict()
        for value in ({}, {**valid, "extra": 1}, {**valid, "status": "unknown"},
                      {**valid, "status": 1}, {**valid, "schema_version": True}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                AgentResult.from_dict(value)

    def test_data_detached(self):
        data = {"items": [1]}
        result = AgentResult(ResultStatus.PARTIAL, data=data)
        data["items"].append(2)
        output = result.to_dict()
        output["data"]["items"].append(3)
        self.assertEqual(result.data, {"items": [1]})

    def test_retry_delay(self):
        result = AgentResult(ResultStatus.RETRY, max_attempts=2, retry_after_seconds=60)
        self.assertEqual(AgentResult.from_dict(result.to_dict()), result)
