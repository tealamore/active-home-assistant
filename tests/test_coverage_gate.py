import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import coverage_gate  # noqa: E402


def test_check():
    assert coverage_gate.check(80.0, 80.0)[0]
    assert coverage_gate.check(80.0, 80.005)[0]
    assert coverage_gate.check(80.0, 85.0)[0]
    ok, msg = coverage_gate.check(80.0, 79.5)
    assert not ok and "must not decrease" in msg
    assert coverage_gate.check(None, 10.0)[0]  # base without tests
    assert not coverage_gate.check(80.0, None)[0]  # missing data counts as 0%
    assert coverage_gate.check(None, None)[0]  # nothing measured on either side yet


def test_reads_coverage_json(tmp_path):
    good = tmp_path / "c.json"
    good.write_text(json.dumps({"totals": {"percent_covered": 91.5}}))
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    assert coverage_gate.percent(str(good)) == 91.5
    assert coverage_gate.percent(str(bad)) is None
    assert coverage_gate.percent(str(tmp_path / "missing.json")) is None
    assert coverage_gate.main(["x", str(bad), str(good)]) == 0
    assert coverage_gate.main(["x", str(good), str(bad)]) == 1
