// Source-domain acquisition, frame storage and framing. All ports use clk.
// RFDC does not support backpressure: any mismatch or exhausted storage faults.
module coherent_rx_core #(
    parameter integer SAMPLES_PER_FRAME=4096, FIFO_DEPTH=16384,
    parameter integer DECIMATION=20, SETTLE_OUTPUTS=8
)(
    input wire clk, resetn,
    input wire [63:0] adc_data,
    input wire [3:0] adc_valid,
    input wire arm, stop, clear, software_fault, test_pattern,
    input wire [31:0] node_id, config_id, rate_num, rate_den, channel_mask, flags,
    input wire [63:0] epoch_id,
    output reg running, stopped,
    output reg [2:0] fault,
    output reg [31:0] high_water,
    output reg [63:0] source_count, frames_emitted,
    output wire [63:0] m_axis_tdata,
    output wire [7:0] m_axis_tkeep,
    output wire m_axis_tvalid, m_axis_tlast,
    input wire m_axis_tready
);
    localparam PTR_W=$clog2(FIFO_DEPTH);
    localparam COUNT_W=$clog2(FIFO_DEPTH+1);
    (* ram_style="block" *) reg [63:0] memory[0:FIFO_DEPTH-1];
    reg [PTR_W-1:0] wp,rp;
    reg [COUNT_W-1:0] used;
    reg collecting, stop_pending, transmitting, payload_phase;
    reg [2:0] header_word;
    reg [$clog2(SAMPLES_PER_FRAME)-1:0] payload_word, frame_input_word;
    reg [63:0] sequence_number, first_sample;
    reg [31:0] epoch_flags;
    reg [63:0] payload_buffer;
    reg payload_valid, read_pending;
    reg [7:0] settle;
    reg [$clog2(DECIMATION)-1:0] test_divider;
    wire filtered_valid;
    wire [63:0] filtered_data;
    wire input_aligned = (&adc_valid);
    cic_decimator #(.RATE(DECIMATION)) filter (
        .clk(clk),.resetn(resetn),.clear(arm || clear),
        .input_valid(collecting && input_aligned && !test_pattern),
        .input_data(adc_data),.output_valid(filtered_valid),.output_data(filtered_data));
    wire new_sample = collecting && (test_pattern ? test_divider==$clog2(DECIMATION)'(DECIMATION-1) : filtered_valid);
    wire retain_sample = new_sample && settle==0;
    wire active_fault = software_fault || (!test_pattern && collecting && !input_aligned) ||
                        (retain_sample && used==COUNT_W'(FIFO_DEPTH));
    wire push = retain_sample && !active_fault && fault==0;
    wire read_issue = transmitting && payload_phase && !payload_valid && !read_pending && used!=0;
    wire handshake = m_axis_tvalid && m_axis_tready;
    wire last_handshake = handshake && m_axis_tlast;
    reg [63:0] header_data;
    always @* begin
        case(header_word)
            0: header_data={16'd64,16'd1,32'h31585243};
            1: header_data={epoch_flags,node_id};
            2: header_data=epoch_id;
            3: header_data=sequence_number;
            4: header_data=first_sample;
            5: header_data={channel_mask,32'(SAMPLES_PER_FRAME)};
            6: header_data={rate_den,rate_num};
            7: header_data={config_id,32'(SAMPLES_PER_FRAME*8)};
            default: header_data=0;
        endcase
    end
    assign m_axis_tdata = payload_phase ? payload_buffer : header_data;
    assign m_axis_tvalid = transmitting && (!payload_phase || payload_valid);
    assign m_axis_tlast = payload_phase && payload_word==$clog2(SAMPLES_PER_FRAME)'(SAMPLES_PER_FRAME-1);
    assign m_axis_tkeep = 8'hff;
    always @(posedge clk) begin
        if(!resetn || (clear && !running) || (arm && !running && fault==0)) begin
            wp<=0; rp<=0; used<=0; high_water<=0; source_count<=0; frames_emitted<=0;
            fault<=0; running<=resetn && arm; stopped<=!(resetn && arm);
            collecting<=resetn && arm; stop_pending<=0; transmitting<=0;
            payload_phase<=0; header_word<=0; payload_word<=0; frame_input_word<=0;
            sequence_number<=0; first_sample<=0; payload_valid<=0; read_pending<=0;
            settle<=8'(SETTLE_OUTPUTS); test_divider<=0;
            epoch_flags<=(flags & 32'd1) | (test_pattern ? 32'd16 : 32'd0);
        end else begin
            if(stop && running) stop_pending<=1;
            if(collecting) begin
                if(test_divider==$clog2(DECIMATION)'(DECIMATION-1)) test_divider<=0;
                else test_divider<=test_divider+1'b1;
            end
            if(new_sample && settle!=0) settle<=settle-1'b1;
            if(push) begin
                if(test_pattern)
                    memory[wp]<={~source_count[15:0],source_count[15:0],~source_count[15:0],source_count[15:0]};
                else memory[wp]<=filtered_data;
                wp<=wp+1'b1; source_count<=source_count+1'b1;
                if(frame_input_word==$clog2(SAMPLES_PER_FRAME)'(SAMPLES_PER_FRAME-1)) begin
                    frame_input_word<=0;
                    if(stop_pending || stop) collecting<=0;
                end else frame_input_word<=frame_input_word+1'b1;
            end
            // Synchronous BRAM read, one outstanding read with an elastic output.
            if(read_issue) begin
                payload_buffer<=memory[rp]; rp<=rp+1'b1; read_pending<=1;
            end
            if(read_pending) begin payload_valid<=1; read_pending<=0; end
            case({push,read_issue})
                2'b10: used<=used+1'b1;
                2'b01: used<=used-1'b1;
                default: used<=used;
            endcase
            if(32'(used)>high_water) high_water<=32'(used);
            // Only start complete frames. A fault cannot create a valid short frame.
            if(!transmitting && used>=COUNT_W'(SAMPLES_PER_FRAME) && fault==0) begin
                transmitting<=1; payload_phase<=0; header_word<=0; payload_word<=0;
            end
            if(handshake) begin
                if(!payload_phase) begin
                    if(header_word==7) payload_phase<=1;
                    else header_word<=header_word+1'b1;
                end else begin
                    payload_valid<=0;
                    if(last_handshake) begin
                        transmitting<=0; payload_phase<=0;
                        sequence_number<=sequence_number+1'b1;
                        first_sample<=first_sample+64'(SAMPLES_PER_FRAME);
                        frames_emitted<=frames_emitted+1'b1;
                    end else payload_word<=payload_word+1'b1;
                end
            end
            if(!collecting && !transmitting && used==0 && !payload_valid && !read_pending && fault==0) begin
                running<=0; stopped<=1;
            end
            if(active_fault && running) begin
                if(retain_sample && used==COUNT_W'(FIFO_DEPTH)) fault[0]<=1;
                if(!test_pattern && collecting && !input_aligned) fault[1]<=1;
                if(software_fault) fault[2]<=1;
                // Preserve any outstanding AXIS beat and finish only the already
                // started (fully buffered) frame. No new frame starts when faulted.
                collecting<=0;
                running<=0; stopped<=0;
            end
        end
    end
endmodule
