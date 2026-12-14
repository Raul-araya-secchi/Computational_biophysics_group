#!/usr/bin/env python3
"""Compute CHARMM-GUI-like area profiles across an MD trajectory."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import warnings
from dataclasses import dataclass
from pathlib import Path

cache_root = Path(tempfile.gettempdir()) / "prestin-area-cache"
cache_root.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("XDG_CACHE_HOME", str(cache_root))
os.environ.setdefault("MPLCONFIGDIR", str(cache_root / "matplotlib"))

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore",
        message="Unlikely unit cell vectors detected in PDB file likely resulting from a dummy CRYST1 record",
    )
    import mdtraj as md

from numba import njit

from charmm_gui_area_profile import DEFAULT_ELEMENT_RADII


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build average area profiles and variability bands from an XTC.")
    parser.add_argument("--topology", type=Path, required=True, help="Topology PDB used for the XTC.")
    parser.add_argument("--trajectory", type=Path, required=True, help="XTC trajectory.")
    parser.add_argument("--out-prefix", type=Path, required=True, help="Output prefix.")
    parser.add_argument("--segid-a", default="PROA", help="Segid for monomer A. Default: PROA")
    parser.add_argument("--segid-b", default="PROB", help="Segid for monomer B. Default: PROB")
    parser.add_argument("--memb-segid", default="MEMB", help="Membrane segid. Default: MEMB")
    parser.add_argument("--residue-range", help="Residue range START:END to include, e.g. 41:501")
    parser.add_argument("--dcel", type=float, default=0.2, help="Slab thickness in Angstrom. Default: 0.2")
    parser.add_argument("--z-subsamples", type=int, default=5, help="Subplanes per slab. Default: 5")
    parser.add_argument("--margin", type=float, default=5.0, help="XY padding in Angstrom. Default: 5.0")
    parser.add_argument("--probe-radius", type=float, default=1.529, help="Probe radius in Angstrom.")
    parser.add_argument("--radius-scale", type=float, default=0.85, help="Scale applied after probe expansion.")
    parser.add_argument("--band-low", type=float, default=5.0, help="Lower percentile for the band. Default: 5")
    parser.add_argument("--band-high", type=float, default=95.0, help="Upper percentile for the band. Default: 95")
    parser.add_argument("--stride", type=int, default=1, help="Trajectory stride. Default: 1")
    parser.add_argument("--chunk-size", type=int, default=10, help="Frames per MDTraj chunk. Default: 10")
    return parser.parse_args()


def parse_residue_range(value: str | None) -> tuple[int, int] | None:
    if value is None:
        return None
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid residue range '{value}'. Use START:END.")
    start = int(parts[0].strip())
    end = int(parts[1].strip())
    if end < start:
        raise ValueError(f"Invalid residue range '{value}': END must be >= START.")
    return start, end


@dataclass
class ReferenceAtom:
    chain: str
    resseq: int
    atom_name: str
    coord: np.ndarray


def load_reference_atoms_first_model(path: Path) -> list[ReferenceAtom]:
    atoms: list[ReferenceAtom] = []
    in_model = False
    saw_model = False
    with path.open() as handle:
        for line in handle:
            record = line[:6].strip()
            if record == "MODEL":
                if saw_model:
                    break
                saw_model = True
                in_model = True
                continue
            if record == "ENDMDL":
                break
            if record not in {"ATOM", "HETATM"}:
                continue
            if saw_model and not in_model:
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
                        dtype=np.float64,
                    ),
                )
            )
    if not atoms:
        raise ValueError(f"No atoms found in first model of reference PDB: {path}")
    return atoms


def reference_fit_coords(
    path: Path,
    chain: str,
    residue_range: tuple[int, int] | None,
    atom_name: str = "CA",
) -> dict[int, np.ndarray]:
    coords = {}
    for atom in load_reference_atoms_first_model(path):
        if atom.chain != chain:
            continue
        if atom.atom_name != atom_name:
            continue
        if residue_range is not None:
            start, end = residue_range
            if atom.resseq < start or atom.resseq > end:
                continue
        coords[atom.resseq] = atom.coord
    if not coords:
        raise ValueError(f"No reference {atom_name} atoms found for chain {chain} in {path}")
    return coords


def topology_fit_indices(
    topology: md.Topology,
    segid: str,
    residue_range: tuple[int, int] | None,
    atom_name: str = "CA",
) -> dict[int, int]:
    coords = {}
    for atom in topology.atoms:
        if atom.segment_id != segid:
            continue
        if atom.name != atom_name:
            continue
        if residue_range is not None:
            start, end = residue_range
            if atom.residue.resSeq < start or atom.residue.resSeq > end:
                continue
        coords[atom.residue.resSeq] = atom.index
    return coords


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


def apply_row_transform(coords: np.ndarray, rotation: np.ndarray, translation: np.ndarray) -> np.ndarray:
    return coords @ rotation + translation


def element_radius(symbol: str) -> float:
    return DEFAULT_ELEMENT_RADII.get(symbol.upper(), DEFAULT_ELEMENT_RADII["C"])


def topology_indices(
    topology: md.Topology,
    segid: str,
    residue_range: tuple[int, int] | None = None,
) -> np.ndarray:
    selected = []
    for atom in topology.atoms:
        if atom.segment_id != segid:
            continue
        if residue_range is not None:
            start, end = residue_range
            if atom.residue.resSeq < start or atom.residue.resSeq > end:
                continue
        selected.append(atom.index)
    return np.asarray(selected, dtype=np.int32)


def topology_radii(topology: md.Topology, indices: np.ndarray, probe_radius: float, radius_scale: float) -> np.ndarray:
    radii = []
    for index in indices:
        atom = topology.atom(int(index))
        symbol = atom.element.symbol if atom.element is not None else atom.name.strip()[:1]
        radii.append(radius_scale * (element_radius(symbol) + probe_radius))
    return np.asarray(radii, dtype=np.float64)


def unwrap_component(coords: np.ndarray, box_lengths: np.ndarray) -> np.ndarray:
    anchor = coords[0].copy()
    delta = coords - anchor
    delta -= box_lengths * np.round(delta / box_lengths)
    return anchor + delta


def shift_component_near_reference(coords: np.ndarray, ref_anchor: np.ndarray, box_lengths: np.ndarray) -> np.ndarray:
    shift = -box_lengths * np.round((coords[0] - ref_anchor) / box_lengths)
    return coords + shift


def frame_midplane_z(frame_xyz: np.ndarray, lipid_indices: np.ndarray) -> float:
    if len(lipid_indices) > 0:
        z_values = frame_xyz[lipid_indices, 2]
        split = float(np.median(z_values))
        lower = z_values[z_values <= split]
        upper = z_values[z_values > split]
        if len(lower) > 0 and len(upper) > 0:
            return float(0.5 * (lower.mean() + upper.mean()))
        return float(z_values.mean())
    return float(frame_xyz[:, 2].mean())


def prepare_components(
    frame_xyz_ang: np.ndarray,
    box_lengths_ang: np.ndarray,
    idx_a: np.ndarray,
    idx_b: np.ndarray,
    idx_memb_p: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    comp_a = unwrap_component(frame_xyz_ang[idx_a], box_lengths_ang)
    comp_b = unwrap_component(frame_xyz_ang[idx_b], box_lengths_ang)
    comp_b = shift_component_near_reference(comp_b, comp_a[0], box_lengths_ang)
    z_center = frame_midplane_z(frame_xyz_ang, idx_memb_p)
    comp_a[:, 2] -= z_center
    comp_b[:, 2] -= z_center
    return comp_a, comp_b


def build_z_values(z_min: float, z_max: float, dcel: float) -> np.ndarray:
    start = math.floor(z_min)
    values = []
    current = start + dcel
    while current <= z_max + 1.0e-9:
        values.append(current)
        current += dcel
    return np.asarray(values, dtype=np.float64)


@njit(cache=True, nogil=True)
def compute_profile_numba(
    coords: np.ndarray,
    radii: np.ndarray,
    x1: float,
    x2: float,
    y1: float,
    y2: float,
    z_values: np.ndarray,
    dcel: float,
    z_subsamples: int,
) -> np.ndarray:
    nx = max(1, int((x2 - x1) / dcel))
    ny = max(1, int((y2 - y1) / dcel))
    dx = (x2 - x1) / nx
    dy = (y2 - y1) / ny
    x_centers = x1 + (np.arange(nx, dtype=np.float64) + 0.5) * dx
    y_centers = y1 + (np.arange(ny, dtype=np.float64) + 0.5) * dy
    mask = np.zeros((nx, ny), dtype=np.uint8)
    radii_sq = radii * radii
    z_step = dcel / z_subsamples
    areas = np.zeros(len(z_values), dtype=np.float64)

    for slab_index in range(len(z_values)):
        slab_end = z_values[slab_index]
        slab_start = slab_end - dcel
        occupied_count = 0

        for sub_index in range(z_subsamples):
            z_center = slab_start + (sub_index + 0.5) * z_step
            mask[:, :] = 0

            for atom_index in range(coords.shape[0]):
                dz = abs(coords[atom_index, 2] - z_center)
                radius = radii[atom_index]
                if dz >= radius:
                    continue

                remaining_radius_sq = radii_sq[atom_index] - dz * dz
                if remaining_radius_sq <= 0.0:
                    continue

                projected_radius = math.sqrt(remaining_radius_sq)
                x0 = coords[atom_index, 0]
                y0 = coords[atom_index, 1]

                ix0 = max(0, int(math.floor((x0 - projected_radius - x1) / dx)))
                ix1 = min(nx - 1, int(math.floor((x0 + projected_radius - x1) / dx)))
                iy0 = max(0, int(math.floor((y0 - projected_radius - y1) / dy)))
                iy1 = min(ny - 1, int(math.floor((y0 + projected_radius - y1) / dy)))

                for ix in range(ix0, ix1 + 1):
                    dx_local = x_centers[ix] - x0
                    dx_sq = dx_local * dx_local
                    for iy in range(iy0, iy1 + 1):
                        if mask[ix, iy] != 0:
                            continue
                        dy_local = y_centers[iy] - y0
                        if dx_sq + dy_local * dy_local <= remaining_radius_sq:
                            mask[ix, iy] = 1

            occupied_count += mask.sum()

        areas[slab_index] = dx * dy * occupied_count / z_subsamples

    return areas


def iter_prepared_frames(
    topology_path: Path,
    trajectory_path: Path,
    idx_a: np.ndarray,
    idx_b: np.ndarray,
    idx_memb_p: np.ndarray,
    stride: int,
    chunk_size: int,
):
    for chunk in md.iterload(
        str(trajectory_path),
        top=str(topology_path),
        stride=stride,
        chunk=chunk_size,
    ):
        xyz_ang = chunk.xyz * 10.0
        unitcell_ang = chunk.unitcell_lengths * 10.0
        for frame_index in range(chunk.n_frames):
            comp_a, comp_b = prepare_components(
                xyz_ang[frame_index],
                unitcell_ang[frame_index],
                idx_a,
                idx_b,
                idx_memb_p,
            )
            yield int(chunk.time[frame_index]), comp_a, comp_b


def collect_bounds(
    topology_path: Path,
    trajectory_path: Path,
    idx_a: np.ndarray,
    idx_b: np.ndarray,
    idx_memb_p: np.ndarray,
    stride: int,
    chunk_size: int,
) -> dict:
    bounds = {
        "frame_times_ps": [],
        "monomer_min": np.array([np.inf, np.inf, np.inf], dtype=np.float64),
        "monomer_max": np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64),
        "dimer_min": np.array([np.inf, np.inf, np.inf], dtype=np.float64),
        "dimer_max": np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64),
    }

    for time_ps, comp_a, comp_b in iter_prepared_frames(
        topology_path,
        trajectory_path,
        idx_a,
        idx_b,
        idx_memb_p,
        stride,
        chunk_size,
    ):
        dimer = np.vstack((comp_a, comp_b))
        bounds["frame_times_ps"].append(time_ps)
        bounds["monomer_min"] = np.minimum(bounds["monomer_min"], comp_a.min(axis=0))
        bounds["monomer_min"] = np.minimum(bounds["monomer_min"], comp_b.min(axis=0))
        bounds["monomer_max"] = np.maximum(bounds["monomer_max"], comp_a.max(axis=0))
        bounds["monomer_max"] = np.maximum(bounds["monomer_max"], comp_b.max(axis=0))
        bounds["dimer_min"] = np.minimum(bounds["dimer_min"], dimer.min(axis=0))
        bounds["dimer_max"] = np.maximum(bounds["dimer_max"], dimer.max(axis=0))

    return bounds


def aggregate_profiles(
    topology_path: Path,
    trajectory_path: Path,
    idx_a: np.ndarray,
    idx_b: np.ndarray,
    idx_memb_p: np.ndarray,
    radii_a: np.ndarray,
    radii_b: np.ndarray,
    dcel: float,
    z_subsamples: int,
    margin: float,
    stride: int,
    chunk_size: int,
    bounds: dict,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    monomer_z = build_z_values(bounds["monomer_min"][2], bounds["monomer_max"][2], dcel)
    dimer_z = build_z_values(bounds["dimer_min"][2], bounds["dimer_max"][2], dcel)

    monomer_x1 = bounds["monomer_min"][0] - margin
    monomer_x2 = bounds["monomer_max"][0] + margin
    monomer_y1 = bounds["monomer_min"][1] - margin
    monomer_y2 = bounds["monomer_max"][1] + margin

    dimer_x1 = bounds["dimer_min"][0] - margin
    dimer_x2 = bounds["dimer_max"][0] + margin
    dimer_y1 = bounds["dimer_min"][1] - margin
    dimer_y2 = bounds["dimer_max"][1] + margin

    num_frames = len(bounds["frame_times_ps"])
    monomer_samples = np.empty((num_frames * 2, len(monomer_z)), dtype=np.float32)
    dimer_samples = np.empty((num_frames, len(dimer_z)), dtype=np.float32)

    sample_index = 0
    frame_index = 0
    for time_ps, comp_a, comp_b in iter_prepared_frames(
        topology_path,
        trajectory_path,
        idx_a,
        idx_b,
        idx_memb_p,
        stride,
        chunk_size,
    ):
        dimer = np.vstack((comp_a, comp_b))
        radii_dimer = np.concatenate((radii_a, radii_b))
        monomer_samples[sample_index] = compute_profile_numba(
            comp_a,
            radii_a,
            monomer_x1,
            monomer_x2,
            monomer_y1,
            monomer_y2,
            monomer_z,
            dcel,
            z_subsamples,
        ).astype(np.float32)
        monomer_samples[sample_index + 1] = compute_profile_numba(
            comp_b,
            radii_b,
            monomer_x1,
            monomer_x2,
            monomer_y1,
            monomer_y2,
            monomer_z,
            dcel,
            z_subsamples,
        ).astype(np.float32)
        dimer_samples[frame_index] = compute_profile_numba(
            dimer,
            radii_dimer,
            dimer_x1,
            dimer_x2,
            dimer_y1,
            dimer_y2,
            dimer_z,
            dcel,
            z_subsamples,
        ).astype(np.float32)

        sample_index += 2
        frame_index += 1
        if frame_index % 25 == 0 or frame_index == num_frames:
            print(f"Processed {frame_index}/{num_frames} frames")

    return monomer_z, dimer_z, monomer_samples, dimer_samples


def profile_stats(samples: np.ndarray, low: float, high: float) -> dict:
    return {
        "mean": samples.mean(axis=0),
        "band_low": np.percentile(samples, low, axis=0),
        "band_high": np.percentile(samples, high, axis=0),
        "std": samples.std(axis=0),
    }


def write_plo(path: Path, z_values: np.ndarray, values: np.ndarray, title: str) -> None:
    with path.open("w") as handle:
        handle.write(f" #{title}\n")
        for z_value, area in zip(z_values, values):
            handle.write(f" {z_value:.6f}  {float(area):.6f}\n")


def top_bot_area(z_values: np.ndarray, values: np.ndarray) -> tuple[float, float]:
    top_mask = (z_values > 10.0) & (z_values < 20.0)
    bot_mask = (z_values > -20.0) & (z_values < -10.0)
    top = float(np.max(values[top_mask])) if np.any(top_mask) else 0.0
    bot = float(np.max(values[bot_mask])) if np.any(bot_mask) else 0.0
    return top, bot


def plot_bands(
    out_path: Path,
    monomer_z: np.ndarray,
    monomer_stats: dict,
    dimer_z: np.ndarray,
    dimer_stats: dict,
    band_low: float,
    band_high: float,
) -> None:
    fig, axes = plt.subplots(2, 1, figsize=(10, 8), sharex=False)

    axes[0].fill_between(
        monomer_z,
        monomer_stats["band_low"],
        monomer_stats["band_high"],
        color="#1f77b4",
        alpha=0.25,
        label=f"{band_low:.0f}-{band_high:.0f} percentile band",
    )
    axes[0].plot(monomer_z, monomer_stats["mean"], color="#1f77b4", linewidth=2.0, label="Mean monomer")
    axes[0].set_title("Monomer Profile (A and B pooled across all frames)")
    axes[0].set_ylabel("Occupied XY Area (Angstrom^2)")
    axes[0].grid(True, linewidth=0.3, alpha=0.5)
    axes[0].legend()

    axes[1].fill_between(
        dimer_z,
        dimer_stats["band_low"],
        dimer_stats["band_high"],
        color="#9467bd",
        alpha=0.25,
        label=f"{band_low:.0f}-{band_high:.0f} percentile band",
    )
    axes[1].plot(dimer_z, dimer_stats["mean"], color="#9467bd", linewidth=2.0, label="Mean dimer")
    axes[1].set_title("Dimer Profile (full A+B union per frame)")
    axes[1].set_xlabel("Z (Angstrom)")
    axes[1].set_ylabel("Occupied XY Area (Angstrom^2)")
    axes[1].grid(True, linewidth=0.3, alpha=0.5)
    axes[1].legend()

    plt.tight_layout()
    plt.savefig(out_path, dpi=200)
    plt.close(fig)


def main() -> None:
    args = parse_args()
    args.out_prefix.parent.mkdir(parents=True, exist_ok=True)

    topology = md.load_pdb(str(args.topology)).topology
    idx_a = topology_indices(topology, args.segid_a)
    idx_b = topology_indices(topology, args.segid_b)
    idx_memb_p = np.asarray(
        [
            atom.index
            for atom in topology.atoms
            if atom.segment_id == args.memb_segid and atom.element is not None and atom.element.symbol == "P"
        ],
        dtype=np.int32,
    )

    if len(idx_a) == 0 or len(idx_b) == 0:
        raise ValueError("Could not find both monomer segids in the topology.")

    radii_a = topology_radii(topology, idx_a, args.probe_radius, args.radius_scale)
    radii_b = topology_radii(topology, idx_b, args.probe_radius, args.radius_scale)

    print("Pass 1/2: scanning frame bounds")
    bounds = collect_bounds(
        args.topology,
        args.trajectory,
        idx_a,
        idx_b,
        idx_memb_p,
        args.stride,
        args.chunk_size,
    )

    print("Pass 2/2: computing framewise profiles")
    monomer_z, dimer_z, monomer_samples, dimer_samples = aggregate_profiles(
        args.topology,
        args.trajectory,
        idx_a,
        idx_b,
        idx_memb_p,
        radii_a,
        radii_b,
        args.dcel,
        args.z_subsamples,
        args.margin,
        args.stride,
        args.chunk_size,
        bounds,
    )

    monomer_stats = profile_stats(monomer_samples, args.band_low, args.band_high)
    dimer_stats = profile_stats(dimer_samples, args.band_low, args.band_high)

    monomer_top, monomer_bot = top_bot_area(monomer_z, monomer_stats["mean"])
    dimer_top, dimer_bot = top_bot_area(dimer_z, dimer_stats["mean"])

    overview_png = args.out_prefix.with_suffix(".bands.png")
    monomer_mean_plo = args.out_prefix.with_suffix(".monomer_mean.plo")
    dimer_mean_plo = args.out_prefix.with_suffix(".dimer_mean.plo")
    npz_path = args.out_prefix.with_suffix(".profiles.npz")
    summary_path = args.out_prefix.with_suffix(".summary.json")

    plot_bands(
        overview_png,
        monomer_z,
        monomer_stats,
        dimer_z,
        dimer_stats,
        args.band_low,
        args.band_high,
    )
    write_plo(monomer_mean_plo, monomer_z, monomer_stats["mean"], "MEAN MONOMER AREA PROFILE")
    write_plo(dimer_mean_plo, dimer_z, dimer_stats["mean"], "MEAN DIMER AREA PROFILE")

    np.savez_compressed(
        npz_path,
        monomer_z=monomer_z,
        monomer_mean=monomer_stats["mean"],
        monomer_band_low=monomer_stats["band_low"],
        monomer_band_high=monomer_stats["band_high"],
        monomer_samples=monomer_samples,
        dimer_z=dimer_z,
        dimer_mean=dimer_stats["mean"],
        dimer_band_low=dimer_stats["band_low"],
        dimer_band_high=dimer_stats["band_high"],
        dimer_samples=dimer_samples,
        frame_times_ps=np.asarray(bounds["frame_times_ps"], dtype=np.int32),
    )

    summary = {
        "topology": str(args.topology),
        "trajectory": str(args.trajectory),
        "num_frames": int(len(bounds["frame_times_ps"])),
        "stride": int(args.stride),
        "band_percentiles": [float(args.band_low), float(args.band_high)],
        "monomer": {
            "segids": [args.segid_a, args.segid_b],
            "num_samples": int(monomer_samples.shape[0]),
            "zmin": float(monomer_z.min()) if len(monomer_z) else 0.0,
            "zmax": float(monomer_z.max()) if len(monomer_z) else 0.0,
            "top_area_10_to_20": monomer_top,
            "bot_area_minus20_to_minus10": monomer_bot,
        },
        "dimer": {
            "segids": [args.segid_a, args.segid_b],
            "num_samples": int(dimer_samples.shape[0]),
            "zmin": float(dimer_z.min()) if len(dimer_z) else 0.0,
            "zmax": float(dimer_z.max()) if len(dimer_z) else 0.0,
            "top_area_10_to_20": dimer_top,
            "bot_area_minus20_to_minus10": dimer_bot,
        },
        "outputs": {
            "bands_png": str(overview_png),
            "monomer_mean_plo": str(monomer_mean_plo),
            "dimer_mean_plo": str(dimer_mean_plo),
            "profiles_npz": str(npz_path),
            "summary_json": str(summary_path),
        },
    }

    with summary_path.open("w") as handle:
        json.dump(summary, handle, indent=2, sort_keys=True)
        handle.write("\n")

    print(f"Wrote band plot to:      {overview_png}")
    print(f"Wrote monomer mean to:   {monomer_mean_plo}")
    print(f"Wrote dimer mean to:     {dimer_mean_plo}")
    print(f"Wrote raw profiles to:   {npz_path}")
    print(f"Wrote summary to:        {summary_path}")
    print(f"Monomer mean top/bot:    {monomer_top:.3f} / {monomer_bot:.3f} A^2")
    print(f"Dimer mean top/bot:      {dimer_top:.3f} / {dimer_bot:.3f} A^2")


if __name__ == "__main__":
    main()
