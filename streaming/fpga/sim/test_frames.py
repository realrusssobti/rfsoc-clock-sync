#!/usr/bin/env python3
"""Validate actual production-sized RTL output using the documented wire layout."""
import struct
import subprocess
import tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    subprocess.run(['iverilog','-g2012','-s','tb_frames','-o',str(tmp/'sim'),
                    *map(str, sorted((ROOT/'rtl').glob('*.sv'))),str(ROOT/'sim/tb_frames.sv')],check=True)
    subprocess.run(['vvp',str(tmp/'sim'),'+output='+str(tmp/'frames.bin')],check=True)
    data = (tmp/'frames.bin').read_bytes()
    assert len(data) == 2*(64+4096*8)
    for frame in range(2):
        chunk = data[frame*32832:(frame+1)*32832]
        header = struct.unpack('<IHHIIQQQIIIIII',chunk[:64])
        assert header == (0x31585243,1,64,1,17,123,frame,frame*4096,4096,3,5000000,1,32768,42),header
        for i, iq in enumerate(struct.iter_unpack('<4H',chunk[64:])):
            n = frame*4096+i
            assert iq == (n & 65535, (~n)&65535,n&65535,(~n)&65535), (n,iq)
print('PASS production CRX wire format and every interleaved I/Q sample')
