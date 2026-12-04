#!/usr/bin/env python3
"""RFSoC4x2 clock/MTS preparation and supervised continuous RX.

Run on the board's PYNQ Python environment. Importing this module does not
load an overlay or touch hardware. No independently started epoch is a UTC
timestamp or proof of cross-board phase synchronization.
"""
import argparse
import ctypes
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import select
import signal
import socket
import struct
import subprocess
import time

HERE = Path(__file__).resolve().parent
CSR_BASE = 0x80060000
CHANNELS = ((0, 0), (2, 0))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def read_profile(path, bits=24):
    values = []
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        value = int(line.split()[-1], 16)
        if not 0 <= value < 1 << bits:
            raise ValueError(f"Invalid clock register: {line}")
        values.append(value)
    if not values:
        raise ValueError("Empty clock profile")
    return values


def validate_config(config):
    if type(config.get("node_id")) is not int or not 0 <= config["node_id"] <= 0xffffffff:
        raise ValueError("node_id must be an unsigned 32-bit integer")
    if config.get("clock_source") != "esp32_disciplined_20mhz":
        raise ValueError("This build requires the ESP32-disciplined 20 MHz input")
    for field in ("rf_center_hz", "nco_frequency_mhz"):
        value = config.get(field)
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
            raise ValueError(f"Invalid {field}")
    if abs(config["nco_frequency_mhz"]) > 2000:
        raise ValueError("Specify the aliased NCO frequency within +/-2 GHz")
    if config.get("nyquist_zone") not in (1, 2):
        raise ValueError("nyquist_zone must be 1 or 2")
    for field in ("channel_labels", "analog_paths"):
        if not isinstance(config.get(field), list) or len(config[field]) != 2 or not all(
            isinstance(x, str) and x for x in config[field]
        ):
            raise ValueError(f"{field} must describe both inputs")
    latency = config.get("adc_target_latency", -1)
    if type(latency) is not int or latency < -1:
        raise ValueError("adc_target_latency must be -1 (measure) or a nonnegative integer")
    return config


class LMKMonitor:
    """Bench-tested LMK MISO routing, kept fixed for the whole epoch.

    Sticky loss flags are cleared once before acquisition, never while running.
    SPI IOC layout is valid on the board's 64-bit Linux ABI.
    """
    def __init__(self, device, registers):
        self.fd = os.open(str(device["spi_device"]), os.O_RDWR)
        self.registers = registers
        self.write(0x15f, 0x13)
        self.write(0x16e, 0x3b)
        time.sleep(0.2)
        if (self.read(3), self.read(4)) != (6, 0xd0):
            self.close()
            raise RuntimeError("LMK SPI readback identity failed")

    def transfer(self, values):
        tx = (ctypes.c_ubyte * len(values))(*values)
        rx = (ctypes.c_ubyte * len(values))()
        transfer = struct.pack("=QQIIHBBBBH", ctypes.addressof(tx), ctypes.addressof(rx),
                               len(values), 100000, 0, 8, 0, 0, 0, 0)
        fcntl.ioctl(self.fd, 0x40206b00, transfer)
        return list(rx)

    def write(self, address, value):
        self.transfer([address >> 8, address & 255, value])

    def read(self, address):
        return self.transfer([0x80 | address >> 8, address & 255, 0])[-1]

    def check(self, sticky=True):
        result = {hex(a): self.read(a) for a in (0x147, 0x153, 0x154, 0x182, 0x183, 0x184)}
        if (result["0x147"], result["0x153"], result["0x154"]) != (0x0a, 0, 4):
            raise RuntimeError("LMK external 20 MHz profile changed")
        if not result["0x184"] & 8 or result["0x184"] & 0x10:
            raise RuntimeError("LMK external reference is missing")
        if any(not result[hex(a)] & 2 or (sticky and result[hex(a)] & 4)
               for a in (0x182, 0x183)):
            raise RuntimeError(f"LMK PLL unlock/sticky loss: {result}")
        return result

    def clear_sticky(self):
        for address in (0x182, 0x183):
            self.write(address, 1)
            self.write(address, 0)

    def close(self):
        if self.fd is not None:
            try:
                self.write(0x15f, self.registers[0x15f])
                self.write(0x16e, self.registers[0x16e])
            finally:
                os.close(self.fd)
                self.fd = None


def synchronize_mixers(rfdc, xrfdc, frequency_mhz, sleep=time.sleep):
    """AMD PG269 Use Case 1: simultaneous LOCAL updates with AC-coupled SYSREF."""
    symbol = "XRFdc_MTS_Sysref_Config"
    if not hasattr(xrfdc._lib, symbol):
        # The upstream MTS PYNQ patch does not declare this existing driver API.
        xrfdc._ffi.cdef("u32 XRFdc_MTS_Sysref_Config(XRFdc *, "
                       "XRFdc_MultiConverter_Sync_Config *, "
                       "XRFdc_MultiConverter_Sync_Config *, u32);")
    if not hasattr(xrfdc._lib, symbol):
        raise RuntimeError("libxrfdc lacks MTS SYSREF gating; rebuild the RFDC driver")

    def gate(enabled):
        xrfdc._safe_wrapper(symbol, rfdc._instance, rfdc.mts_dac_config,
                            rfdc.mts_adc_config, enabled)

    gate(0)
    try:
        for tile, block in CHANNELS:
            adc = rfdc.adc_tiles[tile].blocks[block]
            if int(adc.DecimationFactor) != 40:
                raise RuntimeError("RFDC decimation differs from the /40 streaming build")
            settings = dict(adc.MixerSettings)
            settings.update(Freq=frequency_mhz, PhaseOffset=0.0,
                            EventSource=xrfdc.EVNT_SRC_SYSREF,
                            MixerMode=xrfdc.MIXER_MODE_R2C,
                            MixerType=xrfdc.MIXER_TYPE_FINE)
            adc.MixerSettings = settings
            adc.ResetNCOPhase()
        gate(1)
        sleep(0.01)  # many edges of the stabilized, continuous SYSREF
    finally:
        gate(0)


def initialize_mts(rfdc, clock, sleep=time.sleep):
    """Preserve reference overlay's warm-start initialization before full MTS.

    All resets precede the final synchronization and the new stream epoch.
    Unlike the upstream range(0,1), explicitly re-enable both ADC FIFOs.
    """
    for cfg in (rfdc.mts_dac_config, rfdc.mts_adc_config):
        cfg.RefTile, cfg.Tiles, cfg.SysRef_Enable, cfg.Target_Latency = 2, 1, 1, -1
    rfdc.mts_dac()
    rfdc.mts_adc()
    clock.write(0, 0x0a)
    sleep(0.1)
    if clock.read(4) != 1:
        raise RuntimeError("MTS MMCM failed to lock after initialization")
    for tile in (0, 2):
        rfdc.dac_tiles[tile].Reset()
    for enabled in (0, 1):
        for tile in (0, 2):
            rfdc.adc_tiles[tile].SetupFIFOBoth(enabled)


def config_fingerprint(metadata):
    encoded = json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    return int(digest[:8], 16), digest


def check_rfdc(rfdc):
    # ADC tile 2 supplies the converter clock to the other ADC tiles in the
    # pinned RFSoC4x2 clock distribution plan. Tile 0 has no enabled local PLL.
    # xrfdc.h: XRFDC_PLL_LOCKED=2, XRFDC_PLL_UNLOCKED=1.
    if int(rfdc.adc_tiles[2].PLLLockStatus) != 2:
        raise RuntimeError("RFDC ADC reference-tile PLL lost lock")
    return {"adc_reference_tile": 2, "pll_locked": True}


def program_csr(csr, manifest):
    if csr.read(0) != 0x43525831 or csr.read(4) != 1:
        raise RuntimeError("Not a compatible coherent RX overlay")
    if csr.read(0x0c) & 1:
        raise RuntimeError("Acquisition already running")
    csr.write(8, 4)  # CLEAR while idle; service will ARM only after queuing DMA
    for address, value in (
        (0x10, manifest["node_id"]), (0x14, manifest["config_id"]),
        (0x18, manifest["epoch_id"] & 0xffffffff), (0x1c, manifest["epoch_id"] >> 32),
        (0x20, manifest["sample_rate_num"]), (0x24, manifest["sample_rate_den"]),
        (0x28, manifest["channel_mask"]), (0x30, 1),
    ):
        csr.write(address, value)
        if csr.read(address) != value:
            raise RuntimeError(f"CSR configuration readback failed at {address:#x}")
    if csr.read(0x2c) != 4096:
        raise RuntimeError("Unexpected frame length")


def prepare(args):
    config = validate_config(json.loads(Path(args.config).read_text()))
    bitstream = Path(args.bitstream).resolve(strict=True)
    hwh = bitstream.with_suffix(".hwh")
    dtbo = Path(args.dtbo).resolve(strict=True)
    lmk_path = HERE / "config/LMK04828_external20_500.txt"
    lmx_path = HERE / "config/LMX2594_500.txt"
    hardware = {
        "config": config, "bitstream_sha256": sha256(bitstream), "hwh_sha256": sha256(hwh),
        "lmk_sha256": sha256(lmk_path), "lmx_sha256": sha256(lmx_path),
        "control_sha256": sha256(__file__), "dtbo_sha256": sha256(dtbo),
        "adc_sample_rate_hz": 4000000000,
        "rfdc_decimation": 40, "pl_decimation": 20,
        "filter": {"type": "CIC", "stages": 5, "differential_delay": 1,
                   "input_rate_hz": 100000000, "nominal_group_delay_input_samples": 52.5,
                   "discarded_output_samples": 8, "dc_gain": 0.762939453125,
                   "first_retained_output_input_index": 179,
                   "first_retained_signal_center_input_index": 126.5,
                   "recommended_passband_hz": [-500000, 500000],
                   "note": "Uncompensated CIC droop; not a flat 5 MHz receiver bandwidth"},
    }
    # Preflight all files and hardware APIs before changing the clock tree.
    import pynq
    import xrfdc
    import xrfclk
    from xrfclk import xrfclk as xc
    os.environ["BOARD"] = "RFSoC4x2"
    os.environ.setdefault("XILINX_XRT", "/usr")
    if not xc.lmk_devices:
        xc._find_devices()
    xc._read_tics_output()
    if len(xc.lmk_devices) != 1:
        raise RuntimeError("Expected one LMK device on RFSoC4x2")
    lmk = xc.lmk_devices[0]
    lmk_words, lmx_words = read_profile(lmk_path), read_profile(lmx_path)
    registers = {word >> 8: word & 255 for word in lmk_words}
    xc._Config[lmk["compatible"]][500.0] = lmk_words
    for lmx in xc.lmx_devices:
        xc._Config[lmx["compatible"]][500.0] = lmx_words
    xrfclk.set_ref_clks(lmk_freq=500.0, lmx_freq=500.0)
    overlay = pynq.Overlay(str(bitstream))
    overlay.gpio_control.axi_gpio_dac.channel1[0].off()
    segment = pynq.DeviceTreeSegment(str(dtbo))
    if not segment.is_dtbo_applied():
        segment.insert()
    csr = pynq.MMIO(CSR_BASE, 0x1000)
    monitor = LMKMonitor(lmk, registers)
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                monitor.check(sticky=False)
                break
            except RuntimeError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        clock = overlay.clocktreeMTS.MTSclkwiz
        if clock.read(4) != 1:
            raise RuntimeError("MTS PL clock not locked")
        rfdc = overlay.usp_rf_data_converter_1
        if not hasattr(rfdc, "mts_adc_config"):
            raise RuntimeError("Install the upstream RFSoC-MTS xrfdc patch first")
        initialize_mts(rfdc, clock)
        for tile, block in CHANNELS:
            rfdc.adc_tiles[tile].blocks[block].NyquistZone = config["nyquist_zone"]
        # RFDC configuration is fixed by the bitstream before MTS. No later
        # rate/fabric/FIFO reset is permitted during this epoch.
        for cfg in (rfdc.mts_dac_config, rfdc.mts_adc_config):
            cfg.RefTile, cfg.Tiles, cfg.SysRef_Enable, cfg.Target_Latency = 2, 5, 1, -1
        rfdc.mts_adc_config.Target_Latency = config.get("adc_target_latency", -1)
        rfdc.mts_dac()  # preserve upstream DAC0 SYSREF infrastructure, RF outputs disabled
        rfdc.mts_adc()  # safe wrapper raises on nonzero MTS status
        check_rfdc(rfdc)
        synchronize_mixers(rfdc, xrfdc, config["nco_frequency_mhz"])
        mts = {name: {"tiles": int(cfg.Tiles), "reference_tile": int(cfg.RefTile),
                      "target_latency": int(cfg.Target_Latency),
                      "latencies": [int(cfg.Latency[t]) for t in (0, 2)],
                      "offsets": [int(cfg.Offset[t]) for t in (0, 2)]}
               for name, cfg in (("adc", rfdc.mts_adc_config), ("dac", rfdc.mts_dac_config))}
        monitor.clear_sticky()
        time.sleep(0.1)
        lock_status = monitor.check()
        config_id, digest = config_fingerprint(hardware)
        manifest = dict(schema_version=1, node_id=config["node_id"], epoch_id=secrets.randbits(64),
                        config_id=config_id, config_sha256=digest, sample_rate_num=5000000,
                        sample_rate_den=1, channel_mask=3, samples_per_frame=4096,
                        sample_format="ci16_le", epoch_mode="independent",
                        distributed_coherence="requires_pilot_calibration",
                        clock_source=config["clock_source"], sample_rate_is_nominal=True,
                        mts=mts, clock_readback=lock_status, hardware=hardware,
                        channel_map=[{"index": i, "tile": t, "block": b,
                                      "label": config["channel_labels"][i], "polarity_corrected": False}
                                     for i, (t, b) in enumerate(CHANNELS)],
                        lock_poll_interval_s=0.1)
        program_csr(csr, manifest)
        Path(args.manifest).write_text(json.dumps(manifest, indent=2, allow_nan=False) + "\n")
        return overlay, csr, monitor, manifest
    except BaseException:
        csr.write(0x40, 1)
        monitor.close()
        raise


def select_wire_channel(manifest, channel):
    """Transport selection only; the original manifest still configures DMA."""
    if type(channel) is not int or channel not in (0, 1):
        raise ValueError("channel must be 0 (ADC_D) or 1 (ADC_B)")
    if manifest["channel_mask"] != 3:
        raise ValueError("Expected the two-channel source capture")
    wire = dict(manifest)
    wire["channel_mask"] = 1 << channel
    wire["channel_map"] = [entry for entry in manifest["channel_map"] if entry["index"] == channel]
    if len(wire["channel_map"]) != 1:
        raise ValueError("Source channel map is incomplete")
    wire["transport_selection"] = {"source_channel_mask": 3, "selected_channel": channel,
                                   "sample_decimation": 1,
                                   "config_identity": "unchanged hardware capture configuration"}
    return wire


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--bitstream", required=True)
    parser.add_argument("--dtbo", required=True, help="Matching coherent-rx-overlay.dtbo")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--sender", default=str(HERE / "board/crx-send"))
    parser.add_argument("--connect", required=True, help="Recorder HOST:PORT")
    parser.add_argument("--frames", type=int, default=0, help="0 runs until explicitly stopped")
    parser.add_argument("--test-pattern", action="store_true", help="Digital transport test; not RF samples")
    parser.add_argument("--channel", type=int, choices=(0, 1), help="Offload only source channel 0 (ADC_D) or 1 (ADC_B), at 20 MB/s")
    args = parser.parse_args()
    if args.frames < 0:
        parser.error("--frames must be nonnegative")
    if not Path(args.sender).is_file():
        parser.error("Build the board C sender before loading the overlay")
    # Serialize cooperating controllers before any clock/overlay change.
    lock = open("/run/coherent-rx.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        parser.error("Another coherent RX controller owns this board")
    wire_path = Path(args.manifest).with_suffix(".wire.json")
    if Path(args.manifest).exists() or Path(args.manifest).with_suffix(".health.jsonl").exists() or (args.channel is not None and wire_path.exists()):
        parser.error("Choose a fresh manifest path for this epoch")
    overlay, csr, monitor, manifest = prepare(args)
    process = None
    clean_exit = False
    health_parent, health_child = socket.socketpair()
    log = Path(args.manifest).with_suffix(".health.jsonl")
    try:
        command = [args.sender, "--manifest", args.manifest, "--connect", args.connect,
                   "--health-fd", str(health_child.fileno())]
        if args.channel is not None:
            with wire_path.open("x") as stream:
                json.dump(select_wire_channel(manifest, args.channel), stream, indent=2, allow_nan=False)
                stream.write("\n")
            command += ["--wire-manifest", str(wire_path)]
        if args.frames:
            command += ["--frames", str(args.frames)]
        if args.test_pattern:
            command += ["--test-pattern"]
        process = subprocess.Popen(command, pass_fds=(health_child.fileno(),))
        health_child.close()
        with log.open("x") as stream:
            while process.poll() is None:
                health = {"monotonic_ns": time.monotonic_ns(), "epoch_id": manifest["epoch_id"]}
                pending = bool(select.select([health_parent], [], [], 0)[0])
                final_request = health_parent.recv(1) if pending else None
                try:
                    health["lmk"] = monitor.check()
                    if overlay.clocktreeMTS.MTSclkwiz.read(4) != 1:
                        raise RuntimeError("PL MMCM lock lost")
                    health["rfdc"] = check_rfdc(overlay.usp_rf_data_converter_1)
                except Exception as error:
                    health["fault"] = str(error)
                    stream.write(json.dumps(health) + "\n")
                    stream.flush()
                    csr.write(0x40, 1)
                    raise
                if final_request == b"?":
                    health["final_clock_check"] = "passed"
                stream.write(json.dumps(health) + "\n")
                stream.flush()
                if final_request == b"?":
                    health_parent.sendall(b"1")
                time.sleep(0.1)
        if process.returncode:
            raise RuntimeError(f"Sender failed with status {process.returncode}")
        clean_exit = True
    finally:
        if not clean_exit:
            # CANCEL can reset DMA before the FPGA finishes a pending STOP.
            # Invalidate this owned epoch even when the sender already exited,
            # so blocked AXIS drainage cannot leave RUNNING set indefinitely.
            csr.write(0x40, 1)
        if process is not None and process.poll() is None:
            # Interrupted/watchdog-failed runs must not acquire a successful END.
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        monitor.close()
        health_parent.close()
        health_child.close()


if __name__ == "__main__":
    main()
