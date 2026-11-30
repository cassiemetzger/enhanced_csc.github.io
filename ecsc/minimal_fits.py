"""Tiny fallback FITS binary-table reader (used only if astropy is not installed).

Supports fixed-width columns (L, B, I, J, K, E, D, A) which is all this catalog uses.
If you can `pip install astropy`, prepare_data.py will use that instead.
"""
import re
import numpy as np

_DT = {"B": "u1", "I": ">i2", "J": ">i4", "K": ">i8", "E": ">f4", "D": ">f8"}


def _cards(f):
    cards = []
    while True:
        blk = f.read(2880)
        if not blk:
            return None
        for i in range(0, 2880, 80):
            c = blk[i:i + 80].decode("ascii")
            if c.startswith("END") and c[3:].strip() == "":
                return cards
            cards.append(c)


def _hdr(cards):
    d = {}
    for c in cards:
        if c[8:10] == "= ":
            k, v = c[:8].strip(), c[10:].split(" /")[0].strip()
            if v.startswith("'"):
                v = v.strip("'").strip()
            else:
                for cast in (int, float):
                    try:
                        v = cast(v)
                        break
                    except ValueError:
                        pass
                else:
                    v = {"T": True, "F": False}.get(v, v)
            d[k] = v
    return d


def read_first_table(path):
    """Return (dict name -> numpy array) for the first BINTABLE extension."""
    with open(path, "rb") as f:
        while True:
            cards = _cards(f)
            if cards is None:
                raise ValueError("no BINTABLE found")
            h = _hdr(cards)
            n = h.get("NAXIS", 0)
            if h.get("XTENSION") == "BINTABLE":
                size = h["NAXIS1"] * h["NAXIS2"]
            else:
                size = (abs(h["BITPIX"]) // 8) * int(np.prod([h["NAXIS%d" % i] for i in range(1, n + 1)])) if n else 0
            raw = f.read(size)
            f.read((-size) % 2880)
            if h.get("XTENSION") != "BINTABLE":
                continue
            dt, kinds = [], []
            for i in range(1, h["TFIELDS"] + 1):
                m = re.match(r"(\d*)([A-Z])", h["TFORM%d" % i])
                rep, t = int(m.group(1) or 1), m.group(2)
                name = h["TTYPE%d" % i]
                if t == "A":
                    dt.append((name, "S%d" % rep))
                elif t == "L":
                    dt.append((name, "u1"))
                else:
                    dt.append((name, _DT[t]))
                if rep > 1 and t != "A":
                    raise ValueError("array column %s not supported by fallback reader" % name)
                kinds.append(t)
            arr = np.frombuffer(raw, dtype=np.dtype(dt), count=h["NAXIS2"])
            out = {}
            for (name, _), t in zip(dt, kinds):
                col = arr[name]
                if t == "L":
                    col = col == ord("T")
                elif t == "A":
                    col = np.char.strip(np.char.decode(col, "ascii", "replace"))
                else:
                    col = col.astype(col.dtype.newbyteorder("="))
                out[name] = col
            return out
