"""Exercise the real stdio adapter against a scripted child with no network or credentials."""

import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from daisy_v2.sessions import codex
from daisy_v2.sessions.device import ENV
from daisy_v2.sessions.domain import Binding, Task
from daisy_v2.sessions.turns import Job, Progress

PEER = """
import json,sys

def read():
    return json.loads(input())

def write(**msg):
    print(json.dumps(msg),flush=True)

mode=sys.argv[1]
assert read()['method']=='initialize'
write(id=1,result={})
assert read()['method']=='initialized'
start=read()
params=start['params']
assert params['cwd']=='/workspace' and params['approvalPolicy']=='never'
if mode in ('resume','missing','mismatch'):
    assert start['method']=='thread/resume' and params['threadId']=='native'
    if mode=='missing':
        write(id=2,error={'code':-32000,'message':'sensitive runtime detail'})
        sys.exit()
else:
    assert start['method']=='thread/start'
    assert [t['name'] for t in params['dynamicTools']]==['daisy_task_detail']
write(id=2,result={'thread':{'id':'wrong' if mode=='mismatch' else 'native'}})
if mode=='mismatch':
    assert not sys.stdin.readline()
    sys.exit()
turn=read()
assert turn['method']=='turn/start'
assert turn['params']['sandboxPolicy']=={'type':'externalSandbox','networkAccess':'restricted'}
assert turn['params']['effort']=='high'
assert turn['params']['input'][-1]['text']=='review'
assert 'memo' in turn['params']['input'][0]['text']
write(id=3,result={'turn':{'id':'turn'}})
ids={'threadId':'native','turnId':'turn'}
for method,fields in [
    ('item/commandExecution/requestApproval',ids),
    ('item/tool/call',dict(ids, tool='send_message',arguments={})),
    ('item/tool/call',dict(ids, threadId='other',tool='daisy_task_detail',arguments={})),
    ('item/tool/call',dict(ids, tool='daisy_task_detail',arguments={'task_id':'foreign'})),
]:
    write(id=99,method=method,params=fields)
    assert 'error' in read()
write(id=100,method='item/tool/call',params=dict(ids,tool='daisy_task_detail',arguments={}))
result=read()
assert result['id']==100 and result['result']['success']
assert 'source_1' in result['result']['contentItems'][0]['text']
write(method='item/agentMessage/delta',params=dict(ids,itemId='message',threadId='other',delta='foreign'))
write(method='item/agentMessage/delta',params=dict(ids,itemId='message',delta='alpha'))
write(method='thread/tokenUsage/updated',params=dict(ids,tokenUsage={'last':{'totalTokens':5},'modelContextWindow':80}))
if mode=='eof':
    sys.exit()
if mode in ('stop','stall'):
    packet=read()
    assert packet['method']=='turn/interrupt' and packet['params']==ids
    if mode=='stall':
        sys.stdin.read()
        sys.exit()
    write(id=packet['id'],result={})
    status='interrupted'
else:
    write(method='item/completed',params=dict(ids,item={'type':'agentMessage','id':'message','text':'alpha beta'}))
    status='completed'
write(method='turn/completed',params={'threadId':'native','turn':{'id':'other','status':'failed'}})
write(method='turn/completed',params={'threadId':'native','turn':{'id':'turn','status':status}})
"""


class CodexProtocolTest(unittest.TestCase):
    def setUp(self):
        self.threads = []
        self.progress = Progress(self.threads.append)
        self.addCleanup(self.progress.stop.close)

    def execute(self, mode, thread=None):
        job = Job(
            Binding("desk", "/src", {}),
            Task("paper", "sample"),
            "/tmp",
            "session",
            thread,
            "turn",
            "fixture",
            "high",
            "review",
            [],
            True,
            "tester",
            dict(uri="daisy://projects/paper/tasks/sample", title="Task", handoffs=["memo"], events=["source_1"]),
        )
        return codex.execute([sys.executable, "-I", "-u", "-c", PEER, mode], ENV, job, self.progress)

    def test_start_resume_filtered_tools_and_context(self):
        self.assertEqual("completed", self.execute("start"))
        self.assertEqual("completed", self.execute("resume", "native"))
        self.assertEqual(["native", "native"], self.threads)
        self.assertEqual("alpha beta", self.progress.value["answer"])
        self.assertEqual({"used": 5, "window": 80}, self.progress.value["usage"])

    def test_mismatched_and_missing_threads_are_never_replaced(self):
        for mode in ("mismatch", "missing"):
            with self.assertRaises(codex.HistoryMissing):
                self.execute(mode, "native")
        self.assertEqual([], self.threads)

    def test_premature_exit_is_not_success(self):
        with self.assertRaises(codex.ProtocolError):
            self.execute("eof")
        self.assertEqual("alpha", self.progress.value["answer"])

    def interrupt(self, mode):
        started = threading.Event()
        output = self.progress.output

        def on_output(text):
            output(text)
            started.set()

        with patch.object(self.progress, "output", on_output), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.execute, mode)
            self.assertTrue(started.wait(3))
            self.progress.stop.set()
            return future.result(timeout=12)

    def test_interrupt_targets_the_current_turn(self):
        self.assertEqual("interrupted", self.interrupt("stop"))

    def test_unresponsive_peer_is_reaped(self):
        with patch.object(codex, "INTERRUPT_GRACE", 0.1):
            with self.assertRaises(TimeoutError):
                self.interrupt("stall")
