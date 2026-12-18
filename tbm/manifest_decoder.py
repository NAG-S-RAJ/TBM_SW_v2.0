"""Decode fixed-offset hardware and software manifest fields as Windows ANSI."""

import argparse
import json
from pathlib import Path
from typing import TypedDict


class ManifestField(TypedDict):
    offset: int
    length: int
    hex: str
    ansi: str


HW_FIELDS = (
    ("vin", 6, 32),
    ("ecu_id", 43, 2),
    ("sgw_serial_number", 45, 15),
    ("hw_part_number", 60, 46),
)
SW_FIELDS = (
    ("sgw_scomo_id", 6, 33),
    ("unified_sw_part_number", 39, 57),
    ("proxi_model_yr", 96, 8),
)


def decode_manifest(
    path: Path, fields: tuple[tuple[str, int, int], ...]
) -> dict[str, ManifestField]:
    data = path.read_bytes()
    result: dict[str, ManifestField] = {}
    for name, offset, length in fields:
        end = offset + length
        if len(data) < end:
            raise ValueError(
                f"{path}: {name} requires {end} bytes "
                f"(offset {offset}, length {length}); file has {len(data)}"
            )
        raw = data[offset:end]
        try:
            text = raw.decode("cp1252")
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"{path}: {name} contains an undefined Windows-1252 byte "
                f"at offset {offset + exc.start}"
            ) from exc
        result[name] = {
            "offset": offset,
            "length": length,
            "hex": raw.hex(" ").upper(),
            "ansi": text,
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Decode manifest fields using zero-based byte offsets and Windows-1252."
    )
    parser.add_argument("hw_manifest", type=Path, help="Hardware manifest .bin file")
    parser.add_argument("sw_manifest", type=Path, help="Software manifest .bin file")
    args = parser.parse_args()
    try:
        result = {
            "hw_manifest": decode_manifest(args.hw_manifest, HW_FIELDS),
            "sw_manifest": decode_manifest(args.sw_manifest, SW_FIELDS),
        }
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    main()
