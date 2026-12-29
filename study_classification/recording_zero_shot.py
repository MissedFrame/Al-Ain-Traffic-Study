"""Classify the saved motor tracks of a sealed recording from zero-shot scores of their crops."""
from collections import defaultdict
from importlib import import_module
import math
import os
from pathlib import Path
from time import perf_counter

from . import recording_visual_classification as pilot, visual_pilot_crops as crops, zero_shot_policy
from .recording_uvh26 import _has_area, _is_observed
from .visual_pilot_crops import TRAINED_HEAD_RECORDING_POLICY, ZERO_SHOT_RECORDING_POLICY
from .zero_shot_scorer import SIGLIP2

ZERO_SHOT_RECEIPT_NAME = pilot.ZERO_SHOT_RECEIPT_NAME
RECEIPT_VERSION = 6
SCORE_BATCH_CROPS = 16
# A recording is sealed with the name of its classifier, and that name fixes the rule its tracks are decided by.
RECORDING_RULES = {ZERO_SHOT_RECORDING_POLICY: zero_shot_policy.RULES[zero_shot_policy.POLICY_ID],
                   TRAINED_HEAD_RECORDING_POLICY: zero_shot_policy.RULES[zero_shot_policy.HEAD_POLICY_ID]}


def zero_shot_model(device):
    return {**SIGLIP2.provenance(), 'device': device}


def create_scorer(repo_root, device, head=None):
    from .zero_shot_scorer import SiglipZeroShotScorer

    return SiglipZeroShotScorer(zero_shot_policy.prompts()['classes'], device=device, root=repo_root,
                                further_prompts=zero_shot_policy.further_prompts(), head=head)


def _track_spans(trajectory, source, references, motor, cancelled):
    first_hits, clocks, spans = {}, [], {}
    for pts, elapsed, offset, objects in crops._projection_frames(trajectory, source, cancelled):
        clocks.append(pts)
        seen = set()
        for key, _, box, confirmed, detected in objects:
            if not _is_observed(confirmed, detected):
                continue
            if key in seen or key not in references:
                raise ValueError('Observed trajectory has repeated or unbound saved tracks')
            seen.add(key)
            first_hits.setdefault(key, math.floor(offset * 1_000_000))
            if key in motor and _has_area(box):
                spans[key] = spans.get(key, (elapsed,))[0], elapsed
    return clocks, spans, first_hits


def _wanted_crops(trajectory, source, spans, cancelled):
    """Map each native frame PTS to the (track, pixel bounds, tracked box size in pixels) crops chosen from it."""
    width, height = source['source_width'], source['source_height']
    choices = {key: zero_shot_policy.ViewChoice(start, end, width=width, height=height)
               for key, (start, end) in spans.items()}
    for pts, elapsed, _, objects in crops._projection_frames(trajectory, source, cancelled):
        for key, _, box, confirmed, detected in objects:
            if key in choices and _is_observed(confirmed, detected) and _has_area(box):
                choices[key].offer(pts, elapsed, box)
    wanted = defaultdict(list)
    for key, choice in sorted(choices.items()):
        for pts, _, (left, top, right, bottom) in choice.views():
            pixel_box = (left * width, top * height, right * width, bottom * height)
            wanted[pts].append((key, zero_shot_policy.crop_bounds(pixel_box, width, height),
                                (pixel_box[2] - pixel_box[0], pixel_box[3] - pixel_box[1])))
    return dict(wanted)


class CropVotes:
    """Score the crops of the chosen views in batches and keep what the decision reads of every view of every track."""

    def __init__(self, scorer, cancelled=None):
        self.scorer, self.cancelled = scorer, cancelled
        self.views = defaultdict(list)
        self.scored = 0
        self._pending = []

    def visit(self, item, native_image):
        source_id, bounds, box_size = item
        self._pending.append((source_id, native_image.crop(bounds), box_size))
        if len(self._pending) == SCORE_BATCH_CROPS:
            self.flush()

    def flush(self):
        if not self._pending:
            return
        crops._check_cancelled(self.cancelled)
        try:
            rows = self.scorer.encode([image for _, image, _ in self._pending])
            if len(rows) != len(self._pending):
                raise ValueError('Scorer did not return one row per crop')
            for (source_id, image, (box_width, box_height)), prompt_logits in zip(self._pending, rows, strict=True):
                self.views[source_id].append(zero_shot_policy.read_view(
                    prompt_logits, self.scorer.prompt_classes, self.scorer.further_labels,
                    head_classes=self.scorer.head_classes,
                    crop_area=image.width * image.height, box_width=box_width, box_height=box_height))
            self.scored += len(self._pending)
        except InterruptedError:
            raise
        except Exception as error:
            raise pilot.PilotModelError('Zero-shot scoring did not complete') from error
        finally:
            for _, image, _ in self._pending:
                image.close()
            self._pending.clear()


def track_decisions(motor, views, decide):
    rows = []
    for source_id, track in motor.items():
        rows.append({'source_track_id': source_id, 'track_id': track['track_id'], **decide(views.get(source_id, ()))})
    return rows


def _scorer(repo_root, device, factory, head):
    try:
        # Load PyAV ahead of Torch so both runtimes can initialize on Windows.
        import_module('av')
        scorer = (factory or create_scorer)(repo_root, device, head)
        if (scorer.checkpoint.provenance() != SIGLIP2.provenance() or scorer.device.type != device
                or set(scorer.prompt_classes) != set(zero_shot_policy.class_map())
                or set(scorer.further_labels) != set(zero_shot_policy.further_prompts())
                or list(scorer.head_classes) != (head['classes'] if head else [])):
            raise ValueError('Loaded scorer differs from the pinned SigLIP 2 model, its prompts, its head or the requested device')
    except InterruptedError:
        raise
    except Exception as error:
        raise pilot.PilotModelError('Zero-shot scorer could not start') from error
    return scorer


def run_observed_zero_shot(run_directory, trajectory, facts, repo_root, *, device='cuda', cancelled=None,
                           scorer_factory=None):
    """Publish one result for every admitted saved motor track after verified scoring."""
    if device not in ('cuda', 'cpu'):
        raise ValueError('Unsupported zero-shot device')
    crops._check_cancelled(cancelled)
    run_directory, trajectory = (Path(os.path.abspath(path)) for path in (run_directory, trajectory))
    run, source, fingerprint, tracks, references, scope, observed_sha = pilot._observed_inputs(
        run_directory, trajectory, facts)
    evidence = {'projection_id': trajectory.stem, 'trajectory_sha256': source['trajectory_sha256'],
                'raw_log_sha256': source['raw_log_sha256']}
    rule = RECORDING_RULES.get(run.get('recording_pilot_policy'))
    if (rule is None or facts.get('classification_evidence') != evidence
            or run.get('worker_trace_sha256', evidence['raw_log_sha256']) != evidence['raw_log_sha256']):
        raise ValueError('Zero-shot observation evidence or policy differs from the sealed recording')
    output = pilot._available_output(trajectory.parent.parent, ZERO_SHOT_RECEIPT_NAME)
    index_digest = pilot._index_binding(trajectory, source, fingerprint)
    motor = {key: row for key, row in sorted(tracks.items()) if row['observed_label'] in pilot.MOTOR_LABELS}
    clocks, spans, first_hits = _track_spans(trajectory, source, references, motor, cancelled)
    pilot._verify_facts(tracks, first_hits, scope, observed_sha, index_digest, len(clocks))
    policy, head = rule.policy(), rule.head()
    wanted = _wanted_crops(trajectory, source, spans, cancelled)
    chosen_views = sum(len(items) for items in wanted.values())

    crops._check_cancelled(cancelled)
    started = perf_counter()
    votes = CropVotes(_scorer(Path(repo_root), device, scorer_factory, head), cancelled)
    model_load_ms = round((perf_counter() - started) * 1000)
    started = perf_counter()
    crops._visit_native_crops(run_directory / 'retained-input.mp4', wanted, clocks, run, source, fingerprint,
                              votes.visit, cancelled=cancelled)
    votes.flush()
    if votes.scored != chosen_views:
        raise ValueError('Native frame visitor did not score every chosen view')
    payload = pilot._payload(run, fingerprint, scope, observed_sha,
                             track_decisions(motor, votes.views, rule.decide), RECEIPT_VERSION)
    payload.update(model=zero_shot_model(device), policy=policy, evidence=evidence,
                   processing={'scored_views': votes.scored, 'model_load_ms': model_load_ms,
                               'scoring_ms': round((perf_counter() - started) * 1000)})
    crops._check_cancelled(cancelled)
    return pilot._publish(output, payload)
