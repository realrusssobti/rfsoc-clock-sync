import subprocess as sp,urllib.request as u,time,json,csv
from pathlib import Path
import numpy as np
base='http://192.168.44.222/api/'
def api(path):return u.urlopen(base+path,timeout=30).read()
def record(name,data):Path(name).write_bytes(data)
def active():return json.loads(api('getmeasurementstatus'))['measurementActive']
def export(name,reset=False):record(name,api('getdata?channel=D&datatype=tie'+('&reset=true' if reset else '')))
b='/Users/rsobti/Documents/academic/wcsng/esp_radar_s3_kumo/iqrx-host/target/release/'
def tx(*args):return sp.check_output([b+'txctl','-p','/dev/cu.usbmodem12201',*args])
assert not active()
settings=api('get/measure').decode().splitlines()
assert all('measure/'+v in settings for v in ['tie_mode=2','diff_tie_ref=2','ch2/used=1','ch3/used=1','ch2/freq=20000000','ch3/freq=125000000','meas_time=600'])
record('settings.sta',api('getsettings'))
for _ in range(80):
 if 'DAC enabled' in Path('dac.log').read_text():break
 time.sleep(1)
else: raise RuntimeError('DAC never enabled')
def mark(name):
 with open('events.csv','a') as f:f.write(f'{time.time()},{name}\n')

owned=False
try:
 for cmd in [('rate','40'),('freq','2440'),('power','100'),('tone','1000000','511')]:tx(*cmd)
 with open('controller.log','w') as log:
  proc=sp.Popen(['./freeze-controller','--rx','/dev/cu.usbmodem21101','--seconds','255','--pilot-hz','2440999847.4121094','--rx-lo','2441020000','--gain','12','--window-ms','20','--update-ms','20','--phase-settle-ms','0','--phase-predict-ms','0','--kp','1.25','--ki','0.5','--control','--out','feedback.csv'],stdout=log,stderr=sp.STDOUT)
  for _ in range(80):
   if proc.poll() is not None:raise RuntimeError("control stopped")
   if "LOCKED_COHERENT" in Path("controller.log").read_text():break
   time.sleep(0.5)
  else: raise RuntimeError("initial lock not qualified")
  time.sleep(5)
  mark('sentinel_start_request');api('startmeasurement');owned=True;mark('sentinel_start_confirm')
  assert active()
  i=0
  while proc.poll() is None:
   time.sleep(12)
   export(f'chunk-{i:02d}.csv',i==0)
   i+=1
  assert proc.returncode==0
finally:
 if owned and active():api('stopmeasurement')
 if owned:export('D-full.csv',True)
 record('master-off.log',tx('off'))
 sp.run(['ssh','xilinx@192.168.3.1','touch /tmp/stop-'+Path.cwd().name],check=True)
