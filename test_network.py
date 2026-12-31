"""Read-only transport tests. DNS and HTTPS are both replaced locally."""
from contextlib import nullcontext
import socket
import ssl
import unittest
from unittest.mock import Mock, call, patch

import urllib3

import subapi


URL = "https://private-site.example"
DETAIL = "/api/v1/admin/accounts/123"
PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]


def response(body=b'{"code":0,"data":{"id":123}}', status=200):
    reply = Mock(status=status)
    reply.stream.return_value = [body]
    return nullcontext(reply)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.resolve = self.enterContext(patch("subapi.socket.getaddrinfo", return_value=PUBLIC))
        self.pool = self.enterContext(patch("subapi.urllib3.HTTPSConnectionPool"))
        self.open = self.pool.return_value.__enter__.return_value.urlopen
        self.sleep = self.enterContext(patch("subapi.time.sleep"))
        self.enterContext(patch("subapi.ssl.create_default_context"))
        self.warn = self.enterContext(patch.object(subapi._logger, "warning"))
        self.client = subapi.Client(URL, {"admin": "private-header"}, lambda key: None)

    def test_safe_retries_recheck_dns_and_return_result(self):
        self.open.side_effect = [urllib3.exceptions.ConnectTimeoutError("private-error"),
                                 urllib3.exceptions.ReadTimeoutError(None, "/private", "private-error"),
                                 urllib3.exceptions.ProtocolError("private-error"), response()]
        result = self.client.account(123)
        self.assertEqual(result["id"], 123)
        self.assertEqual(self.resolve.call_count, 4)
        self.assertEqual(self.sleep.call_args_list, [call(.25), call(.5), call(1.)])
        for args in self.pool.call_args_list:
            self.assertEqual(args.args[0], PUBLIC[0][-1][0])
            self.assertEqual(args.kwargs["assert_hostname"], "private-site.example")
        for args in self.open.call_args_list:
            self.assertEqual(args.args, ("GET", DETAIL))
            self.assertIs(args.kwargs["retries"], False)
            self.assertIs(args.kwargs["redirect"], False)
        self.assertNotIn("private", str(self.warn.call_args_list))

    def test_new_nonpublic_address_rejected_before_retrying(self):
        self.resolve.side_effect = [PUBLIC, [(None, None, None, None, ("127.0.0.1", 443))]]
        self.open.side_effect = ConnectionResetError()
        with self.assertRaisesRegex(subapi.Problem, "公网") as failure:
            self.client.account(123)
        self.assertIs(type(failure.exception), subapi.Problem)
        self.assertEqual(self.open.call_count, 1)

    def test_transient_dns_recovers_permanent_dns_does_not_retry(self):
        self.resolve.side_effect = [socket.gaierror(socket.EAI_AGAIN, "private"), PUBLIC,
                                    socket.gaierror(socket.EAI_NONAME, "private")]
        self.open.return_value = response()
        self.assertEqual(subapi.request(URL, DETAIL), {"id":123})
        with self.assertRaisesRegex(subapi.Problem, "DNS") as failure:
            self.client.account(123)
        self.assertIs(type(failure.exception), subapi.Problem)
        self.assertEqual(self.resolve.call_count, 3)
        self.assertEqual(self.sleep.call_count, 1)
        self.assertEqual(self.open.call_count, 1)
        self.assertNotIn("private", str(self.warn.call_args_list))

    def test_tls_and_invalid_json_are_not_retried_and_do_not_leak(self):
        self.open.side_effect = [ssl.SSLCertVerificationError("private-cert"),
                                 urllib3.exceptions.SSLError("private-tls"),
                                 response(b"<html>private-body</html>")]
        for expected in ["TLS", "TLS", "JSON"]:
            with self.assertRaisesRegex(subapi.Problem, expected) as failure:
                self.client.admin("usage?request_id=private-query")
            self.assertIs(type(failure.exception), subapi.Problem)
            self.assertNotIn("private", str(failure.exception))
        self.assertEqual(self.open.call_count, 3)
        self.sleep.assert_not_called()
        self.assertNotIn("private", str(self.warn.call_args_list))

    def test_transient_errors_exhausted_per_management_get(self):
        for err, label in [(ConnectionResetError(), "连接中断"),
                           (urllib3.exceptions.ConnectTimeoutError(), "连接超时"),
                           (urllib3.exceptions.ReadTimeoutError(None, "/private", "private"), "读取响应超时")]:
            with self.subTest(label):
                self.open.reset_mock()
                self.open.side_effect = err
                with self.assertRaisesRegex(subapi.ReadUnavailable, label) as failure:
                    self.client.account(123)
                self.assertIn("已重试 3 次", str(failure.exception))
                self.assertEqual(self.open.call_count, 4)

    def test_deadline_prevents_retries(self):
        self.open.side_effect = urllib3.exceptions.ReadTimeoutError(None, "", "timeout")
        with patch("subapi.time.monotonic", side_effect=[100, 101, 130]):
            with self.assertRaisesRegex(subapi.ReadUnavailable, "超时"):
                self.client.snapshot()
        self.assertEqual(self.open.call_count, 1)
        self.assertLessEqual(self.open.call_args.kwargs["timeout"].total, 29)
        self.sleep.assert_not_called()

    def test_model_auth_and_mutations_never_retry(self):
        err = urllib3.exceptions.ConnectTimeoutError("private-error")
        self.open.side_effect = err
        for path, method, body, expected in [
                ("/v1/responses", None, {"input":"private-text"}, subapi.ProbeTransportUnavailable),
                ("/v1/models", None, None, subapi.Problem),
                ("/api/v1/auth/login", None, {"password":"private-password"}, subapi.Problem),
                ("/api/v1/auth/refresh", None, {"refresh_token":"private-token"}, subapi.Problem),
                (DETAIL, "PUT", {"group_ids":[1]}, subapi.Problem),
                (DETAIL, "DELETE", None, subapi.Problem),
                (DETAIL, "GET", {}, subapi.Problem)]:
            with self.subTest(path=path, method=method):
                self.open.reset_mock()
                with self.assertRaises(expected) as failure:
                    subapi.request(URL, path, data=body, method=method)
                self.assertIs(type(failure.exception), expected)
                self.assertEqual(self.open.call_count, 1)
        self.sleep.assert_not_called()
        self.assertNotIn("private", str(self.warn.call_args_list))

    def test_remote_error_preserves_http_code_and_transport_context(self):
        for status in [401, 403, 404, 429, 500, 502, 503, 504]:
            for method, path in [("GET", DETAIL), ("PUT", DETAIL), ("POST", "/v1/responses")]:
                self.open.reset_mock()
                self.open.return_value = response(status=status)
                with self.assertRaises(subapi.RemoteError) as failure:
                    subapi.request(URL, path, method=method)
                self.assertEqual(failure.exception.code, status)
                self.assertEqual(failure.exception.management, path == DETAIL)
                self.assertEqual(failure.exception.admin_read, method == "GET")
                self.assertEqual(self.open.call_count, 1)
        self.sleep.assert_not_called()

    def test_refresh_failure_never_replays_refresh_or_admin_call(self):
        user = {"access": "private-access", "refresh": "private-refresh", "expires": 0}
        persist = Mock()
        client = subapi.Client(URL, user, persist)
        self.open.side_effect = ConnectionResetError()
        with self.assertRaisesRegex(subapi.Problem, "认证请求") as failure:
            client.account(123)
        self.assertIs(type(failure.exception), subapi.Problem)
        persist.assert_not_called()
        self.assertEqual(self.open.call_count, 1)
        self.assertEqual(self.open.call_args.args, ("POST", "/api/v1/auth/refresh"))

    def test_group_update_stops_before_write_if_precondition_fails(self):
        self.open.side_effect = ConnectionResetError()
        with self.assertRaises(subapi.BeforeWriteReadUnavailable):
            self.client.replace_groups(123, [11], [11,13])
        self.assertEqual([req.args[0] for req in self.open.call_args_list], ["GET"] * 4)

    def test_group_update_requires_confirmation_after_write_without_replaying(self):
        before = response(b'{"code":0,"data":{"id":123,"schedulable":true,"status":"active","group_ids":[11]}}')
        self.open.side_effect = [before, response(), *[ConnectionResetError() for _ in range(4)]]
        with self.assertRaisesRegex(subapi.Problem, "分组写入未确认") as failure:
            self.client.replace_groups(123, [11], [11,13])
        self.assertIs(type(failure.exception), subapi.Problem)
        self.assertEqual([req.args[0] for req in self.open.call_args_list], ["GET", "PUT"] + ["GET"] * 4)


if __name__ == "__main__":
    unittest.main()
