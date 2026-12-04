from pathlib import Path
import subprocess,time,json,re,urllib.request
import numpy as np
api='http://192.168.44.222/api/'
def get(p):
 with urllib.request.urlopen(api+p,timeout=30) as r:return r.read()
def active():return json.loads(get('getmeasurementstatus'))['measurementActive']
tool='/Users/rsobti/Documents/academic/wcsng/esp_radar_s3_kumo/iqrx-host/target/release/clockctl'
def clock(*a):return subprocess.check_output([tool,'-p','/dev/cu.usbmodem12201',*a],stderr=subprocess.STDOUT,text=True)
def checked(s):
 assert 'status=Ok' in s and 'applied_known=true' in s
 return int(re.search(r'readback_code_dfc=(-?\d+)',s)[1])
assert not active()
assert str(json.loads(get('instrument/information'))['SerialNumber'])=='400133'
settings=get('getsettings');Path('before.sta').write_bytes(settings)
assert b'tie_mode=TE' in settings and b'ch2\\freq=20 MHz' in settings
initial=clock('query-dfc');start=checked(initial);code=start
Path('initial.txt').write_text(initial)
events=[]; results=[];chunks=[]; owned=False; touched=False
def log():Path('results.json').write_text(json.dumps(dict(start_code=start,events=events,windows=results),indent=2))
try:
 assert get('set/measure/ch3/used?value=0').strip().endswith(b'=0')
 assert json.loads(get('getstatus'))['referenceReady'] in ['true',True]
 get('startmeasurement');owned=True;assert active()
 for stage,seconds in [('baseline',32),('feedback1',32),('feedback2',32),('verification',62)]:
  time.sleep(seconds)
  raw=get('getdata?channel=C&datatype=te'+('&reset=true' if not chunks else ''))
  Path(stage+'.csv').write_bytes(raw)
  a=np.loadtxt(raw.splitlines(),delimiter=',',ndmin=2);chunks.append(a)
  t=a[:,0]-a[0,0];y=a[:,1]*1e9
  assert len(t)>700 and np.all((np.diff(t)>0)&(np.diff(t)<0.05))
  q=t>=5;m,c=np.polyfit(t[q],y[q],1)
  results.append(dict(stage=stage,code=code,start_epoch=a[0,0],end_epoch=a[-1,0],fit_duration_s=np.ptp(t[q]),slope_ppb=m,detrended_rms_ps=np.std(y[q]-m*t[q]-c)*1000))
  log();print(stage,code,m,flush=True)
  if stage!='verification':
   assert abs(m)<30
   new=code-round(m/(5.409121674571087/1815))
   assert abs(new-start)<10000
   if new!=code:
    touched=True
    s=clock('set-dfc',str(new));assert checked(s)==new and checked(clock('query-dfc'))==new
    code=new;events.append(dict(epoch=time.time(),code=code,ack=s));log()
finally:
 try:
  if owned and active():get('stopmeasurement')
  if owned:
   raw=get('getdata?channel=C&datatype=te&reset=true');Path('C-full.csv').write_bytes(raw)
   if chunks:
    prefix=np.concatenate(chunks);assert np.array_equal(np.loadtxt(raw.splitlines(),delimiter=',')[:len(prefix)],prefix)
 finally:
  try:
   if touched:assert checked(clock('set-dfc',str(start)))==start
   s=clock('query-dfc');Path('restored.txt').write_text(s);assert checked(s)==start
  finally:get('set/measure/ch3/used?value=1')
