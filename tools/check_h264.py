"""Check an Annex B H.264 stream from the engine self-test: frame count, SPS/PPS, IDR frames.

    python tools/check_h264.py synthetic.h264 120
"""
import sys


def nal_units(data: bytes):
    i, n = 0, len(data)
    starts = []
    while i + 3 <= n:
        if data[i:i + 3] == b"\0\0\1":
            starts.append(i + 3)
            i += 3
        else:
            i += 1
    for index, start in enumerate(starts):
        end = starts[index + 1] - 3 if index + 1 < len(starts) else n
        yield data[start:end].rstrip(b"\0")


def main() -> int:
    data = open(sys.argv[1], "rb").read()
    expected = int(sys.argv[2])
    types = [unit[0] & 0x1F for unit in nal_units(data) if unit]
    frames = sum(1 for t in types if t in (1, 5))
    idr, sps, pps = types.count(5), types.count(7), types.count(8)
    print(f"{len(data)} bytes, {frames} frames, {idr} IDR, {sps} SPS, {pps} PPS")
    ok = frames >= expected and idr >= 2 and sps >= idr and pps >= idr and types[:2] == [7, 8]
    if not ok:
        print("FAIL: expected every frame, >= 2 IDR (start + forced) each preceded by SPS/PPS")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
