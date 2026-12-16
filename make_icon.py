"""Write followrec.ico (a red record dot with a monitor outline) using only OpenCV and numpy."""
import struct
from pathlib import Path

import cv2
import numpy as np


def draw(size: int) -> bytes:
    s = size * 4  # draw large, downsample for smooth edges
    img = np.zeros((s, s, 4), np.uint8)
    pad, thick = s // 10, max(4, s // 14)
    # monitor outline
    cv2.rectangle(img, (pad, pad + s // 12), (s - pad, s - pad - s // 6), (60, 60, 60, 255), thick,
                  cv2.LINE_AA)
    cv2.rectangle(img, (s // 2 - s // 10, s - pad - s // 6), (s // 2 + s // 10, s - pad),
                  (60, 60, 60, 255), -1, cv2.LINE_AA)
    # record dot
    cv2.circle(img, (s // 2, s // 2 - s // 30), s // 5, (47, 47, 211, 255), -1, cv2.LINE_AA)
    small = cv2.resize(img, (size, size), interpolation=cv2.INTER_AREA)
    ok, png = cv2.imencode(".png", small)
    assert ok
    return png.tobytes()


def main(path: Path = Path(__file__).with_name("followrec.ico")) -> None:
    sizes = [16, 24, 32, 48, 64, 256]
    images = [draw(n) for n in sizes]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries = b""
    for n, data in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    path.write_bytes(header + entries + b"".join(images))
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
