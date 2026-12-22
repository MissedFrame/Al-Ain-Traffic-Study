"""Private, local RGB inference process. No camera or control API."""

import json
from pathlib import Path
import sys

from study_classification.live_uvh_lock import gpu_reservation
from study_classification.recording_uvh26 import _detector
from study_classification.uvh26_matching import matching_policy
from study_classification.uvh26_revised import compare_queries


MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_FIELD_BATCH = 8


def _field_batch(reader, writer, predict, headers):
    """Process one bounded field batch, retaining the request ID on each output."""
    import numpy as np

    if not isinstance(headers, list) or not 1 <= len(headers) <= MAX_FIELD_BATCH:
        raise ValueError('Invalid number of field frames')
    images, sequences = [], []
    for sequence, height, width in headers:
        if (any(type(v) is not int or v <= 0 for v in (sequence, height, width))
                or (sequences and sequence <= sequences[-1]) or height * width * 3 > MAX_FRAME_BYTES):
            raise ValueError('Invalid field frame header')
        size = height * width * 3
        raw = reader.read(size)
        if len(raw) != size:
            raise EOFError('Incomplete field frame')
        images.append(np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3))
        sequences.append(sequence)
        del raw
    predictions = predict(images)
    output = [[seq, compare_queries(queries)[1]]
              for seq, queries in zip(sequences, predictions, strict=True)]
    writer.write(json.dumps(['field_batch', output], allow_nan=False).encode('ascii') + b'\n')
    writer.flush()


def serve(reader, writer, detector, *, review=False, legacy=False):
    import numpy as np

    threshold = matching_policy()['min_detection_score']
    # Keep original decoder IDs until matching. The standard profile only
    # sends compact, resolved detections back to the motion worker.
    raw_queries = review or not legacy
    if raw_queries and hasattr(detector, 'live_bgr_predictor'):
        predict = detector.live_bgr_predictor(MAX_FIELD_BATCH)
    else:
        predict_rgb = detector.predict_query_evidence if raw_queries else detector.predict_query_aware

        def predict(images):
            return predict_rgb([np.ascontiguousarray(image[:, :, ::-1]) for image in images])
    predict([np.zeros((360, 640, 3), dtype=np.uint8)])
    writer.write(b'ready\n')
    writer.flush()
    while header := reader.readline(1024):
        request = json.loads(header)
        if request[0] == 'field_batch' and not review and not legacy:
            _field_batch(reader, writer, predict, request[1])
            continue
        sequence, height, width = request
        size = height * width * 3
        if not (height > 0 and width > 0 and size <= MAX_FRAME_BYTES):
            raise ValueError('Invalid source dimensions')
        raw = reader.read(size)
        if len(raw) != size:
            raise EOFError('Incomplete source frame')
        bgr = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3)
        predictions, = predict([bgr])
        del raw, bgr
        if review:
            result = [(query, det) for query, det in predictions if det[1] >= threshold]
        elif legacy:
            result = [row for row in predictions if row[1] >= threshold]
        else:
            result = compare_queries(predictions)[1]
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
            serve(sys.stdin.buffer, writer, _detector(root, 'cuda', None),
                  review='--review' in sys.argv[1:], legacy='--legacy-matching' in sys.argv[1:])
    except BlockingIOError:
        writer.write(b'busy\n')
        writer.flush()


if __name__ == '__main__':
    main()
