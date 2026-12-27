"""Function-local x86 signatures. No addresses, register numbers or filenames in the index."""

import re
from array import array
from collections import defaultdict
from hashlib import sha256
from itertools import combinations, pairwise
from struct import pack

from iced_x86 import Decoder, OpKind
from iced_x86 import FlowControl as Flow
from iced_x86 import Mnemonic as Mn

from .native import elf_sections, pe_sections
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


def function(body, addr, bits, features, references=None):
    tokens, positions = array("H"), {}
    calls, branches, constants = [], [], []
    literals = set()
    for ins in Decoder(bits, body, ip=addr):
        positions[ins.ip] = len(tokens)
        op = ins.mnemonic
        if op in IGNORE or ins.is_invalid:
            continue
        if references and ins.is_ip_rel_memory_operand:
            literal = references.get(ins.ip_rel_memory_address)
            if literal == -1:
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
            if 9 <= imm < 1 << 20 and imm & (imm - 1) and imm & (imm + 1):
                constants.append((len(tokens), imm))

    # Skip thunks, short CRT sequences and simple compiler-generated stubs.
    if len(tokens) < 20 or len(set(tokens)) < 7:
        return None
    # Literal co-references are features of actual instructions in a function.
    # Unused data and strings merely appended to a binary carry no such evidence.
    if literals:
        features["literal"].update(literals)
        for left, right in combinations(sorted(literals)[:24], 2):
            features["co_ref"].add(hash64(pack("<QQ", left, right)))
    seq = features["sequence"]
    raw = memoryview(tokens).cast("B")
    for pos in range(0, len(raw) - 17, 2):
        value = hash64(raw[pos : pos + 18])
        if value & 3 == 0:
            seq.add(value)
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
        self.parts, self.modules = [], set()
        self.features = defaultdict(set)
        self.size = self.count = 0

    def include(self, unit):
        """A complete, substantial code module remains searchable inside a larger package."""
        self.charge(unit.size)
        self.count += unit.count
        self.parts.extend(unit.parts)
        if unit.count >= 16 and len(unit.features["sequence"]) >= 256:
            self.modules.add(fingerprint(unit.parts))
        if len(self.modules) > 128:
            raise ValueError("Too many modules")
        for key, values in unit.features.items():
            self.features[key].update(values)
            retain(self.features[key])

    def script(self, data):
        # Keep significant lexical sequences, dropping comments and whitespace.
        self.charge(len(data))
        raw = re.sub(rb"(?m)^\s*(?:#|//|--)[^\n]*", b"", data)
        words = re.findall(rb"[\w]+|[^\s\w]", raw)
        if len(words) < 128 or len(set(words)) < 24:
            return
        self.parts.append(sha256(data).digest())
        chunk_hashes(data, 8, self.features["chunk"])
        for i in range(len(words) - 8):
            self.features["sequence"].add(hash64(b" ".join(words[i : i + 9])))
            if len(self.features["sequence"]) > 2 * LIMIT:
                retain(self.features["sequence"])

    def charge(self, size):
        self.size += size
        if self.size > MAX_TEXT:
            raise ValueError("Code budget exceeded")

    def native(self, data):
        sections = elf_sections if data.startswith(b"\x7fELF") else pe_sections
        for part in sections(data):
            self.charge(len(part.body))
            if len(part.body) < 128:
                continue
            self.parts.append(sha256(part.body).digest())
            starts = boundaries(part)
            functions = {}
            for first, end in pairwise([*starts, part.address + len(part.body)]):
                if first in part.ignored or end - first < 32:
                    continue
                body = part.body[first - part.address : end - part.address]
                if len(body) > 2 << 20:
                    raise ValueError("Function budget exceeded")
                result = function(body, first, part.bits, self.features, part.references)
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
        if len(self.features["sequence"]) < MIN_SEQUENCE:
            return {}
        return dict(
            digest=fingerprint(self.parts),
            modules=sorted(self.modules),
            functions=self.count,
            **{key: sample(value) for key, value in self.features.items()},
        )


def compare_code(a, b):
    if not a or not b:
        return None, {}
    if a["digest"] == b["digest"]:
        return 1.0, {"exact": True}
    if set(a.get("modules", ())) & set(b.get("modules", ())):
        return 1.0, {"module": True}
    stats = {
        key: overlap(a.get(key, []), b.get(key, []))
        for key in ("chunk", "sequence", "graph", "constant", "call", "function", "literal", "co_ref")
    }
    seq = stats["sequence"]
    if seq["samples"] < 24:
        return None, {}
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
    if refs["hits"] >= 96 and pairs["hits"] >= 64 and seq["hits"] >= 12:
        contextual = (0.45 * refs["contain"] + 0.55 * pairs["contain"]) * 0.9
    score = min(0.999, max(structural, literal, rebuild, contextual))
    return score, {
        "stats": stats,
        "overall": overall,
        "core": core,
        "rebuild": rebuild,
        "literal": literal,
        "contextual": contextual,
    }
