"""Private, local RGB inference process. No camera or control API."""

import json
from pathlib import Path
import sys

from study_classification.live_uvh_lock import gpu_reservation
from study_classification.recording_uvh26 import _detector
from study_classification.uvh26_matching import matching_policy


MAX_FRAME_BYTES = 16 * 1024 * 1024


def serve(reader, writer, detector, *, review=False):
    import numpy as np

    threshold = matching_policy()['min_detection_score']
    detector.predict_query_aware([np.zeros((360, 640, 3), dtype=np.uint8)])
    writer.write(b'ready\n')
    writer.flush()
    while header := reader.readline(128):
        sequence, height, width = json.loads(header)
        size = height * width * 3
        if not (height > 0 and width > 0 and size <= MAX_FRAME_BYTES):
            raise ValueError('Invalid source dimensions')
        raw = reader.read(size)
        if len(raw) != size:
            raise EOFError('Incomplete source frame')
        bgr = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3)
        rgb = np.ascontiguousarray(bgr[:, :, ::-1])
        del raw, bgr
        if review:
            predictions, = detector.predict_query_evidence([rgb])
            result = [(query, det) for query, det in predictions if det[1] >= threshold]
        else:
            predictions, = detector.predict_query_aware([rgb])
            result = [row for row in predictions if row[1] >= threshold]
        del rgb
        writer.write(json.dumps([sequence, result], allow_nan=False).encode('ascii') + b'\n')
        writer.flush()


def main():
    root = Path(__file__).resolve().parents[1]
    if Path(sys.prefix).resolve() != (root / '.toolchain/uvh26/.venv').resolve():
        raise RuntimeError('UVH-26 requires its dedicated environment')
    # Keep third-party startup notices away from the private protocol.
    writer = sys.stdout.buffer
    sys.stdout = sys.stderr
    try:
        with gpu_reservation(root):
            serve(sys.stdin.buffer, writer, _detector(root, 'cuda', None), review='--review' in sys.argv[1:])
    except BlockingIOError:
        writer.write(b'busy\n')
        writer.flush()


if __name__ == '__main__':
    main()
