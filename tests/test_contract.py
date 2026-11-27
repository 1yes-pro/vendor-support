import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_contract_x_behavior():
    for contract in sorted((ROOT / "contract").rglob("*.openapi.yaml")):
        result = subprocess.run(
            [sys.executable, str(ROOT / "contract/check_contract.py"), str(ROOT / "contract/x-behavior.schema.json"),
             str(contract)], check=False, capture_output=True, text=True)
        assert result.returncode == 0, f"{contract.name}\n{result.stdout}{result.stderr}"


def test_contract_matches_app_operations():
    import yaml

    from vendor_support.app import create_app
    from vendor_support.config import Settings

    contract_ops: set[str] = set()
    for name in ("vendor-support", "tracker"):
        doc = yaml.safe_load((ROOT / f"contract/{name}.openapi.yaml").read_text(encoding="utf-8"))
        contract_ops |= {op["operationId"] for item in doc["paths"].values() for op in item.values()
                         if isinstance(op, dict)}
    app_ops = {op["operationId"] for item in create_app(Settings(store="memory")).openapi()["paths"].values()
               for op in item.values()}
    assert contract_ops == app_ops


def test_operation_ids_unique_across_contracts():
    import yaml

    seen: dict[str, str] = {}
    for contract in sorted((ROOT / "contract").rglob("*.openapi.yaml")):
        doc = yaml.safe_load(contract.read_text(encoding="utf-8"))
        for item in doc["paths"].values():
            for op in item.values():
                if isinstance(op, dict) and "operationId" in op:
                    op_id = op["operationId"]
                    assert op_id not in seen, f"{op_id}: {seen.get(op_id)}, {contract.name}"
                    seen[op_id] = contract.name
