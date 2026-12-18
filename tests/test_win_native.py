import ctypes
import sys
import unittest
from unittest.mock import Mock, patch

import win_native


class PasswordTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(win_native.protect_password(""), "")
        self.assertEqual(win_native.unprotect_password(""), "")

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI")
    def test_unicode_round_trip(self):
        value = "вымышленный пароль 🛠 42"
        blob = win_native.protect_password(value)
        self.assertTrue(blob.isascii())
        self.assertEqual(win_native.unprotect_password(blob), value)

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI")
    def test_invalid_or_unprotected_input(self):
        for invalid in ("not-base64", "dGVzdA==", None):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(RuntimeError, "пароль прокси"):
                    win_native.unprotect_password(invalid)

    def test_unsupported_platform(self):
        with patch.object(win_native.sys, "platform", "linux"):
            with self.assertRaisesRegex(RuntimeError, "Windows"):
                win_native.protect_password("test")


class ClipboardTests(unittest.TestCase):
    def setUp(self):
        self.kernel = Mock()
        self.user = Mock()
        self.enterContext(patch.object(win_native, "_clipboard_api", return_value=(self.kernel, self.user)))
        self.enterContext(patch.object(win_native.time, "sleep"))
        self.buffer = ctypes.create_string_buffer(256)
        self.kernel.GlobalLock.return_value = ctypes.addressof(self.buffer)
        self.kernel.GlobalAlloc.return_value = 23
        self.user.CreateWindowExW.return_value = 11

    def test_copy_full_url_and_transfer_ownership(self):
        self.user.OpenClipboard.side_effect = [False, True]
        value = "https://example.test/файл.zip?q=🐱&sig=%2B"
        win_native.copy_text(value)
        encoded = (value + "\0").encode("utf-16-le")
        self.assertEqual(self.buffer.raw[:len(encoded)], encoded)
        self.kernel.GlobalAlloc.assert_called_once_with(2, len(encoded))
        self.kernel.GlobalUnlock.assert_called_once_with(23)
        self.user.SetClipboardData.assert_called_once_with(13, 23)
        self.user.CloseClipboard.assert_called_once()
        self.kernel.GlobalFree.assert_not_called()
        self.user.DestroyWindow.assert_called_once_with(11)

    def test_busy_never_empties_clipboard(self):
        self.user.OpenClipboard.return_value = False
        with self.assertRaisesRegex(RuntimeError, "занят"):
            win_native.copy_text("test")
        self.user.EmptyClipboard.assert_not_called()
        self.user.CloseClipboard.assert_not_called()
        self.kernel.GlobalFree.assert_called_once_with(23)
        self.user.DestroyWindow.assert_called_once_with(11)

    def test_failure_frees_memory(self):
        self.user.SetClipboardData.return_value = None
        with self.assertRaisesRegex(RuntimeError, "скопировать"):
            win_native.copy_text("test")
        self.kernel.GlobalFree.assert_called_once_with(23)
        self.user.CloseClipboard.assert_called_once()
        self.user.DestroyWindow.assert_called_once_with(11)
