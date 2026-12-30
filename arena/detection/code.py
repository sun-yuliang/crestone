"""Function-local x86 signatures. No addresses, register numbers or filenames in the index."""

from array import array
from bisect import bisect_left
from collections import defaultdict
from hashlib import sha256
from itertools import combinations, pairwise
from struct import pack

from iced_x86 import Decoder, OpKind
from iced_x86 import FlowControl as Flow
from iced_x86 import Mnemonic as Mn

from . import source
from .native import application_ranges, elf_sections, pe_sections
from .sketch import LIMIT, chunk_hashes, fingerprint, hash64, overlap, retain, sample

IGNORE = {Mn.NOP, Mn.INT3, Mn.ENDBR32, Mn.ENDBR64, Mn.PUSH, Mn.POP, Mn.LEAVE, Mn.PAUSE}
BRANCH = {Flow.CONDITIONAL_BRANCH, Flow.UNCONDITIONAL_BRANCH}
STOP = {*BRANCH, Flow.INDIRECT_BRANCH, Flow.RETURN}
MIN_SEQUENCE = 64
MAX_TEXT = 48 << 20


def application_root(part, starts):
    """Follow a short launcher to its unique local target, never an indirect call."""
    addr = part.main
    for _ in range(4):
        index = bisect_left(starts, addr)
        if index >= len(starts) - 1 or starts[index] != addr or starts[index + 1] - addr > 64:
            break
        body = part.body[addr - part.address : starts[index + 1] - part.address]
        targets = {
            ins.near_branch_target
            for ins in Decoder(part.bits, body, ip=addr)
            if ins.flow_control in (Flow.CALL, Flow.UNCONDITIONAL_BRANCH)
        }
        if len(targets) != 1:
            break
        target = targets.pop()
        if target == addr or target not in starts or target in part.ignored:
            break
        addr = target
    return addr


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


def function(body, addr, bits, features, references=None, *, probe=False, root=False):
    tokens, positions = array("H"), {}
    calls, branches, constants = [], [], []
    literals, wide = set(), set()
    runtime = False
    for ins in Decoder(bits, body, ip=addr):
        positions[ins.ip] = len(tokens)
        op = ins.mnemonic
        if op in IGNORE or ins.is_invalid:
            continue
        if references:
            # Non-PIE builds often load a constant address directly, without RIP-relative LEA.
            literal = None
            if ins.is_ip_rel_memory_operand:
                literal = references.get(ins.ip_rel_memory_address)
            elif ins.op1_kind in (OpKind.IMMEDIATE32, OpKind.IMMEDIATE32TO64, OpKind.IMMEDIATE64):
                literal = references.get(ins.immediate(1))
            if literal is not None and literal < -1:
                return None
            if literal == -1:
                runtime = True
            elif literal is not None:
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
    if len(tokens) < 20 or len(set(tokens)) < 7 or (runtime and len(literals) < 2):
        return None
    # Literal co-references are features of actual instructions in a function.
    # Unused data and strings merely appended to a binary carry no such evidence.
    if wide:
        features["wide"].update(wide)
    if literals:
        features["literal"].update(literals)
        if root:
            features["root_ref"].update(literals)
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
            if root:
                features["root"].add(value)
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
        self.library = self.guarded = self.trimmed = self.tiny = False
        self.rooted = False

    def include(self, unit):
        """A complete, substantial code module remains searchable inside a larger package."""
        self.charge(unit.size)
        if unit.tiny:
            # A negligible wrapper should not suppress a substantial sibling.
            return
        self.count += unit.count
        self.guarded |= unit.guarded
        self.rooted |= unit.rooted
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
            self.guarded |= part.probe is not None or part.entry is not None
            self.charge(len(part.body))
            if len(part.body) < 128:
                continue
            self.parts.append(sha256(part.body).digest())
            if part.managed:
                chunk_hashes(part.body, 7, self.features["chunk"])
                continue
            regions = application_ranges(part)
            if part.entry is not None:
                usable = sum(end - start for start, end in regions)
                self.trimmed |= usable < len(part.body)
                if usable < 8192 or not any(a <= part.main < b for a, b in regions):
                    self.tiny = True
                    continue
            starts = boundaries(part)
            if part.main is not None and part.main not in starts:
                starts = sorted([*starts, part.main])
            root = application_root(part, starts) if part.main is not None else None
            if root is not None:
                self.rooted = True
                if part.entry is not None:
                    span = next(((a, b) for a, b in regions if a <= root < b), None)
                    if not span:
                        self.tiny = True
                        continue
                    low, high = span
                    anchor = max(low, min(root - 8192, high - 24576))
                    part.probe = (anchor, min(high, anchor + 24576))
            functions = {}
            eligible = 0
            for first, end in pairwise([*starts, part.address + len(part.body)]):
                if first in part.ignored or end - first < 32:
                    continue
                if part.entry is not None and not any(a <= first and end <= b for a, b in regions):
                    continue
                body = part.body[first - part.address : end - part.address]
                if len(body) > 2 << 20:
                    raise ValueError("Function budget exceeded")
                probe = part.probe and part.probe[0] <= first < part.probe[1]
                result = function(
                    body, first, part.bits, self.features, part.references, probe=probe, root=first == root
                )
                if result:
                    eligible += end - first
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
            if part.entry is not None and (eligible < 4096 or len(self.features["probe"]) < 64):
                self.tiny = True

    def finish(self):
        if self.tiny:
            return {}
        if len(self.features["sequence"]) < MIN_SEQUENCE and len(self.features["chunk"]) < 64:
            return {}
        return dict(
            digest=fingerprint(self.parts),
            modules=sorted(self.modules),
            functions=self.count,
            guarded=self.guarded,
            rooted=self.rooted,
            trimmed=self.trimmed,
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


def root_support(a, b):
    """Check the actual application function independently of adjacent library code."""
    if not (a.get("rooted") and b.get("rooted")):
        return {}
    root = overlap(a.get("root", []), b.get("root", []))
    direct = sum(overlap(x.get("root_ref", []), y.get("literal", []))["hits"] for x, y in ((a, b), (b, a)))
    # A thin launcher may call into an application with the same strings even
    # when its own handful of instructions changes completely across ABIs.
    nearby = max(
        (
            overlap(x.get("local_ref", []), y.get("literal", []))["hits"]
            for x, y in ((a, b), (b, a))
            if x.get("trimmed")
        ),
        default=0,
    )
    confirmed = (root["hits"] >= 12 and root["contain"] >= 0.15) or direct >= 3 or nearby >= 8
    return {"hits": root["hits"], "samples": root["samples"], "confirmed": confirmed}


def context_score(stats, checks, root):
    """Independent, referenced application constants can survive radical reordering."""
    refs, pairs, wide = (stats[k] for k in ("literal", "co_ref", "wide"))
    seq, graph = stats["sequence"], stats["graph"]
    supported = all(value >= 0.2 or count >= 3 for value, count, _, _ in checks)
    anchored = root.get("confirmed") and any(count >= 3 for _, count, _, _ in checks)
    if not (supported or anchored):
        return 0.0
    score = 0.0
    if refs["hits"] >= 96 and pairs["hits"] >= 64 and seq["hits"] >= 12:
        score = (0.45 * refs["contain"] + 0.55 * pairs["contain"]) * 0.9
        if anchored and wide["hits"] >= 16 and graph["hits"] >= 16 and stats["constant"]["hits"] >= 64:
            score = min(0.9, score + 0.1 * wide["contain"])
    elif refs["hits"] >= 8 and pairs["hits"] >= 12:
        if seq["hits"] >= 16 and graph["hits"] >= 8 and wide["hits"] >= 4:
            score = 0.78 * min(refs["dice"], pairs["dice"])
        # Neither strings alone nor a common instruction idiom can trigger this lane.
        if (
            anchored
            and wide["hits"] >= 6
            and wide["contain"] >= 0.5
            and stats["constant"]["hits"] >= 12
            and seq["hits"] >= 3
            and graph["hits"] >= 3
        ):
            score = max(score, 0.8 * (0.4 * refs["contain"] + 0.3 * pairs["contain"] + 0.3 * wide["contain"]))
    return score


def compare_code(a, b):
    if not a or not b:
        return None, {}
    if a.get("tiny") or b.get("tiny"):
        return None, {"runtime_only": True}
    if a["digest"] == b["digest"]:
        return 1.0, {"exact": True}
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
        if raw["samples"] < 64 or any(x.get("guarded") or x.get("rooted") for x in (a, b)):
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
    literal = 0.85 * raw["contain"] + 0.15 * raw["dice"] if raw["hits"] >= 32 and seq["hits"] >= 24 else 0.0
    # Recompilation disrupts long shingles even when most of a module survives.
    # Require two independent structural signals before applying the calibration.
    rebuild = 0.0
    if stats["graph"]["hits"] >= 24 and seq["hits"] >= 48:
        local = 0.65 * seq["contain"] + 0.25 * stats["graph"]["contain"] + 0.10 * stats["function"]["contain"]
        rebuild = local ** (2 / 3)
    checks = application_support(a, b)
    root = root_support(a, b)
    contextual = context_score(stats, checks, root)
    structural_score = max(structural, literal, rebuild)
    guard = {}
    if checks:
        support, references, hits, samples = checks[0]
        ceiling = min(1.0, 2 * support)
        guard = {"hits": hits, "samples": samples, "references": references, "limited": structural_score > ceiling}
        structural_score = min(ceiling, structural_score)
    if root and not root["confirmed"] and max(structural, literal, rebuild, contextual) > 0.4:
        # Common runtime/library features conflict with the application. Abstain
        # rather than report a low score or an unsubstantiated high match.
        return None, {"unconfirmed": True, "root": root}
    score = min(0.999, max(structural_score, contextual))
    return score, {
        "stats": stats,
        "guard": guard,
        "root": root,
        "context_led": contextual > structural_score,
        "trimmed": bool(a.get("trimmed") or b.get("trimmed")),
        "libraries": a.get("omitted_libraries", 0) + b.get("omitted_libraries", 0),
        "overall": overall,
        "core": core,
        "rebuild": rebuild,
        "literal": literal,
        "contextual": contextual,
    }
