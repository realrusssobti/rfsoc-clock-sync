import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("control", ROOT / "control.py")
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


class ControlTests(unittest.TestCase):
    def test_rfdc_lock_uses_driver_enum_not_boolean(self):
        tile = SimpleNamespace(PLLLockStatus=2)
        rfdc = SimpleNamespace(adc_tiles=[None, None, tile])
        self.assertTrue(control.check_rfdc(rfdc)["pll_locked"])
        for status in (0, 1, 3):
            tile.PLLLockStatus = status
            with self.assertRaises(RuntimeError):
                control.check_rfdc(rfdc)

    def test_wire_selection_preserves_source_manifest_and_identity(self):
        source = {'channel_mask': 3, 'config_id': 123, 'epoch_id': 456,
                  'channel_map': [{'index': 0, 'label': 'ADC_D'}, {'index': 1, 'label': 'ADC_B'}]}
        selected = control.select_wire_channel(source, 1)
        self.assertEqual(source['channel_mask'], 3)
        self.assertEqual(len(source['channel_map']), 2)
        self.assertEqual(selected['channel_mask'], 2)
        self.assertEqual(selected['channel_map'], [{'index': 1, 'label': 'ADC_B'}])
        self.assertEqual((selected['config_id'], selected['epoch_id']), (123, 456))
        self.assertEqual(selected['transport_selection']['sample_decimation'], 1)
        with self.assertRaises(ValueError):
            control.select_wire_channel(source, 2)

    def test_profiles_preserve_duplicate_reset_writes_and_reference(self):
        words = control.read_profile(ROOT / "config/LMK04828_external20_500.txt")
        self.assertEqual(words[:2], [0x90, 0x10])
        regs = {word >> 8: word & 255 for word in words}
        self.assertEqual([regs[a] for a in (0x147, 0x153, 0x154)], [10, 0, 4])
        self.assertGreater(len(control.read_profile(ROOT / "config/LMX2594_500.txt")), 100)

    def test_fingerprint_deterministic_and_changes_with_settings(self):
        self.assertEqual(control.config_fingerprint({"a": 1, "b": 2}),
                         control.config_fingerprint({"b": 2, "a": 1}))
        self.assertNotEqual(control.config_fingerprint({"a": 1}), control.config_fingerprint({"a": 2}))

    def test_csr_programming_does_not_arm_and_rejects_active_capture(self):
        class CSR:
            def __init__(self):
                self.regs = {0: 0x43525831, 4: 1, 12: 8, 0x2c: 4096}
                self.writes = []
            def read(self, address):
                return self.regs.get(address, 0)
            def write(self, address, value):
                self.writes.append((address, value))
                self.regs[address] = value
        csr = CSR()
        manifest = dict(node_id=1, config_id=2, epoch_id=0xffffffffffffffff,
                        sample_rate_num=5000000, sample_rate_den=1, channel_mask=3)
        control.program_csr(csr, manifest)
        self.assertEqual([value for address, value in csr.writes if address == 8], [4])
        self.assertEqual(csr.read(0x18), 0xffffffff)
        self.assertEqual(csr.read(0x1c), 0xffffffff)
        csr.regs[12] = 1
        with self.assertRaisesRegex(RuntimeError, "already running"):
            control.program_csr(csr, manifest)

    def test_local_nco_updates_are_all_armed_before_sysref(self):
        events = []
        class ADC:
            DecimationFactor = 40
            MixerSettings = {}
            def ResetNCOPhase(self):
                events.append("reset")
        rfdc = SimpleNamespace(_instance=None, mts_dac_config=None, mts_adc_config=None,
                               adc_tiles=[SimpleNamespace(blocks=[ADC()]) for _ in range(4)])
        api = SimpleNamespace(_lib=SimpleNamespace(XRFdc_MTS_Sysref_Config=True),
                              EVNT_SRC_SYSREF=3, MIXER_MODE_R2C=3, MIXER_TYPE_FINE=2,
                              _safe_wrapper=lambda *args: events.append(args[-1]))
        control.synchronize_mixers(rfdc, api, -250, sleep=lambda _: None)
        self.assertEqual(events, [0, "reset", "reset", 1, 0])
        self.assertEqual(rfdc.adc_tiles[2].blocks[0].MixerSettings["Freq"], -250)
        events.clear()
        rfdc.adc_tiles[2].blocks[0].DecimationFactor = 8
        with self.assertRaisesRegex(RuntimeError, "decimation"):
            control.synchronize_mixers(rfdc, api, -250, sleep=lambda _: None)
        self.assertEqual(events, [0, "reset", 0])

    def test_warm_start_fifo_resets_precede_final_sync(self):
        events = []
        tiles = [SimpleNamespace(Reset=lambda: events.append("dac_reset"),
                                 SetupFIFOBoth=lambda n: events.append(("fifo", n))) for _ in range(4)]
        rfdc = SimpleNamespace(mts_adc_config=SimpleNamespace(), mts_dac_config=SimpleNamespace(),
                               mts_adc=lambda: events.append("adc_sync"),
                               mts_dac=lambda: events.append("dac_sync"), adc_tiles=tiles, dac_tiles=tiles)
        clock = SimpleNamespace(write=lambda a, b: events.append((a, b)), read=lambda _: 1)
        control.initialize_mts(rfdc, clock, sleep=lambda _: None)
        self.assertEqual(events, ["dac_sync", "adc_sync", (0, 10), "dac_reset", "dac_reset",
                                  ("fifo", 0), ("fifo", 0), ("fifo", 1), ("fifo", 1)])


if __name__ == "__main__":
    unittest.main()
