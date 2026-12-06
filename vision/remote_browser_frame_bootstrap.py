"""Load pinned source for the guest browser-frame subprocess."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
import sys


class _NoVideoDecoder:
    @staticmethod
    def find_spec(fullname, path=None, target=None):
        # TorchVision tries its optional PyAV import on the first image
        # inference. The JPEG-only helper deliberately has no video decoder.
        if fullname == 'av' or fullname.startswith('av.'):
            raise ModuleNotFoundError('PyAV is disabled in the JPEG worker', name=fullname)
        return None

def _load_pinned(name: str, path: Path, expected: str):
    source = path.read_bytes()
    if hashlib.sha256(source).hexdigest() != expected:
        raise ValueError('Browser helper source has changed')
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    exec(compile(source, str(path), 'exec'), module.__dict__)
    return module


def _configure_guest_tracker(helper, tentative_seconds: float, confirmed_seconds: float) -> None:
    if not 0.3 <= tentative_seconds <= confirmed_seconds <= 5.0:
        raise ValueError('Invalid guest tracking timeouts')

    class GuestFrameWorker(helper._FrameWorker):
        def __init__(self, *args):
            super().__init__(*args)
            self._tracker_parameters['max_lost_seconds'] = confirmed_seconds

        def reset(self, message):
            result = super().reset(message)
            # The production browser samples every 500 ms before inference
            # and network time. Preserve tentative IDs across those samples.
            self.tracker.tentative_lost_seconds = tentative_seconds
            return result

    helper._FrameWorker = GuestFrameWorker

def main() -> int:
    vision = Path(__file__).resolve().parent
    protocol = vision.parent / 'backend' / 'src' / 'traffic_api' / 'live_frame_protocol.py'
    try:
        protocol_hash, helper_hash, tentative_seconds, confirmed_seconds, *args = sys.argv[1:]
        sys.dont_write_bytecode = True
        sys.meta_path.insert(0, _NoVideoDecoder())
        sys.path.insert(0, str(vision))
        _load_pinned('traffic_api.live_frame_protocol', protocol, protocol_hash)
        helper = _load_pinned('browser_frame_worker', vision / 'browser_frame_worker.py', helper_hash)
        _configure_guest_tracker(helper, float(tentative_seconds), float(confirmed_seconds))
    except Exception:
        sys.stdout.buffer.write(b'{"v":1,"type":"error","code":"live_worker_unavailable"}\n')
        sys.stdout.buffer.flush()
        return 1
    return helper.main(args)


if __name__ == '__main__':
    raise SystemExit(main())
