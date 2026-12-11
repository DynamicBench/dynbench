"""Check committed schema files against the Python extension contracts."""
from pathlib import Path
from dynbench.core.io import read_json
from dynbench.core.schema import ENTITIES, schema

for name in ENTITIES:
    if read_json(Path("schemas") / (name + ".json")) != schema(name):
        raise SystemExit("Schema export out of date: " + name)
print(f"{len(ENTITIES)} schema contracts match Python definitions")

# The docs site reads capabilities without importing dynbench.
from dynbench.benchmarks.capabilities import export

if read_json(Path("configs/capabilities.json")) != export():
    raise SystemExit("configs/capabilities.json out of date: PYTHONPATH=src python -m dynbench bench kinds > configs/capabilities.json")
print("configs/capabilities.json matches the registered kinds and harnesses")

# G8 + bilingual protocol docs parity: verify GRADER_DOCS / INTERACTION_DOCS / EXTRACT_DOCS parity,
# and scan site/public/data or site/dist if present for canary tokens or forbidden raw-payload keys.
from dynbench.benchmarks import feeds as _feeds

for _name, _table in (
    ("GRADER_DOCS", _feeds.GRADER_DOCS),
    ("INTERACTION_DOCS", _feeds.INTERACTION_DOCS),
    ("EXTRACT_DOCS", _feeds.EXTRACT_DOCS),
):
    if set(_table.keys()) != {"zh", "en"} or set(_table["zh"].keys()) != set(_table["en"].keys()):
        raise SystemExit(f"feeds.{_name} zh/en keys mismatch")
    if any("\u4e00" <= ch <= "\u9fff" for v in _table["en"].values() for ch in v):
        raise SystemExit(f"feeds.{_name}['en'] contains CJK characters")
print("Protocol docs (GRADER_DOCS, INTERACTION_DOCS, EXTRACT_DOCS) zh/en parity verified")

import importlib.util as _util

for _out in (Path("site/public/data"), Path("site/dist")):
    if _out.is_dir():
        _spec = _util.spec_from_file_location("site_sync_contract_check", Path("scripts/site/site_sync.py"))
        _mod = _util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        if _mod.leak_check(_out) != 0:
            raise SystemExit(f"G8 leak/canary check failed for {_out}")
