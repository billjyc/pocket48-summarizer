"""Validate the candidate OpenAPI and synthetic long-replay requests offline."""
import json
from pathlib import Path

from jsonschema import Draft202012Validator
from openapi_spec_validator import validate

ROOT = Path(__file__).parent
SPEC = json.loads((ROOT / "mobile-v1.openapi.json").read_text())
EXAMPLES = json.loads((ROOT / "examples.json").read_text())


def check(name, data, *, valid=True):
    validator = Draft202012Validator({
        "$ref": "#/components/schemas/" + name,
        "components": SPEC["components"],
    })
    if valid:
        validator.validate(data)
    elif validator.is_valid(data):
        raise ValueError(f"{name} accepted invalid input")


def main():
    validate(SPEC)
    for name, payload in EXAMPLES.items():
        check(name, payload)
    declaration = EXAMPLES["Declare"]
    for ms in (14615557, 18000000, 18000001):
        for name in ("Declare", "Source", "Audio"):
            data = declaration if name == "Declare" else EXAMPLES["Create"][name.lower()]
            check(name, dict(data, duration_ms=ms), valid=ms <= 18000000)
    for size in (0, 268435456, 268435457):
        check("Declare", dict(declaration, size_bytes=size), valid=size == 268435456)

    request = EXAMPLES["Create"]
    request["source"]["duration_ms"] = 14615557
    request["audio"].update(duration_ms=14615557, audio_offset_ms=0)
    danmaku = request["danmaku"]
    danmaku["offset_ms"] = 0
    template = danmaku["items"][0]
    for count in (1732, 2000, 2001):
        danmaku["items"] = [dict(template, id=f"d{i}", time_ms=i*7000) for i in range(count)]
        danmaku["items"][-1]["time_ms"] = 14624790
        check("Create", request, valid=count <= 2000)
        if count == 1732:
            body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
            if len(body) > EXAMPLES["Capabilities"]["max_json_bytes"]:
                raise ValueError("Synthetic long replay exceeds request limit")
            print(f"Synthetic body: {len(body)} bytes")
    print(f"Validated OpenAPI, {len(EXAMPLES)} examples and boundary cases")


if __name__ == "__main__":
    main()
