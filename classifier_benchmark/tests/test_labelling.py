"""The labelling page stays blind, deterministic and loadable by the label contract."""
from __future__ import annotations

import copy
import csv
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from classifier_benchmark import contract, labelling
from dataset_tools.capture_classes import load_capture_taxonomy

ROOT = Path(__file__).resolve().parents[2]
LOGIC = ROOT / 'classifier_benchmark/labelling_page.js'
SCRIPT = ROOT / 'scripts/benchmark-build-labelling-page.py'
NODE = shutil.which('node')
PAYLOAD_PATTERN = re.compile(r'<script type="application/json" id="payload">(.*?)</script>', re.DOTALL)

EXPORT_DRIVER = """
const page = require(process.argv[1])
const payload = JSON.parse(require('node:fs').readFileSync(0, 'utf8'))
const order = payload.tracks.map((track) => track.track_id)
const labels = [
  ...payload.classes.map((item) => page.labelForClass({ captureClass: item.code, statuses: payload.statuses })),
  page.labelForNotApplicable({ statuses: payload.statuses }),
  ...payload.ambiguity_reasons.map((reason) => page.labelForUnresolved({ ambiguityReason: reason.code, statuses: payload.statuses })),
]
let state = page.initialState()
for (const label of labels) state = page.applyLabel({ state, order, label })
state = page.setNote({ state, trackId: order[0], note: 'behind a "big" truck, mostly' })
state = page.setNote({ state, trackId: order[1], note: 'شاحنة · two\\nlines' })
state = page.setNote({ state, trackId: order[2], note: '=SUM(1,2)' })
process.stdout.write(page.exportCsv({ state, order, columns: payload.columns }))
"""

IMPORT_DRIVER = """
const page = require(process.argv[1])
const { payload, text } = JSON.parse(require('node:fs').readFileSync(0, 'utf8'))
const order = payload.tracks.map((track) => track.track_id)
const rules = {
  classCodes: payload.classes.map((item) => item.code),
  ambiguityReasons: payload.ambiguity_reasons.map((reason) => reason.code),
  classifiedStatuses: payload.classified_statuses,
  unclassifiedStatuses: payload.unclassified_statuses,
  statuses: payload.statuses,
}
const { state } = page.importCsv({ state: page.initialState(), text, order, columns: payload.columns, rules })
process.stdout.write(page.exportCsv({ state, order, columns: payload.columns }))
"""


def example_manifest(track_count=40):
    return {
        'schema_version': 1,
        'dataset_id': 'example-clip',
        'source': {'file': 'data/media/example.mp4', 'sha256': 'a' * 64, 'license': 'CC-BY', 'attribution': 'Example author',
                   'frame_rate': 30.0, 'width': 1920, 'height': 1080},
        'tracker': {'name': 'fixture'},
        'tracks': [
            {'track_id': f't{number:06d}', 'views': [
                {'view_id': f'v{view}', 'frame_index': number * 10 + view, 'box': [100, 200, 300.25, 420],
                 'crop': f'crops/t{number:06d}/v{view}.jpg'} for view in range(1 + number % 3)]}
            for number in range(1, track_count + 1)],
    }


def write_dataset(directory, manifest):
    contract.write_manifest(directory, manifest)
    for track in manifest['tracks']:
        for view in track['views']:
            crop = directory / view['crop']
            crop.parent.mkdir(parents=True, exist_ok=True)
            crop.write_bytes(b'not decoded by the builder')


def embedded_payload(page):
    return json.loads(PAYLOAD_PATTERN.search(page).group(1))


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.manifest = example_manifest()
        self.track_ids = [track['track_id'] for track in self.manifest['tracks']]

    def test_order_is_a_permutation_that_is_not_the_manifest_order(self):
        order = labelling.shuffled_track_ids(self.manifest)
        self.assertEqual(sorted(order), sorted(self.track_ids))
        self.assertNotEqual(order, self.track_ids)
        self.assertNotEqual(order, self.track_ids[::-1])

    def test_order_depends_only_on_the_dataset_identifier_and_the_track_identifiers(self):
        order = labelling.shuffled_track_ids(self.manifest)
        reordered = copy.deepcopy(self.manifest)
        reordered['tracks'].reverse()
        self.assertEqual(labelling.shuffled_track_ids(reordered), order)
        self.assertEqual(order[:4], ['t000020', 't000027', 't000033', 't000008'])
        renamed = {**self.manifest, 'dataset_id': 'another-clip'}
        self.assertNotEqual(labelling.shuffled_track_ids(renamed), order)

    def test_removing_a_track_keeps_the_others_in_the_same_relative_order(self):
        order = labelling.shuffled_track_ids(self.manifest)
        smaller = {**self.manifest, 'tracks': self.manifest['tracks'][:-1]}
        self.assertEqual(labelling.shuffled_track_ids(smaller), [track_id for track_id in order if track_id != 't000040'])


class PayloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()

    def setUp(self):
        self.manifest = example_manifest()

    def payload(self, **overrides):
        arguments = {'manifest': self.manifest, 'taxonomy': self.taxonomy, 'labeller': 'owner', **overrides}
        return labelling.page_payload(**arguments)

    def test_tracks_follow_the_shuffled_order_and_keep_only_what_the_page_draws(self):
        self.manifest['model_predictions'] = {'t000001': 'LEAK'}
        self.manifest['tracks'][0].update(observed_label='LEAK', source_track_id=71)
        self.manifest['tracks'][0]['views'][0].update(predicted_class='LEAK', score=0.93)
        payload = self.payload()
        self.assertEqual([track['track_id'] for track in payload['tracks']], labelling.shuffled_track_ids(self.manifest))
        self.assertNotIn('LEAK', json.dumps(payload))
        for track in payload['tracks']:
            self.assertEqual(set(track), {'track_id', 'views'})
            for view in track['views']:
                self.assertEqual(set(view), {'view_id', 'crop', 'frame_index', 'width', 'height'})
        first = next(track for track in payload['tracks'] if track['track_id'] == 't000001')
        self.assertEqual(first['views'], [{'view_id': 'v0', 'crop': 'crops/t000001/v0.jpg', 'frame_index': 10, 'width': 200, 'height': 220},
                                          {'view_id': 'v1', 'crop': 'crops/t000001/v1.jpg', 'frame_index': 11, 'width': 200, 'height': 220}])

    def test_classes_statuses_reasons_and_columns_come_from_the_taxonomy_and_the_contract(self):
        payload = self.payload()
        self.assertEqual([item['code'] for item in payload['classes']], [item['code'] for item in self.taxonomy['classes']])
        self.assertEqual(len(payload['classes']), 12)
        for item, source in zip(payload['classes'], self.taxonomy['classes']):
            self.assertEqual((item['name'], item['description'], item['examples']),
                             (source['name'], source['description'], source['examples']))
        self.assertEqual([reason['code'] for reason in payload['ambiguity_reasons']], self.taxonomy['ambiguity_reasons'])
        self.assertEqual(payload['ambiguity_reasons'][1]['name'], 'Insufficient visual evidence')
        self.assertEqual(payload['columns'], list(contract.LABEL_COLUMNS))
        self.assertEqual(payload['classified_statuses'], sorted(contract.CLASSIFIED_STATUSES))
        self.assertEqual(payload['unclassified_statuses'], sorted(contract.UNCLASSIFIED_STATUSES))
        self.assertEqual(payload['statuses'], {'classified': 'reviewed', 'not_applicable': 'not_applicable', 'unresolved': 'unresolved'})
        self.assertEqual(payload['taxonomy_version'], self.taxonomy['version'])
        self.assertEqual(payload['export_name'], 'owner.csv')

    def test_a_different_taxonomy_changes_the_page_without_a_code_change(self):
        taxonomy = {'version': 'two-classes', 'human_label_statuses': self.taxonomy['human_label_statuses'], 'ambiguity_reasons': ['glare'],
                    'classes': [{'code': 'TRAM', 'name': 'Tram', 'description': 'Runs on rails.', 'examples': ['tram']},
                                {'code': 'CART', 'name': 'Cart', 'description': 'Pulled by an animal.', 'examples': []}]}
        payload = self.payload(taxonomy=taxonomy)
        self.assertEqual(payload['bindings']['class_keys'], {'1': 'TRAM', '2': 'CART'})
        self.assertEqual(payload['bindings']['reason_keys'], {'a': 'glare'})
        self.assertEqual([item['group'] for item in payload['classes']], [None, None])

    def test_every_action_has_its_own_key(self):
        bindings = self.payload()['bindings']
        self.assertEqual(bindings['class_keys'], {
            '1': 'MOTORCYCLE', '2': 'CAR', '3': 'PICKUP', '4': 'VAN', '5': 'MINIBUS', '6': 'BUS', '7': 'RIGID_TRUCK_2_AXLE',
            '8': 'RIGID_TRUCK_3_PLUS_AXLE', '9': 'RIGID_TRUCK_AXLES_NOT_VISIBLE', '0': 'ARTICULATED_TRUCK', 'x': 'OTHER', 'a': 'THREE_WHEELER'})
        fixed = [bindings[name] for name in ('not_applicable_key', 'unresolved_key', 'undo_key', 'export_key', 'all_views_key')]
        self.assertEqual(fixed, ['n', 'u', 'z', 'e', 'v'])
        self.assertEqual(len(set(fixed) | set(bindings['class_keys'])), len(fixed) + 12)
        self.assertEqual(list(bindings['reason_keys']), list('abcdefgh'))

    def test_a_class_past_the_digits_never_takes_a_fixed_key_or_a_letter_that_reads_like_a_digit(self):
        taxonomy = copy.deepcopy(self.taxonomy)
        taxonomy['classes'] += [{'code': f'EXTRA_{number}', 'name': f'Extra {number}', 'description': 'Extra.', 'examples': []}
                                for number in range(16)]
        bindings = self.payload(taxonomy=taxonomy)['bindings']
        self.assertEqual(len(bindings['class_keys']), 28)
        self.assertEqual(set(bindings['class_keys']) & set('nuzevoli'), set())

    def test_more_classes_than_keys_is_an_error(self):
        taxonomy = copy.deepcopy(self.taxonomy)
        taxonomy['classes'] += [{'code': f'EXTRA_{number}', 'name': f'Extra {number}', 'description': 'Extra.', 'examples': []}
                                for number in range(30)]
        with self.assertRaisesRegex(ValueError, 'more capture classes than keys'):
            self.payload(taxonomy=taxonomy)

    def test_classes_that_differ_only_after_the_comma_are_grouped_so_the_choice_is_explicit(self):
        grouped = {item['code']: (item['group'], item['variant']) for item in self.payload()['classes'] if item['group'] is not None}
        self.assertEqual(grouped, {
            'RIGID_TRUCK_2_AXLE': ('Rigid truck', 'two axles'),
            'RIGID_TRUCK_3_PLUS_AXLE': ('Rigid truck', 'three or more axles'),
            'RIGID_TRUCK_AXLES_NOT_VISIBLE': ('Rigid truck', 'axle count not visible')})

    def test_the_fingerprint_follows_the_tracks_and_ignores_their_listing_order(self):
        fingerprint = self.payload()['dataset_fingerprint']
        self.assertRegex(fingerprint, r'^[0-9a-f]{16}$')
        reordered = copy.deepcopy(self.manifest)
        reordered['tracks'].reverse()
        self.assertEqual(self.payload(manifest=reordered)['dataset_fingerprint'], fingerprint)
        self.manifest['tracks'][3]['views'][0]['box'][0] += 1
        self.assertNotEqual(self.payload()['dataset_fingerprint'], fingerprint)

    def test_the_labeller_must_be_usable_as_a_file_name(self):
        for labeller in ('', '../owner', 'own er', 'owner.csv/', '-owner', 'o' * 65):
            with self.assertRaisesRegex(ValueError, 'labeller'):
                self.payload(labeller=labeller)

    def test_a_taxonomy_without_the_statuses_the_page_writes_is_an_error(self):
        taxonomy = {**self.taxonomy, 'human_label_statuses': ['draft', 'reviewed']}
        with self.assertRaisesRegex(ValueError, 'status'):
            self.payload(taxonomy=taxonomy)


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name) / 'dataset'
        self.manifest = example_manifest(track_count=6)

    def build(self, **overrides):
        write_dataset(self.directory, self.manifest)
        arguments = {'dataset_directory': self.directory, 'labeller': 'owner', 'taxonomy': self.taxonomy, **overrides}
        return labelling.build_page(**arguments)

    def test_writes_one_page_beside_the_crops_and_replaces_it_on_a_rebuild(self):
        written = self.build()
        self.assertEqual(written, self.directory / 'labelling-owner.html')
        self.assertEqual(self.build(), written)
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), ['crops', 'labelling-owner.html', 'manifest.json'])
        page = written.read_text(encoding='utf-8')
        self.assertTrue(page.startswith('<!doctype html>'))
        self.assertNotIn('__LABELLING', page)
        self.assertIn('function exportCsv(', page)
        self.assertEqual(embedded_payload(page), labelling.page_payload(self.manifest, self.taxonomy, 'owner'))

    def test_the_page_is_blind_to_everything_but_the_manifest_tracks_and_the_taxonomy_classes(self):
        self.manifest['tracks'][0]['observed_label'] = 'LEAK-FROM-MANIFEST'
        self.manifest['tracks'][0]['views'][0]['predicted_class'] = 'LEAK-FROM-MANIFEST'
        write_dataset(self.directory, self.manifest)
        predictions = {'schema_version': 1, 'dataset_id': 'example-clip', 'run_id': 'LEAK-RUN', 'model': {'name': 'LEAK-MODEL'},
                       'label_space': ['LEAK-LABEL'], 'tracks': {'t000001': [{'view_id': 'v0', 'label': 'LEAK-LABEL', 'score': 0.9}]}}
        contract.write_predictions(self.directory, predictions, self.manifest)
        labels = self.directory / contract.LABELS_DIRECTORY / 'second.csv'
        labels.parent.mkdir()
        labels.write_text('track_id,capture_class,status,ambiguity_reason,note\nt000001,BUS,reviewed,,LEAK-NOTE\n', encoding='utf-8')
        page = self.build().read_text(encoding='utf-8')
        self.assertNotIn('LEAK', page)
        for hidden in ('itc-7-class', 'Heavy goods vehicles', 'generic_labels', 'open_questions', 'sha256', 'example.mp4'):
            self.assertNotIn(hidden, page)

    def test_crops_are_referenced_by_relative_path_and_nothing_is_fetched_from_a_network(self):
        page = self.build().read_text(encoding='utf-8')
        for track in embedded_payload(page)['tracks']:
            for view in track['views']:
                self.assertRegex(view['crop'], r'^crops/t\d{6}/v\d\.jpg$')
        self.assertNotIn(str(self.directory), page)
        self.assertNotIn(str(self.directory.parent), page)
        for forbidden in ('http://', 'https://', 'file://', 'data:image', '@import', '<link', '<iframe', 'fetch(', 'XMLHttpRequest',
                          'WebSocket', 'sendBeacon', 'EventSource'):
            self.assertNotIn(forbidden, page)
        self.assertIn("default-src 'none'", page)
        self.assertEqual(len(re.findall(r'<script\b', page)), 3)
        self.assertNotIn('<script src', page)

    def test_text_from_the_dataset_and_the_taxonomy_cannot_break_out_of_the_page(self):
        hostile = '</script><script>alert("x")</script><!-- & \u2028 \' "'
        self.manifest['source']['attribution'] = hostile
        taxonomy = copy.deepcopy(self.taxonomy)
        taxonomy['classes'][0].update(name='Bike <b>&amp;', description=hostile, examples=[hostile])
        self.manifest['tracks'][0]['views'][0]['crop'] = 'crops/t000001/v0 <b>&#50%.jpg'
        page = self.build(taxonomy=taxonomy).read_text(encoding='utf-8')
        self.assertNotIn('alert("x")</script>', page)
        self.assertNotIn('<b>', page)
        self.assertEqual(len(re.findall(r'</script>', page)), 3)
        payload = embedded_payload(page)
        self.assertEqual(payload['source']['attribution'], hostile)
        self.assertEqual(payload['classes'][0]['description'], hostile)
        self.assertIn('crops/t000001/v0 <b>&#50%.jpg', [view['crop'] for track in payload['tracks'] for view in track['views']])

    def test_a_missing_crop_stops_the_build_before_the_labeller_meets_a_broken_image(self):
        write_dataset(self.directory, self.manifest)
        (self.directory / 'crops/t000002/v0.jpg').unlink()
        (self.directory / 'crops/t000004/v1.jpg').unlink()
        with self.assertRaisesRegex(ValueError, r'lacks 2 of the crop files.*crops/t000002/v0\.jpg'):
            labelling.build_page(self.directory, 'owner', self.taxonomy)
        self.assertEqual(list(self.directory.glob('*.html*')), [])

    def test_the_page_logic_cannot_close_its_own_script_element(self):
        self.assertNotIn('</script', LOGIC.read_text(encoding='utf-8'))

    def test_the_command_builds_the_page(self):
        write_dataset(self.directory, self.manifest)
        completed = subprocess.run([sys.executable, str(SCRIPT), '--dataset', str(self.directory), '--labeller', 'second'],
                                   capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn('6 tracks, 12 views', completed.stdout)
        self.assertEqual(embedded_payload((self.directory / 'labelling-second.html').read_text(encoding='utf-8'))['labeller'], 'second')


@unittest.skipUnless(NODE, 'node is not installed')
class RoundTripTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'owner.csv'
        self.manifest = example_manifest(track_count=24)
        self.payload = labelling.page_payload(self.manifest, self.taxonomy, 'owner')

    def run_node(self, driver, document):
        completed = subprocess.run([NODE, '-e', driver, str(LOGIC)], input=json.dumps(document).encode('utf-8'),
                                   capture_output=True, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode('utf-8'))
        return completed.stdout

    def test_a_sheet_exported_by_the_page_loads_through_the_contract(self):
        self.path.write_bytes(self.run_node(EXPORT_DRIVER, self.payload))
        labels = contract.load_labels(self.path, self.manifest, self.taxonomy)
        order = [track['track_id'] for track in self.payload['tracks']]
        class_codes = [item['code'] for item in self.taxonomy['classes']]
        reasons = self.taxonomy['ambiguity_reasons']
        self.assertEqual(list(labels), order[:len(class_codes) + 1 + len(reasons)])
        rows = list(labels.values())
        self.assertEqual([row['capture_class'] for row in rows[:12]], class_codes)
        self.assertEqual({row['status'] for row in rows[:12]}, {'reviewed'})
        self.assertEqual((rows[12]['capture_class'], rows[12]['status'], rows[12]['ambiguity_reason']), ('', 'not_applicable', ''))
        self.assertEqual([row['ambiguity_reason'] for row in rows[13:]], reasons)
        self.assertEqual({row['status'] for row in rows[13:]}, {'unresolved'})
        self.assertEqual([row['note'] for row in rows[:4]], ['behind a "big" truck, mostly', 'شاحنة · two\nlines', '=SUM(1,2)', ''])

    def test_a_sheet_written_by_python_imports_into_the_page_and_exports_the_same_rows(self):
        order = [track['track_id'] for track in self.payload['tracks']]
        rows = [(order[5], 'BUS', 'adjudicated', '', 'agreed, "coach"'), (order[0], '', 'unresolved', 'occlusion', 'behind a truck'),
                (order[2], '', 'not_applicable', '', ''), (order[1], 'RIGID_TRUCK_AXLES_NOT_VISIBLE', 'reviewed', '', 'front view\nonly')]
        with self.path.open('w', newline='', encoding='utf-8') as stream:
            writer = csv.writer(stream)
            writer.writerow(contract.LABEL_COLUMNS)
            writer.writerows(rows)
        original = contract.load_labels(self.path, self.manifest, self.taxonomy)
        exported = self.run_node(IMPORT_DRIVER, {'payload': self.payload, 'text': self.path.read_text(encoding='utf-8')})
        self.path.write_bytes(exported)
        self.assertEqual(contract.load_labels(self.path, self.manifest, self.taxonomy), original)


if __name__ == '__main__':
    unittest.main()
