#!/usr/bin/env python3
"""Replicate the CHARMM-GUI protein cross-sectional area profile.

The implementation follows the logic in `step2_area.str`:
1. Optionally orient the input coordinates with the transform in a CHARMM input.
2. Expand atomic radii with the CHARMM-GUI probe term.
3. Slice the structure along z with 0.2 A slabs.
4. For each slab, voxelize the occupied volume on 5 z subplanes.
5. Convert occupied volume back to cross-sectional XY area.

The raw PDB does not carry CHARMM atom types, so the script uses element-based
van der Waals radii by default. On the supplied reference system this matches
the CHARMM-GUI profile very closely.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Sequence

cache_root = Path(tempfile.gettempdir()) / "prestin-area-cache"
cache_root.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("XDG_CACHE_HOME", str(cache_root))
os.environ.setdefault("MPLCONFIGDIR", str(cache_root / "matplotlib"))

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


DEFAULT_ELEMENT_RADII = {
    "H": 1.20,
    "C": 1.70,
    "N": 1.55,
    "O": 1.52,
    "S": 1.80,
    "P": 1.80,
}


@dataclass
class Atom:
    serial: int
    name: str
    resname: str
    chain: str
    resseq: int
    icode: str
    segid: str
    element: str
    coord: np.ndarray
    line: str


@dataclass
class ReferenceAtom:
    chain: str
    resseq: int
    atom_name: str
    coord: np.ndarray


def parse_residue_range(value: str | None) -> tuple[int, int] | None:
    if value is None:
        return None
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid residue range '{value}'. Use START:END, e.g. 41:501.")
    start = int(parts[0].strip())
    end = int(parts[1].strip())
    if end < start:
        raise ValueError(f"Invalid residue range '{value}': END must be >= START.")
    return start, end


def parse_float_range(value: str | None, name: str) -> tuple[float, float] | None:
    if value is None:
        return None
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid {name} '{value}'. Use MIN:MAX.")
    start = float(parts[0].strip())
    end = float(parts[1].strip())
    if end < start:
        raise ValueError(f"Invalid {name} '{value}': MAX must be >= MIN.")
    return start, end


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compute a CHARMM-GUI-like protein area profile along z."
    )
    parser.add_argument("pdb", type=Path, help="Input PDB file.")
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
        help="Keep only residues in START:END inclusive, e.g. 41:501.",
    )
    parser.add_argument(
        "--z-window",
        help=(
            "Keep only atoms with z in ZMIN:ZMAX after any transform/alignment, "
            "e.g. -20:20. Useful for TMD-only measurements on OPM-oriented structures."
        ),
    )
    parser.add_argument(
        "--tmd-half-thickness",
        type=float,
        help=(
            "Convenience option for OPM-oriented structures. Keeps atoms within "
            "[-(half_thickness + tmd_padding), +(half_thickness + tmd_padding)]."
        ),
    )
    parser.add_argument(
        "--tmd-padding",
        type=float,
        default=5.0,
        help=(
            "Padding added to --tmd-half-thickness when deriving the z window. "
            "Default: 5.0"
        ),
    )
    parser.add_argument(
        "--transform-inp",
        type=Path,
        help="CHARMM input file containing `coor rotate matrix` and `coor trans`.",
    )
    parser.add_argument(
        "--reference-pdb",
        type=Path,
        help="Optional OPM/reference PDB used to fit the selected structure in a shared frame.",
    )
    parser.add_argument(
        "--reference-chain",
        default="A",
        help="Reference chain to use with --reference-pdb. Default: A",
    )
    parser.add_argument(
        "--out-prefix",
        type=Path,
        required=True,
        help="Prefix for generated outputs.",
    )
    parser.add_argument(
        "--reference-plo",
        type=Path,
        help="Optional reference `.plo` to overlay on the plot.",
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
        help="XY padding used by CHARMM-GUI before gridding. Default: 5.0",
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
        help="Do not write the transformed/oriented PDB.",
    )
    return parser.parse_args()


def infer_element(atom_name: str, element_field: str) -> str:
    element = element_field.strip().upper()
    if element:
        return element

    stripped = atom_name.strip()
    if not stripped:
        return ""
    if stripped[0].isdigit() and len(stripped) > 1:
        return stripped[1].upper()
    return stripped[0].upper()


def parse_pdb(path: Path) -> List[Atom]:
    atoms: List[Atom] = []
    with path.open() as handle:
        for line in handle:
            if not line.startswith(("ATOM", "HETATM")):
                continue
            atoms.append(
                Atom(
                    serial=int(line[6:11]),
                    name=line[12:16].strip(),
                    resname=line[17:20].strip(),
                    chain=line[21].strip(),
                    resseq=int(line[22:26]),
                    icode=line[26].strip(),
                    segid=line[72:76].strip() if len(line) >= 76 else "",
                    element=infer_element(line[12:16], line[76:78] if len(line) >= 78 else ""),
                    coord=np.array(
                        [
                            float(line[30:38]),
                            float(line[38:46]),
                            float(line[46:54]),
                        ],
                        dtype=float,
                    ),
                    line=line.rstrip("\n"),
                )
            )
    if not atoms:
        raise ValueError(f"No atoms found in {path}")
    return atoms


def filter_atoms(
    atoms: Sequence[Atom],
    chains: Sequence[str] | None = None,
    segids: Sequence[str] | None = None,
    residue_range: tuple[int, int] | None = None,
) -> List[Atom]:
    chain_set = {value.strip() for value in (chains or []) if value and value.strip()}
    segid_set = {value.strip() for value in (segids or []) if value and value.strip()}

    filtered = []
    for atom in atoms:
        if chain_set and atom.chain not in chain_set:
            continue
        if segid_set and atom.segid not in segid_set:
            continue
        if residue_range is not None:
            start, end = residue_range
            if atom.resseq < start or atom.resseq > end:
                continue
        filtered.append(atom)

    if not filtered:
        raise ValueError("Filtering removed all atoms; check --chain/--segid values.")
    return filtered


def filter_atoms_by_z_window(
    atoms: Sequence[Atom],
    z_window: tuple[float, float] | None,
) -> List[Atom]:
    if z_window is None:
        return list(atoms)
    zmin, zmax = z_window
    filtered = [atom for atom in atoms if zmin <= atom.coord[2] <= zmax]
    if not filtered:
        raise ValueError(
            "Z-window filtering removed all atoms; check --z-window/--tmd-half-thickness."
        )
    return filtered


def parse_charmm_transform(path: Path) -> tuple[np.ndarray, np.ndarray]:
    lines = path.read_text().splitlines()
    rotation = None
    translation = None

    for index, line in enumerate(lines):
        stripped = line.strip().lower()
        if stripped == "coor rotate matrix":
            matrix_rows = []
            for offset in range(1, 4):
                values = [float(value) for value in lines[index + offset].split()]
                if len(values) != 3:
                    raise ValueError(f"Malformed rotation matrix row in {path}: {lines[index + offset]}")
                matrix_rows.append(values)
            rotation = np.array(matrix_rows, dtype=float)

        if stripped.startswith("coor trans"):
            match = re.search(
                r"xdir\s+([\-0-9.eE]+)\s+ydir\s+([\-0-9.eE]+)\s+zdir\s+([\-0-9.eE]+)",
                line,
            )
            if not match:
                raise ValueError(f"Malformed translation line in {path}: {line}")
            translation = np.array([float(match.group(i)) for i in range(1, 4)], dtype=float)

    if rotation is None or translation is None:
        raise ValueError(f"Could not find rotation and translation in {path}")

    return rotation, translation


def transform_atoms(atoms: Sequence[Atom], rotation: np.ndarray, translation: np.ndarray) -> None:
    for atom in atoms:
        atom.coord = rotation @ atom.coord + translation


def load_reference_atoms_first_model(path: Path) -> list[ReferenceAtom]:
    atoms: list[ReferenceAtom] = []
    saw_model = False
    with path.open() as handle:
        for line in handle:
            record = line[:6].strip()
            if record == "MODEL":
                if saw_model:
                    break
                saw_model = True
                continue
            if record == "ENDMDL":
                break
            if record not in {"ATOM", "HETATM"}:
                continue
            atoms.append(
                ReferenceAtom(
                    chain=line[21].strip(),
                    resseq=int(line[22:26]),
                    atom_name=line[12:16].strip(),
                    coord=np.array(
                        [
                            float(line[30:38]),
                            float(line[38:46]),
                            float(line[46:54]),
                        ],
                        dtype=float,
                    ),
                )
            )
    if not atoms:
        raise ValueError(f"No atoms found in first model of reference PDB: {path}")
    return atoms


def kabsch_row_fit(mobile: np.ndarray, target: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mobile_center = mobile.mean(axis=0)
    target_center = target.mean(axis=0)
    mobile_zero = mobile - mobile_center
    target_zero = target - target_center
    covariance = mobile_zero.T @ target_zero
    v_mat, _, w_t = np.linalg.svd(covariance)
    determinant = np.sign(np.linalg.det(v_mat @ w_t))
    d_mat = np.diag([1.0, 1.0, determinant])
    rotation = v_mat @ d_mat @ w_t
    translation = target_center - mobile_center @ rotation
    return rotation, translation


def align_atoms_to_reference(
    atoms: Sequence[Atom],
    reference_pdb: Path,
    reference_chain: str,
    residue_range: tuple[int, int] | None,
) -> dict:
    mobile_lookup = {}
    for index, atom in enumerate(atoms):
        if atom.name != "CA":
            continue
        if residue_range is not None:
            start, end = residue_range
            if atom.resseq < start or atom.resseq > end:
                continue
        mobile_lookup[atom.resseq] = index

    ref_lookup = {}
    for atom in load_reference_atoms_first_model(reference_pdb):
        if atom.chain != reference_chain or atom.atom_name != "CA":
            continue
        if residue_range is not None:
            start, end = residue_range
            if atom.resseq < start or atom.resseq > end:
                continue
        ref_lookup[atom.resseq] = atom.coord

    common = sorted(set(mobile_lookup) & set(ref_lookup))
    if len(common) < 20:
        raise ValueError("Too few shared CA residues for reliable reference alignment.")

    mobile_fit = np.asarray([atoms[mobile_lookup[r]].coord for r in common], dtype=float)
    target_fit = np.asarray([ref_lookup[r] for r in common], dtype=float)
    rotation, translation = kabsch_row_fit(mobile_fit, target_fit)

    for atom in atoms:
        atom.coord = atom.coord @ rotation + translation

    return {
        "reference_pdb": str(reference_pdb),
        "reference_chain": reference_chain,
        "num_fit_residues": len(common),
        "fit_residue_start": common[0],
        "fit_residue_end": common[-1],
    }


def effective_radii(
    atoms: Sequence[Atom],
    probe_radius: float,
    radius_scale: float,
) -> np.ndarray:
    radii = []
    for atom in atoms:
        base = DEFAULT_ELEMENT_RADII.get(atom.element, DEFAULT_ELEMENT_RADII["C"])
        radii.append(radius_scale * (base + probe_radius))
    return np.asarray(radii, dtype=float)


def compute_area_profile(
    atoms: Sequence[Atom],
    probe_radius: float,
    radius_scale: float,
    dcel: float,
    z_subsamples: int,
    margin: float,
) -> tuple[np.ndarray, np.ndarray, dict]:
    coords = np.asarray([atom.coord for atom in atoms], dtype=float)
    radii = effective_radii(atoms, probe_radius=probe_radius, radius_scale=radius_scale)
    radii_sq = radii * radii

    mins = coords.min(axis=0)
    maxs = coords.max(axis=0)

    x1 = mins[0] - margin
    x2 = maxs[0] + margin
    y1 = mins[1] - margin
    y2 = maxs[1] + margin

    nx = max(1, int((x2 - x1) / dcel))
    ny = max(1, int((y2 - y1) / dcel))
    dx = (x2 - x1) / nx
    dy = (y2 - y1) / ny
    x_centers = x1 + (np.arange(nx, dtype=float) + 0.5) * dx
    y_centers = y1 + (np.arange(ny, dtype=float) + 0.5) * dy

    zmin = mins[2]
    zmax = maxs[2]
    slab_start = float(int(zmin))
    slab_end = slab_start + dcel
    z_step = dcel / z_subsamples

    z_values = []
    areas = []
    top_area = -1.0
    bot_area = -1.0

    while slab_end <= zmax + 1.0e-9:
        z_subplanes = slab_start + (np.arange(z_subsamples, dtype=float) + 0.5) * z_step
        occupied_count = 0

        for z_center in z_subplanes:
            mask = np.zeros((nx, ny), dtype=bool)
            dz = np.abs(coords[:, 2] - z_center)
            active_indices = np.flatnonzero(dz < radii)

            for atom_index in active_indices:
                remaining_radius_sq = radii_sq[atom_index] - dz[atom_index] * dz[atom_index]
                if remaining_radius_sq <= 0.0:
                    continue

                projected_radius = math.sqrt(remaining_radius_sq)
                x0, y0 = coords[atom_index, 0], coords[atom_index, 1]

                ix0 = max(0, int(math.floor((x0 - projected_radius - x1) / dx)))
                ix1 = min(nx - 1, int(math.floor((x0 + projected_radius - x1) / dx)))
                iy0 = max(0, int(math.floor((y0 - projected_radius - y1) / dy)))
                iy1 = min(ny - 1, int(math.floor((y0 + projected_radius - y1) / dy)))
                if ix1 < ix0 or iy1 < iy0:
                    continue

                local_x = x_centers[ix0 : ix1 + 1] - x0
                local_y = y_centers[iy0 : iy1 + 1] - y0
                circle_mask = (local_x[:, None] ** 2 + local_y[None, :] ** 2) <= remaining_radius_sq
                mask[ix0 : ix1 + 1, iy0 : iy1 + 1] |= circle_mask

            occupied_count += int(mask.sum())

        area = dx * dy * occupied_count / z_subsamples
        z_values.append(slab_end)
        areas.append(area)

        if -20.0 < slab_start < -10.0 and area > bot_area:
            bot_area = area
        if 10.0 < slab_start < 20.0 and area > top_area:
            top_area = area

        slab_start += dcel
        slab_end += dcel

    if top_area < 0.0:
        top_area = 0.0
    if bot_area < 0.0:
        bot_area = 0.0

    summary = {
        "top_area_10_to_20": top_area,
        "bot_area_minus20_to_minus10": bot_area,
        "xmin": float(mins[0]),
        "xmax": float(maxs[0]),
        "ymin": float(mins[1]),
        "ymax": float(maxs[1]),
        "zmin": float(mins[2]),
        "zmax": float(maxs[2]),
        "grid": {
            "nx": int(nx),
            "ny": int(ny),
            "dx": float(dx),
            "dy": float(dy),
            "dcel": float(dcel),
            "z_subsamples": int(z_subsamples),
        },
        "radius_model": {
            "element_radii_angstrom": DEFAULT_ELEMENT_RADII,
            "probe_radius": float(probe_radius),
            "radius_scale": float(radius_scale),
            "effective_formula": "radius_scale * (element_radius + probe_radius)",
        },
    }

    return np.asarray(z_values), np.asarray(areas), summary


def write_oriented_pdb(path: Path, atoms: Sequence[Atom]) -> None:
    with path.open("w") as handle:
        for atom in atoms:
            base = atom.line
            if len(base) < 54:
                base = base.ljust(54)
            updated = f"{base[:30]}{atom.coord[0]:8.3f}{atom.coord[1]:8.3f}{atom.coord[2]:8.3f}{base[54:]}"
            handle.write(updated.rstrip() + "\n")


def write_plo(path: Path, z_values: np.ndarray, areas: np.ndarray) -> None:
    with path.open("w") as handle:
        handle.write(" #CROSS SECTIONS ALONG Z AXIS\n")
        for z_value, area in zip(z_values, areas):
            handle.write(f" {z_value:.6f}  {area:.6f}\n")


def load_plo(path: Path) -> tuple[np.ndarray, np.ndarray]:
    z_values = []
    areas = []
    with path.open() as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            fields = stripped.split()
            z_values.append(float(fields[0]))
            areas.append(float(fields[1]))
    return np.asarray(z_values), np.asarray(areas)


def plot_profile(
    path: Path,
    z_values: np.ndarray,
    areas: np.ndarray,
    reference_path: Path | None = None,
) -> dict:
    plt.figure(figsize=(9, 4.8))
    plt.plot(z_values, areas, color="#1f77b4", linewidth=1.8, label="Computed")

    metrics = {}
    if reference_path is not None:
        ref_z, ref_area = load_plo(reference_path)
        plt.plot(ref_z, ref_area, color="#d62728", linewidth=1.2, alpha=0.8, label="Reference")
        common = min(len(areas), len(ref_area))
        if common > 0:
            metrics = {
                "reference_plo": str(reference_path),
                "rmse": float(np.sqrt(np.mean((areas[:common] - ref_area[:common]) ** 2))),
                "mae": float(np.mean(np.abs(areas[:common] - ref_area[:common]))),
                "pearson_r": float(np.corrcoef(areas[:common], ref_area[:common])[0, 1]),
                "num_compared_slabs": int(common),
            }

    plt.xlabel("Z (Angstrom)")
    plt.ylabel("Occupied XY Area (Angstrom^2)")
    plt.title("Protein Cross-Sectional Area Along Z")
    plt.grid(True, linewidth=0.3, alpha=0.5)
    plt.legend()
    plt.tight_layout()
    plt.savefig(path, dpi=200)
    plt.close()
    return metrics


def write_summary(path: Path, summary: dict) -> None:
    with path.open("w") as handle:
        json.dump(summary, handle, indent=2, sort_keys=True)
        handle.write("\n")


def main() -> None:
    args = parse_args()
    out_prefix = args.out_prefix
    out_prefix.parent.mkdir(parents=True, exist_ok=True)

    if args.z_window is not None and args.tmd_half_thickness is not None:
        raise ValueError("Use either --z-window or --tmd-half-thickness, not both.")

    atoms = parse_pdb(args.pdb)
    residue_range = parse_residue_range(args.residue_range)
    atoms = filter_atoms(atoms, chains=args.chain, segids=args.segid, residue_range=residue_range)
    atom_count_after_basic_filters = len(atoms)

    transform_summary = None
    if args.transform_inp is not None:
        rotation, translation = parse_charmm_transform(args.transform_inp)
        transform_atoms(atoms, rotation, translation)
        transform_summary = {
            "transform_inp": str(args.transform_inp),
            "rotation": rotation.tolist(),
            "translation": translation.tolist(),
        }

    reference_alignment = None
    if args.reference_pdb is not None:
        reference_alignment = align_atoms_to_reference(
            atoms,
            reference_pdb=args.reference_pdb,
            reference_chain=args.reference_chain,
            residue_range=residue_range,
        )

    z_window = parse_float_range(args.z_window, "--z-window")
    if args.tmd_half_thickness is not None:
        limit = float(args.tmd_half_thickness) + float(args.tmd_padding)
        z_window = (-limit, limit)
    atoms = filter_atoms_by_z_window(atoms, z_window)

    z_values, areas, summary = compute_area_profile(
        atoms,
        probe_radius=args.probe_radius,
        radius_scale=args.radius_scale,
        dcel=args.dcel,
        z_subsamples=args.z_subsamples,
        margin=args.margin,
    )

    plo_path = out_prefix.with_suffix(".plo")
    png_path = out_prefix.with_suffix(".png")
    summary_path = out_prefix.with_suffix(".summary.json")
    oriented_pdb_path = out_prefix.with_suffix(".oriented.pdb")

    write_plo(plo_path, z_values, areas)
    metrics = plot_profile(png_path, z_values, areas, reference_path=args.reference_plo)

    if not args.skip_oriented_pdb:
        write_oriented_pdb(oriented_pdb_path, atoms)

    if transform_summary is not None:
        summary["applied_transform"] = transform_summary
    if reference_alignment is not None:
        summary["reference_alignment"] = reference_alignment
    if args.chain:
        summary["selected_chains"] = list(args.chain)
    if args.segid:
        summary["selected_segids"] = list(args.segid)
    if residue_range is not None:
        summary["selected_residue_range"] = {"start": residue_range[0], "end": residue_range[1]}
    summary["atom_count_after_basic_filters"] = int(atom_count_after_basic_filters)
    summary["atom_count_used_for_area"] = int(len(atoms))
    if z_window is not None:
        summary["selected_z_window"] = {"zmin": float(z_window[0]), "zmax": float(z_window[1])}
        summary["tmd_selection"] = {
            "mode": "z_window",
            "tmd_half_thickness": (
                None if args.tmd_half_thickness is None else float(args.tmd_half_thickness)
            ),
            "tmd_padding": float(args.tmd_padding),
        }
    if metrics:
        summary["reference_comparison"] = metrics
    summary["input_pdb"] = str(args.pdb)
    summary["outputs"] = {
        "plo": str(plo_path),
        "plot_png": str(png_path),
        "summary_json": str(summary_path),
        "oriented_pdb": None if args.skip_oriented_pdb else str(oriented_pdb_path),
    }

    write_summary(summary_path, summary)

    print(f"Wrote profile to: {plo_path}")
    print(f"Wrote plot to:    {png_path}")
    print(f"Wrote summary to: {summary_path}")
    if not args.skip_oriented_pdb:
        print(f"Wrote oriented PDB to: {oriented_pdb_path}")
    print(f"Slabs: {len(z_values)}")
    print(f"Top area (10<z<20): {summary['top_area_10_to_20']:.3f} A^2")
    print(f"Bot area (-20<z<-10): {summary['bot_area_minus20_to_minus10']:.3f} A^2")
    if metrics:
        print(f"Reference Pearson r: {metrics['pearson_r']:.6f}")
        print(f"Reference RMSE:      {metrics['rmse']:.3f} A^2")


if __name__ == "__main__":
    main()
