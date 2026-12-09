#!/usr/bin/env python3
"""Resolve the blocked seed fit and correct only the original Figure 7 MB:ME test.

No new whole-brain fit. Fits are voxelwise, so restricting the saved results
to valid voxels is equivalent to fitting within that mask. Replay only variable
blank voxels and three deterministic calibration voxels under the same lmerTest
model and runtime. Never use the old target or the effect size to select voxels.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

import nibabel as nib
import numpy as np
import rerun_ppi38 as j
from rerun_ppi38 import need, stage, REPORT as report

# Match 3dLMEr 24.3.10 runLME: sum coding, REML, type III, chi-square(2).
# A singular random intercept alone is not a failed fit.
REPLAY = r"""
suppressPackageStartupMessages({library(lme4); library(lmerTest); library(phia); library(snow)})
options(contrasts=c("contr.sum","contr.poly"))
d <- read.table("inputs.tsv",header=TRUE,stringsAsFactors=TRUE)
y <- as.matrix(read.table("check.tsv",header=FALSE))
form <- as.formula(paste("yy ~",commandArgs(TRUE)[1]))
stopifnot(nrow(d)==228, nrow(y)==228)
out <- matrix(0,ncol(y),1+7+228)
for(i in seq_len(ncol(y))) {
 d$yy <- y[,i]
 m <- tryCatch(suppressWarnings(lmer(form,data=d)), error=identity)
 if (inherits(m,"error")) {
   msg <- conditionMessage(m)
   message(msg)
   if (grepl("cannot allocate|namespace|cannot open|not found|not available|shared object|could not find",msg,ignore.case=TRUE)) stop(m)
   out[i,1] <- if (grepl("positive definite|singular|eigen|cholesky|not positive|downdated|rank deficient",msg,ignore.case=TRUE)) 4 else 1
   next
 }
 a <- suppressWarnings(anova(m,type=3))
 p <- a[["Pr(>F)"]]
 if(length(p)!=7 || any(!is.finite(p)) || any(p<=0 | p>1)) {out[i,1] <- 2; next}
 stopifnot(identical(rownames(a),c("HC","MB","ME","HC:MB","HC:ME","MB:ME","HC:MB:ME")))
 e <- unname(residuals(m))
 if(length(e)!=228 || any(!is.finite(e)) || diff(range(e))==0) {out[i,1] <- 3; next}
 out[i,] <- c(0,qchisq(p,2,lower.tail=FALSE),e)
}
write.table(out,"checked.tsv",sep="\t",quote=FALSE,col.names=FALSE,row.names=FALSE)
"""


def previous(base):
    pushed = json.loads((j.ROOT/"sequence_ppi38_retry_20261209.json").read_text())
    original = {k:v for k,v in pushed.items() if k != "runtime_checks"}
    def find(pattern, expected):
        for p in sorted(base.glob(pattern), reverse=True):
            if p.is_file() and json.loads(p.read_text()) == expected:
                return p.parent
        raise j.Stop("matching_archive_missing")
    need(original.get("active_model") == "zstat17" and
         original.get("reason") == "empty_in_mask_fits", "wrong_source")
    return (find("run-*/aggregate.json", original)/"zstat17",
            find("runtime-*/aggregate.json", pushed)/"private_conda")


def replay(out, runtime, y, stats, resid, candidates, ok):
    causes = np.zeros(len(ok), dtype=int)
    if not candidates.any():
        return causes
    # Confirm identical response order, fit and statistic mapping before use.
    check = np.flatnonzero(ok)
    need(len(check) >= 3, "insufficient_controls")
    controls = check[[0,len(check)//2,-1]]
    ids = np.r_[controls, np.flatnonzero(candidates)]
    np.savetxt(out/"check.tsv", y[ids].T, fmt="%.17g", delimiter="\t")
    (out/"check.R").write_text(REPLAY)
    env = os.environ.copy()
    for k in ("R_HOME","R_ENVIRON","R_PROFILE","R_DEFAULT_PACKAGES"):
        env.pop(k, None)
    env.update(R_LIBS=str(runtime/"library"), R_LIBS_SITE="/dev/null", R_LIBS_USER="/dev/null",
               R_ENVIRON_USER="/dev/null", R_PROFILE_USER="/dev/null", OPENBLAS_NUM_THREADS="1",
               OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", PATH=str(runtime/"bin")+":"+env["PATH"])
    with (out/"replay.log").open("w") as f:
        r = subprocess.run([str(runtime/"bin/R"),"--vanilla","--slave","-f","check.R",
                            "--args",j.FORMULA], cwd=out, env=env, stdout=f, stderr=f)
    need(r.returncode == 0, "R_replay_failed")
    x = np.loadtxt(out/"checked.tsv")
    need(x.shape == (len(ids),236) and np.isfinite(x).all() and
         np.isin(x[:,0], [0,1,2,3,4]).all(), "replay_output")
    need(not x[:3,0].any() and np.allclose(x[:3,1:8],stats[controls],atol=1e-4,rtol=1e-4)
         and np.allclose(x[:3,8:],resid[controls],atol=1e-4,rtol=1e-4), "calibration_mismatch")
    report["diagnosis"]["calibration_matched"] = 3
    causes[ids] = x[:,0]
    for i,name in enumerate(("other_lmer_error","undefined_test","invalid_residuals","matrix_error"),1):
        report["diagnosis"][name] = int((causes==i).sum())
    # A successful replay is not evidence for dropping an originally blank voxel.
    # Accept only a reproduced valid zero statistic. Block unexplained discrepancies.
    failed = ids[3:][x[3:,0] != 0]
    need(np.all(stats[failed]==0) and
         np.all(resid[ids[3:][np.isin(x[3:,0], [1,4])]]==0), "inconsistent_failure")
    recovered = x[3:,0] == 0
    ii = ids[3:][recovered]
    report["diagnosis"]["successful_replays"] = int(len(ii))
    if len(ii):
        same = (np.all(x[3:][recovered,1:8] == 0,axis=1) &
                np.all(stats[ii] == 0,axis=1) &
                np.isclose(x[3:][recovered,8:],resid[ii],atol=1e-4,rtol=1e-4).all(axis=1))
        report["diagnosis"]["unexplained"] = int((~same).sum())
        need(same.all(), "unexplained_blank_fit")
    return causes


def diagnose(rows, ref, mask, old, stats, resid, out, runtime):
    zr = (resid==0).all(axis=1)
    zs = (stats==0).all(axis=1)
    blank = zr | zs
    target = old[mask]
    n = lambda x: int(np.count_nonzero(x))
    d = report["diagnosis"] = {"flagged":n(blank), "both_blank":n(zr & zs),
        "residuals_only_blank":n(zr & ~zs), "statistics_only_blank":n(zs & ~zr),
        "flagged_inside_old_target":n(blank & target)}
    need(n(blank)==222 and n(mask)==73921, "unexpected_source_fit")
    y = np.empty((n(mask),228),dtype=np.float32)
    bad = np.zeros(n(mask),bool)
    bad_variance = bad.copy()
    for i,feat in enumerate(rows.values()):
        for stem in ("zstat17","cope17","varcope17"):
            im = nib.load(str(feat/"stats"/(stem+".nii.gz")))
            need(j.same_grid(im,ref),"first_level_grid")
            a = j.volume(im)[mask]
            bad |= ~np.isfinite(a)
            if stem=="varcope17":
                bad_variance |= ~np.isfinite(a) | (a<=0)
                bad |= bad_variance
            if stem=="zstat17":
                y[:,i]=a
    # A single z=0 is valid. Check for *exact* absence of residual variation
    # after accounting for subject intercepts and coil-by-acquisition means.
    constant = np.ptp(y,axis=1)==0
    zero = (y==0).all(axis=1)
    repeated = y.reshape(len(y),38,6).astype(float)
    delta = repeated[:,:,1:]-repeated[:,:,:1]
    hc = np.array([key[1] for key in rows]).reshape(38,6)[:,0]
    no_error = np.logical_and.reduce([np.all(np.ptp(delta[:,hc==coil],axis=1)==0,axis=1)
                                      for coil in ("20ch","64ch")])
    structural = bad | constant | no_error
    for name, flag in (("invalid_cope_z_or_variance",bad),("invalid_varcope",bad_variance),("all_inputs_zero",zero),
                       ("constant_nonzero",constant & ~zero),("no_residual_variation",no_error & ~constant),
                       ("any_zero_z", (y==0).any(axis=1))):
        d[name] = {"in_intersection":n(flag),"among_flagged":n(flag & blank)}
    d["structural_exclusions"] = n(structural)
    candidates = blank & ~structural
    d["variable_flagged"] = n(candidates)
    stage("replay_flagged")
    causes = replay(out,runtime,y,stats,resid,candidates,~(blank | structural))
    keep = ~structural & (causes==0)
    need(keep.any() and not np.any(zr & keep) and np.all(np.any(resid[keep]!=0,axis=0)) and
         np.all(np.ptp(resid[keep],axis=1)>0), "invalid_retained_fit")
    valid = np.zeros_like(mask)
    valid[mask] = keep
    d.update(excluded=n(~keep), valid_voxels=n(keep), old_target_valid=n(target & keep))
    return valid


def finish(base,out):
    stage("verify_saved_seed_fit")
    j.dependencies()
    src,runtime = previous(base)
    rows = j.cohort(j.ROOT)
    # Rebuild the original input checksum (includes both sets of source files).
    # No analysis of contrast 13 is run here.
    ref, mask, old, key = j.inputs(j.ROOT,rows,out)
    folder = out/"zstat17"
    need((src/"fit.complete").read_text()==key+"zstat17" and
         (folder/"inputs.tsv").read_bytes()==(src/"inputs.tsv").read_bytes(),"source_changed")
    im = nib.load(str(j.dataset(src,"fit")))
    need(j.indices(im)=={t:i for i,t in enumerate(j.TERMS)},"brick_order")
    stats = np.asarray(j.aligned(im,ref).dataobj,dtype=np.float32)
    res = nib.load(str(j.dataset(src,"residuals")))
    resid = np.asarray(j.aligned(res,ref).dataobj,dtype=np.float32)
    need(resid.shape==mask.shape+(228,) and np.isfinite(resid).all() and
         np.isfinite(stats).all() and not np.any(resid[~mask]) and not np.any(stats[~mask])
         and np.all(stats>=0) and np.all(stats[mask].max(axis=0)>0),"invalid_saved_output")
    report.update(reused_seed_fit=True,residual_volumes=int(resid.shape[3]))
    stage("check_seed_inputs")
    valid = diagnose(rows,ref,mask,old,stats[mask],resid[mask],folder,runtime)
    correct(out,ref,valid,old,stats,resid)


def correct(out,ref,valid,old,stats,resid):
    stage("restrict_to_valid_voxels")
    work = out/"valid"/"zstat17"
    work.mkdir(parents=True)
    common = "../common.nii.gz"
    j.save_volume(work.parent/"common.nii.gz",valid.astype("uint8"),ref)
    need(np.array_equal(j.volume(nib.load(str(work.parent/"common.nii.gz"))),valid),"mask_save")
    effect = np.where(valid,stats[...,5],0).astype("float32")
    fit = work/"MBxME_chisq.nii.gz"
    j.save_volume(fit,effect,ref)
    # Each retained voxel has its original 228 residuals. -mask restricts the ACF.
    resfile = work/"residuals_masked.nii.gz"
    j.save_volume(resfile,np.where(valid[...,None],resid,0).astype("float32"),ref)
    text = j.run(work,"residual_acf",["3dFWHMx","-mask",common,"-acf","acf.1D","-input",str(resfile)],8)
    a,b,c,fwhm = j.acf_parameters(text)
    report.update(residual_acf=[a,b,c],effective_fwhm_mm=fwhm)
    j.run(work,"simulate",["3dClustSim","-mask",common,"-acf",str(a),str(b),str(c),
          "-iter",str(j.NITER),"-seed",str(j.SEED),"-pthr",str(j.P),"-athr","%.12g"%j.ALPHA,
          "-nodec","-prefix","sim"],8)
    stage("read_threshold")
    extent = j.extent(work/"sim.NN1_1sided.1D",int(valid.sum()))
    report["minimum_voxels"] = extent
    stage("original_target_overlap")
    results = j.clusters(work,"MB:ME",0,effect,ref,valid,old,extent,fit)
    hits = [x for x in results["clusters"] if x["overlap_old_figure7"]]
    need(report["diagnosis"]["old_target_valid"]>0,"no_evaluable_target")
    # Describe only support touching the original cluster, even if below extent.
    labels,_ = j.ndi.label(valid & (effect >= -2*np.log(j.P)),
                           j.ndi.generate_binary_structure(3,1))
    sizes = np.bincount(labels.ravel())
    touched = labels[old & (labels>0)]
    report["target_voxels_above_voxel_threshold"] = int(touched.size)
    report["largest_touching_extent"] = int(sizes[touched].max()) if touched.size else 0
    need(bool(hits)==(report["largest_touching_extent"]>=extent),"target_check")
    report.update(overlapping_clusters=hits,cluster_overlaps_original=bool(hits),
                  status="complete",stage="finished")


def main():
    os.umask(0o077)
    base = j.ROOT/"derivatives/ppi38_corrected"
    out = Path(tempfile.mkdtemp(prefix="figure7-",dir=base))
    j.log("Local diagnostics: "+str(out))
    report.pop("models")
    report.update(schema="figure7_seed_v1",contrast=17,effect="MB:ME",source_brick=5)
    try:
        finish(base,out)
    except Exception as exc:
        (out/"local_error.txt").write_text(traceback.format_exc())
        report["reason"] = str(exc) if isinstance(exc,j.Stop) else "local_error"
        if isinstance(exc,FileNotFoundError):
            report["reason"] = "missing_file"
    data = json.dumps(report,sort_keys=True,indent=2,allow_nan=False)
    (out/"aggregate.json").write_text(data+"\n")
    print(data)
    return 0 if report["status"]=="complete" else 2


if __name__=="__main__":
    sys.exit(main())
