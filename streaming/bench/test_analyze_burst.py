"""End-to-end measurement check against independent equal-noise receivers."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import numpy as np
from scipy import signal
from coherent_rx.protocol import Frame, END, encode_manifest


class BurstMeasurementTest(unittest.TestCase):
    def test_equal_receivers_measure_three_db_on_disjoint_blocks(self):
        rng = np.random.default_rng(20261203)
        fs = 5000000; frames = 3663; n = frames*4096
        noise = (rng.standard_normal(n, dtype=np.float32)+1j*rng.standard_normal(n, dtype=np.float32))
        taps = signal.firwin(65, 400000, fs=fs).astype(np.float32)
        pilot = signal.oaconvolve(noise, taps, mode='same')*200
        pilot[:fs] = 0; pilot[2*fs:] = 0
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for node, delay in ((1,0),(2,123)):
                path = root/f'{node}.crx'
                m = dict(schema_version=1,node_id=node,epoch_id=node,config_id=42,
                         sample_rate_num=fs,sample_rate_den=1,channel_mask=2,
                         samples_per_frame=4096,sample_format='ci16_le',epoch_mode='independent',
                         distributed_coherence='requires_pilot_calibration')
                with path.open('wb') as f:
                    f.write(encode_manifest(m))
                    for k in range(frames):
                        start=k*4096; positions=np.arange(start,start+4096)
                        source=np.maximum(positions-delay,0)
                        z=pilot[source].astype(complex)
                        z[positions<delay]=0
                        if node==2:z*=np.exp(1j*(.7+2*np.pi*1.2*positions/fs))
                        z+=4*(rng.normal(size=4096)+1j*rng.normal(size=4096))
                        iq=np.column_stack((np.rint(z.real),np.rint(z.imag))).astype('<i2')
                        f.write(Frame(node,1,node,k,start,4096,2,fs,1,16384,42).pack());f.write(iq.tobytes())
                    f.write(Frame(node,END,node,frames,n,0,2,fs,1,0,42).pack())
            run=subprocess.run([sys.executable,str(Path(__file__).with_name('analyze_burst.py')),
                                str(root/'1.crx'),str(root/'2.crx'),str(root/'result')],
                               capture_output=True,text=True,env=os.environ)
            self.assertEqual(run.returncode,0,run.stderr)
            result=json.loads((root/'result/summary.json').read_text())
            self.assertEqual(result['failures'],[])
            self.assertGreater(result['blocks'],40)
            self.assertLess(abs(result['median_gain_over_better_db']-3.0103),.15)
            self.assertLess(result['max_abs_phase_error_deg'],1)
            self.assertGreater(result['min_coherence'],.99)

if __name__=='__main__': unittest.main()
