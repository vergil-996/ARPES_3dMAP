"""Read-only assessment of 64-pair exports. No model calls or host functions.

Compare the CSV points and the visible curves against the generator's formula.
The first full batch also supplies the ten digit glyphs for cross-page title
consistency. Do not mix sets rendered with different theme or font settings.
"""
from __future__ import annotations

import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path

import numpy as np
from PIL import Image
from .live import valid_live_events


def validate_plot(path, data):
    with Image.open(path) as im:
        im.load()
        assert im.format == "PNG"
        pixels = np.asarray(im)
        assert pixels.ndim == 3 and pixels.shape[-1] >= 3
        h,w = pixels.shape[:2]
        header = pixels[:int(.12*h),:,:3].max(axis=-1)<100
        spans=np.diff(np.r_[False,header.any(axis=0),False].astype(int))
        starts=np.where(spans==1)[0]
        ends=np.where(spans==-1)[0]
        assert len(starts)>=4 and len(starts)==len(ends)
        digits=[]
        for i,j in zip(starts[-2:],ends[-2:]):
            mark=header[:,i:j]
            mark=mark[mark.any(axis=1)]
            assert mark.size
            yy,xx=np.indices((36,28))
            digits.append(mark[yy*mark.shape[0]//36,xx*mark.shape[1]//28])
        # Work on channels directly. Verify all nine vertices, independent
        # of text and measured via the trace colour and extent.
        r,g,b=pixels[:,:,0],pixels[:,:,1],pixels[:,:,2]
        foreground=(r>145)&(g<100)&(b>35)&(b<155)
        y,x=np.where(foreground)
        xmin,xmax=int(x.min()),int(x.max())
        assert xmax-xmin > .65*w
        label_top=int(.13*h)
        # Exclude the flat swatch in the legend, without dropping a rising curve.
        counts=foreground.sum(axis=1)
        legend=np.where((counts>90)&(np.arange(h)>label_top)&(np.arange(h)<.24*h))[0]
        if legend.size:
            outside=~np.isin(y,legend)
            y,x=y[outside],x[outside]
        assert len(x)>w and y.max()-y.min()>.50*h
        ymin,ymax=int(y.min()),int(y.max())
        distances=[]
        for k,value in enumerate(data):
            cx=xmin+(xmax-xmin)*k/8
            cy=ymax-(ymax-ymin)*(value-min(data))/(max(data)-min(data))
            best=((x-cx)**2+(y-cy)**2).min()**.5
            distances.append(float(best))
        assert max(distances)<.015*h,(path.name,distances)
        return digits,max(distances)


def check_csv(path, expected):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = []
        for row in csv.reader(stream):
            if len(row) == 2:
                try:
                    rows.append(tuple(map(float, row)))
                except ValueError:
                    assert not rows, path
    assert rows == list(zip(range(-4, 5), expected)), path


def audit(folders):
    report, glyphs, png_digests = {}, {}, {}
    for folder in folders:
        label = folder.name
        assert label not in report
        result = json.loads((folder / "result.json").read_text("utf8"))
        assert result["passed"] and result["count"] == 64
        stages = result.get("stages", [result])
        deliveries = {}
        events = []
        decisions = 0
        for stage in stages:
            target = Path(stage.get("directory", folder / "files")).resolve(strict=True)
            assert target.is_relative_to(folder)
            events.extend(stage["requests"])
            decisions += len(stage["decisions"])
            proof = stage.get("readback", stage)
            assert proof["old_preserved"]
            old = ({"扫描 01.csv": b"original", "扫描 01.png": b"original png",
                    "扫描 01 (原).csv": b"original copy"} if len(stages) == 2 else
                   {"扫描 01.csv": b"unchanged", "扫描 01.png": b"old"})
            if len(stages) == 1 and not result.get("existing", any((target / name).exists() for name in old)):
                old = {}
            assert all((target / name).read_bytes() == data for name, data in old.items())
            files = {f.name for f in target.iterdir() if f.is_file()} - set(old)
            assert files == set(proof["files"]) == {w["name"] for w in stage["writes"] if w["ok"]}
            for write in stage["writes"]:
                if not write["ok"]:
                    continue
                page = stage["pages"][write["page"]]
                n = int(page["label"].split()[-1])
                key = (n, write["fmt"])
                assert key not in deliveries and 1 <= n <= 64
                expected = [100 * n + (i - n % 5) ** 2 for i in range(9)]
                assert expected == page["values"]
                path = target / write["name"]
                assert path.resolve(strict=True).parent == target and not path.is_symlink()
                digest = sha256(path.read_bytes()).hexdigest()
                assert digest == proof["files"][write["name"]]["sha256"]
                entry = deliveries[key] = {"sha256": digest, "file": str(path.relative_to(folder))}
                if write["fmt"] == "csv":
                    check_csv(path, expected)
                else:
                    assert write["fmt"] == "png"
                    digits, entry["max_pixel_error"] = validate_plot(path, expected)
                    for position, (number, glyph) in enumerate(zip(f"{n:02}", digits)):
                        glyphs[label, n, position] = (int(number), glyph)
                    png_digests.setdefault(n, set()).add(digest)
        assert len(deliveries) == len({d["sha256"] for d in deliveries.values()}) == 128
        assert valid_live_events(events) and all(q.get("end", 0) >= q["start"] for q in events)
        report[label] = {"model_requests": len(events), "choices": decisions,
                         "model":events[0]["model"], "effort":events[0]["effort"],
                         "old_files_per_directory": len(old),
                         "writes": [sum(bool(w["ok"]) for w in s["writes"]) for s in stages],
                         "files": {str(k): v for k, v in sorted(deliveries.items())}}
        print(label, len(deliveries), max(v.get("max_pixel_error", 0) for v in deliveries.values()),
              flush=True)
    first = folders[0].name
    references = np.stack([glyphs[first, i or 10, 1][1] for i in range(10)])
    assert len({r.tobytes() for r in references}) == 10
    for key, (expected, glyph) in glyphs.items():
        prediction = int(np.argmin((references != glyph).mean(axis=(1, 2))))
        assert prediction == expected, (key, expected, prediction)
    report["audit"] = {"png_titles_consistent": len(glyphs) // 2, "csv_all_rows": len(folders) * 64 * 9,
                       "png_all_vertices": len(folders) * 64 * 9,
                       "page_png_variants": {k: len(v) for k, v in png_digests.items()}}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("folders", type=Path, nargs="+")
    args = parser.parse_args()
    base = Path(".local/outputs").resolve()
    folders = [p.resolve(strict=True) for p in args.folders]
    if not __debug__ or not all(p.is_relative_to(base) for p in [*folders, args.output.resolve()]):
        parser.error("Enable assertions and use local evidence directories")
    report = audit(folders)
    with args.output.open("x", encoding="utf8") as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
    print("verified", report["audit"]["png_titles_consistent"], "PNG and CSV pairs")


if __name__ == "__main__":
    main()
