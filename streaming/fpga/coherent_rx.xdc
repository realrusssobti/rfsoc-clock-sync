# Match the reference design's tightly routed SYSREF capture for new ADC clock.
# All CLKOUTs share one MMCM; do not declare these related clocks asynchronous.
set_max_delay -from [get_pins {mts_i/clocktreeMTS/synchronizeSYSREF_RX/inst/xsingle/syncstages_ff_reg[1]/C}] 1.0
set_max_delay -from [get_pins {mts_i/clocktreeMTS/synchronizeSYSREF_RX/inst/xsingle/src_ff_reg/C}] 1.0
