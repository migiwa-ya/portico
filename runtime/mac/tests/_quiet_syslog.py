"""Keep unit tests from writing to the real system log.

diagnostics writes value-free lines with the syslog module. Tests that drive
failure paths would otherwise mix their records into the operator's
`log show` output. Tests that inspect calls still patch
`runtime.mac.diagnostics.syslog.<name>`; they patch this stand-in instead.
"""
import types

from runtime.mac import diagnostics

if not getattr(diagnostics.syslog, "_portico_test_stub", False):
    stub = types.ModuleType("syslog")
    stub._portico_test_stub = True
    stub.LOG_NOTICE = 5
    stub.openlog = lambda *args, **kwargs: None
    stub.syslog = lambda *args, **kwargs: None
    diagnostics.syslog = stub
