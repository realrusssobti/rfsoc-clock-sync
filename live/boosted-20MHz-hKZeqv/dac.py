import os, time, json, struct, ctypes, fcntl
from pathlib import Path
from datetime import datetime, timezone
os.environ['BOARD'] = 'RFSoC4x2'
os.environ['XILINX_XRT'] = '/usr'
import numpy as np
import matplotlib.pyplot as plt
from scipy import signal
import xrfclk
from xrfclk import xrfclk as xc
from rfsoc_mts import mtsOverlay

FS = 4e9
TONE_HZ = 250e6
DAC_PEAK = 1024
REPEATS = 16
SOFTWARE_ADVANCE = 1  # ADC B only; software post-processing, never a hardware correction
assert SOFTWARE_ADVANCE == 1, 'This notebook validates exactly a one-sample advance'
RUN = Path.cwd() / 'all-in-one-results' / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
RUN.mkdir(parents=True, exist_ok=True)
metrics={};ol=None
# Re-read the installed profile so rerunning does not accumulate modifications.
if not xc.lmk_devices: xc._find_devices()
xc._read_tics_output()
lmk = xc.lmk_devices[0]
original = list(xc._Config[lmk['compatible']][500.0])
regs = {v >> 8: v & 255 for v in original}
assert (regs[0x153],regs[0x154],regs[0x159],regs[0x15a]) == (0,2,0,1), 'Unexpected installed clock profile'
assert (regs[0x13f],regs[0x13a],regs[0x13b]) == (0x0d,2,0x58)
external = [((v>>8)<<8) | {0x147:0x0a,0x154:4}.get(v>>8,v&255) for v in original]
xc._Config[lmk['compatible']][500.0] = external
(RUN/'LMK-external20MHz.txt').write_text(''.join(f'R{v>>8}\t0x{v:06X}\n' for v in external))
class SPI:
 def __init__(self):self.fd=os.open(str(lmk['spi_device']),os.O_RDWR)
 def xfer(self,values):
  tx=(ctypes.c_ubyte*len(values))(*values);rx=(ctypes.c_ubyte*len(values))()
  tr=struct.pack('=QQIIHBBBBH',ctypes.addressof(tx),ctypes.addressof(rx),len(values),100000,0,8,0,0,0,0)
  fcntl.ioctl(self.fd,0x40206b00,tr)
  return list(rx)
 def write(self,a,v):self.xfer([a>>8,a&255,v])
 def read(self,a):return self.xfer([0x80|(a>>8),a&255,0])[-1]
 def close(self):os.close(self.fd)
def status():
 s=SPI()
 try:
  # LD2 is physically routed to SPI MISO. LD1 monitors PLL2 so its lock status is valid.
  s.write(0x15f,0x13);s.write(0x16e,0x3b)
  time.sleep(.02)
  d={hex(a):s.read(a) for a in [3,4,5,0x147,0x153,0x154,0x182,0x183,0x184]}
  assert d['0x3']==6 and d['0x4']==0xd0,'LMK readback identity failed'
  return d
 finally:
  s.write(0x15f,regs[0x15f]);s.write(0x16e,regs[0x16e]);s.close()

print('Loading MTS overlay with external reference…', flush=True)
try:
    ol = mtsOverlay('mts.bit')
    ol.dac_enable.off()
    for attempt in range(15):
        clock_status = status()
        if clock_status['0x182'] & 2 and clock_status['0x183'] & 2: break
        time.sleep(1)
    assert clock_status['0x147']==0x0a and clock_status['0x154']==4
    assert clock_status['0x184'] & 8 and not clock_status['0x184'] & 0x10
    assert clock_status['0x182'] & 2 and clock_status['0x183'] & 2, 'LMK PLL lock failed'
    ol.verify_clock_tree()
except Exception:
    if ol is not None: ol.dac_enable.off()
    xc._write_LMK_regs(original,lmk)
    raise
print('CLKin0 selected; PLL1, PLL2 and PL clock locked.')
metrics['clock_readback'] = clock_status

ol.init_tile_sync()
ol.sync_tiles()

import xrfdc
tile=ol.xrfdc.dac_tiles[0]
block=tile.blocks[0]
old=dict(block.MixerSettings)
print("DAC0",old,block.BlockStatus,flush=True)
try:
 mix=dict(old,Freq=20.,PhaseOffset=0.,EventSource=xrfdc.EVNT_SRC_TILE,MixerMode=xrfdc.MIXER_MODE_C2R,MixerType=xrfdc.MIXER_TYPE_FINE,FineMixerScale=xrfdc.MIXER_SCALE_1P0)
 block.MixerSettings=mix
 block.UpdateEvent(xrfdc.EVENT_MIXER)
 print("programmed",block.MixerSettings,flush=True)
 current=xrfdc._ffi.new('unsigned int *'); block._call_function_implicit('GetOutputCurr',current); old_current=int(current[0])
 print("Starting DAC current",old_current,flush=True)
 assert 2250<=old_current<=40500
 block.SetDACVOP(max(32000,old_current))
 block._call_function_implicit('GetOutputCurr',current); print('Boosted DAC current',current[0],flush=True)
 ol.dac_player[:]=np.int16(22000)
 ol.dac_enable.on()
 print("DAC enabled",flush=True)
 for _ in range(600):
  if Path("/tmp/stop-boosted-20MHz-hKZeqv").exists():break
  time.sleep(1)
finally:
 ol.dac_enable.off();ol.dac_player[:]=0
 if 'old_current' in globals() and 2250<=old_current<=40500:block.SetDACVOP(old_current)
 block.MixerSettings=old
 if old['EventSource']==xrfdc.EVNT_SRC_TILE:block.UpdateEvent(xrfdc.EVENT_MIXER)
 print("DAC disabled",flush=True)
