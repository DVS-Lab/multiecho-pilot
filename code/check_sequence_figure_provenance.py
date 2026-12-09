#!/usr/bin/env python3
"""Read existing Fig. 7, Fig. 8 and S3/S4 provenance. Only fixed labels and aggregates leave this process."""
import argparse
from collections import Counter, defaultdict
import csv
import gzip
import json
import math
import os
from pathlib import Path
import re
import struct
import zipfile

# Keep the specific pair ahead of the individual acquisitions.
PAIR = "mb6me4_vs_mb1me4"
EXTRACTS = {
    PAIR: "combined_r_square_diff_mb6me4_vs_mb1me4_cluster2.txt",
    "mb6me4": "dlpfc_cluster_signal.txt",
    "mb1me4": "leftipl_cluster_signal.txt",
}
ERRORS = Counter()
MAP = re.compile(r"(.+?)_(tfce|vox|clustere|clusterm)_corrp_([tf])stat(\d+)\.nii(?:\.gz)?$", re.I)
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
TARGET = re.compile(r"randomi[sz]e|r[-_]?squar|delta[-_]?r2|(?:^|[/_])r2(?:[/_-]|$)|dlpfc|leftipl|amygdala|design_matrices", re.I)


def read(path):
    try:
        with path.open("rb") as stream:
            data = stream.read(8_000_001)
        if len(data) > 8_000_000:
            ERRORS["text_over_8MB"] += 1
            return ""
        return data.decode(errors="replace").replace("\\\n", " ").replace("\\n", "\n")
    except OSError:
        ERRORS["unreadable_text"] += 1
        return ""


def acquisition(name):
    compact = re.sub(r"[^a-z0-9]", "", name.lower())
    found = [a for a in ("mb1me4", "mb3me4", "mb6me4") if a in compact]
    if found == ["mb1me4", "mb6me4"]:
        return PAIR
    if len(found) == 1 and found[0] in EXTRACTS:
        return found[0]
    return None


def location(path):
    # Never emit a path, shell command, subject, file content, or unrestricted string.
    name = str(path).lower()
    for word in ("archive", "backup", "randomise", "afni", "design_matrices", "derivatives", "code"):
        if word in name:
            return word
    return "other"


def option(command, flag):
    match = re.search(r"(?:^|\s)" + re.escape(flag) + r"(?:\s+|=)[\"']?([^\"'\s;]+)", command)
    return match[1] if match else ""


def integer(value):
    return int(value) if value.isdigit() and len(value) <= 6 else None


def nii_shape(path):
    try:
        opener = gzip.open if path.name.lower().endswith(".gz") else open
        with opener(path, "rb") as stream:
            hdr = stream.read(56)
        for endian in ("<", ">"):
            if struct.unpack_from(endian + "i", hdr)[0] == 348:
                dim = struct.unpack_from(endian + "8h", hdr, 40)
                if 3 <= dim[0] <= 7:
                    return list(dim[1:5])
    except (OSError, EOFError, struct.error):
        ERRORS["nifti_header"] += 1
    return None


def rows(s):
    data = s.split("/Matrix")[-1].strip().splitlines()
    return [line.split() for line in data if line.strip() and not line.startswith(("#", "/"))]


def table_info(s):
    participants = defaultdict(list)
    for line in s.splitlines():
        match = re.search(r"sub-(\d+)(?:/|_)", line)
        if match:
            run = re.search(r"acq-(mb[136]me[14])", line, re.I)
            participants[match[1]].append(run[1].lower() if run else "")
    six = {f"mb{mb}me{me}" for mb in (1, 3, 6) for me in (1, 4)}
    return {"input_rows": sum(map(len, participants.values())), "participants": len(participants),
            "complete_six": sum(set(v) == six and len(v) == 6 for v in participants.values())}


def correction_table(s):
    # Find the actual column and row. Never substitute the nearest grid entry.
    acf = re.search(r"-acf\s+(" + NUMBER + r")\s+(" + NUMBER + r")\s+(" + NUMBER + ")", s)
    mask = re.search(r"(\d+) voxels in mask", s, re.I)
    alpha_index = None
    extent = None
    for line in s.splitlines():
        if "pthr" in line.lower() and "|" in line:
            alphas = re.findall(NUMBER, line.split("|")[-1])
            alpha_index = next((i for i, a in enumerate(alphas) if abs(float(a) - .00714) < .0000051), None)
        if alpha_index is not None and not line.lstrip().startswith("#"):
            vals = re.findall(NUMBER, line)
            if len(vals) > alpha_index + 1 and abs(float(vals[0]) - .05) < 1e-7:
                extent = float(vals[alpha_index + 1])
    return {"matches_z17_script_acf": bool(acf and all(abs(float(a)-b) < .00001
            for a, b in zip(acf.groups(), (.892078, 2.12894, 14.2735)))),
            "mask_voxels": int(mask[1]) if mask else None,
            "p05_alpha00714_extent": extent, "ceiling_equals_78": math.ceil(extent) == 78 if extent is not None else None}


def history(s, fit):
    program = "3dLMEr" if fit else "3dClusterize"
    lines = [line for line in s.splitlines() if re.search(r"(?:^|[\s/])" + program + r"\s", line)]
    cmd = lines[-1] if lines else ""
    info = {"history_found": bool(cmd), "mask_option": bool(option(cmd, "-mask")) if cmd else None}
    if fit:
        info.update(table_reference=bool(option(cmd, "-dataTable")),
                    names_corrected_table="lme_table_corrected_ppi-zstat" in cmd.lower(),
                    residuals_requested=bool(option(cmd, "-resid")) if cmd else None)
    else:
        info.update(brick=integer(option(cmd, "-ithr")), extent=integer(option(cmd, "-clust_nvox")),
                    NN=integer(option(cmd, "-NN")), bisided_p05=bool(re.search(r"-bisided\s+p=0?\.05\b", cmd)),
                    mask_from_header="-mask_from_hdr" in cmd)
    return info


def randomise_command(line, parent):
    acq = acquisition(line) or acquisition(str(parent))
    prefix = Path(option(line, "-o")).name
    if not acq or not prefix:
        return None
    return {"acquisition": acq, "permutations": integer(option(line, "-n")),
            "tfce": bool(re.search(r"(?:^|\s)(?:-T|--T2)(?:\s|$)", line)),
            "explicit_mask": bool(option(line, "-m")), "design": bool(option(line, "-d")),
            "contrast": bool(option(line, "-t")), "input": bool(option(line, "-i")),
            "output_prefix": prefix, "directory": parent, "line": line}


def find_local(directory, token):
    if not token or "$" in token or len(token) > 1000 or "\x00" in token:
        return None
    path = directory / token
    for suffix in ("", ".nii.gz", ".nii"):
        candidate = Path(str(path) + suffix)
        if len(candidate.name) < 256 and candidate.is_file():
            return candidate
    return None


def map_record(path, match, acq, commands):
    prefix, family, stat, index = match.groups()
    record = {"acquisition": acq, "area": location(path), "correction": family.lower(),
              "stat": stat.lower(), "index": int(index), "shape": nii_shape(path)}
    links = []
    for command in commands:
        if command["acquisition"] != acq or command["output_prefix"] != prefix:
            continue
        line = command["line"]
        folder = command["directory"]
        output = folder / option(line, "-o")
        item = {k: v for k, v in command.items() if k not in ("line", "directory", "output_prefix")}
        item["output_directory_matches"] = output.parent.resolve() == path.parent.resolve()
        for flag, name in (("-i","stack"), ("-m","mask"), ("-d","design"), ("-t","contrast")):
            file = find_local(folder, option(line, flag))
            item[name + "_resolved"] = bool(file)
            if not file:
                continue
            if flag in ("-i", "-m"):
                item[name + "_shape"] = nii_shape(file)
            elif flag == "-d":
                item["design_rows"] = len(rows(read(file)))
            elif stat.lower() == "t":
                con = rows(read(file))
                if 0 < int(index) <= len(con):
                    row = con[int(index)-1]
                    if len(row) <= 10 and all(re.fullmatch(r"[+-]?(?:0|1)(?:\.0*)?(?:e[+-]?0+)?", x, re.I) for x in row):
                        item["contrast_coefficients"] = [int(float(x)) for x in row]
        if item not in links:
            links.append(item)
    record["prefix_matched_commands"] = links
    return record


def inspect(roots):
    afni, maps, commands, files = [], [], [], []
    archive_hits = Counter()
    other_corrected = Counter()
    seen = set()
    for root in roots:
        for parent, dirs, names in os.walk(root, onerror=lambda err: ERRORS.update(["unreadable_directory"])):
            dirs[:] = sorted(n for n in dirs if not n.startswith((".", "sub-")) and
                             not n.endswith((".feat", ".gfeat")) and n not in {"sourcedata", "freesurfer", "fmriprep"})
            directory = Path(parent)
            if directory.resolve() in seen:
                dirs.clear()
                continue
            seen.add(directory.resolve())
            for name in sorted(names):
                path = directory / name
                lower = name.lower()
                if lower.startswith((".", "sub-")) or not path.is_file():
                    continue
                if lower.endswith(".zip") and re.search(r"randomise|tedana|afni|clustsim|models|r.square", lower):
                    try:
                        with zipfile.ZipFile(path) as z:
                            for entry in z.namelist():
                                if MAP.fullmatch(Path(entry).name) and acquisition(entry):
                                    archive_hits[acquisition(entry)] += 1
                                if "clustsim_ppi_zstat" in entry.lower():
                                    archive_hits["ppi_simulation"] += 1
                    except (OSError, zipfile.BadZipFile):
                        ERRORS["unreadable_zip"] += 1
                if "ppi" in lower and re.search(r"zstat[-_]?(13|17)", lower):
                    effect = "seed17" if "17" in lower.split("zstat")[-1][:3] else "interaction13"
                    details = None
                    if lower.startswith("lme_table") and lower.endswith((".txt", ".tsv")):
                        details = {"table":table_info(read(path))}
                    elif lower.startswith("lme_output") and lower.endswith(".head"):
                        details = {"fit":history(read(path), True)}
                    elif "mbxme" in lower and lower.endswith(".head"):
                        details = {"search":history(read(path), False)}
                    elif "acf" in lower and lower.endswith((".1d",".txt")):
                        details = {"acf_file":True, "residual_named":"resid" in lower}
                    if details:
                        afni.append({"effect":effect, "area":location(path), **details})
                if "clustsim" in lower and re.search(r"nn1[_\.]?(?:bi|2)sided.*\.1d$", lower):
                    afni.append({"area":location(path), "seed_named":bool(re.search("ppi[-_]zstat17", lower)),
                                 "bisided":"bisided" in lower, "simulation":correction_table(read(path))})
                acq = acquisition(str(path))
                match = MAP.fullmatch(name)
                if match and acq:
                    maps.append((path, match, acq))
                elif match and TARGET.search(str(path)):
                    other_corrected[match[2].lower()] += 1
                if lower.endswith((".sh",".log",".out",".cmd",".command",".o",".txt",".history",".bash",".err")) and (
                        TARGET.search(str(path)) or lower.endswith((".sh",".log",".out",".cmd",".history",".bash",".err"))):
                    if not lower.startswith(("lme_table","sublist")):
                        for line in read(path).splitlines():
                            if not line.lstrip().startswith("#") and re.search(r"(?:^|[\s/])randomise(?:_parallel)?\s", line):
                                command = randomise_command(line, directory)
                                if command:
                                    command["script_source"] = lower.endswith((".sh", ".bash", ".cmd", ".command"))
                                    commands.append(command)
                if not acq:
                    continue
                item = {"acquisition": acq, "area":location(path)}
                if lower in EXTRACTS.values():
                    item.update(kind="plotted_extract", rows=len(rows(read(path))))
                elif "design" in lower and lower.endswith((".tsv",".csv")):
                    table = list(csv.reader(read(path).splitlines(), delimiter="\t" if lower.endswith(".tsv") else ","))
                    headers = [c.lower() for c in table[0]] if table else []
                    item.update(kind="design_table", rows=max(0, len(table)-1),
                                signal_column=any("cluster" in c for c in headers),
                                fd_coil_interaction=any("fd_mean_x" in c for c in headers))
                elif TARGET.search(str(path)) and lower.endswith((".mat",".con")):
                    matrix = rows(read(path))
                    item.update(kind="vest_design" if lower.endswith(".mat") else "vest_contrast",
                                rows=len(matrix), columns=len(matrix[0]) if matrix else 0)
                elif "combined_r_square_diff" in lower and lower.endswith((".nii",".nii.gz")) and "stat" not in lower:
                    item.update(kind="stack_or_cluster", shape=nii_shape(path))
                else:
                    continue
                files.append(item)
    # Command text, directory names and arbitrary column names never enter the JSON.
    return {"afni":afni, "tedana_files":files,
            "corrected_maps":[map_record(path,m,a,commands) for path,m,a in maps],
            "command_candidates":[{k:v for k,v in c.items() if k not in {"directory","line","output_prefix"}} for c in commands],
            "other_corrected_files_in_candidate_directories":dict(other_corrected),
            "zip_member_counts":dict(archive_hits), "skipped":dict(ERRORS)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--extra-root", type=Path, action="append", default=[])
    args = parser.parse_args()
    roots = [args.root.resolve(), *[p.resolve() for p in args.extra_root]]
    if not all(p.is_dir() for p in roots):
        parser.error("Each requested project or archive directory must exist.")
    # These project-local folders may themselves be symlinks into an archive.
    for name in ("randomise", "derivatives/randomise", "derivatives/fsl/afni"):
        folder = roots[0] / name
        if folder.is_dir():
            roots.append(folder.resolve())
    print(json.dumps(inspect(roots), indent=2, sort_keys=True, allow_nan=False))
