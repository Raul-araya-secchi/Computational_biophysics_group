#!/usr/bin/env python3
"""Depth of residue 307 in the membrane and orientation of its aromatic ring.

For every analyzed frame and monomer:
- depth_rel_midplane: z of the side-chain (heavy atoms) center of mass minus the
  bilayer midplane (median z of the POPC phosphates), in Angstrom.
- ring_tilt_deg (PHE only): 90 - angle(ring normal, z). With this formula
  90 = ring flat on the bilayer plane (normal parallel to z) and
   0 = ring edge-on (normal in the bilayer plane). It is NaN for other residues.

The membrane normal must be parallel to z.
"""

from __future__ import annotations

import MDAnalysis as mda
import numpy as np
import pandas as pd

RING_ATOMS = ["CG", "CD1", "CD2", "CE1", "CE2", "CZ"]


def ring_normal(residue):
    """Unit normal of the aromatic ring (smallest-variance direction)."""
    coords = []
    for name in RING_ATOMS:
        sel = residue.atoms.select_atoms(f"name {name}")
        if len(sel) == 0:
            return None
        coords.append(sel[0].position)
    coords = np.array(coords, dtype=float)
    _, _, vh = np.linalg.svd(coords - coords.mean(axis=0))
    return vh[2]


def analyze_depth(topology, trajectory, label, resid=307, skip_ns=10.0, step=2, stop=None,
                  segids=("A", "B"), phosphates="resname POPC and name P"):
    """Return one row per frame and monomer. `step` is the frame stride."""
    u = mda.Universe(str(topology), str(trajectory))
    dt_ps = getattr(u.trajectory, "dt", 20.0) or 20.0
    start = int(skip_ns * 1000.0 / dt_ps)
    p_atoms = u.select_atoms(phosphates)

    rows = []
    for ts in u.trajectory[start:stop:step]:
        midplane_z = float(np.median(p_atoms.positions[:, 2]))
        for segid in segids:
            res = u.select_atoms(f"protein and segid {segid} and resid {resid}")
            if len(res.residues) != 1:
                continue
            residue = res.residues[0]
            sidechain = residue.atoms.select_atoms("not backbone and not name H*")
            if len(sidechain) == 0:
                continue
            com_z = float(sidechain.center_of_mass()[2])

            ring_tilt = float("nan")
            if residue.resname.upper() == "PHE":
                normal = ring_normal(residue)
                if normal is not None:
                    cos_angle = min(1.0, abs(normal[2]) / np.linalg.norm(normal))
                    ring_tilt = 90.0 - float(np.degrees(np.arccos(cos_angle)))

            rows.append({
                "system": label, "monomer": f"monomer_{segid}",
                "frame": int(ts.frame), "time_ps": float(ts.time),
                "resname": residue.resname, "resid": int(residue.resid),
                "sidechain_com_z": com_z, "midplane_z": midplane_z,
                "depth_rel_midplane": com_z - midplane_z, "ring_tilt_deg": ring_tilt,
            })
    return pd.DataFrame(rows)
