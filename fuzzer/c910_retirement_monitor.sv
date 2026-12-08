// VCS coverage exclude_file
module precov_monitor (
    input logic clock, reset, valid,
    input logic [63:0] pc,
    input logic [31:0] insn,
    input logic write_valid,
    input logic [4:0] rd,
    input logic [63:0] value
);
    always @(posedge clock) begin
        if (!reset && valid) begin
            if (write_valid === 1'b1 && rd !== 5'b0)
                $display("PRECOV_RETIRE %016h %08h %02h %016h", pc, insn, rd, value);
            else
                $display("PRECOV_RETIRE %016h %08h %02h %016h", pc, insn, 5'b0, 64'b0);
        end
    end
endmodule
