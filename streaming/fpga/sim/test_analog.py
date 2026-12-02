#!/usr/bin/env python3
"""Verify CIC state continues across actual DMA frame boundaries against FIR math."""
import struct
import subprocess
import tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as tmp:
    tmp=Path(tmp)
    subprocess.run(['iverilog','-g2012','-s','tb_frames','-Ptb_frames.PATTERN=0','-o',str(tmp/'sim'),
                    *map(str, sorted((ROOT/'rtl').glob('*.sv'))),str(ROOT/'sim/tb_frames.sv')],check=True)
    subprocess.run(['vvp',str(tmp/'sim'),'+output='+str(tmp/'frames.bin'),'+trace='+str(tmp/'source.hex')],check=True)
    inputs=[]
    for row in (tmp/'source.hex').read_text().splitlines():
        n=int(row,16)
        inputs.append([((n>>(l*16))&65535) - (65536 if n&(1<<(l*16+15)) else 0) for l in range(4)])
    kernel=[1]
    for _ in range(5):
        out=[0]*(len(kernel)+19)
        for i,k in enumerate(kernel):
            for j in range(20):out[i+j]+=k
        kernel=out
    raw=(tmp/'frames.bin').read_bytes()
    assert len(raw)==65664
    for f in range(2):
        frame=raw[f*32832:(f+1)*32832]
        h=struct.unpack('<IHHIIQQQIIIIII',frame[:64])
        assert h[4]==1 and h[6]==f and h[7]==4096*f
        for i,actual in enumerate(struct.iter_unpack('<4h',frame[64:])):
            # Drop eight filter outputs; registered integrator chain adds five inputs of delay.
            n=(8+f*4096+i+1)*20-1
            expected=tuple(sum(k*inputs[n-5-j][l] for j,k in enumerate(kernel))>>22 for l in range(4))
            assert actual==expected,(f,i,actual,expected)
print('PASS RF-path continuous state: all 8192 filtered samples across DMA frame boundary')
