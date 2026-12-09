#!/usr/bin/env python3
"""Two primary-sample PPI group fits. Run from the project root with python3 -B.

Only the fixed-schema aggregate on stdout may leave Linux1. Tables, commands,
logs, residuals, group images and cluster maps stay in a fresh private directory.
Exit 2 means the aggregate describes a blocked run, never a negative finding.
Use --reuse-fits RUN_DIRECTORY for recovery after a downstream error. This
requires the same input fingerprint and successful fit log for each reused fit.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import traceback

FORMULA = "HC+MB+ME+HC:MB+HC:ME+MB:ME+HC:MB:ME+(1|Subj)"
TERMS = ("HC", "MB", "ME", "HC:MB", "HC:ME", "MB:ME", "HC:MB:ME")
MODELS = (17, 13)
ACQS = tuple("mb%dme%d" % (b, e) for b in (1, 3, 6) for e in (1, 4))
P = .05
ALPHA = .05 / len(TERMS)
NITER = 10000
SEED = 123456789
TARGET = "derivatives/fsl/afni/MBxME_ppi_zstat17_thresh+tlrc.HEAD"
TOOLS = ("3dLMEr", "3dFWHMx", "3dClustSim", "3dClusterize")
MODULES = ("numpy", "pandas", "openpyxl", "nibabel", "scipy.ndimage")
REPORT = {"schema": "ppi38_v1", "status": "blocked", "models": {},
          "formula": FORMULA, "family_size_per_model": 7, "voxel_p": P,
          "cluster_alpha": ALPHA, "NN": 1, "tail": "upper_chisq_2df",
          "iterations": NITER, "simulation_seed": SEED}
ROOT = Path(__file__).resolve().parents[1]


def log(s):
    print(s, file=sys.stderr, flush=True)


class Stop(Exception):
    pass


def need(condition, code):
    # Only literal reason codes go into the public report.
    if not condition:
        raise Stop(code)


def stage(name):
    REPORT["stage"] = name
    log(name)


def dependencies():
    global np, pd, nib, ndi, manuscript_subjects
    missing = []
    for mod in MODULES:
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(mod)
    REPORT["missing_modules"] = missing
    REPORT["missing_tools"] = [t for t in TOOLS if not shutil.which(t)]
    need(not missing and not REPORT["missing_tools"], "dependencies")
    import numpy as np
    import pandas as pd
    import nibabel as nib
    import scipy.ndimage as ndi
    from reextract_motor_model2 import manuscript_subjects


def cohort(root):
    ids = manuscript_subjects(root)
    need(len(ids) == len(set(ids)) == 38, "cohort_count")
    demo = pd.read_excel(root / "code/multiecho-pilot_Demographics.xlsx",
                         usecols=["Subject", "Headcoil"])
    chosen = demo[demo.Subject.astype(str).isin(ids)]
    need(len(chosen) == 38 and set(chosen.Headcoil) == {20, 64}, "demographics")
    coils = {str(r.Subject): "%dch" % r.Headcoil for r in chosen.itertuples()}
    need(Counter(coils.values()) == {"20ch": 16, "64ch": 22}, "coil_counts")
    # Rebuild, then independently match every cell against each original table.
    expected = {}
    for s in ids:
        for a in ACQS:
            rel = ("derivatives/fsl/sub-%s/L1_task-sharedreward_model-1_type-ppi_"
                   "seed-VS_thr5_acq-%s_sm-0_denoising-base.feat" % (s, a))
            expected[("sub-"+s, coils[s], a[:3].upper(), a[3:].upper())] = Path(rel)
    for k in MODELS:
        table = root / ("code/outputs/tables/LME_table_corrected_ppi-zstat%d.txt" % k)
        lines = [line.split() for line in table.read_text().splitlines() if line.strip()]
        need(lines[0] == ["Subj", "HC", "MB", "ME", "InputFile"], "table_header")
        seen = set()
        for row in lines[1:]:
            if not row[0].startswith("sub-") or row[0][4:] not in coils:
                continue
            key = tuple(row[:4])
            need(len(row) == 5 and key in expected and key not in seen, "table_cells")
            suffix = expected[key] / ("stats/zstat%d.nii.gz" % k)
            need(row[4].endswith("/" + str(suffix)), "table_image")
            seen.add(key)
        need(seen == set(expected) and len(seen) == 228, "table_incomplete")
    REPORT["sample"] = {"participants": 38, "by_coil": dict(Counter(coils.values())),
                        "runs_per_person": 6, "rows_per_model": len(expected),
                        "both_archived_tables_matched": True}
    return {key: root / value for key, value in expected.items()}


def check_contrasts(feat):
    raw = (feat / "design.con").read_text()
    names = dict(re.findall(r"(?m)^/ContrastName(\d+)[ \t]+([^\r\n]+)", raw))
    mat = raw.split("/Matrix", 1)
    need(len(mat) == 2, "contrast_matrix")
    rows = [line.split() for line in mat[1].splitlines() if line.strip()]
    for k, label, weights in [(13, "Rew>Pun", {18: -1, 20: 1, 21: -1, 23: 1}),
                              (17, "phys", {13: 1})]:
        need(len(rows) >= k and names.get(str(k), "").strip() == label, "contrast_label")
        vector = np.asarray(rows[k-1], dtype=float)
        truth = np.zeros_like(vector)
        need(len(vector) >= max(weights), "contrast_columns")
        for column, weight in weights.items():
            truth[column-1] = weight
        need(np.array_equal(vector, truth), "contrast_weights")


def same_grid(im, ref):
    return (im.shape[:3] == ref.shape[:3] and
            np.allclose(im.affine, ref.affine, atol=.001, rtol=0))


def aligned(im, ref):
    # AFNI may store axes in a different order. Only lossless permutations/flips.
    if not same_grid(im, ref):
        ori = nib.orientations
        im = im.as_reoriented(ori.ornt_transform(ori.io_orientation(im.affine),
                                                 ori.io_orientation(ref.affine)))
    need(same_grid(im, ref), "native_grid_mismatch")
    return im


def volume(im):
    need(len(im.shape) == 3 or (len(im.shape) == 4 and im.shape[3] == 1), "expected_3d")
    return np.asarray(im.dataobj, dtype=np.float32).reshape(im.shape[:3])


def save_volume(path, data, ref):
    img = nib.Nifti1Image(data, ref.affine)
    img.set_sform(ref.affine, code=4)
    img.set_qform(ref.affine, code=4)
    img.header.set_xyzt_units("mm")
    nib.save(img, str(path))


def inputs(root, rows, out):
    ref = nib.load(str(next(iter(rows.values())) / "stats/zstat17.nii.gz"))
    need(ref.shape[:3] == (57, 70, 54) and
         np.allclose(nib.affines.voxel_sizes(ref.affine), (2.7, 2.7, 2.97),
                     atol=.001, rtol=0), "unexpected_ppi_grid")
    mask = np.ones(ref.shape[:3], dtype=bool)
    tables = {k: ["Subj\tHC\tMB\tME\tInputFile\n"] for k in MODELS}
    fingerprint = hashlib.sha256((FORMULA + "|type3|ppi38_v1").encode())
    for key, feat in rows.items():
        check_contrasts(feat)
        im = nib.load(str(feat / "mask.nii.gz"))
        need(same_grid(im, ref), "mask_grid")
        data = volume(im)
        need(np.isfinite(data).all() and np.any(data > .5), "bad_run_mask")
        mask &= data > .5
        for k in MODELS:
            path = feat / ("stats/zstat%d.nii.gz" % k)
            stat = nib.load(str(path))
            need(same_grid(stat, ref), "statistic_grid")
            x = volume(stat)
            need(np.isfinite(x).all() and np.any(x[data > .5] != 0), "invalid_zstat")
            # A valid zero is data. Never create coverage by thresholding a z-map.
            fingerprint.update(path.read_bytes())
            tables[k].append("\t".join((*key, str(path))) + "\n")
    need(mask.any(), "empty_intersection")
    target = volume(aligned(nib.load(str(root / TARGET)), ref)) != 0
    REPORT["coverage"] = {"definition": "intersection_of_228_L1_PPI_masks",
                          "voxels": int(mask.sum()), "old_target": int(target.sum()),
                          "old_target_inside": int((target & mask).sum())}
    # The previously audited target is a grid check only, never a selection mask.
    need(target.sum() == 140 and (target & mask).sum() == 122, "native_overlap_mismatch")
    save_volume(out / "common.nii.gz", mask.astype("uint8"), ref)
    fingerprint.update(mask.tobytes())
    fingerprint.update(ref.affine.tobytes())
    for k, lines in tables.items():
        sub = out / ("zstat%d" % k)
        sub.mkdir()
        data = "".join(lines)
        fingerprint.update(data.encode())
        (sub / "inputs.tsv").write_text(data)
    REPORT["contrast_vectors_checked"] = len(rows) * 2
    return ref, mask, target, fingerprint.hexdigest()


def run(folder, name, args, threads=1):
    stage(name)
    env = os.environ.copy()
    env.update(OMP_NUM_THREADS=str(threads), OPENBLAS_NUM_THREADS="1",
               MKL_NUM_THREADS="1", VECLIB_MAXIMUM_THREADS="1", AFNI_COMPRESSOR="NONE")
    with (folder / "commands.jsonl").open("a") as fp:
        print(json.dumps(args), file=fp)
    with (folder / (name+".stdout")).open("w") as stdout, \
         (folder / (name+".stderr")).open("w") as stderr:
        proc = subprocess.run(args, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                              stdout=stdout, stderr=stderr)
    if name == "fit":
        # R/AFNI wrapper versions can exit successfully after a package error.
        messages = "\n".join((folder / ("fit." + stream)).read_text(errors="replace")
                             for stream in ("stdout", "stderr"))
        tags = {"R_package": r"there is no package|package or namespace load failed|not installed",
                "R_version": r"not a BUILTIN function|namespace .*is being loaded, but",
                "R_launcher": r"Rscript:.*not found|R:.*not found|bad interpreter|AFNI_Batch_R:.*No such",
                "AFNI_io": r"cannot open|failed to read|failed to open|no such file or directory",
                "memory": r"cannot allocate|out of memory|oom-kill",
                "fit_failure": r"execution halted|failed to converge at the test|fatal error"}
        flags = [tag for tag, pattern in tags.items() if re.search(pattern, messages, re.I)]
        REPORT["models"][REPORT["active_model"]]["fit_log_flags"] = flags
        if proc.returncode == 0 and "fit_failure" in flags:
            raise Stop("fit_log_error")
    if proc.returncode:
        REPORT["tool_exit"] = proc.returncode
        raise Stop("command_failed")
    return (folder / (name+".stdout")).read_text(errors="replace")


def dataset(folder, prefix):
    paths = list(folder.glob(prefix+"+*.HEAD"))
    need(len(paths) == 1, "missing_or_ambiguous_afni_output")
    return paths[0]


def fit(folder, jobs, key, previous):
    if previous and (previous / "fit.complete").exists():
        need((previous / "fit.complete").read_text() == key, "different_fit_inputs")
        source = previous
    else:
        source = folder
        run(folder, "fit", ["3dLMEr", "-prefix", "fit", "-jobs", str(jobs),
                            "-mask", "../common.nii.gz", "-resid", "residuals",
                            "-model", FORMULA, "-SS_type", "3", "-dataTable", "@inputs.tsv"])
    fitfile, residuals = (dataset(source, p) for p in ("fit", "residuals"))
    if source == folder:
        (folder / "fit.complete").write_text(key)
    else:
        (folder / "reused_from.txt").write_text(str(source))
    return fitfile, residuals


def indices(im):
    info = im.header.info
    labels = info.get("BRICK_LABS", "").rstrip("~").split("~")
    syms = info.get("BRICK_STATSYM", "").rstrip("~;").split(";")
    need(len(labels) == len(syms) == im.shape[3] == 7, "omnibus_count")
    found = {}
    for i, (label, symbol) in enumerate(zip(labels, syms)):
        norm = re.sub(r"[\s_-]+", "", label).lower()
        term = next((t for t in TERMS if norm == t.lower()+"chisq"), None)
        need(term and term not in found and re.fullmatch(r"chisq\(2(?:\.0+)?\)",
             symbol.replace(" ", ""), re.I), "unexpected_omnibus_statistic")
        found[term] = i
    return found


def acf_parameters(stdout):
    numeric = []
    for line in stdout.splitlines():
        try:
            row = [float(x) for x in line.split()]
        except ValueError:
            continue
        if len(row) == 4:
            numeric.append(row)
    need(bool(numeric), "acf_output")
    a, b, c, fwhm = numeric[-1]
    need(all(map(math.isfinite, numeric[-1])) and 0 <= a <= 1 and min(b,c,fwhm) > 0,
         "invalid_residual_acf")
    return a, b, c, fwhm


def extent(table, nvox):
    # Exactly one p and alpha. Never take a nearby column or the old 78.
    s = table.read_text()
    need(re.search(r"(?i)1-sided thresholding", s) and re.search(r"-NN\s+1\b", s),
         "wrong_simulation_table")
    n = re.search(r"(\d+) voxels in mask", s)
    need(n and int(n[1]) == nvox, "simulation_mask_count")
    header = [line.split("|")[-1].split() for line in s.splitlines()
              if "pthr" in line and "|" in line]
    rows = [line.split() for line in s.splitlines() if line.strip() and
            not line.lstrip().startswith("#")]
    need(len(header) == len(rows) == 1 and len(header[0]) == 1 and len(rows[0]) == 2
         and abs(float(header[0][0])-ALPHA) < .0000051
         and abs(float(rows[0][0])-P) < 1e-7, "simulation_p_or_alpha")
    size = float(rows[0][1])
    need(1 <= size <= nvox and size == int(size), "invalid_nodec_cutoff")
    return int(size)


def clusters(folder, term, brick, values, ref, mask, target, minimum, fitfile):
    # For chi-square(2), Pr(X >= x) = exp(-x/2). Do not halve p.
    cutoff = -2 * math.log(P)
    stem = term.replace(":", "x")
    labels, _ = ndi.label(mask & (values >= cutoff), ndi.generate_binary_structure(3, 1))
    sizes = np.bincount(labels.ravel())
    kept = sorted((i for i in range(1, len(sizes)) if sizes[i] >= minimum),
                  key=lambda i: -sizes[i])
    selected = np.isin(labels, kept)
    path = folder / (stem + ".nii.gz")
    # No cluster is a valid result. Do not infer it from a missing AFNI file.
    if kept:
        run(folder, "cluster_"+stem, ["3dClusterize", "-inset", str(fitfile),
            "-mask", "../common.nii.gz", "-ithr", str(brick), "-NN", "1",
            "-1sided", "RIGHT_TAIL", "%.12g" % cutoff, "-clust_nvox", str(minimum),
            "-pref_map", path.name])
        afni = volume(aligned(nib.load(str(path)), ref))
        need(np.array_equal(afni != 0, selected), "cluster_crosscheck_mask")
        need(sorted(np.unique(afni[selected], return_counts=True)[1].tolist()) ==
             sorted(int(sizes[i]) for i in kept), "cluster_crosscheck_sizes")
    else:
        save_volume(path, np.zeros(mask.shape, dtype="int16"), ref)
    summary = []
    for i in kept:
        voxels = np.argwhere(labels == i)
        peak = voxels[values[tuple(voxels.T)].argmax()]
        xyz = lambda v: np.round(nib.affines.apply_affine(ref.affine, v), 2).tolist()
        item = {"voxels": int(sizes[i]), "peak_chisq": round(float(values[tuple(peak)]), 5),
                "peak_mm_RAS": xyz(peak), "centroid_mm_RAS": xyz(voxels.mean(axis=0))}
        if term == "MB:ME":
            item["overlap_old_figure7"] = int(np.count_nonzero(target & (labels == i)))
        summary.append(item)
    return {"brick": brick, "cluster_count": len(kept), "clusters": summary}


def analyze(k, out, jobs, inputs_checked, previous):
    ref, mask, old, key = inputs_checked
    name = "zstat%d" % k
    folder = out / name
    REPORT["active_model"] = name
    model = REPORT["models"][name] = {}
    stage("prepare_fit")
    earlier = previous / name if previous else None
    fitfile, residuals = fit(folder, jobs, key + name, earlier)
    stage("check_fit")
    model["reused"] = fitfile.parent != folder
    fitimg = nib.load(str(fitfile))
    order = indices(fitimg)
    stats = np.asarray(aligned(fitimg, ref).dataobj, dtype=np.float32)
    need(np.isfinite(stats[mask]).all() and np.all(stats[mask] >= 0) and
         not np.any(stats[~mask]) and np.all(stats[mask].max(axis=0) > 0), "invalid_fit")
    resid = aligned(nib.load(str(residuals)), ref)
    need(resid.shape == mask.shape+(228,), "residual_dimensions")
    data = np.asarray(resid.dataobj, dtype=np.float32)
    need(np.isfinite(data).all() and not np.any(data[~mask]) and
         np.all(np.any(data[mask] != 0, axis=0)), "invalid_residuals")
    blank = mask & (np.all(data == 0, axis=-1) | np.all(stats == 0, axis=-1))
    model["blank_fit_voxels"] = int(blank.sum())
    model["residual_volumes"] = int(data.shape[3])
    del data, resid
    need(not blank.any(), "empty_in_mask_fits")
    stdout = run(folder, "residual_acf", ["3dFWHMx", "-mask", "../common.nii.gz",
                 "-acf", "acf.1D", "-input", str(residuals)], jobs)
    a, b, c, fwhm = acf_parameters(stdout)
    model["residual_acf"] = [a, b, c]
    model["effective_fwhm_mm"] = fwhm
    run(folder, "simulate", ["3dClustSim", "-mask", "../common.nii.gz",
        "-acf", str(a), str(b), str(c), "-iter", str(NITER), "-seed", str(SEED),
        "-pthr", str(P), "-athr", "%.12g" % ALPHA, "-nodec", "-prefix", "sim"], jobs)
    stage("read_nn1_upper")
    minimum = extent(folder / "sim.NN1_1sided.1D", int(mask.sum()))
    model["minimum_voxels"] = minimum
    model["effects"] = {}
    for term in TERMS:
        stage("check_" + term.replace(":", "x"))
        i = order[term]
        model["effects"][term] = clusters(folder, term, i, stats[..., i], ref, mask,
                                           old, minimum, fitfile)
    model["all_seven_checked"] = True
    log("%s completed. NN1 minimum %d voxels." % (name, minimum))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--reuse-fits", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    base = ROOT / "derivatives/ppi38_corrected"
    base.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix=datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%SZ-"),
                                dir=str(base)))
    log("Local results and diagnostic logs: " + str(out))
    try:
        stage("dependencies")
        need(1 <= args.jobs <= 64, "invalid_jobs")
        need(not re.search(r"\s", str(ROOT)), "project_path_spaces")
        dependencies()
        previous = args.reuse_fits.resolve() if args.reuse_fits else None
        if previous:
            need(previous.parent == base.resolve() and previous.name.startswith("run-")
                 and previous.is_dir(), "invalid_reuse_directory")
        REPORT["jobs"] = args.jobs
        if shutil.which("afni"):
            try:
                version = subprocess.run(["afni", "-ver"], capture_output=True, cwd=out,
                                         text=True, timeout=15)
                match = re.search(r"AFNI_([0-9]{2}\.[0-9]\.[0-9]{1,3})\b", version.stdout)
                if match:
                    REPORT["afni_version"] = match[1]
            except (OSError, subprocess.SubprocessError, UnicodeError):
                pass
        stage("cohort_and_archived_tables")
        rows = cohort(ROOT)
        stage("check_228_runs")
        checked = inputs(ROOT, rows, out)
        log("Verified 38 participants, 228 PPI runs, two contrasts and native intersection.")
        for k in MODELS:
            analyze(k, out, args.jobs, checked, previous)
        REPORT.pop("active_model", None)
        REPORT.update(status="complete", stage="finished")
    except Exception as exc:
        (out / "local_error.txt").write_text(traceback.format_exc())
        REPORT["reason"] = str(exc) if isinstance(exc, Stop) else "local_exception"
        if isinstance(exc, (OSError, ValueError, ImportError, KeyError, IndexError)):
            REPORT["error_kind"] = next(t.__name__ for t in
                (FileNotFoundError, PermissionError, OSError, ValueError, ImportError,
                 KeyError, IndexError) if isinstance(exc, t))
        log("BLOCKED. See local_error.txt and the local command logs. No null result implied.")
    aggregate = json.dumps(REPORT, indent=2, sort_keys=True, allow_nan=False) + "\n"
    (out / "aggregate.json").write_text(aggregate)
    sys.stdout.write(aggregate)
    return 0 if REPORT["status"] == "complete" else 2


if __name__ == "__main__":
    sys.exit(main())
