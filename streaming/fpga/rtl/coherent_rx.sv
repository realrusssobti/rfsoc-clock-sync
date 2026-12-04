// One clock domain for converter inputs, CSR, FIFO and stream output.
// Vivado integration supplies AXI clock converters for the PS buses.
module coherent_rx #(
    parameter integer SAMPLES_PER_FRAME=4096, FIFO_DEPTH=16384
)(
    (* X_INTERFACE_PARAMETER="ASSOCIATED_BUSIF S_AXI:M_AXIS:S0I:S0Q:S1I:S1Q, ASSOCIATED_RESET resetn, FREQ_HZ 100000000" *)
    (* X_INTERFACE_INFO="xilinx.com:signal:clock:1.0 clk CLK" *) input wire clk,
    (* X_INTERFACE_PARAMETER="POLARITY ACTIVE_LOW" *)
    (* X_INTERFACE_INFO="xilinx.com:signal:reset:1.0 resetn RST" *) input wire resetn,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S0I TDATA" *) input wire [15:0] s0i_tdata,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S0I TVALID" *) input wire s0i_tvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S0I TREADY" *) output wire s0i_tready,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S0Q TDATA" *) input wire [15:0] s0q_tdata,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S0Q TVALID" *) input wire s0q_tvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S0Q TREADY" *) output wire s0q_tready,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S1I TDATA" *) input wire [15:0] s1i_tdata,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S1I TVALID" *) input wire s1i_tvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S1I TREADY" *) output wire s1i_tready,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S1Q TDATA" *) input wire [15:0] s1q_tdata,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S1Q TVALID" *) input wire s1q_tvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 S1Q TREADY" *) output wire s1q_tready,
    (* X_INTERFACE_PARAMETER="PROTOCOL AXI4LITE, ADDR_WIDTH 8, DATA_WIDTH 32, READ_WRITE_MODE READ_WRITE" *)
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI AWADDR" *) input wire [7:0] s_axi_awaddr,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI AWVALID" *) input wire s_axi_awvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI AWREADY" *) output wire s_axi_awready,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI WDATA" *) input wire [31:0] s_axi_wdata,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI WSTRB" *) input wire [3:0] s_axi_wstrb,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI WVALID" *) input wire s_axi_wvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI WREADY" *) output wire s_axi_wready,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI BRESP" *) output reg [1:0] s_axi_bresp,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI BVALID" *) output reg s_axi_bvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI BREADY" *) input wire s_axi_bready,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI ARADDR" *) input wire [7:0] s_axi_araddr,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI ARVALID" *) input wire s_axi_arvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI ARREADY" *) output wire s_axi_arready,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI RDATA" *) output reg [31:0] s_axi_rdata,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI RRESP" *) output reg [1:0] s_axi_rresp,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI RVALID" *) output reg s_axi_rvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:aximm:1.0 S_AXI RREADY" *) input wire s_axi_rready,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 M_AXIS TDATA" *) output wire [63:0] m_axis_tdata,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 M_AXIS TKEEP" *) output wire [7:0] m_axis_tkeep,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 M_AXIS TVALID" *) output wire m_axis_tvalid,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 M_AXIS TREADY" *) input wire m_axis_tready,
    (* X_INTERFACE_INFO="xilinx.com:interface:axis:1.0 M_AXIS TLAST" *) output wire m_axis_tlast
);
    reg aw_pending,w_pending;
    reg [7:0] write_addr;
    reg [31:0] write_data;
    reg [3:0] write_strobe;
    reg arm,stop,clear,software_fault,test_pattern;
    reg [31:0] node_id,config_id,rate_num,rate_den,channel_mask,flags;
    reg [63:0] epoch_id;
    wire running,stopped;
    wire [2:0] fault;
    wire [31:0] high_water;
    wire [63:0] source_count,frames_emitted;
    reg [31:0] source_high_latch,frames_high_latch;
    assign {s0i_tready,s0q_tready,s1i_tready,s1q_tready}=4'hf;
    assign s_axi_awready=!aw_pending && !s_axi_bvalid;
    assign s_axi_wready=!w_pending && !s_axi_bvalid;
    assign s_axi_arready=!s_axi_rvalid;
    coherent_rx_core #(.SAMPLES_PER_FRAME(SAMPLES_PER_FRAME),.FIFO_DEPTH(FIFO_DEPTH)) core(
        .clk(clk),.resetn(resetn),
        .adc_data({s1q_tdata,s1i_tdata,s0q_tdata,s0i_tdata}),
        .adc_valid({s1q_tvalid,s1i_tvalid,s0q_tvalid,s0i_tvalid}),
        .arm(arm),.stop(stop),.clear(clear),.software_fault(software_fault),.test_pattern(test_pattern),
        .node_id(node_id),.config_id(config_id),.rate_num(rate_num),.rate_den(rate_den),
        .channel_mask(channel_mask),.flags(flags),.epoch_id(epoch_id),
        .running(running),.stopped(stopped),.fault(fault),.high_water(high_water),
        .source_count(source_count),.frames_emitted(frames_emitted),
        .m_axis_tdata(m_axis_tdata),.m_axis_tkeep(m_axis_tkeep),.m_axis_tvalid(m_axis_tvalid),
        .m_axis_tready(m_axis_tready),.m_axis_tlast(m_axis_tlast));
    always @(posedge clk) begin
        arm<=0;stop<=0;clear<=0;software_fault<=0;
        if(!resetn) begin
            aw_pending<=0;w_pending<=0;s_axi_bvalid<=0;s_axi_bresp<=0;
            s_axi_rvalid<=0;s_axi_rresp<=0;s_axi_rdata<=0;
            node_id<=0;config_id<=0;epoch_id<=0;rate_num<=5000000;rate_den<=1;
            channel_mask<=3;flags<=0;test_pattern<=0;source_high_latch<=0;frames_high_latch<=0;
        end else begin
            if(fault!=0) flags<=0;
            if(s_axi_awvalid && s_axi_awready) begin write_addr<=s_axi_awaddr;aw_pending<=1;end
            if(s_axi_wvalid && s_axi_wready) begin write_data<=s_axi_wdata;write_strobe<=s_axi_wstrb;w_pending<=1;end
            if(s_axi_bvalid && s_axi_bready) s_axi_bvalid<=0;
            if(aw_pending && w_pending && !s_axi_bvalid) begin
                aw_pending<=0;w_pending<=0;s_axi_bvalid<=1;s_axi_bresp<=0;
                if(write_strobe!=4'hf || write_addr[1:0]!=0) s_axi_bresp<=2;
                else case(write_addr)
                    8'h08: begin
                        if(write_data[2] && !running) clear<=1;
                        // STOP is idempotent, including after a hardware fault.
                        // A fault may clear running before Linux handles its IRQ.
                        else if(write_data[1]) stop<=1;
                        else if(write_data[0] && !running && fault==0 && (flags[0] || write_data[3])) begin
                            arm<=1;test_pattern<=write_data[3];
                        end else s_axi_bresp<=2;
                    end
                    8'h40: software_fault<=write_data[0];
                    default: if(running || fault!=0) s_axi_bresp<=2;
                    else case(write_addr)
                        8'h10: node_id<=write_data;
                        8'h14: config_id<=write_data;
                        8'h18: epoch_id[31:0]<=write_data;
                        8'h1c: epoch_id[63:32]<=write_data;
                        // Fixed hardware sample rate/channel count: fail on misleading metadata.
                        8'h20: if(write_data==5000000) rate_num<=write_data;else s_axi_bresp<=2;
                        8'h24: if(write_data==1) rate_den<=write_data;else s_axi_bresp<=2;
                        8'h28: if(write_data==3) channel_mask<=write_data;else s_axi_bresp<=2;
                        8'h2c: if(write_data!=SAMPLES_PER_FRAME) s_axi_bresp<=2;
                        8'h30: if((write_data & ~32'd1)==0) flags<=write_data;else s_axi_bresp<=2;
                        default:s_axi_bresp<=2;
                    endcase
                endcase
            end
            if(s_axi_rvalid && s_axi_rready) s_axi_rvalid<=0;
            if(s_axi_arvalid && s_axi_arready) begin
                s_axi_rvalid<=1;s_axi_rresp<=0;
                case(s_axi_araddr)
                    8'h00:s_axi_rdata<=32'h43525831;
                    8'h04:s_axi_rdata<=1;
                    8'h08:s_axi_rdata<={28'd0,test_pattern,3'd0};
                    8'h0c:s_axi_rdata<={28'd0,stopped,fault[1],fault[0],running};
                    8'h10:s_axi_rdata<=node_id;
                    8'h14:s_axi_rdata<=config_id;
                    8'h18:s_axi_rdata<=epoch_id[31:0];
                    8'h1c:s_axi_rdata<=epoch_id[63:32];
                    8'h20:s_axi_rdata<=rate_num;
                    8'h24:s_axi_rdata<=rate_den;
                    8'h28:s_axi_rdata<=channel_mask;
                    8'h2c:s_axi_rdata<=SAMPLES_PER_FRAME;
                    8'h30:s_axi_rdata<=flags;
                    8'h34:s_axi_rdata<=high_water;
                    8'h38:begin s_axi_rdata<=source_count[31:0];source_high_latch<=source_count[63:32];end
                    8'h3c:s_axi_rdata<=source_high_latch;
                    8'h44:s_axi_rdata<={29'd0,fault};
                    8'h48:begin s_axi_rdata<=frames_emitted[31:0];frames_high_latch<=frames_emitted[63:32];end
                    8'h4c:s_axi_rdata<=frames_high_latch;
                    default:begin s_axi_rdata<=0;s_axi_rresp<=2;end
                endcase
            end
        end
    end
endmodule
