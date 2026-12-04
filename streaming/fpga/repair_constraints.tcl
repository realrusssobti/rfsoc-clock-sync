# Replace the pinned upstream XDC with a corrected project-local copy.
# Safe to source after opening an existing project; does not reset any runs.
set crx_old_xdc [get_files -quiet */mts.xdc]
if {[llength $crx_old_xdc] == 0} {
    set crx_old_xdc [get_files -quiet */mts_corrected.xdc]
}
if {[llength $crx_old_xdc] != 1} {error "Expected exactly one upstream mts.xdc"}
set crx_fd [open $crx_old_xdc r]
set crx_xdc_text [read $crx_fd]
close $crx_fd
if {[string first {create_clock -period 2.000 -name PL_CLK} $crx_xdc_text] < 0} {
    error "Unexpected upstream PL_CLK constraint"
}
set crx_xdc_text [string map [list {get_clocks PL_CLK_clk} {get_clocks PL_CLK}] $crx_xdc_text]
# The RFSoC4x2 wrapper has no external reset port.
if {[string first {set_false_path -from [get_ports reset]} $crx_xdc_text] >= 0} {
    set crx_xdc_text [string map [list {set_false_path -from [get_ports reset]} \
        {# No external reset port in the RFSoC4x2 wrapper.}] $crx_xdc_text]
}
set crx_fixed_xdc [file join [get_property DIRECTORY [current_project]] mts_corrected.xdc]
set crx_fd [open $crx_fixed_xdc w]
puts -nonewline $crx_fd $crx_xdc_text
close $crx_fd
remove_files $crx_old_xdc
add_files -fileset constrs_1 -norecurse $crx_fixed_xdc
