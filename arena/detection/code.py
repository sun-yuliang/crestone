"""Function-local x86 signatures. No addresses, register numbers or filenames in the index."""

from array import array
from collections import defaultdict
from hashlib import sha256
from itertools import combinations, pairwise
from struct import pack

from iced_x86 import Decoder, OpKind
from iced_x86 import FlowControl as Flow
from iced_x86 import Mnemonic as Mn

from . import source
from .native import elf_sections, pe_sections, runtime_range
from .sketch import LIMIT, chunk_hashes, fingerprint, hash64, overlap, retain, sample

IGNORE = {Mn.NOP, Mn.INT3, Mn.ENDBR32, Mn.ENDBR64, Mn.PUSH, Mn.POP, Mn.LEAVE, Mn.PAUSE}
BRANCH = {Flow.CONDITIONAL_BRANCH, Flow.UNCONDITIONAL_BRANCH}
STOP = {*BRANCH, Flow.INDIRECT_BRANCH, Flow.RETURN}
MIN_SEQUENCE = 64
MAX_TEXT = 48 << 20


def boundaries(section):
    if len(section.starts) >= 4:
        return section.starts
    # A stripped object may lack both symbols and unwind metadata.
    starts = {section.address}
    for ins in Decoder(section.bits, section.body, ip=section.address):
        if ins.flow_control == Flow.CALL and section.address <= ins.near_branch_target < section.address + len(
            section.body
        ):
            starts.add(ins.near_branch_target)
        elif ins.flow_control == Flow.RETURN:
            starts.add(ins.next_ip)
        if len(starts) > 500_000:
            raise ValueError("Too many functions")
    return sorted(starts)


def graph(tokens, positions, branches, output):
    """Split at both jumps and their targets, then hash each directed neighbourhood."""
    edges, leaders = {}, {0, len(tokens)}
    for end, flow, target in branches:
        leaders.add(end)
        dest = positions.get(target) if flow in BRANCH else None
        if dest is not None:
            leaders.add(dest)
        edges[end] = flow, dest
    starts = sorted(leaders)
    blocks = list(pairwise(starts))
    labels = {a: hash64(tokens[a:b]) for a, b in blocks}
    for start, end in blocks:
        if end - start < 3:
            continue
        flow, target = edges.get(end, (Flow.NEXT, None))
        fall = labels.get(end, 0) if flow in (Flow.CONDITIONAL_BRANCH, Flow.NEXT) else 0
        output.add(hash64(pack("<BQQQ", flow, labels[start], fall, labels.get(target, 0))))


def function(body, addr, bits, features, references=None, *, probe=False):
    tokens, positions = array("H"), {}
    calls, branches, constants = [], [], []
    literals, wide = set(), set()
    for ins in Decoder(bits, body, ip=addr):
        positions[ins.ip] = len(tokens)
        op = ins.mnemonic
        if op in IGNORE or ins.is_invalid:
            continue
        if references and ins.is_ip_rel_memory_operand:
            literal = references.get(ins.ip_rel_memory_address)
            if literal is not None and literal < 0:
                return None
            if literal is not None:
                literals.add(literal)
        flow = ins.flow_control
        # Registers of different widths/allocations collapse to the same operand.
        # Distinguish loads and stores, discard displacements and immediate values.
        tokens.append((op << 2) | ((ins.op0_kind == OpKind.MEMORY) << 1) | (ins.op1_kind == OpKind.MEMORY))
        if flow == Flow.CALL:
            calls.append(ins.near_branch_target)
        if flow in STOP:
            branches.append((len(tokens), flow, ins.near_branch_target if flow in BRANCH else 0))
        if OpKind.IMMEDIATE8 <= ins.op1_kind <= OpKind.IMMEDIATE32TO64:
            imm = ins.immediate(1)
            if 1 << 20 <= imm < (1 << 64) and 10 <= imm.bit_count() <= 48:
                # Avoid padding, sign-extended offsets and inline protocol names.
                word = pack("<Q", imm)
                if not word.rstrip(b"\0").isalpha() and imm >> 32 not in (0, 0xFFFFFFFF):
                    wide.add(hash64(word))
            if 9 <= imm < 1 << 20 and imm & (imm - 1) and imm & (imm + 1):
                constants.append((len(tokens), imm))

    # Skip thunks, short CRT sequences and simple compiler-generated stubs.
    if len(tokens) < 20 or len(set(tokens)) < 7:
        return None
    # Literal co-references are features of actual instructions in a function.
    # Unused data and strings merely appended to a binary carry no such evidence.
    if wide:
        features["wide"].update(wide)
    if literals:
        features["literal"].update(literals)
        if probe:
            features["local_ref"].update(literals)
        for left, right in combinations(sorted(literals)[:24], 2):
            features["co_ref"].add(hash64(pack("<QQ", left, right)))
    seq = features["sequence"]
    raw = memoryview(tokens).cast("B")
    for pos in range(0, len(raw) - 17, 2):
        value = hash64(raw[pos : pos + 18])
        if value & 3 == 0:
            seq.add(value)
            if probe:
                features["probe"].add(value)
    if len(seq) > 2 * LIMIT:
        retain(seq)
    for pos, value in constants:
        features["constant"].add(hash64(pack("<I", value) + raw[max(0, pos - 2) * 2 : pos * 2 + 2]))

    if branches:
        graph(tokens, positions, branches, features["graph"])
    # Addresses only join callers with local callees during extraction.
    label = hash64(raw[:20].tobytes() + raw[-12:].tobytes())
    features["function"].add(hash64(raw))
    return label, calls


class Code:
    def __init__(self):
        self.parts, self.modules, self.tiny_parts = [], set(), []
        self.features = defaultdict(set)
        self.size = self.count = 0
        self.library = self.guarded = self.trimmed = self.tiny = False

    def include(self, unit):
        """A complete, substantial code module remains searchable inside a larger package."""
        self.charge(unit.size)
        if unit.tiny:
            # A negligible wrapper should not suppress a substantial sibling.
            self.tiny_parts.extend(unit.parts)
            return
        self.count += unit.count
        self.guarded |= unit.guarded
        self.trimmed |= unit.trimmed
        self.parts.extend(unit.parts)
        if unit.count >= 16 and len(unit.features["sequence"]) >= 256:
            self.modules.add(fingerprint(unit.parts))
        if len(self.modules) > 128:
            raise ValueError("Too many modules")
        for key, values in unit.features.items():
            self.features[key].update(values)
            retain(self.features[key])

    def script(self, data, suffix=""):
        self.charge(len(data))
        tokens = set()
        source.signatures(data, suffix, tokens)
        if len(tokens) < 16:
            return
        self.parts.append(sha256(data).digest())
        chunk_hashes(data, 8, self.features["chunk"])
        self.features["sequence"].update(tokens)
        retain(self.features["sequence"])

    def charge(self, size):
        self.size += size
        if self.size > MAX_TEXT:
            raise OverflowError("Code budget exceeded")

    def native(self, data):
        sections = elf_sections if data.startswith(b"\x7fELF") else pe_sections
        for part in sections(data):
            self.library |= part.library
            self.guarded |= part.probe is not None
            self.charge(len(part.body))
            if len(part.body) < 128:
                continue
            self.parts.append(sha256(part.body).digest())
            if part.managed:
                chunk_hashes(part.body, 7, self.features["chunk"])
                continue
            region = runtime_range(part)
            if region:
                self.trimmed = True
                start, end = region
                self.tiny |= end - start < 8192
                part.body = part.body[start - part.address : end - part.address]
                part.starts = [x for x in part.starts if start <= x < end]
                part.address = start
            starts = boundaries(part)
            functions = {}
            for first, end in pairwise([*starts, part.address + len(part.body)]):
                if first in part.ignored or end - first < 32:
                    continue
                body = part.body[first - part.address : end - part.address]
                if len(body) > 2 << 20:
                    raise ValueError("Function budget exceeded")
                probe = part.probe and part.probe[0] <= first < part.probe[1]
                result = function(body, first, part.bits, self.features, part.references, probe=probe)
                if result:
                    functions[first] = result
                    chunk_hashes(body, 8, self.features["chunk"])
                    self.count += 1
                    if self.count % 512 == 0:
                        for values in self.features.values():
                            retain(values)
            for caller, targets in functions.values():
                for target in targets:
                    if target in functions:
                        self.features["call"].add(hash64(pack("<QQ", caller, functions[target][0])))
            retain(self.features["call"])

    def finish(self):
        if self.tiny_parts and not self.parts:
            return {"digest": fingerprint(self.tiny_parts), "tiny": True}
        if len(self.features["sequence"]) < MIN_SEQUENCE and len(self.features["chunk"]) < 64:
            return {}
        return dict(
            digest=fingerprint(self.parts),
            modules=sorted(self.modules),
            functions=self.count,
            guarded=self.guarded,
            trimmed=self.trimmed,
            tiny=self.tiny,
            **{key: sample(value) for key, value in self.features.items()},
        )


def application_support(a, b):
    """Test each runtime-heavy image against the other program, in both directions."""
    checks = []
    for own, other in ((a, b), (b, a)):
        if not own.get("guarded"):
            continue
        local = overlap(own.get("probe", []), other.get("sequence", []))
        refs = overlap(own.get("local_ref", []), other.get("literal", []))
        # Tiny intersections from a highly unequal sampling range are inconclusive.
        support = local["contain"] * min(1.0, local["samples"] / 24)
        checks.append((support, refs["hits"], local["hits"], local["samples"]))
    return sorted(checks)


def compare_code(a, b):
    if not a or not b:
        return None, {}
    if a["digest"] == b["digest"]:
        return 1.0, {"exact": True}
    if a.get("tiny") or b.get("tiny"):
        return None, {"runtime_only": True}
    # A common ancillary module alone is not an identical engine.
    if a["digest"] in b.get("modules", ()) or b["digest"] in a.get("modules", ()):
        return 1.0, {"module": True}
    stats = {
        key: overlap(a.get(key, []), b.get(key, []))
        for key in ("chunk", "sequence", "graph", "constant", "call", "function", "literal", "co_ref", "wide")
    }
    seq = stats["sequence"]
    if seq["samples"] < 24:
        raw = stats["chunk"]
        if raw["samples"] < 64:
            return None, {}
        return min(0.999, raw["dice"]), {"stats": stats, "byte_only": True}
    # Use a fixed contribution per signal, independent of binary size. Rebuilds
    # change relocations, instruction choices and inlining more than local order.
    weights = {"sequence": 5, "graph": 2, "function": 1, "call": 1, "constant": 1}
    usable = {key: weight for key, weight in weights.items() if stats[key]["samples"] >= 24}

    def aggregate(field):
        return sum(stats[k][field] * w for k, w in usable.items()) / sum(usable.values())

    overall, core = aggregate("dice"), aggregate("contain")
    structural = 0.25 * overall + 0.75 * core
    raw = stats["chunk"]
    literal = 0.85 * raw["contain"] + 0.15 * raw["dice"] if raw["hits"] >= 16 else 0.0
    # Recompilation disrupts long shingles even when most of a module survives.
    # Require two independent structural signals before applying the calibration.
    rebuild = 0.0
    if stats["graph"]["hits"] >= 24 and seq["hits"] >= 48:
        local = 0.65 * seq["contain"] + 0.25 * stats["graph"]["contain"] + 0.10 * stats["function"]["contain"]
        rebuild = local ** (2 / 3)
    # Across ABIs, require a substantial number of distinct references,
    # matched pairs in the same functions and independent instruction support.
    refs, pairs = stats["literal"], stats["co_ref"]
    contextual = 0.0
    checks = application_support(a, b)
    supported = all(value >= 0.2 or count >= 3 for value, count, _, _ in checks)
    if supported and refs["hits"] >= 96 and pairs["hits"] >= 64 and seq["hits"] >= 12:
        contextual = (0.45 * refs["contain"] + 0.55 * pairs["contain"]) * 0.9
    elif (
        supported
        and refs["hits"] >= 8
        and pairs["hits"] >= 12
        and seq["hits"] >= 16
        and stats["graph"]["hits"] >= 8
        and stats["wide"]["hits"] >= 4
    ):
        # Small cross-compiler builds need corroborating numeric constants and
        # high agreement on BOTH sides; avoid a containment boost for tiny sets.
        contextual = 0.78 * min(refs["dice"], pairs["dice"])
    structural_score = max(structural, literal, rebuild)
    guard = {}
    if checks:
        support, references, hits, samples = checks[0]
        ceiling = min(1.0, 2 * support)
        guard = {"hits": hits, "samples": samples, "references": references, "limited": structural_score > ceiling}
        structural_score = min(ceiling, structural_score)
    score = min(0.999, max(structural_score, contextual))
    return score, {
        "stats": stats,
        "guard": guard,
        "trimmed": bool(a.get("trimmed") or b.get("trimmed")),
        "libraries": a.get("omitted_libraries", 0) + b.get("omitted_libraries", 0),
        "overall": overall,
        "core": core,
        "rebuild": rebuild,
        "literal": literal,
        "contextual": contextual,
    }
