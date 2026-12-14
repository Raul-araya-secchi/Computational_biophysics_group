#!/usr/bin/env python3
"""Lipid interactions around residue 307 and the TM6 hinge of prestin.

Analyses (all written as CSV files sharing one output prefix):
1. Residue-307 chi1/chi2 rotamers.
2. Lipid contacts and residence times for residue 307 and the TM6 hinge.
3. Lipid-tail penetration into the TM6/TM7/TM12 hinge region.
4. Acyl-chain order near the hinge versus bulk lipids.

It can be used from `03_lipid_interaction.ipynb` or from the command line:

    python lipid_interaction.py --topology topology.pdb --trajectory st_0.xtc \\
        --system-label WT_0 --output-prefix results/WT_0 --start 500 --step 10
"""

from __future__ import annotations

import argparse
import csv
import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import numpy as np

try:
    import MDAnalysis as mda
    from MDAnalysis.lib import distances
except ImportError as exc:  # pragma: no cover - useful error message
    raise SystemExit(
        "This script requires MDAnalysis. Install it with `conda install -c conda-forge mdanalysis`."
    ) from exc


# ---------------------------------------------------------------------------
# System definition. Edit these for your own system, or override them from the
# notebook (e.g. `lia.LIPID_SELECTION = "resname POPE"`). The defaults match a
# CHARMM36 prestin dimer (segid A / B) in a pure POPC bilayer.
# ---------------------------------------------------------------------------

MONOMERS = {
    "monomer_A": "protein and segid A",
    "monomer_B": "protein and segid B",
}

# POPC acyl-chain carbons (CHARMM36 names): sn-2 = C22..C218, sn-1 = C32..C316.
SN2_TAIL = [f"C2{i}" for i in range(2, 19)]
SN1_TAIL = [f"C3{i}" for i in range(2, 17)]
TAIL_NAMES = SN2_TAIL + SN1_TAIL

LIPID_SELECTION = "resname POPC"
LIPID_TAIL_SELECTION = f"({LIPID_SELECTION}) and name " + " ".join(TAIL_NAMES)
# Everything that is not an acyl-chain carbon (includes lipid hydrogens, if present).
LIPID_HEADGROUP_SELECTION = f"({LIPID_SELECTION}) and not (name " + " ".join(TAIL_NAMES) + ")"
LEAFLET_MARKER_SELECTION = f"({LIPID_SELECTION}) and name P"

# Residues of interest.
RESIDUE_307 = 307
HINGE_RESIDS = "274 275"
# TM6 near the hinge, TM7 around residue 307, and the facing stretch of TM12.
HINGE_REGION_RESIDS = "270:280 300:310 445:455"

# Consecutive carbon pairs used for the tail-order proxy, per lipid resname.
LIPID_TAIL_SEGMENTS_BY_RESNAME = {
    "POPC": list(zip(SN2_TAIL[:-1], SN2_TAIL[1:])) + list(zip(SN1_TAIL[:-1], SN1_TAIL[1:])),
}


# ---------------------------------------------------------------------------
# Analysis parameters.
# ---------------------------------------------------------------------------

CONTACT_CUTOFF_A = 4.5
PENETRATION_CUTOFF_A = 5.0
LOCAL_ORDER_CUTOFF_A = 6.0
BULK_EXCLUSION_CUTOFF_A = 15.0

ROTAMER_CENTERS = {
    "gauche_minus": -60.0,
    "trans": 180.0,
    "gauche_plus": 60.0,
}


@dataclass
class FrameConfig:
    start: int | None
    stop: int | None
    step: int


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Prestin lipid-interaction trajectory analyses."
    )
    parser.add_argument("--topology", required=True, help="Topology file.")
    parser.add_argument("--trajectory", required=True, help="Trajectory file.")
    parser.add_argument("--system-label", default="system", help="Label for outputs.")
    parser.add_argument("--output-prefix", default="results/lipid_interaction", help="Output file prefix.")
    parser.add_argument("--start", type=int, default=None, help="First frame to analyze.")
    parser.add_argument("--stop", type=int, default=None, help="Stop frame, Python slicing style.")
    parser.add_argument("--step", type=int, default=1, help="Frame stride.")
    parser.add_argument("--contact-cutoff", type=float, default=CONTACT_CUTOFF_A)
    parser.add_argument("--penetration-cutoff", type=float, default=PENETRATION_CUTOFF_A)
    parser.add_argument("--local-order-cutoff", type=float, default=LOCAL_ORDER_CUTOFF_A)
    parser.add_argument("--bulk-exclusion-cutoff", type=float, default=BULK_EXCLUSION_CUTOFF_A)
    return parser.parse_args()


def write_csv(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("")
        return
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def circular_angle_difference(angle_a: float, angle_b: float) -> float:
    return (angle_a - angle_b + 180.0) % 360.0 - 180.0


def classify_rotamer(angle_deg: float) -> str:
    if not np.isfinite(angle_deg):
        return "missing"
    return min(
        ROTAMER_CENTERS,
        key=lambda state: abs(circular_angle_difference(angle_deg, ROTAMER_CENTERS[state])),
    )


def state_entropy(states: list[str]) -> float:
    valid = [state for state in states if state != "missing"]
    if not valid:
        return float("nan")
    counts = Counter(valid)
    probs = np.array(list(counts.values()), dtype=float) / len(valid)
    return float(-(probs * np.log(probs)).sum())


def transition_rate_per_us(states: list[str], times_ps: list[float]) -> float:
    valid_pairs = [
        (states[i - 1], states[i])
        for i in range(1, len(states))
        if states[i - 1] != "missing" and states[i] != "missing"
    ]
    if not valid_pairs or len(times_ps) < 2:
        return float("nan")
    transitions = sum(prev != curr for prev, curr in valid_pairs)
    duration_us = (max(times_ps) - min(times_ps)) / 1_000_000.0
    return float(transitions / duration_us) if duration_us > 0 else float("nan")


def dihedral_deg(p0: np.ndarray, p1: np.ndarray, p2: np.ndarray, p3: np.ndarray) -> float:
    b0 = -(p1 - p0)
    b1 = p2 - p1
    b2 = p3 - p2
    b1 /= np.linalg.norm(b1)
    v = b0 - np.dot(b0, b1) * b1
    w = b2 - np.dot(b2, b1) * b1
    x = np.dot(v, w)
    y = np.dot(np.cross(b1, v), w)
    return float(np.degrees(np.arctan2(y, x)))


def atom_position_by_name(residue, atom_name: str) -> np.ndarray | None:
    atoms = residue.atoms.select_atoms(f"name {atom_name}")
    if len(atoms) == 0:
        return None
    return atoms[0].position.copy()


def chi_atom_names(resname: str) -> dict[str, tuple[str, str, str, str]]:
    resname = resname.upper()
    if resname == "PHE":
        return {
            "chi1": ("N", "CA", "CB", "CG"),
            "chi2": ("CA", "CB", "CG", "CD1"),
        }
    if resname == "LEU":
        return {
            "chi1": ("N", "CA", "CB", "CG"),
            "chi2": ("CA", "CB", "CG", "CD1"),
        }
    return {}


def calculate_residue_chis(residue) -> dict[str, float]:
    chis = {}
    for chi_name, atom_names in chi_atom_names(residue.resname).items():
        positions = [atom_position_by_name(residue, atom_name) for atom_name in atom_names]
        if any(position is None for position in positions):
            chis[chi_name] = float("nan")
        else:
            chis[chi_name] = dihedral_deg(*positions)
    return chis


def lipid_identity(residue) -> str:
    return f"{residue.segid}:{residue.resname}:{residue.resid}:{residue.resindex}"


def residue_leaflet(residue, marker_selection: str, midplane_z: float) -> str:
    markers = residue.atoms.select_atoms(marker_selection)
    atom_group = markers if len(markers) else residue.atoms
    z = float(atom_group.center_of_geometry()[2])
    return "upper" if z >= midplane_z else "lower"


def current_midplane_z(universe: mda.Universe) -> float:
    markers = universe.select_atoms(LEAFLET_MARKER_SELECTION)
    if len(markers):
        return float(np.median(markers.positions[:, 2]))
    lipids = universe.select_atoms(LIPID_SELECTION)
    return float(np.median(lipids.positions[:, 2]))


def atom_contact_pairs(group_a, group_b, cutoff: float, box) -> np.ndarray:
    if len(group_a) == 0 or len(group_b) == 0:
        return np.empty((0, 2), dtype=int)
    pairs = distances.capped_distance(
        group_a.positions,
        group_b.positions,
        max_cutoff=cutoff,
        box=box,
        return_distances=False,
    )
    return np.asarray(pairs, dtype=int).reshape((-1, 2))


def contact_row(
    system_label: str,
    monomer: str,
    target_name: str,
    ts,
    target_atoms,
    lipid_atoms,
    lipid_tail_atoms,
    lipid_head_atoms,
    cutoff: float,
    midplane_z: float,
) -> tuple[dict[str, object], set[str]]:
    all_pairs = atom_contact_pairs(target_atoms, lipid_atoms, cutoff, ts.dimensions)
    tail_pairs = atom_contact_pairs(target_atoms, lipid_tail_atoms, cutoff, ts.dimensions)
    head_pairs = atom_contact_pairs(target_atoms, lipid_head_atoms, cutoff, ts.dimensions)

    contact_lipid_atoms = lipid_atoms[all_pairs[:, 1]] if len(all_pairs) else lipid_atoms[:0]
    contact_residues = contact_lipid_atoms.residues
    contact_ids = {lipid_identity(residue) for residue in contact_residues}
    leaflet_counts = Counter(
        residue_leaflet(residue, LEAFLET_MARKER_SELECTION, midplane_z)
        for residue in contact_residues
    )

    row = {
        "system": system_label,
        "monomer": monomer,
        "target": target_name,
        "frame": int(ts.frame),
        "time_ps": float(ts.time),
        "cutoff_A": cutoff,
        "atom_contacts_all_lipid": int(len(all_pairs)),
        "atom_contacts_tail": int(len(tail_pairs)),
        "atom_contacts_headgroup": int(len(head_pairs)),
        "unique_lipids": int(len(contact_ids)),
        "unique_lipids_upper": int(leaflet_counts.get("upper", 0)),
        "unique_lipids_lower": int(leaflet_counts.get("lower", 0)),
    }
    return row, contact_ids


def lifetimes_from_contact_sets(
    contact_sets: list[set[str]],
    frame_dt_ps: float,
    system_label: str,
    monomer: str,
    target: str,
) -> list[dict[str, object]]:
    active: dict[str, int] = {}
    lifetimes = []

    for frame_index, contacts_in_frame in enumerate(contact_sets):
        for lipid_id in contacts_in_frame:
            active[lipid_id] = active.get(lipid_id, 0) + 1
        ended = [lipid_id for lipid_id in active if lipid_id not in contacts_in_frame]
        for lipid_id in ended:
            lifetime_frames = active.pop(lipid_id)
            lifetimes.append(
                {
                    "system": system_label,
                    "monomer": monomer,
                    "target": target,
                    "lipid_id": lipid_id,
                    "lifetime_frames": lifetime_frames,
                    "lifetime_ps": lifetime_frames * frame_dt_ps,
                    "lifetime_ns": lifetime_frames * frame_dt_ps / 1000.0,
                }
            )

    for lipid_id, lifetime_frames in active.items():
        lifetimes.append(
            {
                "system": system_label,
                "monomer": monomer,
                "target": target,
                "lipid_id": lipid_id,
                "lifetime_frames": lifetime_frames,
                "lifetime_ps": lifetime_frames * frame_dt_ps,
                "lifetime_ns": lifetime_frames * frame_dt_ps / 1000.0,
            }
        )
    return lifetimes


def summarize_contact_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    grouped: dict[tuple[str, str, str], list[dict[str, object]]] = {}
    for row in rows:
        grouped.setdefault((row["system"], row["monomer"], row["target"]), []).append(row)

    summaries = []
    for (system, monomer, target), group_rows in grouped.items():
        unique_lipids = np.array([row["unique_lipids"] for row in group_rows], dtype=float)
        summaries.append(
            {
                "system": system,
                "monomer": monomer,
                "target": target,
                "n_frames": len(group_rows),
                "mean_unique_lipids": float(np.mean(unique_lipids)),
                "median_unique_lipids": float(np.median(unique_lipids)),
                "contact_occupancy_fraction": float(np.mean(unique_lipids > 0)),
                "mean_tail_atom_contacts": float(
                    np.mean([row["atom_contacts_tail"] for row in group_rows])
                ),
                "mean_headgroup_atom_contacts": float(
                    np.mean([row["atom_contacts_headgroup"] for row in group_rows])
                ),
                "mean_upper_lipids": float(np.mean([row["unique_lipids_upper"] for row in group_rows])),
                "mean_lower_lipids": float(np.mean([row["unique_lipids_lower"] for row in group_rows])),
            }
        )
    return summaries


def residue_order_parameter(residue) -> tuple[float, int]:
    segment_values = []
    for atom_a, atom_b in LIPID_TAIL_SEGMENTS_BY_RESNAME.get(residue.resname.upper(), []):
        atoms_a = residue.atoms.select_atoms(f"name {atom_a}")
        atoms_b = residue.atoms.select_atoms(f"name {atom_b}")
        if len(atoms_a) == 0 or len(atoms_b) == 0:
            continue
        vector = atoms_b[0].position - atoms_a[0].position
        norm = np.linalg.norm(vector)
        if norm == 0:
            continue
        cos_theta = vector[2] / norm
        segment_values.append(0.5 * (3.0 * cos_theta**2 - 1.0))
    if not segment_values:
        return float("nan"), 0
    return float(np.mean(segment_values)), len(segment_values)


def residues_within_cutoff(atom_group_a, atom_group_b, cutoff: float, box) -> set[int]:
    pairs = atom_contact_pairs(atom_group_a, atom_group_b, cutoff, box)
    if len(pairs) == 0:
        return set()
    return set(atom_group_b[pairs[:, 1]].resindices)


def run_analysis(args: argparse.Namespace) -> None:
    universe = mda.Universe(args.topology, args.trajectory)
    frame_cfg = FrameConfig(args.start, args.stop, args.step)
    output_prefix = Path(args.output_prefix)
    output_prefix.parent.mkdir(parents=True, exist_ok=True)

    lipid_atoms = universe.select_atoms(LIPID_SELECTION)
    lipid_tail_atoms = universe.select_atoms(LIPID_TAIL_SELECTION)
    lipid_head_atoms = universe.select_atoms(LIPID_HEADGROUP_SELECTION)
    protein_heavy = universe.select_atoms("protein and not name H*")

    print(f"Loaded {args.system_label}: {universe.atoms.n_atoms} atoms, {universe.trajectory.n_frames} frames")
    print(f"Lipids selected: {len(lipid_atoms.residues)} residues, {len(lipid_atoms)} atoms")
    print(f"Lipid tail atoms selected: {len(lipid_tail_atoms)}")
    print(f"Lipid headgroup atoms selected: {len(lipid_head_atoms)}")

    rotamer_rows: list[dict[str, object]] = []
    contact_rows: list[dict[str, object]] = []
    penetration_rows: list[dict[str, object]] = []
    order_rows: list[dict[str, object]] = []
    contact_sets_by_target: dict[tuple[str, str], list[set[str]]] = {}
    analyzed_times_ps: list[float] = []

    for ts in universe.trajectory[frame_cfg.start : frame_cfg.stop : frame_cfg.step]:
        analyzed_times_ps.append(float(ts.time))
        midplane_z = current_midplane_z(universe)

        for monomer, monomer_sel in MONOMERS.items():
            monomer_atoms = universe.select_atoms(monomer_sel)
            if len(monomer_atoms) == 0:
                continue

            residue_307_atoms = universe.select_atoms(
                f"({monomer_sel}) and resid {RESIDUE_307} and not name H*"
            )
            residue_307_sidechain = universe.select_atoms(
                f"({monomer_sel}) and resid {RESIDUE_307} and not backbone and not name H*"
            )
            hinge_atoms = universe.select_atoms(
                f"({monomer_sel}) and resid {HINGE_RESIDS} and not name H*"
            )
            hinge_region_atoms = universe.select_atoms(
                f"({monomer_sel}) and resid {HINGE_REGION_RESIDS} and not name H*"
            )

            if len(residue_307_atoms.residues) == 1:
                residue = residue_307_atoms.residues[0]
                chis = calculate_residue_chis(residue)
                rotamer_rows.append(
                    {
                        "system": args.system_label,
                        "monomer": monomer,
                        "frame": int(ts.frame),
                        "time_ps": float(ts.time),
                        "resid": int(residue.resid),
                        "resname": residue.resname,
                        "chi1_deg": chis.get("chi1", float("nan")),
                        "chi2_deg": chis.get("chi2", float("nan")),
                        "chi1_rotamer": classify_rotamer(chis.get("chi1", float("nan"))),
                        "chi2_rotamer": classify_rotamer(chis.get("chi2", float("nan"))),
                    }
                )

            targets = {
                "residue_307_sidechain": residue_307_sidechain,
                "hinge_274_275": hinge_atoms,
                "hinge_region_TM6_TM7_TM12": hinge_region_atoms,
            }
            for target_name, target_atoms in targets.items():
                if len(target_atoms) == 0:
                    continue
                row, contact_ids = contact_row(
                    args.system_label,
                    monomer,
                    target_name,
                    ts,
                    target_atoms,
                    lipid_atoms,
                    lipid_tail_atoms,
                    lipid_head_atoms,
                    args.contact_cutoff,
                    midplane_z,
                )
                contact_rows.append(row)
                contact_sets_by_target.setdefault((monomer, target_name), []).append(contact_ids)

            if len(hinge_region_atoms):
                tail_pairs = atom_contact_pairs(
                    hinge_region_atoms,
                    lipid_tail_atoms,
                    args.penetration_cutoff,
                    ts.dimensions,
                )
                tail_resindices = (
                    set(lipid_tail_atoms[tail_pairs[:, 1]].resindices) if len(tail_pairs) else set()
                )
                penetration_rows.append(
                    {
                        "system": args.system_label,
                        "monomer": monomer,
                        "frame": int(ts.frame),
                        "time_ps": float(ts.time),
                        "target": "hinge_region_TM6_TM7_TM12",
                        "penetration_cutoff_A": args.penetration_cutoff,
                        "tail_atom_contacts": int(len(tail_pairs)),
                        "unique_lipids_with_tail_penetration": int(len(tail_resindices)),
                    }
                )

                local_resindices = residues_within_cutoff(
                    hinge_region_atoms,
                    lipid_atoms,
                    args.local_order_cutoff,
                    ts.dimensions,
                )
                protein_near_resindices = residues_within_cutoff(
                    protein_heavy,
                    lipid_atoms,
                    args.bulk_exclusion_cutoff,
                    ts.dimensions,
                )
                all_lipid_resindices = set(lipid_atoms.resindices)
                bulk_resindices = all_lipid_resindices - protein_near_resindices

                for region_name, resindices in (
                    ("near_hinge", local_resindices),
                    ("bulk_far_from_protein", bulk_resindices),
                ):
                    order_values = []
                    n_segments = 0
                    for residue in lipid_atoms.residues:
                        if residue.resindex not in resindices:
                            continue
                        order_value, segment_count = residue_order_parameter(residue)
                        if np.isfinite(order_value):
                            order_values.append(order_value)
                            n_segments += segment_count
                    order_rows.append(
                        {
                            "system": args.system_label,
                            "monomer": monomer,
                            "frame": int(ts.frame),
                            "time_ps": float(ts.time),
                            "region": region_name,
                            "n_lipids": int(len(resindices)),
                            "n_tail_segments": int(n_segments),
                            "mean_tail_order_proxy": (
                                float(np.mean(order_values)) if order_values else float("nan")
                            ),
                        }
                    )

    frame_dt_ps = estimate_frame_dt_ps(analyzed_times_ps)
    residence_rows = []
    for (monomer, target), contact_sets in contact_sets_by_target.items():
        residence_rows.extend(
            lifetimes_from_contact_sets(contact_sets, frame_dt_ps, args.system_label, monomer, target)
        )

    write_csv(output_prefix.with_suffix(".rotamers_per_frame.csv"), rotamer_rows)
    write_csv(output_prefix.with_suffix(".contacts_per_frame.csv"), contact_rows)
    write_csv(output_prefix.with_suffix(".contact_summary.csv"), summarize_contact_rows(contact_rows))
    write_csv(output_prefix.with_suffix(".residence_times.csv"), residence_rows)
    write_csv(output_prefix.with_suffix(".hinge_penetration_per_frame.csv"), penetration_rows)
    write_csv(output_prefix.with_suffix(".tail_order_per_frame.csv"), order_rows)
    write_csv(output_prefix.with_suffix(".rotamer_summary.csv"), summarize_rotamers(rotamer_rows))
    write_csv(output_prefix.with_suffix(".tail_order_summary.csv"), summarize_tail_order(order_rows))

    print(f"Wrote outputs with prefix: {output_prefix}")


def estimate_frame_dt_ps(times_ps: list[float]) -> float:
    if len(times_ps) < 2:
        return float("nan")
    diffs = np.diff(times_ps)
    return float(np.median(diffs))


def summarize_rotamers(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    grouped: dict[tuple[str, str, str, int, str], list[dict[str, object]]] = {}
    for row in rows:
        key = (
            str(row["system"]),
            str(row["monomer"]),
            str(row["resname"]),
            int(row["resid"]),
            "residue_307",
        )
        grouped.setdefault(key, []).append(row)

    summaries = []
    for (system, monomer, resname, resid, target), group_rows in grouped.items():
        times = [float(row["time_ps"]) for row in group_rows]
        chi1_states = [str(row["chi1_rotamer"]) for row in group_rows]
        chi2_states = [str(row["chi2_rotamer"]) for row in group_rows]
        chi1_counts = Counter(chi1_states)
        chi2_counts = Counter(chi2_states)
        summaries.append(
            {
                "system": system,
                "monomer": monomer,
                "target": target,
                "resid": resid,
                "resname": resname,
                "n_frames": len(group_rows),
                "chi1_entropy": state_entropy(chi1_states),
                "chi2_entropy": state_entropy(chi2_states),
                "chi1_transition_rate_per_us": transition_rate_per_us(chi1_states, times),
                "chi2_transition_rate_per_us": transition_rate_per_us(chi2_states, times),
                "chi1_gauche_minus_fraction": chi1_counts.get("gauche_minus", 0) / len(group_rows),
                "chi1_trans_fraction": chi1_counts.get("trans", 0) / len(group_rows),
                "chi1_gauche_plus_fraction": chi1_counts.get("gauche_plus", 0) / len(group_rows),
                "chi2_gauche_minus_fraction": chi2_counts.get("gauche_minus", 0) / len(group_rows),
                "chi2_trans_fraction": chi2_counts.get("trans", 0) / len(group_rows),
                "chi2_gauche_plus_fraction": chi2_counts.get("gauche_plus", 0) / len(group_rows),
            }
        )
    return summaries


def summarize_tail_order(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    grouped: dict[tuple[str, str, str], list[float]] = {}
    for row in rows:
        value = float(row["mean_tail_order_proxy"])
        if np.isfinite(value):
            grouped.setdefault((str(row["system"]), str(row["monomer"]), str(row["region"])), []).append(value)

    summaries = []
    for (system, monomer, region), values in grouped.items():
        arr = np.array(values, dtype=float)
        summaries.append(
            {
                "system": system,
                "monomer": monomer,
                "region": region,
                "n_frames": len(arr),
                "mean_tail_order_proxy": float(np.mean(arr)),
                "median_tail_order_proxy": float(np.median(arr)),
                "std_tail_order_proxy": float(np.std(arr)),
            }
        )
    return summaries


def main() -> None:
    args = parse_args()
    run_analysis(args)


if __name__ == "__main__":
    main()
