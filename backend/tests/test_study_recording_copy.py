"""Finite retention rejects implicit lossy conversion and verifies remux output."""
from pathlib import Path
from types import SimpleNamespace
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from traffic_api.study_recording import record_local_file


class RecordingCopyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        (self.root/'source.mp4').write_bytes(b'source fixture')
        self.study_id=str(uuid4())

    def call(self,source='source.mp4'):
        return record_local_file(self.root,source,'2026-11-10T04:00:00Z',1,study_id=self.study_id)

    def test_h264_mp4_uses_video_packet_copy_not_encoder_or_fps_conversion(self):
        calls=[]
        def run(command,**kwargs):
            calls.append(command)
            if 'ffprobe' in Path(command[0]).stem:
                return SimpleNamespace(stdout=json.dumps({'streams':[{'codec_name':'h264'}],
                    'format':{'format_name':'mov,mp4,m4a,3gp,3g2,mj2'}}))
            Path(command[-1]).write_bytes(b'copied codec packets')
            return SimpleNamespace(returncode=0)
        evidence={'sha256':'a'*64,'duration_seconds':1.12}
        with patch('traffic_api.study_recording.subprocess.run',side_effect=run),\
             patch('traffic_api.study_recording.probe_media',return_value=evidence) as probe:
            segment=self.call()
        self.assertEqual(segment['duration_seconds'],1.12)  # actual extent, not requested 1.0
        self.assertEqual(segment['sha256'],'a'*64)
        command=calls[1]
        self.assertEqual(command[command.index('-c:v')+1],'copy')
        self.assertNotIn('libx264',command);self.assertNotIn('-r',command)
        self.assertNotIn('-fps_mode',command)
        self.assertEqual(probe.call_count,1)
        self.assertTrue((self.root/segment['path']).is_file())

    def test_other_codec_fails_without_implicit_transcode_or_output(self):
        value=SimpleNamespace(stdout=json.dumps({'streams':[{'codec_name':'hevc'}],
            'format':{'format_name':'mov,mp4,m4a'}}))
        with patch('traffic_api.study_recording.subprocess.run',return_value=value) as run:
            with self.assertRaisesRegex(ValueError,'implicit transcoding is disabled'):self.call()
        self.assertEqual(run.call_count,1)
        self.assertFalse(list(self.root.rglob('*.partial.mp4')))

    def test_non_mp4_fails_before_any_media_process(self):
        (self.root/'source.mkv').write_bytes(b'fixture')
        with patch('traffic_api.study_recording.subprocess.run') as run:
            with self.assertRaisesRegex(ValueError,'H264 or AV1 video in MP4'):self.call('source.mkv')
            run.assert_not_called()

    def test_probe_failure_preserves_source_and_no_partial_file(self):
        with patch('traffic_api.study_recording.subprocess.run',side_effect=subprocess.TimeoutExpired('ffprobe',15)):
            with self.assertRaisesRegex(ValueError,'inspection failed'):self.call()
        self.assertEqual((self.root/'source.mp4').read_bytes(),b'source fixture')
        self.assertFalse(list(self.root.rglob('*.partial.mp4')))

    def test_copy_or_output_verification_failure_cleans_incomplete_output(self):
        def run(command,**kwargs):
            if 'ffprobe' in Path(command[0]).stem:
                return SimpleNamespace(stdout=json.dumps({'streams':[{'codec_name':'h264'}],
                    'format':{'format_name':'mp4'}}))
            Path(command[-1]).write_bytes(b'incomplete output')
            return SimpleNamespace(returncode=0)
        with patch('traffic_api.study_recording.subprocess.run',side_effect=run),\
             patch('traffic_api.study_recording.probe_media',side_effect=ValueError('decode failed')):
            with self.assertRaisesRegex(ValueError,'decode failed'):self.call()
        self.assertFalse(list(self.root.rglob('*.partial.mp4')))
        self.assertEqual(len(list(self.root.rglob('*.mp4'))),1)


if __name__=='__main__':unittest.main()
