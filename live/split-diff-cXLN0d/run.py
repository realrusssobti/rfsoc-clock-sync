from pathlib import Path
from urllib.request import urlopen
import time,json
def api(key):
    return urlopen('http://192.168.44.222/api/'+key,timeout=30).read()
def setting(key,value):
    api(f'set/measure/{key}?value={value}')
    assert api('get/measure/'+key).strip().endswith(f'={value}'.encode())
def active():
    return json.loads(api('getmeasurementstatus'))['measurementActive']
assert not active()
assert json.loads(api('instrument/information'))['SerialNumber']=='400133'
Path('before.sta').write_bytes(api('getsettings'))
for ch in 'CD':
    Path('prior-'+ch+'.csv').write_bytes(api('getdata?channel='+ch+'&datatype=te&reset=true'))
try:
    setting('tie_mode',2)
    setting('meas_time',60)
    settings=api('get/measure').decode().splitlines()
    assert all('measure/'+v in settings for v in ['diff_tie_ref=2','tie_mode=2','ch2/freq=20000000','ch3/freq=20000000'])
    Path('settings.sta').write_bytes(api('getsettings'))
    api('startmeasurement')
    assert active()
    time.sleep(30)
    Path('prefix.csv').write_bytes(api('getdata?channel=D&datatype=tie&reset=true'))
    time.sleep(32)
    if active():api('stopmeasurement')
    Path('D.csv').write_bytes(api('getdata?channel=D&datatype=tie&reset=true'))
finally:
    if active():api('stopmeasurement')
    setting('tie_mode',1)
    setting('meas_time',600)
    assert not active()
