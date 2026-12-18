import ctypes
import unittest
from unittest.mock import Mock, patch

import system_proxy as resolver


SITE = "https://cdn.example.test/files/archive.zip?token=private"


class AutoProxyTests(unittest.TestCase):
    def test_native_pac_failure_differs_from_no_wpad(self):
        http, free = Mock(), Mock()
        http.WinHttpGetProxyForUrl.return_value = False
        with patch.object(resolver, "_api", return_value=(http, free)), \
                patch.object(ctypes, "get_last_error", return_value=12180, create=True):
            self.assertIsNone(resolver._automatic(SITE, ""))
            with self.assertRaisesRegex(RuntimeError, "PAC"):
                resolver._automatic(SITE, "https://example.test/config.pac")
        self.assertEqual(http.WinHttpCloseHandle.call_count, 2)

    def test_copy_and_free_winhttp_strings(self):
        proxy = ctypes.create_unicode_buffer("edge:3128")
        bypass = ctypes.create_unicode_buffer("<local>")

        def result(session, url, options, output):
            info = ctypes.cast(output, ctypes.POINTER(resolver._ProxyInfo)).contents
            info.access = 3
            info.proxy = ctypes.addressof(proxy)
            info.bypass = ctypes.addressof(bypass)
            return True

        http, free = Mock(), Mock()
        http.WinHttpGetProxyForUrl.side_effect = result
        with patch.object(resolver, "_api", return_value=(http, free)):
            self.assertEqual(resolver._automatic(SITE, ""), ("edge:3128", "<local>"))
        self.assertEqual(free.call_count, 2)
        http.WinHttpCloseHandle.assert_called_once_with(http.WinHttpOpen.return_value)


class SystemProxyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(resolver.sys, "platform", "win32"))
        self.config = self.enterContext(patch.object(resolver, "_windows_config"))
        self.config.return_value = (False, "", "", "")
        self.automatic = self.enterContext(patch.object(resolver, "_automatic"))
        self.environment = self.enterContext(patch.object(resolver, "getproxies_environment"))
        self.environment.return_value = {}

    def test_windows_per_protocol_and_default(self):
        self.config.return_value = False, "", "http=plain:3128; https=tunnel:8080", ""
        self.assertEqual(resolver.system_proxy(SITE), "http://tunnel:8080")
        self.assertEqual(resolver.system_proxy("http://site.test"), "http://plain:3128")
        self.config.return_value = False, "", "https://[::1]:8080", ""
        self.assertEqual(resolver.system_proxy(SITE), "https://[::1]:8080")
        self.config.return_value = False, "", "http=plain:3128", ""
        self.assertIsNone(resolver.system_proxy(SITE))
        self.environment.assert_not_called()
        self.automatic.assert_not_called()

    def test_windows_exceptions(self):
        self.config.return_value = False, "", "proxy:80", "<local>;*.Example.test;files.test:443 10.1.*"
        for url in (SITE, "https://intranet/read", "http://10.1.2.3", "https://files.test"):
            self.assertIsNone(resolver.system_proxy(url))
        self.assertEqual(resolver.system_proxy("http://files.test"), "http://proxy:80")
        self.assertEqual(resolver.system_proxy("https://cdn.example.test.invalid"), "http://proxy:80")

    def test_explicit_pac_respects_direct_and_never_ignores_failure(self):
        pac = "https://example.test/config.pac"
        self.config.return_value = True, pac, "fallback:8888", ""
        self.automatic.return_value = "first:8080;second:3128", ""
        self.assertEqual(resolver.system_proxy(SITE), "http://first:8080")
        self.automatic.assert_called_once_with(SITE, pac)
        self.automatic.return_value = "", ""
        self.assertIsNone(resolver.system_proxy(SITE))
        self.automatic.side_effect = RuntimeError("PAC")
        with self.assertRaisesRegex(RuntimeError, "PAC"):
            resolver.system_proxy(SITE)
        self.environment.assert_not_called()

    def test_wpad_absent_uses_static_then_environment(self):
        self.config.return_value = True, "", "127.0.0.1:8080", ""
        self.automatic.return_value = None
        self.environment.return_value = {"https": "http://env:8081"}
        self.assertEqual(resolver.system_proxy(SITE), "http://127.0.0.1:8080")
        self.config.return_value = True, "", "", ""
        self.assertEqual(resolver.system_proxy(SITE), "http://env:8081")

    def test_environment_fallback_and_exceptions(self):
        self.assertIsNone(resolver.system_proxy(SITE))
        self.environment.return_value = {"https": "http://proxy:3128/", "no": ".example.test"}
        self.assertIsNone(resolver.system_proxy(SITE))
        with patch.object(resolver.sys, "platform", "linux"):
            self.assertEqual(resolver.system_proxy("https://other.test"), "http://proxy:3128")
            self.assertIsNone(resolver.system_proxy("http://other.test"))

    def test_invalid_proxy_is_an_error_without_leaking_addresses(self):
        for value in ("server:70000", "server:", "socks=server:1080", "https=", "bad=proxy",
                      "http://user:secret@proxy:badport", "http://server/path", "socks5://proxy"):
            self.config.return_value = False, "", value, ""
            with self.subTest(value=value), self.assertRaises(RuntimeError) as error:
                resolver.system_proxy(SITE)
            self.assertNotIn("secret", str(error.exception))
            self.assertNotIn("private", str(error.exception))
