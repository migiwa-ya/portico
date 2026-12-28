from unittest import TestCase

from runtime.mac import diagnostics


class QuietSyslogTest(TestCase):
    def test_tests_do_not_reach_the_real_syslog(self):
        self.assertTrue(getattr(diagnostics.syslog, "_portico_test_stub", False))
