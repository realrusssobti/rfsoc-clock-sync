from urllib.request import urlopen
from pathlib import Path
import time,json
def api(s):
    return urlopen('http://192.168.44.222/api/'+s,timeout=20).read()
def active():
    return json.loads(api('getmeasurementstatus'))['measurementActive']
def setval(s,v):
    ans=api(f'set/measure/{s}?value={v}')
    print(s,ans,flush=True)
    assert api('get/measure/'+s).strip().endswith(f'={v}'.encode())
def export(reset=True):
    return api('getdata?channel=C&datatype=tie'+('&reset=true' if reset else ''))
assert json.loads(api('instrument/information'))['SerialNumber']=='400133'
Path('before.sta').write_bytes(api('getsettings'))
if active():api('stopmeasurement')
while active():time.sleep(1)
Path('prior-C.csv').write_bytes(export())
time.sleep(3)
try:
    for ch in ['ch2','ch3']:setval(ch+'/slope',0)
    setval('meas_time',60)
    s=api('get/measure').decode().splitlines()
    assert all('measure/'+k in s for k in ['ch2/slope=0','ch3/slope=0','ch2/trig_level=0.76','ch3/trig_level=0.76','diff_tie_ref=3','tie_mode=2','ch2/freq=20000000','ch3/freq=20000000'])
    Path('settings.sta').write_bytes(api('getsettings'))
    print(api('startmeasurement'),flush=True)
    time.sleep(2)
    assert active()
    time.sleep(28)
    Path('prefix.csv').write_bytes(export())
    time.sleep(32)
    if active():api('stopmeasurement')
    Path('C.csv').write_bytes(export())
    Path('screen.png').write_bytes(api('getscreenshot'))
finally:
    if active():api('stopmeasurement')
    for ch in ['ch2','ch3']:setval(ch+'/slope',1)
    setval('meas_time',600)
