"""Regression and failure injection. Always runs inside a disposable directory."""

import csv, importlib.util, json, re, shutil, subprocess, sys, tempfile
from starlette.requests import Request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
source = ROOT / "anu/scripts"
results = {}
with tempfile.TemporaryDirectory() as td:
    work = Path(td)
    raw = work / "data/raw/fred"
    raw.mkdir(parents=True)
    out = work / "data/processed"
    scripts = work / "scripts"
    scripts.mkdir()
    for code in ["L03", "V03", "P03"]:
        shutil.copy(next(source.glob(code + "_*")), scripts)

    def run(code):
        return subprocess.run(
            [sys.executable, str(next(scripts.glob(code + "_*")))], capture_output=True
        ).returncode

    inp = raw / "unemployment_monthly.csv"

    # Optional input is a locally supplied monthly snapshot with 1972–2026 coverage.
    # Otherwise use controlled synthetic rates, including a nine-month final year.
    def copy_input():
        if len(sys.argv) > 1:
            shutil.copyfile(sys.argv[1], inp)
            return
        groups = [
            ("LNS14000003", "White", 4),
            ("LNS14000006", "Black or African American", 8),
            ("LNS14000009", "Hispanic or Latino", 6),
            ("LNS14032183", "Asian", 3),
        ]
        with inp.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["date", "series_id", "race", "value"])
            for year in range(1972, 2027):
                for month in range(1, 10 if year == 2026 else 13):
                    for code, label, value in groups:
                        writer.writerow([f"{year}-{month:02}-01", code, label, value + month / 100])

    for mode in ["network", "empty", "range"]:
        spec = importlib.util.spec_from_file_location("loader", next(scripts.glob("L03_*")))
        loader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loader)

        def fetch(sid):
            if sid == "LNS14000006":
                if mode == "network":
                    raise OSError("simulated network failure")
                if mode == "empty":
                    return []
                if mode == "range":
                    return [("2021-12-01", "110.5")]
            return [("2021-12-01", "2.5")]

        loader._fetch = fetch
        inp.write_bytes(b"last good snapshot")
        try:
            status = loader.main()
        except Exception:
            status = -1
        results["preserve prior raw on " + mode] = (
            status == 1 and inp.read_bytes() == b"last good snapshot"
        )
    copy_input()
    results["process original"] = run("P03") == 0
    results["validate original"] = run("V03") == 0
    annual = out / "unemployment_annual.csv"
    ratio = out / "unemployment_ratio.csv"
    app = work / "app"
    shutil.copytree(ROOT / "app", app, ignore=shutil.ignore_patterns("data", "__pycache__"))
    data = app / "data"
    data.mkdir()
    for filename in ("unemployment_ratio.csv", "unemployment_recession_peaks.csv"):
        shutil.copy(out / filename, data)
    # Other panels are eagerly loaded during import and have no fixture rows.
    for name in ("income_ratio", "poverty_gap", "housing_ownership_gap"):
        (data / (name + ".csv")).write_text("")
    sys.path.insert(0, str(work))
    from app.routes_groupB import employment
    from app.routes_groupE import download_file

    req = Request(
        {
            "type": "http",
            "path": "/employment",
            "method": "GET",
            "scheme": "http",
            "headers": [],
            "server": ("testserver", 80),
            "query_string": b"",
        }
    )
    body = employment(req).body.decode()
    embedded = json.loads(re.search("var UEMP = (.+?);", body).group(1))
    exported = Path(download_file("unemployment_ratio.csv").path)
    assert exported.read_bytes() == ratio.read_bytes()
    with exported.open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(embedded) == len(rows) == 55
    assert 6 <= embedded[-1]["matched_months"] < 12
    for row, point in zip(rows, embedded):
        assert int(row["matched_months"]) == point["matched_months"]
        assert int(row["year"]) == point["year"]
        assert float(row["black_white_ratio"]) == point["ratio"]
        assert (f"{row['year']} is partial." in body) == (int(row["matched_months"]) < 12)
    results["download and embedded chart agree for every year"] = True
    print("Years", len(rows), "latest matched months", embedded[-1]["matched_months"])
    for mode in (
        "missing year",
        "duplicate year",
        "altered ratio",
        "dropped latest year",
        "duplicate annual",
    ):
        path = annual if mode == "duplicate annual" else ratio
        orig = path.read_text()
        rows = orig.splitlines()
        if mode == "missing year":
            rows.pop(17)
        if mode.startswith("duplicate"):
            rows.append(rows[-1])
        if mode == "altered ratio":
            row = rows[1].split(",")
            row[3] = "1.23"
            rows[1] = ",".join(row)
        if mode == "dropped latest year":
            rows.pop()
        path.write_text("\n".join(rows) + "\n")
        results["reject " + mode] = run("V03") == 1
        path.write_text(orig)
    for mode in [
        "duplicate month",
        "NaN",
        "missing month in one series",
        "invalid month",
        "wrong series label",
    ]:
        copy_input()
        with inp.open() as f:
            rows = list(csv.reader(f))
        j = next(j for j, r in enumerate(rows) if r[0] == "2023-07-01" and r[1] == "LNS14000006")
        if mode == "duplicate month":
            rows.append(rows[j])
        if mode == "NaN":
            rows[j][-1] = "nan"
        if mode == "missing month in one series":
            rows.pop(j)
        if mode == "invalid month":
            rows[j][0] = "2023-15-01"
        if mode == "wrong series label":
            rows[j][2] = "White"
        with inp.open("w", newline="") as f:
            csv.writer(f).writerows(rows)
        old = ratio.read_bytes()
        results["reject " + mode] = run("P03") != 0 and ratio.read_bytes() == old
for k, v in results.items():
    print("PASS" if v else "FAIL", k)
print(sum(results.values()), "of", len(results))
sys.exit(0 if all(results.values()) else 1)
