import logging
from unittest import TestCase
from unittest.mock import patch

from runtime.mac.inference_worker import enable_worker_diagnostics


class DiagnosticAdapterTests(TestCase):
    def test_codec_diagnostics_record_only_the_fixed_category(self):
        logger = logging.getLogger("portico.worker.diagnostics")
        handlers, propagate, level = logger.handlers[:], logger.propagate, logger.level
        try:
            logger.handlers = []
            enable_worker_diagnostics()
            with patch("runtime.mac.diagnostics._write") as sink:
                logger.warning("synthetic-untrusted-log-text")
            self.assertEqual(sink.call_args.args[1], "worker_codec_refusal")
            sink.assert_called_once()
        finally:
            logger.handlers = handlers
            logger.propagate, logger.level = propagate, level
