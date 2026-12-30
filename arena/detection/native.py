"""Read machine code, unwind ranges and local symbols without a dynamic loader."""

import io
import re
import struct
from dataclasses import dataclass

import pefile
from elftools.elf.elffile import ELFFile
from iced_x86 import Decoder, Mnemonic, OpKind, Register

# Use exact library families, not a blanket exclusion of all shared objects.
RUNTIME = re.compile(
    r"^(?:lib(?:c|m|dl|pthread|gcc_s|gomp|stdc\+\+|atomic|omp|lz4|z|zstd|zip|crypto|ssl|openblas|cuda|cudnn|"
    r"sqlite3|curl|png\d*|jpeg|gfortran|quadmath|tbb\d*|winpthread|gcc_s_seh|torch(?:_cpu)?|onnxruntime(?:_providers_\w+)?)|onnxruntime|msvcp\d+.*|vcruntime\d+.*|ucrtbase|zlib\w*|"
    r"ld-linux-x86-64|zip|msvcr\d+|zlibwapi)(?:[-.]\d+)*\.(?:dll|so(?:\.\d+)*)$",
    re.IGNORECASE,
)
LIB_SYMBOL = re.compile(
    r"^(?:_Z(?:N[KLR]*(?:St|9__gnu_cxx|10__cxxabiv1)|St|TV|TI|TS|Th|T[vch]|n[aw]|d[al])|__|_GLOBAL__|_Unwind_|"
    r"frame_dummy|register_tm_clones|deregister_tm_clones|_init$|_start$|_fini$|"
    r"LZ4|XXH|ZSTD|inflate|deflate|pthread_|memcpy|memmove|memset|malloc|free$|std::)"
)


# Reject common runtime, demangler, compiler and parser messages. Runtime
# messages also identify library functions in statically linked stripped builds.
RUNTIME_LITERAL = re.compile(
    rb"std::|basic_(?:string|filebuf|ios)|(?:[\\/](?:include|usr|lib)[\\/])|M_[a-z]|operator\(|St[0-9]|"
    rb"GLIBCXX|glibc|Mingw-w64|pseudo relocation|Virtual(?:Protect|Query)|GetTickCount|SetThreadDescription|"
    rb"spin_keys|rwlock_t|vtable for|typeinfo |thunk to|anonymous namespace|__cxa|terminate called|"
    rb"TLS (?:init|wrapper)|global (?:constructors|destructors)|random_device|kernel(?:base|32)\.dll|"
    rb"transaction clone|_matherr|throw_bad_|LengthError|allocator<|vector::|iostream error|"
    rb"(?:[Uu]nterminated|[Uu]nexpected|[Mm]alformed|[Uu]nclosed) (?:array|number|time|end|table|string|character)|"
    rb"table array|homogeneous|unicode escape|[Bb]are key|ZSTD_|LZ4F_|protobuf|onnxruntime::"
)
# Hot allocator and threading routines may be interleaved with user code by PGO.
SYSTEM_LITERAL = re.compile(
    rb"(?:malloc|calloc|realloc|free|munmap_chunk|tcache_thread_shutdown)\(\):|double free or corruption|"
    rb"fastbin|_int_(?:malloc|free|realloc|memalign)|mallinfo|chunk2mem|chunk_(?:is_mmapped|main_arena)|"
    rb"attached_threads|prev_size|corrupted double-linked|heap->|MALLOC_ALIGN_MASK|malloc_consolidate|"
    rb"pthread_|PTHREAD_|[Ff]utex|FUTEX_|cxa_atexit|_dl_|GLIBC_PRIVATE|GLIBC_TUNABLES|ld\.so|"
    rb"mmap (?:regions|bytes)|<aspace type=|<heap nr=|libgcc|__gxx_|_Unwind_|__cxxabiv1|__gnu_cxx"
)
LITERALS = re.compile(rb"[\x20-\x7e\n\r\t]{12,160}\x00")


TERMINATE = (
    b"terminate called after throwing an instance",
    b"terminate called without an active exception",
    b"terminate called recursively",
)
LOADER = (b"__rtld_static_init", b"unsupported dlinfo request", b"invalid namespace")
MARKERS = {text: -i for i, text in enumerate(TERMINATE + LOADER, 2)}
TERMINATE_KEYS = frozenset(MARKERS[text] for text in TERMINATE)
LOADER_KEYS = frozenset(MARKERS[text] for text in LOADER)
SYSTEM_REFERENCE = -len(MARKERS) - 2


def startup_main(body, address, entry):
    """Recover the first argument of the x86-64 libc startup call (also after strip)."""
    candidate = None
    for ins in Decoder(64, body[entry - address : entry - address + 96], ip=entry):
        if ins.mnemonic == Mnemonic.LEA and ins.op0_register == Register.RDI and ins.is_ip_rel_memory_operand:
            candidate = ins.ip_rel_memory_address
        elif ins.mnemonic == Mnemonic.MOV and ins.op0_register in (Register.RDI, Register.EDI):
            candidate = (
                ins.immediate(1)
                if ins.op1_kind in (OpKind.IMMEDIATE32, OpKind.IMMEDIATE32TO64, OpKind.IMMEDIATE64)
                else None
            )
        elif ins.mnemonic in (Mnemonic.CALL, Mnemonic.JMP):
            if candidate is not None and address <= candidate < address + len(body):
                return candidate
            # musl can transfer to a second startup stub immediately after this one.
            if not ins.next_ip <= ins.near_branch_target < entry + 96:
                break
        elif ins.mnemonic in (Mnemonic.RET, Mnemonic.HLT):
            break
    return None


def runtime_bounds(section):
    """Locate both sides of an archive using clustered *instruction* references."""
    keys = set(section.references.values())
    if section.bits != 64 or not (keys >= TERMINATE_KEYS or keys >= LOADER_KEYS):
        return None, None
    first = last = None
    sites = {}
    for ins in Decoder(64, section.body, ip=section.address):
        if ins.ip < section.entry or not ins.is_ip_rel_memory_operand:
            continue
        key = section.references.get(ins.ip_rel_memory_address, 0)
        if key >= -1:
            continue
        sites[key] = ins.ip
        if first is None and all(ins.ip - sites.get(i, -1024) < 1024 for i in TERMINATE_KEYS):
            first = min(sites[i] for i in TERMINATE_KEYS)
        if all(ins.ip - sites.get(i, -8192) < 8192 for i in LOADER_KEYS):
            last = ins.next_ip
            break
    return first, last


def application_ranges(section):
    """Keep main, including programs split around the runtime by profile-guided linking."""
    start = section.address
    end = start + len(section.body)
    entry, main = section.entry, section.main
    if entry is None:
        return [(start, end)]
    if main is None:
        return []
    first, last = runtime_bounds(section)
    if first and main < first:
        # A conventional GNU link puts the application before libstdc++.
        # LLD may instead put hot code before _start and cold code after libc.
        ranges = [(start, entry), (last, end)] if last and main < entry else [(min(main, entry), first)]
    elif last and last <= main:
        ranges = [(last, end)]
    elif first:
        # The only known boundary is on the wrong side of main.
        return []
    else:
        ranges = [(start, end)]
    return [(a, b) for a, b in ranges if a < b]


def data_references(segments):
    from .sketch import hash64

    result = {}
    for start, data in segments:
        for match in LITERALS.finditer(data):
            value = match[0]
            if value[:-1] in MARKERS:
                key = MARKERS[value[:-1]]
            elif value.startswith(TERMINATE):
                key = next(MARKERS[t] for t in TERMINATE if value.startswith(t))
            elif SYSTEM_LITERAL.search(value):
                key = SYSTEM_REFERENCE
            elif RUNTIME_LITERAL.search(value):
                key = -1
            elif not re.search(rb"[A-Za-z]{4}", value) or re.search(rb"__|\.cpp|\.h:|_Z|[\\/].*[\\/]", value):
                continue
            else:
                key = hash64(value)
            result[start + match.start()] = key
            if len(result) > 100_000:
                return result
    return result


@dataclass
class Section:
    address: int
    body: bytes
    starts: list[int]
    ignored: set[int]
    bits: int
    references: dict[int, int]
    # Probes cover a separate, application-biased range in binaries where
    # statically linked runtimes can dwarf the author's entire program.
    probe: tuple[int, int] | None = None
    library: bool = False
    managed: bool = False
    entry: int | None = None
    main: int | None = None


def unwind_starts(elf):
    # GNU ELF x86-64 usually retains this binary-search table even after strip.
    header = elf.get_section_by_name(".eh_frame_hdr")
    if not header:
        return []
    buf = header.data()
    if len(buf) < 12 or buf[:4] != b"\x01\x1b\x03\x3b":
        return []
    count = struct.unpack_from("<I", buf, 8)[0]
    if count > min(500_000, (len(buf) - 12) // 8):
        return []
    return [header["sh_addr"] + rel for (rel,) in struct.iter_unpack("<i4x", buf[12 : 12 + count * 8])]


def elf_sections(blob):
    elf = ELFFile(io.BytesIO(blob))
    if elf.num_sections() > 8192 or elf["e_machine"] not in ("EM_X86_64", "EM_386"):
        raise ValueError("Unsupported ELF")
    dynamic = elf.get_section_by_name(".dynamic")
    if dynamic and any(RUNTIME.fullmatch(tag.soname) for tag in dynamic.iter_tags("DT_SONAME")):
        return
    entry = elf["e_entry"]
    library = elf["e_type"] == "ET_DYN" and not entry
    static = entry and not elf.get_section_by_name(".interp")
    starts = set(unwind_starts(elf))
    relocatable = elf["e_type"] == "ET_REL"
    symbols = {}
    main = None
    for table in (elf.get_section_by_name(".symtab"), elf.get_section_by_name(".dynsym")):
        if table is None or table.num_symbols() > 500_000:
            continue
        for sym in table.iter_symbols():
            if sym["st_info"]["type"] == "STT_FUNC" and isinstance(sym["st_shndx"], int):
                addr = sym["st_value"]
                symbols.setdefault(sym["st_shndx"], []).append((addr, bool(LIB_SYMBOL.match(sym.name))))
                if sym.name == "main":
                    main = addr
    # Unlinked sections share virtual addresses. Offsets have not been relocated.
    refs = (
        {}
        if relocatable
        else data_references(
            (s["sh_addr"], s.data())
            for s in elf.iter_sections()
            if s.name.startswith((".rodata", ".data"))
            and not s["sh_flags"] & 0x800
            and s["sh_type"] == "SHT_PROGBITS"
            and s["sh_size"] <= 32 << 20
        )
    )
    for index, part in enumerate(elf.iter_sections()):
        if (
            part["sh_type"] != "SHT_PROGBITS"
            or not part["sh_flags"] & 4
            or part.name.startswith((".plt", ".init", ".fini", ".gnu", ".iplt"))
        ):
            continue
        addr, size = part["sh_addr"], part["sh_size"]
        if part["sh_flags"] & 0x800 or size > len(blob):
            raise ValueError("Invalid executable section")
        body = part.data()
        startup = bool(entry and addr <= entry < addr + size)
        root = main if startup and main is not None and addr <= main < addr + size else None
        if startup and elf.elfclass == 64:
            root = startup_main(body, addr, entry) or root
        # Static libstdc++ may also be linked into an otherwise dynamic program.
        guarded = startup and (static or set(refs.values()) >= TERMINATE_KEYS)
        local = symbols.get(index, ())
        yield Section(
            addr,
            body,
            sorted(
                {x for x in starts if addr <= x < addr + size} | {x for x, _ in local if addr <= x < addr + size}
            ),
            {x for x, excluded in local if excluded},
            elf.elfclass,
            refs,
            library=library,
            entry=entry if guarded else None,
            main=root,
        )


def pe_sections(blob):
    pe = pefile.PE(data=blob, fast_load=True)
    if pe.FILE_HEADER.Machine not in (0x14C, 0x8664):
        raise ValueError("Unsupported PE")
    exports = pe.OPTIONAL_HEADER.DATA_DIRECTORY
    if exports and exports[0].VirtualAddress:
        # IMAGE_EXPORT_DIRECTORY.Name is still present in renamed runtime DLLs.
        name_rva = pe.get_dword_at_rva(exports[0].VirtualAddress + 12)
        if name_rva and RUNTIME.fullmatch((pe.get_string_at_rva(name_rva, 128) or b"").decode("ascii", "ignore")):
            return
    entry = pe.OPTIONAL_HEADER.AddressOfEntryPoint
    library = bool(pe.FILE_HEADER.Characteristics & 0x2000)
    if len(exports) > 14 and exports[14].VirtualAddress:
        # CLI bytecode is not x86. Keep only IL bytes before metadata, never
        # decode the managed resources or metadata as native instructions.
        header = exports[14].VirtualAddress
        metadata = pe.get_dword_at_rva(header + 8)
        start = header + exports[14].Size
        if not metadata or not 0 < metadata - start <= len(blob):
            raise ValueError("Invalid CLI header")
        yield Section(start, pe.get_data(start, metadata - start), [], set(), 0, {}, library=library, managed=True)
        return
    bits = 64 if pe.FILE_HEADER.Machine == 0x8664 else 32
    starts = set()
    if bits == 64:
        for part in pe.sections:
            if part.Name.rstrip(b"\0") == b".pdata":
                size = min(part.Misc_VirtualSize, part.SizeOfRawData, 6_000_000)
                buf = part.get_data(length=size)
                starts.update(a for a, b, _ in struct.iter_unpack("<III", buf[: len(buf) // 12 * 12]) if b > a)
    refs = data_references(
        (s.VirtualAddress, s.get_data())
        for s in pe.sections
        if s.Name.rstrip(b"\0") in (b".rdata", b".rodata", b".data") and s.SizeOfRawData <= 32 << 20
    )
    for part in pe.sections:
        if part.Characteristics & 0x20000000:
            addr = part.VirtualAddress
            body = part.get_data(length=min(part.Misc_VirtualSize or part.SizeOfRawData, part.SizeOfRawData))
            probe = None
            if addr <= entry < addr + len(body):
                # MSVC commonly links CRT code near and beyond its entry point.
                # MinGW has its startup stub first, followed by user objects.
                start = addr if entry - addr >= 4096 else entry + 1024
                end = entry if start == addr else addr + len(body)
                probe = (start, min(start + 24576, end))
            yield Section(
                addr,
                body,
                sorted(x for x in starts if addr <= x < addr + len(body)),
                set(),
                bits,
                refs,
                probe,
                library,
            )
