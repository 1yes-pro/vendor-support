# Проверка контракта: x-behavior каждой операции по spec/contract/x-behavior.schema.json.
# python3 check_contract.py x-behavior.schema.json <contract.yaml>   (нужны pyyaml, jsonschema)
import sys, json, yaml, jsonschema
schema = json.load(open(sys.argv[1]))
jsonschema.Draft202012Validator.check_schema(schema)
v = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
doc = yaml.safe_load(open(sys.argv[2]))
assert str(doc.get("openapi", "")).startswith("3.1"), "openapi 3.1"
n = errs = 0
for f in ("x-system", "x-owner"):
    if not doc.get("info", {}).get(f): print(f"info.{f}: нет"); errs += 1
ids = set()
for path, item in doc["paths"].items():
    for method, op in item.items():
        if method not in {"get","post","put","patch","delete"}: continue
        n += 1
        for f in ("operationId", "summary"):
            if not op.get(f): print(f"{path} {method}: нет {f}"); errs += 1
        if op.get("operationId") in ids: print(f"{op['operationId']}: повтор operationId"); errs += 1
        ids.add(op.get("operationId"))
        xb = op.get("x-behavior")
        if xb is None: print(f"{path} {method}: нет x-behavior"); errs += 1; continue
        for e in v.iter_errors(xb):
            print(f"{op.get('operationId')}: {'/'.join(map(str,e.path))}: {e.message}"); errs += 1
print(f"операций: {n}, ошибок: {errs}")
sys.exit(1 if errs else 0)
