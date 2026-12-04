`timescale 1ns/1ps
module tb_csr;
 reg clk=0;always #5 clk=~clk;
 reg resetn=0;
 reg[7:0] awaddr=0,araddr=0;
 reg awvalid=0,wvalid=0,bready=1,arvalid=0,rready=1;
 reg[31:0] wdata=0;
 reg[3:0] wstrb=15;
 wire awready,wready,bvalid,arready,rvalid;
 wire[1:0] bresp,rresp;
 wire[31:0] rdata;
 wire[63:0] tdata;
 wire[7:0] tkeep;
 wire tvalid,tlast;
 reg tready=1;
 coherent_rx #(.SAMPLES_PER_FRAME(8),.FIFO_DEPTH(32)) dut(
 .clk(clk),.resetn(resetn),
 .s0i_tdata(16'd0),.s0q_tdata(16'd0),.s1i_tdata(16'd0),.s1q_tdata(16'd0),
 .s0i_tvalid(1'b1),.s0q_tvalid(1'b1),.s1i_tvalid(1'b1),.s1q_tvalid(1'b1),
 .s_axi_awaddr(awaddr),.s_axi_awvalid(awvalid),.s_axi_awready(awready),
 .s_axi_wdata(wdata),.s_axi_wstrb(wstrb),.s_axi_wvalid(wvalid),.s_axi_wready(wready),
 .s_axi_bresp(bresp),.s_axi_bvalid(bvalid),.s_axi_bready(bready),
 .s_axi_araddr(araddr),.s_axi_arvalid(arvalid),.s_axi_arready(arready),
 .s_axi_rdata(rdata),.s_axi_rresp(rresp),.s_axi_rvalid(rvalid),.s_axi_rready(rready),
 .m_axis_tdata(tdata),.m_axis_tkeep(tkeep),.m_axis_tvalid(tvalid),.m_axis_tready(tready),.m_axis_tlast(tlast));
 task write_reg(input[7:0] addr,input[31:0] data,input[1:0] expected);
 begin
   // Address and data deliberately arrive on different cycles.
   @(negedge clk);awaddr=addr;awvalid=1;
   do @(posedge clk);while(!awready);
   @(negedge clk);awvalid=0;
   repeat(3)@(negedge clk);wdata=data;wvalid=1;
   do @(posedge clk);while(!wready);
   @(negedge clk);wvalid=0;
   do @(posedge clk);while(!bvalid);
   if(bresp!==expected)$fatal(1,"write response %h got %d expected %d",addr,bresp,expected);
   @(negedge clk);
 end endtask
 task read_reg(input[7:0] addr,input[31:0] expected);
 begin
   @(negedge clk);araddr=addr;arvalid=1;
   do @(posedge clk);while(!arready);
   @(negedge clk);arvalid=0;
   do @(posedge clk);while(!rvalid);
   if(rresp!==0 || rdata!==expected)$fatal(1,"read %h got %h expected %h",addr,rdata,expected);
   @(negedge clk);
 end endtask
 initial begin
   repeat(4)@(negedge clk);resetn=1;
   read_reg(0,32'h43525831);read_reg(12,8);
   write_reg(8,1,2); // no local-sync validity -> cannot start RF capture
   write_reg(32,1000000,2);read_reg(32,5000000); // rate fixed by HDL
   write_reg(48,2,2); // no unwired external-epoch claim
   write_reg(16,42,0);read_reg(16,42);
   wstrb=3;write_reg(16,999,2);wstrb=15;read_reg(16,42);
   write_reg(8,9,0); // transport pattern allowed without RF calibration
   read_reg(12,1);write_reg(16,43,2);read_reg(16,42);
   write_reg(8,10,0); // request STOP, preserving mode
   wait(dut.stopped);read_reg(12,8);read_reg(72,1);read_reg(76,0);
   write_reg(8,10,0); // repeated STOP must not issue AXI SLVERR
   write_reg(8,12,0);read_reg(72,0);
   write_reg(8,9,0);
   write_reg(64,1,0); // asynchronous software fault clears running
   repeat(4)@(negedge clk);
   if(dut.running || dut.fault==0)$fatal(1,"fault did not stop acquisition");
   write_reg(8,10,0); // Linux fault cleanup must be safe after running falls
   write_reg(8,10,0);
   write_reg(8,12,0);
   tready=0; // reproduce a downstream stall that exhausts the source FIFO
   write_reg(8,9,0);
   wait(dut.fault[0]);
   repeat(4)@(negedge clk);
   if(dut.running)$fatal(1,"overflow did not clear running");
   write_reg(8,10,0); // watchdog and release can both request STOP
   write_reg(8,10,0);
   read_reg(68,1);
   $display("PASS CSR: independent AXI address/data, metadata guards, stop/clear");$finish;
 end
 initial begin #200000;$fatal(1,"timeout");end
endmodule
