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
