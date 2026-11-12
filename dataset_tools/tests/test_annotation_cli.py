"""Subprocess acceptance checks for private, synthetic P2 metadata publication."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dataset_tools.annotation_cli import _publish
from dataset_tools.lifecycle import review_handoff
from dataset_tools.tests.test_annotation import AnnotationFixture
from dataset_tools.tests import DATASET_VERSION

PROJECT = Path(__file__).resolve().parents[2]


class AnnotationCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='annotation-cli-test-only-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'dataset'
        self.fx = AnnotationFixture(self.root)
        (self.root / 'exports').mkdir(exist_ok=True)
        (self.root / 'validation').mkdir(exist_ok=True)

    def run_cli(self, name, *args):
        process = subprocess.run([sys.executable, '-I', '-S',
            str(PROJECT / 'scripts' / f'{name}.py'), '--root', str(self.root), '--json', *args],
            cwd=PROJECT, text=True, capture_output=True, timeout=30, check=False)
        self.assertTrue(process.stdout.strip(), process.stderr)
        return process.returncode, json.loads(process.stdout)

    def build(self):
        return self.run_cli('build_track_crop_index', '--write-index', '--reviewed-only')

    def approve(self):
        return self.run_cli('approve_annotation_export', '--reviewed-by', 'SYNTHETIC REVIEW ONLY',
            '--reviewed-at', '2026-11-07T12:00:00Z', '--confirm-human-review')

    def test_check_preview_review_are_read_only_and_never_training_ready(self):
        before = {p.relative_to(self.root).as_posix(): p.read_bytes()
                  for p in self.root.rglob('*') if p.is_file()}
        for command in ('check_cvat_export', 'build_track_crop_index', 'review_annotation_quality'):
            code, report = self.run_cli(command)
            self.assertEqual(code, 0, report)
            self.assertTrue(report['valid'], report)
            self.assertFalse(report['ready_for_training'])
            self.assertNotIn('rows', report)
        after = {p.relative_to(self.root).as_posix(): p.read_bytes()
                 for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(before, after)

    def test_index_publication_validates_and_never_overwrites(self):
        code, report = self.build()
        self.assertEqual(code, 0, report)
        original = (self.root / 'exports/track_crops.jsonl').read_bytes()
        self.assertEqual(len(original.splitlines()), 2)
        code, report = self.run_cli('validate_track_crop_index', '--verify-bounds', '--verify-attributes', '--verify-splits')
        self.assertEqual(code, 0, report)
        code, report = self.build()
        self.assertEqual(code, 1, report)
        self.assertEqual((self.root / 'exports/track_crops.jsonl').read_bytes(), original)

    def test_blind_review_copy_withholds_original_classes_and_never_overwrites(self):
        from xml.etree import ElementTree as ET
        original = (self.root / 'annotations/cvat_video.xml').read_bytes()
        code, report = self.run_cli('prepare_annotation_review')
        self.assertEqual(code, 0, report)
        self.assertNotIn('xml', report)
        self.assertFalse((self.root / 'exports/blind_review.xml').exists())
        code, report = self.run_cli('prepare_annotation_review', '--write-review-pack')
        self.assertEqual(code, 0, report)
        target = self.root / 'exports/blind_review.xml'
        published = target.read_bytes()
        tree = ET.fromstring(published)
        self.assertTrue(all(attr.text == 'none' for attr in tree.findall('.//track//attribute')
                            if attr.get('name') == 'study_class'))
        self.assertEqual((self.root / 'annotations/cvat_video.xml').read_bytes(), original)
        self.assertEqual(self.run_cli('prepare_annotation_review', '--write-review-pack')[0], 1)
        self.assertEqual(target.read_bytes(), published)

    def test_approval_binds_task_mapping_and_all_reviewed_inputs(self):
        self.assertEqual(self.build()[0], 0)
        code, report = self.approve()
        self.assertEqual(code, 0, report)
        self.assertFalse(report['ready_for_training'])
        bound = review_handoff(self.root, DATASET_VERSION)
        self.assertIn('annotations/task_bindings.jsonl', bound)
        self.assertIn('validation/annotation_qa.json', bound)
        self.assertIn(self.fx.asset['relative_path'], bound)
        original = (self.root / 'validation/export_validation.json').read_bytes()
        self.assertEqual(self.approve()[0], 1)
        self.assertEqual((self.root / 'validation/export_validation.json').read_bytes(), original)
        with (self.root / 'annotations/task_bindings.jsonl').open('ab') as output:
            output.write(b' ')
        with self.assertRaisesRegex(ValueError, 'input changed'):
            review_handoff(self.root, DATASET_VERSION)

    def test_approval_rejects_tampered_index_without_handoff(self):
        self.assertEqual(self.build()[0], 0)
        path = self.root / 'exports/track_crops.jsonl'
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[0]['timestamp_ms'] = 9999
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        self.assertEqual(self.approve()[0], 1)
        self.assertFalse((self.root / 'validation/export_validation.json').exists())

    def test_frozen_root_cannot_publish_index_or_review(self):
        (self.root / 'dataset_lock.json').write_text('{}')
        self.assertEqual(self.build()[0], 1)
        self.assertEqual(self.approve()[0], 1)
        self.assertFalse((self.root / 'exports/track_crops.jsonl').exists())

    def test_unsafe_output_paths_and_existing_sentinels_preserved(self):
        for relative in ('../escape.json', 'exports/CON.txt', 'exports/file.json:ads', '/tmp/escape'):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                _publish(self.root, relative, b'{}')
        target = self.root / 'exports/track_crops.jsonl'
        target.write_bytes(b'SENTINEL')
        self.assertEqual(self.build()[0], 1)
        self.assertEqual(target.read_bytes(), b'SENTINEL')

    def test_empty_real_style_draft_rejects_without_publication(self):
        (self.root / 'manifest.jsonl').write_bytes(b'')
        (self.root / 'split_manifest.jsonl').write_bytes(b'')
        for command in ('check_cvat_export', 'build_track_crop_index', 'review_annotation_quality'):
            code, report = self.run_cli(command)
            self.assertEqual(code, 1, report)
            self.assertFalse(report['ready_for_training'])
        self.assertFalse((self.root / 'exports/track_crops.jsonl').exists())

    def test_disagreement_trigger_blocks_export_approval(self):
        self.fx.set_attribute('study_class', 'none')
        self.fx.set_attribute('human_label_status', 'unresolved')
        self.fx.set_attribute('ambiguity_reason', 'taxonomy_boundary')
        self.fx.reviews[0].update(initial_study_class='LV', independent_study_class='MV',
            final_study_class=None, final_status='unresolved')
        self.fx.write()
        self.assertEqual(self.build()[0], 0)
        code, report = self.approve()
        self.assertEqual(code, 1, report)
        self.assertFalse((self.root / 'validation/export_validation.json').exists())


if __name__ == '__main__':
    unittest.main()
