import subprocess
import sys
from unittest import TestCase
from setup.linux.tests.support import ROOT

from setup.linux.tests import require_linux

require_linux()

PROBE = r'''
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import os, subprocess, sys
from runtime.linux.worker_process import WorkerProcess
from setup.linux.tests.support import job
CHILD = """import os,sys,time
from pathlib import Path
scratch=Path(sys.argv[1])
descendant=os.fork()
if descendant == 0:
    while True: time.sleep(1)
(scratch/'running').write_text(str(os.getpid())+' '+str(descendant))
while True: time.sleep(1)
"""
with TemporaryDirectory() as folder:
    root=Path(folder)
    revoked=[]
    channels=[]
    def spawn(assignment,uid,channel,scratch):
        channels.append(channel.fileno())
        return subprocess.Popen([sys.executable,'-B','-c',CHILD,str(scratch)], start_new_session=True,
                                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    process=WorkerProcess(root,spawn,revoked.append)
    before=len(list(Path('/proc/self/fd').iterdir()))
    for name in ('one','next'):
        assignment=job(name)
        with process.launch(assignment,os.geteuid()) as channel:
            expires=monotonic()+3
            while True:
                markers=list(root.glob('job-*/running'))
                if markers and markers[0].read_text():
                    pids=list(map(int,markers[0].read_text().split()))
                    assert len(pids)==2
                    break
                assert monotonic()<expires,'worker never became ready'
                sleep(0.01)
        for pid in pids:
            try: os.kill(pid,0)
            except ProcessLookupError: pass
            else: raise AssertionError('worker/descendant survived')
        assert not list(root.iterdir()),'scratch survived retirement'
        assert revoked[-1]==assignment
        assert channel.fileno()==-1
    assert len(revoked)==2
    assert len(list(Path('/proc/self/fd').iterdir()))==before
print('retired and next job admitted')
'''


class WorkerProcessTests(TestCase):
    def test_real_worker_descendants_fds_scratch_lease_and_next_job(self):
        result = subprocess.run([sys.executable, "-B", "-c", PROBE], cwd=ROOT, capture_output=True,
                                 text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "retired and next job admitted\n")
