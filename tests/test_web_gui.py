"""Помощники вкладки «Веб-панель» и снимка гнёзд без создания окна."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import gui as gui_mod
    _HAS_TK = True
except Exception:
    gui_mod = None
    _HAS_TK = False


@unittest.skipUnless(_HAS_TK, "tkinter is not installed in this environment")
class WebGuiHelpersTest(unittest.TestCase):
    def test_bay_states_from_workers(self):
        ports = [{"device_id": 12}, {"device_id": None}, {"device_id": "identity:sdc"}]
        workers = {
            12: {"device": "12", "state_raw": "copying", "percent": 46, "message": "x", "devname": "sdb"},
            "identity:sdc": {"device": "", "state_raw": "identifying", "percent": 0, "message": "", "devname": "sdc"},
        }
        states = gui_mod._bay_states(ports, workers)
        self.assertEqual([(s.no, s.device_id, s.state) for s in states],
                         [(1, 12, "copying"), (3, None, "identifying")])
        self.assertEqual((states[0].percent, states[0].label), (46, "12"))

    def test_panel_addresses(self):
        self.assertEqual(gui_mod._panel_addresses(["192.168.1.5"], 443), ["https://192.168.1.5"])
        self.assertEqual(gui_mod._panel_addresses(["192.168.1.5"], 8443), ["https://192.168.1.5:8443"])
        self.assertEqual(gui_mod._panel_addresses(["192.168.1.5"], None), [])


if __name__ == "__main__":
    unittest.main()
