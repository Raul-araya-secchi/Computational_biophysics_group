#!/usr/bin/env python3
"""Monomer area-profile bands across an MD trajectory."""

from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from trajectory_area_bands import (
    apply_row_transform,
    build_z_values,
    compute_profile_numba,
    iter_prepared_frames,
    kabsch_row_fit,
    parse_residue_range,
    plot_bands,
    profile_stats,
    reference_fit_coords,
    top_bot_area,
    topology_radii,
    write_plo,
)
from trajectory_area_bands import md


def topology_indices(topology, chain_id, residue_range=None):

    indices = []

    for atom in topology.atoms:

        if atom.residue.chain.chain_id != chain_id:
            continue

        if not atom.residue.is_protein:
            continue

        resid = atom.residue.resSeq

        if residue_range is not None:
            start, end = residue_range

            if not (start <= resid <= end):
                continue

        indices.append(atom.index)

    return np.asarray(indices, dtype=np.int32)


def topology_fit_indices(
    topology,
    chain_id,
    residue_range=None,
    atom_name="CA",
):

    fit = {}

    for atom in topology.atoms:

        if atom.residue.chain.chain_id != chain_id:
            continue

        if not atom.residue.is_protein:
            continue

        if atom.name != atom_name:
            continue

        resid = atom.residue.resSeq

        if residue_range is not None:
            start, end = residue_range

            if not (start <= resid <= end):
                continue

        fit[resid] = atom.index

    return fit


def parse_args() -> argparse.Namespace:

    parser = argparse.ArgumentParser(
        description="Build monomer area-profile bands from an XTC."
    )

    parser.add_argument("--topology", type=Path, required=True)
    parser.add_argument("--trajectory", type=Path, required=True)
    parser.add_argument("--out-prefix", type=Path, required=True)

    parser.add_argument("--chain-a", default="A")
    parser.add_argument("--chain-b", default="B")

    parser.add_argument("--residue-range", default="41:501")

    parser.add_argument("--reference-pdb", type=Path)
    parser.add_argument("--reference-chain-a", default="A")
    parser.add_argument("--reference-chain-b", default="B")

    parser.add_argument("--dcel", type=float, default=0.2)
    parser.add_argument("--z-subsamples", type=int, default=5)
    parser.add_argument("--margin", type=float, default=5.0)

    parser.add_argument("--probe-radius", type=float, default=1.529)
    parser.add_argument("--radius-scale", type=float, default=0.85)

    parser.add_argument("--band-low", type=float, default=5.0)
    parser.add_argument("--band-high", type=float, default=95.0)

    parser.add_argument("--stride", type=int, default=1)
    parser.add_argument("--chunk-size", type=int, default=10)

    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, (os.cpu_count() or 4) // 2),
    )

    return parser.parse_args()


def plot_monomer_panels(
    out_path: Path,
    z_values: np.ndarray,
    stats_a: dict,
    stats_b: dict,
    stats_combined: dict,
    dimer_z: np.ndarray,
    stats_dimer: dict,
    band_low: float,
    band_high: float,
) -> None:

    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(4, 1, figsize=(10, 14), sharex=False)

    panels = [
        ("Monomer A", z_values, stats_a, "#1f77b4"),
        ("Monomer B", z_values, stats_b, "#2ca02c"),
        ("Combined Monomer ((A+B)/2 per frame)", z_values, stats_combined, "#d62728"),
        ("True Dimer Union (A+B per frame)", dimer_z, stats_dimer, "#9467bd"),
    ]

    for ax, (title, z_axis, stats, color) in zip(axes, panels):

        ax.fill_between(
            z_axis,
            stats["band_low"],
            stats["band_high"],
            color=color,
            alpha=0.25,
            label=f"{band_low:.0f}-{band_high:.0f} percentile band",
        )

        ax.plot(
            z_axis,
            stats["mean"],
            color=color,
            linewidth=2.0,
            label="Mean",
        )

        ax.set_title(title)
        ax.set_ylabel("Occupied XY Area (Angstrom^2)")
        ax.grid(True, linewidth=0.3, alpha=0.5)
        ax.legend()

    axes[-1].set_xlabel("Z (Angstrom)")

    plt.tight_layout()
    plt.savefig(out_path, dpi=200)
    plt.close(fig)


def main() -> None:

    args = parse_args()

    args.out_prefix.parent.mkdir(parents=True, exist_ok=True)

    residue_range = parse_residue_range(args.residue_range)

    topology = md.load_pdb(str(args.topology)).topology

    chains = sorted(
        c for c in set(atom.residue.chain.chain_id for atom in topology.atoms)
        if c.strip()
    )

    print("Detected chains:")
    print(chains)

    idx_a = topology_indices(
        topology,
        args.chain_a,
        residue_range=residue_range,
    )

    idx_b = topology_indices(
        topology,
        args.chain_b,
        residue_range=residue_range,
    )

    idx_memb_p = np.asarray(
        [
            atom.index
            for atom in topology.atoms
            if atom.name == "P"
            and atom.residue.name in {"POPC", "POPE", "POPS", "CHOL"}
        ],
        dtype=np.int32,
    )

    print(f"Protein atoms chain A: {len(idx_a)}")
    print(f"Protein atoms chain B: {len(idx_b)}")
    print(f"Membrane phosphorus atoms: {len(idx_memb_p)}")

    radii_a = topology_radii(
        topology,
        idx_a,
        args.probe_radius,
        args.radius_scale,
    )

    radii_b = topology_radii(
        topology,
        idx_b,
        args.probe_radius,
        args.radius_scale,
    )

    local_a = {
        int(global_index): local_index
        for local_index, global_index in enumerate(idx_a)
    }

    local_b = {
        int(global_index): local_index
        for local_index, global_index in enumerate(idx_b)
    }

    fit_map_a = None
    fit_map_b = None
    fit_target_a = None
    fit_target_b = None
    fit_target_dimer = None

    if args.reference_pdb is not None:

        ref_a = reference_fit_coords(
            args.reference_pdb,
            args.reference_chain_a,
            residue_range,
            atom_name="CA",
        )

        ref_b = reference_fit_coords(
            args.reference_pdb,
            args.reference_chain_b,
            residue_range,
            atom_name="CA",
        )

        mob_a = topology_fit_indices(
            topology,
            args.chain_a,
            residue_range,
            atom_name="CA",
        )

        mob_b = topology_fit_indices(
            topology,
            args.chain_b,
            residue_range,
            atom_name="CA",
        )

        common_a = sorted(set(ref_a) & set(mob_a))
        common_b = sorted(set(ref_b) & set(mob_b))

        print("Shared CA residues A:", len(common_a))
        print("Shared CA residues B:", len(common_b))

        if len(common_a) < 20 or len(common_b) < 20:

            print("Reference A residues:", list(ref_a.keys())[:20])
            print("Mobile A residues:", list(mob_a.keys())[:20])

            print("Reference B residues:", list(ref_b.keys())[:20])
            print("Mobile B residues:", list(mob_b.keys())[:20])

            raise ValueError(
                "Too few shared CA residues for reliable reference alignment."
            )

        fit_map_a = np.asarray(
            [local_a[mob_a[r]] for r in common_a],
            dtype=np.int32,
        )

        fit_map_b = np.asarray(
            [local_b[mob_b[r]] for r in common_b],
            dtype=np.int32,
        )

        fit_target_a = np.asarray(
            [ref_a[r] for r in common_a],
            dtype=np.float64,
        )

        fit_target_b = np.asarray(
            [ref_b[r] for r in common_b],
            dtype=np.float64,
        )

        fit_target_dimer = np.vstack(
            (
                fit_target_a,
                fit_target_b,
            )
        )

    frame_times = []

    monomer_min = np.array([np.inf, np.inf, np.inf], dtype=np.float64)
    monomer_max = np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64)

    dimer_min = np.array([np.inf, np.inf, np.inf], dtype=np.float64)
    dimer_max = np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64)

    print("Pass 1/2: scanning monomer bounds", flush=True)

    for time_ps, comp_a, comp_b in iter_prepared_frames(
        args.topology,
        args.trajectory,
        idx_a,
        idx_b,
        idx_memb_p,
        args.stride,
        args.chunk_size,
    ):

        raw_a = comp_a
        raw_b = comp_b

        if fit_target_a is not None:

            rot_a, trans_a = kabsch_row_fit(
                raw_a[fit_map_a],
                fit_target_a,
            )

            rot_b, trans_b = kabsch_row_fit(
                raw_b[fit_map_b],
                fit_target_b,
            )

            comp_a = apply_row_transform(raw_a, rot_a, trans_a)
            comp_b = apply_row_transform(raw_b, rot_b, trans_b)

            dimer_mobile = np.vstack(
                (
                    raw_a[fit_map_a],
                    raw_b[fit_map_b],
                )
            )

            rot_d, trans_d = kabsch_row_fit(
                dimer_mobile,
                fit_target_dimer,
            )

            dimer = np.vstack(
                (
                    apply_row_transform(raw_a, rot_d, trans_d),
                    apply_row_transform(raw_b, rot_d, trans_d),
                )
            )

        else:

            dimer = np.vstack((comp_a, comp_b))

        frame_times.append(time_ps)

        monomer_min = np.minimum(monomer_min, comp_a.min(axis=0))
        monomer_min = np.minimum(monomer_min, comp_b.min(axis=0))

        monomer_max = np.maximum(monomer_max, comp_a.max(axis=0))
        monomer_max = np.maximum(monomer_max, comp_b.max(axis=0))

        dimer_min = np.minimum(dimer_min, dimer.min(axis=0))
        dimer_max = np.maximum(dimer_max, dimer.max(axis=0))

    z_values = build_z_values(monomer_min[2], monomer_max[2], args.dcel)

    x1 = monomer_min[0] - args.margin
    x2 = monomer_max[0] + args.margin

    y1 = monomer_min[1] - args.margin
    y2 = monomer_max[1] + args.margin

    num_frames = len(frame_times)

    samples_a = np.empty((num_frames, len(z_values)), dtype=np.float32)
    samples_b = np.empty((num_frames, len(z_values)), dtype=np.float32)

    dimer_z = build_z_values(dimer_min[2], dimer_max[2], args.dcel)

    dx1 = dimer_min[0] - args.margin
    dx2 = dimer_max[0] + args.margin

    dy1 = dimer_min[1] - args.margin
    dy2 = dimer_max[1] + args.margin

    radii_dimer = np.concatenate((radii_a, radii_b))

    samples_dimer = np.empty((num_frames, len(dimer_z)), dtype=np.float32)

    print("Pass 2/2: computing framewise monomer profiles", flush=True)

    prepared_frames = list(
        iter_prepared_frames(
            args.topology,
            args.trajectory,
            idx_a,
            idx_b,
            idx_memb_p,
            args.stride,
            args.chunk_size,
        )
    )

    if not prepared_frames:
        raise ValueError("No frames found in trajectory after applying stride.")

    def worker(payload):

        _, comp_a, comp_b = payload

        raw_a = comp_a
        raw_b = comp_b

        if fit_target_a is not None:

            rot_a, trans_a = kabsch_row_fit(
                raw_a[fit_map_a],
                fit_target_a,
            )

            rot_b, trans_b = kabsch_row_fit(
                raw_b[fit_map_b],
                fit_target_b,
            )

            comp_a = apply_row_transform(raw_a, rot_a, trans_a)
            comp_b = apply_row_transform(raw_b, rot_b, trans_b)

        prof_a = compute_profile_numba(
            comp_a,
            radii_a,
            x1,
            x2,
            y1,
            y2,
            z_values,
            args.dcel,
            args.z_subsamples,
        ).astype(np.float32)

        prof_b = compute_profile_numba(
            comp_b,
            radii_b,
            x1,
            x2,
            y1,
            y2,
            z_values,
            args.dcel,
            args.z_subsamples,
        ).astype(np.float32)

        if fit_target_a is not None:

            dimer_mobile = np.vstack(
                (
                    raw_a[fit_map_a],
                    raw_b[fit_map_b],
                )
            )

            rot_d, trans_d = kabsch_row_fit(
                dimer_mobile,
                fit_target_dimer,
            )

            dimer = np.vstack(
                (
                    apply_row_transform(raw_a, rot_d, trans_d),
                    apply_row_transform(raw_b, rot_d, trans_d),
                )
            )

        else:

            dimer = np.vstack((comp_a, comp_b))

        prof_d = compute_profile_numba(
            dimer,
            radii_dimer,
            dx1,
            dx2,
            dy1,
            dy2,
            dimer_z,
            args.dcel,
            args.z_subsamples,
        ).astype(np.float32)

        return prof_a, prof_b, prof_d

    samples_a[0], samples_b[0], samples_dimer[0] = worker(prepared_frames[0])

    frame_index = 1

    if num_frames >= 1:
        print(f"Processed 1/{num_frames} frames", flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as executor:

        for prof_a, prof_b, prof_d in executor.map(worker, prepared_frames[1:]):

            samples_a[frame_index] = prof_a
            samples_b[frame_index] = prof_b
            samples_dimer[frame_index] = prof_d

            frame_index += 1

            if frame_index % 25 == 0 or frame_index == num_frames:
                print(f"Processed {frame_index}/{num_frames} frames", flush=True)

    samples_combined = 0.5 * (samples_a + samples_b)

    stats_a = profile_stats(samples_a, args.band_low, args.band_high)
    stats_b = profile_stats(samples_b, args.band_low, args.band_high)
    stats_combined = profile_stats(samples_combined, args.band_low, args.band_high)
    stats_dimer = profile_stats(samples_dimer, args.band_low, args.band_high)

    top_a, bot_a = top_bot_area(z_values, stats_a["mean"])
    top_b, bot_b = top_bot_area(z_values, stats_b["mean"])
    top_c, bot_c = top_bot_area(z_values, stats_combined["mean"])
    top_d, bot_d = top_bot_area(dimer_z, stats_dimer["mean"])

    png_path = args.out_prefix.with_suffix(".bands.png")

    mean_a_path = args.out_prefix.with_suffix(".chainA_mean.plo")
    mean_b_path = args.out_prefix.with_suffix(".chainB_mean.plo")
    mean_c_path = args.out_prefix.with_suffix(".combined_mean.plo")
    mean_d_path = args.out_prefix.with_suffix(".dimer_mean.plo")

    npz_path = args.out_prefix.with_suffix(".profiles.npz")
    summary_path = args.out_prefix.with_suffix(".summary.json")

    plot_monomer_panels(
        png_path,
        z_values,
        stats_a,
        stats_b,
        stats_combined,
        dimer_z,
        stats_dimer,
        args.band_low,
        args.band_high,
    )

    write_plo(mean_a_path, z_values, stats_a["mean"], "MEAN MONOMER A AREA PROFILE")
    write_plo(mean_b_path, z_values, stats_b["mean"], "MEAN MONOMER B AREA PROFILE")
    write_plo(mean_c_path, z_values, stats_combined["mean"], "MEAN COMBINED MONOMER AREA PROFILE")
    write_plo(mean_d_path, dimer_z, stats_dimer["mean"], "MEAN TRUE DIMER AREA PROFILE")

    np.savez_compressed(
        npz_path,
        z=z_values,
        dimer_z=dimer_z,
        frame_times_ps=np.asarray(frame_times, dtype=np.int32),
        chain_a_mean=stats_a["mean"],
        chain_a_low=stats_a["band_low"],
        chain_a_high=stats_a["band_high"],
        chain_a_samples=samples_a,
        chain_b_mean=stats_b["mean"],
        chain_b_low=stats_b["band_low"],
        chain_b_high=stats_b["band_high"],
        chain_b_samples=samples_b,
        combined_mean=stats_combined["mean"],
        combined_low=stats_combined["band_low"],
        combined_high=stats_combined["band_high"],
        combined_samples=samples_combined,
        dimer_mean=stats_dimer["mean"],
        dimer_low=stats_dimer["band_low"],
        dimer_high=stats_dimer["band_high"],
        dimer_samples=samples_dimer,
    )

    summary = {
        "topology": str(args.topology),
        "trajectory": str(args.trajectory),
        "num_frames": int(num_frames),
        "stride": int(args.stride),
        "band_percentiles": [float(args.band_low), float(args.band_high)],
        "residue_range": None if residue_range is None else {
            "start": residue_range[0],
            "end": residue_range[1],
        },
        "reference_alignment": None
        if args.reference_pdb is None
        else {
            "reference_pdb": str(args.reference_pdb),
            "reference_chain_a": args.reference_chain_a,
            "reference_chain_b": args.reference_chain_b,
        },
        "chain_a": {
            "chain": args.chain_a,
            "top_area_10_to_20": top_a,
            "bot_area_minus20_to_minus10": bot_a,
        },
        "chain_b": {
            "chain": args.chain_b,
            "top_area_10_to_20": top_b,
            "bot_area_minus20_to_minus10": bot_b,
        },
    }

    with summary_path.open("w") as handle:
        json.dump(summary, handle, indent=2, sort_keys=True)
        handle.write("\n")

    print(f"Wrote monomer band plot to: {png_path}")
    print(f"Wrote chain A mean to:      {mean_a_path}")
    print(f"Wrote chain B mean to:      {mean_b_path}")
    print(f"Wrote combined mean to:     {mean_c_path}")
    print(f"Wrote dimer mean to:        {mean_d_path}")
    print(f"Wrote raw profiles to:      {npz_path}")
    print(f"Wrote summary to:           {summary_path}")


if __name__ == "__main__":
    main()
