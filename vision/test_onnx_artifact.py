"""Small synthetic ONNX files exercise the installer without loading YOLO."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import onnx
from onnx import helper

import export_model
from onnx_artifact import stable_bytes


def fixture(date, operation='Identity'):
    def scalar(name):
        return helper.make_tensor_value_info(name, onnx.TensorProto.FLOAT, [1])
    graph = helper.make_graph([helper.make_node(operation, ['x'], ['y'])],
                              'fixture', [scalar('x')], [scalar('y')])
    model = helper.make_model(graph)
    helper.set_model_props(model, {'names': 'vehicle', 'date': date, 'task': 'detect'})
    return model


class OnnxInstallerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.weights = self.root / 'models/weights'
        self.weights.mkdir(parents=True)
        self.target = self.weights / 'yolov8n.onnx'
        self.source = self.target.with_suffix('.pt')
        self.source.write_bytes(b'checkpoint')
        self.manifest = self.weights.parent / 'model-manifest.json'
        self.expected = stable_bytes(fixture('first'))
        checkpoint = sha256(self.source.read_bytes()).hexdigest()
        self.original = json.dumps({'sha256': checkpoint, 'onnx_export': {
            'sha256': sha256(self.expected).hexdigest(), 'source_sha256': checkpoint}})
        self.manifest.write_text(self.original)

    def test_only_timestamp_is_removed(self):
        model = onnx.load_model_from_string(self.expected)
        self.assertEqual(self.expected, stable_bytes(fixture('second')))
        self.assertEqual(model.graph, fixture('second').graph)
        self.assertEqual({m.key: m.value for m in model.metadata_props},
                         {'names': 'vehicle', 'task': 'detect'})

    def test_new_install_and_rerun(self):
        def fake_export(pt):
            self.assertNotEqual(pt, self.source)
            path = pt.with_suffix('.onnx')
            onnx.save(fixture('another day'), path)
            return path
        with patch.object(export_model, 'export', side_effect=fake_export) as export:
            export_model.prepare(self.root)
            export_model.prepare(self.root)
            export.assert_called_once()
        self.assertEqual(self.target.read_bytes(), self.expected)
        self.assertEqual(self.manifest.read_text(), self.original)

    def test_preserves_legacy_bytes_and_receipts(self):
        prior = fixture('previous export').SerializeToString()
        self.target.write_bytes(prior)
        export_model.prepare(self.root)
        self.assertEqual(self.target.read_bytes(), prior)
        receipt = json.loads((self.root/'.toolchain/local-model-manifest.json').read_text())['onnx_export']
        self.assertEqual(receipt['sha256'], sha256(prior).hexdigest())
        self.assertEqual(receipt['canonical_sha256'], sha256(self.expected).hexdigest())

    def test_changed_graph_cannot_repin_itself(self):
        prior = fixture('changed', 'Neg').SerializeToString()
        self.target.write_bytes(prior)
        with self.assertRaisesRegex(SystemExit, 'content mismatch'):
            export_model.prepare(self.root)
        self.assertEqual(self.target.read_bytes(), prior)
        self.assertEqual(self.manifest.read_text(), self.original)
        self.assertFalse((self.root/'.toolchain/local-model-manifest.json').exists())

    def test_reviewed_additional_build_is_accepted_without_repinning(self):
        manifest = json.loads(self.original)
        manifest['onnx_export'].update(sha256='0' * 64, additional_builds=[
            {'sha256': sha256(self.expected).hexdigest(), 'host': 'fixture host'}])
        published = json.dumps(manifest)
        self.manifest.write_text(published)
        self.target.write_bytes(self.expected)
        export_model.prepare(self.root)
        receipt = json.loads((self.root/'.toolchain/local-model-manifest.json').read_text())['onnx_export']
        self.assertEqual(receipt['canonical_sha256'], sha256(self.expected).hexdigest())
        self.assertEqual(self.manifest.read_text(), published)

    def test_unlisted_build_is_rejected_despite_additional_builds(self):
        manifest = json.loads(self.original)
        manifest['onnx_export'].update(sha256='0' * 64, additional_builds=[{'sha256': '1' * 64, 'host': 'fixture host'}])
        self.manifest.write_text(json.dumps(manifest))
        self.target.write_bytes(self.expected)
        with self.assertRaisesRegex(SystemExit, 'content mismatch'):
            export_model.prepare(self.root)

    def test_bad_checkpoint_never_reaches_export(self):
        self.source.write_bytes(b'changed')
        with patch.object(export_model, 'export') as export, self.assertRaisesRegex(SystemExit, 'checkpoint hash'):
            export_model.prepare(self.root)
        export.assert_not_called()
