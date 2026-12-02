#!/usr/bin/env python3
"""Compare RTL CIC bit-for-bit with an independent direct FIR convolution.

A five-stage R20 CIC equals five convolved length-20 boxcar kernels,
with five source-clock delays introduced by the registered integrators.
This test exercises wrap-around, sign, lane ordering, decimation phase and reset.
"""
from pathlib import Path
import random
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
R, N, SHIFT = 20, 5, 22
rng = random.Random(20261201)
values = [[rng.randrange(-32768, 32768) for _ in range(4)] for _ in range(1800)]
# Enough full-scale DC to force wide integrator wraparound and verify CIC gain.
values[300:1000] = [[32767, -32768, 12345, -5432] for _ in range(700)]
kernel = [1]
for _ in range(N):
    out = [0] * (len(kernel) + R - 1)
    for i, k in enumerate(kernel):
        for j in range(R):
            out[i+j] += k
    kernel = out
expected = []
for n in range(R-1, len(values), R):
    expected.append([
        max(-32768, min(32767, sum(k * values[n-N-i][lane]
            for i, k in enumerate(kernel) if n-N-i >= 0) >> SHIFT))
        for lane in range(4)])
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    (tmp/'input.hex').write_text(''.join(''.join(f'{v&65535:04x}' for v in reversed(row))+'\n' for row in values))
    (tmp/'tb.sv').write_text(f'''
module tb;
 reg clk=0;always #5 clk=~clk;
 reg resetn=0;reg valid=0;reg[63:0] din;wire ov;wire[63:0] dout;
 reg[63:0] input_mem[0:{len(values)-1}];integer k;
 cic_decimator dut(.clk(clk),.resetn(resetn),.clear(1'b0),.input_valid(valid),.input_data(din),.output_valid(ov),.output_data(dout));
 initial begin
   $readmemh("input.hex",input_mem);
   repeat(3)@(negedge clk);resetn=1;
   for(k=0;k<{len(values)};k=k+1)begin valid=1;din=input_mem[k];@(negedge clk);if(ov)$display("RESULT %h",dout);end
   valid=0;@(negedge clk);$finish;
 end
endmodule
''')
    subprocess.run(['iverilog','-g2012','-s','tb','-o',str(tmp/'sim'),str(ROOT/'rtl/cic_decimator.sv'),str(tmp/'tb.sv')],check=True)
    result = subprocess.run(['vvp',str(tmp/'sim')],cwd=tmp,check=True,text=True,capture_output=True)
    observed = []
    for line in result.stdout.splitlines():
        if line.startswith('RESULT '):
            packed = int(line.split()[1],16)
            observed.append([((packed >> (16*l)) & 65535) - (65536 if packed & (1 << (16*l+15)) else 0) for l in range(4)])
    assert observed == expected, next(((i,a,b) for i,(a,b) in enumerate(zip(observed,expected)) if a!=b), (len(observed),len(expected)))
print(f'PASS CIC: {len(expected)} outputs, four lanes, independent convolution reference')
