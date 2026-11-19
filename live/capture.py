import subprocess as sp, urllib.request as u, time,json,pathlib
p=pathlib.Path
base='http://192.168.44.222/api/'
def api(path):return u.urlopen(base+path,timeout=25).read()
def save(name,data):p(name).write_bytes(data)
b='/Users/rsobti/Documents/academic/wcsng/esp_radar_s3_kumo/iqrx-host/target/release/'
def tx(*args):return sp.check_output([b+'txctl','-p','/dev/cu.usbmodem12201',*args])
origin=time.monotonic()
events={}
def mark(key):
 events[key]=time.monotonic()-origin
 p('capture-events.json').write_text(json.dumps(events,indent=2))
for cmd in [('freq','2440'),('power','100'),('tone','1000000','511')]: tx(*cmd)
try:
 assert json.loads(api('getmeasurementstatus'))['measurementActive'] is False
 save('capture-settings.sta',api('getsettings'))
 mark('start_request');save('start-response.txt',api('startmeasurement'));mark('start_confirmed')
 assert json.loads(api('getmeasurementstatus'))['measurementActive'] is True
 def chunk(name,reset=False):save(name,api('getdata?channel=D&datatype=tie'+('&reset=true' if reset else '')))
 time.sleep(28);chunk('baseline.csv',True);mark('control_begin')
 with open('observed-feedback.log','w') as f:
  sp.run([b+'phaselock','--rx','/dev/cu.usbmodem21101','--seconds','65','--pilot-hz','2440999847.4121094','--rx-lo','2441020000','--gain','12','--window-ms','20','--update-ms','20','--phase-settle-ms','0','--phase-predict-ms','0','--kp','1.25','--ki','0.5','--control','--out','observed-feedback.csv'],stdout=f,stderr=sp.STDOUT,check=True)
 mark('control_end');chunk('control.csv')
 time.sleep(28);chunk('recovery.csv')
finally:
 save('master-off.log',tx('off'))
 if 'start_confirmed' in events:
  save('stop-response.txt',api('stopmeasurement'))
  save('D-full.csv',api('getdata?channel=D&datatype=tie&reset=true'))
  save('final-status.json',api('getmeasurementstatus'))
