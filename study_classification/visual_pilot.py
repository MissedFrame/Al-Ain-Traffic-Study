"""Offline, exploratory vehicle subtype suggestions from local TinyCLIP crops."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
import hashlib
from io import BytesIO
import json
import math
from pathlib import Path

from dataset_tools.paths import _absolute_path_without_reparse, safe_file
from study_classification import CLASS_ORDER
from study_classification.contracts import canonical_uuid, integer, sha256_hex


MODEL_ID = 'wkcn/TinyCLIP-ViT-8M-16-Text-3M-YFCC15M'
MODEL_REVISION = 'a2a8c6eaa2549ad66eb7c31b85022bf58273a26c'
MODEL_SHA256 = '9339ee3d736344d0ddcaa6c03edc9f89688f08caaea5401220885233da726fcc'
_MODEL_FILES = {
    'model.safetensors': (93_812_468, MODEL_SHA256),
    'config.json': (4_602, 'c586d856dbd5589b67525db9e791ee0917402405672c7773aead373efb7d7bca'),
    'preprocessor_config.json': (316, '910e70b3956ac9879ebc90b22fb3bc8a75b6a0677814500101a4c072bd7857bd'),
    'tokenizer.json': (2_224_041, 'b556ac8c99757ffb677208af34bc8c6721572114111a6e0aaf5fa69ff0b8d842'),
}
_MODEL_DOCUMENTS = {'README.md', 'LICENSE', 'LICENSE.txt', '.gitattributes'}
VIEW_COUNT = 3
MIN_CROP_SIDE = 32
MIN_SCORE = .45
MIN_MARGIN = .15
SUBTYPE_POLICY = 'tinyclip_visual_subtype_v1'
STUDY_CLASS_POLICY = 'tinyclip_study_class_consensus_v2'
STUDY_MARGIN_POLICY = 'tinyclip_study_class_margin_v3'
BALANCED_STUDY_POLICY = 'tinyclip_balanced_study_scores_v4'
DECISION_POLICIES = (SUBTYPE_POLICY, STUDY_CLASS_POLICY, STUDY_MARGIN_POLICY, BALANCED_STUDY_POLICY)
MAX_CROP_SIDE = 4096
MAX_CROP_BYTES = 16 * 1024 * 1024
MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_TRACKS = 4096
MAX_SAFE_INTEGER = 2**53 - 1
INPUT_SIDE = 224
CLIP_PAD_RGB = (123, 117, 104)

# Visual subtypes are distinct from the study categories. Genuinely borderline
# types and out-of-scope views participate in the comparison and can win.
PROMPTS = (
    ('passenger_car', 'LV', 'a passenger sedan or hatchback car'),
    ('suv', 'LV', 'a sport utility vehicle, an SUV'),
    ('small_pickup', 'LV', 'a compact pickup truck with a short open bed'),
    ('van', 'MV', 'a compact passenger van or cargo van'),
    ('minibus', 'MV', 'a minibus, a short van-sized bus'),
    ('small_delivery_vehicle', 'MV', 'a small urban box-shaped delivery vehicle'),
    ('heavy_truck', 'HV', 'a large heavy rigid freight truck with a long cargo body'),
    ('tractor_trailer', 'HV', 'a semi-trailer pulled by a tractor truck'),
    ('tanker', 'HV', 'a large tanker truck carrying a cylindrical tank'),
    ('large_bus', 'HV', 'a full-size transit bus or a big coach bus'),
    ('motorcycle', 'MC', 'a motorcycle or motor scooter'),
    ('ambiguous_pickup', None, 'a large or full-size pickup truck'),
    ('occluded_vehicle', None, 'a partly visible or heavily occluded vehicle'),
    ('other_vehicle', None, 'an unusual or hard to identify road vehicle'),
    ('bicycle', None, 'a bicycle or a cyclist'),
    ('person', None, 'a pedestrian walking in the street'),
    ('background', None, 'street or building background with no clear road vehicle'),
)
SUBTYPE_CLASSES = {subtype: study_class for subtype, study_class, _ in PROMPTS}


def _verify_model_files(model_dir):
    if {path.name for path in model_dir.iterdir()} - _MODEL_FILES.keys() - _MODEL_DOCUMENTS:
        raise ValueError('TinyCLIP directory contains files outside the pinned local snapshot')
    for name, (size, sha256) in _MODEL_FILES.items():
        path = safe_file(model_dir, name)
        with path.open('rb') as handle:
            if path.stat().st_size != size or hashlib.file_digest(handle, 'sha256').hexdigest() != sha256:
                raise ValueError(f'TinyCLIP asset differs from the pinned snapshot: {name}')


class TinyClipScorer:
    """Compare three or fewer images to one frozen set of visual prompts."""

    def __init__(self, model_dir, *, threads=4):
        if type(threads) is not int or not 1 <= threads <= 16:
            raise ValueError('Use between 1 and 16 CPU threads')
        directory = _absolute_path_without_reparse(Path(model_dir))
        _verify_model_files(directory)

        import torch
        from transformers import CLIPModel, CLIPProcessor

        torch.set_num_threads(threads)
        self.torch = torch
        self.processor = CLIPProcessor.from_pretrained(str(directory), local_files_only=True,
                                                       trust_remote_code=False)
        with torch.device('cpu'):
            self.model = CLIPModel.from_pretrained(str(directory), local_files_only=True,
                                                   trust_remote_code=False, use_safetensors=True)
        self.model.to(device='cpu', dtype=torch.float32).eval()
        phrases = [f'a road camera photo of {description}' for _, _, description in PROMPTS]
        tokens = self.processor.tokenizer(phrases, padding=True, truncation=True,
                                          max_length=77, return_tensors='pt').to('cpu')
        with torch.inference_mode():
            self.text = self._normalized(self.model.get_text_features(**tokens))
            self.logit_scale = self.model.logit_scale.exp()
        _verify_model_files(directory)
        self.runtime = {'engine': 'transformers', 'device': 'CPU', 'precision': 'float32', 'threads': threads,
                        'weights_format': 'safetensors'}

    def _normalized(self, output):
        # Transformers versions expose either a Tensor or a pooler output.
        features = output if self.torch.is_tensor(output) else output.pooler_output
        return self.torch.nn.functional.normalize(features, dim=-1)

    def score(self, images):
        # Keep the full vehicle in wide crops. Standard CLIP would otherwise
        # center-crop the sides away after resizing the shorter edge.
        from PIL import Image, ImageOps

        padded = [ImageOps.pad(image, (INPUT_SIDE, INPUT_SIDE), method=Image.Resampling.BICUBIC,
                               color=CLIP_PAD_RGB) for image in images]
        try:
            pixels = self.processor.image_processor(padded, return_tensors='pt').to('cpu')
        finally:
            for image in padded:
                image.close()
        with self.torch.inference_mode():
            visual = self._normalized(self.model.get_image_features(**pixels))
            logits = self.logit_scale * (visual @ self.text.T)
            return [dict(zip(SUBTYPE_CLASSES, values, strict=True)) for values in logits.softmax(dim=-1).tolist()]


def _validate_tracks(rows):
    if type(rows) is not list or len(rows) > MAX_TRACKS:
        raise ValueError('Expected a bounded list of track-crop records')
    tracks, source_ids, crop_paths = set(), set(), set()
    for row in rows:
        if type(row) is not dict or not {'track_id', 'source_track_id', 'crops'} <= row.keys():
            raise ValueError('Every row needs track_id, source_track_id and crops')
        track_id = canonical_uuid(row['track_id'])
        source_id = integer(row['source_track_id'], minimum=1)
        if track_id in tracks or source_id in source_ids:
            raise ValueError('Track identifiers must be unique within one manifest')
        tracks.add(track_id)
        source_ids.add(source_id)
        crops = row['crops']
        if type(crops) is not list or len(crops) > VIEW_COUNT:
            raise ValueError('Provide up to three crops for each track')
        pts = set()
        for crop in crops:
            if type(crop) is not dict or not {'path', 'pts'} <= crop.keys():
                raise ValueError('Every crop needs a relative path and native PTS')
            if (type(crop['path']) is not str or type(crop['pts']) is not int
                    or abs(crop['pts']) > MAX_SAFE_INTEGER):
                raise ValueError('Crop path or native PTS is malformed')
            if 'sha256' in crop:
                sha256_hex(crop['sha256'])
            path_key = crop['path'].casefold()
            if path_key in crop_paths or crop['pts'] in pts:
                raise ValueError('Crop files and per-track native timestamps must be distinct')
            crop_paths.add(path_key)
            pts.add(crop['pts'])


class _InvalidImage(ValueError):
    pass


def _load_crop(root, relative, expected_sha256):
    from PIL import Image

    path = safe_file(root, relative)
    if path.suffix.lower() not in ('.jpg', '.jpeg', '.png'):
        raise ValueError('Expected a local JPEG or PNG crop')
    with path.open('rb') as handle:
        data = handle.read(MAX_CROP_BYTES + 1)
    if len(data) > MAX_CROP_BYTES:
        raise _InvalidImage('oversized_crop')
    actual_sha256 = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and expected_sha256 != actual_sha256:
        raise _InvalidImage('crop_integrity_mismatch')
    try:
        with Image.open(BytesIO(data), formats=['JPEG', 'PNG']) as native:
            if min(native.size) < MIN_CROP_SIDE:
                raise _InvalidImage('crop_too_small')
            if max(native.size) > MAX_CROP_SIDE or getattr(native, 'n_frames', 1) != 1:
                raise _InvalidImage('unsupported_crop')
            return native.convert('RGB'), actual_sha256
    except (OSError, Image.DecompressionBombError):
        raise _InvalidImage('undecodable_crop') from None


def _view(pts, scores):
    if (not isinstance(scores, Mapping) or scores.keys() != SUBTYPE_CLASSES.keys()
            or any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1
                   for value in scores.values())
            or not math.isclose(sum(scores.values()), 1, abs_tol=1e-5, rel_tol=0)):
        raise ValueError('TinyCLIP returned invalid relative prompt scores')
    first, second, *_ = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return {'pts': pts, 'subtype': first[0], 'score': first[1], 'margin': first[1] - second[1],
            'scores': dict(scores)}

def _study_margin(view, study_class):
    return view['score'] - max(score for subtype, score in view['scores'].items()
                               if SUBTYPE_CLASSES[subtype] != study_class)

def _balanced_study_scores(view):
    groups = {label: [] for label in (*CLASS_ORDER, 'UNKNOWN')}
    for subtype, score in view['scores'].items():
        groups[SUBTYPE_CLASSES[subtype] or 'UNKNOWN'].append(score)
    means = {label: sum(scores) / len(scores) for label, scores in groups.items()}
    total = sum(means.values())
    return {label: score / total for label, score in means.items()}


def _balanced_decision(views):
    winners = []
    for view in views:
        first, second, *_ = sorted(_balanced_study_scores(view).items(), key=lambda item: (-item[1], item[0]))
        label, score = first
        if label == 'UNKNOWN':
            return None, 'ambiguous_or_out_of_scope'
        if score < MIN_SCORE or score - second[1] < MIN_MARGIN:
            return None, 'low_score_or_margin'
        winners.append(label)
    if len(set(winners)) != 1:
        return None, 'inconsistent_study_class'
    return winners[0], 'consistent_balanced_study_scores'


def decide_views(views, *, policy=SUBTYPE_POLICY):
    """Apply one exploratory decision policy to validated per-view scores."""
    if policy not in DECISION_POLICIES:
        raise ValueError('Unsupported exploratory decision policy')
    valid = [view for view in views if view['subtype'] is not None]
    if len(valid) != VIEW_COUNT:
        return None, 'insufficient_views'
    subtypes = [view['subtype'] for view in valid]
    classes = [SUBTYPE_CLASSES[subtype] for subtype in subtypes]
    if None in classes:
        return None, 'ambiguous_or_out_of_scope'
    if policy == BALANCED_STUDY_POLICY:
        baseline = decide_views(valid)
        return baseline if baseline[0] is not None else _balanced_decision(valid)
    if policy == SUBTYPE_POLICY and len(set(subtypes)) != 1:
        return None, 'inconsistent_subtype'
    if len(set(classes)) != 1:
        return None, 'inconsistent_study_class'
    study_class = classes[0]
    if policy == STUDY_MARGIN_POLICY:
        # Synonyms and other subtypes within one study class are no longer
        # rivals. Unclear and nonmotor prompts still compete on every view.
        margins = [_study_margin(view, study_class) for view in valid]
    else:
        margins = [view['margin'] for view in valid]
    if any(view['score'] < MIN_SCORE or margin < MIN_MARGIN
           for view, margin in zip(valid, margins, strict=True)):
        return None, 'low_score_or_margin'
    reason = 'consistent_subtype' if policy == SUBTYPE_POLICY else 'consistent_study_class'
    return study_class, reason


def classify_manifest(rows, *, crops_root, scorer, policy=SUBTYPE_POLICY):
    """Score local evidence and return JSON-ready suggestions without publishing them."""
    if policy not in DECISION_POLICIES:
        raise ValueError('Unsupported exploratory decision policy')
    _validate_tracks(rows)
    root = _absolute_path_without_reparse(Path(crops_root))
    tracks = []
    for row in rows:
        crops = sorted(row['crops'], key=lambda crop: crop['pts'])
        images, positions, views = [], [], []
        pixels_seen = set()
        try:
            for index, crop in enumerate(crops):
                entry = {'pts': crop['pts'], 'subtype': None, 'score': None, 'margin': None, 'scores': None,
                         'crop_sha256': None}
                views.append(entry)
                try:
                    image, entry['crop_sha256'] = _load_crop(root, crop['path'], crop.get('sha256'))
                except FileNotFoundError:
                    entry['reason'] = 'missing_crop'
                    continue
                except _InvalidImage as error:
                    entry['reason'] = str(error)
                    continue
                pixels = (image.size, hashlib.sha256(image.tobytes()).digest())
                if pixels in pixels_seen:
                    image.close()
                    entry['reason'] = 'repeated_crop_pixels'
                    continue
                pixels_seen.add(pixels)
                images.append(image)
                positions.append(index)
            scores = scorer.score(images) if images else []
            for index, output in zip(positions, scores, strict=True):
                views[index].update(_view(crops[index]['pts'], output))
        finally:
            for image in images:
                image.close()
        suggestion, reason = decide_views(views, policy=policy)
        if policy == STUDY_MARGIN_POLICY:
            for view in views:
                study_class = SUBTYPE_CLASSES.get(view['subtype'])
                view['decision_margin'] = _study_margin(view, study_class) if study_class else None
        if policy == BALANCED_STUDY_POLICY:
            for view in views:
                view['balanced_study_scores'] = _balanced_study_scores(view) if view['scores'] is not None else None
        tracks.append({'track_id': row['track_id'], 'source_track_id': row['source_track_id'],
                       'suggested_class': suggestion, 'reason': reason, 'views': views})
    runtime = getattr(scorer, 'runtime', None)
    return {'schema_version': 1, 'exploratory': True, 'field_accepted': False,
            'model': {'id': MODEL_ID, 'revision': MODEL_REVISION, 'weights_sha256': MODEL_SHA256, 'runtime': runtime},
            'policy': {'id': policy, 'score_kind': ('uncalibrated_balanced_study_scores'
                                                   if policy == BALANCED_STUDY_POLICY else 'uncalibrated_prompt_softmax'),
                       'required_views': VIEW_COUNT, 'min_native_crop_side_px': MIN_CROP_SIDE,
                       'min_score': MIN_SCORE, 'min_margin': MIN_MARGIN,
                       'preprocessing': {'input_size': INPUT_SIDE, 'letterbox': 'bicubic',
                                         'padding_rgb': list(CLIP_PAD_RGB)},
                       'prompts': [{'subtype': subtype, 'study_class': study_class,
                                    'text': f'a road camera photo of {description}'}
                                   for subtype, study_class, description in PROMPTS]},
            'tracks': tracks}


def _manifest_provenance(manifest, data):
    provenance = {'sha256': hashlib.sha256(data).hexdigest()}
    if isinstance(manifest, dict):
        if 'run_id' in manifest:
            provenance['run_id'] = canonical_uuid(manifest['run_id'])
        for key in ('source_sha256', 'trajectory_sha256', 'track_report_manifest_sha256'):
            if key in manifest:
                provenance[key] = sha256_hex(manifest[key])
        for key in ('time_base_num', 'time_base_den'):
            if key in manifest:
                provenance[key] = integer(manifest[key], minimum=1)
    return provenance


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-dir', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--crops-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--threads', type=int, default=4)
    parser.add_argument('--policy', choices=DECISION_POLICIES, default=SUBTYPE_POLICY)
    arguments = parser.parse_args(argv)
    with arguments.manifest.open('rb') as handle:
        data = handle.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        parser.error('Crop manifest exceeds its size bound')
    manifest = json.loads(data)
    rows = manifest.get('tracks') if isinstance(manifest, dict) else manifest
    _validate_tracks(rows)
    provenance = _manifest_provenance(manifest, data)
    result = classify_manifest(rows, crops_root=arguments.crops_root,
                               scorer=TinyClipScorer(arguments.model_dir, threads=arguments.threads),
                               policy=arguments.policy)
    result['input_manifest'] = provenance
    serialized = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    with arguments.output.open('x', encoding='utf-8') as handle:
        handle.write(serialized + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
