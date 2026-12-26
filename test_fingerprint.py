"""Offline boundaries between optional fingerprinting and account attribution."""
import unittest
from unittest.mock import Mock, call, patch

import fingerprint
from subapi import Problem, RemoteError


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("no network")))
        fingerprint.load.cache_clear()
        self.addCleanup(fingerprint.load.cache_clear)
        self.sdk = Mock()
        self.detector = self.sdk.load.return_value
        self.detector.built_at = "test"
        self.tasks = [{"prompt": f"q{i}", "expected_count": 300 + i} for i in range(3)]
        self.sdk.generate_challenges.return_value = self.tasks
        self.enterContext(patch.dict("sys.modules", {"lmfpd": self.sdk}))
        self.verify = self.enterContext(patch("fingerprint.verify", return_value=True))
        self.replies = [dict(aid=7, rid=f"r{i}", text=f"a{i}") for i in range(3)]
        self.sample = Mock(side_effect=self.replies)

    def test_missing_or_unreadable_bank_and_broken_loader(self):
        self.verify.return_value = False
        with self.assertRaises(fingerprint.FingerprintUnavailable):
            fingerprint.identify("model", self.sample)
        self.sdk.load.assert_not_called()
        self.verify.return_value = True
        self.sdk.load.side_effect = RuntimeError("private")
        with self.assertRaises(fingerprint.FingerprintUnavailable) as error:
            fingerprint.identify("model", self.sample)
        self.assertNotIn("private", str(error.exception))
        self.sample.assert_not_called()

    def test_challenge_errors_never_spend_requests(self):
        for invalid in (RuntimeError("private"), [], self.tasks[:2], self.tasks * 2,
                        [*self.tasks[:2], {}], [*self.tasks[:2], dict(prompt="q", expected_count=True)]):
            with self.subTest(invalid=invalid):
                self.sdk.generate_challenges.side_effect = [invalid]
                with self.assertRaises(fingerprint.FingerprintUnavailable) as error:
                    fingerprint.identify("model", self.sample)
                self.assertNotIn("private", str(error.exception))
        self.sample.assert_not_called()
        self.detector.analyze.assert_not_called()

    def test_failed_analysis_never_retries_or_exposes_sdk_errors(self):
        for result in (RuntimeError("private"), None, {}, dict(decision="scored", probability="private")):
            with self.subTest(result=result):
                self.detector.analyze.side_effect = [result]
                sample = Mock(side_effect=self.replies)
                with self.assertRaises(fingerprint.FingerprintUnavailable) as error:
                    fingerprint.identify("model", sample)
                self.assertNotIn("private", str(error.exception))
                self.assertEqual(sample.call_count, 3)

    def test_sample_exceptions_propagate_unchanged(self):
        for failure in (Problem("unexpected account"), RemoteError(401), RuntimeError("unexpected")):
            with self.subTest(failure=failure):
                sample = Mock(side_effect=[self.replies[0], failure])
                with self.assertRaises(type(failure)) as error:
                    fingerprint.identify("model", sample)
                self.assertIs(error.exception, failure)
                self.assertEqual(sample.call_count, 2)
        self.detector.analyze.assert_not_called()

    def test_attribution_errors_are_not_local_detector_failures(self):
        for broken in (dict(aid=8), dict(aid=None), dict(rid="r0"), dict(rid="")):
            with self.subTest(broken=broken):
                sample = Mock(side_effect=[self.replies[0], dict(self.replies[1], **broken)])
                with self.assertRaises(Problem) as error:
                    fingerprint.identify("model", sample)
                self.assertNotIsInstance(error.exception, fingerprint.FingerprintUnavailable)
                self.assertEqual(sample.call_count, 2)
        self.detector.analyze.assert_not_called()

    def test_three_samples_use_same_account_and_strict_local_scoring(self):
        self.detector.analyze.return_value = dict(decision="scored", probability=0.8,
                                                   prediction="model", results=[dict(model="model")])
        aid, report = fingerprint.identify("model", self.sample)
        self.assertEqual(aid, 7)
        self.assertIn("80.0%", report)
        self.assertNotIn("未精确匹配", report)
        self.assertEqual(self.sample.call_args_list, [call("q0", None), call("q1", 7), call("q2", 7)])
        outputs = [dict(text=f"a{i}", expected_count=300+i) for i in range(3)]
        self.detector.analyze.assert_called_once_with(outputs, strict=True)

    def test_insufficient_evidence_is_a_valid_report(self):
        self.detector.analyze.return_value = dict(decision="unscorable")
        self.assertEqual(fingerprint.identify("model", self.sample), (7, "证据不足，未产生完整排名"))


class BankTests(unittest.TestCase):
    def test_bank_read_error_is_sanitized(self):
        path = Mock()
        path.stat.side_effect = PermissionError("private")
        with self.assertRaises(fingerprint.FingerprintUnavailable) as error:
            fingerprint.verify(path, "unused")
        self.assertNotIn("private", str(error.exception))


if __name__ == "__main__":
    unittest.main()
