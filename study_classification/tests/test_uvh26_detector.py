"""UVH-26 source integrity and query-aware association behavior."""

from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch
from zipfile import ZipFile

from study_classification import uvh26_detector as detector
from study_classification.uvh26_matching import match_frame, matching_policy


class UVH26SourceTests(unittest.TestCase):
    def test_checkpoint_reads_only_verified_bytes_and_supports_random_access(self):
        from hashlib import sha256
        data = b"test-weights"
        digest = sha256(data).hexdigest()
        with TemporaryDirectory() as root, patch.object(detector, "CHECKPOINT_BYTES", len(data)):
            path = Path(root) / "model"
            path.write_bytes(data)
            with detector._verified_checkpoint(path, digest) as stream:
                path.write_bytes(b"x" * len(data))
                stream.seek(5)
                self.assertEqual(stream.read(), b"weights")
                stream.seek(0)
                self.assertEqual(stream.read(), data)
            with self.assertRaises(RuntimeError):
                detector._verified_checkpoint(path, digest)
            path.write_bytes(data + b"x")
            with self.assertRaises(RuntimeError):
                detector._verified_checkpoint(path, digest)

    def test_rejects_changed_source_archive_before_constructing_detector(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            assets = root / detector.ASSET_DIRECTORY
            assets.mkdir(parents=True)
            archive = assets / detector.SOURCE_ARCHIVE
            archive.write_bytes(b'changed archive')
            with patch.object(detector, 'ASSETS', {}), patch.object(detector, 'UVH26Detector') as constructor:
                with self.assertRaisesRegex(RuntimeError, 'RT-DETRv2 source archive is missing or changed'):
                    detector.create_detector(root, 'cpu')
            constructor.assert_not_called()

    def test_imports_relative_modules_from_the_source_archive(self):
        with TemporaryDirectory() as temporary:
            archive = Path(temporary) / 'source.zip'
            package = detector.SOURCE_PACKAGE.as_posix()
            with ZipFile(archive, 'w') as output:
                for part in detector.SOURCE_PACKAGE.parents:
                    if part.name:
                        output.writestr(part.as_posix() + '/', '')
                output.writestr(package + '/', '')
                output.writestr(package + '/__init__.py', 'from . import core\n')
                output.writestr(package + '/core.py', 'YAMLConfig = "from-pinned-archive"\n')
            namespace = '_uvh26_source_fixture'
            with patch.object(detector, '_NAMESPACE', namespace):
                import sys

                try:
                    self.assertEqual(detector._upstream_config(archive), 'from-pinned-archive')
                    self.assertIn(str(archive), sys.modules[namespace + '.core'].__file__)
                finally:
                    sys.modules.pop(namespace + '.core', None)
                    sys.modules.pop(namespace, None)


class UVH26QueryTests(unittest.TestCase):
    box = (0.2, 0.2, 0.4, 0.4)

    def merge(self, queries, detections):
        policy = matching_policy()
        return detector._merge_query_detections(queries, detections, policy['min_detection_score'], policy['class_map'])

    def test_same_query_same_study_class_has_one_vote(self):
        alternatives = [('Hatchback', 0.7, self.box), ('Sedan', 0.9, self.box)]
        self.assertFalse(match_frame({1: self.box}, alternatives))
        merged = self.merge([2, 2], alternatives)
        self.assertEqual(merged, alternatives[1:])
        self.assertEqual(match_frame({1: self.box}, merged)[1].study_class, 'LV')

    def test_keeps_distinct_queries_and_abstains_for_mixed_or_unmapped_labels(self):
        baseline = [('Hatchback', 0.85, self.box), ('SUV', 0.75, self.box)]
        self.assertEqual(self.merge([2, 5], baseline), baseline)
        for label in ('Van', 'MUV'):
            detections = [*baseline, (label, 0.35, self.box)]
            with self.subTest(label=label):
                self.assertEqual(self.merge([2, 2, 2], detections), detections)
                self.assertFalse(match_frame({1: self.box}, detections))

    def test_ignores_below_threshold_hypotheses_when_grouping(self):
        detections = [('Sedan', 0.9, self.box), ('SUV', 0.8, self.box), ('MUV', 0.34, self.box)]
        self.assertEqual(self.merge([1, 1, 1], detections), [detections[0], detections[2]])

    @unittest.skipUnless(all(find_spec(package) for package in ('numpy', 'torch', 'torchvision')),
                         'requires the isolated UVH-26 runtime')
    def test_live_bgr_inputs_match_reference_rgb_including_short_batches_and_replay(self):
        import numpy as np
        import torch
        from PIL import Image
        from torchvision.transforms import Compose, Resize, ToTensor

        # Exercise the actual staging, layout and normalization on CPU. Stand in
        # for the CUDA graph by copying the fresh batch into its fixed outputs.
        size = (16, 16)
        model = detector.UVH26Detector.__new__(detector.UVH26Detector)
        model._torch = torch
        model._device = torch.device('cpu')
        model._from_rgb = Image.fromarray
        model._resize = Resize(size)
        model._transform = Compose([model._resize, ToTensor()])
        model.provenance = {'input_size': size}
        model._model = lambda batch: batch
        model._query_postprocess = lambda batch: (batch,)
        model._detections = lambda batch, keep_queries: batch.clone()
        host = torch.empty((4, *size, 3), dtype=torch.uint8)
        with (patch.object(torch, 'empty', return_value=host), patch.object(detector._LiveBGR, '_capture'),
              patch.object(torch.cuda, 'Event') as event):
            predict = model.live_bgr_predictor(4)
        event.assert_called_once_with(blocking=True)
        images = [np.arange(h*w*3, dtype=np.uint8).reshape(h, w, 3)
                  for h, w in (size, (31, 48), (1, 1), (9, 17))]

        def expected(frames):
            return torch.stack([model._transform(Image.fromarray(im[:, :, ::-1])) for im in frames])

        # Failed/unsupported capture must use the original RGB transform.
        self.assertTrue(torch.equal(predict(images), expected(images)))
        predict.outputs = [torch.empty((1, 3, *size))]
        predict.graph = Mock()
        # Make a fresh host result visible only on completion of the event.
        predict.completion.synchronize.side_effect = lambda: predict.outputs[0].copy_(predict._forward(1)[0])
        sequence = Mock()
        sequence.attach_mock(predict.graph, 'graph')
        sequence.attach_mock(predict.completion, 'completion')
        with patch.object(torch.cuda, 'current_stream') as stream:
            for frames in (images, images[:1], images[1:], images[-1:], images[:2]):
                actual = predict(frames)
                self.assertTrue(actual.is_contiguous())
                self.assertTrue(torch.equal(actual, expected(frames)))
            self.assertEqual(sequence.mock_calls, [
                call.graph.replay(), call.completion.record(stream.return_value), call.completion.synchronize(),
            ] * 2)
            stream.return_value.synchronize.assert_not_called()
        for invalid in ([], images * 2, [images[0].astype('float32')], [images[0][:, :, :2]]):
            with self.assertRaises(ValueError):
                predict(invalid)

    @unittest.skipUnless(all(find_spec(package) for package in ('numpy', 'torch', 'torchvision')),
                         'requires the isolated UVH-26 runtime')
    def test_predict_respects_query_identity_in_model_outputs(self):
        import numpy as np
        import torch

        model = detector.UVH26Detector.__new__(detector.UVH26Detector)
        model._torch = torch
        model._device = torch.device('cpu')
        model._labels = {1: 'Hatchback', 2: 'Sedan', 3: 'MUV', 4: 'Truck'}
        model._from_rgb = lambda image: image
        model._transform = torch.from_numpy
        logits = torch.tensor([[[-100., 1.6, 3., -100., -100.], [-100., 2., -100., -100., -100.],
                                [5., -100., -100., 1.5, -100.]]])
        predicted_boxes = torch.tensor([[[0.5, 0.5, 0.5, 0.5], [0.5, 0.5, 0.5, 0.5], [0.5, 0.5, 0., 0.5]]])
        model._model = Mock(return_value={'pred_boxes': predicted_boxes, 'pred_logits': logits})
        ranked_labels = torch.tensor([[0, 2, 1, 1, 3]])
        valid_box = [0.25, 0.25, 0.75, 0.75]
        invalid_box = [0.5, 0.25, 0.5, 0.75]
        ranked_boxes = torch.tensor([[invalid_box, valid_box, valid_box, valid_box, invalid_box]])
        ranked_scores = torch.tensor([[5., 3., 2., 1.6, 1.5]]).sigmoid()
        model._postprocessor = Mock(num_classes=5, num_top_queries=5, use_focal_loss=True,
                                    return_value=(ranked_labels, ranked_boxes, ranked_scores))

        images = [np.zeros((2, 3, 3), dtype=np.uint8)]
        [legacy] = model.predict(images)
        [query_aware] = model.predict_query_aware(images)
        self.assertEqual([label for label, _, _ in legacy], ['Sedan', 'Hatchback', 'Hatchback'])
        self.assertEqual(query_aware, legacy[:2])
        self.assertEqual(model._model.call_count, 2)
        [evidence] = model.predict_query_evidence(images)
        # Query 1 shares query 0's coordinates. Its evidence must remain distinct.
        self.assertEqual(evidence, list(zip([0, 1, 0], legacy, strict=True)))
        self.assertEqual(model._model.call_count, 3)
        model._postprocessor.assert_called_once()
        self.assertEqual(model.predict_query_aware([]), [])
