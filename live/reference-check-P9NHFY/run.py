from pathlib import Path
from urllib.request import urlopen
import json,time
def api(k):return urlopen('http://192.168.44.222/api/'+k,timeout=20).read()
def active():return json.loads(api('getmeasurementstatus'))['measurementActive']
def save(ch,label):Path(f'{ch}-{label}.csv').write_bytes(api(f'getdata?channel={ch}&datatype=tie&reset=true'))
assert not active() and json.loads(api('instrument/information'))['SerialNumber']=='400133'
Path('before.sta').write_bytes(api('getsettings'))
for ch in 'CD':save(ch,'prior')
try:
    api('set/measure/meas_time?value=60')
    s=api('get/measure').decode().splitlines()
    assert all('measure/'+k in s for k in ['meas_time=60','diff_tie_ref=3','tie_mode=2'])
    Path('settings.sta').write_bytes(api('getsettings'))
    api('startmeasurement')
    time.sleep(7)
    assert active()
    for ch in 'CD':save(ch,'prefix')
    time.sleep(55)
    if active():api('stopmeasurement')
    for ch in 'CD':save(ch,'full')
finally:
    if active():api('stopmeasurement')
    api('set/measure/meas_time?value=600')
    assert b'=600' in api('get/measure/meas_time') and not active()
