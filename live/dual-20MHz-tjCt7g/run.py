import csv,io,json,re,subprocess as sp,time
from pathlib import Path
from urllib.request import urlopen
import numpy as np
def api(p):
 with urlopen('http://192.168.44.222/api/'+p,timeout=25) as r:return r.read()
def active():return json.loads(api('getmeasurementstatus'))['measurementActive']
def set_duration(n):assert api(f'set/measure/meas_time?value={n}').strip().endswith(f'={n}'.encode())
def export(ch,reset=False):return api('getdata?channel='+ch+'&datatype=te'+('&reset=true' if reset else ''))
bin=Path('/Users/rsobti/Documents/academic/wcsng/esp_radar_s3_kumo/iqrx-host/target/release')
master='/dev/cu.usbmodem12201';slave='/dev/cu.usbmodem21101'
def board(tool,port,*cmd):return sp.check_output([bin/tool,'-p',port,*cmd],text=True,stderr=sp.STDOUT)
def clock(*cmd):
 s=board('clockctl',master,*cmd);assert 'status=Ok' in s and 'applied_known=true' in s
 return int(re.search('readback_code_dfc=(-?\\d+)',s)[1])
def slope(a):
 x=a[:,0]-a[0,0];q=x>=5
 assert np.all(np.diff(x)>0) and np.ptp(x[q])>12
 return np.polyfit(x[q],a[q,1]*1e9,1)[0]
def adjust(raw,gain,first=False):
 global code
 m=slope(np.loadtxt(io.BytesIO(raw),delimiter=','))
 assert abs(m)<(28 if first else 2)
 target=code-round(gain*m/0.00298023224)
 assert abs(target-initial)<10000
 if target!=code:assert clock('set-dfc',str(target))==target
 with open('updates.csv','a') as f:csv.writer(f).writerow([time.time(),code,m,target])
 code=target
 print('master update',round(m,4),target,flush=True)
assert not active()
assert json.loads(api('getstatus'))['referenceReady'] in ('true',True)
settings=api('get/measure').decode().splitlines()
assert all('measure/'+v in settings for v in ('ch2/freq=20000000','ch3/freq=20000000','ch2/used=1','ch3/used=1','tie_mode=1','meas_time=600'))
initial=code=clock('query-dfc');proc=None;owned=False;success=False
Path('updates.csv').write_text('host_epoch,previous_dfc,slope_ppb,new_dfc\n')
try:
 assert 'DAC enabled' in Path('dac.log').read_text()
 for cmd in [('rate','40'),('power','100'),('freq','2440'),('tone','1000000','511')]:board('txctl',master,*cmd)
 api('startmeasurement');owned=True;time.sleep(25);api('stopmeasurement');owned=False
 raw=export('C',True);Path('preflight-C.csv').write_bytes(raw);adjust(raw,1,True)
 args=['--rx',slave,'--seconds','385','--pilot-hz','2440999847.4121094','--rx-lo','2441020000','--gain','12','--window-ms','20','--update-ms','20','--phase-settle-ms','0','--phase-predict-ms','0','--kp','1.25','--ki','0.5','--control','--out','feedback.csv']
 with open('controller.log','w') as f:proc=sp.Popen([bin/'phaselock',*args],stdout=f,stderr=sp.STDOUT)
 for i in range(50):
  assert proc.poll() is None
  if 'LOCKED_COHERENT' in Path('controller.log').read_text():break
  time.sleep(1)
 else:raise RuntimeError('no qualified slave lock')
 set_duration(300);Path('settings.sta').write_bytes(api('getsettings'))
 api('startmeasurement');owned=True;assert active()
 for i in range(13):
  time.sleep(25)
  assert proc.poll() is None
  for ch in 'CD':
   raw=export(ch,i==0);Path(f'{ch}-{i:02}.csv').write_bytes(raw)
   if ch=='C':cr=raw
  if not active():break
  if len(cr)>12000:adjust(cr,0.65)
 if active():api('stopmeasurement')
 owned=False
 for ch in 'CD':Path(f'{ch}-full.csv').write_bytes(export(ch,True))
 assert clock('query-dfc')==code
 success=True
finally:
 if owned and active():api('stopmeasurement')
 if proc is not None and proc.poll() is None:
  import signal
  proc.send_signal(signal.SIGINT);proc.wait(timeout=20)
 board('txctl',master,'off')
 if not success and code!=initial:clock('set-dfc',str(initial))
 Path('final-state.txt').write_text(str(clock('query-dfc'))+'\n'+board('clockctl',slave,'query-dfc'))
 set_duration(600)
