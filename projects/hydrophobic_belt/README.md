# Prestin MD analysis under membrane tension

Notebooks used to analyze all-atom molecular dynamics simulations of dolphin prestin (SLC26A5) in POPC bilayers under surface tension (0, 5, 10 and 15 mN/m), for wild type (WT) and the F307L and LV (G274L/G275V) mutants.

| Folder | Notebook | What it computes |
|---|---|---|
| `01_protein_area` | `01_protein_area.ipynb` | Protein cross-sectional area along the membrane normal |
| `02_measurements` | `02a_measurements.ipynb` | Distances, helix geometry, membrane thickness, contacts |
| | `02b_TM6_axis_angle.ipynb` | Angle of the TM6 axis in the mutants relative to WT |
| `03_lipid_interaction` | `03_lipid_interaction.ipynb` | Lipid contacts, residence times, tail order, residue-307 depth |

Notebooks 01, 02a and 03 are independent. 02b needs the output of 02a.

## 1. Installation

```bash
conda create -n prestin-md python=3.10
conda activate prestin-md
pip install -r requirements.txt
jupyter lab
```

## 2. Input data

Trajectories are not included. Put them (or symbolic links to them) in a `data/` folder next to this README:

```
data/
  WT/rep1/topology.pdb
  WT/rep1/st_0.xtc
  WT/rep1/st_5.xtc
  ...
  F307L/rep1/...
  LV/rep1/...
```

- `<system>/<replica>/topology.pdb`: PDB matching the trajectories, with the same atoms in the same order.
- `<system>/<replica>/st_<tension>.xtc`: trajectory at that surface tension in mN/m.

Requirements:

- Protein dimer with chain/segment IDs `A` and `B`, residue numbering restarting in the second monomer, mammalian prestin numbering.
- POPC with CHARMM36 atom names (phosphorus `P`).
- Membrane normal along z.
- Protein, lipids and ions are enough; water is not used.
- Each monomer whole and the dimer not split by periodic boundaries (needed by 02).

## 3. How to run a notebook

1. Open it from its own folder; paths are relative to that folder.
2. Edit the block marked `EDIT THIS CELL` in the configuration.
3. Run the cells in order. The configuration cell prints any missing input file.
4. Results are written to `results/` inside the same folder.

Every notebook skips simulations that are already finished, so an interrupted run can be restarted. **If you change a parameter, delete the old results (or change `RUN_LABEL` in 02a) first**, or the old ones will be reused.

For a first test use one system, one tension and a large stride.

## 4. Notebooks

### 01 - Protein area

Area occupied by the protein in slabs along z, following the CHARMM-GUI area-profile algorithm (`scripts/`). Frames are fitted to `reference/7s9c.pdb` (dolphin prestin, membrane-oriented, bilayer center at z = 0). z < 0 is intracellular.

| Parameter | Default | Meaning |
|---|---|---|
| `RESIDUE_RANGE` | `41:501` | Residues included |
| `STRIDE` | 5 | Frame stride |
| `WORKERS` | 6 | CPU threads |

No initial time is discarded: trim the trajectory first if you need it.

Output in `results/`:

- `static/`: profile of a single PDB (`.plo`, `.png`, `.summary.json`, oriented PDB)
- `md/<system>/<replica>/st_<tension>.*`: `.profiles.npz` (all frames, mean and 5-95% band), `.plo` mean profiles, `.bands.png`, `.summary.json`
- `area_<kind>_<replica>.png/.pdf`: area against depth, one panel per system and one curve per tension (also shown in the notebook)
- `area_summary.csv`: mean area on each side of the membrane

The scripts can be used without the notebook; run them with `--help`.

### 02a - Measurements

Frames are aligned on the backbone of residues 75-505 of both monomers to `reference/7lgu.pdb` (human prestin). In that frame, z is the two-fold axis of the dimer and +z points to the cytosol.

| Parameter | Default | Meaning |
|---|---|---|
| `STRIDE` | 2 | Frame stride |
| `SKIP_NS` | 10 | Initial time discarded (ns) |
| `RESIDUES_PER_MONOMER` | 741 | Length of one monomer |
| `RUN_LABEL` | `prestin_popc` | Output sub-folder |

Main definitions:

- Helices: TM6 = 259-282, TM7 = 292-307, TM12 = 437-466 (full list in the notebook).
- `distTM6_TM12`, `distTM6_TM7`: distance between the centers of mass of the CA atoms of both helices.
- `dist277_449`, `dist280_449`: CA-CA distances.
- `TM6_tilt`: angle between z and the first principal component of the TM6 CA atoms.
- `membrane_thickness_global`: mean z of upper minus lower phosphates.
- Contacts: heavy-atom pairs closer than 4.5 A.
- `protein_xsec_*`: fast area estimate. Use notebook 01 for the reported areas.

Suffixes `_A` and `_B` are the monomers. Output in `results/`:

- `wide_csv/<RUN_LABEL>/all_results.csv`: one row per frame, one column per property
- `property_csv/<RUN_LABEL>/<property>.csv`: one file per property
- `wide_csv/<RUN_LABEL>/summary_per_replicate.csv`: means of the key metrics
- `checkpoints/`: used to resume

### 02b - TM6 axis angle

Uses `all_results.csv` from 02a. The mean TM6 axis of a mutant is compared with that of WT at the same tension and replicate, after bringing monomer B onto monomer A by the dimer symmetry. Set `REPLICATE` and run once per replicate.

Output: `results/TM6_axis_angle_vs_WT_<replicate>.csv`. The 95% interval is a bootstrap over correlated frames, so it underestimates the uncertainty.

### 03 - Lipid interactions

| Parameter | Default | Meaning |
|---|---|---|
| `SKIP_NS` | 10 | Initial time discarded (ns) |
| `STEP` / `STEP_DEPTH` | 10 / 2 | Frame stride of the lipid / depth analysis |
| `CONTACT_CUTOFF_A` | 4.5 | Protein-lipid contact |
| `PENETRATION_CUTOFF_A` | 5.0 | Tail penetration into the hinge region |
| `LOCAL_ORDER_CUTOFF_A` | 6.0 | Lipids counted as near the hinge |
| `BULK_EXCLUSION_CUTOFF_A` | 15.0 | Minimum distance of bulk lipids to the protein |

Always check the sanity-check cell: no number may be zero.

Output in `results/<replica>/<system>_<tension>.*.csv`: `rotamers_per_frame`, `rotamer_summary`, `contacts_per_frame`, `contact_summary`, `residence_times`, `hinge_penetration_per_frame`, `tail_order_per_frame`, `tail_order_summary`, `residue307_depth`; and two tables with the change with tension in `results/`.

Notes:

- Residence times are measured on the sampled frames. Their resolution is `STEP` x the trajectory time step, one sampled frame without contact ends the event, and events cut by the start or end of the trajectory are counted as they are.
- The tail order is a proxy, (3cos^2 - 1)/2 of carbon-carbon vectors against z, not the deuterium order parameter.

The analysis is slow. To run simulations in parallel, use the command line from `03_lipid_interaction/`, then run the notebook to collect the results:

```bash
mkdir -p results/rep1
python lipid_interaction.py --topology ../data/WT/rep1/topology.pdb \
    --trajectory ../data/WT/rep1/st_0.xtc --system-label WT_0 \
    --output-prefix results/rep1/WT_0 --start 500 --step 10
```

`--start` is a frame number: with a 20 ps time step, 500 frames are 10 ns.

## 5. Interpreting the results

Frames of one simulation are correlated. To compare systems or tensions, use the mean of each replicate and the spread between replicates, not the spread between frames.
