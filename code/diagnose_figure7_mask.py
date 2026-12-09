#!/usr/bin/env python3
"""Figure 7 only: saved 38-person fit, excluding verified all-zero blank fits.

No model or replay is run. VARCOPE is a diagnostic, never a mask input for
the correction. Only fixed-label aggregate counts and group results leave Linux1.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import traceback

import nibabel as nib
import numpy as np
from scipy import ndimage as ndi, special

import rerun_ppi38 as j
from rerun_ppi38 import REPORT as report, need, stage
from finish_figure7 import correct


def n(x):
    return int(np.count_nonzero(x))


def saved(base, out):
    retry = json.loads((j.ROOT/"sequence_ppi38_retry_20261209.json").read_text())
    retry.pop("runtime_checks", None)
    need(retry["active_model"] == "zstat17" and retry["reason"] == "empty_in_mask_fits"
         and retry["models"]["zstat17"]["fit_log_flags"] == [], "wrong_retry")
    rows = j.cohort(j.ROOT)
    # Original checksum covers both contrasts. Only 17 is analyzed.
    ref, mask, old, key = j.inputs(j.ROOT, rows, out)
    src = None
    for p in sorted(base.glob("run-*/aggregate.json"), reverse=True):
        folder = p.parent/"zstat17"
        if (json.loads(p.read_text()) == retry and (folder/"fit.complete").is_file()
            and (folder/"fit.complete").read_text() == key+"zstat17"
            and (folder/"inputs.tsv").read_bytes() == (out/"zstat17/inputs.tsv").read_bytes()):
            src = folder
            break
    need(src is not None, "no_matching_saved_fit")
    def get(stem):
        im = nib.load(str(j.dataset(src,stem)))
        if stem == "fit":
            need(j.indices(im) == dict(zip(j.TERMS,range(7))), "brick_order")
        x = np.asarray(j.aligned(im,ref).dataobj, dtype=np.float32)
        need(np.isfinite(x).all() and not np.any(x[~mask]), "invalid_saved_image")
        return x
    stats, resid = get("fit"), get("residuals")
    need(resid.shape == mask.shape+(228,) and np.all(stats>=0)
         and np.all(stats[mask].max(axis=0)>0), "invalid_fit")
    report.update(reused_seed_fit=True, residual_volumes=228)
    return rows, ref, mask, old, stats, resid


def analysis_mask(rows, ref, mask, old, stats, resid):
    # Require three independent signatures at exactly the same voxels.
    empty_stats = np.all(stats[mask] == 0, axis=1)
    empty_resid = np.all(resid[mask] == 0, axis=1)
    all_zero = np.ones(n(mask), bool)
    for feat in rows.values():
        im = nib.load(str(feat/"stats/zstat17.nii.gz"))
        need(j.same_grid(im,ref), "z_grid")
        z = j.volume(im)[mask]
        need(np.isfinite(z).all(), "nonfinite_z")
        all_zero &= z == 0
    need(n(mask)==73921 and n(all_zero)==222 and np.array_equal(empty_stats,all_zero)
         and np.array_equal(empty_resid,all_zero), "unexplained_blanks")
    keep = np.zeros_like(mask)
    keep[mask] = ~all_zero
    need(np.all(np.ptp(resid[keep],axis=1)>0) and np.all(np.any(resid[keep]!=0,axis=0)),
         "degenerate_saved_residuals")
    report["diagnosis"] = dict(excluded=n(all_zero), valid_voxels=n(keep),
        blank_in_target=n(all_zero & old[mask]), old_target_valid=n(keep & old))
    need(n(keep)==73699 and n(keep & old)==122, "unexpected_intersection")
    return keep


def audit(rows, ref, mask, keep, old):
    # Pair at the observation level, before collapsing across the 228 runs.
    groups = {"blank":~keep[mask], "retained":keep[mask], "retained_target":(old & keep)[mask]}
    totals = {k:{} for k in groups}
    counts = np.zeros(n(mask), np.int32)
    available = {}
    for feat in rows.values():
        def read(name, required=False):
            path = feat/(name+".nii.gz")
            if path.is_file():
                im = nib.load(str(path))
                if j.same_grid(im,ref):
                    available[name] = available.get(name,0)+1
                    return j.volume(im)[mask].astype(float)
            need(not required, "audit_missing_image")
            return np.full(n(mask), np.nan)
        z, c, v = [read("stats/"+stem+"17",True) for stem in ("zstat","cope","varcope")]
        t, sigma, total = read("stats/tstat17"),read("stats/sigmasquareds"),read("TotVar")
        positive = np.isfinite(v) & (v>0)
        flag = ~positive
        counts += flag
        zeros = flag & (c==0) & (z==0) & (t==0)
        pairs = dict(observations=np.ones(len(v),bool), varcope_flag=flag,
            variance_zero=v==0, variance_negative=np.isfinite(v)&(v<0),
            variance_nonfinite=~np.isfinite(v), flagged_z_nonzero=flag & (z!=0),
            flagged_cope_nonzero=flag & np.isfinite(c) & (c!=0),
            flagged_t_nonzero=flag & np.isfinite(t) & (t!=0),
            flagged_t_unavailable=flag & ~np.isfinite(t),
            flagged_cope_t_z_all_zero=zeros, flagged_sigma_zero=flag & (sigma==0),
            flagged_sigma_positive=flag & np.isfinite(sigma) & (sigma>0),
            flagged_zero_triplet_and_zero_sigma=zeros & (sigma==0),
            flagged_z_cope_sigma_all_zero=flag & (z==0) & (c==0) & (sigma==0),
            flagged_zero_cope_z_positive_sigma=flag & (z==0) & (c==0) & np.isfinite(sigma) & (sigma>0),
            flagged_total_variance_finite=flag & np.isfinite(total),
            flagged_total_variance_le_1e_10=flag & np.isfinite(total) & (total<=1e-10),
            positive_variance_z_zero=positive & (z==0))
        # Cross-check stored t against COPE/SE and stored z against t and saved df.
        # Numerical agreement is descriptive; it cannot prove a valid denominator.
        ok = positive & np.isfinite(t) & np.isfinite(c)
        agree = np.zeros(len(v),bool)
        agree[ok] = np.isclose(t[ok],c[ok]/np.sqrt(v[ok]),rtol=1e-4,atol=1e-5)
        pairs.update(positive_t_checked=ok, positive_t_matches=agree)
        try:
            df = float((feat/"stats/dof").read_text().strip())
        except (OSError,ValueError):
            df = np.nan
        if np.isfinite(df) and df>0:
            available["dof"] = available.get("dof",0)+1
            idx = np.isfinite(t) & flag & ((t!=0)|(z!=0))
            match = np.zeros(len(v),bool)
            zz = -np.sign(t[idx])*special.ndtri(special.stdtr(df,-np.abs(t[idx])))
            match[idx] = np.isclose(zz,z[idx],atol=1e-4,rtol=1e-4)
            pairs.update(flagged_nontrivial_t_z_checked=idx,flagged_nontrivial_t_z_match=match)
        for group, region in groups.items():
            tab = totals[group]
            for key, hits in pairs.items():
                tab[key] = tab.get(key,0) + n(region & hits)
    for group, region in groups.items():
        v = counts[region]
        totals[group].update(voxels=int(v.size), voxels_flagged=n(v),
            voxels_one_flag=n(v==1), voxels_all_runs_flagged=n(v==228),
            positive_variance_observations_at_flagged_voxels=int((len(rows)-v[v>0]).sum()),
            max_flagged_runs=int(v.max()))
    report["first_level"] = dict(available_runs={k.split("/")[-1]:v for k,v in available.items()},
                                 paired_counts=totals)
    # For comparison only. Never pass this array to the correction.
    strict = np.zeros_like(mask)
    strict[mask] = (counts==0) & keep[mask]
    return strict


def overlap(mask, old, effect):
    # Label whole search space FIRST. The old 140 voxels identify touching
    # components after labeling, never clipping their extent or defining the search.
    lab,_ = ndi.label(mask & (effect>=-2*np.log(j.P)),ndi.generate_binary_structure(3,1))
    sizes = np.bincount(lab.ravel())
    ids, hits = np.unique(lab[old & (lab>0)],return_counts=True)
    largest = int(sizes[ids].max()) if len(ids) else 0
    tied = sorted((int(x) for x in hits[sizes[ids]==largest]), reverse=True)
    return dict(mask_voxels=n(mask), target_in_mask=n(mask & old),
                target_suprathreshold=int(hits.sum()), largest_extent=largest,
                largest_overlap_voxels=tied, original_target_voxels=n(old))


def finish(base,out):
    stage("check_saved_fit_and_inputs")
    j.dependencies()
    rows,ref,mask,old,stats,resid = saved(base,out)
    stage("verify_all_zero_blanks")
    keep = analysis_mask(rows,ref,mask,old,stats,resid)
    effect = stats[...,5]
    current = report["blank_only"] = overlap(keep,old,effect)
    stage("pair_first_level_outputs")
    try:
        strict = audit(rows,ref,mask,keep,old)
        prior = report["previous_rule_descriptive"] = overlap(strict,old,effect)
        report["reproduces_prior_geometry"] = (
            [prior[k] for k in ("mask_voxels","target_in_mask","target_suprathreshold","largest_extent")]
            == [61213,92,86,80])
        report["pairing_status"] = "complete"
    except Exception as exc:
        report["pairing_error"] = str(exc) if isinstance(exc,j.Stop) else "local_error"
        # Missing ancillary files do not invalidate a verified saved z-only fit.
        (out/"pairing_error.txt").write_text(traceback.format_exc())
        report["pairing_status"] = "unavailable"
    # Identical mask handling, ACF, seed, tail, p, alpha, NN and extent code as before.
    correct(out,ref,keep,old,stats,resid)
    need(current["largest_extent"]==report["largest_touching_extent"]
         and current["target_suprathreshold"]==report["target_voxels_above_voxel_threshold"],
         "overlap_disagreement")


def main():
    os.umask(0o077)
    base = j.ROOT/"derivatives/ppi38_corrected"
    out = Path(tempfile.mkdtemp(prefix="blank-only-",dir=base))
    j.log("Private diagnostic directory: "+str(out))
    report.pop("models",None)
    report.update(schema="figure7_blank_only_v1",contrast=17,effect="MB:ME",source_brick=5,
                  mask_rule="intersection_minus_verified_all_zero_blank_fits",refit=False)
    try:
        finish(base,out)
    except Exception as exc:
        (out/"local_error.txt").write_text(traceback.format_exc())
        report.update(status="blocked",reason=str(exc) if isinstance(exc,j.Stop) else "local_error")
    data = json.dumps(report,sort_keys=True,indent=2,allow_nan=False)
    (out/"aggregate.json").write_text(data+"\n")
    print(data)
    return 0 if report["status"]=="complete" else 2


if __name__=="__main__":
    sys.exit(main())
