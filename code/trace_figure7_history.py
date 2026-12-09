#!/usr/bin/env python3
"""Figure 7 provenance and matched comparisons using saved fits only.
No 3dLMEr, refit, new contrasts, or alternate findings. No search outside
the archived N=38 fit is inferred from its zero-filled exterior.
"""
from collections import Counter
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import traceback

import nibabel as nib
import numpy as np

import rerun_ppi38 as j
from rerun_ppi38 import REPORT as report, need, stage
from diagnose_figure7_mask import saved, analysis_mask, overlap, n

ROOT = j.ROOT
FSL = ROOT/"derivatives/fsl"
AF = FSL/"afni"
BRAIN = FSL/"brain_mask.nii.gz"
FIT = AF/"LME_output_ppi-zstat17+tlrc.HEAD"
ACF = (.892078, 2.12894, 14.2735)
CUTOFF = -2*np.log(.05)


def optional(out, key, func, *args):
    try:
        report[key] = func(*args)
    except Exception as exc:
        (out/(key+".error.txt")).write_text(traceback.format_exc())
        report[key] = {"unavailable": str(exc) if isinstance(exc,j.Stop) else "local_error"}


def evidence(text):
    # Only fixed vocabulary is public. Do not return paths or free-form history.
    tools = ("3dmask_tool","3dAutomask","3dresample","3dcalc","3dTstat","3dcopy",
             "3dMean","3dfractionize","3dAllineate","fslmaths","flirt","applywarp",
             "antsApplyTransforms","mri_binarize","mri_convert","cp","ln","mv")
    tags = ("-union","-inter","-frac","-fill_holes","-dilate_inputs","-bin","-Tmin",
            "-Tmean","-Tmax","-thr","-mas","-dilate","-erode","-fillh","MNI152","standard","desc-brain_mask",
            "fmriprep","mean_func","mask.nii","LME_output","zstat17","cope17",
            "example_func","filtered_func_data",".feat","3dClustSim","3dFWHMx")
    progs = [k for k in tools if re.search(r"(?<![\w.])"+k+r"(?!\w)",text,re.I)]
    if not progs:
        return None
    params={}
    for opt in ("frac","thr","dilate","erode","dilate_inputs"):
        m=re.search(r"(?:^|\s)-"+opt+r"\s+(-?(?:\d+\.?\d*|\.\d+))(?=\s|$)",text)
        if m and -100<=float(m[1])<=100:
            params[opt]=float(m[1])
    return {"tools":progs,"indicators":[k for k in tags if k.lower() in text.lower()],"parameters":params}


def origin(image, ref, brain, out):
    chunks = [bytes(image.header["descrip"]).decode(errors="replace")]
    for ext in image.header.extensions:
        chunks.append(bytes(ext.content if hasattr(ext,"content") else ext._raw).decode(errors="replace"))
    hdr = "\n".join(chunks).replace("\\n","\n")
    hits, private = [], []
    for src in [ROOT/"code", ROOT/"scripts", FSL, AF, FSL/"logs", AF/"logs", ROOT/"logs", ROOT]:
        if not src.is_dir():
            continue
        paths = src.rglob("*") if src in (ROOT/"code", ROOT/"scripts") else src.glob("*")
        for p in paths:
            if p.suffix.lower() not in (".sh",".log",".cmd",".history",".tcsh",".bash",".out",".csh",".py",".txt",".err"):
                continue
            if p.name.startswith(("trace_figure7","LME_table")) or not p.is_file():
                continue
            try:
                if p.stat().st_size>8_000_000:
                    continue
                lines=p.read_text(errors="replace").replace("\\\n"," ").splitlines()
            except OSError:
                continue
            for line in lines:
                if re.search(r"(?<![\w-])brain_mask(?:\.nii(?:\.gz)?)?(?!\w)",line) and evidence(line):
                    tag=evidence(line)
                    if tag not in hits:
                        hits.append(tag)
                    private.append(str(p)+" "+line)
    (out/"mask_records_local.txt").write_text(hdr+"\n"+"\n".join(private))
    result = {"symlink":BRAIN.is_symlink(),"extension_count":len(image.header.extensions),
              "header_commands":[evidence(l) for l in hdr.splitlines() if evidence(l)],
              "project_command_leads":hits,"header_mentions_fsl":bool(re.search("FSL",hdr,re.I)),
              "header_mentions_afni":bool(re.search("AFNI",hdr,re.I))}
    matches,seen = Counter(),Counter()
    def compare(p,kind):
        try:
            im = nib.load(str(p))
            if len(im.shape)>3 and im.shape[3]!=1:
                return None
            a = j.volume(j.aligned(im,ref))
            if not np.isfinite(a).all():
                return None
            m = a!=0
            seen[kind]+=1
            if np.array_equal(m,brain):
                matches[kind]+=1
                if p.samefile(BRAIN):
                    matches["same_file_"+kind]+=1
                if p.read_bytes()==BRAIN.read_bytes():
                    matches["byte_identical_"+kind]+=1
            return m
        except (j.Stop,OSError,ValueError,nib.filebasedimages.ImageFileError):
            return None
    table=ROOT/"code/outputs/tables/LME_table_corrected_ppi-zstat17.txt"
    paths=[r.split()[-1] for r in table.read_text().splitlines()[1:] if r.strip()]
    counts=np.zeros(brain.shape,np.int32)
    for name in paths:
        feat=Path(name).parent.parent
        if feat.parent.parent!=FSL:
            continue
        m=compare(feat/"mask.nii.gz","table_ppi")
        if m is not None:
            counts+=m
    if len(paths)==seen["table_ppi"]:
        result["table_mask_pool"]={"runs":len(paths),"union_match":bool(np.array_equal(counts>0,brain)),
            "intersection_match":bool(np.array_equal(counts==len(paths),brain)),
            "any_count_cutoff_matches":bool(counts[brain].min()>counts[~brain].max())}
    candidates=[(FSL,"sub-*/L1*.feat/mask.nii.gz","first_level"),
                (FSL,"*.gfeat/cope*.feat/mask.nii.gz","group_FEAT"),
                (FSL,"*.feat/mask.nii.gz","group_FEAT"),
                (FSL,"sub-*/*.gfeat/cope*.feat/mask.nii.gz","within_person_FEAT"),
                (ROOT/"derivatives/fmriprep","sub-*/func/*MNI*brain_mask.nii.gz","fmriprep"),
                (ROOT/"masks","**/*mask*.nii*","project_masks"),
                (ROOT/"templates","**/*mask*.nii*","templates"),
                (FSL,"*mask*.nii*","FSL_group"),(AF,"*mask*.nii*","AFNI_group")]
    for parent,pat,label in candidates:
        for p in parent.glob(pat):
            if p!=BRAIN and p.is_file():
                compare(p,label)
    result.update(checked_native_grid=dict(seen),exact_support_matches=dict(matches))
    return result


def archived_tables():
    tables=[]
    for folder in (AF,FSL,ROOT/"code/outputs/models"):
        for p in sorted(folder.glob("*ppi*zstat17*NN1*1D")):
            s=p.read_text(errors="replace")
            match=re.search(r"-acf\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)",s)
            if not match or not np.allclose([float(x) for x in match.groups()],ACF,rtol=0,atol=1e-6):
                continue
            if not re.search(r"87570 voxels in mask",s) or not re.search(r"-NN\s+1\b",s):
                continue
            tail=next((v for v in ("1-sided","2-sided","bi-sided") if v+" thresholding" in s),None)
            for line in s.splitlines():
                if "pthr" in line and "|" in line:
                    alpha=[float(v) for v in line.split("|")[-1].split()]
                    break
            else:
                continue
            for line in s.splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                row=[float(v) for v in line.split()]
                for i,a in enumerate(alpha):
                    if abs(row[0]-.05)<1e-7 and abs(a-j.ALPHA)<.0000051:
                        tables.append(dict(tail=tail,extent=row[i+1],
                            names_brain_mask="brain_mask.nii.gz" in s))
    return tables


def replay(out,ref,target):
    # Original arguments, including the original lack of a search mask.
    work=out/"original"
    work.mkdir()
    j.run(work,"replay",["3dClusterize","-inset",str(FIT),"-ithr","5","-NN","1",
        "-clust_nvox","78","-bisided","p=0.05","-pref_map","replay.nii.gz"])
    a=j.volume(j.aligned(nib.load(str(work/"replay.nii.gz")),ref))
    labels=np.unique(a[target])
    log=(work/"replay.stderr").read_text(errors="replace")
    cut=re.findall(r"right-tail p=[^\n]*?thr=\s*([0-9.]+)",log,re.I)
    return dict(exact_original_component=bool(len(labels)==1 and labels[0]>0 and
                np.array_equal(a==labels[0],target)),original_voxels_recovered=n(target & (a>0)),
                afni_right_cutoff=float(cut[-1]) if cut else None)


def historical_acf(out,labels):
    # Reproduce the four scripted smoothness calls only as a provenance check.
    # Never use their estimates to select the correction.
    work=out/"source_acf"
    work.mkdir()
    values={}
    reused=[]
    for b,name in zip((8,10,12,14),("MB3_vs_MB1","MB6_vs_MB1","ME4_vs_ME1","HC_vs_20ch")):
        if b>=len(labels) or "z" not in labels[b].lower():
            continue
        key="brick"+str(b)
        for archive in (AF,FSL,ROOT/"code/outputs/tables"):
            path=archive/("acf_"+name+"_ppi_zstat17.txt")
            if path.is_file():
                try:
                    values[key]=list(j.acf_parameters(path.read_text(errors="replace"))[:3])
                    reused.append(b)
                    break
                except j.Stop:
                    pass
        if key in values:
            continue
        text=j.run(work,key,["3dFWHMx","-mask",str(BRAIN),"-acf",key+".1D",
                   "-input",str(FIT)+"["+str(b)+"]"],8)
        values[key]=list(j.acf_parameters(text)[:3])
    need(len(values)==4,"missing_historical_glts")
    return dict(reused_files_for_bricks=reused,statistic_bricks=values,
                mean_of_four=np.mean(list(values.values()),axis=0).tolist())


def simulate(out,name,mask,ref):
    # Fixed historical ACF. Match the completed N=38 residual run in every other
    # setting. One 3dClustSim invocation supplies both table types per domain.
    work=out/name
    work.mkdir()
    j.save_volume(work/"domain.nii.gz",mask.astype("uint8"),ref)
    j.run(work,name,["3dClustSim","-mask","domain.nii.gz","-acf",*map(str,ACF),
        "-iter",str(j.NITER),"-seed",str(j.SEED),"-pthr",str(j.P),"-athr","%.12g"%j.ALPHA,
        "-nodec","-prefix","sim"],8)
    one=j.extent(work/"sim.NN1_1sided.1D",n(mask))
    bi=(work/"sim.NN1_bisided.1D").read_text()
    need("bi-sided thresholding" in bi,"wrong_bisided_table")
    rows=[l.split() for l in bi.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    need(len(rows)==1 and len(rows[0])==2 and float(rows[0][0])==j.P and
         str(n(mask))+" voxels in mask" in bi and re.search(r"-NN\s+1\b",bi) and
         re.search(r"pthr\s*\|\s*\.?0*00714\b|pthr\s*\|\s*0\.00714\b",bi),"bisided_table")
    return {"voxels":n(mask),"upper_tail":one,"bisided":int(rows[0][1])}


def sample_check(rows,ref,archived):
    # A nonzero historical result where all 38 current inputs are zero
    # cannot arise from those 38 inputs under the native all-zero skip.
    lines=(ROOT/"code/outputs/tables/LME_table_corrected_ppi-zstat17.txt").read_text()
    cells=[s.split() for s in lines.splitlines()[1:] if s.strip()]
    primary={str(p/"stats/zstat17.nii.gz") for p in rows.values()}
    paths={row[4] for row in cells}
    need(len(paths)==len(cells)==240 and primary.issubset(paths),"archived_table")
    groups=[]
    for pool in (primary,paths-primary):
        m=np.zeros(archived.shape,bool)
        for name in sorted(pool):
            p=Path(name)
            need(p.parents[3]==FSL and p.name=="zstat17.nii.gz","input_path")
            im=nib.load(name)
            need(j.same_grid(im,ref),"table_image_grid")
            z=j.volume(im)
            need(np.isfinite(z).all(),"table_nonfinite")
            m|=z!=0
        groups.append(m)
    a,b=groups
    return dict(table_rows=len(cells),table_people=len(set(r[0] for r in cells)),
                archived_nonzero_where_current_38_all_zero=n((archived!=0)&~a),
                of_these_nonzero_in_extra_inputs=n((archived!=0)&~a&b),
                archived_nonzero_where_table_all_zero=n((archived!=0)&~a&~b))


def finish(out):
    stage("saved_outputs")
    j.TOOLS=("3dClusterize","3dFWHMx","3dClustSim")
    j.dependencies()
    ref=nib.load(str(ROOT/j.TARGET))
    target=j.volume(ref)!=0
    maskimage=nib.load(str(BRAIN))
    data=j.volume(j.aligned(maskimage,ref))
    need(np.isfinite(data).all() and n(target)==140,"native_inputs")
    brain=data!=0
    report["candidate"]=dict(voxels=n(brain),target_inside=n(brain & target),
        binary=bool(np.isin(data,[0,1]).all()),same_count_as_table=n(brain)==87570)
    stage("mask_origin")
    optional(out,"mask_provenance",origin,maskimage,ref,brain,out)
    optional(out,"historical_tables",archived_tables)
    im=nib.load(str(FIT))
    info=im.header.info
    labels=info["BRICK_LABS"].rstrip("~").split("~")
    symbols=info["BRICK_STATSYM"].rstrip("~;").split(";")
    need(re.sub(r"[\s_-]+","",labels[5]).lower()=="mb:mechisq" and
         re.fullmatch(r"chisq\(2(?:\.0+)?\)",symbols[5].replace(" ",""),re.I),"archived_brick")
    y=np.asanyarray(j.aligned(im,ref).dataobj)[...,5]
    need(np.isfinite(y).all() and np.min(y)>=0,"archived_values")
    history=info.get("HISTORY_NOTE","")
    report["original"]=dict(unmasked=overlap(np.ones_like(brain),target,y),
        candidate_only=overlap(brain,target,y),supra_outside_candidate=n((y>=CUTOFF)&~brain),
        nonzero_outside_candidate=n((y!=0)&~brain),
        named_table="LME_table_corrected_ppi-zstat17.txt" in history,
        formula_in_history=j.FORMULA in history.replace(" ",""),
        has_explicit_fit_mask=bool(re.search(r"\s-mask\s",history)),
        residual_request=bool(re.search(r"\s-resid\s",history)))
    optional(out,"original_search_replay",replay,out,ref,target)
    optional(out,"scripted_statistic_acf",historical_acf,out,labels)
    stage("compare_saved_maps")
    # Use the saved intersection ONLY for a matched comparison on available
    # voxels. No inference is made about missing estimates outside that domain.
    rows,ref38,intersection,target38,stats,resid=saved(ROOT/"derivatives/ppi38_corrected",out)
    shared=analysis_mask(rows,ref38,intersection,target38,stats,resid)
    del resid
    optional(out,"table_support",sample_check,rows,ref38,
             np.asarray(j.aligned(im,ref38).dataobj)[...,5])
    before=np.asarray(j.aligned(im,ref38).dataobj)[...,5]
    cand38=j.volume(j.aligned(maskimage,ref38))!=0
    report["original_on_saved38_domain"]=overlap(shared,target38,before)
    report["paired_target_at_fixed_cutoff"]={
        "archived_only":n(shared & target38 & (before>=CUTOFF) & (stats[...,5]<CUTOFF)),
        "final38_only":n(shared & target38 & (before<CUTOFF) & (stats[...,5]>=CUTOFF)),
        "both":n(shared & target38 & (before>=CUTOFF) & (stats[...,5]>=CUTOFF))}
    report["final38_on_saved38_domain"]=overlap(shared,target38,stats[...,5])
    report["unobserved_in_final38"]=dict(candidate_voxels=n(cand38 & ~intersection),
        original_target_voxels=n(target38 & ~intersection))
    prior=json.loads((ROOT/"sequence_figure7_blank_only_20261209.json").read_text())
    need(prior["status"]=="complete" and prior["blank_only"]==report["final38_on_saved38_domain"]
        and all(prior[k]==report[k] for k in ("NN","voxel_p","cluster_alpha","formula",
            "iterations","simulation_seed","tail","sample")), "prior_comparison_mismatch")
    # The old residual correction is only reused after confirming the exact archived mask.
    saved_mask=None
    for p in (ROOT/"derivatives/ppi38_corrected").glob("blank-only-*/aggregate.json"):
        if json.loads(p.read_text())==prior:
            probe=p.parent/"valid/common.nii.gz"
            if probe.is_file():
                saved_mask=j.volume(j.aligned(nib.load(str(probe)),ref38))!=0
                if np.array_equal(saved_mask,shared):
                    break
    report["matched_saved_domain_voxelwise"]=bool(np.array_equal(saved_mask,shared))
    report["reused_residual_correction"]=dict(acf=prior["residual_acf"],
        upper_tail=prior["minimum_voxels"],mask_voxels=n(shared))
    # Reproduce the historical simulation domain as a candidate only.
    # Use identical simulation settings to isolate mask and ACF changes.
    if n(brain)==87570 and n(brain & target)==140 and report["candidate"]["binary"]:
        optional(out,"candidate_fixed_acf",simulate,out,"candidate",cand38,ref38)
    else:
        report["candidate_fixed_acf"]={"unavailable":"candidate_mismatch"}
    optional(out,"saved38_domain_fixed_acf",simulate,out,"shared",shared,ref38)
    partial=not report["matched_saved_domain_voxelwise"] or any(isinstance(v,dict) and "unavailable" in v for v in report.values())
    report.update(status="partial" if partial else "complete",stage="finished")


def main():
    os.umask(0o077)
    base=ROOT/"derivatives/ppi38_corrected"
    out=Path(tempfile.mkdtemp(prefix="history-",dir=base))
    j.log("Local diagnostic directory: "+str(out))
    report.pop("models",None)
    report.update(schema="figure7_history_v1",model_fits_run=0,
                  full_grid_final38_available=False,historical_acf=list(ACF))
    try:
        finish(out)
    except Exception as exc:
        (out/"local_error.txt").write_text(traceback.format_exc())
        report.update(status="blocked",reason=str(exc) if isinstance(exc,j.Stop) else "local_error")
    data=json.dumps(report,sort_keys=True,indent=2,allow_nan=False)
    (out/"aggregate.json").write_text(data+"\n")
    print(data)
    return 2 if report["status"]=="blocked" else 0


if __name__=="__main__":
    sys.exit(main())
