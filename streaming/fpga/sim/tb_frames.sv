`timescale 1ns/1ps
// Actual production frame dimensions, deterministic intermittent backpressure.
module tb_frames;
 parameter integer PATTERN=1;
 reg [63:0] adc_data=0;
 integer input_counter=0;
 reg clk=0;always #5 clk=~clk;
 reg resetn=0,arm=0,stop=0,ready=1;
 wire running,stopped,tvalid,tlast;
 wire[2:0] fault;
 wire[31:0] water;
 wire[63:0] count,frames,tdata;
 wire[7:0] keep;
 coherent_rx_core dut(.clk(clk),.resetn(resetn),.adc_data(adc_data),.adc_valid(4'hf),
 .arm(arm),.stop(stop),.clear(1'b0),.software_fault(1'b0),.test_pattern(1'(PATTERN)),
 .node_id(32'd1),.config_id(32'd42),.rate_num(32'd5000000),.rate_den(32'd1),.channel_mask(32'd3),.flags(32'd1),.epoch_id(64'd123),
 .running(running),.stopped(stopped),.fault(fault),.high_water(water),.source_count(count),.frames_emitted(frames),
 .m_axis_tdata(tdata),.m_axis_tkeep(keep),.m_axis_tvalid(tvalid),.m_axis_tlast(tlast),.m_axis_tready(ready));
 integer f,trace,b,cycles=0;
 reg[1023:0] path,tracepath;
 always @(posedge clk)begin
   cycles=cycles+1;
   if(cycles>300000)$fatal(1,"timeout");
   if(!PATTERN && dut.filter.input_valid)$fwrite(trace,"%h\n",adc_data);
   if(tvalid&&ready)for(b=0;b<8;b=b+1)$fwrite(f,"%c",tdata[b*8+:8]);
   if(fault!=0)$fatal(1,"unexpected fault");
 end
 always @(negedge clk)begin
   ready=(cycles%101>9);
   if(dut.collecting)begin
     adc_data={16'(input_counter*7),16'(input_counter*5),16'(input_counter*3),16'(input_counter)};
     input_counter=input_counter+1;
   end
 end
 initial begin
   if(!$value$plusargs("output=%s",path))path="frames.bin";
   if(!$value$plusargs("trace=%s",tracepath))tracepath="source.hex";
   if(!PATTERN)trace=$fopen(tracepath,"w");
   f=$fopen(path,"wb");if(f==0)$fatal(1,"open output");
   repeat(4)@(negedge clk);resetn=1;@(negedge clk);arm=1;@(negedge clk);arm=0;
   wait(count>4200);@(negedge clk);stop=1;@(negedge clk);stop=0;
   wait(stopped);@(negedge clk);$fclose(f);if(!PATTERN)$fclose(trace);
   if(frames!=2 || count!=8192)$fatal(1,"frame count");
   $display("PASS production frames: 8192 samples, two full CRX frames, output stalls");$finish;
 end
endmodule
