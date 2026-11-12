"""P2 behavior tests. All sources and rights records are fabricated test bytes."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from dataset_tools.tests import (
    DatasetFixture, DATASET_VERSION, TAXONOMY_VERSION, write_jsonl, write_json,
)


class AnnotationFixture:
    """Isolated synthetic CVAT/P1 fixture; never real footage or permission."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.p1 = DatasetFixture(root)
        self.asset, self.split, _ = self.p1.add_asset(1)
        self.split['cvat_track_ids'] = ['track-1']
        self.p1.write_assets_and_splits()
        self.bindings = [{
            'cvat_task_id': self.split['cvat_task_id'],
            'cvat_xml_task_id': '1',
            'media_asset_id': self.asset['media_asset_id'],
        }]
        self.attributes = {
            'study_class': 'LV', 'human_label_status': 'reviewed',
            'visual_subtype': 'none', 'visibility': 'clear',
            'truncation': 'none', 'ambiguity_reason': 'none',
            'taxonomy_version': TAXONOMY_VERSION,
            'physical_vehicle_group_id': self.split['physical_vehicle_group_id'],
        }
        self.xml = ET.Element('annotations')
        ET.SubElement(self.xml, 'version').text = '1.1'
        task = ET.SubElement(ET.SubElement(self.xml, 'meta'), 'task')
        for key, value in {'id': '1', 'size': '60', 'mode': 'interpolation',
                           'start_frame': '0', 'stop_frame': '59'}.items():
            ET.SubElement(task, key).text = value
        original_size = ET.SubElement(task, 'original_size')
        ET.SubElement(original_size, 'width').text = '1280'
        ET.SubElement(original_size, 'height').text = '720'
        self.track = ET.SubElement(self.xml, 'track', id='1', label='car', source='manual')
        self.boxes = []
        for frame in (0, 30):
            box = ET.SubElement(self.track, 'box', frame=str(frame), outside='0',
                                occluded='0', keyframe='1', xtl='100', ytl='100',
                                xbr='500', ybr='400', z_order='0')
            for name, value in self.attributes.items():
                ET.SubElement(box, 'attribute', name=name).text = value
            self.boxes.append(box)
        self.reviews = [{
            'schema_version': 1, 'dataset_version': DATASET_VERSION,
            'taxonomy_version': TAXONOMY_VERSION,
            'review_record_id': 'synthetic-review-001',
            'cvat_task_id': self.split['cvat_task_id'], 'cvat_track_id': 'track-1',
            'annotator': 'synthetic-annotator', 'reviewer': 'synthetic-reviewer',
            'reviewed_at': '2026-11-07T12:00:00Z',
            'initial_study_class': 'LV', 'independent_study_class': 'LV',
            'final_study_class': 'LV', 'final_status': 'reviewed',
            'reason': 'SYNTHETIC TEST REVIEW ONLY; no real human review or rights.',
            'blind_review': True, 'boxes_reviewed': True,
            'full_scene_reviewed': True, 'identity_reviewed': True,
        }]
        self.write()

    def write(self) -> None:
        self.p1.write_assets_and_splits()
        (self.root / 'annotations').mkdir(exist_ok=True)
        (self.root / 'annotations/cvat_video.xml').write_bytes(
            ET.tostring(self.xml, encoding='utf-8', xml_declaration=True))
        write_jsonl(self.root / 'annotations/task_bindings.jsonl', self.bindings)
        write_jsonl(self.root / 'annotations/adjudication.jsonl', self.reviews)

    def set_attribute(self, name: str, value: str, *, box_index: int | None = None) -> None:
        boxes = self.boxes if box_index is None else [self.boxes[box_index]]
        for box in boxes:
            for attr in box.findall('attribute'):
                if attr.get('name') == name:
                    attr.text = value
                    break
            else:
                ET.SubElement(box, 'attribute', name=name).text = value

    def make_project_coverage(self) -> None:
        """Twelve synthetic source tasks: each study class in every split."""
        original_task = copy.deepcopy(self.xml.find('meta/task'))
        original_track = copy.deepcopy(self.track)
        original_review = copy.deepcopy(self.reviews[0])
        self.xml = ET.Element('annotations')
        ET.SubElement(self.xml, 'version').text = '1.1'
        tasks = ET.SubElement(ET.SubElement(ET.SubElement(self.xml, 'meta'), 'project'), 'tasks')
        self.bindings, self.reviews = [], []
        index = 0
        generic_by_class = {'LV': 'car', 'MV': 'bus', 'HV': 'truck', 'MC': 'motorcycle'}
        for split_name in ('train', 'validation', 'test'):
            for study_class in ('LV', 'MV', 'HV', 'MC'):
                index += 1
                if index == 1:
                    asset, split = self.asset, self.split
                else:
                    asset, split, _ = self.p1.add_asset(index, study_class=study_class, split=split_name)
                split['cvat_track_ids'] = ['track-1']
                task = copy.deepcopy(original_task)
                task.find('id').text = str(index)
                tasks.append(task)
                track = copy.deepcopy(original_track)
                track.set('task_id', str(index))
                track.set('label', generic_by_class[study_class])
                for box in track.findall('box'):
                    box.find("attribute[@name='study_class']").text = study_class
                    box.find("attribute[@name='physical_vehicle_group_id']").text = split['physical_vehicle_group_id']
                self.xml.append(track)
                self.bindings.append({'cvat_task_id': split['cvat_task_id'],
                                      'cvat_xml_task_id': str(index),
                                      'media_asset_id': asset['media_asset_id']})
                self.reviews.append({**original_review,
                    'review_record_id': f'synthetic-review-{index:03d}',
                    'cvat_task_id': split['cvat_task_id'],
                    'initial_study_class': study_class,
                    'independent_study_class': study_class, 'final_study_class': study_class})
        self.write()


class AnnotationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix='annotation-test-only-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'dataset'
        self.fx = AnnotationFixture(self.root)

    def inspect(self, **kwargs):
        from dataset_tools.annotation import inspect_annotations
        return inspect_annotations(self.root, **kwargs)

    def assert_invalid(self, report) -> None:
        self.assertFalse(report['valid'], report)
        self.assertTrue(report['errors'], report)

    def test_reviewed_native_tracks_produce_metadata_only_canonical_rows(self) -> None:
        before = {p.relative_to(self.root).as_posix(): p.read_bytes()
                  for p in self.root.rglob('*') if p.is_file()}
        report = self.inspect(require_reviewed=True)
        self.assertTrue(report['valid'], report)
        rows = report['rows']
        self.assertEqual(len(rows), 2, report)
        self.assertEqual([row['frame_id'] for row in rows], [0, 30])
        self.assertEqual([row['timestamp_ms'] for row in rows], [0, 1000])
        for row in rows:
            self.assertEqual(row['study_class'], 'LV')
            self.assertEqual(row['cvat_track_id'], 'track-1')
            self.assertEqual(row['physical_vehicle_group_id'], self.fx.split['physical_vehicle_group_id'])
            self.assertEqual(row['media_sha256'], self.fx.asset['sha256'])
            self.assertEqual(row['review_record_id'], 'synthetic-review-001')
            self.assertNotIn('image', row)
            self.assertNotIn('image_path', row)
        after = {p.relative_to(self.root).as_posix(): p.read_bytes()
                 for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(before, after, 'Inspection must not write dataset artifacts')

    def test_inspection_is_deterministic(self) -> None:
        first = self.inspect(require_reviewed=True)
        second = self.inspect(require_reviewed=True)
        self.assertTrue(first['valid'], first)
        self.assertEqual(first['rows'], second['rows'])
        self.assertEqual(first['artifact_hashes'], second['artifact_hashes'])

    def test_unresolved_tracks_are_preserved_with_null_class(self) -> None:
        self.fx.set_attribute('study_class', 'none')
        self.fx.set_attribute('human_label_status', 'unresolved')
        self.fx.set_attribute('ambiguity_reason', 'taxonomy_boundary')
        self.fx.reviews[0].update(initial_study_class='LV', independent_study_class='MV',
                                  final_study_class=None, final_status='unresolved')
        self.fx.write()
        report = self.inspect(require_reviewed=True)
        self.assertTrue(report['valid'], report)
        self.assertEqual(len(report['rows']), 2)
        self.assertTrue(all(row['study_class'] is None for row in report['rows']))
        self.assertTrue(all(row['human_label_status'] == 'unresolved' for row in report['rows']))

    def test_people_and_bicycles_remain_outside_study_classes(self) -> None:
        for generic in ('person', 'bicycle'):
            with self.subTest(generic=generic):
                self.fx.track.set('label', generic)
                self.fx.set_attribute('study_class', 'none')
                self.fx.set_attribute('human_label_status', 'not_applicable')
                self.fx.reviews[0].update(initial_study_class=None, independent_study_class=None,
                                          final_study_class=None, final_status='not_applicable')
                self.fx.write()
                report = self.inspect(require_reviewed=True)
                self.assertTrue(report['valid'], report)
                self.assertEqual(len(report['rows']), 2)
                self.assertTrue(all(row['study_class'] is None for row in report['rows']))

    def test_missing_review_prevents_reviewed_export(self) -> None:
        self.fx.reviews.clear()
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_self_review_and_nonblind_review_fail(self) -> None:
        original = copy.deepcopy(self.fx.reviews)
        for override in ({'reviewer': 'synthetic-annotator'}, {'blind_review': False},
                         {'boxes_reviewed': False}, {'full_scene_reviewed': False},
                         {'identity_reviewed': False}):
            with self.subTest(override=override):
                self.fx.reviews = copy.deepcopy(original)
                self.fx.reviews[0].update(override)
                self.fx.write()
                self.assert_invalid(self.inspect(require_reviewed=True))

    def test_review_label_and_taxonomy_must_match_native_export(self) -> None:
        original = copy.deepcopy(self.fx.reviews)
        for override in ({'final_study_class': 'HV'}, {'taxonomy_version': 'other-taxonomy'},
                         {'dataset_version': 'other-dataset'}, {'cvat_track_id': 'track-999'},
                         {'reviewed_at': '2026-11-07T12:00:00'},
                         {'reviewed_at': '2999-11-07T12:00:00Z'}):
            with self.subTest(override=override):
                self.fx.reviews = copy.deepcopy(original)
                self.fx.reviews[0].update(override)
                self.fx.write()
                self.assert_invalid(self.inspect(require_reviewed=True))

    def test_disagreement_requires_adjudicator_for_hard_class(self) -> None:
        self.fx.reviews[0]['independent_study_class'] = 'MV'
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))
        self.fx.reviews[0].update(final_status='adjudicated', adjudicator='synthetic-domain-reviewer',
                                  adjudicated_at='2026-11-07T13:00:00Z')
        self.fx.set_attribute('human_label_status', 'adjudicated')
        self.fx.write()
        report = self.inspect(require_reviewed=True)
        self.assertTrue(report['valid'], report)

    def test_pending_rights_and_changed_source_bytes_fail(self) -> None:
        self.fx.p1.write_permission(status='pending')
        self.assert_invalid(self.inspect(require_reviewed=True))
        self.fx.p1.write_permission()
        (self.root / self.fx.asset['relative_path']).write_bytes(b'CHANGED TEST BYTES')
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_out_of_bounds_nonfinite_and_reversed_boxes_fail(self) -> None:
        original = dict(self.fx.boxes[0].attrib)
        for override in ({'xtl': '-1'}, {'xbr': '1281'}, {'ybr': '721'}, {'xbr': '99'},
                         {'xtl': 'NaN'}, {'xbr': 'Infinity'}, {'ytl': 'oops'}):
            with self.subTest(override=override):
                self.fx.boxes[0].attrib.clear()
                self.fx.boxes[0].attrib.update(original)
                self.fx.boxes[0].attrib.update(override)
                self.fx.write()
                self.assert_invalid(self.inspect(require_reviewed=True))

    def test_duplicate_and_out_of_range_frames_fail(self) -> None:
        for frame in ('0', '-1', '60', '1.5', 'NaN'):
            with self.subTest(frame=frame):
                self.fx.boxes[1].set('frame', frame)
                self.fx.write()
                self.assert_invalid(self.inspect(require_reviewed=True))

    def test_missing_or_conflicting_track_attributes_fail(self) -> None:
        self.fx.set_attribute('study_class', 'HV', box_index=1)
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))
        self.fx.set_attribute('study_class', 'LV', box_index=1)
        self.fx.boxes[0].remove(self.fx.boxes[0].find("attribute[@name='visibility']"))
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_duplicate_attributes_fail_instead_of_last_value_wins(self) -> None:
        ET.SubElement(self.fx.boxes[0], 'attribute', name='study_class').text = 'HV'
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_task_binding_and_split_references_are_mandatory(self) -> None:
        original = copy.deepcopy(self.fx.bindings)
        for override in ({'media_asset_id': 'unknown-asset'}, {'cvat_xml_task_id': '999'},
                         {'cvat_task_id': 'unknown-task'}):
            with self.subTest(override=override):
                self.fx.bindings = copy.deepcopy(original)
                self.fx.bindings[0].update(override)
                self.fx.write()
                self.assert_invalid(self.inspect(require_reviewed=True))

    def test_xml_metadata_dimensions_must_match_hashed_source_manifest(self) -> None:
        self.fx.xml.find('meta/task/original_size/width').text = '640'
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_malformed_xml_dtd_entities_and_wrong_root_fail(self) -> None:
        for payload in (b'<annotations><track>', b'<wrong/>',
                        b'<!DOCTYPE annotations [<!ENTITY x "expanded">]><annotations>&x;</annotations>',
                        b'<!DOCTYPE annotations SYSTEM "file:///C:/sensitive.txt"><annotations/>'):
            with self.subTest(payload=payload[:50]):
                (self.root / 'annotations/cvat_video.xml').write_bytes(payload)
                self.assert_invalid(self.inspect(require_reviewed=True))

    def test_duplicate_json_review_keys_rejected(self) -> None:
        raw = json.dumps(self.fx.reviews[0]).replace('"schema_version": 1',
                                                   '"schema_version": 1,"schema_version": 1')
        (self.root / 'annotations/adjudication.jsonl').write_text(raw + '\n', encoding='utf-8')
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_crop_index_revalidation_detects_changed_geometry_and_labels(self) -> None:
        from dataset_tools.annotation import validate_track_crop_index
        report = self.inspect(require_reviewed=True)
        self.assertTrue(report['valid'], report)
        write_jsonl(self.root / 'exports/track_crops.jsonl', report['rows'])
        self.assertTrue(validate_track_crop_index(self.root)['valid'])
        changed = copy.deepcopy(report['rows'])
        changed[0]['bbox_xyxy_pixels'][0] += 1
        write_jsonl(self.root / 'exports/track_crops.jsonl', changed)
        self.assert_invalid(validate_track_crop_index(self.root))

    def test_nonkeyframes_and_outside_markers_do_not_create_training_rows(self) -> None:
        middle = copy.deepcopy(self.fx.boxes[0])
        middle.set('frame', '15')
        middle.set('keyframe', '0')
        self.fx.track.insert(1, middle)
        self.fx.boxes[1].set('outside', '1')
        self.fx.write()
        report = self.inspect(require_reviewed=True)
        self.assertTrue(report['valid'], report)
        self.assertEqual([row['frame_id'] for row in report['rows']], [0])

    def test_nonkeyframe_geometry_is_still_validated(self) -> None:
        self.fx.boxes[0].set('keyframe', '0')
        self.fx.boxes[0].set('xbr', '99999')
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_unsupported_source_segments_fail_instead_of_wrong_timestamps(self) -> None:
        task = self.fx.xml.find('meta/task')
        task.find('start_frame').text = '10'
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))
        task.find('start_frame').text = '0'
        ET.SubElement(task, 'frame_filter').text = 'step=2'
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_flipped_source_metadata_is_rejected(self) -> None:
        ET.SubElement(self.fx.xml.find('meta/task'), 'flipped').text = 'True'
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_taxonomy_and_group_attributes_must_match_split_ledger(self) -> None:
        for name, wrong, original in (
                ('taxonomy_version', 'wrong-taxonomy', TAXONOMY_VERSION),
                ('physical_vehicle_group_id', 'wrong-vehicle', self.fx.split['physical_vehicle_group_id'])):
            with self.subTest(name=name):
                self.fx.set_attribute(name, wrong)
                self.fx.write()
                self.assert_invalid(self.inspect(require_reviewed=True))
                self.fx.set_attribute(name, original)

    def test_duplicated_native_track_id_is_rejected(self) -> None:
        self.fx.xml.append(copy.deepcopy(self.fx.track))
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_person_cannot_receive_a_hard_vehicle_class(self) -> None:
        self.fx.track.set('label', 'person')
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_human_reviewed_scooter_can_preserve_generic_bicycle_error(self) -> None:
        self.fx.track.set('label', 'bicycle')
        self.fx.set_attribute('study_class', 'MC')
        self.fx.set_attribute('visual_subtype', 'scooter')
        self.fx.set_attribute('ambiguity_reason', 'generic_label_mismatch')
        self.fx.reviews[0].update(initial_study_class='MC', independent_study_class='MC',
                                  final_study_class='MC')
        self.fx.write()
        report = self.inspect(require_reviewed=True)
        self.assertTrue(report['valid'], report)
        self.assertTrue(all(row['study_class'] == 'MC' and row['observed_label'] == 'bicycle'
                            for row in report['rows']))

    def test_xml_utf16_dtd_rejected_before_entity_expansion(self) -> None:
        payload = '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE annotations [<!ENTITY x "boom">]><annotations>&x;</annotations>'
        (self.root / 'annotations/cvat_video.xml').write_bytes(payload.encode('utf-16'))
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_review_wrong_types_rejected_without_uncaught_exception(self) -> None:
        original = copy.deepcopy(self.fx.reviews)
        for override in ({'schema_version': True}, {'blind_review': 1},
                         {'initial_study_class': []}, {'review_record_id': {}},
                         {'reason': None}, {'reviewer': []}):
            with self.subTest(override=override):
                self.fx.reviews = copy.deepcopy(original)
                self.fx.reviews[0].update(override)
                self.fx.write()
                self.assert_invalid(self.inspect(require_reviewed=True))

    def test_cvat_label_template_keeps_generic_and_study_labels_separate(self) -> None:
        from dataset_tools.annotation import annotation_template
        labels = annotation_template(self.fx.p1.taxonomy())
        self.assertEqual({label['name'] for label in labels},
                         {'person', 'bicycle', 'car', 'motorcycle', 'bus', 'truck'})
        required = {'study_class', 'human_label_status', 'visual_subtype', 'visibility',
                    'truncation', 'ambiguity_reason', 'taxonomy_version',
                    'physical_vehicle_group_id'}
        for label in labels:
            attrs = {attr['name']: attr for attr in label['attributes']}
            self.assertTrue(required <= attrs.keys(), label)
            self.assertIn('none', attrs['study_class']['values'])
            self.assertIn('unresolved', attrs['human_label_status']['values'])
            self.assertEqual(attrs['taxonomy_version']['default_value'], TAXONOMY_VERSION)

    def test_unknown_generic_label_is_not_automatically_coerced(self) -> None:
        self.fx.track.set('label', 'delivery_vehicle')
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_shipped_cvat_config_matches_runtime_attribute_contract(self) -> None:
        from dataset_tools.annotation import annotation_template
        project = Path(__file__).resolve().parents[2]
        taxonomy = json.loads((project / 'config/taxonomies/alain-lvmvhv-mc-v1-draft.json').read_text())
        configured = json.loads((project / 'config/annotation/cvat_project_labels.json').read_text())
        generated = annotation_template(taxonomy)
        by_name = lambda labels: {label['name']: {attr['name']: attr for attr in label['attributes']}
                                  for label in labels}
        configured_by_name, generated_by_name = by_name(configured), by_name(generated)
        self.assertEqual(configured_by_name.keys(), generated_by_name.keys())
        for generic in configured_by_name:
            configured_attrs = configured_by_name[generic]
            generated_attrs = generated_by_name[generic]
            self.assertEqual(configured_attrs.keys(), generated_attrs.keys())
            for name in configured_attrs:
                for key in ('input_type', 'mutable', 'values', 'default_value'):
                    self.assertEqual(configured_attrs[name][key], generated_attrs[name][key],
                                     f'{generic}.{name}.{key}')
            self.assertEqual(configured_attrs['study_class']['default_value'], 'none')
            self.assertEqual(configured_attrs['human_label_status']['default_value'], 'draft')

    def test_permission_changed_after_source_validation_invalidates_snapshot(self) -> None:
        from dataset_tools import annotation
        original = annotation.validate_dataset

        def validate_then_mutate(*args, **kwargs):
            result = original(*args, **kwargs)
            self.assertTrue(result['valid'], result)
            self.fx.p1.write_permission(status='pending')
            return result

        with patch.object(annotation, 'validate_dataset', side_effect=validate_then_mutate):
            self.assert_invalid(self.inspect(require_reviewed=True))

    def test_cvat_parser_byte_depth_and_node_bounds_are_enforced(self) -> None:
        from dataset_tools import annotation
        for constant, value in (('MAX_XML_BYTES', 80), ('MAX_XML_DEPTH', 3), ('MAX_XML_NODES', 5)):
            with self.subTest(constant=constant), patch.object(annotation, constant, value):
                self.assert_invalid(self.inspect(require_reviewed=True))

    def test_native_project_all_classes_and_splits_round_trip_through_freeze(self) -> None:
        from dataset_tools.annotation import validate_track_crop_index
        from dataset_tools.annotation_cli import approve_export
        from dataset_tools.lifecycle import freeze_dataset, inspect_lock
        self.fx.make_project_coverage()
        report = self.inspect(require_reviewed=True)
        self.assertTrue(report['valid'], report)
        self.assertEqual(len(report['rows']), 24)
        self.assertEqual(len({row['media_asset_id'] for row in report['rows']}), 12)
        self.assertEqual({(row['split'], row['study_class']) for row in report['rows']},
                         {(split, cls) for split in ('train', 'validation', 'test')
                          for cls in ('LV', 'MV', 'HV', 'MC')})
        write_jsonl(self.root / 'exports/track_crops.jsonl', report['rows'])
        self.assertTrue(validate_track_crop_index(self.root)['valid'])
        (self.root / 'validation').mkdir(exist_ok=True)
        approval = approve_export(self.root, reviewed_by='SYNTHETIC TEST FIXTURE ONLY',
                                  reviewed_at='2026-11-07T14:00:00Z', confirm_human_review=True)
        self.assertTrue(approval['valid'], approval)
        self.assertFalse(approval['ready_for_training'])
        frozen = freeze_dataset(self.root)
        self.assertTrue(frozen['valid'], frozen)
        self.assertTrue(frozen['ready_for_training'], frozen)
        lock = inspect_lock(self.root)
        self.assertTrue(lock['valid'], lock)
        self.assertIn('annotations/task_bindings.jsonl', lock['hashes'])
        self.assertIn('validation/annotation_qa.json', lock['hashes'])
        original = (self.root / 'annotations/task_bindings.jsonl').read_bytes()
        (self.root / 'annotations/task_bindings.jsonl').write_bytes(original + b'\n')
        self.assertFalse(inspect_lock(self.root)['valid'])
        (self.root / 'annotations/task_bindings.jsonl').write_bytes(original)
        self.assertTrue(inspect_lock(self.root)['valid'])

    def test_project_requires_unambiguous_native_task_references(self) -> None:
        self.fx.make_project_coverage()
        first_track = self.fx.xml.find('track')
        del first_track.attrib['task_id']
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))
        first_track.set('task_id', '999')
        self.fx.write()
        self.assert_invalid(self.inspect(require_reviewed=True))

    def test_blind_review_copy_withholds_prior_study_judgments_and_metadata(self) -> None:
        from dataset_tools.annotation import build_blind_review_export
        self.fx.set_attribute('visual_subtype', 'PRIOR_SEDAN_JUDGMENT')
        ET.SubElement(self.fx.xml.find('meta/task'), 'name').text = 'PRIOR_LV_JUDGMENT'
        ET.SubElement(self.fx.xml.find('meta/task'), 'owner').text = 'PRIOR_REVIEWER'
        self.fx.write()
        before = {p.relative_to(self.root).as_posix(): p.read_bytes()
                  for p in self.root.rglob('*') if p.is_file()}
        report = build_blind_review_export(self.root)
        self.assertTrue(report['valid'], report)
        self.assertFalse(report['review_performed'])
        self.assertFalse(report['ready_for_training'])
        self.assertNotIn('rows', report)
        self.assertNotIn('qa', report)
        self.assertNotIn('PRIOR_SEDAN_JUDGMENT', report['xml'])
        self.assertNotIn('PRIOR_LV_JUDGMENT', report['xml'])
        self.assertNotIn('PRIOR_REVIEWER', report['xml'])
        xml = ET.fromstring(report['xml'])
        self.assertEqual(len(xml.findall('track')), 1)
        track = xml.find('track')
        self.assertEqual(track.get('label'), 'car')
        self.assertEqual([box.attrib for box in track.findall('box')],
                         [box.attrib for box in self.fx.boxes])
        resets = {'study_class': 'none', 'human_label_status': 'draft',
                  'visual_subtype': 'none', 'ambiguity_reason': 'none'}
        for name, expected in resets.items():
            self.assertEqual({a.text for a in track.findall(f"box/attribute[@name='{name}']")},
                             {expected})
        after = {p.relative_to(self.root).as_posix(): p.read_bytes()
                 for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(before, after)

    def test_blind_review_project_copy_preserves_task_track_and_group_links(self) -> None:
        from dataset_tools.annotation import build_blind_review_export
        self.fx.make_project_coverage()
        report = build_blind_review_export(self.root)
        self.assertTrue(report['valid'], report)
        xml = ET.fromstring(report['xml'])
        self.assertEqual(len(xml.findall('meta/project/tasks/task')), 12)
        self.assertEqual(len(xml.findall('track')), 12)
        groups = set()
        for track in xml.findall('track'):
            self.assertIn(track.get('task_id'), {str(i) for i in range(1, 13)})
            groups.update(a.text for a in track.findall("box/attribute[@name='physical_vehicle_group_id']"))
            self.assertEqual({a.text for a in track.findall("box/attribute[@name='study_class']")}, {'none'})
        self.assertEqual(groups, {split['physical_vehicle_group_id'] for split in self.fx.p1.splits})

    def test_blind_review_export_rejects_uncleared_sources_without_disclosing_rows(self) -> None:
        from dataset_tools.annotation import build_blind_review_export
        self.fx.p1.write_permission(status='pending')
        report = build_blind_review_export(self.root)
        self.assert_invalid(report)
        self.assertIsNone(report['xml'])
        self.assertNotIn('rows', report)

    def test_actual_cvat_2_82_native_project_export_preserves_interpolation_and_attributes(self) -> None:
        project = Path(__file__).resolve().parents[2]
        native = (project / 'dataset_tools/tests/fixtures/cvat_2_82_project.xml').read_bytes()
        taxonomy_raw = (project / 'config/taxonomies/alain-lvmvhv-mc-v1-draft.json').read_bytes()
        taxonomy_version = json.loads(taxonomy_raw)['version']
        self.fx.p1.write_taxonomy(raw=taxonomy_raw)
        self.fx.p1.write_metadata(taxonomy_version=taxonomy_version)
        self.fx.asset.update(width=320, height=240, fps=10.0)
        self.fx.split.update(physical_vehicle_group_id='synthetic-group-1',
                             cvat_track_ids=['track-0'], taxonomy_version=taxonomy_version)
        self.fx.reviews[0].update(cvat_track_id='track-0', taxonomy_version=taxonomy_version)
        self.fx.write()
        (self.root / 'annotations/cvat_video.xml').write_bytes(native)
        report = self.inspect(require_reviewed=True)
        self.assertTrue(report['valid'], report)
        self.assertEqual(report['counts']['boxes'], 10)
        self.assertEqual(report['counts']['non_keyframe_boxes'], 8)
        self.assertEqual([row['frame_id'] for row in report['rows']], [0, 9])
        self.assertEqual([row['timestamp_ms'] for row in report['rows']], [0, 900])
        for row in report['rows']:
            self.assertEqual(row['study_class'], 'LV')
            self.assertEqual(row['human_label_status'], 'reviewed')
            self.assertEqual(row['visual_subtype'], 'sedan')
            self.assertEqual(row['bbox_xyxy_pixels'], [60., 80., 140., 140.])
            self.assertEqual(row['physical_vehicle_group_id'], 'synthetic-group-1')
        self.assertEqual((self.root / 'annotations/cvat_video.xml').read_bytes(), native)


if __name__ == '__main__':
    unittest.main()
