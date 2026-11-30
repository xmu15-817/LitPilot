"""Windows 并发检索不应为每个客户端重复加载证书，TLS 校验保持开启。"""
import os
import ssl
import unittest
from unittest.mock import AsyncMock, patch

import config
import finder


class HttpContext(unittest.IsolatedAsyncioTestCase):
    def test_shared_context_checks_certificates_and_hostnames(self):
        self.assertEqual(config.HTTP_SSL_CONTEXT.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(config.HTTP_SSL_CONTEXT.check_hostname)

    def test_certificate_environment_overrides_are_preserved(self):
        for env, kwargs in [
            ({"SSL_CERT_FILE": "company-ca.pem"}, {"cafile": "company-ca.pem"}),
            ({"SSL_CERT_DIR": "company-ca"}, {"capath": "company-ca"}),
            ({}, {"cafile": config.certifi.where()}),
        ]:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                 patch.object(config.ssl, "create_default_context") as create:
                config._http_ssl_context()
                create.assert_called_once_with(**kwargs)

    async def test_separate_requests_reuse_same_certificate_context(self):
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.get.return_value.status_code = 503
        with patch.object(finder.httpx, "AsyncClient", return_value=client) as make_client:
            await finder._crossref("example title", 1)
            await finder._crossref_by_doi("10.1234/example")
        self.assertEqual(make_client.call_count, 2)
        for call in make_client.call_args_list:
            self.assertIs(call.kwargs["verify"], config.HTTP_SSL_CONTEXT)


if __name__ == "__main__":
    unittest.main()
