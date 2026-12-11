"""Minimal deterministic Bitcoin block and transaction primitives.

This module deliberately has no Bitcoin Core or third-party dependencies.  It
parses enough of the consensus serialization to import a block, strip witness
data from transactions, build the coinbase Merkle branch, and validate proof of
work.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
import hashlib


DIFFICULTY_ONE_BITS = 0x1D00FFFF
MAX_UINT256 = (1 << 256) - 1


class BitcoinFormatError(ValueError):
    """Raised when serialized Bitcoin data is malformed or unsupported."""


def sha256d(payload: bytes) -> bytes:
    """Return Bitcoin's double-SHA256 digest in internal byte order."""

    return hashlib.sha256(hashlib.sha256(payload).digest()).digest()


def display_hash(internal_hash: bytes) -> str:
    """Convert a 32-byte internal hash into conventional display hex."""

    if len(internal_hash) != 32:
        raise ValueError("a Bitcoin hash must be exactly 32 bytes")
    return internal_hash[::-1].hex()


class ByteReader:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.position = 0

    @property
    def remaining(self) -> int:
        return len(self.payload) - self.position

    def read(self, length: int) -> bytes:
        if length < 0 or length > self.remaining:
            raise BitcoinFormatError(
                f"wanted {length} bytes at offset {self.position}, "
                f"but only {self.remaining} remain"
            )
        start = self.position
        self.position += length
        return self.payload[start : self.position]

    def peek(self, length: int) -> bytes:
        if length > self.remaining:
            return b""
        return self.payload[self.position : self.position + length]

    def read_u32_le(self) -> int:
        return int.from_bytes(self.read(4), "little")


def read_compact_size(reader: ByteReader) -> tuple[int, bytes]:
    """Read a canonical Bitcoin CompactSize and return value plus raw bytes."""

    first = reader.read(1)
    marker = first[0]
    if marker < 0xFD:
        return marker, first

    width = {0xFD: 2, 0xFE: 4, 0xFF: 8}[marker]
    encoded = reader.read(width)
    value = int.from_bytes(encoded, "little")
    minimum = {0xFD: 0xFD, 0xFE: 0x10000, 0xFF: 0x100000000}[marker]
    if value < minimum:
        raise BitcoinFormatError("non-canonical CompactSize encoding")
    return value, first + encoded


@dataclass(frozen=True)
class ParsedTransaction:
    full: bytes
    stripped: bytes
    txid_internal: bytes
    wtxid_internal: bytes
    has_witness: bool
    input_count: int
    first_input_prev_hash: bytes
    first_input_prev_index: int
    first_input_script_offset: int
    first_input_script: bytes

    @property
    def txid(self) -> str:
        return display_hash(self.txid_internal)

    @property
    def wtxid(self) -> str:
        return display_hash(self.wtxid_internal)

    @property
    def is_coinbase(self) -> bool:
        return (
            self.input_count == 1
            and self.first_input_prev_hash == bytes(32)
            and self.first_input_prev_index == 0xFFFFFFFF
        )


@dataclass(frozen=True)
class ParsedHeader:
    raw: bytes
    version: int
    previous_hash_internal: bytes
    merkle_root_internal: bytes
    timestamp: int
    bits: int
    nonce: int
    hash_internal: bytes

    @property
    def block_hash(self) -> str:
        return display_hash(self.hash_internal)

    @property
    def previous_hash(self) -> str:
        return display_hash(self.previous_hash_internal)

    @property
    def merkle_root(self) -> str:
        return display_hash(self.merkle_root_internal)


@dataclass(frozen=True)
class ParsedBlock:
    header: ParsedHeader
    transactions: tuple[ParsedTransaction, ...]


def parse_transaction(reader: ByteReader) -> ParsedTransaction:
    start = reader.position
    version = reader.read(4)
    stripped = bytearray(version)

    has_witness = False
    marker_and_flag = reader.peek(2)
    if len(marker_and_flag) == 2 and marker_and_flag[0] == 0:
        if marker_and_flag[1] == 0:
            raise BitcoinFormatError("transaction has an invalid zero witness flag")
        reader.read(2)
        if marker_and_flag[1] != 1:
            raise BitcoinFormatError(
                f"unsupported transaction witness flags 0x{marker_and_flag[1]:02x}"
            )
        has_witness = True

    input_count, input_count_raw = read_compact_size(reader)
    if input_count == 0:
        raise BitcoinFormatError("transaction must contain at least one input")
    stripped.extend(input_count_raw)

    first_prev_hash = b""
    first_prev_index = 0
    first_script_offset = 0
    first_script = b""

    for input_index in range(input_count):
        prev_hash = reader.read(32)
        prev_index_raw = reader.read(4)
        script_length, script_length_raw = read_compact_size(reader)
        script = reader.read(script_length)
        sequence = reader.read(4)

        stripped.extend(prev_hash)
        stripped.extend(prev_index_raw)
        stripped.extend(script_length_raw)
        script_offset = len(stripped)
        stripped.extend(script)
        stripped.extend(sequence)

        if input_index == 0:
            first_prev_hash = prev_hash
            first_prev_index = int.from_bytes(prev_index_raw, "little")
            first_script_offset = script_offset
            first_script = script

    output_count, output_count_raw = read_compact_size(reader)
    stripped.extend(output_count_raw)
    for _ in range(output_count):
        value = reader.read(8)
        script_length, script_length_raw = read_compact_size(reader)
        script = reader.read(script_length)
        stripped.extend(value)
        stripped.extend(script_length_raw)
        stripped.extend(script)

    if has_witness:
        for _ in range(input_count):
            item_count, _ = read_compact_size(reader)
            for _ in range(item_count):
                item_length, _ = read_compact_size(reader)
                reader.read(item_length)

    locktime = reader.read(4)
    stripped.extend(locktime)
    full = reader.payload[start : reader.position]
    stripped_bytes = bytes(stripped)

    txid = sha256d(stripped_bytes)
    return ParsedTransaction(
        full=full,
        stripped=stripped_bytes,
        txid_internal=txid,
        wtxid_internal=sha256d(full) if has_witness else txid,
        has_witness=has_witness,
        input_count=input_count,
        first_input_prev_hash=first_prev_hash,
        first_input_prev_index=first_prev_index,
        first_input_script_offset=first_script_offset,
        first_input_script=first_script,
    )


def parse_transaction_bytes(raw_transaction: bytes) -> ParsedTransaction:
    """Parse one transaction and reject trailing serialized data."""

    reader = ByteReader(raw_transaction)
    transaction = parse_transaction(reader)
    if reader.remaining:
        raise BitcoinFormatError(
            f"transaction has {reader.remaining} trailing bytes"
        )
    return transaction


def parse_header(header_raw: bytes) -> ParsedHeader:
    """Parse and hash one exact 80-byte Bitcoin block header."""

    if len(header_raw) != 80:
        raise BitcoinFormatError(
            f"Bitcoin block header must be 80 bytes, got {len(header_raw)}"
        )
    return ParsedHeader(
        raw=header_raw,
        version=int.from_bytes(header_raw[0:4], "little", signed=True),
        previous_hash_internal=header_raw[4:36],
        merkle_root_internal=header_raw[36:68],
        timestamp=int.from_bytes(header_raw[68:72], "little"),
        bits=int.from_bytes(header_raw[72:76], "little"),
        nonce=int.from_bytes(header_raw[76:80], "little"),
        hash_internal=sha256d(header_raw),
    )


def parse_block(raw_block: bytes) -> ParsedBlock:
    reader = ByteReader(raw_block)
    header_raw = reader.read(80)
    header = parse_header(header_raw)

    transaction_count, _ = read_compact_size(reader)
    if transaction_count == 0:
        raise BitcoinFormatError("block contains no transactions")

    transactions = tuple(parse_transaction(reader) for _ in range(transaction_count))
    if reader.remaining:
        raise BitcoinFormatError(f"block has {reader.remaining} trailing bytes")
    if not transactions[0].is_coinbase:
        raise BitcoinFormatError("the first transaction is not a coinbase")
    if any(transaction.is_coinbase for transaction in transactions[1:]):
        raise BitcoinFormatError("block contains more than one coinbase transaction")

    return ParsedBlock(header=header, transactions=transactions)


def merkle_root(hashes: list[bytes] | tuple[bytes, ...]) -> bytes:
    if not hashes:
        raise ValueError("cannot build a Merkle root without hashes")
    if any(len(item) != 32 for item in hashes):
        raise ValueError("every Merkle tree item must be 32 bytes")

    level = list(hashes)
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [sha256d(level[i] + level[i + 1]) for i in range(0, len(level), 2)]
    return level[0]


def merkle_branch(hashes: list[bytes] | tuple[bytes, ...], index: int) -> list[bytes]:
    if not hashes:
        raise ValueError("cannot build a Merkle branch without hashes")
    if not 0 <= index < len(hashes):
        raise IndexError("Merkle branch index is outside the tree")

    branch: list[bytes] = []
    level = list(hashes)
    current_index = index
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        branch.append(level[current_index ^ 1])
        level = [sha256d(level[i] + level[i + 1]) for i in range(0, len(level), 2)]
        current_index //= 2
    return branch


def fold_merkle_branch(leaf: bytes, branch: list[bytes], index: int = 0) -> bytes:
    current = leaf
    for sibling in branch:
        current = (
            sha256d(current + sibling)
            if index % 2 == 0
            else sha256d(sibling + current)
        )
        index //= 2
    return current


def target_from_compact(bits: int) -> int:
    """Decode Bitcoin's unsigned compact target representation."""

    exponent = bits >> 24
    mantissa = bits & 0x007FFFFF
    is_negative = bool(bits & 0x00800000)
    if is_negative or mantissa == 0:
        raise BitcoinFormatError(f"invalid compact target 0x{bits:08x}")

    if exponent <= 3:
        target = mantissa >> (8 * (3 - exponent))
    else:
        target = mantissa << (8 * (exponent - 3))
    if target <= 0 or target > MAX_UINT256:
        raise BitcoinFormatError(f"compact target 0x{bits:08x} overflows uint256")
    return target


def difficulty_for_target(target: int) -> Decimal:
    if target <= 0:
        raise ValueError("target must be positive")
    with localcontext() as context:
        context.prec = 50
        return Decimal(target_from_compact(DIFFICULTY_ONE_BITS)) / Decimal(target)


def difficulty_for_hash(hash_internal: bytes) -> Decimal:
    hash_value = int.from_bytes(hash_internal, "little")
    if hash_value == 0:
        return Decimal("Infinity")
    return difficulty_for_target(hash_value)


def decimal_string(value: Decimal) -> str:
    """Produce a stable non-exponent decimal string without insignificant zeroes."""

    if value.is_infinite():
        return "Infinity"
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered
