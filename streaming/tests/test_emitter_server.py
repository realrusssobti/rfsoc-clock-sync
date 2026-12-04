import io
import json
from pathlib import Path
import signal
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import numpy as np
from coherent_rx.emitter_server import EmitterEngine, Server, Settings
from coherent_rx import emitter_server

class EmitterServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.e=EmitterEngine(data_dir=self.tmp.name)
    def tearDown(self):self.e.close();self.tmp.cleanup()
    def wait(self,predicate):
        end=time.monotonic()+4
        while time.monotonic()<end:
            if predicate():return
            time.sleep(.02)
        self.fail('Timed out: '+str(self.e.state()['error']))
    def test_simulation_known_source_then_unknown_direction(self):
        self.e.start('simulation');self.wait(lambda:self.e.measurement is not None)
        self.assertFalse(self.e.bearing['valid'])
        self.e.calibrate();self.wait(lambda:self.e.calibration is not None and not self.e.busy)
        self.wait(lambda:self.e.bearing and self.e.bearing['valid'])
        self.assertEqual(self.e.source,'simulation')
        self.assertTrue(any(abs(c['bearing_deg']-25)<.1 for c in self.e.bearing['candidates']))
        self.assertGreater(len(self.e.bearing['candidates']),2)
        data=np.load(io.BytesIO(self.e.export_iq()));self.assertEqual(data['left'].shape,(65536,))
        meta=json.loads(str(data['metadata']));self.assertEqual(meta['source'],'simulation')
        self.e.configure({'simulation_bearing_deg':-17})
        self.wait(lambda:self.e.bearing and any(abs(c['bearing_deg']+17)<.1 for c in self.e.bearing['candidates']))
    def test_stop_and_geometry_change_clear_measurements(self):
        self.e.start('simulation');self.e.calibrate();self.wait(lambda:self.e.bearing and self.e.bearing['valid'])
        self.e.configure({'spacing_m':.15});self.assertIsNone(self.e.calibration)
        self.wait(lambda:self.e.bearing is not None);self.assertFalse(self.e.bearing['valid'])
        self.e.stop();self.assertIsNone(self.e.latest_iq);self.assertIsNone(self.e.bearing)
        with self.assertRaises(ValueError):self.e.export_iq()
    def test_invalid_configuration_and_retune(self):
        for value in [float('nan'),float('inf'),0,-1]:
            with self.assertRaises(ValueError):self.e.configure({'spacing_m':value})
        self.e.start('simulation')
        with self.assertRaises(ValueError):self.e.configure({'frequency_hz':916e6})
    def test_second_nyquist_frequency_and_boundary_guard(self):
        self.e.configure({'frequency_hz':2400e6})
        self.assertEqual(self.e.settings.center_hz,2399.8e6)
        for frequency in (2000e6,2100e6,4000e6):
            with self.assertRaises(ValueError):self.e.configure({'frequency_hz':frequency})
    def test_live_calibration_passes_selected_frequency_to_pluto(self):
        self.e.configure({'frequency_hz':2400e6})
        pair=self.e._simulation(0)
        window=SimpleNamespace(samples=pair['left'],sample_rate=5e6,first_sample=0,received_monotonic=time.monotonic())
        capture=mock.Mock()
        capture.latest_pair.return_value={'left':window,'right':window}
        capture.aligned_window.return_value=pair
        capture.status.return_value={'error':None}
        self.e.capture=capture;self.e.source='live';self.e.running=True
        self.e.pilot_command=Path('/trusted/pilot')
        tx=mock.Mock(returncode=0);tx.poll.return_value=None
        tx.communicate.return_value=(b'TX stopped; LO powerdown=1',None)
        with mock.patch.object(emitter_server.subprocess,'Popen',return_value=tx) as launch, \
             mock.patch.object(self.e.matcher,'estimate_alignment',return_value={'target_minus_reference_samples':0}):
            self.e.calibrate(use_pluto=True);self.wait(lambda:not self.e.busy)
            command=launch.call_args.args[0]
            self.assertEqual(command[command.index('--frequency-hz')+1],'2400000000')
            self.assertIsNotNone(self.e.calibration)
    def test_looped_pilot_uses_selected_frequency_and_stops_with_acquisition(self):
        self.e.configure({'frequency_hz':2400e6})
        capture=mock.Mock();capture.status.return_value={'state':'streaming','error':None}
        self.e.capture=capture;self.e.source='live';self.e.running=True
        self.e.pilot_command=Path('/trusted/pilot')
        stopped=threading.Event();tx=mock.Mock(returncode=143)
        tx.poll.side_effect=lambda:143 if stopped.is_set() else None
        tx.terminate.side_effect=stopped.set
        tx.communicate.side_effect=lambda:(stopped.wait(3) and b'TX stopped; LO powerdown=1',None)
        with mock.patch.object(emitter_server.subprocess,'Popen',return_value=tx) as launch:
            self.e.pilot_start()
            command=launch.call_args.args[0]
            self.assertIn('--loop',command)
            self.assertEqual(command[command.index('--frequency-hz')+1],'2400000000')
            self.assertTrue(self.e.state()['pilot_tx']['running'])
            with self.assertRaises(ValueError):self.e.pilot_start()
            self.e.stop()
            tx.terminate.assert_called_once()
            self.assertFalse(self.e.state()['pilot_tx']['running'])
            self.assertIsNone(self.e.state()['pilot_tx']['error'])
    def test_unfinished_capture_stop_cannot_be_bypassed_by_new_instance(self):
        class UnfinishedCapture:
            active=False
            def start(self,**kwargs):
                if self.active:raise RuntimeError('Capture still stopping')
                self.active=True
            def stop(self):return self.status()
            def status(self):return {'state':'error','error':'Capture still stopping'}
        capture=UnfinishedCapture()
        factory=mock.Mock(return_value=capture)
        self.e.capture_factory=factory
        self.e.start('live');self.e.stop()
        with self.assertRaisesRegex(RuntimeError,'still stopping'):self.e.start('live')
        factory.assert_called_once()
        self.assertIs(self.e.capture,capture)
        self.assertFalse(self.e.running)
    def test_receiver_fault_stops_owned_looped_pilot(self):
        capture=mock.Mock();capture.status.return_value={'state':'error','error':'clock lock lost'}
        self.e.capture=capture;self.e.source='live';self.e.running=True
        stopped=threading.Event();tx=mock.Mock()
        tx.poll.side_effect=lambda:143 if stopped.is_set() else None
        tx.terminate.side_effect=stopped.set
        self.e.pilot_process=tx
        self.wait(stopped.is_set)
        tx.terminate.assert_called_once()
        self.assertIsNone(self.e.bearing)
    def test_calibration_clears_previous_observations_while_pending(self):
        self.e.start('simulation');self.e.calibrate()
        self.wait(lambda:self.e.bearing and self.e.bearing['valid'])
        ready=threading.Event();release=threading.Event();original=self.e._simulation
        def blocked_calibration(angle=None,settings=None):
            if angle is not None:
                ready.set();release.wait(3)
            return original(angle,settings)
        with mock.patch.object(self.e,'_simulation',side_effect=blocked_calibration):
            try:
                self.e.calibrate();self.assertTrue(ready.wait(1))
                state=self.e.state()
                self.assertTrue(state['busy'])
                for key in ('measurement','bearing','calibration','updated_at'):
                    self.assertIsNone(state[key])
                self.assertEqual(state['history'],[])
                with self.assertRaisesRegex(ValueError,'No current'):self.e.export_iq()
            finally:
                release.set();self.wait(lambda:not self.e.busy)
    def test_export_rejects_stale_sample_window(self):
        self.e.start('simulation');self.wait(lambda:self.e.latest_iq is not None)
        with self.e.lock:
            self.e.latest_iq['received_monotonic']=time.monotonic()-2
            with self.assertRaisesRegex(ValueError,'No fresh'):self.e.export_iq()
    def test_calibration_failure_remains_visible_after_next_measurement(self):
        self.e.start('simulation')
        original=self.e._simulation
        def failed_known_source(angle=None,settings=None):
            if angle is not None:raise ValueError('Known source is unavailable')
            return original(angle,settings)
        with mock.patch.object(self.e,'_simulation',side_effect=failed_known_source):
            self.e.calibrate();self.wait(lambda:not self.e.busy)
            self.wait(lambda:self.e.measurement is not None)
        self.assertIn('Known source is unavailable',self.e.state()['error'])
    def test_sigterm_unwinds_server_and_engine_cleanup(self):
        callbacks={}
        def register(signum,handler):
            old=callbacks.get(signum,signal.SIG_DFL);callbacks[signum]=handler;return old
        engine=mock.Mock();server=mock.Mock(server_port=8791)
        server.serve_forever.side_effect=lambda:callbacks[signal.SIGTERM](signal.SIGTERM,None)
        with mock.patch.object(emitter_server,'EmitterEngine',return_value=engine), \
             mock.patch.object(emitter_server,'Server',return_value=server), \
             mock.patch.object(emitter_server.signal,'signal',side_effect=register):
            with self.assertRaises(SystemExit) as exited:emitter_server.main([])
        self.assertEqual(exited.exception.code,128+signal.SIGTERM)
        server.server_close.assert_called_once();engine.close.assert_called_once()
        self.assertEqual(callbacks[signal.SIGTERM],signal.SIG_DFL)
    def test_http_command_boundary_and_content(self):
        server=Server(('127.0.0.1',0),self.e);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        url=f'http://127.0.0.1:{server.server_port}'
        try:
            with urlopen(url) as response:self.assertIn(b'Location of Emitters',response.read())
            with self.assertRaises(HTTPError) as error:urlopen(Request(url+'/api/start',data=b'{"source":"simulation"}',method='POST'))
            self.assertEqual(error.exception.code,403)
            error.exception.close()
            with self.assertRaises(HTTPError) as error:urlopen(Request(url+'/api/start',data=b'{"source":"simulation"}',headers={'X-Emitter-Map':'1','Origin':'http://evil.example'},method='POST'))
            self.assertEqual(error.exception.code,403)
            error.exception.close()
            with self.assertRaises(HTTPError) as error:urlopen(Request(url+'/api/start',data=b'{"source":"simulation"}',headers={'X-Emitter-Map':'1','Host':'rebound.example','Origin':'http://rebound.example'},method='POST'))
            self.assertEqual(error.exception.code,403)
            error.exception.close()
            with urlopen(Request(url+'/api/start',data=b'{"source":"simulation"}',headers={'X-Emitter-Map':'1'},method='POST')) as response:self.assertTrue(json.load(response)['running'])
        finally:server.shutdown();server.server_close();thread.join()

if __name__=='__main__':unittest.main()
