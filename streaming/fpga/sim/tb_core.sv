`timescale 1ns/1ps
module tb_core;
 reg clk=0;always #5 clk=~clk;
 reg resetn=0,arm=0,stop=0,clear=0,software_fault=0,test_pattern=1,ready=1;
 reg [3:0] valid=15;
 wire running,stopped,outvalid,last;
 wire [2:0] fault;
 wire [31:0] high_water;
 wire [63:0] source_count,frames,data;
 wire [7:0] keep;
 coherent_rx_core #(.SAMPLES_PER_FRAME(8),.FIFO_DEPTH(32),.DECIMATION(2),.SETTLE_OUTPUTS(2)) dut(
 .clk(clk),.resetn(resetn),.adc_data(64'h0004000300020001),.adc_valid(valid),
 .arm(arm),.stop(stop),.clear(clear),.software_fault(software_fault),.test_pattern(test_pattern),
 .node_id(32'd12),.config_id(32'd99),.rate_num(32'd5000000),.rate_den(32'd1),.channel_mask(32'd3),.flags(32'd1),.epoch_id(64'd123),
 .running(running),.stopped(stopped),.fault(fault),.high_water(high_water),.source_count(source_count),.frames_emitted(frames),
 .m_axis_tdata(data),.m_axis_tkeep(keep),.m_axis_tvalid(outvalid),.m_axis_tlast(last),.m_axis_tready(ready));
 integer wordno=0,frame=0,cycles=0;
 reg checking=0,was_stalled=0;
 reg [63:0] stalled_data;
 reg stalled_last;
 integer sample;
 always @(posedge clk) begin
   cycles=cycles+1;
   if(cycles>20000)$fatal(1,"timeout");
   if(checking) begin
     if(was_stalled && fault==0 && (!outvalid || data!==stalled_data || last!==stalled_last)) $fatal(1,"AXIS changed while stalled");
     was_stalled=outvalid && !ready;stalled_data=data;stalled_last=last;
     if(outvalid&&ready) begin
       if(keep!==255)$fatal(1,"keep");
       case(wordno)
        0:if(data!==64'h0040000131585243)$fatal(1,"header magic/version");
        1:if(data!==64'h000000110000000c)$fatal(1,"flags/node");
        2:if(data!==123)$fatal(1,"epoch");
        3:if(data!==frame)$fatal(1,"sequence");
        4:if(data!==frame*8)$fatal(1,"first sample");
        5:if(data!==64'h0000000300000008)$fatal(1,"mask/count");
        6:if(data!==64'h00000001004c4b40)$fatal(1,"rate");
        7:if(data!==64'h0000006300000040)$fatal(1,"config/length");
        default:begin
          sample=frame*8+wordno-8;
          if(data[15:0]!==sample[15:0] || data[31:16]!==~sample[15:0] || data[63:32]!==data[31:0])$fatal(1,"payload discontinuity");
        end
       endcase
       if(last !== (wordno==15))$fatal(1,"TLAST");
       if(last)begin frame=frame+1;wordno=0;end else wordno=wordno+1;
     end
   end else was_stalled=0;
 end
 task tick;begin @(negedge clk);end endtask
 task start;begin tick;arm=1;tick;arm=0;end endtask
 task clr;begin tick;clear=1;tick;clear=0;end endtask
 initial begin
  repeat(4)tick;resetn=1;tick;
  if(!stopped)$fatal(1,"cold reset not stopped");
  checking=1;start;
  // Temporary backpressure; source keeps producing, sample numbering unchanged.
  wait(outvalid);tick;ready=0;repeat(8)tick;ready=1;
  // Stop soon enough not to outrun small test FIFO (real R20 > DMA throughput).
  repeat(5)tick;stop=1;tick;stop=0;
  wait(stopped);tick;
  if(fault!=0 || frame<1 || frames!=frame || source_count!=frame*8 || wordno!=0)$fatal(1,"stop/drain failure");
  checking=0;clr;
  if(fault!=0 || frames!=0 || source_count!=0)$fatal(1,"clear failure");
  // Long stall: fail closed and never silently restart.
  ready=0;start;wait(fault!=0);tick;
  if(fault!=1 || running || stopped)$fatal(1,"overflow semantics");
  stalled_data=data;stalled_last=last;
  repeat(10)begin tick;if(!outvalid || data!==stalled_data || last!==stalled_last)$fatal(1,"fault withdrew stalled AXIS beat");end
  ready=1;wait(!dut.transmitting);repeat(10)tick;
  if(outvalid || frames!=1)$fatal(1,"started another frame after overflow");
  clr;test_pattern=0;valid=15;start;repeat(4)tick;valid=7;tick;tick;
  if(fault!=2 || running)$fatal(1,"channel mismatch not detected");
  clr;valid=15;start;repeat(4)tick;software_fault=1;tick;software_fault=0;tick;
  if(fault!=4 || running)$fatal(1,"lock loss not detected");
  $display("PASS core: frame contract, boundaries, stalled AXIS, drain, overflow, alignment, lock fault");$finish;
 end
endmodule
