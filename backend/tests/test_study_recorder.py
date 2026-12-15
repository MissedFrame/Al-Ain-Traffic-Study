"""Recorder contracts and failure seams; actual file demos are retained separately."""
from contextlib import contextmanager
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch,MagicMock
from uuid import uuid4

from traffic_api.study_recorder import (_json, _write, _read, _directory, _lock,
    _reconcile, record, recover_recording, request_stop, validate_source,read_manifest_segments,
    _inspect_copy_source, preflight)


class RecorderTests(unittest.TestCase):
    @patch('traffic_api.study_recorder.shutil.disk_usage')
    def test_storage_preflight_reuses_record_limits_and_preserves_reserve(self, usage):
        usage.return_value.free = 120_000_001
        result = preflight(self.root, bitrate_mbps=8, max_seconds=100, min_free_bytes=0)
        self.assertFalse(result['capture_started'])
        self.assertEqual(result['estimated_bytes'], 120_000_000)
        self.assertEqual(result['estimated_segment_bytes'], 120_000_000)
        self.assertEqual(result['state'], 'estimated_fit')
        result = preflight(self.root, bitrate_mbps=8, max_seconds=100, min_free_bytes=1,
                           max_bytes=120_000_000, segment_seconds=50, max_segment_bytes=60_000_000)
        self.assertEqual(result['blockers'], ['insufficient_free_space_after_reserve',
                                             'recorder_total_byte_limit', 'recorder_segment_byte_limit'])
        for rate in (0, -2, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                preflight(self.root, bitrate_mbps=rate, min_free_bytes=0)

    @patch('traffic_api.study_recorder.shutil.which', return_value='ffprobe')
    @patch('traffic_api.study_recorder.subprocess.run')
    def test_preflight_never_connects_to_rtsp_or_starts_recording(self, invoke, _which):
        with self.assertRaises(ValueError):
            preflight(self.root, sample='rtsp://127.0.0.1:8554/camera', min_free_bytes=0)
        invoke.assert_not_called()
        invoke.return_value.stdout = '{"streams":[{"duration":"1"}]}'
        result = preflight(self.root, sample='source.mp4', max_seconds=10, min_free_bytes=0, margin_percent=0)
        self.assertEqual(result['estimated_bytes'], 10 * len(b'test source'))
        self.assertEqual(invoke.call_count, 1)
        self.assertIn('-protocol_whitelist', invoke.call_args.args[0])
        self.assertEqual(list(self.root.iterdir()), [self.root/'source.mp4'])

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);(self.root/'source.mp4').write_bytes(b'test source')
        self.inspect_patch=patch('traffic_api.study_recorder._inspect_copy_source',
            return_value={'codec':'h264','format':'mp4','time_base':'1/12800','start_time':'0'})
        self.inspect_patch.start();self.addCleanup(self.inspect_patch.stop)

    def job(self):
        directory=self.root/'run';directory.mkdir()
        config={'schema_version':1,'run_id':str(uuid4()),'source':'source.mp4',
            'source_kind':'existing_local_file_test','started_at':'2026-11-11T00:00:00+00:00'}
        _write(directory/'job.json',config)
        _write(directory/'state.json',{'config_sha256':hashlib.sha256(_json(config)).hexdigest(),
            'recording_segments':[]})
        return directory,config

    def media(self,directory,name='segment-000000.mp4',left=0,right=3):
        path=directory/name;path.write_bytes(b'valid retained bytes')
        with (directory/'segments.csv').open('a') as stream:stream.write(f'{name},{left},{right}\n')
        return path

    def evidence(self,path):
        return {'duration_seconds':3.0,'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
            'size_bytes':path.stat().st_size,'pts_frame_count':72}

    def test_only_explicit_loopback_rtsp_supported_without_connecting(self):
        self.assertEqual(validate_source(self.root,'rtsp://127.0.0.1:8554/alain-camera-01')[1],
                         'operator_invoked_loopback_rtsp')
        for value in ('https://example.com/video','rtsp://example.com:8554/x',
                      'rtsp://user:pass@localhost:8554/x','rtsp://localhost:8555/x',
                      'rtsp://localhost:8554/x?password=secret'):
            with self.subTest(value=value),self.assertRaises(ValueError):validate_source(self.root,value)

    def test_source_must_remain_inside_root(self):
        for value in ('../source.mp4','/source.mp4','a\\source.mp4'):
            with self.subTest(value=value),self.assertRaises(ValueError):validate_source(self.root,value)

    def test_record_invalid_limits_create_no_run(self):
        for kwargs in ({'segment_seconds':0},{'segment_seconds':901},{'max_seconds':259201},
                       {'max_seconds':259200,'segment_seconds':1},{'min_free_bytes':True}):
            with self.subTest(kwargs=kwargs),self.assertRaises(ValueError):
                record(self.root,'source.mp4','2026-11-11T00:00:00Z','run',**kwargs)
        self.assertFalse((self.root/'run').exists())

    def test_naive_origin_rejected_before_child(self):
        with self.assertRaises(ValueError):record(self.root,'source.mp4','2026-11-11','run')

    def test_disk_preflight_never_starts_child(self):
        with patch('traffic_api.study_recorder.shutil.disk_usage') as disk,patch('traffic_api.study_recorder.subprocess.Popen') as child:
            disk.return_value.free=10
            with self.assertRaises(ValueError):record(self.root,'source.mp4','2026-11-11T00:00:00Z','run',min_free_bytes=10)
            child.assert_not_called()
        self.assertFalse((self.root/'run').exists())

    def test_missing_tools_never_creates_run_or_installs(self):
        with patch('traffic_api.study_recorder.shutil.which',return_value=None):
            with self.assertRaises(ValueError):record(self.root,'source.mp4','2026-11-11T00:00:00Z','run')
        self.assertFalse((self.root/'run').exists())

    def test_live_source_cannot_use_file_pacing(self):
        with self.assertRaises(ValueError):
            record(self.root,'rtsp://127.0.0.1:8554/x','2026-11-11T00:00:00Z','run',realtime=True)
        self.assertFalse((self.root/'run').exists())

    def test_child_start_failure_records_failed_phase_without_claiming_coverage(self):
        with patch('traffic_api.study_recorder.subprocess.Popen',side_effect=OSError('injected executable failure')):
            with self.assertRaises(OSError):record(self.root,'source.mp4','2026-11-11T00:00:00Z','run')
        state=_read(self.root/'run/state.json')
        self.assertEqual(state['state'],'interrupted_or_failed')
        self.assertEqual(state['recording_segments'],[])
        self.assertFalse(state['continuous_72h'])

    def test_live_disk_reserve_stops_owned_child_and_fails_visibly(self):
        child=MagicMock();child.stdin=io.BytesIO();child.pid=123;child.returncode=0
        child.poll.side_effect=[None,0]
        high=MagicMock();high.free=100
        low=MagicMock();low.free=0
        with patch('traffic_api.study_recorder.subprocess.Popen',return_value=child),\
             patch('traffic_api.study_recorder.ProcessJob'),\
             patch('traffic_api.study_recorder.shutil.disk_usage',side_effect=[high,low]),\
             patch('traffic_api.study_recorder.time.sleep'):
            with self.assertRaises(ValueError):record(self.root,'source.mp4','2026-11-11T00:00:00Z','run',min_free_bytes=10)
        state=_read(self.root/'run/state.json')
        self.assertEqual(state['state'],'disk_reserve_reached')
        self.assertEqual(state['recording_segments'],[])
        child.wait.assert_called()

    def test_default_child_command_copies_video_without_an_encoder_or_filter(self):
        child=MagicMock();child.stdin=io.BytesIO();child.pid=123;child.returncode=0;child.poll.return_value=0
        with patch('traffic_api.study_recorder.subprocess.Popen',return_value=child) as spawn,\
             patch('traffic_api.study_recorder.ProcessJob'):
            with self.assertRaises(ValueError):record(self.root,'source.mp4','2026-11-11T00:00:00Z','run')
        args=spawn.call_args.args[0]
        self.assertEqual(args[args.index('-c:v')+1],'copy')
        self.assertEqual(args[args.index('-avoid_negative_ts')+1],'disabled')
        self.assertEqual(args[args.index('-segment_format_options')+1],'avoid_negative_ts=disabled')
        self.assertNotIn('libx264',args);self.assertNotIn('-force_key_frames',args);self.assertNotIn('-vf',args)

    def test_source_inspector_rejects_unsupported_codec_or_container(self):
        # Call the real inspector function rather than the default setUp seam.
        for codec,container in [('h264','mp4'),('av1','mov,mp4,m4a,3gp,3g2,mj2'),
                                 ('mpeg4','mp4'),('h264','matroska,webm')]:
            completed=MagicMock();completed.stdout=json.dumps({'streams':[{'codec_name':codec}],
                'format':{'format_name':container}})
            with self.subTest(codec=codec,container=container),\
                 patch('traffic_api.study_recorder.subprocess.run',return_value=completed):
                if codec in {'h264','av1'} and 'mp4' in container.split(','):
                    self.assertEqual(_inspect_copy_source('input.mp4','existing_local_file_test')['codec'],codec)
                else:
                    with self.assertRaises(ValueError):_inspect_copy_source('input.mp4','existing_local_file_test')

    def test_finalized_bytes_crossing_limit_never_reports_success(self):
        child=MagicMock();child.stdin=io.BytesIO();child.pid=123;child.returncode=0;child.poll.return_value=0
        def spawn(*args,**kwargs):
            self.media(Path(kwargs['cwd']))
            return child
        with patch('traffic_api.study_recorder.subprocess.Popen',side_effect=spawn),\
             patch('traffic_api.study_recorder.ProcessJob'),\
             patch('traffic_api.study_recorder.probe_media',side_effect=self.evidence):
            with self.assertRaises(ValueError):record(self.root,'source.mp4','2026-11-11T00:00:00Z','run',max_bytes=2)
        self.assertEqual(_read(self.root/'run/state.json')['state'],'total_media_byte_limit')

    def test_legacy_transcoded_job_remains_recoverable_without_rewriting_config(self):
        directory,config=self.job();self.media(directory);original=(directory/'job.json').read_bytes()
        with patch('traffic_api.study_recorder.probe_media',side_effect=self.evidence):result=recover_recording(self.root,'run')
        self.assertEqual(result['recording_mode'],'legacy_libx264_transcode')
        self.assertEqual((directory/'job.json').read_bytes(),original)

    def test_existing_run_never_overwritten(self):
        directory,config=self.job()
        with self.assertRaises(FileExistsError):
            record(self.root,'source.mp4','2026-11-11T00:00:00Z','run')
        self.assertEqual(_read(directory/'job.json'),config)

    def test_stop_repeat_is_idempotent_and_does_not_need_original_source(self):
        directory,config=self.job();(self.root/'source.mp4').unlink()
        first=request_stop(self.root,'run');before=(directory/'stop.json').read_bytes()
        self.assertEqual(first['run_id'],config['run_id'])
        self.assertEqual(request_stop(self.root,'run')['state'],'stop_already_requested')
        self.assertEqual((directory/'stop.json').read_bytes(),before)

    def test_run_lock_rejects_other_owner(self):
        directory,_=self.job()
        with _lock(directory):
            with self.assertRaises(ValueError):
                with _lock(directory):pass

    def test_recovery_retains_stable_ids_and_preserves_phase_history(self):
        directory,config=self.job();self.media(directory)
        with patch('traffic_api.study_recorder.probe_media',side_effect=self.evidence):
            first=recover_recording(self.root,'run');second=recover_recording(self.root,'run')
        self.assertEqual(first['recording_segments'],second['recording_segments'])
        self.assertEqual(len(list((directory/'history').glob('*.json'))),2)
        self.assertFalse(first['continuous_72h']);self.assertFalse(first['field_accepted'])

    def test_changed_job_is_rejected(self):
        directory,config=self.job();config['started_at']='2026-11-12T00:00:00Z';_write(directory/'job.json',config)
        with self.assertRaises(ValueError):recover_recording(self.root,'run')

    def test_import_is_locked_read_of_bound_preserved_phase(self):
        directory,config=self.job();self.media(directory)
        with patch('traffic_api.study_recorder.probe_media',side_effect=self.evidence):
            state=recover_recording(self.root,'run')
        before={path.name:path.read_bytes() for path in directory.iterdir() if path.is_file()}
        imported=read_manifest_segments(self.root,'run/state.json')
        self.assertEqual(imported,state)
        self.assertEqual(before,{path.name:path.read_bytes() for path in directory.iterdir() if path.is_file()})
        with _lock(directory):
            with self.assertRaises(ValueError):read_manifest_segments(self.root,'run/state.json')

    def test_import_rejects_active_or_tampered_state(self):
        directory,config=self.job()
        with self.assertRaises(ValueError):read_manifest_segments(self.root,'run/state.json')
        with patch('traffic_api.study_recorder.probe_media',side_effect=self.evidence):
            state=recover_recording(self.root,'run')
        state['retained_seconds_sum']=259200
        _write(directory/'state.json',state)
        with self.assertRaises(ValueError):read_manifest_segments(self.root,'run/state.json')

    def test_copy_import_rejects_unresolved_nonzero_first_pts_mapping(self):
        directory,config=self.job();config['recording_mode']='codec_preserving_packet_copy'
        _write(directory/'job.json',config)
        _write(directory/'state.json',{'config_sha256':hashlib.sha256(_json(config)).hexdigest(),
            'recording_segments':[]})
        self.media(directory)
        def offset_evidence(path):return {**self.evidence(path),'first_pts_seconds':0.083}
        with patch('traffic_api.study_recorder.probe_media',side_effect=offset_evidence):
            state=recover_recording(self.root,'run')
        self.assertEqual(len(state['timeline_mapping_warnings']),1)
        with self.assertRaises(ValueError):read_manifest_segments(self.root,'run/state.json')

    def test_tampered_verified_segment_is_quarantined_not_accepted(self):
        directory,config=self.job();path=self.media(directory)
        with patch('traffic_api.study_recorder.probe_media',side_effect=self.evidence):
            recover_recording(self.root,'run');path.write_bytes(b'tampered')
            result=recover_recording(self.root,'run')
        self.assertEqual(result['recording_segments'],[])
        self.assertIn('hash changed',result['invalid_segments'][0]['reason'])
        self.assertFalse(path.exists());self.assertEqual(len(list(directory.glob('quarantine-*'))),1)

    def test_corrupt_unlisted_tail_is_not_coverage(self):
        directory,config=self.job();(directory/'segment-000000.mp4').write_bytes(b'unfinalized')
        with patch('traffic_api.study_recorder.probe_media') as probe:
            result=recover_recording(self.root,'run');probe.assert_not_called()
        self.assertEqual(result['retained_seconds_sum'],0)
        self.assertEqual(len(result['invalid_segments']),1)

    def test_missing_file_remains_visible(self):
        directory,config=self.job();path=self.media(directory);path.unlink()
        result=recover_recording(self.root,'run')
        self.assertEqual(result['recording_segments'],[])
        self.assertEqual(result['invalid_segments'][0]['reason'],'Listed retained segment missing')

    def test_gap_between_verified_segments_reported(self):
        directory,config=self.job();self.media(directory)
        self.media(directory,'segment-000001.mp4',5,8)
        with patch('traffic_api.study_recorder.probe_media',side_effect=self.evidence):result=recover_recording(self.root,'run')
        self.assertEqual(result['gaps_between_retained_segments'][0]['seconds'],2)

    def test_unsafe_csv_path_is_rejected(self):
        directory,_=self.job();(directory/'segments.csv').write_text('../outside.mp4,0,3\n')
        with self.assertRaises(ValueError):recover_recording(self.root,'run')

    def test_duplicate_nonfinite_and_oversized_metadata_rejected(self):
        path=self.root/'bad.json'
        for body in ('{"x":1,"x":2}','{"x":NaN}'):
            path.write_text(body)
            with self.assertRaises(ValueError):_read(path)
        path.write_bytes(b' '*1024)
        with patch('traffic_api.study_recorder.MAX_METADATA',100):
            with self.assertRaises(ValueError):_read(path)


if __name__=='__main__':unittest.main()
