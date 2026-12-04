"""Local calibrated bearing GUI. No range or unique-location inference."""
from __future__ import annotations
import argparse
from dataclasses import asdict, dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import io
import json
import math
import os
import secrets
import signal
import subprocess
import threading
import time
from urllib.parse import urlsplit

import numpy as np
from .direction import C, measure_pair, make_calibration, estimate_bearings
from .protocol import StreamError
from .pilot_tracking import PilotMatcher

WEB = Path(__file__).parent / 'web'

@dataclass
class Settings:
    frequency_hz: float = 915e6
    spacing_m: float = 2.0
    bandwidth_hz: float = 100000.0
    known_bearing_deg: float = 0.0
    known_range_m: float = 2.5
    calibration_lifetime_s: float = 30.0
    phase_sign: int = 1
    simulation_bearing_deg: float = 25.0

    def validated(self):
        limits = {'frequency_hz':(10.2e6,3800e6), 'spacing_m':(.01,20),
                  'bandwidth_hz':(10000,400000), 'known_bearing_deg':(-180,180),
                  'known_range_m':(.1,10000), 'calibration_lifetime_s':(5,300),
                  'simulation_bearing_deg':(-180,180)}
        for key,(low,high) in limits.items():
            v=getattr(self,key)
            if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or not low<=v<=high:
                raise ValueError(f'{key} must be between {low:g} and {high:g}')
        if type(self.phase_sign) is not int or self.phase_sign not in (-1,1):
            raise ValueError('phase_sign must be +1 or -1')
        from .live_capture import validate_center_frequency
        validate_center_frequency(self.center_hz)
        return self

    @property
    def center_hz(self): return self.frequency_hz-200000.0


def context_for(manifests):
    return {side:{k:m[k] for k in ('node_id','epoch_id','config_id','channel_mask','sample_rate_num','sample_rate_den')}
            for side,m in manifests.items()}


class EmitterEngine:
    def __init__(self, *, capture_factory=None, data_dir=None, pilot_command=None):
        self.settings=Settings()
        self.lock=threading.RLock()
        self.operation=threading.Lock()
        self.stop_event=threading.Event()
        self.source='none';self.running=False;self.busy=False;self.error=None;self.calibration_error=None
        self.capture=None;self.capture_factory=capture_factory
        self.calibration=None;self.delay=None;self.measurement=None;self.bearing=None
        self.latest_iq=None;self.events=[];self.history=[];self.updated_at=None
        self.epoch=secrets.randbits(52);self.sequence=0;self.generation=0
        self.data_dir=Path(data_dir or Path.home()/'.local/share/coherent-rx/emitter-map')
        self.data_dir.mkdir(parents=True,exist_ok=True)
        self.pilot_command=Path(pilot_command).resolve() if pilot_command else None
        self.matcher=PilotMatcher()
        self.pilot_process=None;self.pilot_thread=None;self.pilot_frequency=None;self.pilot_error=None;self.pilot_started=0.0
        self.thread=threading.Thread(target=self._loop,daemon=True);self.thread.start()
        self.log('Ready. Select live receivers or the labeled simulation.')

    def log(self,message):
        with self.lock:
            self.events.append({'time':time.time(),'message':str(message)})
            self.events=self.events[-40:]

    def _invalidate(self,message):
        self.generation+=1
        self.calibration_error=None
        self.calibration=None;self.delay=None;self.bearing=None;self.measurement=None
        self.latest_iq=None;self.updated_at=None;self.history=[]
        self.log(message)

    def configure(self,values):
        if not isinstance(values,dict):raise ValueError('Configuration must be an object')
        with self.operation,self.lock:
            new=replace(self.settings,**values).validated()
            changed=asdict(new)!=asdict(self.settings)
            if self.running and new.frequency_hz!=self.settings.frequency_hz:
                raise ValueError('Stop acquisition before retuning the receiver frequency.')
            old=self.settings;self.settings=new
            calibration_keys=('frequency_hz','spacing_m','phase_sign','known_bearing_deg','known_range_m','calibration_lifetime_s')
            if any(getattr(old,k)!=getattr(new,k) for k in calibration_keys):
                self._invalidate('Configuration changed. Known-source calibration required.')
            elif changed:
                self.generation+=1
                self.log('Display or simulated direction changed; instrument calibration retained.')
            return self.state()

    def start(self,source):
        if source not in ('live','simulation'):raise ValueError('Choose live or simulation')
        with self.operation:
            if self.running:raise ValueError('Stop the current acquisition before changing sources')
            with self.lock:
                self._invalidate('Starting '+source+' acquisition.');self.error=None;self.source=source
                self.epoch=secrets.randbits(52);self.sequence=0
            if source=='live':
                # Keep the supervisor across restarts: its start guard rejects
                # an epoch while workers from an unfinished stop remain alive.
                if self.capture is None:
                    if self.capture_factory is None:
                        from .live_capture import LiveCapture
                        self.capture=LiveCapture()
                    else:self.capture=self.capture_factory()
                try:self.capture.start(frequency_hz=self.settings.center_hz)
                except Exception:
                    self.capture.stop();raise
            with self.lock:self.running=True
            return self.state()

    def stop(self):
        with self.operation:
            self._stop_pilot_locked()
            with self.lock:
                self.running=False
                self._invalidate('Acquisition stopped. Previous bearings cleared.')
            if self.capture is not None:self.capture.stop()
            return self.state()

    def _launch_pilot(self,*,loop=False):
        if self.pilot_command is None:raise ValueError('Pluto helper not configured on this server')
        frequency=self.settings.frequency_hz
        if not 325e6<=frequency<=3800e6:raise ValueError('Pluto pilot frequency must be 325–3800 MHz')
        command=[str(self.pilot_command),'--frequency-hz',str(round(frequency)),
                 '--seconds','3','--gain-db','0','--amplitude-scale','4','--transmit']
        if loop:command+=['--loop','--controller-pid',str(os.getpid())]
        return subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)

    def pilot_start(self):
        with self.operation:
            if not self.running or self.source!='live' or self.capture.status().get('state')!='streaming':
                raise ValueError('Start both live receivers before starting the looped pilot')
            if self.pilot_process is not None:raise ValueError('Pluto pilot is already running or stopping')
            tx=self._launch_pilot(loop=True)
            with self.lock:
                self.pilot_process=tx;self.pilot_frequency=self.settings.frequency_hz
                self.pilot_error=None;self.pilot_started=time.monotonic()
            self.log(f'Started looped Pluto pilot at {self.pilot_frequency/1e6:g} MHz. Stop pilot or Stop acquisition ends TX.')
            def watch():
                error=None
                try:
                    output=tx.communicate()[0].decode(errors='replace')
                    if 'LO powerdown=1' not in output:error='Pluto did not confirm TX shutdown: '+output[-600:]
                    elif tx.returncode not in (0,130,143,-15,-2):error='Pluto helper failed: '+output[-1000:]
                    else:self.log('Looped Pluto pilot stopped; TX off confirmed.')
                except Exception as exc:error=str(exc)
                finally:
                    with self.lock:
                        self.pilot_error=error
                        if self.pilot_process is tx:self.pilot_process=None
                    if error:self.log(error)
            self.pilot_thread=threading.Thread(target=watch,daemon=True)
            self.pilot_thread.start()
            return self.state()

    def _stop_pilot_locked(self):
        tx=self.pilot_process
        if tx is not None and tx.poll() is None:tx.terminate()
        thread=self.pilot_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=8)
            if thread.is_alive():
                tx.kill();thread.join(timeout=3)
                self.pilot_error='Pluto required forced termination; verify TX is off'
                self.log(self.pilot_error)

    def pilot_stop(self):
        with self.operation:
            self._stop_pilot_locked()
            return self.state()

    def _simulation(self,angle=None,settings=None):
        cfg=settings or self.settings;n=65536;fs=5e6
        rng=np.random.default_rng(self.sequence+417);self.sequence+=1
        origin=self.sequence*n
        a=self.matcher.reference_window(origin,n)
        theta=cfg.simulation_bearing_deg if angle is None else angle
        phase=2*np.pi*cfg.frequency_hz*cfg.spacing_m*np.sin(np.deg2rad(theta))/C
        if angle is not None:
            r=cfg.known_range_m;d=cfg.spacing_m;u=np.sin(np.deg2rad(theta))
            phase=2*np.pi*cfg.frequency_hz/C*(np.sqrt(r*r+d*d/4+r*d*u)-np.sqrt(r*r+d*d/4-r*d*u))
        # The spatial path difference adds carrier phase AND the corresponding
        # broadband delay. A constant phase alone could not distinguish aliases.
        path_difference=phase*C/(2*np.pi*cfg.frequency_hz)
        delay=cfg.phase_sign*path_difference/C
        b=self.matcher.reference_window(origin+delay*fs,n)*np.exp(1j*(cfg.phase_sign*(phase+.65)-2*np.pi*200000*delay))
        noise=lambda:.025*(rng.normal(size=n)+1j*rng.normal(size=n))
        manifests={side:dict(node_id=i,epoch_id=self.epoch,config_id=1,channel_mask=2,sample_rate_num=5000000,sample_rate_den=1)
                   for i,side in enumerate(('left','right'),1)}
        return dict(left=a+noise(),right=b+noise(),sample_rate_hz=fs,manifests=manifests,
                    left_start=self.sequence*n,right_start=self.sequence*n,received_monotonic=time.monotonic())

    def _measure(self,pair,settings=None):
        s=settings or self.settings
        result=measure_pair(pair['left'],pair['right'],sample_rate_hz=pair['sample_rate_hz'],
                            center_frequency_hz=s.center_hz,frequency_hz=s.frequency_hz,bandwidth_hz=s.bandwidth_hz)
        result.update(self.matcher.measure_pair(pair['left'],pair['right'],sample_rate_hz=pair['sample_rate_hz'],
                      center_frequency_hz=s.center_hz,frequency_hz=s.frequency_hz,start_sample=pair.get('left_start')))
        return result

    def calibrate(self,use_pluto=False):
        if not self.operation.acquire(blocking=False):raise ValueError('Another receiver operation is in progress')
        with self.lock:
            if not self.running:self.operation.release();raise ValueError('Start acquisition before calibrating')
            self._invalidate('Starting calibration. Previous observations cleared.')
            self.busy=True;self.error=None
        def work():
            tx=None;tx_output=None
            try:
                s=self.settings
                if self.source=='simulation':
                    pair=self._simulation(s.known_bearing_deg);delay=0.0
                    self.log('Simulation: known-position source supplied for calibration only.')
                else:
                    if self.pilot_process is not None:
                        if self.pilot_process.poll() is not None:raise RuntimeError('Looped pilot is stopping; retry after shutdown')
                        time.sleep(max(0,1.8-(time.monotonic()-self.pilot_started)))
                        self.log('Calibrating from the running known-position looped pilot.')
                    elif use_pluto:
                        self.log(f'Starting bounded {s.frequency_hz/1e6:g} MHz Pluto calibration burst at the configured known position.')
                        tx=self._launch_pilot()
                        time.sleep(1.8)
                        if tx.poll() is not None:
                            tx_output=tx.communicate()[0].decode(errors='replace')
                            raise RuntimeError('Pluto helper ended before calibration: '+tx_output[-1000:])
                    independent=self.capture.latest_pair(262144)
                    a,b=independent['left'],independent['right']
                    if abs(a.received_monotonic-b.received_monotonic)>.04:
                        raise ValueError('Receiver arrival skew too large for bounded pilot alignment; retry with healthy USB links')
                    alignment=self.matcher.estimate_alignment(a.samples,b.samples,
                        start_a=a.first_sample,start_b=b.first_sample,sample_rate_hz=a.sample_rate,
                        center_frequency_hz=s.center_hz,frequency_hz=s.frequency_hz,max_delay=65536)
                    delay=alignment['target_minus_reference_samples']
                    # Use samples inside the matched pilot interval, rather
                    # than a newer window that may follow the bounded TX burst.
                    pair=self.capture.aligned_window(delay,65536,
                        reference_start=int(alignment.get('reference_valid_start',a.first_sample)))
                measurement=self._measure(pair)
                calibration=make_calibration(measurement,known_bearing_deg=s.known_bearing_deg,
                    known_source_range_m=s.known_range_m,spacing_m=s.spacing_m,context=context_for(pair['manifests']),
                    alignment_delay_samples=delay,max_age_s=s.calibration_lifetime_s,phase_sign=s.phase_sign)
                calibration['source']=self.source
                if self.source=='live':calibration['pilot_alignment']=alignment
                with self.lock:self.delay=delay;self.calibration=calibration
                path=self.data_dir/f'calibration-{time.time_ns()}.json'
                path.write_text(json.dumps(calibration,indent=2,allow_nan=False)+'\n')
                self.log('Calibration saved. Fixed sample alignment and instrument phase; unknown-emitter phase is not tracked away.')
            except Exception as exc:
                with self.lock:self.calibration_error=str(exc);self.calibration=None;self.delay=None
                self.log('Calibration failed: '+str(exc))
            finally:
                try:
                    if tx is not None:
                        try:
                            output=tx_output if tx_output is not None else tx.communicate(timeout=10)[0].decode(errors='replace')
                            if 'LO powerdown=1' not in output:
                                self.log('Check Pluto: helper did not confirm clean TX shutdown. '+output[-600:])
                            else:self.log('Pluto calibration burst complete; TX off confirmed.')
                        except subprocess.TimeoutExpired:
                            tx.terminate()
                            try:tx.communicate(timeout=8)
                            except subprocess.TimeoutExpired:
                                tx.kill();tx.communicate(timeout=3)
                            self.log('Check Pluto: helper required forced termination.')
                finally:
                    with self.lock:self.busy=False
                    self.operation.release()
        threading.Thread(target=work,daemon=True).start()
        return {'accepted':True}

    def _loop(self):
        while not self.stop_event.wait(.25):
            with self.lock:
                if not self.running or self.busy:continue
                source=self.source;delay=self.delay;generation=self.generation
                settings=self.settings;calibration=self.calibration;capture=self.capture
            try:
                if source=='simulation':pair=self._simulation(settings=settings);aligned=True
                else:
                    status=capture.status()
                    if status.get('error'):raise RuntimeError(status['error'])
                    if delay is None:
                        windows=capture.latest_pair(65536)
                        pair=dict(left=windows['left'].samples,right=windows['right'].samples,
                                  sample_rate_hz=windows['left'].sample_rate,
                                  manifests={side:w.manifest for side,w in windows.items()},
                                  received_monotonic=min(w.received_monotonic for w in windows.values()))
                        aligned=False
                    else:pair=capture.aligned_window(delay,65536);aligned=True
                if time.monotonic()-pair['received_monotonic']>1.5:raise StreamError('No fresh receiver samples')
                measurement=self._measure(pair,settings)
                context=context_for(pair['manifests'])
                if not aligned:
                    measurement['coherence']=None;measurement['phase_deg']=None;measurement['detected']=False
                    bearing=dict(status='alignment_required',valid=False,candidates=[],reason='Calibrate with a known-position broadband source to align the independent sample epochs.')
                else:
                    bearing=estimate_bearings(measurement,spacing_m=settings.spacing_m,context=context,
                       alignment_delay_samples=delay or 0.0,calibration=calibration,phase_sign=settings.phase_sign)
                with self.lock:
                    if not self.running or self.busy or generation!=self.generation:continue
                    self.measurement=measurement;self.bearing=bearing;self.latest_iq=pair;self.updated_at=time.time();self.error=None
                    if aligned:
                        self.history.append(dict(time=self.updated_at,phase_deg=measurement['phase_deg'],coherence=measurement['coherence']))
                        self.history=self.history[-160:]
            except Exception as exc:
                with self.lock:
                    if generation!=self.generation or not self.running or self.busy:continue
                    self.bearing=None;self.measurement=None;self.latest_iq=None;self.error=str(exc);self.updated_at=None
                    if source=='live' and capture.status().get('error'):
                        tx=self.pilot_process
                        if tx is not None and tx.poll() is None:
                            tx.terminate()
                            self.log('Receiver stream fault; stopping the looped pilot.')

    def state(self):
        with self.lock:
            live=self.capture.status() if self.capture and self.source=='live' else None
            return dict(title='Location of Emitters',source=self.source,running=self.running,busy=self.busy,
                        settings=asdict(self.settings),center_frequency_hz=self.settings.center_hz,
                        error=self.error or self.calibration_error,measurement=self.measurement,bearing=self.bearing,
                        calibration=self.calibration,updated_at=self.updated_at,
                        calibration_age_s=time.time()-self.calibration['created_at'] if self.calibration else None,
                        receivers=live,history=self.history[-80:],events=self.events[-12:],
                        pluto_available=self.pilot_command is not None,
                        pilot_tx=dict(running=self.pilot_process is not None and self.pilot_process.poll() is None,
                                      frequency_hz=self.pilot_frequency,error=self.pilot_error),
                        geometry=dict(wavelength_m=C/self.settings.frequency_hz,
                                      half_wavelength_m=C/self.settings.frequency_hz/2,
                                      far_field_distance_m=2*self.settings.spacing_m**2*self.settings.frequency_hz/C))

    def export_iq(self):
        with self.lock:
            if self.latest_iq is None:raise ValueError('No current sample window available')
            p=self.latest_iq
            if time.monotonic()-p['received_monotonic']>1.5:
                raise ValueError('No fresh receiver sample window available')
            meta=dict(source=self.source,settings=asdict(self.settings),calibration=self.calibration,
                      manifests=p['manifests'],sample_rate_hz=p['sample_rate_hz'],left_start=p.get('left_start'),
                      right_start=p.get('right_start'),alignment_delay_samples=self.delay,
                      note='Sample-delay-aligned when calibrated, otherwise independent windows. No phase correction applied.')
            out=io.BytesIO();np.savez_compressed(out,left=p['left'].astype(np.complex64),right=p['right'].astype(np.complex64),metadata=json.dumps(meta))
            return out.getvalue()

    def close(self):
        self.stop_event.set()
        self.stop()
        self.thread.join(timeout=3)


class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,engine):
        self.engine=engine;super().__init__(address,Handler)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def local_host(self):
        return self.headers.get('Host') in (f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}')
    def send(self,status,data,kind='application/json'):
        if kind=='application/json':data=json.dumps(data,allow_nan=False).encode()
        self.send_response(status);self.send_header('Content-Type',kind)
        self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers();self.wfile.write(data)
    def do_GET(self):
        if not self.local_host():return self.send(403,{'error':'Local host name required'})
        path=urlsplit(self.path).path
        try:
            if path=='/api/state':return self.send(200,self.server.engine.state())
            if path=='/api/iq.npz':return self.send(200,self.server.engine.export_iq(),'application/octet-stream')
            files={'/':('index.html','text/html; charset=utf-8'),'/app.js':('app.js','application/javascript'),'/style.css':('style.css','text/css')}
            if path in files:
                name,kind=files[path];return self.send(200,(WEB/name).read_bytes(),kind)
            self.send(404,{'error':'Not found'})
        except (ValueError,OSError) as exc:self.send(400,{'error':str(exc)})
    def do_POST(self):
        if not self.local_host():return self.send(403,{'error':'Local host name required'})
        # The custom header forces cross-origin browser callers to preflight;
        # this server deliberately supplies no CORS grants. Bind loopback only.
        if self.headers.get('X-Emitter-Map')!='1':return self.send(403,{'error':'Missing local-client header'})
        origin=self.headers.get('Origin')
        if origin and origin!=f'http://{self.headers.get("Host")}':return self.send(403,{'error':'Cross-origin commands refused'})
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=8192:raise ValueError('Invalid request length')
            value=json.loads(self.rfile.read(n));path=urlsplit(self.path).path
            if not isinstance(value,dict):raise ValueError('JSON object required')
            e=self.server.engine
            if path=='/api/config':result=e.configure(value)
            elif path=='/api/start':result=e.start(value.get('source'))
            elif path=='/api/stop':result=e.stop()
            elif path=='/api/calibrate':result=e.calibrate(value.get('use_pluto') is True)
            elif path=='/api/pilot/start':result=e.pilot_start()
            elif path=='/api/pilot/stop':result=e.pilot_stop()
            else:return self.send(404,{'error':'Not found'})
            self.send(200,result)
        except (ValueError,TypeError,KeyError,RuntimeError,OSError) as exc:self.send(400,{'error':str(exc)})


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--port',type=int,default=8791)
    p.add_argument('--data-dir',type=Path)
    p.add_argument('--pilot-command',type=Path,help='Optional trusted bounded Pluto helper accepting --frequency-hz')
    args=p.parse_args(argv)
    engine=EmitterEngine(data_dir=args.data_dir,pilot_command=args.pilot_command)
    server=None
    def terminate(signum,frame):
        raise SystemExit(128+signum)
    previous_sigterm=signal.signal(signal.SIGTERM,terminate)
    try:
        server=Server(('127.0.0.1',args.port),engine)
        print(f'Location of Emitters: http://127.0.0.1:{server.server_port}',flush=True)
        try:server.serve_forever()
        except KeyboardInterrupt:pass
    finally:
        try:
            if server is not None:server.server_close()
        finally:
            try:engine.close()
            finally:signal.signal(signal.SIGTERM,previous_sigterm)

if __name__=='__main__':main()
