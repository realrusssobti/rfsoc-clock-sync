# Changes to the pinned reference design. Keep clock and converter hierarchy
# names so bring-up can retain the already tested LMK/LMX and MTS sequence.
proc crx_rewire {pin source} {
    set p [get_bd_pins $pin]
    set n [get_bd_nets -quiet -of_objects $p]
    if {[llength $n]} {disconnect_bd_net $n $p}
    connect_bd_net [get_bd_pins $source] $p
}
set rf [get_bd_cells usp_rf_data_converter_1]
# Two dual ADC tiles. I/Q appears on separate 16-bit RFDC streams.
# All datapaths sharing each selected tile clock need a consistent fabric rate.
set rfprops {}
foreach tile {0 2} {
    lappend rfprops CONFIG.ADC${tile}_Fabric_Freq 100.000
    foreach block {0 1 2 3} {
        lappend rfprops CONFIG.ADC_Data_Width${tile}${block} 1
        lappend rfprops CONFIG.ADC_Decimation_Mode${tile}${block} 40
    }
    lappend rfprops CONFIG.ADC_Data_Type${tile}0 1
    lappend rfprops CONFIG.ADC_Mixer_Mode${tile}0 0
    lappend rfprops CONFIG.ADC_Mixer_Type${tile}0 2
}
set_property -dict $rfprops $rf
# RFDC customization clears MTS when the datapath rate/format changes.
# Restore it after those changes, and fail rather than building without SYSREF.
set_property -dict [list CONFIG.ADC0_Multi_Tile_Sync true CONFIG.ADC2_Multi_Tile_Sync true] $rf
foreach tile {0 2} {
    if {![get_property CONFIG.ADC${tile}_Multi_Tile_Sync $rf]} {
        error "RFDC ADC tile $tile MTS was not retained"
    }
}
if {[llength [get_bd_pins -quiet $rf/user_sysref_adc]] != 1} {
    error "RFDC ADC SYSREF input is unavailable"
}
# Add 100 MHz from the same MTS MMCM; leave DAC 500 MHz and PS paths intact.
set_property -dict [list CONFIG.CLKOUT3_USED true CONFIG.CLKOUT3_REQUESTED_OUT_FREQ 100.000 CONFIG.NUM_OUT_CLKS 3] [get_bd_cells clocktreeMTS/MTSclkwiz]
current_bd_instance clocktreeMTS
create_bd_pin -dir O -type clk clkRX
create_bd_pin -dir O -type rst rx_aresetn
create_bd_pin -dir O UserSYSREF_RX
create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset:5.0 RXreset
connect_bd_net [get_bd_pins MTSclkwiz/clk_out3] [get_bd_pins clkRX] [get_bd_pins RXreset/slowest_sync_clk]
connect_bd_net [get_bd_pins MTSclkwiz/locked] [get_bd_pins RXreset/dcm_locked]
connect_bd_net [get_bd_pins s_axi_aresetn] [get_bd_pins RXreset/ext_reset_in]
connect_bd_net [get_bd_pins RXreset/peripheral_aresetn] [get_bd_pins rx_aresetn]
create_bd_cell -type ip -vlnv xilinx.com:ip:xpm_cdc_gen:1.0 synchronizeSYSREF_RX
set_property -dict [list CONFIG.CDC_TYPE xpm_cdc_single CONFIG.DEST_SYNC_FF 2 CONFIG.INIT_SYNC_FF true CONFIG.WIDTH 1] [get_bd_cells synchronizeSYSREF_RX]
connect_bd_net [get_bd_pins BUFG_PL_CLK/BUFG_O] [get_bd_pins synchronizeSYSREF_RX/src_clk]
connect_bd_net [get_bd_pins PL_SYSREF] [get_bd_pins synchronizeSYSREF_RX/src_in]
connect_bd_net [get_bd_pins clkRX] [get_bd_pins synchronizeSYSREF_RX/dest_clk]
connect_bd_net [get_bd_pins synchronizeSYSREF_RX/dest_out] [get_bd_pins UserSYSREF_RX]
current_bd_instance /
foreach tile {0 2} {
    crx_rewire usp_rf_data_converter_1/m${tile}_axis_aclk clocktreeMTS/clkRX
    crx_rewire usp_rf_data_converter_1/m${tile}_axis_aresetn clocktreeMTS/rx_aresetn
}
crx_rewire usp_rf_data_converter_1/user_sysref_adc clocktreeMTS/UserSYSREF_RX
# Preserve old memories/PL-DDR as inert diagnostics, not part of streaming.
foreach cap {hier_adc0_cap hier_adc1_cap hier_adc2_cap} {
    crx_rewire $cap/aclk clocktreeMTS/clkRX
    # Only the ingress side changes clock; snapshot memory/AXI retain theirs.
    current_bd_instance $cap
    create_bd_pin -dir I -type rst rx_aresetn
    crx_rewire axis_clock_converter_0/s_axis_aresetn rx_aresetn
    crx_rewire axis_dwidth_converter_0/aresetn rx_aresetn
    current_bd_instance /
    connect_bd_net [get_bd_pins clocktreeMTS/rx_aresetn] [get_bd_pins $cap/rx_aresetn]
    set_property CONFIG.S_TDATA_NUM_BYTES 2 [get_bd_cells $cap/axis_dwidth_converter_0]
}
crx_rewire deepCapture/s_axis_aclk clocktreeMTS/clkRX
set_property CONFIG.S_TDATA_NUM_BYTES 2 [get_bd_cells deepCapture/axis_dwidth_converter_0]
create_bd_cell -type module -reference coherent_rx coherent_rx_0
connect_bd_net [get_bd_pins clocktreeMTS/clkRX] [get_bd_pins coherent_rx_0/clk]
connect_bd_net [get_bd_pins clocktreeMTS/rx_aresetn] [get_bd_pins coherent_rx_0/resetn]
foreach {tile cap stream} {0 hier_adc0_cap S0I 2 hier_adc2_cap S1I} {
    set oldnet [get_bd_intf_nets -of_objects [get_bd_intf_pins $cap/S_AXIS]]
    delete_bd_objs $oldnet
    connect_bd_intf_net [get_bd_intf_pins usp_rf_data_converter_1/m${tile}0_axis] [get_bd_intf_pins coherent_rx_0/$stream]
    create_bd_cell -type module -reference crx_idle_axis idle_adc${tile}
    connect_bd_net [get_bd_pins clocktreeMTS/clkRX] [get_bd_pins idle_adc${tile}/clk]
    connect_bd_net [get_bd_pins clocktreeMTS/rx_aresetn] [get_bd_pins idle_adc${tile}/resetn]
    connect_bd_intf_net [get_bd_intf_pins idle_adc${tile}/M_AXIS] [get_bd_intf_pins $cap/S_AXIS]
}
connect_bd_intf_net [get_bd_intf_pins usp_rf_data_converter_1/m01_axis] [get_bd_intf_pins coherent_rx_0/S0Q]
connect_bd_intf_net [get_bd_intf_pins usp_rf_data_converter_1/m21_axis] [get_bd_intf_pins coherent_rx_0/S1Q]
# PS control interconnect performs CDC for the 100 MHz reference-derived CSR.
set_property CONFIG.NUM_MI 9 [get_bd_cells control_interconnect]
create_bd_cell -type ip -vlnv xilinx.com:ip:axi_dma:7.1 coherent_rx_dma
set_property -dict [list CONFIG.c_include_mm2s 0 CONFIG.c_include_s2mm 1 CONFIG.c_include_sg 1 \
    CONFIG.c_addr_width 40 CONFIG.c_m_axi_s2mm_data_width 64 CONFIG.c_s_axis_s2mm_tdata_width 64 \
    CONFIG.c_sg_length_width 26 CONFIG.c_sg_include_stscntrl_strm 0 CONFIG.c_s2mm_burst_size 16 \
    ] [get_bd_cells coherent_rx_dma]
connect_bd_intf_net [get_bd_intf_pins control_interconnect/M07_AXI] [get_bd_intf_pins coherent_rx_0/S_AXI]
connect_bd_intf_net [get_bd_intf_pins control_interconnect/M08_AXI] [get_bd_intf_pins coherent_rx_dma/S_AXI_LITE]
foreach pin {control_interconnect/M07_ACLK control_interconnect/M08_ACLK coherent_rx_dma/s_axi_lite_aclk coherent_rx_dma/m_axi_s2mm_aclk coherent_rx_dma/m_axi_sg_aclk} {
    connect_bd_net [get_bd_pins clocktreeMTS/clkRX] [get_bd_pins $pin]
}
# Keep every DMA clock/reset in the RX domain. The control interconnect
# performs the PS-to-RX AXI-Lite crossing on both M07 and M08.
foreach pin {control_interconnect/M07_ARESETN control_interconnect/M08_ARESETN coherent_rx_dma/axi_resetn} {
    connect_bd_net [get_bd_pins clocktreeMTS/rx_aresetn] [get_bd_pins $pin]
}
connect_bd_intf_net [get_bd_intf_pins coherent_rx_0/M_AXIS] [get_bd_intf_pins coherent_rx_dma/S_AXIS_S2MM]
# Non-coherent PS DDR path. Linux DMA API owns allocation/cache maintenance.
set_property -dict [list CONFIG.PSU__USE__S_AXI_GP2 1 CONFIG.PSU__SAXIGP2__DATA_WIDTH 128] [get_bd_cells zynq_ultra_ps_e_0]
create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect:1.0 coherent_rx_memory
set_property -dict [list CONFIG.NUM_SI 2 CONFIG.NUM_MI 1] [get_bd_cells coherent_rx_memory]
connect_bd_intf_net [get_bd_intf_pins coherent_rx_dma/M_AXI_S2MM] [get_bd_intf_pins coherent_rx_memory/S00_AXI]
connect_bd_intf_net [get_bd_intf_pins coherent_rx_dma/M_AXI_SG] [get_bd_intf_pins coherent_rx_memory/S01_AXI]
connect_bd_intf_net [get_bd_intf_pins coherent_rx_memory/M00_AXI] [get_bd_intf_pins zynq_ultra_ps_e_0/S_AXI_HP0_FPD]
connect_bd_net [get_bd_pins clocktreeMTS/clkRX] [get_bd_pins coherent_rx_memory/aclk] [get_bd_pins zynq_ultra_ps_e_0/saxihp0_fpd_aclk]
connect_bd_net [get_bd_pins clocktreeMTS/rx_aresetn] [get_bd_pins coherent_rx_memory/aresetn]
set_property CONFIG.NUM_PORTS 5 [get_bd_cells xlconcat_0]
connect_bd_net [get_bd_pins coherent_rx_dma/s2mm_introut] [get_bd_pins xlconcat_0/In4]
set crx_csr_seg [get_bd_addr_segs -of_objects [get_bd_intf_pins coherent_rx_0/S_AXI]]
if {[llength $crx_csr_seg] != 1} {error "Expected one coherent_rx AXI-Lite register segment"}
assign_bd_address -offset 0x80060000 -range 0x00010000 -target_address_space [get_bd_addr_spaces zynq_ultra_ps_e_0/Data] $crx_csr_seg -force
assign_bd_address -offset 0x80070000 -range 0x00010000 -target_address_space [get_bd_addr_spaces zynq_ultra_ps_e_0/Data] [get_bd_addr_segs coherent_rx_dma/S_AXI_LITE/Reg] -force
assign_bd_address -target_address_space [get_bd_addr_spaces coherent_rx_dma/Data_S2MM]
assign_bd_address -target_address_space [get_bd_addr_spaces coherent_rx_dma/Data_SG]
# Fail if the configured RFDC layout is not the required 1-word separate-I/Q mode.
validate_bd_design
foreach port {m00_axis m01_axis m20_axis m21_axis} {
    set nbytes [get_property CONFIG.TDATA_NUM_BYTES [get_bd_intf_pins usp_rf_data_converter_1/$port]]
    if {$nbytes != 2} {error "RFDC $port is $nbytes bytes; expected one 16-bit sample. Do not truncate."}
}
# These are propagated read-only parameters in Vivado 2022.1. Verify the
# clock/reset connections inferred the required values instead of forcing them.
if {[get_property CONFIG.FREQ_HZ [get_bd_pins clocktreeMTS/MTSclkwiz/clk_out3]] != 100000000} {
    error "RX clock must be 100 MHz"
}
if {[get_property CONFIG.C_EXT_RESET_HIGH [get_bd_cells clocktreeMTS/RXreset]] != 0} {
    error "RX reset controller must accept active-low external reset"
}
if {[get_property CONFIG.c_prmry_is_aclk_async [get_bd_cells coherent_rx_dma]] != 0} {
    error "Streaming DMA clocks must share the RX domain"
}
