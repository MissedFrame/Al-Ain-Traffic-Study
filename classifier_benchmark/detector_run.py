"""Run one full-frame detection model over a benchmark dataset and keep its raw label for each view.

The detector comes from a factory with the signature of
``study_classification.uvh26_detector.create_detector``. Each view's frame is
decoded from the source video, and a detection is tied to the view's track box
by the product's ``match_frame``. Nothing is mapped to a study class and
nothing is voted across views: both are scored later from the stored run.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from importlib import import_module
from pathlib import Path
from time import perf_counter
from typing import Any

from classifier_benchmark import contract, extraction
from study_classification.recording_visual_classification import SCORE_BATCH_PIXELS
from study_classification.uvh26_matching import match_frame, matching_policy
from study_classification.uvh26_shadow import _observed_boxes

Box = tuple[float, float, float, float]
Detection = tuple[str, float, Box]
Candidate = tuple[Detection, dict[str, float]]
FrameSource = Callable[[Path, str, Iterable[int]], Iterator[tuple[int, int, Any]]]

ASSOCIATION_RULE = 'study_classification.uvh26_matching.match_frame'
_ASSOCIATION_KEYS = ('min_detection_score', 'min_iou', 'association_margin', 'min_rider_containment',
                     'max_rider_box_area_ratio', 'max_rider_box_width_ratio', 'rider_containment_weight')


def load_factory(dotted_path: str) -> Callable[[Path, str], Any]:
    """Resolve ``package.module:function`` to the detector factory it names."""
    module_name, separator, attribute = dotted_path.partition(':')
    if not separator or not module_name or not attribute:
        raise ValueError(f'Expected a factory as package.module:function, got {dotted_path!r}')
    factory = getattr(import_module(module_name), attribute, None)
    if not callable(factory):
        raise ValueError(f'{dotted_path} is not a callable detector factory')
    return factory


def label_space(detector: Any) -> list[str]:
    class_ids = detector.provenance.get('class_ids')
    if not isinstance(class_ids, Mapping) or not class_ids:
        raise ValueError('The detector provenance must list its labels under class_ids')
    return [class_ids[class_id] for class_id in sorted(class_ids)]


def query_candidates(rows: Iterable[tuple[int, Detection]]) -> list[Candidate]:
    """Fold the label hypotheses of one decoder query into one detection that carries all of them.

    A query-based detector can score several labels for the same box. Left
    as separate detections they tie on overlap and ``match_frame`` rejects
    the track; folded, the strongest label matches and the others stay
    available to any later class map or voting rule.
    """
    hypotheses: dict[int, dict[str, float]] = {}
    boxes: dict[int, Box] = {}
    for query, (label, score, box) in rows:
        scores = hypotheses.setdefault(query, {})
        scores[label] = max(score, scores.get(label, 0.0))
        boxes[query] = box
    candidates = []
    for query, scores in hypotheses.items():
        label = max(scores, key=scores.__getitem__)
        candidates.append(((label, scores[label], boxes[query]), scores))
    return candidates


def detection_candidates(detections: Iterable[Detection]) -> list[Candidate]:
    return [((label, score, box), {label: score}) for label, score, box in detections]


def associate(boxes: Mapping[int, Box], candidates: list[Candidate]) -> dict[int, dict[str, Any]]:
    """Tie detections to track boxes on one frame; every box and detection takes part in the contest."""
    matched_indices: dict[int, int] = {}
    matches = match_frame(boxes, [detection for detection, _ in candidates], matched_indices=matched_indices)
    associated = {}
    for track, match in matches.items():
        (_, _, box), scores = candidates[matched_indices[track]]
        associated[track] = {'label': match.raw_label, 'score': match.confidence, 'scores': dict(scores),
                             'overlap': match.overlap, 'rider_containment': match.rider_containment, 'box': box}
    return associated


def without_minor_scores(tracks: Mapping[str, list[dict[str, Any]]], floor: float) -> dict[str, list[dict[str, Any]]]:
    """Keep only the per-label scores a detection needs to count for the product."""
    return {track_id: [{**entry, 'scores': {label: score for label, score in entry['scores'].items() if score >= floor}}
                       for entry in entries] for track_id, entries in tracks.items()}


def _frame_boxes(dataset_directory: Path, manifest: dict[str, Any]) -> tuple[dict[int, dict[int, Box]], dict[str, int], str]:
    """Every confirmed track box on each view frame, keyed like the product's saved tracks."""
    view_frames = {view['frame_index'] for track in manifest['tracks'] for view in track['views']}
    if (dataset_directory / extraction.OBSERVATIONS_NAME).is_file():
        run = extraction.read_observations(dataset_directory)
        if run.header['source'].get('sha256') != manifest['source']['sha256']:
            raise ValueError('Saved stage-one observations belong to a different video than the manifest')
        boxes = {frame.frame_index: _observed_boxes(
            (item.source_track_id, item.label, item.box, item.confirmed, True) for item in frame.objects)
            for frame in run.frames if frame.frame_index in view_frames}
        return boxes, {track['track_id']: track['source_track_id'] for track in manifest['tracks']}, 'stage_one_observations'
    width, height = manifest['source']['width'], manifest['source']['height']
    keys = {track['track_id']: number for number, track in enumerate(manifest['tracks'], start=1)}
    boxes: dict[int, dict[int, Box]] = {}
    for track in manifest['tracks']:
        for view in track['views']:
            left, top, right, bottom = view['box']
            boxes.setdefault(view['frame_index'], {})[keys[track['track_id']]] = (
                left / width, top / height, right / width, bottom / height)
    return boxes, keys, 'manifest_views_only'


def _batches(frames: Iterator[tuple[int, int, Any]], size: int) -> Iterator[list[tuple[int, int, Any]]]:
    batch = []
    for frame in frames:
        batch.append(frame)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def run_detector(dataset_directory: Path, *, factory: str, run_id: str, device: str,
                 repository_root: Path = extraction.REPOSITORY_ROOT, batch_size: int | None = None,
                 frame_source: FrameSource = extraction.decoded_frames,
                 progress: Callable[[int, int], None] | None = None) -> dict[str, Any]:
    """Score every view frame with the factory's detector and write ``predictions/<run_id>.json``."""
    dataset_directory = Path(dataset_directory)
    manifest = contract.load_manifest(dataset_directory)
    source = manifest['source']
    width, height = source['width'], source['height']
    video = repository_root / source['file']
    if frame_source is extraction.decoded_frames and extraction.file_sha256(video) != source['sha256']:
        raise ValueError(f'{video} is not the video this dataset was built from')
    frame_boxes, track_keys, competing_boxes = _frame_boxes(dataset_directory, manifest)
    wanted: dict[int, list[tuple[str, str]]] = {}
    for track in manifest['tracks']:
        for view in track['views']:
            wanted.setdefault(view['frame_index'], []).append((track['track_id'], view['view_id']))
            if track_keys[track['track_id']] not in frame_boxes.get(view['frame_index'], {}):
                raise ValueError(f"{track['track_id']}/{view['view_id']} has no confirmed track box on its frame")
    if batch_size is None:
        # The batch the production recording classifier uses for this picture size.
        batch_size = max(1, min(8, SCORE_BATCH_PIXELS // (width * height)))

    started = perf_counter()
    detector = load_factory(factory)(repository_root, device)
    model_load_seconds = perf_counter() - started
    query_evidence = hasattr(detector, 'predict_query_evidence')
    predict = detector.predict_query_evidence if query_evidence else detector.predict
    candidates_of = query_candidates if query_evidence else detection_candidates
    tracks: dict[str, list[dict[str, Any]]] = {track['track_id']: [] for track in manifest['tracks']}
    frames_scored = 0
    inference_seconds = 0.0
    started = perf_counter()
    for batch in _batches(frame_source(video, 'rgb24', wanted), batch_size):
        inference_started = perf_counter()
        predictions = predict([pixels for _, _, pixels in batch])
        inference_seconds += perf_counter() - inference_started
        for (frame_index, _, _), rows in zip(batch, predictions, strict=True):
            associated = associate(frame_boxes[frame_index], candidates_of(rows))
            for track_id, view_id in wanted[frame_index]:
                entry = associated.get(track_keys[track_id])
                if entry is not None:
                    left, top, right, bottom = entry['box']
                    tracks[track_id].append({'view_id': view_id, **entry, 'box': [
                        round(left * width, 3), round(top * height, 3), round(right * width, 3), round(bottom * height, 3)]})
        frames_scored += len(batch)
        if progress is not None:
            progress(frames_scored, len(wanted))
    if frames_scored != len(wanted):
        raise ValueError('The frame source did not deliver every view frame')
    views = sum(len(track['views']) for track in manifest['tracks'])
    policy = matching_policy()
    predictions_document = {
        'schema_version': contract.SCHEMA_VERSION,
        'dataset_id': manifest['dataset_id'],
        'run_id': run_id,
        'model': {
            'factory': factory,
            'detector': detector.provenance,
            'association': {
                'rule': ASSOCIATION_RULE,
                'policy': {key: policy[key] for key in _ASSOCIATION_KEYS},
                'competing_boxes': competing_boxes,
                'hypotheses': 'folded_per_decoder_query' if query_evidence else 'one_per_detection',
                'entry': 'label and score are the matched detection\'s strongest label; overlap is its intersection '
                         'over union with the track box; box is the detection in source pixels',
                'scores': 'every_label_returned_for_the_detection',
            },
            'manifest_sha256': extraction.file_sha256(dataset_directory / contract.MANIFEST_NAME),
            'run': {'frames': frames_scored, 'batch_size': batch_size, 'views': views,
                    'views_with_prediction': sum(len(entries) for entries in tracks.values()),
                    'model_load_seconds': round(model_load_seconds, 3),
                    'inference_seconds': round(inference_seconds, 3),
                    'decode_and_inference_seconds': round(perf_counter() - started, 3)},
        },
        'label_space': label_space(detector),
        'tracks': tracks,
    }
    written = contract.write_predictions(dataset_directory, predictions_document, manifest)
    if written.stat().st_size > contract.MAX_BENCHMARK_JSON_BYTES:
        # The contract's reader refuses a larger file, so a run this big keeps only the scores that can count.
        predictions_document['tracks'] = without_minor_scores(tracks, policy['min_detection_score'])
        predictions_document['model']['association']['scores'] = 'labels_at_or_above_min_detection_score'
        contract.write_predictions(dataset_directory, predictions_document, manifest)
    return predictions_document
