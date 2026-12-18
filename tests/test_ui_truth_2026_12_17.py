import os,unittest
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
from PySide6.QtWidgets import QApplication
QAPP=QApplication.instance() or QApplication([])
from agent_farm import visual as V
from agent_farm.app import _why_words
class T(unittest.TestCase):
 def test_snap_exact(self): self.assertEqual(V._lerp(1,9,.1),9)
 def test_negative_edge_not_better(self):
  t=_why_words({"state":"refused","reason":"edge after fees -3.30% is below its 0.00% bar"})
  self.assertIn("3.30% worse",t);self.assertNotIn("-3.30% better",t)
 def test_locked_dynamic(self):
  m=V.MoneyBar();m.set_data({"vault":48.70,"finished_summary":{"vault_pct":25,"wins":8,"win_total":194.82,"losses":16,"loss_total":-188.83,"net":5.99}})
  # Facts only (Joshua, 2026-12-17 8:12 PM): no claim about who
  # chose what.  Sweeps off here because the state does not say on.
  self.assertIn("Sweeps are off",m.locked_words());self.assertIn("not overall profit",m.locked_words());self.assertNotIn("your choice",m.locked_words())
  m.set_data({"vault":48.70,"vault_sweeps_on":True,"finished_summary":{"vault_pct":25,"wins":8,"win_total":194.82,"losses":16,"loss_total":-188.83,"net":5.99}})
  self.assertIn("Sweeps are on",m.locked_words());self.assertIn("assistant's default",m.locked_words());self.assertNotIn("your choice",m.locked_words())
 def test_gap_separate(self):
  g=V.GapGauge();g.set_data({"scans":2718,"trades":0,"coin":{"ts":1,"checked":["BTC"],"product":"BTC","direction":"buy Bitstamp, sell Binance.US","net":-1.61,"coin_value":398},"kalshi":{"ts":1,"net_per_pair":-.0015}})
  self.assertIn("after both fees",g.plain());self.assertIn("Kalshi Yes+No",g.plain())
if __name__=="__main__":unittest.main()
class CoordinatorWords(unittest.TestCase):
 def test_unknown_exact(self):
  from types import SimpleNamespace
  from PySide6.QtWidgets import QApplication,QLabel
  from agent_farm.app import Window
  QApplication.instance() or QApplication([])
  w=SimpleNamespace(chat_result=QLabel())
  Window._chat(w,"do a mystery","I do not know how to do that one, so nothing was made instead. I can do these for real: long list")
  # Joshua, 2026-12-17 8:12 PM: a dead-end refusal is a defect --
  # the answer must name the working ways to do things from here.
  self.assertEqual(w.chat_result.text(),"You asked: do a mystery\nDUBHUB: I don't know how to do that one yet, so nothing changed. From here I can: answer a question, 'unpause set aside', 'pause set aside', 'set aside 10%', 'stop', 'resume', or 'backup'.")
