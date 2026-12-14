#!/usr/bin/env python3
"""Batch runner for static CHARMM-GUI-like protein area profiles."""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run the static protein area workflow on many PDB files and collect a "
            "batch summary table."
        )
    )
    parser.add_argument(
        "pdbs",
        nargs="*",
        type=Path,
        help="Optional explicit PDB files to process.",
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        help="Directory containing PDB files to process.",
    )
    parser.add_argument(
        "--pattern",
        default="*.pdb",
        help="Filename pattern used with --input-dir. Default: *.pdb",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Search subdirectories of --input-dir recursively.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Output directory for per-model results and batch summaries.",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="Number of models to process in parallel. Default: 1",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Recompute models even if their summary JSON already exists.",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop immediately if one model fails.",
    )
    parser.add_argument(
        "--chain",
        action="append",
        help="Keep only atoms from the given chain ID. Repeat to keep multiple chains.",
    )
    parser.add_argument(
        "--segid",
        action="append",
        help="Keep only atoms from the given segid. Repeat to keep multiple segids.",
    )
    parser.add_argument(
        "--residue-range",
        default="41:501",
        help="Keep only residues in START:END inclusive. Default: 41:501",
    )
    parser.add_argument(
        "--z-window",
        help="Keep only atoms with z in ZMIN:ZMAX after alignment/orientation.",
    )
    parser.add_argument(
        "--tmd-half-thickness",
        type=float,
        help="Convenience option for OPM-oriented structures.",
    )
    parser.add_argument(
        "--tmd-padding",
        type=float,
        default=5.0,
        help="Padding added to --tmd-half-thickness. Default: 5.0",
    )
    parser.add_argument(
        "--transform-inp",
        type=Path,
        help="CHARMM input file containing `coor rotate matrix` and `coor trans`.",
    )
    parser.add_argument(
        "--reference-pdb",
        type=Path,
        help="Optional OPM/reference PDB used to align every model in a shared frame.",
    )
    parser.add_argument(
        "--reference-chain",
        default="A",
        help="Reference chain to use with --reference-pdb. Default: A",
    )
    parser.add_argument(
        "--reference-plo",
        type=Path,
        help="Optional reference `.plo` to overlay on every single-model plot.",
    )
    parser.add_argument(
        "--dcel",
        type=float,
        default=0.2,
        help="Slab thickness in Angstrom. Default: 0.2",
    )
    parser.add_argument(
        "--z-subsamples",
        type=int,
        default=5,
        help="Number of z subplanes per slab. Default: 5",
    )
    parser.add_argument(
        "--margin",
        type=float,
        default=5.0,
        help="XY padding used before gridding. Default: 5.0",
    )
    parser.add_argument(
        "--probe-radius",
        type=float,
        default=1.529,
        help="Probe expansion term added before the scale factor. Default: 1.529",
    )
    parser.add_argument(
        "--radius-scale",
        type=float,
        default=0.85,
        help="Scale applied after probe expansion. Default: 0.85",
    )
    parser.add_argument(
        "--skip-oriented-pdb",
        action="store_true",
        help="Do not write the transformed/oriented PDB for each model.",
    )
    return parser.parse_args()


def discover_inputs(args: argparse.Namespace) -> list[Path]:
    inputs: list[Path] = []
    if args.input_dir is not None:
        if not args.input_dir.is_dir():
            raise ValueError(f"--input-dir is not a directory: {args.input_dir}")
        iterator = (
            args.input_dir.rglob(args.pattern) if args.recursive else args.input_dir.glob(args.pattern)
        )
        inputs.extend(path.resolve() for path in iterator if path.is_file())
    inputs.extend(path.resolve() for path in args.pdbs if path.is_file())

    unique_inputs = sorted(dict.fromkeys(inputs))
    if not unique_inputs:
        raise ValueError("No input PDB files found. Use positional PDBs and/or --input-dir.")
    return unique_inputs


def safe_model_name(path: Path) -> str:
    parts = [part for part in path.with_suffix("").parts if part not in {"/", ""}]
    return "__".join(parts[-3:]) if len(parts) >= 3 else "__".join(parts)


def build_out_prefix(out_dir: Path, pdb_path: Path) -> Path:
    model_name = safe_model_name(pdb_path)
    return out_dir / "profiles" / model_name / pdb_path.stem


def build_static_command(args: argparse.Namespace, pdb_path: Path, out_prefix: Path) -> list[str]:
    script_path = Path(__file__).with_name("protein_area_static.py")
    cmd = [sys.executable, str(script_path), str(pdb_path), "--out-prefix", str(out_prefix)]

    def add_optional(flag: str, value: object | None) -> None:
        if value is not None:
            cmd.extend([flag, str(value)])

    for value in args.chain or []:
        cmd.extend(["--chain", value])
    for value in args.segid or []:
        cmd.extend(["--segid", value])

    add_optional("--residue-range", args.residue_range)
    add_optional("--z-window", args.z_window)
    add_optional("--tmd-half-thickness", args.tmd_half_thickness)
    add_optional("--tmd-padding", args.tmd_padding)
    add_optional("--transform-inp", args.transform_inp)
    add_optional("--reference-pdb", args.reference_pdb)
    add_optional("--reference-chain", args.reference_chain)
    add_optional("--reference-plo", args.reference_plo)
    add_optional("--dcel", args.dcel)
    add_optional("--z-subsamples", args.z_subsamples)
    add_optional("--margin", args.margin)
    add_optional("--probe-radius", args.probe_radius)
    add_optional("--radius-scale", args.radius_scale)

    if args.skip_oriented_pdb:
        cmd.append("--skip-oriented-pdb")
    return cmd


def load_summary(path: Path) -> dict:
    with path.open() as handle:
        return json.load(handle)


def run_one(args: argparse.Namespace, pdb_path: Path) -> dict:
    out_prefix = build_out_prefix(args.out_dir, pdb_path)
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    summary_path = out_prefix.with_suffix(".summary.json")

    if summary_path.exists() and not args.force:
        summary = load_summary(summary_path)
        return build_result_row(pdb_path, out_prefix, "cached", summary)

    cmd = build_static_command(args, pdb_path, out_prefix)
    completed = subprocess.run(cmd, text=True, capture_output=True)
    if completed.returncode != 0:
        return {
            "input_pdb": str(pdb_path),
            "model_name": out_prefix.parent.name,
            "status": "failed",
            "top_area_10_to_20": "",
            "bot_area_minus20_to_minus10": "",
            "profile_plo": "",
            "plot_png": "",
            "summary_json": "",
            "oriented_pdb": "",
            "error": (completed.stderr or completed.stdout).strip(),
        }

    summary = load_summary(summary_path)
    return build_result_row(pdb_path, out_prefix, "ok", summary)


def build_result_row(pdb_path: Path, out_prefix: Path, status: str, summary: dict) -> dict:
    outputs = summary.get("outputs", {})
    return {
        "input_pdb": str(pdb_path),
        "model_name": out_prefix.parent.name,
        "status": status,
        "top_area_10_to_20": summary.get("top_area_10_to_20", ""),
        "bot_area_minus20_to_minus10": summary.get("bot_area_minus20_to_minus10", ""),
        "zmin": summary.get("zmin", ""),
        "zmax": summary.get("zmax", ""),
        "atom_count_used_for_area": summary.get("atom_count_used_for_area", ""),
        "profile_plo": outputs.get("plo", ""),
        "plot_png": outputs.get("plot_png", ""),
        "summary_json": outputs.get("summary_json", ""),
        "oriented_pdb": outputs.get("oriented_pdb", ""),
        "error": "",
    }


def write_batch_csv(path: Path, rows: list[dict]) -> None:
    fieldnames = [
        "input_pdb",
        "model_name",
        "status",
        "top_area_10_to_20",
        "bot_area_minus20_to_minus10",
        "zmin",
        "zmax",
        "atom_count_used_for_area",
        "profile_plo",
        "plot_png",
        "summary_json",
        "oriented_pdb",
        "error",
    ]
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def write_batch_json(path: Path, rows: list[dict], args: argparse.Namespace) -> None:
    payload = {
        "batch_settings": {
            "input_dir": None if args.input_dir is None else str(args.input_dir.resolve()),
            "pattern": args.pattern,
            "recursive": bool(args.recursive),
            "jobs": int(args.jobs),
            "force": bool(args.force),
            "residue_range": args.residue_range,
            "reference_pdb": None if args.reference_pdb is None else str(args.reference_pdb),
            "reference_chain": args.reference_chain,
            "transform_inp": None if args.transform_inp is None else str(args.transform_inp),
            "z_window": args.z_window,
            "tmd_half_thickness": args.tmd_half_thickness,
            "tmd_padding": args.tmd_padding,
        },
        "results": rows,
    }
    with path.open("w") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def main() -> None:
    args = parse_args()
    if args.z_window is not None and args.tmd_half_thickness is not None:
        raise ValueError("Use either --z-window or --tmd-half-thickness, not both.")
    if args.jobs < 1:
        raise ValueError("--jobs must be >= 1.")

    inputs = discover_inputs(args)
    args.out_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        future_map = {executor.submit(run_one, args, pdb_path): pdb_path for pdb_path in inputs}
        for future in as_completed(future_map):
            row = future.result()
            rows.append(row)
            status = row["status"]
            top = row["top_area_10_to_20"]
            bot = row["bot_area_minus20_to_minus10"]
            print(
                f"[{status}] {Path(row['input_pdb']).name} "
                f"top={top if top != '' else 'NA'} bottom={bot if bot != '' else 'NA'}"
            )
            if args.fail_fast and status == "failed":
                raise RuntimeError(row["error"])

    rows.sort(key=lambda row: row["input_pdb"])
    csv_path = args.out_dir / "batch_summary.csv"
    json_path = args.out_dir / "batch_summary.json"
    write_batch_csv(csv_path, rows)
    write_batch_json(json_path, rows, args)

    ok_count = sum(row["status"] in {"ok", "cached"} for row in rows)
    fail_count = sum(row["status"] == "failed" for row in rows)
    print(f"\nProcessed models: {len(rows)}")
    print(f"Successful or cached: {ok_count}")
    print(f"Failed: {fail_count}")
    print(f"Batch CSV:  {csv_path}")
    print(f"Batch JSON: {json_path}")

    if fail_count:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
