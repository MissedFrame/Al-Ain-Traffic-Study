"""One JSONL serialization boundary, with a bounded nonblocking metadata inbox."""
from __future__ import annotations

from collections import deque,OrderedDict
import json
import threading
import time

from .contracts import MAX_ASSESSMENT_BYTES, validate_assessment,validate_study_status,canonical_uuid,integer


class ProtocolWriter:
    def __init__(self, emit, *, emit_line=None, max_pending=64, max_pending_bytes=256*1024,clock=time.monotonic):
        if type(max_pending) is not int or not 1 <= max_pending <= 256 or type(max_pending_bytes) is not int or not 1024 <= max_pending_bytes <= 1024*1024:
            raise ValueError('Protocol metadata queue caps must be bounded')
        self.emit=emit
        # Optional stdout fast path consumes the already bounded JSONL string.
        # Dictionary callbacks remain the default for callers/tests.
        self.emit_line=emit_line
        self._write_lock=threading.Lock()
        self._queue_lock=threading.Lock()
        self._pending=deque()
        self.max_pending=max_pending;self.max_bytes=max_pending_bytes
        self.pending_bytes=0;self.dropped=0;self.sent=0
        self.clock=clock;self._retry=OrderedDict();self.retry_bytes=0
        self.retry_deadline_dropped=0;self.retry_capacity_dropped=0;self.coalesced=0
        self.busy_deferred=0;self.source_handoff=None

    def submit_metadata(self,payload):
        if payload.get('type')=='assessment':
            payload=validate_assessment(payload)
        elif payload.get('type')=='status':
            payload=self._status(payload)
        else:
            raise ValueError('Metadata handoff accepts only assessment/status')
        encoded=json.dumps(payload,separators=(',',':'),allow_nan=False).encode('utf-8')
        if len(encoded)+1>MAX_ASSESSMENT_BYTES:
            raise ValueError('Metadata exceeds its 32 KiB cap')
        if not self._queue_lock.acquire(blocking=False):
            self.busy_deferred+=1;return False
        try:
            if len(self._pending)>=self.max_pending or self.pending_bytes+len(encoded)>self.max_bytes:
                if payload['type']=='assessment':
                    key=(payload['camera_id'],payload['session_id'],payload['source_track_id'])
                    previous=self._retry.get(key)
                    if previous and payload['assessment_revision']<=previous[0]['assessment_revision']:
                        self.coalesced+=1;return True
                    old=previous[1] if previous else 0
                    if (previous is None and len(self._retry)>=self.max_pending) or self.retry_bytes-old+len(encoded)>self.max_bytes:
                        self.dropped+=1;self.retry_capacity_dropped+=1;return False
                    self._retry[key]=(json.loads(encoded),len(encoded),self.clock()+5)
                    self.retry_bytes+=len(encoded)-old
                    if previous:self.coalesced+=1
                    return True
                self.dropped+=1;return False
            self._pending.append((json.loads(encoded),len(encoded)))
            self.pending_bytes+=len(encoded)
            return True
        finally:
            self._queue_lock.release()

    def _next(self):
        with self._queue_lock:
            now=self.clock()
            for key,(item,size,deadline) in list(self._retry.items()):
                if now>=deadline:
                    self.retry_bytes-=size;del self._retry[key]
                    self.retry_deadline_dropped+=1;self.dropped+=1
            if self._pending:
                item,size=self._pending.popleft();self.pending_bytes-=size
            elif self._retry:
                _,(item,size,_)=self._retry.popitem(last=False);self.retry_bytes-=size
            else:return None
            return item

    def write(self,payload):
        kind=payload.get('type')
        if kind not in {'ready','frame','assessment','status','live_uvh'}:
            raise ValueError('Unknown worker protocol envelope')
        if kind=='assessment':payload=validate_assessment(payload)
        elif kind=='status':payload=self._status(payload)
        elif kind=='ready' and 'study_classification' in payload:validate_study_status(payload['study_classification'])
        maximum=2*1024*1024 if kind=='frame' else MAX_ASSESSMENT_BYTES
        line=json.dumps(payload,separators=(',',':'),allow_nan=False,ensure_ascii=True)
        # ensure_ascii makes character and UTF-8 byte counts identical.
        if len(line)+1>maximum:
            raise ValueError('Worker protocol envelope exceeds its cap')
        if self.emit_line is None:
            del line
        else:
            line+='\n'
        with self._write_lock:
            if self.emit_line is None:self.emit(payload)
            else:self.emit_line(line)
            # Only the normal output stage writes the inbox. Classifier
            # callbacks never own stdout or wait for a pipe/file write.
            pending=self._next()
            if pending is not None:
                self.emit(pending);self.sent+=1

    def flush(self, *, timeout=.5):
        if not self._write_lock.acquire(timeout=max(0,timeout)):
            return False
        try:
            while True:
                item=self._next()
                if item is None:return True
                self.emit(item);self.sent+=1
        finally:
            self._write_lock.release()

    def snapshot(self):
        with self._queue_lock:
            result={'pending':len(self._pending),'pending_bytes':self.pending_bytes,'sent':self.sent,'dropped':self.dropped,
                'retry_pending':len(self._retry),'retry_bytes':self.retry_bytes,'retry_deadline_dropped':self.retry_deadline_dropped,
                'retry_capacity_dropped':self.retry_capacity_dropped,'coalesced':self.coalesced,'busy_deferred':self.busy_deferred}
            result.update(self.source_handoff.snapshot() if self.source_handoff else
                {'source_retry_pending':0,'source_retry_bytes':0,'source_retry_dropped':0})
            return result

    @staticmethod
    def _status(payload):
        if set(payload)!={'type','session_id','study_classification','protocol'}:raise ValueError('Status fields must be metadata only')
        canonical_uuid(payload['session_id'])
        validate_study_status(payload['study_classification'])
        allowed={'pending','pending_bytes','sent','dropped','retry_pending','retry_bytes','retry_deadline_dropped',
            'retry_capacity_dropped','coalesced','busy_deferred','source_retry_pending','source_retry_bytes','source_retry_dropped'}
        if not isinstance(payload['protocol'],dict) or set(payload['protocol'])!=allowed:
            raise ValueError('Unknown protocol metrics')
        for value in payload['protocol'].values():integer(value)
        return payload


class MetadataHandoff:
    """Frame-loop-owned latest-event retry for every unacknowledged submission."""
    def __init__(self,writer,*,clock=time.monotonic,max_items=64,max_bytes=256*1024):
        if type(max_items) is not int or not 1<=max_items<=64 or type(max_bytes) is not int or not 1024<=max_bytes<=256*1024:
            raise ValueError('Source retry slots/bytes must remain bounded')
        self.writer=writer;self.clock=clock;self.max_items=max_items;self.max_bytes=max_bytes
        self.pending=OrderedDict();self.bytes=0;self.dropped=0
        writer.source_handoff=self

    def offer(self,event):
        event=validate_assessment(event)
        if self.writer.submit_metadata(event):return True
        key=event['camera_id'],event['session_id'],event['source_track_id']
        size=len(json.dumps(event,separators=(',',':')).encode())
        previous=self.pending.get(key)
        if previous and previous[0]['assessment_revision']>=event['assessment_revision']:return True
        old=previous[1] if previous else 0
        if (previous is None and len(self.pending)>=self.max_items) or self.bytes-old+size>self.max_bytes:
            self.dropped+=1;return False
        self.pending[key]=(event,size,self.clock()+5);self.bytes+=size-old
        return True

    def pump(self):
        for key,(event,size,deadline) in list(self.pending.items()):
            if self.clock()>=deadline:
                del self.pending[key];self.bytes-=size;self.dropped+=1
            elif self.writer.submit_metadata(event):
                del self.pending[key];self.bytes-=size

    def snapshot(self):
        return {'source_retry_pending':len(self.pending),'source_retry_bytes':self.bytes,'source_retry_dropped':self.dropped}
