"""Offline selective crop review, independent of the dashboard and live model."""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
import sys

from dataset_tools.lifecycle import strict_json_object
from dataset_tools.paths import safe_file
from dataset_tools.validation import file_sha256

from .calibration import METHOD, local_opinion
from .gates import _jsonl, prepare_training
from .review import REVIEW_COLUMNS, select_views


def _load_run(run, clip_hash):
    """Use the report, preprocessing, calibration and checkpoint from one sealed run."""
    from .data import Preprocessing
    from .models import load_checkpoint
    if run.parent.name != 'runs' or (run / 'failed.json').exists():
        raise ValueError('Expected a completed local training run')
    root = run.parent.parent
    report = strict_json_object(safe_file(run, 'run-report.json'))
    if report['valid'] is not True or report['operation'] != 'train' or report['final_test_pixels_accessed'] is not False:
        raise ValueError('Invalid training report')
    training = report['training']
    candidate = 'mobilenet_v3_small'
    plan = prepare_training(root, candidate=candidate)
    if (training['candidate'] != candidate or not plan['valid']
            or training['provenance']['dataset_lock_sha256'] != plan['provenance']['dataset_lock_sha256']):
        raise ValueError('Expected a current rights-checked local MobileNetV3-Small run')
    if any(asset['sha256'] == clip_hash for asset in _jsonl(root, 'manifest.jsonl')):
        raise ValueError('This replay source already occurs in the frozen dataset')
    hashes = report['artifact_hashes']
    for name in ('preprocessing.json', 'model.pt', 'calibration.json'):
        if file_sha256(safe_file(run, name)) != hashes[name]:
            raise ValueError(f'Local model artifact changed: {name}')
    calibration = strict_json_object(run / 'calibration.json')
    if (calibration['method'] != METHOD or training['calibration'] != calibration
            or not training['provenance'].get('held_out_calibration_sessions')):
        raise ValueError('A separate calibration holdout is required for local opinions')
    manifest = strict_json_object(run / 'preprocessing.json')
    prep = Preprocessing(**{k: manifest[k] for k in ('input_size', 'margin', 'pad_value', 'frame_cache_bytes')})
    if prep.manifest() != manifest or hashes['model.pt'] != training['checkpoint_sha256']:
        raise ValueError('Local preprocessing or checkpoint mismatch')
    model = load_checkpoint(run / 'model.pt', expected_sha256=hashes['model.pt'], candidate=candidate)
    if model.training_input_size != prep.input_size:
        raise ValueError('Checkpoint and preprocessing sizes differ')
    limit = training['provenance']['calibration_views_per_group']
    if type(limit) is not int or not 1 <= limit <= 3:
        raise ValueError('Invalid calibration view count')
    return model, prep, calibration, limit


def score_views(clip, views, run=None):
    """Decode selected source frames once, keeping only small per-view probability vectors."""
    from .models import configure_cpu
    configure_cpu(1)
    import cv2
    import torch
    from .data import Preprocessing, preprocess_bgr
    if not views:
        return {}
    source_hash = views[0]['source_sha256']
    model, prep, calibration, limit = _load_run(run, source_hash) if run else (None, Preprocessing(), None, 3)
    selected = defaultdict(list)
    for row in views:
        selected[row['frame_index']].append(row)
    probabilities = defaultdict(list)
    cap = cv2.VideoCapture(str(clip), cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
    try:
        with torch.inference_mode():
            for index in range(max(selected) + 1):
                if not cap.grab():
                    raise ValueError('Cannot decode required source frame')
                if index not in selected:
                    continue
                ok, image = cap.retrieve()
                for row in selected[index]:
                    if not ok or image.shape[:2] != (row['height'], row['width']):
                        raise ValueError('Source dimensions differ from replay')
                    box = [row[key] for key in ('left', 'top', 'right', 'bottom')]
                    crop = preprocess_bgr(image, box, prep)
                    if model is not None and len(probabilities[row['source_track_id']]) < limit:
                        vector = torch.softmax(model(crop.unsqueeze(0)), dim=1)[0].tolist()
                        probabilities[row['source_track_id']].append(vector)
    finally:
        cap.release()
    if file_sha256(clip) != source_hash:
        raise ValueError('Source changed while decoding views')
    return {key: local_opinion(vectors, calibration) for key, vectors in probabilities.items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('replay', 'clip', 'output'):
        parser.add_argument('--' + option, type=Path, required=True)
    parser.add_argument('--queue', type=Path, help='Restrict to session_id and source_track_id pairs')
    parser.add_argument('--verify-crops', action='store_true', help='Decode and preprocess selected views in memory')
    parser.add_argument('--run', type=Path, help='Calibrated training run. Requires a queue for selective review.')
    args = parser.parse_args(argv)
    try:
        if args.run and not args.queue:
            raise ValueError('Selective local opinions require a review queue')
        if args.output.exists():
            raise ValueError('Choose a new output directory')
        session, ids, views = select_views(args.replay, args.clip, args.queue)
        decode = bool(args.run or args.verify_crops)
        opinions = score_views(args.clip, views, args.run) if decode else {}
        available = {row['source_track_id'] for row in views}
        report = dict(session_id=session, tracks=len(ids), views=len(views),
                      views_decoded=len(views) if decode else 0, missing_tracks=sorted(ids - available),
                      review_only=True, local_model_requested=bool(args.run), tracks_scored=len(opinions),
                      accepted_opinions=sum(r['opinion'] != 'UNKNOWN' for r in opinions.values()))
        if args.run:
            report['run_report_sha256'] = file_sha256(args.run / 'run-report.json')
        args.output.mkdir(parents=True, exist_ok=False)
        with (args.output / 'blind_review.csv').open('x', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, fieldnames=REVIEW_COLUMNS, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(views)
        if args.run:
            with (args.output / 'local_opinions.csv').open('x', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fieldnames=(
                    'session_id', 'source_track_id', 'opinion', 'confidence', 'views', 'review_only'))
                writer.writeheader()
                for key, row in sorted(opinions.items()):
                    writer.writerow(dict(session_id=session, source_track_id=key, **row))
        with (args.output / 'local_review.json').open('x', encoding='utf-8') as stream:
            json.dump(report, stream, indent=2, allow_nan=False)
        print(json.dumps(report, allow_nan=False))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, csv.Error) as exc:
        print(f'Local review failed: {exc}', file=sys.stderr)
        return 1
    return 0
