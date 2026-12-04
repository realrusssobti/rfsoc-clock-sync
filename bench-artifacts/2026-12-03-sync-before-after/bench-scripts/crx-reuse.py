import sys,os,json,secrets
from pathlib import Path
sys.path.insert(0,'/home/xilinx/crx-stream-db61ea2/streaming')
import control as c

def reuse(args):
 import pynq, xrfdc
 from xrfclk import xrfclk as xc
 old=Path(os.environ['CRX_PRIOR_MANIFEST'])
 m=json.loads(old.read_text())
 assert c.sha256(args.bitstream)==m['hardware']['bitstream_sha256']
 overlay=pynq.Overlay(args.bitstream,download=False)
 csr=pynq.MMIO(c.CSR_BASE,0x1000)
 if not xc.lmk_devices:xc._find_devices()
 assert len(xc.lmk_devices)==1
 monitor=c.LMKMonitor(xc.lmk_devices[0],{w>>8:w&255 for w in c.read_profile(c.HERE/'config/LMK04828_external20_500.txt')})
 initial=monitor.check(sticky=False)
 assert overlay.clocktreeMTS.MTSclkwiz.read(4)==1
 c.check_rfdc(overlay.usp_rf_data_converter_1)
 monitor.clear_sticky()
 m['capture_reuse']={'prior_manifest':str(old),'prior_epoch_id':m['epoch_id'],'mts_rerun':False,'clock_reprogrammed':False,'overlay_downloaded':False,'initial_clock_readback':initial}
 m['epoch_id']=secrets.randbits(64)
 c.program_csr(csr,m)
 Path(args.manifest).write_text(json.dumps(m,indent=2)+'\n')
 return overlay,csr,monitor,m
c.prepare=reuse
c.main()
