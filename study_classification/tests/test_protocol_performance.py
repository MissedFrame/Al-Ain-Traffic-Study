"""Exact JSONL compatibility for the optional already serialized output path."""
import io
import json
from pathlib import Path
import queue
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from study_classification.protocol import ProtocolWriter
from study_classification.tests.test_contracts_bundle import assessment

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'vision'))
import worker


def reference_line(payload):
    # The stdout serialization contract before the optimization.
    return json.dumps(payload, separators=(',', ':'), allow_nan=False) + '\n'


class ProtocolSerializationTests(unittest.TestCase):
    def writer(self, **options):
        lines = []
        return ProtocolWriter(lambda payload: lines.append(reference_line(payload)),
                              emit_line=lines.append, **options), lines

    def test_300_object_frames_preserve_exact_bytes_and_escaped_unicode(self):
        writer, lines = self.writer()
        for image_bytes in (0, 4096, 256*1024, 1400000):
            payload = {'type': 'frame', 'frame_id': 7, 'label': '\u8eca\U0001f697\n"\\',
                       'objects': [{'id': index, 'confidence': .875, 'bbox': [0, 1, 2, 3]}
                                   for index in range(300)],
                       'image_jpeg_base64': 'A' * image_bytes}
            writer.write(payload)
            self.assertEqual(lines[-1].encode('utf-8'), reference_line(payload).encode('utf-8'))
            self.assertTrue(lines[-1].isascii())
            self.assertEqual(json.loads(lines[-1]), payload)

    def test_frame_and_metadata_caps_include_exact_newline_byte(self):
        for kind, maximum in (('frame', 2*1024*1024), ('ready', 32*1024)):
            with self.subTest(kind=kind):
                writer, lines = self.writer()
                payload = {'type': kind, 'padding': ''}
                payload['padding'] = 'a' * (maximum-len(reference_line(payload)))
                writer.write(payload)
                self.assertEqual(len(lines[0].encode('utf-8')), maximum)
                with self.assertRaisesRegex(ValueError, 'cap'):
                    writer.write({**payload, 'padding': payload['padding']+'a'})
                self.assertEqual(len(lines), 1)

    def test_unicode_escape_length_obeys_metadata_cap(self):
        writer, lines = self.writer()
        payload = {'type': 'ready', 'padding': '\u8eca' * 5500}
        self.assertGreater(len(reference_line(payload)), 32*1024)
        with self.assertRaisesRegex(ValueError, 'cap'):
            writer.write(payload)
        self.assertEqual(lines, [])

    def test_frame_fast_sink_serializes_once(self):
        writer, lines = self.writer()
        payload = {'type': 'frame', 'image_jpeg_base64': 'AAAA'}
        original = json.dumps
        with patch('study_classification.protocol.json.dumps', wraps=original) as dumps:
            writer.write(payload)
        self.assertEqual(dumps.call_count, 1)
        self.assertEqual(lines, [reference_line(payload)])

    def test_default_callback_receives_original_frame_dictionary(self):
        received = []
        writer = ProtocolWriter(received.append)
        frame = {'type': 'frame', 'frame_id': 8}
        writer.write(frame)
        self.assertEqual(received, [frame])
        self.assertIs(received[0], frame)

    def test_fast_frames_preserve_metadata_retry_order_and_flush_counts(self):
        writer, lines = self.writer(max_pending=1)
        first, second, third = (assessment(revision=revision) for revision in (1, 2, 3))
        for item in (first, second, third):
            self.assertTrue(writer.submit_metadata(item))
        frames = [{'type': 'frame', 'frame_id': index} for index in (1, 2)]
        for frame in frames:
            writer.write(frame)
        writer.submit_metadata(assessment(revision=4))
        self.assertTrue(writer.flush())
        expected = [frames[0], first, frames[1], third, assessment(revision=4)]
        self.assertEqual(lines, [reference_line(item) for item in expected])
        metrics = writer.snapshot()
        self.assertEqual(metrics['sent'], 3)
        self.assertEqual(metrics['coalesced'], 1)
        self.assertEqual(metrics['pending_bytes'], 0)
        self.assertEqual(metrics['retry_bytes'], 0)
        self.assertEqual(metrics['dropped'], 0)

    def test_invalid_numbers_and_metadata_never_reach_sink(self):
        writer, lines = self.writer()
        for payload in ({'type': 'frame', 'value': float('nan')},
                        {'type': 'frame', 'value': float('inf')},
                        {'type': 'assessment', 'image': 'synthetic'},
                        {'type': 'status', 'image': 'synthetic'},
                        {'type': 'unknown'}):
            with self.assertRaises(ValueError):
                writer.write(payload)
        self.assertEqual(lines, [])

    def test_worker_serialized_sink_uses_original_stdout_and_flushes_once(self):
        sink = io.StringIO()
        payload = {'type': 'frame', 'label': '\u8eca', 'image_jpeg_base64': 'AAAA'}
        with patch.object(worker, '_JSON_STDOUT', sink), patch.object(sink, 'flush', wraps=sink.flush) as flush:
            writer = ProtocolWriter(worker._write_json_line, emit_line=worker._write_serialized_line)
            writer.write(payload)
            flush.assert_called_once_with()
        self.assertEqual(sink.getvalue().encode('utf-8'), reference_line(payload).encode('utf-8'))

    def test_worker_dictionary_sink_retains_exact_serialization(self):
        sink = io.StringIO()
        payload = {'type': 'ready', 'label': '\u8eca'}
        with patch.object(worker, '_JSON_STDOUT', sink):
            worker._write_json_line(payload)
        self.assertEqual(sink.getvalue(), reference_line(payload))

    def test_disabled_worker_selects_fast_stdout_and_preserves_callback_output(self):
        frames = []
        factory_options = []
        wire = io.StringIO()
        for callback in (frames.append, None):
            inbox = queue.Queue()
            inbox.put(SimpleNamespace(decoded_monotonic=None))
            reader = SimpleNamespace(frames=inbox, errors=queue.Queue(), start=lambda: None,
                                     close=lambda: None, metrics=lambda: {})
            def factory(**options):
                factory_options.append(options)
                return SimpleNamespace(close=lambda: None)
            with patch.object(worker, 'LatestFrameReader', return_value=reader), \
                 patch.object(worker, 'materialize_frame', side_effect=lambda item: item), \
                 patch.object(worker, 'analyze_frame', side_effect=lambda *args: SimpleNamespace(metadata={'stages_ms': {}})), \
                 patch.object(worker, 'encode_analyzed_frame', side_effect=lambda item: {'type': 'frame', 'frame_id': 1, 'image_jpeg_base64': 'AAAA'}), \
                 patch.object(worker, '_JSON_STDOUT', wire), \
                 patch('study_classification.protocol.ProtocolWriter', wraps=ProtocolWriter) as constructor:
                self.assertEqual(worker.run_worker(__file__, offline=True,
                    offline_origin='2026-01-01T00:00:00+00:00', weights=Path('unused.onnx'),
                    session_id='synthetic-session', detector=object(), trackers={}, max_frames=1, max_fps=30,
                    study_factory=factory, emit=callback), 0)
                expected_sink = worker._write_serialized_line if callback is None else None
                self.assertIs(constructor.call_args.kwargs['emit_line'], expected_sink)
        self.assertEqual(wire.getvalue(), ''.join(reference_line(item) for item in frames))
        self.assertEqual([item['type'] for item in frames], ['ready', 'frame'])
        self.assertTrue(all(options['enabled'] is False for options in factory_options))

    def test_sink_failure_is_propagated_before_draining_metadata(self):
        def fail(line):
            raise OSError('synthetic sink failure')
        writer = ProtocolWriter(lambda payload: None, emit_line=fail)
        writer.submit_metadata(assessment())
        with self.assertRaisesRegex(OSError, 'synthetic sink failure'):
            writer.write({'type': 'frame'})
        self.assertEqual(writer.snapshot()['pending'], 1)
        self.assertEqual(writer.snapshot()['sent'], 0)


if __name__ == '__main__':
    unittest.main()
