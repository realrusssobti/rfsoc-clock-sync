from pathlib import Path
from urllib.request import urlopen
import json,time
def api(s):
    return urlopen('http://192.168.44.222/api/'+s,timeout=25).read()
def active():
    return json.loads(api('getmeasurementstatus'))['measurementActive']
def export(ch,reset):
    return api('getdata?channel='+ch+'&datatype=te'+('&reset=true' if reset else ''))
assert not active()
for ch in 'CD':
    Path('prior-'+ch+'.csv').write_bytes(export(ch,True))
Path('before.sta').write_bytes(api('getsettings'))
assert b'measure/tie_mode=1' in api('get/measure')
try:
    api('set/measure/meas_time?value=300')
    assert b'=300' in api('get/measure/meas_time')
    Path('settings.sta').write_bytes(api('getsettings'))
    api('startmeasurement')
    assert active()
    start=time.monotonic()
    i=0
    while active() and time.monotonic()-start<305:
        time.sleep(min(30,max(1,302-(time.monotonic()-start))))
        for ch in 'CD':
            Path(f'{ch}-{i:02}.csv').write_bytes(export(ch,i==0))
        i+=1
    if active(): api('stopmeasurement')
    for ch in 'CD':
        Path(ch+'-full.csv').write_bytes(export(ch,True))
finally:
    if active(): api('stopmeasurement')
    api('set/measure/meas_time?value=600')
    assert b'=600' in api('get/measure/meas_time')
    Path('final-status.json').write_bytes(api('getstatus'))
