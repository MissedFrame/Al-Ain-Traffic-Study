"""Strict presentation-time contract for explicitly declared offline recordings.

This clock never guesses a recording date, synthesizes missing timestamps or
reorders frames. Receipt/progress/freshness remain separate runtime clocks.
"""
from dataclasses import dataclass
from datetime import datetime,timedelta,timezone
from fractions import Fraction
from numbers import Integral,Rational
import math
from uuid import uuid4


def aware_origin(value):
    if isinstance(value,str):
        try:value=datetime.fromisoformat(value.replace('Z','+00:00'))
        except ValueError:raise ValueError('Offline origin must be an ISO timezone-aware datetime') from None
    if not isinstance(value,datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Offline origin must be an explicit timezone-aware datetime')
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class SourceInstant:
    timestamp:datetime
    relative_seconds:float
    pts:int
    time_base:str


class MediaPresentationClock:
    """Retain native PTS, fencing each discontinuous decoder timeline.

    This does not assign a capture date. Missing media timing returns None so
    ordinary detection can continue without inventing a speed clock.
    """
    def __init__(self, epoch=None):
        self._epoch_root = epoch or uuid4().hex
        self._generation = 0
        self._previous = None
        self._base = None
        self._first = None

    def _reset(self):
        self._generation += 1
        self._previous = self._base = self._first = None

    def observe(self, pts, time_base):
        if (isinstance(pts, bool) or not isinstance(pts, Integral)
                or not -(2**63) <= pts < 2**63
                or isinstance(time_base, bool) or not isinstance(time_base, Rational)
                or time_base <= 0):
            self._reset()
            return None
        base = Fraction(time_base)
        if base.numerator >= 2**63 or base.denominator >= 2**63:
            self._reset()
            return None
        instant = int(pts) * base
        if self._previous is not None and (base != self._base or instant <= self._previous):
            self._reset()
        first = instant if self._first is None else self._first
        seconds = float(instant-first)
        if not math.isfinite(seconds):
            self._reset()
            return None
        self._previous, self._base, self._first = instant, base, first
        epoch = self._epoch_root if not self._generation else f'{self._epoch_root}:{self._generation}'
        return {'epoch': epoch, 'pts': int(pts), 'time_base_num': base.numerator,
                'time_base_den': base.denominator, 'time_base': str(base),
                'relative_seconds': seconds}


class PresentationClock:
    def __init__(self,origin):
        self.origin=aware_origin(origin)
        self._first=None
        self._previous=None
        self._previous_timestamp=None
        self._anchor_pts=None
        self._anchor_base=None
        self._anchor_epoch=None
        self._anchor_kind=None
        self._anchor_eligible=True

    def observation_anchor(self, epoch, origin_kind='test'):
        """Expose the first decoded PTS mapping, never a decode/receipt clock."""
        if self._anchor_pts is None:
            raise ValueError('Observation anchor requires an observed native PTS')
        if not self._anchor_eligible:
            raise ValueError('Observation anchor unavailable after offline time base change')
        if not isinstance(epoch,str) or not 1<=len(epoch)<=256 or origin_kind not in {'test','recorded'}:
            raise ValueError('Invalid observation anchor declaration')
        if self._anchor_epoch is not None and (epoch!=self._anchor_epoch or origin_kind!=self._anchor_kind):
            raise ValueError('Observation mapping changed within the offline clock')
        self._anchor_epoch=epoch;self._anchor_kind=origin_kind
        return {'schema_version':1,'epoch':epoch,'anchor_pts':self._anchor_pts,
            'time_base_num':self._anchor_base.numerator,'time_base_den':self._anchor_base.denominator,
            'anchor_utc':self.origin.isoformat(timespec='microseconds').replace('+00:00','Z'),
            'origin_kind':origin_kind,'mapping_method':'declared_offline_first_pts'}

    def observe(self,pts,time_base):
        if isinstance(pts,bool) or not isinstance(pts,Integral):
            raise ValueError('Offline frame is missing an integer presentation timestamp')
        if not -(2**63)<=pts<2**63:raise ValueError('Offline presentation timestamp exceeds signed64-bit range')
        if isinstance(time_base,bool) or not isinstance(time_base,Rational) or time_base<=0:
            raise ValueError('Offline frame requires a positive rational time base')
        base=Fraction(time_base)
        if max(base.numerator,base.denominator)>=2**63:
            raise ValueError('Offline time base exceeds supported rational range')
        base_changed=self._anchor_base is not None and base!=self._anchor_base
        if base_changed and self._anchor_epoch is not None:
            raise ValueError('Offline observation time base changed')
        instant=int(pts)*base
        if self._previous is not None and instant<=self._previous:
            raise ValueError('Offline presentation timestamps must be strictly increasing')
        first=instant if self._first is None else self._first
        try:
            seconds=float(instant-first)
            if not math.isfinite(seconds):raise ValueError('Nonfinite source offset')
            stamp=self.origin+timedelta(seconds=seconds)
        except (OverflowError,ValueError):
            raise ValueError('Offline presentation time exceeds supported datetime range') from None
        if self._previous_timestamp is not None and stamp<=self._previous_timestamp:
            raise ValueError('Offline presentation timestamps collide at datetime precision')
        self._first=first;self._previous=instant;self._previous_timestamp=stamp
        if base_changed:
            # Bare legacy clock observations remain valid presentation instants,
            # but their mixed-base history cannot later claim an epoch mapping.
            self._anchor_eligible=False
        if self._anchor_pts is None:
            self._anchor_pts=int(pts);self._anchor_base=base
        return SourceInstant(stamp,seconds,int(pts),str(base))
