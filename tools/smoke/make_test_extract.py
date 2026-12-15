#!/usr/bin/env python3
"""Write a tiny, valid OSM PBF for the Phase 0 container test.

The file contains exactly the 19 A96 / Alexandra Road nodes used by
`trace_attributes_request.json` as one `highway=trunk` way named A96 near
Elgin.  Valhalla can build a real (two-tile) extract from it in seconds, which
lets `tools/test_container.ps1` exercise the add-on image end to end without
downloading the 2.2 GB Great Britain PBF.

The encoder is plain stdlib: OSM PBF is length-delimited protobuf, so this
needs no protobuf or osmium package.  It is deliberately minimal (dense nodes,
one way, no relations) but every field Valhalla's protozero reader touches is
present and correctly nested.

Usage:
    python -I make_test_extract.py OUT.osm.pbf [--geojson OUT.geojson]

Prints a one-line JSON summary.  Exits 1 on a usage error.
"""
from __future__ import annotations

import json
import struct
import sys

# Same nodes as tools/smoke/trace_attributes_request.json (OSM ways
# 1205469041 / 109713055 merged into one way for the synthetic extract).
NODES = [
    (57.6502147, -3.3147866), (57.6502524, -3.3142562), (57.6502643, -3.3140460),
    (57.6502778, -3.3137536), (57.6502824, -3.3133234), (57.6502882, -3.3131721),
    (57.6502933, -3.3129606), (57.6502846, -3.3125754), (57.6502677, -3.3123102),
    (57.6502528, -3.3121297), (57.6502436, -3.3120591), (57.6502104, -3.3118604),
    (57.6501886, -3.3117295), (57.6501434, -3.3115176), (57.6501018, -3.3113569),
    (57.6500224, -3.3110553), (57.6499840, -3.3109377), (57.6499489, -3.3108300),
    (57.6497120, -3.3101243),
]
WAY_ID = 1205469041
WAY_TAGS = {"highway": "trunk", "name": "A96", "ref": "A96", "maxspeed": "30 mph"}


def varint(value: int) -> bytes:
    if value < 0:
        value += 1 << 64
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def zigzag(value: int) -> int:
    return (value << 1) ^ (value >> 63) if value < 0 else value << 1


def key(field: int, kind: int) -> bytes:
    return varint((field << 3) | kind)


def f_varint(field: int, value: int) -> bytes:
    return key(field, 0) + varint(value)


def f_bytes(field: int, payload: bytes) -> bytes:
    return key(field, 2) + varint(len(payload)) + payload


def packed(field: int, values) -> bytes:
    return f_bytes(field, b"".join(varint(v) for v in values))


def packed_zigzag(field: int, values) -> bytes:
    return packed(field, [zigzag(v) for v in values])


def deltas(values):
    previous = 0
    for value in values:
        yield value - previous
        previous = value


def blob(kind: str, payload: bytes) -> bytes:
    # BlobHeader{type=1, datasize=3}; Blob{raw=1, raw_size=2}.
    blob_msg = f_bytes(1, payload) + f_varint(2, len(payload))
    header = f_bytes(1, kind.encode()) + f_varint(3, len(blob_msg))
    return struct.pack(">I", len(header)) + header + blob_msg


def header_block() -> bytes:
    return b"".join([
        f_bytes(4, b"OsmSchema-V0.6"),
        f_bytes(4, b"DenseNodes"),
        f_bytes(16, b"whereabouts-phase0-synthetic"),
    ])


def data_block() -> bytes:
    strings = [""]
    index = {}
    for name, value in WAY_TAGS.items():
        for text in (name, value):
            if text not in index:
                index[text] = len(strings)
                strings.append(text)
    table = b"".join(f_bytes(1, s.encode()) for s in strings)

    ids = list(range(1, len(NODES) + 1))
    lats = [round(lat * 10**7) for lat, _ in NODES]
    lons = [round(lon * 10**7) for _, lon in NODES]
    dense = (
        packed_zigzag(1, deltas(ids))
        + packed_zigzag(8, deltas(lats))
        + packed_zigzag(9, deltas(lons))
    )
    # PrimitiveGroup: dense nodes are field 2, ways field 3.
    group = f_bytes(2, dense)
    way = (
        f_varint(1, WAY_ID)
        + packed(2, [index[name] for name in WAY_TAGS])
        + packed(3, [index[value] for value in WAY_TAGS.values()])
        + packed_zigzag(8, deltas(ids))
    )
    group += f_bytes(3, way)
    # PrimitiveBlock: stringtable=1, primitivegroup=2.
    return f_bytes(1, table) + f_bytes(2, group)


def write_geojson(path: str) -> None:
    feature = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "LineString",
            "coordinates": [[lon, lat] for lat, lon in NODES],
        },
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(feature, handle, indent=1)


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 4) or (len(argv) == 4 and argv[2] != "--geojson"):
        print("usage: make_test_extract.py OUT.osm.pbf [--geojson OUT.geojson]", file=sys.stderr)
        return 1
    out = argv[1]
    with open(out, "wb") as handle:
        handle.write(blob("OSMHeader", header_block()))
        handle.write(blob("OSMData", data_block()))
    if len(argv) == 4:
        write_geojson(argv[3])
    print(json.dumps({"pbf": out, "nodes": len(NODES), "way_id": WAY_ID}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
