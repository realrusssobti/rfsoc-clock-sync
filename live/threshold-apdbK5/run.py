from pathlib import Path
from urllib.request import urlopen
import time,json
def api(s):return urlopen('http://192.168.44.222/api/'+s,timeout=20).read()
def active():return json.loads(api('getmeasurementstatus'))['measurementActive']
def setval(key,val):
    api(f'set/measure/{key}?value={val}')
    assert float(api('get/measure/'+key).split(b'=')[-1])==val
def export():return api('getdata?channel=C&datatype=tie&reset=true')
assert not active() and json.loads(api('instrument/information'))['SerialNumber']=='400133'
Path('prior.csv').write_bytes(export())
Path('before.sta').write_bytes(api('getsettings'))
try:
    setval('meas_time',60)
    for v in (.76,.95):
        for ch in ('ch2','ch3'):setval(ch+'/trig_level',v)
        Path(f'{v}.sta').write_bytes(api('getsettings'))
        assert all(k in api('get/measure').decode().splitlines() for k in ('measure/tie_mode=2','measure/diff_tie_ref=3','measure/ch2/slope=1','measure/ch3/slope=1'))
        assert not active()
        api('startmeasurement')
        time.sleep(7)
        assert active()
        time.sleep(22)
        Path(f'{v}-prefix.csv').write_bytes(export())
        time.sleep(33)
        if active():api('stopmeasurement')
        Path(f'{v}.csv').write_bytes(export())
        time.sleep(4)
finally:
    if active():api('stopmeasurement')
    for ch in ('ch2','ch3'):setval(ch+'/trig_level',.76)
    setval('meas_time',600)
