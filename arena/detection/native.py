"""Read machine code, unwind ranges and local symbols without a dynamic loader."""

import io
import re
import struct
from dataclasses import dataclass

import pefile
from elftools.elf.elffile import ELFFile

# Use exact library families, not a blanket exclusion of all shared objects.
RUNTIME = re.compile(
    r"^(?:lib(?:c|m|dl|pthread|gcc_s|gomp|stdc\+\+|atomic|omp|lz4|z|zstd|zip|crypto|ssl|openblas|cuda|cudnn|"
    r"torch(?:_cpu)?|onnxruntime(?:_providers_\w+)?)|onnxruntime|msvcp\d+.*|vcruntime\d+.*|ucrtbase|zlib\w*|"
    r"ld-linux-x86-64)(?:[-.]\d+)*\.(?:dll|so(?:\.\d+)*)$",
    re.IGNORECASE,
)
LIB_SYMBOL = re.compile(
    r"^(?:_Z(?:N[KLR]*St|St|N9__gnu_cxx|N10__cxxabiv1|TV|TI|TS|Th|T[vch])|__|_GLOBAL__|_Unwind_|"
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
LITERALS = re.compile(rb"[\x20-\x7e\n\r\t]{12,160}\x00")


def data_references(segments):
    from .sketch import hash64

    result = {}
    for start, data in segments:
        for match in LITERALS.finditer(data):
            value = match[0]
            if RUNTIME_LITERAL.search(value):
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
    starts = set(unwind_starts(elf))
    ignored = set()
    for table in (elf.get_section_by_name(".symtab"), elf.get_section_by_name(".dynsym")):
        if table is None or table.num_symbols() > 500_000:
            continue
        for sym in table.iter_symbols():
            if sym["st_info"]["type"] == "STT_FUNC" and isinstance(sym["st_shndx"], int):
                addr = sym["st_value"]
                starts.add(addr)
                if LIB_SYMBOL.match(sym.name):
                    ignored.add(addr)
    refs = data_references(
        (s["sh_addr"], s.data())
        for s in elf.iter_sections()
        if s.name.startswith((".rodata", ".data"))
        and not s["sh_flags"] & 0x800
        and s["sh_type"] == "SHT_PROGBITS"
        and s["sh_size"] <= 32 << 20
    )
    for part in elf.iter_sections():
        if (
            part["sh_type"] != "SHT_PROGBITS"
            or not part["sh_flags"] & 4
            or part.name.startswith((".plt", ".init", ".fini", ".gnu", ".iplt"))
        ):
            continue
        addr, size = part["sh_addr"], part["sh_size"]
        if part["sh_flags"] & 0x800 or size > len(blob):
            raise ValueError("Invalid executable section")
        yield Section(
            addr, part.data(), sorted(x for x in starts if addr <= x < addr + size), ignored, elf.elfclass, refs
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
            yield Section(addr, body, sorted(x for x in starts if addr <= x < addr + len(body)), set(), bits, refs)
