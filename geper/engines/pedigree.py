"""The one PED (pedigree) parser and kinship calculator shared by the family engine and the sample-QC engine.

Columns (whitespace separated, PLINK/linkage convention): family ID, individual ID, paternal ID, maternal ID, sex
(1 = male, 2 = female, 0 = unknown), phenotype (-9 or 0 = missing, 1 = unaffected, 2 = affected). ``0`` as a parent ID means
"not in this pedigree". Lines that are blank or start with ``#`` are ignored.

Everything that is not a well-formed pedigree is refused (``PedigreeRefusal``, machine-readable ``reasons``); nothing is repaired:
  * a line with the wrong number of columns, a sex or phenotype code outside the codes above, a duplicate individual;
  * more than one family ID when ``single_family`` is required (the family engine analyses one family; sample QC accepts several);
  * a parent ID that has no row of its own in the same family;
  * a father whose sex is coded female, a mother whose sex is coded male, one person named as both parents, a person who is
    their own parent, and any ancestry cycle.
A parent whose sex is 0 (unknown) is accepted; analyses that need it (X chromosome) treat it as unknown.

``Pedigree.kinship(a, b)`` is the kinship coefficient the pedigree implies, founders assumed unrelated and non-inbred (standard
recursion: phi(a,a) = (1 + phi(father, mother)) / 2; for a != b, with a not an ancestor of b, phi(a,b) = (phi(father_a, b) +
phi(mother_a, b)) / 2). Individuals in different families are unrelated (phi = 0).

Each engine keeps its own public entry point and error type (``family.ped.PedRefusal``, ``sample_qc.vcf.SampleQcRefusal``) and
translates ``PedigreeRefusal`` into it; the parsing and the validation exist once, here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

SEX_MALE = "male"
SEX_FEMALE = "female"
SEX_UNKNOWN = "unknown"
_SEX_CODES = {"1": SEX_MALE, "2": SEX_FEMALE, "0": SEX_UNKNOWN}
_PHENOTYPE_CODES = {"-9": "missing", "0": "missing", "1": "unaffected", "2": "affected"}


class PedigreeRefusal(ValueError):
    """The PED is not a valid pedigree. ``reasons`` are machine codes."""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("PED refused: " + ", ".join(self.reasons))


@dataclass(frozen=True)
class PedIndividual:
    family_id: str
    individual_id: str
    father_id: Optional[str]
    mother_id: Optional[str]
    sex: str
    phenotype: str


class Pedigree:
    """Validated individuals (unique ids), in file order. Always acyclic."""

    def __init__(self, individuals: Dict[str, PedIndividual], families: Sequence[str]) -> None:
        self.individuals = individuals
        self.families = list(families)
        self._phi: Dict[Tuple[str, str], float] = {}
        self._depth: Dict[str, int] = {}
        for iid in individuals:
            self._depth_of(iid)

    @property
    def family_id(self) -> Optional[str]:
        """The family id when the pedigree has exactly one family, else ``None``."""
        return self.families[0] if len(self.families) == 1 else None

    def __contains__(self, iid: object) -> bool:
        return iid in self.individuals

    def parents_of(self, individual_id: str) -> Tuple[Optional[str], Optional[str]]:
        ind = self.individuals[individual_id]
        return ind.father_id, ind.mother_id

    def to_dict(self) -> Dict[str, object]:
        return {
            "family_id": self.family_id,
            "individuals": [
                {
                    "individual_id": i.individual_id,
                    "father_id": i.father_id,
                    "mother_id": i.mother_id,
                    "sex": i.sex,
                    "phenotype": i.phenotype,
                }
                for i in self.individuals.values()
            ],
        }

    def _depth_of(self, iid: str) -> int:
        if iid in self._depth:
            return self._depth[iid]
        parents = [p for p in self.parents_of(iid) if p is not None]
        d = 0 if not parents else 1 + max(self._depth_of(p) for p in parents)
        self._depth[iid] = d
        return d

    def kinship(self, a: Optional[str], b: Optional[str]) -> float:
        if a is None or b is None:
            return 0.0
        key = (a, b) if a <= b else (b, a)
        cached = self._phi.get(key)
        if cached is not None:
            return cached
        if a == b:
            f, m = self.parents_of(a)
            value = 0.5 * (1.0 + self.kinship(f, m))
        elif self.individuals[a].family_id != self.individuals[b].family_id:
            value = 0.0
        else:
            # Recurse on the individual further from the founders: it cannot be an ancestor of the other.
            x, y = (a, b) if self._depth[a] >= self._depth[b] else (b, a)
            f, m = self.parents_of(x)
            value = 0.5 * (self.kinship(f, y) + self.kinship(m, y)) if (f or m) else 0.0
        self._phi[key] = value
        return value

    def expected_kinship(self, a: str, b: str) -> Optional[float]:
        """Pedigree kinship of two listed individuals; ``None`` when either is not in the PED."""
        if a not in self or b not in self:
            return None
        return self.kinship(a, b)


def parse_ped_lines(lines: Sequence[str], *, single_family: bool = True, exact_columns: bool = True) -> Pedigree:
    """Parse and validate. ``single_family=False`` accepts several families (parents must be in the child's own family);
    ``exact_columns=False`` accepts PED files with extra trailing columns (only the first six are read)."""
    reasons: List[str] = []
    individuals: Dict[str, PedIndividual] = {}
    families: List[str] = []
    for line_no, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        cols = line.split()
        if len(cols) < 6 or (exact_columns and len(cols) != 6):
            reasons.append(f"ped_line_malformed:line{line_no}:{len(cols)}_columns")
            continue
        fid, iid, pat, mat, sex, phen = cols[:6]
        if sex not in _SEX_CODES:
            reasons.append(f"ped_sex_invalid:line{line_no}:{sex}")
            continue
        if phen not in _PHENOTYPE_CODES:
            reasons.append(f"ped_phenotype_invalid:line{line_no}:{phen}")
            continue
        if iid == "0":
            reasons.append(f"ped_individual_id_invalid:line{line_no}")
            continue
        if iid in individuals:
            reasons.append(f"ped_duplicate_individual:{iid}")
            continue
        if fid not in families:
            families.append(fid)
        individuals[iid] = PedIndividual(
            family_id=fid,
            individual_id=iid,
            father_id=None if pat == "0" else pat,
            mother_id=None if mat == "0" else mat,
            sex=_SEX_CODES[sex],
            phenotype=_PHENOTYPE_CODES[phen],
        )
    if reasons:
        raise PedigreeRefusal(reasons)
    if not individuals:
        raise PedigreeRefusal(["ped_empty"])
    if single_family and len(families) > 1:
        raise PedigreeRefusal(["ped_multiple_families:" + ",".join(families)])

    for ind in individuals.values():
        if ind.father_id is not None and ind.father_id == ind.mother_id:
            reasons.append(f"ped_same_individual_both_parents:{ind.individual_id}")
        for role, pid, wrong_sex in (("father", ind.father_id, SEX_FEMALE), ("mother", ind.mother_id, SEX_MALE)):
            if pid is None:
                continue
            if pid == ind.individual_id:
                reasons.append(f"ped_individual_is_own_parent:{pid}")
                continue
            parent = individuals.get(pid)
            if parent is None or parent.family_id != ind.family_id:
                reasons.append(f"ped_parent_not_listed:{role}:{pid}")
            elif parent.sex == wrong_sex:
                reasons.append(f"ped_{role}_sex_contradiction:{pid}:{parent.sex}")
    if reasons:
        raise PedigreeRefusal(sorted(set(reasons)))
    cycle = _find_cycle(individuals)
    if cycle:
        raise PedigreeRefusal([f"ped_ancestry_cycle:{'>'.join(cycle)}"])
    return Pedigree(individuals, families)


def _find_cycle(individuals: Dict[str, PedIndividual]) -> Optional[List[str]]:
    """An ancestry cycle (child -> parent -> ... -> child) as a path, or None. Iterative DFS with colouring."""
    state: Dict[str, int] = {}  # 1 = on stack, 2 = done
    for root in individuals:
        if state.get(root):
            continue
        stack: List[Tuple[str, int]] = [(root, 0)]
        path: List[str] = []
        while stack:
            node, idx = stack.pop()
            if idx == 0:
                state[node] = 1
                path.append(node)
            ind = individuals[node]
            parents = [p for p in (ind.father_id, ind.mother_id) if p is not None and p in individuals]
            if idx < len(parents):
                stack.append((node, idx + 1))
                nxt = parents[idx]
                if state.get(nxt) == 1:
                    return path[path.index(nxt) :] + [nxt]
                if not state.get(nxt):
                    stack.append((nxt, 0))
            else:
                state[node] = 2
                path.pop()
    return None
