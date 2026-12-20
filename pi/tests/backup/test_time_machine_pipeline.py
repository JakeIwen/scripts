"""Real verifier processes and streaming clients against an isolated fake cloud."""
import fcntl
import hashlib
import json
from contextlib import nullcontext
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import icloud_backup as cloud
import backup_admission
from .backup_lock_fixtures import temporary_registry
import time_machine_pipeline as pipeline
from time_machine_pipeline import VerificationPipeline
from time_machine_verification import ObjectVerifier
from time_machine_store import atomic_json, read_json


def object_row(digest, data):
    return {'Path':digest,'IsDir':False,'Size':len(data),'ModTime':'stable','ID':digest}


class WorkerCleanupTests(unittest.TestCase):
    def test_cleanup_ignores_late_signals_and_still_sends_its_result(self):
        for failure in (None, cloud.Deferred('supervisor stopped')):
            with self.subTest(failure=failure):
                handlers = {}
                def set_handler(signum, handler):
                    handlers[signum] = handler
                def cleanup():
                    self.assertIs(handlers[signal.SIGTERM], signal.SIG_IGN)
                    self.assertIs(handlers[signal.SIGINT], signal.SIG_IGN)
                    if failure:
                        raise failure
                reader, writer = mock.Mock(), mock.Mock()
                with mock.patch.object(pipeline.os, 'nice'), \
                        mock.patch.object(pipeline.signal, 'signal', side_effect=set_handler), \
                        mock.patch.object(pipeline.backup_admission, 'use', return_value=nullcontext()), \
                        mock.patch.object(pipeline, 'Follower'), \
                        mock.patch.object(cloud, 'stop_child', side_effect=cleanup) as stop:
                    pipeline.verification_worker({}, Path('.'), {}, {}, 1,
                                                 None, None, None, reader, writer, None)
                stop.assert_called_once()
                reader.close.assert_called_once()
                writer.send.assert_called_once_with(
                    {'kind': pipeline.ResultKind.COMPLETE, 'message': '', 'errno': None, 'detail': ''})
                writer.close.assert_called_once()

    def test_cleanup_preserves_the_result_of_a_deferred_follower(self):
        reader, writer = mock.Mock(), mock.Mock()
        with mock.patch.object(pipeline.os, 'nice'), mock.patch.object(pipeline.signal, 'signal'), \
                mock.patch.object(pipeline.backup_admission, 'use', return_value=nullcontext()), \
                mock.patch.object(pipeline, 'Follower') as follower, \
                mock.patch.object(cloud, 'stop_child'):
            follower.return_value.run.side_effect = cloud.Deferred('supervisor stopped')
            pipeline.verification_worker({}, Path('.'), {}, {}, 1,
                                         None, None, None, reader, writer, None)
        writer.send.assert_called_once_with(
            {'kind': pipeline.ResultKind.DEFERRED, 'message': 'supervisor stopped', 'errno': None, 'detail': ''})
        writer.close.assert_called_once()

    def test_rclone_error_detail_crosses_the_worker_boundary(self):
        reader, writer = mock.Mock(), mock.Mock()
        failure = cloud.command_failure(cloud.RCLONE, 'hashsum', 5,
            json.dumps({'level': 'error', 'msg': 'Failed to hashsum: dial tcp: i/o timeout', 'object': 'chunk-1'}))
        with mock.patch.object(pipeline.os, 'nice'), mock.patch.object(pipeline.signal, 'signal'), \
                mock.patch.object(pipeline.backup_admission, 'use', return_value=nullcontext()), \
                mock.patch.object(pipeline, 'Follower') as follower, \
                mock.patch.object(cloud, 'stop_child'):
            follower.return_value.run.side_effect = failure
            pipeline.verification_worker({}, Path('.'), {}, {}, 1, None, None, None, reader, writer, None)
        result = writer.send.call_args.args[0]
        self.assertEqual(result, {'kind': pipeline.ResultKind.ERROR, 'message': 'rclone command failed (exit 5)',
                                  'errno': None, 'detail': 'Failed to hashsum: dial tcp: i/o timeout: chunk-1'})
        parent = object.__new__(VerificationPipeline)
        parent.pending, parent.sent, parent.latest, parent.result = [], set(), {}, None
        parent.updates = mock.Mock(**{'get_nowait.side_effect': pipeline.Empty})
        parent.process = mock.Mock(exitcode=1)
        parent.reader = mock.Mock(**{'poll.return_value': True, 'recv.return_value': result})
        with self.assertRaises(RuntimeError) as raised:
            parent.progress()
        self.assertEqual(str(raised.exception), 'rclone command failed (exit 5)')
        self.assertEqual(raised.exception.detail, 'Failed to hashsum: dial tcp: i/o timeout: chunk-1')


class UplinkHoldBoundaryTests(unittest.TestCase):
    def test_uplink_unknown_keeps_its_type_across_the_worker_boundary(self):
        reader, writer = mock.Mock(), mock.Mock()
        with mock.patch.object(pipeline.os, 'nice'), mock.patch.object(pipeline.signal, 'signal'), \
                mock.patch.object(pipeline.backup_admission, 'use', return_value=nullcontext()), \
                mock.patch.object(pipeline, 'Follower') as follower, \
                mock.patch.object(cloud, 'stop_child'):
            follower.return_value.run.side_effect = cloud.UplinkUnknown('selected uplink identity is unknown')
            pipeline.verification_worker({}, Path('.'), {}, {}, 1, None, None, None, reader, writer, None)
        result = writer.send.call_args.args[0]
        self.assertEqual(result['kind'], pipeline.ResultKind.UPLINK_UNKNOWN)
        parent = object.__new__(VerificationPipeline)
        parent.pending, parent.sent, parent.latest, parent.result = [], set(), {}, None
        parent.updates = mock.Mock(**{'get_nowait.side_effect': pipeline.Empty})
        parent.process = mock.Mock(exitcode=0)
        parent.reader = mock.Mock(**{'poll.return_value': True, 'recv.return_value': result})
        with self.assertRaisesRegex(cloud.UplinkUnknown, 'identity is unknown'):
            parent.progress()

    def test_forked_verifier_never_writes_worker_hold_state(self):
        pipeline.uplink_hold.set_reporter(mock.Mock())
        self.addCleanup(pipeline.uplink_hold.set_reporter, None)
        with mock.patch.object(pipeline.os, 'nice'), mock.patch.object(pipeline.signal, 'signal'), \
                mock.patch.object(pipeline.backup_admission, 'use', return_value=nullcontext()), \
                mock.patch.object(pipeline, 'Follower'), mock.patch.object(cloud, 'stop_child'):
            pipeline.verification_worker({}, Path('.'), {}, {}, 1, None, None, None, mock.Mock(), mock.Mock(), None)
        self.assertIsNone(pipeline.uplink_hold.REPORTER)

    def test_follower_starts_no_command_while_the_uploader_holds(self):
        import threading
        hold = threading.Event(); hold.set()
        follower = object.__new__(pipeline.Follower)
        follower.parent_hold, follower.meter = hold, mock.Mock()
        checks = []
        def check():
            checks.append(1)
            if len(checks) == 3:
                hold.clear()
        follower.check = check
        with mock.patch.object(pipeline.time, 'sleep'):
            follower.wait_for_parent()
        self.assertEqual(len(checks), 3)
        follower.parent_hold = None
        follower.wait_for_parent()
        self.assertEqual(len(checks), 3)


@unittest.skipUnless(sys.platform.startswith('linux'), 'admission proof requires Linux fdinfo')
class PipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root / 'remote'; self.remote.mkdir()
        registry = self.enterContext(temporary_registry())
        self.admission = self.enterContext(registry.admitted(cloud.backup_locks.TIME_MACHINE))
        self.a, self.b = b'completed earlier', b'next uploaded chunk'
        self.da, self.db = (hashlib.sha256(value).hexdigest() for value in (self.a,self.b))
        self.expected = {k:{'sha256':k,'bytes':len(v)} for k,v in ((self.da,self.a),(self.db,self.b))}
        (self.remote / self.da).write_bytes(self.a)
        self.rows = {self.da: object_row(self.da,self.a)}
        self.cfg = {'remote':'icloud:fake','bandwidth_limit':'8M', 'guard_interval_seconds':0.01,
                    'no_progress_timeout_seconds':5}
        self.real_run = cloud.run

    def fake_network(self, args, cfg, **kwargs):
        operation = args[1]
        if operation == 'lsjson':
            return json.dumps([object_row(p.name,p.read_bytes()) for p in self.remote.iterdir()])
        self.assertEqual(operation, 'hashsum')
        self.assertIn('--download', args)
        files = args[args.index('--files-from-raw') + 1]
        report = args[args.index('--output-file') + 1]
        code = ('import pathlib,sys,hashlib,backup_locks; root=pathlib.Path(sys.argv[1]); '
                'names=pathlib.Path(sys.argv[2]).read_text().splitlines(); '
                'out=open(sys.argv[3],"w"); '
                '[backup_locks.require_held(int(fd), pathlib.Path(path)) '
                'for fd, path in zip(sys.argv[4::2], sys.argv[5::2])]; '
                '[out.write(hashlib.sha256((root/n).read_bytes()).hexdigest()+"  "+n+"\\n") for n in names]; out.close()')
        held = [str(part) for lock in (self.admission.cloud, self.admission.download) for part in (lock.fd, lock.path)]
        return self.real_run([sys.executable, '-c', code, str(self.remote), files, report, *held],
                             cfg, parked=False, progress=kwargs.get('progress'))

    def pipeline(self, network=None):
        patches = [mock.patch.object(cloud,'run',side_effect=network or self.fake_network),
                   mock.patch.object(cloud,'check_work_allowed')]
        for patch in patches:
            patch.start(); self.addCleanup(patch.stop)
        return VerificationPipeline(self.cfg,self.root,self.expected,self.rows, admission=self.admission)

    def until(self, pipeline, condition, *, timeout=8):
        deadline = time.monotonic() + timeout
        while not condition():
            pipeline.progress()
            if time.monotonic()>deadline: self.fail('verifier did not make expected progress')
            time.sleep(0.02)

    def checkpoints(self):
        return read_json(self.root/'verified-objects.json',{})

    def test_existing_chunks_then_new_completions_verify_before_upload_finishes(self):
        with self.pipeline() as follower:
            self.until(follower,lambda:self.da in self.checkpoints())
            self.assertFalse(follower.done.is_set())
            self.assertIsNone(cloud.CHILD)
            (self.remote/self.db).write_bytes(self.b)
            # Visibility alone does not admit an in-flight object.
            time.sleep(0.1)
            self.assertNotIn(self.db,self.checkpoints())
            follower.completed_object(self.db)
            # On a freshly booted Linux VM, the first inventory may still wait
            # for the verifier's 15-second poll gate (last_inventory starts at 0).
            self.until(follower, lambda: self.db in self.checkpoints(), timeout=23)
            self.assertFalse(follower.done.is_set())
            follower.finish(lambda _:None)
        self.assertEqual(set(self.checkpoints()),set(self.expected))
        proof = self.checkpoints()[self.da]
        self.assertEqual(proof['expected'],self.expected[self.da])
        self.assertEqual(proof['remote'],cloud.remote_fingerprint(self.rows[self.da]))

    def test_verifier_uses_explicit_bundle_without_parent_context_or_environment(self):
        with mock.patch.dict(os.environ, {'VANPI_BACKUP_JOB_LOCK_FD': 'invalid-after-admission',
                                         'VANPI_BACKUP_LOCK_DIR': '/not-the-admitted-registry'}):
            with self.assertRaises(RuntimeError):
                backup_admission.current()
            with self.pipeline() as follower:
                self.until(follower, lambda: self.da in self.checkpoints())
                follower.finish(lambda _: None)

    def test_wrong_hash_is_not_checkpointed_and_is_reported_to_uploader(self):
        atomic_json(self.root/'verified-objects.json', {self.da:{'expected':self.expected[self.da],
            'remote':cloud.remote_fingerprint(self.rows[self.da]),'verified_at':1}})
        (self.remote/self.db).write_bytes(b'X'*len(self.b))
        self.rows[self.db]=object_row(self.db,self.b)
        with self.pipeline() as follower:
            with self.assertRaises(RuntimeError):
                self.until(follower,lambda:False)
        self.assertNotIn(self.db,self.checkpoints())
        self.assertIn(self.da,self.checkpoints())

    def test_checkpoint_reuse_does_not_redownload_completed_objects(self):
        proof={'expected':self.expected[self.da],'remote':cloud.remote_fingerprint(self.rows[self.da]),'verified_at':1}
        atomic_json(self.root/'verified-objects.json',{self.da:proof})
        def reject_download(*_args,**_kwargs):
            raise RuntimeError('completed checkpoint was downloaded again')
        with self.pipeline(reject_download) as follower:
            self.until(follower,lambda:follower.progress().get('verified_files')==1)
            follower.finish(lambda _:None)
        self.assertEqual(self.checkpoints()[self.da],proof)

    def test_abort_stops_real_streaming_client_and_preserves_completed_checkpoint(self):
        proof={'expected':self.expected[self.da],'remote':cloud.remote_fingerprint(self.rows[self.da]),'verified_at':1}
        atomic_json(self.root/'verified-objects.json',{self.da:proof})
        (self.remote/self.db).write_bytes(self.b)
        self.rows[self.db]=object_row(self.db,self.b)
        pid_file=self.root/'client.pid'
        def slow_download(args,cfg,**kwargs):
            code='import pathlib,os,time; pathlib.Path('+repr(str(pid_file))+').write_text(str(os.getpid())); time.sleep(30)'
            return self.real_run([sys.executable,'-c',code],cfg,parked=False,stream_hash=True,progress=kwargs.get('progress'))
        with self.pipeline(slow_download) as follower:
            self.until(follower,pid_file.exists)
            pid=int(pid_file.read_text())
        with self.assertRaises(ProcessLookupError): os.kill(pid,0)
        self.assertEqual(self.checkpoints(),{self.da:proof})

    def test_verifier_retains_job_and_both_direction_locks_until_it_stops(self):
        held = (self.admission.job, self.admission.cloud, self.admission.download)
        with self.pipeline() as follower:
            self.until(follower,lambda:self.da in self.checkpoints())
            for record in held:
                os.close(record.fd)
            for record in held:
                with self.subTest(path=record.path.name), record.path.open('r+') as contender:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for record in held:
            with self.subTest(path=record.path.name), record.path.open('r+') as contender:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_final_identity_change_invalidates_only_affected_proof(self):
        verifier=ObjectVerifier(self.expected,self.root/'verified-objects.json')
        self.rows[self.db]=object_row(self.db,self.b)
        for key in self.expected:
            verifier.verify(key,self.rows[key],lambda k:self.expected[k])
        changed={**self.rows,self.db:{**self.rows[self.db],'ID':'replacement'}}
        self.assertEqual(verifier.invalidate_changed(changed),[self.db])
        self.assertEqual(set(self.checkpoints()),{self.da})


if __name__=='__main__': unittest.main()
