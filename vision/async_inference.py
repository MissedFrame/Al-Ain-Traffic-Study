"""Bounded CPU inference with one owner for preprocessing and ordered results.

OpenVINO owns concurrent computation; Python alone consumes results in source
order. Tracking remains in the worker main thread. Input owners live until the
request completes, and outputs are copied before a slot can be reused.
"""
from collections import deque
from dataclasses import dataclass
import time

_FAILED_DRAIN_OWNER = None  # At most one fatal worker owner, retained until exit.


@dataclass(frozen=True)
class PreparedDetections:
    captured: object
    detected: object
    stages_ms: dict
    started_at: float
    conversion_ms: float

    def _predict(self, frame):
        if frame['frame'] != self.captured.frame_id:
            raise RuntimeError('Prepared detections belong to another source frame')
        return self.detected


@dataclass
class _Pending:
    captured: object
    request: object
    tensor: object
    array: object
    started_at: float
    preprocess_ms: float
    conversion_ms: float
    reusable: bool = False


class OpenVinoRequests:
    def __init__(self, detector, count=3, *, field_mode=False):
        if type(count) is not int or (count!=3 and not (field_mode and count==2)):
            raise ValueError('Only the validated three-request mode is supported')
        self.detector=detector
        self.predictor=detector._model.predictor
        self.field_mode=field_mode
        self.spare_input=None
        if not self.predictor.done_warmup:
            raise RuntimeError('Initialize the predictor with the first real frame before async inference')
        self.compiled=self.predictor.model.compiled
        self.requests=[self.compiled.create_infer_request() for _ in range(count)]
        self.free=deque(self.requests)
        self.pending=deque()
        self.closed=False

    @property
    def full(self):return not self.free

    def submit(self, captured, conversion_ms=0., *, replace_oldest=False):
        if self.closed:raise RuntimeError('Inference pipeline is closed')
        if replace_oldest:
            if not self.full:raise RuntimeError('Only replace a slot in a full inference pipeline')
        elif self.full:raise RuntimeError('Inference pipeline capacity exceeded')
        import torch
        started=time.perf_counter()
        prepare=getattr(self.predictor,'prepare_field_input',None) if self.field_mode else None
        tensor=prepare(captured.bgr,self.spare_input) if prepare is not None else None
        reusable=tensor is not None
        if reusable:
            self.spare_input=None
        else:
            tensor=self.predictor.preprocess([captured.bgr]).contiguous()
        if tensor.device.type!='cpu' or tensor.dtype!=torch.float32:
            raise RuntimeError('Async inference requires a float32 CPU tensor')
        array=tensor.numpy()
        preprocess_ms=(time.perf_counter()-started)*1000
        # Stage one new frame while the active requests still own their inputs.
        # Wait and detach the oldest result only when its replacement is ready.
        previous=self.collect() if replace_oldest else None
        request=self.free.popleft()
        # Keep ownership even if start_async raises after partially starting.
        item=_Pending(captured,request,tensor,array,started,preprocess_ms,conversion_ms,reusable)
        self.pending.append(item)
        request.start_async({self.compiled.input():array},share_inputs=True)
        return previous

    def collect(self):
        if self.closed:raise RuntimeError('Inference pipeline is closed')
        if not self.pending:raise RuntimeError('No pending inference')
        import numpy as np
        import torch
        item=self.pending[0]
        if not item.request.wait_for(5000):
            raise TimeoutError('Oldest CPU inference did not complete within five seconds')
        count=len(self.compiled.outputs)
        detach=getattr(self.predictor, "detach_field_output", None) if self.field_mode and count == 1 else None
        if detach is not None:
            outputs=[torch.from_numpy(detach(item.request.get_output_tensor(0).data))]
        else:
            outputs=[torch.from_numpy(np.array(item.request.get_output_tensor(i).data,copy=True))
                     for i in range(count)]
        forward_ms=float(item.request.latency)
        self.pending.popleft()
        self.free.append(item.request)
        return item,outputs,forward_ms

    def postprocess(self, collected):
        item,outputs,forward_ms=collected
        captured=item.captured
        began=time.perf_counter()
        self.predictor.batch=([f'frame-{captured.frame_id}'],[captured.bgr],[''])
        results=self.predictor.postprocess(outputs,item.tensor,[captured.bgr])
        frame={'data':captured.bgr,'frame':captured.frame_id,'source':'live-or-file-worker-input',
               'output':'','occurrence':captured.timestamp}
        detected=(self.detector._create_detection_from_boxes(frame,results[0].boxes) if results
                  else self.detector._create_empty_detection(frame))
        # The request has completed and no postprocessor still borrows this
        # input. Keep just one spare for the next replacement, scoped to a clip.
        if item.reusable:
            self.spare_input=item.tensor
            item.reusable=False
        return PreparedDetections(captured,detected,{'preprocess':item.preprocess_ms,'forward':forward_ms,
            'postprocess':(time.perf_counter()-began)*1000},item.started_at,item.conversion_ms)

    def close(self):
        global _FAILED_DRAIN_OWNER
        self.spare_input=None
        if self.closed and not self.pending:return
        self.closed=True
        if self.pending:_FAILED_DRAIN_OWNER=self
        for item in self.pending:
            try:item.request.cancel()
            except Exception:pass  # Completion verification below is authoritative.
        deadline=time.perf_counter()+2.
        complete=True
        for item in self.pending:
            try:done=item.request.wait_for(max(0,int((deadline-time.perf_counter())*1000)))
            except Exception:done=False
            complete=complete and done
        if not complete:
            # Never free borrowed inputs while a failed request might still read
            # them. This worker fails closed; its supervisor owns process exit.
            _FAILED_DRAIN_OWNER=self
            raise RuntimeError('CPU cancellation did not drain; input ownership retained until worker exit')
        self.pending.clear()
        if _FAILED_DRAIN_OWNER is self:_FAILED_DRAIN_OWNER=None


def ordered_frames(reader, detector, max_frames, max_fps, *, factory=OpenVinoRequests,
                   clock=time.perf_counter, sleep=time.sleep, materialize=None):
    """Yield first-frame bootstrap, then owned async results in source order.

    The caller processes the bootstrap before requesting the next yield. Pacing
    follows an absolute admission phase. After the first resumed admission,
    at most three additional slots can be recovered. Older missed slots never
    form an unbounded backlog; live input still limits new source observations.
    """
    import queue
    if materialize is None:
        from worker import materialize_frame as materialize
    pipeline=None
    admitted=0
    source_ended=False
    next_admission=None
    period=1./max_fps
    def next_frame():
        nonlocal admitted,next_admission,source_ended
        if source_ended or (max_frames is not None and admitted>=max_frames):return None
        while True:
            try:error=reader.errors.get_nowait()
            except queue.Empty:error=None
            if error is not None:raise RuntimeError('Video reader failed during async inference') from error
            if next_admission is not None:
                remaining=next_admission-clock()
                if remaining>0:
                    sleep(min(.25,remaining));continue
            try:captured=reader.frames.get(timeout=.25)
            except queue.Empty:
                if reader.thread is not None and not reader.thread.is_alive():
                    try:error=reader.errors.get_nowait()
                    except queue.Empty:error=None
                    if error:raise RuntimeError('Video reader failed during async inference') from error
                    if reader.offline:
                        source_ended=True
                        return None
                    raise RuntimeError('Live source stopped producing frames')
                continue
            began=clock();captured=materialize(captured);conversion_ms=(clock()-began)*1000
            now=clock()
            next_admission=(now+period if next_admission is None
                            else max(next_admission+period,now-2*period))
            admitted+=1
            return captured,conversion_ms
    try:
        first=next_frame()
        if first is None:return
        yield first[0],detector,None,first[1]
        if max_frames==1:return
        pipeline=factory(detector,3)
        while len(pipeline.pending)<3:
            item=next_frame()
            if item is None:break
            pipeline.submit(*item)
        while pipeline.pending:
            collected=pipeline.collect()
            item=next_frame()
            if item is not None:pipeline.submit(*item)
            prepared=pipeline.postprocess(collected)
            yield prepared.captured,prepared,prepared.started_at,prepared.conversion_ms
    finally:
        if pipeline is not None:pipeline.close()
