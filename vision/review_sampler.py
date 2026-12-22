"""One-frame lookahead for the optional 10 Hz simulated evidence review."""
from study_classification.recording_visual_classification import MOTOR_LABELS


class ReviewSampler:
    """The classifier owns the only pixel buffer. This selector holds IDs only.

    The producer and consumer call these methods while holding the normal
    handoff lock. The consumer's wall-clock timeout still works at EOF.
    """

    MAX_HOLD = .075

    def __init__(self):
        self.last_us = None
        self.heavy = set()
        self.release()

    def release(self):
        self.deadline = None
        self.missing = set()

    def remaining(self, now):
        return max(0., self.deadline - now) if self.deadline is not None else 0.

    def observe(self, stamp, objects, same_bin, pending, now):
        """Return (take this frame, id of the first frame if deferred)."""
        heavy = {key for key, (label, _) in objects.items() if label in ('bus', 'truck')}
        recent = self.last_us is not None and 0 < stamp - self.last_us <= 80_000
        missing = self.heavy - heavy if recent else set()
        self.last_us, self.heavy = stamp, heavy
        if same_bin:
            waiting = self.remaining(now) > 0
            wanted = self.missing
            self.release()
            if not waiting or pending is None or not wanted.intersection(heavy):
                return False, None
            # Preserve every already visible vehicle, including the heavy
            # family of the original frame. Never combine objects and pixels
            # from different source times or infer a second time for a bin.
            for key, (label, _) in pending.objects.items():
                if label in MOTOR_LABELS and (key not in objects or objects[key][0] not in MOTOR_LABELS):
                    return False, None
                if label in ('bus', 'truck') and key not in heavy:
                    return False, None
            return True, pending.frame_id

        self.release()
        if not any(label in MOTOR_LABELS for label, _ in objects.values()):
            return False, None
        # Only the first 20 ms of a 100 ms bin can safely wait for the next
        # observation on the 25 FPS demos. Late frames go straight through.
        if missing and stamp % 100_000 <= 20_000:
            self.deadline = now + self.MAX_HOLD
            self.missing = missing
        return True, None
