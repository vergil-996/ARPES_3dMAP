"""Windows startup should keep optional inventory queries outside the import path."""
from types import SimpleNamespace
import platform
import threading
import unittest
from unittest.mock import Mock, patch

from bandscope.kernel import platform_info


class PlatformInfoTests(unittest.TestCase):
    def warm(self, workers=1):
        with patch.object(platform_info, "sys", SimpleNamespace(platform="win32")), \
                patch.object(threading, "active_count", return_value=workers):
            platform_info.warm_platform_info()

    def test_cache_population_uses_stdlib_fallback_and_restores_query(self):
        original = Mock(side_effect=AssertionError("blocking service called"))

        def read():
            with self.assertRaises(OSError):
                platform._wmi_query("OS", "Version")

        with patch.object(platform, "_wmi_query", original, create=True), \
                patch.object(platform, "uname", side_effect=read) as uname, \
                patch.object(platform, "platform", side_effect=read) as full:
            self.warm()
            uname.assert_called_once_with()
            full.assert_called_once_with()
            self.assertIs(platform._wmi_query, original)
            original.assert_not_called()

    def test_no_override_after_worker_start_or_on_other_platforms(self):
        with patch.object(platform, "_wmi_query", Mock(), create=True), \
                patch.object(platform, "uname") as uname, patch.object(platform, "platform") as full:
            self.warm(workers=2)
            with patch.object(platform_info, "sys", SimpleNamespace(platform="linux")):
                platform_info.warm_platform_info()
            uname.assert_not_called()
            full.assert_not_called()

    def test_restoration_even_when_cache_setup_raises(self):
        original = Mock()
        with patch.object(platform, "_wmi_query", original, create=True), \
                patch.object(platform, "uname", side_effect=RuntimeError("simulated")):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                self.warm()
            self.assertIs(platform._wmi_query, original)
