# Build inside a fresh work directory; never edits the upstream checkout.
# vivado -mode batch -source build.tcl -tclargs /path/to/RFSoC-MTS [jobs]
set crx_dir [file dirname [file normalize [info script]]]
if {$argc < 1 || $argc > 2} {error "usage: build.tcl upstream_checkout ?jobs?"}
set crx_upstream [file normalize [lindex $argv 0]]
set crx_jobs 8
if {$argc == 2} {set crx_jobs [lindex $argv 1]}
set crx_expected d637aecfae4029a45727017c281440dc9e8948b0
set crx_actual [string trim [exec git -C $crx_upstream rev-parse HEAD]]
if {$crx_actual ne $crx_expected} {error "RFSoC-MTS checkout must be pinned at $crx_expected, got $crx_actual"}
set origin_dir_loc [file join $crx_upstream boards RFSoC4x2 build_mts]
set user_project_name mts
# Upstream interprets global argv. Its actual source paths are set above.
set argc 0
set argv {}
source [file join $origin_dir_loc mts.tcl]
source [file join $crx_dir repair_constraints.tcl]
open_bd_design [get_files mts.bd]
add_files -norecurse [glob [file join $crx_dir rtl *.sv]]
# Vivado 2022.1 module references require a Verilog top. These two modules
# use Verilog-2001 syntax; their processing submodules remain SystemVerilog.
foreach top {coherent_rx crx_idle_axis} {
    set_property FILE_TYPE Verilog [get_files [file join $crx_dir rtl ${top}.sv]]
}
update_compile_order -fileset sources_1
source [file join $crx_dir integrate.tcl]
add_files -fileset constrs_1 -norecurse [file join $crx_dir coherent_rx.xdc]
validate_bd_design
save_bd_design
generate_target all [get_files mts.bd]
set crx_wrapper [make_wrapper -files [get_files mts.bd] -top]
add_files -norecurse $crx_wrapper
set_property top mts_wrapper [current_fileset]
update_compile_order -fileset sources_1
launch_runs impl_1 -to_step write_bitstream -jobs $crx_jobs
wait_on_run impl_1
if {[get_property PROGRESS [get_runs impl_1]] ne "100%"} {error "implementation did not complete"}
open_run impl_1
report_timing_summary -file coherent_rx_timing.rpt -report_unconstrained
if {[get_property SLACK [get_timing_paths -delay_type max -max_paths 1]] < 0} {error "setup timing failed"}
if {[get_property SLACK [get_timing_paths -delay_type min -max_paths 1]] < 0} {error "hold timing failed"}
write_hw_platform -fixed -include_bit -force coherent_rx.xsa
file copy -force [get_property DIRECTORY [get_runs impl_1]]/mts_wrapper.bit coherent_rx.bit
file copy -force [get_property DIRECTORY [current_project]]/mts.gen/sources_1/bd/mts/hw_handoff/mts.hwh coherent_rx.hwh
puts "Built coherent_rx.bit/.hwh/.xsa; inspect timing, CDC, SYSREF capture and board validation before use."
