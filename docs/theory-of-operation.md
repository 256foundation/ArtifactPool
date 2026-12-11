# Theory of operation

artifactPool replays the proof of work for a historical Bitcoin block over
Stratum V1. For installation, startup, and configuration, see the
[README](../README.md).

## Reconstructing the same block header

The original mining pool's `extranonce1`, `extranonce2`, and
`extranonce2_size` are absent from the mined block. Bitcoin commits to the
serialized coinbase transaction via the block's Merkle root. artifactPool can
choose a new Stratum split. The four pieces must reproduce the original
stripped coinbase when the miner uses the winning extranonce2.

```text
coinbase1 || extranonce1 || winning_extranonce2 || coinbase2
    == historical stripped coinbase transaction
```

The miner hashes the coinbase and folds its TXID through the branch to
assemble the header.

```text
coinbase_txid = SHA256d(coinbase1 || extranonce1 || extranonce2 || coinbase2)
merkle_root = fold(coinbase_txid, coinbase_merkle_branch)
header = version || previous_block_hash || merkle_root || ntime || nbits || nonce
```

The original header fields, Merkle root, and winning nonce produce the same
80-byte header and block hash. The miner can find that nonce by searching the
job using its normal Stratum firmware.

## Building and verifying an artifact

The importer needs the block header, coinbase transaction, and coinbase
Merkle branch. Bitcoin Core supplies the serialized block through
`getblock` at verbosity 0. The importer parses its transactions and derives
the branch. The Electrum path retrieves the data in three calls.

- `blockchain.block.header` returns the exact 80-byte header.
- `blockchain.transaction.id_from_pos(height, 0, true)` returns the coinbase
  TXID and its Merkle branch.
- `blockchain.transaction.get` returns the raw coinbase transaction.

Electrum imports check the server's mainnet genesis hash and verify the
coinbase proof. Both paths depend on the source for the block at the requested
height. For SegWit blocks, the header Merkle tree uses transaction IDs computed
from stripped serialization. The coinbase's witness commitment remains in
its outputs, and the coinbase witness stack is excluded from the TXID.

The importer folds the coinbase TXID through its branch, checks the result
against the header, and verifies the header hash and proof of work. The versioned
artifact JSON stores the block hash and height, header data, coinbase and branch,
proof-of-work target and difficulty, and replay split.

## Choosing a replay split

The importer places a synthetic split in the coinbase input's `scriptSig`,
after the probable BIP34 block-height prefix when space allows. It picks
one byte for `extranonce2`, preferring the lowest available value so the
miner's counter reaches it sooner. Up to four preceding bytes become
`extranonce1`. The surrounding bytes form `coinbase1` and `coinbase2`.

ESP-Miner starts the extranonce2 counter at zero for a new Stratum job. A
winning extranonce2 of `00` puts the historical coinbase in its first ASIC
job. A one-byte counter has 256 possible values, though the time spent on
each value depends on the miner and its configuration.

## Gamma 601 compatibility

### Nonce coverage

Stratum V1 leaves the search order and coverage of the 32-bit header nonce
to the miner. Even when the job starts at zero, the ASIC's internal nonce
format, version-rolling mask, and timing affect which nonces it can return.
Firmware can also vary in how it handles extranonce2, timestamps, and coinbase
fragment sizes.

The Gamma 601 catalog builder uses an empirical filter for the BM1370. It
checks the second-lowest byte of the winning nonce, `(nonce >> 8) & 0xff`,
against the configured maximum of 4 by default. It keeps artifacts with
`extranonce1` equal to `00000000`, winning `extranonce2` equal to `00`, and
a winning hash that meets both the profile's difficulty-256 floor and the
configured pool difficulty for web searches. The profile narrows the range to
promising blocks. Actual coverage depends on the miner and firmware.

### Version rolling and time

The miner must reproduce the historical version and `ntime`. The web catalog
uses the BIP310 version mask `0000e000`, which allows eight combinations of
three BIP320 bits. The pool clears those bits in the notified version so the
miner can reach the historical version while rolling them. For block 845,123,
the historical version is at roll position four, counting from zero. The pool
sends the original `ntime`.

In `bip310` mode, submitted version bits replace the masked bits in the
header version. The optional CLI `bitaxe` mode sends the historical version
in the job and treats submitted bits as additions to that version.

### Difficulty

The pool's share difficulty determines whether a submitted hash qualifies as
a share. The ASIC's own ticket filter determines which results reach the
miner firmware. A hash must pass both filters to be submitted and accepted.
For this profile the difficulty floor is 256. Increasing the pool difficulty
reduces ordinary share traffic and can exclude artifacts whose historical
winning hashes fall below the new requirement.

## Serving and validating jobs

A subscribed miner receives the fixed extranonce1 and extranonce2 size for
the active catalog. Once it authorizes a worker, artifactPool sends
`mining.set_difficulty` followed by `mining.notify`. All artifacts in a
catalog share the subscription's extranonce layout. Rotating job IDs use 24
ASCII characters to fit ESP-Miner's 31-byte limit.

For a new `mining.submit`, the pool checks that the session received the job
and validates the submitted formats and version bits. It reconstructs the
coinbase, Merkle root, and header, then checks the resulting hash against the
pool share target and the historical block target. A rediscovery requires the
exact historical header. An ordinary share can satisfy the pool target with
a different header.

If a miner sends the same fields again for the same job and connection, the
pool returns the original outcome. It counts that submission only under
**Duplicates**. A valid repeat is acknowledged as accepted by AxeOS, while
artifactPool counts the original share and any rediscovery once for that job
and session.

## References

- [Bitcoin block headers and Merkle trees](https://developer.bitcoin.org/reference/block_chain.html)
- [Bitcoin mining and Stratum job construction](https://developer.bitcoin.org/devguide/mining.html)
- [Stratum V1 message reference](https://reference.cash/mining/stratum-protocol)
- [BIP310 Stratum extensions](https://bips.dev/310/)
- [Bitcoin Core `getblock` RPC](https://bitcoincore.org/en/doc/25.0.0/rpc/blockchain/getblock/)
- [Electrum protocol methods](https://electrum-protocol.readthedocs.io/en/latest/protocol-methods.html)
- [ESP-Miner job creation](https://github.com/bitaxeorg/ESP-Miner/blob/0ffa7bf3/main/tasks/create_jobs_task.c)
- [ESP-Miner Stratum V1 job parsing](https://github.com/bitaxeorg/ESP-Miner/blob/0ffa7bf3/components/stratum/stratum_api.c#L368)
