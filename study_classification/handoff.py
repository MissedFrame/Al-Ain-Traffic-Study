"""Bounded enqueue-only backend seam; receipt is explicitly not durable storage."""
from collections import OrderedDict
import hashlib
import json
import queue
import threading
import time

from .contracts import validate_assessment


class AssessmentHandoff:
    def __init__(self,consumer=None,*,camera_id=None,max_pending=64,persistence_mode=False,retry_seconds=5.):
        if type(max_pending) is not int or not 1<=max_pending<=64:
            raise ValueError('Backend assessment queue must contain one to 64 items')
        if type(persistence_mode) is not bool or type(retry_seconds) not in (int,float) or not 0<retry_seconds<=30:
            raise ValueError('Invalid bounded assessment retry policy')
        self.consumer=consumer;self.camera_id=camera_id
        self.persistence_mode=persistence_mode;self.retry_seconds=retry_seconds
        self.max_pending=max_pending;self.outstanding=0
        self.idle=threading.Event();self.idle.set()
        self.queue=queue.Queue(maxsize=max_pending)
        self.lock=threading.Lock();self.session=None;self.bundle=None;self.generation=0
        self.seen=OrderedDict();self.revisions=OrderedDict();self.thread=None;self.provenance=None
        self.model_version=None;self.taxonomy_version=None
        self.counts={'accepted':0,'duplicates':0,'rejected':0,'queue_dropped':0,'forwarded':0,'consumer_errors':0,'stale_dropped':0,
                     'retry_attempts':0,'retry_expired':0,'duplicate_conflicts':0}

    def reset(self,session=None,bundle=None,*,provenance=None,model_version=None,taxonomy_version=None):
        with self.lock:
            self.session=session;self.bundle=bundle;self.generation+=1
            self.provenance=provenance;self.model_version=model_version;self.taxonomy_version=taxonomy_version
            self.seen.clear();self.revisions.clear()
            if not self.persistence_mode:
                while True:
                    try:
                        self.queue.get_nowait();self.counts['stale_dropped']+=1
                        self.outstanding=max(0,self.outstanding-1)
                    except queue.Empty:break
            if not self.outstanding:self.idle.set()
            if (session or self.outstanding) and callable(self.consumer) and (self.thread is None or not self.thread.is_alive()):
                self.thread=threading.Thread(target=self._run,name='study-assessment-handoff',daemon=True)
                self.thread.start()

    def accept(self,value):
        with self.lock:
            identity=(self.camera_id,self.session,self.bundle,self.generation)
        try:
            event=validate_assessment(value,expected_camera=identity[0],expected_session=identity[1],expected_bundle=identity[2])
        except (ValueError,TypeError,KeyError,OverflowError):
            with self.lock:self.counts['rejected']+=1
            return False
        with self.lock:
            if identity!=(self.camera_id,self.session,self.bundle,self.generation):
                self.counts['stale_dropped']+=1;return False
            if not self.session or not self.bundle or not callable(self.consumer):
                self.counts['rejected']+=1;return False
            if ((self.provenance is not None and event['provenance']!=self.provenance)
                    or (self.model_version is not None and event['classifier_model_version']!=self.model_version)
                    or (self.taxonomy_version is not None and event['taxonomy_version']!=self.taxonomy_version)):
                self.counts['rejected']+=1;return False
            key=event['camera_id'],event['session_id'],event['source_track_id']
            digest=hashlib.sha256(json.dumps(event,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
            previous=self.seen.get(event['event_id'])
            if previous is not None:
                if self.persistence_mode and previous!=digest:
                    # Let PostgreSQL's event/content constraint record conflict.
                    self.counts['duplicate_conflicts']+=1
                else:
                    self.counts['duplicates']+=1;return False
            if not self.persistence_mode and event['assessment_revision']<=self.revisions.get(key,0):
                self.counts['rejected']+=1;return False
            if self.persistence_mode and self.outstanding>=self.max_pending:
                self.counts['queue_dropped']+=1;return False
            try:self.queue.put_nowait((self.generation,event,time.monotonic()+self.retry_seconds))
            except queue.Full:
                self.counts['queue_dropped']+=1;return False
            self.outstanding+=1;self.idle.clear()
            self.seen[event['event_id']]=digest;self.revisions[key]=event['assessment_revision']
            self.seen.move_to_end(event['event_id']);self.revisions.move_to_end(key)
            while len(self.seen)>1024:self.seen.popitem(last=False)
            while len(self.revisions)>512:self.revisions.popitem(last=False)
            self.counts['accepted']+=1
            return True

    def _run(self):
        while True:
            try:generation,event,deadline=self.queue.get(timeout=.1)
            except queue.Empty:
                with self.lock:
                    if self.session is None and not self.outstanding:
                        self.thread=None
                        return
                continue
            with self.lock:
                stale=not self.persistence_mode and generation!=self.generation
            if stale:
                with self.lock:self.counts['stale_dropped']+=1
            else:
                while True:
                    try:
                        acknowledged=self.consumer(event)
                        if acknowledged is not False:
                            with self.lock:self.counts['forwarded']+=1
                            break
                    except Exception:
                        with self.lock:self.counts['consumer_errors']+=1
                    if not self.persistence_mode:break
                    if time.monotonic()>=deadline:
                        with self.lock:self.counts['retry_expired']+=1
                        break
                    with self.lock:self.counts['retry_attempts']+=1
                    time.sleep(.01)
            with self.lock:
                self.outstanding=max(0,self.outstanding-1)
                if not self.outstanding:self.idle.set()
            self.queue.task_done()

    def drain(self,timeout=.5):
        """Wait off the frame callback for volatile deliveries, not SQL commits."""
        return self.idle.wait(max(0.,min(float(timeout),30.)))

    def snapshot(self):
        with self.lock:return {**self.counts,'pending':self.outstanding if self.persistence_mode else self.queue.qsize(),'durable':False,
                              'persistence_mode':self.persistence_mode}
