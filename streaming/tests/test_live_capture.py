"""Capture tests run without SSH, RF hardware, or transmitting."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from coherent_rx.live_capture import CaptureConfig, LiveCapture, RollingSamples, remote_command
from coherent_rx.protocol import END, LOCAL_SYNC_VALID, Frame, StreamError, encode_manifest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('capture_existing_test', ROOT / 'board/capture_existing.py')
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


def manifest(node=1, **kw):
    return dict(schema_version=1, node_id=node, epoch_id=3, config_id=4,
                sample_rate_num=5_000_000, sample_rate_den=1, channel_mask=2,
                samples_per_frame=4096, sample_format='ci16_le', epoch_mode='independent',
                distributed_coherence='requires_pilot_calibration', **kw)


def frame(m, sequence, end=False):
    n = 0 if end else 4096
    f = Frame(node_id=m['node_id'], flags=END if end else LOCAL_SYNC_VALID,
              epoch_id=m['epoch_id'], sequence=sequence, first_sample=sequence*4096,
              sample_count=n, channel_mask=2, sample_rate_num=5_000_000,
              sample_rate_den=1, payload_bytes=n*4, config_id=4)
    iq = np.column_stack((np.arange(n,dtype=np.int16), -np.arange(n,dtype=np.int16)))
    return f.pack()+iq.astype('<i2').tobytes()


class RetentionTests(unittest.TestCase):
    def test_eviction_is_explicit_and_no_gap_is_repaired(self):
        b = RollingSamples(6)
        b.begin(manifest())
        b.append(0,np.arange(4))
        b.append(4,np.arange(4,8))
        np.testing.assert_array_equal(b.window(2,6).samples,np.arange(2,8))
        self.assertEqual(b.snapshot()['evicted_samples'],2)
        self.assertEqual(b.snapshot()['first_sample'],2)
        with self.assertRaises(StreamError): b.window(1,4)
        with self.assertRaises(StreamError): b.append(9,np.arange(3))
        self.assertEqual(b.snapshot()['next_sample'],8)

    def test_fault_invalidates_retained_windows(self):
        b = RollingSamples(20);b.begin(manifest());b.append(0,np.ones(10))
        b.error='clock lost'
        with self.assertRaisesRegex(StreamError,'clock lost'):b.latest(4)

    def test_epoch_cannot_change_and_copies_are_owned(self):
        b = RollingSamples(20);m=manifest();b.begin(m);m['epoch_id']=99
        b.append(0,np.arange(10));w=b.latest(4);w.samples[:]=99
        self.assertEqual(w.manifest['epoch_id'],3)
        self.assertEqual(b.latest(4).samples[0],6)
        with self.assertRaises(StreamError):b.begin(manifest())

    def test_fractional_alignment_does_not_fit_away_phase(self):
        cap=LiveCapture();cap.buffers={s:RollingSamples(40000) for s in ('left','right')}
        n=np.arange(20000);delay=23.25;omega=.07;phase=.6
        for side,node,values in [('left',1,np.exp(1j*omega*n)),('right',2,np.exp(1j*(omega*(n-delay)+phase)))]:
            cap.buffers[side].begin(manifest(node));cap.buffers[side].append(0,values)
        w=cap.aligned_window(delay,8192)
        self.assertAlmostEqual(np.angle(np.vdot(w['left'],w['right'])),phase,places=5)
        self.assertAlmostEqual(w['right_start']-w['left_start'],delay)
        frozen=cap.aligned_window(delay,4096,reference_start=1000)
        self.assertEqual(frozen['left_start'],1000)
        self.assertAlmostEqual(np.angle(np.vdot(frozen['left'],frozen['right'])),phase,places=5)


class SocketTests(unittest.TestCase):
    def receive(self, payload, recording=None):
        cfg=CaptureConfig(left_host='127.0.0.1',right_host='127.0.0.1',retention_samples=8192,
                          stream_timeout=.5,recording_directory=recording)
        cap=LiveCapture(cfg);cap.session_id='a'*32;cap.state='starting'
        cap.buffers={s:RollingSamples(cfg.retention_samples) for s in ('left','right')}
        listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(1);listener.settimeout(.5)
        cap._listeners={'left':listener}
        t=threading.Thread(target=cap._receive,args=('left',));t.start()
        with socket.create_connection(listener.getsockname()) as client:
            for pos in range(0,len(payload),137):
                try:client.sendall(payload[pos:pos+137])
                except (BrokenPipeError,ConnectionResetError):break
        t.join(3);self.assertFalse(t.is_alive())
        return cap

    def test_fragmented_data_validated_and_clean_end_recorded(self):
        m=manifest();data=encode_manifest(m)+b''.join(frame(m,k) for k in range(4))+frame(m,4,True)
        with tempfile.TemporaryDirectory() as directory:
            cap=self.receive(data,directory)
            self.assertEqual(cap.buffers['left'].frames,4)
            self.assertEqual(cap.buffers['left'].snapshot()['evicted_samples'],8192)
            self.assertEqual((Path(directory)/('left-'+'a'*32+'.crx')).read_bytes(),data)
            summary=json.loads((Path(directory)/('left-'+'a'*32+'.crx.summary.json')).read_text())
            self.assertTrue(summary['complete'])

    def test_gap_invalidates_both_nodes(self):
        m=manifest();cap=self.receive(encode_manifest(m)+frame(m,0)+frame(m,2))
        self.assertEqual(cap.state,'error')
        for b in cap.buffers.values():self.assertIn('discontinuity',b.error)

    def test_truncation_never_publishes_complete_capture(self):
        m=manifest()
        with tempfile.TemporaryDirectory() as directory:
            cap=self.receive(encode_manifest(m)+frame(m,0)[:-10],directory)
            self.assertIn('truncated',cap.error)
            self.assertFalse(list(Path(directory).glob('*.crx')))
            summary=json.loads(next(Path(directory).glob('*.summary.json')).read_text())
            self.assertFalse(summary['complete'])


class ControlTests(unittest.TestCase):
    def test_wrapper_preserves_supervisor_manifest_argument(self):
        argv=['capture_existing.py','--manifest','left-aoa.json','--frequency-hz','914800000']
        with mock.patch.object(sys,'argv',argv), mock.patch.object(board.c,'main') as main, \
             mock.patch.object(board.signal,'signal'), mock.patch.object(board.c,'prepare'):
            board.main()
            self.assertEqual(sys.argv,['capture_existing.py','--manifest','left-aoa.json'])
            main.assert_called_once()

    def test_manifest_selection_uses_live_identity_not_latest_file(self):
        with tempfile.TemporaryDirectory() as directory:
            p=Path(directory)
            actual=dict(node_id=1,config_id=8,epoch_id=9,channel_mask=3,hardware={})
            (p/'actual.json').write_text(json.dumps(actual))
            (p/'z-newer.json').write_text(json.dumps(dict(actual,epoch_id=100)))
            path,m=board.select_prior(p,1,8,9)
            self.assertEqual(path.name,'actual.json')
            with self.assertRaises(RuntimeError):board.select_prior(p,1,8,10)

    @contextmanager
    def existing_board(self, frequency=915e6):
        zone, nco = board.tuning_plan(frequency)

        class ADC:
            DecimationFactor = 40
            reject_nco_write = False
            reject_zone_write = False

            def __init__(self):
                self._settings = {'Freq': nco}
                self._zone = zone
                self.events = []

            @property
            def MixerSettings(self): return dict(self._settings)

            @MixerSettings.setter
            def MixerSettings(self, value):
                self.events.append(('mixer', value['Freq'], self._zone))
                if not self.reject_nco_write:
                    self._settings = dict(value)

            @property
            def NyquistZone(self): return self._zone

            @NyquistZone.setter
            def NyquistZone(self, value):
                self.events.append(('zone', value))
                if not self.reject_zone_write:
                    self._zone = value

            def ResetNCOPhase(self): self.events.append('phase')
            def UpdateEvent(self, event): self.events.append(event)

        blocks = [ADC(), ADC()]
        rfdc = SimpleNamespace(adc_tiles=[
            SimpleNamespace(blocks=[blocks[0]], PLLConfig={'SampleRate': 4.0}), None,
            SimpleNamespace(blocks=[blocks[1]], PLLConfig={'SampleRate': 4.0}, PLLLockStatus=2)])
        clock = SimpleNamespace(read=lambda address:1)
        overlay = SimpleNamespace(usp_rf_data_converter_1=rfdc,
                                  clocktreeMTS=SimpleNamespace(MTSclkwiz=clock))
        registers={0:0x43525831,4:1,0x0c:8,0x10:1,0x14:8,0x18:9,0x1c:0}
        csr=SimpleNamespace(read=lambda at:registers[at])
        pynq=SimpleNamespace(MMIO=mock.Mock(return_value=csr),Overlay=mock.Mock(return_value=overlay))
        xrfdc=SimpleNamespace(EVNT_SRC_TILE=2,MIXER_MODE_R2C=3,MIXER_TYPE_FINE=1,EVENT_MIXER=1)
        xc=SimpleNamespace(lmk_devices=[{'spi_device':'unused'}])
        monitor=mock.Mock();monitor.check.return_value={'locked':True}
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);bit=root/'image.bit';bit.write_bytes(b'bit');bit.with_suffix('.hwh').write_bytes(b'hwh')
            m=dict(node_id=1,config_id=8,epoch_id=9,channel_mask=3,
                hardware=dict(bitstream_sha256='known',hwh_sha256='known',
                    adc_sample_rate_hz=4_000_000_000,rfdc_decimation=40,pl_decimation=20,
                    config=dict(rf_center_hz=frequency,nco_frequency_mhz=nco,nyquist_zone=zone)))
            (root/'prior.json').write_text(json.dumps(m))
            args=SimpleNamespace(manifest=str(root/'next.json'),bitstream=str(bit))
            with mock.patch.dict(sys.modules,{'pynq':pynq,'xrfdc':xrfdc,'xrfclk':SimpleNamespace(xrfclk=xc)}), \
                 mock.patch.object(board.c,'sha256',return_value='known'), \
                 mock.patch.object(board.c,'read_profile',return_value=[0x15f00,0x16e00]), \
                 mock.patch.object(board.c,'LMKMonitor',return_value=monitor), \
                 mock.patch.object(board.c,'program_csr') as program:
                yield SimpleNamespace(args=args,root=root,bit=bit,blocks=blocks,rfdc=rfdc,
                    pynq=pynq,monitor=monitor,program=program,registers=registers,manifest=m)

    def test_existing_overlay_retune_does_not_rerun_mts(self):
        with self.existing_board() as env:
            result=board.prepare_existing(env.args,914800000)
            env.pynq.Overlay.assert_called_once_with(str(env.bit.resolve()),download=False)
            self.assertEqual([b.MixerSettings['Freq'] for b in env.blocks],[-914.8,-914.8])
            self.assertEqual([b.events for b in env.blocks],
                [[('mixer',-914.8,1),'phase',1],[('mixer',-914.8,1),'phase',1]])
            self.assertFalse(result[3]['capture_reuse']['mts_rerun'])
            self.assertTrue(result[3]['capture_reuse']['nco_retuned'])
            self.assertNotEqual(result[3]['epoch_id'],9)
            env.program.assert_called_once()

    def test_second_zone_retune_preserves_provenance_and_can_be_reused(self):
        with self.existing_board() as env:
            result=board.prepare_existing(env.args,2_400_000_000)
            m=result[3];config=m['hardware']['config'];reuse=m['capture_reuse']
            self.assertEqual(config,dict(rf_center_hz=2.4e9,nco_frequency_mhz=1600.0,nyquist_zone=2))
            self.assertEqual(m['config_id'],board.c.config_fingerprint(m['hardware'])[0])
            self.assertEqual(json.loads(Path(env.args.manifest).read_text()),m)
            self.assertEqual((reuse['prior_config_id'],reuse['prior_epoch_id']),(8,9))
            self.assertEqual(reuse['prior_tuning']['adc_sample_rates_hz'],[4e9,4e9])
            self.assertTrue(reuse['nyquist_zone_changed'])
            self.assertTrue(reuse['calibration_required'])
            for field in ('mts_rerun','clock_reprogrammed','overlay_downloaded'):
                self.assertFalse(reuse[field])
            expected=[('zone',2),('mixer',1600.0,2),'phase',1]
            self.assertEqual([b.events for b in env.blocks],[expected,expected])
            env.registers.update({0x14:m['config_id'],0x18:m['epoch_id'] & 0xffffffff,
                                  0x1c:m['epoch_id'] >> 32})
            again=board.prepare_existing(env.args,None)[3]
            self.assertFalse(again['capture_reuse']['nco_retuned'])
            self.assertFalse(again['capture_reuse']['nyquist_zone_changed'])
            self.assertNotEqual(again['epoch_id'],m['epoch_id'])
            self.assertEqual([b.events for b in env.blocks],[expected,expected])

    def test_second_zone_can_retune_back_to_first_zone(self):
        with self.existing_board(2.4e9) as env:
            m=board.prepare_existing(env.args,915e6)[3]
            self.assertEqual(m['hardware']['config']['nyquist_zone'],1)
            self.assertEqual([b.MixerSettings['Freq'] for b in env.blocks],[-915.0,-915.0])
            self.assertTrue(m['capture_reuse']['nyquist_zone_changed'])

    def test_preflight_reports_second_zone_without_tuning(self):
        with self.existing_board(2.4e9) as env:
            result=board.preflight(env.bit,env.root)
            self.assertEqual(result['frequency_hz'],2.4e9)
            self.assertEqual(result['nyquist_zone'],2)
            self.assertEqual(result['nco_mhz'],[1600.0,1600.0])
            self.assertEqual(result['adc_sample_rates_hz'],[4e9,4e9])
            self.assertEqual([b.events for b in env.blocks],[[],[]])
            env.program.assert_not_called()
            env.monitor.close.assert_called_once()

    def test_bad_live_readback_rejects_reuse_before_tuning(self):
        for fault in ('sample_rate','zone','nco','nan_nco','decimation'):
            with self.subTest(fault=fault), self.existing_board() as env:
                if fault=='sample_rate': env.rfdc.adc_tiles[0].PLLConfig['SampleRate']=5.0
                if fault=='zone': env.blocks[0]._zone=2
                if fault=='nco': env.blocks[0]._settings['Freq']=915.0
                if fault=='nan_nco': env.blocks[0]._settings['Freq']=float('nan')
                if fault=='decimation': env.blocks[0].DecimationFactor=20
                with self.assertRaises(RuntimeError):board.prepare_existing(env.args,2.4e9)
                self.assertEqual([b.events for b in env.blocks],[[],[]])
                env.program.assert_not_called()
                env.monitor.close.assert_called_once()
                self.assertFalse(Path(env.args.manifest).exists())

    def test_inconsistent_manifest_tuning_or_rate_is_rejected(self):
        for field,value in [('nco_frequency_mhz',915.0),('nyquist_zone',2),('adc_sample_rate_hz',5e9)]:
            with self.subTest(field=field), self.existing_board() as env:
                hardware=env.manifest['hardware']
                (hardware if field=='adc_sample_rate_hz' else hardware['config'])[field]=value
                (env.root/'prior.json').write_text(json.dumps(env.manifest))
                with self.assertRaises(RuntimeError):board.prepare_existing(env.args,2.4e9)
                self.assertEqual([b.events for b in env.blocks],[[],[]])
                env.program.assert_not_called()

    def test_failed_tune_readback_does_not_publish_manifest_or_arm_csr(self):
        for fault in ('nco','zone'):
            with self.subTest(fault=fault), self.existing_board() as env:
                setattr(env.blocks[0],'reject_'+fault+'_write',True)
                with self.assertRaisesRegex(RuntimeError,'readback failed'):
                    board.prepare_existing(env.args,2.4e9)
                env.program.assert_not_called()
                env.monitor.close.assert_called_once()
                self.assertFalse(Path(env.args.manifest).exists())

    def test_preflight_checks_hwh_provenance(self):
        with self.existing_board() as env:
            env.manifest['hardware']['hwh_sha256']='different'
            (env.root/'prior.json').write_text(json.dumps(env.manifest))
            with self.assertRaisesRegex(RuntimeError,'provenance mismatch'):
                board.preflight(env.bit,env.root)
            env.pynq.Overlay.assert_not_called()

    def test_real_adc_mixing_preserves_rf_phase_and_offset_sign_in_both_zones(self):
        # Model the sampled real RF waveform, mix and project onto the wanted
        # baseband tone. A wrong second-zone NCO selects the conjugate image.
        samples=np.arange(32000);fs=4e9;phase=.63;offset=125000.0
        for center in (915e6,2400e6,3800e6):
            for sign in (-1,1):
                with self.subTest(center=center,offset_sign=sign):
                    zone,nco=board.tuning_plan(center)
                    rf=2*np.cos(2*np.pi*(center+sign*offset)*samples/fs+phase)
                    mixed=rf*np.exp(2j*np.pi*nco*1e6*samples/fs)
                    wanted=np.mean(mixed*np.exp(-2j*np.pi*sign*offset*samples/fs))
                    image=np.mean(mixed*np.exp(2j*np.pi*sign*offset*samples/fs))
                    self.assertAlmostEqual(abs(wanted),1.0,places=9)
                    self.assertAlmostEqual(np.angle(wanted),phase,places=9)
                    self.assertLess(abs(image),1e-9)

    def test_retuning_range_and_safe_ssh_command(self):
        for bad in [0,-915e6,1_900_000_001,2e9,2_099_999_999,3_800_000_001,float('nan'),float('inf')]:
            with self.assertRaises(ValueError):board.tune_frequency(bad)
        for good in (10e6,914800000,1.9e9,2.1e9,2.4e9,3.8e9):
            self.assertEqual(board.tune_frequency(good),good)
        cfg=CaptureConfig(deployment_root="/home/xilinx/bench's capture")
        command=remote_command(cfg,'left','192.168.3.102',9000,'a'*32,914800000)
        self.assertIn('capture_existing.py',command)
        self.assertNotIn('rmmod',command)
        self.assertNotIn('password=',command)
        with self.assertRaises(ValueError):CaptureConfig(left_host='-oProxyCommand=bad')
        with self.assertRaises(ValueError):remote_command(cfg,'left','127.0.0.1',9000,'bad',915e6)


if __name__ == '__main__':
    unittest.main()
