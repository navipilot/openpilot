"""Offline Tesla 3/Y signal timeline: python -m openpilot.tools.tesla_eap /path/to/rlog.zst

Raw DBC observations only, not verified control ownership or driver intent.
No live CAN, Params, or control interfaces. Times are relative to the first CAN batch.
Pull counts describe consecutive completed down strokes, not Tesla's activation decision.
"""
import argparse
import csv
import sys
from contextlib import redirect_stdout
from pathlib import Path

from opendbc.can.dbc import DBC
from opendbc.can.parser import get_raw_value
from openpilot.tools.lib.logreader import LogReader


class PullSequence:
  """Group observed releases for review, not as a firmware double-pull threshold."""
  def __init__(self):
    self.reset()

  def reset(self):
    self.last = self.counter = self.released = None
    self.down = False
    self.count = 0

  def observe(self, stamp, data):
    counter = data[1] & 15
    position = (data[1] >> 4) & 7
    if (self.last is not None and (not 0 <= stamp - self.last <= 250_000_000 or counter != (self.counter + 1) % 16)):
      self.reset()
    if data[2] & 3 or position not in (0, 3, 4):
      self.reset()
      return None
    if self.last is None and position:
      return None  # A recording can begin halfway through a pull.
    self.last, self.counter = stamp, counter
    if position:
      self.down = True
    elif self.down:
      self.down = False
      self.count = self.count + 1 if self.released is not None and stamp - self.released <= 1_000_000_000 else 1
      self.released = stamp
      return self.count
    return None


def signals():
  # The DBC loader prints names on first load; keep stdout strictly CSV.
  with redirect_stdout(sys.stderr):
    party = DBC("tesla_model3_party")
    vehicle = DBC("tesla_model3_vehicle")
  result = {}
  for bus, dbc, name, fields in (
    (1, vehicle, "SCCM_rightStalk", ("SCCM_rightStalkStatus", "SCCM_rightStalkCounter")),
    (0, party, "DI_state", ("DI_cruiseState", "DI_autoparkState")),
    (0, party, "EPAS3S_sysStatus", ("EPAS3S_eacStatus",)),
    (2, party, "DAS_settings", ("DAS_autosteerEnabled",)),
    (2, party, "DAS_status", ("DAS_autopilotState", "DAS_autoLaneChangeState")),
    (2, party, "DAS_steeringControl", ("DAS_steeringControlType", "DAS_steeringControlCounter")),
    (2, party, "APS_eacMonitor", ("APS_eacAllow", "APS_eacMonitorCounter")),
    (2, party, "DAS_control", ("DAS_accState", "DAS_aebEvent", "DAS_controlCounter")),
  ):
    msg = dbc.name_to_msg[name]
    result[bus, msg.address] = msg.size, [msg.sigs[field] for field in fields]
  return result


def timeline(events):
  layout = signals()
  pulls = PullSequence()
  start = None
  previous_block = None
  for event in events:
    if event.which() == "carState" and start is not None:
      cs = event.carState
      block = (cs.invalidLkasSetting, str(cs.teslaLkasBlockReason)) if event.valid else None
      if block != previous_block and block is not None:
        yield event.logMonoTime - start, "", "", "invalidLkasSetting", int(block[0])
        if block[0]:
          yield event.logMonoTime - start, "", "", "teslaLkasBlockReason", block[1]
      previous_block = block
      continue
    if event.which() != "can":
      continue
    if not event.valid:
      pulls.reset()
    if start is None:
      start = event.logMonoTime
    elapsed = event.logMonoTime - start
    for frame in event.can:
      key = frame.src, frame.address
      if key not in layout:
        continue
      size, fields = layout[key]
      data = frame.dat
      if not event.valid or len(data) != size:
        if key == (1, 0x229):
          pulls.reset()
        yield elapsed, frame.src, hex(frame.address), "invalid_batch" if not event.valid else "wrong_length", len(data)
        continue
      for field in fields:
        yield elapsed, frame.src, hex(frame.address), field.name, get_raw_value(data, field)
      if key == (1, 0x229):
        count = pulls.observe(elapsed, data)
        if count is not None:
          yield elapsed, frame.src, hex(frame.address), "observedPullCount", count


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("log", type=Path)
  args = parser.parse_args()
  if not args.log.is_file():
    parser.error("Expected a local log file")
  writer = csv.writer(sys.stdout)
  writer.writerow(("elapsed_ns", "bus", "address", "signal", "raw"))
  seen = set()
  for row in timeline(LogReader(str(args.log.resolve()), sort_by_time=True)):
    writer.writerow(row)
    seen.add(row[3])
  for field in ("SCCM_rightStalkStatus", "DAS_autopilotState", "DI_cruiseState", "DAS_steeringControlType", "EPAS3S_eacStatus"):
    if field not in seen:
      print(f"No usable {field} samples; unknown, not inactive.", file=sys.stderr)


if __name__ == "__main__":
  main()
