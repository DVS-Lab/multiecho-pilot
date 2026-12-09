#!/usr/bin/env python3
"""Check AFNI's R runtime on synthetic voxels, then run the unmodified PPI job.
--setup permits a private R library and, if needed, a dedicated Conda prefix.
Logs and package setup remain private. Only the aggregate JSON goes to stdout.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import urllib.request

import rerun_ppi38 as job

PACKAGES = ("Matrix", "lme4", "lmerTest", "car", "phia", "snow")
SOURCES = {
    "phia": ("0.3-2", "45b9444d67057f3a7dcc91004ebc3bd658559cd352f140aeb05fd72fecd6925e"),
    "snow": ("0.4-4", "84587f46f222a96f3e2fde10ad6ec6ddbd878f4e917cd926d632f61a87db13c9"),
}
CHECK = """
cat("VERSION R ", as.character(getRversion()), "\\n", sep="")
for (p in c("Matrix","lme4","lmerTest","car","phia","snow")) {
  ok <- tryCatch({loadNamespace(p); TRUE}, error=function(e){message(conditionMessage(e)); FALSE})
  cat("VERSION ",p," ",if (ok) as.character(packageVersion(p)) else "unavailable","\\n",sep="")
}
"""
DIAGNOSTICS = {
    "R_io": r"failed to load R_io|missing R_io|unable to load shared object.*R_io",
    "shared_library": r"undefined symbol|cannot open shared object|not found.*required by",
    "R_abi": r"not a BUILTIN|ABI version mismatch|cholmod_.*provided",
    "namespace": r"package or namespace load failed|namespace .*is being loaded",
    "workers": r"checkForRemoteErrors|failed to connect|cannot open the connection",
    "AFNI_table": r"Error parsing input|dimension mismatch|Error processing input",
    "R_packages": r"there is no package|not installed|unable to access index",
    "AFNI_model": r"model test failed|model test failure",
    "repository": r"unavailableinvalidchannel|condahttperror|could not resolve|certificate verify failed",
    "solver": r"unsatisfiable|packagesnotfounderror|could not solve",
    "disk": r"no space left|disk quota exceeded",
}
VERSION = r"[0-9]+(?:[.-][0-9]+){1,4}"


def classify(text):
    # Match fixed labels only, never copy error messages, names or file paths.
    packages = [p for p in PACKAGES if re.search(
        r"(?:there is no package (?:called )?|package or namespace load failed for |"
        r"package )['\"‘’\x60]?" + re.escape(p) + r"\b[^\n]*(?:not installed|failed|$)",
        text, re.I | re.M)]
    return {"package_error_mentions": packages, "diagnostics": [
        k for k, pat in DIAGNOSTICS.items() if re.search(pat, text, re.I)]}


def logs(folder):
    return "\n".join(p.read_text(errors="replace")[-100000:] for p in folder.iterdir()
                     if p.name in ("fit.stdout", "fit.stderr") or p.suffix in (".log", ".Rout"))


def command(folder, label, args, env, limit):
    with (folder / (label+".log")).open("w") as f:
        return subprocess.run(args, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                              stdout=f, stderr=subprocess.STDOUT, timeout=limit).returncode


def probe(folder, env):
    if not shutil.which("R", path=env["PATH"]):
        return {}
    if command(folder, "packages", ["R", "--vanilla", "--slave", "-e", CHECK], env, 120):
        return {}
    data = (folder / "packages.log").read_text(errors="replace")
    return {p:v for p,v in re.findall(r"(?m)^VERSION (\w+) ("+VERSION+r"|unavailable)\s*$", data)
            if p in PACKAGES + ("R",)}


def repair(folder, env, pkg):
    version, digest = SOURCES[pkg]
    file = folder / (pkg+"_"+version+".tar.gz")
    for base in ("https://cloud.r-project.org/src/contrib/",
                 "https://cran.r-project.org/src/contrib/",
                 "https://cran.r-project.org/src/contrib/Archive/"+pkg+"/"):
        try:
            with urllib.request.urlopen(base+file.name, timeout=30) as stream:
                payload = stream.read(2_000_000)
        except OSError:
            continue
        if hashlib.sha256(payload).hexdigest() == digest:
            file.write_bytes(payload)
            break
    else:
        raise job.Stop("cran_source_unavailable_or_checksum")
    lib = folder / "library"
    if command(folder, "install_"+pkg, ["R","CMD","INSTALL","-l",str(lib),str(file)], env, 240):
        raise job.Stop("local_install_failed")


def synthetic(folder, env, jobs):
    import nibabel as nib
    import numpy as np
    rng = np.random.default_rng(389)
    shape = (7, 7, 7)
    affine = np.diag([2.7, 2.7, 2.97, 1.0])
    affine[:3, 3] = [-8.1, -8.1, -8.91]
    ref = nib.Nifti1Image(np.zeros(shape, dtype="uint8"), affine)
    mask = np.zeros(shape, dtype=bool)
    mask[2:5, 2:5, 2:5] = True
    job.save_volume(folder / "mask.nii.gz", mask.astype("uint8"), ref)
    lines = ["Subj HC MB ME InputFile"]
    for i in range(38):
        offset = rng.normal(size=shape)
        for a in job.ACQS:
            path = folder / ("dummy%d.nii.gz" % len(lines))
            y = (offset + rng.normal(size=shape)).astype("float32")
            job.save_volume(path, y, ref)
            lines.append("mock%d %dch %s %s %s" % (
                i, 20 if i < 16 else 64, a[:3].upper(), a[3:].upper(), path))
    (folder / "dummy.tsv").write_text("\n".join(lines)+"\n")
    args = ["3dLMEr","-prefix","fit","-jobs",str(jobs),"-mask","mask.nii.gz",
            "-resid","residuals","-model",job.FORMULA,"-SS_type","3","-dataTable","@dummy.tsv"]
    if command(folder, "test_fit", args, env, 600):
        raise job.Stop("synthetic_AFNI_failed")
    fit = nib.load(str(job.dataset(folder,"fit")))
    job.indices(fit)
    res = nib.load(str(job.dataset(folder,"residuals")))
    for im, count in ((fit,7),(res,228)):
        x = np.asarray(job.aligned(im, ref).dataobj)
        job.need(x.shape == shape+(count,) and np.isfinite(x).all() and not np.any(x[~mask])
                 and np.all(np.any(x[mask] != 0, axis=0)) and np.all(np.any(x[mask] != 0, axis=1)),
                 "invalid_synthetic_output")


def attempt(base, name, jobs, setup, audit):
    folder = base / name
    folder.mkdir()
    info = audit[name] = {"stage":"R_checks"}
    env = os.environ.copy()
    env.update(OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1",
               VECLIB_MAXIMUM_THREADS="1", AFNI_COMPRESSOR="NONE")
    try:
        if name == "private_conda":
            info["stage"] = "conda"
            conda = shutil.which("conda") or os.environ.get("CONDA_EXE")
            job.need(conda and Path(conda).is_file(), "conda_unavailable")
            prefix = folder / "env"
            job.log("Creating a private conda-forge R environment for AFNI.")
            if command(folder, "create", [conda, "create", "--yes", "--prefix", str(prefix),
                    "--override-channels", "-c", "conda-forge", "--no-default-packages",
                    "r-base>=4.4,<4.6", "r-lme4", "r-lmertest", "r-car", "r-snow"], env, 1800):
                raise job.Stop("conda_create_failed")
            for k in ("R_HOME","R_LIBS","R_ENVIRON","R_PROFILE","R_DEFAULT_PACKAGES"):
                env.pop(k, None)
            env.update(R_LIBS_SITE="/dev/null", R_LIBS_USER="/dev/null",
                       R_ENVIRON_USER="/dev/null", R_PROFILE_USER="/dev/null")
            # Expose only the private R executables. Keep Python and AFNI unchanged.
            shim = folder / "bin"
            shim.mkdir()
            for program in ("R", "Rscript"):
                (shim / program).symlink_to(prefix / "bin" / program)
            env["PATH"] = str(shim)+os.pathsep+env["PATH"]
        info["stage"] = "R_checks"
        lib = folder / "library"
        lib.mkdir()
        env["R_LIBS"] = os.pathsep.join(filter(None, (str(lib), env.get("R_LIBS"))))
        versions = info["initial"] = probe(folder, env)
        job.need("R" in versions, "R_unavailable")
        missing = [p for p in PACKAGES if versions.get(p,"unavailable")=="unavailable"]
        if missing:
            job.need(setup and set(missing).issubset(SOURCES), "R_dependencies_unavailable")
            for pkg in missing:
                info["stage"] = "private_"+pkg
                job.log("Installing checked source in a private library: "+pkg)
                repair(folder, env, pkg)
            versions = probe(folder, env)
        info["versions"] = versions
        job.need(all(versions.get(p,"unavailable")!="unavailable" for p in PACKAGES),
                 "R_dependencies_unavailable")
        info["stage"] = "synthetic_AFNI"
        job.log("Testing the actual 3dLMEr launcher and workers on 27 synthetic voxels.")
        synthetic(folder, env, jobs)
        info["stage"] = "passed"
        return env
    except Exception as exc:
        (folder / "exception.txt").write_text(traceback.format_exc())
        info["reason"] = (str(exc) if isinstance(exc,job.Stop) else
                          "timeout" if isinstance(exc,subprocess.TimeoutExpired) else "local_error")
        info.update(classify(logs(folder)))
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", action="store_true", help="Allow private R dependency setup")
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()
    os.umask(0o077)
    base = job.ROOT / "derivatives/ppi38_corrected"
    base.mkdir(exist_ok=True,parents=True)
    work = Path(tempfile.mkdtemp(dir=str(base),prefix="runtime-"))
    job.log("Private runtime files: "+str(work))
    report = {"schema":"ppi38_v1","status":"blocked","stage":"runtime"}
    audit = {}
    try:
        job.need(1 <= args.jobs <= 64,"invalid_jobs")
        prior = sorted(base.glob("run-*/zstat17/fit.stderr"))
        if prior:
            audit["previous_fit"] = classify(logs(prior[-1].parent))
        job.dependencies()
        env = attempt(work,"current_R",args.jobs,args.setup,audit)
        if not env and args.setup:
            env = attempt(work,"private_conda",args.jobs,True,audit)
        job.need(env is not None,"R_or_AFNI_preflight")
        report["stage"] = "study"
        job.log("Preflight passed. Starting unchanged 38-participant PPI workflow.")
        cmd = [sys.executable,"-B",str(job.ROOT/"code/rerun_ppi38.py"),"--jobs",str(args.jobs)]
        with (work/"study.json").open("x") as f:
            code = subprocess.run(cmd,cwd=job.ROOT,env=env,stdout=f).returncode
        data = json.loads((work/"study.json").read_text())
        job.need(data.get("schema")=="ppi38_v1" and (code, data.get("status")) in
                 ((0,"complete"),(2,"blocked")), "unexpected_study_status")
        report = data
    except Exception as exc:
        (work/"exception.txt").write_text(traceback.format_exc())
        report["reason"] = str(exc) if isinstance(exc, job.Stop) else "local_runtime_error"
        for field in ("missing_tools","missing_modules"):
            if field in job.REPORT:
                report[field] = job.REPORT[field]
    report["runtime_checks"] = audit
    payload = json.dumps(report,indent=2,sort_keys=True,allow_nan=False)+"\n"
    (work/"aggregate.json").write_text(payload)
    sys.stdout.write(payload)
    return 0 if report["status"]=="complete" else 2


if __name__=="__main__":
    sys.exit(main())
