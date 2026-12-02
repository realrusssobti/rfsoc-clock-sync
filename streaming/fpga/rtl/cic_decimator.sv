// Five-stage CIC, R=20, M=1. Identical arithmetic and phase for all IQ lanes.
// Integrators wrap at WIDTH bits; this is intentional CIC modulo arithmetic.
module cic_decimator #(
    parameter integer LANES=4, RATE=20, STAGES=5, WIDTH=40, SHIFT=22
)(
    input wire clk, resetn, clear, input_valid,
    input wire [LANES*16-1:0] input_data,
    output reg output_valid,
    output reg [LANES*16-1:0] output_data
);
    reg signed [WIDTH-1:0] integ [0:LANES-1][0:STAGES-1];
    reg signed [WIDTH-1:0] comb [0:LANES-1][0:STAGES-1];
    reg [$clog2(RATE)-1:0] phase;
    reg signed [WIDTH-1:0] value, previous;
    reg signed [WIDTH-1:0] scaled;
    integer l,s;
    always @(posedge clk) begin
        output_valid <= 0;
        if (!resetn || clear) begin
            phase <= 0; output_data <= 0;
            for(l=0;l<LANES;l=l+1) for(s=0;s<STAGES;s=s+1) begin
                integ[l][s] <= 0; comb[l][s] <= 0;
            end
        end else if(input_valid) begin
            for(l=0;l<LANES;l=l+1) begin
                integ[l][0] <= integ[l][0] + {{(WIDTH-16){input_data[l*16+15]}},input_data[l*16+:16]};
                for(s=1;s<STAGES;s=s+1) integ[l][s] <= integ[l][s]+integ[l][s-1];
            end
            if(phase == $clog2(RATE)'(RATE-1)) begin
                phase <= 0; output_valid <= 1;
                for(l=0;l<LANES;l=l+1) begin
                    value=integ[l][STAGES-1];
                    for(s=0;s<STAGES;s=s+1) begin
                        previous=value; value=value-comb[l][s]; comb[l][s]<=previous;
                    end
                    // Fixed 2^-SHIFT gain, arithmetic truncation (not wrap).
                    scaled=value >>> SHIFT;
                    if(scaled>32767) output_data[l*16+:16]<=16'h7fff;
                    else if(scaled< -32768) output_data[l*16+:16]<=16'h8000;
                    else output_data[l*16+:16]<=scaled[15:0];
                end
            end else phase <= phase + 1'b1;
        end
    end
endmodule
